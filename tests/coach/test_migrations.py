"""P0-6：schema 版本迁移（`PRAGMA user_version`）+ 启动期 fail-closed DDL 自检。

## 这些测试要证明的三件事

1. **全新库**：建完就能用，版本号到位，自检通过。
2. **老库**（`create_all` 建出来的、缺部分唯一索引的那一种）：启动迁移能补齐，
   而且补完之后约束**真的开始生效**（插两条待决审批会被数据库拒）。
3. **跳不过去**：迁移没跑 / 索引被破坏时，自检必须 `RuntimeError` 拒启 ——
   不许"记一条警告然后继续"（那样生产会安静地跑在一个缺约束的库上）。

负向测试用的是**真的从旧库导出的样本**（用 DDL 造出来的），不是手写的假对象 ——
`v2-invariants.md`「追加式存储 + 事件溯源」那条：v1 的教训是
"测试库永远全新 → 新代码一切正常；有人拿旧库升级才炸"。
"""

from __future__ import annotations

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from coach.migrations import (
    REQUIRED_NAMES,
    SCHEMA_VERSION,
    SchemaError,
    ensure_schema,
    schema_problems,
    user_version,
)
from coach.models import install_pragmas

PENDING_INDEX = "uq_approvals_one_pending_per_run"


async def _engine(path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{path}")
    install_pragmas(engine)
    return engine


async def _make_legacy_db(path):
    """造一个"老库"：表都在，但缺 `uq_approvals_one_pending_per_run`、版本号是 0。

    这就是 `create_all` 建出来的库在**代码加了新索引之后**的真实形态 ——
    `create_all` 不会给已存在的表补索引。
    """
    engine = await _engine(path)
    try:
        await ensure_schema(engine)  # 先建成当前形态
        async with engine.connect() as conn:
            await conn.execute(text(f"DROP INDEX {PENDING_INDEX}"))
            await conn.execute(text("PRAGMA user_version = 0"))
            await conn.commit()
    finally:
        await engine.dispose()
    return path


async def test_fresh_db_passes_selfcheck_and_sets_user_version(tmp_path):
    """全新库：建表 → 迁移 → 自检，一路通过，`user_version` 到位。"""
    engine = await _engine(tmp_path / "fresh.db")
    try:
        await ensure_schema(engine)
        async with engine.connect() as conn:
            assert await user_version(conn) == SCHEMA_VERSION
            assert await schema_problems(conn) == []
    finally:
        await engine.dispose()


async def test_legacy_db_gets_missing_partial_index(tmp_path):
    """老库：缺的部分唯一索引被补回来，而且**真的开始拒绝两条待决审批**。"""
    path = await _make_legacy_db(tmp_path / "legacy.db")
    engine = await _engine(path)
    try:
        async with engine.connect() as conn:
            before = await schema_problems(conn)
        assert any(PENDING_INDEX in p for p in before), (
            f"夹具没造出'缺索引'的状态：{before}"
        )

        await ensure_schema(engine)

        async with engine.connect() as conn:
            assert await schema_problems(conn) == [], "迁移之后自检必须干净"
            assert await user_version(conn) == SCHEMA_VERSION

        # 约束**真的生效**：同一个 run 插两条待决审批，第二条必须被拒
        maker = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
        async with maker() as s:
            await s.execute(
                text(
                    "INSERT INTO sessions(id, user_id, title, created_at, updated_at)"
                    " VALUES('s1','u','t','2026-01-01','2026-01-01')"
                )
            )
            await s.execute(
                text(
                    "INSERT INTO runs(id, session_id, status, created_at)"
                    " VALUES('r1','s1','waiting_approval','2026-01-01')"
                )
            )
            await s.execute(
                text(
                    "INSERT INTO approvals(id, run_id, call_id, tool_name, args_json,"
                    " reason, created_at, outcome) VALUES('a1','r1','c1','probe_write',"
                    "'{}','r','2026-01-01',NULL)"
                )
            )
            await s.commit()

        async with maker() as s:
            with pytest.raises(Exception, match="UNIQUE|constraint"):
                await s.execute(
                    text(
                        "INSERT INTO approvals(id, run_id, call_id, tool_name, args_json,"
                        " reason, created_at, outcome) VALUES('a2','r1','c2','probe_write',"
                        "'{}','r','2026-01-01',NULL)"
                    )
                )
                await s.commit()
    finally:
        await engine.dispose()


async def test_skipping_migration_is_rejected_by_selfcheck(tmp_path, monkeypatch):
    """**负向**：把迁移跳过去（版本号已是目标版本但索引缺）→ 自检必须拒。

    这一条盯的是"自检有没有真的在检查"。如果它只核对版本号、
    或者干脆什么都不查，这里就会绿 —— 那么一个缺索引的库会被放行。
    """
    path = await _make_legacy_db(tmp_path / "skip.db")
    # 把版本号抬到目标版本：迁移会"认为不需要动"，索引仍然是缺的
    engine = await _engine(path)
    try:
        async with engine.connect() as conn:
            await conn.execute(text(f"PRAGMA user_version = {SCHEMA_VERSION}"))
            await conn.commit()

        with pytest.raises(SchemaError) as ei:
            await ensure_schema(engine)
        assert PENDING_INDEX in str(ei.value), ei.value
        assert isinstance(ei.value, RuntimeError)
    finally:
        await engine.dispose()


async def test_newer_schema_version_refuses_to_start(tmp_path):
    """库的版本号比代码新（被更新版本写过）→ 也必须拒启，不能按旧代码去动它。"""
    engine = await _engine(tmp_path / "future.db")
    try:
        await ensure_schema(engine)
        async with engine.connect() as conn:
            await conn.execute(text(f"PRAGMA user_version = {SCHEMA_VERSION + 5}"))
            await conn.commit()

        with pytest.raises(SchemaError, match="比代码期望"):
            await ensure_schema(engine)
    finally:
        await engine.dispose()


async def test_missing_constraint_on_a_hand_made_table_is_reported(tmp_path):
    """表被换成"缺约束的骨架"→ 自检把缺的那几项全都报出来。

    这一条覆盖 ②索引 / ③唯一约束 / ④CHECK 三条检查路径 —— 它们都是
    `create_all` **补不上**的东西（那正是 P0-6 的全部理由）。
    """
    engine = await _engine(tmp_path / "bare.db")
    try:
        await ensure_schema(engine)
        async with engine.connect() as conn:
            await conn.execute(text("DROP TABLE approvals"))
            # 只留裸列：没有 CHECK、没有 UNIQUE、没有部分唯一索引
            await conn.execute(
                text(
                    "CREATE TABLE approvals (id TEXT PRIMARY KEY, run_id TEXT,"
                    " call_id TEXT, tool_name TEXT, args_json TEXT, reason TEXT,"
                    " created_at TEXT, outcome TEXT, resolved_at TEXT)"
                )
            )
            await conn.commit()

        async with engine.connect() as conn:
            problems = await schema_problems(conn)
        joined = " | ".join(problems)
        assert PENDING_INDEX in joined, joined
        assert "uq_approvals_run_call" in joined, joined
        assert "ck_approvals_outcome" in joined, joined
    finally:
        await engine.dispose()


async def test_build_state_fails_closed_on_broken_schema(tmp_path):
    """**启动路径**也是 fail-closed：`build_state` 直接抛，不会带着坏库跑起来。"""
    from coach.api import build_state

    path = str(tmp_path / "broken.db")
    state = await build_state(path)
    if state.engine is not None:
        await state.engine.dispose()

    # 把索引删掉、版本号留在目标版本 ⇒ 迁移不动手，只剩自检能拦
    engine = await _engine(path)
    try:
        async with engine.connect() as conn:
            await conn.execute(text(f"DROP INDEX {PENDING_INDEX}"))
            await conn.commit()
    finally:
        await engine.dispose()

    with pytest.raises(RuntimeError) as ei:
        await build_state(path)
    assert PENDING_INDEX in str(ei.value), ei.value


async def test_missing_column_is_reported_and_blocks_start(tmp_path):
    """**列检查**：老库少一列 → 自检必须报出来并拒启。

    `create_all` 只"表不存在就建表"，**不补列**。所以给 ORM 模型加一个
    `Mapped[...]` 字段之后，老库的表还在、索引齐、唯一约束齐、CHECK 也在
    —— 前面的检查全部放行，直到业务代码第一次 SELECT 才炸
    `no such column`（那时已经跑在线上）。

    这条测试的做法与真实事故同形：先建成当前形态，再把一列删掉
    （`sessions.title` 不参与任何约束，所以其余检查仍然全绿，
    只有列检查能拦住它）。
    """
    engine = await _engine(tmp_path / "nocol.db")
    try:
        await ensure_schema(engine)
        async with engine.connect() as conn:
            await conn.execute(text("ALTER TABLE sessions DROP COLUMN title"))
            await conn.commit()

            problems = await schema_problems(conn)
        assert any("列不存在：sessions.title" == p for p in problems), problems

        with pytest.raises(SchemaError) as ei:
            await ensure_schema(engine)
        assert "列不存在：sessions.title" in str(ei.value), ei.value
    finally:
        await engine.dispose()


async def test_run_migrations_sends_begin_immediate_and_releases_lock(tmp_path):
    """迁移期**真的**发 `BEGIN IMMEDIATE`（在读版本号之前），且非提交出口都放锁。

    三件事一起钉住：
      1. 抓真实 SQL，确认第一条是 `BEGIN IMMEDIATE`（不是 `BEGIN`/`BEGIN DEFERRED`）；
      2. 它出现在 `PRAGMA user_version` **读之前** —— 反了就没有消除 TOCTOU
         （deferred 下第一个 SELECT 不开写事务，读到的版本号到写 DDL 之间是过期快照）；
      3. 早退（版本号已到）与抛错（版本号比代码新）两条路径都 `rollback` 放锁
         —— 否则这条连接握着写锁，后面所有写请求等 `busy_timeout` 后报
         `database is locked`。

    第 3 点的判据是"**同一条连接**上还能再发一次 `BEGIN IMMEDIATE`"：
    锁没放掉时 SQLAlchemy/pysqlite 会直接
    `cannot start a transaction within a transaction`。
    """
    from sqlalchemy import event

    from coach.migrations import run_migrations

    engine = await _engine(tmp_path / "spy.db")
    try:
        # 先把库建成当前形态，再退回 v0 并删掉那个部分唯一索引 ⇒ 迁移会真的干活
        await ensure_schema(engine)
        async with engine.connect() as conn:
            await conn.execute(text(f"DROP INDEX {PENDING_INDEX}"))
            await conn.execute(text("PRAGMA user_version = 0"))
            await conn.commit()

        statements: list[str] = []

        @event.listens_for(engine.sync_engine, "before_cursor_execute")
        def _spy(_conn, _cursor, statement, _params, _ctx, _many):  # noqa: ANN001
            statements.append(statement)

        try:
            async with engine.connect() as conn:
                await run_migrations(conn)
        finally:
            event.remove(
                engine.sync_engine, "before_cursor_execute", _spy
            )

        upper = [st.strip().upper() for st in statements]
        assert "BEGIN IMMEDIATE" in upper, f"迁移期没发 BEGIN IMMEDIATE：{statements}"
        begin_at = next(i for i, st in enumerate(upper) if st == "BEGIN IMMEDIATE")
        version_at = next(
            i for i, st in enumerate(upper) if "PRAGMA USER_VERSION" in st
        )
        assert begin_at < version_at, (
            f"BEGIN IMMEDIATE 必须**先于**读版本号（TOCTOU 才真消除）：{upper}"
        )

        # --- 早退路径：版本号已是目标版本 ⇒ 也必须放锁 ---
        async with engine.connect() as conn:
            assert await run_migrations(conn) == SCHEMA_VERSION
            await conn.execute(text("BEGIN IMMEDIATE"))  # 锁没放会在这里炸
            await conn.rollback()

        # --- 抛错路径：版本号比代码新 ⇒ 抛 SchemaError 之后同样放锁 ---
        async with engine.connect() as conn:
            await conn.execute(text(f"PRAGMA user_version = {SCHEMA_VERSION + 1}"))
            await conn.commit()
            with pytest.raises(SchemaError, match="比代码期望"):
                await run_migrations(conn)
            await conn.execute(text("BEGIN IMMEDIATE"))  # 同上：放锁了才能再来
            await conn.rollback()
    finally:
        await engine.dispose()


def test_required_names_are_all_anchored_in_metadata():
    """自检锚点必须真的在 metadata 里 —— 否则它检查的是一个不存在的东西。

    这条防的是"锚点自身失效"：如果有人改了索引名，`REQUIRED_NAMES`
    里那条就会一直在报"锚点失效"，而那听起来像 bug 报告、实际上不是。
    """
    from coach.migrations import _expected_indexes, _expected_unique_constraints

    known = {n for n, _ in _expected_indexes()} | {
        n for n, _, _ in _expected_unique_constraints()
    }
    for name in REQUIRED_NAMES:
        assert name in known, f"{name} 不在 Base.metadata 里（被改名或删了？）"
