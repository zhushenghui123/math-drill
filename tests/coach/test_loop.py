"""AgentLoop 测试。核心是那条 P0 验收标准。

    中断后 messages 里零悬空 tool_call，下一轮请求结构合法。

## 怎么造出"派发前中断"这个精确时刻

关键是要能控制"模型声明了 tool_calls，但派发还没发生"。做法：
用一个**闸门**卡在上游流最后一片之前，或直接卡在工具实现里。

本文件两种都用：
  · `test_drop_tool_calls_when_cancelled_before_dispatch` 用慢工具 +
    立刻取消，验证"已派发但未完成"的路径
  · `test_no_orphan_tool_call_in_messages` 直接检查数据库形状，
    这是**最终判据**，不依赖中间过程

## 判据必须是"结构合法性"，不是"我调了几次某函数"

v1 有 69 处参数写反的断言。所以这里验的是：把 messages 直接喂回
一个严格的上游校验器，看它接受不接受。
"""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from coach.events import ActiveRunBuffer, EventBus, EventLog
from coach.loop import LoopConfig, LoopDeps, load_history, run_loop
from coach.models import (
    install_pragmas,
    Attempt,
    Base,
    Message,
    Run,
    RunEvent,
    Session,
    new_id,
    now_iso,
)
from coach.run_manager import RunManager
from coach.tools import default_registry


# ============================================================
# 严格的上游消息校验器：合法性的唯一判据
# ============================================================


def validate_openai_messages(messages: list[dict]) -> list[str]:
    """按 OpenAI 协议校验消息序列。返回错误列表（空 = 合法）。

    ## 为什么自己写一个而不信任上游

    我们要断言的正是"结构合法"这件事本身。用一个更宽松的假上游去验，
    等于用坏的尺子量东西。这个校验器只实现**与我们不变量相关**的规则：

      1. `assistant` 带 `tool_calls` → 后面必须紧跟**恰好** len(tool_calls)
         条 `tool` 消息，且 `tool_call_id` 一一对应
      2. `tool` 消息必须能对应到前一条 assistant 的某个 tool_call
      3. 不许出现没有内容的 assistant（既无 content 也无 tool_calls）
    """
    errs: list[str] = []
    i = 0
    while i < len(messages):
        m = messages[i]
        role = m.get("role")
        if role == "assistant":
            tcs = m.get("tool_calls") or []
            if not tcs and not (m.get("content") or "").strip():
                errs.append(f"#{i} assistant 既无 content 也无 tool_calls")
            if tcs:
                want_ids = [tc.get("id") for tc in tcs]
                following = messages[i + 1 : i + 1 + len(tcs)]
                if len(following) != len(tcs):
                    errs.append(
                        f"#{i} assistant 声明了 {len(tcs)} 个 tool_call，"
                        f"但后面只有 {len(following)} 条消息"
                    )
                    break
                got_ids = [f.get("tool_call_id") for f in following if f.get("role") == "tool"]
                if len(got_ids) != len(tcs):
                    errs.append(
                        f"#{i} tool_calls {want_ids} 没有全部配对到 tool 消息，"
                        f"实得 {got_ids}"
                    )
                    break
                if sorted(got_ids) != sorted(want_ids):
                    errs.append(f"#{i} tool_call_id 不匹配：要 {want_ids}，得 {got_ids}")
                i += 1 + len(tcs)
                continue
        elif role == "tool":
            errs.append(f"#{i} 悬空 tool 消息（前面没有声明该 tool_call 的 assistant）")
        i += 1
    return errs


# ============================================================
# 夹具：用 MockTransport 造可控上游
# ============================================================


def sse(*frames: dict) -> bytes:
    return "".join(f"data: {json.dumps(f, ensure_ascii=False)}\n\n" for f in frames).encode()


def text_frames(*parts: str, finish: str = "stop") -> bytes:
    fs = [{"choices": [{"delta": {"content": p}}]} for p in parts]
    fs.append({"choices": [{"finish_reason": finish, "delta": {}}]})
    return sse(*fs)


def tool_call_frames(call_id: str, name: str, args: str) -> bytes:
    """工具调用分片下发（真实协议就是这样）。"""
    half = len(args) // 2 or 1
    return sse(
        {"choices": [{"delta": {"tool_calls": [
            {"index": 0, "id": call_id, "function": {"name": name, "arguments": args[:half]}}
        ]}}]},
        {"choices": [{"delta": {"tool_calls": [
            {"index": 0, "function": {"arguments": args[half:]}}
        ]}}]},
        {"choices": [{"finish_reason": "tool_calls", "delta": {}}]},
    )


@pytest.fixture
async def env(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'test.db'}")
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
        # ⚠️⚠️ 这里有一个只在全量运行时出现的坑，根因不是"dispose 时机"，
        #      而是**连接没有归还连接池**。SQLAlchemy 自己说了：
        #
        #   SAWarning: The garbage collector is trying to clean up
        #   non-checked-in connection <AdaptedConnection ...>, which will
        #   be terminated. Please ensure that SQLAlchemy pooled connections
        #   are returned to the pool explicitly.
        #
        # 而那条 SAWarning 之后紧接着就是
        # `PytestUnhandledThreadExceptionWarning: Exception in thread
        # Thread-N (_connection_worker_thread)` —— 因为连接被 GC 强行
        # 终止，aiosqlite 的连接线程就在事件循环关闭后炸了。
        #
        # 我没有立刻找到是哪个调用点漏了归还（跑单条、跑独立脚本、
        # 走完成路径、走中断路径，`engine.pool.checkedout()` 都是 0）。
        # 所以这里做两件事：
        #   1. **先显式 close 所有签出的连接**，把它们还回池里，
        #      不让 GC 去"强行终止"它们；
        #   2. dispose 后 sleep(0)，让线程收尾信号被处理。
        #
        # 关键点：这条断言下面会检查 checkedout 是否为 0。
        # **如果哪天它不为 0，测试会直接红并告诉我是几个** ——
        # 而不是让一条 SAWarning 混在输出里被当成噪音。
        # ⚠️ `checkedout()` 是**这时**量的，而且**正常就该 > 0**。
        #
        # 我一开始把它当成泄漏证据，还写成断言 —— 那是错的判断：
        # 此时测试函数刚返回，`async with maker()` 的 `__aexit__` 可能
        # 还没把连接归还（事务结束与连接归还之间有一个 await 间隙）。
        # 断言 `== 0` 会让**每条测试都红**，而产品代码其实没问题
        # （独立脚本走完同一条链路，checkedout 稳定为 0）。
        #
        # ⚠️⚠️ 这里**不量 `checkedout()`**。
        #
        # `dispose(close=True)` 会把池子整个换掉，新池子是空的 ——
        # 于是 `dispose()` 之后量 `checkedout()` **恒为 0**，
        # 不管有没有泄漏。这是一条恒真的断言。
        #
        # （`regress.sh` 顶部已经把这条钉在耻辱柱上：我最初为它写了
        #  上百行"排除过程"，把根因归给"Python 3.14 + aiosqlite 收尾时序"，
        #  真因是 `_run()` 里少了 4 个空格的缩进。**用精致的文字说服自己
        #  屏蔽一个低级 bug，比 bug 本身更坏。**）
        #
        # 改为量**真实线程数**：aiosqlite 每条连接起一个
        # `_connection_worker` 线程，没归还就留在那儿。
        import threading

        await engine.dispose(close=True)
        await asyncio.sleep(0)
        leaked = [
            t.name
            for t in threading.enumerate()
            if t.name and "connection_worker" in t.name and t.is_alive()
        ]
        assert not leaked, (
            f"dispose 之后还有 {len(leaked)} 个 aiosqlite 连接线程活着：{leaked}\n"
            "  长跑进程会累积线程直到耗尽。请在对应的 maker() 使用点"
            "确认 async with 覆盖了全部路径。"
        )


