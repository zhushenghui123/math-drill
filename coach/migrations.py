"""schema 版本管理（`PRAGMA user_version`）+ 启动期 DDL 自检。

## 为什么非要有这个模块

到 S2 为止，所有测试都跑在**全新空库**上，而 `build_state()` 只做一件事：

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

`create_all` 的真实行为是"**表不存在就建表**"，它对已经存在的表：

  · **不补列**（新增一个 `Mapped[...]` 字段 → 老库里根本没有那一列）
  · **不补约束**（`CheckConstraint` 只写在 `CREATE TABLE` 里）
  · **不补部分唯一索引**（`uq_approvals_one_pending_per_run` 这种
    带 `WHERE` 的索引只在建表时创建一次）

也就是说：**只要有一个"活过一个版本"的真实库，这些约束就是静默失效的** ——
「一个 Run 最多一条待决审批」这条不变量在测试里成立、在现场不成立。
`v2-invariants.md` 里那条"追加式存储 + 事件溯源"记着正是这件事：
v1 的教训是"测试库永远全新 → 新代码一切正常；有人拿旧库升级才炸"。

所以这里做两件事：

1. **`PRAGMA user_version` 迁移**：给 schema 一个显式版本号，
   把"已有库升到当前形态"要做的事写成可重放（idempotent）的步骤。
2. **启动期 fail-closed DDL 自检**：迁移之后拿 `sqlite_master` /
   `PRAGMA index_list` 对着 `Base.metadata` 逐项核对，缺任何一项就
   `RuntimeError` **拒绝启动**。

## 为什么自检要按 metadata 推导，而不是硬编码一张表

硬编码清单会过期：谁加了一个索引忘了往清单里写，自检就变成
"通过，但它没检查那个东西"。从 `Base.metadata` 推导 ⇒ 新加的约束
自动进检查；"四个关键索引"由 `REQUIRED_NAMES` 单独钉住（避免有人
一撤索引，检查也跟着撤 —— 那是自检自己的失效模式）。
"""

from __future__ import annotations

from typing import Final

from sqlalchemy import text
from sqlalchemy.dialects import sqlite as sqlite_dialect
from sqlalchemy.ext.asyncio import AsyncConnection
from sqlalchemy.schema import CreateIndex

from coach.models import Base
from coach.txn import BEGIN_IMMEDIATE

#: 当前 schema 版本。改动 schema 时要加一，并在 `_MIGRATIONS` 里补一步。
#:
#: 0 = 没有版本号的老库（S2 及之前 `create_all` 建出来的）或全新库。
#: 1 = 全部索引/唯一约束补齐（本模块第一步：把"老库缺索引"这一档修掉）。
SCHEMA_VERSION: Final[int] = 1

#: 自检必须看见的四个"这条不变量靠它成立"的对象。
#:
#: ⚠️ 它们不是"额外的检查"，它们是自检的**有效性锚点**：如果哪天有人
#: 把这几个名字从 models.py 里改了/删了，自检会因为"metadata 里没有它"
#: 而漏掉这一项 —— 所以这里显式再钉一次。改动它们必须是有意识的。
REQUIRED_NAMES: Final[tuple[str, ...]] = (
    "uq_runs_one_active_per_session",
    "uq_approvals_one_pending_per_run",
    "uq_run_events_run_seq",
    "uq_approvals_run_call",
)

_DIALECT = sqlite_dialect.dialect()


class SchemaError(RuntimeError):
    """schema 与代码对不上 —— **拒绝启动**。

    继承 `RuntimeError`：调用方（`build_state`）本来就该让它一路抛出去。
    不做"记一条警告然后继续" —— 那样生产会安静地跑在一个缺约束的库上。
    """


# ============================================================
# 期望值：从 metadata 推导
# ============================================================


def _expected_indexes() -> list[tuple[str, str]]:
    """`[(索引名, 它属于哪张表)]` —— 来自 `Base.metadata`（所有 `Index` 对象）。"""
    out: list[tuple[str, str]] = []
    for table in Base.metadata.sorted_tables:
        for idx in table.indexes:
            if idx.name:
                out.append((str(idx.name), table.name))
    return out


def _expected_unique_constraints() -> list[tuple[str, str, tuple[str, ...]]]:
    """`[(约束名, 表名, 列元组)]` —— 来自 metadata 的 `UniqueConstraint`。

    这些在 SQLite 里落成 autoindex（`sqlite_autoindex_<table>_<n>`），
    **名字不由我们控制**，所以核对靠"有没有一个唯一索引用正好这些列"，
    而不是按名字找。
    """
    out: list[tuple[str, str, tuple[str, ...]]] = []
    for table in Base.metadata.sorted_tables:
        for cons in table.constraints:
            if cons.__class__.__name__ == "UniqueConstraint" and cons.name:
                cols = tuple(c.name for c in cons.columns)
                out.append((str(cons.name), table.name, cols))
    return out


