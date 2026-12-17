"""M1 数据模型的结构性不变量测试。

## 这个文件存在的理由

`models.py` 里写了部分唯一索引 `uq_runs_one_active_per_session`。
但**"SQL 里写了索引"和"索引真的拦住了"是两件事**。

v1 的血教训：`events` 表声明了 `EVENT_TYPES` 白名单，其中 `answer` 和
`error` 两类**从来没有生产者**。声明 ≠ 生效。前端为它们写了永不执行的
switch 分支，而且看起来像"已实现"。

所以这里的每一条都必须**真的去撞墙**：
不是检查 DDL 文本里有 `unique=True`，而是真的插两条活跃 Run 进去，
然后断言第二条被拒绝。

## 反向控制

每条正向断言都配一条反向控制：构造一个**应该成功**的场景，证明
"拒绝"不是无条件拒绝（否则索引写成 `UNIQUE(session_id)` 也能让
正向断言通过 —— 那是个更严的错误设计，测试却是绿的）。
"""

from __future__ import annotations

import asyncio

import pytest
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from coach.models import (
    ACTIVE_STATUSES,
    ALL_STATUSES,
    install_pragmas,
    TERMINAL_STATUSES,
    Approval,
    APPROVAL_OUTCOMES,
    Attempt,
    Base,
    Message,
    Run,
    RunEvent,
    Session,
    new_id,
    now_iso,
)


# ============================================================
# 引擎与建表（每个测试一个全新内存库，互不污染）
# ============================================================


async def _make_engine(tmp_path):
    """建一个**文件**库并应用 PRAGMA。

    ## 为什么不用内存库

    第一版用 `:memory:` + `StaticPool`。它有两个坑：

    1. `:memory:` 每个连接是独立库 —— 不加 `StaticPool` 时，
       建表连一次、插入又连一次，第二次连上的是空库，
       于是 `no such table: sessions`（看起来像"模型没注册"）。
    2. 加了 `StaticPool` 虽然能复用，但它让**所有**会话共享
       一条连接。SQLite 单条连接不是并发安全的 —— 在并发场景
       （API 测试里两个后台 Run + 路由协程）会炸在
       `CancelledError` / aiosqlite rollback 里。

    现在统一用 file 库（每会话独立连接，与生产一致）。
    """
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'test.db'}")
    # ⚠️ PRAGMA 必须挂在**每一条连接的 connect 事件**上，不能只在建表
    #    那条上执行一次。SQLite 的这些设置是连接级的。
    #    这里原本是 `for pragma in PRAGMA_SQL: await conn.exec_driver_sql(...)`
    #    —— 只设了第一条连接，其余连接 foreign_keys 全是 0。
    install_pragmas(engine)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    return engine


@pytest.fixture
async def db(tmp_path):
    engine = await _make_engine(tmp_path)
    maker = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    try:
        yield maker
    finally:
        await engine.dispose()


async def _mk_session(maker, sid: str | None = None) -> str:
    sid = sid or new_id("sess")
    async with maker() as s:
        s.add(Session(id=sid, user_id="u_test", title="t", created_at=now_iso(), updated_at=now_iso()))
        await s.commit()
    return sid


# ============================================================
# 1. 部分唯一索引：同 session 只能有一个活跃 Run
# ============================================================


async def test_second_active_run_in_same_session_rejected(db):
    """核心不变量：同一 session 的第二条活跃 Run 必须被数据库拒绝。"""
    sid = await _mk_session(db)

    async with db() as s:
        s.add(Run(id="run_a", session_id=sid, status="running", created_at=now_iso()))
        await s.commit()

    # 第二条——必须炸
    async with db() as s:
        s.add(Run(id="run_b", session_id=sid, status="running", created_at=now_iso()))
        with pytest.raises(IntegrityError):
            await s.commit()