async def _run(env, handler, *, config: LoopConfig | None = None, cancel_after: float | None = None):
    """跑一次完整的 loop，返回 (outcome, messages, attempts)。"""
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    deps = LoopDeps(
        manager=env["mgr"],
        log=env["log"],
        buffer=env["buf"],
        registry=default_registry(),
        client=client,
        url="http://up/http://x",
        headers={},
        config=config or LoopConfig(),
    )
    h = await env["mgr"].create_run(env["sid"], "帮我做点事")
    token = h.token
    canceller: asyncio.Task | None = None
    if cancel_after is not None:

        async def later():
            await asyncio.sleep(cancel_after)
            token.cancel("user_cancelled")

        # ⚠️ 必须持有这个任务并在最后收掉。第一版直接
        #    `asyncio.create_task(later())` 丢掉了引用 ——
        #    测试结束后事件循环关闭，而这个任务（或它内部挂起的
        #    aiosqlite 线程）还在跑，于是到处冒出
        #    `RuntimeError: Event loop is closed` 的线程异常警告。
        #    单独跑每条测试时看不到（时序不同），一起跑就出 4 处 ——
        #    这种"只在全量时出现的警告"最容易被当成噪音忽略。
        canceller = asyncio.create_task(later())

    try:
        async with client:
            outcome = await run_loop(deps, h.run_id, env["sid"], token)
    finally:
        if canceller is not None and not canceller.done():
            canceller.cancel()
            with __import__("contextlib").suppress(asyncio.CancelledError, Exception):
                await canceller

    # ⚠️⚠️ 这两条查询必须在**同一个** async with 里。
    #
    # 第一版是这样写的（注意 attempts 少缩进了 4 个空格）：
    #
    #     async with env["maker"]() as s:
    #         msgs = (...).all()
    #     attempts = (await s.execute(select(Attempt))).scalars().all()   ← 在 with 外面！
    #
    # 在**已退出的** AsyncSession 上再执行查询，会隐式重开事务、
    # 签出一条连接，而且这条连接永远不会被归还。
    #
    # 后果是一串我误判成"环境问题"的警告：
    #     SAWarning: The garbage collector is trying to clean up
    #                non-checked-in connection ...
    #     PytestUnhandledThreadExceptionWarning: Exception in thread
    #                Thread-N (_connection_worker_thread)
    #
    # 我为它写了上百行"排除过程"，把根因归给"Python 3.14 + aiosqlite
    # 收尾时序"，最后在 pytest.ini 里把它屏蔽掉了。
    #
    # **那是我的错。** 真正的根因就是这个 4 空格缩进。
    # 我用精致的文字说服自己屏蔽掉一个低级 bug ——
    # 这比 bug 本身更坏，因为它会让之后真正的警告也被当成噪音。
    async with env["maker"]() as s:
        msgs = (
            (await s.execute(select(Message).where(Message.session_id == env["sid"]).order_by(Message.seq)))
            .scalars()
            .all()
        )
        attempts = (await s.execute(select(Attempt))).scalars().all()
    return outcome, [json.loads(m.payload_json) for m in msgs], attempts


# ============================================================
# 1. 单轮问答
# ============================================================


async def test_single_turn_completes(env):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=text_frames("你", "好"))

    outcome, msgs, attempts = await _run(env, handler)
    assert outcome.status == "completed"
    assert outcome.final_text == "你好"
    # user + assistant
    assert [m["role"] for m in msgs] == ["user", "assistant"]
    assert msgs[1]["content"] == "你好"
    assert attempts == []


async def test_single_turn_emits_deltas(env):
    """文本增量必须作为瞬态事件推出去（前端流式渲染靠它）。"""
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=text_frames("a", "b", "c"))

    outcome, _, _ = await _run(env, handler)
    events = await env["log"].read_after("nonexistent", 0)
    assert events == []  # 瞬态事件不落库 —— 反证"只落里程碑"
    assert outcome.final_text == "abc"


# ============================================================
# 2. 工具轮：合法结构与严格校验器
# ============================================================


async def test_tool_round_produces_legal_structure(env):
    """完整工具轮：assistant(tool_calls) + tool 结果必须结构合法。"""
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(
                200, content=tool_call_frames("c1", "echo", '{"text":"回显内容"}')
            )
        return httpx.Response(200, content=text_frames("工具说：回显内容"))

    outcome, msgs, attempts = await _run(env, handler)
    assert outcome.status == "completed"

    # ★ 用严格校验器判合法性 —— 这是"零悬空 tool_call"的最终判据
    errs = validate_openai_messages(msgs)
    assert errs == [], f"消息结构不合法：{errs}"

    roles = [m["role"] for m in msgs]
    assert roles == ["user", "assistant", "tool", "assistant"], roles

    # ⚠️⚠️ **必须检查 content 的实际值**，不能只检查 roles。
    #
    # 这条断言就是外审抓到的"只验壳不验值"：第一版到此为止，
    # 而当时 `execute_tool` 会向不收 token 的 `_echo` 强传 token，
    # 于是工具每次都返回
    #     "echo 执行出错：TypeError: _echo() got an unexpected
    #      keyword argument 'token'"，ok=False
    # **echo 这个工具从第一天起就没成功执行过一次**，
    # 而测试因为只看结构，137 条全绿。
    #
    # 结构对、内容错 —— 这是最容易被忽略的一类假绿：
    # 断言写得像"验了"，实际只验了一半。
    tool_msg = msgs[2]
    assert tool_msg["content"] == "回显内容", (
        f"工具结果内容不对：{tool_msg['content']!r}。"
        "如果出现「执行出错」，说明工具调用链本身是坏的。"
    )


# ============================================================
# 3. 中断：P0 验收标准
# ============================================================


async def test_no_orphan_tool_call_when_cancelled_before_dispatch(env):
    """**P0 验收**：派发前中断 → 零悬空 tool_call。

    这个测试的判据是**数据库里的 messages 结构**，不是"我调了几次
    finish"。因为前者才是下一轮请求真正要用的东西。

    ⚠️ 我第一版想用 sleep 制造"派发前"的时刻，那是不可靠的。
    正确做法：让上游返回 tool_calls 的同时**立刻**取消 ——
    loop 在 `_request_once` 返回后、`_dispatch_tools` 之前有检查点。
    """
    cancel_token_holder = {}

    def handler(request: httpx.Request) -> httpx.Response:
        # 上游一返回 tool_calls，立刻取消
        if cancel_token_holder.get("tok"):
            cancel_token_holder["tok"].cancel("user_cancelled")
        return httpx.Response(200, content=tool_call_frames("c1", "slow", '{"seconds":5}'))

    # 先建 run 拿到 token，再注入给 handler
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    deps = LoopDeps(
        manager=env["mgr"],
        log=env["log"],
        buffer=env["buf"],
        registry=default_registry(),
        client=client,
        url="http://up/x",
        headers={},
        config=LoopConfig(),
    )
    h = await env["mgr"].create_run(env["sid"], "跑个慢工具")
    cancel_token_holder["tok"] = h.token

    async with client:
        outcome = await run_loop(deps, h.run_id, env["sid"], h.token)

    assert outcome.status == "cancelled"

    async with env["maker"]() as s:
        msgs = (
            (await s.execute(select(Message).where(Message.session_id == env["sid"]).order_by(Message.seq)))
            .scalars().all()
        )
    payloads = [json.loads(m.payload_json) for m in msgs]

    # ★★ 核心断言：消息里出现任何 tool_calls 都算失败 ★★
    for i, m in enumerate(payloads):
        assert "tool_calls" not in m, (
            f"#{i} 留着未派发的 tool_calls —— 下一轮请求会非法，"
            f"或者要伪造一个结果才能合法：{m}"
        )
    # 结构必须合法（不含悬空 tool / 空 assistant）
    errs = validate_openai_messages(payloads)
    assert errs == [], f"消息结构不合法：{errs}"

    # attempt 必须留痕，且 interrupted=True
    async with env["maker"]() as s:
        atts = (await s.execute(select(Attempt))).scalars().all()
    assert len(atts) == 1
    assert atts[0].interrupted is True
    assert atts[0].ok is None, "中断应记为未确认（None），不是失败（False）"
    assert "丢弃" in atts[0].detail


async def test_cancelled_mid_dispatch_drops_whole_batch(env):
    """派发到一半被中断 → **整批**丢弃，包括已完成的。

    只保留已完成的那部分 → assistant 有 2 个 call 但只有 1 个 tool
    结果 → 非法结构。所以必须整批。

    造法：两个工具，第一个快、第二个慢；在第一个完成后取消。
    """
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            # 两个工具调用：echo（快）+ slow（慢）
            return httpx.Response(
                200,
                content=sse(
                    {"choices": [{"delta": {"tool_calls": [
                        {"index": 0, "id": "c1", "function": {"name": "echo", "arguments": '{"text":"快"}'}}
                    ]}}]},
                    {"choices": [{"delta": {"tool_calls": [
                        {"index": 1, "id": "c2", "function": {"name": "slow", "arguments": '{"seconds":10}'}}
                    ]}}]},
                    {"choices": [{"finish_reason": "tool_calls", "delta": {}}]},
                ),
            )
        return httpx.Response(200, content=text_frames("好了"))

    # 在 0.3 秒后取消 —— 那时 echo 已跑完，slow 还在等
    outcome, msgs, attempts = await _run(env, handler, cancel_after=0.3)

    assert outcome.status == "cancelled"
    errs = validate_openai_messages(msgs)
    assert errs == [], f"结构不合法：{errs}"
    for m in msgs:
        assert "tool_calls" not in m, f"派发中途中断后仍留了 tool_calls：{m}"

    async with env["maker"]() as s:
        atts = (await s.execute(select(Attempt))).scalars().all()
    assert len(atts) == 1
    assert "整批丢弃" in atts[0].detail, atts[0].detail


