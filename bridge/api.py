"""bridge/api.py —— HTTP **唯一持有者** + 进程入口（`python3 -m bridge.api`）。

规格：ARCHITECTURE §11.5（路由权威）/ §12（部署）/ §13（配置与凭据）。

规则（与文档一一对应）：
  · 自有端点恰好七个：`/api/state`、`/api/judge`、`/api/daily`、**`/api/kp`**、**`/api/attempts`**、
    **`/api/question`**、**`/api/settings`**（另有引导端点 `/setup`）——
    ADR-015 决策 3 说"加鉴权路径不等于加端点"；**ADR-016 把只读端点从三个扩到五个**；
    **ADR-063 加单题面与设置写口（两处都只给 browser 会话）**。
    改了端点集合 ⇒ 要同批改的**活载体名单以 ADR-016 代价 1 为准**（实测 6 处：本行只是其中之一），
    此处不再自列名单（旧版本自列的"三处"与 ADR 的"四处"、实测的"六处"三份互不相同，是 2026-10-07 复核 F2）。
  · `/api/*` 与 `/m/*` 一律过 **凭据门 + 限速**；凭据 = 浏览器会话 cookie **或** 服务间 Bearer，
    二者**互不可替代**；`/setup` 是**唯一不过门**的例外（它就是换凭证的入口）
  · 模块路由 `/m/<模块>/<rpc>` 的**入参** = JSON body ⊕ 查询串（同名查询串优先，ADR-017 决策 6）；
    当前已落地的模块路由只有 `qbank`（题库浏览，ADR-017）—— 它**不是**自有端点，端点集合不受影响
  · 静态面（`/`、`/assets/*`）**匿名可读**；`tests/**` 与任何 dotfile → **403**
  · 次序：先路径合法性（越权 → 403），后鉴权（`/api/*`、`/m/*` **无任何凭据**（cookie 或 Bearer）→ 401）
  · token 从 `MATH_DRILL_TOKEN_FILE` 指向的文件读；**缺失或为空 → 拒绝启动**（fail-closed）
  · 会话 cookie = 派生值 `HMAC-SHA256(key=token, msg="md-session-v1")`（零存储；轮换 token 即失效）
  · 服务间凭据 = 派生值 `HMAC-SHA256(key=token, msg="md-agent-v1")`（**域分离**：与 cookie 同源不同域，
    互不可推导 / 互不可替代；ADR-015 决策 3 —— 轮换 token ⇒ 两条一起失效）
  · 限速桶键按**身份**（§13.1 注①）：浏览器与未鉴权 → `ip:<来源>`；服务间 → `agent:<sha256[:16]>`
    （桶表内**不存凭据原文**）；`/setup` 仍按来源 IP（鉴权前的引导入口）
  · 绑定与端口只读 `config/server.toml`，**没有** CLI / env 覆盖

## 这个文件在片 4 之后**只做装配**（分层见 `docs/ARCHITECTURE.md` §11.5）

    bridge/config.py        config/server.toml → 校验过的 Config（pydantic-settings）
    bridge/auth.py          凭据派生 + 身份判定单点（cookie 合并 / Bearer / Remote-User）
    bridge/middleware.py    纯 ASGI 中间件 + 限速（limits）+ JSON 响应构造
    bridge/static.py        静态面合法性与 MIME
    bridge/service.py       业务数据面（Bridge / UserScopedStore）
    bridge/drill_routes.py  路由（HTTP 细节 → service 调用）
    bridge/api.py          ← 你在这里：装配 + 异常处理器 + 进程入口

⚠️ **`X-Request-ID` 与「HEAD 只回头不回 body」在 `RequestContextMiddleware`（最外层）**：
它们要对 200/401/404/429/500 **每一个**响应生效，只能由一个包住全部的东西来加。
"""

from __future__ import annotations

import asyncio
import contextlib
import sqlite3
import traceback
from contextlib import asynccontextmanager
from pathlib import Path

import structlog
import uvicorn
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import Response
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.routing import Mount, get_route_path

from bridge.auth import agent_value, session_value
from bridge.config import REPO, Config, MAX_BODY_BYTES, load_config, load_token
from bridge.drill_routes import build_router
from bridge.middleware import (
    LOCKED_MESSAGE,
    DrillGateMiddleware,
    RateLimiter,
    RequestContextMiddleware,
    is_busy_error,
    json_response,
)
from bridge.service import Bridge, UserScopedStore
from coach.logging_setup import configure_logging
from core.registry import Registry
from core.store import Store
from contracts.answer_types import ErrorCode

