"""bridge/api.py —— HTTP **唯一持有者** + 进程入口（`python3 -m bridge.api`）。

规格：ARCHITECTURE §11.5（路由权威）/ §12（部署）/ §13（配置与凭据）。

规则（与文档一一对应）：
  · 自有端点恰好五个：`/api/state`、`/api/judge`、`/api/daily`、**`/api/kp`**、**`/api/attempts`**（另有引导端点 `/setup`）——
    ADR-015 决策 3 说"加鉴权路径不等于加端点"；**ADR-016 把只读端点从三个扩到五个**。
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

from bridge.auth import agent_value, session_value
from bridge.config import REPO, Config, MAX_BODY_BYTES, load_config, load_token
from bridge.drill_routes import build_router
from bridge.middleware import (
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

#: "数据库忙（写锁未释放）"的固定文案（`G10.2` 逐字；客户端按可重试语义处理）
_LOCKED_MESSAGE = "数据库忙（写锁未释放）—— 稍后重试"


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
            return json_response(503, {"error": "locked", "message": _LOCKED_MESSAGE})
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

def create_app(cfg: Config, bridge: Bridge, *, close_store_on_shutdown: bool = True) -> FastAPI:
    """装配 FastAPI 应用（`cfg` 只为文档与签名完整；一切实际取值都在 `bridge` 上）。

    ⚠️ `redirect_slashes=False`：**尾斜杠不重定向**（契约 G1.4：`/api/state/` → 404 且无 Location）。
    ⚠️ `docs_url/redoc_url/openapi_url=None`：FastAPI 默认会多挂三个端点
    （`/docs`、`/redoc`、`/openapi.json`）—— 那是**多出来的端点**，端点集合是冻结的。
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

    if close_store_on_shutdown:
        @asynccontextmanager
        async def lifespan(_app: FastAPI):
            # 关闭时把连接还干净（`Store.close()` 幂等；片 5 起这里还要收教练的引擎）
            try:
                yield
            finally:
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
    registry = Registry(repo, phase=phase)
    registry.load_all()
    return cfg, Bridge(cfg, token, store, registry)


def main() -> int:
    """进程入口：`python3 -m bridge.api`（绑定与端口只读 config/server.toml）。"""
    # ⚠️ **最早处**配置日志：之后的每一行（含 uvicorn 的）都要用同一套链。
    #    给 uvicorn 传 `log_config=None` 才不会被它的默认 logging 配置顶掉。
    configure_logging()
    cfg, bridge = build()
    app = create_app(cfg, bridge)
    log.info("server.starting", host=cfg.bind_host, port=cfg.port,
             modules=len(bridge.registry.loaded), static_root=str(bridge.static_root))
    uvicorn.run(app, host=cfg.bind_host, port=cfg.port, log_config=None, access_log=False)
    return 0


#: 对外名字（**显式 re-export**：`dsh/README.md` 的离线命令按 `bridge.api.load_config /
#: load_token / agent_value` 取；`tests/` 按 `Bridge` / `UserScopedStore` 取）。
#: 写在这里而不是散落的 `noqa` 注释上：注释会被下一次编辑悄悄删掉，`__all__` 是声明。
__all__ = [
    "Bridge", "Config", "RateLimiter", "UserScopedStore",
    "agent_value", "build", "configure_logging", "create_app", "install_exception_handlers",
    "load_config", "load_token", "main", "session_value",
]


if __name__ == "__main__":
    import sys

    sys.exit(main())