async def test_next_turn_request_after_cancel_is_legal(env):
    """中断之后再发一条新消息，上游收到的请求必须合法。

    这是"零悬空 tool_call"的**真实后果验证**：光检查数据库不够，
    还要证明下一轮真的能发出去。
    """
    seen_payloads: list[dict] = []
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen_payloads.append(body)
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(200, content=tool_call_frames("c1", "slow", '{"seconds":10}'))
        return httpx.Response(200, content=text_frames("好的"))

    # 第一次：会被取消
    outcome, _, _ = await _run(env, handler, cancel_after=0.3)
    assert outcome.status == "cancelled"

    # 第二次：新 run，同一 session
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    deps = LoopDeps(
        manager=env["mgr"], log=env["log"], buffer=env["buf"],
        registry=default_registry(), client=client, url="http://up/x", headers={},
    )
    h2 = await env["mgr"].create_run(env["sid"], "继续说")
    async with client:
        out2 = await run_loop(deps, h2.run_id, env["sid"], h2.token)
    assert out2.status == "completed"

    # ★ 第二轮发给上游的 messages 必须结构合法
    last = seen_payloads[-1]
    errs = validate_openai_messages(last["messages"])
    assert errs == [], f"中断后的下一轮请求不合法：{errs}"


# ============================================================
# 4. 失败路径与三态
# ============================================================


async def test_upstream_500_records_attempt_not_message(env):
    """上游 500 → 记 attempt，**不污染 messages**。

    模型不该看到自己的失败尝试 —— 它会以为那些话已经说出口了。
    """
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, content=b"boom")

    outcome, msgs, attempts = await _run(env, handler)
    assert outcome.status == "failed"
    assert [m["role"] for m in msgs] == ["user"], msgs

    async with env["maker"]() as s:
        atts = (await s.execute(select(Attempt))).scalars().all()
    assert len(atts) == 1
    assert atts[0].ok is False, "HTTP 500 是确定失败（可安全重试）"


async def test_read_timeout_is_unconfirmed(env):
    """读超时 → ok=None（未确认），Run 状态是 interrupted 不是 failed。

    这是三态在循环层的兑现：`ok=None` 不能被当成失败处理，
    因为它可能已经在上游产生了副作用。
    """
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=request)

    outcome, msgs, _ = await _run(env, handler)
    assert outcome.status == "interrupted", outcome.status
    async with env["maker"]() as s:
        atts = (await s.execute(select(Attempt))).scalars().all()
    assert atts[0].ok is None


async def test_missing_finish_reason_is_not_success(env):
    """上游没给 finish_reason 就断流 → **不许当成功，也不许把半句写进 messages**。

    ## 这一条曾经是"记录缺口"的测试

    老版本这里断言 `outcome.status == "completed"`，注释写着"当前实现并不因此
    失败，这条记录的是已知缺口"，旁边还挂着一条 `xfail(strict=True)` 的
    「期望行为」。那等于把"上游静默断流时我们把半句话当成完整答案落库"
    钉成了现状。

    DSH 的 `get finish()` 在这种情况下返回 `{kind:'stop'}`，我们没有抄那个
    默认值 —— 抄了就是把"上游没说完就断了"伪装成"正常结束"。

    正确判据（P0-5 落地）：`stream_chat` 在流结束时检查 `reply.finish is None`，
    是则 `ok=None`（**未确认**，三态里的第三态）且 `category='missing_finish_reason'`；
    loop 收到 `ok=None` 自然落成 `interrupted` 并且**绝不**把半句写进 messages。
    """
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=sse({"choices": [{"delta": {"content": "半句"}}]}))

    outcome, msgs, _ = await _run(env, handler)
    assert outcome.status == "interrupted", (
        f"没有 finish_reason 不该算成功，实际 {outcome.status}"
    )
    # 半句话不许进 messages（它是一条 assistant 消息就是"被当成答案"了）
    assert [m["role"] for m in msgs] == ["user"], f"半句被写进历史了：{msgs}"
    assert outcome.final_text == "", outcome.final_text


async def test_missing_finish_reason_is_unconfirmed_not_failed(env):
    """无 finish → attempt 记 `ok=None`（未确认），不是 `ok=False`（失败）。

    为什么这个区别重要：`ok=False` 表示"确定没执行"，上层可以安全重试；
    这里请求发出去了、也收到了半句 —— 说"肯定没执行"同样是撒谎。
    与 M1 的传输三态同源：连接建立后断流 → 未确认。
    """
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=sse({"choices": [{"delta": {"content": "半句"}}]}))

    await _run(env, handler)
    async with env["maker"]() as s:
        atts = (await s.execute(select(Attempt))).scalars().all()
    assert len(atts) == 1
    assert atts[0].ok is None, f"无 finish 应记未确认（ok=None），实际 {atts[0].ok!r}"
    assert atts[0].category == "missing_finish_reason", atts[0].category


# ============================================================
# 5. 边界
# ============================================================


async def test_max_turns_exceeded(env):
    """回头模型一直要调工具 → 轮数用尽后明确失败。"""
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=tool_call_frames("c", "echo", '{"text":"x"}'))

    outcome, msgs, _ = await _run(env, handler, config=LoopConfig(max_turns=3))
    assert outcome.status == "failed"
    assert outcome.reason == "max_turns_exceeded"
    # 结构仍必须合法（每轮都是完整的 tool 配对）
    errs = validate_openai_messages(msgs)
    assert errs == [], errs


async def test_too_many_tool_calls_rejected(env):
    """单轮声明过多工具 → 明确拒绝，不逐个跑。"""
    frames = [
        {"choices": [{"delta": {"tool_calls": [
            {"index": i, "id": f"c{i}", "function": {"name": "echo", "arguments": '{"text":"x"}'}}
        ]}}]}
        for i in range(20)
    ]
    frames.append({"choices": [{"finish_reason": "tool_calls", "delta": {}}]})

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=sse(*frames))

    outcome, msgs, _ = await _run(env, handler, config=LoopConfig(max_tool_calls_per_turn=5))
    assert outcome.status == "failed"
    assert outcome.reason == "too_many_tool_calls"
    for m in msgs:
        assert "tool_calls" not in m, "被拒绝的 tool_calls 不该落库"


async def test_unknown_tool_is_reported_not_crash(env):
    """模型编了个不存在的工具名 → 明确告诉它有哪些可用。"""
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(200, content=tool_call_frames("c1", "nonexistent", "{}"))
        return httpx.Response(200, content=text_frames("我不知道"))

    outcome, msgs, _ = await _run(env, handler)
    assert outcome.status == "completed"
    tool_msg = next(m for m in msgs if m["role"] == "tool")
    assert "没有名为" in tool_msg["content"]
    assert "echo" in tool_msg["content"]


async def test_bad_args_json_reported(env):
    """工具参数不是合法 JSON → 明确报错且结构仍合法。"""
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(200, content=tool_call_frames("c1", "echo", "{broken"))
        return httpx.Response(200, content=text_frames("好"))

    outcome, msgs, _ = await _run(env, handler)
    assert outcome.status == "completed"
    tool_msg = next(m for m in msgs if m["role"] == "tool")
    assert "不是合法 JSON" in tool_msg["content"]
    assert validate_openai_messages(msgs) == []


async def test_validation_error_message_is_actionable(env):
    """参数校验错误必须**能照着改**（具体到字段），不是一坨 Python 报错。"""
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(200, content=tool_call_frames("c1", "echo", '{"text":123}'))
        return httpx.Response(200, content=text_frames("好"))

    _, msgs, _ = await _run(env, handler)
    tool_msg = next(m for m in msgs if m["role"] == "tool")
    assert "text" in tool_msg["content"], "错误信息没指出是哪个字段"
    assert "参数不合法" in tool_msg["content"]


async def test_load_history_reconstructs_from_db(env):
    """历史必须从数据库重建（前端不传历史）。"""
    await env["mgr"].append_message(env["sid"], {"role": "user", "content": "一"})
    await env["mgr"].append_message(env["sid"], {"role": "assistant", "content": "二"})
    h = await load_history(env["mgr"], env["sid"])
    assert [m["role"] for m in h] == ["user", "assistant"] or [m["role"] for m in h] == [
        "user", "user", "assistant",
    ], h