log = structlog.get_logger("bridge.server")

# ---------------------------------------------------------------- 异常 → 契约形状

def install_exception_handlers(app: FastAPI) -> None:
    """把"异常"翻成契约里的四种错误体（**不许出现纯文本、不许出现 422**）。

    | 情况 | 契约 |
    |---|---|
    | 路径不存在 / **方法不对** | `404 {"error":"not_found"}`（旧实现里方法不对也是 404，不是 405） |
    | 入参或请求体不合法（含 FastAPI 自己的校验失败） | `400 {"error":"malformed_request","message":…}` |
    | `sqlite3.OperationalError` 含 busy/locked | `503 {"error":"locked","message":…}`（可重试） |
    | 其它 `OperationalError`（表没了/库坏了）| `500 {"error":"internal"}`（**不是**可重试语义） |
    | 其余未预期异常 | `500 {"error":"internal"}` |
    """

    @app.exception_handler(StarletteHTTPException)
    async def _http_exc(request: Request, exc: StarletteHTTPException) -> Response:
        # ⚠️ 405 也折成 404：旧实现是手写 `if method == ...` 判断，方法不对就落到
        #    末尾的 404 not_found（契约 G1.1 / G1.2 / G1.3 逐条咬住）。Starlette 默认
        #    给 405 + Allow 头 —— 那会是一个"多出来的行为"，不是"更好的行为"。
        code = 404 if exc.status_code in (404, 405) else exc.status_code
        body = {"error": "not_found"} if code == 404 else {"error": "internal"}
        return json_response(code, body)

    @app.exception_handler(RequestValidationError)
    async def _validation(request: Request, exc: RequestValidationError) -> Response:
        # FastAPI 的默认行为是 **422** + `{"detail": [...]}`；这一面永远不该出 422。
        return json_response(400, {"error": ErrorCode.MALFORMED_REQUEST.value,
                                  "message": "入参不合法"})

    @app.exception_handler(ValueError)                # 含 MalformedRequest
    async def _malformed(request: Request, exc: ValueError) -> Response:
        return json_response(400, {"error": ErrorCode.MALFORMED_REQUEST.value,
                                  "message": str(exc)})

    @app.exception_handler(sqlite3.OperationalError)
    async def _sqlite(request: Request, exc: sqlite3.OperationalError) -> Response:
        if is_busy_error(exc):
            log.warning("db_busy", path=request.url.path, error=str(exc))
            return json_response(503, {"error": "locked", "message": LOCKED_MESSAGE})
        # 结构性故障（表缺失/库损坏/迁移没跑）：**不是**"稍后重试"能好的事
        log.error("db_error", path=request.url.path, error=str(exc),
                  trace=traceback.format_exc())
        return json_response(500, {"error": "internal"})

    @app.exception_handler(Exception)
    async def _unhandled(request: Request, exc: Exception) -> Response:
        # 注册了 Exception 处理器之后 Starlette 的 ServerErrorMiddleware 会用它
        #（否则默认给的是**纯文本** "Internal Server Error"），随后它仍会 re-raise，
        # 由 `RequestContextMiddleware` 记日志并确认"不重复发第二个响应"。
        log.error("unhandled", path=request.url.path, error=type(exc).__name__,
                  trace=traceback.format_exc())
        return json_response(500, {"error": "internal"})


# ---------------------------------------------------------------- 装配

def _raw_tail(raw: bytes, decoded_chars: int) -> bytes:
    """跳过 `raw_path` 里对应 `decoded_chars` 个**解码后字符**的前缀，返回剩余字节。

    ⚠️ 为什么不能直接拿 `root_path.encode()` 当字面量比：
    同一条路径有不止一种写法 —— `%63oach-api` 解码后就是 `coach-api`，
    但 `raw.startswith(b"/coach-api")` 不命中。字面量比较不命中时要么漏剥
    （`b"/api" + raw` → `/api/%63oach-api/...`，`path` 对、`raw_path` 错位），
    要么剥错位置。按"解码后字符数"走一遍没有这个歧义：
    `%XX` 三字节算一个字符，其余一字节算一个字符。
    """
    i = 0
    n = len(raw)
    consumed = 0
    while consumed < decoded_chars and i < n:
        if raw[i:i + 1] == b"%" and i + 2 < n:
            i += 3
        else:
            i += 1
        consumed += 1
    return raw[i:]


