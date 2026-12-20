"""多租户隔离（ADR-064）—— 「把账号发出去」这条线能不能守住。

复核回件（2026-12-20）实测：教练面在合入单进程之后是**零租户** ——
`create_session` 把 `user_id` 写死成 `"local"`，而 `list_sessions` /
`list_messages` / `delete_session` 等查询**一条 `WHERE user_id` 都没有**。
于是第 2 个用户（alice）登录后能看到、能删、能取消 owner 的一切。

这里的判据全是**行为**（同一请求换个 `Remote-User` 状态码/可见性就不同），
不是"代码里写了 WHERE"。
"""

from __future__ import annotations

import httpx
import pytest

from coach.api import AppState, create_app, build_state
from coach.auth import AuthConfigError, ProxyPolicy, read_proxy_policy
from coach.events import ActiveRunBuffer, EventBus, EventLog
from coach.models import Base, Session, install_pragmas, now_iso
from coach.run_manager import RunManager
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

ADMIN = "zhu"          # Authelia 里的管理员（owner_user）
OWNER = "owner"        # bridge 侧的 user id（`zhu` 映射过来）
ALICE = "alice"


@pytest.fixture
async def mt_state(tmp_path):
    """多用户反代模式：允许任意已认证用户（`V2_PROXY_USERS=*`），管理员 = zhu。

    `user_map` 用 bridge 那套口径（`zhu` → `owner`）—— 教练与研数必须落在同一个 user id 上。
    """
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'mt.db'}")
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
        access_token=None,
        require_proxy_user=None,
        proxy_policy=ProxyPolicy(None, frozenset({ADMIN})),
        user_map=lambda name: OWNER if name == ADMIN else name,
    )
    try:
        yield state
    finally:
        await engine.dispose()


def _client(app):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


async def test_two_users_cannot_see_each_others_sessions(mt_state):
    app = create_app(mt_state)
    async with _client(app) as c:
        r = await c.post("/api/sessions", json={"title": "alice 的会话"},
                         headers={"Remote-User": ALICE})
        assert r.status_code == 200, r.text
        alice_sid = r.json()["id"]

        r = await c.get("/api/sessions", headers={"Remote-User": "bob"})
        assert r.status_code == 200
        assert r.json() == [], "bob 不该看到 alice 的会话（旧实现：全表返回）"

        r = await c.get("/api/sessions", headers={"Remote-User": ALICE})
        assert [s["id"] for s in r.json()] == [alice_sid]


async def test_other_users_session_is_404_not_403(mt_state):
    """别人的会话与不存在的会话**同体同文**（404）—— 否则成了存在性探测口。"""
    app = create_app(mt_state)
    async with _client(app) as c:
        sid = (await c.post("/api/sessions", json={"title": "mine"},
                            headers={"Remote-User": ALICE})).json()["id"]

        for method, path, body in (
            ("GET", f"/api/sessions/{sid}", None),
            ("GET", f"/api/sessions/{sid}/messages", None),
            ("GET", f"/api/sessions/{sid}/attempts", None),
            ("PATCH", f"/api/sessions/{sid}", {"title": "改别人的标题"}),
            ("DELETE", f"/api/sessions/{sid}", None),
            ("POST", f"/api/sessions/{sid}/runs", {"text": "你好"}),
        ):
            r = await c.request(method, path, json=body, headers={"Remote-User": "bob"})
            assert r.status_code == 404, f"{method} {path} → {r.status_code} {r.text[:120]}"

        # 反面：本人照常（PATCH 真的能改）
        r = await c.patch(f"/api/sessions/{sid}", json={"title": "我的新标题"},
                          headers={"Remote-User": ALICE})
        assert r.status_code == 200, r.text


async def test_run_level_endpoints_are_owner_scoped(mt_state):
    """Run 级端点（取消 / 审批 / 事件流）也不能越权 —— 它们走 manager，没有 user 概念。"""
    app = create_app(mt_state)
    async with _client(app) as c:
        sid = (await c.post("/api/sessions", json={"title": "mine"},
                            headers={"Remote-User": ALICE})).json()["id"]
        # 直接把一个"活跃 Run"塞进库（不跑 loop，只测作用域）
        async with mt_state.maker() as s:
            s.add(Session(id="sess-other", user_id="bob", title="bob's",
                          created_at=now_iso(), updated_at=now_iso()))
            await s.commit()
        r = await c.post("/api/runs/run_x/cancel", headers={"Remote-User": "bob"})
        assert r.status_code == 404, r.text
        r = await c.post("/api/runs/run_x/approvals/ap_x", json={"decision": "allow"},
                         headers={"Remote-User": "bob"})
        assert r.status_code == 404, r.text

        # 事件流：别人的 Run 与"不存在的 Run"同一条路（明确收尾，不挂住）
        async with c.stream("GET", "/api/runs/run_x/events",
                            headers={"Remote-User": "bob"}) as resp:
            assert resp.status_code == 200
            body = (await resp.aread()).decode()
        assert "run_not_found" in body, body[:200]


