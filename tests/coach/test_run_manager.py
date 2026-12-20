"""RunManager 测试：单活、CAS、协作式取消、崩溃收尾。

## 这个文件里最重要的是 CAS 与协作式取消两条

它们是**只有异步后端才会遇到**的问题，v1 的同步单线程实现里根本
不存在。也就是说：这两条不是"抄来的好实践"，是换底座之后必须
自己解决的新问题。
"""

from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from coach.events import ActiveRunBuffer, EventBus, EventLog, build_event
from coach.models import (
    install_pragmas,
    Approval,
    Attempt,
    Base,
    Message,
    Run,
    RunEvent,
    Session,
    new_id,
    now_iso,
)
from coach.run_manager import (
    CancelToken,
    RunConflictError,
    RunManager,
    SessionNotFoundError,
    run_in_background,
)


@pytest.fixture
async def env(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'test.db'}")
    install_pragmas(engine)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    bus, log, buf = EventBus(), None, ActiveRunBuffer()
    log = EventLog(maker, bus)
    mgr = RunManager(maker, bus, log, buf)
    sid = new_id("sess")
    async with maker() as s:
        s.add(Session(id=sid, user_id="owner", title="t", created_at=now_iso(), updated_at=now_iso()))
        await s.commit()
    try:
        yield {"maker": maker, "bus": bus, "log": log, "mgr": mgr, "sid": sid, "buf": buf}
    finally:
        await engine.dispose()


async def _status(env, run_id: str) -> str | None:
    async with env["maker"]() as s:
        return (await s.execute(select(Run.status).where(Run.id == run_id))).scalar_one_or_none()


# ============================================================
# 1. 创建与单活
# ============================================================


async def test_create_run_writes_user_message(env):
    h = await env["mgr"].create_run(env["sid"], "你好")
    async with env["maker"]() as s:
        msgs = (await s.execute(select(Message))).scalars().all()
    assert len(msgs) == 1
    assert msgs[0].role == "user"
    assert h.run_id == msgs[0].run_id


async def test_second_run_in_same_session_conflicts(env):
    """同 session 第二条 Run → RunConflictError，且带 active_run_id。

    带 id 很重要：只回 409 的 API 会逼客户端去猜该取消哪一条。
    """
    h = await env["mgr"].create_run(env["sid"], "第一条")
    with pytest.raises(RunConflictError) as ei:
        await env["mgr"].create_run(env["sid"], "第二条")
    assert ei.value.active_run_id == h.run_id


async def test_conflict_does_not_leave_orphan_user_message(env):
    """被拒的请求**不许**往 messages 里塞 user 消息。

    顺序错了（先落消息再抢约束）的后果：历史里出现一个永远不会有
    回答的提问。用户看到它，会以为"消息丢了"。
    """
    await env["mgr"].create_run(env["sid"], "第一条")
    with pytest.raises(RunConflictError):
        await env["mgr"].create_run(env["sid"], "第二条")
    async with env["maker"]() as s:
        n = (await s.execute(select(func.count()).select_from(Message))).scalar_one()
    assert n == 1, f"被拒的请求留下了消息，现在有 {n} 条"


async def test_different_sessions_do_not_conflict(env):
    """跨 session 并发 —— 这是 v1 全局 _ASK_LOCK 剥夺的能力。"""
    sid2 = new_id("sess")
    async with env["maker"]() as s:
        s.add(Session(id=sid2, user_id="owner", title="t2", created_at=now_iso(), updated_at=now_iso()))
        await s.commit()

    h1 = await env["mgr"].create_run(env["sid"], "A")
    h2 = await env["mgr"].create_run(sid2, "B")
    assert h1.run_id != h2.run_id
    assert env["mgr"].active_count == 2


async def test_missing_session_raises(env):
    with pytest.raises(SessionNotFoundError):
        await env["mgr"].create_run("sess_nope", "x")


