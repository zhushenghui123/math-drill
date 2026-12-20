"""bridge/middleware.py —— HTTP 面的公共件：JSON 响应、限速、两个**纯 ASGI** 中间件。

## 为什么中间件必须是纯 ASGI（红线，不是口味）

`@app.middleware("http")` 与 `starlette.middleware.base.BaseHTTPMiddleware`
会**整块吃掉响应体**再重发 —— 片 5 之后同一个进程里挂着教练的 SSE 流
（`/coach-api/…/events`），那层缓冲会把"实时帧"变成"结束时一次性吐出来"，
表现为**前端一个字都不出、直到对话结束才刷出来**。而且它不报错。
所以这里两个中间件都自己实现 `__call__(scope, receive, send)`，
只**旁路观察/改写**消息，绝不缓冲 `http.response.body`。

## 次序（这个次序本身就是契约，见 §2.5）

    429（限速，既不看凭据也不读体）
     → 401（凭据门：cookie 或服务间 Bearer，二选一）
     → 400（请求体超限 / 不是合法 JSON）

旧实现是 `_dispatch` 里的三段 `if` 顺序；换成中间件之后同一个次序由**同一个文件**
保证：`DrillGateMiddleware` 里三段代码的先后就是它。

## JSON 字节只在这个文件里拼一次

中间的 401/429/400 与路由的 200/404/409/500 共用 `json_bytes()`。分两处各拼一份
就是 Content-Type 漂移的开始（旧代码里的 `application/json; charset=utf-8` 是
逐条用例咬住的：少 `charset` 就是破契约）。
"""

from __future__ import annotations

import json
import sqlite3
import time
import traceback
import uuid
from typing import Any, Awaitable, Callable, MutableMapping
from urllib.parse import urlsplit

import structlog
from limits import RateLimitItemPerMinute, RateLimitItemPerSecond
from limits.storage import MemoryStorage
from limits.strategies import FixedWindowRateLimiter
from starlette.concurrency import run_in_threadpool
from starlette.responses import Response

from bridge.auth import Principal, context_from_scope, decide_without_lookup, resolve_principal
from bridge.config import MAX_BODY_BYTES

Scope = MutableMapping[str, Any]
Message = MutableMapping[str, Any]
Receive = Callable[[], Awaitable[Message]]
Send = Callable[[Message], Awaitable[None]]

#: 研数的 JSON 响应固定 Content-Type（错误体也一样 —— 契约逐条咬这个字符串）
JSON_CT = "application/json; charset=utf-8"

access_log = structlog.get_logger("bridge.access")

#: 与 `bridge/api.py` **同名**的 logger —— 闸门里的 db_busy / db_error 与异常处理器
#: 那两条落在同一个事件流里（同一个 `event` 名，日志侧不用区分"哪一层报的"）。
log = structlog.get_logger("bridge.server")

#: "数据库忙（写锁未释放）"的固定文案（`G10.2` 逐字；客户端按可重试语义处理）。
#: **单源**：api.py 的异常处理器与闸门里这份 503 用的是同一句话。
LOCKED_MESSAGE = "数据库忙（写锁未释放）—— 稍后重试"


class MalformedRequest(ValueError):
    """入参/请求体不合法 → 400 `malformed_request`（承旧 `ValueError` 的语义档位）。

    继承 `ValueError` 是有意的：模块 rpc 侧一直用 `ValueError` 表示"入参不合法"
    （ADR-018 起有写 rpc，需要 400 这个档位），两边的语义因此合流到同一个处理器。
    """


def json_bytes(body: Any) -> bytes:
    """`ensure_ascii=False` 必须留（中文 message 要可读）；分隔符用默认值。"""
    return json.dumps(body, ensure_ascii=False).encode("utf-8")


def json_response(status: int, body: Any, *,
                  headers: dict[str, str] | None = None) -> Response:
    """研数侧唯一的 JSON 响应构造器（固定 `application/json; charset=utf-8`）。

    ⚠️ `int(status)` 不是洁癖：调用点传的多半是 `HTTPStatus.NOT_FOUND` 这类**枚举**，
    它是 `int` 的子类 ⇒ 一路活到 `http.response.start` 的 `status`，于是访问日志里
    打出 `status=<HTTPStatus.NOT_FOUND: 404>`（结构化日志的消费方拿到的是个 repr 串，
    按数字过滤/聚合直接失效）。在**唯一**构造器上归一到 `int` 是一处治完。
    """
    return Response(content=json_bytes(body), status_code=int(status),
                    media_type=JSON_CT, headers=headers)


