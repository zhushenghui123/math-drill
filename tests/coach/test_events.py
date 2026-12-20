"""EventBus / EventLog / replay_then_live 的接缝测试。

## 这个文件要证明的三件事，每件都必须能被打红

1. **接缝不丢事件**：查库与订阅之间的窗口，不能有任何事件蒸发。
2. **接缝不重复**：回放与订阅重叠的部分只发一次。
3. **终态不死等**：Run 在查库期间结束后，流必须立刻关，不能挂住。

## 怎么证明"能被打红"

光写正向断言不够 —— 一个退化成
`for ev in read_after(...): yield ev` 的实现也能通过正向断言
（如果测试恰好不制造窗口期的话）。

所以这里用**确定性的窗口构造**：在 `read_after` 与 `subscribe` 之间
插入一个可控的 await 点，然后在那一点上精确地注入事件。
只有接缝协议正确的实现才能全身而过。
"""

from __future__ import annotations

import asyncio
import contextlib

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from coach.events import (
    ALL_EVENT_TYPES,
    PERSISTED_EVENT_TYPES,
    TRANSIENT_EVENT_TYPES,
    ActiveRunBuffer,
    Event,
    EventBus,
    EventLog,
    is_heartbeat,
    replay_then_live,
)
from coach.models import (
    install_pragmas,
    Base,
    Run,
    Session,
    new_id,
    now_iso,
)


@pytest.fixture
async def maker(tmp_path):
    
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'test.db'}")
    install_pragmas(engine)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    m = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    try:
        yield m
    finally:
        await engine.dispose()


async def _mk_run(maker, status: str = "running") -> tuple[str, str]:
    sid, rid = new_id("sess"), new_id("run")
    async with maker() as s:
        s.add(Session(id=sid, user_id="owner", title="t", created_at=now_iso(), updated_at=now_iso()))
        await s.commit()
    async with maker() as s:
        s.add(
            Run(
                id=rid,
                session_id=sid,
                status=status,
                created_at=now_iso(),
                finished_at=now_iso() if status != "running" else None,
            )
        )
        await s.commit()
    return sid, rid


# ============================================================
# 1. 白名单：声明了的必须真有生产者
# ============================================================


def test_event_type_sets_are_disjoint():
    """持久化集合与瞬态集合不能重叠。

    重叠意味着同一类型既是"可回放"又是"不落库"—— 两个相反的约定。
    """
    assert set(PERSISTED_EVENT_TYPES).isdisjoint(TRANSIENT_EVENT_TYPES)
    assert PERSISTED_EVENT_TYPES | TRANSIENT_EVENT_TYPES == ALL_EVENT_TYPES


def test_unknown_event_type_rejected_at_construction():
    """未知类型在构造那一刻炸，不等前端 switch 落空。"""
    with pytest.raises(ValueError, match="未知事件类型"):
        Event(type="error", data={})
    # 反向控制：合法类型必须能构造，否则上面那条是"因为全都炸"才通过的
    assert Event(type="run_started", data={}).type == "run_started"


def test_transient_cannot_be_persisted(maker):
    """`text_delta` 走 append() 必须被拒 —— 它是瞬态。

    这条守的是"别把 token 流写进数据库"这个决定。
    没有它，未来有人顺手 `append(run, "text_delta", ...)` 就会把
    SQLite WAL 写穿，而且没有任何测试会红。
    """
    bus = EventBus()
    log = EventLog(maker, bus)

    async def go():
        _, rid = await _mk_run(maker)
        with pytest.raises(ValueError, match="不是可持久化事件"):
            await log.append(rid, "text_delta", {"delta": "x"})

    asyncio.run(go())


def test_persisted_cannot_be_transient(maker):
    """反过来也要拒：`run_finished` 走 emit_transient 会丢掉回放能力。"""
    bus = EventBus()
    log = EventLog(maker, bus)

    async def go():
        _, rid = await _mk_run(maker)
        with pytest.raises(ValueError, match="不是瞬态事件"):
            log.emit_transient(rid, "run_finished", {})

    asyncio.run(go())


# ============================================================
# 2. seq 分配
# ============================================================


async def test_seq_starts_at_one_and_is_monotonic(maker):
    log = EventLog(maker, EventBus())
    _, rid = await _mk_run(maker)

    seqs = []
    for t in ("run_started", "turn_started", "run_finished"):
        ev = await log.append(rid, t, {})
        seqs.append(ev.seq)

    assert seqs == [1, 2, 3], seqs


async def test_seq_comes_from_the_database_not_a_cache(maker):
    """seq 只认库里的 `MAX(seq)` —— 换一个 `EventLog` 实例（= 进程重启）也接着数。

    内存游标 `_cursor` 已删（P0-3）：以前 `forget()` 之后会退回 "查库" 那条路，
    现在**永远**是查库那条路 —— 冷热不对称这件事从结构上消失了。
    """
    log = EventLog(maker, EventBus())
    _, rid = await _mk_run(maker)
    await log.append(rid, "run_started", {})
    # 换一个 log 实例：模拟进程重启（内存里什么都没有）
    fresh = EventLog(maker, EventBus())
    ev = await fresh.append(rid, "turn_started", {})
    assert ev.seq == 2


# ============================================================
# 3. 接缝协议：不丢 / 不重 / 不死等
# ============================================================


async def test_replay_only_when_already_terminal(maker):
    """Run 已终态 → 回放完就关流，不进队列等。

    这是"终态死等"的直接正向断言。
    """
    bus = EventBus()
    log = EventLog(maker, bus)
    _, rid = await _mk_run(maker)
    await log.append(rid, "run_started", {})
    await log.append(rid, "run_finished", {"reason": "ok"})
    async with maker() as s:
        r = await s.get(Run, rid)
        r.status = "completed"
        r.finished_at = now_iso()
        await s.commit()

    all_frames = [ev async for ev in replay_then_live(log, bus, rid, after=0, queue_timeout=0.2)]
    types = [e.type for e in all_frames if not is_heartbeat(e)]
    assert types == ["run_started", "run_finished"], types

    # ⚠️⚠️ 上面那条断言**单独存在时是空转的**，我实测过：
    #    把「终态立即返回」改成「进队列等」之后，19 条照样全绿。
    #    原因：queue_timeout=0.2，等到超时就发一帧心跳，
    #    消费方看到心跳就继续等，循环最终因为**没有更多事件**而
    #    被测试的 timeout 收掉 —— 结果和"立刻返回"一模一样。
    #
    #    「终态死等」的可观测特征不是"结果不对"，而是
    #    **"白白等了一轮心跳"**。所以判据必须是：期间一帧心跳都不该有。
    beats = [e for e in all_frames if is_heartbeat(e)]
    assert beats == [], (
        f"Run 已是终态，却还进队列等了 {len(beats)} 轮心跳 —— "
        "这正是『查库期间 Run 结束 → 订阅永远等不到信号』的形态"
    )