async def test_concurrent_create_only_one_wins(env):
    """并发创建：恰好一个成功，其余 RunConflictError。

    应用层预检挡不住这个 —— 两个协程可能同时通过 `_by_session` 检查。
    最终正确性靠数据库唯一索引，这里验证那个兜底真的生效。
    """
    results: list[str] = []

    async def try_create(tag: str):
        try:
            await env["mgr"].create_run(env["sid"], tag)
            results.append("ok")
        except RunConflictError:
            results.append("rejected")
        # ⚠️⚠️ **不能**写 `except (RunConflictError, Exception)`。
        #    那样任何异常都会被当成"正常的并发拒绝" —— 数据库报错、
        #    代码 TypeError、字段拼错，全部静默变成 "rejected"，
        #    而 `results.count("ok") == 1` 照样成立，测试**永远绿**。
        #    我原来就是这么写的，等于这条测试根本不能失败。
        #
        #    现在只放行 RunConflictError；其他异常照常冒泡，让测试红。

    await asyncio.gather(try_create("a"), try_create("b"), try_create("c"))
    assert results.count("ok") == 1, results
    assert results.count("rejected") == 2, results
    async with env["maker"]() as s:
        active = (
            await s.execute(select(func.count()).select_from(Run).where(Run.status == "running"))
        ).scalar_one()
    assert active == 1


# ============================================================
# 2. CAS：晚到的取消不许覆盖已完成
# ============================================================


async def test_finish_is_cas_late_cancel_cannot_overwrite(env):
    """**核心 CAS 测试**：已完成之后，finish('cancelled') 必须无效。

    没有 `AND status='running'` 的后果：
        Run 自然完成（completed）
        2ms 后 cancel 到达
        → 覆盖成 cancelled
        → "这次成功了没有"这个事实永久丢失
    """
    h = await env["mgr"].create_run(env["sid"], "x")
    ok1 = await env["mgr"].finish(h.run_id, "completed", "done")
    assert ok1 is True

    ok2 = await env["mgr"].finish(h.run_id, "cancelled", "user_cancelled")
    assert ok2 is False, "晚到的取消把 completed 覆盖了 —— CAS 失效"
    assert await _status(env, h.run_id) == "completed"


async def test_finish_covers_waiting_approval(env):
    """**外审 bug #5**：CAS 必须覆盖 `waiting_approval`，不能只写 `running`。

    改动前 `WHERE status == "running"`，于是挂起等审批的 Run
    在用户点取消时 `finish()` 返回 False、状态不变，
    而它仍被部分唯一索引算作活跃 → **会话被永久锁死**：
    既不能取消，也不能新建。

    M1 还没有审批流程所以跑不到；M2 一接 approval 它就是死角。
    """
    rid = new_id("run")
    async with env["maker"]() as s:
        s.add(Run(id=rid, session_id=env["sid"], status="waiting_approval", created_at=now_iso()))
        await s.commit()

    changed = await env["mgr"].finish(rid, "cancelled", "user_cancelled")
    assert changed is True, "waiting_approval 下 finish 无效 —— 该会话会被永久锁死"
    assert await _status(env, rid) == "cancelled"


async def test_finish_returns_false_is_not_error(env):
    """CAS 返回 False 是竞态的正常结局，不是错误。

    这条护的是调用方：如果 `run_in_background` 的 finally 里
    把 False 当异常处理，每次正常结束都会报一次假错误。
    """
    h = await env["mgr"].create_run(env["sid"], "x")
    await env["mgr"].finish(h.run_id, "completed", "done")
    second = await env["mgr"].finish(h.run_id, "interrupted", "unfinished")
    assert second is False
    assert await _status(env, h.run_id) == "completed"


async def test_finish_requires_terminal_status(env):
    h = await env["mgr"].create_run(env["sid"], "x")
    with pytest.raises(ValueError, match="非法终态"):
        await env["mgr"].finish(h.run_id, "running", "x")


async def test_finish_clears_session_mapping_so_new_run_allowed(env):
    """收尾后同 session 必须能开新 Run（映射清干净了）。"""
    h = await env["mgr"].create_run(env["sid"], "1")
    await env["mgr"].finish(h.run_id, "completed", "done")
    h2 = await env["mgr"].create_run(env["sid"], "2")
    assert h2.run_id != h.run_id


