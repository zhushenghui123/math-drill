"""生产鉴权 + 单服务静态托管的契约测试。

## 判据为什么是这些（而不是"函数被调用了"）

1. **未认证必须 401，而且不能是 422**
   `_require_auth` 挂在 `dependencies=` 上，FastAPI 就会先跑它、后做请求体
   校验。写在路由体内的写法实测给出的是 422 —— 那等于给未认证者一个
   "请求体结构对不对"的探测器（`_check_origin` 里已有同款实测记录）。
   所以这里用**坏 JSON body** 当探针：401 = 依赖层拦住了，422 = 漏进了校验。

2. **`?token=` 必须走不通**
   口令进 URL 就会进访问日志、浏览器历史、Referer。只认 Header 与 Cookie。

3. **Cookie 里不是口令原文**
   判据是"Cookie 值 != 口令"，且 logout 之后同一个客户端回 401。

4. **静态托管的 `/api/*` 绝不 fallback 成 index.html**
   判据是 404 **且 body 是 JSON**。返回一段 HTML 会让前端把 HTML 当 JSON 解析，
   报出一个跟真实原因毫无关系的错误。
"""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from coach import api as api_mod
from coach.api import (
    AUTH_EXEMPT_PATHS,
    AppState,
    create_app,
    is_allowed_origin,
    parse_origin,
)
from coach.auth import (
    COOKIE_NAME,
    AuthConfigError,
    check_auth_config,
    check_bind_safety,
    cookie_value,
    looks_like_https,
    normalize_proxy_user,
    read_access_token,
    read_require_proxy_user,
    tokens_match,
)
from coach.events import ActiveRunBuffer, EventBus, EventLog
from coach.models import Base, Session, install_pragmas, now_iso
from coach.run_manager import RunManager
from coach.static_web import IMMUTABLE_CACHE, mount_web_dist
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

TOKEN = "s3cret-access-token-9f2a"


@pytest.fixture
async def state(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'auth.db'}")
    install_pragmas(engine)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    bus = EventBus()
    log = EventLog(maker, bus)
    buf = ActiveRunBuffer()
    mgr = RunManager(maker, bus, log, buf)
    async with maker() as s:
        s.add(
            Session(id="sess-1", user_id="owner", title="t", created_at=now_iso(), updated_at=now_iso())
        )
        await s.commit()
    try:
        yield AppState(maker, bus, log, buf, mgr, engine=engine, access_token=TOKEN)
    finally:
        await engine.dispose()


def _client(app) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8770"
    )


# ============================================================
# ① 未认证 = 401（并且不能是 422）
# ============================================================


async def test_unauthenticated_requests_are_401(state):
    app = create_app(state)
    async with _client(app) as c:
        for method, path in (
            ("GET", "/api/meta"),
            ("GET", "/api/sessions"),
            ("GET", "/api/sessions/sess-1"),
            ("GET", "/api/sessions/sess-1/messages"),
            ("GET", "/api/sessions/sess-1/attempts"),
            ("GET", "/api/runs/r1/events"),
            ("POST", "/api/sessions"),
            ("POST", "/api/sessions/sess-1/runs"),
            ("POST", "/api/runs/r1/cancel"),
            ("PATCH", "/api/sessions/sess-1"),
            ("DELETE", "/api/sessions/sess-1"),
        ):
            r = await c.request(method, path, json={})
            assert r.status_code == 401, f"{method} {path} → {r.status_code} {r.text[:200]}"


async def test_bad_json_body_still_gets_401_not_422(state):
    """★ 判据：依赖层先于请求体校验（写在体内会给 422）。"""
    app = create_app(state)
    async with _client(app) as c:
        r = await c.post(
            "/api/sessions",
            content=b"{not json at all",
            headers={"Content-Type": "application/json"},
        )
    assert r.status_code == 401, f"坏 JSON 拿到了 {r.status_code}（422 = 鉴权写在路由体内）{r.text[:200]}"