async def test_no_event_lost_in_seam(maker):
    """**核心接缝测试**：查库与订阅之间产生的事件不能丢。

    ## 这条测试的第一版是空转的（重要教训）

    第一版写完，19 条全绿。然后我做了变异：把实现改成
    「先查库、后订阅」——那是**经典必丢事件**的错法。
    结果：**19 条依然全绿**。

    为什么？因为第一版用 `asyncio.sleep(0.1)` 等回放完成，再 append。
    那时订阅**早就在**了，事件当然收得到。测试根本没制造出窗口，
    它测的是"订阅之后的事件能收到"——一件显然成立的事。

    ## 现在怎么造出确定的窗口

    给 `read_after` 套一个**可控栅栏**：读库开始时放出信号，
    然后卡住不返回，直到测试显式放行。这样：

        · 实现若是「先查库再订阅」→ append 发生时**没有订阅者** → 丢
        · 实现若是「先订阅再查库」→ 订阅已在 → 收得到

    两种实现在这条测试下结论不同，才是真测试。
    """
    bus = EventBus()
    log = EventLog(maker, bus)
    _, rid = await _mk_run(maker)
    await log.append(rid, "run_started", {})

    # ---- 在 read_after 上装栅栏 ----
    reading = asyncio.Event()      # 已进入 read_after
    release = asyncio.Event()      # 允许 read_after 返回
    real_read_after = log.read_after

    async def blocked_read_after(run_id: str, after: int):
        reading.set()
        await release.wait()
        return await real_read_after(run_id, after)

    log.read_after = blocked_read_after  # type: ignore[method-assign]

    collected: list[Event] = []
    done = asyncio.Event()

    async def consume():
        async for ev in replay_then_live(log, bus, rid, after=0, queue_timeout=0.05):
            if is_heartbeat(ev):
                continue
            collected.append(ev)
            if ev.is_terminal:
                done.set()
                return

    task = asyncio.create_task(consume())

    # 等到确实停在 read_after 里
    await asyncio.wait_for(reading.wait(), timeout=3)

    # ★★ 判据的核心在这里：此刻实现正卡在 read_after 里。
    #    正确的接缝协议要求「订阅」发生在「查库」之前 ——
    #    所以这一刻订阅**必须已经存在**。
    #
    #    我第一版栅栏版仍然没抓到变异，就是因为缺了这一条断言：
    #    它只检查"窗口期的事件能不能收到"，而变异实现在
    #    read_after 返回**之后**才订阅，那时窗口早已过去、
    #    turn_started 已经落库、回放里也能捞到 —— 于是照样绿。
    #
    #    直接钉住顺序，比绕过一圈去验行为更难被糊弄。
    assert bus.subscriber_count(rid) == 1, (
        "查库时还没有订阅者 —— 接缝协议要求先订阅再查库，"
        f"现在 subscriber_count={bus.subscriber_count(rid)}"
    )

    # 在此之上再验行为：窗口期写入的事件必须被收到
    await log.append(rid, "turn_started", {"turn": 1})

    # 放行回放
    release.set()
    await log.append(rid, "run_finished", {"reason": "ok"})

    await asyncio.wait_for(done.wait(), timeout=3)
    await asyncio.wait_for(task, timeout=3)

    types = [e.type for e in collected]
    # 窗口期那条 turn_started 必须在
    assert "turn_started" in types, f"窗口期事件丢了！收到的是 {types}"
    # 且不重复
    seqs = [e.seq for e in collected]
    assert len(seqs) == len(set(seqs)), f"重复：{seqs}"
    assert types[-1] == "run_finished", types


async def test_no_duplicate_in_seam(maker):
    """**去重测试**：回放与订阅重叠的部分只发一次。

    构造方式：先 append 一批，再以 after=0 起流，同时并发 append 一条
    **同一个 seq 范围内**的事件是不可能的（seq 唯一），所以真正的重叠
    发生在：订阅先建立 → 事件同时进入 DB 回放结果与队列。

    实现上首订阅再查库时，回放里会包含"订阅后、查库前"写入的事件，
    而队列里也有它 → 必须去重。
    """
    bus = EventBus()
    log = EventLog(maker, bus)
    _, rid = await _mk_run(maker)
    await log.append(rid, "run_started", {})

    collected: list[Event] = []
    done = asyncio.Event()

    async def consume():
        async for ev in replay_then_live(log, bus, rid, after=0, queue_timeout=0.05):
            if is_heartbeat(ev):
                continue
            collected.append(ev)
            if ev.is_terminal:
                done.set()
                return

    task = asyncio.create_task(consume())
    await asyncio.sleep(0)
    # 立刻并发写 —— 这些事件会同时出现在"查库结果"和"队列"里
    await asyncio.gather(
        log.append(rid, "turn_started", {"turn": 1}),
        log.append(rid, "message_committed", {"n": 1}),
    )
    await log.append(rid, "run_finished", {"reason": "ok"})

    await asyncio.wait_for(done.wait(), timeout=3)
    await asyncio.wait_for(task, timeout=3)

    seqs = [e.seq for e in collected]
    assert len(seqs) == len(set(seqs)), f"seq 重复了：{seqs}"
    assert seqs == sorted(seqs), f"seq 乱序了：{seqs}"
    assert collected[-1].type == "run_finished"


async def test_after_n_resumes_exactly(maker):
    """after=N 必须**严格**只给 seq > N。"""
    bus = EventBus()
    log = EventLog(maker, bus)
    _, rid = await _mk_run(maker)
    for t in ("run_started", "turn_started", "message_committed", "run_finished"):
        await log.append(rid, t, {})
    async with maker() as s:
        r = await s.get(Run, rid)
        r.status = "completed"
        r.finished_at = now_iso()
        await s.commit()

    got = [e async for e in replay_then_live(log, bus, rid, after=2, queue_timeout=0.2)]
    got = [e for e in got if not is_heartbeat(e)]
    assert [e.seq for e in got] == [3, 4], [e.seq for e in got]


async def test_after_beyond_end_yields_nothing(maker):
    """after 超过最大 seq（客户端已看完）→ 不重发任何东西。"""
    bus = EventBus()
    log = EventLog(maker, bus)
    _, rid = await _mk_run(maker)
    await log.append(rid, "run_started", {})
    await log.append(rid, "run_finished", {})
    async with maker() as s:
        r = await s.get(Run, rid)
        r.status = "completed"
        r.finished_at = now_iso()
        await s.commit()

    got = [e async for e in replay_then_live(log, bus, rid, after=99, queue_timeout=0.2)]
    got = [e for e in got if not is_heartbeat(e)]
    assert got == [], got


async def test_run_not_found_closes_explicitly(maker):
    """run 不存在 → 明确发一条收尾，不静默挂住。

    静默挂住的症状是：前端显示"思考中"永远转圈，日志里没有任何异常。
    """
    bus = EventBus()
    log = EventLog(maker, bus)
    got = [e async for e in replay_then_live(log, bus, "run_nope", after=0, queue_timeout=0.1)]
    got = [e for e in got if not is_heartbeat(e)]
    assert len(got) == 1
    assert got[0].data["reason"] == "run_not_found"


async def test_heartbeat_emitted_when_idle(maker):
    """空闲时发心跳，让中间代理不断连。"""
    bus = EventBus()
    log = EventLog(maker, bus)
    _, rid = await _mk_run(maker)
    await log.append(rid, "run_started", {})

    beats = 0

    async def consume():
        nonlocal beats
        async for ev in replay_then_live(log, bus, rid, after=0, queue_timeout=0.05):
            if is_heartbeat(ev):
                beats += 1
            if beats >= 2:
                return

    await asyncio.wait_for(consume(), timeout=3)
    assert beats >= 2


async def test_unsubscribe_on_early_exit(maker):
    """客户端提前断开（break）→ 必须退订。

    不退订的症状：每个断开的连接都在 bus 里留一个死队列，
    长跑进程内存单调增长，而且没有任何报错。

    ⚠️⚠️ 这里踩过一个坑，值得记下来：第一版写完就红，但**不是实现的错**。
    实测发现：`async for ... break` 之后，生成器的 `finally` **不会立刻跑**，
    要等生成器对象被回收（`del` + `gc.collect()`）才跑。

    生产环境里这通常没问题（SSE 响应结束 → 生成器被回收）。但它意味着
    "退订"依赖 GC 时机 —— 在长跑进程 + 事件循环持有引用时，
    清理可能推迟很久。所以：**实现保留 finally（兜底），同时测试里
    显式 `aclose()`，把清理变成可确定的事，而不是碰运气等 GC。**
    """
    bus = EventBus()
    log = EventLog(maker, bus)
    _, rid = await _mk_run(maker)
    await log.append(rid, "run_started", {})

    agen = replay_then_live(log, bus, rid, after=0, queue_timeout=0.05)
    async for _ev in agen:
        break
    # 显式关闭：不等 GC。生成器协议里 aclose() 会立刻触发 finally。
    await agen.aclose()

    assert bus.subscriber_count(rid) == 0, "提前退出没退订，泄漏了一个队列"