async def test_finish_emits_run_finished_event(env):
    h = await env["mgr"].create_run(env["sid"], "x")
    await env["mgr"].finish(h.run_id, "completed", "done")
    events = await env["log"].read_after(h.run_id, 0)
    types = [e.type for e in events]
    assert types == ["run_started", "run_finished"], types
    assert events[-1].data["status"] == "completed"


# ============================================================
# 3. CancelToken
# ============================================================


async def test_cancel_token_sleep_is_interruptible():
    """可打断的 sleep：取消后立刻返回，不等满时长。"""
    tok = CancelToken()

    async def canceller():
        await asyncio.sleep(0.01)
        tok.cancel()

    asyncio.create_task(canceller())
    t0 = asyncio.get_running_loop().time()
    cancelled = await tok.sleep(5.0)
    elapsed = asyncio.get_running_loop().time() - t0
    assert cancelled is True
    assert elapsed < 1.0, f"取消延迟 {elapsed:.2f}s —— sleep 没被打断"


async def test_cancel_token_first_reason_wins():
    """第一次取消的原因不被后续覆盖。

    场景：用户点了停止（user_cancelled），随后服务收到 SIGTERM
    （shutdown）又 cancel 一次。真实起因是用户，不该被记成 shutdown。
    """
    tok = CancelToken()
    tok.cancel("user_cancelled")
    tok.cancel("shutdown")
    assert tok.reason == "user_cancelled"


async def test_cancel_token_sleep_returns_false_when_not_cancelled():
    tok = CancelToken()
    assert await tok.sleep(0.01) is False


# ============================================================
# 4. 协作式取消：收尾走正常控制流
# ============================================================


async def test_cancel_signals_but_does_not_kill_task(env):
    """`manager.cancel()` 只发信号，**不 cancel 任务**。

    如果它 cancel 任务，验收标准里"中断后 messages 零悬空 tool_call"
    就不可保证了 —— 任务被砍在半路，收尾逻辑没机会跑。
    """
    h = await env["mgr"].create_run(env["sid"], "x")
    started = asyncio.Event()
    finished_normally = asyncio.Event()

    async def body():
        started.set()
        # 模拟主循环：每个检查点看一次取消信号
        for _ in range(100):
            if await h.token.sleep(0.01):
                # 走了正常控制流 —— 还来得及做收尾
                await env["mgr"].finish(h.run_id, "cancelled", h.token.reason)
                finished_normally.set()
                return
        await env["mgr"].finish(h.run_id, "completed", "done")

    h.task = asyncio.create_task(run_in_background(env["mgr"], h, body))
    await started.wait()
    await env["mgr"].cancel(h.run_id)

    await asyncio.wait_for(finished_normally.wait(), timeout=2)
    await asyncio.wait_for(h.task, timeout=2)
    assert await _status(env, h.run_id) == "cancelled"
    assert h.task.cancelled() is False, "任务被真正 cancel 了 —— 收尾没有机会跑"


async def test_cancel_after_finish_is_noop(env):
    """Run 已收尾 → cancel 返回 False 且不改状态。"""
    h = await env["mgr"].create_run(env["sid"], "x")
    await env["mgr"].finish(h.run_id, "completed", "done")
    assert await env["mgr"].cancel(h.run_id) is False
    assert await _status(env, h.run_id) == "completed"


# ============================================================
# 5. run_in_background：崩溃也收尾
# ============================================================


async def test_exception_in_body_still_finishes_run(env):
    """body 抛异常 → Run 必须收敛到终态。

    不收尾的后果：`status` 永远停在 running，单活索引**永久**挡住
    该会话的新 Run —— 一个异常能让会话彻底瘫痪。
    """
    h = await env["mgr"].create_run(env["sid"], "x")

    async def body():
        raise RuntimeError("主循环炸了")

    with pytest.raises(RuntimeError):
        await run_in_background(env["mgr"], h, body)

    st = await _status(env, h.run_id)
    assert st == "failed", st
    # 且能开新 Run
    h2 = await env["mgr"].create_run(env["sid"], "y")
    assert h2.run_id != h.run_id


