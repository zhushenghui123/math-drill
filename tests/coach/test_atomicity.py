"""P0-1 / P0-2：「先查后写」与「多步建 Run」的原子性。

这个文件里的两条测试都有一个共同点：**靠普通 gather 是测不出来的**。
竞态窗口是微秒级的，而"窗口里发生了什么"却可以精确构造 ——
所以这里用**可控的暂停点**（`_PausingMaker`）把窗口撑开：

    · `test_delete_session_and_create_run_never_both_succeed`
      —— 卡在 `delete_session` 的 DELETE 之前，让 create_run 进来抢。
    · `test_create_run_failure_leaves_no_ghost_run`
      —— 在建 Run 的同一个事务里注入异常，看磁盘上剩什么。

实测：把 `delete_session` 的 `write_txn` 换回普通 `state.maker()`
（deferred 事务）之后，第一条测试会转红 —— create_run 抢到了 202，
而 delete_session 要么 500（快照过期 `database is locked`）、
要么直接把那个正在跑的 Run 级联删掉。两种都是它要防的事。
"""

from __future__ import annotations

import asyncio

import httpx
import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from coach import run_manager as run_manager_mod
from coach.api import build_state, create_app
from coach.models import ACTIVE_STATUSES, Message, Run, Session


# ============================================================
# 夹具：内存内的 app（要能包 maker，所以不能走真 uvicorn 子进程）
# ============================================================


async def _noop_background(_manager, _handle, _body):  # noqa: ANN001, ANN003
    """替身：**不跑 run_loop**。

    ⚠️ 这个文件测的是"HTTP 端点 + 事务"的原子性，不是 agent 循环。
    让 `create_run` 真的起一个 `run_loop` 后台协程会带来两个麻烦：

      1. 它要去打上游（默认地址 `http://upstream.invalid`，连不上 ⇒ 挂在
         connect 超时上），期间一直占着 DB 连接 ⇒ 测试结束 dispose 引擎时
         清理不干净（实测：**后面无关的用例集体报"连接线程泄漏"**）；
      2. 它会在库里写 turn_started / attempt / run_finished —— 于是
         "库里应该只有一条 user 消息"这类断言变成跟时序赛跑。

    换成立刻返回的空协程之后：Run 行、user 消息、run_started 事件照常
    落库（那才是被测的东西），只是没有 agent 在跑。
    """
    return None


@pytest.fixture
async def app_env(tmp_path, monkeypatch):
    from coach import api as api_mod

    monkeypatch.setattr(api_mod, "run_in_background", _noop_background)
    state = await build_state(str(tmp_path / "atomic.db"))
    app = create_app(state)
    # raise_app_exceptions=False：注入的异常要变成 500 响应，而不是抛进测试
    # （默认 True 会让测试看到异常本身 —— 那就测不到"HTTP 层 500 + 库里干净"了）
    client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://test",
    )
    try:
        yield {"state": state, "app": app, "client": client}
    finally:
        await client.aclose()
        await state.http_client.aclose()
        if state.engine is not None:
            await state.engine.dispose()
        # ⚠️ 等引擎的 aiosqlite 连接线程真的退出。
        #
        # dispose 只是把它们标记为收尾，线程的退出是**异步**的；而下一个
        # 用到 `ActiveRunBuffer` 夹具的测试会在自己 teardown 时数线程
        # （`test_loop.py` 里那条"泄漏就红"的断言）。不等的话，本文件的
        # 收尾线程会算到**别人的**头上 —— 实测表现为一堆无关用例集体报
        # "连接线程泄漏"，而产品代码其实没问题。
        import threading

        for _ in range(40):
            await asyncio.sleep(0.05)
            if not any(
                t.is_alive() and "connection_worker" in t.name
                for t in threading.enumerate()
            ):
                break


class _Ctl:
    """暂停控制：命中 predicates 的语句执行**之前**停下来等放行。"""

    def __init__(self, predicate) -> None:  # noqa: ANN001
        self.predicate = predicate
        self.paused = asyncio.Event()
        self.resume = asyncio.Event()


class _PausingSession:
    """转发一切到真 session，只在 `execute` 上插一个暂停点。"""

    def __init__(self, inner: AsyncSession, ctl: _Ctl) -> None:
        self._inner = inner
        self._ctl = ctl

    def __getattr__(self, name):  # noqa: ANN001
        return getattr(self._inner, name)

    async def execute(self, statement, *args, **kwargs):  # noqa: ANN001, ANN002
        if self._ctl.predicate(str(statement)):
            self._ctl.paused.set()
            await self._ctl.resume.wait()
        return await self._inner.execute(statement, *args, **kwargs)