async def test_terminal_publish_wakes_all_subscribers(maker):
    """终态事件必须唤醒**所有**订阅者（多个标签页同时看同一个 run）。"""
    bus = EventBus()
    log = EventLog(maker, bus)
    _, rid = await _mk_run(maker)
    await log.append(rid, "run_started", {})

    results: list[int] = []

    async def one(i: int):
        n = 0
        async for ev in replay_then_live(log, bus, rid, after=0, queue_timeout=0.05):
            if is_heartbeat(ev):
                continue
            n += 1
            if ev.is_terminal:
                break
        results.append(i)
        return n

    tasks = [asyncio.create_task(one(i)) for i in range(3)]
    await asyncio.sleep(0.1)
    await log.append(rid, "run_finished", {"reason": "ok"})
    await asyncio.wait_for(asyncio.gather(*tasks), timeout=3)
    assert sorted(results) == [0, 1, 2]


# ============================================================
# 4. seq 与 SSE 帧格式
# ============================================================


def test_sse_frame_contains_id_and_event():
    ev = Event(type="turn_started", data={"turn": 1}, seq=7, run_id="r")
    frame = ev.to_sse()
    assert "id: 7" in frame
    assert "event: turn_started" in frame
    assert frame.endswith("\n\n"), "SSE 帧必须以空行结尾，否则浏览器不收"


def test_transient_sse_frame_has_no_id():
    """瞬态事件没有 seq → 不发 id。

    ⚠️ 发 `id: 0` 会让浏览器的 Last-Event-ID 变成 0，
    下次重连带 after=0 → 全量重放 → 用户看到重复的整段回答。
    """
    ev = Event(type="text_delta", data={"delta": "x"}, seq=0, run_id="r")
    assert "id:" not in ev.to_sse()


# ============================================================
# 5. ActiveRunBuffer
# ============================================================


def test_buffer_snapshot_reflects_partial_text():
    b = ActiveRunBuffer()
    b.start_turn("r1", 1)
    b.append("r1", "你好")
    b.append("r1", "，世界")
    # offset 是新增的：它是"该轮字符计数"，让客户端知道收到哪儿了。
    # 没有它就没法把 stream_snapshot 和队列里的 text_delta 对齐，
    # 也就没法去重（会叠字）。
    assert b.snapshot("r1") == {
        "turn": 1,
        "text": "你好，世界",
        "offset": 5,
        # P1-7a：reasoning 两个键**恒在**（没有推理时是空串 / 0）。
        # 少了它们，模型思考十几秒期间刷新页面会把推理内容整段丢光。
        "reasoning": "",
        "reasoning_offset": 0,
    }
    b.clear("r1")
    assert b.snapshot("r1") is None


async def test_replay_snapshot_event_carries_reasoning(maker):
    """P1-7a：`replay_then_live` 补的那一帧 `stream_snapshot` **必须带 reasoning**。

    `ActiveRunBuffer.snapshot()` 返回了 reasoning 还不够 —— 那一帧事件的
    `data` 是**在 replay_then_live 里手拼**的字典，漏掉两个键就前功尽弃：
    客户端还是收不到推理内容（这正是在 M-AH 变异里被抓到的那条缝 ——
    只测 buffer 的测试对它有免疫力）。

    场景：模型正在思考（text 还是空），用户刷新。
    """
    bus = EventBus()
    log = EventLog(maker, bus)
    buf = ActiveRunBuffer()
    _, rid = await _mk_run(maker)
    await log.append(rid, "run_started", {})

    buf.start_turn(rid, 1)
    buf.append_reasoning(rid, "先看条件")

    snap_events: list[Event] = []

    async def consume():
        async for ev in replay_then_live(
            log, bus, rid, after=0, queue_timeout=0.05, buffer=buf
        ):
            if is_heartbeat(ev):
                continue
            if ev.type == "stream_snapshot":
                snap_events.append(ev)
                return

    task = asyncio.create_task(consume())
    try:
        await asyncio.wait_for(task, timeout=3)
    finally:
        task.cancel()

    assert snap_events, "纯思考阶段刷新时没有 stream_snapshot —— 推理内容丢了"
    data = snap_events[0].data
    assert data["reasoning"] == "先看条件", data
    assert data["reasoning_offset"] == 4, data
    assert data["text"] == "" and data["offset"] == 0, data


def test_buffer_empty_turn_returns_none():
    """刚开轮、还没吐字 → 不要发空快照（前端会闪一下空气泡）。"""
    b = ActiveRunBuffer()
    b.start_turn("r1", 1)
    assert b.snapshot("r1") is None


# ============================================================
# 3.5 瞬态事件去重：(turn, offset) 坐标
# ============================================================
#
# ## 为什么必须单独立一组
#
# `text_delta` 走瞬态通道、**seq 恒为 0**。区别在于它不落库，
# 所以 `ev.seq <= last_sent` 那套持久化事件的去重对它完全不适用
# （原代码 `if ev.seq and ev.seq <= last_sent` 一短路就永远放行）。
#
# 于是"刷新续播"这条路上有一个必然的重复来源：
#
#   subscribe()  →  await read_after()  →  snapshot()  →  消费队列
#                        ↑ 挂起期间到达的 delta 同时进了队列和 buffer
#
# 不靠坐标去重，那批 delta 会被吐两遍（叠字）。


async def test_stream_snapshot_dedups_deltas_in_window(maker):
    """核心：snapshot 之后，队列里坐标重叠的 delta 必须被丢弃。

    ## 怎么造出确定的窗口

    和 `test_no_event_lost_in_seam` 同一手法 —— 给 `read_after` 套栅栏：
      1. 进 read_after，置 `reading`，卡住
      2. 测试此刻往 buffer 写 5 段文字，**并** emit_transient 同样 5 帧
         （模拟"挂起期间来了一批 delta"）
      3. 放行 read_after
      4. 实现此时才 snapshot → 拿到 text="01234", offset=5
      5. 消费队列 → 那 5 帧必须全部被丢弃

    ## 判据

    客户端最终收到的文字 == snapshot 的 text（不是它的两倍）。
    """
    bus = EventBus()
    log = EventLog(maker, bus)
    buf = ActiveRunBuffer()
    _, rid = await _mk_run(maker)
    await log.append(rid, "run_started", {})

    buf.start_turn(rid, 1)

    reading = asyncio.Event()
    release = asyncio.Event()
    real_read_after = log.read_after

    async def blocked_read_after(run_id: str, after: int):
        reading.set()
        await release.wait()
        return await real_read_after(run_id, after)

    log.read_after = blocked_read_after  # type: ignore[method-assign]

    collected: list[Event] = []
    done = asyncio.Event()

    async def consume():
        async for ev in replay_then_live(
            log, bus, rid, after=0, queue_timeout=0.05, buffer=buf
        ):
            if is_heartbeat(ev):
                continue
            collected.append(ev)
            if ev.is_terminal:
                done.set()
                return

    task = asyncio.create_task(consume())
    await asyncio.wait_for(reading.wait(), timeout=3)

    # ★ 窗口期：5 段文字同时进 buffer 和队列
    for ch in "01234":
        off = buf.append(rid, ch)
        assert off > 0, "buffer.append 必须返回 offset"
        log.emit_transient(rid, "text_delta", {"turn": 1, "delta": ch, "offset": off})

    release.set()
    # 让消费循环把那批 delta 处理掉，再补一条终态
    await asyncio.sleep(0.05)
    await log.append(rid, "run_finished", {"reason": "ok"})

    await asyncio.wait_for(done.wait(), timeout=3)
    await asyncio.wait_for(task, timeout=3)
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task

    snaps = [e for e in collected if e.type == "stream_snapshot"]
    deltas = [e for e in collected if e.type == "text_delta"]

    assert len(snaps) == 1, f"应恰好一帧 snapshot，实际 {len(snaps)}"
    assert snaps[0].data["text"] == "01234"
    assert snaps[0].data["offset"] == 5

    # ★★ 核心：窗口期的 delta 全部被去重 ★★
    client_text = snaps[0].data["text"] + "".join(d.data["delta"] for d in deltas)
    assert client_text == "01234", (
        f"客户端拿到的文本是 {client_text!r}（长度 {len(client_text)}），"
        "而 snapshot 已经给了 '01234' —— "
        f"队列里那 {len(deltas)} 帧重复了。不叠字的正确答案是只出现一次。"
    )