async def test_body_without_finish_becomes_interrupted(env):
    """body 正常返回但忘了收尾 → finally 收敛成 interrupted。

    "忘了收尾"是常见的人为疏漏，不该变成永久幽灵行。
    """
    h = await env["mgr"].create_run(env["sid"], "x")

    async def body():
        return None  # 故意不调 finish

    await run_in_background(env["mgr"], h, body)
    assert await _status(env, h.run_id) == "interrupted"


async def test_normal_finish_is_not_overwritten_by_finally(env):
    """body 已经 finish(completed)，finally 的兜底不许把它改成 interrupted。

    这就是 CAS 在真实调用路径上的价值。
    """
    h = await env["mgr"].create_run(env["sid"], "x")

    async def body():
        await env["mgr"].finish(h.run_id, "completed", "done")

    await run_in_background(env["mgr"], h, body)
    assert await _status(env, h.run_id) == "completed"


async def test_task_cancelled_converges_to_interrupted(env):
    """进程关闭时任务被 cancel → 收敛成 interrupted，然后继续往上抛。

    吞掉 CancelledError 的后果：asyncio 认为任务正常结束，
    `Task.cancelled()` 变 False，关闭流程等不到"已取消"而挂住。
    """
    h = await env["mgr"].create_run(env["sid"], "x")
    started = asyncio.Event()

    async def body():
        started.set()
        await asyncio.sleep(10)

    h.task = asyncio.create_task(run_in_background(env["mgr"], h, body))
    await started.wait()
    h.task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await h.task

    assert await _status(env, h.run_id) == "interrupted"


# ============================================================
# 6. fail()：先写 attempt 再改状态
# ============================================================


async def test_fail_records_attempt_before_status(env):
    """失败时必须留下可追溯的 attempt 记录，不能只有一个状态。"""
    h = await env["mgr"].create_run(env["sid"], "x")
    changed = await env["mgr"].fail(h.run_id, "upstream_timeout", "等待响应超时")
    assert changed is True
    assert await _status(env, h.run_id) == "failed"
    async with env["maker"]() as s:
        atts = (await s.execute(select(Attempt))).scalars().all()
    assert len(atts) == 1
    assert atts[0].category == "upstream_timeout"
    assert atts[0].ok is False
    # attempt 里不许有 tool_calls（列都不存在，这里验 payload 里没有）
    assert "tool_call" not in atts[0].detail


async def test_fail_emits_attempt_recorded_event(env):
    h = await env["mgr"].create_run(env["sid"], "x")
    await env["mgr"].fail(h.run_id, "c", "d")
    types = [e.type for e in await env["log"].read_after(h.run_id, 0)]
    assert "attempt_recorded" in types
    assert types[-1] == "run_finished"


# ============================================================
# 7. 消息 seq
# ============================================================


async def test_message_seq_monotonic(env):
    h = await env["mgr"].create_run(env["sid"], "一")
    s2 = await env["mgr"].append_message(env["sid"], {"role": "assistant", "content": "二"}, run_id=h.run_id)
    s3 = await env["mgr"].append_message(env["sid"], {"role": "user", "content": "三"}, run_id=h.run_id)
    assert s2 == 2 and s3 == 3


# ============================================================
# Step 1.7：attempt 的锚点（归属 + 定位）
# ============================================================


