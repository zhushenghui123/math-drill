"""写事务原语：**`BEGIN IMMEDIATE`**。

## 为什么需要它（实测，不是设计偏好）

SQLite 默认的事务模式是 `BEGIN DEFERRED`：第一条 `SELECT` **不开写事务**，
只拿一个读快照。于是"先查后写"的临界区在中间是不设防的：

    t1  连接 A: SELECT ...  （没拿到写锁，快照 = 现在）
    t2  连接 B: BEGIN; INSERT ...; COMMIT;   ← 插进来了
    t3  连接 A: DELETE ...  ← 在过期快照上升级写锁

`sqlite+aiosqlite` 下 `t3` 的结果不是"等一下就好了" —— 快照一旦过期就
`SQLITE_BUSY_SNAPSHOT`，**`busy_timeout` 对这种情况不生效**，直接
`OperationalError: database is locked`。本项目实测（`/tmp` 文件库）：

    BEGIN IMMEDIATE 被占住时，另一条连接的 BEGIN IMMEDIATE 等 5.01s 后报 locked
    （也就是 busy_timeout 确实生效，是"等不到才报"，不是"立刻就报"）

## 它买到了什么

1. **临界区真的串行**：`BEGIN IMMEDIATE` 在事务一开始就拿 RESERVED 锁，
   两条写事务不可能交错 —— "先查后写"的判断在拿到锁之后才是可信的。
2. **`SELECT MAX(seq) + 1` 变成原子的**（`events.py` 的 seq 分配）。
   这也是 `EventLog._cursor` 内存游标被删掉的前提：以前靠"游标热了就不查库"
   省那一次 `SELECT`，代价是冷热两套行为不一样；现在写事务串行，
   `MAX(seq)+1` 在事务内直接查库就是唯一真相。
3. **seq 撞车重试循环可以删掉**：那三处 `for _ in range(_SEQ_COLLISION_RETRIES)`
   存在的唯一理由是"游标落后 → 算出重号"，游标没了，理由也没了。

## ⚠️ 使用约束

`write_txn()` 的第一个语句就是 `BEGIN IMMEDIATE`，因此：

- **不能**在这个 session 上已经执行过语句之后再进入（SQLAlchemy 的 autobegin
  会先发一条隐式 BEGIN，再发一条 `BEGIN IMMEDIATE` 就是
  `cannot start a transaction within a transaction`）。
- 提交/回滚由调用方负责（`await s.commit()`）；不提交就退出 = 回滚。
- 它是**写**事务：只读路径不要用它。`BEGIN IMMEDIATE` 会挡住别人的写，
  拿它跑一个慢查询等于把整个库的写口堵住。
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

# 单独一个 TextClause 对象：每次都新建 `text(...)` 会让 SQLAlchemy 的
# 语句缓存命中率归零，而且读代码时看不出这三处发的是同一句。
BEGIN_IMMEDIATE = text("BEGIN IMMEDIATE")


@asynccontextmanager
async def write_txn(
    maker: async_sessionmaker[AsyncSession],
) -> AsyncIterator[AsyncSession]:
    """开一个 `BEGIN IMMEDIATE` 写事务。

    用法：

        async with write_txn(state.maker) as s:
            ...
            await s.commit()

    退出时不 commit = 回滚（`AsyncSession.__aexit__` 会 rollback）。
    """
    async with maker() as s:
        await s.execute(BEGIN_IMMEDIATE)
        yield s


__all__ = ["write_txn", "BEGIN_IMMEDIATE"]
