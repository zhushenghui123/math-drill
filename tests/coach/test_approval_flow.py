"""决断层端到端：`probe_write` 全链路 + 审批端点契约。

# 这个文件验的是"副作用真的被拦住了"

不是"某个函数被调用了"。所以每一条的判据都是**磁盘上有没有那个文件**、
**`run_events` 里有没有那条 `tool_started`** —— 这两件事都不能靠读代码推断，
必须真跑一遍。

# 为什么不用真进程

`test_api.py` 用真 uvicorn 是为了 SSE 的端到端（TestClient 在 py3.14 有 teardown 竞态）。
这里要验的是**闸门**：一次 loop 里审批怎么拦、端点怎么回应。用
`run_loop` + `MockTransport` 跑在进程内，能精确控制"审批挂起时外部做什么动作"，
而且比起子进程快两个数量级。端点契约部分用 `httpx.ASGITransport`，
Origin 与 `Depends` 的执行顺序在 ASGI 层就成立（实测过 422 vs 403）。
"""

from __future__ import annotations

import asyncio
import contextlib
import json

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from coach import loop as loop_mod
from coach.api import AppState, create_app
from coach.events import ActiveRunBuffer, EventBus, EventLog
from coach.loop import LoopConfig, LoopDeps, run_loop
from coach.models import (
    Approval,
    Attempt,
    Base,
    Message,
    Run,
    RunEvent,
    Session,
    install_pragmas,
    new_id,
    now_iso,
)
from coach.probe_tools import ProbeWriteArgs, make_probe_write
from coach.run_manager import RunManager
from coach.tools import (
    EchoArgs,
    ToolRegistry,
    ToolResult,
    ToolSpec,
    default_registry,
    execute_tool,
    hard_guard,
    validate_tool_call,
)


# ============================================================
# 上游假 SSE
# ============================================================


def sse(*frames: dict) -> bytes:
    return "".join(f"data: {json.dumps(f, ensure_ascii=False)}\n\n" for f in frames).encode()


def text_frames(*parts: str) -> bytes:
    fs = [{"choices": [{"delta": {"content": p}}]} for p in parts]
    fs.append({"choices": [{"finish_reason": "stop", "delta": {}}]})
    return sse(*fs)


def tool_frames(call_id: str, name: str, args: str) -> bytes:
    """工具调用分片下发（真实协议就是这样）。"""
    half = len(args) // 2 or 1
    return sse(
        {
            "choices": [
                {
                    "delta": {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": call_id,
                                "function": {"name": name, "arguments": args[:half]},
                            }
                        ]
                    }
                }
            ]
        },
        {
            "choices": [
                {
                    "delta": {
                        "tool_calls": [
                            {"index": 0, "function": {"arguments": args[half:]}}
                        ]
                    }
                }
            ]
        },
        {"choices": [{"finish_reason": "tool_calls", "delta": {}}]},
    )