def _expected_checks() -> list[tuple[str, str]]:
    """`[(约束名, 表名)]` —— SQLAlchemy 会把 `CONSTRAINT <名字> CHECK (...)` 写进
    `CREATE TABLE` 的 SQL 里，所以名字能在 `sqlite_master.sql` 里查到。"""
    out: list[tuple[str, str]] = []
    for table in Base.metadata.sorted_tables:
        for cons in table.constraints:
            if cons.__class__.__name__ == "CheckConstraint" and cons.name:
                out.append((str(cons.name), table.name))
    return out


# ============================================================
# 自检
# ============================================================


async def schema_problems(conn: AsyncConnection) -> list[str]:
    """把"期望有 / 实际没有"的东西全部列出来（空列表 = 完好）。

    只读。给自检与测试共用 —— 测试要的是"能列出问题"，启动要的是
    "有问题就抛"。
    """
    problems: list[str] = []

    master = (
        await conn.execute(
            text("SELECT type, name, tbl_name, sql FROM sqlite_master")
        )
    ).all()
    tables = {r[1] for r in master if r[0] == "table"}
    index_names = {r[1] for r in master if r[0] == "index"}
    table_sql = {r[1]: (r[3] or "") for r in master if r[0] == "table"}

    # ① 表
    for name in [t.name for t in Base.metadata.sorted_tables]:
        if name not in tables:
            problems.append(f"表不存在：{name}")

    # ①b 列（`create_all` **不补列** —— 这是模块开头列的第一条痛点：
    #     给 ORM 模型加一个 `Mapped[...]` 字段，老库里根本没有那一列，
    #     而表存在、索引齐、唯一约束齐，前面的检查全都放行 ⇒ 直到业务
    #     代码第一次 SELECT 才炸 `no such column`，那时已经跑在线上了。）
    for table in Base.metadata.sorted_tables:
        if table.name not in tables:
            continue  # 表都缺了，① 已经报过
        cols = {
            r[1]
            for r in (
                await conn.execute(text(f'PRAGMA table_info("{table.name}")'))
            ).all()
        }
        for col in table.columns:
            if col.name not in cols:
                problems.append(f"列不存在：{table.name}.{col.name}")

    # ② 索引（按名字）
    for idx_name, tbl in _expected_indexes():
        if idx_name not in index_names:
            problems.append(f"索引不存在：{idx_name}（表 {tbl}）")

    # ③ 唯一约束（按"有没有一个唯一索引正好覆盖这些列"）
    for cons_name, tbl, cols in _expected_unique_constraints():
        if tbl not in tables:
            continue  # 表都缺了，上面已经报过
        if not await _has_unique_index_on(conn, tbl, cols):
            problems.append(
                f"唯一约束不存在：{cons_name}（表 {tbl}，列 {', '.join(cols)}）"
            )

    # ④ CHECK 约束（名字出现在 CREATE TABLE 的 SQL 里）
    for cons_name, tbl in _expected_checks():
        sql = table_sql.get(tbl)
        if sql is None:
            continue
        if cons_name not in sql:
            problems.append(f"CHECK 约束不存在：{cons_name}（表 {tbl}）")

    # ⑤ 锚点：四个必须存在的名字必须在 metadata 里
    #
    # 它们的存在性已经在 ②/③ 被核对过（两个是 `Index`、两个是
    # `UniqueConstraint`）。这里防的是自检自己的失效模式：如果哪天有人把
    # 这四个对象从 models.py 里改名或删掉，②/③ 会**跟着**一起不检查它们 ——
    # 那时自检仍然"通过"，但它已经不管那件不变量了。
    known = {n for n, _ in _expected_indexes()} | {
        n for n, _, _ in _expected_unique_constraints()
    }
    for name in REQUIRED_NAMES:
        if name not in known:
            problems.append(
                f"自检锚点失效：{name} 不在 Base.metadata 里（被改名或删掉了？）"
            )
    return problems


async def _has_unique_index_on(
    conn: AsyncConnection, table: str, cols: tuple[str, ...]
) -> bool:
    """这张表上有没有一个**唯一**索引，列正好是 `cols`（顺序一致）。"""
    rows = (await conn.execute(text(f'PRAGMA index_list("{table}")'))).all()
    # PRAGMA index_list 的列：seq / name / unique / origin / partial
    for row in rows:
        idx_name, is_unique = row[1], row[2]
        if not is_unique:
            continue
        info = (await conn.execute(text(f'PRAGMA index_info("{idx_name}")'))).all()
        got = tuple(r[2] for r in info)
        if got == cols:
            return True
    return False


async def check_schema(conn: AsyncConnection) -> None:
    """自检的**启动形态**：有问题就 `SchemaError`（拒绝启动）。"""
    problems = await schema_problems(conn)
    if problems:
        raise SchemaError(
            "数据库 schema 与代码不匹配，拒绝启动：\n  - " + "\n  - ".join(problems)
        )


# ============================================================
# 迁移
# ============================================================


