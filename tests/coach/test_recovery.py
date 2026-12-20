"""崩溃恢复测试。

## 这条测试要证明的是"崩溃之后会话还能用"

不是"recover 函数被调用了"。判据是：
**残留的活跃 Run 收敛之后，同一个会话能创建新 Run。**

因为幽灵行最致命的后果就在这里 —— 部分唯一索引会让那个会话
永久无法创建新 Run。一个崩溃能让会话瘫痪。

## 也要证明反向：已收尾的不被覆盖

无条件 UPDATE 会把 `completed` 改成 `interrupted`，
"这次到底成功了没有"永久丢失。
"""

from __future__ import annotations


import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from coach.api import AppState
from coach.events import ActiveRunBuffer, EventBus, EventLog
from coach.main import recover_interrupted
from coach.models import (
    install_pragmas,
    Approval,
    Attempt,
    Base,
    Message,
    Run,
    Session,
    new_id,
    now_iso,
)
from coach.run_manager import RunManager


@pytest.fixture
async def state(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'r.db'}")
    install_pragmas(engine)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    bus = EventBus()
    log = EventLog(maker, bus)
    buf = ActiveRunBuffer()
    mgr = RunManager(maker, bus, log, buf)
    try:
        yield AppState(maker, bus, log, buf, mgr)
    finally:
        await engine.dispose()


async def _mk_session(state: AppState) -> str:
    sid = new_id("sess")
    async with state.maker() as s:
        s.add(Session(id=sid, user_id="owner", title="t", created_at=now_iso(), updated_at=now_iso()))
        await s.commit()
    return sid


async def _status(state: AppState, rid: str) -> str:
    async with state.maker() as s:
        return (await s.execute(select(Run.status).where(Run.id == rid))).scalar_one()


async def test_recover_converges_running_to_interrupted(state):
    """残留的 running → interrupted，且带 finished_at 与 finish_reason。"""
    sid = await _mk_session(state)
    rid = new_id("run")
    async with state.maker() as s:
        s.add(Run(id=rid, session_id=sid, status="running", created_at=now_iso()))
        await s.commit()

    n = await recover_interrupted(state)
    assert n == 1
    assert await _status(state, rid) == "interrupted"

    async with state.maker() as s:
        r = await s.get(Run, rid)
        assert r.finished_at is not None, "终态必须有 finished_at（数据库 CHECK 也会拦）"
        assert r.finish_reason == "server_restart"


async def test_recover_converges_waiting_approval(state):
    """`waiting_approval` 也是活跃态 —— 一起收敛。

    漏掉它的后果：挂着等审批的 Run 在重启后永远等不到审批，
    而索引仍认为它活跃 → 该会话永久锁死。
    """
    sid = await _mk_session(state)
    rid = new_id("run")
    async with state.maker() as s:
        s.add(Run(id=rid, session_id=sid, status="waiting_approval", created_at=now_iso()))
        await s.commit()

    assert await recover_interrupted(state) == 1
    assert await _status(state, rid) == "interrupted"


async def test_recover_does_not_touch_terminal_runs(state):
    """**反向控制**：已终态的 Run 不许被改成 interrupted。

    无条件 UPDATE 会丢失"这次成功了没有"这个事实。
    """
    sid = await _mk_session(state)
    done = new_id("run")
    async with state.maker() as s:
        s.add(
            Run(
                id=done,
                session_id=sid,
                status="completed",
                created_at=now_iso(),
                finished_at=now_iso(),
                finish_reason="ok",
            )
        )
        await s.commit()

    assert await recover_interrupted(state) == 0
    assert await _status(state, done) == "completed"
    async with state.maker() as s:
        r = await s.get(Run, done)
        assert r.finish_reason == "ok", "终态的 finish_reason 被覆盖了"