def upstream(*bodies: bytes):
    """依次返回这些响应体；用尽后一直返回最后一个。"""
    seq = list(bodies)
    state = {"i": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        i = state["i"]
        state["i"] = i + 1
        return httpx.Response(200, content=seq[min(i, len(seq) - 1)])

    return handler


# ============================================================
# 夹具
# ============================================================


@pytest.fixture
async def env(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'appr.db'}")
    install_pragmas(engine)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    bus = EventBus()
    log = EventLog(maker, bus)
    buf = ActiveRunBuffer()
    mgr = RunManager(maker, bus, log, buf)

    root = tmp_path / "probe_root"
    root.mkdir()
    spec, impl = make_probe_write(root)
    reg = default_registry()
    reg.register(spec, impl)

    sid = new_id("sess")
    async with maker() as s:
        s.add(
            Session(id=sid, user_id="owner", title="t", created_at=now_iso(), updated_at=now_iso())
        )
        await s.commit()
    try:
        yield {
            "maker": maker,
            "bus": bus,
            "log": log,
            "buf": buf,
            "mgr": mgr,
            "sid": sid,
            "registry": reg,
            "root": root,
            "tmp": tmp_path,
        }
    finally:
        await engine.dispose()


# ============================================================
# 观察工具
# ============================================================


async def _events(env, rid: str) -> list[RunEvent]:
    async with env["maker"]() as s:
        return list(
            (
                await s.execute(
                    select(RunEvent).where(RunEvent.run_id == rid).order_by(RunEvent.seq)
                )
            )
            .scalars()
            .all()
        )


async def _types(env, rid: str) -> list[str]:
    return [e.type for e in await _events(env, rid)]


async def _event_data(env, rid: str, type_: str) -> list[dict]:
    out = []
    for e in await _events(env, rid):
        if e.type == type_:
            out.append(json.loads(e.data_json))
    return out


async def _approval_rows(env, rid: str) -> list[Approval]:
    async with env["maker"]() as s:
        return list(
            (await s.execute(select(Approval).where(Approval.run_id == rid))).scalars().all()
        )


async def _run_status(env, rid: str) -> str | None:
    async with env["maker"]() as s:
        return (await s.execute(select(Run.status).where(Run.id == rid))).scalar_one_or_none()


async def _finish_reason(env, rid: str) -> str | None:
    async with env["maker"]() as s:
        return (
            await s.execute(select(Run.finish_reason).where(Run.id == rid))
        ).scalar_one_or_none()


async def _wait_pending(env, rid: str, timeout: float = 6.0) -> str:
    """等这条 Run 上出现一条待决审批，返回 aid。"""
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        async with env["maker"]() as s:
            aid = (
                await s.execute(
                    select(Approval.id).where(
                        Approval.run_id == rid, Approval.outcome.is_(None)
                    )
                )
            ).scalar_one_or_none()
        if aid is not None:
            return aid
        await asyncio.sleep(0.02)
    raise AssertionError(f"{timeout}s 内没有出现待决审批（Run {rid}）")


async def _tool_metas(env, rid: str) -> list[dict]:
    async with env["maker"]() as s:
        rows = (
            await s.execute(
                select(Message)
                .where(Message.session_id == env["sid"], Message.run_id == rid)
                .order_by(Message.seq)
            )
        ).scalars().all()
    return [
        json.loads(m.meta_json)
        for m in rows
        if m.role == "tool" and m.meta_json is not None
    ]


async def _drive(
    env,
    handler,
    script=None,
    *,
    config: LoopConfig | None = None,
    timeout: float = 20.0,
):
    """跑一次完整 loop；`script(handle)` 与它**并发**执行，用来当"外部动作"。"""
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    deps = LoopDeps(
        manager=env["mgr"],
        log=env["log"],
        buffer=env["buf"],
        registry=env["registry"],
        client=client,
        url="http://up/v1/chat/completions",
        headers={},
        config=config or LoopConfig(),
    )
    h = await env["mgr"].create_run(env["sid"], "把结果写到文件里")
    task = asyncio.create_task(run_loop(deps, h.run_id, env["sid"], h.token))
    try:
        if script is not None:
            await script(h)
        outcome = await asyncio.wait_for(task, timeout)
    finally:
        if not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        await client.aclose()
    return outcome, h


PROBE_ARGS = json.dumps({"path": "out.txt", "text": "hello"}, ensure_ascii=False)


def _probe_upstream(args: str = PROBE_ARGS):
    return upstream(tool_frames("call_1", "probe_write", args), text_frames("好了"))


# ============================================================
# V1：批准前文件不存在 → 批准后出现
# ============================================================


async def test_v1_allow_writes_only_after_approval(env):
    """**V1**：批准**之前** sentinel 不存在，批准**之后**出现。

    这是整个决断层唯一真正的验收标准 —— 其它都只是它的组成部分。
    """
    seen_before: list[bool] = []

    async def script(h):
        aid = await _wait_pending(env, h.run_id)
        seen_before.append((env["root"] / "out.txt").exists())
        await env["mgr"].resolve_approval(
            run_id=h.run_id, approval_id=aid, outcome="allowed-once"
        )

    outcome, h = await _drive(env, _probe_upstream(), script)

    assert seen_before == [False], "审批还没放行，文件就已经在了 —— 闸门是漏的"
    assert (env["root"] / "out.txt").read_text() == "hello"
    assert outcome.status == "completed"
    assert await _run_status(env, h.run_id) == "completed"

    # 事件序列：requested 必须在 started **之前**
    types = await _types(env, h.run_id)
    assert "approval_requested" in types
    assert types.index("approval_requested") < types.index("tool_started")
    resolved = await _event_data(env, h.run_id, "approval_resolved")
    assert [d["outcome"] for d in resolved] == ["allowed-once"]

    # 已决状态进 messages.meta —— 刷新后仍能渲染"是谁批准的"
    metas = await _tool_metas(env, h.run_id)
    assert metas and metas[0]["approval"] == "allowed-once"

    # 审批行与事件不分裂
    rows = await _approval_rows(env, h.run_id)
    assert [(r.outcome, r.resolved_at is not None) for r in rows] == [("allowed-once", True)]


# ============================================================
# V2：拒绝路径
# ============================================================


async def test_v2_reject_does_not_run_the_tool(env):
    """**V2**：拒绝 ⇒ 文件不存在 + **无 `tool_started`** + tool 消息含"用户拒绝"。

    `tool_started` 这一条尤其重要：崩溃判定表的唯一依据就是它
    （有 started 无 finished ⇒ "可能已执行，请检查副作用"）。
    一次被拒绝的调用若留下 `tool_started`，恢复时会让人去翻一个从没被碰过的文件。
    """

    async def script(h):
        aid = await _wait_pending(env, h.run_id)
        await env["mgr"].resolve_approval(
            run_id=h.run_id, approval_id=aid, outcome="rejected"
        )

    outcome, h = await _drive(env, _probe_upstream(), script)

    assert not (env["root"] / "out.txt").exists(), "拒绝了但还是写了文件"
    types = await _types(env, h.run_id)
    assert "tool_started" not in types, f"拒绝路径留下了 tool_started：{types}"
    assert "tool_finished" in types, "拒绝也要有一条 finished（前端要据此画卡片）"

    finished = (await _event_data(env, h.run_id, "tool_finished"))[0]
    assert finished["started"] is False
    assert finished["ok"] is False
    # 前端要"找不到 draft 条目就追加一条"就必须有参数
    assert finished["arguments"] == PROBE_ARGS

    # 拒绝是**用户的回答**，不是取消：Run 继续走完这一轮
    assert outcome.status == "completed"
    metas = await _tool_metas(env, h.run_id)
    assert metas and metas[0]["approval"] == "rejected"

    async with env["maker"]() as s:
        tool_msg = (
            await s.execute(
                select(Message).where(Message.session_id == env["sid"], Message.role == "tool")
            )
        ).scalars().first()
    assert "用户拒绝" in tool_msg.payload_json


# ============================================================
# V4：挂起时点停止
# ============================================================


async def test_v4_cancel_while_waiting_converges_and_unlocks(env):
    """**V4**：`waiting_approval` 下点停止 ⇒ 收敛 `cancelled`，且会话立刻能新建 Run。"""

    async def script(h):
        await _wait_pending(env, h.run_id)
        await env["mgr"].cancel(h.run_id, "user_cancelled")

    outcome, h = await _drive(env, _probe_upstream(), script)

    assert outcome.status == "cancelled"
    assert await _run_status(env, h.run_id) == "cancelled"
    assert await _finish_reason(env, h.run_id) == "user_cancelled"
    assert not (env["root"] / "out.txt").exists()

    # 审批被结算成 cancelled（不是留 NULL，也不是 unavailable）
    rows = await _approval_rows(env, h.run_id)
    assert [r.outcome for r in rows] == ["cancelled"]
    # 而且**有**那条 approval_resolved —— 事件对必须闭合
    resolved = await _event_data(env, h.run_id, "approval_resolved")
    assert [d["outcome"] for d in resolved] == ["cancelled"]

    # 会话没被锁死
    h2 = await env["mgr"].create_run(env["sid"], "再来一次")
    assert h2.run_id


# ============================================================
# V6：两条审计 fail-closed
# ============================================================


async def test_v6a_request_approval_write_failure_never_runs(env, monkeypatch):
    """**V6①**：`approval_requested` 写失败 ⇒ 不执行 + Run `failed/approval_unavailable`。"""
    real = env["log"].append_in

    async def boom(session, run_id, type_, data=None, *, seq):
        if type_ == "approval_requested":
            raise RuntimeError("模拟审计写失败")
        return await real(session, run_id, type_, data, seq=seq)

    monkeypatch.setattr(env["log"], "append_in", boom)

    outcome, h = await _drive(env, _probe_upstream(), None)

    assert not (env["root"] / "out.txt").exists(), "审计写不进去却还是执行了"
    assert outcome.status == "failed"
    assert outcome.reason == "approval_unavailable"
    assert await _finish_reason(env, h.run_id) == "approval_unavailable"
    assert "tool_started" not in await _types(env, h.run_id)

    # 有一条可追溯的 attempt（不是"没有任何说明的断线"）
    async with env["maker"]() as s:
        cats = (await s.execute(select(Attempt.category))).scalars().all()
    assert "approval_unavailable" in cats

    # 会话没锁死
    h2 = await env["mgr"].create_run(env["sid"], "再来")
    assert h2.run_id


async def test_v6b_resolve_write_failure_keeps_table_and_events_in_sync(env, monkeypatch):
    """**V6②**：人点了批准、`approval_resolved` 写失败 ⇒ 依然不执行。

    判据里 **`approvals.outcome == "unavailable"`** 这一条不能省。
    少了它会得到一个"绿但没验到东西"的测试：`resolve_approval` 的失败分支
    会以 `unavailable` 唤醒 Future，于是"文件不存在 + Run failed + 会话不锁死"
    三条**全部成立** —— 即使 `approvals` 表已经地被写成了 `allowed-once`
    （那正是"表与事件分裂"的现场）。
    """
    real = env["log"].append_in

    async def boom(session, run_id, type_, data=None, *, seq):
        if type_ == "approval_resolved":
            raise RuntimeError("模拟审批结果审计写失败")
        return await real(session, run_id, type_, data, seq=seq)

    async def script(h):
        aid = await _wait_pending(env, h.run_id)
        with contextlib.suppress(Exception):
            await env["mgr"].resolve_approval(
                run_id=h.run_id, approval_id=aid, outcome="allowed-once"
            )

    monkeypatch.setattr(env["log"], "append_in", boom)
    outcome, h = await _drive(env, _probe_upstream(), script)

    assert not (env["root"] / "out.txt").exists()
    assert outcome.status == "failed"
    assert outcome.reason == "approval_unavailable"

    rows = await _approval_rows(env, h.run_id)
    assert [r.outcome for r in rows] == ["unavailable"], (
        f"表与事件分裂了：approvals={[r.outcome for r in rows]}，"
        "而 approval_resolved 事件一条都没写成"
    )
    assert "approval_resolved" not in await _types(env, h.run_id)
    assert "tool_started" not in await _types(env, h.run_id)


# ============================================================
# V10b：允许与停止同时成立
# ============================================================


async def test_v10b_allow_and_cancel_together_never_spawns(env, monkeypatch):
    """**V10b**：`allowed-once` 已提交 **且** `token.cancelled` ⇒ 绝不 spawn。

    ## 这个交错是"构造"出来的，不是碰运气

    真实的窗口是"用户点批准的同时点了停止"，微秒级，gather 追不到。
    所以这里在 `_await_approval` **返回之后**、闸门判定**之前**把 token 置位 ——
    这精确复刻了那条判据要处理的输入状态。

    ⚠️ 被测的逻辑（`if token.cancelled: return stop="cancelled"`）**没有**被替换，
    替换的只是"结果什么时候到达"。
    """
    real_await = loop_mod._await_approval

    async def await_then_cancel(deps, run_id, req, token):
        out = await real_await(deps, run_id, req, token)
        token.cancel("user_cancelled")
        return out

    async def script(h):
        aid = await _wait_pending(env, h.run_id)
        await env["mgr"].resolve_approval(
            run_id=h.run_id, approval_id=aid, outcome="allowed-once"
        )

    monkeypatch.setattr(loop_mod, "_await_approval", await_then_cancel)
    outcome, h = await _drive(env, _probe_upstream(), script)

    assert not (env["root"] / "out.txt").exists(), "Run 已取消，工具却还是跑了"
    assert "tool_started" not in await _types(env, h.run_id)
    assert outcome.status == "cancelled"
    # 表里是 allowed-once —— 这是 V10b 明确**允许**的终局（用户确实批准了），
    # 真正的不变量是"没有 tool_started"。
    rows = await _approval_rows(env, h.run_id)
    assert [r.outcome for r in rows] == ["allowed-once"]


# ============================================================
# V15 / V16 / V17：护栏、合并入口、校验失败
# ============================================================


async def test_v15_guard_blocks_before_approval(env):
    """**V15**：越出 root ⇒ **连审批都不会发起**。

    ⚠️ 判据是"没有 `approval_requested`"，不是"批准了也不跑" ——
    `hard_guard` 在 `approve` **之前**，用户根本不会被问到。第一版规划里
    写的是后者，那是自相矛盾的（`hard_guard` 在审批之前，哪来的"点批准"）。
    """
    outcome, h = await _drive(
        env, _probe_upstream(json.dumps({"path": "../escaped.txt", "text": "x"})), None
    )

    types = await _types(env, h.run_id)
    assert "approval_requested" not in types, "越界的调用不该进入审批"
    assert "tool_started" not in types
    assert not (env["tmp"] / "escaped.txt").exists(), "越界写成功了"
    assert outcome.status == "completed"  # 模型正常收尾（它收到"被拒绝"的结果）

    finished = (await _event_data(env, h.run_id, "tool_finished"))[0]
    assert finished["started"] is False
    assert finished["ok"] is False


async def test_v15b_absolute_path_also_blocked(env):
    outcome, h = await _drive(
        env, _probe_upstream(json.dumps({"path": "/etc/passwd", "text": "x"})), None
    )
    assert "approval_requested" not in await _types(env, h.run_id)
    assert outcome.status == "completed"


async def test_v16_execute_tool_refuses_dangerous_fast_path(env):
    """**V16**：`execute_tool` 是"无审批的安全捷径"，不许跑 dangerous 工具。

    只要它还愿意跑探针，全项目就存在一条绕过审批的静默路径 ——
    不报错、不告警，只在某天有人图方便时被用上。
    """
    r = await execute_tool(env["registry"], "probe_write", PROBE_ARGS)
    assert r.ok is False
    assert "需要人工审批" in r.content
    assert not (env["root"] / "out.txt").exists()

    # 正向控制：非 dangerous 的工具照常能走这个入口
    r2 = await execute_tool(env["registry"], "echo", '{"text": "喂"}')
    assert r2.ok is True and r2.content == "喂"


async def test_v17_validation_failure_has_no_tool_started(env):
    """**V17**：参数校验失败 ⇒ 无 `tool_started`，但有 `tool_finished(started=false)`。"""
    outcome, h = await _drive(
        env, _probe_upstream(json.dumps({"path": 123, "text": "x"})), None
    )
    types = await _types(env, h.run_id)
    assert "approval_requested" not in types
    assert "tool_started" not in types, "参数错的调用留下了 tool_started —— 崩溃判定会误报"
    assert "tool_finished" in types
    finished = (await _event_data(env, h.run_id, "tool_finished"))[0]
    assert finished["started"] is False
    assert finished["arguments"] == json.dumps({"path": 123, "text": "x"})
    assert outcome.status == "completed"


# ============================================================
# V20 / V21：审批超时
# ============================================================


async def test_v20_timeout_settles_approval_and_fails_run(env):
    """**V20**：没人点 + 超时 ⇒ 有 `approval_resolved(unavailable)`、Run failed。

    转红点是**事件**那一条，不是"表里留 NULL"（`converge_run_in` 会按
    `_VOID_APPROVAL_OUTCOME["failed"]` 把行写成 `unavailable`，所以只断言表
    是抓不到"少结算一次"的）。
    """
    outcome, h = await _drive(
        env, _probe_upstream(), None, config=LoopConfig(approval_timeout=0.2)
    )

    assert outcome.status == "failed"
    assert outcome.reason == "approval_unavailable"
    resolved = await _event_data(env, h.run_id, "approval_resolved")
    assert [d["outcome"] for d in resolved] == ["unavailable"]
    rows = await _approval_rows(env, h.run_id)
    assert [r.outcome for r in rows] == ["unavailable"]
    assert not (env["root"] / "out.txt").exists()


async def test_v21_cancel_wins_over_timeout(env):
    """**V21**：配了超时之后，用户点停止仍然是"用户停的"。

    ## 这条盯的是 `done()` 陷阱

    `_await_approval` 的 `finally` 会对 waiter 调 `cancel()` + `await`，
    而**被取消的任务 `done()` 也是 `True`**（实测 `done=True cancelled=True`）。
    判据若不排除 `cancelled()`，用户一点停止就会被判成"审批超时"，
    Run 变成 `failed/approval_unavailable`（"系统坏了"）而不是
    `cancelled/user_cancelled`（"你自己停的"）。
    """

    async def script(h):
        await _wait_pending(env, h.run_id)
        await env["mgr"].cancel(h.run_id, "user_cancelled")

    outcome, h = await _drive(
        env, _probe_upstream(), script, config=LoopConfig(approval_timeout=5.0)
    )

    assert outcome.status == "cancelled", (
        f"点停止被判成了 {outcome.status}/{outcome.reason} —— done() 陷阱又回来了"
    )
    assert await _finish_reason(env, h.run_id) == "user_cancelled"
    resolved = await _event_data(env, h.run_id, "approval_resolved")
    assert [d["outcome"] for d in resolved] == ["cancelled"], (
        "点停止却写成了审批超时"
    )


# ============================================================
# V18 / V19：注册路径
# ============================================================


async def test_v18_empty_registry_is_not_replaced(tmp_path):
    """**V18**：显式传空 registry ⇒ 就是空的，不许被换成默认的 echo+slow。

    `ToolRegistry` 定义了 `__len__`，所以空实例是**假值**。
    `registry or default_registry()` 会把"我只要 probe_write，别的都不要"
    这个**合法诉求**静默改成"我要 echo + slow"，而且不报错。
    """
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'v18.db'}")
    install_pragmas(engine)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    bus = EventBus()
    log = EventLog(maker, bus)
    buf = ActiveRunBuffer()
    mgr = RunManager(maker, bus, log, buf)
    try:
        empty = ToolRegistry()
        st = AppState(maker, bus, log, buf, mgr, registry=empty)
        assert st.registry is empty, "传进来的空 registry 被换成默认的了"
        assert st.registry.names() == []
    finally:
        await engine.dispose()


