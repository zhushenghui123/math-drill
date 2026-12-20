"""`structlog` 的统一配置（**一处配置，全进程生效**）。

## 为什么必须集中配置

在此之前：`model_info.py` 与 `transport.py` 各自 `structlog.get_logger()`，
而**没有任何地方 `structlog.configure()`** —— 于是走的是 structlog 的默认链
（`ConsoleRenderer` + `PrintLogger`），效果是：
  · 没有时间戳（不知道这条日志是哪一秒的）
  · 没有 `request_id` / `run_id`（串不起一次请求或一轮对话）
  · 输出形态随"是不是 TTY"不可控（生产上要 JSON 收进日志系统）

## 两种形态

    · TTY（人在看）        → `ConsoleRenderer`：一行一条，带颜色与键值对
    · 非 TTY（进日志系统）  → `JSONRenderer`：一行一个 JSON 对象

判定顺序：显式参数 > `V2_LOG_FORMAT`（`json` / `console`）> `sys.stdout.isatty()`。

## ⚠️ `cache_logger_on_first_use=False`

缓存键是"logger 名"，缓存值是**绑定后的** processor 链。生产中开着更省一点，
但测试里一旦 `configure_logging()` 换了 renderer，之前 get_logger 过的模块
（`transport` / `model_info` / `loop`）拿到的仍是旧链 —— 于是"我明明改成 JSON
了，怎么还是控制台输出"这种最难查的假象。日志性能不是瓶颈，关掉它。
"""

from __future__ import annotations

import logging
import os
import sys
import time
import uuid
from typing import Any, TextIO

import structlog

#: 访问日志用的 logger（与业务日志分开命名，方便生产上按名字分流）
access_log = structlog.get_logger("coach.access")

#: 合法的 `V2_LOG_FORMAT` 取值 → 是否 JSON。
_JSON_FORMATS = frozenset({"json", "ndjson"})
_CONSOLE_FORMATS = frozenset({"console", "text", "pretty"})


def want_json(fmt: str | None = None, *, stream: TextIO | None = None) -> bool:
    """该用 JSON 还是控制台格式（纯函数，好测）。

    判定顺序：显式 `fmt` > `V2_LOG_FORMAT` > 流是不是 TTY。
    认不出的取值**按非 TTY 的口径**（JSON）处理 —— 生产上要机器可读，
    服务器里的拼写错不该静默退回带颜色的人读格式。
    """
    value = (fmt if fmt is not None else os.environ.get("V2_LOG_FORMAT", "")).strip().lower()
    if value in _JSON_FORMATS:
        return True
    if value in _CONSOLE_FORMATS:
        return False
    target = stream if stream is not None else sys.stdout
    try:
        return not target.isatty()
    except (AttributeError, ValueError):  # 已关闭的流 / 没有 isatty 的对象
        return True


def configure_logging(
    fmt: str | None = None,
    *,
    stream: TextIO | None = None,
    level: int = logging.INFO,
) -> None:
    """配置 structlog。**进程启动时调一次**（`main.py` 的最早处）。

    `stream` 是测试注入口（把输出收进 StringIO 断言），生产不传（走 stdout）。
    """
    renderer: Any = (
        structlog.processors.JSONRenderer(ensure_ascii=False)
        if want_json(fmt, stream=stream)
        # ⚠️ `exception_formatter=structlog.dev.plain_traceback` 是**安全项**，不是口味：
        #    ConsoleRenderer 的默认 exception_formatter 是 rich 的
        #    `RichTracebackFormatter(show_locals=True)` —— 它会把 traceback 每一帧的
        #    **局部变量**打出来。HTTP 中间件的栈帧局部变量里有 `scope`（带 cookie /
        #    Authorization 头），于是任何一次未处理异常都能把凭据明文写进日志
        #    （实测约 1MB）。`plain_traceback` 只输出栈帧与行号，永远没有 locals。
        else structlog.dev.ConsoleRenderer(
            colors=False, exception_formatter=structlog.dev.plain_traceback)
    )

    structlog.configure(
        processors=[
            # 1. 把 `bound_contextvars` / `bind_contextvars` 绑上的字段并进来 ——
            #    `request_id` / `run_id` / `session_id` 就是靠它出现在每一条日志里。
            structlog.contextvars.merge_contextvars,
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso", utc=True),
            structlog.processors.StackInfoRenderer(),
            structlog.processors.format_exc_info,
            renderer,
        ],
        wrapper_class=structlog.make_filtering_bound_logger(level),
        logger_factory=structlog.PrintLoggerFactory(file=stream or sys.stdout),
        # ⚠️ 见模块文档：关掉缓存，保证 configure 之后所有 logger 一起换链。
        cache_logger_on_first_use=False,
    )

    # stdlib logging 也走**同一个** renderer：第三方库（httpx / uvicorn /
    # sqlalchemy）打的日志不该和 structlog 混出两种格式 —— 日志收集器看到
    # 一半 JSON 一半纯文本，要么整条丢弃，要么按文本硬解析。
    #
    # `ProcessorFormatter` 让"非 structlog 的 LogRecord"也过同一条 processor 链
    # （`foreign_pre_chain`），于是 httpx 的那句
    # `HTTP Request: POST ...` 也变成一行 JSON。
    formatter = structlog.stdlib.ProcessorFormatter(
        foreign_pre_chain=[
            structlog.contextvars.merge_contextvars,
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso", utc=True),
        ],
        processors=[
            structlog.stdlib.ProcessorFormatter.remove_processors_meta,
            renderer,
        ],
    )
    handler = logging.StreamHandler(stream or sys.stdout)
    handler.setFormatter(formatter)
    root = logging.getLogger()
    root.handlers = [handler]
    root.setLevel(level)
    # ⚠️ 2026-12-20 安全收口（评审 #7）：root 是 INFO ⇒ `httpx` 会把**完整请求 URL**
    #    写成一行日志（`HTTP Request: POST https://…?key=… "HTTP/1.1 200"`）。用户自填
    #    的上游地址里若带查询串/`user:pass@`，等于把凭据写进生产 JSON 日志。
    #    提高它到 WARNING：正常请求不再记，真出错（异常/4xx 的重试）还看得到。
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)