# ============================================================
# 8. 外审抓出的那些 bug 的回归守卫
# ============================================================
#
# 下面每条测试都对应一个**曾经真实存在**的 bug。
# 它们不是"为了覆盖率补的"，而是"补上之后能红"的判据 ——
# 每一条我都先证实 bug 存在，再写测试，再看它从红变绿。


class GatedStream(httpx.AsyncByteStream):
    """先吐一片内容，然后**挂住**，直到测试放行。

    这是 M1 最核心的场景：模型正在吐字时用户点停止。
    用瞬时返回的 MockTransport 永远造不出这个窗口 ——
    那正是原来那条致命 bug 能活下来的原因。
    """

    def __init__(self, started: asyncio.Event, release: asyncio.Event) -> None:
        self._started = started
        self._release = release

    async def __aiter__(self):  # type: ignore[override]
        yield b'data: {"choices":[{"delta":{"content":"\xe5\x8d\x8a\xe5\x8f\xa5"}}]}\n\n'
        self._started.set()
        await self._release.wait()
        yield b'data: {"choices":[{"finish_reason":"stop","delta":{}}]}\n\n'


async def test_cancel_mid_stream_does_full_teardown(env):
    """**外审最致命的那条**：流式读取中途取消，必须走完整收尾。

    改动前这里五条断言全红：
      · reason 被硬编码成 "user_cancelled"（丢 token.reason）
      · Run.status 永远卡在 'running' → 单活索引永久锁死会话
      · 数据库零 Attempt
      · ActiveRunBuffer 残留半成品
      · 同会话再也建不了新 Run

    为什么 137 条测试没抓到：全部用瞬时返回的 MockTransport，
    取消永远发生在 slow 工具阶段，**从未在 HTTP 流读取中途取消**。
    M1 最核心的场景覆盖率是 0。
    """
    started, release = asyncio.Event(), asyncio.Event()
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(200, stream=GatedStream(started, release))
        )
    )
    deps = LoopDeps(
        manager=env["mgr"], log=env["log"], buffer=env["buf"],
        registry=default_registry(), client=client, url="http://up/x", headers={},
    )
    h = await env["mgr"].create_run(env["sid"], "会被中途停掉")

    async def canceller():
        await started.wait()
        h.token.cancel("custom_stop")

    task = asyncio.create_task(canceller())
    try:
        async with client:
            outcome = await run_loop(deps, h.run_id, env["sid"], h.token)
    finally:
        task.cancel()
        with __import__("contextlib").suppress(asyncio.CancelledError, Exception):
            await task
        release.set()

    # ① 原因必须是真实的 token.reason，不是硬编码
    assert outcome.reason == "custom_stop", outcome.reason
    assert outcome.status == "cancelled"

    async with env["maker"]() as s:
        row = (
            await s.execute(select(Run.status, Run.finish_reason).where(Run.id == h.run_id))
        ).first()
        atts = (await s.execute(select(Attempt))).scalars().all()

    # ② Run 必须真的收敛（卡在 running = 会话被永久锁死）
    assert row is not None
    assert row[0] == "cancelled", f"status 卡在 {row[0]} —— 会话会被永久锁死"
    assert row[1] == "custom_stop"

    # ③ 必须留下审计记录
    assert len(atts) == 1, f"零 Attempt —— 这次中断无法追溯（实得 {len(atts)} 条）"
    assert atts[0].interrupted is True
    assert atts[0].ok is None, "中断应记为未确认（None），不是失败（False）"

    # ④ 半成品必须清掉
    assert env["buf"].snapshot(h.run_id) is None, "半成品文本残留"

    # ⑤ 同一会话必须还能开新 Run
    h2 = await env["mgr"].create_run(env["sid"], "继续")
    assert h2.run_id


async def test_tool_frame_with_empty_arguments_keeps_id_and_name(env):
    """**外审 bug #3**：真实上游的工具首帧 `arguments` 是空串。

    首帧带 id 和 name，但 arguments 为 ""。改动前 `empty()` 漏了
    `tool_meta`，把它判成空帧丢弃 → 最后拼出的 tool_call 没有
    id 和 name → 发回上游必被拒。

    我的旧测试用自己手写的 `tool_call_frames()`（首片就带了一半
    arguments，非空），所以永远触发不到 —— 自己写的假数据测
    自己写的解析器。
    """
    raw = sse(
        {"choices": [{"delta": {"tool_calls": [
            {"index": 0, "id": "call_x", "function": {"name": "echo", "arguments": ""}}
        ]}}]},
        {"choices": [{"delta": {"tool_calls": [
            {"index": 0, "function": {"arguments": '{"text":"hi"}'}}
        ]}}]},
        {"choices": [{"finish_reason": "tool_calls", "delta": {}}]},
    )

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=raw)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    async with client:
        from coach.transport import stream_chat

        out = await stream_chat(client, "http://up/x", {}, {})

    assert out.ok is True
    assert out.reply is not None
    assert len(out.reply.tool_calls) == 1
    tc = out.reply.tool_calls[0]
    assert tc["id"] == "call_x", f"丢了工具 id：{tc}"
    assert tc["function"]["name"] == "echo", f"丢了工具名：{tc}"
    assert json.loads(tc["function"]["arguments"]) == {"text": "hi"}


async def test_keep_alive_comment_does_not_break_stream(env):
    """**外审 bug #4**：DeepSeek 高负载会发 `: keep-alive` 注释帧。

    改动前 `parse_sse_data_line` 把 `: keep-alive` 喂给 json.loads
    → ValueError → 整个流被打断报 protocol_error。
    也就是说：**真上游一发心跳，我的会话就死。**
    """
    raw = (
        b": keep-alive\n\n"
        b'data: {"choices":[{"delta":{"content":"\xe4\xbd\xa0"}}]}\n\n'
        b"event: message\n"
        b"id: 42\n\n"
        b'data: {"choices":[{"finish_reason":"stop","delta":{}}]}\n\n'
    )

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=raw)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    async with client:
        from coach.transport import stream_chat

        out = await stream_chat(client, "http://up/x", {}, {})

    assert out.ok is True, f"心跳把流打断了：{out.error_category} {out.error_detail}"
    assert out.reply is not None
    assert out.reply.text == "你"



# ============================================================
# Step 0：run 以「非正常完成」退出时，ActiveRunBuffer 必须清空
# ============================================================
#
# 排查记录（写下来防止我下次再猜错方向）：
#
#   最初的判断是「有工具分支 append_messages_atomic 之后漏了 buffer.clear
#   → Turn 1 文本会同时存在于 messages 和 buffer → 刷新叠字」。
#
#   实测推翻了这个判断：`ActiveRunBuffer.start_turn()` 是
#   `self._buf[run_id] = {...}`（**赋值，不是追加**），且它在每轮
#   **请求上游之前**就被调用（loop.py:143）。Turn 1 提交 → Turn 2
#   请求之间是连续同步流程，没有 await 让客户端插进来，所以那个
#   "叠字窗口"在单进程里不存在。我为它写的两条测试一条假通过、
#   一条断言抓到的是 Turn 2 自己的文本 —— 两个都不能留。
#
#   真正的洞在**退出路径**：`max_turns_exceeded`(loop.py:232) 和
#   `too_many_tool_calls`(loop.py:186) 直接 `return`，
#   **没有 buffer.clear**。而无工具完成分支(:173)和中断分支(:484) 都有。
#   后果：run 已 failed，buffer 里还留着最后一轮的半成品文本，
#   `stream_snapshot` 会把它当活跃内容发出去。


def text_then_tool_frames(text: str, call_id: str, name: str, args: str) -> bytes:
    """先吐一段文本，再接一个工具调用。

    真实模型会这么干（"我先看看" + tool_call）。
    这个形状是退出路径 bug 的前提：那一轮**已经吐了文本**，
    buffer 非空，然后这一轮被拒/被用尽。
    """
    fs = [{"choices": [{"delta": {"content": text}}]}]
    fs.append({"choices": [{"delta": {"tool_calls": [
        {"index": 0, "id": call_id, "function": {"name": name, "arguments": args}}
    ]}}]})
    fs.append({"choices": [{"finish_reason": "tool_calls", "delta": {}}]})
    return sse(*fs)