def test_v19_probe_not_in_default_registry():
    """**V19**：探针不许悄悄出现在默认工具集里。"""
    names = default_registry().names()
    assert "probe_write" not in names, names
    assert names == ["echo", "slow"]


# ============================================================
# 审批端点契约
# ============================================================


@pytest.fixture
async def api(env):
    st = AppState(
        env["maker"],
        env["bus"],
        env["log"],
        env["buf"],
        env["mgr"],
        registry=env["registry"],
    )
    app = create_app(st)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8770") as c:
        yield c


async def _pending_for(env, api, *, call_id: str = "c1") -> tuple[str, str]:
    h = await env["mgr"].create_run(env["sid"], "写文件")
    req = await env["mgr"].request_approval(
        run_id=h.run_id,
        call_id=call_id,
        tool_name="probe_write",
        args_json=PROBE_ARGS,
        reason="r",
        turn=1,
    )
    return h.run_id, req.approval_id


async def test_endpoint_allow_returns_202(env, api):
    rid, aid = await _pending_for(env, api)
    r = await api.post(f"/api/runs/{rid}/approvals/{aid}", json={"decision": "allow"})
    assert r.status_code == 202, r.text
    assert r.json() == {"approval_id": aid, "outcome": "allowed-once"}
    assert [x.outcome for x in await _approval_rows(env, rid)] == ["allowed-once"]
    await env["mgr"].finish(rid, "completed", "ok")