async def test_deltas_after_snapshot_offset_are_kept(maker):
    """snapshot 之**后**的 delta 不能被误丢。

    上一条证明"该丢的丢了"；这条证明"该留的留下了"。
    只有两条一起，才排除"把所有 text_delta 都丢掉"这种假绿实现 ——
    那种实现也能通过上一条。
    """
    bus = EventBus()
    log = EventLog(maker, bus)
    buf = ActiveRunBuffer()
    _, rid = await _mk_run(maker)
    await log.append(rid, "run_started", {})
    buf.start_turn(rid, 1)

    # 先放 3 段（会进 snapshot）
    for ch in "abc":
        off = buf.append(rid, ch)
        log.emit_transient(rid, "text_delta", {"turn": 1, "delta": ch, "offset": off})

    collected: list[Event] = []
    done = asyncio.Event()

    async def consume():
        async for ev in replay_then_live(
            log, bus, rid, after=0, queue_timeout=0.05, buffer=buf
        ):
            if is_heartbeat(ev):
                continue
            collected.append(ev)
            if ev.is_terminal:
                done.set()
                return

    task = asyncio.create_task(consume())
    await asyncio.sleep(0.1)  # 让 snapshot 走完

    # 现在再来 2 段 —— 它们的 offset(4,5) > snapshot 的 3，必须保留
    for ch in "de":
        off = buf.append(rid, ch)
        log.emit_transient(rid, "text_delta", {"turn": 1, "delta": ch, "offset": off})

    await asyncio.sleep(0.05)
    await log.append(rid, "run_finished", {"reason": "ok"})
    await asyncio.wait_for(done.wait(), timeout=3)
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task

    snaps = [e for e in collected if e.type == "stream_snapshot"]
    deltas = [e for e in collected if e.type == "text_delta"]
    assert len(snaps) == 1
    assert snaps[0].data["text"] == "abc"

    got = "".join(d.data["delta"] for d in deltas)
    assert got == "de", (
        f"snapshot 之后的 delta 应全部保留（期望 'de'），实际 {got!r}。"
        "把 offset 判断写成 <= 的反面（或无条件丢 delta）都会让这条红。"
    )


async def test_stream_snapshot_dedups_reasoning_deltas_in_window(maker):
    """思考增量也要去重 —— 而且必须用它**自己**那套坐标。

    ## 这条测试打的是什么

    `stream_snapshot` 里带了 `reasoning` / `reasoning_offset`（P1-7a），
    所以窗口期到达的 `reasoning_delta` 同样会被吐两遍：一次在快照里，
    一次在实时队列里。前端 `projection.ts` 自己也做了一层坐标去重，
    所以界面上暂时看不出叠字 —— 但那是**另一层**的功劳：
    任何直接消费 `replay_then_live` 的 SSE 客户端都会收到重叠的思考文本。

    ## 为什么不能拿正文坐标去比

    reasoning 的 offset 是 `len(reasoning)`，与正文 `offset` 两套计数。
    这里的关键设计是：**正文只有 0 个字符**（`text` 为空），
    而 reasoning 有 3 个字符。若实现误用 `cover_offset`（=0）去比
    reasoning 坐标（1,2,3），三段会被**误当成新的**全部放行 → 叠字；
    反过来若把正文 delta 判重套在 reasoning 上也会误删。
    所以这条测试同时钉住"别删"和"别漏"两侧。
    """
    bus = EventBus()
    log = EventLog(maker, bus)
    buf = ActiveRunBuffer()
    _, rid = await _mk_run(maker)
    await log.append(rid, "run_started", {})
    buf.start_turn(rid, 1)

    reading = asyncio.Event()
    release = asyncio.Event()
    real_read_after = log.read_after

    async def blocked_read_after(run_id: str, after: int):
        reading.set()
        await release.wait()
        return await real_read_after(run_id, after)

    log.read_after = blocked_read_after  # type: ignore[method-assign]

    collected: list[Event] = []
    done = asyncio.Event()

    async def consume() -> None:
        async for ev in replay_then_live(
            log, bus, rid, after=0, queue_timeout=0.05, buffer=buf
        ):
            if is_heartbeat(ev):
                continue
            collected.append(ev)
            if ev.is_terminal:
                done.set()
                return

    task = asyncio.create_task(consume())
    await asyncio.wait_for(reading.wait(), timeout=3)

    # ★ 窗口期：3 段思考同时进 buffer 和队列（注意 text 仍然是空的）
    for ch in "思考中":
        r_off = buf.append_reasoning(rid, ch)
        assert r_off > 0, "append_reasoning 必须返回 offset"
        log.emit_transient(
            rid, "reasoning_delta", {"turn": 1, "delta": ch, "offset": r_off}
        )

    release.set()
    await asyncio.sleep(0.05)

    # snapshot 之后的一段思考：offset=4 > reasoning_offset(3)，必须保留
    r_off = buf.append_reasoning(rid, "！")
    log.emit_transient(rid, "reasoning_delta", {"turn": 1, "delta": "！", "offset": r_off})

    await asyncio.sleep(0.05)
    await log.append(rid, "run_finished", {"reason": "ok"})

    await asyncio.wait_for(done.wait(), timeout=3)
    await asyncio.wait_for(task, timeout=3)
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task

    snaps = [e for e in collected if e.type == "stream_snapshot"]
    rdeltas = [e for e in collected if e.type == "reasoning_delta"]

    assert len(snaps) == 1, f"应恰好一帧 snapshot，实际 {len(snaps)}"
    assert snaps[0].data["reasoning"] == "思考中"
    assert snaps[0].data["reasoning_offset"] == 3

    client_reasoning = snaps[0].data["reasoning"] + "".join(
        d.data["delta"] for d in rdeltas
    )
    assert client_reasoning == "思考中！", (
        f"客户端拿到的思考文本是 {client_reasoning!r} —— "
        f"快照已给 '思考中'，队列里那 {len(rdeltas)} 帧只该留下 '！'。"
        "服务端漏做 reasoning 去重（或误用正文 offset 坐标）都会让这条红。"
    )