async def test_token_in_url_query_is_rejected(state):
    """★ 口令放 URL 一律不认（进访问日志/历史/Referer）。"""
    app = create_app(state)
    async with _client(app) as c:
        r = await c.get(f"/api/sessions?token={TOKEN}")
        assert r.status_code == 401
        r2 = await c.get(f"/api/meta?access_token={TOKEN}")
        assert r2.status_code == 401


async def test_bearer_token_is_accepted(state):
    app = create_app(state)
    async with _client(app) as c:
        r = await c.get("/api/sessions", headers={"Authorization": f"Bearer {TOKEN}"})
        assert r.status_code == 200, r.text
        # 小写 bearer 也认（HTTP 认证方案大小写不敏感）
        r2 = await c.get("/api/sessions", headers={"Authorization": f"bearer {TOKEN}"})
        assert r2.status_code == 200
        # 别的方案不认
        r3 = await c.get("/api/sessions", headers={"Authorization": f"Basic {TOKEN}"})
        assert r3.status_code == 401


async def test_wrong_bearer_is_401(state):
    app = create_app(state)
    async with _client(app) as c:
        r = await c.get("/api/sessions", headers={"Authorization": "Bearer nope-nope-nope"})
        assert r.status_code == 401


# ============================================================
# ② 登录 / 登出 + Cookie 属性
# ============================================================


async def test_auth_status_is_public_and_honest(state):
    app = create_app(state)
    async with _client(app) as c:
        r = await c.get("/api/auth/status")
        assert r.status_code == 200
        assert r.json() == {"auth_required": True, "authenticated": False}

        r2 = await c.get("/api/auth/status", headers={"Authorization": f"Bearer {TOKEN}"})
        assert r2.json() == {"auth_required": True, "authenticated": True}


async def test_auth_status_without_a_token_configured(state):
    """没有口令时 `/status` 必须说 `auth_required: false`（前端据此零变化）。"""
    state.access_token = None
    app = create_app(state)
    async with _client(app) as c:
        assert (await c.get("/api/auth/status")).json() == {
            "auth_required": False,
            "authenticated": True,
        }
        # 而且业务端点直接放行（本机零配置模式）
        assert (await c.get("/api/sessions")).status_code == 200


async def test_login_with_wrong_token_is_401(state):
    app = create_app(state)
    async with _client(app) as c:
        r = await c.post("/api/auth/login", json={"token": "wrong-token"})
        assert r.status_code == 401
        assert COOKIE_NAME not in c.cookies


async def test_login_sets_httponly_cookie_and_logout_clears_it(state):
    app = create_app(state)
    async with _client(app) as c:
        r = await c.post("/api/auth/login", json={"token": TOKEN})
        assert r.status_code == 200 and r.json() == {"ok": True}

        set_cookie = r.headers.get("set-cookie", "")
        assert "httponly" in set_cookie.lower(), set_cookie
        assert "samesite=lax" in set_cookie.lower().replace(" ", ""), set_cookie
        assert "secure" not in set_cookie.lower(), "http 直连不该带 Secure（会种不上）"
        # ★ Cookie 里是 HMAC 摘要，不是口令原文
        assert c.cookies[COOKIE_NAME] != TOKEN
        assert c.cookies[COOKIE_NAME] == cookie_value(TOKEN)

        # 凭 Cookie 就能用
        assert (await c.get("/api/sessions")).status_code == 200

        out = await c.post("/api/auth/logout")
        assert out.status_code == 200
        assert (await c.get("/api/sessions")).status_code == 401


async def test_cookie_is_secure_behind_https_proxy(state):
    """反代后面（`X-Forwarded-Proto: https`）必须带 `Secure`。"""
    app = create_app(state)
    async with _client(app) as c:
        r = await c.post(
            "/api/auth/login",
            json={"token": TOKEN},
            headers={"X-Forwarded-Proto": "https"},
        )
        assert r.status_code == 200
        assert "secure" in r.headers.get("set-cookie", "").lower()


