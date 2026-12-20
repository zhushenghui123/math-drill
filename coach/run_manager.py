"""Run 生命周期管理：单活、取消、CAS 状态机。

# 这个模块守的三条不变量

## 一、同 session 同时最多一个活跃 Run

数据库用部分唯一索引兜底（见 models.py）。应用层这里再做一次**友好**
检查，是为了给出可读的 409 而不是一个裸露的 IntegrityError。
**两次检查不重复**：应用层给错误消息，数据库层保正确性。
如果应用层被绕过（并发、多进程），数据库仍然拦得住。

## 二、取消是协作式的，收尾不许被取消打断

Python 的 `task.cancel()` 有两个深坑：

1. `CancelledError` 是 `BaseException`，可能正好劈在
   `await db.commit()` 中间 → 事务半途失败 → `runs.status` 永远卡在
   `'running'`（幽灵行，且单活索引会一直挡着新 Run）。
2. `finally:` 里的 `await` 善后，在任务已被 cancel 之后**会再次
   立刻抛 CancelledError** → 善后被腰斩。

所以：**不 cancel 任务**。用 `CancelToken`（`asyncio.Event` 之上），
循环每个 await 点检查一次，收到信号后**沿着正常控制流**走到收尾：
丢弃未派发的 tool_calls → 写 attempt → CAS 更新状态 → 广播终态。

代价是"取消延迟到下一个检查点"。这是**换取正确性**的代价，不是缺陷。

## 三、状态更新必须是 CAS

`UPDATE runs SET status=? WHERE id=? AND status='running'`

没有 `AND status='running'` 时会发生：
    Run 自然完成（status='completed'）
    2ms 后用户的 cancel 请求到达
    → 把 completed 覆盖成 cancelled
    → "这次到底成功了没有"这个事实**永久丢失**

CAS 让晚到的取消变成一次无效更新（0 行受影响），而不是一次破坏。
"""

from __future__ import annotations

import asyncio

import contextlib
import json
import os

import structlog
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Final

from sqlalchemy import exists, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from coach.events import ActiveRunBuffer, Event, EventBus, EventLog
from coach.txn import write_txn
from coach.models import (
    ACTIVE_STATUSES,
    APPROVAL_OUTCOMES,
    TERMINAL_STATUSES,
    Approval,
    Attempt,
    Message,
    Run,
    Session,
    now_iso,
    new_id,
)


class RunConflictError(Exception):
    """同 session 已有活跃 Run。

    带 `active_run_id` —— 客户端靠它决定是"去看那一条"还是
    "先取消再发"。只给一句 "409" 的 API 会逼客户端去猜。
    """

    def __init__(self, active_run_id: str) -> None:
        self.active_run_id = active_run_id
        super().__init__(f"该会话已有活跃 Run：{active_run_id}")


class RunCapacityError(Exception):
    """装机总量到顶（ADR-068 舱壁）：全局并发的 Run 数或**单用户**并发的 Run 数超限。

    为什么要和 `RunConflictError` 分开：409 说的是"这个会话正忙，去看那一条"，
    429 说的是"整台机器/你自己这一摊已经满了，等一下再来"——客户端该做的事不同
    （跳转 vs 退避），所以状态码和异常都不能复用。
    """

    def __init__(self, message: str, *, scope: str) -> None:
        self.scope = scope          # "global" | "user"
        super().__init__(message)


class RunNotFoundError(Exception):
    pass


class SessionNotFoundError(Exception):
    pass


# ============================================================
# CancelToken
# ============================================================


class CancelToken:
    """协作式取消信号。

    ## 为什么不用 `asyncio.Task.cancel()`

    见模块文档的"二"。这里只补一点：`cancel()` 还有第三个问题 ——
    它**无法区分"用户取消"和"超时/进程退出"**。三者需要不同的收尾
    （用户取消要记 `finish_reason='user_cancelled'`，进程退出要记
    `interrupted`）。CancelToken 能带原因，`cancel()` 不能。
    """

    __slots__ = ("_event", "_reason")

    def __init__(self) -> None:
        self._event = asyncio.Event()
        self._reason: str = ""

    def cancel(self, reason: str = "user_cancelled") -> None:
        """只记第一次的原因 —— 后来的取消不该覆盖真实起因。"""
        if not self._event.is_set():
            self._reason = reason
        self._event.set()

    @property
    def cancelled(self) -> bool:
        return self._event.is_set()

    @property
    def reason(self) -> str:
        return self._reason or "user_cancelled"

    async def wait(self) -> None:
        await self._event.wait()

    async def sleep(self, seconds: float) -> bool:
        """可被打断的 sleep。返回 True 表示被取消。

        ⚠️ 这里必须用 `wait_for(...)` + 捕获 `TimeoutError`，
        而不是 `asyncio.sleep()` 然后 `if cancelled`。后者的取消延迟
        等于整个 sleep 时长。

        ⚠️⚠️ 不要在这里捕获 `CancelledError`。如果外层真的 cancel 了
        这个任务，`CancelledError` 必须往上传播 —— 吞掉它会让
        `asyncio` 认为任务正常结束，`Task.cancelled()` 变 False，
        关闭流程会挂住。
        """
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._event.wait(), timeout=seconds)
        return self.cancelled


# ============================================================
# RunManager
# ============================================================


@dataclass
class RunHandle:
    """一个活跃 Run 的进程内句柄。

    它**不是**数据库记录的镜像 —— 数据库是真相，这里只是
    "这个进程知道怎么停下来"的持有者。
    """

    run_id: str
    session_id: str
    token: CancelToken
    task: asyncio.Task[None] | None = None
    extra: dict[str, Any] = field(default_factory=dict)
    #: 这一轮是谁的（ADR-068 的单用户并发上限按它算）。默认 "owner" —— 所有
    #: 老调用方与老单测不传也对得上（单用户时代就只有 owner 一个人）。
    user_id: str = "owner"


# ============================================================
# 收敛原语：所有「把 Run 变终态」的路径都必须走这里
# ============================================================

# 终态 → 残留的待决审批应该被记成什么结局。
#
# 语义对齐 DSH 的 OUTCOMES：用户取消 / 服务中断 → `cancelled`；
# 系统自己失败（审计写不进去、上游炸了）→ `unavailable`。
# **两者都不是 `rejected`** —— 用户从没拒绝过任何东西，
# 记成 rejected 等于伪造一次人工决定。
_VOID_APPROVAL_OUTCOME: dict[str, str] = {
    "completed": "cancelled",
    "cancelled": "cancelled",
    "interrupted": "cancelled",
    "failed": "unavailable",
}


async def converge_run_in(
    session: AsyncSession,
    log: EventLog,
    run_id: str,
    status: str,
    reason: str,
) -> tuple[bool, int | None]:
    """在**调用方的事务里**把 Run 收敛到终态：CAS + 终态事件 + 作废残留审批。

    返回 `(changed, seq)`。`changed=False` 时 `seq is None`，且**什么都没写**
    （CAS 没抢到 —— 有人先收敛了，这不是错误）。

    ## 三件事必须同一个事务

    1. `runs.status` → 终态（CAS）
    2. `run_finished` 事件（seq 由 `log.next_seq_in` 分配）
    3. `approvals` 里 `outcome IS NULL` 的残留行 → 作废

    **为什么 1 和 2 不能分开**：第一版是先 commit 状态、再另起事务 append 事件。
    中间那个窗口里，重连的客户端查库看到终态，按协议立刻关流，于是
    `run_finished` 永远推不到它 —— 我的 API 测试就是这样红的
    （"after 已到底却还发了: [message_committed(seq=3), run_finished(seq=4)]"）。

    ## 为什么是模块级函数，不是 RunManager 的方法

    两个调用者：`RunManager.finish()`，和启动恢复 `recover_interrupted()`
    （`main.py`）。后者在 lifespan 里、手上只有 AppState，没有 RunManager
    实例。做成方法就得给 main.py 造一个假 manager，或者把这段逻辑抄第二遍 ——
    而"抄第二遍"正是本次重构要消灭的东西。

    ## 第 3 件事为什么必须在这里

    收尾路径有四条：`finish()`、`_safe_finish()`、关机③强制收敛、
    `recover_interrupted()`。**只要有一条漏掉清理**，就会留下
    `approvals.outcome IS NULL` 的孤儿行 —— 那一行的语义是
    "用户还在等一个永不会来的答复"。放在唯一的收敛原语里，四条路径自动都有；
    放在某一个调用点，另外三条各漏一次。
    """
    # ⚠️ CAS 的条件必须是「所有活跃态」，不能只写 "running"。
    #
    # 只写 "running" 时，一个挂起等审批的 Run（status='waiting_approval'）
    # 在用户点取消时会 CAS 失败、状态不变；而它仍被部分唯一索引算作"活跃"
    # ⇒ 会话被永久锁死：既不能取消，也不能新建。
    # 从 `ACTIVE_STATUSES` 取，与索引、崩溃恢复用**同一份**定义。
    result = await session.execute(
        update(Run)
        .where(Run.id == run_id, Run.status.in_(ACTIVE_STATUSES))
        .values(status=status, finished_at=now_iso(), finish_reason=reason)
    )
    changed = bool(result.rowcount)
    if not changed:
        return False, None

    seq = await log.next_seq_in(session, run_id)
    await log.append_in(
        session, run_id, "run_finished", {"status": status, "reason": reason}, seq=seq
    )

    # 作废残留的待决审批。用 `outcome IS NULL` 精确限定 ——
    # 已决的行一律不动（把 `allowed-once` 改写成 `cancelled` 就是篡改历史）。
    await session.execute(
        update(Approval)
        .where(Approval.run_id == run_id, Approval.outcome.is_(None))
        .values(
            outcome=_VOID_APPROVAL_OUTCOME.get(status, "cancelled"),
            resolved_at=now_iso(),
        )
    )
    return True, seq