async def test_waiting_approval_also_blocks(db):
    """`waiting_approval` 也是活跃态 —— 它必须一起被索引覆盖。

    如果索引只写 `status='running'`，一个挂起等审批的 Run 就不占位了，
    用户可以再发一条 → 两条 Run 往同一份 messages 里写 → 历史交错。
    """
    sid = await _mk_session(db)

    async with db() as s:
        s.add(Run(id="run_a", session_id=sid, status="waiting_approval", created_at=now_iso()))
        await s.commit()

    async with db() as s:
        s.add(Run(id="run_b", session_id=sid, status="running", created_at=now_iso()))
        with pytest.raises(IntegrityError):
            await s.commit()


async def test_reverse_control_terminal_run_does_not_block(db):
    """反向控制：已结束的 Run 不占位，新的活跃 Run 必须能插进去。

    没有这条，索引写成 `UNIQUE(session_id)`（完全不看 status）也会让
    上面两条通过 —— 那是个更严的错误设计：一个会话终生只能跑一次。
    """
    sid = await _mk_session(db)

    async with db() as s:
        s.add(
            Run(
                id="run_old",
                session_id=sid,
                status="completed",
                created_at=now_iso(),
                finished_at=now_iso(),
            )
        )
        await s.commit()

    # 这条必须成功
    async with db() as s:
        s.add(Run(id="run_new", session_id=sid, status="running", created_at=now_iso()))
        await s.commit()

    async with db() as s:
        rows = (await s.execute(__import__("sqlalchemy").select(Run))).scalars().all()
    assert {r.id for r in rows} == {"run_old", "run_new"}


async def test_reverse_control_different_sessions_run_concurrently(db):
    """反向控制：不同 session 各一条活跃 Run —— 必须都成功。

    这是 M1 验收"双会话并行"的地基。索引如果漏写 `session_id` 列
    （比如误写成对 `status` 唯一），这条会红。
    """
    sid1 = await _mk_session(db)
    sid2 = await _mk_session(db)

    async with db() as s:
        s.add(Run(id="run_1", session_id=sid1, status="running", created_at=now_iso()))
        s.add(Run(id="run_2", session_id=sid2, status="running", created_at=now_iso()))
        await s.commit()

    async with db() as s:
        n = len((await s.execute(__import__("sqlalchemy").select(Run))).scalars().all())
    assert n == 2


# ============================================================
# 2. 状态与 finished_at 的一致性
# ============================================================


async def test_terminal_status_requires_finished_at(db):
    """终态必须有 finished_at —— 忘了写就被数据库拒绝。"""
    sid = await _mk_session(db)
    async with db() as s:
        s.add(Run(id="r", session_id=sid, status="completed", created_at=now_iso()))
        with pytest.raises(IntegrityError):
            await s.commit()


async def test_active_status_rejects_finished_at(db):
    """活跃态不许有 finished_at —— 反过来也要拦。

    只写一个方向等于没写：`finished_at` 有值但 `status='running'` 的行
    会让「哪些 Run 还活着」这个问题有两个互相矛盾的答案。
    """
    sid = await _mk_session(db)
    async with db() as s:
        s.add(
            Run(
                id="r",
                session_id=sid,
                status="running",
                created_at=now_iso(),
                finished_at=now_iso(),
            )
        )
        with pytest.raises(IntegrityError):
            await s.commit()


async def test_unknown_status_rejected(db):
    """状态白名单由 CHECK 约束兜住，不是靠 Python 侧自觉。"""
    sid = await _mk_session(db)
    async with db() as s:
        s.add(Run(id="r", session_id=sid, status="finished", created_at=now_iso()))
        with pytest.raises(IntegrityError):
            await s.commit()


def test_active_and_terminal_statuses_disjoint():
    """应用层的两个常量与 DDL 必须指向同一份真相。

    M1 的 SSE 收尾判断、崩溃恢复扫描、单活索引三处都要用"什么是活跃"。
    三处各写一遍 → 迟早不一致 → 幽灵行（索引认为活跃、状态机认为已结束）。
    """
    assert set(ACTIVE_STATUSES).isdisjoint(TERMINAL_STATUSES)
    # ⚠️ 上一版只写了上面那一句 + 一句废话重复。两句都是**不够**的：
    #    两个空元组也互相不交叠。还得钉住"并集 == 全集"，否则
    #    某个状态既不在活跃也不在终态 → 单活索引漏掉它 → 幽灵行。
    assert set(ACTIVE_STATUSES) | set(TERMINAL_STATUSES) == set(ALL_STATUSES)
    assert len(ALL_STATUSES) == len(ACTIVE_STATUSES) + len(TERMINAL_STATUSES)
    assert len(set(ALL_STATUSES)) == len(ALL_STATUSES), "状态有重复"