async def test_no_snapshot_when_buffer_empty(maker):
    """buffer 空时不该发 stream_snapshot（避免一帧空文本）。"""
    bus = EventBus()
    log = EventLog(maker, bus)
    buf = ActiveRunBuffer()
    _, rid = await _mk_run(maker)
    await log.append(rid, "run_started", {})
    # ⚠️ 必须先写终态：replay_then_live 在没有终态时会一直消费队列
    #    （那是对的 —— SSE 就该长连）。列表推导式等它自然结束会死等。
    await log.append(rid, "run_finished", {"reason": "ok"})
    async with maker() as s:
        r = await s.get(Run, rid)
        r.status = "completed"
        r.finished_at = now_iso()
        await s.commit()

    collected = [
        ev
        async for ev in replay_then_live(
            log, bus, rid, after=0, queue_timeout=0.05, buffer=buf
        )
        if not is_heartbeat(ev)
    ]
    assert [e.type for e in collected] == ["run_started", "run_finished"], (
        f"空 buffer 却多发了帧：{[e.type for e in collected]}"
    )
    assert "stream_snapshot" not in [e.type for e in collected]


async def test_terminal_gap_replays_real_events_not_synthesized(maker):
    """终态间隙里落库的**全部**事件都要原样补吐，不能只补一条合成的终态。

    ## 这个测试换掉了两个错误版本

    【错误版本 1 · 最早】
      终态分支直接 `return`，什么都不补。理由是「回放里没有说明 after 已越过」。
      → 间隙里落库的 `run_finished` 永久丢失，客户端等死（15% flaky）。

    【错误版本 2 · 我第一次修】
      查 DB 里 `run_finished` 的真实 seq，> after 就补一条
      `reason="already_terminal"` 的合成事件。
      → 方向对了但**制造了更严重的洞**：它只补终态那一条，把同一间隙里
        落库的 `message_committed`（**最终答案本体**）和 `attempt_recorded`
        全部吞掉，还伪造 reason 覆盖真实原因。实测客户端拿到
        `['run_started', 'turn_started', 'run_finished(already_terminal)']`，
        `seq=3` 的最终答案永久丢失。

    【现在这版】
      `status` 与 `run_finished` 同事务落库（见 `RunManager.finish`），
      所以「status 是终态」就意味着「库里已有终态事件」。既然如此，
      不要合成任何东西 —— 按 `last_sent` 再查一次库，把间隙里的真实事件
      全量吐出。`after` 已越过时 `read_after` 返回空列表，天然不重复。

    ## 变异反证（已验证）
      把这段换回「错误版本 2」→ 本测试红：
        丢失的 message_committed、伪造的 already_terminal、
        真实 reason 没送到，三条断言同时红。
    """
    bus = EventBus()
    log = EventLog(maker, bus)
    _sid, rid = await _mk_run(maker)
    await log.append(rid, "run_started", {})
    await log.append(rid, "turn_started", {"turn": 1})

    # ★ 精确造隙：在 read_after 第一次返回后、run_status 查询前挂起，
    #   等主控把间隙里的事件写完再放行。
    #
    #   ⚠️ 不能用 `asyncio.sleep(0)` 之类的运气法。第一版探针就是这么写的，
    #   结果整个接缝在 sleep 期间已经跑完进了实时循环，**间隙根本没形成**，
    #   于是无论怎么改代码测试都是绿的 —— 一个永远绿的假测试。
    gate = asyncio.Event()
    real_read_after = log.read_after
    calls = {"n": 0}

    async def gated_read_after(run_id: str, after: int):
        rows = await real_read_after(run_id, after)
        calls["n"] += 1
        if calls["n"] == 1:
            await gate.wait()
        return rows

    log.read_after = gated_read_after  # type: ignore[method-assign]

    frames: list[Event] = []

    async def consume() -> None:
        async for ev in replay_then_live(log, bus, rid, after=0, queue_timeout=0.05):
            frames.append(ev)

    task = asyncio.create_task(consume())
    await asyncio.sleep(0.05)  # 让第一次 read_after 跑完并卡在 gate

    # ★ 间隙：写最终答案 + 把 Run 收敛成终态（真实路径里这是一个事务）
    await log.append(
        rid,
        "message_committed",
        {
            "role": "assistant",
            "turn": 1,
            "messages": [
                {
                    "id": "m1",
                    "seq": 1,
                    "role": "assistant",
                    "run_id": rid,
                    "payload": {"role": "assistant", "content": "FINAL ANSWER"},
                }
            ],
        },
    )
    async with maker() as s:
        r = await s.get(Run, rid)
        r.status = "completed"
        r.finished_at = now_iso()
        await s.commit()
    await log.append(rid, "run_finished", {"status": "completed", "reason": "done_by_upstream"})

    gate.set()
    await asyncio.wait_for(task, timeout=5.0)

    frames = [f for f in frames if not is_heartbeat(f)]
    types = [f.type for f in frames]

    # ① 最终答案必须送到 —— 这是「错误版本 2」丢的东西
    assert "message_committed" in types, (
        f"间隙里的 message_committed 被吞了，最终答案永久丢失：{types}\n"
        "  客户端会看到 Run 结束但没有任何回答。"
    )
    committed = [f for f in frames if f.type == "message_committed"]
    assert committed[0].data["messages"][0]["payload"]["content"] == "FINAL ANSWER"

    # ② 不能伪造 reason —— 真实原因必须原样透传
    fin = [f for f in frames if f.type == "run_finished"]
    assert len(fin) == 1, f"run_finished 应该恰好一条：{types}"
    assert fin[0].data["reason"] == "done_by_upstream", (
        f"reason 被伪造了：{fin[0].data['reason']!r}\n"
        "  真实原因是 done_by_upstream，客户端靠它区分"
        "「正常完成」和「被取消」—— 伪造会让 UI 显示错误的结束状态。"
    )

    # ③ 顺序：终态必须最后
    assert types[-1] == "run_finished", f"run_finished 不是最后一帧：{types}"


async def test_finish_not_duplicated_when_replay_has_it(maker):
    """回放里**已有** run_finished 时，不能补发出第二条。

    只补不查会让客户端收到两条终态。
    """
    bus = EventBus()
    log = EventLog(maker, bus)
    _, rid = await _mk_run(maker)
    await log.append(rid, "run_started", {})
    await log.append(rid, "run_finished", {"reason": "ok"})
    async with maker() as s:
        r = await s.get(Run, rid)
        r.status = "completed"
        r.finished_at = now_iso()
        await s.commit()

    frames = [
        ev
        async for ev in replay_then_live(log, bus, rid, after=0, queue_timeout=0.05)
        if not is_heartbeat(ev)
    ]
    types = [f.type for f in frames]
    assert types.count("run_finished") == 1, f"run_finished 重复了：{types}"


# ============================================================
# 3.6 跨轮回放：committed_turns 必须在**回放阶段**就填
# ============================================================