class CoachApiMount:
    """把 `/coach-api/<x>` 交给教练 app 的 `/api/<x>`（**冻结的前端**请求的就是这个形状）。

    ## 为什么不直接 `app.mount("/coach-api", coach_app)`（实测会 404）

    冻结的前端只认一个前缀：`COACH_API_PREFIX + path`，而 `path` 是 `/sessions`、
    `/meta`、`/runs/<id>/events`（**没有** `/api` 这一段）。反代时代这一次改写是 Caddy 干的
    （`uri strip_prefix /coach-api` + `rewrite * /api{path}`）；**合成一个进程之后改写必须进进程**，
    否则前端每一条请求都会 404，而且看起来像"教练没挂上"。

    ## ⚠️ Starlette 1.x 的 `Mount` **不再改写 `scope["path"]`**

    它把"剥掉的那段"体现在 `scope["root_path"]` 上（`root_path = 旧 root_path + 匹配前缀`），
    子路由再相对 `root_path` 求 route path。所以这里不能读 `scope["path"]` 当剩余段，
    要用 `get_route_path(scope)`（= `path` 去掉 `root_path` 前缀）。**这条是实测的**：
    照旧写法（`scope["path"]` 直接拼）会得到 `/api/coach-api/auth/status` → 一路 404。

    另外：`Mount` 的子 app **不会**跑自己的 lifespan（Starlette 只跑顶层 app 的那份），
    所以教练的崩溃恢复 / 模型探测 / 关停清理由统一 lifespan 直接调
    `coach.main.coach_lifespan(state)`。
    """

    def __init__(self, app) -> None:                     # noqa: ANN001 —— 教练的 FastAPI 应用
        self.app = app

    async def __call__(self, scope, receive, send) -> None:   # noqa: ANN001
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        rest = get_route_path(scope) or "/"
        if not rest.startswith("/"):
            rest = "/" + rest
        # `root_path` 就是 Mount 匹配到的那个前缀（本案 = `/coach-api`）；`raw_path` 的
        # 剥法必须与 `path` 完全一致，否则两者错位。
        root_path = scope.get("root_path", "") or ""
        rewritten = {**scope, "path": "/api" + rest,
                     # 还原成挂载前的 root_path：教练 app 的路由是绝对路径（`/api/...`），
                     # 让它带着 `/coach-api` 的 root_path 去匹配只会绕远（且 `url_for` 会算错）
                     "root_path": scope.get("app_root_path", "") or ""}
        raw = scope.get("raw_path")
        if raw is not None:
            # ⚠️ Starlette 1.x 的 `Mount` **也不改写 `raw_path`**（与 `path` 同一条实测）：
            #    它还是 `b"/coach-api/auth/status"`，直接 `b"/api" + raw` 会拼成
            #    `b"/api/coach-api/auth/status"` —— `path` 对了、`raw_path` 错位。
            #    先剥前缀再拼。`raw_path` 是**已编码**字节，所以剥的是前缀的字节形态，
            #    尾部（`%20` 等编码）原样保留。
            tail = _raw_tail(raw, len(root_path))
            # 剩余段为空时 `path` 被补了个 `/`（`rest or "/"`）—— `raw_path` 跟着补，
            # 否则 `raw_path` 与 `path` 在这一处又不一致
            rewritten["raw_path"] = b"/api" + (tail or b"/")
        await self.app(rewritten, receive, send)