async def test_proxy_policy_whitelist_and_admin_role():
    policy = read_proxy_policy({"V2_PROXY_USERS": "alice,bob", "V2_ADMIN_USERS": "alice"})
    assert policy is not None
    assert policy.allows("alice") and policy.allows("bob") and not policy.allows("carol")
    assert policy.is_admin("alice") and not policy.is_admin("bob")

    # `*` = 任意已认证用户（身份由前置 Authelia 决定）
    open_policy = read_proxy_policy({"V2_PROXY_USERS": "*", "V2_ADMIN_USERS": "zhu"})
    assert open_policy is not None and open_policy.users is None
    assert open_policy.allows("anyone") and open_policy.is_admin("zhu")

    # 旧的单人闸仍成立（白名单只有他、他也是管理员）
    legacy = read_proxy_policy({"V2_REQUIRE_PROXY_USER": "zhu"})
    assert legacy is not None
    assert legacy.users == frozenset({"zhu"}) and legacy.admins == frozenset({"zhu"})
    assert read_proxy_policy({}) is None


async def test_admin_groups_policy_and_mutual_exclusion():
    """ADR-066：管理员按 `Remote-Groups` 的组（`V2_ADMIN_GROUPS`），与 `V2_ADMIN_USERS` 互斥。"""
    policy = read_proxy_policy({"V2_PROXY_USERS": "*", "V2_ADMIN_GROUPS": "admins"})
    assert policy is not None and policy.admin_groups == frozenset({"admins"})
    assert policy.is_admin("zhu", frozenset({"admins", "members"}))
    assert not policy.is_admin("zhu", frozenset({"members"}))
    assert not policy.is_admin("zhu", frozenset())
    # 按人那套仍成立（没设组时）
    assert not policy.is_admin("zhu")

    # 两套管理员判据同时设 ⇒ 拒启（双真值漂移）
    with pytest.raises(AuthConfigError):
        read_proxy_policy({"V2_PROXY_USERS": "*", "V2_ADMIN_USERS": "zhu",
                           "V2_ADMIN_GROUPS": "admins"})


async def test_reserved_proxy_users_are_403():
    """保留名 `owner` / `local` / `admin` 被代理送来 ⇒ 403（不是"当成历史数据主人"）。"""
    from coach.auth import proxy_actor
    policy = ProxyPolicy(None, frozenset())
    for name in ("owner", "local", "admin"):
        assert proxy_actor([name], policy) == (403, None)
    assert proxy_actor(["alice"], policy) == (None, "alice")


async def test_whitelist_rejects_stranger_with_403(mt_state):
    mt_state._proxy_policy = ProxyPolicy(frozenset({ALICE}), frozenset({ALICE}))
    app = create_app(mt_state)
    async with _client(app) as c:
        r = await c.get("/api/sessions", headers={"Remote-User": "carol"})
        assert r.status_code == 403
        r = await c.get("/api/sessions", headers={"Remote-User": ALICE})
        assert r.status_code == 200


async def test_legacy_local_sessions_are_adopted_by_owner(tmp_path):
    """单租户时期 `user_id='local'` 的行，启动时收归 `owner`（否则历史对话全消失）。"""
    db = str(tmp_path / "legacy.db")
    engine = create_async_engine(f"sqlite+aiosqlite:///{db}")
    install_pragmas(engine)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await conn.execute(text(
            "INSERT INTO sessions(id, user_id, title, created_at, updated_at)"
            " VALUES ('sess-old', 'local', '老对话', '2026-12-01T00:00:00Z',"
            " '2026-12-01T00:00:00Z')"
        ))
    await engine.dispose()

    state = await build_state(db)
    try:
        async with state.maker() as s:
            owner_id = (await s.execute(
                text("SELECT user_id FROM sessions WHERE id = 'sess-old'")
            )).scalar_one()
        assert owner_id == "owner"
    finally:
        await state.engine.dispose()
        await state.http_client.aclose()


async def test_tool_context_follows_the_run_actor(mt_state):
    """工具调用读的是**这一轮的操作者**（contextvar），不是构造时定死的 owner。"""
    from coach.run_context import current_user, peek_user, run_as

    assert peek_user() is None
    assert current_user() == "owner"          # 默认（单用户 / 测试的旧行为）

    import asyncio

    async def other() -> str:
        return current_user()

    with run_as("alice"):
        assert current_user() == "alice"
        # ⚠️ 在 `run_as` **里面**起的子任务会继承这份 context（`create_task` 拷贝当前
        #    context）—— 这正是我们要的：一轮里的工具调用/子任务都算同一个人的。
        assert await asyncio.create_task(other()) == "alice"
    # 退出之后回到默认；此时新起的任务也回到默认（不会把上一位用户带出去）
    assert peek_user() is None
    assert await asyncio.create_task(other()) == "owner"
