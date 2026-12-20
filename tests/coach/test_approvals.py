"""决断层测试：`request_approval` / `resolve_approval`。

## 这个文件守的是什么

不是"方法被调用了"，而是四条**可判定**的结论：

1. **单事务**：审批行、Run 状态、`approval_*` 事件要么都在，要么都不在。
   分裂现场（表里有 `allowed-once` 但事件流里没有）无法自愈，只能人工清库。
2. **CAS + EXISTS 守卫**：Run 已经不在 `waiting_approval` 时，
   一次晚到的"批准"**不能**把审批点成 `allowed-once`。
3. **收敛所有权**：`resolve_approval` 从不收敛 Run。`cancelled` /
   `unavailable` 也**不动** `runs.status` —— 收尾永远由 `finish()` 做。
4. **不挂死**：事务不可恢复地失败时，必须唤醒等待方。
   漏了这条，loop 会永久挂在 `approval_future` 上，而审批默认没有超时
   ⇒ **测试表现为 hang 而不是转红**，这正是它当年溜过去的原因。

## 全部跑在 `tmp_path` 文件库上

不能用 `:memory:` —— 内存库的连接语义与池行为都不同，WAL 与并发不成立。
"""

from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from coach.events import ActiveRunBuffer, EventBus, EventLog, build_event
from coach.models import (
    APPROVAL_OUTCOMES,
    Approval,
    Base,
    Run,
    RunEvent,
    Session,
    install_pragmas,
    new_id,
    now_iso,
)
from coach.run_manager import (
    AlreadyResolved,
    ApprovalNotRequestableError,
    NotFound,
    Resolved,
    RunManager,
    RunNotWaiting,
)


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
    sid = new_id("sess")
    async with maker() as s:
        s.add(
            Session(
                id=sid, user_id="owner", title="t", created_at=now_iso(), updated_at=now_iso()
            )
        )
        await s.commit()
    try:
        yield {"maker": maker, "bus": bus, "log": log, "mgr": mgr, "sid": sid}
    finally:
        await engine.dispose()


# ---------------------------------------------------------------- helpers


async def _status(env, run_id: str) -> str | None:
    async with env["maker"]() as s:
        return (await s.execute(select(Run.status).where(Run.id == run_id))).scalar_one_or_none()


async def _approval(env, aid: str) -> Approval | None:
    async with env["maker"]() as s:
        return (
            await s.execute(select(Approval).where(Approval.id == aid))
        ).scalar_one_or_none()


async def _event_types(env, rid: str) -> list[str]:
    async with env["maker"]() as s:
        rows = (
            await s.execute(
                select(RunEvent.type).where(RunEvent.run_id == rid).order_by(RunEvent.seq)
            )
        ).scalars().all()
    return list(rows)


async def _mk_pending(env, call_id: str = "call_1", *, reason: str = "写文件") -> tuple[str, str]:
    """建一个 Run 并挂起一条审批，返回 `(run_id, approval_id)`。"""
    h = await env["mgr"].create_run(env["sid"], "干点危险的事")
    req = await env["mgr"].request_approval(
        run_id=h.run_id,
        call_id=call_id,
        tool_name="probe_write",
        args_json='{"path": "out.txt"}',
        reason=reason,
        turn=1,
    )
    return h.run_id, req.approval_id


# ============================================================
# 1. request_approval
# ============================================================


async def test_request_approval_moves_run_to_waiting_approval(env):
    """挂起 = 三件事同时成立：Run 状态、审批行、事件。"""
    rid, aid = await _mk_pending(env)

    assert await _status(env, rid) == "waiting_approval"

    row = await _approval(env, aid)
    assert row is not None
    assert row.run_id == rid
    assert row.call_id == "call_1"
    assert row.tool_name == "probe_write"
    assert row.args_json == '{"path": "out.txt"}'
    assert row.reason == "写文件"
    # NULL / NULL = 待决。成对性由 CheckConstraint 兜底。
    assert row.outcome is None
    assert row.resolved_at is None

    assert await _event_types(env, rid) == ["run_started", "approval_requested"]