def access_path(raw_path: str) -> str:
    """日志里只留路径本体：**一律抹掉 query 串**（`?t=<主 token>` 曾明文写进生产日志）。

    不是只对 `/setup` 特判 —— 任何将来的带敏感参数的端点自动受保护。
    """
    return raw_path.split("?", 1)[0]


# ---------------------------------------------------------------- 限速

class RateLimiter:
    """固定窗口限速（`limits` 的 `MemoryStorage` + `FixedWindowRateLimiter`）。

    · `/api/*` 与 `/m/*`：**计全部请求**（不论成败）—— `hit_api` 每次调用都计数
    · `/setup`：**只计失败**（成功即清零），窗口内超限 → 429

    ## 为什么换掉自研的那个 dict

    旧实现是 `dict[str, tuple[float, int]]`：**无锁**（多线程 Uvicorn 下并发写）、
    **无淘汰**（每个不同 IP 永久留一行，慢速扫段子就能把它撑爆）。
    `limits` 是 slowapi 的底座，就是为这两件事写的；语义（固定窗口）保持不变。
    """

    def __init__(self, api_per_minute: int, setup_max_failures: int,
                 window_seconds: int) -> None:
        self.api_limit = api_per_minute
        self.setup_limit = setup_max_failures
        self.window = window_seconds
        #: 两个桶各用一份 storage：`/setup` 的成功要"清零"只清自己那本账
        self._api_storage = MemoryStorage()
        self._api = FixedWindowRateLimiter(self._api_storage)
        self._api_item = RateLimitItemPerMinute(api_per_minute, namespace="md-api")
        self._setup_storage = MemoryStorage()
        self._setup_item = RateLimitItemPerSecond(setup_max_failures,
                                                  multiples=window_seconds,
                                                  namespace="md-setup")

    # ---- /api/* 与 /m/*
    def hit_api(self, bucket: str) -> bool:
        """返回 True 表示放行；False = 429。`bucket` 由 `resolve_principal` 单点构造。"""
        return bool(self._api.hit(self._api_item, bucket))

    # ---- /setup（只计失败）
    def blocked_setup(self, ip: str) -> bool:
        """窗口内的失败次数是否已达上限（**只看不记**）。"""
        return self._setup_count(ip) >= self.setup_limit

    def record_setup_failure(self, ip: str) -> None:
        self._setup_storage.incr(self._setup_item.key_for(ip),
                                 expiry=float(self.window), amount=1)

    def clear_setup(self, ip: str) -> None:
        """成功即清零（旧实现是 `pop(ip)` —— 这里用"减掉已记次数"达到同一效果）。"""
        n = self._setup_count(ip)
        if n:
            self._setup_storage.decr(self._setup_item.key_for(ip), n)

    def _setup_count(self, ip: str) -> int:
        return int(self._setup_storage.get(self._setup_item.key_for(ip)) or 0)

    # ---- 诊断（测试与排障用；**不参与限速判定**）
    def api_bucket_ids(self) -> list[str]:
        """当前窗口里出现过的桶标识（`ip:x` / `agent:<hash16>`，**不含凭据原文**）。

        实现上读 `limits` 的 storage 键表再剥掉包装：**不自建第二份簿记**
        （再建一份"永不淘汰的 dict"正是被替换掉的那个东西）。
        """
        out: list[str] = []
        raw = getattr(self._api_storage, "storage", None)
        if isinstance(raw, dict):
            prefix = self._api_item.namespace + "/"
            for key in list(raw):
                if not key.startswith(prefix):
                    continue
                rest = key[len(prefix):]
                parts = rest.split("/")
                # `<bucket>/<amount>/<multiples>/<granularity>` → 桶标识在这之前
                if len(parts) >= 4:
                    out.append("/".join(parts[:-3]))
        return out