class _PausingCtx:
    def __init__(self, cm, ctl: _Ctl) -> None:  # noqa: ANN001
        self._cm = cm
        self._ctl = ctl

    async def __aenter__(self):
        inner = await self._cm.__aenter__()
        return _PausingSession(inner, self._ctl)

    async def __aexit__(self, *exc):  # noqa: ANN002
        return await self._cm.__aexit__(*exc)


class _PausingMaker:
    def __init__(self, maker, ctl: _Ctl) -> None:  # noqa: ANN001
        self._maker = maker
        self._ctl = ctl

    def __call__(self):
        return _PausingCtx(self._maker(), self._ctl)


async def _new_session(client: httpx.AsyncClient) -> str:
    r = await client.post("/api/sessions", json={"title": "t"})
    assert r.status_code == 200, r.text
    return r.json()["id"]


async def _counts(state) -> dict[str, int]:  # noqa: ANN001
    async with state.maker() as s:
        return {
            "runs": (
                await s.execute(select(func.count()).select_from(Run))
            ).scalar_one(),
            "messages": (
                await s.execute(select(func.count()).select_from(Message))
            ).scalar_one(),
            "active_runs": (
                await s.execute(
                    select(func.count())
                    .select_from(Run)
                    .where(Run.status.in_(ACTIVE_STATUSES))
                )
            ).scalar_one(),
            "sessions": (
                await s.execute(select(func.count()).select_from(Session))
            ).scalar_one(),
        }


# ============================================================
# P0-1：delete_session 的 TOCTOU
# ============================================================


async def test_delete_session_and_create_run_never_both_succeed(app_env):
    """删会话与建 Run 并发：**只能有一个成**，绝不允许"删成功 + Run 还在"。

    确定性的窗口构造：把 `state.maker` 包成一个"执行 DELETE 之前先停一下"的
    代理。于是 delete_session 走完"查会话 → 查活跃 Run（没有）"之后停住，
    这时 create_run 才被放进来 —— 它必须**拿不到写锁**（`BEGIN IMMEDIATE`
    挡着），等 delete 提交之后才发现会话没了 → 404。

    没有 `BEGIN IMMEDIATE` 时（把 delete_session 换回普通事务），
    create_run 会拿到 202 并提交，随后 delete 的 DELETE 在过期快照上升级写锁
    ⇒ `OperationalError: database is locked`（500），或者更糟：级联把那个
    正在跑的 Run 一起删掉，而它的 run_loop 协程还在跑。
    """
    state = app_env["state"]
    client = app_env["client"]

    sid = await _new_session(client)

    ctl = _Ctl(lambda stmt: stmt.strip().upper().startswith("DELETE"))
    state.maker = _PausingMaker(state.maker, ctl)

    delete_task = asyncio.create_task(client.delete(f"/api/sessions/{sid}"))
    await asyncio.wait_for(ctl.paused.wait(), timeout=5)

    # create_run 现在进来：它必须被写锁挡住（不是"抢先成功"）
    create_task = asyncio.create_task(
        client.post(f"/api/sessions/{sid}/runs", json={"text": "hi"})
    )
    await asyncio.sleep(0.2)
    assert not create_task.done(), (
        "create_run 在 delete_session 还握着写锁时就完成了 —— "
        "说明那个临界区没有独占（BEGIN IMMEDIATE 没生效）"
    )

    ctl.resume.set()
    delete_resp, create_resp = await asyncio.gather(delete_task, create_task)

    assert delete_resp.status_code == 204, delete_resp.text
    assert create_resp.status_code == 404, (
        f"会话已被删除，create_run 必须是 404，实际 {create_resp.status_code} "
        f"{create_resp.text}"
    )

    c = await _counts(state)
    assert c["active_runs"] == 0, f"删完之后库里还留着活跃 Run：{c}"


async def test_delete_session_with_active_run_still_409(app_env):
    """反向控制：有活跃 Run 时删除仍然 409（原子化不能把这个行为弄丢）。"""
    state = app_env["state"]
    client = app_env["client"]

    sid = await _new_session(client)
    # 直接用 manager 建 Run（不启动 run_loop，避免真的去打上游）
    handle = await state.manager.create_run(sid, "hi")

    r = await client.delete(f"/api/sessions/{sid}")
    assert r.status_code == 409, r.text
    assert handle.run_id in r.text or r.json().get("active_run_id") == handle.run_id

    # 收尾，别让后台任务影响到后续测试
    await state.manager.finish(handle.run_id, "cancelled", "test_cleanup")


# ============================================================
# P0-2：create_run 必须是一笔事务
# ============================================================