def configure_logging_for_tests(stream: TextIO, fmt: str = "json") -> None:
    """测试用：把日志收进一个可控的流（`StringIO`）。"""
    configure_logging(fmt=fmt, stream=stream)


# ============================================================
# HTTP 层的 request_id 绑定（纯 ASGI 中间件）
# ============================================================

#: 这些路径不记访问日志（SSE 事件流的"耗时"= 整条流的寿命，不是一次请求的成本）。
_SKIP_LOG_SUFFIXES = ("/events",)

#: 请求头里允许的 `X-Request-ID` 形态：够长的可见 ASCII，防"用换行/非 ASCII 污染日志"。
_REQUEST_ID_SAFE = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_.")


def _clean_request_id(raw: bytes | None) -> str | None:
    """把客户端给的 `X-Request-ID` 洗成一个安全串；不合规就丢弃（换服务器生成）。"""
    if not raw:
        return None
    try:
        text = raw.decode("ascii")
    except UnicodeDecodeError:
        return None
    text = text.strip()
    if not (8 <= len(text) <= 64):
        return None
    if any(ch not in _REQUEST_ID_SAFE for ch in text):
        return None
    return text


class RequestContextMiddleware:
    """给每个 HTTP 请求绑 `request_id`（`X-Request-ID`）+ 记一条访问日志。

    ## 为什么是**纯 ASGI 中间件**，不是 `@app.middleware("http")`

    Starlette 的 `BaseHTTPMiddleware`（`@app.middleware("http")` 的底层）会
    给响应套一层 body 转发管道。对 SSE 端点（`/api/runs/{rid}/events`）
    那是已知的破坏面：流式响应会被缓冲、取消时机也会错位 —— 而本项目
    **整个实时面都是 SSE**。纯 ASGI 中间件只碰 `http.response.start` 的
    headers，一个字节的 body 都不动。

    ## 绝不记录的东西

    不记 `Authorization` / `Cookie` / 请求体原文 / query 串 —— 前两个是凭据，
    后两个可能有用户内容。访问日志只记 `method / path / status / duration_ms`
    + `request_id`。
    """

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        raw_id: bytes | None = None
        for name, value in scope.get("headers") or ():
            if name.lower() == b"x-request-id":
                raw_id = value
                break
        request_id = _clean_request_id(raw_id) or uuid.uuid4().hex

        # ⚠️ 先 clear 再 bind：contextvars 是**任务级**的，同一 worker 里上一条
        #    请求留下的 request_id 会串到下一条（除非清掉）。
        structlog.contextvars.clear_contextvars()
        structlog.contextvars.bind_contextvars(request_id=request_id)

        method = str(scope.get("method", "?"))
        path = str(scope.get("path", "?"))

        status = 500

        async def send_with_request_id(message: dict[str, Any]) -> None:
            nonlocal status
            if message.get("type") == "http.response.start":
                status = int(message.get("status", 500))
                headers = list(message.get("headers") or [])
                headers.append((b"x-request-id", request_id.encode("ascii")))
                message = {**message, "headers": headers}
            await send(message)

        started = time.perf_counter()
        try:
            await self.app(scope, receive, send_with_request_id)
        finally:
            duration_ms = round((time.perf_counter() - started) * 1000, 2)
            if not path.endswith(_SKIP_LOG_SUFFIXES):
                access_log.info(
                    "http_request",
                    method=method,
                    path=path,
                    status=status,
                    duration_ms=duration_ms,
                )
            structlog.contextvars.clear_contextvars()


__all__ = [
    "RequestContextMiddleware",
    "configure_logging",
    "configure_logging_for_tests",
    "want_json",
]