async def test_recovered_session_can_create_new_run(state):
    """**核心判据**：恢复之后同一会话能开新 Run。

    这是崩溃恢复的全部目的。幽灵行最致命的后果就在这一条上。
    """
    sid = await _mk_session(state)
    stale = new_id("run")
    async with state.maker() as s:
        s.add(Run(id=stale, session_id=sid, status="running", created_at=now_iso()))
        await s.commit()

    # 恢复前：部分唯一索引会挡住新 Run

    # 用一个"假装还在跑"的 handle 是不行的（进程重启后内存是空的），
    # 所以直接看数据库层：新插一条活跃 Run 应该 IntegrityError。
    from sqlalchemy.exc import IntegrityError

    blocked = False
    async with state.maker() as s:
        s.add(Run(id=new_id("run"), session_id=sid, status="running", created_at=now_iso()))
        try:
            await s.commit()
        except IntegrityError:
            blocked = True
            await s.rollback()
    assert blocked, "幽灵行没有挡住新 Run —— 那这条测试的后续就没意义了"

    # 恢复后：必须能建
    await recover_interrupted(state)
    h = await state.manager.create_run(sid, "重启后再来一次")
    assert h.run_id


async def test_recover_emits_terminal_event(state):
    """恢复要补一条 run_finished 事件。

    没有它，重启后前端订阅那条 Run 会一直等（回放里没有终态事件、
    内存 bus 也不知道它结束了）。虽然 `run_status` 检查能兜住，
    但让客户端收到一条明确的终态更干净。
    """
    sid = await _mk_session(state)
    rid = new_id("run")
    async with state.maker() as s:
        s.add(Run(id=rid, session_id=sid, status="running", created_at=now_iso()))
        await s.commit()

    await recover_interrupted(state)
    events = await state.log.read_after(rid, 0)
    types = [e.type for e in events]
    assert types == ["run_finished"], types
    assert events[0].data["reason"] == "server_restart"


async def test_recover_idempotent(state):
    """恢复可以重复跑（启动两次）—— 第二次什么都不做。"""
    sid = await _mk_session(state)
    rid = new_id("run")
    async with state.maker() as s:
        s.add(Run(id=rid, session_id=sid, status="running", created_at=now_iso()))
        await s.commit()

    assert await recover_interrupted(state) == 1
    assert await recover_interrupted(state) == 0
    assert await _status(state, rid) == "interrupted"


async def test_recover_no_runs_is_noop(state):
    assert await recover_interrupted(state) == 0


# ============================================================
# 重启恢复的第二波：分流、Attempt、孤儿审批（S1-⑥）
# ============================================================


async def _attempts(state: AppState, rid: str) -> list[Attempt]:
    async with state.maker() as s:
        return list(
            (
                await s.execute(
                    select(Attempt).where(Attempt.run_id == rid).order_by(Attempt.created_at)
                )
            )
            .scalars()
            .all()
        )


def test_recovery_table_covers_every_active_status():
    """`_RECOVERY_ATTEMPT` 必须覆盖 `ACTIVE_STATUSES` 的每一格。

    漏一格不会报错 —— 会走 `.get()` 的兜底分支，于是新活跃态被
    统一写成"结果未确认"。那方向是安全的（不撒谎），但**是猜的**：
    下一个人加活跃态时，得有人明确决定它该怎么写。
    """
    from coach.main import _RECOVERY_ATTEMPT
    from coach.models import ACTIVE_STATUSES

    assert set(_RECOVERY_ATTEMPT) == set(ACTIVE_STATUSES)


async def test_recovery_branches_by_original_status(state):
    """**V14**：`waiting_approval` 与 `running` 必须写成**不同**的 Attempt。

    ## 为什么不能统一写 `ok=False`

    | 原状态 | 磁盘上有什么 | 能说死的话 |
    |---|---|---|
    | `waiting_approval` | 连 `approval_resolved` 都没有 | **确定未执行** |
    | `running` | 可能有 `tool_started` 没有 `tool_finished` | 只能说**结果未确认** |

    把 `running` 也写成"未执行"就是**静默撒谎** —— 它会诱导用户重跑一个
    可能已经改了半个文件、发了一次请求的操作。这是两种证据强度的差别，
    不是措辞偏好。
    """
    sid_a = await _mk_session(state)
    sid_b = await _mk_session(state)
    rid_wait = new_id("run")
    rid_run = new_id("run")
    async with state.maker() as s:
        s.add(
            Run(id=rid_wait, session_id=sid_a, status="waiting_approval", created_at=now_iso())
        )
        s.add(Run(id=rid_run, session_id=sid_b, status="running", created_at=now_iso()))
        await s.commit()

    assert await recover_interrupted(state) == 2

    a = (await _attempts(state, rid_wait))[0]
    assert a.ok is False, "审批没放行过 ⇒ 能说死未执行"
    assert a.category == "approval_voided_by_restart"
    assert a.interrupted is True
    assert a.turn == 0, "Run/approvals 都没有 turn 列，重启后只能写既有约定值"

    b = (await _attempts(state, rid_run))[0]
    assert b.ok is None, "可能已 spawn ⇒ 只能是未确认"
    assert b.category == "server_restart"
    assert b.interrupted is True
    assert b.turn == 0