async def test_request_approval_event_payload_is_the_card_contract(env):
    """`approval_requested` 的 payload 是待决卡片的**唯一**数据源。

    没有 `GET /api/runs/{rid}`（规划 §1.2 判为 YAGNI），刷新页面时前端
    只能重放事件重建那张卡片 —— 少一个字段，卡片上就少一行。
    """
    rid, aid = await _mk_pending(env, reason="覆盖配置文件")
    async with env["maker"]() as s:
        ev = (
            await s.execute(
                select(RunEvent).where(
                    RunEvent.run_id == rid, RunEvent.type == "approval_requested"
                )
            )
        ).scalar_one()
    import json

    data = json.loads(ev.data_json)
    assert set(data) == {
        "approval_id",
        "call_id",
        "turn",
        "tool_name",
        "arguments",
        "reason",
    }, data
    assert data["approval_id"] == aid
    assert data["tool_name"] == "probe_write"
    # `arguments` 是**原始字符串**，与 tool_started 同名同形
    assert isinstance(data["arguments"], str)
    assert data["reason"] == "覆盖配置文件"


async def test_request_approval_refuses_when_run_not_running(env):
    """Run 已取消 ⇒ 抛异常，且**什么都不留下**。

    fail-closed #1：拿不到 `approval_requested` 落库就没人在等你批准，
    调用方必须放弃 spawn。返回一个可被忽略的布尔，等于把这个决定
    交给最没上下文的那一层。
    """
    h = await env["mgr"].create_run(env["sid"], "先取消掉")
    await env["mgr"].finish(h.run_id, "cancelled", "user_cancelled")

    with pytest.raises(ApprovalNotRequestableError):
        await env["mgr"].request_approval(
            run_id=h.run_id,
            call_id="c1",
            tool_name="probe_write",
            args_json="{}",
            reason="r",
            turn=1,
        )

    async with env["maker"]() as s:
        assert (await s.execute(select(Approval))).scalars().all() == []
    # 没落库就不许有事件
    assert "approval_requested" not in await _event_types(env, h.run_id)
    # 失败分支必须把刚建的 Future 摘掉，否则下一次请求会复用一个孤儿
    assert env["mgr"].approval_future(h.run_id) is None


async def test_request_approval_rolls_back_when_event_write_fails(env):
    """事件写失败 ⇒ Run 状态与审批行一起回滚（fail-closed #1 的另一半）。

    若分成两个事务，「审批行已落库、事件没落库」会留下一个**没人看得见**
    的待决审批：用户界面上什么都没有，而 `approvals` 里躺着一行
    `outcome IS NULL`，收敛时会被记成"用户取消了"，凭空伪造一次用户动作。
    """
    h = await env["mgr"].create_run(env["sid"], "x")
    real = env["log"].append_in

    async def boom(*a, **kw):
        raise RuntimeError("模拟审计写失败")

    env["log"].append_in = boom  # type: ignore[method-assign]
    try:
        with pytest.raises(RuntimeError):
            await env["mgr"].request_approval(
                run_id=h.run_id,
                call_id="c1",
                tool_name="probe_write",
                args_json="{}",
                reason="r",
                turn=1,
            )
    finally:
        env["log"].append_in = real  # type: ignore[method-assign]

    assert await _status(env, h.run_id) == "running", "Run 状态必须回滚"
    async with env["maker"]() as s:
        assert (await s.execute(select(Approval))).scalars().all() == [], "审批行必须回滚"


# ============================================================
# 2. resolve_approval：四结局三条路由
# ============================================================


async def test_allow_returns_run_to_running_and_wakes_waiter(env):
    rid, aid = await _mk_pending(env)
    fut = env["mgr"].approval_future(rid)
    assert fut is not None

    res = await env["mgr"].resolve_approval(
        run_id=rid, approval_id=aid, outcome="allowed-once"
    )
    assert isinstance(res, Resolved)
    assert res.outcome == "allowed-once"
    assert res.call_id == "call_1"

    # 用户回答了 ⇒ Run 继续本 step
    assert await _status(env, rid) == "running"
    row = await _approval(env, aid)
    assert row.outcome == "allowed-once"
    assert row.resolved_at is not None
    assert await _event_types(env, rid) == [
        "run_started",
        "approval_requested",
        "approval_resolved",
    ]
    # 等待方必须被唤醒，而且**必须是这一个结果**
    assert await asyncio.wait_for(fut, 2) == "allowed-once"


