"""FastAPI 应用：HTTP/SSE 契约。

# 四条 API（M1）

    POST /api/sessions                         建会话
    GET  /api/sessions/{sid}/messages          读历史（服务端是真相）
    POST /api/sessions/{sid}/runs              提交指令 → 立刻返回 run_id
    GET  /api/runs/{rid}/events?after=N        SSE 订阅（可刷新续播）
    POST /api/runs/{rid}/cancel                取消

## 为什么是「提交 → 订阅」两段而不是一个请求跑到底

v1 的 `POST /ask` 同步跑到完才返回。四个后果，都在我自己的 server.py 里：

    · 刷新页面 = 连接断 = Agent 废掉、历史丢失
    · 全局 _ASK_LOCK 串行 → 开第二个标签页 409
    · 浏览器每次回传整份 history → 撞 64KB 请求体上限
    · 取消靠 watch_peer 猜 socket → 不是真 CancelToken

拆成两段之后：刷新 = 重新 `GET events?after=N`，零丢失续播；
取消 = 一个 POST 打 CancelToken；历史 = 服务端的 messages 表。

## `after=N` 是这套设计的核心

不是可选参数。客户端记住自己收到的最大 `seq`，重连时带上，
服务端只发 `seq > N`。去重、续播、多标签页同步全部由它派生出，
不需要额外机制。

## 409 带 active_run_id

同 session 已有活跃 Run 时返回 409，body 里带 `active_run_id`。
只回一句 "409 Conflict" 的 API 会逼客户端猜该去取消哪一条。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import AsyncIterator
import os
from pathlib import Path
from typing import Any, Callable, Literal
from http.cookies import SimpleCookie
from urllib.parse import urlsplit

import httpx
import structlog
from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import delete, select, text

log = structlog.get_logger(__name__)
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from coach.auth import (
    COOKIE_NAME,
    PROXY_GROUPS_HEADER,
    PROXY_USER_HEADER,
    cookie_matches,
    cookie_value,
    looks_like_https,
    parse_proxy_groups,
    ProxyPolicy,
    proxy_actor,
    proxy_user_verdict,
    tokens_match,
)
from coach.logging_setup import RequestContextMiddleware
from coach.events import (
    ActiveRunBuffer,
    Event,
    EventBus,
    EventLog,
    is_heartbeat,
    replay_then_live,
)
from coach.llm_keys import (
    PROVIDERS,
    LlmKeyError,
    delete_user_llm,
    public_view,
    read_user_llm,
    resolve_provider_url,
    write_user_llm,
)
from coach.migrations import ensure_schema
from coach.txn import write_txn
from coach.loop import SYSTEM_PROMPT_TEXT, LoopConfig, LoopDeps, run_loop
from coach.model_info import ModelInfo
from coach.models import (
    Attempt,
    ACTIVE_STATUSES,
    Message,
    Run,
    Session,
    install_pragmas,
    new_id,
    now_iso,
)
from coach.run_context import run_as
from coach.run_manager import (
    AlreadyResolved,
    NotFound,
    RunCapacityError,
    RunConflictError,
    RunManager,
    RunNotWaiting,
    SessionNotFoundError,
    run_in_background,
)
from coach.tools import ToolRegistry, default_registry


# ============================================================
# 请求/响应模型
# ============================================================


class CreateSessionBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str = Field(default="新会话", max_length=200)


class CreateRunBody(BaseModel):
    """⚠️ **没有 history 字段，而且不该有。**

    v1 让浏览器每次回传整份历史。那不只是一个 64KB 上限问题 ——
    它让"历史是什么"取决于客户端的诚实程度。服务端有 messages 表，
    历史只能有一个来源。
    """

    model_config = ConfigDict(extra="forbid")
    text: str = Field(min_length=1, max_length=32_000)


class SessionOut(BaseModel):
    id: str
    title: str
    created_at: str
    updated_at: str


class SessionDetailOut(SessionOut):
    """会话详情。比列表多一个 `active_run_id`。

    ## 为什么前端需要 `active_run_id`

    打开一个会话时，前端必须先知道"这个会话现在有没有 Run 在跑"：

      · 有 → 订阅 `/api/runs/{active_run_id}/events?after=<已收最大seq>` 接上
      · 无 → 只拉历史，不订阅

    没有这个字段，前端只能"先订阅再发现是空的"，多一次无效连接，
    而且会漏掉"提交后立刻刷新"这个窗口里已经产生的早期事件。
    """

    active_run_id: str | None = None


class PatchSessionBody(BaseModel):
    title: str = Field(min_length=1, max_length=200)


class MessageOut(BaseModel):
    """一条已落库的消息。

    ## 为什么带 `id` 和 `run_id`

    `seq` 是**会话内**的排序键，够客户端排序用。但前端还需要两件事：

      1. **`run_id`**：`attempts` 表只挂 (run_id, turn)，没挂消息 id。
         要把一条"第 N 轮中断"的痕迹渲染在对应提问后面，
         只能靠 run_id 反查同一 run 的 user 消息。
         没有它就只能拿 created_at 硬猜 —— 而 models.py 自己写着
         "时间戳会撞，不能当排序键"。

      2. **`id`**：前端做增量更新时按 id upsert（`message_committed`
         事件带的就是 MessageOut，两侧形状必须一致）。

    `run_id` 可空：手工/导入的历史消息没有归属 run。
    """

    id: str
    seq: int
    role: str
    run_id: str | None = None
    payload: dict[str, Any]
    # 观测元数据，**不是**协议的一部分（不能发给上游）。
    #
    # 目前只有 tool 消息带 `{"ok": true|false|null}`。
    #
    # ⚠️ 为什么必须透传：实时 `tool_finished` 事件里 `ok` 让用户看到
    #    "超时黄色 / 失败红色"，但落库时它不在 OpenAI payload 里。
    #    不返回它，用户一按 F5，失败和超时**全部洗白成成功** ——
    #    最坏的一类 bug：不是崩，是静默地说谎。
    meta: dict[str, Any] | None = None


class AttemptOut(BaseModel):
    """一次未成功的尝试 —— 前端用它渲染"这里断过"的痕迹。

    ## 为什么这个端点必须存在（外审抓到它一直没实现）

    没有它，前端 F5 冷启动时**拿不到中断/失败记录**：
      · 用户取消了一个 Run，界面上什么都看不到
      · 上游超时，看起来像"消息发出去了但没回音"
      · 工具跑了一半被中断，那条 assistant(tool_calls) 整批丢弃，
        从历史里消失得无影无踪

    `attempts` 表一直在写（`RunManager.record_attempt` 是唯一入口），
    但**从来没有读的端点** —— 等于写了不给人看。

    ## `ok` 是三态，不是普通真值

      · `False` → **确定失败**，可安全重试
      · `None`  → **未确认**（超时 / 连接断开），重试可能造成重复副作用

    前端必须区分两者：前者能显示"重试"，后者不能。
    """

    id: str
    run_id: str
    turn: int
    ok: bool | None
    category: str
    detail: str
    interrupted: bool
    after_message_seq: int
    created_at: str


class RunOut(BaseModel):
    """提交指令的响应。

    ## 为什么带 `user_message`

    前端拿到 `run_id` 之后要立刻把这条提问渲染出来。如果只给
    `{run_id, session_id}`，它只能乐观插入一个自己编的 seq。

    而这一轮如果失败，`attempt_recorded` 会带回
    `after_message_seq=<真实 seq>` —— 前端拿自己编的 seq 去比，
    痕迹必然插错位置。

    这条消息我们**在 create_run 里刚落库**，id/seq 都在手上，
    多返回一次就省掉「再拉 /messages」或「乐观更新错位」两条烂路。
    """

    run_id: str
    session_id: str
    user_message: MessageOut


class MetaOut(BaseModel):
    """`GET /api/meta` —— 前端画状态栏所需的全部**静态**信息。

    ## 为什么不把这些塞进 `/api/sessions`

    它们跟会话无关。塞进去意味着每开一个会话都要重传一遍
    上下文窗口和工具 schema 长度，而这些在一次进程生命周期里不变。

    ## `context_window` 为 `None` 意味着什么

    **不是 0，是"不知道"。** 前端必须据此整块不渲染 ContextMeter ——
    DSH 的纪律是不画假百分比。填一个 128000 的"常见默认值"看起来安全，
    但它会让 1M 窗口的模型显示成「已用 80%」，比不显示坏得多。

    `context_source` 说明这个数字从哪来（`catalog` / `env` / `unknown`），
    排障时第一个要看的就是它 —— 人和机器对同一个数字的信任度不同。
    """

    model: str
    context_window: int | None
    context_source: str
    # 系统提示词与工具定义的**字符数**。
    #
    # ⚠️ 这里是字符数，不是 token 数。前端要自己折算，因为
    #    折算系数依赖语言（实测中文正文约 1 字符/token，
    #    英文约 4 字符/token），后端给死一个 token 数会掩盖这件事。
    system_prompt_chars: int
    tool_schema_chars: int


class ConflictOut(BaseModel):
    """409 的**统一**响应形状。

    ⚠️ 必须是平铺的 `{detail, active_run_id}`，不能是嵌套两层。

    第一版在 `create_run` 里写 `HTTPException(409, detail={...})`，
    FastAPI 会把它包成 `{"detail": {"detail": ..., "active_run_id": ...}}`；
    而 `delete_session` 的 409 又是纯字符串 `{"detail": "..."}`。
    同一个状态码两种 body，前端得写两套解析。

    `active_run_id` 为空串表示"这条 409 不是单活冲突导致的"
    （删除路径用它标记"那个活跃的 Run 是谁"）。

    ## `code`：让前端不必靠中文文案分支

    `detail` 是给人看的一句话，会随时改；`code` 是给程序看的稳定标识。
    审批端点需要它：三种 409（`already_resolved` / `run_not_waiting` /
    单活冲突）都要给出**不同的**下一步提示，而靠匹配 detail 里的中文
    迟早会因为改文案而静默失效。

    默认 `None`：既有的三处 409 站点不传，行为一字不变。
    """

    detail: str
    active_run_id: str
    code: str | None = None


class _Conflict(Exception):
    """内部信号：往上抛，由 app 的异常处理器渲染成平铺 409。

    为什么不用 `HTTPException(409, detail=...)`：
    FastAPI 会把它包成 `{"detail": <detail>}`。想平铺就只有两条路 ——
    ① 注册异常处理器改渲染（就是现在这条）
    ② 每个路由自己 `return JSONResponse(409, ...)`
    但 ② 在事务里行不通：`delete_session` 的 409 必须在**事务内**抛出
    才能触发 rollback（否则会留下半删状态）。`return` 不会 rollback。

    所以：抛一个自定义异常，异常处理器负责渲染。
    """

    def __init__(
        self, detail: str, active_run_id: str | None = None, code: str | None = None
    ) -> None:
        super().__init__(detail)
        self.detail = detail
        self.active_run_id = active_run_id or ""
        self.code = code


def _conflict(
    detail: str, active_run_id: str | None = None, code: str | None = None
) -> _Conflict:
    """构造一个「平铺 409」信号（抛它）。"""
    return _Conflict(detail, active_run_id, code)


# ============================================================
# 审批端点的 Origin 校验
#
# 它是本机执行权的授予口 —— 一个网页不应该能替用户点"批准"。
# ============================================================


def parse_origin(raw: str) -> str | None:
    """把一条 origin 字符串**解析并规范化**；畸形 / 通配返回 `None`。

    规范化的意义：浏览器发的 `Origin` 从不带尾斜杠、host 是小写、
    默认端口不写。用字符串 `in` 比对时，配置里多写一个 `/` 就永远匹配不上，
    而这种错**不报错**（表现为"明明配了却 403"）。
    """
    text = raw.strip()
    if text == "" or text == "*":
        # `*` 不是"允许所有"，是"这条配置是废的" —— 必须显式拒掉，
        # 否则一个手滑的通配会把整个白名单变成"谁都能过"。
        return None
    try:
        u = urlsplit(text)
        port = u.port
    except ValueError:
        return None
    if u.scheme not in ("http", "https"):
        return None
    if not u.hostname:
        return None
    if u.username or u.password or u.query or u.fragment:
        return None
    if u.path not in ("", "/"):
        return None
    host = u.hostname.lower()
    netloc = host if port is None else f"{host}:{port}"
    return f"{u.scheme}://{netloc}"


def configured_origins() -> frozenset[str]:
    """`V2_ALLOWED_ORIGINS` 解析后的白名单（空 = 走 loopback 默认规则）。"""
    raw = os.environ.get("V2_ALLOWED_ORIGINS", "").strip()
    if not raw:
        return frozenset()
    parsed = (parse_origin(part) for part in raw.split(","))
    return frozenset(item for item in parsed if item is not None)


def is_allowed_origin(origin: str) -> bool:
    """这个 `Origin` 值放不放行。

    ## 为什么返回 bool，而不是"算出白名单集合再 in 一下"

    判定是**解析后比对**，不是字符串集合查找。返回集合的写法会把
    `urlsplit` 这一层藏起来，而那一层恰恰是安全边界所在。

    ## 默认规则：loopback + http，任意端口

    为什么不硬编码端口：后端默认配置里写死前端 dev 端口（5173）既不干净，
    又会让 `--port 9000` 和测试夹具的动态端口**自拒 403**。而"本机浏览器"
    这件事跟端口无关。

    安全性等价性：`http://127.0.0.1.evil.com` 的 hostname 是 `127.0.0.1.evil.com`
    （不是 `127.0.0.1`），`http://localhost@evil.com` 的 hostname 是 `evil.com`
    —— 两者都会被拒。

    ## 那四条"必须有"的检查

    带 userinfo / path / query / fragment 的一律不是合法 Origin。少了这层，
    `http://evil.com#@localhost` 这类畸形串有被拼进判断的机会。
    """
    configured = configured_origins()
    if configured:
        # ⚠️ 不是 `origin in {配置里的字符串}`：那样 `*`、`https://ok.example.com/`
        #    （带尾斜杠）、`https://user:pass@ok.example.com` 都会按字面量比对
        #    —— 前两个让本该放行的被拒，最后一个更糟：它让一条畸形配置**看起来
        #    配好了**，而实际谁都不放行（或者反过来）。两边都先解析再比。
        parsed = parse_origin(origin)
        return parsed is not None and parsed in configured

    try:
        u = urlsplit(origin)
    except ValueError:
        return False
    if u.scheme != "http":
        return False
    if u.username or u.password or u.query or u.fragment:
        return False
    if u.path not in ("", "/"):
        return False
    return u.hostname in {"127.0.0.1", "localhost", "::1"}


async def _check_origin(request: Request) -> None:
    """Origin 守卫。挂在 `dependencies=` 上，**不是**写在路由体里。

    ## ⚠️ 位置是判据，不是风格

    写在路由体内时，FastAPI 会**先做请求体校验**再进函数体 ——
    恶意 Origin + 坏 JSON 拿到的是 `422`（"你的 body 结构不对"），
    Origin 校验根本没跑。实测：

        /in-handler    恶意Origin+坏body=422
        /with-depends  恶意Origin+坏body=403

    也就是它成了"这个请求体结构对不对"的探测口。
    """
    origin = request.headers.get("origin")
    if origin is None:
        # curl / 服务端调用 / 非浏览器导航 —— 没有 Origin 这个头
        return
    if origin in ("", "null"):
        # ⚠️ 沙箱 iframe 与 `file://` 会**字面量发字符串 `"null"`**，
        # 不是缺 header。把它当"没有 Origin"放行等于给了一个绕过口。
        raise HTTPException(403, "拒绝无来源（null）的 Origin")
    if not is_allowed_origin(origin):
        raise HTTPException(403, "Origin 不在白名单")


# ============================================================
# 访问口令鉴权（`state.access_token` 为 None 时整段不生效）
# ============================================================


def _cookie_header(request: Request) -> str | None:
    """把**全部** `cookie` 头拼成一条。

    ⚠️ 与 `_scope_authenticated` 同一个理由（HTTP/2 允许拆多条 `cookie:` 头）——
    早闸合并了、依赖层只读第一条，就会出现"中间件放行、路由里又判成未认证"
    这种只有 HTTP/2 才复现的诡异 401。
    """
    parts = request.headers.getlist("cookie")
    return "; ".join(parts) if parts else None


def _proxy_user_verdict(values: list[str] | None, required: str) -> int | None:
    """请求头视角的 `Remote-User` 判据（**转手给 auth.proxy_user_verdict**，不自己判）。"""
    return proxy_user_verdict(values, required)


def _actor_from_headers(request: Request) -> str:
    """**本次请求的操作者**（多租户的 user id）—— 仅在该请求已通过鉴权后调用。

    · 反代多用户模式：`Remote-User` → `state.actor_of()`（`zhu` → `owner`）
    · 口令模式 / 本机零配置：`owner`（历史数据都挂在它名下）
    """
    state_obj = request.app.state.s
    policy = state_obj.proxy_policy
    if policy is not None:
        verdict, remote = proxy_actor(request.headers.getlist(PROXY_USER_HEADER), policy)
        if verdict is not None or remote is None:
            # 走到这里说明依赖顺序出错了（`_require_auth` 先跑）。fail-closed。
            raise HTTPException(status_code=verdict or 401, detail="代理身份不符")
        return state_obj.actor_of(remote)
    return getattr(state_obj, "default_user", "owner")


def _actor_is_admin(request: Request) -> bool:
    """本次请求的操作者是不是管理员（`state.proxy_policy.admins`；口令/零配置模式恒真）。"""
    state_obj = request.app.state.s
    policy = state_obj.proxy_policy
    if policy is None:
        return True
    verdict, remote = proxy_actor(request.headers.getlist(PROXY_USER_HEADER), policy)
    if verdict is not None or remote is None:
        return False
    groups = parse_proxy_groups(request.headers.getlist(PROXY_GROUPS_HEADER))
    return policy.is_admin(remote, groups)


def _auth_verdict(request: Request) -> int | None:
    """**唯一的鉴权判据**（`None` = 放行；`401` = 没带凭据；`403` = 不是这个人）。

    两种模式互斥（启动期 `check_auth_config` 已保证不会同时配置）：

    · **反代用户模式**（`state.require_proxy_user` 非空）：只认 `Remote-User` 头。
      **不认** `Authorization`，也**不认** `v2_session` cookie —— 认了就等于
      "反代挡不住的时候还有后门"，而那个后门正是这套闸要堵的东西。
    · **口令模式**：Bearer 或 HMAC Cookie（`access_token is None` 时恒放行，
      本机零配置）。

    ⚠️ 只看 Header 与 Cookie。**不接受 `?token=`**：URL 会进访问日志、
    浏览器历史、Referer 头 —— 把一个长期口令写进这三处是本可以避免的泄露面。
    Cookie 里放的是 HMAC 摘要，**不是**口令原文（见 `auth.cookie_value`）。
    """
    state_obj = request.app.state.s
    policy = getattr(state_obj, "proxy_policy", None)
    if policy is not None:
        verdict, _remote = proxy_actor(request.headers.getlist(PROXY_USER_HEADER), policy)
        return verdict
    token = getattr(state_obj, "access_token", None)
    if token is None:
        return None
    ok = _credentials_ok(
        request.headers.get("authorization"), _cookie_header(request), token
    )
    return None if ok else 401


def _is_authenticated(request: Request) -> bool:
    """这次请求是否已通过鉴权（判据在 `_auth_verdict`，这里只是布尔包装）。"""
    return _auth_verdict(request) is None


async def _require_auth(request: Request) -> None:
    """鉴权守卫。挂在 `dependencies=` 上，**不是**写在路由体里。

    ## ⚠️ 为什么必须是依赖而不是路由体内的第一行

    与 `_check_origin` 同一个理由，而且更严重：写在体内时 FastAPI 会先做
    请求体校验 —— 未认证 + 坏 JSON 拿到的是 `422`（"你的 body 结构不对"），
    这等于给未认证者一个**请求体结构探测器**。挂成依赖时实测是 401。

    ## 为什么 `None` 时直接放行

    本机零配置（`--host 127.0.0.1` 且没配口令）是开发与测试的默认形态。
    非本机监听 + 没口令的组合在**启动期**就被 `check_bind_safety` 拒掉了，
    所以这里的放行不会变成"公网上裸奔"。
    """
    verdict = _auth_verdict(request)
    if verdict is None:
        return
    if verdict == 403:
        raise HTTPException(status_code=403, detail="代理身份不符")
    raise HTTPException(
        status_code=401,
        detail="需要访问口令",
        headers={"WWW-Authenticate": "Bearer"},
    )


async def _actor_guard(request: Request, _: None = Depends(_require_auth)) -> str:
    """多租户的操作者（`Depends(_actor_guard)`）。**必须先过 `_require_auth`**。

    把它做成依赖而不是在路由体里现算：写端点用 `dependencies=_PROTECTED_WRITE`
    做闸，读端点用 `dependencies=_PROTECTED` —— 两者都要拿到 actor 才能作用域化，
    而"谁先谁后"由 FastAPI 的依赖图保证（`_actor_guard` 依赖 `_require_auth`）。
    """
    return _actor_from_headers(request)


async def _owned_session(s, sid: str, actor: str):  # noqa: ANN001, ANN202
    """按 `sid + user_id` 取会话；不属于我 / 不存在 ⇒ 同一个 404（不区分）。"""
    row = (
        await s.execute(
            select(Session).where(Session.id == sid, Session.user_id == actor)
        )
    ).scalar_one_or_none()
    if row is None:
        raise HTTPException(404, "会话不存在")
    return row


async def _assert_run_owned(sid: str, rid: str, actor: str) -> None:
    """`rid` 属于我的会话吗？不属于 ⇒ 404（与"rid 不存在"同体同文）。

    ⚠️ Run 级端点（审批 / 取消 / 事件流）走的是 `RunManager` 的**内存 + 数据库**
    路径，那里没有 user 概念（Run 归属在 `sessions.user_id` 上）。所以作用域
    必须在**进 manager 之前**由这里判 —— 否则 alice 猜到一个 run_id 就能取消
    别人的生成、批准别人的写操作（ADR-064）。
    """
    async with state.maker() as s:
        owned = (
            await s.execute(
                select(Run.id)
                .join(Session, Run.session_id == Session.id)
                .where(Run.id == rid, Session.user_id == actor)
            )
        ).scalar_one_or_none()
    if owned is None:
        raise HTTPException(404, "会话不存在")


class LlmSettingsBody(BaseModel):
    """`PUT /api/settings/llm` 的请求体。`extra="forbid"`：多传字段是写错了。"""

    model_config = ConfigDict(extra="forbid")

    api_key: str = Field(min_length=1, max_length=4096)
    #: 服务端固定的提供商 id（见 `coach/llm_keys.py` 的 `PROVIDERS`）；空 = 沿用实例默认上游。
    provider: str | None = None
    model: str | None = None


def _upstream_for_actor(state_obj, actor: str, *, is_admin: bool) -> tuple[str, dict[str, str], str]:
    """**这一轮该用谁的上游**（ADR-065）：先看这个用户自己的 key，管理员回落到实例那份。

    返回 `(url, headers, model)`。三条规则：

    1. 用户填了自己的 key ⇒ 用它（`provider` 留空则沿用实例默认上游；`model` 留空则沿用实例默认）；
    2. 没填 + 是管理员（`owner`）⇒ 用实例那份（`V2_API_KEY` 的老行为，别让自己用不了）；
    3. 没填 + 不是管理员 + 实例那份 key **存在** ⇒ 400，明说去哪儿填；
    4. 实例根本没配 key（自建网关 / mock / 测试）⇒ 不拦（没有"花谁的钱"的问题）。

    ⚠️ 只在这里拼 Authorization，**不**改 `state.upstream_headers`（那是实例级共享字典，
    每个并发 Run 各读各的会互相踩）。

    ⚠️⚠️ 2026-12-20 安全收口（评审 P0）：**用户自己那把 key 的请求只带 Authorization**，
    **绝不合并实例级 `V2_HEADER_*`**（那可能是网关会话头/私有鉴权头，发给用户指定的站点
    等于外泄）。用户也再没有 `provider_url` 入口 —— 网址只能来自服务端 `PROVIDERS` 表。
    """
    row = read_user_llm(state_obj.data_dir, actor) if getattr(state_obj, "data_dir", "") else None
    if row:
        return (
            resolve_provider_url(row.get("provider")) or state_obj.upstream_url,
            {"Authorization": f"Bearer {row['api_key']}"},
            row.get("model") or state_obj.model,
        )
    has_instance_key = "Authorization" in state_obj.upstream_headers
    if has_instance_key and is_admin:
        # 管理员（通常是 owner）没填自己的 key 时用实例那份（`V2_API_KEY` 的老行为）
        return state_obj.upstream_url, dict(state_obj.upstream_headers), state_obj.model
    if not has_instance_key:
        # 实例**根本没配 key**（本机 mock / 自建网关 / 测试）：没有"花谁的钱"的问题，
        # 谁也不该被拦在 400 上 —— 否则本地/自建部署必须给每个用户发一份假 key。
        return state_obj.upstream_url, dict(state_obj.upstream_headers), state_obj.model
    raise HTTPException(
        status_code=400,
        detail="还没有配置你自己的模型 API key —— 到「设置 → 模型」里填上就能用了",
    )


class LoginBody(BaseModel):
    """登录请求。`extra="forbid"`：多传字段是调用方写错了，不该静默忽略。"""

    model_config = ConfigDict(extra="forbid")

    token: str = Field(min_length=1, max_length=200)


#: 只读端点的依赖表：鉴权。
_PROTECTED = [Depends(_require_auth)]
#: 写端点的依赖表：鉴权 + Origin 校验。
_PROTECTED_WRITE = [Depends(_check_origin), Depends(_require_auth)]


class ApprovalDecisionBody(BaseModel):
    """`decision` 是严格枚举：拼错就是 422，不会被当成 deny 静默处理。

    静默降级在这里特别危险 —— 把 `"alllow"` 当成拒绝，用户会以为自己批准了。
    """

    model_config = ConfigDict(extra="forbid")

    decision: Literal["allow", "deny"]


class ApprovalResolvedOut(BaseModel):
    approval_id: str
    outcome: str


# ============================================================
# 应用状态：全部显式装配，不用模块全局
# ============================================================


class AppState:
    def __init__(
        self,
        maker: async_sessionmaker[AsyncSession],
        bus: EventBus,
        log: EventLog,
        buffer: ActiveRunBuffer,
        manager: RunManager,
        *,
        engine: AsyncEngine | None = None,
        upstream_url: str = "http://upstream.invalid/v1/chat/completions",
        upstream_headers: dict[str, str] | None = None,
        registry: ToolRegistry | None = None,
        loop_config: LoopConfig | None = None,
        model: str = "placeholder",
        http_client: httpx.AsyncClient | None = None,
        system_prompt: str = SYSTEM_PROMPT_TEXT,
        extra_http_clients: list[httpx.AsyncClient] | None = None,
        access_token: str | None = None,
        require_proxy_user: str | None = None,
        proxy_policy: ProxyPolicy | None = None,
        user_map: Callable[[str], str] | None = None,
        data_dir: str = "",
    ) -> None:
        self.maker = maker
        self.bus = bus
        self.log = log
        self.buffer = buffer
        self.manager = manager
        # ⚠️ engine 必须留引用：关停时要 `engine.dispose()` 归还连接、
        #    让 aiosqlite 的 `_connection_worker` 线程退出。
        #    之前 build_state 建完 engine 只用它建表就丢了 ——
        #    于是 lifespan 里根本调不到 dispose。
        self.engine = engine
        self.upstream_url = upstream_url
        self.upstream_headers = upstream_headers or {}
        # ⚠️⚠️ **不能写 `registry or default_registry()`**。
        #
        # `ToolRegistry` 定义了 `__len__`（`tools.py:234`），于是**空实例是假值**：
        # `bool(ToolRegistry()) == False`。`or` 会把调用方明确传进来的空 registry
        # 丢掉，换成默认的 echo + slow。
        #
        # 后果是"我只要 probe_write，别的都不要"这种**合法诉求**被静默改成
        # "我要 echo + slow"，而且它不报错 —— 探针装不上，测试里看起来像
        # "注册代码没跑"。
        #
        # 这和 `run_manager.py:523` 记录的 `buffer or ActiveRunBuffer()` 是同一个病。
        # 同类形态一律用 `is not None`。
        self.registry = registry if registry is not None else default_registry()
        self.loop_config = loop_config or LoopConfig()
        # 上游要求的模型名，由 main.py 从 V2_MODEL 注入。
        self.model = model
        # ⚠️⚠️ 共享的 HTTP 客户端，**不能每个 Run 新建一个**。
        #
        # 原代码在 `create_run` 里 `httpx.AsyncClient(...)` —— 每次提交
        # 指令都丢弃 TCP/TLS 连接池，每次新对话多付 100-300ms 握手延迟。
        # 而且这个对象从来没被 close，连接槽位靠 GC 回收。
        #
        # 更糟的是它逼出了 `main.py` 里那段**全局 monkey-patch**：
        # 因为 client 是在路由函数内部就地构造的，测试要替换上游
        # 只能去篡改 `httpx.AsyncClient.__init__`。
        #
        # 我自己在文档里反复批判 v1 的 monkey-patch 全局
        # （`loop.ask = fake` 那 40 处），然后在这里干了同一件事。
        # 根因就是这个字段缺席 —— 没有注入口，测试只能去改全局。
        self.http_client = http_client
        # ⚠️ 系统提示词**单一来源**在这里。
        #
        # 原来 `loop._system_message()` 直接返回模块常量、`/api/meta` 也直接
        # `len(SYSTEM_PROMPT_TEXT)` —— 两处各读一份字面量。换提示（接上研数工具之后
        # 就是考研数学教练的提示）时，状态栏报的长度要跟着变，否则 ContextMeter
        # 里「系统提示词」那一段是旧数字，而它看起来完全正常。
        self.system_prompt = system_prompt
        # 与 LLM **不共用**的 HTTP 客户端（研数工具用独立的一个）。
        #
        # 为什么不共用 `state.http_client`：
        #   · 超时预算不同（上游 300s，研数 10s）；
        #   · `--fake-upstream-body` 会把 `state.http_client` 换成 MockTransport
        #     —— 共用的话研数请求会被那个假上游劫持。
        # 这里只负责持有引用，关闭在 main.py 的 lifespan 里（与 http_client 一起）。
        self.extra_http_clients = list(extra_http_clients or [])
        # 模型的静态元信息（上下文窗口 / 最大输出 / 来源）。
        #
        # ⚠️ 默认是 `None` 而不是 `ModelInfo()` ——
        #    `None` 表示"还没探测过"，探测后才有对象。
        #    探测是启动时的一次性 async 动作，在 lifespan 里做；
        #    探不到就是 `context_window=None`，`/api/meta` 如实报 unknown，
        #    前端据此整块不渲染 ContextMeter。
        self.model_info: ModelInfo | None = None
        # 访问口令（`None` = 本机零配置模式，不启鉴权）。
        #
        # ⚠️ 这里存的是**口令原文**，不是摘要：Bearer 校验要跟原始口令比。
        #    Cookie 里放的才是 HMAC 摘要（见 `auth.cookie_value`）。
        #    它只活在进程内存里，不写库、不进日志。
        self.access_token: str | None = access_token
        # 前置反代要求注入的用户名（`--require-proxy-user` / `V2_REQUIRE_PROXY_USER`）。
        #
        # `None` = 不启用反代身份闸（本机零配置或口令模式）。
        # 非空时**只认** `Remote-User` 头，且必须是这个名字 —— 它会覆盖
        # `access_token` 那套判据（两者互斥，启动期 `check_auth_config` 已拦）。
        #
        # 为什么单租户进程还要这一道：线上 `math.zhu2006.xyz` 是**多用户** Authelia
        # （`users` 组），而教练握着 owner 的研数 Bearer、`v2.db` 也是单租户。
        # "反代放行了"不等于"进来的人是 owner"。
        self.require_proxy_user: str | None = require_proxy_user
        # 多用户反代策略（ADR-064）。`None` 且 `require_proxy_user` 非空时按旧的单人闸推导。
        self._proxy_policy: ProxyPolicy | None = proxy_policy
        # `Remote-User` → bridge 侧 user id 的映射（管理员 `zhu` → `owner`，
        # 由 `bridge/api.py` 注入；单进程里两边必须用同一套 user id，否则
        # 教练读到的与研数写回的会落在**两个不同的人**名下）。默认恒等。
        self.user_map = user_map or (lambda name: name)
        # 数据目录（每用户上游凭据的 0600 文件就落 `<data_dir>/llm/`，ADR-065）
        self.data_dir = data_dir

    @property
    def proxy_policy(self) -> ProxyPolicy | None:
        """反代身份策略；旧的单人闸 `require_proxy_user` 等价于"白名单只有他、他也是管理员"。"""
        if self._proxy_policy is not None:
            return self._proxy_policy
        if self.require_proxy_user is not None:
            return ProxyPolicy(frozenset({self.require_proxy_user}), frozenset({self.require_proxy_user}))
        return None

    def actor_of(self, remote_user: str) -> str:
        """`Remote-User` → bridge 侧 user id（`zhu` → `owner`）。"""
        return self.user_map(remote_user)


#: 免鉴权的 `/api` 路径（登录门本身）。
#:
#: 单独抽成常量是为了**唯一来源**：早闸中间件与静态清单测试都读它，
#: 不会出现"我记得要豁免 login 但忘了 exempt"的漂移。
AUTH_EXEMPT_PATHS: frozenset[str] = frozenset(
    {"/api/auth/status", "/api/auth/login", "/api/auth/logout"}
)


class AccessGateMiddleware:
    """**早闸**：在 FastAPI 解析请求体之前就把未认证的 `/api/*` 挡掉。

    ## 为什么依赖层之外还需要这一道（实测，不是保险起见）

    `_require_auth` 挂在 `dependencies=` 上确实先于**字段**校验跑 —— 但它
    **晚于 JSON 解析**。实测（FastAPI 0.165）：

        未认证 + 坏 JSON body + dependencies=[Depends(拒绝)]  →  422（不是 401）
        未认证 + 合法 JSON + 字段不对                          →  401

    也就是畸形 JSON 那条路径由框架在进入依赖之前就 422 了。要拿到 401
    必须再往外一层：纯 ASGI 中间件（**不是** `BaseHTTPMiddleware` ——
    它会包一层 body 管道，对 SSE 是已知破坏面，`_check_origin` /
    `RequestContextMiddleware` 两处都记着这件事）。

    ## 为什么两道都要

    · 中间件是**行为闸**：对任何 `/api/*` 都生效，包括将来在别处挂的路由；
    · 路由级 `Depends(_require_auth)` 是**可查的声明**：
      `test_every_protected_api_route_requires_auth` 逐个路由盯着它，
      少一条就转红。单靠中间件的话，"漏挂"永远不会被发现。

    ## `state` 为什么是构造参数（而不是 `scope["app"].state.s`）

    `scope["app"]` 只在 **Starlette 自己的路由层**注入。任何不经过
    `Starlette.__call__` 的 ASGI 直调（测试里的 `ASGITransport`、
    某些中间件栈）都可能拿不到它 —— 拿到 `None` 时**取不到口令就放行**
    是 fail-open，等于"换条路进来就免鉴权"。构造期注入把这个洞堵死。
    """

    def __init__(self, app: Any, state: AppState | None = None) -> None:
        self.app = app
        self.state = state

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        path = str(scope.get("path") or "")
        if not path.startswith("/api/") or path in AUTH_EXEMPT_PATHS:
            await self.app(scope, receive, send)
            return
        # ⚠️ fail-closed：注入的 state 若缺失，就退回去读 `scope["app"]`；
        #    两处都没有时 **token=None 会让它放行** —— 所以这里显式报错，
        #    绝不允许"取不到口令 ⇒ 不鉴权"。
        state_obj = self.state
        if state_obj is None:
            app_obj = scope.get("app")
            state_obj = getattr(getattr(app_obj, "state", None), "s", None)
        if state_obj is None:
            raise RuntimeError("AccessGateMiddleware 没有拿到 AppState，拒绝放行")
        # ⚠️ 反代用户模式**先**判（两模式互斥，启动期已拦住同时配置）：
        #    这条分支下 token 必然是 None，走下面的 token 分支会无条件放行。
        policy = getattr(state_obj, "proxy_policy", None)
        if policy is not None:
            verdict = _scope_proxy_verdict(scope, policy)
            if verdict is None:
                await self.app(scope, receive, send)
                return
            await _send_gate_error(send, verdict)
            return
        token = getattr(state_obj, "access_token", None)
        if token is None or _scope_authenticated(scope, token):
            await self.app(scope, receive, send)
            return
        await _send_401(send)


def _bearer_of(auth_header: str | None) -> str | None:
    """`Authorization: Bearer x` → `x`（其它方案/畸形头一律 `None`）。"""
    if not auth_header:
        return None
    parts = auth_header.split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return None
    return parts[1].strip() or None


def _credentials_ok(
    auth_header: str | None, cookie_header: str | None, token: str
) -> bool:
    """**唯一的凭据判据**：Bearer 或 HMAC Cookie 命中其一即通过。

    早闸中间件（纯 ASGI，只有 header 对）与路由依赖（有 Request 对象）都调它 ——
    两处各写一遍判据的话，改一处漏一处就是"某条路径上鉴权被悄悄放宽"。
    """
    if tokens_match(_bearer_of(auth_header), token):
        return True
    if cookie_header is None:
        return False
    jar = SimpleCookie()
    with contextlib.suppress(Exception):
        jar.load(cookie_header)
    morsel = jar.get(COOKIE_NAME)
    return cookie_matches(morsel.value if morsel is not None else None, token)


def _scope_authenticated(scope: Any, token: str) -> bool:
    """纯 ASGI 场景下判断凭据（从 scope 的原始 headers 里取）。

    ⚠️ `cookie` 必须**收集全部同名头再拼**：HTTP/2（RFC 9113 §8.2.3）允许
    把 Cookie 拆成多条 `cookie:` 头发送，Caddy 默认 HTTP/2。只读第一条的话
    —— 同域下只要 `authelia_session` 之类排在前面 —— `v2_session` 会被
    静默丢掉，用户明明登录过却拿到 401（且没有任何日志能解释它）。
    """
    auth_header: str | None = None
    cookies: list[str] = []
    for raw_name, raw_value in scope.get("headers") or []:
        name = raw_name.decode("latin-1").lower()
        value = raw_value.decode("latin-1")
        if name == "authorization" and auth_header is None:
            auth_header = value
        elif name == "cookie":
            cookies.append(value)
    cookie_header = "; ".join(cookies) if cookies else None
    return _credentials_ok(auth_header, cookie_header, token)


def _scope_proxy_verdict(scope: Any, policy: ProxyPolicy) -> int | None:
    """纯 ASGI 场景下的 `Remote-User` 判据（收全部同名头，交给 auth 那唯一一处判）。"""
    values: list[str] = []
    for raw_name, raw_value in scope.get("headers") or []:
        if raw_name.decode("latin-1").lower() == PROXY_USER_HEADER:
            values.append(raw_value.decode("latin-1"))
    verdict, _remote = proxy_actor(values, policy)
    return verdict


async def _send_gate_error(send: Any, status: int) -> None:
    """早闸的拒绝响应。`body` 形状与 `HTTPException` 一致（`{detail}`）。

    ⚠️ `403` 时**不带** `WWW-Authenticate`：401 那一条告诉客户端"换凭据再来"，
    403 是"你的凭据我们认得出，但这个人不行" —— 挂上认证挑战头会让浏览器
    弹一个永远输不对的登录框。
    """
    detail = "代理身份不符" if status == 403 else "需要访问口令"
    body = json.dumps({"detail": detail}, ensure_ascii=False).encode()
    headers = [
        (b"content-type", b"application/json; charset=utf-8"),
        (b"content-length", str(len(body)).encode()),
    ]
    if status == 401:
        headers.append((b"www-authenticate", b"Bearer"))
    await send(
        {"type": "http.response.start", "status": status, "headers": headers}
    )
    await send({"type": "http.response.body", "body": body})


async def _send_401(send: Any) -> None:
    await _send_gate_error(send, 401)


def create_app(state: AppState) -> FastAPI:
    """建 app。state 从外面注入 —— 测试可以塞假上游。"""
    app = FastAPI(title="agent-v2", version="0.1.0")

    # ⚠️ 顺序是 **LIFO**：`add_middleware` 每次插到列表最前，而 Starlette 按
    #    列表顺序从外往内包 —— 所以**后加的在外面、先执行**。
    #    早闸必须在 RequestContextMiddleware **内侧**：它 `_send_401` 直接
    #    返回，外层没跑过的中间件就永远没有机会补 `X-Request-ID`、也不会
    #    记那条 `http_request status=401` 的访问日志（实测过：401 请求
    #    既没 header 也没日志，等于"被挡掉的请求在日志里是黑洞"）。
    # ⚠️ 纯 ASGI 中间件（**不是** `@app.middleware("http")`）：后者会包一层
    #    body 管道，对 SSE 端点是已知破坏面。
    app.add_middleware(AccessGateMiddleware, state=state)
    app.add_middleware(RequestContextMiddleware)
    app.state.s = state

    @app.exception_handler(_Conflict)
    async def _conflict_handler(_req: Request, exc: _Conflict) -> JSONResponse:
        """把 `_Conflict` 渲染成**平铺**的 409。

        统一了 `create_run`（单活冲突）和 `delete_session`（不能删活跃会话）
        两处 —— 它们原来一个是嵌套两层 dict、一个是纯字符串。

        ⚠️ `code` 必须在这里**显式**传下去。只给 `ConflictOut` 加一列
        不会让新端点的 `code` 出现：中间还有 `_Conflict.__init__` 和
        这个处理器两层。漏掉的表现是 —— DB 正确、状态码正确、
        但 409 的 body 里 `code` 恒为 `null`（规划 §13 避坑点 2）。
        """
        return JSONResponse(
            status_code=409,
            content=ConflictOut(
                detail=exc.detail, active_run_id=exc.active_run_id, code=exc.code
            ).model_dump(),
        )

    # ---------- 鉴权 ----------
    #
    # ⚠️ 三个端点**故意不挂** `_require_auth`：
    #    `/status` 要能在"还没登录"时回答"这个服务要不要口令"，
    #    `/login` 是拿口令的入口，`/logout` 只是删自己的 Cookie。
    #    静态清单测试 `test_every_protected_api_route_requires_auth` 里
    #    它们就是白名单 —— 除了这三个，任何 `/api/*` 漏挂鉴权都会转红。

    @app.get("/api/auth/status")
    async def auth_status(request: Request) -> dict[str, object]:
        """要不要口令、我现在算不算已登录。**免鉴权**（它不泄露任何东西）。

        ## 反代用户模式下的字段语义（`require_proxy_user` 非空）

        · `auth_required = False` —— **不弹教练自己的口令门**。认证在前置反代那层，
          再要一次口令就是让用户登两遍（而且教练没有口令可给）。
        · `proxy_user_required = True` —— 前端据此知道"门不是我开的，别拿登录框糊我"。
        · `authenticated` 仍然**如实**回答：`Remote-User` 不是要求的那个人时
          它是 `False`（此时每个 `/api/*` 都 403，前端应显示"无权限"而不是"请登录"）。

        ⚠️ 这个端点本身在 `AUTH_EXEMPT_PATHS` 里（免鉴权）：它要能在"还没进门"时
        回答"这个服务要不要口令"。代价是未带 `Remote-User` 的请求也能读到它 ——
        所以它**不许**回显要求的具体用户名。
        """
        payload: dict[str, object] = {
            "auth_required": state.access_token is not None,
            "authenticated": _is_authenticated(request),
        }
        # ⚠️ ADR-064：判据从 `require_proxy_user` 改成 `proxy_policy`（多用户那一档
        #    可能只设了 `V2_PROXY_USERS`/`V2_ADMIN_USERS`，`require_proxy_user` 是 None）。
        if state.proxy_policy is not None:
            payload["proxy_user_required"] = True
        return payload

    @app.post("/api/auth/login", dependencies=[Depends(_check_origin)])
    async def auth_login(request: Request, body: LoginBody) -> JSONResponse:
        """口令换 Cookie。

        Cookie 里放的是 `HMAC-SHA256(口令, 上下文)` 的摘要（`httponly`、
        `samesite=lax`），**不是口令原文** —— 前端 JS 读不到它，即使读到了
        也不能拿去当 Bearer 用。
        """
        if state.access_token is None:
            raise HTTPException(400, "本进程未启用访问口令（V2_ACCESS_TOKEN 未设置）")
        if not tokens_match(body.token, state.access_token):
            # ⚠️ 只说"无效"：既不说"你给的是什么"，也不透露长度/前缀。
            raise HTTPException(401, "访问口令无效")
        resp = JSONResponse({"ok": True})
        secure = looks_like_https(
            request.url.scheme, request.headers.get("x-forwarded-proto")
        )
        resp.set_cookie(
            COOKIE_NAME,
            cookie_value(state.access_token),
            httponly=True,
            samesite="lax",
            path="/",
            secure=secure,
        )
        return resp

    @app.post("/api/auth/logout", dependencies=[Depends(_check_origin)])
    async def auth_logout() -> JSONResponse:
        """删掉自己的 Cookie。没有 Cookie 时也返回 200（幂等）。"""
        resp = JSONResponse({"ok": True})
        resp.delete_cookie(COOKIE_NAME, path="/")
        return resp

    # ---------- 模型设置（每用户自己的上游凭据，ADR-065）----------

    @app.get(
        "/api/settings/llm",
        dependencies=_PROTECTED,
    )
    async def get_llm_settings(
        request: Request, actor: str = Depends(_actor_guard)
    ) -> dict[str, Any]:
        """我自己的上游配置（**脱敏**：只有 `configured` / `model` / `key_hint`）。

        `providers` 是**单源**（`coach.llm_keys.PROVIDERS`）下发的 id 列表 —— 前端下拉框照它渲染，
        这样"加了第七家"只改服务端一处，前端不会漂成一个过时的枚举（ADR-069）。
        """
        view = public_view(read_user_llm(state.data_dir, actor))
        # 没填自己的人是不是还能用（管理员回落到实例 key）—— 前端据此显示"可以直接用"还是"去填 key"
        #
        # ⚠️ 只在自己**没配**的时候才是 True：已经配了自己的 key 的人，"还能回落实例那份"是个
        #    假陈述（`_upstream_for_actor` 的规则 1 优先于规则 2，永远不会回落）。
        #    真实服务上 GET 曾经在 configured=true 时也回 true（PUT 那条路回 false）——
        #    同一个字段两条路两个值，前端又恰好先看 `configured` 才没露馅（ADR-069 顺手对齐）。
        fallback = bool(
            not view["configured"]
            and _actor_is_admin(request)
            and "Authorization" in state.upstream_headers
        )
        return {**view, "providers": sorted(PROVIDERS), "fallback_available": fallback}

    @app.put(
        "/api/settings/llm",
        dependencies=_PROTECTED_WRITE,
    )
    async def put_llm_settings(
        body: LlmSettingsBody, actor: str = Depends(_actor_guard)
    ) -> dict[str, Any]:
        """写我自己的上游配置（明文 key 只在这一次请求体里出现，**不回显、不写日志**）。"""
        try:
            view = write_user_llm(
                state.data_dir, actor,
                provider=body.provider or "",
                model=body.model or "",
                api_key=body.api_key,
            )
        except LlmKeyError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None
        log.info("llm.settings_updated", user=actor)      # ⚠️ 只记"谁改了"，不记 key
        return {**view, "fallback_available": False}

    @app.delete(
        "/api/settings/llm",
        dependencies=_PROTECTED_WRITE,
    )
    async def delete_llm_settings(
        request: Request, actor: str = Depends(_actor_guard)
    ) -> dict[str, Any]:
        """删掉我自己的配置（幂等）。删完回到"没有自己的 key"的状态。"""
        delete_user_llm(state.data_dir, actor)
        log.info("llm.settings_deleted", user=actor)
        fallback = bool(
            _actor_is_admin(request) and "Authorization" in state.upstream_headers
        )
        return {**public_view(None), "fallback_available": fallback}

    # ---------- 会话 ----------

    # ⚠️ `dependencies=` 挂在**每一个**写端点上（不是只有审批那一条）。
    # 理由见 `_check_origin`：浏览器能用一个不带 body 的简单请求
    # （`POST /api/runs/{rid}/cancel` 就是）跨站打过来，而 CORS 拦不住它 ——
    # 只有 Origin 校验能。静态清单由 `test_every_write_route_checks_origin` 守着。
    @app.post(
        "/api/sessions",
        response_model=SessionOut,
        dependencies=_PROTECTED_WRITE,
    )
    async def create_session(
        body: CreateSessionBody, actor: str = Depends(_actor_guard)
    ) -> SessionOut:
        sid = new_id("sess")
        ts = now_iso()
        async with state.maker() as s:
            # ⚠️ 以前这里写死 `user_id="local"`（单租户）。现在按**发起者**落库 ——
            #    这张表从第一天就有这一列（models.py 里就写着"为多租户留扩展位"）。
            s.add(Session(id=sid, user_id=actor, title=body.title, created_at=ts, updated_at=ts))
            await s.commit()
        return SessionOut(id=sid, title=body.title, created_at=ts, updated_at=ts)

    @app.get(
        "/api/sessions/{sid}/messages",
        response_model=list[MessageOut],
        dependencies=_PROTECTED,
    )
    async def list_messages(
        sid: str,
        after_seq: int = Query(default=0, ge=0),
        actor: str = Depends(_actor_guard),
    ) -> list[MessageOut]:
        """读历史。服务端是唯一来源。

        `after_seq` 让长会话可以增量拉 —— 不是性能优化，
        是**让"客户端不需要拿全量"这件事成为可能**。
        """
        async with state.maker() as s:
            # ⚠️ 作用域在这里（ADR-064）：**别人的会话与不存在同体同文（404）**——
            #    区分了就成了探测口（"这个 sid 存在吗"）。
            exists = (
                await s.execute(
                    select(Session.id).where(Session.id == sid, Session.user_id == actor)
                )
            ).scalar_one_or_none()
            if exists is None:
                raise HTTPException(404, "会话不存在")
            rows = (
                await s.execute(
                    select(Message)
                    .where(Message.session_id == sid, Message.seq > after_seq)
                    .order_by(Message.seq)
                )
            ).scalars().all()
        import json

        out = []
        for r in rows:
            try:
                payload = json.loads(r.payload_json)
            except json.JSONDecodeError:
                payload = {"role": r.role, "content": "[历史记录损坏]"}
            try:
                meta = json.loads(r.meta_json) if r.meta_json else None
            except json.JSONDecodeError:
                # meta 坏了不该让整条消息打不开 —— 它是附加信息。
                meta = None
            out.append(
                MessageOut(
                    id=r.id,
                    seq=r.seq,
                    role=r.role,
                    run_id=r.run_id,
                    payload=payload,
                    meta=meta,
                )
            )
        return out

    @app.get(
        "/api/sessions/{sid}/attempts",
        response_model=list[AttemptOut],
        dependencies=_PROTECTED,
    )
    async def list_attempts(sid: str, actor: str = Depends(_actor_guard)) -> list[AttemptOut]:
        """列出该会话所有未成功的尝试，按写入时间正序。

        ## 为什么前端需要它

        历史消息里**看不到失败** —— 失败的那一轮没有 message 落库
        （这是刻意的：`Attempt` 表注释写着"tool_calls 必须整批丢弃，
        存下来只会诱导未来的代码把它补回去"）。

        所以前端必须单独拉这个端点，才能在这些位置渲染"这里断过"：
          · 用户取消 → 界面上要有个收尾说明，不能让气泡永远转圈
          · 上游超时 → 要能告诉用户"不是你没发出去，是对方没回"
          · 工具中途被中断 → 要标出哪些工具没跑完

        ## 排序用 `created_at` 还是 `after_message_seq`？

        用 `after_message_seq` **升序**：它是"写这条 attempt 时该会话的
        最大 message.seq"，也就是它在历史数组里的**确切插入下标**。
        `created_at` 会撞（同一毫秒内的多条 attempt 顺序不稳定）。
        """
        async with state.maker() as s:
            row = (
                await s.execute(
                    select(Session).where(Session.id == sid, Session.user_id == actor)
                )
            ).scalar_one_or_none()
            if row is None:
                raise HTTPException(404, "会话不存在")
            rows = (
                await s.execute(
                    select(Attempt)
                    .where(Attempt.session_id == sid)
                    # ⚠️ 排序必须稳定。`created_at` 会撞（同一毫秒内
                    #    两条 attempt 完全可能），撞了顺序就不确定 ——
                    #    界面每次刷新痕迹位置会跳。
                    #
                    #    `id` 是 `new_id()` 生成的，虽然是随机串不表意，
                    #    但它**单调唯一**，作为最后一级 tie-break 足够：
                    #    我们只需要"顺序稳定"，不需要"按时间精确"。
                    .order_by(
                        Attempt.after_message_seq,
                        Attempt.created_at,
                        Attempt.id,
                    )
                )
            ).scalars().all()
        return [
            AttemptOut(
                id=r.id,
                run_id=r.run_id,
                turn=r.turn,
                ok=r.ok,
                category=r.category,
                detail=r.detail,
                interrupted=r.interrupted,
                after_message_seq=r.after_message_seq,
                created_at=r.created_at,
            )
            for r in rows
        ]

    @app.get(
        "/api/sessions",
        response_model=list[SessionOut],
        dependencies=_PROTECTED,
    )
    async def list_sessions(actor: str = Depends(_actor_guard)) -> list[SessionOut]:
        """列出**我的**会话，按 `updated_at` 倒序。

        倒序是契约而不是习惯：侧栏直接渲染，前端不做二次排序。
        `updated_at` 在提交消息、改标题、Run 收尾时都会推进。

        ⚠️ ADR-064：`WHERE user_id = 我` —— 复核回件实测过：这条查询原来**一条**
        `user_id` 条件都没有，第 2 个用户登录会直接看到别人全部对话。
        """
        async with state.maker() as s:
            rows = (
                await s.execute(
                    select(Session)
                    .where(Session.user_id == actor)
                    .order_by(Session.updated_at.desc())
                )
            ).scalars().all()
        return [
            SessionOut(id=r.id, title=r.title, created_at=r.created_at, updated_at=r.updated_at)
            for r in rows
        ]

    @app.get(
        "/api/sessions/{sid}",
        response_model=SessionDetailOut,
        dependencies=_PROTECTED,
    )
    async def get_session(sid: str, actor: str = Depends(_actor_guard)) -> SessionDetailOut:
        """会话详情，含 `active_run_id`。"""
        async with state.maker() as s:
            row = (
                await s.execute(
                    select(Session).where(Session.id == sid, Session.user_id == actor)
                )
            ).scalar_one_or_none()
            if row is None:
                raise HTTPException(404, "会话不存在")
            active = (
                await s.execute(
                    select(Run.id).where(Run.session_id == sid, Run.status.in_(ACTIVE_STATUSES))
                )
            ).scalar_one_or_none()
        return SessionDetailOut(
            id=row.id,
            title=row.title,
            created_at=row.created_at,
            updated_at=row.updated_at,
            active_run_id=active,
        )

    @app.patch(
        "/api/sessions/{sid}",
        response_model=SessionOut,
        dependencies=_PROTECTED_WRITE,
    )
    async def patch_session(
        sid: str, body: PatchSessionBody, actor: str = Depends(_actor_guard)
    ) -> SessionOut:
        """改标题。推进 `updated_at` —— 否则侧栏排序不会把它顶上去。"""
        async with state.maker() as s:
            row = (
                await s.execute(
                    select(Session).where(Session.id == sid, Session.user_id == actor)
                )
            ).scalar_one_or_none()
            if row is None:
                raise HTTPException(404, "会话不存在")
            row.title = body.title
            row.updated_at = now_iso()
            await s.commit()
            return SessionOut(
                id=row.id, title=row.title, created_at=row.created_at, updated_at=row.updated_at
            )

    @app.delete(
        "/api/sessions/{sid}",
        status_code=204,
        dependencies=_PROTECTED_WRITE,
    )
    async def delete_session(sid: str, actor: str = Depends(_actor_guard)) -> Response:
        """删除会话（级联清空消息/事件/尝试）。

        ## 为什么有活跃 Run 时必须 409

        无脑删 Session 行 → SQLite 外键级联把 runs/messages/run_events
        全清光，但内存里 `RunManager._active` 和后台 `run_loop` 协程
        **还在跑**。它下一次写库就是 `FOREIGN KEY constraint failed`，
        而且在内存里留下死条目。

        这与 `uq_runs_one_active_per_session` 对称：单活约束拒绝第二个 Run，
        删除就必须拒绝"还有活跃 Run 的会话"。前端要删得先 cancel、
        等终结、再 delete。
        """
        # ⚠️⚠️ 检查活跃 Run 与删除必须在**同一个 `BEGIN IMMEDIATE` 写事务**里。
        #
        # 原来（两个 `async with state.maker()`）有两个真实的洞：
        #     t1 查到"没有活跃 Run"
        #     t2 ＜另一个请求 create_run 成功，会话变成有活跃 Run＞
        #     t3 删除执行，级联把 Runs/Messages/RunEvents 全清光，
        #        而那个 Run 的 run_loop 协程**还在跑**
        #     t4 协程下次写库 → FOREIGN KEY constraint failed
        #
        # 而"合进一个普通事务"**并不够** —— 这是这一版修掉的关键误解：
        # SQLite 默认 `BEGIN DEFERRED`，`SELECT` 根本不拿写锁（只拿读快照），
        # 所以上面的 t1→t2 窗口在"一个事务里"依然存在；而且升级写锁时如果
        # 快照已过期，拿到的是 `SQLITE_BUSY_SNAPSHOT`（`busy_timeout` 管不到，
        # 直接 `OperationalError: database is locked`）而不是"等一下就好"。
        # 实测：deferred 下 A 读完、B 提交、A 再写 → 立刻 locked。
        #
        # `write_txn` 在事务一开始就 `BEGIN IMMEDIATE` 拿 RESERVED 锁：
        # 并发的 create_run 只能等这条锁，等不到就 5 秒后 locked —— 于是
        # "查到的没有活跃 Run"在锁释放之前一直是事实。
        async with write_txn(state.maker) as s:
            row = (
                await s.execute(
                    select(Session).where(Session.id == sid, Session.user_id == actor)
                )
            ).scalar_one_or_none()
            if row is None:
                raise HTTPException(404, "会话不存在")
            active = (
                await s.execute(
                    select(Run.id).where(Run.session_id == sid, Run.status.in_(ACTIVE_STATUSES))
                )
            ).scalar_one_or_none()
            if active is not None:
                # ⚠️ 在事务里抛，session 退出时自动 rollback —— 不会留下半删状态
                raise _conflict(f"会话有活跃 Run（{active}），先取消再删除", active)
            await s.execute(delete(Session).where(Session.id == sid))
            await s.commit()
        return Response(status_code=204)

    # ---------- 提交指令 ----------

    @app.post(
        "/api/sessions/{sid}/runs",
        response_model=RunOut,
        status_code=202,
        dependencies=_PROTECTED_WRITE,
    )
    async def create_run(
        sid: str,
        body: CreateRunBody,
        request: Request,
        actor: str = Depends(_actor_guard),
    ) -> RunOut:
        """提交一条指令，**立刻返回 run_id**，不等它跑完。

        这是"托管 Run"的全部含义：HTTP 请求的生命周期与 Agent 执行的
        生命周期解耦。客户端拿到 run_id 后去订阅事件流。
        """
        async with state.maker() as s:
            await _owned_session(s, sid, actor)      # 别人的会话 ⇒ 404（ADR-064）
        # ⚠️ **先解析上游（可能 400），再建 Run**（2026-12-20 片 21 修正）。
        #
        # 这两步原来是反的：`create_run` 落库并占住内存句柄之后才 `_upstream_for_actor`，
        # 于是"没配自己的 key"的普通用户点一次发送就得到 400 —— 而**库里那条
        # `status='running'` 的 Run 行永远没人收尾**（没有 task 会被启起来）。
        # 后果是这个会话被单活唯一索引永久锁死：用户配好 key 再发，拿到的是一串 409。
        # 把解析挪到前面，400 就发生在**任何一行写入之前**，什么都不留。
        _llm = _upstream_for_actor(state, actor, is_admin=_actor_is_admin(request))
        try:
            handle = await state.manager.create_run(sid, body.text, user_id=actor)
        except SessionNotFoundError:
            raise HTTPException(404, "会话不存在") from None
        except RunCapacityError as e:
            # 429 而不是 409：这是"你自己/整机满了，退避再来"，不是"这个会话在跑"
            raise HTTPException(
                status_code=429,
                detail=str(e),
                headers={"Retry-After": "5"},
            ) from None
        except RunConflictError as e:
            # ⚠️⚠️ 用 `JSONResponse` **平铺**，不要用 `HTTPException(detail={...})`。
            #
            # `HTTPException(status_code=409, detail={"detail": ..., "active_run_id": ...})`
            # 会被 FastAPI 序列化成**嵌套两层**：
            #
            #     {"detail": {"detail": "...", "active_run_id": "..."}}
            #
            # 而 `delete_session` 那条 409 是纯字符串。两处形状不同，
            # 前端得写两套解析 —— 这种"同一个状态码两种 body"最容易
            # 在联调时浪费时间。
            #
            # 现在统一用 `ConflictOut`（`{detail, active_run_id}`）平铺。
            raise _conflict("该会话已有活跃 Run", e.active_run_id) from None

        deps = LoopDeps(
            manager=state.manager,
            log=state.log,
            buffer=state.buffer,
            registry=state.registry,
            client=state.http_client,
            # ⚠️ 上游按**发起者**取（ADR-065）：自己的 key → 管理员回落实例那份 → 否则 400。
            #    这一层是"谁花钱"的边界，也是 Denial of Wallet 的第一道闸。
            url=_llm[0],
            headers=_llm[1],
            config=state.loop_config,
            model=_llm[2],
            # 上下文预算的两个来源：`ModelInfo`（模型自报/人工配置）。
            # `None` = 不知道 ⇒ `context_budget` 不裁剪（不猜默认窗口）。
            context_window=(
                state.model_info.context_window if state.model_info is not None else None
            ),
            max_output=state.model_info.max_output if state.model_info is not None else None,
            system_prompt=state.system_prompt,
        )

        async def body_run() -> None:
            # ⚠️ 这里**不关** client。它是 `AppState` 级的共享对象，
            # 关掉会把其他正在跑的 Run 一起打断（它们的 httpx 调用
            # 会抛 `RuntimeError: Cannot send a request, as the client
            # has been closed`）。真正的关闭在 `main.py` 的 lifespan 里。
            # ⚠️ `run_as(actor)`：这一轮的工具调用要按**发起者**读/写研数
            #    （`coach.run_context` 的 contextvar；每个 task 一份 context，
            #    所以并发的两个用户不会互相串）。ADR-064。
            with run_as(actor, admin=_actor_is_admin(request)):
                await run_loop(deps, handle.run_id, sid, handle.token)

        handle.task = asyncio.create_task(run_in_background(state.manager, handle, body_run))
        return RunOut(
            run_id=handle.run_id,
            session_id=sid,
            user_message=MessageOut(**handle.extra["user_message"]),
        )

    @app.post(
        "/api/runs/{rid}/approvals/{aid}",
        response_model=ApprovalResolvedOut,
        status_code=202,
        # ⚠️ `dependencies=` 而不是写在函数体里 —— 见 `_check_origin` 的实测。
        # 而且它必须**早于** 404/409 判定，否则就成了"这个 aid 存在吗"的旁路。
        dependencies=_PROTECTED_WRITE,
    )
    async def decide_approval(
        rid: str,
        aid: str,
        body: ApprovalDecisionBody,
        actor: str = Depends(_actor_guard),
    ) -> ApprovalResolvedOut:
        """兑现一次审批。**202 立刻返回**，不等工具跑。

        状态码与 body 的完整契约见 `plan/M2-0-S2-规划-决断层接线.md` §8.3。
        三种 409 用 `code` 区分 —— 前端的下一步提示完全不同：

            already_resolved  "你已经点过了"
            approval_voided   "这轮已经结束了，待决审批已作废"
            run_not_waiting   "这轮已经不在等审批了"（非法组合，理论上不该出现）
        """
        async with state.maker() as s:
            owned = (
                await s.execute(
                    select(Run.id)
                    .join(Session, Run.session_id == Session.id)
                    .where(Run.id == rid, Session.user_id == actor)
                )
            ).scalar_one_or_none()
        if owned is None:
            raise HTTPException(404, "会话不存在")     # 别人的 Run ⇒ 与不存在同体同文
        outcome = "allowed-once" if body.decision == "allow" else "rejected"
        try:
            result = await state.manager.resolve_approval(
                run_id=rid, approval_id=aid, outcome=outcome
            )
        except Exception:  # noqa: BLE001 — 事务不可恢复：已 best-effort 作废
            # `resolve_approval` 在抛之前已经以 `unavailable` 唤醒等待方、
            # 并把审批行标成 `unavailable`（否则 loop 会永久挂死）。
            # 这里只需要把失败如实报给 HTTP 客户端。
            raise HTTPException(500, "审批结算失败，已作废") from None

        if isinstance(result, NotFound):
            # ⚠️ "aid 不存在" 与 "aid 不属于这个 rid" **同体同文**。
            # 区分了就成了探测口，而这张表里全是"谁要执行什么"。
            raise HTTPException(404, "审批不存在")
        if isinstance(result, AlreadyResolved):
            if result.outcome in ("allowed-once", "rejected"):
                raise _conflict("这次审批已经处理过了", None, "already_resolved")
            raise _conflict("这轮已结束，待决审批已作废", None, "approval_voided")
        if isinstance(result, RunNotWaiting):
            raise _conflict("这轮已经不在等待审批", None, "run_not_waiting")
        return ApprovalResolvedOut(
            approval_id=result.approval_id, outcome=result.outcome
        )

    # ⚠️ 这一条**尤其**要挂：它没有 body，属于浏览器能跨站发出去的
    # "simple request"（CORS 不预检，只挡住读响应，不挡住这个 POST 生效）。
    @app.post(
        "/api/runs/{rid}/cancel",
        dependencies=_PROTECTED_WRITE,
    )
    async def cancel_run(rid: str, actor: str = Depends(_actor_guard)) -> dict[str, Any]:
        """取消。**协作式**：只发信号，不砍任务。

        返回 `signalled` —— False 表示这条 Run 已经不在活跃状态
        （可能刚好自然结束了）。此时**不要**报错：那是一次正常竞态。
        """
        async with state.maker() as s:
            owned = (
                await s.execute(
                    select(Run.id)
                    .join(Session, Run.session_id == Session.id)
                    .where(Run.id == rid, Session.user_id == actor)
                )
            ).scalar_one_or_none()
        if owned is None:
            raise HTTPException(404, "会话不存在")
        signalled = await state.manager.cancel(rid)
        return {"run_id": rid, "signalled": signalled}

    # ---------- SSE ----------

    @app.get(
        "/api/runs/{rid}/events",
        dependencies=_PROTECTED,
    )
    async def stream_events(
        rid: str,
        request: Request,
        after: int = Query(default=0, ge=0),
        actor: str = Depends(_actor_guard),
    ) -> StreamingResponse:
        """订阅事件流。`after=N` 是续播的关键。

        ## 刷新续播怎么工作

        客户端记住收到的最大 seq。刷新页面后带 `after=最大seq` 重连 →
        服务端只发增量 → 用户看不到重复内容，也丢不了事件。

        ## 半成品怎么办

        一轮回答吐到一半时刷新，DB 里没有那些 token（它们不落库）。
        所以：回放 DB 事件之后，如果该 Run 仍在跑，补一帧
        `stream_snapshot`（来自内存 ActiveRunBuffer），再接实时 delta。
        """

        async with state.maker() as s:
            owned = (
                await s.execute(
                    select(Run.id)
                    .join(Session, Run.session_id == Session.id)
                    .where(Run.id == rid, Session.user_id == actor)
                )
            ).scalar_one_or_none()

        async def gen() -> AsyncIterator[bytes]:
            if owned is None:
                # 别人的 Run 与不存在的 Run **同一条路**：都回"不认识这一轮"的收尾帧。
                # 不 404 —— 这条端点的既有契约是「未知 run 明确收尾、不许静默挂住」，
                # 而且 404 会让"这个 run_id 存在吗"变成一个可探测的问题（ADR-064）。
                yield Event(
                    type="run_finished",
                    data={"reason": "run_not_found", "status": None},
                    seq=after,
                    run_id=rid,
                ).to_sse().encode()
                return
            # ---- 半成品快照由 replay_then_live 自己发 ----
            #
            # ⚠️ 这里曾经有一段"先 snapshot 再进 replay_then_live"的代码，
            #    两个都是 bug：
            #
            #    ① 采样点在 subscribe 之后、但 read_after 的 await 之后 ——
            #       挂起期间到达的 text_delta 同时进了队列和 buffer，
            #       snapshot 发一遍、队列再发一遍 → **叠字**。
            #    ② `after > 0` 的闸门：首次连接（after=0）时若 buffer 里
            #       已有内容（例如 Run 已在跑，用户刚打开页面），
            #       客户端会从零接 delta，**丢掉已经生成的那段**。
            #
            #    修法是把采样挪进 replay_then_live（在 subscribe 之后、
            #    查库之后），并用 (turn, offset) 坐标丢弃重叠部分。
            # ⚠️ 这里**不要**再调 `request.is_disconnected()`。
            #
            # 两个原因，都不是风格问题：
            #
            # ① Starlette 的 `StreamingResponse.__call__` 在 ASGI 2.x 下
            #    已经并发启动了 `listen_for_disconnect(receive)`，专门监听
            #    `http.disconnect` 并直接取消这个生成器。我们再调
            #    `is_disconnected()` 会去**抢同一个 receive() 通道** ——
            #    这是 FastAPI/Starlette 已知的坑，可能把断开信号吃掉。
            #
            # ② 它还把"及时断开"这件事变得依赖 `replay_then_live` 内部
            #    多久 yield 一次。`q.get()` 最长阻塞 15 秒（心跳间隔），
            #    这行在那个窗口里根本执行不到。真正的及时清理靠的是
            #    Starlette 取消生成器 → `replay_then_live` 的 `finally:
            #    bus.unsubscribe()`。
            #
            # ③ 顺带：每个 text_delta 都多建一次 `anyio.CancelScope`。
            async for ev in replay_then_live(
                state.log, state.bus, rid, after, buffer=state.buffer
            ):
                if is_heartbeat(ev):
                    # SSE 注释帧：让代理别断连
                    yield b": keep-alive\n\n"
                    continue
                yield ev.to_sse().encode()

        return StreamingResponse(
            gen(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                # ⚠️ Nginx 默认缓冲 SSE，会让"流式"变成"一次性吐完"。
                #    这个头是给反向代理看的，不是给浏览器的。
                "X-Accel-Buffering": "no",
            },
        )

    # ---------- 健康检查 ----------

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get(
        "/api/meta",
        response_model=MetaOut,
        dependencies=_PROTECTED,
    )
    async def get_meta() -> MetaOut:
        """状态栏要用的静态元信息。

        ## 为什么 `system_prompt_chars` / `tool_schema_chars` 由后端算

        它们分别是 `loop._system_message()` 的字符串和
        `registry.schemas()` 的 JSON。前端两样都拿不到 ——
        系统提示词根本没发给前端过，工具 schema 也一样。

        如果让前端去猜，猜出来的是"前端以为的提示词长度"，
        而实际发给上游的可能是另一个版本（比如后端加了段落）。
        所以只在后端算，只报长度不报内容（内容不必外泄）。

        ## 字符数 vs token 数

        返回字符数，不是 token 数。理由：我们没有 tokenizer，
        折算系数还依赖语言（实测中文 1 字符/token、英文 4 字符/token）。
        给死一个 token 数等于把折算假设藏起来，前端没法修正。
        """
        info = state.model_info
        # ⚠️⚠️ 这两个字符数和 `model_info` **无关** —— 系统提示词是
        #    模块常量、工具 schema 是 registry 现算的，探测失败也照样有值。
        #
        #    原先它俩被写在 `if info is None` 的 else 分支里，探测失败时
        #    返回 0 → 前端「系统提示词 ~0 / 工具定义 ~0」，看起来像
        #    "我们的提示词是空的"，而真相只是"不知道上下文窗口多大"。
        #    两件事必须分开。
        system_prompt_chars = len(state.system_prompt)
        tool_schema_chars = len(json.dumps(state.registry.schemas(), ensure_ascii=False))

        if info is None:
            # 还没探测过（测试直接 create_app 就是这种）
            model_info = MetaOut(
                model=state.model,
                context_window=None,
                context_source="unknown",
                system_prompt_chars=system_prompt_chars,
                tool_schema_chars=tool_schema_chars,
            )
        else:
            model_info = MetaOut(
                model=info.model,
                context_window=info.context_window,
                context_source=info.source,
                system_prompt_chars=system_prompt_chars,
                tool_schema_chars=tool_schema_chars,
            )
        return model_info

    return app


# ============================================================
# 装配（生产入口）
# ============================================================


async def build_state(
    db_path: str = "coach.db", *, http_client: httpx.AsyncClient | None = None
) -> AppState:
    """建所有组件并接好线。

    ## ⚠️⚠️ `http_client` 必须在这里建，不能留给调用方

    第一版把它留给 `main.py` 赋值，`build_state()` 里保持默认 `None`。
    后果：任何**不用 `main.py`** 的路径（测试、脚本、将来别的入口）
    一进 `create_run` 就会把 `client=None` 传给 `stream_chat`，
    炸 `AttributeError: 'NoneType' object has no attribute 'send'`。

    现在默认自己建一个生产用的；`main.py` 只在 `--fake-upstream-body`
    时显式传一个带 MockTransport 进来。
    """
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}")
    # ⚠️ install_pragmas 必须在**建表之前**挂上 —— 它注册的是
    #    每一条新连接建立时的事件钩子。
    install_pragmas(engine)
    # ⚠️ 只 `create_all` 是不够的：它对**已存在**的表不补列、不补约束、
    #    不补部分唯一索引（详 migrations.py 的模块文档）。`ensure_schema`
    #    做三件事：建表 → `PRAGMA user_version` 迁移 → fail-closed DDL 自检。
    #    自检不过就 SchemaError 拒绝启动 —— 不许带着一个缺约束的库跑起来。
    try:
        await ensure_schema(engine)
    except BaseException:
        # ⚠️ 自检失败时也要**把它自己建的 engine 关掉**再抛：不关的话
        #    aiosqlite 的 `_connection_worker` 线程会留在进程里（进程随后
        #    被拒绝启动，线程却没有回收路径）—— 测试里表现为后续无关用例
        #    集体报"连接线程泄漏"。
        await engine.dispose()
        raise
    # ---- 单租户时期的会话归属（ADR-064）----
    #
    # `create_session` 以前把 `user_id` 写死成 `"local"`。多租户上线后那些行是
    # **孤儿**：所有查询都按 `user_id == actor` 作用域，连 owner 自己也看不见
    # 自己 2026-12-20 之前的对话。启动时一次性收纳到 `owner`（历史数据的归属人）。
    # 幂等（只动 `local` 那批）；`UPDATE` 走同一个 `BEGIN IMMEDIATE` 写事务。
    async with engine.begin() as _conn:
        await _conn.execute(
            text("UPDATE sessions SET user_id = 'owner' WHERE user_id = 'local'")
        )
    maker = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    bus = EventBus()
    log = EventLog(maker, bus)
    buffer = ActiveRunBuffer()
    manager = RunManager(maker, bus, log, buffer)
    if http_client is None:
        http_client = httpx.AsyncClient(timeout=httpx.Timeout(300.0, connect=10.0))
    return AppState(
        maker, bus, log, buffer, manager, engine=engine, http_client=http_client,
        data_dir=str(Path(db_path).resolve().parent),
    )

# 注：这里曾有一段 `async def lifespan(...)`，**从未被 `create_app` 挂载**。
# 真正的 lifespan 在 main.py —— 它要多做「崩溃遗留 Run 收敛」和
# 「engine.dispose()」，而 api.py 这段只做了半件事。
# 留着它的害处是：读代码的人会以为这里有两条关停路径，实际只有一条。