async def test_endpoint_deny_returns_202_rejected(env, api):
    rid, aid = await _pending_for(env, api)
    r = await api.post(f"/api/runs/{rid}/approvals/{aid}", json={"decision": "deny"})
    assert r.status_code == 202, r.text
    assert r.json()["outcome"] == "rejected"
    await env["mgr"].finish(rid, "completed", "ok")


async def test_endpoint_404_for_unknown_and_for_foreign_aid(env, api):
    """**404 同体同文**：`aid` 不存在，与 `aid` 属于别的 Run，前端看到的一样。

    区分了就成了"这个 aid 存在吗"的探测口，而这张表里全是"谁要执行什么"。
    """
    rid, _aid = await _pending_for(env, api)
    r1 = await api.post(
        f"/api/runs/{rid}/approvals/appr_does_not_exist", json={"decision": "allow"}
    )
    assert r1.status_code == 404
    assert r1.json() == {"detail": "审批不存在"}

    other = await env["mgr"].create_run(
        await _second_session(env), "另一个会话"
    )
    r2 = await api.post(
        f"/api/runs/{other.run_id}/approvals/{_aid}", json={"decision": "allow"}
    )
    assert r2.status_code == 404
    assert r2.json() == r1.json(), "两种情况 body 不同 —— 成了 aid 探测口"

    await env["mgr"].finish(rid, "completed", "ok")
    await env["mgr"].finish(other.run_id, "completed", "ok")


