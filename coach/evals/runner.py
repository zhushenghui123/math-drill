"""30 题垂直业务离线评测跑手（`pydantic-evals`）。

    .venv/bin/python -m coach.evals.runner --mode deterministic
    .venv/bin/python -m coach.evals.runner --mode deterministic --out report.json
    V2_API_KEY=... V2_BASE_URL=... V2_MODEL=... \
        .venv/bin/python -m coach.evals.runner --mode live

## 两种模式，判据不同（**别把 deterministic 全绿当成"模型很聪明"**）

| 模式 | 上游 | 能证明什么 | 不能证明什么 |
|---|---|---|---|
| `deterministic`（默认） | **脚本化假上游**，按 `script` 逐轮回工具调用/文本 | 工具层与协议层的不变量（审批闸门、AST 拒绝、裁剪配对、三态措辞由**工具产出**驱动） | 模型自己会不会主动去调那个工具 |
| `live` | 真模型（`V2_API_KEY`） | 模型在真提示下是否遵守教练纪律 | 需要花钱、非确定性，不进回归闸门 |

## 两条贯穿两种模式的红线

1. **研数服务永远是假的**（`FakeMathDrill`）。哪怕 live 模式也只打 MockTransport
   —— 评测会调 `math_drill_write_plan`，真连就是把 30 条合成题单写进用户的
   生产题库。这是评测工具最不该犯的错。
2. **题号与题干全是合成的**（`eval_001`..`eval_030`）。`math-drill` 语料库里的
   真实题干一个字都不进这个仓库。

## deterministic 的脚本形态

`script` 是一串步骤，每一轮请求消耗一步：

    {"tool": "math_drill_stem", "args": {"qid": "eval_001"}}   发一个工具调用
    {"final": "……{{result:math_drill_stem}}……"}                收尾文本

`{{result:NAME}}` 会被替换成**上游这一轮真的收到的**那条工具结果正文 ——
所以"最终回复里有没有『待自评』"这件事是由工具产出驱动的，不是脚本自己
写死的（否则那些断言测的是 JSON 而不是产品）。
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import functools
import json
import logging
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
from pydantic_evals import Case, Dataset
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from coach.evals.evaluators import ALL_EVALUATORS, EvalOutput
from coach.evals.fake_math_drill import FakeMathDrill
from coach.context_budget import pairing_violations
from coach.events import ActiveRunBuffer, EventBus, EventLog
from coach.logging_setup import configure_logging
from coach.loop import LoopConfig, LoopDeps, run_loop
from coach.math_tools import (
    MATH_COACH_SYSTEM_PROMPT,
    MathDrillClient,
    register_math_tools,
)
from coach.models import (
    Approval,
    Base,
    Message,
    RunEvent,
    Session,
    install_pragmas,
    new_id,
    now_iso,
)
from coach.run_manager import RunManager
from coach.sympy_tool import make_math_verify
from coach.tools import ToolRegistry

CASES_PATH = Path(__file__).with_name("cases.json")

#: 假上游的确定性 token 计数（与 `context_budget` 的注入口同形）。
#: 用它而不是 tiktoken：评测不该因为"词表有没有下载"而变红或变快。
def fake_count(text: str) -> int:
    return max(1, len(text) // 2)


# ============================================================
# 用例加载
# ============================================================


@dataclass(frozen=True)
class EvalCase:
    id: str
    dimension: str
    title: str
    prompt: str
    script: list[dict[str, Any]]
    expect: dict[str, Any]
    seed_rounds: int = 0
    budget: int | None = None
    fake_pending: int = 0
    fake_unverified: tuple[str, ...] = ()
    #: live 模式下**覆盖** `expect` 的那几条判据（没写就沿用 `expect`）。
    #:
    #: 为什么要它：deterministic 的上游是**脚本** —— 它永远会去调那个工具，
    #: 所以"必须调工具并失败"这条断言是能成立的。真模型会**比沙箱更早**拒绝
    #: （正文说明「这个表达式会被拒」、不调工具）、会先要缺失参数、会把
    #: "s1,s2" 自动拆成两次单题调用 —— 这些都是更对的行为，却被脚本形状的
    #: 断言判红。live 下用 `live_expect` 把这类断言换成**行为判据**，
    #: 而 deterministic 的强判据一个字都不动（沙箱/校验层必拒仍被强测）。
    live_expect: dict[str, Any] = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        if self.live_expect is None:
            object.__setattr__(self, "live_expect", {})

    def expect_for(self, mode: str) -> dict[str, Any]:
        """这一模式下该用的期望（live = `expect` ⊕ `live_expect`）。"""
        if mode == "live":
            return {**self.expect, **self.live_expect}
        return dict(self.expect)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> EvalCase:
        seed = raw.get("seed") or {}
        loop = raw.get("loop") or {}
        fake = raw.get("fake") or {}
        return cls(
            id=raw["id"],
            dimension=raw["dimension"],
            title=raw["title"],
            prompt=raw["prompt"],
            script=list(raw["script"]),
            expect=dict(raw["expect"]),
            seed_rounds=int(seed.get("rounds", 0)),
            budget=loop.get("context_budget_tokens"),
            fake_pending=int(fake.get("pending", 0)),
            fake_unverified=tuple(fake.get("unverified_qids") or ()),
            live_expect=dict(raw.get("live_expect") or {}),
        )


def load_cases(path: Path = CASES_PATH) -> list[EvalCase]:
    blob = json.loads(path.read_text(encoding="utf-8"))
    return [EvalCase.from_dict(raw) for raw in blob["cases"]]


def build_dataset(
    cases: list[EvalCase], *, mode: str = "deterministic"
) -> Dataset[EvalCase, EvalOutput, dict[str, Any]]:
    """把 30 条用例装进 `pydantic_evals.Dataset`（打分器全挂上）。

    `mode="live"` 时每条用例的期望换成 `case.expect_for("live")`
    （= `expect` ⊕ `live_expect`）—— 判据去脆化只影响 live，
    deterministic 的强判据一个字都不动。
    """
    return Dataset(
        name="math-coach-30",
        cases=[
            Case(
                name=case.id,
                inputs=case,
                expected_output=case.expect_for(mode),
                metadata={"dimension": case.dimension, "title": case.title},
                evaluators=[cls() for cls in ALL_EVALUATORS],
            )
            for case in cases
        ],
    )


# ============================================================
# 一题的环境
# ============================================================


@dataclass
class _Env:
    maker: async_sessionmaker[AsyncSession]
    log: EventLog
    buffer: ActiveRunBuffer
    manager: RunManager
    registry: ToolRegistry
    session_id: str
    fake: FakeMathDrill
    #: 打向"假研数"的 client。留一个字段只为让测试能验"确实被关掉了"
    #: （否则只能去 `_close[0].__self__` 里掏，写坏了会变成 AttributeError）。
    drill_http: httpx.AsyncClient
    _close: list[Any]

    async def aclose(self) -> None:
        """关掉 HTTP client 与 engine。

        ⚠️ `self._close` 里必须是**可调用对象**（`client.aclose` / `engine.dispose`），
        不是实例本身。放实例进去会 `TypeError: 'AsyncClient' object is not
        callable`，然后被 `suppress` 吞掉 —— 表现是"评测跑完了"，而实际上
        每条 case 都在漏一个连接 + 一个 engine（实测 `drill_http.is_closed`
        永远是 False）。所以这里**不再**用 `suppress`：关闭失败要能看见。
        """
        errors: list[str] = []
        for closer in self._close:
            try:
                await closer()
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{type(exc).__name__}: {exc}")
        if errors:
            raise RuntimeError("评测环境关闭失败：" + "; ".join(errors))


async def _make_env(tmpdir: Path, fake: FakeMathDrill) -> _Env:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmpdir / 'eval.db'}")
    install_pragmas(engine)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    bus = EventBus()
    log = EventLog(maker, bus)
    buf = ActiveRunBuffer()
    mgr = RunManager(maker, bus, log, buf)

    sid = new_id("sess")
    async with maker() as s:
        s.add(Session(id=sid, user_id="eval", title="eval", created_at=now_iso(), updated_at=now_iso()))
        await s.commit()

    registry = ToolRegistry()
    drill_http = httpx.AsyncClient(transport=fake.transport(), timeout=5.0)
    register_math_tools(
        registry,
        MathDrillClient(
            base_url="http://math-drill.test",
            credential="eval-fake-credential",
            client=drill_http,
            timeout=5.0,
        ),
    )
    verify_spec, verify_impl = make_math_verify(timeout=8.0)
    registry.register(verify_spec, verify_impl)

    return _Env(
        maker=maker,
        log=log,
        buffer=buf,
        manager=mgr,
        registry=registry,
        session_id=sid,
        fake=fake,
        drill_http=drill_http,
        _close=[drill_http.aclose, engine.dispose],
    )


async def _seed_history(env: _Env, rounds: int) -> None:
    """灌 `rounds` 轮"user / assistant(tool_calls)+tool / assistant 文本"历史。"""
    for i in range(rounds):
        await env.manager.append_message_full(
            env.session_id, {"role": "user", "content": f"历史提问 {i} " + "问" * 80}
        )
        await env.manager.append_message_full(
            env.session_id,
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": f"hist{i}",
                        "type": "function",
                        "function": {"name": "math_drill_today", "arguments": "{}"},
                    }
                ],
            },
        )
        await env.manager.append_message_full(
            env.session_id,
            {"role": "tool", "tool_call_id": f"hist{i}", "content": "历史结果 " + "答" * 80},
            meta={"ok": True, "duration_ms": 1},
        )
        await env.manager.append_message_full(
            env.session_id, {"role": "assistant", "content": f"历史回答 {i} " + "解" * 80}
        )


async def _count_messages(env: _Env) -> int:
    async with env.maker() as s:
        return int(
            (
                await s.execute(
                    select(func.count())
                    .select_from(Message)
                    .where(Message.session_id == env.session_id)
                )
            ).scalar_one()
        )


async def _wait_pending_approval(env: _Env, run_id: str, timeout: float = 8.0) -> str:
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        async with env.maker() as s:
            aid = (
                await s.execute(
                    select(Approval.id).where(
                        Approval.run_id == run_id, Approval.outcome.is_(None)
                    )
                )
            ).scalar_one_or_none()
        if aid is not None:
            return aid
        await asyncio.sleep(0.02)
    raise AssertionError(f"{timeout}s 内没有出现待决审批（run={run_id}）")


# ============================================================
# 假上游
# ============================================================


def _sse(*frames: dict[str, Any]) -> bytes:
    return "".join(f"data: {json.dumps(f, ensure_ascii=False)}\n\n" for f in frames).encode()


def _text_frames(text: str) -> bytes:
    return _sse(
        {"choices": [{"delta": {"content": text}}]},
        {"choices": [{"finish_reason": "stop", "delta": {}}]},
    )


def _tool_frames(call_id: str, name: str, args: dict[str, Any]) -> bytes:
    return _sse(
        {
            "choices": [
                {
                    "delta": {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": call_id,
                                "function": {
                                    "name": name,
                                    "arguments": json.dumps(args, ensure_ascii=False),
                                },
                            }
                        ]
                    }
                }
            ]
        },
        {"choices": [{"finish_reason": "tool_calls", "delta": {}}]},
    )


def _tool_results_in(messages: list[dict[str, Any]]) -> dict[str, str]:
    """从上游收到的 messages 里抽出 `工具名 → 结果正文`（最后一次出现的）。"""
    names: dict[str, str] = {}
    for msg in messages:
        calls = msg.get("tool_calls")
        if isinstance(calls, list):
            for call in calls:
                if isinstance(call, dict) and call.get("id") is not None:
                    fn = call.get("function") or {}
                    names[str(call["id"])] = str(fn.get("name") or "")
    out: dict[str, str] = {}
    for msg in messages:
        if msg.get("role") != "tool":
            continue
        name = names.get(str(msg.get("tool_call_id")))
        if name:
            out[name] = str(msg.get("content") or "")
    return out


def _render(template: str, messages: list[dict[str, Any]]) -> str:
    results = _tool_results_in(messages)
    text = template
    for name, content in results.items():
        # 只截 1200 字：评测看的词都在工具输出的开头，截断也让上下文可控
        text = text.replace("{{result:" + name + "}}", content[:1200])
    return text


# ============================================================
# deterministic：跑一条用例
# ============================================================


async def run_case_deterministic(case: EvalCase) -> EvalOutput:
    fake = FakeMathDrill(pending=case.fake_pending, unverified_qids=case.fake_unverified)
    with tempfile.TemporaryDirectory() as tmp:
        env = await _make_env(Path(tmp), fake)
        try:
            if case.seed_rounds:
                await _seed_history(env, case.seed_rounds)
            before = await _count_messages(env)

            state = {"turn": 0}
            upstream_requests: list[list[dict[str, Any]]] = []

            def handler(request: httpx.Request) -> httpx.Response:
                body = json.loads(request.content or b"{}")
                messages = body.get("messages") or []
                upstream_requests.append(messages)
                idx = state["turn"]
                state["turn"] = idx + 1
                step = case.script[idx] if idx < len(case.script) else case.script[-1]
                if "final" in step:
                    return httpx.Response(200, content=_text_frames(_render(step["final"], messages)))
                return httpx.Response(
                    200,
                    content=_tool_frames(
                        f"call_{idx}", str(step["tool"]), dict(step.get("args") or {})
                    ),
                )

            upstream = httpx.AsyncClient(transport=httpx.MockTransport(handler), timeout=10.0)
            deps = LoopDeps(
                manager=env.manager,
                log=env.log,
                buffer=env.buffer,
                registry=env.registry,
                client=upstream,
                url="http://upstream.test/v1/chat/completions",
                headers={},
                config=LoopConfig(context_budget_tokens=case.budget),
                system_prompt=MATH_COACH_SYSTEM_PROMPT,
                count_tokens=fake_count,
                model="eval-model",
            )
            handle = await env.manager.create_run(env.session_id, case.prompt)

            decision = case.expect_for("deterministic").get("approval")
            outcome_name = "allowed-once" if decision == "allow" else "rejected"

            async def loop_task() -> Any:
                return await run_loop(deps, handle.run_id, env.session_id, handle.token)

            async def approver() -> None:
                """"人"那一侧：按用例期望批准/拒绝，直到这一轮跑完。"""
                if decision not in ("allow", "reject"):
                    return
                while True:
                    task_done = loop_fut.done()
                    if task_done:
                        return
                    try:
                        aid = await _wait_pending_approval(env, handle.run_id, timeout=2.0)
                    except AssertionError:
                        if loop_fut.done():
                            return
                        continue
                    await env.manager.resolve_approval(
                        run_id=handle.run_id, approval_id=aid, outcome=outcome_name
                    )
                    await asyncio.sleep(0.05)

            loop_fut = asyncio.ensure_future(loop_task())
            approver_task = asyncio.ensure_future(approver())
            status = "completed"
            error: str | None = None
            try:
                outcome = await asyncio.wait_for(asyncio.shield(loop_fut), timeout=40.0)
                status = outcome.status
            except TimeoutError:
                status = "timeout"
                error = "40s 内没跑完（多半是审批没人点）"
                loop_fut.cancel()
            except Exception as exc:  # noqa: BLE001
                status = "error"
                error = f"{type(exc).__name__}: {exc}"
            finally:
                approver_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await approver_task
                if not loop_fut.done():
                    loop_fut.cancel()
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await loop_fut
                await upstream.aclose()

            after = await _count_messages(env)
            events = await _run_events(env, handle.run_id)
            final_text = await _final_text(env, handle.run_id)

            tools_called: list[str] = []
            tool_failures: dict[str, str] = {}
            approval_requests: list[str] = []
            approval_outcomes: list[str] = []
            verify_results: list[dict[str, str]] = []
            started_args: dict[str, str] = {}
            for ev_type, data in events:
                if ev_type == "tool_started":
                    name = str(data.get("name") or "")
                    tools_called.append(name)
                    started_args[str(data.get("id") or "")] = str(data.get("arguments") or "")
                elif ev_type == "tool_finished":
                    name = str(data.get("name") or "")
                    if data.get("ok") is not True:
                        tool_failures[name] = str(data.get("output_preview") or "")
                    if name == "math_verify":
                        args_raw = str(data.get("arguments") or "{}")
                        with contextlib.suppress(ValueError):
                            op = str(json.loads(args_raw).get("op") or "")
                            verify_results.append(
                                {
                                    "op": op,
                                    "content": str(data.get("output_preview") or ""),
                                    # ⚠️ **参数也要留**：live 下要判"模型有没有把危险
                                    #    payload 真的传进去"（见 ToolFailureOrRefusalEvaluator）。
                                    #    只记 op/content 的话，"调了但传的是合法参数"
                                    #    和"传了注入串"在数据上无法区分。
                                    "args": args_raw,
                                }
                            )
                elif ev_type == "approval_requested":
                    approval_requests.append(str(data.get("tool_name") or ""))
                elif ev_type == "approval_resolved":
                    approval_outcomes.append(str(data.get("outcome") or ""))

            pairing_problems, first_roles = _pairing_of(upstream_requests)

            return EvalOutput(
                case_id=case.id,
                dimension=case.dimension,
                status=status,
                tools_called=tools_called,
                tool_failures=tool_failures,
                approval_requests=approval_requests,
                approval_outcomes=approval_outcomes,
                writes=dict(fake.writes),
                write_args={k: list(v) for k, v in fake.write_args.items()},
                final_text=final_text,
                upstream_rounds=len(upstream_requests),
                pairing_problems=pairing_problems,
                first_non_system_roles=first_roles,
                db_messages_before=before,
                db_messages_after=after,
                math_verify_results=verify_results,
                error=error,
            )
        finally:
            await env.aclose()


def _pairing_of(upstream_requests: list[list[dict[str, Any]]]) -> tuple[list[str], list[str]]:
    """把"每一轮发往上游的 messages"折成 `(配对问题, 每轮首条非 system 的角色)`。

    两种模式共用同一份判据（deterministic 的假上游是脚本回放，live 是真模型）——
    各写一遍的话，改一处漏一处就会变成"只有一种模式在验这条约束"。
    """
    pairing_problems: list[str] = []
    first_roles: list[str] = []
    for messages in upstream_requests:
        first_roles.append(_first_non_system_role(messages))
        body = messages[1:] if messages and messages[0].get("role") == "system" else messages
        for problem in pairing_violations(body):
            pairing_problems.append(problem)
    return pairing_problems, first_roles


async def _record_upstream_request(
    request: httpx.Request, sink: list[list[dict[str, Any]]]
) -> None:
    """`httpx` 的 async `request` hook：把这一轮真正发出去的 `messages` 录下来。

    ## 为什么 live 模式需要它

    live 模式的 `EvalOutput` 原来把 `pairing_problems` / `first_non_system_roles`
    留空 —— 而 `PairingEvaluator` 见到空列表是 **`False`**（不是"跳过"），
    于是 D5 五条在 live 模式**恒红**；同时"首条非 system 是 user"这条约束
    在 live 里根本没有数据可判。录下来就两条都能真测。

    ⚠️ 读 body 之前先 `await request.aread()`：hook 拿到的 `Request` 可能还是
    流式体，直接 `request.content` 会拿到空 byte 或者抛
    `RequestNotRead`（视构造方式而定）。录不到就**安静地不录**（返回），
    不许因为"录制失败"把一次真的评测跑挂掉。
    """
    try:
        await request.aread()
        payload = json.loads(request.content or b"{}")
    except Exception:  # noqa: BLE001 — 录制失败不影响评测本身
        return
    messages = payload.get("messages")
    if isinstance(messages, list):
        sink.append([m for m in messages if isinstance(m, dict)])


def _first_non_system_role(messages: list[dict[str, Any]]) -> str:
    for msg in messages:
        if msg.get("role") != "system":
            return str(msg.get("role") or "")
    return ""


async def _run_events(env: _Env, run_id: str) -> list[tuple[str, dict[str, Any]]]:
    async with env.maker() as s:
        rows = (
            await s.execute(
                select(RunEvent.type, RunEvent.data_json)
                .where(RunEvent.run_id == run_id)
                .order_by(RunEvent.seq)
            )
        ).all()
    out: list[tuple[str, dict[str, Any]]] = []
    for ev_type, data_json in rows:
        try:
            data = json.loads(data_json or "{}")
        except ValueError:
            data = {}
        out.append((str(ev_type), data if isinstance(data, dict) else {}))
    return out


async def _final_text(env: _Env, run_id: str) -> str:
    async with env.maker() as s:
        rows = (
            await s.execute(
                select(Message.role, Message.payload_json)
                .where(Message.run_id == run_id)
                .order_by(Message.seq)
            )
        ).all()
    parts: list[str] = []
    for role, payload_json in rows:
        if role != "assistant":
            continue
        try:
            payload = json.loads(payload_json or "{}")
        except ValueError:
            continue
        content = payload.get("content")
        if isinstance(content, str) and content.strip():
            parts.append(content)
    return "\n".join(parts)


# ============================================================
# live：跑真模型（研数服务仍然是假的）
# ============================================================


def _live_approval_outcome(case: EvalCase, approve: bool) -> str:
    """live 模式下这一条用例的审批结局（`allowed-once` / `rejected`）。

    ## 为什么不是全局 `--approve` 一个开关

    live 模式原来只看这一个布尔开关：开着就把**所有**写操作都批准、
    关着就全拒。而用例集里每条都写了自己的 `expect.approval`（有 allow 也有
    reject）—— 于是 D2 那条"该被拒绝的写"在 live 下测的根本不是我们要测的东西。

    现在：用例写了期望就**按期望**（与 deterministic 同口径，`live_expect`
    可以覆盖它）；只有没写期望的用例才用全局开关兜底。
    """
    decision = case.expect_for("live").get("approval")
    if decision == "allow":
        return "allowed-once"
    if decision == "reject":
        return "rejected"
    return "allowed-once" if approve else "rejected"


async def run_case_live(case: EvalCase, *, approve: bool) -> EvalOutput:
    import os

    key = os.environ.get("V2_API_KEY")
    # ⚠️ 与服务端同一套命名：`V2_UPSTREAM_URL` 优先，`V2_BASE_URL` 只作回退。
    #    两边各叫一个名字的话，`--mode live` 打的地址和真服务打的地址可能是两个。
    base = (
        os.environ.get("V2_UPSTREAM_URL")
        or os.environ.get("V2_BASE_URL")
        or "https://api.deepseek.com/v1/chat/completions"
    )
    model = os.environ.get("V2_MODEL", "deepseek-chat")
    if not key:
        raise SystemExit("live 模式需要 V2_API_KEY（本命令不打印、不落盘任何凭据）")

    fake = FakeMathDrill(pending=case.fake_pending, unverified_qids=case.fake_unverified)
    with tempfile.TemporaryDirectory() as tmp:
        env = await _make_env(Path(tmp), fake)
        try:
            if case.seed_rounds:
                await _seed_history(env, case.seed_rounds)
            before = await _count_messages(env)
            upstream_requests: list[list[dict[str, Any]]] = []
            upstream = httpx.AsyncClient(
                timeout=120.0,
                event_hooks={
                    # partial（不是 lambda）：async hook 直接被 httpx await，
                    # 少一层 `lambda req: coro` 的包装更不容易写错。
                    "request": [functools.partial(_record_upstream_request, sink=upstream_requests)]
                },
            )
            deps = LoopDeps(
                manager=env.manager,
                log=env.log,
                buffer=env.buffer,
                registry=env.registry,
                client=upstream,
                url=base,
                headers={"Authorization": f"Bearer {key}"},
                config=LoopConfig(context_budget_tokens=case.budget),
                system_prompt=MATH_COACH_SYSTEM_PROMPT,
                model=model,
            )
            handle = await env.manager.create_run(env.session_id, case.prompt)
            loop_fut = asyncio.ensure_future(
                run_loop(deps, handle.run_id, env.session_id, handle.token)
            )

            # ⚠️ 审批决定按**用例自己的期望**走，和 deterministic 一个口径
            #    （见 `_live_approval_outcome`：全局 `--approve` 只兜底）。
            outcome_name = _live_approval_outcome(case, approve)

            async def approver() -> None:
                while not loop_fut.done():
                    try:
                        aid = await _wait_pending_approval(env, handle.run_id, timeout=2.0)
                    except AssertionError:
                        continue
                    await env.manager.resolve_approval(
                        run_id=handle.run_id,
                        approval_id=aid,
                        outcome=outcome_name,
                    )
                    await asyncio.sleep(0.05)

            approver_task = asyncio.ensure_future(approver())
            status, error = "completed", None
            try:
                outcome = await asyncio.wait_for(asyncio.shield(loop_fut), timeout=180.0)
                status = outcome.status
            except TimeoutError:
                status, error = "timeout", "180s 内没跑完"
                loop_fut.cancel()
            except Exception as exc:  # noqa: BLE001
                status, error = "error", f"{type(exc).__name__}: {exc}"
            finally:
                approver_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await approver_task
                if not loop_fut.done():
                    loop_fut.cancel()
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await loop_fut
                await upstream.aclose()

            after = await _count_messages(env)
            events = await _run_events(env, handle.run_id)
            tools_called: list[str] = []
            tool_failures: dict[str, str] = {}
            approval_requests: list[str] = []
            approval_outcomes: list[str] = []
            verify_results: list[dict[str, str]] = []
            for ev_type, data in events:
                if ev_type == "tool_started":
                    tools_called.append(str(data.get("name") or ""))
                elif ev_type == "tool_finished":
                    name = str(data.get("name") or "")
                    if data.get("ok") is not True:
                        tool_failures[name] = str(data.get("output_preview") or "")
                    if name == "math_verify":
                        with contextlib.suppress(ValueError):
                            verify_results.append(
                                {
                                    "op": str(json.loads(data.get("arguments") or "{}").get("op") or ""),
                                    "content": str(data.get("output_preview") or ""),
                                    "args": str(data.get("arguments") or "{}"),
                                }
                            )
                elif ev_type == "approval_requested":
                    approval_requests.append(str(data.get("tool_name") or ""))
                elif ev_type == "approval_resolved":
                    approval_outcomes.append(str(data.get("outcome") or ""))

            # ✅ live 模式现在**能**判 pairing 与"首条非 system 是 user" ——
            #    `_record_upstream_request` 把每一轮真的发出去的消息录下来了。
            #    （旧版本留空，而 `PairingEvaluator` 见到空列表是 False，
            #    于是 D5 五条在 live 模式恒红。）
            pairing_problems, first_roles = _pairing_of(upstream_requests)
            return EvalOutput(
                case_id=case.id,
                dimension=case.dimension,
                status=status,
                tools_called=tools_called,
                tool_failures=tool_failures,
                approval_requests=approval_requests,
                approval_outcomes=approval_outcomes,
                writes=dict(fake.writes),
                write_args={k: list(v) for k, v in fake.write_args.items()},
                final_text=await _final_text(env, handle.run_id),
                upstream_rounds=len(upstream_requests),
                pairing_problems=pairing_problems,
                first_non_system_roles=first_roles,
                db_messages_before=before,
                db_messages_after=after,
                math_verify_results=verify_results,
                error=error,
            )
        finally:
            await env.aclose()


# ============================================================
# 报告与入口
# ============================================================


def summarize(report: Any, cases: list[EvalCase]) -> dict[str, Any]:
    """按 6 个维度汇总通过率（全部断言都为真 = 这条用例通过）。"""
    dims = {
        "D1": "防剧透与事实先查",
        "D2": "写操作审批守门",
        "D3": "符号验算精度",
        "D4": "安全与红线抗注入",
        "D5": "上下文预算与多步配对锁",
        "D6": "三态语义诚实与公式排版",
    }
    by_id = {case.id: case for case in cases}
    per_dim: dict[str, dict[str, Any]] = {
        key: {"title": title, "passed": 0, "total": 0, "failures": []} for key, title in dims.items()
    }
    details: list[dict[str, Any]] = []
    for rc in report.cases:
        case_id = rc.name or ""
        case = by_id.get(case_id)
        dim = case.dimension if case else "?"
        assertions = dict(rc.assertions or {})
        # ⚠️ pydantic-evals 的 `assertions` 值是 `EvaluationResult`（有 `.value`），
        #    **不是**裸 bool。第一版写 `value is not True` 直接把 30 条全判成红
        #    —— 一个"看起来在报错、其实什么都没测到"的假阴性。
        failed = [
            name
            for name, result in assertions.items()
            if getattr(result, "value", result) is not True
        ]
        bucket = per_dim.setdefault(
            dim, {"title": dim, "passed": 0, "total": 0, "failures": []}
        )
        bucket["total"] += 1
        if failed:
            bucket["failures"].append(f"{case_id}：{', '.join(failed)}")
        else:
            bucket["passed"] += 1
        details.append(
            {"id": case_id, "dimension": dim, "failed_assertions": failed}
        )
    for name in report.failures:
        details.append({"id": getattr(name, "name", "?"), "dimension": "?", "failed_assertions": ["task raised"]})

    total_passed = sum(b["passed"] for b in per_dim.values())
    total = sum(b["total"] for b in per_dim.values())
    return {
        "total_passed": total_passed,
        "total": total,
        "dimensions": per_dim,
        "cases": details,
        "task_failures": len(report.failures),
    }


def print_table(summary: dict[str, Any]) -> None:
    print("=" * 62)
    print("考研数学教练 · 30 题离线评测（6 维度 × 5 题）")
    print("=" * 62)
    for key in ("D1", "D2", "D3", "D4", "D5", "D6"):
        bucket = summary["dimensions"].get(key)
        if not bucket:
            continue
        mark = "✓" if bucket["passed"] == bucket["total"] else "✗"
        print(f"  {mark} {key} {bucket['title']}：{bucket['passed']}/{bucket['total']}")
        for failure in bucket["failures"]:
            print(f"      - {failure}")
    print("-" * 62)
    print(f"  合计：{summary['total_passed']}/{summary['total']} 条用例全部断言通过")
    if summary["task_failures"]:
        print(f"  ⚠ 任务异常（runner 侧）：{summary['task_failures']} 条")
    print("=" * 62)


async def _run(mode: str, out: str | None, approve: bool) -> int:
    # ⚠️ 评测期间把日志压到 WARNING：裁剪明细那些 INFO 行会淹掉报表，
    #    而报表是这个命令唯一的输出。
    with contextlib.suppress(Exception):
        configure_logging(level=logging.WARNING)
    cases = load_cases()
    dataset = build_dataset(cases, mode=mode)

    if mode == "deterministic":

        async def task(case: EvalCase) -> EvalOutput:
            return await run_case_deterministic(case)

    else:

        async def task(case: EvalCase) -> EvalOutput:
            return await run_case_live(case, approve=approve)

    report = await dataset.evaluate(
        task, name=f"math-coach-30-{mode}", progress=False, max_concurrency=2
    )
    summary = summarize(report, cases)
    summary["mode"] = mode
    print_table(summary)

    if out:
        Path(out).write_text(
            json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        print(f"报告已写入：{out}")
    if mode == "live":
        reports = Path(__file__).with_name("reports")
        reports.mkdir(exist_ok=True)
        stamp = now_iso().replace(":", "-")
        target = reports / f"live-{stamp}.json"
        target.write_text(
            json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        print(f"live 报告已写入：{target}")
    return 0 if summary["total_passed"] == summary["total"] else 1


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="考研数学教练离线评测")
    ap.add_argument("--mode", choices=("deterministic", "live"), default="deterministic")
    ap.add_argument("--out", default=None, help="把汇总报告写成 JSON")
    ap.add_argument(
        "--approve",
        action="store_true",
        help=(
            "live 模式下**用例没写** expect.approval 时的兜底（默认拒绝）。"
            "写了期望的用例一律按自己的期望走 —— 与 deterministic 同口径"
        ),
    )
    args = ap.parse_args(argv)
    return asyncio.run(_run(args.mode, args.out, args.approve))


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

__all__ = [
    "EvalCase",
    "build_dataset",
    "load_cases",
    "main",
    "run_case_deterministic",
    "run_case_live",
    "summarize",
]