# ============================================================
# 3. 外键真的生效（PRAGMA 不是装饰）
# ============================================================


async def test_foreign_keys_on_second_connection(tmp_path):
    """**外审 bug #2**：PRAGMA 必须在**每一条**连接上都生效。

    改动前只在建表那条连接上执行 PRAGMA，外键测试也复用那条连接，
    于是绿了 —— 假绿。实测并发两条连接：

        连接1 foreign_keys = 1
        连接2 foreign_keys = 0     ← 假的

    也就是说生产环境里除了一条连接，其余全部没有外键检查。
    我在 models.py 的注释里写着"这两条不是正确性就是优化"，
    然后只应用了一次。
    """
    from sqlalchemy import text

    engine = await _make_engine(tmp_path)
    maker = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    try:
        async with maker() as s1, maker() as s2, maker() as s3:
            # 三条连接都真的签出来
            for s in (s1, s2, s3):
                await s.connection()
            vals = [
                (await s.execute(text("PRAGMA foreign_keys"))).scalar_one()
                for s in (s1, s2, s3)
            ]
        assert vals == [1, 1, 1], f"并发连接的外键开关不一致：{vals}"
    finally:
        await engine.dispose()


async def test_foreign_key_enforced(db):
    """SQLite 默认**关闭**外键检查 —— 验证我们的 PRAGMA 真的打开了它。

    没有这条测试，`PRAGMA foreign_keys = ON` 写错了（比如拼成
    `foreign_key`）也不会有人发现：所有外键静默失效，孤儿行悄悄堆积。
    """
    async with db() as s:
        s.add(Run(id="orphan", session_id="no_such_session", status="running", created_at=now_iso()))
        with pytest.raises(IntegrityError):
            await s.commit()


async def test_cascade_delete(db):
    """删 session 时，它的 run/message/attempt/event/**approval** 必须一起走。

    `approvals` 挂在 `runs` 上（不是挂在 session 上），所以这条同时验证
    **级联是传递的**：session → runs → approvals。
    """
    sid = await _mk_session(db)
    async with db() as s:
        s.add(Run(id="r1", session_id=sid, status="running", created_at=now_iso()))
        await s.commit()
    async with db() as s:
        s.add(RunEvent(id="e1", run_id="r1", seq=1, type="run_started", data_json="{}"))
        s.add(
            Message(
                id="m1", session_id=sid, seq=1, role="user", payload_json='{"content":"hi"}'
            )
        )
        s.add(
            Attempt(
                id="a1",
                session_id=sid,
                run_id="r1",
                turn=0,
                ok=False,
                category="upstream",
                detail="x",
                interrupted=False,
            )
        )
        s.add(
            Approval(
                id="ap1",
                run_id="r1",
                call_id="call_1",
                tool_name="probe_write",
                args_json="{}",
                reason="测试",
            )
        )
        await s.commit()

    async with db() as s:
        sess = await s.get(Session, sid)
        await s.delete(sess)
        await s.commit()

    from sqlalchemy import func, select

    async with db() as s:
        for model in (Run, Message, Attempt, RunEvent, Approval):
            n = (await s.execute(select(func.count()).select_from(model))).scalar_one()
            assert n == 0, f"{model.__tablename__} 没跟着级联删除，剩 {n} 行"


# ============================================================
# 4. seq 唯一性 —— after=N 正确性的全部依据
# ============================================================