async def test_login_requires_origin_check(state):
    """`/api/auth/login` 也挂 Origin 校验（不给跨站表单一个撞口令的入口）。"""
    app = create_app(state)
    async with _client(app) as c:
        r = await c.post(
            "/api/auth/login",
            json={"token": TOKEN},
            headers={"Origin": "https://evil.example.com"},
        )
        assert r.status_code == 403


async def test_login_body_forbids_extra_fields(state):
    app = create_app(state)
    async with _client(app) as c:
        r = await c.post("/api/auth/login", json={"token": TOKEN, "admin": True})
        assert r.status_code == 422


async def test_login_without_configured_token_is_400(state):
    state.access_token = None
    app = create_app(state)
    async with _client(app) as c:
        r = await c.post("/api/auth/login", json={"token": TOKEN})
        assert r.status_code == 400


# ============================================================
# ③ 静态守卫：每一条 /api/* 路由都要挂 _require_auth
# ============================================================


def _dep_names(route) -> set[str]:
    """收集一条路由 dependant 树上所有依赖的 `__name__`（含嵌套）。"""
    names: set[str] = set()

    def walk(dep, depth=0):
        if dep is None or depth > 6:
            return
        call = getattr(dep, "call", None)
        if call is not None:
            names.add(getattr(call, "__name__", str(call)))
        for sub in getattr(dep, "dependencies", []) or []:
            walk(sub, depth + 1)

    walk(getattr(route, "dependant", None))
    return names


#: 免鉴权白名单：登录门前必须能问"要不要口令"、必须能交出/删掉自己的 Cookie。
#: ⚠️ 直接复用生产常量 —— 测试不另抄一份清单（抄的那份会漂移）。
AUTH_EXEMPT = set(AUTH_EXEMPT_PATHS)


def test_every_protected_api_route_requires_auth():
    """★ 静态清单：除白名单外，**每一条** `/api/*` 路由都挂了 `_require_auth`。

    漏一条 = 那一条就是公网上的裸接口（`/api/meta` 会报出模型名与提示词长度，
    `/api/runs/{rid}/events` 会把整段对话推给任何人）。
    """
    app = create_app(_StubState())
    checked = 0
    for route in app.routes:
        path = getattr(route, "path", "")
        if not path.startswith("/api/"):
            continue
        if path in AUTH_EXEMPT:
            continue
        names = _dep_names(route)
        assert "_require_auth" in names, f"{path} 没挂 _require_auth（依赖：{sorted(names)}）"
        checked += 1
    assert checked >= 12, f"只检查到 {checked} 条 /api 路由 —— 路由清单缩水了？"


class _StubState:
    """只提供 `create_app` 建路由表所需的最小字段。"""

    def __init__(self) -> None:
        self.access_token = None
        self.system_prompt = "sys"
        self.model = "m"
        self.model_info = None
        self.loop_config = type("C", (), {"context_budget_tokens": None})()
        self.registry = None
        self.maker = None
        self.bus = None
        self.log = None
        self.buffer = None
        self.manager = None
        self.http_client = None
        self.extra_http_clients: list[object] = []
        self.upstream_url = ""
        self.upstream_headers: dict[str, str] = {}


def test_origin_routes_are_still_guarded_after_auth_was_added():
    """防回归：加了鉴权之后，写端点的 Origin 校验没有被顶掉。"""
    app = create_app(_StubState())
    writes = 0
    for route in app.routes:
        path = getattr(route, "path", "")
        methods = getattr(route, "methods", set()) or set()
        if not path.startswith("/api/") or "POST" not in methods:
            continue
        if path in AUTH_EXEMPT:
            continue
        names = _dep_names(route)
        assert "_check_origin" in names, f"POST {path} 丢了 _check_origin（依赖：{sorted(names)}）"
        writes += 1
    assert writes >= 3