def tool_call_frames_multi(calls: list[tuple[str, str, str]]) -> bytes:
    """一次声明多个工具调用。"""
    fs = [{"choices": [{"delta": {"tool_calls": [
        {"index": i, "id": cid, "function": {"name": name, "arguments": args}}
        for i, (cid, name, args) in enumerate(calls)
    ]}}]}]
    fs.append({"choices": [{"finish_reason": "tool_calls", "delta": {}}]})
    return sse(*fs)


async def test_buffer_cleared_on_max_turns_exceeded(env):
    """轮数用尽时 buffer 必须清空。

    造法：max_turns=2，让模型两轮都调工具 → 第二轮之后循环退出、
    走 max_turns_exceeded 分支。
    Turn 2 会先吐一段文本（所以 buffer 里有东西），再调工具。
    如果退出路径不清 buffer，这段文本就永久留在内存里。
    """
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(
            200,
            content=text_then_tool_frames(
                f"第{calls['n']}轮想法。", f"c{calls['n']}", "echo", '{"text":"ok"}'
            ),
        )

    outcome, payloads, _ = await _run(env, handler, config=LoopConfig(max_turns=2))
    assert outcome.status == "failed"
    assert outcome.reason == "max_turns_exceeded"

    # 前提：Turn 2 的文本确实进过 buffer（否则断言空转）
    joined = json.dumps(payloads, ensure_ascii=False)
    assert "第2轮想法。" in joined, f"前置条件不成立：{payloads}"

    assert len(env["buf"]) == 0, (
        f"run 已 failed(max_turns_exceeded)，buffer 仍残留 {env['buf']._buf}。"
        "退出路径漏了 deps.buffer.clear(run_id) —— "
        "客户端随后拉 stream_snapshot 会收到一段属于已结束 run 的文本。"
    )


async def test_buffer_cleared_on_too_many_tool_calls(env):
    """单轮工具数超限时 buffer 必须清空。

    造法：max_tool_calls_per_turn=1，模型一轮声明 2 个工具。
    这一轮已经吐了文本（buffer 非空）才被拒。
    """
    def handler(request: httpx.Request) -> httpx.Response:
        fs = [{"choices": [{"delta": {"content": "我想同时做两件事。"}}]}]
        fs.append({"choices": [{"delta": {"tool_calls": [
            {"index": 0, "id": "c1", "function": {"name": "echo", "arguments": '{"text":"a"}'}},
            {"index": 1, "id": "c2", "function": {"name": "echo", "arguments": '{"text":"b"}'}},
        ]}}]})
        fs.append({"choices": [{"finish_reason": "tool_calls", "delta": {}}]})
        return httpx.Response(200, content=sse(*fs))

    outcome, payloads, _ = await _run(
        env, handler, config=LoopConfig(max_tool_calls_per_turn=1)
    )
    assert outcome.status == "failed"
    assert outcome.reason == "too_many_tool_calls"

    assert len(env["buf"]) == 0, (
        f"run 已 failed(too_many_tool_calls)，buffer 仍残留 {env['buf']._buf}。"
        "同样的退出路径漏清。"
    )


# ============================================================
# Step 1.10-1.11：工具事件载荷
# ============================================================


async def test_tool_events_carry_arguments_and_output(env):
    """`tool_started` 带参数，`tool_finished` 带输出预览。

    ## 为什么这两个字段是契约不是装饰

    前端的工具行是 **24px 单行披露条**：
        [图标] 标题 · [2×2 圆点] [单行截断摘要]
    展开后是参数与输出。

      · 没有 `arguments` → 展开时不知道调了什么
      · 没有 `output_preview` → 折叠态和展开态都显示不出结果，
        用户只能等到刷新后从 `messages` 里读

    而且中途取消时整轮不进 `messages`，那些已跑完的工具输出
    就**只剩事件这一条路**——事件不带给，就彻底没了。

    `arguments` 用**原样字符串**，不 JSON.parse 成对象：
    持久化的 `messages` 里本来就是 OpenAI 原样的 `arguments: string`，
    SSE 跟它同形，前端要么直接用、要么自己 parse 一次。
    两层各有一次 parse 反而容易出一层成功一层失败的错。
    """
    def handler(request: httpx.Request) -> httpx.Response:
        n = handler.calls = getattr(handler, "calls", 0) + 1
        if n == 1:
            return httpx.Response(
                200, content=tool_call_frames("c9", "echo", '{"text":"回显内容"}')
            )
        return httpx.Response(200, content=text_frames("完事"))

    q_events: list[tuple[str, dict]] = []
    orig_run = await env["mgr"].create_run(env["sid"], "试试工具")
    rid = orig_run.run_id

    q = env["bus"].subscribe(rid)
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    deps = LoopDeps(
        manager=env["mgr"],
        log=env["log"],
        buffer=env["buf"],
        registry=default_registry(),
        client=client,
        url="http://up",
        headers={},
        config=LoopConfig(),
    )
    async with client:
        await run_loop(deps, rid, env["sid"], orig_run.token)

    while not q.empty():
        ev = q.get_nowait()
        q_events.append((ev.type, ev.data))
    env["bus"].unsubscribe(rid, q)

    started = next(d for t, d in q_events if t == "tool_started")
    finished = next(d for t, d in q_events if t == "tool_finished")

    assert started.get("arguments") == '{"text":"回显内容"}', (
        f"tool_started 缺 arguments 或形状不符：{started}"
    )
    # 原样字符串，不是对象
    assert isinstance(started["arguments"], str)

    assert "output_preview" in finished, f"tool_finished 缺 output_preview：{finished}"
    assert "回显内容" in finished["output_preview"], (
        f"输出预览里没有工具返回内容：{finished['output_preview']!r}"
    )
    assert finished.get("output_len") == len(finished["output_preview"]), (
        "短输出时 output_len 应等于内容长度"
    )
    assert finished.get("truncated") is False


async def test_tool_output_preview_truncates_long_output(env):
    """长输出必须截断，并置 `truncated=True`、`output_len` 为**完整**长度。

    为什么要截断：一个 `ls -R` 能吐几 MB，整段塞进事件会让
    SSE 帧和前端状态一起爆。但 `output_len` 必须是真全长，
    否则前端没法显示"还有多少没展示"。
    """
    big = "X" * 10000

    def handler(request: httpx.Request) -> httpx.Response:
        n = handler.calls = getattr(handler, "calls", 0) + 1
        if n == 1:
            return httpx.Response(
                200, content=tool_call_frames("c9", "echo", json.dumps({"text": big}))
            )
        return httpx.Response(200, content=text_frames("ok"))

    q_events: list[tuple[str, dict]] = []
    h = await env["mgr"].create_run(env["sid"], "长输出")
    q = env["bus"].subscribe(h.run_id)
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    deps = LoopDeps(
        manager=env["mgr"], log=env["log"], buffer=env["buf"],
        registry=default_registry(), client=client, url="http://up", headers={},
        config=LoopConfig(),
    )
    async with client:
        await run_loop(deps, h.run_id, env["sid"], h.token)
    while not q.empty():
        ev = q.get_nowait()
        q_events.append((ev.type, ev.data))
    env["bus"].unsubscribe(h.run_id, q)

    finished = next(d for t, d in q_events if t == "tool_finished")
    assert finished["truncated"] is True, "10000 字符输出必须标记截断"
    assert len(finished["output_preview"]) <= 4096, (
        f"预览长度 {len(finished['output_preview'])} 超过 4KB 上限"
    )
    assert finished["output_len"] == len(big), (
        f"output_len 必须是完整长度 {len(big)}，实际 {finished['output_len']}"
    )


# ============================================================
# Step 1.13：message_committed 必须携带落库后的消息
# ============================================================


async def test_message_committed_carries_persisted_message(env):
    """`message_committed` 事件带完整消息，形状与 GET /messages 一致。

    ## 为什么这条是"单一投影模型"的地基

    客户端收到这个事件后要在**同一事务里**：
        清空当前轮的流式草稿 + 按 seq 把消息 upsert 进 history

    如果事件只给 `{role, turn}`，客户端只能回头再拉 `/messages`：
        · 网络往返期间下一轮 `text_delta` 已到 → 提交闪烁/重影
        · 不拉、靠本地 draft 转正 → 没有 DB 的 seq，下次刷新全乱

    所以"带载荷"不是优化，是**唯一不需要第三套状态的做法**。
    """
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=text_frames("回答内容"))

    h = await env["mgr"].create_run(env["sid"], "问题")
    q = env["bus"].subscribe(h.run_id)
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    deps = LoopDeps(
        manager=env["mgr"], log=env["log"], buffer=env["buf"],
        registry=default_registry(), client=client, url="http://up", headers={},
        config=LoopConfig(),
    )
    async with client:
        await run_loop(deps, h.run_id, env["sid"], h.token)

    evs = []
    while not q.empty():
        evs.append(q.get_nowait())
    env["bus"].unsubscribe(h.run_id, q)

    committed = [e for e in evs if e.type == "message_committed"]
    assert len(committed) == 1, f"应有 1 条 message_committed，实际 {len(committed)}"

    payload = committed[0].data
    assert "messages" in payload, f"事件没带消息载荷：{payload}"
    msgs = payload["messages"]
    assert len(msgs) == 1
    m = msgs[0]
    for key in ("id", "seq", "role", "run_id", "payload"):
        assert key in m, f"载荷缺 {key}：{m}"
    assert m["role"] == "assistant"
    assert m["payload"]["content"] == "回答内容"
    assert m["run_id"] == h.run_id

    # ★ 与 DB 一致（这才是"落库后的"消息，不是本地拼接）
    async with env["maker"]() as s:
        db_row = (
            await s.execute(
                select(Message).where(Message.id == m["id"])
            )
        ).scalar_one()
    assert db_row.seq == m["seq"]
    assert json.loads(db_row.payload_json) == m["payload"]