async def test_run_event_seq_unique_per_run(db):
    sid = await _mk_session(db)
    async with db() as s:
        s.add(Run(id="r1", session_id=sid, status="running", created_at=now_iso()))
        await s.commit()
    async with db() as s:
        s.add(RunEvent(id="e1", run_id="r1", seq=1, type="run_started", data_json="{}"))
        await s.commit()
    async with db() as s:
        s.add(RunEvent(id="e2", run_id="r1", seq=1, type="turn_started", data_json="{}"))
        with pytest.raises(IntegrityError):
            await s.commit()


async def test_run_event_seq_positive(db):
    """seq 必须 > 0，因为 `after=0` 是"从头开始"的哨兵值。"""
    sid = await _mk_session(db)
    async with db() as s:
        s.add(Run(id="r1", session_id=sid, status="running", created_at=now_iso()))
        await s.commit()
    async with db() as s:
        s.add(RunEvent(id="e0", run_id="r1", seq=0, type="run_started", data_json="{}"))
        with pytest.raises(IntegrityError):
            await s.commit()


async def test_message_seq_unique_per_session(db):
    """同一会话内 seq 唯一 —— 排序键重复会让历史顺序不确定。"""
    sid = await _mk_session(db)
    async with db() as s:
        s.add(Message(id="m1", session_id=sid, seq=1, role="user", payload_json="{}"))
        await s.commit()
    async with db() as s:
        s.add(Message(id="m2", session_id=sid, seq=1, role="assistant", payload_json="{}"))
        with pytest.raises(IntegrityError):
            await s.commit()


# ============================================================
# 5. attempts 的形态：三态 ok + 没有 tool_calls
# ============================================================


def test_attempt_has_no_tool_calls_column():
    """`attempts` 表不许有 tool_calls 字段。

    这不是风格问题，是不变量问题：中断发生在工具派发之前，那一轮声明的
    tool_calls 必须整批丢弃。把它存下来只会诱导未来的代码"补回去"，
    而补的方式只能是伪造一个结果。

    用**列名扫描**而不是看文档，因为文档会漂，列会留。
    """
    cols = set(Attempt.__table__.columns.keys())
    assert "tool_calls" not in cols
    assert "tool_call" not in cols
    # 反向控制：这个扫描本身要能扫到东西，否则它恒真
    assert "interrupted" in cols and "ok" in cols


async def test_attempt_ok_is_ternary(db):
    """ok 必须是三态：True / False / None 都要能存。"""
    sid = await _mk_session(db)
    async with db() as s:
        s.add(Run(id="r1", session_id=sid, status="running", created_at=now_iso()))
        await s.commit()

    async with db() as s:
        for i, ok in enumerate([True, False, None]):
            s.add(
                Attempt(
                    id=f"a{i}",
                    session_id=sid,
                    run_id="r1",
                    turn=i,
                    ok=ok,
                    category="c",
                    detail="d",
                    interrupted=False,
                )
            )
        await s.commit()

    from sqlalchemy import select

    async with db() as s:
        vals = {a.ok for a in (await s.execute(select(Attempt))).scalars().all()}
    assert vals == {True, False, None}


# ============================================================
# 6. ID 形态安全 —— 不能拼出路径穿越
# ============================================================


def test_generated_ids_are_path_safe():
    """服务端 ID 必须不能被拼成路径穿越。

    v1 的真事：`session_id = "../../../etc/passwd"` 能写到系统路径，
    因为 `history.py` 干了 `HISTORY_DIR / f"{session_id}.jsonl"`。

    v2 的做法是从源头就不产生不安全形态：uuid hex 只含 [0-9a-f]。
    这条测试守的是"源头"，不是"每个调用点都记得校验"。
    """
    for _ in range(200):
        v = new_id("sess")
        assert v.isascii()
        core = v.split("_", 1)[1]
        assert all(c in "0123456789abcdef" for c in core), v
        assert ".." not in v and "/" not in v and "\\" not in v and "." not in v


def test_new_id_collision_free():
    """同一前缀下 5000 个 ID 不许撞。"""
    seen = {new_id("run") for _ in range(5000)}
    assert len(seen) == 5000


# ============================================================
# 7. 并发插入：索引在真实竞争下也成立
# ============================================================