# ---------------------------------------------------------------- 中间件

#: 闸门只管这两类前缀（静态面与 `/setup` 自身有别的规则）
GATE_PREFIXES = ("/api/", "/m/")

#: 教练面（`/coach-api/*`，同一进程内 mount，见 `bridge/api.py`）**只吃限速**、不过研数凭据门。
#: 为什么：教练有自己的鉴权（口令 / 反代 Remote-User，`/coach-api/auth/status` 就是给前端
#: 探状态的），加研数的 cookie/Bearer 门会把教练前端整条打断；但**限速它一条都没有**
#: （`GATE_PREFIXES` 不含它）⇒ 一个脚本可以把同进程里的 SSE 与 SQLite 打满。
#: 桶键加上 `coach:` 前缀：与研数面的额度**分开算**（同一个用户刷研数的接口不该把教练饿死）。
COACH_GATE_PREFIX = "/coach-api/"
COACH_BUCKET_PREFIX = "coach:"

#: 会改状态的 HTTP 方法（Origin 闸只管这些；GET/HEAD 是安全方法）
WRITE_METHODS = ("POST", "PUT", "PATCH", "DELETE")


def _origin_ok(scope: Scope) -> bool:
    """写方法的**同源检查**（CSRF 的第二道；第一道是 `/m/*` 写 rpc 不许 GET）。

    判据只有一条：**带了 `Origin` 就必须与 `Host` 同源**（大小写不敏感的 netloc 比较；
    `Origin: null` 与解析不出 scheme/netloc 的一律当不同源）。
    - 缺 `Origin` ⇒ **放行**：现代浏览器对跨站写请求必带 `Origin`，而 curl / 测试 / 同机
      脚本不带；为了拒它们而误伤本地工具不划算（这条与 `coach/api.py:_check_origin`
      同口径，那边也只在 Origin 存在时判）。
    - 同源的 `https://math.zhu2006.xyz` 与 `https://math.zhu2006.xyz:8443` 都能过：
      比的是 `Origin.netloc` 与 `Host`（Caddy 原样透传 Host，含端口）。
    """
    origin = host = None
    for key, value in scope.get("headers") or ():
        name = key.lower()
        if name == b"origin":
            origin = value.decode("latin-1").strip()
        elif name == b"host":
            host = value.decode("latin-1").strip()
    if not origin:
        return True
    try:
        parts = urlsplit(origin)
    except ValueError:
        return False
    if parts.scheme not in ("http", "https") or not parts.netloc or not host:
        return False
    return parts.netloc.lower() == host.lower()

#: 请求 ID 的合法形状（进头、进日志 ⇒ 不接受任意长/任意控制字符）
_RID_OK = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-")


def _request_id(scope: Scope) -> str:
    """沿用客户端给的 `X-Request-ID`（如果它的形状安全），否则现造一个。"""
    for k, v in scope.get("headers") or ():
        if k.lower() == b"x-request-id":
            got = v.decode("latin-1").strip()
            if 0 < len(got) <= 64 and all(ch in _RID_OK for ch in got):
                return got
    return uuid.uuid4().hex