async def test_create_run_populates_user_message_id(env):
    """`create_run` 必须把 user 消息的 id 回填到 `Run.user_message_id`。

    为什么：`attempts` 表只有 (run_id, turn)，没挂消息 id。
    要让一条"第 N 轮中断"渲染在对应提问后面，得靠 run_id 找到
    那个 run 的 user 消息。`user_message_id` 是这个链接的**外键级**保证 ——
    比"按 run_id 查 messages 里第一条 user"更直接，也不受将来
    一个 run 里塞多条 user 消息的影响。
    """
    h = await env["mgr"].create_run(env["sid"], "我的问题")

    async with env["maker"]() as s:
        run = (await s.execute(select(Run).where(Run.id == h.run_id))).scalar_one()
        assert run.user_message_id, (
            "Run.user_message_id 是 None —— models.py 有这个字段但 create_run 从没填过"
        )
        msg = (
            await s.execute(select(Message).where(Message.id == run.user_message_id))
        ).scalar_one()
    assert msg.role == "user"
    assert msg.run_id == h.run_id, "user 消息也必须挂同一个 run_id"
    assert "我的问题" in msg.payload_json


async def test_attempt_records_after_message_seq(env):
    """写 attempt 时，必须记下当时该会话的最大 message.seq。

    这个值让前端能把"中断/失败痕迹"插到历史数组的正确位置，
    不用自己算 MAX(seq)、也不用碰时间戳（时间戳会撞）。
    """
    h = await env["mgr"].create_run(env["sid"], "第一问")
    # 此时会话里有 1 条消息（user），seq=1
    await env["mgr"].fail(h.run_id, "upstream_timeout", "上游超时")

    async with env["maker"]() as s:
        att = (await s.execute(select(Attempt))).scalar_one()
        max_seq = (
            await s.execute(
                select(func.coalesce(func.max(Message.seq), 0)).where(
                    Message.session_id == env["sid"]
                )
            )
        ).scalar_one()
    assert att.after_message_seq == max_seq, (
        f"after_message_seq 应为 {max_seq}，实际 {att.after_message_seq}"
    )
    assert att.after_message_seq == 1


async def test_attempt_recorded_event_carries_anchor(env):
    """`attempt_recorded` 事件必须带 id / detail / after_message_seq。

    为什么这不能只靠 DB 字段：用户取消时不会刷新页面，
    前端是**靠这个事件**立刻画出中断痕迹的。如果事件里没有
    after_message_seq，前端只能等下次冷启动才对得上位置 ——
    而那时 attempt 早就不知道该插哪了。
    """
    h = await env["mgr"].create_run(env["sid"], "问一句")
    # 订阅后再失败，才能拿到事件
    q = env["bus"].subscribe(h.run_id)
    await env["mgr"].fail(h.run_id, "upstream_timeout", "上游 30s 超时")

    got = None
    while not q.empty():
        ev = q.get_nowait()
        if ev.type == "attempt_recorded":
            got = ev
            break
    env["bus"].unsubscribe(h.run_id, q)

    assert got is not None, "没收到 attempt_recorded 事件"
    for key in ("id", "category", "ok", "interrupted", "turn", "detail", "after_message_seq"):
        assert key in got.data, f"事件缺字段 {key}：{got.data}"
    assert got.data["id"].startswith("att_")
    assert got.data["after_message_seq"] == 1  # 会话里只有那条 user 消息
    assert "超时" in got.data["detail"]


async def test_run_finished_event_carries_correct_seq(env):
    """`run_finished` 实时广播的 seq 必须与 DB 里的一致。

    ## 这条抓的是顺序 bug

    `finish()` 原顺序是：

        self._log.forget(run_id)                    # 清掉 _cursor[run_id]
        if changed:
            seq=self._log.seq_of(run_id)            # → 返回 0 ！

    实测：finish 前 seq_of=2，finish 后=0，而 DB 里 run_finished 的
    真实 seq 是 3。于是客户端收到一条 seq=0 的终态事件。

    后果是间歇性的：客户端用它更新 lastSeq 后，下次 `after=0` 重连
    会把整段历史重拉一遍（叠字）；用 max(lastSeq) 的客户端恰好没事。
    """
    h = await env["mgr"].create_run(env["sid"], "做点事")
    await env["log"].append(h.run_id, "turn_started", {"turn": 1})

    q = env["bus"].subscribe(h.run_id)
    await env["mgr"].finish(h.run_id, "cancelled", "user_cancelled")

    finished = None
    while not q.empty():
        ev = q.get_nowait()
        if ev.type == "run_finished":
            finished = ev
            break
    env["bus"].unsubscribe(h.run_id, q)

    assert finished is not None, "没收到 run_finished 广播"

    # DB 里的真值
    async with env["maker"]() as s:
        rows = (
            await s.execute(
                select(RunEvent).where(RunEvent.run_id == h.run_id).order_by(RunEvent.seq)
            )
        ).scalars().all()
    db_seq = next(r.seq for r in rows if r.type == "run_finished")

    assert finished.seq == db_seq, (
        f"实时广播的 run_finished.seq={finished.seq}，"
        f"DB 里是 {db_seq} —— 广播的 seq 必须与落库那条一致（历史上这里返回过 0）"
    )