async def converge_run_txn(
    maker: async_sessionmaker[AsyncSession],
    log: EventLog,
    run_id: str,
    status: str,
    reason: str,
    *,
    on_converged: Callable[[AsyncSession], Awaitable[None]] | None = None,
) -> tuple[bool, int | None]:
    """**自带 seq 撞车重试**的收敛入口：开事务 → `converge_run_in` → 提交。

    返回 `(changed, seq)`，语义与 `converge_run_in` 相同。

    ## 为什么必须有这一层（而不是让每个调用方自己开事务）

    它把"`BEGIN IMMEDIATE` 写事务 + 收敛原语 + 可选回调 + commit"收成一处，
    于是 `finish()`（唯一把 Run 变终态的路径）与 `recover_interrupted()`
    （启动恢复）用的**必然**是同一个事务边界。

    ## `on_converged` 为什么是回调，而不是让调用方再开一个事务

    `recover_interrupted` 要在**收敛的同一个事务里**写一条 `Attempt`。
    分开提交时，若 attempt 写失败，磁盘上就留下一句"这个 Run 被中断了"
    而没有任何原因 —— 前端上就是一条没有说明的断线。

    ## 这里**没有**重试循环了（它被 `BEGIN IMMEDIATE` 取代）

    原来有 3 轮 `IntegrityError` 重试，理由是"内存游标落后 → 算出重号"。
    游标已删（见 `events.py` 的 EventLog 文档），而写事务现在由
    `write_txn` 串行化 ⇒ 事务内 `MAX(seq)+1` 不可能被第二条写事务插队。
    撞 `uq_run_events_run_seq` 从"常态"变成了"有人没走 write_txn"，
    那时该炸出来，而不是悄悄重试三次。
    """
    async with write_txn(maker) as s:
        changed, seq = await converge_run_in(s, log, run_id, status, reason)
        if changed and on_converged is not None:
            await on_converged(s)
        await s.commit()
    return changed, seq


async def record_attempt_in(
    session: AsyncSession,
    run_id: str,
    session_id: str,
    *,
    turn: int,
    ok: bool | None,
    category: str,
    detail: str,
    interrupted: bool,
) -> dict[str, Any]:
    """在**调用方的事务里**写一条 attempt，返回 `AttemptOut` 形状的 dict。

    不提交。写完由调用方 commit。

    ## 为什么和 `converge_run_in` 一样做成模块级函数

    同一个理由：`recover_interrupted()`（`main.py`）要在**收敛 Run 的那个
    事务里**顺手写 attempt —— 「状态变 interrupted」和「为什么变成
    interrupted」分开提交，崩溃后就会看到"收敛了但没说原因"。
    而它在 lifespan 里，手上只有 `AppState`，没有 `RunManager` 实例。

    ## `after_message_seq` 必须在事务内算

    取**当前事务内**该会话的 `MAX(message.seq)`。调用方自己算会拿到
    「更晚」的值（中间可能已落了新消息），于是 attempt 被插到错误的
    历史位置 —— 而 `recover_interrupted` 恰恰是在别的写入之后跑的。
    """
    from sqlalchemy import func

    max_seq = (
        await session.execute(
            select(func.coalesce(func.max(Message.seq), 0)).where(
                Message.session_id == session_id
            )
        )
    ).scalar_one()
    att_id = new_id("att")
    created = now_iso()
    after = int(max_seq)
    session.add(
        Attempt(
            id=att_id,
            session_id=session_id,
            run_id=run_id,
            turn=turn,
            ok=ok,
            category=category,
            detail=detail[:4000],
            interrupted=interrupted,
            after_message_seq=after,
            created_at=created,
        )
    )
    # 返回**完整**的 AttemptOut 形状 —— 调用方直接拿去发事件，
    # 不要再自己拼一遍。字段手拼过两处，就一定会有一处漏字段。
    return {
        "id": att_id,
        "run_id": run_id,
        "turn": turn,
        "ok": ok,
        "category": category,
        "detail": detail[:4000],
        "interrupted": interrupted,
        "after_message_seq": after,
        "created_at": created,
    }


async def append_message_in(
    session: AsyncSession,
    *,
    session_id: str,
    payload: dict[str, Any],
    run_id: str | None = None,
    meta: dict[str, Any] | None = None,
) -> tuple[str, int]:
    """在**调用方的写事务里**追加一条消息，返回 `(id, seq)`。

    不提交。`Message.seq` 由**事务内**的 `MAX(seq)+1` 分配（SQLAlchemy 的
    autoflush 会先把待插行刷下去，所以同事务里连调也递增）。
    调用方负责 commit。

    ## 为什么抽出来（而不是每个调用点自己写一遍 SQL）

    `create_run` 要把「建 Run → 落 user 消息 → 回填 user_message_id →
    写 run_started」压成**一个**事务（P0-2：拆开时中途失败会留下
    `status='running'` 的幽灵行，把会话永久锁死）。它需要"消息写入"
    这一块能在别人的事务里执行 —— 而 `append_message_full` 自己开事务。

    两处各写一份 `Message(...)` 的构造，迟早会漂移（一处忘了
    `ensure_ascii=False`、一处忘了 meta_json），而那种漂移不会报错。
    """
    from sqlalchemy import func

    mx = (
        await session.execute(
            select(func.coalesce(func.max(Message.seq), 0)).where(
                Message.session_id == session_id
            )
        )
    ).scalar_one()
    seq = int(mx) + 1
    msg_id = new_id("msg")
    session.add(
        Message(
            id=msg_id,
            session_id=session_id,
            seq=seq,
            run_id=run_id,
            role=str(payload.get("role", "user")),
            payload_json=json.dumps(payload, ensure_ascii=False),
            meta_json=(json.dumps(meta, ensure_ascii=False) if meta is not None else None),
            created_at=now_iso(),
        )
    )
    # ⚠️ 推进会话的 `updated_at` —— 这是 `GET /api/sessions`
    # docstring 里承诺过的事："`updated_at` 在提交消息、改标题、
    # Run 收尾时都会推进"。
    #
    # 但实测只有 `patch_session`（改标题）在推进。于是侧栏按
    # `updated_at` 倒序排出来的是**最后改标题的时间**，不是
    # 最后说话的时间 —— 刚聊完的会话会沉在下面。
    # 契约写了不兑现，比不写更坏：前端会按它做假设。
    #
    # 必须与消息同事务 —— 否则会出现"消息已可见但侧栏排序没变"的窗口。
    await session.execute(
        update(Session).where(Session.id == session_id).values(updated_at=now_iso())
    )
    return msg_id, seq

# ============================================================
# 决断层的结果类型
# ============================================================


class ApprovalNotRequestableError(Exception):
    """Run 已不在 `running`，不能发起审批。

    ## 为什么必须抛，而不是返回 False

    fail-closed #1：`approval_requested` 落不了库（连同
    `runs→waiting_approval` 和 `INSERT approvals`），就意味着**没有人会
    来批准这次调用**。调用方拿到异常必须直接放弃 spawn，不许"反正走到
    这了就顺手跑一下"。返回一个可被忽略的布尔，等于把这个决定
    留给最没上下文的那一层。
    """

    def __init__(self, run_id: str, *, why: str = "Run 已不在 running") -> None:
        self.run_id = run_id
        self.why = why
        super().__init__(f"Run {run_id} 无法发起审批：{why}")