async def test_committed_turns_collected_during_replay(maker):
    """回放里出现的 `message_committed` 必须立刻记进 `committed_turns`。

    ## 不这么做的后果（实测抓到的）

    当 `message_committed(turn=1, seq=3)` 出现在**回放**里时，实时循环的
    seq 去重会把它 `continue` 掉（`ev.seq <= last_sent`），于是它永远走不到
    `committed_turns.add(...)` 那一行。集合是空的，于是：

      · 队列里残留的 `text_delta(turn=1, offset=11)` 因为
        `committed_turns` 空、`cover=(0,0)` 而被**放行**
      · 客户端在 `message_committed` 之后又收到一截旧文字

    实测输出：
      ['run_started', 'turn_started', 'message_committed'(3),
       'text_delta'(turn=1, 'STALE_TURN1', offset=11), 'run_finished'(4)]

    ⚠️ 变异反证：把回放循环里的 `committed_turns.add` 删掉 → 本测试红
       （`STALE_TURN1` 重新出现）。
    """
    bus = EventBus()
    log = EventLog(maker, bus)
    buf = ActiveRunBuffer()
    _sid, rid = await _mk_run(maker)

    await log.append(rid, "run_started", {})
    await log.append(rid, "turn_started", {"turn": 1})
    # Turn 1 已提交，进了 messages
    await log.append(
        rid,
        "message_committed",
        {"role": "assistant", "turn": 1, "messages": [{"id": "m1", "seq": 1}]},
    )
    # Turn 2 已经开始，buffer 被 start_turn 换成新的空槽 —— 于是 snap 为 None
    buf.start_turn(rid, 2)

    async def drive() -> list[Event]:
        # ⚠️ 三条都不能省，否则本测试恒绿、变异打不红：
        #
        #   ① Run **必须保持 running** —— 终态会让接缝走终态分支，
        #      根本不进实时循环。
        #   ② `emit_transient` 必须**在订阅建立之后**调 —— `publish` 只投给
        #      当时已存在的队列，订阅前发的事件直接消失（我第一版就这么错，
        #      于是 `[LIVE]` 一次没打印，测试永远是绿的）。
        #   ③ `run_finished` 要经 `bus.publish` 进队列，不能用 `log.append`
        #      —— append 只落库不广播，实时循环永远等不到它。
        out: list[Event] = []

        async def push_after_subscribe() -> None:
            # 等 replay_then_live 内部 subscribe 完成（回放已开始吐帧）
            while not out:
                await asyncio.sleep(0)
            # 队列里残留 Turn 1 的旧 delta：Turn 1 已提交，它必须被丢掉
            log.emit_transient(rid, "text_delta", {"turn": 1, "delta": "STALE_TURN1", "offset": 11})
            bus.publish(
                Event(type="run_finished", data={"status": "completed", "reason": "done"}, seq=99, run_id=rid)
            )

        pusher = asyncio.create_task(push_after_subscribe())
        async for ev in replay_then_live(
            log, bus, rid, after=0, queue_timeout=0.05, buffer=buf
        ):
            out.append(ev)
        await asyncio.wait_for(pusher, timeout=5.0)
        return [e for e in out if not is_heartbeat(e)]

    frames = await asyncio.wait_for(drive(), timeout=5.0)

    stale = [f for f in frames if f.type == "text_delta" and f.data.get("delta") == "STALE_TURN1"]
    assert not stale, (
        "Turn 1 已提交，它的残留 delta 却被放行了 —— 客户端会在最终答案后面"
        f"再看到一截旧文字。实际帧：{[(f.type, f.data) for f in frames]}"
    )


# ============================================================
# 3.7 stream_snapshot：位置与 seq
# ============================================================


async def test_no_snapshot_when_run_already_terminal(maker):
    """Run 已是终态时，**绝不能**发 `stream_snapshot`。

    ## 修之前的样子

    原代码先采快照、后查状态：

        snap = buffer.snapshot(...)      ← 这里
        if snap: yield stream_snapshot
        status = await log.run_status()  ← 才查
        if status in TERMINAL: return

    于是 Run 已经 failed / completed、buffer 里还留着最后一轮的半成品时，
    `stream_snapshot` 会发在 `run_finished` **之后**。客户端收到终态后
    又收到一条"正在生成"，界面永远停在打字状态。

    实测复现：`['run_started', 'run_finished', 'stream_snapshot']`

    ⚠️ 变异反证：把快照挪回 `run_status` 之前 → 本测试红。
    """
    bus = EventBus()
    log = EventLog(maker, bus)
    buf = ActiveRunBuffer()
    _sid, rid = await _mk_run(maker, status="completed")

    await log.append(rid, "run_started", {})
    await log.append(rid, "run_finished", {"status": "completed", "reason": "done"})
    # 模拟残留：run 已终态，buffer 里还留着半成品
    buf.start_turn(rid, 1)
    buf.append(rid, "ZOMBIE_TEXT")

    frames = [
        ev
        async for ev in replay_then_live(log, bus, rid, after=0, queue_timeout=0.05, buffer=buf)
        if not is_heartbeat(ev)
    ]
    types = [f.type for f in frames]

    assert "stream_snapshot" not in types, (
        f"Run 已终态却发了 stream_snapshot：{types}\n"
        "  客户端收到终态后又收到'正在生成'，界面会永远停在打字状态。"
    )


async def test_transient_snapshot_has_zero_seq(maker):
    """`stream_snapshot` 是瞬态事件，`seq` 必须是 0。

    ## 修之前的样子

    传的是 `seq=last_sent` —— 借用最近一条持久事件的 seq。
    `to_sse()` 看到非零 seq 就发 `id: N`，于是客户端收到一个**重复的
    SSE id**。浏览器把 Last-Event-ID 记成 N，重连时带 `after=N`
    就会漏掉那条 seq 恰好是 N 的持久事件。

    ⚠️ 变异反证：改回 `seq=last_sent` → 本测试红。
    """
    bus = EventBus()
    log = EventLog(maker, bus)
    buf = ActiveRunBuffer()
    _sid, rid = await _mk_run(maker, status="running")

    await log.append(rid, "run_started", {})
    await log.append(rid, "turn_started", {"turn": 1})
    buf.start_turn(rid, 2)
    buf.append(rid, "生成中的文本")

    async def drive() -> list:
        out = []

        async def stopper() -> None:
            while not out:
                await asyncio.sleep(0)
            bus.publish(
                Event(type="run_finished", data={"status": "completed", "reason": "ok"}, seq=99, run_id=rid)
            )

        t = asyncio.create_task(stopper())
        async for ev in replay_then_live(log, bus, rid, after=0, queue_timeout=0.05, buffer=buf):
            out.append(ev)
        await asyncio.wait_for(t, timeout=5.0)
        return [e for e in out if not is_heartbeat(e)]

    frames = await asyncio.wait_for(drive(), timeout=5.0)
    snaps = [f for f in frames if f.type == "stream_snapshot"]
    assert snaps, f"没发 snapshot，测试前提不成立：{[f.type for f in frames]}"
    assert snaps[0].seq == 0, (
        f"瞬态快照带了 seq={snaps[0].seq} —— to_sse() 会发重复的 `id:` 行，"
        "客户端拿它当断点重连会漏事件。"
    )
    assert "id:" not in snaps[0].to_sse(), snaps[0].to_sse()


# ============================================================
# 6. EventBus 内存边界（外审挖出的泄漏与 OOM 面）
# ============================================================


async def test_bus_forget_clears_subscribers_but_keeps_closed(maker):
    """`finish()` 必须调 `bus.forget()` 清订阅表，但**必须保留 `_closed`**。

    ## 这条测试的第一版断言了错误的期望值

    第一版写的是：

        assert rid not in bus._closed      # ← 错

    那正是让 `_closed` **彻底变成死代码**的写法。看时序：

        publish()  → _closed[rid] = None      （同步）
        close()    → _closed[rid] = None      （同步）
        forget()   → _closed.pop(rid)         （同步，中间零 await）

    三步之间**没有任何 await**，所以 `_closed` 的存活时间恒为 0。
    它本该覆盖"Run 刚结束、客户端马上重连"这个窗口，结果是**从不覆盖**。
    我上一轮为它加的 `CLOSED_MAXSIZE` 有界机制因此整个是死代码。

    它之所以没导致挂死，纯靠 `replay_then_live` 里那次 DB `run_status()`
    查询兜底 —— 也就是说这个数据结构一直在白占内存、不起作用。

    ## 正确的契约

      · `_subs`：活订阅者 → **必须清**（不清才真泄漏）
      · `_closed`：已结束标记 → **必须留**，靠容量上限自然淘汰

    ⚠️ 变异反证：在 `forget()` 里加回 `self._closed.pop(run_id)`
       → 本测试红。
    """
    from coach.run_manager import RunManager

    bus = EventBus()
    log = EventLog(maker, bus)
    buf = ActiveRunBuffer()
    mgr = RunManager(maker, bus, log, buf)
    _sid, rid = await _mk_run(maker, status="running")

    bus.subscribe(rid)
    assert bus.subscriber_count(rid) == 1

    await mgr.finish(rid, "completed", "done")

    # ① 订阅者必须被清（这是 forget 的真正职责）
    assert bus.subscriber_count(rid) == 0, (
        "finish() 之后还有活订阅者 —— 长跑进程每次 Run 都漏一个队列"
    )
    # ② `_closed` 必须保留，否则"Run 结束→客户端立刻重连"这个窗口
    #    没有任何内存标记兜底，只能靠一次 DB 查询
    assert rid in bus._closed, (  # noqa: SLF001
        "finish() 把 _closed 里的 rid 也删了 —— 那个标记的存活时间变成 0，"
        "整条'已结束'快路径都失效，每次重连都要多查一次 DB。"
    )
    # ③ 已结束的 Run 在订阅时应立刻拿到哨兵（这是 _closed 的唯一用途）
    q2 = bus.subscribe(rid)
    first = q2.get_nowait()
    assert first.data.get("__sentinel__") is True, (
        "已结束的 Run 订阅后没有立刻收到哨兵 —— 消费方会一直等到超时"
    )