async def _second_session(env) -> str:
    sid = new_id("sess")
    async with env["maker"]() as s:
        s.add(
            Session(id=sid, user_id="owner", title="t2", created_at=now_iso(), updated_at=now_iso())
        )
        await s.commit()
    return sid


async def test_endpoint_409_already_resolved(env, api):
    rid, aid = await _pending_for(env, api)
    first = await api.post(f"/api/runs/{rid}/approvals/{aid}", json={"decision": "allow"})
    assert first.status_code == 202
    second = await api.post(f"/api/runs/{rid}/approvals/{aid}", json={"decision": "allow"})
    assert second.status_code == 409, second.text
    body = second.json()
    assert body["code"] == "already_resolved"
    assert set(body) == {"detail", "active_run_id", "code"}
    await env["mgr"].finish(rid, "completed", "ok")


async def test_endpoint_409_approval_voided(env, api):
    """Run 收敛把审批作废之后，晚到的批准拿到 `approval_voided`。

    与 `already_resolved` 的区别对用户有意义：
    "这轮已经结束了" ≠ "你已经点过了"。
    """
    rid, aid = await _pending_for(env, api)
    await env["mgr"].finish(rid, "cancelled", "user_cancelled")
    r = await api.post(f"/api/runs/{rid}/approvals/{aid}", json={"decision": "allow"})
    assert r.status_code == 409, r.text
    assert r.json()["code"] == "approval_voided"


