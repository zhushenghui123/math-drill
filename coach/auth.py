"""生产鉴权的最小实现（**只做这一件事，且只用标准库**）。

## 为什么需要它

本进程握着两样东西：用户的 API 额度（`V2_API_KEY` 在环境里）、
以及**本机执行权**（审批按钮 = 批准一次会写研数库的工具调用）。
`--host 0.0.0.0` 一开而什么都没配，等于把这两样挂到公网上。

所以本模块只解决三件事：

1. **凭据从哪来**（`read_access_token`）—— 环境变量或 0600 文件，
   两种都设了是**歧义**（不知道该信哪个），直接拒启。
2. **口令怎么落地**（`cookie_value`）—— Cookie 里放的是
   `HMAC-SHA256(口令, "agent-v2-cookie-v1")` 的**摘要**，不是口令原文。
   浏览器 DevTools 里看到的是一串 hex；它不能反推口令，也不能拿去当 Bearer 用
   （Bearer 校验比的是原始口令）。
3. **监听地址守门**（`check_bind_safety`）—— 非 loopback 监听必须
   要么配了口令、要么显式声明"认证在前置反代（Caddy + Authelia）那层做"。
   两条都没有就**拒绝启动**：一个能跑但裸奔的服务比一个起不来的服务危险得多。

## 三条纪律

· **不手写密码学**：`hmac.new` + `hmac.compare_digest`（常数时间比较）。
  自己写 `==` 比较会引入时序旁路；自己写哈希会引入"加了盐但盐也在同一行"。
· **不接受 URL 里的口令**（`?token=...`）：那会进访问日志、浏览器历史、
  Referer 头，而且被我们的访问日志原样记下来。只认 Header 与 Cookie。
· **绝不回显口令**：错误信息只说"无效"，不说"你给的是 xxx，正确的是 yyy"；
  权限过宽的文件只报路径与八进制权限。
"""

from __future__ import annotations

import hashlib
import hmac
import os
import stat as stat_module
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Final

#: 会话 Cookie 名。不带任何项目内部命名（`v2_session` 说清了它属于哪个进程）。
COOKIE_NAME: Final[str] = "v2_session"

#: Cookie 值的 HMAC 上下文串。换它等于让所有已发出的 Cookie 失效
#: （这是一个版本号：将来要轮换时可以造 `agent-v2-cookie-v2`）。
COOKIE_CONTEXT: Final[bytes] = b"agent-v2-cookie-v1"

#: 本机（不需要守门）的监听地址。
LOOPBACK_HOSTS: Final[frozenset[str]] = frozenset({"127.0.0.1", "localhost", "::1"})

#: 前置反代（Caddy + Authelia forward_auth）注入的**用户身份头**（小写）。
#: Caddy 的 `header_up Remote-User {http.auth.user.id}` 会写它；
#: Authelia 自己也用 `Remote-User` 这个约定名。
PROXY_USER_HEADER: Final[str] = "remote-user"

#: 用户名长度上限。它来自 HTTP 头，先设一个上界再比较（防超长头打日志/占内存）。
MAX_PROXY_USER_LENGTH: Final[int] = 64

#: 口令的最短长度。太短的口令 + 只靠 Cookie 摘要 = 可离线爆破（摘要没有盐以外的成本）。
MIN_TOKEN_LENGTH: Final[int] = 8


class AuthConfigError(RuntimeError):
    """鉴权配置本身有问题（歧义 / 权限过宽 / 太短）。**启动期就炸，不带病运行**。"""


def cookie_value(token: str) -> str:
    """口令 → Cookie 值（HMAC-SHA256 摘要，hex）。

    ⚠️ 单向且**无盐**是刻意的：服务端只拿它跟自己算出来的那份比，
    不需要反解、不需要存表。口令本身有 32+ 字节熵时，无盐摘要也不可爆。
    """
    return hmac.new(token.encode("utf-8"), COOKIE_CONTEXT, hashlib.sha256).hexdigest()


def tokens_match(candidate: str | None, token: str) -> bool:
    """常数时间比较。`candidate is None` 一律 False（不许 `None == None` 混过去）。"""
    if candidate is None:
        return False
    return hmac.compare_digest(candidate, token)


def cookie_matches(candidate: str | None, token: str) -> bool:
    """Cookie 值是否对应该口令（比较的是摘要，不是口令原文）。"""
    return tokens_match(candidate, cookie_value(token))


