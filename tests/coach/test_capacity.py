"""并发舱壁（ADR-068）—— 「把账号发给 10 个同学」之前的生死线。

三条独立的闸，判据都是**行为**（并发下的真实观感），不是"代码里写了 semaphore"：

1. **SymPy 验算**：同时最多 `V2_SYMPY_MAX_CONCURRENCY`（默认 3）个子进程，
   排不上的在 `V2_SYMPY_QUEUE_TIMEOUT` 后**快速失败**（不是硬等）。
   为什么：每个子进程 `setrlimit` 512MB，10 个人各来一发就是 5G —— 那台 3.7G 的机器
   会先杀掉同机的 CouchDB / Casdoor，表现是"整个站挂了"而不是"教练慢了一点"。
2. **Run 准入**：全局 `V2_MAX_CONCURRENT_RUNS`（12）+ 每用户 `V2_MAX_RUNS_PER_USER`（2），
   超限 **429**（不是 409 —— 客户端该退避而不是去看那一条）。
   被拒的请求**不许在库里留 `running` 幽灵**（单活唯一索引会把它当锁）。
3. **原告订单**：没配自己的 key 的普通用户点了发送，400 必须发生在**任何一行写入之前**。
   （旧顺序 `create_run` → `_upstream_for_actor` 会把会话永久锁成 409。）
"""

from __future__ import annotations

import asyncio
import textwrap
from pathlib import Path

import httpx
import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from coach.api import AppState, create_app
from coach.auth import ProxyPolicy
from coach.events import ActiveRunBuffer, EventBus, EventLog
from coach.models import Base, Run, Session, install_pragmas, new_id, now_iso
from coach.run_manager import (
    RunCapacityError,
    RunManager,
)
from coach.sympy_tool import SympyBusy, run_worker_job


# ============================================================
# 1. SymPy 并发闸
# ============================================================

_SLOW_WORKER = textwrap.dedent(
    """
    import json, sys, time
    json.loads(sys.stdin.readline() or "{}")
    time.sleep(0.4)
    print(json.dumps({"ok": True, "lines": ["1"]}))
    """
)


def _slow_worker(tmp_path: Path) -> Path:
    p = tmp_path / "slow_worker.py"
    p.write_text(_SLOW_WORKER, encoding="utf-8")
    return p


async def test_sympy_gate_caps_parallel_subprocesses_and_fails_fast(tmp_path):
    """6 个并发验算 + 闸=2 + 排队 0.05s ⇒ 最多 2 个在跑，其余迅速 `SympyBusy`。"""
    gate = asyncio.Semaphore(2)
    worker = _slow_worker(tmp_path)
    payload = {"op": "simplify", "args": {"expr": "x"}}

    tasks = [
        asyncio.create_task(
            run_worker_job(
                payload,
                timeout=10.0,
                worker_path=worker,
                gate=gate,
                queue_timeout_override=0.05,
            )
        )
        for _ in range(6)
    ]
    results = await asyncio.gather(*tasks, return_exceptions=True)

    busy = [r for r in results if isinstance(r, SympyBusy)]
    ok = [r for r in results if isinstance(r, dict)]
    assert len(ok) == 2, f"闸是 2，却有 {len(ok)} 个真跑起来了：{results}"
    assert len(busy) == 4, f"排不上的应当快速失败（SympyBusy），实际：{results}"
    # 名额必须还回来（漏一格就永久少一格，直到重启进程）
    assert gate._value == 2, "信号量没归还干净"
    for _ in range(2):
        await asyncio.wait_for(gate.acquire(), timeout=0.1)
    with pytest.raises((TimeoutError, asyncio.TimeoutError)):
        await asyncio.wait_for(gate.acquire(), timeout=0.05)


async def test_sympy_busy_is_a_tool_error_that_reports_as_not_ok(monkeypatch):
    """排队超时走 `SympyToolError` 家族 ⇒ `make_math_verify` 回一句人话、`ok=False`。"""
    from coach.sympy_tool import MathVerifyArgs, make_math_verify

    gate = asyncio.Semaphore(1)
    await gate.acquire()                       # 先把唯一的名额占死
    _spec, impl = make_math_verify()

    orig = run_worker_job

    async def _busy(payload, **kw):           # noqa: ANN001, ANN003
        return await orig(payload, queue_timeout_override=0.02, gate=gate, **kw)

    monkeypatch.setattr("coach.sympy_tool.run_worker_job", _busy)
    try:
        r = await impl(MathVerifyArgs(op="simplify", expr="x + 1 - 1"))
    finally:
        gate.release()

    assert r.ok is False
    assert "队列繁忙" in r.content