async def test_create_run_failure_leaves_no_ghost_run(app_env, monkeypatch):
    """建 Run 的中途失败（写消息那一步炸）→ 磁盘与内存**都不许留痕**。

    这正是 P0-2 说的那个洞：老实现里 `INSERT Run` 是一个已经提交的
    独立事务，随后任何一步抛异常都会留下 `status='running'` 的幽灵行，
    而单活部分唯一索引据此把会话**永久锁死**（下一次 create_run 一律 409），
    直到进程重启。

    判据四条，一条都不能少：
      ① 库里没有 Run；
      ② 库里没有 Message（悬空的提问也不行）；
      ③ 内存 `_active` / `_by_session` 干净；
      ④ **紧接着同一会话再 create_run 能成功**（没有被索引锁死）。
    """
    state = app_env["state"]
    client = app_env["client"]

    sid = await _new_session(client)

    async def boom(*args, **kwargs):  # noqa: ANN002, ANN003
        raise RuntimeError("注入失败：写 user 消息这一步炸了")

    real_append = run_manager_mod.append_message_in
    monkeypatch.setattr(run_manager_mod, "append_message_in", boom)

    r = await client.post(f"/api/sessions/{sid}/runs", json={"text": "hi"})
    assert r.status_code == 500, r.text

    c = await _counts(state)
    assert c["runs"] == 0, f"留下了幽灵 Run：{c}"
    assert c["messages"] == 0, f"留下了悬空的 user 消息：{c}"
    assert state.manager.active_count == 0, state.manager._active
    assert state.manager.active_run_id(sid) is None

    # ④ 同一会话紧接着再建 —— 必须成功（没有被唯一索引锁死）
    #
    # ⚠️ 只还原**自己**那一处补丁。用 `monkeypatch.undo()` 会把整个
    #    monkeypatch 会话的补丁全撤掉 —— 包括夹具里那个"不跑 run_loop"
    #    的替身，于是 create_run 会真的起一个后台协程去打
    #    `http://upstream.invalid`，它挂到超时才收尾、一直占着 DB 连接，
    #    泄漏的 aiosqlite 线程被**下一个测试**数到头上（实测：一堆无关
    #    用例集体报"连接线程泄漏"）。
    run_manager_mod.append_message_in = real_append
    r2 = await client.post(f"/api/sessions/{sid}/runs", json={"text": "hi again"})
    assert r2.status_code == 202, f"会话被幽灵行锁死了：{r2.status_code} {r2.text}"

    await state.manager.finish(r2.json()["run_id"], "cancelled", "test_cleanup")


async def test_create_run_failure_on_run_started_event_leaves_nothing(app_env, monkeypatch):
    """`run_started` 事件写失败 → 同样什么都不许留。

    这一条覆盖的是老实现的**第 4 个独立事务**：即使前三步都成了，
    最后写事件失败也会留下一条"有 Run、有消息、没有 run_started 事件"的
    半成品 —— 前端拿到 run_id 去订阅事件流，会收到一条空流。
    """
    state = app_env["state"]
    client = app_env["client"]

    sid = await _new_session(client)

    async def boom(*args, **kwargs):  # noqa: ANN002, ANN003
        raise RuntimeError("注入失败：run_started 写不进去")

    real_append_in = state.log.append_in
    monkeypatch.setattr(state.log, "append_in", boom)

    r = await client.post(f"/api/sessions/{sid}/runs", json={"text": "hi"})
    assert r.status_code == 500, r.text

    c = await _counts(state)
    assert c["runs"] == 0 and c["messages"] == 0, f"半成品留在了库里：{c}"
    assert state.manager.active_count == 0
    assert state.manager.active_run_id(sid) is None

    state.log.append_in = real_append_in  # 只还原自己那一处（理由同上）
    r2 = await client.post(f"/api/sessions/{sid}/runs", json={"text": "again"})
    assert r2.status_code == 202, r2.text
    await state.manager.finish(r2.json()["run_id"], "cancelled", "test_cleanup")


async def test_create_run_writes_user_message_and_run_started(app_env):
    """反向控制：成功路径下 Run / Message / run_started(seq=1) 都在，且是同一笔。"""
    state = app_env["state"]
    client = app_env["client"]

    sid = await _new_session(client)
    r = await client.post(f"/api/sessions/{sid}/runs", json={"text": "你好"})
    assert r.status_code == 202, r.text
    rid = r.json()["run_id"]

    from coach.models import RunEvent

    async with state.maker() as s:
        msgs = (await s.execute(select(Message))).scalars().all()
        evs = (await s.execute(select(RunEvent).where(RunEvent.run_id == rid))).scalars().all()
        run = (await s.execute(select(Run).where(Run.id == rid))).scalar_one()

    assert len(msgs) == 1 and msgs[0].role == "user"
    assert run.user_message_id == msgs[0].id
    assert [(e.seq, e.type) for e in evs] == [(1, "run_started")], evs

    await state.manager.finish(rid, "cancelled", "test_cleanup")