async def test_reject_also_returns_run_to_running(env):
    """拒绝是**用户的回答**，不是用户的取消 —— Run 该继续走。

    与 `cancelled` 的区别就在这里。压成一条"不放行，Run 结束"会让
    "我不同意这个文件操作，换个目录再试"变成"整轮作废"。
    """
    rid, aid = await _mk_pending(env)
    res = await env["mgr"].resolve_approval(
        run_id=rid, approval_id=aid, outcome="rejected"
    )
    assert isinstance(res, Resolved)
    assert await _status(env, rid) == "running"
    assert (await _approval(env, aid)).outcome == "rejected"


async def test_cancelled_outcome_does_not_touch_run_status(env):
    """`cancelled` **不动** `runs.status` —— 收敛所有权在 `finish()`。

    若这里顺手收敛，`finish()` 会再 CAS 一次（双收敛），`_post_converge`
    跑两遍；更糟的是顺序：这里写了 `run_finished`，loop 随后才写
    `Attempt`，磁盘上就出现"终态之后还有 Attempt"，而 SSE 早已关流。
    """
    rid, aid = await _mk_pending(env)
    await env["mgr"].resolve_approval(
        run_id=rid, approval_id=aid, outcome="cancelled"
    )
    assert await _status(env, rid) == "waiting_approval", "resolve 不许碰 Run 终态"
    assert (await _approval(env, aid)).outcome == "cancelled"
    # 而且不许写 run_finished
    assert "run_finished" not in await _event_types(env, rid)


async def test_unavailable_outcome_also_does_not_touch_run_status(env):
    rid, aid = await _mk_pending(env)
    await env["mgr"].resolve_approval(
        run_id=rid, approval_id=aid, outcome="unavailable"
    )
    assert await _status(env, rid) == "waiting_approval"
    assert "run_finished" not in await _event_types(env, rid)


async def test_second_settle_is_already_resolved_and_writes_no_event(env):
    """双击：第二次必须是 `AlreadyResolved`，且**不再写一条事件**。

    重复写 `approval_resolved` 会让回放时看到两次决断，
    前端按"最后一次"渲染 —— 而最后一次可能与被执行的第一次不同。
    """
    rid, aid = await _mk_pending(env)
    first = await env["mgr"].resolve_approval(
        run_id=rid, approval_id=aid, outcome="allowed-once"
    )
    assert isinstance(first, Resolved)

    second = await env["mgr"].resolve_approval(
        run_id=rid, approval_id=aid, outcome="rejected"
    )
    assert isinstance(second, AlreadyResolved)
    assert second.outcome == "allowed-once", "必须报真实结局，不是这次想要的结局"

    # 表没被改写，事件只有一条
    assert (await _approval(env, aid)).outcome == "allowed-once"
    resolved_events = [
        t for t in await _event_types(env, rid) if t == "approval_resolved"
    ]
    assert len(resolved_events) == 1


async def test_unknown_approval_id_is_not_found(env):
    rid, _ = await _mk_pending(env)
    res = await env["mgr"].resolve_approval(
        run_id=rid, approval_id="appr_does_not_exist", outcome="allowed-once"
    )
    assert isinstance(res, NotFound)


async def test_approval_of_another_run_is_not_found(env):
    """`aid` 存在但不属于这个 `rid` ⇒ NotFound，与"不存在"**同一个返回值**。

    区分了就成了"某个 aid 存在吗"的探测口，而这张表里全是
    "谁要执行什么命令"。
    """
    rid1, aid1 = await _mk_pending(env)
    # 第二个会话里的 Run，拿来当"别人的 rid"
    sid2 = new_id("sess")
    async with env["maker"]() as s:
        s.add(
            Session(
                id=sid2, user_id="owner", title="t2", created_at=now_iso(), updated_at=now_iso()
            )
        )
        await s.commit()
    h2 = await env["mgr"].create_run(sid2, "另一个会话")

    res = await env["mgr"].resolve_approval(
        run_id=h2.run_id, approval_id=aid1, outcome="allowed-once"
    )
    assert isinstance(res, NotFound)
    # 而且原审批没被动
    assert (await _approval(env, aid1)).outcome is None
    assert await _status(env, rid1) == "waiting_approval"