async def test_endpoint_409_run_not_waiting(env, api):
    """非法组合：Run 已终态而审批仍待决 ⇒ `run_not_waiting`。

    正常路径构造不出来（`converge_run_in` 同事务会作废审批），所以用裸 SQL。
    """
    from sqlalchemy import update

    rid, aid = await _pending_for(env, api)
    async with env["maker"]() as s:
        await s.execute(
            update(Run)
            .where(Run.id == rid)
            .values(status="cancelled", finished_at=now_iso(), finish_reason="manual")
        )
        await s.commit()
    r = await api.post(f"/api/runs/{rid}/approvals/{aid}", json={"decision": "allow"})
    assert r.status_code == 409, r.text
    assert r.json()["code"] == "run_not_waiting"


async def test_endpoint_403_for_evil_origin(env, api):
    """恶意 Origin + **坏 body** ⇒ 403，不是 422。

    422 说明请求体校验先跑了 —— 那这个端点就成了"body 结构对不对"的探测口。
    """
    rid, aid = await _pending_for(env, api)
    r = await api.post(
        f"/api/runs/{rid}/approvals/{aid}",
        content=json.dumps({"bogus": 1}),
        headers={"content-type": "application/json", "origin": "http://evil.example"},
    )
    assert r.status_code == 403, r.text
    await env["mgr"].finish(rid, "completed", "ok")


async def test_endpoint_403_for_null_origin(env, api):
    """`Origin: null`（沙箱 iframe / file://）必须拒，不能当"没有 Origin"放行。"""
    rid, aid = await _pending_for(env, api)
    r = await api.post(
        f"/api/runs/{rid}/approvals/{aid}",
        json={"decision": "allow"},
        headers={"origin": "null"},
    )
    assert r.status_code == 403, r.text
    assert [x.outcome for x in await _approval_rows(env, rid)] == [None]
    await env["mgr"].finish(rid, "completed", "ok")


async def test_endpoint_allows_loopback_origin_any_port(env, api):
    """loopback 的任意端口都放行 —— 前端 dev server 是 5173，不是后端端口。"""
    rid, aid = await _pending_for(env, api)
    r = await api.post(
        f"/api/runs/{rid}/approvals/{aid}",
        json={"decision": "allow"},
        headers={"origin": "http://localhost:5173"},
    )
    assert r.status_code == 202, r.text
    await env["mgr"].finish(rid, "completed", "ok")


@pytest.mark.parametrize(
    "origin",
    [
        "http://127.0.0.1.evil.com",
        "http://localhost@evil.com",
        "http://evil.com#@localhost",
        "https://127.0.0.1:8770",
        "http://127.0.0.1:8770/path",
    ],
)
async def test_endpoint_rejects_deceptive_origins(env, api, origin):
    rid, aid = await _pending_for(env, api)
    r = await api.post(
        f"/api/runs/{rid}/approvals/{aid}", json={"decision": "allow"}, headers={"origin": origin}
    )
    assert r.status_code == 403, f"{origin} 被放行了"
    await env["mgr"].finish(rid, "completed", "ok")


async def test_endpoint_422_for_bad_decision(env, api):
    """`decision` 拼错必须 422，不能被当成 deny 静默处理 —— 用户会以为批准了。"""
    rid, aid = await _pending_for(env, api)
    r = await api.post(f"/api/runs/{rid}/approvals/{aid}", json={"decision": "alllow"})
    assert r.status_code == 422, r.text
    assert [x.outcome for x in await _approval_rows(env, rid)] == [None]
    await env["mgr"].finish(rid, "completed", "ok")


# ============================================================
# hard_guard / execute_tool 的单元层
# ============================================================


def test_guard_abstains_when_tool_has_none():
    reg = default_registry()
    checked = validate_tool_call(reg, "echo", '{"text": "a"}')
    assert hard_guard(checked) is None


