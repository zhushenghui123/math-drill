"""bridge/auth.py —— 凭据派生、身份判定与限速桶键（**每请求的身份判定单点**）。

## 两条派生式凭据（零存储、可重算、轮换 token 即失效）

    ｜ 凭据 | 派生 | 谁用 |
    ｜ 会话 cookie | `HMAC-SHA256(key=token, msg="md-session-v1")` | 浏览器 |
    ｜ 服务间 Bearer | `HMAC-SHA256(key=token, msg="md-agent-v1")` | agent / 插件 |

**域分离**：msg 不同 ⇒ 两条凭据互不可推导、互不可替代（`G2.5` / `G2.6` 两条契约用例）。
派生红利：轮换 token ⇒ 两条**同时自动失效**。已知取舍：放弃独立吊销（N=1 接受）。

## 为什么这一层要一个 `AuthContext` 而不是继续传 `BaseHTTPRequestHandler`

旧写法把身份判定绑在 `BaseHTTPRequestHandler` 上（读 `handler.headers`、
`handler.client_address`）。换成 ASGI 之后每请求的对象是 `scope` + `Request`，
再把判定散回两个中间件里就会出现"限速用一个身份、鉴权用另一个身份"这种
**最贵的一类不一致**（评审 B1 就是它）。所以：把"这次请求带了什么"折成
一个 frozen 值对象 `AuthContext`，把"它意味着谁"收敛成 `resolve_principal`。
两层都可单测，且不依赖任何框架对象（测试可以凭空造一个 ctx）。
"""

from __future__ import annotations

import hashlib
import hmac
from dataclasses import dataclass
from typing import Any, Iterable, Mapping

SESSION_MSG = b"md-session-v1"
AGENT_MSG = b"md-agent-v1"           # 服务间凭据的域分离常量（ADR-015 决策 3；≠ SESSION_MSG）

#: 只有这个来源地址的 `Remote-User` 才可信（服务只绑 127.0.0.1；外网只能到 Caddy）。
TRUSTED_EDGE_ADDR = "127.0.0.1"

#: **管理员**在 bridge 侧的 user id（ADR-064）。跨用户写（题库难度 `set_difficulty`）
#: 只给它 —— 其余用户（`alice` 这类）能刷题、能写**自己**的复盘与题单，但改不动
#: 所有人共用的题库。
ADMIN_USER = "owner"

#: 边缘注入的**组**头（Authelia / oauth2-proxy 都写它；Caddy 已 `copy_headers` 转发，ADR-066）。
REMOTE_GROUPS_HEADER = "remote-groups"

#: ⚠️ 保留用户名（ADR-066）：`owner` 是历史数据的归属名（`ADMIN_USER`），`local` 是
#: `build_state` 会归并进 `owner` 的旧值、`admin` 是 Casdoor 全局管理员的默认名（ADR-068：
#: Casdoor 侧也已建好 `zhulab/admin` 且 `isForbidden=true`）。**任何代理送来的**这几个名字一律拒（403），
#: 否则一个注册成 `owner` 的新用户会直接落进历史数据里（= 拿走主任的全部作答）。
RESERVED_REMOTE_USERS = frozenset({"owner", "local", "admin"})


def parse_remote_groups(values: Iterable[str]) -> frozenset[str]:
    """`Remote-Groups` 头 → 组名集合。

    两个来源的格式都是**逗号分隔**（Authelia 与 oauth2-proxy 的 `X-Auth-Request-Groups`
    在 `--set-xauthrequest` 下都是 `a,b`）。**HTTP/2 会把同名头拆成多帧** ⇒ 要合并全部
    取值再切。含控制字符的脏值整条丢弃（fail-closed）。
    """
    out: set[str] = set()
    for raw in values:
        for piece in raw.split(","):
            name = piece.strip()
            if not name:
                continue
            if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in name):
                continue
            out.add(name)
    return frozenset(out)


def session_value(token: str) -> str:
    """派生式会话值（§13.3）：零存储、可重算、轮换 token 自动失效。"""
    return hmac.new(token.encode("utf-8"), SESSION_MSG, hashlib.sha256).hexdigest()