async def test_resolve_after_finish_is_already_resolved(env):
    """`finish()` 先到 ⇒ 晚到的批准拿到 `AlreadyResolved(outcome='cancelled')`。

    ## 这里我原本写错了断言，而错的那版"看起来更对"

    我第一版断言的是 `RunNotWaiting` —— 因为在脑子里 `finish()` 只改
    `runs.status`。实际不是：`converge_run_in` 在**同一个事务**里就把残留
    审批作废成 `cancelled` 了（S1-④ 的 `VOID_PENDING_APPROVALS_SQL`）。

    于是 CAS 失败的真实原因是 `outcome IS NULL` 不成立，而不是
    `EXISTS(waiting_approval)` 不成立 —— 分类结果当然是
    `AlreadyResolved`。这比 `RunNotWaiting` **信息量更大**：
    它告诉用户"这次审批已经被结掉了（作废），不是被你自己点的"。

    `RunNotWaiting` 只留给那个**非法组合**：Run 已终态而行仍 NULL。
    见 `test_exists_guard_rejects_settling_a_converged_run`。
    """
    rid, aid = await _mk_pending(env)
    assert await env["mgr"].finish(rid, "cancelled", "user_cancelled")

    res = await env["mgr"].resolve_approval(
        run_id=rid, approval_id=aid, outcome="allowed-once"
    )
    assert isinstance(res, AlreadyResolved), res
    assert res.outcome == "cancelled", "作废的结局必须如实回报"
    # 收敛时已经把它作废成 cancelled，绝不许再变成 allowed-once
    assert (await _approval(env, aid)).outcome == "cancelled"


async def test_exists_guard_rejects_settling_a_converged_run(env):
    """**EXISTS 守卫自己的语义**：Run 已终态而审批仍待决 ⇒ 拒绝兑现。

    ## 为什么要手工构造这个状态

    在本项目当前代码里，`converge_run_in` 会在**同一个事务**里把残留审批
    作废，所以"Run 已终态 + 审批 NULL"是构造不出来的 —— 那么
    `EXISTS` 守卫就是一层**防御性**保险，普通路径测不到它，删掉它
    也不会让别的测试转红。（这条我实测过，见送审提示词里的变异记录。）

    但保险本身必须能证明是有效的，否则它只是一句注释。所以这里用
    **裸 SQL 绕过收敛原语**，直接造出那个状态（模拟"将来某条新路径
    忘了作废审批"），再要求守卫拦住它。删掉 `EXISTS` 这一条会立刻红。
    """
    rid, aid = await _mk_pending(env)
    async with env["maker"]() as s:
        await s.execute(
            update(Run)
            .where(Run.id == rid)
            .values(status="cancelled", finished_at=now_iso(), finish_reason="manual")
        )
        await s.commit()
    # 此时 approvals.outcome 仍是 NULL —— 正是守卫要处理的非法组合
    assert (await _approval(env, aid)).outcome is None

    res = await env["mgr"].resolve_approval(
        run_id=rid, approval_id=aid, outcome="allowed-once"
    )
    assert isinstance(res, RunNotWaiting), res
    assert (await _approval(env, aid)).outcome is None, "守卫失效：给终态 Run 的审批放行了"


async def test_invalid_outcome_is_rejected(env):
    rid, aid = await _mk_pending(env)
    with pytest.raises(ValueError, match="非法审批结局"):
        await env["mgr"].resolve_approval(
            run_id=rid, approval_id=aid, outcome="approved"
        )
    assert (await _approval(env, aid)).outcome is None


def test_outcome_closed_set_matches_dsh():
    """闭合集与 DSH `OUTCOMES` 逐字一致 —— 拼错一个字母就是静默的语义漂移。"""
    assert APPROVAL_OUTCOMES == (
        "allowed-once",
        "rejected",
        "cancelled",
        "unavailable",
    )