@dataclass(frozen=True, slots=True)
class Resolved:
    """这一次 CAS 真的赢得了这次决断。"""

    approval_id: str
    call_id: str
    outcome: str
    seq: int


@dataclass(frozen=True, slots=True)
class NotFound:
    """`aid` 不存在，或者不属于这个 `rid`。

    ⚠️ 两种情况**故意不区分**：区分了就成了"这个 aid 存在吗"的探测口。
    HTTP 层两者一律返回同一个 404、同一句正文。
    """

    approval_id: str


@dataclass(frozen=True, slots=True)
class AlreadyResolved:
    """已经决过了（用户双击、两个标签页、重放请求）。"""

    approval_id: str
    outcome: str


@dataclass(frozen=True, slots=True)
class RunNotWaiting:
    """审批行还**待决**（`outcome IS NULL`），但 Run 已经不在 `waiting_approval`。

    ## 典型来源：一处非法状态，而不是正常竞态

    正常竞态（`finish()` 先收敛）**不会**走到这里 —— `converge_run_in` 在同
    一个事务里就把残留审批作废成 `cancelled` 了，于是 CAS 先因
    `outcome IS NULL` 不成立而失败，分类结果是 `AlreadyResolved('cancelled')`。

    `RunNotWaiting` 只对应那个**本该不存在的组合**：
    `runs.status` 已经是终态、`approvals.outcome` 却还是 NULL。
    它意味着某条路径改了 Run 状态却没作废审批（运维手工 SQL、
    将来新增的收敛路径、检查点恢复漏了一步……）。

    所以我第一版写在这里的话（"`finish()` 先到 → 返回 RunNotWaiting"）
    是**错的**，而它错得很像对的：读起来完全符合直觉，只有把测试写出来、
    看它红一次才会发现 `converge_run_in` 已经顺手把审批关掉了。
    现在这个分支由 `test_exists_guard_rejects_settling_a_converged_run`
    用裸 SQL 构造非法状态来钉住 —— 那是它唯一真实的入口。
    """

    approval_id: str
    run_status: str | None


ApprovalResolveResult = Resolved | NotFound | AlreadyResolved | RunNotWaiting


@dataclass(frozen=True, slots=True)
class ApprovalRequest:
    """`request_approval` 的返回值：审批 id + **等待它的那个 Future**。

    为什么把 Future 一起交出去，而不是让调用方事后再查一次 —— 见
    `request_approval` 的 docstring：`_post_converge` 会摘掉
    `_approval_waiters[run_id]`，事后查可能拿到 `None`。
    """

    approval_id: str
    future: asyncio.Future[str]



# 这里曾经有 `_SEQ_COLLISION_RETRIES = 3`，四个"写事件"的入口各带一个
# 3 轮 `IntegrityError` 重试循环，理由是：`EventLog._cursor` 内存游标在
# commit 之后才推进，那个 await 窗口里另一个协程会算出重号。
#
# 2026-12 的 P0-3 把这整套删了 —— 不是"更好看"，而是根因消失了：
# 游标已删，写事务由 `txn.write_txn()` 的 `BEGIN IMMEDIATE` 串行化，
# 事务内 `SELECT MAX(seq)+1` 不可能被另一条写事务插队。留着重试循环
# 等于给一个不存在的失败模式写防御代码，而那种代码会掩盖真正的错误
# （比如有人绕开 write_txn 直接写 run_events）。


#: 全局同时活跃的 Run 上限（ADR-068 舱壁）。默认 12：超过这个数，瓶颈已经不是
#: SQLite/上游配额而是**这台 3.7G 的机器**（每个 Run 还挂着 SSE 连接与一个 httpx 客户端）。
DEFAULT_MAX_CONCURRENT_RUNS: Final = 12
#: 单用户同时活跃的 Run 上限。默认 2：一个人开三个标签页各问一题是很常见的手势，
#: 但一个人开十个就是刷 —— 刷出来的不是配额，是别人的 429。
DEFAULT_MAX_RUNS_PER_USER: Final = 2
#: 两个上限的取值天花板（env 只允许在 1..32 之间 —— 再高就等于没闸）。
MAX_RUN_LIMIT: Final = 32


def _env_limit(name: str, default: int) -> int:
    """读一个并行上限的 env。**非法值 fail-closed**（抛 `ValueError`，不静默回落默认）。

    静默回落的代价：把 `2` 打成 `12` 的那天没人发现，直到机器被 OOM Killer 打穿。
    """
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        n = int(raw)
    except ValueError:
        raise ValueError(f"{name} 必须是整数，收到 {raw!r}") from None
    if not 1 <= n <= MAX_RUN_LIMIT:
        raise ValueError(f"{name} 必须在 1..{MAX_RUN_LIMIT} 之间，收到 {n}")
    return n


