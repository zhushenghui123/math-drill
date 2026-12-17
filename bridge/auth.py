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


def context_from_scope(scope: Mapping[str, Any]) -> AuthContext:
    """ASGI `scope` → `AuthContext`（**唯一**读 raw header 的地方）。"""
    client = scope.get("client") or ("", 0)
    remote_users = _header_values(scope, "remote-user")
    auths = _header_values(scope, "authorization")
    return AuthContext(
        cookies=merge_cookie_headers(_header_values(scope, "cookie")),
        authorization=auths[0] if auths else "",
        remote_user=remote_users[0] if remote_users else None,
        client_ip=str(client[0]),
    )


@dataclass(frozen=True)
class Principal:
    """这次请求**意味着谁**：身份档 + 归属用户 + 限速桶键。三者由同一段代码产出。"""

    identity: str        # "browser" | "agent" | "anon"
    user: str            # "owner" | "alice" | ...
    bucket: str          # "ip:<addr>" | "agent:<sha256[:16]>"


def resolve_principal(
    ctx: AuthContext,
    *,
    cookie_name: str,
    cookie_value: str,
    agent_value_: str,
    user_of_agent_cred,
    owner_user: str = "owner",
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

    bearer = ctx.bearer
    cookie = ctx.cookies.get(cookie_name, "") if ctx.cookies else ""

    # ① 反代注入的身份（只信回环来源）
    if ctx.remote_user and ctx.client_ip == TRUSTED_EDGE_ADDR:
        who = ctx.remote_user.strip() or "owner"
        # ⚠️ 桶键是 **ip**（不是 agent 桶）：`identity()` 先判边缘鉴权 ⇒ 它是 browser 档，
        #    而旧实现的桶键只有在 `identity == "agent"` 时才走哈希桶。这里必须一致，
        #    否则「过 Authelia 的浏览器请求」会与「服务间请求」抢同一个桶。
        return Principal("browser", _map_owner(who, owner_user), "ip:" + ctx.client_ip)

    # ② 浏览器会话 cookie
    if cookie and hmac.compare_digest(cookie, cookie_value):
        # 桶按 IP（浏览器没有"每人一把凭据"的概念；cookie 是派生值、不该进桶键）
        return Principal("browser", "owner", "ip:" + ctx.client_ip)

    # ③ 服务间 Bearer（旧的实例级那把归 owner + 每人一把的 agent_creds）
    if bearer:
        # ⚠️ 先比实例级那把：命中即 owner，**零次查库**。旧写法把 `user_of_agent_cred()`
        #    在 `or` 里调一次、在取 `who` 时又调一次 —— 每请求两条 SQL 打同一张表，
        #    而且实例级那把也要白查一次库才知道自己不在表里。这里**最多一次**。
        matched = hmac.compare_digest(bearer, agent_value_)
        who = "owner" if matched else (user_of_agent_cred(bearer) or "")
        if matched or who:
            # 桶键用**请求里实际带的那把**凭据做哈希 ⇒ 每人一个桶
            #（否则所有人共用一个桶、互相挤额度）；表内**不存凭据原文**。
            return Principal("agent", _map_owner(who, owner_user), "agent:" + _hash_bucket(bearer))

    # ④ 其余一律匿名（回落 IP 桶）
    return Principal("anon", "owner", "ip:" + ctx.client_ip)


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