# ============================================================
# ④ 监听守门 / 口令来源 / Origin 白名单解析
# ============================================================


def test_bind_safety_allows_loopback_without_token():
    check_bind_safety("127.0.0.1", access_token=None, trust_proxy_auth=False)
    check_bind_safety("localhost", access_token=None, trust_proxy_auth=False)
    check_bind_safety("::1", access_token=None, trust_proxy_auth=False)


def test_bind_safety_refuses_public_host_without_any_gate():
    """★ `--host 0.0.0.0` + 没口令 + 没信任反代 ⇒ **拒启**。"""
    with pytest.raises(AuthConfigError) as ei:
        check_bind_safety("0.0.0.0", access_token=None, trust_proxy_auth=False)
    assert "拒绝在" in str(ei.value)


def test_bind_safety_allows_public_host_with_token_or_proxy_auth():
    check_bind_safety("0.0.0.0", access_token=TOKEN, trust_proxy_auth=False)
    check_bind_safety("::", access_token=None, trust_proxy_auth=True)


def test_read_access_token_from_env():
    assert read_access_token({"V2_ACCESS_TOKEN": TOKEN}) == TOKEN
    assert read_access_token({}) is None


def test_read_access_token_rejects_both_sources(monkeypatch, tmp_path):
    f = tmp_path / "tok"
    f.write_text(TOKEN, encoding="utf-8")
    f.chmod(0o600)
    with pytest.raises(AuthConfigError, match="不能同时设置"):
        read_access_token({"V2_ACCESS_TOKEN": TOKEN, "V2_ACCESS_TOKEN_FILE": str(f)})


def test_read_access_token_rejects_too_short():
    with pytest.raises(AuthConfigError, match="太短"):
        read_access_token({"V2_ACCESS_TOKEN": "abc"})


def test_read_access_token_file_permission_discipline(tmp_path):
    f = tmp_path / "tok"
    f.write_text(TOKEN + "\n", encoding="utf-8")
    f.chmod(0o644)
    with pytest.raises(AuthConfigError, match="权限过宽") as ei:
        read_access_token({"V2_ACCESS_TOKEN_FILE": str(f)})
    # ⚠️ 报错里只许有路径与八进制权限，**不许**出现口令内容
    assert TOKEN not in str(ei.value)

    f.chmod(0o600)
    assert read_access_token({"V2_ACCESS_TOKEN_FILE": str(f)}) == TOKEN


def test_token_comparison_helpers():
    assert tokens_match(TOKEN, TOKEN) is True
    assert tokens_match(None, TOKEN) is False
    assert tokens_match("", TOKEN) is False
    assert cookie_value(TOKEN) != TOKEN
    assert len(cookie_value(TOKEN)) == 64


def test_looks_like_https():
    assert looks_like_https("https", None) is True
    assert looks_like_https("http", "https") is True
    assert looks_like_https("http", "https, http") is True
    assert looks_like_https("http", "http") is False
    assert looks_like_https("http", None) is False


def test_parse_origin_normalizes_and_refuses_wildcards():
    assert parse_origin("https://ok.example.com") == "https://ok.example.com"
    assert parse_origin("  https://ok.example.com/ ") == "https://ok.example.com"
    assert parse_origin("https://OK.Example.com:8443") == "https://ok.example.com:8443"
    for bad in ("*", "", "ftp://x.example.com", "https://u:p@x.example.com", "https://x.example.com/a", "https://x.example.com?q=1", "nonsense"):
        assert parse_origin(bad) is None, bad