def agent_value(token: str) -> str:
    """服务间凭据（ADR-015 决策 3）：与浏览器会话**同源不同域**。

    域分离：msg 与 `SESSION_MSG` 不同 ⇒ 两条凭据互不可推导、互不可替代。
    派生红利：轮换 token ⇒ 两条**同时自动失效**，无需额外吊销机制。
    """
    return hmac.new(token.encode("utf-8"), AGENT_MSG, hashlib.sha256).hexdigest()


@dataclass(frozen=True)
class AuthContext:
    """一次请求**带了什么**（不含"它意味着谁"——那是 `resolve_principal` 的事）。

    `cookies` 是**合并后**的 cookies（多个 `Cookie` 头先合并，见 `merge_cookie_headers`）。
    """

    cookies: Mapping[str, str] = ()
    authorization: str = ""
    remote_user: str | None = None
    client_ip: str = ""
    #: 边缘注入的 `Remote-Groups`（ADR-066）—— 管理员的**唯一**判据。
    remote_groups: frozenset[str] = frozenset()

    @property
    def bearer(self) -> str:
        """取 `Authorization: Bearer <值>` 的值；无此头或形状不符 ⇒ `""`（绝不抛）。"""
        raw = self.authorization or ""
        prefix = "bearer "
        if raw[: len(prefix)].lower() == prefix:
            return raw[len(prefix):].strip()
        return ""


def merge_cookie_headers(values: Iterable[str]) -> dict[str, str]:
    """把**所有** `Cookie` 请求头的值合并成一个 dict。

    ## 为什么不是 `headers.get("cookie")`（契约 NEW · G9.1）

    HTTP/2 允许（也常常）把 cookie 拆成多个 `Cookie` 帧；`http.server` 的
    `headers.get("Cookie")` 只给**第一行**。于是一个"会话在第 2 行"的请求会被判成
    匿名 —— 症状是「明明登录了却 401」，而且只在 HTTP/2 客户端上出现。

    合并规则：按出现顺序逐段解析，**后者覆盖前者**（与浏览器自己的 cookie 覆盖语义一致）。
    """
    out: dict[str, str] = {}
    for raw in values:
        if not raw:
            continue
        for part in raw.split(";"):
            if "=" in part:
                k, v = part.split("=", 1)
                out[k.strip()] = v.strip()
    return out


def _header_values(scope: Mapping[str, Any], name: str) -> list[str]:
    """取某请求头的**全部**取值（ASGI `scope["headers"]` 是 [(bytes, bytes)] 列表）。"""
    want = name.lower().encode("latin-1")
    out: list[str] = []
    for k, v in scope.get("headers") or ():
        if k.lower() == want:
            out.append(v.decode("latin-1"))
    return out


def _edge_user(values: Iterable[str]) -> str | None:
    """`Remote-User` 的**可信取值**：去空白后非空、且**只能有一个**不同值。

    ⚠️ 两条都要（与 `coach/auth.py` 的反代身份闸同口径）：
      · **纯空白**：`Remote-User:   ` 经 HTTP/1.1 解析器会被剥成空串，但 ASGI / HTTP2 /
        直接构造的 `ctx` 里可能是 `" "` —— `bool(" ")` 为真、`" ".strip() or "owner"`
        又会静默回落成 `owner` ⇒ 一个空白头白白换来 `with_answer=True` 的 browser 档。
      · **多头歧义**：两条 `Remote-User` 给了不同的人，就不知道该信谁 —— 一律不当可信。
    """
    cleaned = {v.strip() for v in values if v and v.strip()}
    if len(cleaned) != 1:
        return None
    return cleaned.pop()


def context_from_scope(scope: Mapping[str, Any]) -> AuthContext:
    """ASGI `scope` → `AuthContext`（**唯一**读 raw header 的地方）。"""
    client = scope.get("client") or ("", 0)
    remote_users = _header_values(scope, "remote-user")
    auths = _header_values(scope, "authorization")
    return AuthContext(
        cookies=merge_cookie_headers(_header_values(scope, "cookie")),
        authorization=auths[0] if auths else "",
        remote_user=_edge_user(remote_users),
        client_ip=str(client[0]),
        remote_groups=parse_remote_groups(_header_values(scope, REMOTE_GROUPS_HEADER)),
    )