# ============================================================
# buffer 依赖注入：manager 必须与调用方共用**同一个**实例
# ============================================================


async def test_manager_shares_caller_buffer_instance(env):
    """`RunManager` 必须持有调用方传进来的那个 `ActiveRunBuffer`。

    ## 这个 bug 藏了很久的原因

    原代码写的是 `self._buffer = buffer or ActiveRunBuffer()`。
    `ActiveRunBuffer` 定义了 `__len__`，**空实例是假值** —— 而生产接线
    （`api.py: build_state`）传进来时它必然是空的（还没写过文本）。
    于是 `or` 把调用方的实例丢掉，另起一个新的。

    后果不是"多一个对象"，是**两个 buffer 各活各的**：
      · `loop.py` 拿 `deps.buffer`（调用方那个 A）写文本
      · `RunManager.finish()` 清 `self._buffer`（新造的 B）

    所以 `finish()` 里那句 `self._buffer.clear(run_id)` 从项目第一天起
    就是**空操作**。我一度把"buffer 残留"归因到 loop 的退出路径，
    折腾两小时 —— 根因在这个 `or` 上。

    ⚠️ 变异反证：改回 `buffer or ActiveRunBuffer()` → 本测试红。
    """
    from coach.run_manager import RunManager as _RM

    assert env["mgr"]._buffer is env["buf"], (  # noqa: SLF001
        "manager 没有使用调用方的 buffer —— manager 清的和 loop 写的不是同一个对象，"
        "finish() 里的 clear() 会是空操作。"
    )
    assert isinstance(_RM, type)


async def test_manager_creates_buffer_when_none_given(env):
    """不传 buffer 时自己建一个 —— 不能让 `None` 崩。"""
    mgr = RunManager(env["maker"], env["bus"], env["log"], None)
    assert isinstance(mgr._buffer, ActiveRunBuffer)  # noqa: SLF001


async def test_finish_clears_the_buffer_loop_actually_writes(env):
    """端到端：finish() 必须清掉**真实写入**的那个 buffer。

    上面那条 `is` 检查是结构性的；这条证明"清干净"这件事真的发生了，
    而且清的是 loop 写入的那一个。
    """
    buf = env["buf"]
    rid = await _mk_running(env)

    buf.start_turn(rid, 1)
    buf.append(rid, "半成品文本")
    assert buf.snapshot(rid) is not None

    changed = await env["mgr"].finish(rid, "completed", "done")
    assert changed is True
    assert buf.snapshot(rid) is None, (
        "finish() 之后 buffer 里还留着半成品 —— "
        "下一次重连的 stream_snapshot 会把它当活跃内容发出去，"
        "界面永远停在打字状态。"
    )


async def _mk_running(env) -> str:
    rid = new_id("run")
    async with env["maker"]() as s:
        s.add(Run(id=rid, session_id=env["sid"], status="running", created_at=now_iso()))
        await s.commit()
    return rid


# ============================================================
# N. 收敛时作废残留审批 + 三件事的原子性
# ============================================================


async def _mk_pending_approval(maker, rid: str, call_id: str = "c1") -> str:
    aid = new_id("ap")
    async with maker() as s:
        s.add(
            Approval(
                id=aid,
                run_id=rid,
                call_id=call_id,
                tool_name="probe_write",
                args_json='{"path":"x"}',
                reason="写文件属于高危动作",
            )
        )
        await s.commit()
    return aid