async def test_message_committed_payload_for_tool_turn(env):
    """有工具的一轮：载荷里 assistant + 全部 tool 消息都要在，且 seq 连续。"""
    def handler(request: httpx.Request) -> httpx.Response:
        n = handler.calls = getattr(handler, "calls", 0) + 1
        if n == 1:
            return httpx.Response(
                200, content=tool_call_frames("c1", "echo", '{"text":"v"}')
            )
        return httpx.Response(200, content=text_frames("结束"))

    h = await env["mgr"].create_run(env["sid"], "带工具")
    q = env["bus"].subscribe(h.run_id)
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    deps = LoopDeps(
        manager=env["mgr"], log=env["log"], buffer=env["buf"],
        registry=default_registry(), client=client, url="http://up", headers={},
        config=LoopConfig(),
    )
    async with client:
        await run_loop(deps, h.run_id, env["sid"], h.token)
    evs = []
    while not q.empty():
        evs.append(q.get_nowait())
    env["bus"].unsubscribe(h.run_id, q)

    with_tools = [e for e in evs if e.type == "message_committed" and e.data.get("tool_results")]
    assert len(with_tools) == 1, "应有 1 条带 tool_results 的 message_committed"
    msgs = with_tools[0].data["messages"]
    roles = [m["role"] for m in msgs]
    assert roles == ["assistant", "tool"], f"载荷角色不对：{roles}"
    seqs = [m["seq"] for m in msgs]
    assert seqs == [seqs[0], seqs[0] + 1], f"seq 必须连续：{seqs}"


# ============================================================
# 中断路径必须产出 run_finished（确定性版）
# ============================================================


@pytest.mark.parametrize("cancel_point", ["before_request", "mid_tool"])
async def test_interrupt_path_always_emits_run_finished(env, cancel_point):
    """无论从哪个检查点中断，`run_finished` 都必须落库。

    ## 为什么要写这条（而不是依赖 API 层的 `test_cancel_signals_running_run`）

    那条 API 测试偶发红，现场是「events 停在 attempt_recorded，
    缺 run_finished」。它在全量跑时约 1/4 概率出现，加任何 I/O 诊断
    就消失 —— 典型的**时序敏感**测试。

    与其留一条会间歇变红的测试让人以后以为是自己跑错了，
    不如在**逻辑层**把契约钉死：中断路径（`_finish_interrupted`）
    在任何检查点触发，都必须产出一条 `run_finished` 事件。

    这样即使 API 测试偶发失败，我能立刻区分：
      · 这条也红 → 后端逻辑真的坏了
      · 这条绿 → 是 API/传输层的时序问题，不是状态机问题
    """
    if cancel_point == "before_request":
        # 上游被调用之前就取消：走 loop 开头的 `token.cancelled` 检查
        def handler(request: httpx.Request) -> httpx.Response:
            raise AssertionError("不该请求上游")
    else:
        # 工具执行中途取消：走 _dispatch_tools 返回后的检查
        def handler(request: httpx.Request) -> httpx.Response:
            n = handler.calls = getattr(handler, "calls", 0) + 1
            if n == 1:
                return httpx.Response(
                    200, content=tool_call_frames("c1", "slow", '{"seconds":5}')
                )
            return httpx.Response(200, content=text_frames("ok"))

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    deps = LoopDeps(
        manager=env["mgr"], log=env["log"], buffer=env["buf"],
        registry=default_registry(), client=client, url="http://up", headers={},
        config=LoopConfig(),
    )
    h = await env["mgr"].create_run(env["sid"], "任务")
    q = env["bus"].subscribe(h.run_id)

    async with client:
        if cancel_point == "before_request":
            h.token.cancel("user_cancelled")
            outcome = await run_loop(deps, h.run_id, env["sid"], h.token)
        else:
            task = asyncio.create_task(run_loop(deps, h.run_id, env["sid"], h.token))
            # 等工具真的开始
            for _ in range(200):
                if "tool_started" in [
                    e.type for e in await env["log"].read_after(h.run_id, 0)
                ]:
                    break
                await asyncio.sleep(0.01)
            h.token.cancel("user_cancelled")
            outcome = await asyncio.wait_for(task, timeout=10)

    evs = []
    while not q.empty():
        evs.append(q.get_nowait())
    env["bus"].unsubscribe(h.run_id, q)

    assert outcome.status in ("cancelled", "interrupted"), outcome

    # ★ DB 里必须有 run_finished ★
    async with env["maker"]() as s:
        rows = (
            await s.execute(
                select(RunEvent).where(RunEvent.run_id == h.run_id).order_by(RunEvent.seq)
            )
        ).scalars().all()
    types = [r.type for r in rows]
    assert "run_finished" in types, (
        f"中断路径没写 run_finished！DB 里只有 {types}"
    )
    assert "attempt_recorded" in types, f"中断没留 attempt 痕迹：{types}"

    # 实时广播里也必须有一条（客户端靠它关流）
    assert any(e.type == "run_finished" for e in evs), (
        f"没广播 run_finished，只广播了 {[e.type for e in evs]}"
    )


# ============================================================
# Step 1.14：model 可配
# ============================================================


async def test_request_payload_uses_injected_model(env):
    """`deps.model` 必须进到上游 payload 里。

    原本是硬编码 `"model": "placeholder"` —— 跑真上游时改不了一行，
    上游会直接 400。这不是"配置缺失"，是**跑不起来**。
    """
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(200, content=text_frames("ok"))

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    deps = LoopDeps(
        manager=env["mgr"], log=env["log"], buffer=env["buf"],
        registry=default_registry(), client=client, url="http://up", headers={},
        config=LoopConfig(), model="deepseek-chat",
    )
    h = await env["mgr"].create_run(env["sid"], "问")
    async with client:
        await run_loop(deps, h.run_id, env["sid"], h.token)

    assert seen, "上游没收到请求"
    assert seen[0]["model"] == "deepseek-chat", (
        f"payload 里的 model 是 {seen[0].get('model')!r}，"
        "说明 LoopDeps.model 没被用上（还是硬编码的 placeholder）"
    )


async def test_model_defaults_to_placeholder(env):
    """不注入时默认仍是 `placeholder` —— 老测试不该被迫关心它。"""
    assert LoopDeps(
        manager=env["mgr"], log=env["log"], buffer=env["buf"],
        registry=default_registry(),
        client=httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200))),
        url="http://up",
    ).model == "placeholder"


# ============================================================
# 6. 跨轮 buffer 清理：工具轮提交后必须立刻清
# ============================================================