@dataclass(frozen=True)
class Principal:
    """这次请求**意味着谁**：身份档 + 归属用户 + 限速桶键（+ 是否管理员）。

    四者由同一段代码产出 —— 角色不能是"另外算的一个东西"，否则总有一条路径会漏。
    """

    identity: str        # "browser" | "agent" | "anon"
    user: str            # "owner" | "alice" | ...
    bucket: str          # "ip:<addr>" | "user:<sha256[:16]>" | "agent:<sha256[:16]>"
    #: 管理员（= `user == ADMIN_USER`）。跨用户写（改题库难度）只给它。
    admin: bool = False
    #: 这个 browser 身份是不是**边缘鉴权（`Remote-User`）给的**。
    #: ⚠️ 2026-12-20 安全收口（评审 #5）：边缘来的请求**不许**再下发 `md_session`
    #:    滑动续期 Cookie —— 那个派生值一旦被普通成员拿到、又在绕过边缘的路径上重放，
    #:    `resolve_principal` 的 cookie 档会把它判成 `user="owner", admin=True`（提权）。
    #:    边缘身份的生命周期归 Authelia/IdP 管，不归我们这张 cookie 管。
    edge: bool = False


def resolve_principal(
    ctx: AuthContext,
    *,
    cookie_name: str,
    cookie_value: str,
    agent_value_: str,
    user_of_agent_cred,
    owner_user: str = "owner",
    admin_group: str = "admins",
) -> Principal:
    """每请求的**身份判定单点**（§3.4）：`browser` / `agent` / `anon`。

    ## 为什么必须单点，且必须先于限速

    桶键若采信**未验证**的头，未鉴权者每换一个 Authorization 值就换一个新桶 ⇒
    限速形同虚设（评审 B1；`G2.4` / `test_19_unverified_bearer_does_not_buy_new_buckets`）。
    故只有**已验证**的凭据才分档，其余一律 `anon`（回落 IP 桶）。

    ## 边缘鉴权（ADR-021）

    Caddy 前面挂 Authelia（`forward_auth`），鉴权通过后注入 `Remote-User`。
    这里把该头认成浏览器身份，**但只信回环来源**（服务只绑 `127.0.0.1`）。
    """

    fast = decide_without_lookup(
        ctx, cookie_name=cookie_name, cookie_value=cookie_value,
        agent_value_=agent_value_, owner_user=owner_user, admin_group=admin_group)
    if fast is not None:
        return fast

    # ③ 服务间 Bearer 的**查表**那一档（每人一把的 `agent_creds`）
    bearer = ctx.bearer
    if bearer:
        who = user_of_agent_cred(bearer) or ""
        if who:
            # 桶键用**请求里实际带的那把**凭据做哈希 ⇒ 每人一个桶
            #（否则所有人共用一个桶、互相挤额度）；表内**不存凭据原文**。
            mapped = _map_owner(who, owner_user)
            return Principal("agent", mapped, "agent:" + _hash_bucket(bearer),
                             admin=mapped == ADMIN_USER)

    # ④ 其余一律匿名（回落 IP 桶）
    return Principal("anon", "owner", "ip:" + ctx.client_ip)


def _admin_by_group(mapped: str, groups: frozenset[str], admin_group: str) -> bool:
    """管理员判据（ADR-066 单点）：**边缘组**优先；`admin_group` 为空才退回老判据。

    `admin_group` 为空串 = 部署还没配组（或纯本地/测试）⇒ 回到
    `user == ADMIN_USER` 的老语义，让「没配 `Remote-Groups` 的部署」不至于自锁。
    """
    if admin_group:
        return admin_group in groups
    return mapped == ADMIN_USER


