"""bridge/drill_routes.py —— 研数 HTTP 面的路由（把 HTTP 细节翻成对 service 的调用）。

## 路由表（与 §11.5 的端点集合一一对应；**一个字段都没多**）

    /setup                                 引导端点（唯一不过凭据门；只计失败）
    /api/state      GET|HEAD · POST|PUT    blob 读 / 版本仲裁写（ADR-002）
    /api/daily      GET|HEAD               当日题单（answer/analysis 只给 browser）
    /api/kp         GET|HEAD               考点目录
    /api/attempts   GET|HEAD               做题聚合（复盘用）
    /api/judge      POST                   判分 + 落库（ADR-003 / ADR-007）
    /api/question   GET|HEAD               单题（含 answer/analysis）—— **只给 browser**（ADR-063）
    /api/settings   PUT                    settings 段的版本仲裁写 —— **只给 browser**（ADR-063）
    /m/<模块>/<rpc> GET|HEAD|POST|PUT       模块 rpc（入参 = body ⊕ query）
    <其余>          GET|HEAD|POST|PUT       静态面（匿名可读）

## 三条实现上的硬约束（踩过的坑，别改回去）

1. **端点全是同步 `def`**：它们调的是同步的 `Store`（`sqlite3` + `threading.local`）。
   FastAPI 把 `def` 端点丢进 AnyIO 线程池；写成 `async def` 会在事件循环里阻塞
   整个进程（片 5 之后同一进程里还有 SSE 流，阻塞的代价是"教练卡住"）。
2. **不许用 pydantic 请求模型**：FastAPI 的校验发生在**读体之后**、且失败返回 **422**。
   而契约要求「429 → 401 → 400」且这一面**永远不出 422**：`POST /api/judge` 带坏 JSON
   要得到 400 `malformed_request`（`G2.2` / `G6.8`）。所以体一律由闸门缓冲成字节，
   这里自己 `json.loads` —— 与旧 `_read_json()` 逐字等价。
3. **`POST /api/state` 缺 `base_version` 视为 -1**（不是 0、不是 400）⇒ 与库里 v0 不符
   ⇒ **409**（`G5.2`，实测校正过的旧假设）。

## 方法不对为什么是 404 而不是 405

旧实现是手写 `if method == "GET"` 判断，方法不对就落到末尾的
`404 {"error":"not_found"}`。Starlette 的默认行为是 **405 + `Allow` 头**。
契约把这条咬住了（`G1.1` `POST /api/kp` → 404），所以 `bridge/api.py` 里装了
一个 `StarletteHTTPException` 处理器把 405 折成 404（见 `install_exception_handlers`）。
"""

from __future__ import annotations

import hmac
import json
from http import HTTPStatus
from urllib.parse import parse_qs

from fastapi import APIRouter, Request
from fastapi.responses import Response

from bridge.middleware import JSON_CT, MalformedRequest, json_response
from bridge.service import Bridge, UserScopedStore
from core.picker import EXAM_TRACKS
from core.store import ConflictError
from contracts.answer_types import ErrorCode

#: 研数面接受的方法（`BaseHTTPRequestHandler` 当年只实现了这四个：do_GET/HEAD/POST/PUT）。
#: 其余（DELETE / PATCH / OPTIONS）在旧实现里由标准库回 501 纯文本；新实现落到 404 JSON。
DRILL_METHODS = ["GET", "HEAD", "POST", "PUT"]
READ_METHODS = ["GET", "HEAD"]
WRITE_METHODS = ["POST", "PUT"]


def _principal(request: Request):
    return request.state.principal


def parse_json_payload(request: Request) -> dict:
    """读闸门缓冲的请求体 → dict（`G6.7` 空体当 `{}`、`G6.8` 坏 JSON → 400）。

    ⚠️ 体是 `DrillGateMiddleware` 读好放进 `scope["state"]` 的：同步端点不能
    `await request.body()`，而让 FastAPI 去解析 body 会把 400/401 的次序搞反。
    """
    raw: bytes = request.state.raw_body
    if not raw:
        return {}
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError):
        # **不许静默当空对象**（旧行为会把"客户端发错格式"变成"服务端说缺参数"，两边都糊涂）
        raise MalformedRequest("请求体不是合法 JSON") from None
    if not isinstance(parsed, dict):
        raise MalformedRequest("请求体不是合法 JSON")
    return parsed