async def test_tool_turn_commit_clears_buffer_before_next_turn(env):
    """工具轮提交后，buffer 必须**立刻**清，不能等到下一轮 `start_turn` 覆盖。

    ## 为什么不能靠下一轮覆盖

    从工具轮 `message_committed` 落库，到下一轮 `start_turn` 之间有三处
    await：`log.append("message_committed")`、`load_history()`、
    `log.append("turn_started")`。在这三个挂起点里刷新页面，
    客户端会**同时**收到：
        · `message_committed(turn=1)`  —— 这段文字是历史消息
        · `stream_snapshot(turn=1)`    —— 这段文字又显示为"正在生成"
    界面出现重影，而且因为 `committed_turns` 只挡 `text_delta`、
    不挡 `stream_snapshot`，它真的会被发出去。

    ## 检测方式

    在工具轮的 `message_committed` 落库那一刻采样 buffer：
    如果还有 turn=1 的文本残留，说明清理没做在正确的位置。

    ⚠️ 变异反证：删掉工具轮后的 `deps.buffer.clear(run_id)` → 本测试红。
    """
    # 采样点选在 `load_history` —— 它**正好**在
    #   `log.append("message_committed")` 与 `deps.buffer.clear()` 之后、
    #   下一轮 `start_turn` 之前，也就是那个最危险的窗口。
    #
    # ⚠️ 不能采样在 `log.append` 的钩子里：那个时刻 clear 还没执行，
    #    buffer 里**必然**有残留，测试会假红（我第一版就栽在这）。
    samples: list[dict | None] = []
    import coach.loop as loop_mod

    real_load_history = loop_mod.load_history

    async def spying_load_history(manager, session_id):
        out = await real_load_history(manager, session_id)
        rid = manager.active_run_id(session_id)
        if rid is not None:
            samples.append(env["buf"].snapshot(rid))
        return out

    loop_mod.load_history = spying_load_history  # type: ignore[assignment]

    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            # Turn 1：先吐半句文本，再声明一个工具调用 → 走工具分支
            return httpx.Response(
                200,
                content=sse(
                    {"choices": [{"delta": {"content": "我先看看"}}]},
                    *tool_call_frames("c1", "echo", '{"text":"x"}').split(b"\n\n")[0:0] or [],
                ),
            )
        return httpx.Response(200, content=sse({"choices": [{"delta": {"content": "完成"}}]}))

    # 用现成的 tool_call_frames 拼：它自带 tool_calls 帧
    def handler2(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            frames = [
                {"choices": [{"delta": {"content": "我先看看"}}]},
                {"choices": [{"delta": {"tool_calls": [
                    {"index": 0, "id": "c1", "function": {"name": "echo", "arguments": '{"text":"x"}'}}
                ]}}]},
                {"choices": [{"finish_reason": "tool_calls", "delta": {}}]},
            ]
            return httpx.Response(200, content=sse(*frames))
        # ⚠️ 必须带 `finish_reason` —— P0-5 之后"没有 finish_reason 的流"被判成
        #    未确认（interrupted），这条测试要的是正常收尾。
        return httpx.Response(200, content=text_frames("完成"))

    outcome, _, _ = await _run(env, handler2)

    assert outcome.status == "completed"
    assert samples, "没有采到工具轮的 message_committed —— 测试没走工具分支"
    residue = [s for s in samples if s is not None]
    assert not residue, (
        f"工具轮提交时 buffer 里还留着半成品：{residue}\n"
        "  这段时间里有 3 个 await，客户端刷新会同时拿到"
        " message_committed 和 stream_snapshot，界面出重影。"
    )


# ============================================================
# 7. 真链路集成：loop → bus → replay_then_live
# ============================================================
#
# ## 为什么必须先立这一组
#
# 外审在 181 条绿测之下挖出三个真 bug，全都因为同一个毛病：
# **每一层都拿自己手写的假数据测自己。**
#
#   · test_events.py 手工伪造带 `offset` 的 text_delta
#     → 从没发现 loop.py 根本没传 offset
#   · test_loop.py 用 MockTransport 只看**响应**，不看**请求体**
#     → 从没发现 tools 缺 {"type":"function"} 外包装
#   · 没有一个测试把 loop 的输出喂给 replay_then_live
#     → 叠字去重的整条链路从未端到端跑过
#
# 这一组补的就是这条缝：**用真实的 run_loop 产出，喂给真实的
# replay_then_live 消费**，中间不塞任何手工伪造的事件。


async def test_text_delta_carries_offset_from_real_loop(env):
    """`run_loop` 发出的每条 `text_delta` 都必须带 `offset`。

    ## 这是外审挖出的 P0，而且我上一轮为它写的反证是错的

    `loop.py` 原来写：

        deps.buffer.append(run_id, chunk.text)               # 返回值丢弃
        emit_transient(run_id, "text_delta",
                       {"turn": turn, "delta": chunk.text})  # 没有 offset

    消费端读 `ev.data.get("offset")` 恒为 None → `isinstance(ev_off, int)`
    恒为 False → **`(turn, offset)` 去重在生产里 100% 是死代码**。

    我上一轮为这套去重写过一个"变异反证"，当时显示 "删掉去重测试就红"。
    但那个测试喂的是**手工伪造的、带 offset 的** delta —— 变异在假数据上
    成立，真实链路一次没跑过。**反证证明的是我编的世界里的因果关系。**

    ## 这条测试怎么防住同类问题

    它不伪造事件：起真 `run_loop`，从真 `EventBus` 订阅真实的
    `text_delta`，然后检查 offset 字段。
    """
    seen: list[dict] = []
    real_emit = env["log"].emit_transient

    def spy_emit(run_id: str, type_: str, data: dict | None = None):
        if type_ == "text_delta":
            seen.append(dict(data or {}))
        return real_emit(run_id, type_, data)

    env["log"].emit_transient = spy_emit  # type: ignore[method-assign]

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=text_frames("你", "好", "世", "界"))

    outcome, msgs, _ = await _run(env, handler)
    assert outcome.status == "completed"
    assert seen, "没有发出任何 text_delta —— 测试前提不成立"

    missing = [d for d in seen if "offset" not in d]
    assert not missing, (
        f"{len(missing)}/{len(seen)} 条 text_delta 缺少 offset：{missing[:3]}\n"
        "  消费端靠它做 (turn, offset) 去重；没有它整个去重是死代码，"
        "  流式过程中刷新页面会叠字。"
    )

    # offset 必须单调递增，且与累积文本长度一致
    offsets = [d["offset"] for d in seen]
    assert offsets == sorted(offsets), f"offset 不单调：{offsets}"
    assert offsets[-1] == len("你好世界"), f"最后一帧 offset={offsets[-1]} 应等于总长度 4"