def test_configured_origins_hardened(monkeypatch):
    """★ `V2_ALLOWED_ORIGINS="*,https://ok.example.com"` 绝不放行 `*` 或恶意来源。"""
    monkeypatch.setenv("V2_ALLOWED_ORIGINS", "*,https://ok.example.com")
    assert is_allowed_origin("https://ok.example.com") is True
    # 通配那条是"废配置"，不许变成"谁都能过"
    assert is_allowed_origin("https://evil.example.com") is False
    assert is_allowed_origin("*") is False
    # 默认 loopback 规则被显式配置覆盖（显式白名单优先）
    assert is_allowed_origin("http://127.0.0.1:5173") is False
    # 尾斜杠/大小写差异仍要匹配上（解析后比对，不是字符串 in）
    assert is_allowed_origin("https://ok.example.com/") is True
    assert is_allowed_origin("HTTPS://OK.example.com") is True


# ============================================================
# ⑤ 静态托管
# ============================================================


def _make_dist(tmp_path: Path) -> Path:
    dist = tmp_path / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text("<!doctype html><div id=root></div>", encoding="utf-8")
    (dist / "assets" / "app.js").write_text("console.log(1)", encoding="utf-8")
    (dist / "favicon.ico").write_bytes(b"\x00")
    return dist


async def test_static_index_is_no_cache_and_head_works(state, tmp_path):
    dist = _make_dist(tmp_path)
    app = create_app(state)
    mount_web_dist(app, dist)
    async with _client(app) as c:
        r = await c.get("/")
        assert r.status_code == 200
        assert "no-cache" in r.headers.get("cache-control", "")
        assert "<div id=root>" in r.text

        head = await c.head("/")
        assert head.status_code == 200


async def test_static_assets_are_immutable(state, tmp_path):
    dist = _make_dist(tmp_path)
    app = create_app(state)
    mount_web_dist(app, dist)
    async with _client(app) as c:
        r = await c.get("/assets/app.js")
        assert r.status_code == 200
        assert r.headers.get("cache-control") == IMMUTABLE_CACHE
        # 顶层真实文件也要能取到（favicon 之类）
        assert (await c.get("/favicon.ico")).status_code == 200
        # 不存在的资源：404，绝不回 index.html（那会让浏览器把 HTML 当 JS 执行）
        missing = await c.get("/assets/nope.js")
        assert missing.status_code == 404
        assert "<div id=root>" not in missing.text


async def test_unknown_api_path_is_404_json_not_index_html(state, tmp_path):
    """★ 判据是 404 **且是 JSON** —— 静态托管不许把未知 API 变成 index.html。"""
    dist = _make_dist(tmp_path)
    app = create_app(state)
    mount_web_dist(app, dist)
    async with _client(app) as c:
        r = await c.get("/api/nonexistent", headers={"Authorization": f"Bearer {TOKEN}"})
        assert r.status_code == 404
        assert "application/json" in r.headers.get("content-type", "")
        assert json.loads(r.text)["detail"]
        # 也不许把未认证的 /api 请求 fallback 成 HTML（401 由路由的依赖给出）
        assert (await c.get("/api/sessions")).status_code == 401


async def test_client_side_route_falls_back_to_index(state, tmp_path):
    """前端路由（`/sessions/xxx`）回 index.html —— SPA 的常规行为。"""
    dist = _make_dist(tmp_path)
    app = create_app(state)
    mount_web_dist(app, dist)
    async with _client(app) as c:
        r = await c.get("/sessions/abc")
        assert r.status_code == 200
        assert "<div id=root>" in r.text


def test_missing_index_html_fails_closed(state, tmp_path):
    """★ 静态目录缺 index.html ⇒ **启动期抛**（不许起一个全 404 的半残服务）。"""
    dist = tmp_path / "empty_dist"
    dist.mkdir()
    app = create_app(state)
    with pytest.raises(RuntimeError, match="index.html"):
        mount_web_dist(app, dist)