class RunManager:
    """创建、取消、收尾 Run。

    ## 依赖注入而不是模块全局

    `maker` / `bus` / `log` / `buffer` 全部从构造器进来。
    v1 的 40 处 `loop.ask = fake` 就是没有 DI 的直接后果 ——
    测试只能靠 monkey-patch 全局，而这些 patch 在并发测试里互相污染。
    """

    def __init__(
        self,
        maker: async_sessionmaker[AsyncSession],
        bus: EventBus,
        log: EventLog,
        buffer: ActiveRunBuffer | None = None,
        max_concurrent_runs: int | None = None,
        max_runs_per_user: int | None = None,
    ) -> None:
        self._maker = maker
        self._bus = bus
        self._log = log
        # ⚠️⚠️ **不能写 `buffer or ActiveRunBuffer()`**。
        #
        # `ActiveRunBuffer` 定义了 `__len__`，于是**空实例是假值**。
        # 生产接线（api.py: build_state）传进来的那个 buffer 在还没写入
        # 任何文本时 `bool(buf) == False`，`or` 直接把调用方的实例丢掉，
        # 另起一个**新的空实例**。
        #
        # 后果不是"多一个对象"，而是**两个 buffer 各活各的**：
        #   · loop.py 拿 deps.buffer（= 调用方那个 A）写文本
        #   · RunManager.finish() 清 self._buffer（= 这个新造的 B）
        # 于是 finish() 里那句 `self._buffer.clear(run_id)` 从项目第一天
        # 起就是**空操作** —— 它清的是一个从来没人写过的对象。
        #
        # 实测：`buf is manager._buffer` → False。
        # 这个 bug 让我把"buffer 残留"误判成 loop 的退出路径问题，
        # 而真正该干的活（让 finish 的清理生效）一直是死的。
        self._buffer = buffer if buffer is not None else ActiveRunBuffer()
        # 并发闸（ADR-068）：构造时就定型（写错 env 在启动期炸，不在第一个用户到来时炸）
        self.max_concurrent_runs = (
            _env_limit("V2_MAX_CONCURRENT_RUNS", DEFAULT_MAX_CONCURRENT_RUNS)
            if max_concurrent_runs is None
            else max_concurrent_runs
        )
        self.max_runs_per_user = (
            _env_limit("V2_MAX_RUNS_PER_USER", DEFAULT_MAX_RUNS_PER_USER)
            if max_runs_per_user is None
            else max_runs_per_user
        )
        if self.max_concurrent_runs < self.max_runs_per_user:
            # 全局比单用户还小 ⇒ 单人就能占满 —— 那不是配置，那是自找 429
            raise ValueError("V2_MAX_CONCURRENT_RUNS 不能小于 V2_MAX_RUNS_PER_USER")
        self._active: dict[str, RunHandle] = {}  # run_id -> handle
        self._by_session: dict[str, str] = {}  # session_id -> run_id
        # 已过闸、但**还没 commit** 的名额（ADR-070 竞态修补）。
        #
        # 为什么必须有它：`_active[run_id]` 要等 `write_txn` commit 之后才写，而
        # 事务里第一个 `await` 之前所有同 tick 的请求都读到同一个 `active_count`
        # ⇒ 上限被击穿。预占在**没有 await 的同步段**里记账，"检查 + 占位"因此原子。
        self._pending_global: int = 0
        self._pending_by_user: dict[str, int] = {}
        # session_id → 正在创建中的 run_id（同 tick 的第二个请求要据此拿到 409，
        # 而不是被每用户上限拦成 429）
        self._pending_sessions: dict[str, str] = {}
        # run_id -> 等审批结果的 Future。
        #
        # 为什么由 manager 持有、而不是塞进 RunHandle.extra：
        # 兑现方（HTTP 端点 → resolve_approval）和等待方（loop）都必须
        # 摸到**同一个**对象。
        #
        # ## 我第一版给的理由是假的，这里改掉
        #
        # 原文写的是："放进 extra 意味着兑现方要能拿到 handle，而 handle 在
        # 多进程/重启后不存在 —— 那时'找不到 handle'会被误读成'没有人在等'"。
        # 这是**拿一个听起来很专业的分布式理由包装一个与它无关的选择**：
        # `_active`（存 handle）和这个字典都在同一个进程内存里、生命周期
        # 完全相同，重启后两个都是空的。真正让批准不丢的是 `resolve_approval`
        # 走 SQLite 持久化，跟 Future 放哪儿毫无关系。
        #
        # 真实理由只有一条，而且是顺序上的：`_post_converge` 会
        # `_active.pop(run_id)`。把 Future 挂在 handle 上，它就得在
        # "handle 被摘掉之前"被唤醒，于是清理顺序多出一条隐性约束、
        # 而且唤醒逻辑要依赖一个**正在被销毁**的对象。独立字典没有这个耦合：
        # 摘句柄和唤醒等待方互不影响，谁先谁后都对。
        self._approval_waiters: dict[str, asyncio.Future[str]] = {}

    # ---------- 查询 ----------

    def active_run_id(self, session_id: str) -> str | None:
        return self._by_session.get(session_id)

    def handle(self, run_id: str) -> RunHandle | None:
        return self._active.get(run_id)

    # ---------- 创建 ----------

    async def create_run(
        self, session_id: str, user_text: str, *, user_id: str = "owner"
    ) -> RunHandle:
        """建一个 Run 并落 user 消息。**整笔一个 `BEGIN IMMEDIATE` 事务。**

        ## 为什么必须是一个事务（这是被外审逐行查出来的真 BUG）

        第一版是四个独立事务：

            ① INSERT Run
            ② 改内存 _active / _by_session
            ③ INSERT user Message（含 Message.seq 分配）
            ④ UPDATE runs.user_message_id
            ⑤ log.append("run_started")

        而 `api.py` 里的 `run_in_background` 在第 ⑥ 步才启动。于是 ②~⑤
        任何一步抛异常，磁盘上就留下一条 `status='running'` 的**幽灵 Run**，
        内存字典里还留着句柄，而单活部分唯一索引据此把这个会话**永久锁死**
        （下一个 `create_run` 一律 409），直到进程重启。

        现在 ①③④⑤ 是同一个事务：要么全成，要么一条都不留。
        ② 被挪到 **commit 成功之后** —— 内存里只映已经提交的事实。

        ## 顺序：先抢唯一约束，再落消息

        反过来的话，被拒的请求已经往 `messages` 里塞了一条 user 消息，
        而那条消息永远不会有回答 —— 历史里出现一个悬空的提问。
        `flush()` 放在最前面就是为了让 `uq_runs_one_active_per_session`
        在写别的任何东西之前炸，然后翻成可读的 409。
        """
        # 应用层预检：给可读错误，不是给裸露的 IntegrityError
        if (existing := self._by_session.get(session_id)) is not None:
            raise RunConflictError(existing)
        # ⚠️ 同 tick 的第二个请求：`_by_session` 还没写上（要等 commit），但名额已经预占了
        # ⇒ 这里必须也认"正在创建中的那个 run_id"，否则同一个会话并发三发会先撞上
        # 每用户上限（429），把本该是 409「这个会话正忙，去看那一条」的语义盖掉。
        if (pending_id := self._pending_sessions.get(session_id)) is not None:
            raise RunConflictError(pending_id)

        # ---- 舱壁（ADR-068）：**在写库之前**判 ----
        # 顺序是刻意的：先说"这个会话正忙"（409，客户端该跳转去看那一条），
        # 再说"你自己/整机满了"（429，客户端该退避）。
        # 而且必须在 `write_txn` 之前 —— 那时还没有 Run 行，所以被拒的请求
        # **不会在库里留下一条 running 的幽灵**（单活索引会据此把这个会话锁死）。
        # ⚠️⚠️ **判定必须把"正在创建中"的那些也算上**（2026-12-20 片 23 修掉的竞态）。
        #
        # 只数 `_active` 是被独立复核逐行读出来的真 BUG：`_active[run_id]` 要等到
        # `write_txn` commit **之后**才写，而 `write_txn` 里第一件事就是 `await`。
        # 于是"同一个事件循环 tick 里的 N 个请求"全都在**第一个 await 之前**读到
        # 同一个 `mine = 0` ⇒ 全部过闸 ⇒ 一个脚本连发 6 个会话就能把
        # `max_runs_per_user=2` 击穿成 6 个并发 Run（实测复现，见
        # `tests/coach/test_capacity.py::test_same_tick_burst_cannot_pierce_the_per_user_cap`）。
        #
        # 修法：**同步预占**。判定之后立刻在同一个"没有 await"的同步段里把名额记进
        # `_pending_*`，用完（或失败/异常）再还回去。asyncio 是协作式单线程调度 ——
        # "检查 + 占位"中间没有一个 await，就**不可能**被别的协程插进来。
        run_id = new_id("run")      # 先有 id，预占才能把它挂到 `_pending_sessions` 上（409 要回它）

        mine = self.active_count_of(user_id) + self._pending_by_user.get(user_id, 0)
        if mine >= self.max_runs_per_user:
            raise RunCapacityError(
                f"你已有 {mine} 个对话在生成（上限 {self.max_runs_per_user}）"
                "—— 等其中一个跑完，或先取消它再来",
                scope="user",
            )
        total = self.active_count + self._pending_global
        if total >= self.max_concurrent_runs:
            raise RunCapacityError(
                f"当前正在生成的对话太多（{total}/{self.max_concurrent_runs}）"
                "—— 稍等几秒再试",
                scope="global",
            )
        self._reserve_slot(user_id, session_id, run_id)

        user_payload = {"role": "user", "content": user_text}

        try:
            try:
                async with write_txn(self._maker) as s:
                    sess = await s.get(Session, session_id)
                    if sess is None:
                        raise SessionNotFoundError(session_id)

                    s.add(
                        Run(
                            id=run_id,
                            session_id=session_id,
                            status="running",
                            created_at=now_iso(),
                        )
                    )
                    # 先把 Run 刷下去：单活部分唯一索引在这里判，而不是等到
                    # 写消息时由一个不相干的语句顺手炸出来。
                    await s.flush()

                    msg_id, msg_seq = await append_message_in(
                        s, session_id=session_id, payload=user_payload, run_id=run_id
                    )
                    # 回填 user_message_id（建 Run 行时还不知道消息 id）
                    await s.execute(
                        update(Run).where(Run.id == run_id).values(user_message_id=msg_id)
                    )

                    # `run_started` 也在这个事务里（以前是第 4 个独立事务）。
                    # seq 由写事务内的 MAX(seq)+1 分配 —— 对一个刚建的 Run
                    # 而言必然是 1，但仍然走分配器，不写死数字。
                    base = await self._log.next_seq_in(s, run_id)
                    await self._log.append_in(
                        s, run_id, "run_started", {"session_id": session_id}, seq=base
                    )
                    await s.commit()
            except IntegrityError as e:
                # 数据库层拦住了 —— 说明应用层预检被绕过了（并发 / 多进程）。
                # 查出是谁在占位，给同样的 409。
                active = await self._find_active(session_id)
                raise RunConflictError(active or "unknown") from e

            # ---- 以下只在 commit 成功之后执行：内存里只映已提交的事实 ----
            handle = RunHandle(
                run_id=run_id, session_id=session_id, token=CancelToken(), user_id=user_id
            )
            self._active[run_id] = handle
            self._by_session[session_id] = run_id
        except BaseException:
            # 任何异常离开（会话不存在 / IntegrityError / 取消）都要还名额 ——
            # 预占漏还一次，那个用户就"永久少一格"，只能重启进程才恢复。
            self._release_pending(user_id, session_id)
            raise
        # 成功路径：名额从"预占"交给"活跃"。
        # 这一行与上面 `self._active[...] = handle` 之间**没有 await** ⇒ 不存在
        # "两边都没算"的窗口（如果先减预占、过一拍再写 _active，就会漏出一格空窗）。
        self._release_pending(user_id, session_id)

        # ⚠️ 把刚落库的 user 消息挂到 handle 上。
        #
        # ## 为什么必须给前端
        #
        # `POST /api/sessions/{sid}/runs` 原来只回 `{run_id, session_id}`，
        # 前端拿不到这条提问的 `id` / `seq`。于是只能乐观插入一个假 seq，
        # 而紧接着如果这一轮失败，`attempt_recorded` 会带回
        # `after_message_seq=5` —— 前端根本不知道自己那条 user 消息
        # 就是 seq=5，痕迹会插错位置。
        handle.extra["user_message"] = {
            "id": msg_id,
            "seq": msg_seq,
            "role": "user",
            "run_id": run_id,
            "payload": user_payload,
            "meta": None,
        }

        # 事务外广播（提交之后才广播：订阅者不会收到一个还没落库的事件）。
        self._bus.publish(
            Event(
                type="run_started",
                data={"session_id": session_id},
                seq=base,
                run_id=run_id,
            )
        )
        return handle

    async def _find_active(self, session_id: str) -> str | None:
        async with self._maker() as s:
            return (
                await s.execute(
                    select(Run.id).where(
                        Run.session_id == session_id,
                        Run.status.in_(ACTIVE_STATUSES),
                    )
                )
            ).scalar_one_or_none()
        # 取出结果的第一行 第一列

    # ---------- 消息 ----------

    async def append_message(
        self, session_id: str, payload: dict[str, Any], *, run_id: str | None = None
    ) -> int:
        """追加一条**成功**消息，返回它的 seq。

        `seq` 由数据库分配（`MAX(seq)+1`），不用时间戳 —— 时间戳会撞，
        而消息顺序是语义。

        需要消息 id 时用 `append_message_full`（`create_run` 要回填
        `Run.user_message_id`）。保持这个签名是为了不动既有调用方。
        """
        msg_id, seq = await self.append_message_full(session_id, payload, run_id=run_id)
        return seq

    async def append_message_full(
        self,
        session_id: str,
        payload: dict[str, Any],
        *,
        run_id: str | None = None,
        meta: dict[str, Any] | None = None,
    ) -> tuple[str, int]:
        """追加一条消息，返回 `(id, seq)`。

        `meta` 是观测元数据，存进 `Message.meta_json`，**不发给上游**。
        与 `append_messages_atomic_full` 的 `metas` 参数同义 ——
        两条落库路径必须能表达同一件事，否则实时路径和批量路径
        会产出形状不同的消息。
        """
        async with write_txn(self._maker) as s:
            msg_id, seq = await append_message_in(
                s,
                session_id=session_id,
                payload=payload,
                run_id=run_id,
                meta=meta,
            )
            await s.commit()
        return msg_id, seq

    async def append_messages_atomic(
        self, session_id: str, payloads: list[dict[str, Any]], *, run_id: str | None = None
    ) -> list[int]:
        """**单事务**追加多条消息，返回它们的 seq 列表。

        ## 为什么这个方法是必需的（外审抓到的真缺口）

        第一版在 `loop.py` 里这样写：

            await manager.append_message(session_id, reply.to_message(), run_id=...)
            for tm in tool_msgs:
                await manager.append_message(session_id, tm, run_id=...)

        每次都独立提交。于是存在一个**持久化的非法中间态**：

            assistant(tool_calls: [c1, c2])   ← 已提交
            ＜进程在这里被 SIGKILL＞
            tool(c1) ...                       ← 永远不会有

        数据库里就永久留下一条悬空 `assistant(tool_calls)`。
        下一次该会话的任何请求都会撞上这个非法结构（协议要求
        tool_calls 后面必须有配对的 tool 消息），而且是**跨进程重启
        依然存在**的 —— 我在测试里辛苦证明的"零悬空 tool_call"
        只保证了内存里那一刻，没有保证数据库。

        正确做法：一轮 `assistant(tool_calls)` + 全部 `tool` 结果
        必须**同一个事务**提交。要么全都有，要么全都没有。
        """
        rows = await self.append_messages_atomic_full(
            session_id, payloads, run_id=run_id
        )
        return [seq for _, seq in rows]

    async def append_messages_atomic_full(
        self,
        session_id: str,
        payloads: list[dict[str, Any]],
        *,
        run_id: str | None = None,
        metas: list[dict[str, Any] | None] | None = None,
    ) -> list[tuple[str, int]]:
        """同 `append_messages_atomic`，但返回每个 `(id, seq)`。

        `metas` 与 `payloads` **等长且一一对应**，存进 `Message.meta_json`。
        它是观测元数据（目前只有 tool 的三态 `ok`），不发给上游。
        传 `None` 表示这一批都不要 meta。

        需要它的是 `message_committed` 事件 —— 见 loop.py 里那条注释：
        事件必须**带着已落库的消息本身**，客户端才能零往返地
        把 draft 转成 history。
        """
        if not payloads:
            return []
        rows: list[tuple[str, int]] = []
        async with write_txn(self._maker) as s:
            for i, payload in enumerate(payloads):
                meta = metas[i] if metas is not None else None
                rows.append(
                    await append_message_in(
                        s,
                        session_id=session_id,
                        payload=payload,
                        run_id=run_id,
                        meta=meta,
                    )
                )
            # 只有这一次 commit —— 要么全部可见，要么全不可见
            await s.commit()
        return rows

    # ---------- 取消 ----------

    async def cancel(self, run_id: str, reason: str = "user_cancelled") -> bool:
        """发取消信号。**不 cancel 任务**（见模块文档）。

        返回 True 表示信号已发出；False 表示这条 Run 已经不在活跃状态
        （可能刚好自然结束了）—— 那时**什么都不做**，尤其不要改状态。
        """
        handle = self._active.get(run_id)
        if handle is None:
            return False
        handle.token.cancel(reason)
        return True

    # ---------- 审批（决断层） ----------

    def approval_future(self, run_id: str) -> asyncio.Future[str] | None:
        """拿到本 run 当前的"等审批结果" Future。

        给 S2 的 loop 用：`asyncio.wait([fut, token.wait()])`。
        返回 `None` 表示此刻没有待决的审批 —— 调用方不该等。
        """
        return self._approval_waiters.get(run_id)

    def _approval_reset(self, run_id: str) -> asyncio.Future[str]:
        """换一个干净的 Future。一轮审批一个 —— 复用一个已完成的 Future
        会让第二次 `await` 立刻返回**上一次**的结局（静默错账）。"""
        fut: asyncio.Future[str] = asyncio.get_running_loop().create_future()
        self._approval_waiters[run_id] = fut
        return fut

    def _approval_wake(self, run_id: str, outcome: str) -> None:
        """唤醒等待方。**已经唤醒过的不重复唤醒**（第二次是噪音，不是错误）。"""
        fut = self._approval_waiters.get(run_id)
        if fut is not None and not fut.done():
            fut.set_result(outcome)

    async def request_approval(
        self,
        *,
        run_id: str,
        call_id: str,
        tool_name: str,
        args_json: str,
        reason: str,
        turn: int,
    ) -> ApprovalRequest:
        """挂起 Run 等人工审批，返回 `(approval_id, 等待用的 Future)`。

        ## 单事务写三件事

        1. `runs.status` → `waiting_approval`（CAS：只有 `running` 才行）
        2. `INSERT approvals`
        3. `approval_requested` 事件

        **顺序和"同一事务"都不是风格问题**：分开提交时，若
        `approvals` 落了库而事件写失败，前端就永远收不到那张待决卡片；
        反过来若事件落了库而行没落，用户点了批准会得到 404。
        两种分裂现场都无法自愈，只能靠人清库。

        ## `turn` 为什么是**必填**（我第一版给了默认值 0，被外审驳回了）

        事件 payload 的契约要求 `turn`，而 `Run` 与 `Approval` **两张表都没有
        turn 列** —— 它只能由 loop 从内存里传进来。给默认值等于允许 S2 的
        `loop.py` 忘了传而**静默**写出 `turn: 0`：不报错、不告警，只是 UI 上
        的步号永远是第一步。这类"默认值把漏传变成合法值"的坑，
        和把 `buffer or ActiveRunBuffer()` 写成假值兜底是同一个病。

        ## 为什么返回 Future，而不是只返回 aid

        只返回 aid 的话，调用方必须再调 `self.approval_future(run_id)` 去取 ——
        而 `_post_converge` 会把 `_approval_waiters[run_id]` 摘掉。若 Run 在
        `request_approval` 提交之后、调用方取 Future 之前收敛了，取到的是
        `None`，调用方要么崩要么得自己记得按 fail-closed 处理。
        把 Future 直接交出去，这个窗口**不存在**：即使 Run 已收敛，
        那个 Future 也已经被 `unavailable` 唤醒，`await` 立刻返回。
        """
        if not isinstance(args_json, str):
            raise TypeError(
                f"args_json 必须是上游给的原始字符串，收到 {type(args_json).__name__}"
            )

        aid = new_id("appr")
        # ⚠️⚠️ 换 Future 之前**必须**先确认槽里没有人正在等。
        #
        # 没有这道守卫时（实测复现）：第一条审批还待决，第二次
        # `request_approval` 一进来就把 `_approval_waiters[run_id]` 换成
        # 自己的 Future；随后它的事务失败（Run 已不在 running / 撞
        # 唯一约束都算），`except` 把槽位 pop 掉 —— **第一条那个 Future
        # 从此没有任何人持有引用了**。
        #
        # 后果不是"报错"，是**静默挂死**：之后 `resolve_approval` 兑现第一条
        # 时，`_approval_wake` 在字典里找不到它，于是数据库里 `allowed-once`
        # 落得干干净净，而等它的那个协程永远等下去（审批默认**无超时**）。
        # 也就是说：非法请求把一条合法请求推进了坑里。
        #
        # 实测输出（`/tmp` 文件库）：
        #     第二次抛: ApprovalNotRequestableError
        #     失败之后槽位: None ← 应该是 fut_a
        #     resolve(first) → Resolved
        #     fut_a **1 秒内没被唤醒**
        #
        # 守卫放在 `_approval_reset` **之前**，因为破坏就是在 reset 那一刻发生的。
        existing = self._approval_waiters.get(run_id)
        if existing is not None and not existing.done():
            raise ApprovalNotRequestableError(run_id, why="已经有一次审批在等结果")

        # ⚠️ 换 Future 必须在**事务之前**。
        #
        # 反过来（提交后再建）有一个真实窗口：HTTP 端点可能在
        # `commit` 与 `_approval_reset` 之间就把审批兑掉了 ——
        # `_approval_wake` 找不到 waiter，结果被丢掉；随后 loop 建一个
        # 新 Future 开始等，而"结果"已经在上一刻发生过了 ⇒ **永久挂死**。
        # 这个窗口只有微秒级，但它对应的是"点了批准什么也没发生"。
        fut = self._approval_reset(run_id)
        try:
            base = await self._request_approval_txn(
                aid=aid,
                run_id=run_id,
                call_id=call_id,
                tool_name=tool_name,
                args_json=args_json,
                reason=reason,
                turn=turn,
            )
        except BaseException:
            # 事务没成 ⇒ 这个 Future 永远不会有人来兑现。摘掉，
            # 免得下一次 request_approval 复用一个孤儿。
            if self._approval_waiters.get(run_id) is fut:
                self._approval_waiters.pop(run_id, None)
            raise

        # ⚠️ 广播用的是**线格式** `Event`，不是 `build_event()` 返回的
        # `RunEvent`（那是数据库行）。两者字段名不同，喂错会在
        # `EventBus.publish` 里 AttributeError —— 一键就炸，还好。
        self._bus.publish(
            Event(
                type="approval_requested",
                data={
                    "approval_id": aid,
                    "call_id": call_id,
                    "turn": turn,
                    "tool_name": tool_name,
                    # 上游给的**原始字符串**，与 `tool_started.arguments`
                    # 同名同形：持久化的 messages 里就是字符串，前端只需要
                    # 一处理解方式（见 loop.py 里那段理由）。
                    "arguments": args_json,
                    "reason": reason,
                },
                seq=base,
                run_id=run_id,
            )
        )
        return ApprovalRequest(approval_id=aid, future=fut)

    async def _request_approval_txn(
        self,
        *,
        aid: str,
        run_id: str,
        call_id: str,
        tool_name: str,
        args_json: str,
        reason: str,
        turn: int,
    ) -> int:
        """`request_approval` 的**一个事务**，返回分配到的 seq。

        写事务（`BEGIN IMMEDIATE`）：CAS 改状态 → 插审批行 → 写 `approval_requested`。

        ## 为什么 `flush()` 在 `next_seq_in` 之前

        这里有三条唯一约束：`uq_approvals_run_call`（一个 call 只能问一次）、
        `uq_approvals_one_pending_per_run`（一个 Run 最多一条待决）、
        `uq_run_events_run_seq`（seq 不重）。**前两条是业务约束，撞了就该
        原样抛给调用方**；把 `flush()` 放在分配 seq 之前，业务约束在这一步
        就炸出来（此时还没有任何事件写入），不会混进 seq 那条路里
        （SQLite 的报错文本里没有约束名，只有列名，字符串匹配太脆 ——
        靠"炸的位置"区分，不靠解析错误）。

        这不是防御性代码：以前 `try` 包住整个 `async with` 时，
        一次"重复挂审批"会被当成 seq 撞车重试三遍，白做两次还顺手清掉了
        一个完全正常的游标。现在没有重试循环了，但 flush 的位置仍然要在
        前面 —— 它决定了调用方拿到的是业务错误还是 `IntegrityError`。
        """
        async with write_txn(self._maker) as s:
            result = await s.execute(
                update(Run)
                .where(Run.id == run_id, Run.status == "running")
                .values(status="waiting_approval")
            )
            if not result.rowcount:
                # Run 已经不在 running（可能刚被取消/收尾）。
                # 抛出去 ⇒ 调用方绝不 spawn（fail-closed #1）。
                raise ApprovalNotRequestableError(run_id)

            s.add(
                Approval(
                    id=aid,
                    run_id=run_id,
                    call_id=call_id,
                    tool_name=tool_name,
                    args_json=args_json,
                    reason=reason,
                    created_at=now_iso(),
                )
            )
            # 业务唯一约束必须在分配 seq **之前**炸出来（见 docstring）。
            await s.flush()

            base = await self._log.next_seq_in(s, run_id)
            await self._log.append_in(
                s,
                run_id,
                "approval_requested",
                {
                    "approval_id": aid,
                    "call_id": call_id,
                    "turn": turn,
                    "tool_name": tool_name,
                    "arguments": args_json,
                    "reason": reason,
                },
                seq=base,
            )
            await s.commit()
        return base

    async def resolve_approval(
        self, *, run_id: str, approval_id: str, outcome: str
    ) -> ApprovalResolveResult:
        """结算一次审批。**本方法从不收敛 Run、从不写 `run_finished`。**

        ## 收敛所有权（这条写错就会双收敛）

        `finish()` 是唯一的 Run 收敛者。这里对 `cancelled` / `unavailable`
        也**不动** `runs.status`：

        · `cancel()` 只发 `token.cancel()`，真正的收尾在 loop 里
          `_finish_interrupted() → finish()`；
        · 若这里顺手收敛，`finish()` 会再 CAS 一次（返回 False，合法但
          不是设计意图），`_post_converge` 跑两遍；
        · 更糟的是**顺序**：这里写了 `run_finished`，loop 随后才写
          `Attempt` ⇒ 磁盘上"`run_finished` 之后还有 Attempt" ⇒
          SSE 早已按终态关流，那条 Attempt 只能等刷新才被看见。
          正确顺序是 `approval_resolved` → `Attempt` → `run_finished`。

        ## 返回值是四种结局，不是布尔

        `rowcount==0` 有三种完全不同的原因，前端要给出三种不同的提示
        （"不存在" / "已经决过了" / "这轮已经不在等审批了"）。压成一个
        False，HTTP 层就只能一律 409，用户看到"操作冲突"却不知道
        是不是自己手抖点了两下。
        """
        if outcome not in APPROVAL_OUTCOMES:
            raise ValueError(
                f"非法审批结局：{outcome!r}（闭合集：{', '.join(APPROVAL_OUTCOMES)}）"
            )

        last_exc: BaseException | None = None
        try:
            # ⚠️ try 的范围**只包住事务**，不包括事务外的副作用。
            #
            # 若把 publish / wake 也包进来，就会出现「已经提交了
            # allowed-once，然后在广播时抛了个异常 ⇒ 被当成事务失败
            # ⇒ 又以 unavailable 唤醒」：库里是 allowed-once、loop
            # 收到 unavailable —— **一次审批两个结局**。
            result = await self._resolve_approval_txn(
                run_id=run_id, approval_id=approval_id, outcome=outcome
            )
        except Exception as e:  # noqa: BLE001 — 事务失败 ⇒ 走下面那段"不可恢复"处理
            last_exc = e
        else:
            # ---- 事务已提交，以下在失败分支的保护范围之外 ----
            if isinstance(result, Resolved):
                self._bus.publish(
                    Event(
                        type="approval_resolved",
                        data={
                            "approval_id": result.approval_id,
                            "call_id": result.call_id,
                            "outcome": result.outcome,
                        },
                        seq=result.seq,
                        run_id=run_id,
                    )
                )
                self._approval_wake(run_id, result.outcome)
            return result

        # ⚠️⚠️ 走到这里 = 事务**不可恢复地失败**。必须做三件事，缺一件
        # 就会把会话锁死（规划 §5.5 的 BUG-2）：
        #
        #   ① 以 `unavailable` 唤醒 Future。loop 正挂在它上面，而审批
        #      默认**没有超时** —— 不唤醒就是永久挂死，且测试表现为
        #      **hang 而不是转红**（这正是它当年溜过去的原因）。
        #   ② best-effort 把审批行标成 `unavailable`，让"表里有一条永远
        #      待决的行"不至于残留。
        #   ③ 再把异常抛给 HTTP 层（5xx）。吞掉就没人知道审计写失败了。
        self._approval_wake(run_id, "unavailable")
        await self._mark_approval_unavailable_best_effort(
            run_id=run_id, approval_id=approval_id
        )
        assert last_exc is not None
        raise last_exc

    async def _resolve_approval_txn(
        self, *, run_id: str, approval_id: str, outcome: str
    ) -> ApprovalResolveResult:
        """`resolve_approval` 的**一个事务**：CAS + 分类 + 事件 + commit。

        只做事务内的事。事务外的广播与唤醒由调用方在 commit 之后做 ——
        这个分界线很重要，理由见 `resolve_approval` 里那段注释。

        写事务（`BEGIN IMMEDIATE`）：CAS 抢审批 → 分类/翻转状态 → 写
        `approval_resolved` → commit。抢不到时只读分类，不写任何东西。
        """
        async with write_txn(self._maker) as s:
            result = await s.execute(
                update(Approval)
                .where(
                    Approval.id == approval_id,
                    Approval.run_id == run_id,
                    Approval.outcome.is_(None),
                    # ⚠️⚠️ 这条 EXISTS 是**实测**换来的，不是推导。
                    #
                    # 只校验 `outcome IS NULL` 时，
                    # 「端点读状态 → 改 approvals」与 `finish('cancelled')`
                    # 并发会**双成**：`runs.status=cancelled` 且
                    # `approvals.outcome=allowed-once` —— 一次调用在 Run
                    # 死后拿到了执行许可。加上守卫后同一段代码的
                    # rowcount 变成 0。
                    #
                    # `BEGIN IMMEDIATE` 是备选方案，不用：EXISTS 是单语句、
                    # 不带额外连接状态、与既有 finish() 的 CAS 同一风格。
                    exists().where(Run.id == run_id, Run.status == "waiting_approval"),
                )
                .values(outcome=outcome, resolved_at=now_iso())
            )

            if not result.rowcount:
                # 没抢到。**只读分类**，不写任何东西、不广播、不唤醒。
                return await self._classify_unresolved(s, run_id, approval_id)

            call_id = (
                await s.execute(select(Approval.call_id).where(Approval.id == approval_id))
            ).scalar_one()

            if outcome in ("allowed-once", "rejected"):
                # 这两个是"用户回答了" ⇒ Run 继续本 step。
                # 仅当还在等审批时才翻回 running（CAS，不无条件覆盖）。
                await s.execute(
                    update(Run)
                    .where(Run.id == run_id, Run.status == "waiting_approval")
                    .values(status="running")
                )
            # `cancelled` / `unavailable`：**不动 runs.status**，见 resolve_approval。

            base = await self._log.next_seq_in(s, run_id)
            await self._log.append_in(
                s,
                run_id,
                "approval_resolved",
                {"approval_id": approval_id, "call_id": call_id, "outcome": outcome},
                seq=base,
            )
            await s.commit()

        return Resolved(
            approval_id=approval_id, call_id=call_id, outcome=outcome, seq=base
        )

    async def _classify_unresolved(
        self, session: AsyncSession, run_id: str, approval_id: str
    ) -> NotFound | AlreadyResolved | RunNotWaiting:
        """CAS 没抢到时，只读地判断"为什么没抢到"。

        ⚠️ 三次查询都在**同一个事务**里、且都不写东西 —— 分类结果只用于
        给人看的错误消息，不参与任何判定。真正的判定只有 CAS 的 rowcount。
        """
        row = (
            await session.execute(
                select(Approval.outcome).where(
                    Approval.id == approval_id, Approval.run_id == run_id
                )
            )
        ).first()
        if row is None:
            return NotFound(approval_id=approval_id)
        if row[0] is not None:
            return AlreadyResolved(approval_id=approval_id, outcome=row[0])
        run_status = (
            await session.execute(select(Run.status).where(Run.id == run_id))
        ).scalar_one_or_none()
        return RunNotWaiting(approval_id=approval_id, run_status=run_status)

    async def _mark_approval_unavailable_best_effort(
        self, *, run_id: str, approval_id: str
    ) -> None:
        """事务失败后，尽力把审批行标成 `unavailable`。

        ⚠️ 这里**吞掉自己的异常**：它是在处理另一个失败的路径上，
        再抛一次只会把真正的错误（审计写不进去）掩盖掉。
        这次标记失败也不致命 —— 后续 `finish()` 的孤儿清理会兜住它。
        """
        with contextlib.suppress(Exception):
            async with self._maker() as s:
                await s.execute(
                    update(Approval)
                    .where(
                        Approval.id == approval_id,
                        Approval.run_id == run_id,
                        Approval.outcome.is_(None),
                    )
                    .values(outcome="unavailable", resolved_at=now_iso())
                )
                await s.commit()

    # ---------- 收尾（CAS） ----------

    async def finish(self, run_id: str, status: str, reason: str) -> bool:
        """把 Run 收敛到终态。**CAS**：只在还活跃时才更新。

        返回 True 表示这次调用真的改变了状态；
        False 表示状态已被别人推进（自然完成 vs 晚到的取消）。

        ⚠️ 返回 False **不是错误**。这是竞态的正常结局，
        调用方不该重试、不该报错。

        真正落库的三件事在 `converge_run_in()`（模块级，与启动恢复共用）。
        这里只负责：开事务 → 提交 → 记账 → 清理内存与广播。
        """
        if status not in TERMINAL_STATUSES:
            # 用常量而不是再抄一遍字面量：这里原来手写了一份
            # ("completed", "cancelled", "failed", "interrupted")，与
            # models.TERMINAL_STATUSES 重复 —— 与单活索引硬编码同一个病。
            raise ValueError(f"非法终态：{status!r}")

        # ⚠️ 走 `converge_run_txn` 而不是自己开事务：那一层带
        # `BEGIN IMMEDIATE` 写事务与"可选同事务回调"，启动恢复也用同一个入口。
        # ⚠️ 也不要在外面再调任何"记账游标"的东西 —— 游标已删（events.py）。
        changed, seq = await converge_run_txn(
            self._maker, self._log, run_id, status, reason
        )

        self._post_converge(run_id, changed=changed, seq=seq, status=status, reason=reason)
        return changed

    def _post_converge(
        self,
        run_id: str,
        *,
        changed: bool,
        seq: int | None,
        status: str,
        reason: str,
    ) -> None:
        """事务提交**之后**的内存与广播清理。

        ## 顺序是有原因的，别重排

        1. 先摘句柄（`_active` / `_by_session`）与 buffer —— 提交已完成，
           此刻"这个会话空闲了"才是事实，新的 Run 立刻可以建。
        2. 再广播终态事件、清 seq 游标。
        3. 然后 `bus.close()`。
        4. **最后** `bus.forget()` —— 必须在 `close()` 之后：`close()` 要往
           订阅者队列投哨兵，而 `forget()` 会把 `_subs[run_id]` 整个删掉，
           先 forget 就没人收得到那条哨兵。

        `_by_session.pop` **不能无条件**：若本 run 结束后立刻有新 run 在
        同一 session 上创建，无条件 pop 会把新映射删掉，于是这个 session
        变成"看起来空闲"，单活约束在应用层失效（数据库层还拦得住，
        但用户会拿到一个裸露的 IntegrityError 而不是可读的 409）。

        ## 为什么这里要唤醒审批 Future

        Run 收敛了，就**再也不会有人来批准**那次调用了。若此刻有协程正挂在
        `approval_future` 上（默认**没有超时**），不唤醒就是永久挂死。
        以 `unavailable` 唤醒，loop 才能脱离等待并走
        `fail('approval_unavailable')` —— 它自己的 `finish()` 会因为 CAS
        返回 False 而无害地落空，这正是我们要的（收敛者已经收敛过了）。
        """
        # 先唤醒审批等待方，再摘句柄：即使下面哪一步抛了，也不会留下挂死的协程。
        self._approval_wake(run_id, "unavailable")
        self._approval_waiters.pop(run_id, None)

        handle = self._active.pop(run_id, None)
        session_id = handle.session_id if handle else None
        if session_id is not None and self._by_session.get(session_id) == run_id:
            self._by_session.pop(session_id, None)
        self._buffer.clear(run_id)

        if changed:
            assert seq is not None
            self._bus.publish(
                Event(
                    type="run_finished",
                    data={"status": status, "reason": reason},
                    seq=seq,
                    run_id=run_id,
                )
            )
        # 无论 changed 与否都要让订阅者知道不会再有事了，否则客户端会一直等。
        # 但只在**本进程**认为它刚活跃过时才发，避免与真正的收尾方重复。
        if changed:
            self._bus.close(run_id)
        # EventBus 有自己的记账（`_subs` / `_closed`），与 EventLog 那边无关。
        # 原来只清了 `_log`（当时是游标），于是每次 Run 结束都在
        # `EventBus._closed` 里永久留一个 run_id —— 长跑进程的稳定泄漏。
        self._bus.forget(run_id)

    async def record_attempt(
        self,
        run_id: str,
        session_id: str,
        *,
        turn: int,
        ok: bool | None,
        category: str,
        detail: str,
        interrupted: bool,
    ) -> dict[str, Any]:
        """写一条 attempt，返回**完整**的 `AttemptOut` 形状 dict。

        ## 为什么这个方法是唯一入口

        以前 `RunManager.fail()` 和 `loop._record_attempt()` 各写一份
        `Attempt(...)`，字段不一致（前者 turn 硬编码 0、没有 interrupted
        传递）。两处实现意味着两个未来 —— 改一处忘一处就是静默的字段缺失。

        ## `after_message_seq` 在这里算，不在调用方算

        取**当前事务内**该会话的 `MAX(message.seq)`。
        调用方自己算会拿到「更晚」的值（中间可能已落新消息），
        于是 attempt 被插到错误的历史位置。

        真正的写在模块级 `record_attempt_in()` —— `recover_interrupted`
        要在收敛事务里顺手写 attempt，而它手上没有本实例。
        """
        async with self._maker() as s:
            attempt = await record_attempt_in(
                s,
                run_id,
                session_id,
                turn=turn,
                ok=ok,
                category=category,
                detail=detail,
                interrupted=interrupted,
            )
            await s.commit()
        return attempt

    async def fail(self, run_id: str, category: str, detail: str) -> bool:
        """记一次失败尝试 + 收敛终态。

        注意顺序：**先写 attempt（可追溯），再改 Run 状态**。
        反过来会留下"Run 已失败但没有任何原因记录"的空洞。
        """

        handle = self._active.get(run_id)
        session_id = handle.session_id if handle else None
        if session_id is None:
            async with self._maker() as s:
                session_id = (
                    await s.execute(select(Run.session_id).where(Run.id == run_id))
                ).scalar_one_or_none()
        if session_id is None:
            return False

        attempt = await self.record_attempt(
            run_id,
            session_id,
            turn=0,
            ok=False,
            category=category,
            detail=detail,
            interrupted=False,
        )

        # ⚠️ 事件 payload **就是** AttemptOut（与 GET /attempts 完全同形）。
        #
        # 原来是手拼的一份子集：漏了 `run_id` 和 `created_at`，`turn` 还
        # 硬编码成 0。前端如果按实时事件渲染痕迹、按 HTTP 拉历史，
        # 两条路径拿到的字段集合不同 —— 一个能显示 run_id，另一个不能。
        await self._log.append(run_id, "attempt_recorded", attempt)
        return await self.finish(run_id, "failed", category)

    # ---------- 活跃集合 ----------

    @property
    def active_count(self) -> int:
        return len(self._active)

    def _reserve_slot(self, user_id: str, session_id: str, run_id: str) -> None:
        """占一个名额（**同步**，调用方紧挨着准入判定 —— 中间不许有 await）。"""
        self._pending_global += 1
        self._pending_by_user[user_id] = self._pending_by_user.get(user_id, 0) + 1
        self._pending_sessions[session_id] = run_id

    def _release_pending(self, user_id: str, session_id: str) -> None:
        """还一个名额。**防负**：宁可少算也不许变成 -1（那会永久放宽上限）。"""
        self._pending_global = max(0, self._pending_global - 1)
        left = self._pending_by_user.get(user_id, 0) - 1
        if left > 0:
            self._pending_by_user[user_id] = left
        else:
            self._pending_by_user.pop(user_id, None)
        self._pending_sessions.pop(session_id, None)

    def active_count_of(self, user_id: str) -> int:
        """这个用户当前有几个活跃 Run。

        ⚠️ **刻意从 `_active` 现算**，不另设一个"每用户计数器"：
        计数器要在 `_post_converge` / 崩溃 / 取消三条路径上各减一次，
        漏一条就是**永久吃掉的配额**（"这个人怎么突然开不了新一轮了"）。
        现算的话，句柄被摘掉的那一刻配额就还回去了 —— 没有第二处真值要对齐。
        """
        return sum(1 for h in self._active.values() if h.user_id == user_id)


