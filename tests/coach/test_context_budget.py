"""上下文预算门控（配对锁 + 诚实降级 + DB 只读）。

## 三组判据

1. **原子组配对锁**：按组裁剪之后，`pairing_violations()` 必须为空 ——
   既没有孤立的 `tool` 消息，也没有缺结果的 `assistant(tool_calls)`。
   （按单条消息硬切会同时制造这两种，而它们只在**下一次 HTTP 请求**才炸，
   错误信息还指向跟你改的地方无关的位置。）
2. **诚实降级**：`context_window is None` 且没有显式预算 ⇒ **一条都不裁**。
   猜个 128000 会制造"假安全"（真窗口 32k 的模型上多塞一倍）。
3. **DB 只读**：裁剪只改这次请求的视图；`messages` 表一行不少。

token 计数器全部**注入确定性实现**（`len(text)//4+1`）—— 不依赖 tiktoken
词表首次下载，测试也不该为了测预算去等一个 BPE 文件。
"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from coach.context_budget import (
    DEFAULT_MAX_OUTPUT_TOKENS,
    group_messages,
    pairing_violations,
    trim_request_messages,
)
from coach.events import ActiveRunBuffer, EventBus, EventLog
from coach.loop import LoopConfig, LoopDeps, run_loop
from coach.models import (
    Base,
    Message,
    Session,
    install_pragmas,
    new_id,
    now_iso,
)
from coach.run_manager import RunManager
from coach.tools import default_registry


def fake_count(text: str) -> int:
    """确定性计数器：4 字符 ≈ 1 token（与 tiktoken 对英文的量级一致）。"""
    return max(1, len(text) // 4 + 1)


def call(call_id: str, name: str = "echo", arguments: str = "{}") -> dict[str, Any]:
    return {"id": call_id, "type": "function", "function": {"name": name, "arguments": arguments}}


# ============================================================
# ① 原子组
# ============================================================


def test_group_messages_basic_roles_are_one_group_each():
    msgs = [
        {"role": "user", "content": "q1"},
        {"role": "assistant", "content": "a1"},
        {"role": "user", "content": "q2"},
    ]
    groups = group_messages(msgs)
    assert [len(g) for g in groups] == [1, 1, 1]
    assert [g[0]["content"] for g in groups] == ["q1", "a1", "q2"]


def test_group_messages_keeps_assistant_tool_calls_with_its_tool_results():
    """★ `assistant(tool_calls)` + 它自己的 `tool` 消息 = **一个**原子组。"""
    msgs = [
        {"role": "user", "content": "q"},
        {"role": "assistant", "content": "", "tool_calls": [call("c1"), call("c2")]},
        {"role": "tool", "tool_call_id": "c1", "content": "r1"},
        {"role": "tool", "tool_call_id": "c2", "content": "r2"},
        {"role": "assistant", "content": "a"},
    ]
    groups = group_messages(msgs)
    assert [len(g) for g in groups] == [1, 3, 1]
    assert [m["role"] for m in groups[1]] == ["assistant", "tool", "tool"]


def test_group_messages_does_not_swallow_foreign_tool_messages():
    """孤儿 tool（id 不属于这个 assistant）不并进这一组。"""
    msgs = [
        {"role": "assistant", "content": "", "tool_calls": [call("c1")]},
        {"role": "tool", "tool_call_id": "c_other", "content": "r"},
        {"role": "user", "content": "q"},
    ]
    groups = group_messages(msgs)
    assert [len(g) for g in groups] == [1, 1, 1]


def test_pairing_violations_detects_both_orphan_kinds():
    orphan_tool = [
        {"role": "user", "content": "q"},
        {"role": "tool", "tool_call_id": "c1", "content": "r"},
    ]
    assert any("孤立" in p for p in pairing_violations(orphan_tool))

    missing_result = [
        {"role": "user", "content": "q"},
        {"role": "assistant", "content": "", "tool_calls": [call("c1")]},
        {"role": "user", "content": "q2"},
    ]
    assert any("缺结果" in p for p in pairing_violations(missing_result))

    ok = [
        {"role": "assistant", "content": "", "tool_calls": [call("c1")]},
        {"role": "tool", "tool_call_id": "c1", "content": "r"},
    ]
    assert pairing_violations(ok) == []


# ============================================================
# ② 诚实降级
# ============================================================


def test_unknown_context_window_means_no_trimming_at_all():
    """★ `context_window=None` ⇒ **不裁剪**（不猜默认窗口 = 不制造假安全）。"""
    msgs = [{"role": "user", "content": "很长的一段话 " * 200} for _ in range(5)]
    plan = trim_request_messages(msgs, count_tokens=fake_count)

    assert plan.trimmed is False
    assert plan.budget is None
    assert plan.messages == msgs
    assert plan.dropped_groups == 0


def test_explicit_override_triggers_trimming_without_a_window():
    msgs = [{"role": "user", "content": "x" * 400} for _ in range(5)]
    plan = trim_request_messages(
        msgs, budget_override=20, count_tokens=fake_count
    )
    assert plan.trimmed is True
    assert plan.budget == 20
    assert len(plan.messages) < len(msgs)


# ============================================================
# ③ 预算算得对
# ============================================================


def test_reserve_is_min_of_max_output_and_quarter_window():
    msgs = [{"role": "user", "content": "hi"}]
    # window=1000 → reserve = min(8192, 250) = 250；system+tools 为 0
    plan = trim_request_messages(
        msgs, context_window=1000, max_output=10_000, count_tokens=fake_count
    )
    assert plan.budget == 750

    # max_output 更小时用它
    plan2 = trim_request_messages(
        msgs, context_window=1000, max_output=100, count_tokens=fake_count
    )
    assert plan2.budget == 900

    # 没给 max_output 用默认值（8192 通常大于 window//4，所以取后者）
    plan3 = trim_request_messages(msgs, context_window=1000, count_tokens=fake_count)
    assert DEFAULT_MAX_OUTPUT_TOKENS == 8192
    assert plan3.budget == 750


def test_tools_schema_and_system_message_eat_into_the_budget():
    msgs = [
        {"role": "system", "content": "你是教练 " * 20},
        {"role": "user", "content": "q"},
    ]
    tools = [{"type": "function", "function": {"name": "x" * 40, "description": "y" * 400}}]
    with_tools = trim_request_messages(
        msgs, tools=tools, context_window=1000, count_tokens=fake_count
    )
    without = trim_request_messages(msgs, context_window=1000, count_tokens=fake_count)
    assert with_tools.budget is not None and without.budget is not None
    assert with_tools.budget < without.budget, "tools schema 没被算进预算"


def test_tool_call_arguments_are_counted():
    """`tool_calls` 的 arguments 往往比正文长 —— 漏算它预算就是假的。"""
    small = [
        {"role": "user", "content": "q"},
        {"role": "assistant", "content": "", "tool_calls": [call("c1")]},
        {"role": "tool", "tool_call_id": "c1", "content": "r"},
    ]
    big = [
        {"role": "user", "content": "q"},
        {"role": "assistant", "content": "", "tool_calls": [call("c1", "w", '{"x":"' + "y" * 4000 + '"}')]},
        {"role": "tool", "tool_call_id": "c1", "content": "r"},
    ]
    a = trim_request_messages(small, context_window=100000, count_tokens=fake_count)
    b = trim_request_messages(big, context_window=100000, count_tokens=fake_count)
    assert b.tokens_before > a.tokens_before + 500


# ============================================================
# ④ 配对锁：裁剪之后绝不出孤儿
# ============================================================


def _conversation() -> list[dict[str, Any]]:
    """一串"user / assistant(tool_calls)+tools / assistant 文本"的混合历史。"""
    msgs: list[dict[str, Any]] = []
    for i in range(6):
        msgs.append({"role": "user", "content": f"第 {i} 问 " + "问" * 60})
        msgs.append(
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [call(f"c{i}a", "math_drill_pick", "{}"), call(f"c{i}b", "echo", "{}")],
            }
        )
        msgs.append({"role": "tool", "tool_call_id": f"c{i}a", "content": "结果 " + "答" * 60})
        msgs.append({"role": "tool", "tool_call_id": f"c{i}b", "content": "结果 " + "答" * 40})
        msgs.append({"role": "assistant", "content": f"第 {i} 答 " + "解" * 60})
    msgs.append({"role": "user", "content": "最后这一问"})
    return msgs


def test_trimming_never_leaves_orphan_tool_or_unanswered_tool_calls():
    """★ 核心断言：按原子组裁剪 ⇒ 配对锁完好（按单条硬切必然红）。"""
    msgs = _conversation()
    assert pairing_violations(msgs) == []

    for budget in (60, 120, 200, 400, 800, 1500):
        plan = trim_request_messages(
            [{"role": "system", "content": "sys"}, *msgs],
            budget_override=budget,
            count_tokens=fake_count,
        )
        body = plan.messages[1:]
        assert pairing_violations(body) == [], (
            f"budget={budget} 裁出了孤儿：{pairing_violations(body)}\n"
            f"dropped_groups={plan.dropped_groups}"
        )
        # 裁剪只发生在**组边界**：被丢的永远是整组
        assert plan.dropped_groups == 0 or plan.trimmed is True


def test_trimming_drops_whole_groups_not_single_messages():
    msgs = _conversation()
    plan = trim_request_messages(
        [{"role": "system", "content": "sys"}, *msgs],
        budget_override=400,
        count_tokens=fake_count,
    )
    assert plan.trimmed is True
    # 每次被丢的组都是 1 条或 4 条（user / assistant+tools / 文本 assistant）——
    # 单条裁剪最容易产出"丢了一半工具组"的计数
    total = len(msgs) - len(plan.messages[1:])
    assert plan.dropped_messages == total


def test_last_group_is_always_kept_even_if_budget_is_tiny():
    msgs = _conversation()
    plan = trim_request_messages(
        [{"role": "system", "content": "sys"}, *msgs],
        budget_override=1,
        count_tokens=fake_count,
    )
    # 最后一组是当前用户输入 → 必须留着
    assert plan.messages[-1] == msgs[-1]
    assert plan.messages[-1]["content"] == "最后这一问"
    assert plan.messages[0]["role"] == "system"


def test_system_message_is_never_dropped():
    msgs = [{"role": "system", "content": "sys"}, *_conversation()]
    plan = trim_request_messages(msgs, budget_override=100, count_tokens=fake_count)
    assert plan.messages[0] == {"role": "system", "content": "sys"}


def test_trimmed_counts_match_the_removed_messages():
    msgs = [{"role": "user", "content": "x" * 400} for _ in range(10)]
    plan = trim_request_messages(msgs, budget_override=50, count_tokens=fake_count)
    assert plan.dropped_groups == 9
    assert plan.dropped_messages == 9
    assert len(plan.messages) == 1
    assert plan.tokens_after < plan.tokens_before


def test_no_trim_when_within_budget():
    plan = trim_request_messages(
        [{"role": "user", "content": "hi"}], context_window=100000, count_tokens=fake_count
    )
    assert plan.trimmed is False
    assert plan.dropped_groups == 0


# ============================================================
# ⑤ 端到端：loop 里真的裁了，而且 DB 一行没少
# ============================================================


def sse(*frames: dict) -> bytes:
    return "".join(f"data: {json.dumps(f, ensure_ascii=False)}\n\n" for f in frames).encode()


def text_frames(*parts: str) -> bytes:
    frames = [{"choices": [{"delta": {"content": p}}]} for p in parts]
    frames.append({"choices": [{"finish_reason": "stop", "delta": {}}]})
    return sse(*frames)


@pytest.fixture
async def env(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'budget.db'}")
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
        s.add(Session(id=sid, user_id="owner", title="t", created_at=now_iso(), updated_at=now_iso()))
        await s.commit()
    try:
        yield {"maker": maker, "bus": bus, "log": log, "buf": buf, "mgr": mgr, "sid": sid}
    finally:
        await engine.dispose()


async def _seed(env, rounds: int = 4) -> int:
    """往会话里灌若干轮"user + assistant（带 tool_calls 与 tool 结果）"。"""
    for i in range(rounds):
        await env["mgr"].append_message_full(
            env["sid"], {"role": "user", "content": f"历史提问 {i} " + "问" * 80}
        )
        await env["mgr"].append_message_full(
            env["sid"],
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [call(f"h{i}", "echo", "{}")],
            },
        )
        await env["mgr"].append_message_full(
            env["sid"],
            {"role": "tool", "tool_call_id": f"h{i}", "content": "历史结果 " + "答" * 80},
            meta={"ok": True, "duration_ms": 1},
        )
        await env["mgr"].append_message_full(
            env["sid"], {"role": "assistant", "content": f"历史回答 {i} " + "解" * 80}
        )
    async with env["maker"]() as s:
        return len(
            (await s.execute(select(Message).where(Message.session_id == env["sid"]))).scalars().all()
        )


async def test_loop_trims_the_request_view_and_keeps_the_database_intact(env):
    """端到端：上游收到的是**裁剪后**的消息，库里仍是完整的。"""
    before = await _seed(env)
    seen: list[list[dict[str, Any]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content)["messages"])
        return httpx.Response(200, content=text_frames("好"))

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    deps = LoopDeps(
        manager=env["mgr"],
        log=env["log"],
        buffer=env["buf"],
        registry=default_registry(),
        client=client,
        url="http://up/v1/chat/completions",
        headers={},
        config=LoopConfig(context_budget_tokens=120),
        count_tokens=fake_count,
    )
    h = await env["mgr"].create_run(env["sid"], "这一轮的新问题")
    try:
        async with client:
            outcome = await run_loop(deps, h.run_id, env["sid"], h.token)
    finally:
        pass

    assert outcome.status == "completed"
    sent = seen[0]
    # system + 一部分历史 + 新提问
    assert sent[0]["role"] == "system"
    assert len(sent) < before + 1, f"根本没裁：发出去 {len(sent)} 条（库里有 {before} 条）"
    assert sent[-1]["content"] == "这一轮的新问题"
    # ★ 发出去的那份必须仍然配对合法
    assert pairing_violations(sent[1:]) == []

    # ★ DB 一行没少：裁剪只改请求视图
    async with env["maker"]() as s:
        rows = (
            await s.execute(select(Message).where(Message.session_id == env["sid"]))
        ).scalars().all()
    # 原来的 before 条 + 本轮 user（1）+ 本轮 assistant（1）
    assert len(rows) == before + 2


async def test_loop_emits_a_notice_about_the_trim(env):
    """裁剪发生时前端要能解释"为什么它记不起前几轮"。"""
    await _seed(env)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=text_frames("好"))

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    deps = LoopDeps(
        manager=env["mgr"],
        log=env["log"],
        buffer=env["buf"],
        registry=default_registry(),
        client=client,
        url="http://up/v1/chat/completions",
        headers={},
        config=LoopConfig(context_budget_tokens=120),
        count_tokens=fake_count,
    )
    h = await env["mgr"].create_run(env["sid"], "新问题")
    queue = env["bus"].subscribe(h.run_id)
    try:
        async with client:
            await run_loop(deps, h.run_id, env["sid"], h.token)
    finally:
        env["bus"].unsubscribe(h.run_id, queue)

    notices = []
    while not queue.empty():
        ev = queue.get_nowait()
        if ev.type == "notice":
            notices.append(ev.data)
    assert notices, "裁剪发生了却没发 notice"
    assert notices[0]["reason"] == "context_trimmed"
    assert "裁剪" in notices[0]["detail"]


async def test_loop_does_not_trim_when_context_window_is_unknown(env):
    """`context_window=None` 且没有 override ⇒ 上游收到的就是**全部**消息。"""
    before = await _seed(env)
    seen: list[list[dict[str, Any]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content)["messages"])
        return httpx.Response(200, content=text_frames("好"))

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    deps = LoopDeps(
        manager=env["mgr"],
        log=env["log"],
        buffer=env["buf"],
        registry=default_registry(),
        client=client,
        url="http://up/v1/chat/completions",
        headers={},
        config=LoopConfig(),
        count_tokens=fake_count,
    )
    h = await env["mgr"].create_run(env["sid"], "新问题")
    async with client:
        await run_loop(deps, h.run_id, env["sid"], h.token)

    # system + before 条历史 + 本轮 user
    assert len(seen[0]) == 1 + before + 1


# ============================================================
# ⑥ 计数器：tiktoken 不可用时降级（不崩）
# ============================================================


def test_tiktoken_fallback_estimates_conservatively(monkeypatch):
    """词表拿不到 ⇒ 按字符保守估算 + 打 warning（预算功能不该成为新故障点）。"""
    import builtins

    real_import = builtins.__import__

    def fake_import(name, *a, **kw):  # noqa: ANN002, ANN003
        if name == "tiktoken":
            raise ImportError("no tiktoken here")
        return real_import(name, *a, **kw)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    monkeypatch.setattr("coach.context_budget._count_tokens_default", None)

    from coach.context_budget import default_count_tokens

    n = default_count_tokens("a" * 100)
    # 保守 = 数字偏大（1 字符 1 token），绝不许偏小
    assert n >= 100


# ============================================================
# ⑦ 0.4 协议边界：当前 user 组不许被裁，首条非 system 必须是 user
# ============================================================
#
# 历史缺陷（实证复现）：多步工具循环的紧预算裁剪
#   [system, old_u, old_a, current_u, assistant(tc1), tool1, assistant(tc2), tool2]
# 只保"最后一组"⇒ 输出 roles = ['system', 'assistant', 'tool']：
# **本轮 user 原话被裁掉了**，首条非 system 成了 assistant（兼容网关直接 400）。


def _multi_step_loop() -> list[dict[str, Any]]:
    """本轮是多步工具循环：当前 user 在第 3 位（0-based），后面还有两组工具。"""
    return [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "老问题 " + "旧" * 80},
        {"role": "assistant", "content": "老回答 " + "答" * 80},
        {"role": "user", "content": "CURRENT_QUESTION 这一轮的用户原话"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [call("t1", "math_drill_stem", '{"qid":"eval_001"}')],
        },
        {"role": "tool", "tool_call_id": "t1", "content": "题面 " + "面" * 80},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [call("t2", "math_verify", '{"op":"simplify","expr":"x+1"}')],
        },
        {"role": "tool", "tool_call_id": "t2", "content": "结果 " + "果" * 80},
    ]


def test_current_user_turn_survives_a_tight_budget_multi_step_loop():
    """★ 紧预算下：system 之后第一条必须是**本轮** user，最后一组工具也要留着。"""
    msgs = _multi_step_loop()
    assert pairing_violations(msgs[1:]) == []

    for budget in (1, 30, 80, 160):
        plan = trim_request_messages(msgs, budget_override=budget, count_tokens=fake_count)
        roles = [m["role"] for m in plan.messages]

        assert roles[0] == "system", f"budget={budget}：system 被丢了 {roles}"
        assert roles[1] == "user", f"budget={budget}：首条非 system 不是 user：{roles}"
        assert plan.messages[1]["content"] == "CURRENT_QUESTION 这一轮的用户原话", (
            f"budget={budget}：本轮用户原话被裁掉了（剩下 {roles}）"
        )
        # 最后一组（最新一步的工具组）永远保留
        assert plan.messages[-1]["role"] == "tool", f"budget={budget}：最后一组被丢了 {roles}"
        assert pairing_violations(plan.messages[1:]) == [], f"budget={budget}：裁出了孤儿"


def test_plain_multi_turn_never_starts_with_assistant_after_trim():
    """普通多轮对话裁完不许以 `assistant` 开头（协议要求首条非 system 是 user）。"""
    msgs = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "第 1 问 " + "问" * 200},
        {"role": "assistant", "content": "第 1 答 " + "答" * 200},
        {"role": "user", "content": "第 2 问 " + "问" * 200},
        {"role": "assistant", "content": "第 2 答 " + "答" * 200},
        {"role": "user", "content": "第 3 问（当前）"},
    ]
    for budget in (1, 60, 300, 700, 1500):
        plan = trim_request_messages(msgs, budget_override=budget, count_tokens=fake_count)
        body = plan.messages[1:]
        assert body[0]["role"] == "user", f"budget={budget}：首条非 system 不是 user"
        assert plan.messages[-1]["content"] == "第 3 问（当前）"
        assert pairing_violations(body) == []


def test_a_conversation_without_any_user_message_is_left_alone():
    """整段输入里根本没有 `user`（畸形/纯内部调用）⇒ 不强行制造 user。"""
    msgs = [
        {"role": "assistant", "content": "a " + "a" * 200},
        {"role": "assistant", "content": "b " + "b" * 200},
    ]
    plan = trim_request_messages(msgs, budget_override=1, count_tokens=fake_count)
    assert plan.messages[-1]["content"].startswith("b")
    assert all(m["role"] == "assistant" for m in plan.messages)


def test_unknown_window_short_circuits_before_counting():
    """★ 窗口未知 ⇒ **最先**早退：连 token 都不数（数了也要扔）。"""
    calls: list[str] = []

    def counting(text: str) -> int:
        calls.append(text)
        return 100  # pragma: no cover — 断言就是它一次都不该被调到

    msgs = [{"role": "user", "content": "hi"}]
    plan = trim_request_messages(msgs, count_tokens=counting)

    assert calls == [], "窗口未知时仍然跑了一遍 token 计数"
    assert plan.trimmed is False
    assert plan.messages == msgs
    assert plan.budget is None


# ============================================================
# 逐组丢（不是"一超预算就把旧历史全清空"）
# ============================================================


def _same_size(label: str) -> str:
    """等长内容 —— 让每一组的 token 数可预测（`fake_count` 看长度）。"""
    body = label + "·" * 40
    return body[:40]


def test_old_history_is_dropped_group_by_group_until_it_fits():
    """★ 只超一点就只丢一点：留下一整半旧历史，而不是"全清空"。

    判据取三样：**留下的组数**、**首条非 system 是 user**、**最后一条是最新**。
    多轮讲题是「看题 → 写一步 → 纠错 → 追问变式」，只超一百来个 token 就把
    前三轮抹掉，模型会突然不知道你在说什么。
    """
    msgs: list[dict[str, Any]] = [
        {"role": "user", "content": _same_size("旧问1")},
        {"role": "assistant", "content": _same_size("旧答1")},
        {"role": "user", "content": _same_size("旧问2")},
        {"role": "assistant", "content": _same_size("旧答2")},
        {"role": "user", "content": _same_size("旧问3")},
        {"role": "assistant", "content": _same_size("旧答3")},
        {"role": "user", "content": _same_size("当前问")},
    ]

    roomy = trim_request_messages(msgs, budget_override=10**6, count_tokens=fake_count)
    total = roomy.tokens_before
    per_group = total / 7  # 没有 system ⇒ tokens_before 就是 body 的 token 数
    assert per_group == int(per_group), "等长内容没有换来等长 token 组"

    plan = trim_request_messages(
        msgs, budget_override=int(total - 2 * per_group), count_tokens=fake_count
    )

    assert plan.trimmed is True
    assert plan.dropped_groups == 2, f"只该丢最早的 2 组，实际丢了 {plan.dropped_groups}"
    kept = plan.messages
    assert len(kept) == 5, f"留下的组数不对：{[m.get('content', '')[:4] for m in kept]}"
    assert kept[0]["role"] == "user", "首条非 system 必须是 user"
    assert kept[0]["content"].startswith("旧问2"), "应留下第 2 轮往后的历史"
    assert kept[-1]["content"].startswith("当前问"), "本轮用户原话永远保留"
    assert pairing_violations(kept) == []


def test_trimmed_prefix_never_leaves_a_half_round_at_the_front():
    """★ 逐组丢留下的可能是某轮的**后半截** ⇒ 第 ④ 步必须清掉它。

    预算刚好够丢掉 `旧问1`（留下 `旧答1` 打头）时，首条非 system 会变成
    `assistant` —— 协议上直接不允许（兼容网关 400 / 模型丢掉本轮意图）。
    """
    msgs: list[dict[str, Any]] = [
        {"role": "user", "content": _same_size("旧问1")},
        {"role": "assistant", "content": _same_size("旧答1")},
        {"role": "user", "content": _same_size("当前问")},
    ]
    roomy = trim_request_messages(msgs, budget_override=10**6, count_tokens=fake_count)
    per_group = roomy.tokens_before / 3

    plan = trim_request_messages(
        msgs, budget_override=int(roomy.tokens_before - per_group), count_tokens=fake_count
    )
    assert plan.messages[0]["role"] == "user", (
        f"首条非 system 成了 {plan.messages[0]['role']}：{[m['content'][:4] for m in plan.messages]}"
    )
    assert plan.messages[-1]["content"].startswith("当前问")


# ============================================================
# 窗口不可行（system + tools 撑爆窗口）：告警 + extras，**不改语义**
# ============================================================


def test_infeasible_window_is_flagged_but_never_clamps_the_budget():
    """★ 窗口装不下 system + 工具 schema 时：`extras` 里能看见它，且**不改数**。

    为什么只是告警：`budget_override` 是**正文**预算，而这里有量纲差；
    把它 clamp 到 `system+tools+余量` 会把 D5 那种"预算很小、就是要裁"
    的用例彻底关掉（裁剪不再发生 ⇒ 等于删掉一整层保护）。
    这里固定两件事：`infeasible_window=True` 且 `budget` 仍是算术结果。
    """
    from coach.context_budget import MIN_VIABLE_BODY_TOKENS

    msgs: list[dict[str, Any]] = [
        {"role": "system", "content": "系" * 800},  # ≈ 200+ token
        {"role": "user", "content": "问"},
        {"role": "assistant", "content": "答"},
    ]
    big_tools = [{"type": "function", "function": {"name": "t", "description": "描" * 400}}]

    plan = trim_request_messages(
        msgs,
        tools=big_tools,
        context_window=300,  # 装不下：reserve + system + tools 已经超了
        count_tokens=fake_count,
    )

    assert plan.extras.get("infeasible_window") is True, "窗口不可行却没被记下来"
    # ⚠️ 没有被 clamp：budget 就是 300 - reserve - system - tools 的结果（保底 1）
    assert plan.budget == 1
    assert plan.budget < MIN_VIABLE_BODY_TOKENS


def test_feasible_window_does_not_set_the_infeasible_flag():
    """反例：窗口够大时**不许**误报（否则那条告警会被噪声淹掉）。"""
    msgs: list[dict[str, Any]] = [
        {"role": "system", "content": "系" * 40},
        {"role": "user", "content": "问"},
    ]
    plan = trim_request_messages(
        msgs, tools=[], context_window=128_000, count_tokens=fake_count
    )
    assert "infeasible_window" not in plan.extras