async def test_path_traversal_outside_static_dir_is_refused(state, tmp_path):
    """`../` 走到 static_dir 之外的文件 ⇒ 拒绝（回 index.html，不是那个文件）。"""
    dist = _make_dist(tmp_path)
    secret = tmp_path / "secret.txt"
    secret.write_text("TOP-SECRET", encoding="utf-8")
    app = create_app(state)
    mount_web_dist(app, dist)
    async with _client(app) as c:
        for path in ("/../secret.txt", "/..%2fsecret.txt", "/%2e%2e/secret.txt"):
            r = await c.get(path)
            assert "TOP-SECRET" not in r.text, f"{path} 泄露了 static_dir 之外的文件"


# ============================================================
# ⑨ 早闸的**可观测性**：401 也必须能被日志追到
# ============================================================


@pytest.fixture
def access_logs():
    """把日志接进 StringIO，收尾**恢复**（stdlib root handlers 也要还原）。

    不恢复的话，后面任何测试里 third-party 的 logger 都会往这个已关闭的
    StringIO 写 → `ValueError: I/O operation on closed file`，报错点与污染源
    毫无关系。
    """
    import io
    import logging as _logging

    import structlog

    from coach.logging_setup import configure_logging

    buf = io.StringIO()
    root = _logging.getLogger()
    saved_handlers = list(root.handlers)
    saved_level = root.level
    configure_logging(fmt="json", stream=buf)
    try:
        yield buf
    finally:
        structlog.reset_defaults()
        root.handlers = saved_handlers
        root.setLevel(saved_level)


async def test_401_carries_request_id_and_an_access_log_line(state, access_logs):
    """★ 被早闸挡掉的请求也要有 `X-Request-ID` + 一条 `status=401` 的访问日志。

    这条判据盯的是**中间件顺序**：`add_middleware` 是 LIFO，早闸写成
    "先加、内层"就对了。写反的表现是 —— 401 响应头没有 request_id，
    日志里也没有那一行（实测过），被挡掉的请求在日志里是个黑洞：
    用户说"我明明有口令"，你查不到任何痕迹。
    """
    import json as _json

    app = create_app(state)
    async with _client(app) as c:
        r = await c.get("/api/meta")

    assert r.status_code == 401
    rid = r.headers.get("x-request-id")
    assert rid is not None and len(rid) == 32, f"401 没带 X-Request-ID：{rid!r}"

    rows = [
        _json.loads(line)
        for line in access_logs.getvalue().splitlines()
        if line.strip()
    ]
    hits = [x for x in rows if x.get("event") == "http_request"]
    assert hits, "401 没有留下任何访问日志"
    assert hits[-1]["status"] == 401
    assert hits[-1]["request_id"] == rid


# ============================================================
# ⑩ 多条 `cookie` 头（HTTP/2 会把 Cookie 拆帧）
# ============================================================


def test_scope_authenticated_merges_multiple_cookie_headers():
    """★ `v2_session` 排在第二帧 cookie 头里也必须认。

    RFC 9113 §8.2.3 允许 HTTP/2 把 Cookie 拆成多条 `cookie:` 头（Caddy 默认
    HTTP/2）。同域下只要 `authelia_session` 之类排在前面，只读第一条的实现
    就会静默丢掉 `v2_session` ⇒ 用户明明登录过却一直 401，且无迹可查。
    """
    good = cookie_value(TOKEN)

    def scope_of(*values: str) -> dict:
        return {"type": "http", "headers": [(b"cookie", v.encode()) for v in values]}

    assert api_mod._scope_authenticated(scope_of("authelia_session=abc", f"{COOKIE_NAME}={good}"), TOKEN)
    assert api_mod._scope_authenticated(scope_of(f"{COOKIE_NAME}={good}"), TOKEN)
    # 反面：没有 v2_session 就不许通过（别把"拼接"写成"只要有 cookie 就过"）
    assert not api_mod._scope_authenticated(scope_of("authelia_session=abc"), TOKEN)
    assert not api_mod._scope_authenticated(scope_of("", ""), TOKEN)