class RequestContextMiddleware:
    """最外层：`X-Request-ID` + 访问日志 + 兜底 500（**全响应**都带这三个待遇）。

    为什么放最外层：401/429/400 由内层的闸门产出、404 由路由产出、500 由兜底产出 ——
    `X-Request-ID` 要在**所有**这些响应上都出现（契约 NEW · G10.1），
    所以只能在一个"包住全部"的地方加：`http.response.start` 的 send 包装器。

    顺带在这里做两件全局小事：
      · **HEAD 掐掉 body**：Starlette/FastAPI 的响应不管方法都会发 body，
        而 h11 对 HEAD 发 body 会直接 LocalProtocolError。掐在这里一处，
        比在每个路由里各记一次 `if method == HEAD` 可靠。
      · **兜底 500**：路由里没被接住的异常 → `{"error":"internal"}`（绝不纯文本）。
    """

    def __init__(self, app, *, log=None) -> None:
        self.app = app
        self.log = log or access_log

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        method = str(scope.get("method", "GET"))
        path = access_path(str(scope.get("path", "")))
        rid = _request_id(scope)
        started = time.perf_counter()
        seen: dict[str, Any] = {"status": None, "started": False, "rid": rid}

        # 把 rid **注入进请求头**：下游还有自己的日志中间件（教练的
        # `coach/logging_setup` 就有一个），它拿不到这个 id 就会再造一个 ——
        # 于是同一次请求出现两个 `request_id`（实测：响应头的那个只能对上内层日志，
        # 按响应头去 grep `/var/log/math-drill.log` 找不到外层 `http.access` 那条）。
        # 先摘掉客户端那个（此刻已通过形状校验的 rid 就是唯一真值）。
        req_headers = [(k, v) for k, v in (scope.get("headers") or [])
                       if k.lower() != b"x-request-id"]
        req_headers.append((b"x-request-id", rid.encode("latin-1")))
        scope = {**scope, "headers": req_headers}

        async def send_wrapper(message: Message) -> None:
            if message.get("type") == "http.response.start":
                seen["started"] = True
                seen["status"] = message.get("status")
                headers = list(message.get("headers") or ())
                got = next((v.decode("latin-1") for k, v in headers
                            if k.lower() == b"x-request-id"), "")
                if got:
                    # 下游自己设了头 ⇒ 以它为准（日志与响应头必须是同一个 id）
                    seen["rid"] = got
                else:
                    headers.append((b"x-request-id", rid.encode("latin-1")))
                message = {**message, "headers": headers}
            elif message.get("type") == "http.response.body" and method == "HEAD":
                message = {**message, "body": b""}
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        except Exception:                       # noqa: BLE001 —— 兜底就是它的职责
            # ⚠️ **绝不 `log.exception(...)`**：那会把异常对象（连同 traceback）交给
            #    渲染器。structlog 默认链里 `ConsoleRenderer` 的 exception_formatter 是
            #    `RichTracebackFormatter(show_locals=True)` —— 它 dump 栈帧的**局部变量**，
            #    而这里的局部变量就是 `scope`（含 `Cookie: md_session=…` /
            #    `Authorization: Bearer …`）：实测一次异常刷出约 1MB 的凭据明文。
            #    `traceback.format_exc()` 的**字符串**里没有局部变量 ⇒ 只带栈与行号。
            self.log.error("http.unhandled", method=method, path=path,
                           request_id=seen["rid"], trace=traceback.format_exc())
            if not seen["started"]:
                # 还没发过头 ⇒ 还能给一个合规的 500（已发过头时**绝不能**再发第二个响应）
                await json_response(500, {"error": "internal"})(scope, receive, send_wrapper)
        finally:
            self.log.info(
                "http.access", method=method, path=path,
                status=seen["status"] if seen["status"] is None else int(seen["status"]),
                duration_ms=round((time.perf_counter() - started) * 1000.0, 3),
                request_id=seen["rid"],
            )