async def test_concurrent_insert_race_yields_exactly_one(db):
    """两个协程同时插活跃 Run —— 必须恰好一个成功。

    这是**应用层 check-then-insert 挡不住**的场景，也是选部分唯一索引的
    全部理由。为了让竞态真的发生，这里用 gather 并发提交。
    """
    sid = await _mk_session(db)

    async def try_insert(rid: str) -> str:
        async with db() as s:
            s.add(Run(id=rid, session_id=sid, status="running", created_at=now_iso()))
            try:
                await s.commit()
                return "ok"
            except IntegrityError:
                return "rejected"

    results = await asyncio.gather(try_insert("race_a"), try_insert("race_b"))
    assert sorted(results) == ["ok", "rejected"], results


# ============================================================
# 8. 部分唯一索引的 WHERE 子句必须与 ACTIVE_STATUSES 同源
# ============================================================


async def test_partial_index_where_derived_from_active_statuses(tmp_path):
    """索引的 WHERE 子句必须**由 `ACTIVE_STATUSES` 拼出来**，不能是字面量。

    ## 这条测的是"同源"，不是"当前值对不对"

    断言里的期望值是**运行时从元组算的**，不是抄一遍
    `'running', 'waiting_approval'`。所以：

      · 有人把索引退回硬编码 → 只要此刻两者恰好相等，这条**不会红**
        （那是等价代码，不是 bug）；
      · 有人往 `ACTIVE_STATUSES` 加一个状态（比如 `stopping`）而索引没跟
        → **立刻红**（我用变异验过：拼接版 DDL 含 `'stopping'`，硬编码版不含）。

    这才是要守的东西。`models.py` 里那段注释说的是同一个理由：
    状态机与索引各写一遍，迟早不一致，然后就是幽灵行。

    ## 为什么读 sqlite_master 而不是看 `Index` 对象

    `Index(sqlite_where=...)` 是**声明**，`sqlite_master.sql` 是**建出来的东西**。
    v1 的教训（见文件头）：声明 ≠ 生效。要测就测落地的那个。
    """
    from sqlalchemy import text

    engine = await _make_engine(tmp_path)
    try:
        async with engine.connect() as c:
            ddl = (
                await c.execute(
                    text(
                        "SELECT sql FROM sqlite_master "
                        "WHERE name = 'uq_runs_one_active_per_session'"
                    )
                )
            ).scalar_one()
    finally:
        await engine.dispose()

    expected = ", ".join(f"'{s}'" for s in ACTIVE_STATUSES)
    assert f"status IN ({expected})" in ddl, (
        f"索引的 WHERE 子句与 ACTIVE_STATUSES 脱节了。\n"
        f"  元组推出: status IN ({expected})\n"
        f"  实际 DDL : {ddl}"
    )
    # 反向控制：确认它**真的带 WHERE**。没有这句，一条无条件
    # `UNIQUE(session_id)`（一个会话终生只能跑一次）也可能凑巧含上面的子串。
    assert "WHERE" in ddl.upper(), ddl


# ============================================================
# 9. approvals：待决/已决的 CAS 载体
# ============================================================


async def _mk_run(maker, sid: str, rid: str, status: str = "waiting_approval") -> str:
    async with maker() as s:
        s.add(Run(id=rid, session_id=sid, status=status, created_at=now_iso()))
        await s.commit()
    return rid


def _approval(aid: str = "ap1", run_id: str = "r1", call_id: str = "call_1", **kw) -> Approval:
    base = dict(
        id=aid,
        run_id=run_id,
        call_id=call_id,
        tool_name="probe_write",
        args_json='{"path":"x","text":"y"}',
        reason="写文件属于高危动作",
    )
    base.update(kw)
    return Approval(**base)