# ============================================================
# 3. 不挂死：失败必须唤醒
# ============================================================


async def test_unrecoverable_failure_wakes_waiter_and_marks_unavailable(env):
    """审计写不进去 ⇒ 唤醒等待方 + 审批标 `unavailable` + 抛给 HTTP 层。

    ## ⚠️ 这条的变异表现为**超时**，不是断言失败

    去掉失败分支里的唤醒，`asyncio.wait_for(fut, 2)` 会超时（TimeoutError），
    而 loop 在生产里会永久挂在 `waiting_approval` —— 会话锁死，
    但没有任何断言会"红"。规划 §12 的 V13 专门盯这件事。
    """
    rid, aid = await _mk_pending(env)
    fut = env["mgr"].approval_future(rid)
    assert fut is not None

    async def boom(*a, **kw):
        raise RuntimeError("模拟 seq 分配炸了")

    env["log"].next_seq_in = boom  # type: ignore[method-assign]
    try:
        with pytest.raises(RuntimeError, match="seq 分配炸了"):
            await env["mgr"].resolve_approval(
                run_id=rid, approval_id=aid, outcome="allowed-once"
            )
    finally:
        del env["log"].next_seq_in  # 还原到类上的方法

    # ① 唤醒 —— 这一条是 V13 的全部意义
    assert await asyncio.wait_for(fut, 2) == "unavailable"
    # ② 表里不留"永远待决"的行
    assert (await _approval(env, aid)).outcome == "unavailable"
    # ③ Run 没被这里收敛（收敛所有权仍在 finish）
    assert await _status(env, rid) == "waiting_approval"


async def test_finish_wakes_pending_waiter(env):
    """Run 收敛时要唤醒等待方，否则那个协程永远等下去。

    收敛之后**再也不会有人来批准**了，等下去没有任何意义。
    """
    rid, _aid = await _mk_pending(env)
    fut = env["mgr"].approval_future(rid)
    assert fut is not None

    await env["mgr"].finish(rid, "cancelled", "user_cancelled")
    assert await asyncio.wait_for(fut, 2) == "unavailable"
    assert env["mgr"].approval_future(rid) is None, "收敛后不该再留着这个 Future"


# ============================================================
# 4. 两方赛跑（V10a）
# ============================================================


async def test_race_allow_vs_finish_lands_in_a_legal_state(env):
    """**V10a 的可判定版本**：`allow` 与 `finish` 赛跑，结局必须合法。

    ## 为什么不能断言"二者恰有一个改变 DB"

    规划 §12 的 V10a 原文写的是"二者恰有一个改变 DB"。我实测下来，
    这句话**在正确实现上也不成立** —— 因为 `allowed-once` 会把 Run 从
    `waiting_approval` CAS 回 `running`，而 `running` 仍是活跃态，
    于是紧随其后的 `finish()` 完全有资格再把它收敛成 `cancelled`。
    顺序是"先批准、再取消"，这本来就是一个合法的用户操作序列。
    （这条我在送审提示词里单列了，请复审确认我的判断。）

    能说死的只有三条：

      1. `finish()` 必须成功（两种交错下 Run 都是活跃态）
      2. 绝不允许出现**第二条** `approval_resolved`
      3. 结局必须落在两个合法态之一：
         `(cancelled, cancelled)` 或 `(cancelled, allowed-once)`

    而"resolve 在 finish **之后**还能把审批点成 allowed-once"这件事，
    由 `test_exists_guard_rejects_settling_a_converged_run` 用确定性
    构造钉住 —— 赛跑测试没法保证命中那个窗口。
    """
    rid, aid = await _mk_pending(env)

    res, finished = await asyncio.gather(
        env["mgr"].resolve_approval(
            run_id=rid, approval_id=aid, outcome="allowed-once"
        ),
        env["mgr"].finish(rid, "cancelled", "user_cancelled"),
    )

    assert finished is True, "两种交错下 Run 都还是活跃态，finish 必须成功"
    assert await _status(env, rid) == "cancelled"

    row = await _approval(env, aid)
    assert row.outcome in ("cancelled", "allowed-once"), row.outcome

    if isinstance(res, Resolved):
        assert row.outcome == "allowed-once"
    else:
        assert isinstance(res, (AlreadyResolved, RunNotWaiting)), res

    resolved = [t for t in await _event_types(env, rid) if t == "approval_resolved"]
    assert len(resolved) <= 1, "一次审批写了两条 approval_resolved"