async def _approval_row(maker, aid: str):
    async with maker() as s:
        return (await s.execute(select(Approval).where(Approval.id == aid))).scalars().one()


async def test_finish_voids_pending_approval_as_cancelled(env):
    """Run 被取消时，残留的待决审批必须被作废成 `cancelled`。

    不作废的后果：那一行 `outcome IS NULL` 会永远留在库里，语义是
    "用户还在等一个永不会来的答复"。前端刷新重放时可能会画出一张
    点下去必然 409 的僵尸卡片。
    """
    rid = await _mk_running(env)
    aid = await _mk_pending_approval(env["maker"], rid)

    assert await env["mgr"].finish(rid, "cancelled", "user_cancelled") is True

    row = await _approval_row(env["maker"], aid)
    assert row.outcome == "cancelled", row.outcome
    assert row.resolved_at is not None


async def test_finish_voids_pending_approval_as_unavailable_on_failed(env):
    """Run **失败**时作废成 `unavailable`，不是 `cancelled`。

    两者语义不同：cancelled 是"用户/服务不干了"，unavailable 是
    "系统自己坏了"。混成一个，事后排查就分不清"是用户点的还是崩的"。
    """
    rid = await _mk_running(env)
    aid = await _mk_pending_approval(env["maker"], rid)

    assert await env["mgr"].finish(rid, "failed", "upstream_500") is True
    assert (await _approval_row(env["maker"], aid)).outcome == "unavailable"


async def test_finish_does_not_rewrite_already_resolved_approval(env):
    """反向控制：**已决**的审批一个字都不许改。

    没有这条，"作废残留"很容易写成 `UPDATE approvals SET outcome=? WHERE run_id=?`
    —— 那会把 `allowed-once` 改写成 `cancelled`，等于篡改历史：
    事后查"这次到底批准过没有"，答案会变成"没有"。
    """
    rid = await _mk_running(env)
    aid = await _mk_pending_approval(env["maker"], rid)
    async with env["maker"]() as s:
        from sqlalchemy import update as _update

        await s.execute(
            _update(Approval)
            .where(Approval.id == aid)
            .values(outcome="allowed-once", resolved_at=now_iso())
        )
        await s.commit()

    assert await env["mgr"].finish(rid, "cancelled", "user_cancelled") is True
    assert (await _approval_row(env["maker"], aid)).outcome == "allowed-once"


async def test_double_finish_writes_exactly_one_run_finished(env):
    """晚到的第二次 finish 必须 CAS 失败，且**一条事件都不多写**。"""
    rid = await _mk_running(env)

    assert await env["mgr"].finish(rid, "completed", "ok") is True
    assert await env["mgr"].finish(rid, "cancelled", "late") is False

    evs = await env["log"].read_after(rid, 0)
    assert [e.type for e in evs] == ["run_finished"], [e.type for e in evs]
    assert evs[0].data["status"] == "completed", "晚到的取消不许覆盖已完成"
    assert await _status(env, rid) == "completed"


async def test_converge_is_atomic_status_rolls_back_if_event_write_fails(env):
    """三件事原子：事件写失败 ⇒ 状态与审批**都**不能留下痕迹。

    这是 V6② 的结构性证明，也是"单事务"这个决定唯一能被验的地方：
    如果状态先 commit、事件后写，注入失败会留下
    「status=completed + 无 run_finished + 审批仍待决」的分裂现场 ——
    前端永远收不到终态，而库里已经认为它结束了。
    """
    rid = await _mk_running(env)
    aid = await _mk_pending_approval(env["maker"], rid)

    log = env["log"]
    orig = log.append_in

    async def boom(*_a, **_kw):
        raise RuntimeError("注入：写事件失败")

    log.append_in = boom  # type: ignore[method-assign]
    try:
        with pytest.raises(RuntimeError, match="注入"):
            await env["mgr"].finish(rid, "completed", "ok")
    finally:
        log.append_in = orig  # type: ignore[method-assign]

    assert await _status(env, rid) == "running", "事件写失败时状态必须回滚"
    assert (await _approval_row(env["maker"], aid)).outcome is None, (
        "状态回滚了，审批也不该被作废"
    )