async def test_recovery_voids_pending_approvals(state):
    """**V12 的恢复路径**：收敛 Run 时残留审批必须被关掉。

    留一行 `outcome IS NULL` 的语义是"用户还在等一个永不会来的答复"
    —— 前端重放时可能画出一张点下去必然 409 的僵尸卡片。
    """
    sid = await _mk_session(state)
    rid = new_id("run")
    aid = new_id("appr")
    # ⚠️ Run 与 Approval **必须分两个事务提交**。
    #
    # 同一个 flush 里 add 两行时，SQLAlchemy 的插入顺序**不保证**按 FK
    # 拓扑排（这里没有 relationship，只有裸 FK），实测会先插 approvals
    # 再插 runs ⇒ `FOREIGN KEY constraint failed`。
    # 生产路径天然没这个问题：`request_approval` 时 Run 早就提交过了。
    async with state.maker() as s:
        s.add(Run(id=rid, session_id=sid, status="waiting_approval", created_at=now_iso()))
        await s.commit()
    async with state.maker() as s:
        s.add(
            Approval(
                id=aid,
                run_id=rid,
                call_id="c1",
                tool_name="probe_write",
                args_json="{}",
                reason="r",
                created_at=now_iso(),
            )
        )
        await s.commit()

    await recover_interrupted(state)

    async with state.maker() as s:
        row = (await s.execute(select(Approval).where(Approval.id == aid))).scalar_one()
    assert row.outcome == "cancelled", "审批没被作废，留下一张僵尸卡片"
    assert row.resolved_at is not None


async def test_recovery_attempt_anchors_at_current_message_seq(state):
    """`after_message_seq` 要落在**恢复当时**的历史末尾。

    它是前端把痕迹插进消息流的锚点。算错会让"服务重启"这条说明
    出现在一段它并不属于的对话后面。
    """
    sid = await _mk_session(state)
    rid = new_id("run")
    async with state.maker() as s:
        for i, role in enumerate(["user", "assistant"], start=1):
            s.add(
                Message(
                    id=new_id("msg"),
                    session_id=sid,
                    seq=i,
                    run_id=rid,
                    role=role,
                    payload_json='{"role": "%s", "content": "x"}' % role,
                    created_at=now_iso(),
                )
            )
        s.add(Run(id=rid, session_id=sid, status="running", created_at=now_iso()))
        await s.commit()

    await recover_interrupted(state)
    b = (await _attempts(state, rid))[0]
    assert b.after_message_seq == 2


async def test_recovery_writes_exactly_one_attempt_across_restarts(state):
    """启动两次也只留**一条** Attempt。

    恢复不是幂等的部分必须幂等：第二次跑时那些行已经是终态了，
    不该被选中。若有人在收敛处漏了 CAS（改成无条件 UPDATE），
    第二次就会再写一条 —— 于是同一件事在历史里出现两次，
    而两次的 `ok` 可能不同（一次 False 一次 None）。
    """
    sid = await _mk_session(state)
    rid = new_id("run")
    async with state.maker() as s:
        s.add(Run(id=rid, session_id=sid, status="waiting_approval", created_at=now_iso()))
        await s.commit()

    assert await recover_interrupted(state) == 1
    assert await recover_interrupted(state) == 0
    assert len(await _attempts(state, rid)) == 1