class DrillGateMiddleware:
    """研数闸门（**只**拦 `/api/*` 与 `/m/*`）：限速 → 鉴权 → 请求体上限。

    次序即可见行为（契约 G2 / G3）：额度耗尽后带坏 JSON 也必须是 429（不是 401/400）；
    匿名 + 坏 JSON 必须是 401（不是 400/422）—— 也就是**鉴权先于读体**。

    请求体在这里读成字节并**回放**给下游：同步端点（`def` 跑在线程池里）不能
    `await request.body()`，而且 FastAPI 的 body 解析晚于鉴权 —— 让框架去读体，
    401 就轮不到它了。所以"读体"这件事必须由闸门做，路由只读已缓冲的字节。
    """

    def __init__(self, app, *, bridge, max_body: int = MAX_BODY_BYTES) -> None:
        self.app = app
        self.bridge = bridge
        self.max_body = max_body

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        gate_path = str(scope.get("path", ""))
        is_coach = gate_path.startswith(COACH_GATE_PREFIX)
        if not (is_coach or gate_path.startswith(GATE_PREFIXES)):
            await self.app(scope, receive, send)
            return

        bridge = self.bridge
        ctx = context_from_scope(scope)
        try:
            principal = await self._principal(ctx)
        except sqlite3.OperationalError as exc:
            # 闸门在 Starlette 的 `ExceptionMiddleware` **外面** ⇒ api.py 里那些
            # "把异常翻成契约形状"的处理器一个都拦不到这里。503/500 得自己给，
            # **日志也得自己打**（否则线上只看得到 http.access status=500，
            # 看不到 SQLite 到底报了什么 —— api.py 那边是有 db_busy / db_error 的）。
            where = access_path(str(scope.get("path", "")))
            if is_busy_error(exc):
                log.warning("db_busy", path=where, error=str(exc))
                await json_response(503, {"error": "locked",
                                          "message": LOCKED_MESSAGE})(scope, receive, send)
            else:
                log.error("db_error", path=where, error=str(exc),
                          trace=traceback.format_exc())
                await json_response(500, {"error": "internal"})(scope, receive, send)
            return

        # ① 限速（先于鉴权；桶键来自**已验证**身份，未验证者一律 IP 桶）
        #    教练面共用这一趟限速器，但 bucket 加 `coach:` 前缀（额度与研数面分开算）。
        bucket = (COACH_BUCKET_PREFIX + principal.bucket) if is_coach else principal.bucket
        if not bridge.limiter.hit_api(bucket):
            await json_response(429, {"error": "rate_limited"})(scope, receive, send)
            return
        if is_coach:
            # 教练面的鉴权归教练（`coach/api.py`）—— 这里只限速，不拦凭据
            await self.app(scope, receive, send)
            return

        # ② 凭据门
        if principal.identity == "forbidden":
            # 保留用户名（`owner` / `local`）被代理送进来 —— 它不是人，是历史数据的名字。
            # 放过去 = 注册成 `owner` 的用户直接落进主人的作答里（ADR-066）。
            await json_response(403, {"error": "forbidden"})(scope, receive, send)
            return
        if principal.identity == "anon":
            await json_response(401, {"error": "unauthorized"})(scope, receive, send)
            return

        # ③a 写方法的同源检查（CSRF 第二道；2026-12-20 安全收口）
        #     位置在凭据门之后、请求体判定之前 ⇒ 「429 → 401 → 403 → 400」的次序。
        #     与 429/401 一样**不带** Set-Cookie（滑动续期只给真通过的 browser 写请求）。
        if scope.get("method") in WRITE_METHODS and not _origin_ok(scope):
            await json_response(403, {"error": "forbidden"})(scope, receive, send)
            return

        # ③ 滑动续期：已鉴权的**浏览器**请求顺带把 cookie 有效期续上。
        #    ⚠️ 只对 browser（评审 B2）：无条件置位会把浏览器会话值经 Set-Cookie
        #    发给持 agent 凭据者 ⇒ §3.2 的"互不可替代"单向失效（契约 G2.4）。
        #    ⚠️ **位置**在"凭据门之后、请求体判定之前"——与旧实现逐字对齐：
        #    429 / 401 不带 Set-Cookie（G3.3），而**体超限的 400 带**（旧实现是在
        #    置位 `_refresh_cookie` 之后才读体报的错）。挪到读体之后就会在双服对拍里
        #    多出一条 set-cookie 差异。
        if principal.identity == "browser" and not principal.edge:
            # ⚠️ 2026-12-20 安全收口（评审 #5）：**边缘鉴权来的请求不下发 md_session**。
            #    那个派生值在 cookie 档被判成 `user="owner", admin=True`；普通成员拿到它、
            #    再从任何绕过 edge 的路径重放 = 直接提权成 owner。
            #    边缘身份的有效期由 Authelia / IdP 管，本来也不需要这张 cookie。
            #    （dev / 纯 cookie 单用户态 `edge=False`，行为不变。）
            send = _with_cookie(send, bridge.cookie_header())

        # ④ 请求体上限（Content-Length 先看，chunked 靠流式累计）
        body, too_big = await self._read_body(scope, receive)
        if too_big:
            await json_response(
                400, {"error": "malformed_request",
                      "message": f"请求体过大（上限 {self.max_body} 字节）"}
            )(scope, receive, send)
            return

        state = scope.setdefault("state", {})
        state["principal"] = principal
        state["client_ip"] = ctx.client_ip
        state["raw_body"] = body

        await self.app(scope, _replay(receive, body), send)

    # ---- 内部
    async def _principal(self, ctx) -> Principal:
        """身份判定：**同步的 SQLite 绝不许跑在主事件循环上**（2026-12-17 架构师 P1）。

        ①②③ 里的"边缘身份 / cookie / 实例级 Bearer"都是纯内存，直接算；
        只有"每人一把的 agent_creds"要查库 —— 那一段丢进线程池。
        在此之前，**任何**带 Bearer 的请求（攻击者随手编一个也算）都会在主循环线程上
        做同步 SQLite I/O：库被独占锁时整条循环连同同进程的 `/coach-api/*` SSE 流
        一起冻住（实测 5.0s），而且异常绕过 Starlette 的 `ExceptionMiddleware`
        （闸门在它**外面**）⇒ 503 `locked` 变成 500 `internal`，可重试语义丢失。
        """
        b = self.bridge
        kwargs = dict(cookie_name=b.cfg.cookie_name, cookie_value=b.cookie_value,
                      agent_value_=b.agent_value,
                      owner_user=getattr(b.cfg, "owner_user", "owner"),
                      admin_group=getattr(b.cfg, "admin_group", "admins"))
        fast = decide_without_lookup(ctx, **kwargs)
        if fast is not None:
            return fast
        # `run_in_threadpool`：同步的 `sqlite3` **只在线程池里**被调（见上）。异常由
        # `__call__` 接住并翻成 503/500（`resolve_principal` 自己不认识 HTTP）。
        return await run_in_threadpool(
            resolve_principal, ctx,
            user_of_agent_cred=b.store.user_of_agent_cred, **kwargs)

    async def _read_body(self, scope: Scope, receive: Receive) -> tuple[bytes, bool]:
        """读请求体；超过上限就**停手**（不把内存读完）并回报 `too_big`。"""
        declared = None
        for k, v in scope.get("headers") or ():
            if k.lower() == b"content-length":
                try:
                    declared = int(v.decode("latin-1").strip() or 0)
                except ValueError:
                    declared = None
        if declared is not None and declared > self.max_body:
            return b"", True

        total = 0
        chunks: list[bytes] = []
        while True:
            message = await receive()
            if message.get("type") != "http.request":
                break
            chunk = message.get("body") or b""
            total += len(chunk)
            if total > self.max_body:
                return b"", True
            chunks.append(chunk)
            if not message.get("more_body"):
                break
        return b"".join(chunks), False