async def test_probe_guard_reports_missing_root(tmp_path, monkeypatch):
    """`V2_PROBE_ROOT` 没配 ⇒ 每次调用都 fail-closed，**不猜默认路径**。

    猜出来的路径会在某台机器上恰好存在，然后"拒绝后文件不存在"变成假绿。
    """
    monkeypatch.delenv("V2_PROBE_ROOT", raising=False)
    spec, impl = make_probe_write()
    assert spec.guard is not None
    assert spec.guard(ProbeWriteArgs(path="a.txt", text="x")) is not None
    r = await impl(ProbeWriteArgs(path="a.txt", text="x"))
    assert r.ok is False
    assert "未配置" in r.content


async def test_probe_does_not_create_missing_parent(env):
    """父目录不存在 ⇒ `ok=False`，**不 mkdir -p**。

    替你创建目录是审批圈不住的动作：用户批准的是"写这个文件"，
    不是"顺便在工作区里建一棵树"。
    """
    spec = env["registry"].get("probe_write")
    assert spec is not None
    _s, impl = spec
    r = await impl(ProbeWriteArgs(path="nope/deep/a.txt", text="x"))
    assert r.ok is False
    assert "父目录不存在" in r.content
    assert not (env["root"] / "nope").exists()


async def test_probe_reports_overwrite(env):
    _s, impl = env["registry"].get("probe_write")
    await impl(ProbeWriteArgs(path="dup.txt", text="abc"))
    r = await impl(ProbeWriteArgs(path="dup.txt", text="de"))
    assert r.ok is True
    assert "覆盖" in r.content
    assert (env["root"] / "dup.txt").read_text() == "de"


async def test_guard_rejects_symlink_escape(env):
    """符号链接逃逸：`root/link -> /tmp/shared` 时 `root/link/x` 的 resolve 在 root 外。"""
    outside = env["tmp"] / "outside"
    outside.mkdir()
    link = env["root"] / "link"
    try:
        link.symlink_to(outside)
    except (OSError, NotImplementedError):
        pytest.skip("本文件系统不支持符号链接")

    _s, impl = env["registry"].get("probe_write")
    from coach.probe_tools import make_probe_write as _mk

    spec2, _impl2 = _mk(env["root"])
    args = ProbeWriteArgs(path="link/x.txt", text="x")
    assert spec2.guard is not None
    assert spec2.guard(args) is not None, "符号链接逃逸没被拦住"
    assert not (outside / "x.txt").exists()


def test_echo_spec_has_no_guard_and_is_not_dangerous():
    """正向控制：`echo` 既不 dangerous 也没有 guard —— 别把闸门套到无害工具上。"""
    spec = ToolSpec(name="x", description="d", args_model=EchoArgs)
    assert spec.guard is None
    assert spec.dangerous is False
    assert isinstance(ToolResult(content=""), ToolResult)


# ============================================================
# fail-closed #3：tool_started 写失败
# ============================================================


async def test_tool_started_write_failure_never_spawns(env, monkeypatch):
    """**fail-closed #3**：`tool_started` 写不进去 ⇒ 不 spawn，Run `failed`。

    为什么不能"反正走到这了"直接跑：那样崩溃后就无法区分
    "确定没跑"和"跑了没记"，而后者会诱导重复执行有副作用的操作。

    这里用**非 dangerous** 的 `slow`，因为它的路径不经过审批 ——
    于是 `tool_started` 那一步是唯一的闸门。
    """
    real = env["log"].append_in

    async def boom(session, run_id, type_, data=None, *, seq):
        if type_ == "tool_started":
            raise RuntimeError("模拟 tool_started 写失败")
        return await real(session, run_id, type_, data, seq=seq)

    monkeypatch.setattr(env["log"], "append_in", boom)
    outcome, h = await _drive(
        env,
        upstream(tool_frames("c1", "slow", '{"seconds": 0.05}'), text_frames("x")),
        None,
    )

    assert outcome.status == "failed"
    assert outcome.reason == "tool_audit_failed"
    types = await _types(env, h.run_id)
    assert "tool_started" not in types
    assert "tool_finished" not in types, "没记 started 却记了 finished"

    async with env["maker"]() as s:
        cats = (await s.execute(select(Attempt.category))).scalars().all()
    assert "tool_audit_failed" in cats


def test_stop_details_cover_every_stop_value():
    """`_STOP_DETAIL` 的键必须与 `DispatchOutcome.stop` 的取值一一对应。

    漏一格不会在导入时报错 —— 只会在走到那条路径时 `KeyError`，
    而那时代码正在处理另一个失败。用一条静态断言把它变成启动就红。
    """
    from coach.loop import _STOP_DETAIL

    assert set(_STOP_DETAIL) == {"approval_unavailable", "tool_audit_failed"}


# ============================================================
# V2_APPROVAL_TIMEOUT 的解析（main.py）
# ============================================================


def test_parse_approval_timeout_accepts_positive():
    from coach.main import parse_approval_timeout

    assert parse_approval_timeout(None) is None
    assert parse_approval_timeout("") is None
    assert parse_approval_timeout("   ") is None
    assert parse_approval_timeout("0.2") == 0.2
    assert parse_approval_timeout("30") == 30.0