def _read_token_file(path: str | Path) -> str:
    """读 0600 的口令文件。

    顺序与 `math_tools.read_math_drill_credential` 一致：**先 `stat` 看权限，
    权限过宽时连内容都不打开**。读出来再报错，等于已经让口令进了进程内存。
    """
    p = Path(path)
    try:
        st = p.stat()
    except OSError:
        raise AuthConfigError(f"访问口令文件不存在或读不到：{p}") from None
    if not stat_module.S_ISREG(st.st_mode):
        raise AuthConfigError(f"访问口令文件不是普通文件：{p}")
    mode = st.st_mode & 0o777
    if (mode & 0o077) != 0:
        raise AuthConfigError(
            f"访问口令文件权限过宽：{p} 是 {mode:o}，要求 600（同组/他人可读 = 口令泄露面）"
        )
    try:
        value = p.read_text(encoding="utf-8").strip()
    except OSError:
        raise AuthConfigError(f"访问口令文件读不到：{p}") from None
    if value == "":
        raise AuthConfigError(f"访问口令文件为空：{p}")
    return value


def normalize_proxy_user(raw: str | None) -> str | None:
    """`--require-proxy-user` / `V2_REQUIRE_PROXY_USER` 的值归一化。

    空串（含全空白）按**未设**处理（`None`）。其它值必须是"看上去像一个用户名"的
    短字符串：`Remote-User` 是 HTTP 头，允许里面出现空白或控制字符只会让比较
    变成一件说不清的事（`"owner "` 与 `"owner"` 谁算对？）。

    ⚠️ **只剥外层**空白（shell 变量带尾随换行的常见形态），**内部**空白与
    控制字符一律拒启 —— 那是写错了，不是格式差异。
    """
    if raw is None:
        return None
    value = raw.strip()
    if value == "":
        return None
    if len(value) > MAX_PROXY_USER_LENGTH:
        raise AuthConfigError(
            f"代理用户名太长（{len(value)} 字符，上限 {MAX_PROXY_USER_LENGTH}）"
        )
    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value):
        raise AuthConfigError("代理用户名不得含空白或控制字符")
    return value


def read_require_proxy_user(environ: Mapping[str, str] | None = None) -> str | None:
    """从环境变量取「要求的前置反代用户名」。`None` = 不启用反代身份闸。"""
    env = os.environ if environ is None else environ
    return normalize_proxy_user(env.get("V2_REQUIRE_PROXY_USER"))


def check_auth_config(
    *, access_token: str | None, require_proxy_user: str | None
) -> None:
    """口令模式与「反代用户模式」**互斥**，同时配置直接拒启。

    为什么不做"哪个更强就用哪个"：两套闸门的判据完全不同 ——
    - 口令模式：认 `Authorization: Bearer` 与 `v2_session` cookie；
    - 反代模式：**只认** `Remote-User`，Bearer/cookie 一律不认。
    同时配置时"到底哪条路能进"没有任何可读的答案，而排查者只会看到
    "我明明带了正确的 Bearer 却被 401"。与其让人猜，不如起不来。
    """
    if access_token is not None and require_proxy_user is not None:
        raise AuthConfigError(
            "V2_ACCESS_TOKEN / V2_ACCESS_TOKEN_FILE 与 --require-proxy-user / "
            "V2_REQUIRE_PROXY_USER 不能同时设置（两套闸门判据不同，不知道该信哪个）"
        )


def proxy_user_verdict(values: Sequence[str] | None, required: str) -> int | None:
    """**唯一的 `Remote-User` 判据**。返回 `None` = 放行；`401` = 没带；`403` = 不符。

    三档而不是一个 bool，是刻意的：
    · **没带**头 → 401（"你还没通过前面的门"）——正常浏览器被 Authelia 重定向时
      到不了这里，能到这里说明**有人绕过了反代**，401 让它无从下手；
    · **带了但不是那个人** → 403（"你是谁我知道，但这个服务不是给你的"）。
      线上 `math.zhu2006.xyz` 是**多用户** Authelia（`users` 组），而教练持有的
      研数 Bearer 是 `owner` 一个人的、`v2.db` 也是单租户 —— 这一档就是那道
      防止"群里任何人登进研数就能用 owner 的教练"的墙。

    ⚠️ 多个 `Remote-User` 头：**只要不唯一就 403**。请求头是客户端可写的，
    转发链上若两处都 append（浏览器伪造一个 + 反代写一个），"取最后一个"
    还是"取第一个"就成了一条可猜的规则 —— 不猜，直接拒。

    ⚠️ 比较用 `hmac.compare_digest`，且**两侧都先 strip**：值来自头，尾部空白
    不该改变身份，但它也**不得**被当作"等价于另一个用户"。
    """
    if values is None:
        return 401
    stripped = {v.strip() for v in values if v.strip() != ""}
    if not stripped:
        return 401
    if len(stripped) > 1:
        return 403
    candidate = next(iter(stripped))
    return None if hmac.compare_digest(candidate, required) else 403