# ============================================================
# 5. 第一版留下的两处口子（外审 S1 抓到的）
# ============================================================


async def test_request_approval_requires_turn(env):
    """`turn` 必填：漏传必须是 `TypeError`，不是静默写 `turn: 0`。

    ## 为什么这条值得一条测试

    给默认值的版本"能跑、能过所有测试"，唯一的坏处是 S2 的 loop
    忘了传时，磁盘上的步号永远停在第一步 —— 不报错、不告警，
    等有人去排查"为什么 UI 上的步号不变"时，已经隔了几层。
    这类"默认值把漏传变成合法值"的坑，和把 `buffer or ActiveRunBuffer()`
    写成假值兜底是同一个病：兜底兜住的恰恰是该炸的地方。
    """
    h = await env["mgr"].create_run(env["sid"], "x")
    with pytest.raises(TypeError):
        await env["mgr"].request_approval(  # type: ignore[call-arg]
            run_id=h.run_id,
            call_id="c1",
            tool_name="probe_write",
            args_json="{}",
            reason="r",
        )
    # 连 Run 状态都不许被改
    assert await _status(env, h.run_id) == "running"


async def test_second_pending_approval_is_rejected_by_db(env):
    """一个 Run 同时最多一条待决审批 —— 由**数据库**拒绝，不是靠约定。

    代码里 `_approval_waiters` 是单槽的（`run_id -> Future`）。若真出现
    两条待决，第二条会**静默覆盖**第一条的 Future，于是第一次那条审批
    永远等不到唤醒：用户点了批准，什么也没发生。

    约束落在 `uq_approvals_one_pending_per_run`（`outcome IS NULL` 的部分
    唯一索引）。这条测试直接插两行绕过应用层，验证是数据库在拦。
    """
    from sqlalchemy.exc import IntegrityError

    rid, aid = await _mk_pending(env)
    async with env["maker"]() as s:
        s.add(
            Approval(
                id=new_id("appr"),
                run_id=rid,
                call_id="call_2",
                tool_name="probe_write",
                args_json="{}",
                reason="r",
                created_at=now_iso(),
            )
        )
        with pytest.raises(IntegrityError):
            await s.commit()
        await s.rollback()

    # 第一条仍然待决，没被弄坏
    assert (await _approval(env, aid)).outcome is None


async def test_request_approval_future_survives_immediate_finish(env):
    """`request_approval` 交出的 Future，即使随后立刻收敛也必须能 await。

    ## 这一条是外审提的"S2 会踩的坑"

    若 `request_approval` 只返回 `aid`，调用方必须事后调
    `approval_future(run_id)` 取 Future —— 而 `_post_converge` 会把
    `_approval_waiters[run_id]` 摘掉。Run 在这两步之间收敛的话，
    调用方拿到 `None`，要么崩，要么得自己记得按 fail-closed 处理。

    直接交 Future 就没有这个窗口：它已经被 `unavailable` 唤醒，`await` 立刻返回。
    """
    h = await env["mgr"].create_run(env["sid"], "x")
    req = await env["mgr"].request_approval(
        run_id=h.run_id,
        call_id="c1",
        tool_name="probe_write",
        args_json="{}",
        reason="r",
        turn=1,
    )

    # 收尾把等待表摘干净
    await env["mgr"].finish(h.run_id, "cancelled", "user_cancelled")
    assert env["mgr"].approval_future(h.run_id) is None

    # 但我们手上那个 Future 仍然可 await，且拿到的是"不会再有结果了"
    assert await asyncio.wait_for(req.future, 2) == "unavailable"


# ============================================================
# 6. 第二轮外审在 772d739 上抓出的两个新 BUG
# ============================================================