def test_sympy_env_values_are_fail_closed(monkeypatch):
    from coach.sympy_tool import max_concurrency, queue_timeout

    monkeypatch.delenv("V2_SYMPY_MAX_CONCURRENCY", raising=False)
    monkeypatch.delenv("V2_SYMPY_QUEUE_TIMEOUT", raising=False)
    assert max_concurrency() == 3
    assert queue_timeout() == 10.0

    monkeypatch.setenv("V2_SYMPY_MAX_CONCURRENCY", "1O")     # 字母 O —— 静默回落就是假绿
    with pytest.raises(ValueError):
        max_concurrency()
    monkeypatch.setenv("V2_SYMPY_MAX_CONCURRENCY", "0")
    with pytest.raises(ValueError):
        max_concurrency()
    monkeypatch.setenv("V2_SYMPY_MAX_CONCURRENCY", "99")
    with pytest.raises(ValueError):
        max_concurrency()

    monkeypatch.setenv("V2_SYMPY_QUEUE_TIMEOUT", "-1")
    with pytest.raises(ValueError):
        queue_timeout()
    monkeypatch.setenv("V2_SYMPY_QUEUE_TIMEOUT", "abc")
    with pytest.raises(ValueError):
        queue_timeout()


# ============================================================
# 2. RunManager 并发准入
# ============================================================


@pytest.fixture
async def rmenv(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'cap.db'}")
    install_pragmas(engine)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    bus = EventBus()
    log = EventLog(maker, bus)
    buf = ActiveRunBuffer()
    mgr = RunManager(maker, bus, log, buf, max_concurrent_runs=3, max_runs_per_user=2)

    sids: dict[str, str] = {}
    async with maker() as s:
        for name in ("u1-a", "u1-b", "u1-c", "u2-a", "u2-b"):
            sid = new_id("sess")
            s.add(Session(id=sid, user_id=name.split("-")[0], title=name,
                          created_at=now_iso(), updated_at=now_iso()))
            sids[name] = sid
        await s.commit()
    try:
        yield {"maker": maker, "mgr": mgr, "sids": sids}
    finally:
        await engine.dispose()


async def _running_runs(env) -> int:
    async with env["maker"]() as s:
        return int(
            (await s.execute(select(func.count()).select_from(Run).where(Run.status == "running")))
            .scalar_one()
        )


async def test_per_user_capacity_is_429_and_releases_on_finish(rmenv):
    mgr, sids = rmenv["mgr"], rmenv["sids"]
    h1 = await mgr.create_run(sids["u1-a"], "第一题", user_id="u1")
    h2 = await mgr.create_run(sids["u1-b"], "第二题", user_id="u1")

    with pytest.raises(RunCapacityError) as ei:
        await mgr.create_run(sids["u1-c"], "第三题", user_id="u1")
    assert ei.value.scope == "user"
    assert "上限 2" in str(ei.value)
    # ★ 被拒的请求不许在库里留 running 幽灵（那会把这个会话永久锁成 409）
    assert await _running_runs(rmenv) == 2

    await mgr.finish(h1.run_id, "completed", "done")
    h3 = await mgr.create_run(sids["u1-c"], "第三题", user_id="u1")
    assert h3.run_id
    assert mgr.active_count_of("u1") == 2
    for h in (h2, h3):
        await mgr.finish(h.run_id, "completed", "done")


async def test_global_capacity_is_429_and_counts_every_user(rmenv):
    mgr, sids = rmenv["mgr"], rmenv["sids"]
    hs = [
        await mgr.create_run(sids["u1-a"], "a", user_id="u1"),
        await mgr.create_run(sids["u2-a"], "b", user_id="u2"),
        await mgr.create_run(sids["u2-b"], "c", user_id="u2"),
    ]
    with pytest.raises(RunCapacityError) as ei:
        await mgr.create_run(sids["u1-b"], "d", user_id="u1")
    assert ei.value.scope == "global"
    assert await _running_runs(rmenv) == 3
    for h in hs:
        await mgr.finish(h.run_id, "completed", "done")
    assert mgr.active_count == 0


async def test_same_tick_burst_cannot_pierce_the_per_user_cap(rmenv):
    """★ 同一事件循环 tick 里的 6 个请求，**严格只有 2 个**能过（ADR-070 修掉的竞态）。

    这就是独立验收逐行读出来的那个 BUG：判定读 `_active`，而 `_active[run_id]` 要等
    `write_txn` commit（里面有 `await`）之后才写 ⇒ 6 个请求在**第一个 await 之前**
    全都读到 `mine = 0`，全部过闸，上限 2 被击穿成 6 个并发 Run。

    判据是"`gather` 同时发 6 个，只有 2 个拿到 run_id"，而不是"代码里加了锁"。
    """
    mgr = rmenv["mgr"]
    sids = [rmenv["sids"][k] for k in ("u1-a", "u1-b", "u1-c")]
    # 再造三个会话给同一个用户（原夹具的 u1 只有三个会话，这里补到六个）
    async with rmenv["maker"]() as s:
        for i in range(3):
            sid = new_id("sess")
            s.add(Session(id=sid, user_id="u1", title=f"extra-{i}",
                          created_at=now_iso(), updated_at=now_iso()))
            sids.append(sid)
        await s.commit()

    results = await asyncio.gather(
        *[mgr.create_run(sid, f"突发{i}", user_id="u1") for i, sid in enumerate(sids)],
        return_exceptions=True,
    )
    ok = [r for r in results if not isinstance(r, BaseException)]
    rejected = [r for r in results if isinstance(r, RunCapacityError)]
    assert len(ok) == 2, f"上限是 2，却有 {len(ok)} 个过闸：{results}"
    assert len(rejected) == 4, f"应当有 4 个 429，实际：{results}"
    assert mgr._pending_global == 0, "预占名额漏还了（那个用户会永久少一格）"
    assert mgr._pending_by_user == {}, f"每用户预占泄漏：{mgr._pending_by_user}"
    assert mgr._pending_sessions == {}, f"会话预占泄漏：{mgr._pending_sessions}"
    assert mgr.active_count_of("u1") == 2

    # 还回去之后要能继续用：结束一个即可再开一个
    await mgr.finish(ok[0].run_id, "completed", "done")
    h = await mgr.create_run(sids[-1], "恢复后", user_id="u1")
    assert h.run_id
    for x in (ok[1], h):
        await mgr.finish(x.run_id, "completed", "done")