def _create_index_if_missing_sql(index) -> str:  # noqa: ANN001 — SQLAlchemy Index
    """从 `Index` 对象编译出 `CREATE [UNIQUE] INDEX IF NOT EXISTS ...`。

    为什么编译而不是手写 SQL：手写第二份 DDL 一定和 models.py 漂移，
    而漂移的那次不会报错（索引还在，只是少了个 `WHERE`，于是变成
    "同一会话永远只能有一条 Run"）。单源在 metadata。
    """
    ddl = str(CreateIndex(index).compile(dialect=_DIALECT)).strip()
    marker = "INDEX "
    head, _, tail = ddl.partition(marker)
    return f"{head}{marker}IF NOT EXISTS {tail}"


def _unique_constraint_index_sql(table: str, name: str, cols: tuple[str, ...]) -> str:
    """把 `UniqueConstraint` 表达成一个**具名唯一索引**。

    SQLite 的 `UNIQUE(...)` 约束在线表里落成 autoindex，名字不可控、事后也没法
    单独添加；而语义上它就是一个唯一索引。所以老库缺它时，补一个同名的
    唯一索引 —— 唯一性判定完全等价，也终于在 `sqlite_master` 里看得见。
    """
    col_list = ", ".join(f'"{c}"' for c in cols)
    return f'CREATE UNIQUE INDEX IF NOT EXISTS "{name}" ON "{table}" ({col_list})'


async def run_migrations(conn: AsyncConnection) -> int:
    """把库升到 `SCHEMA_VERSION`，返回**升级前**的版本号。

    ## 为什么要 `BEGIN IMMEDIATE`

    迁移是"读版本 → 判断该做什么 → 写 DDL → 抬版本号"。这中间被第二个
    进程插进来的话，两边都会跑一遍 DDL（`IF NOT EXISTS` 挡住大部分），
    但版本号与 DDL 的对应关系会出现歧义。所以第一条语句就是
    `BEGIN IMMEDIATE`（与 `txn.write_txn` 同一个原语）—— 在**读版本号
    之前**拿到 RESERVED 锁，双进程冷启动同一份老库时只有一个人跑迁移。

    ⚠️ 这句必须在 `user_version(conn)` **之前**发：`BEGIN DEFERRED` 下
    第一个 `SELECT` 不开写事务，读到的版本号到写 DDL 之间是过期快照
    （见 `txn.py` 开头那段实测）。

    `PRAGMA user_version` 的写入不受 SQLAlchemy 事务语义管理，所以仍要
    显式 `commit()`；所有非提交出口（早退、抛错）都必须 `rollback()` ——
    否则这条连接握着写锁不放，后面所有写请求等 `busy_timeout` 然后
    `database is locked`。
    """
    await conn.execute(BEGIN_IMMEDIATE)
    try:
        current = await user_version(conn)
        if current > SCHEMA_VERSION:
            raise SchemaError(
                f"数据库 schema 版本 {current} 比代码期望的 {SCHEMA_VERSION} 新 —— "
                "说明这份数据被更新版本写过。拒绝启动（而不是按旧代码去动它）。"
            )
        if current == SCHEMA_VERSION:
            await conn.rollback()  # 早退也放锁（见 docstring 最后一段）
            return current

        # ---- v0 → v1：把 create_all 补不上的索引/唯一约束补上 ----
        #
        # `create_all` 已经在前面跑过：缺的表已经建好了（它们的索引也一并建好）。
        # 这一步只管"表早就在、索引没有"的那种老库。
        for table in Base.metadata.sorted_tables:
            for idx in table.indexes:
                await conn.execute(text(_create_index_if_missing_sql(idx)))
        for cons_name, tbl, cols in _expected_unique_constraints():
            await conn.execute(text(_unique_constraint_index_sql(tbl, cons_name, cols)))

        await conn.execute(text(f"PRAGMA user_version = {int(SCHEMA_VERSION)}"))
        await conn.commit()
        return current
    except BaseException:
        await conn.rollback()  # 抛错也要放锁（含 SchemaError 与 DDL 失败）
        raise


async def user_version(conn: AsyncConnection) -> int:
    return int((await conn.execute(text("PRAGMA user_version"))).scalar_one())


async def ensure_schema(engine) -> None:  # noqa: ANN001 — AsyncEngine
    """**唯一入口**：建表 → 迁移 → 自检。任何一步不过就抛，不降级。

    三步各自一条连接：因为 `run_migrations` 里要**自己 commit**
    （`PRAGMA user_version` 的写入不在 SQLAlchemy 的事务语义里），
    而在 `engine.begin()` 的上下文里 commit 会直接
    `InvalidRequestError: Can't operate on closed transaction inside
    context manager`（实测）。
    """
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with engine.connect() as conn:
        await run_migrations(conn)
    async with engine.connect() as conn:
        await check_schema(conn)


__all__ = [
    "SCHEMA_VERSION",
    "REQUIRED_NAMES",
    "SchemaError",
    "ensure_schema",
    "run_migrations",
    "check_schema",
    "schema_problems",
    "user_version",
]