# ============================================================
# ⑪ 静态托管下，未知 `/api` 对**所有方法**都是 404 JSON
# ============================================================


async def test_unknown_api_is_404_json_for_every_method(state, tmp_path):
    """★ 不能回 405。

    405 的意思是"这个端点存在，换方法再来" —— 而真实语义是"它不存在"。
    `spa_fallback` 只挂 `GET/HEAD`，光靠它的话 `POST /api/nonexistent`
    会撞上"路径到了、方法不对"＝405（实测）。
    """
    app = create_app(state)
    mount_web_dist(app, _make_dist(tmp_path))
    async with _client(app) as c:
        for method in ("GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"):
            for path in ("/api", "/api/nonexistent", "/api/sessions/nope/deep/path"):
                r = await c.request(
                    method, path, headers={"Authorization": f"Bearer {TOKEN}"}
                )
                assert r.status_code == 404, f"{method} {path} → {r.status_code} {r.text[:120]}"
                if method != "HEAD":
                    assert r.headers["content-type"].startswith("application/json"), (
                        f"{method} {path} 回了非 JSON：{r.headers.get('content-type')}"
                    )


# ============================================================
# ⑫ 反代用户身份闸（`--require-proxy-user` / `V2_REQUIRE_PROXY_USER`）
#
# 判据都是**行为**：同一请求在不同 `Remote-User` 下拿到的状态码不同。
# 这套闸的全部意义是"线上多用户 Authelia 放进来的人里，只有 owner 能用教练"，
# 所以 401/403 的区别必须真的出现，而不是只在配置层写了句话。
# ============================================================


PROXY_USER = "owner"


@pytest.fixture
async def proxy_state(tmp_path):
    """`require_proxy_user="owner"` 且**没有** access_token 的状态对象。"""
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'proxy.db'}")
    install_pragmas(engine)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    bus = EventBus()
    log = EventLog(maker, bus)
    buf = ActiveRunBuffer()
    mgr = RunManager(maker, bus, log, buf)
    try:
        yield AppState(
            maker,
            bus,
            log,
            buf,
            mgr,
            engine=engine,
            access_token=None,
            require_proxy_user=PROXY_USER,
        )
    finally:
        await engine.dispose()


async def test_proxy_user_gate_missing_header_is_401(proxy_state):
    """★ 没有 `Remote-User` ⇒ 401（并带 WWW-Authenticate，语义是"还没通过前置门"）。"""
    app = create_app(proxy_state)
    async with _client(app) as c:
        for method, path in (
            ("GET", "/api/meta"),
            ("GET", "/api/sessions"),
            ("POST", "/api/sessions"),
        ):
            r = await c.request(method, path, json={})
            assert r.status_code == 401, f"{method} {path} → {r.status_code} {r.text[:160]}"
            assert r.headers.get("www-authenticate") == "Bearer"


async def test_proxy_user_gate_other_user_is_403(proxy_state):
    """★ 是别人 ⇒ 403（不是 401、不是 200）。403 不带认证挑战头。"""
    app = create_app(proxy_state)
    async with _client(app) as c:
        r = await c.get("/api/sessions", headers={"Remote-User": "someone-else"})
        assert r.status_code == 403, r.text
        assert "www-authenticate" not in {k.lower() for k in r.headers}
        assert r.json()["detail"] == "代理身份不符"


async def test_proxy_user_gate_ignores_authorization_and_cookie(proxy_state):
    """★ 反代模式下 **Bearer 与 v2_session cookie 都不认**（它们是后门）。"""
    app = create_app(proxy_state)
    async with _client(app) as c:
        r = await c.get("/api/sessions", headers={"Authorization": "Bearer fake-token-x"})
        assert r.status_code == 401
        # 用口令模式那套 cookie 名塞一个值 —— 仍然不算数
        r2 = await c.get(
            "/api/sessions", headers={"Cookie": f"{COOKIE_NAME}={cookie_value(TOKEN)}"}
        )
        assert r2.status_code == 401


