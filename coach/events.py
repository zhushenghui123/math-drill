"""事件总线与可回放事件流。

# 这个模块解决的两个问题

## 问题一：SSE 的「追赶 → 实时」接缝

客户端带 `after=N` 重连，服务端要干两件事：
1. 把 `seq > N` 的历史事件从数据库里捞出来重发；
2. 接着推实时产生的新事件。

**99% 的手写实现会在这个接缝上丢事件**：

    # ❌ 必丢
    for ev in await db.list_events(run_id, after=N):
        yield ev
    async for ev in bus.subscribe(run_id):   # ← 查库结束到订阅之间的窗口，永久丢
        yield ev

反过来的写法（先订阅再查库）有两个次生 bug：
1. **重复**：seq=5 既在查库结果里，又在队列里。
2. **终态死等**：如果 Run 在查库期间已经结束，订阅会永远等不到信号。

正确的接缝协议（本模块 `replay_then_live()` 实现）：
    先订阅 → 再查库 → `last_sent_seq` 单调推进去重 → 终态立即关流

去重靠 `seq` 单调：`if ev.seq <= last_sent: continue`。精确、O(1)、
不需要比哈希或内容。这是 `run_events.seq` 存在的全部理由。

## 问题二：哪些事件该落库

**只落里程碑，不落 token 流帧。**
50 token/s × 并发会话会把 SQLite WAL 写穿，更会让单次对话多出几千条垃圾行。

但"用户在一轮回答吐到一半时刷新页面"要能续上 —— 那靠 `ActiveRunBuffer`
在内存里维护半成品文本，刷新时先回放 DB 事件、再补一帧 `stream_snapshot`、
然后接实时 delta。

服务真 kill -9 崩了：半轮本来就不该进 messages（见 models.py 的
interrupted 说明），所以"丢掉"是正确行为，不是数据损失。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections import OrderedDict, defaultdict
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any, Final

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from coach.models import TERMINAL_STATUSES, Run, RunEvent, new_id, now_iso
from coach.txn import write_txn

# ============================================================
# 事件类型白名单
# ============================================================

# ⚠️ **白名单里的每一类都必须有生产者。**
#
# v1 的血账：`answer` 声明了很久但 loop.py 从来没 emit 过；`error` 同样。
# 后果不是报错，是前端写了一段**永不执行**的 switch 分支，而且它看起来
# 像"已实现"。缺功能会有人去找，假实现不会。
#
# `test_events.py::test_every_declared_type_has_producer` 会去 grep 生产代码，
# 确认每个类型至少有一个 emit 点。
PERSISTED_EVENT_TYPES: Final[frozenset[str]] = frozenset({
    "run_started",       # Run 开始跑（seq=1）
    "turn_started",      # 一轮开始
    "message_committed", # 一条消息已落 messages 表（成功）
    "attempt_recorded",  # 一次未成功的尝试已落 attempts 表
    "tool_started",      # 工具开始执行
    "tool_finished",     # 工具执行结束（含三态 ok）
    "approval_requested",# 高危操作等待人工审批
    "approval_resolved", # 审批有了结果
    "run_finished",      # 终态（唯一收尾事件）
})

# 瞬态事件：**只走内存，不落库**。
# 客户端刷新时由 ActiveRunBuffer 补一帧快照接上，详见模块文档。
TRANSIENT_EVENT_TYPES: Final[frozenset[str]] = frozenset({
    "text_delta",        # 文本增量
    "reasoning_delta",   # 思考过程增量（模型的内部推理，不是回答）
    "stream_snapshot",   # 刷新续播时补的半成品快照
    "notice",            # 提示（敏感内容/凭据形态等），只在最后出现
})

ALL_EVENT_TYPES: Final[frozenset[str]] = PERSISTED_EVENT_TYPES | TRANSIENT_EVENT_TYPES


@dataclass(frozen=True, slots=True)
class Event:
    """一条事件。

    `seq` 对瞬态事件是 0（它们不参与回放，也不该有数据库序列号）。
    """

    type: str
    data: dict[str, Any] = field(default_factory=dict)
    seq: int = 0
    run_id: str = ""

    def __post_init__(self) -> None:
        # 未知类型在**构造那一刻**炸，不等到前端 switch 落空。
        # 错误发生在离源头最近的地方 —— 这是白名单的全部价值。
        if self.type not in ALL_EVENT_TYPES:
            raise ValueError(
                f"未知事件类型 {self.type!r}；允许的：{sorted(ALL_EVENT_TYPES)}"
            )

    @property
    def is_terminal(self) -> bool:
        """是不是"这个 Run 到此结束"的信号。

        ⚠️ 只有 `run_finished` 算终态。`attempt_recorded` 虽然是失败，
        但它是**可重试**的中间事件 —— 把它当终态会让客户端过早关流。
        """
        return self.type == "run_finished"

    def to_sse(self) -> str:
        """序列化为 SSE 帧。

        `id:` 带 seq —— 浏览器的 EventSource 会自动在重连时发
        `Last-Event-ID`，但我们**不依赖**它（它只在一个浏览器里可靠，
        换个标签页就没了）。客户端显式用 `?after=N`，这是可测的。
        """
        payload = json.dumps({"type": self.type, "seq": self.seq, "data": self.data},
                             ensure_ascii=False)
        lines = []
        if self.seq:
            lines.append(f"id: {self.seq}")
        lines.append(f"event: {self.type}")
        lines.append(f"data: {payload}")
        return "\n".join(lines) + "\n\n"


# ============================================================
# 内存总线
# ============================================================


class EventBus:
    """进程内发布/订阅。

    ## 为什么订阅者拿的是 Queue 而不是回调

    回调版本的两个已知坏处（v1 都踩过）：
    1. 回调里抛异常会被外层 `except Exception` 吞掉，中止信号传不出去。
    2. 慢订阅者会阻塞发布者 —— 发布者在写库的事务里等 SSE 客户端，
       一个卡住的浏览器能让整个 Run 停住。

    Queue 版本：发布者只 `put_nowait`，谁慢谁自己积压。
    """

    # 每个订阅者的队列上限。
    #
    # ⚠️⚠️ 原来是 `asyncio.Queue()`（maxsize=0 = **无界**）。
    #    text_delta 是每 token 一条，正常一轮几千条。一个网络半开的
    #    慢 SSE 客户端不会消费，事件就在它的队列里无限堆积 ——
    #    几个这样的客户端足以把进程拖到 OOM。这是真实的资源耗尽面，
    #    不是理论风险。
    #
    # 4096 条的余量：按每条约 100 字节算约 400KB/订阅者，
    # 够容纳一次瞬断（客户端重连前积压的量），又不至于失控。
    QUEUE_MAXSIZE: Final[int] = 4096

    # `_closed` 的容量上限。
    #
    # `forget()` 的注释写着"避免进程长跑时字典无限增长"，但**生产代码
    # 从来没调过 `bus.forget()`** —— 只有 `run_manager.finish()` 里调了
    # `self._log.forget()`（那是 EventLog 的，不是 EventBus 的）。
    # 于是每次 Run 结束都在 `_closed` 里永久留一个 run_id。
    #
    # 两道防线：① finish() 里补上 bus.forget()（正常路径）；
    # ② 这里设容量上限（兜底，防止某条路径漏调就永久泄漏）。
    #
    # ⚠️ 用 OrderedDict 而不是 set：需要按插入顺序淘汰最旧的。
    #    淘汰是**安全的**：`_closed` 只用于"订阅时补哨兵"，
    #    而它服务的场景是"Run 刚结束、客户端马上重连"这几秒窗口。
    CLOSED_MAXSIZE: Final[int] = 1024

    def __init__(self) -> None:
        self._subs: dict[str, set[asyncio.Queue[Event]]] = defaultdict(set)
        # 有序集合：保留插入顺序，超限时从最旧的一端淘汰。
        self._closed: OrderedDict[str, None] = OrderedDict()
        # 被踢掉的慢订阅者数（可观测性：出问题时能看见，不是静默丢）
        self.dropped_slow_subscribers: int = 0

    def subscribe(self, run_id: str) -> asyncio.Queue[Event]:
        """订阅。**必须在查库之前调用**（见模块文档的接缝协议）。"""
        q: asyncio.Queue[Event] = asyncio.Queue(maxsize=self.QUEUE_MAXSIZE)
        self._subs[run_id].add(q)
        # ⚠️ 已经结束的 Run 立刻被标记 closed，subscribe 时要马上投递哨兵。
        #    否则"Run 在订阅前就结束了"会让消费方永远等一个不会来的事件。
        if run_id in self._closed:
            q.put_nowait(_CLOSED_SENTINEL)
        return q

    def _mark_closed(self, run_id: str) -> None:
        """标记 run 已结束，并维持容量上限。"""
        self._closed[run_id] = None
        self._closed.move_to_end(run_id)
        while len(self._closed) > self.CLOSED_MAXSIZE:
            self._closed.popitem(last=False)

    def _offer(self, q: asyncio.Queue[Event], ev: Event) -> None:
        """投递，队列满时**踢掉慢订阅者**而不是无限堆积。

        丢掉一条 `text_delta` 的代价是"这个客户端少几个字"，
        但它可以带 `after=N` 重连续上（持久事件都在库里）。
        队列无限增长的代价是**整个进程 OOM**，所有客户端一起死。
        两害相权，选前者。

        踢掉之后 `_subs` 里这个队列不再收到任何东西，消费者的
        `q.get()` 会一直等到 `queue_timeout` 然后发心跳 —— 于是
        客户端会自然重连（心跳让它知道连接还活着，但收不到新事件时
        客户端本就应该重连拉历史）。这里另外补一个哨兵让它立刻醒。
        """
        try:
            q.put_nowait(ev)
        except asyncio.QueueFull:
            self.dropped_slow_subscribers += 1
            # ⚠️ 必须把 q 从 _subs 里**移出**，否则后续事件还会继续
            #    往这个已被清空的队列里塞，"踢掉"只是把队列内容换了。
            self._subs.get(ev.run_id, set()).discard(q)
            # 清空残留，投「你被踢了」哨兵（**不是**「Run 结束」哨兵）
            while not q.empty():
                with contextlib.suppress(asyncio.QueueEmpty):
                    q.get_nowait()
            with contextlib.suppress(asyncio.QueueFull):
                q.put_nowait(_DROPPED_SENTINEL)

    def unsubscribe(self, run_id: str, q: asyncio.Queue[Event]) -> None:
        self._subs[run_id].discard(q)
        if not self._subs[run_id]:
            self._subs.pop(run_id, None)

    def publish(self, ev: Event) -> None:
        """投递事件。终态事件投递后标记该 run 为 closed 并唤醒所有等待者。"""
        for q in list(self._subs.get(ev.run_id, ())):
            self._offer(q, ev)
        if ev.is_terminal:
            self._mark_closed(ev.run_id)
            for q in list(self._subs.get(ev.run_id, ())):
                self._offer(q, _CLOSED_SENTINEL)

    def close(self, run_id: str) -> None:
        """显式关流（Run 被回收但没发终态事件的兜底路径）。"""
        self._mark_closed(run_id)
        for q in list(self._subs.get(run_id, ())):
            self._offer(q, _CLOSED_SENTINEL)

    def forget(self, run_id: str) -> None:
        """Run 彻底结束后清订阅表。

        ## ⚠️⚠️ 这里**不能**清 `_closed`

        第一版写的是：

            self._subs.pop(run_id, None)
            self._closed.pop(run_id, None)      # ← 错

        于是 `_closed` 的存活时间恒为 0：

            publish()  → _closed[run_id] = None     （同步）
            close()    → _closed[run_id] = None     （同步）
            forget()   → _closed.pop(run_id)        （同步，中间零 await）

        中间**没有任何 await**，所以它覆盖不到任何一个"Run 刚结束、
        客户端马上重连"的窗口 —— 我上一轮为它加的 `CLOSED_MAXSIZE`
        有界机制**整个是死代码**。

        它之所以没导致挂死，纯靠 `replay_then_live` 里那次 DB
        `run_status()` 查询兜底（那也是那条 15% flaky 的修复方式）。

        ## 正确做法

        `_closed` 交给容量上限自然淘汰（`CLOSED_MAXSIZE = 1024`，
        1024 个字符串几十 KB）。被淘汰的旧 run_id 是安全的：
        超过重连窗口之后，`replay_then_live` 会用 DB `run_status()`
        立刻得出终态，不依赖 `_closed`。

        这里只清 `_subs` —— 那是**活订阅者**，不清才真的泄漏。
        """
        self._subs.pop(run_id, None)

    def subscriber_count(self, run_id: str) -> int:
        return len(self._subs.get(run_id, ()))


# 哨兵：告诉消费方"别等了，这个 run 不会再有事件"。用独立对象而不是
# `None`，因为 None 可能是合法的 data。
_CLOSED_SENTINEL: Final[Event] = Event(type="run_finished", data={"__sentinel__": True})

# ⚠️ 「你被踢了」和「Run 结束了」是**两件完全不同的事**，必须用两个哨兵。
#
# 第一版复用 `_CLOSED_SENTINEL`，于是一个慢客户端被踢掉时，
# `replay_then_live` 会 `return` 静默关流 —— 客户端**无法区分**
# 「Run 真的跑完了」和「我太慢被踢了、Run 其实还在跑」。
# 前者该停止重连、拉历史收尾；后者必须立刻带 `after=N` 重连。
#
# 混用的后果：慢客户端把"我还活着"误解成"活干完了"，
# 从此再也不重连，用户看着一个永远停在半截的界面。
_DROPPED_SENTINEL: Final[Event] = Event(type="notice", data={"__dropped__": True})


def _is_sentinel(ev: Event) -> bool:
    return ev.data.get("__sentinel__") is True


def _is_dropped(ev: Event) -> bool:
    return ev.data.get("__dropped__") is True


# ============================================================
# 持久化 + 广播（合一入口）
# ============================================================


def build_event(
    run_id: str, seq: int, type_: str, data: dict[str, Any] | None = None
) -> RunEvent:
    """构造一条待插入的 `RunEvent` 行 —— **全项目唯一的构造点**。

    不提交、不广播。调用方负责两件事：
    在**自己的写事务**里 `session.add(row)`、给一个合法的 `seq`。

    ## 为什么抽出来

    `RunEvent` 的构造原来在 `EventLog.append()` 和 `RunManager.finish()`
    里各写一遍。两处一旦漂移（比如一处忘了 `ensure_ascii=False`），
    同一条事件的内容就会因为"是谁写的"而不同 —— 而这种差别**不会报错**，
    只会在回放时多出几个 `\\uXXXX`。第三个写入点（审批兑现 +
    孤儿清理）马上要出现，所以先把它并成一处。
    """
    return RunEvent(
        id=new_id("ev"),
        run_id=run_id,
        seq=seq,
        type=type_,
        data_json=json.dumps(data or {}, ensure_ascii=False),
        created_at=now_iso(),
    )


class EventLog:
    """`run_events` 的读写 + 与 EventBus 的联动。

    ## seq 分配：**没有内存游标**

    每个 run 维护自己的单调序列，分配方式只有一种：在**写事务**里
    `SELECT COALESCE(MAX(seq), 0) + 1`（`next_seq_in`）。

    这里曾经有一个 `_cursor: dict[str, int]` 内存游标，为了省一次同库
    `<0.05ms` 的 `SELECT`。它的代价是**冷热两套行为**（热的时候直接
    `cursor + 1` 不查库 ⇒ 同一事务里连问两次拿到同一个值；冷的时候
    走 `MAX(seq)` 而 autoflush 会先把待插行刷下去 ⇒ 看起来正常），
    于是每条写事件路径都被迫带一个"3 轮 IntegrityError 重试 + flush
    位置讲究 + forget 清游标"的尾巴。

    现在那条尾巴整个删掉了，取而代之的是 `txn.write_txn()` 的
    `BEGIN IMMEDIATE`：写事务串行 ⇒ 事务内 `MAX(seq)+1` 就是唯一真相，
    不需要缓存、不需要重试。底层仍保留 `uq_run_events_run_seq` 唯一约束
    作为最后一道（它不是防线，是"如果以上都不成立，至少别写坏数据"）。
    """

    def __init__(
        self,
        maker: async_sessionmaker[AsyncSession],
        bus: EventBus,
    ) -> None:
        self._maker = maker
        self._bus = bus

    async def next_seq_in(self, session: AsyncSession, run_id: str) -> int:
        """在**调用方已经打开的事务里**分配一个 seq。

        ## 为什么需要这个而不是直接调 append()

        `append()` 自己开事务、提交、再广播。但有些写入必须和
        别的写操作**同一个事务**（比如"Run 状态变终态"和
        "run_finished 事件"）—— 否则中间会出现一个可观测的非法
        中间态：状态已经是 completed，但终态事件还没落库，
        此时重连的客户端会按协议立刻关流，永远收不到那个事件。

        ## 同一个事务里连调两次

        每次都会真的查库（SQLAlchemy 的 autoflush 先把本事务里待插入的
        行刷下去），所以两次拿到的是**递增**的值。这就是删掉内存游标的
        直接收益：冷热行为一致了。

        但**仍然建议**自己算基数（第 i 条用 `base + i`）并在 `append_in`
        显式传 `seq` —— 多写几条时省掉 N 次查询，而且读起来一眼看得出
        这几条是连续的。`append_in(seq=...)` 是必填参数，就是为了让
        "忘了递增"变成启动就报的 `TypeError`，而不是悄悄撞唯一约束。
        """
        mx = (
            await session.execute(
                select(func.coalesce(func.max(RunEvent.seq), 0)).where(
                    RunEvent.run_id == run_id
                )
            )
        ).scalar_one()
        return int(mx) + 1

    # 注：`seq_of()` 与 `note_seq()` 都已删除。前者曾经被 `finish()` 用来
    # 取广播 seq，但那个用法本身是错的（游标被清掉之后必然返回 0）；
    # 后者是内存游标的记账口 —— 游标没了，它的唯一职责也归零。
    # 留着一个"看起来能用、实际会返回 0"的方法，比删掉它更危险。

    async def append(
        self, run_id: str, type_: str, data: dict[str, Any] | None = None
    ) -> Event:
        """落库一条里程碑事件，然后广播。

        类型白名单只在 `append_in()` 里校验一次 —— 这里不再重复。
        两处校验迟早会写得不一样，而不一样的那次不会报错。

        ⚠️ 必须走 `write_txn`（`BEGIN IMMEDIATE`）：`MAX(seq)+1` 与随后的
        `INSERT` 之间不能有别的写事务插进来。实测并发 20 条 append：
        用默认 deferred 事务会有连接在升级写锁时拿到 `database is locked`，
        换成 immediate 之后 20 条 seq 连续且零异常
        （`test_concurrent_appends_get_contiguous_seq`）。
        """
        payload = data or {}
        async with write_txn(self._maker) as s:
            seq = await self.next_seq_in(s, run_id)
            await self.append_in(s, run_id, type_, payload, seq=seq)
            await s.commit()
        ev = Event(type=type_, data=payload, seq=seq, run_id=run_id)
        self._bus.publish(ev)
        return ev

    async def append_in(
        self,
        session: AsyncSession,
        run_id: str,
        type_: str,
        data: dict[str, Any] | None = None,
        *,
        seq: int,
    ) -> RunEvent:
        """在**调用方已打开的事务里**追加一条事件。

        不提交、不广播。写完由调用方 `commit`。

        ## `seq` 为什么是必填的

        两条：一是"一个事务里写多条事件"时，自己算一次基数（`base + i`）
        比每写一条都查一次库便宜，也让人一眼看出这几条是连续的；
        二是把它做成必填参数之后，"忘了递增"就是**不传就 TypeError**，
        而不是"悄悄算出重号、跑起来才撞唯一约束"。

        正确用法（写事务内，见 `txn.write_txn`）：

            base = await log.next_seq_in(s, rid)
            await log.append_in(s, rid, "approval_resolved", {...}, seq=base)
            await log.append_in(s, rid, "run_finished",      {...}, seq=base + 1)
            await s.commit()

        ## 这里**不做**的校验

        `seq` 的跨事务唯一性由写事务的 `BEGIN IMMEDIATE` 保证（写事务串行），
        `uq_run_events_run_seq` 只是最后一道数据完整性兜底 —— 它不该被撞到，
        撞到说明有人没走 `write_txn`。
        """
        if type_ not in PERSISTED_EVENT_TYPES:
            raise ValueError(
                f"{type_!r} 不是可持久化事件；瞬态事件请用 emit_transient()"
            )
        row = build_event(run_id, seq, type_, data)
        session.add(row)
        return row

    def emit_transient(self, run_id: str, type_: str, data: dict[str, Any] | None = None) -> Event:
        """广播一条不落库的瞬态事件（text_delta 等）。"""
        if type_ not in TRANSIENT_EVENT_TYPES:
            raise ValueError(
                f"{type_!r} 不是瞬态事件；需要可回放的请用 append()"
            )
        ev = Event(type=type_, data=data or {}, seq=0, run_id=run_id)
        self._bus.publish(ev)
        return ev

    async def read_after(self, run_id: str, after: int) -> list[Event]:
        """读出 `seq > after` 的持久化事件，按 seq 升序。"""
        async with self._maker() as s:
            rows = (
                await s.execute(
                    select(RunEvent)
                    .where(RunEvent.run_id == run_id, RunEvent.seq > after)
                    .order_by(RunEvent.seq)
                )
            ).scalars().all()
        return [
            Event(
                type=r.type,
                data=json.loads(r.data_json),
                seq=r.seq,
                run_id=r.run_id,
            )
            for r in rows
        ]

    async def run_status(self, run_id: str) -> str | None:
        async with self._maker() as s:
            st = (
                await s.execute(select(Run.status).where(Run.id == run_id))
            ).scalar_one_or_none()
        return st


# ============================================================
# 接缝协议：replay_then_live
# ============================================================


async def replay_then_live(
    log: EventLog,
    bus: EventBus,
    run_id: str,
    after: int,
    *,
    queue_timeout: float = 15.0,
    buffer: ActiveRunBuffer | None = None,
) -> AsyncIterator[Event | object]:
    """SSE 的唯一正确接法。顺序**不能改**。

    1. **先订阅**（在查库之前）—— 否则查库期间的实时事件永久丢失。
    2. **再查库**，同时读当前 status。
    3. 先吐查库结果，`last_sent` 单调推进。
    4. status 已是终态 → **立即关流**，绝不进队列等（否则永远等不到）。
    5. 否则消费队列，`seq <= last_sent` 的直接丢（序列事件去重）。
    6. 收到终态事件或哨兵 → 退出。

    `queue_timeout` 是心跳间隔：超时就 yield 一条注释帧（SSE 里 `:` 开头
    的行是心跳），让中间代理不断连。**不是**结束条件。
    """
    q = bus.subscribe(run_id)
    try:
        # ---- ③ 先回放历史 ----
        last_sent = after
        # 已提交过的轮次：那些轮的文字已经在 messages 里了，
        # 队列里残留的旧 text_delta 一律丢（见下面两级去重）。
        #
        # ⚠️⚠️ 这个集合**必须在回放阶段就填**。只填实时循环是不够的：
        #     `message_committed(turn=1, seq=3)` 出现在回放里时，下面
        #     实时循环里的 seq 去重会把它 `continue` 掉（seq <= last_sent），
        #     于是它永远走不到 `committed_turns.add(...)` 那一行。
        #     结果：Turn 1 的旧 text_delta 从队列里倒灌到 run_finished
        #     之前，客户端看到"已提交的答案后面又多出一截旧文字"。
        committed_turns: set[int] = set()
        for ev in await log.read_after(run_id, after):
            last_sent = max(last_sent, ev.seq)
            if ev.type == "message_committed":
                t = ev.data.get("turn")
                if isinstance(t, int):
                    committed_turns.add(t)
            yield ev

        # ---- ④ 查状态。必须在快照之前 ----
        #
        # ⚠️⚠️ 顺序**不能**反。原先是先采快照、后查状态，于是：
        #     Run 已经 failed / completed，buffer 里还留着最后一轮的
        #     半成品（这是另一个 bug 的结果，但本函数不能依赖它已被修好），
        #     `stream_snapshot` 就被发在 `run_finished` **之后** ——
        #     客户端收到终态后又收到一条"正在生成"，界面永远停在打字状态。
        #
        #     实测复现：['run_started', 'run_finished', 'stream_snapshot']
        status = await log.run_status(run_id)
        if status is None:
            # Run 不存在：明确收尾，不要静默关流。
            yield Event(
                type="run_finished",
                data={"reason": "run_not_found", "status": None},
                seq=last_sent,
                run_id=run_id,
            )
            return

        if status in TERMINAL_STATUSES:
            # 查库期间 Run 已经结束。**必须立刻返回** —— 进队列等会挂死。
            #
            # ============ 这里曾经有两条错误的论证，都记下来 ============
            #
            # 【错误论证 1 · 原版】
            #   「回放里若已含它，客户端会收到两条；若不含（after 已越过它），
            #     客户端本来就已看过。两种情况都不该再造一条。」
            #   漏了一个窗口：
            #       read_after()   ← 此刻 DB 里还没有 run_finished
            #       ＜Run 在这个间隙里结束＞
            #       run_status()   ← 查到 completed
            #       return         ← 流关闭，客户端没拿到终态
            #   `test_sse_streams_to_finish` 就这样以约 15% 概率偶发失败。
            #   这个窗口极窄，加任何 I/O 诊断都会把它挤过去 —— 我因此
            #   误判了两小时，以为是自己引入的回归。
            #
            # 【错误论证 2 · 我第一次修的时候】
            #   改成"查 DB 里 run_finished 的真实 seq，> after 就补一条
            #   合成的 run_finished"。方向对了，但**修法制造了更严重的洞**：
            #   它只补 `run_finished`，把同一个间隙里落库的
            #   `message_committed` / `attempt_recorded` **全部丢掉**，
            #   还伪造 `reason="already_terminal"` 覆盖掉真实原因。
            #   实测：客户端收到
            #     ['run_started', 'turn_started', 'run_finished(seq=4)']
            #   而 seq=3 的 `message_committed`（最终答案本体）**永久丢失**。
            #
            # 【正确做法 · 现在这版】
            #   状态与 run_finished 在同一个事务里落库（见 RunManager.finish），
            #   所以"status 是终态"意味着"库里已经有 run_finished 了"。
            #   既然如此，**不要合成任何东西** —— 直接按 `last_sent` 再查一次
            #   库，把间隙里落下的真实事件原样补吐出去：
            #     · after 已越过终态 → read_after 返回空列表 → 什么都不发
            #       （`test_after_beyond_end_yields_nothing` 守这个）
            #     · 间隙里有事件 → 全量吐出，含真实的 message_committed
            #       和真实的 reason
            #   零伪造、零丢失、零重复，且不需要 finished_seq 这个专用查询。
            for ev in await log.read_after(run_id, last_sent):
                yield ev
            return

        # ---- ④.5 补一帧半成品快照（刷新续播）----
        #
        # 走到这里 status 必定非终态，buffer 里的东西才真的是"正在生成的"。
        #
        # ⚠️⚠️ 采样点**必须在这里**，不能在调用方（api.py 的路由里）：
        #
        #   在路由里 `q = bus.subscribe()` 之后再 `await log.read_after()`
        #   是有 await 的。挂起期间到达的 text_delta 会**同时**进队列 q
        #   和 ActiveRunBuffer。路由先采一次 snapshot 发出去，再从 q
        #   消费——那些 delta 会被原样再吐一遍 → **叠字**。
        #
        #   放进生成器内部后，subscribe 与 snapshot 之间仍然有 await
        #   （read_after 要查库），所以光挪位置不够，必须靠
        #   `(turn, offset)` 坐标把重叠部分丢掉（见下面的两级去重）。
        #
        # ⚠️ `seq=0`：这是**瞬态**事件，不进 run_events 表，不能借
        #    `last_sent` 冒充持久事件的 seq —— 否则 to_sse() 会发一个
        #    重复的 `id:` 行，客户端拿它当断点重连会漏事件。
        snap = buffer.snapshot(run_id) if buffer is not None else None
        if snap is not None and snap["turn"] not in committed_turns:
            yield Event(
                type="stream_snapshot",
                data={
                    "turn": snap["turn"],
                    "text": snap["text"],
                    "offset": snap["offset"],
                    # ⚠️ 少这两个键 = 刷新时丢光推理内容（见 snapshot 的说明）
                    "reasoning": snap["reasoning"],
                    "reasoning_offset": snap["reasoning_offset"],
                },
                seq=0,
                run_id=run_id,
            )

        # 去重坐标：客户端已收到的"文档内位置"。
        #   · snap 存在 → (snap.turn, snap.offset)（正文）与
        #     (snap.turn, snap.reasoning_offset)（思考，**独立计数**）
        #   · snap 不存在（buffer 已清或没内容）→ 从 (0, 0) 起，
        #     此时任何 delta 都是新的
        cover_turn, cover_offset = (
            (snap["turn"], snap["offset"]) if snap is not None else (0, 0)
        )
        cover_reasoning_offset = (
            snap["reasoning_offset"] if snap is not None else 0
        )

        # ---- 5/6：消费实时 ----
        while True:
            try:
                ev = await asyncio.wait_for(q.get(), timeout=queue_timeout)
            except TimeoutError:
                yield _HEARTBEAT  # type: ignore[misc]
                continue

            # 「被踢了」：先明确告诉客户端发生了什么，再关流。
            #
            # yield 一条瞬态 notice 让客户端知道：不是 Run 结束了，
            # 是你太慢。客户端收到它（或收到任何**不含 run_finished** 的
            # EOF）都该带 `after=lastSeq` 重连。
            if _is_dropped(ev):
                yield Event(
                    type="notice",
                    data={
                        "reason": "slow_consumer_dropped",
                        "detail": "客户端消费过慢，服务端已丢弃该订阅；"
                        "请带 after=<最后收到的 seq> 重连。",
                    },
                    seq=0,
                    run_id=run_id,
                )
                return

            if _is_sentinel(ev):
                return

            # ---- 去重（两级）----
            #
            # 第一级：持久化事件的 seq。
            #   ⚠️ 原代码写的是 `if ev.seq and ev.seq <= last_sent` ——
            #   `text_delta` 走瞬态通道、**seq 恒为 0**，`ev.seq and` 一短路
            #   就永远进不来这个 if，于是瞬态事件从来没被去重过。
            #
            # 第二级：瞬态事件的 (turn, offset) 坐标。
            #   snapshot 发出后，客户端已经拿到 (snap.turn, offset) 之前的
            #   全部文字；队列里坐标 <= 它的 delta 必须丢弃，否则叠字。
            #
            #   还要处理**跨轮交界**：Turn 1 提交后 buffer 被 start_turn
            #   换成 Turn 2（或清空），此时 snap 可能为 None。队列里残留的
            #   Turn 1 旧 delta 不能因为"没有 snap"就被放行 ——
            #   那些文字已经在 messages 里了。所以额外记 committed_turns。
            if ev.seq:
                if ev.seq <= last_sent:
                    continue
                last_sent = ev.seq
            elif ev.type in ("text_delta", "reasoning_delta"):
                ev_turn = ev.data.get("turn")
                ev_off = ev.data.get("offset")
                if isinstance(ev_turn, int):
                    if ev_turn in committed_turns:
                        continue
                    # ⚠️ 正文与思考是**两套独立坐标**，必须各判各的：
                    #
                    #    `cover_offset` 来自 `stream_snapshot` 的正文
                    #    `offset`，`cover_reasoning_offset` 来自
                    #    `reasoning_offset`（后者是 `len(slot["reasoning"])`，
                    #    见 `ActiveRunBuffer.append_reasoning`）。
                    #    用一套坐标去比另一套，要么误删新片段、要么漏掉
                    #    重复片段 —— 两种都是"画面偶尔少字/叠字"，
                    #    不报错，也不影响最终答案，最难查。
                    #    两者都是**追加后的末尾位置**，所以判重方向同向：
                    #    delta 的末尾 <= 已覆盖位置 ⇒ 这段内容客户端已经有了。
                    cover = (
                        (cover_turn, cover_offset)
                        if ev.type == "text_delta"
                        else (cover_turn, cover_reasoning_offset)
                    )
                    if isinstance(ev_off, int) and (ev_turn, ev_off) <= cover:
                        continue

            # 记住哪些轮已经提交 —— 提交后那一轮的瞬态帧都该丢。
            if ev.type == "message_committed":
                t = ev.data.get("turn")
                if isinstance(t, int):
                    committed_turns.add(t)

            yield ev
            if ev.is_terminal:
                return
    finally:
        # ⚠️ 必须 finally 退订 —— 客户端断开（GeneratorExit）也要清干净，
        #    否则每个断开的连接都在 bus 里留一个死队列，长跑必泄漏。
        bus.unsubscribe(run_id, q)


# SSE 心跳帧：冒号开头的行是注释，浏览器会忽略。
#
# ⚠️⚠️ 它是一个**独立哨兵对象**，不是 `Event`。
#
# 原来写的是 `Event(type="text_delta", data={"__heartbeat__": True})` ——
# 复用业务类型，代价是三处：
#   ① `replay_then_live` 的去重逻辑必须先 `not is_heartbeat(ev)` 才敢
#      走 text_delta 分支，否则心跳会被当成文本增量参与坐标比较；
#   ② `test_event_type_coverage.py` 的 AST 扫描被迫加"模块级常量不算
#      生产者"的特判 —— 那个特判是给这个设计缺陷打的补丁；
#   ③ 类型上它在说谎：一条心跳不是 text_delta，消费方要多一步判别。
# 心跳没有 seq、没有 payload、不是业务事件，就不该借业务事件的壳。
_HEARTBEAT: Final[object] = object()


def is_heartbeat(ev: object) -> bool:
    """是不是心跳哨兵。传 Event 返回 False —— 心跳不是事件。"""
    return ev is _HEARTBEAT


# ============================================================
# ActiveRunBuffer —— 刷新续播的半成品快照
# ============================================================


class ActiveRunBuffer:
    """内存里维护"正在生成的这一轮"的半成品文本。

    ## 为什么要它

    不上 DB 的 token 流帧，用户刷新页面就看不到已经吐出来的字。
    这个类只维护**当前这一轮**的累积文本，run 结束就清。

    ## 它不该做的事

    - 不落库（那是它存在的意义）
    - 不在崩溃恢复时使用（进程死了它也没了 —— 而半轮本来就不该保留）
    """

    def __init__(self) -> None:
        self._buf: dict[str, dict[str, Any]] = {}

    def start_turn(self, run_id: str, turn: int) -> None:
        # ⚠️ offset 是**赋值**不是追加：新的一轮从 0 起算。
        #
        # `reasoning` 和 `reasoning_offset` 与正文**完全独立计数** ——
        # 思考过程不进对话历史、也不是回答的一部分，两者的坐标混用
        # 会让 (turn, offset) 去重逻辑错位。
        self._buf[run_id] = {
            "turn": turn,
            "text": "",
            "offset": 0,
            "reasoning": "",
            "reasoning_offset": 0,
        }

    def append(self, run_id: str, delta: str) -> int:
        """追加一段文本，返回这段文本结束后的字符偏移。

        ## offset 是什么、为什么要它

        它是**该 turn 内**的单调字符计数（`len(text)` 之后的值）。
        `text_delta` 和 `stream_snapshot` 都带它，于是"回放 + 订阅"
        的重叠部分有了可比对的坐标。

        ⚠️ 计数**只能在这里做一次**。绝不能让 `emit_transient` 自己
        再数一遍 —— 两处各自计数必然错位，而错位表现是"偶尔少几个字"，
        极难查。

        返回 -1 表示这一轮没有 start_turn（不该发生，防御性返回）。
        """
        slot = self._buf.get(run_id)
        if slot is None:
            return -1
        slot["text"] += delta
        slot["offset"] = len(slot["text"])
        return slot["offset"]

    def append_reasoning(self, run_id: str, delta: str) -> int:
        """追加一段思考文本，返回该 turn 内 reasoning 的字符偏移。

        ⚠️ 与 `append()` **分开计数**。理由见 `start_turn` 的注释。
        返回 -1 表示这一轮没有 `start_turn`（防御性）。
        """
        slot = self._buf.get(run_id)
        if slot is None:
            return -1
        slot["reasoning"] += delta
        slot["reasoning_offset"] = len(slot["reasoning"])
        return slot["reasoning_offset"]

    def snapshot(self, run_id: str) -> dict[str, Any] | None:
        """当前半成品。带 `offset` 让客户端知道"**到哪儿为止**已经收到了"。

        ## ⚠️ `reasoning` 也要带上（P1-7a）

        `append_reasoning` 一直在维护 `reasoning` / `reasoning_offset`，但
        这个函数以前**只看 `slot["text"]`**：`text` 还是空的时候返回 `None`，
        而且返回的字典里根本没有 reasoning 这两个键。

        后果是一个真实可见的洞：推理模型思考十几秒（这十几秒里 `text`
        仍然是空），用户在这期间刷新页面 —— 回放里没有半成品快照，
        实时流又要等下一个 delta，于是**已经想出来的推理内容整段消失**，
        界面从「正在思考」直接跳到正文。

        所以判据改成"`text` 或 `reasoning` 任一非空"，并且两个坐标一起带出去
        （reasoning 有自己的计数，不能和正文的 offset 混用）。
        """
        slot = self._buf.get(run_id)
        if slot is None:
            return None
        if not slot["text"] and not slot["reasoning"]:
            return None
        return {
            "turn": slot["turn"],
            "text": slot["text"],
            "offset": slot["offset"],
            "reasoning": slot["reasoning"],
            "reasoning_offset": slot["reasoning_offset"],
        }

    def clear(self, run_id: str) -> None:
        self._buf.pop(run_id, None)

    def __len__(self) -> int:
        return len(self._buf)