def create_app(cfg: Config, bridge: Bridge, *, close_store_on_shutdown: bool = True,
               coach_state=None) -> FastAPI:                   # noqa: ANN001
    """装配 FastAPI 应用（`cfg` 只为文档与签名完整；一切实际取值都在 `bridge` 上）。

    ⚠️ `redirect_slashes=False`：**尾斜杠不重定向**（契约 G1.4：`/api/state/` → 404 且无 Location）。
    ⚠️ `docs_url/redoc_url/openapi_url=None`：FastAPI 默认会多挂三个端点
    （`/docs`、`/redoc`、`/openapi.json`）—— 那是**多出来的端点**，端点集合是冻结的。
    ⚠️ `coach_state` 非空 ⇒ 同一个进程里再挂 `/coach-api/*`（片 5 的单进程合流）。
    """
    app = FastAPI(
        title="math-drill", version="0.2.0",
        redirect_slashes=False,
        docs_url=None, redoc_url=None, openapi_url=None,
    )

    install_exception_handlers(app)
    app.include_router(build_router(bridge))

    # ⚠️ 中间件的**加入顺序**即执行顺序的镜像：`add_middleware` 每次插到最前，
    #    于是**后加的在最外层**。这里要的次序是
    #    RequestContext（X-Request-ID / 日志 / HEAD / 兜底 500）
    #      → DrillGate（限速 → 鉴权 → 请求体）
    #      → 路由
    app.add_middleware(DrillGateMiddleware, bridge=bridge, max_body=MAX_BODY_BYTES)
    app.add_middleware(RequestContextMiddleware)

    if coach_state is not None:
        # ⚠️ 必须 `insert(0, ...)` 到路由表**最前面**：研数那条静态兜底路由是
        #    `/{full_path:path}`（吃下一切路径），mount 追加在后面就永远匹配不到 ⇒
        #    `/coach-api/*` 会全部变成 `404 {"error":"not_found"}`（且看起来像"没挂上"）。
        from coach.api import create_app as create_coach_app

        app.router.routes.insert(
            0, Mount("/coach-api", app=CoachApiMount(create_coach_app(coach_state)))
        )

    if close_store_on_shutdown or coach_state is not None:
        @asynccontextmanager
        async def lifespan(_app: FastAPI):
            """统一 lifespan：教练的启动/关停 + 研数 store 的收尾。

            ⚠️ 教练那半段**直接复用** `coach.main.coach_lifespan`（崩溃恢复、模型探测、
            优雅关闭活跃 Run、还 http client、`engine.dispose()`）—— 统一进程里自己
            再写一份的话，那些修复只会在一半路径上生效。
            """
            store_ctx = contextlib.nullcontext()
            if coach_state is not None:
                from coach.main import coach_lifespan

                store_ctx = coach_lifespan(coach_state)(_app)
            try:
                async with store_ctx:                    # type: ignore[attr-defined]
                    yield
            finally:
                if close_store_on_shutdown:
                    with contextlib.suppress(Exception):
                        bridge.store.close()

        app.router.lifespan_context = lifespan

    return app


def build(repo: Path | str = REPO, *, phase: str = "1") -> tuple[Config, Bridge]:
    """装配：配置 + token + store + registry（启动失败即抛，不给半活状态）。"""
    repo = Path(repo)
    cfg = load_config(repo)
    token = load_token(cfg)
    store = Store(cfg.data_dir)
    try:
        registry = Registry(repo, phase=phase)
        registry.load_all()
    except BaseException:
        # registry 装不起来（模块坏了 / 相位不匹配）⇒ 别把 store 的连接晾在那儿
        with contextlib.suppress(Exception):
            store.close()
        raise
    return cfg, Bridge(cfg, token, store, registry)


async def build_coach_state(cfg: Config, bridge: Bridge):
    """建教练的 `AppState`（**单进程合流**：`/coach-api/*` 用得上它）。

    库文件是 `data_dir/coach.db` —— 与 `math-drill.db` **分开两个文件**：
    两域各有自己的迁移账本（`schema_version` vs `PRAGMA user_version`）与并发假设
    （前者一线程一连接 + `BEGIN IMMEDIATE`，后者 SQLAlchemy 异步池），
    合表 = 两套迁移争一个版本号。

    基线（`coach.api.build_state`）已经做了：异步引擎 + PRAGMA + `ensure_schema`
    fail-closed 自检 + EventBus/EventLog/ActiveRunBuffer/RunManager。
    这里再补三件**统一进程**必须做的事：

      ① 鉴权配置（与教练独立进程**同一套语义**：口令 or 反代 `Remote-User`，
         互斥、fail-closed；非 loopback 且没有任何凭据 ⇒ 拒启）
      ② 研数工具挂**进程内适配器**（`bridge/coach_adapter.py`），不再是 HTTP 客户端
      ③ `V2_*` 环境变量接线（上游/模型/密钥/额外头/探针/审批超时）——
         **必须在 ② 之后**：注册工具会重置 `state.registry`，探针挂早了会被清掉
    """
    from coach.api import build_state
    from coach.auth import (
        AuthConfigError,
        check_auth_config,
        check_bind_safety,
        read_access_token,
        read_proxy_policy,
        read_require_proxy_user,
    )
    from coach.main import apply_env_configuration
    from bridge.coach_adapter import configure_coach_math_tools

    # ⚠️ **先校鉴权、后建库**（与 `coach/main.py` 同序）：反过来会先造出空
    #    `coach.db` 并拉起 `aiosqlite` 的 `_connection_worker` 线程，然后才因
    #    `V2_ACCESS_TOKEN` / `V2_REQUIRE_PROXY_USER` 互斥而 `SystemExit` ——
    #    那个线程没有回收路径，空库还会干扰"要不要跑迁移"的判断。
    try:
        access_token = read_access_token()
        require_proxy_user = read_require_proxy_user()
        proxy_policy = read_proxy_policy()          # 多用户（ADR-064）：V2_PROXY_USERS / V2_ADMIN_USERS
        check_auth_config(access_token=access_token, require_proxy_user=require_proxy_user,
                          proxy_policy=proxy_policy)
        check_bind_safety(cfg.bind_host, access_token=access_token,
                          trust_proxy_auth=False, require_proxy_user=require_proxy_user,
                          proxy_policy=proxy_policy)
    except AuthConfigError as exc:
        # 只报配置问题本身（路径/八进制权限/歧义），不回显口令内容
        raise SystemExit(f"教练侧鉴权配置有问题：{exc}") from None

    state = await build_state(str(Path(cfg.data_dir) / "coach.db"))
    try:
        state.access_token = access_token
        state.require_proxy_user = require_proxy_user
        state._proxy_policy = proxy_policy
        # `Remote-User` → bridge 侧 user id：与 `bridge/auth.py` 的 `_map_owner` **同一个口径**
        # （`zhu` → `owner`）。两边不一致的话，教练读到的与研数写回的会落在两个不同的人名下。
        owner_user = getattr(cfg, "owner_user", "owner")
        state.user_map = (lambda name, _o=owner_user: "owner" if name == _o else name)
        detail = configure_coach_math_tools(state, bridge)
        log.info("coach.math_tools", detail=detail)
        apply_env_configuration(state)
    except BaseException:
        # 建完再炸（工具接线 / `V2_*` 解析）⇒ 必须把 engine 与 httpx 客户端收回去，
        # 否则 aiosqlite 线程与未关闭的客户端留在进程里（启动失败路径最容易漏）。
        await _dispose_coach_state(state)
        raise
    return state