def build_router(bridge: Bridge) -> APIRouter:
    """按 wire 契约挂上研数的全部端点（顺序即匹配优先级）。"""
    r = APIRouter()

    # ---------------------------------------------------------------- /setup
    @r.api_route("/setup", methods=DRILL_METHODS, include_in_schema=False)
    def setup(request: Request) -> Response:          # noqa: ANN202
        """引导端点（唯一不过凭据门）：正确 token → 302 + cookie；错就只计失败次数。

        锁定期内**正确 token 也 429**（`G4.5`）—— 次序是"先看锁、再看 token"。
        """
        b = bridge
        ip = request.client.host if request.client else ""
        if b.limiter.blocked_setup(ip):
            return json_response(HTTPStatus.TOO_MANY_REQUESTS, {"error": "rate_limited"})
        given = (parse_qs(request.url.query).get("t") or [""])[0]
        if given and hmac.compare_digest(given, b.token):
            b.limiter.clear_setup(ip)
            return json_response(
                HTTPStatus.FOUND, {"ok": True},
                headers={"Location": "/", "Set-Cookie": b.cookie_header()},
            )
        b.limiter.record_setup_failure(ip)
        return json_response(HTTPStatus.UNAUTHORIZED, {"error": "unauthorized"})

    # ---------------------------------------------------------------- /api/state
    @r.api_route("/api/state", methods=READ_METHODS, include_in_schema=False)
    def api_state_get(request: Request) -> Response:  # noqa: ANN202
        return json_response(HTTPStatus.OK, bridge.store.get_blob(_principal(request).user))

    @r.api_route("/api/state", methods=WRITE_METHODS, include_in_schema=False)
    def api_state_put(request: Request) -> Response:  # noqa: ANN202
        """版本仲裁写：`base_version` 与库里不符 → **409 + latest**（blob_merge 契约）。"""
        user = _principal(request).user
        payload = parse_json_payload(request)
        base = payload.get("base_version", -1)
        # ⚠️ 显式 `"base_version": null` 会走到 `int(None)` → TypeError → **500**。
        #    缺字段的语义是 -1（契约 G5.2），但 `null` 是**搞错了入参**，该给 400。
        if isinstance(base, bool) or not isinstance(base, (int, str)):
            return json_response(HTTPStatus.BAD_REQUEST,
                                 {"error": ErrorCode.MALFORMED_REQUEST.value,
                                  "message": "base_version 必须是整数"})
        try:
            blob = bridge.store.put_blob(base,
                                         payload.get("data", {}), user=user)
        except ConflictError as exc:
            return json_response(HTTPStatus.CONFLICT,
                                 {"error": "conflict", "latest": exc.latest})
        return json_response(HTTPStatus.OK, blob)

    # ---------------------------------------------------------------- /api/daily
    @r.api_route("/api/daily", methods=READ_METHODS, include_in_schema=False)
    def api_daily(request: Request) -> Response:      # noqa: ANN202
        """当日题单。

        ⚠️ **答案分层就写死在这一行**：`with_answer = (identity == "browser")`。
        判据是 fail-closed 的（只有已验证的浏览器会话拿得到 answer/analysis），
        且**不提供任何查询参数覆盖** —— agent 无法自行索取答案（ADR-016 决策 4）。
        """
        principal = _principal(request)
        user = principal.user
        blob = bridge.store.get_blob(user)
        with_answer = principal.identity == "browser"

        # `?exam=math2`（**可选**）：按考试轨道收窄考纲（ADR-071）。
        # 缺省 = 全范围（老调用方 / agent / 测试一行不用改）；认不出的值 **fail-closed 400**
        # —— 静默退化成"不过滤"正是这个仓最恨的那类假绿（`difficulty=abc` 那次教训）。
        query = parse_qs(request.url.query)
        exam = (query.get("exam") or [""])[0].strip().lower() or None
        if exam is not None and exam not in EXAM_TRACKS:
            return json_response(HTTPStatus.BAD_REQUEST,
                                 {"error": ErrorCode.MALFORMED_REQUEST.value,
                                  "message": "exam 只能是 " + " / ".join(sorted(EXAM_TRACKS))})

        return json_response(HTTPStatus.OK, {
            "server_version": blob["server_version"],
            "daily": blob["data"].get("daily"),
            "plan": bridge.daily_plan_meta(user=user),
            "questions": bridge.daily_questions(with_answer=with_answer, user=user, exam=exam),
        })

    # ---------------------------------------------------------------- /api/kp
    @r.api_route("/api/kp", methods=READ_METHODS, include_in_schema=False)
    def api_kp(request: Request) -> Response:         # noqa: ANN202
        """考点目录（把 kid 翻译成人话）。纯目录，无题目正文（ADR-016 决策 1）。"""
        return json_response(HTTPStatus.OK, {"schemaVersion": 1, "items": bridge.store.list_kp()})

    # ---------------------------------------------------------------- /api/attempts
    @r.api_route("/api/attempts", methods=READ_METHODS, include_in_schema=False)
    def api_attempts(request: Request) -> Response:   # noqa: ANN202
        """做题聚合（复盘用）。只回判定结果与题号/考点，**不回 stem/answer/analysis**。"""
        query = parse_qs(request.url.query)
        try:
            days = max(1, min(365, int((query.get("days") or ["30"])[0])))
            limit = max(1, min(500, int((query.get("limit") or ["200"])[0])))
        except ValueError:
            return json_response(HTTPStatus.BAD_REQUEST,
                                 {"error": ErrorCode.MALFORMED_REQUEST.value,
                                  "message": "days/limit 必须是整数"})
        return json_response(HTTPStatus.OK,
                            bridge.attempts_summary(days=days, limit=limit,
                                                    user=_principal(request).user))

    # ---------------------------------------------------------------- /api/judge
    @r.api_route("/api/judge", methods=["POST"], include_in_schema=False)
    def api_judge(request: Request) -> Response:      # noqa: ANN202
        """判分 + 落库。**只给 browser 身份**（ADR-062）。

        ⚠️ 这道闸是**答案面**的边界，不是"顺手加的鉴权"：`/api/judge` 的响应里有
        `canonical`（标准答案），而它同时会把作答写进 `attempts`。服务间 Bearer
        （agent）拿它就能①直接读答案，②就算把 `canonical` 剥掉，也能靠反复提交
        选项、看 `correct: true/false` 把答案枚举出来，还顺手污染做题记录。
        进程内教练链路本来就不调它（`bridge/coach_adapter.py` 没有 judge 方法），
        前端两条实现（`frontend/`、`web/js`）走的是浏览器身份 ⇒ 零破坏。
        """
        principal = _principal(request)
        if principal.identity != "browser":
            return json_response(HTTPStatus.FORBIDDEN, {"error": "forbidden"})
        status, body = bridge.judge_request(parse_json_payload(request),
                                            user=principal.user)
        return json_response(int(status), body)

    # ---------------------------------------------------------------- /api/question
    @r.api_route("/api/question", methods=READ_METHODS, include_in_schema=False)
    def api_question(request: Request) -> Response:  # noqa: ANN202
        """单题（含 answer / analysis）—— **只给 browser 身份**（ADR-063）。

        和 `/api/judge` 同一条判据、同一个理由：这条面回的是标准答案与解析，给 agent
        （服务间 Bearer）就是绕开 ADR-016 决策 4 的答案分层。**fail-closed**：不是浏览器
        会话一律 403，不"给半份"（不给 answer 的版本另有 `/m/qbank/detail`，那才是 agent 的面）。
        """
        principal = _principal(request)
        if principal.identity != "browser":
            return json_response(HTTPStatus.FORBIDDEN, {"error": "forbidden"})
        qid = (parse_qs(request.url.query).get("qid") or [""])[0]
        if not qid:
            return json_response(HTTPStatus.BAD_REQUEST,
                                 {"error": ErrorCode.MALFORMED_REQUEST.value,
                                  "message": "需要 qid"})
        question = bridge.single_question(qid, with_answer=True, user=principal.user)
        if question is None:
            return json_response(HTTPStatus.NOT_FOUND,
                                 {"error": ErrorCode.UNKNOWN_QID.value,
                                  "message": f"题库没有 {qid}"})
        return json_response(HTTPStatus.OK, {"question": question})

    # ---------------------------------------------------------------- /api/settings
    @r.api_route("/api/settings", methods=["PUT"], include_in_schema=False)
    def api_settings_put(request: Request) -> Response:  # noqa: ANN202
        """设置（`blob.settings` 段）的**显式写口**（ADR-063）。

        为什么不是 `PUT /api/state`：`settings` 的合并规则是 `server_authoritative`
        （`core/store.py` 的 `MERGE_RULES`），整块 PUT 会**跳过**它 —— 那是"两台设备
        不会互踩"的保证，不能为了省一个端点撤掉。所以设置走自己的一条版本仲裁写：
        同样 `base_version` 不符 → **409 + latest**，同样知道 `settings` 是非 dict 就 400。

        为什么只给 browser：这一页改的是"人自己的偏好"（考试范围 / 倒计时 / 每日新学量），
        控制台是它唯一的编辑面；agent 侧要改设置的场景目前不存在，**有需求再开**（fail-closed）。
        """
        principal = _principal(request)
        if principal.identity != "browser":
            return json_response(HTTPStatus.FORBIDDEN, {"error": "forbidden"})
        payload = parse_json_payload(request)
        base = payload.get("base_version", -1)
        if isinstance(base, bool) or not isinstance(base, (int, str)):
            return json_response(HTTPStatus.BAD_REQUEST,
                                 {"error": ErrorCode.MALFORMED_REQUEST.value,
                                  "message": "base_version 必须是整数"})
        settings = payload.get("settings")
        if not isinstance(settings, dict):
            return json_response(HTTPStatus.BAD_REQUEST,
                                 {"error": ErrorCode.MALFORMED_REQUEST.value,
                                  "message": "settings 必须是对象"})
        try:
            blob = bridge.store.put_settings(base, settings, user=principal.user)
        except ConflictError as exc:
            return json_response(HTTPStatus.CONFLICT,
                                 {"error": "conflict", "latest": exc.latest})
        return json_response(HTTPStatus.OK, blob)

    # ---------------------------------------------------------------- /m/<模块>/<rpc>
    @r.api_route("/m/{rest:path}", methods=DRILL_METHODS, include_in_schema=False)
    def module_rpc(rest: str, request: Request) -> Response:   # noqa: ANN202
        """模块 rpc：URL 元数必须**恰好 3**（`m` / 模块名 / rpc）。

        入参 = JSON body **⊕** 查询串（ADR-017 决策 6）：同名**查询串优先**，
        重复键取**末值**；空体当 `{}`。⚠️ URL 的根段是 `m`，而装载器的键是
        `modules/<名>`（**两者不是同一个字符串** —— 旧实现直接拼 `m/<名>`，
        于是任何模块 rpc 都 404；ADR-017 决策 7）。
        """
        parts = [p for p in request.url.path.split("/") if p]
        if len(parts) != 3:
            return json_response(HTTPStatus.NOT_FOUND, {"error": "not_found"})
        _, name, rpc = parts
        payload = parse_json_payload(request)
        payload.update({k: v[-1] for k, v in parse_qs(request.url.query).items() if v})
        # 把"当前是谁"交给模块（保留键 `_user`）——放在合并之后 ⇒ **客户端传同名值会被覆盖**，
        # 不能靠它冒充别人。模块（ADR-022 的 feedback）需要它做归属。
        principal = _principal(request)
        user = principal.user
        payload["_user"] = user

        key = next((k for k in (f"modules/{name}", f"generators/{name}")
                    if k in bridge.registry.loaded), f"modules/{name}")
        # ⚠️ 写 rpc 只许 POST/PUT（2026-12-20 安全收口；manifest 的 `write_rpc` 声明）：
        #    `/m/*` 四种方法都放行，此前 `GET /m/qbank/set_difficulty?...` 也能写库
        #    ⇒ 一条链接 / 一个 `<img src>` 就能改题单与难度（CSRF）。方法与不存在的
        #    rpc 一样回 404（本仓既有口径：方法不对 → 404 不是 405）。
        if bridge.registry.is_write(key, rpc) and request.method not in ("POST", "PUT"):
            return json_response(HTTPStatus.NOT_FOUND, {"error": "not_found"})
        # 角色闸（ADR-064）：**跨用户**写（改所有人共用的题库难度）只有管理员能调。
        # 普通用户（`alice`）刷题、写自己的复盘/题单都不受影响 —— 那些按 `_user` 归属。
        if bridge.registry.is_admin_rpc(key, rpc) and not principal.admin:
            return json_response(HTTPStatus.FORBIDDEN, {"error": "forbidden"})
        try:
            out = bridge.registry.dispatch(key, rpc, payload,
                                          ctx=UserScopedStore(bridge.store, user))
        except KeyError as exc:
            return json_response(HTTPStatus.NOT_FOUND,
                                 {"error": "no_such_rpc", "message": str(exc)})
        except ValueError as exc:
            # 模块用 ValueError 表示"入参不合法"（ADR-018 起有写 rpc，需要 400 这个档位：
            # 没有它，模块一抛错就没人接，连接被直接掐掉，调用方看不到任何原因）
            return json_response(HTTPStatus.BAD_REQUEST,
                                 {"error": ErrorCode.MALFORMED_REQUEST.value,
                                  "message": str(exc)})
        return json_response(HTTPStatus.OK, out if isinstance(out, dict) else {"result": out})

    # ---------------------------------------------------------------- 静态面（放最后）
    @r.api_route("/{full_path:path}", methods=DRILL_METHODS, include_in_schema=False)
    def static_or_404(full_path: str, request: Request) -> Response:   # noqa: ANN202
        """静态面（匿名可读）。**无 SPA history fallback**：缺失文件就是 404 JSON。

        ⚠️ `api/` 与 `m/` 这两个前缀**在进静态解析之前**就掐成 404：
        它们是 API 命名空间，没有任何"文件"长在那儿。少了这道闸，未知的
        `/api/<随便什么>` 会掉进静态面 —— 于是同一个不存在的路径，带 dotfile 时
        回 `403 forbidden`（`.env`）、静态根里恰好有个 `api/` 目录时甚至**真的被端出来**；
        而旧实现的语义是**一律 `404 {"error":"not_found"}`**（契约 G1.5 逐条咬这一条）。
        注意只掐"未知的"：`/api/state` 这些自有端点在上面已经被精确路由接走了。
        """
        # ⚠️ 先**归一化前导斜杠**再判：`/{full_path:path}` 收到 `//api/x` 时
        #    Starlette 给的 `full_path` 是 **`/api/x`（带前导 `/`）** —— 直接
        #    `startswith(("api/", "m/"))` 判不出来，于是穿透（实测 `//api/leak.txt`
        #    200 端出文件、`//api/.env` 403）。uvicorn 保留 `//`，闸门又因为
        #    `//api/x` 不以 `/api/` 开头而整段跳过 ⇒ 两头都不设防。
        norm = full_path.lstrip("/")
        # ⚠️ `coach-api` 也在名单里（2026-12-17 复核 P2）：单进程挂载 `/coach-api` 之后，
        #    它同样是个"命名空间前缀"。`//coach-api/<file>` 会跳过 `Mount("/coach-api")`
        #    （匹配不上）落进静态面 —— 静态根里若有 `coach-api/` 目录就被端出来。
        if norm in ("api", "m", "coach-api") or norm.startswith(
                ("api/", "m/", "coach-api/")):
            return json_response(HTTPStatus.NOT_FOUND, {"error": "not_found"})
        fp, status = bridge.site.resolve("/" + full_path)
        if status != HTTPStatus.OK or fp is None:
            return json_response(
                int(status),
                {"error": "forbidden" if status == HTTPStatus.FORBIDDEN else "not_found"},
            )
        return bridge.site.response(fp)

    return r


__all__ = ["JSON_CT", "build_router", "parse_json_payload"]