async def test_approval_pending_then_settled_once(db):
    """待决行只能被**结算一次** —— 第二次 CAS 的 rowcount 必须是 0。

    这就是整个决断层的地基：判定不靠"先查再写"，靠一条
    `UPDATE ... WHERE outcome IS NULL` 的 rowcount。
    """
    from sqlalchemy import select, update

    sid = await _mk_session(db)
    await _mk_run(db, sid, "r1")

    async with db() as s:
        s.add(_approval())
        await s.commit()

    async with db() as s:
        n = (await s.execute(select(Approval))).scalars().all()
    assert len(n) == 1
    assert n[0].outcome is None and n[0].resolved_at is None, "新建的审批必须是待决"

    async def settle(outcome: str) -> int:
        async with db() as s:
            r = await s.execute(
                update(Approval)
                .where(Approval.id == "ap1", Approval.outcome.is_(None))
                .values(outcome=outcome, resolved_at=now_iso())
            )
            await s.commit()
            return r.rowcount

    assert await settle("allowed-once") == 1, "第一次结算必须赢"
    assert await settle("rejected") == 0, "已决的行不许被二次结算（否则双击批准会执行两次）"

    async with db() as s:
        row = (await s.execute(select(Approval))).scalars().one()
    assert row.outcome == "allowed-once", "后到的结算不许覆盖先到的"


async def test_approval_unknown_outcome_rejected(db):
    """闭合集由 CHECK 约束兜住，不是靠 Python 侧自觉。"""
    sid = await _mk_session(db)
    await _mk_run(db, sid, "r1")
    async with db() as s:
        s.add(_approval(outcome="yes-please", resolved_at=now_iso()))
        with pytest.raises(IntegrityError):
            await s.commit()

    # 反向控制：闭合集里的每一个都必须真的能存进去，
    # 否则"拒绝"可能只是因为这个约束恒拒。
    for i, o in enumerate(APPROVAL_OUTCOMES):
        async with db() as s:
            s.add(_approval(aid=f"ap_{i}", call_id=f"call_{i}", outcome=o, resolved_at=now_iso()))
            await s.commit()


async def test_approval_outcome_resolved_pair(db):
    """`outcome` 与 `resolved_at` 必须成对 —— 两个方向都要拦。

    只拦一个方向等于没写：`outcome='allowed-once'` 但 `resolved_at=NULL`
    的行会让"这次审批什么时候被兑现的"永远查不到，
    而 `outcome=NULL` 但 `resolved_at` 有值的行更糟 ——
    它同时声称"还在等"和"已经结完了"。
    """
    sid = await _mk_session(db)
    await _mk_run(db, sid, "r1")

    async with db() as s:
        s.add(_approval(aid="a1", call_id="c1", outcome="rejected", resolved_at=None))
        with pytest.raises(IntegrityError):
            await s.commit()

    async with db() as s:
        s.add(_approval(aid="a2", call_id="c2", outcome=None, resolved_at=now_iso()))
        with pytest.raises(IntegrityError):
            await s.commit()

    # 反向控制：合法的两种形态都必须能存
    async with db() as s:
        s.add(_approval(aid="a3", call_id="c3"))  # NULL/NULL
        s.add(_approval(aid="a4", call_id="c4", outcome="cancelled", resolved_at=now_iso()))
        await s.commit()