async def _dispose_coach_state(state) -> None:      # noqa: ANN001
    """启动失败的收尾：关掉异步引擎与 httpx 客户端（**不**吞掉原始异常）。"""
    with contextlib.suppress(Exception):
        await state.http_client.aclose()
    with contextlib.suppress(Exception):
        await state.engine.dispose()


async def amain() -> int:
    """`main()` 的异步本体：**建 store/registry/教练状态 + 起 uvicorn 全在一个事件循环里**。"""
    cfg, bridge = build()
    try:
        coach_state = await build_coach_state(cfg, bridge)
    except BaseException:
        with contextlib.suppress(Exception):
            bridge.store.close()
        raise
    app = create_app(cfg, bridge, coach_state=coach_state)
    log.info("server.starting", host=cfg.bind_host, port=cfg.port,
             modules=len(bridge.registry.loaded), static_root=str(bridge.static_root),
             coach="mounted at /coach-api")
    # ⚠️ proxy_headers=False 必须：uvicorn 默认 True 会把 X-Forwarded-For 写进
    #    scope["client"]，bridge 的边缘身份分支判的是 `ctx.client_ip == 127.0.0.1`
    #    （见 bridge/auth.py TRUSTED_EDGE_ADDR）⇒ 真实浏览器经 Caddy 进来时
    #    client 成了公网 IP，Remote-User 被丢掉 ⇒ 全站 401（2026-12-21 线上实测：
    #    加一个 `X-Forwarded-For` 头打 8081 的 /api/state 就从 200 变 401）。
    #    代价：匿名桶（ip:127.0.0.1）退化成共享桶；匿名请求本就过不了 forward_auth。
    server = uvicorn.Server(uvicorn.Config(app, host=cfg.bind_host, port=cfg.port,
                                           log_config=None, access_log=False,
                                           proxy_headers=False))
    await server.serve()
    return 0


def main() -> int:
    """进程入口：`python3 -m bridge.api`（绑定与端口只读 config/server.toml）。"""
    # ⚠️ **最早处**配置日志：之后的每一行（含 uvicorn 的）都要用同一套链。
    #    给 uvicorn 传 `log_config=None` 才不会被它的默认 logging 配置顶掉。
    configure_logging()
    return asyncio.run(amain())


#: 对外名字（**显式 re-export**：`dsh/README.md` 的离线命令按 `bridge.api.load_config /
#: load_token / agent_value` 取；`tests/` 按 `Bridge` / `UserScopedStore` 取）。
#: 写在这里而不是散落的 `noqa` 注释上：注释会被下一次编辑悄悄删掉，`__all__` 是声明。
__all__ = [
    "Bridge", "CoachApiMount", "Config", "RateLimiter", "UserScopedStore",
    "agent_value", "amain", "build", "build_coach_state", "configure_logging",
    "create_app", "install_exception_handlers", "load_config", "load_token", "main",
    "session_value",
]


if __name__ == "__main__":
    import sys

    sys.exit(main())