async def test_business_unique_violation_is_not_retried(env, monkeypatch):
    """撞 `uq_approvals_run_call` 必须原样抛出来，且**在分配 seq 之前**炸。

    ## 为什么现在这条测试反而更重要

    P0-3 把"3 轮 seq 撞车重试"整个删掉了（游标没了，写事务串行）。重试没了
    之后，`flush()` 的位置成了**唯一**能区分两类 IntegrityError 的东西：

      · `uq_approvals_run_call`（业务：这个 call 已经问过了）→ 直接上抛
      · `uq_run_events_run_seq`（数据完整性兜底）→ 也不该发生（写事务串行）

    如果哪天 `flush()` 被挪到 `next_seq_in` 后面，业务拒绝就会变成
    "先分配了一个 seq、再炸" —— 事务回滚保证不出脏数据，但调用方看到的
    错误位置不对，而且"业务校验在做任何写之前"这条设计就不再成立。

    判据两条：
      ① `next_seq_in` 一次都不许调 —— 业务拒绝必须发生在分配 seq 之前；
      ② 那条 `IntegrityError` 必须**抛给调用方**。
    """
    nexts: list[str] = []
    real_next = env["log"].next_seq_in

    async def spy_next(sess, rid):  # noqa: ANN001
        nexts.append(rid)
        return await real_next(sess, rid)

    monkeypatch.setattr(env["log"], "next_seq_in", spy_next)

    h = await env["mgr"].create_run(env["sid"], "x")
    req = await env["mgr"].request_approval(
        run_id=h.run_id,
        call_id="dup",
        tool_name="probe_write",
        args_json="{}",
        reason="r",
        turn=1,
    )
    # 兑现掉 ⇒ Run 回到 running，允许再发起审批
    await env["mgr"].resolve_approval(
        run_id=h.run_id, approval_id=req.approval_id, outcome="allowed-once"
    )
    nexts.clear()

    # 同一个 (run_id, call_id) 再问一次 → flush 阶段撞 uq_approvals_run_call
    with pytest.raises(IntegrityError) as ei:
        await env["mgr"].request_approval(
            run_id=h.run_id,
            call_id="dup",
            tool_name="probe_write",
            args_json="{}",
            reason="r",
            turn=1,
        )
    assert "approvals" in str(ei.value), ei.value

    assert nexts == [], f"业务拒绝必须发生在分配 seq 之前，实际调了 {len(nexts)} 次 next_seq_in"


async def test_request_approval_allocates_seq_from_db_truth(env):
    """seq 分配**只认库里的 MAX(seq)** —— 没有内存游标可以"落后"。

    P0-3 删掉了 `EventLog._cursor`（那个"为了省一次 SELECT 而引入的冷热两套
    行为"）。这条测试锁的是删掉之后的新性质：别人已经写进去的 seq，
    下一次分配必然接在它后面 **+1**，不管本进程有没有见过那条事件。

    以前这里有 3 轮 `IntegrityError` 重试兜着"游标落后"；现在既不重试、
    也不得有缓存 —— 只要有人偷偷加回一个"本 run 已见过最大 seq"的缓存，
    这里第 2 步写进去的 seq=2 就会被无视，于是撞唯一约束、测试转红。
    """
    h = await env["mgr"].create_run(env["sid"], "x")

    # 造出"库里已 seq=2，但本进程从没分配过它"的中间态
    async with env["maker"]() as s:
        s.add(build_event(h.run_id, 2, "turn_started", {"turn": 1}))
        await s.commit()

    req = await env["mgr"].request_approval(
        run_id=h.run_id,
        call_id="c1",
        tool_name="probe_write",
        args_json="{}",
        reason="r",
        turn=1,
    )
    assert req.approval_id

    async with env["maker"]() as s:
        rows = (
            await s.execute(
                select(RunEvent.seq).where(RunEvent.run_id == h.run_id).order_by(RunEvent.seq)
            )
        ).scalars().all()
    assert list(rows) == [1, 2, 3], f"approval_requested 应接在库里的 2 后面（seq=3），实际 {list(rows)}"