@pytest.mark.parametrize("raw", ["0.2s", "abc", "0", "-1", "1,5"])
def test_parse_approval_timeout_rejects_garbage(raw):
    """非法值必须**启动即退出**，不能静默忽略。

    静默忽略的后果是相关测试变成 hang —— 而 hang 是最难归因的失败形态。
    """
    from coach.main import parse_approval_timeout

    with pytest.raises(SystemExit):
        parse_approval_timeout(raw)


# ============================================================
# P1-7b：**所有**写端点都要过 Origin 校验（不只是审批那一条）
# ============================================================


async def test_every_write_route_has_the_origin_dependency():
    """静态清单：每个 POST/PUT/PATCH/DELETE 路由都必须挂 `_check_origin`。

    ## 为什么要一条静态测试

    这不是"补一个漏掉的装饰器"就完了的事：`cancel` 这样的端点**没有 body**，
    属于浏览器可以**跨站直接发出去**的 simple request（CORS 不预检，
    只挡住"读响应"，不挡住这个 POST 生效）。漏一条就是一条真实的跨站写入口。

    靠人记会漏 —— 所以让测试盯着路由表。新加写端点忘了挂依赖，这里立刻红。
    """
    from fastapi.routing import APIRoute

    from coach.api import _check_origin, create_app
    from coach.events import ActiveRunBuffer, EventBus

    st = AppState(
        None,  # type: ignore[arg-type] — 这条测试不跑请求，只要路由表
        EventBus(),
        None,  # type: ignore[arg-type]
        ActiveRunBuffer(),
        None,  # type: ignore[arg-type]
    )
    app = create_app(st)

    missing: list[str] = []
    write_routes: list[str] = []
    for route in app.routes:
        if not isinstance(route, APIRoute):
            continue
        methods = set(route.methods) - {"HEAD", "OPTIONS"}
        if not (methods & {"POST", "PUT", "PATCH", "DELETE"}):
            continue
        write_routes.append(",".join(sorted(methods)) + " " + route.path)
        calls = [d.call for d in route.dependant.dependencies]
        if _check_origin not in calls:
            missing.append(f"{sorted(methods)} {route.path}")

    assert write_routes, "路由表里没找到任何写端点 —— 这条测试本身失效了"
    assert missing == [], (
        "这些写端点没有挂 Origin 守卫（跨站 simple request 能直接打到）：\n  - "
        + "\n  - ".join(missing)
    )


async def test_cancel_endpoint_rejects_evil_origin(env, api):
    """`POST /api/runs/{rid}/cancel` 恶意 Origin → 403（它连 body 都没有）。"""
    h = await env["mgr"].create_run(env["sid"], "x")
    r = await api.post(
        f"/api/runs/{h.run_id}/cancel", headers={"origin": "http://evil.example"}
    )
    assert r.status_code == 403, r.text
    assert not h.token.cancelled, "被拒的请求居然真的把 Run 取消了"
    await env["mgr"].finish(h.run_id, "cancelled", "test_cleanup")


async def test_cancel_endpoint_allows_no_origin_and_loopback(env, api):
    """反向控制：无 Origin（curl/服务端调用）与 loopback 都必须放行。

    没有这条，上面那条"403"可能只是因为端点本来就坏了。
    """
    h = await env["mgr"].create_run(env["sid"], "x")
    r = await api.post(f"/api/runs/{h.run_id}/cancel")  # 无 Origin
    assert r.status_code == 200, r.text
    assert h.token.cancelled
    await env["mgr"].finish(h.run_id, "cancelled", "test_cleanup")

    h2 = await env["mgr"].create_run(env["sid"], "x2")
    r2 = await api.post(
        f"/api/runs/{h2.run_id}/cancel", headers={"origin": "http://localhost:5173"}
    )
    assert r2.status_code == 200, r2.text
    await env["mgr"].finish(h2.run_id, "cancelled", "test_cleanup")


async def test_create_session_and_patch_reject_evil_origin(env, api):
    """会话的写端点（POST /api/sessions、PATCH、DELETE）同样被守卫。"""
    r = await api.post(
        "/api/sessions", json={"title": "x"}, headers={"origin": "http://evil.example"}
    )
    assert r.status_code == 403, r.text

    r = await api.patch(
        f"/api/sessions/{env['sid']}",
        json={"title": "x"},
        headers={"origin": "http://evil.example"},
    )
    assert r.status_code == 403, r.text

    r = await api.delete(
        f"/api/sessions/{env['sid']}", headers={"origin": "http://evil.example"}
    )
    assert r.status_code == 403, r.text

    # 会话还在（没被跨站删掉）
    async with env["maker"]() as s:
        from coach.models import Session as SessionRow

        assert (
            await s.execute(select(SessionRow).where(SessionRow.id == env["sid"]))
        ).scalar_one_or_none() is not None


async def test_create_run_endpoint_rejects_evil_origin(env, api):
    """`POST /api/sessions/{sid}/runs` 也不许被跨站调用（否则 attacker 能替你烧钱）。"""
    r = await api.post(
        f"/api/sessions/{env['sid']}/runs",
        json={"text": "hi"},
        headers={"origin": "http://evil.example"},
    )
    assert r.status_code == 403, r.text
    assert env["mgr"].active_count == 0