async def test_same_tick_burst_cannot_pierce_the_global_cap(rmenv):
    """多用户同 tick 突发：全局 3 个名额也要**严格**守住（预占对全局同样生效）。"""
    mgr = rmenv["mgr"]
    sids = [rmenv["sids"][k] for k in ("u1-a", "u2-a", "u2-b", "u1-b")]
    results = await asyncio.gather(
        *[mgr.create_run(sid, f"g{i}", user_id=f"u{i}") for i, sid in enumerate(sids)],
        return_exceptions=True,
    )
    ok = [r for r in results if not isinstance(r, BaseException)]
    assert len(ok) == 3, f"全局上限 3（夹具值），实际过闸 {len(ok)}：{results}"
    assert mgr._pending_global == 0
    for x in ok:
        await mgr.finish(x.run_id, "completed", "done")


async def test_session_conflict_wins_over_capacity(rmenv):
    """409 排在 429 前面：客户端该"去看那一条"，不是"退避"。"""
    from coach.run_manager import RunConflictError

    mgr, sids = rmenv["mgr"], rmenv["sids"]
    await mgr.create_run(sids["u1-a"], "a", user_id="u1")
    await mgr.create_run(sids["u1-b"], "b", user_id="u1")
    with pytest.raises(RunConflictError) as ei:
        await mgr.create_run(sids["u1-a"], "a again", user_id="u1")
    assert ei.value.active_run_id


def test_run_limits_are_fail_closed(monkeypatch):
    from coach.run_manager import _env_limit, DEFAULT_MAX_CONCURRENT_RUNS

    monkeypatch.delenv("V2_MAX_CONCURRENT_RUNS", raising=False)
    assert _env_limit("V2_MAX_CONCURRENT_RUNS", DEFAULT_MAX_CONCURRENT_RUNS) == 12
    monkeypatch.setenv("V2_MAX_CONCURRENT_RUNS", "1O")
    with pytest.raises(ValueError):
        _env_limit("V2_MAX_CONCURRENT_RUNS", 12)
    monkeypatch.setenv("V2_MAX_CONCURRENT_RUNS", "0")
    with pytest.raises(ValueError):
        _env_limit("V2_MAX_CONCURRENT_RUNS", 12)


# ============================================================
# 3. 「没配 key 的 400」不许留下半截 Run（原告订单）
# ============================================================


@pytest.fixture
async def keyless_state(tmp_path):
    """一个**配了实例 key** 的 AppState：普通用户（非管理员）没填自己的 key ⇒ 400。"""
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'kl.db'}")
    install_pragmas(engine)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    bus = EventBus()
    log = EventLog(maker, bus)
    buf = ActiveRunBuffer()
    mgr = RunManager(maker, bus, log, buf)
    state = AppState(
        maker, bus, log, buf, mgr,
        engine=engine,
        upstream_url="http://upstream.invalid/v1/chat/completions",
        upstream_headers={"Authorization": "Bearer instance-key"},
        proxy_policy=ProxyPolicy(None, frozenset({"zhu"})),
        user_map=lambda name: name,
        data_dir=str(tmp_path),          # 空目录 ⇒ 这个用户没有自己的 key
    )
    try:
        yield state
    finally:
        await engine.dispose()


async def test_400_missing_key_leaves_no_running_run_and_session_stays_usable(keyless_state):
    app = create_app(keyless_state)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as c:
        h = {"Remote-User": "alice"}
        r = await c.post("/api/sessions", json={"title": "t"}, headers=h)
        assert r.status_code == 200, r.text
        sid = r.json()["id"]

        r = await c.post(f"/api/sessions/{sid}/runs", json={"text": "在吗"}, headers=h)
        assert r.status_code == 400, r.text
        assert "设置" in r.json()["detail"]

        # ★ 关键：第一次 400 之后**再来一次**，仍然是 400（不是被幽灵 Run 锁成 409）
        r = await c.post(f"/api/sessions/{sid}/runs", json={"text": "在吗"}, headers=h)
        assert r.status_code == 400, f"第二次变成 {r.status_code}：库里留了幽灵 Run？"
        assert keyless_state.manager.active_count == 0

        r = await c.get(f"/api/sessions/{sid}/messages", headers=h)
        assert r.status_code == 200
        assert r.json() == [], "被拒的请求竟然落了 user 消息"