# ============================================================
# 后台任务包装：保证"任务崩溃也收尾"
# ============================================================


async def run_in_background(
    manager: RunManager,
    handle: RunHandle,
    body: Callable[[], Awaitable[None]],
) -> None:
    """跑一个 Run 的主体，任何结局都收敛到终态。

    ## 为什么必须包这一层

    分两种情况：

    1. **正常结束**：`body` 自己调 `manager.finish(...)`。
       这里不再动状态（`finish` 的 CAS 会返回 False，无害）。

    2. **body 抛异常**：任务会带着异常结束。如果不在这里收尾，
       `runs.status` 永远停在 `running` —— 数据库里留下一条幽灵行，
       而单活索引会**永久**挡住该会话的新 Run。

       `CancelledError` 也要处理：虽然我们不用 `task.cancel()`，
       但进程关闭时 `asyncio.run()` / uvicorn 的 shutdown 会 cancel
       所有任务。那时必须把状态收敛成 `interrupted`，否则下次启动
       看到 `running` 会误以为它还在跑（崩溃恢复会兜，但少一次就行）。
    """
    # ⚠️ 整轮（含 body 里的 run_loop 与它外面这一层的收敛逻辑）都包在
    #    `run_id`/`session_id` 的上下文里：`run_loop` 自己也包了一层，但
    #    **这里这层是给它外面那半截用的** —— `_safe_finish` 之类的收敛日志
    #    发生在 body 之外，没有这一层就会丢掉 run_id。
    with structlog.contextvars.bound_contextvars(
        run_id=handle.run_id, session_id=handle.session_id
    ):
        return await _run_in_background_body(manager, handle, body)


async def _run_in_background_body(
    manager: RunManager,
    handle: RunHandle,
    body: Callable[[], Awaitable[None]],
) -> None:
    try:
        await body()
    except asyncio.CancelledError:
        # 进程正在关闭 / 任务被外部取消。收敛成 interrupted 再往上抛。
        await _safe_finish(manager, handle.run_id, "interrupted", "task_cancelled")
        raise
    except Exception as e:  # noqa: BLE001 — 兜底：任何异常都要收敛
        await _safe_finish(
            manager,
            handle.run_id,
            "failed",
            f"{type(e).__name__}: {str(e)[:200]}",
        )
        raise
    finally:
        # 正常情况下 body 已经 finish 过（CAS 返回 False），这里无害。
        await _safe_finish(manager, handle.run_id, "interrupted", "unfinished")


async def _safe_finish(manager: RunManager, run_id: str, status: str, reason: str) -> None:
    """收尾但绝不让收尾本身的异常把流程搞坏。

    ⚠️ `contextlib.suppress(Exception)` 而不是裸露的 try/finally：
    数据库在关闭时连不上是正常的，这时候抛出来只会掩盖真正的异常。
    """
    with contextlib.suppress(Exception):
        await manager.finish(run_id, status, reason)