def decide_without_lookup(
    ctx: AuthContext,
    *,
    cookie_name: str,
    cookie_value: str,
    agent_value_: str,
    owner_user: str = "owner",
    admin_group: str = "admins",
) -> Principal | None:
    """**不碰数据库**就能定的档位（①边缘 ②cookie ③实例级 Bearer）；定不了 ⇒ `None`。

    ## 为什么单独摘出来（2026-12-17 架构师 P1 复核）

    `resolve_principal` 的 ③ 档要查 `agent_creds` 表。而调用它的是
    `DrillGateMiddleware.__call__` —— 那是 **async def，跑在主事件循环上**。
    于是**任何带任意 Bearer 的请求**（包括攻击者随手编的）都会在主循环线程上
    做一次同步 SQLite I/O：库被独占锁时，整条循环（连同同进程里所有 `/coach-api/*`
    的 SSE 流）被冻住，实测 5 秒。同步的 `Store` 只该在**线程池**里被调。

    所以判据拆成两段：这一段是纯内存，主循环上直接跑；`None` 的**只剩**"需要查表"
    这一种情况，中间件据此决定要不要 `await run_in_threadpool(...)`。
    规则本体仍然单点在这儿（不查表 / 查表两段合起来 = 原来的 ①②③④）。
    """
    cookie = ctx.cookies.get(cookie_name, "") if ctx.cookies else ""
    remote_user = (ctx.remote_user or "").strip()

    # ① 反代注入的身份（只信回环来源 / 非空白 / 无多头歧义）
    if remote_user and ctx.client_ip == TRUSTED_EDGE_ADDR:
        # ⚠️ **桶键按用户**（`user:<sha256[:16]>`），不是按 IP —— 2026-12-20 收口。
        #    部署态 `client_address` **恒为 127.0.0.1**（Caddy 反代在后）⇒ 按 IP 分桶 =
        #    全站共用一个桶：多用户下彼此挤额度，而且**一个人刷满就把所有人挡在 429**
        #    （评审回件点名的"限速按用户"）。用户名同样不进桶键原文（表会被 dump /
        #    日志化），与 agent 桶同一套 `_hash_bucket`。
        if remote_user in RESERVED_REMOTE_USERS and remote_user != owner_user:
            # 代理送来 `owner` / `local`：那是历史数据/旧归并的保留名，**不是人**。
            # （`owner_user` 本身就是它时除外 —— 那是本地/测试的 owner_user="owner" 配置。）
            return Principal("forbidden", "", "user:" + _hash_bucket(remote_user))
        mapped = _map_owner(remote_user, owner_user)
        return Principal("browser", mapped, "user:" + _hash_bucket(remote_user),
                         admin=_admin_by_group(mapped, ctx.remote_groups, admin_group),
                         edge=True)

    # ② 浏览器会话 cookie
    if cookie and hmac.compare_digest(cookie, cookie_value):
        # 桶按 IP（这条是**单用户 / 开发态**的路：cookie 是派生值、不该进桶键；
        # 部署态的多用户走 ① 的边缘鉴权，那条已经按用户分桶了）
        return Principal("browser", "owner", "ip:" + ctx.client_ip, admin=True)

    # ③ 实例级那把服务间 Bearer：命中即 owner，**零次查库**
    bearer = ctx.bearer
    if bearer and hmac.compare_digest(bearer, agent_value_):
        return Principal("agent", "owner", "agent:" + _hash_bucket(bearer), admin=True)

    # ④ 连 Bearer 都没有 ⇒ 查表也查不出任何东西，**直接匿名**，别为这个白跑一次线程池
    #    （匿名请求是最多的：每个静态面之外的未登录请求都走这条）
    if not bearer:
        return Principal("anon", "owner", "ip:" + ctx.client_ip)

    # 只剩一种情况定不了：带了 Bearer 但既不是实例级那把、也知道它可能在表里
    return None


def _map_owner(who: str, owner_user: str) -> str:
    """管理员（Authelia 里的 `zhu`）映射到 `owner`。

    ⚠️ 不做这个映射 = 换成 Authelia 登录后**自己看不见自己的进度**
    （历史数据 attempts/blob 都挂在 owner 名下，`config: auth.owner_user`）。
    """
    return "owner" if who == owner_user else who


def _hash_bucket(secret: str) -> str:
    """桶键的哈希段（16 位 hex）。`secret` 绝不原样进桶键表/日志。"""
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()[:16]


def cookie_header(cookie_name: str, cookie_value: str, ttl_days: int) -> str:
    """下发/续期会话 cookie 的**唯一出处**（`/setup` 与「滑动续期」共用，避免两处写法漂移）。"""
    return (
        f"{cookie_name}={cookie_value}; HttpOnly; Secure; "
        f"SameSite=Strict; Max-Age={ttl_days * 86400}; Path=/"
    )