async def test_second_request_approval_does_not_steal_the_waiter(env):
    """**BUG-2（新）**：第二次非法的 `request_approval` 不许把第一条的等待槽带走。

    ## 这个 BUG 的形态是"非法请求把合法请求推进坑里"

    第一条审批还待决时，第二次 `request_approval` 一进来就把
    `_approval_waiters[run_id]` 换成自己的 Future；随后它的事务失败
    （Run 已不在 running / 撞唯一约束都算），`except` 把槽位 pop 掉 ——
    **第一条那个 Future 从此没有任何人调整它**。

    后果不是报错，是**静默挂死**：之后 `resolve_approval` 兑现第一条时，
    `_approval_wake` 在字典里找不到它，数据库里 `allowed-once` 落得干干净净，
    而等它的协程永远等下去（审批默认**无超时**）。

    实测（修之前）：

        第二次抛: ApprovalNotRequestableError
        失败之后槽位: None ← 应该是 fut_a
        resolve(first) → Resolved
        fut_a **1 秒内没被唤醒**

    守卫放在 `_approval_reset` **之前** —— 破坏就是在 reset 那一刻发生的，
    放在后面等于先弄坏再检查。
    """
    h = await env["mgr"].create_run(env["sid"], "x")
    req_a = await env["mgr"].request_approval(
        run_id=h.run_id,
        call_id="c1",
        tool_name="probe_write",
        args_json="{}",
        reason="r",
        turn=1,
    )

    with pytest.raises(ApprovalNotRequestableError):
        await env["mgr"].request_approval(
            run_id=h.run_id,
            call_id="c2",
            tool_name="probe_write",
            args_json="{}",
            reason="r",
            turn=1,
        )

    # 槽位必须**还是** fut_a
    assert env["mgr"].approval_future(h.run_id) is req_a.future, (
        "第二次请求失败把第一条的等待槽清掉了 —— 第一条将永远不会被唤醒"
    )

    # 而且第一条真的还能被唤醒
    await env["mgr"].resolve_approval(
        run_id=h.run_id, approval_id=req_a.approval_id, outcome="allowed-once"
    )
    assert await asyncio.wait_for(req_a.future, 2) == "allowed-once"


async def test_resolve_failure_marks_unavailable_before_any_converge(env):
    """`resolve_approval` 事务失败时，**在 Run 收敛之前**就把审批标成 `unavailable`。

    ## 为什么这条必须断言"收敛之前"

    只断言最终状态是没用的：`manager.fail()` → `finish('failed')` →
    `converge_run_in` 会按 `_VOID_APPROVAL_OUTCOME["failed"] == "unavailable"`
    把残留审批写成 `unavailable`。也就是说**最终状态一样**，
    "best-effort 标记"和"靠收敛兜底"在终局上分不出来 ——
    我为 V6② 写的变异 M-R 就是这样没转红的（真发现，见送审记录）。

    这里手工让 seq 分配炸掉，然后**不收敛 Run**，直接看表：
    此时 `runs.status` 还是 `waiting_approval`，任何一处 `unavailable`
    都只能来自 best-effort 标记。

    它防的是什么：进程在这两步之间被 kill 时，残留行会被下一次启动的
    `recover_interrupted` 按 `_VOID_APPROVAL_OUTCOME["interrupted"]` 记成
    **`cancelled`** —— 也就是把"系统审批坏了"错标成"用户自己取消了"。
    """
    rid, aid = await _mk_pending(env)
    fut = env["mgr"].approval_future(rid)
    assert fut is not None

    async def boom(*a, **kw):
        raise RuntimeError("模拟 seq 分配炸了")

    env["log"].next_seq_in = boom  # type: ignore[method-assign]
    try:
        with pytest.raises(RuntimeError):
            await env["mgr"].resolve_approval(
                run_id=rid, approval_id=aid, outcome="allowed-once"
            )
    finally:
        del env["log"].next_seq_in

    # ⚠️ 关键：此刻**还没有任何收敛动作**
    assert await _status(env, rid) == "waiting_approval"
    assert (await _approval(env, aid)).outcome == "unavailable", (
        "best-effort 标记没做 —— 进程若在这两步之间被 kill，"
        "重启后这行会被 recover 记成 cancelled（把系统故障说成用户取消）"
    )
    assert await asyncio.wait_for(fut, 2) == "unavailable"