async def test_bus_closed_set_is_bounded(maker):
    """即使某条路径漏调 `forget()`，`_closed` 也不能无限增长。

    这是第二道防线。第一道是 `finish()` 里显式调 `forget()`（上面的测试），
    但将来新增收尾路径（比如审批超时、崩溃恢复）很可能忘掉 ——
    那时容量上限兜底，淘汰的是**最旧**的 run_id。

    淘汰是安全的：`_closed` 只服务"Run 刚结束、客户端马上重连"这几秒窗口。
    """
    bus = EventBus()
    for i in range(EventBus.CLOSED_MAXSIZE + 500):
        bus.close(f"run_{i}")

    assert len(bus._closed) == EventBus.CLOSED_MAXSIZE, (  # noqa: SLF001
        f"_closed 大小 {len(bus._closed)} 超过上限 {EventBus.CLOSED_MAXSIZE}"
    )
    # 最旧的被淘汰，最新的还在
    assert "run_0" not in bus._closed  # noqa: SLF001
    assert f"run_{EventBus.CLOSED_MAXSIZE + 499}" in bus._closed  # noqa: SLF001


async def test_slow_subscriber_is_dropped_not_buffered_forever(maker):
    """慢订阅者被踢掉，而不是让队列无限增长到 OOM。

    ## 真实风险

    原来是 `asyncio.Queue()`（maxsize=0 = 无界）。`text_delta` 每 token 一条，
    正常一轮几千条。一个网络半开的慢客户端不消费，事件就在它队列里无限堆。
    几个这样的客户端足以把进程拖到 OOM。

    丢一条 `text_delta` 的代价是"这个客户端少几个字"，但它可以带
    `after=N` 重连续上（持久事件都在库里）。队列无限增长的代价是
    整个进程死掉，所有客户端一起完蛋。
    """
    bus = EventBus()
    rid = "run_x"
    q = bus.subscribe(rid)
    assert q.maxsize == EventBus.QUEUE_MAXSIZE > 0, (
        f"队列是无界的（maxsize={q.maxsize}）—— 慢客户端能把内存吃光"
    )

    # 灌满 + 溢出
    for i in range(EventBus.QUEUE_MAXSIZE + 10):
        bus.publish(Event(type="text_delta", data={"turn": 1, "delta": str(i)}, run_id=rid))

    assert bus.dropped_slow_subscribers >= 1, "溢出后没有记录踢人事件（不可观测）"
    # 队列不应残留超过上限的积压
    assert q.qsize() <= EventBus.QUEUE_MAXSIZE


# ============================================================
# 思考过程缓冲（reasoning）
# ============================================================


def test_reasoning_offset_is_independent_from_text():
    """⚠️ reasoning 与 text 的偏移**必须各自计数**。

    混用同一套坐标会让 `(turn, offset)` 去重错位 ——
    症状极隐蔽：不报错，只是"偶尔少几个字的思考"。
    """
    buf = ActiveRunBuffer()
    buf.start_turn("r1", 1)

    assert buf.append("r1", "回答") == 2
    # reasoning 从头计数，不受 text 影响
    assert buf.append_reasoning("r1", "思考") == 2
    assert buf.append("r1", "继续") == 4
    assert buf.append_reasoning("r1", "继续想") == 5


def test_append_reasoning_without_start_turn_returns_minus_one():
    """没 start_turn 时返回 -1（防御性，调用方据此丢弃）。"""
    buf = ActiveRunBuffer()
    assert buf.append_reasoning("nope", "x") == -1


def test_start_turn_resets_reasoning():
    buf = ActiveRunBuffer()
    buf.start_turn("r1", 1)
    buf.append_reasoning("r1", "第一轮思考")
    buf.start_turn("r1", 2)
    # 新一轮从 0 起算
    assert buf.append_reasoning("r1", "第二轮") == 3


def test_snapshot_includes_reasoning_even_before_any_text():
    """P1-7a：`stream_snapshot` **必须**带 reasoning —— 包括正文还空着的时候。

    ## 这条测试原来是反面断言（"当前语义：不带 reasoning"）

    旧版本把"纯思考阶段刷新页面会丢光推理内容"记成「已知并接受的现状」。
    那不是取舍，是个洞：推理模型思考十几秒，这十几秒里 `text` 一直是空，
    用户一刷新，界面从「正在思考」直接跳到正文（或者干脆什么都没有）。

    现在判据是"`text` 或 `reasoning` 任一非空就有快照"，两个坐标一起带。
    """
    buf = ActiveRunBuffer()
    buf.start_turn("r1", 1)
    buf.append_reasoning("r1", "思考中")

    # 还没有正文，但已经有推理 → 必须有快照（否则刷新丢推理）
    snap = buf.snapshot("r1")
    assert snap is not None, "纯思考阶段也必须有快照，否则刷新会丢光推理内容"
    assert snap["text"] == "" and snap["offset"] == 0
    assert snap["reasoning"] == "思考中"
    assert snap["reasoning_offset"] == 3

    buf.append("r1", "正文")
    snap2 = buf.snapshot("r1")
    assert snap2 == {
        "turn": 1,
        "text": "正文",
        "offset": 2,
        "reasoning": "思考中",
        "reasoning_offset": 3,
    }



# ============================================================
# N. 事务内追加原语：append_in / build_event / next_seq_in
# ============================================================


async def test_append_in_two_events_one_transaction(maker):
    """一个事务里写两条事件 —— `base` / `base + 1` 必须都落库且连续。

    这是 `RunManager.finish()`（状态 + run_finished）与 M2-0 的审批兑现
    （approvals 状态 + approval_resolved，甚至再加 run_finished）的共同形态。
    """
    _sid, rid = await _mk_run(maker)
    log = EventLog(maker, EventBus())

    async with maker() as s:
        base = await log.next_seq_in(s, rid)
        await log.append_in(s, rid, "turn_started", {"turn": 1}, seq=base)
        await log.append_in(
            s, rid, "run_finished", {"status": "completed", "reason": "ok"}, seq=base + 1
        )
        await s.commit()

    evs = await log.read_after(rid, 0)
    assert [e.seq for e in evs] == [base, base + 1], [e.seq for e in evs]
    assert [e.type for e in evs] == ["turn_started", "run_finished"]

    # 反向控制：下一条必须接着 base+2（真值来自库里的 MAX(seq)）
    async with maker() as s:
        assert await log.next_seq_in(s, rid) == base + 2


