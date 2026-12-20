"""lifespan / 关停清理的测试。

## 为什么不用 `engine.pool.checkedout() == 0`

`v2/regress.sh` 里已经把这条钉在耻辱柱上：

    而我为它写的 `assert engine.pool.checkedout() == 0` 放在
    dispose() **之后**（dispose 会重建空池），所以恒真。
    **用精致的文字说服自己屏蔽一个低级 bug，比 bug 本身更坏。**

而且文件库 SQLite 走默认池，`checkedout()` 根本测不到泄漏。
所以这里的判据全部换成**能观察到的行为**：

  1. 启动前预插幽灵行 → 进 lifespan 后变 interrupted
  2. 关闭时存在活跃 Run → 退 lifespan 后变 interrupted
  3. 连接线程归零（复用 regress.sh 的独立计数思路）
"""

from __future__ import annotations

import contextlib
import threading
from typing import AsyncIterator

from sqlalchemy import select

from coach.api import AppState, build_state
from coach.main import build_app
from coach.models import Run


@contextlib.asynccontextmanager
async def _running_app(state: AppState) -> AsyncIterator[object]:
    """进入并退出 app 的 lifespan，返回 app。"""
    app = build_app(state)
    async with app.router.lifespan_context(app):
        yield app


async def test_ghost_run_converged_on_startup(tmp_path):
    """启动前预插 status='running' 的幽灵行 → lifespan 启动后必须变 interrupted。

    这是 recover_interrupted 的核心承诺：一个 kill -9 不能让会话永久瘫痪。
    """
    db = str(tmp_path / "ghost.db")
    state = await build_state(db)

    # 造幽灵行：直接建一个 Run，不通过 RunManager（模拟进程已死）
    async with state.maker() as s:
        from coach.models import Session, now_iso

        s.add(Session(id="sess-ghost", user_id="owner", title="幽灵", created_at=now_iso(), updated_at=now_iso()))
        await s.commit()

    # ⚠️ 必须分两次提交：Run 有 FK 指向 sessions，
    #    同一次 flush 里 SQLAlchemy 不保证先插 Session。
    async with state.maker() as s:
        from coach.models import now_iso as _now

        s.add(
            Run(
                id="run-ghost",
                session_id="sess-ghost",
                status="running",
                created_at=_now(),
            )
        )
        await s.commit()

    async with _running_app(state):
        # 进 lifespan 之后，幽灵行应该已被收敛
        async with state.maker() as s:
            ghost = (await s.execute(select(Run).where(Run.id == "run-ghost"))).scalar_one()
        assert ghost.status == "interrupted", (
            f"幽灵行没被收敛，仍是 {ghost.status} —— "
            "该会话会被单活索引永久挡住，无法创建新 Run"
        )
        assert ghost.finish_reason == "server_restart"

    await state.engine.dispose()


async def test_active_run_converged_on_shutdown(tmp_path):
    """关闭时有活跃 Run → 退出 lifespan 后必须变 interrupted。

    注意：这里测的**不是** recover_interrupted（那是启动路径），
    而是 shutdown 路径。原代码在 build_app 的 lifespan 里
    `yield` 后面什么都没有 —— 关闭等于没做任何清理。
    """
    db = str(tmp_path / "shutdown.db")
    state = await build_state(db)

    app = build_app(state)
    async with app.router.lifespan_context(app):
        # 在 lifespan 内部建一个活跃 Run
        async with state.maker() as s:
            from coach.models import Session, now_iso

            s.add(Session(id="sess-live", user_id="owner", title="活跃", created_at=now_iso(), updated_at=now_iso()))
            await s.commit()
        handle = await state.manager.create_run("sess-live", "做点事")
        run_id = handle.run_id

        async with state.maker() as s:
            assert (await s.execute(select(Run).where(Run.id == run_id))).scalar_one().status == "running"

    # 退出 lifespan 之后
    async with state.maker() as s:
        after = (await s.execute(select(Run).where(Run.id == run_id))).scalar_one()
    assert after.status == "interrupted", (
        f"关闭后活跃 Run 仍是 {after.status} —— "
        "shutdown 钩子没做清理，重启后 recover 能救，但当前进程的会话被永久锁住"
    )
    assert after.finish_reason == "server_shutdown"

    await state.engine.dispose()


async def test_no_connection_thread_leak_after_lifespan(tmp_path):
    """完整走一遍 lifespan 后，aiosqlite 连接线程必须归零。

    ## ⚠️ 这条测试曾经是假绿的

    原版在循环末尾写了 `await state.engine.dispose()` —— **测试自己
    调了 dispose**。于是不管 `main.py:lifespan` 里那句 `engine.dispose()`
    删没删，线程都会归零，测试永远绿。

    实测：把 lifespan 里的 `await state.engine.dispose()` 注释掉，
    原版照样全绿。这条测试测的是「pytest 会不会自己清理」，
    不是「lifespan 会不会清理」。

    现在把 dispose **交给 lifespan**（`_running_app` 的 async with 退出时
    走真实 lifespan 路径），测试自己一句都不调。

    ⚠️ 变异反证：注释掉 `main.py` 里的 `engine.dispose()`
       → 本测试红（线程累积）。

    ## 为什么不量 checkedout()
    `checkedout()` 在 dispose 之后恒为 0（空池），那是恒真的。
    量真实线程数：aiosqlite 每条连接起一个 `_connection_worker` 线程。
    """
    before = _aiosqlite_threads()

    for i in range(3):
        db = str(tmp_path / f"leak{i}.db")
        state = await build_state(db)
        # ⚠️ 不在这里 dispose —— 交给 lifespan 的收尾路径。
        async with _running_app(state):
            async with state.maker() as s:
                from coach.models import Session, now_iso

                s.add(
                    Session(
                        id=f"sess-{i}", user_id="owner", title="x", created_at=now_iso(), updated_at=now_iso()
                    )
                )
                await s.commit()
            await state.manager.create_run(f"sess-{i}", "任务")

    # 给线程收尾一点时间
    import asyncio

    await asyncio.sleep(0.1)
    after = _aiosqlite_threads()

    assert after <= before, (
        f"连接线程泄漏：before={before} after={after}。\n"
        "  每个 build_state 起一条连接，lifespan 没调用 engine.dispose() "
        "就应该在此处暴露 —— 长跑进程会累积线程直到耗尽。"
    )


def _aiosqlite_threads() -> int:
    return sum(
        1
        for t in threading.enumerate()
        if t.name and "connection_worker" in t.name and t.is_alive()
    )