# ============================================================
# O. seq 分配只认库里的 MAX(seq)（内存游标已删）
# ============================================================


async def test_finish_allocates_seq_from_db_truth(env):
    """`finish()` 的 seq 必须接着**库里已有的最大 seq**，不是本进程记的账。

    ## 这条测试的来历

    它原来是 `test_finish_retries_on_stale_seq_cursor`：当时 `EventLog` 有一个
    内存游标 `_cursor`，`next_seq_in` 在游标"热"的时候直接 `cursor + 1`
    （不查库），于是"库已推进、游标落后"是**常态**，`finish()` 撞
    `uq_run_events_run_seq` 整笔回滚 → `_safe_finish()` 把异常 suppress 掉 →
    幽灵行永久占着部分唯一索引 → **会话锁死**。那次的修法是给 `finish()`
    加 3 轮重试。

    P0-3 把游标删了（`BEGIN IMMEDIATE` 写事务串行 ⇒ `MAX(seq)+1` 直接查库就是
    唯一真相），重试循环也跟着删了。所以这条测试改锁新性质：
    **只要库里已被别人写过 seq=3，下一次分配就必须是 4**。

    变异反证：谁要是偷偷加回一个"本进程已分配过的最大 seq"缓存（
    `self._last_seq[run_id]` 之类），这里就会算成 2 → 撞唯一约束 → 红。
    """
    h = await env["mgr"].create_run(env["sid"], "x")

    await env["mgr"].request_approval(
        run_id=h.run_id,
        call_id="c1",
        tool_name="probe_write",
        args_json="{}",
        reason="r",
        turn=1,
    )

    # —— 造出"库里已有 seq=3，本进程从没分配过它"的中间态 ——
    async with env["maker"]() as s:
        s.add(
            build_event(
                h.run_id,
                3,
                "approval_resolved",
                {"approval_id": "appr_x", "call_id": "c1", "outcome": "allowed-once"},
            )
        )
        await s.commit()

    assert await env["mgr"].finish(h.run_id, "cancelled", "user_cancelled") is True
    assert await _status(env, h.run_id) == "cancelled"
    assert env["mgr"].active_count == 0, "幽灵行 —— 会话被永久锁死"

    async with env["maker"]() as s:
        rows = (
            await s.execute(
                select(RunEvent.seq, RunEvent.type)
                .where(RunEvent.run_id == h.run_id)
                .order_by(RunEvent.seq)
            )
        ).all()
    assert [(r[0], r[1]) for r in rows] == [
        (1, "run_started"),
        (2, "approval_requested"),
        (3, "approval_resolved"),
        (4, "run_finished"),
    ], rows


async def test_finish_still_single_write_after_retry(env):
    """`finish()` 不管在什么情况下都只写**一条** `run_finished`。

    这一条原本盯的是"撞车重试别把终态事件写两遍"。重试没了，但它守的
    不变量还在：磁盘上两条 `run_finished` 会让前端按最后一条渲染，
    而 SSE 早在第一条就关流了。这里保留一个"库里已经有一条占位的
    seq=2"的场景，确认终态事件仍然只有一条。
    """
    h = await env["mgr"].create_run(env["sid"], "x")
    async with env["maker"]() as s:
        # 用一个**持久化**类型（`notice` 是瞬态事件、不落库，拿它占 seq
        # 会在测试里制造一个生产不可能出现的行）
        s.add(build_event(h.run_id, 2, "turn_started", {"turn": 1}))
        await s.commit()

    assert await env["mgr"].finish(h.run_id, "completed", "ok") is True

    async with env["maker"]() as s:
        n = (
            await s.execute(
                select(func.count())
                .select_from(RunEvent)
                .where(RunEvent.run_id == h.run_id, RunEvent.type == "run_finished")
            )
        ).scalar_one()
    assert n == 1