async def test_next_seq_in_increments_within_one_transaction(maker):
    """同一个事务里连调两次 → **递增**（2 然后 3）。

    ## 这条测试是 P0-3 的正面证据

    删游标之前，这条测试断言的是反面：游标"热"的时候两次都返回同一个值
    （`cursor + 1`，不查库），而"冷"的时候靠 autoflush 显得正常 ——
    冷热两套行为并存，正是它逼出了"每条写事件路径都要带 3 轮重试"。

    现在只有一条路：`SELECT MAX(seq)`，autoflush 先把待插行刷下去
    ⇒ 两次拿到的是递增的值，与"这个 run 之前写没写过事件"无关。
    """
    _sid, rid = await _mk_run(maker)
    log = EventLog(maker, EventBus())
    await log.append(rid, "run_started", {})  # 先提交一条（老实现里这会让游标变热）

    async with maker() as s:
        a = await log.next_seq_in(s, rid)
        assert a == 2
        await log.append_in(s, rid, "turn_started", {"turn": 1}, seq=a)
        b = await log.next_seq_in(s, rid)
        await s.rollback()
    assert b == 3, f"同一事务内连调必须递增（3），实际 {b}"


async def test_append_in_same_seq_twice_hits_unique_constraint(maker):
    """同一个 seq 写两条 → 撞 `uq_run_events_run_seq`。

    这是"忘了 +1"的真实下场。写成测试是为了让下一个人撞到
    `IntegrityError` 时能搜到这条注解，而不是去怀疑 SQLite。
    """
    from sqlalchemy.exc import IntegrityError

    _sid, rid = await _mk_run(maker)
    log = EventLog(maker, EventBus())

    async with maker() as s:
        seq = await log.next_seq_in(s, rid)
        await log.append_in(s, rid, "turn_started", {"turn": 1}, seq=seq)
        await log.append_in(s, rid, "turn_started", {"turn": 2}, seq=seq)  # 同一个 seq
        with pytest.raises(IntegrityError, match="run_events"):
            await s.commit()


async def test_append_in_refuses_transient_type(maker):
    """瞬态类型不许进事务内追加 —— 与 `append()` 同一条白名单。"""
    _sid, rid = await _mk_run(maker)
    log = EventLog(maker, EventBus())

    async with maker() as s:
        with pytest.raises(ValueError, match="不是可持久化事件"):
            await log.append_in(s, rid, "text_delta", {}, seq=1)


async def test_append_in_does_not_commit_and_rollback_leaves_no_seq_gap(maker):
    """`append_in` 只 `session.add`：不自己提交；回滚后不留 seq 空洞。

    不落库：另一个 session（新连接）读不到。
    不留空洞：回滚之后重新分配，seq 必须还是 1 —— 如果游标在事务里就前进了，
    下一条会拿到 2，而库里永远没有 1，`after=N` 的续播就多了一个空位。
    """
    _sid, rid = await _mk_run(maker)
    log = EventLog(maker, EventBus())

    async with maker() as s:
        seq = await log.next_seq_in(s, rid)
        await log.append_in(s, rid, "turn_started", {"turn": 1}, seq=seq)
        assert await log.read_after(rid, 0) == [], "append_in 不该自己提交"
        await s.rollback()

    assert await log.read_after(rid, 0) == [], "回滚后不该留痕"
    async with maker() as s:
        assert await log.next_seq_in(s, rid) == 1, "回滚后 seq 必须从 1 重新开始，不能留空洞"


async def test_build_event_is_the_single_construction_point(maker):
    """`build_event` 产出可插入的行，且 JSON **不转义**中文。

    `ensure_ascii=False` 是两处内联构造最容易漂移的那一格：
    漏了它不报错，只是回放时中文变成 `\\uXXXX`。
    """
    from coach.events import build_event

    _sid, rid = await _mk_run(maker)
    row = build_event(rid, 1, "turn_started", {"note": "中文"})
    assert row.run_id == rid and row.seq == 1 and row.type == "turn_started"
    assert "中文" in row.data_json, row.data_json
    assert "\\u" not in row.data_json, row.data_json


# ============================================================
# P0-3：seq 分配挂在 `BEGIN IMMEDIATE` 上（并发写不撞、不留空洞）
# ============================================================


async def test_concurrent_appends_get_contiguous_seq(maker):
    """20 条并发 `append`：**全部成功、seq 连续 1..20、无重复**。

    ## 这条测试是 `write_txn` 的正面证据（也是"删掉重试循环"的许可证）

    删掉内存游标 + 删掉 3 轮 `IntegrityError` 重试之后，seq 的唯一保证就是
    **写事务串行**（`BEGIN IMMEDIATE`）：`SELECT MAX(seq)+1` 与随后的
    `INSERT` 之间不可能被另一条写事务插进来。

    实测：把 `EventLog.append` 里的 `write_txn` 换回普通的 `self._maker()`
    （deferred）之后，20 条并发里会有若干条抛
    `OperationalError: database is locked`（读快照过期后升级写锁 ⇒
    `SQLITE_BUSY_SNAPSHOT`，`busy_timeout` 管不到这种），或者算出重号撞
    `uq_run_events_run_seq` —— 这里都会红。
    """
    bus = EventBus()
    log = EventLog(maker, bus)
    _, rid = await _mk_run(maker)

    async def one(i: int):
        return await log.append(rid, "turn_started", {"i": i})

    results = await asyncio.gather(*[one(i) for i in range(20)], return_exceptions=True)
    errors = [r for r in results if isinstance(r, BaseException)]
    assert errors == [], f"并发 append 抛了异常：{errors[:3]}"

    seqs = sorted(r.seq for r in results)
    assert seqs == list(range(1, 21)), f"seq 不连续或有重复：{seqs}"

    evs = await log.read_after(rid, 0)
    assert [e.seq for e in evs] == list(range(1, 21))


async def test_write_txn_really_sends_begin_immediate(tmp_path):
    """`write_txn` 发的**就是** `BEGIN IMMEDIATE`，而且没和 SQLAlchemy 的隐式事务打架。

    P0-1 要求"先在 sqlite+aiosqlite + SQLAlchemy 2 async 下实测，确认它真正
    发送了 BEGIN IMMEDIATE 且不与 SQLAlchemy 隐式事务冲突"。这条测试就是
    那个实测的固化版：把引擎上真正执行的语句抓下来，逐条断言。

    它能打红的情况（都是真实会发生的写法错误）：
      · 有人在 `write_txn` 里改用 `SET TRANSACTION`/忘了加 IMMEDIATE
      · SQLAlchemy 的 autobegin 先发了一条 BEGIN，于是第二条
        `BEGIN IMMEDIATE` 会 `cannot start a transaction within a transaction`
      · 有人在进入 `write_txn` **之前**先查了一次库（同样的冲突）

    另外还有一条独立的锁语义证据在
    `test_concurrent_appends_get_contiguous_seq`（20 条并发全部成功、seq 连续）。
    """
    from sqlalchemy import event, text

    from coach.txn import write_txn

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'b.db'}")
    install_pragmas(engine)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    m = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)

    statements: list[str] = []

    @event.listens_for(engine.sync_engine, "before_cursor_execute")
    def _spy(_conn, _cursor, statement, _params, _ctx, _many):  # noqa: ANN001
        statements.append(statement)

    try:
        statements.clear()
        async with write_txn(m) as s:
            await s.execute(text("SELECT 1"))
            await s.commit()
    finally:
        await engine.dispose()

    upper = [st.strip().upper() for st in statements]
    assert upper[0] == "BEGIN IMMEDIATE", (
        f"write_txn 的第一条语句必须是 BEGIN IMMEDIATE，实际是 {statements[:3]}"
    )
    # 反向控制：后面确实是我们的业务语句（不是"什么都没发"才通过的）
    assert any("SELECT 1" in st.upper() for st in upper), statements
    # 不能出现第二条 BEGIN（那就是和 SQLAlchemy 的 autobegin 打架）
    assert sum(1 for st in upper if st.startswith("BEGIN")) == 1, statements