async def test_proxy_user_gate_matching_user_is_200(proxy_state):
    """★ `Remote-User: owner` ⇒ 200；且 `/api/auth/status` 不弹口令门。"""
    app = create_app(proxy_state)
    async with _client(app) as c:
        r = await c.get("/api/sessions", headers={"Remote-User": PROXY_USER})
        assert r.status_code == 200, r.text
        # 多值/空白形态：尾部空白不该改变身份
        r2 = await c.get("/api/sessions", headers={"Remote-User": f" {PROXY_USER} "})
        assert r2.status_code == 200, r2.text

        st = await c.get("/api/auth/status", headers={"Remote-User": PROXY_USER})
        assert st.json() == {
            "auth_required": False,
            "authenticated": True,
            "proxy_user_required": True,
        }
        # 别人/未带头时 status 如实回答，但**不泄露**要求的用户名
        st2 = await c.get("/api/auth/status")
        assert st2.json() == {
            "auth_required": False,
            "authenticated": False,
            "proxy_user_required": True,
        }
        assert PROXY_USER not in st2.text


async def test_proxy_user_gate_rejects_conflicting_duplicate_headers(proxy_state):
    """★ 两个不同的 `Remote-User` ⇒ 403（不猜"取第一个还是最后一个"）。"""
    app = create_app(proxy_state)
    async with _client(app) as c:
        r = await c.get(
            "/api/sessions",
            headers=[("Remote-User", PROXY_USER), ("Remote-User", "attacker")],
        )
        assert r.status_code == 403, r.text


async def test_proxy_user_gate_bad_json_body_gets_401_not_422(proxy_state):
    """★ 畸形 JSON + 缺头 ⇒ 401（早闸在 body 解析之前；422 会变成结构探测器）。"""
    app = create_app(proxy_state)
    async with _client(app) as c:
        r = await c.post(
            "/api/sessions",
            content=b"{not json at all",
            headers={"Content-Type": "application/json"},
        )
    assert r.status_code == 401, f"坏 JSON 拿到了 {r.status_code}（422 = 早闸没跑）"


def test_proxy_user_and_access_token_are_mutually_exclusive():
    """★ 两套闸门同时配 ⇒ 配置层直接拒（不是"哪个更强用哪个"）。"""
    check_auth_config(access_token=None, require_proxy_user=PROXY_USER)
    check_auth_config(access_token=TOKEN, require_proxy_user=None)
    check_auth_config(access_token=None, require_proxy_user=None)
    with pytest.raises(AuthConfigError, match="不能同时设置"):
        check_auth_config(access_token=TOKEN, require_proxy_user=PROXY_USER)


def test_bind_safety_allows_public_host_with_require_proxy_user():
    """★ `--require-proxy-user` 本身就算一道闸：非 loopback 可以启动。"""
    check_bind_safety(
        "0.0.0.0", access_token=None, trust_proxy_auth=False, require_proxy_user=PROXY_USER
    )
    # 反面：传了空串归一化的 None 就不算闸
    with pytest.raises(AuthConfigError):
        check_bind_safety(
            "0.0.0.0", access_token=None, trust_proxy_auth=False, require_proxy_user=None
        )


def test_require_proxy_user_env_normalization():
    assert read_require_proxy_user({}) is None
    assert read_require_proxy_user({"V2_REQUIRE_PROXY_USER": ""}) is None
    assert read_require_proxy_user({"V2_REQUIRE_PROXY_USER": "   "}) is None
    assert read_require_proxy_user({"V2_REQUIRE_PROXY_USER": " owner\n"}) == "owner"
    with pytest.raises(AuthConfigError, match="太长"):
        normalize_proxy_user("o" * 65)
    with pytest.raises(AuthConfigError, match="空白或控制字符"):
        normalize_proxy_user("own er")