def _with_cookie(send: Send, cookie: str) -> Send:
    """在响应头里补一条 `Set-Cookie`（滑动续期）。

    做成 send 包装器而不是在每条路由里 `headers={"Set-Cookie": ...}`：
    续期是**身份档的函数**（browser 就续），不是某个端点的性质 ——
    散到路由里迟早会漏一条（旧实现也是 `_send` 里一处统一加的）。
    """

    async def wrapped(message: Message) -> None:
        if message.get("type") == "http.response.start":
            headers = list(message.get("headers") or ())
            headers.append((b"set-cookie", cookie.encode("latin-1")))
            message = {**message, "headers": headers}
        await send(message)

    return wrapped


def _replay(receive: Receive, body: bytes) -> Receive:
    """把已缓冲的字节**回放**给下游（下游看到的仍是一条正常的 `http.request`）。"""
    state = {"done": False}

    async def replay() -> Message:
        if not state["done"]:
            state["done"] = True
            return {"type": "http.request", "body": body, "more_body": False}
        return await receive()

    return replay


def is_busy_error(exc: BaseException) -> bool:
    """SQLite 的"忙/锁"判定（**只有**这种才是"稍后重试"的 503）。

    ⚠️ 结构性故障（表没了 / 库坏了 / 迁移没跑）给 503 会让客户端按"可重试"契约
    永远重试一个不会好的错误 ⇒ 那种一律 500（复核报告 缺陷-05）。
    """
    if not isinstance(exc, sqlite3.OperationalError):
        return False
    text = str(exc).lower()
    return "busy" in text or "locked" in text