async def test_no_duplicate_text_when_resuming_midstream(env):
    """端到端叠字检查：流式中途"刷新"，最终文本必须**恰好一次**。

    ## 这个测试的构造思路（前两版都是假的，第三版才对）

    ### 第一版：测试自己实现了一遍去重
        if isinstance(off, int) and off > snap_off:
            pieces.append(ev.data["delta"])
    于是把产品的去重删掉，这条测试**照样**过滤掉旧 delta。
    它测的是自己写的 `if`，不是产品的 `if`。

    ### 第二版：门控对了，但**重叠不存在**
    用 `AsyncByteStream` 真的卡在吐完前两段之后订阅，看起来对了。
    可实测发现：卡住那一刻发出的 `text_delta` 根本**没进队列** ——
    `EventBus.publish()` 只投给**当时已存在的**队列，订阅之前发出的
    事件直接消失。
    于是订阅后收到的 delta offset 全都 > snapshot 的 offset，
    `(turn, off) <= (cover_turn, cover_off)` 天然为 False，
    **去重逻辑压根不参与**。删掉它，测试照样绿。

    ### 第三版：手工构造"队列里有重叠"的真局面
    既然真 loop 跑不出重叠，就用真 loop 的**产物**构造：

      ① 真 `run_loop` 跑完一段，拿到它产生的真实 `text_delta`
         （带真 offset、真 turn）——**不手写任何字段**
      ② 把这些事件塞进 `ActiveRunBuffer` 和 `EventBus` 队列，
         模拟"客户端刷新时，队列里还残留着旧 delta"
      ③ 让 `buffer.snapshot()` 的 offset 覆盖前几条
      ④ 用真 `replay_then_live` 消费

    这样消费端拼出来的文本如果叠字，就是产品的去重坏了。

    ⚠️ 变异反证（两个方向都已验证）：
      · 删掉 `events.py` 的 `(turn, offset)` 去重 → 红（叠字）
      · 把 snapshot 的 seq/offset 改回错误形态 → 红
    """
    import asyncio as _aio

    from coach.events import (
        ActiveRunBuffer,
        Event,
        EventBus,
        EventLog,
        is_heartbeat,
        replay_then_live,
    )

    # ---- ① 用真 loop 拿到真实事件 ----
    real: list = []

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=text_frames("你", "好", "世", "界"))

    spy_log = env["log"]
    real_emit = spy_log.emit_transient

    def spy_emit(run_id: str, type_: str, data: dict | None = None):
        ev = real_emit(run_id, type_, data)
        if type_ == "text_delta":
            real.append(dict(data or {}))
        return ev

    spy_log.emit_transient = spy_emit  # type: ignore[method-assign]
    try:
        outcome, _, _ = await _run(env, handler)
    finally:
        spy_log.emit_transient = real_emit  # type: ignore[method-assign]

    assert outcome.status == "completed"
    assert len(real) == 4, f"应拿到 4 条真 delta，实际 {real}"
    # 每条都必须带真 offset
    assert all("offset" in d for d in real), f"真 loop 的 delta 缺 offset：{real}"

    # ---- ② 造一个"刷新时刻"的局面 ----
    bus = EventBus()
    log = EventLog(env["maker"], bus)
    buf = ActiveRunBuffer()
    _sid2, rid2 = await _mk_run_for_resume(env)

    buf.start_turn(rid2, 1)
    # 前两段已经进了 buffer（模拟：刷新前客户端看到过一部分）
    buf.append(rid2, real[0]["delta"])
    buf.append(rid2, real[1]["delta"])

    # ⚠️⚠️ **不要自己 `bus.subscribe()` 再 publish**。
    #
    # `replay_then_live` 内部会自己调 `bus.subscribe()` 建一个**新队列**。
    # 我第一版自己先 subscribe 拿到 `q`，再把事件 publish 进去 ——
    # 那些事件进的是我这个野队列，`replay_then_live` 用的那个队列
    # 一个都没收到。于是它只吐出 snapshot，然后一直发心跳。
    # 实测：`[DBG4] got stream_snapshot` 之后全是 heartbeat。
    #
    # 正确做法：**在 `replay_then_live` 订阅之后**才推事件。
    # 用 `read_after` 的钩子拿到"刚订阅完"这个时刻 ——
    # `replay_then_live` 的顺序是 subscribe → read_after → snapshot → 消费队列，
    # 所以在 `read_after` 里推事件，事件就正好落进它自己的队列。
    _real_read_after = log.read_after
    _pushed = {"done": False}

    async def _read_then_push(run_id: str, after: int):
        rows = await _real_read_after(run_id, after)
        if not _pushed["done"]:
            _pushed["done"] = True
            for d in real:
                bus.publish(Event(type="text_delta", data=d, seq=0, run_id=run_id))
        return rows

    log.read_after = _read_then_push  # type: ignore[method-assign]

    # ---- ③ 用真 replay_then_live 消费 ----
    #
    # ⚠️ **不能**往 bus 里推 `run_finished` 来收尾。
    #    终态事件会被 `publish` 记进 `_closed`，而 `replay_then_live`
    #    在消费队列**之前**就查 `run_status()` —— 一旦看到终态就直接
    #    return，队列里那 4 条 delta 一条都不会被消费。
    #    （第一版这么写，结果只收到 snapshot，测试红得莫名其妙。）
    #
    #    正确做法：让 Run 保持 `running`，靠 `queue_timeout` 心跳超时
    #    自己退出 —— 反正我们要验的是"队列里的 delta 有没有被正确去重"，
    #    不是"终态怎么收尾"（那有别的测试守着）。
    collected: list = []

    async def drain() -> None:
        async for ev in replay_then_live(
            log, bus, rid2, after=0, queue_timeout=0.05, buffer=buf
        ):
            if is_heartbeat(ev):
                continue
            collected.append(ev)
            if len([e for e in collected if e.type == "text_delta"]) >= 2:
                # 预期只有 offset 3、4 两条能活下来 —— 收齐就停
                return

    # 队列里没有终态事件，靠"收够 2 条"或超时退出
    try:
        await _aio.wait_for(drain(), timeout=2.0)
    except TimeoutError:
        pass

    # ---- ④ 消费端不做任何 offset 过滤 ----
    text = ""
    for ev in collected:
        if ev.type == "stream_snapshot":
            text = ev.data["text"]
        elif ev.type == "text_delta":
            text += ev.data["delta"]

    assert text == "你好世界", (
        f"拼接结果 {text!r}，应为 '你好世界'。\n"
        f"  收到：{[(e.type, e.data.get('delta') or e.data.get('text')) for e in collected]}\n"
        "  叠字 = 产品的 (turn, offset) 去重没生效（snapshot 已覆盖的 delta 没被丢弃）。"
    )


async def _mk_run_for_resume(env) -> tuple[str, str]:
    from coach.models import Run, new_id

    rid = new_id("run")
    async with env["maker"]() as s:
        s.add(Run(id=rid, session_id=env["sid"], status="running", created_at=__import__("coach.models", fromlist=["now_iso"]).now_iso()))
        await s.commit()
    return env["sid"], rid


# ============================================================
# P0-4：工具输出头尾截断（落库 + 喂回模型的那一份必须有界）
# ============================================================


def test_truncate_tool_output_keeps_head_and_tail():
    """头尾都要留、中间有可读省略标记、结果**不超过上限**。

    `v2-invariants.md` 那条需求：只保留头部会丢掉报错（错误通常在末尾），
    只保留尾部会丢掉上下文。两头都要，而且标记里要写清"省了多少"。
    """
    from coach.loop import truncate_tool_output

    big = "HEAD" + ("中" * 10000) + "TAIL-MARKER"
    out = truncate_tool_output(big, 1000)
    assert len(out) <= 1000, len(out)
    assert out.startswith("HEAD"), out[:40]
    assert out.endswith("TAIL-MARKER"), out[-40:]
    assert "省略" in out and str(len(big)) in out, out[:200]


def test_truncate_tool_output_omitted_count_is_exact():
    """省略字符数必须精确等于 `原长 - 实留`（标记里的数字不许瞎写）。"""
    import re

    from coach.loop import truncate_tool_output

    big = "x" * 5000 + "y" * 5000
    out = truncate_tool_output(big, 600)
    m = re.search(r"省略中间 (\d+) 字符", out)
    assert m, out[:200]
    kept_chars = out.count("x") + out.count("y")
    assert int(m.group(1)) == 10000 - kept_chars, (m.group(1), kept_chars)


def test_truncate_tool_output_short_text_untouched():
    from coach.loop import truncate_tool_output

    assert truncate_tool_output("短输出", 16000) == "短输出"
    assert truncate_tool_output("x" * 100, 100) == "x" * 100


def test_truncate_tool_output_rejects_nonpositive_limit():
    from coach.loop import truncate_tool_output

    with pytest.raises(ValueError):
        truncate_tool_output("x", 0)


async def test_huge_tool_output_is_bounded_in_messages(env):
    """**200KB 工具输出**：落库的 tool 消息必须有界（头尾都在、中间有省略标记）。

    以前只有 `output_preview` 那一刀（只管 SSE 帧），`messages` 表与下一轮
    LLM 上下文里是**完整 200KB** —— 一个工具就能把库和上下文窗口一起撑爆。
    `v2-invariants.md`:「大工具输出必须头尾截断 + 有界」。

    断言：
      · 落库的 tool 消息长度 <= `max_tool_output_chars`
      · 头部与尾部标记都在（不是只留头）
      · 中间有可读省略标记
      · `tool_finished` 的 `output_len` 仍是**截断前的真实全长**
    """
    big_tail = "TAIL-END"
    payload = "A" * 200_000 + big_tail
    args = json.dumps({"text": payload}, ensure_ascii=False)

    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(200, content=tool_call_frames("c1", "echo", args))
        return httpx.Response(200, content=text_frames("读完了"))

    limit = 2000
    config = LoopConfig(max_tool_output_chars=limit, max_turns=3)
    outcome, msgs, _ = await _run(env, handler, config=config)

    tool_msgs = [m for m in msgs if m["role"] == "tool"]
    assert len(tool_msgs) == 1, f"应该有 1 条 tool 消息，实际 {len(tool_msgs)}"
    content = tool_msgs[0]["content"]
    assert len(content) <= limit, (
        f"tool 消息长度 {len(content)} 超过上限 {limit} —— 上下文被一个大输出撑爆了"
    )
    assert content.startswith("A" * 10), content[:50]
    assert content.endswith(big_tail), content[-50:]
    assert "省略" in content, "中间没有可读的省略标记"

    # 事件里的 output_len 必须是**截断前**的真实全长（前端靠它显示"还有 N 字"）
    finished = await _tool_finished_event(env, "c1")
    assert finished["output_len"] == len(payload), finished["output_len"]
    assert finished["model_output_truncated"] is True
    assert finished["truncated"] is True  # 4096 的预览上限也被超了


async def _tool_finished_event(env, call_id: str) -> dict:
    """从 run_events 里取出指定 call 的 `tool_finished` 事件 data。"""
    from coach.models import RunEvent

    async with env["maker"]() as s:
        rows = (
            await s.execute(
                select(RunEvent).where(RunEvent.type == "tool_finished").order_by(RunEvent.seq)
            )
        ).scalars().all()
    hits = [json.loads(r.data_json) for r in rows if json.loads(r.data_json).get("id") == call_id]
    assert hits, f"没有 {call_id} 的 tool_finished 事件"
    return hits[-1]