def read_access_token(environ: Mapping[str, str] | None = None) -> str | None:
    """取访问口令。`None` = **本机零配置模式**（不启鉴权）。

    两种来源二选一，同时设置直接拒启 —— 否则"我改的是文件，跑的是环境变量"
    会变成一次排查半天的静默不一致。
    """
    env = os.environ if environ is None else environ
    direct = (env.get("V2_ACCESS_TOKEN") or "").strip()
    file_path = (env.get("V2_ACCESS_TOKEN_FILE") or "").strip()
    if direct and file_path:
        raise AuthConfigError(
            "V2_ACCESS_TOKEN 与 V2_ACCESS_TOKEN_FILE 不能同时设置（不知道该信哪个）"
        )
    token = direct or (_read_token_file(file_path) if file_path else None)
    if token is None:
        return None
    if len(token) < MIN_TOKEN_LENGTH:
        raise AuthConfigError(
            f"访问口令太短（{len(token)} 字符，至少要 {MIN_TOKEN_LENGTH}）"
        )
    return token


def check_bind_safety(
    host: str,
    *,
    access_token: str | None,
    trust_proxy_auth: bool,
    require_proxy_user: str | None = None,
) -> None:
    """非 loopback 监听的守门（**fail-closed**）。

    | host | 口令 | `--require-proxy-user` | `--trust-proxy-auth` | 结果 |
    |---|---|---|---|---|
    | loopback | 任意 | 任意 | 任意 | 放行（本机零配置） |
    | 非 loopback | 配了 | 无 | 任意 | 放行（内置令牌鉴权生效） |
    | 非 loopback | 没配 | 配了 | 任意 | 放行（**进程自己**校验 `Remote-User`） |
    | 非 loopback | 没配 | 无 | 打开 | 放行（认证在前置反代，如 Caddy + Authelia） |
    | 非 loopback | 没配 | 无 | 关 | **拒启** |

    最后一行是全部意义所在：它是唯一能挡住"我想让手机也能访问，于是
    `--host 0.0.0.0`"的那道闸。那时暴露的是**别人的 API 额度和本机执行权**。

    `--require-proxy-user` 那一行比 `--trust-proxy-auth` **强一档**：
    `--trust-proxy-auth` 是"我声明前面有认证"，进程自己不验任何东西（反代一旦
    漏配某个路径就是裸奔）；`--require-proxy-user owner` 是"前面那个人必须是
    owner，否则这个进程自己拒"，属于**进程内可执行的**判据。
    """
    if host in LOOPBACK_HOSTS:
        return
    if access_token is not None:
        return
    if require_proxy_user is not None:
        return
    if trust_proxy_auth:
        return
    raise AuthConfigError(
        f"拒绝在 {host} 上无鉴权启动：监听非本机地址必须设置 "
        "V2_ACCESS_TOKEN / V2_ACCESS_TOKEN_FILE，"
        "或 --require-proxy-user <用户名>（要求前置反代注入的 Remote-User），"
        "或显式声明 --trust-proxy-auth（认证由前置反代负责）"
    )


def looks_like_https(scheme: str, forwarded_proto: str | None) -> bool:
    """判断这次请求对外是不是 HTTPS（决定 Cookie 要不要带 `Secure`）。

    反代（Caddy）会把 `X-Forwarded-Proto: https` 透过来，而 `request.url.scheme`
    在反代后面永远是 `http`。只看前者会在直连时误判，只看后者会在反代后误判。
    """
    if scheme == "https":
        return True
    return (forwarded_proto or "").split(",")[0].strip().lower() == "https"


__all__ = [
    "COOKIE_CONTEXT",
    "COOKIE_NAME",
    "LOOPBACK_HOSTS",
    "MAX_PROXY_USER_LENGTH",
    "MIN_TOKEN_LENGTH",
    "PROXY_USER_HEADER",
    "AuthConfigError",
    "check_auth_config",
    "check_bind_safety",
    "cookie_matches",
    "cookie_value",
    "looks_like_https",
    "normalize_proxy_user",
    "proxy_user_verdict",
    "read_access_token",
    "read_require_proxy_user",
    "tokens_match",
]