async def test_approval_unique_per_run_and_call(db):
    """一个 tool_call 只能有一条审批记录。

    重复插入 = 把"同一个动作"变成了"两次询问"，而两次询问可以有不同的答案 ——
    CAS 就没有唯一目标了。
    """
    from sqlalchemy import update

    sid = await _mk_session(db)
    await _mk_run(db, sid, "r1")
    # ⚠️ 第二个 run 必须挂在**另一个 session** 上 —— 同 session 已有活跃 Run，
    #    单活索引会拒绝它（这条测试要的是 r2 存在，不是再验一次单活）。
    sid2 = await _mk_session(db)
    await _mk_run(db, sid2, "r2", status="running")

    async with db() as s:
        s.add(_approval(aid="a1", run_id="r1", call_id="dup"))
        await s.commit()

    # 同一 run 同一 call_id —— 必须拒（此刻 a1 还待决，两条约束都会拦）
    async with db() as s:
        s.add(_approval(aid="a2", run_id="r1", call_id="dup"))
        with pytest.raises(IntegrityError):
            await s.commit()

    # 先把 a1 结算掉，再试一次同一个 call_id —— **仍然必须拒**。
    #
    # 这一步是必须的：上一段里"两条待决"同时踩中了
    # `uq_approvals_run_call`（同 run 同 call）和
    # `uq_approvals_one_pending_per_run`（同 run 两条待决），
    # 断言通过也分不清是哪一条拦的。结算掉 a1 之后后者失效，
    # 只有 `uq_approvals_run_call` 还站着 —— 于是这一步**单独**验证了它，
    # 也顺带钉住"已决的同名 call 也不许再问一次"。
    async with db() as s:
        await s.execute(
            update(Approval)
            .where(Approval.id == "a1")
            .values(outcome="rejected", resolved_at=now_iso())
        )
        await s.commit()
    async with db() as s:
        s.add(_approval(aid="a2b", run_id="r1", call_id="dup"))
        with pytest.raises(IntegrityError):
            await s.commit()

    # 反向控制：不同 run 的同一个 call_id 必须放行（call_id 只在 run 内有意义），
    # 同一 run 的不同 call_id 也必须放行。
    # 少了这条，把唯一键误写成 `UNIQUE(call_id)` 也会让上面的拒绝断言通过。
    async with db() as s:
        s.add(_approval(aid="a3", run_id="r2", call_id="dup"))
        s.add(_approval(aid="a4", run_id="r1", call_id="other"))
        await s.commit()


async def test_approval_cas_double_settle_yields_exactly_one(db):
    """两个协程同时结算同一条待决审批 —— **恰好一个**赢。

    这是"用户双击批准"和"批准与取消同时到达"的共同底座。
    跑在真实 `sqlite+aiosqlite` + WAL + busy_timeout 上，
    不是内存库（内存库的连接语义与这里不同，并发不成立）。
    """
    from sqlalchemy import select, update

    sid = await _mk_session(db)
    await _mk_run(db, sid, "r1")
    async with db() as s:
        s.add(_approval())
        await s.commit()

    async def settle(outcome: str) -> int:
        async with db() as s:
            r = await s.execute(
                update(Approval)
                .where(Approval.id == "ap1", Approval.outcome.is_(None))
                .values(outcome=outcome, resolved_at=now_iso())
            )
            await s.commit()
            return r.rowcount

    got = await asyncio.gather(settle("allowed-once"), settle("rejected"))
    assert sorted(got) == [0, 1], f"并发结算不是恰好一个成功：{got}"

    async with db() as s:
        row = (await s.execute(select(Approval))).scalars().one()
    assert row.outcome in ("allowed-once", "rejected")
    assert row.resolved_at is not None


async def test_one_pending_approval_per_run_index_is_partial(tmp_path):
    """「一个 Run 最多一条待决审批」必须是**部分**唯一索引，不是全表唯一。

    ## 这两者的差别不是风格

    · 部分唯一（`WHERE outcome IS NULL`）：同一 Run 可以有很多**已决**审批，
      只有在"两条同时待决"时才拒绝 —— 那才是我们要的不变量。
    · 全表唯一（`UNIQUE(run_id)`）：一个 Run 终生只能有一条审批记录。
      第二轮审批直接不可用，而错误信息会指向"唯一约束失败"，
      排查的人根本想不到根因是索引少写了 `WHERE`。

    所以这条同时断言"带 WHERE"和"WHERE 内容对"。与
    `test_partial_index_where_derived_from_active_statuses` 同一个手法：
    读 `sqlite_master`，测**建出来的东西**，不测声明。
    """
    from sqlalchemy import text

    engine = await _make_engine(tmp_path)
    try:
        async with engine.connect() as c:
            ddl = (
                await c.execute(
                    text(
                        "SELECT sql FROM sqlite_master "
                        "WHERE name = 'uq_approvals_one_pending_per_run'"
                    )
                )
            ).scalar_one()
    finally:
        await engine.dispose()

    assert "UNIQUE" in ddl.upper(), ddl
    assert "WHERE" in ddl.upper(), f"退化成全表唯一了：一个 Run 终生只能有一条审批\n{ddl}"
    assert "outcome IS NULL" in ddl, ddl
