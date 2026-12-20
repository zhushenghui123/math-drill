"""coach/llm_keys.py —— **每个用户自己的上游模型凭据**（ADR-065）。

## 为什么要有它

在它之前，上游 key 只有一个出处：`/etc/math-drill/coach.env` 的 `V2_API_KEY`，
进程启动时读进 `state.upstream_headers`。那是**单用户时代**正确的形态（一份 key、
一个人花）。一旦把账号发给别人（N>1），它同时是两件坏事：

1. **别人的额度与账单**（Denial of Wallet）：谁用教练，就花 owner 的钱；
2. **没有配额可言**：20 个人共用一把 key，一旦某个人写脚本刷，一晚上能把余额烧穿。

所以：**每人填自己的 key**（BYOK）。它顺手解决两件事 —— 成本各自承担、滥用
不连累别人。管理员（`owner`）没有填自己的 key 时**仍回落到实例那份**（他不该
因为自己没有「自己的 key」而用不了）。

## 存哪、怎么存

**不是数据库，是 0600 文件**（`<data_dir>/llm/<sha256(user)[:32]>.json`）：

· 与 token / `coach.env` 同一条纪律 —— 这台机器上凭据一律住 0600 文件，
  数据库（还要进备份、进 WAL）不放任何密钥；
· 文件名用哈希、不拼用户名 → 用户名里的 `../` 之类**结构上**不可能变成路径
  （这个仓挨过一次 `../../../etc/passwd` 的教训，models.py 里记着）；
· 目录 0700、文件 0600、写走"临时文件 + fsync + os.replace"（半写不会留残文件）。

## 三条红线

1. **不回显**：API 只回 `key_hint`（末 4 位）与 `configured`，全文只进进程内存；
2. **不进日志**：本模块不打印 key；调用方（api.py）也不许把 body 打进日志；
3. **不写进 blob / 不进备份脚本的 `blob*.json`**（那是同步面，会被下发给浏览器）。

## ⚠️ 2026-12-20 安全收口（评审回件 P0）：**用户不再自填上游 URL**

第一版让用户填 `provider_url`，只做 `https://` / `http://127.0.0.1` / `http://localhost`
的**字符串前缀**校验。评审复现出三条 P0：

1. **本机/内网 SSRF**：`http://127.0.0.1:2019`（Caddy admin）、`:5984`（CouchDB）、
   `:9091`（Authelia）全部放行，且上游 `>=400` 的响应体会被回显进 `attempts.detail`；
2. **前缀欺骗**：`url.startswith("http://localhost")` 对 `http://localhost.evil.com/v1`
   为真 ⇒ 强制 HTTPS 被绕过，`Authorization: Bearer <key>` 明文出公网；
3. **实例私有头泄漏**：调用方会把实例级 `V2_HEADER_*`（网关会话/鉴权头）拼进
   用户自定义 URL 的请求里。

⇒ 现在：**用户只能从服务端固定的 `PROVIDERS` 表里选一个 `provider` id**
（`deepseek` / `openai` / `siliconflow` / `openrouter` / `moonshot` / `zhipu`）；
URL 由服务端查表得出，用户没有任何入口把它指向别处。加一家 = 改这张表的一行
（那是运维改动，不是用户输入）。
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from pathlib import Path

#: 上游 key 的最小长度（明显写错的短串当场拒，别等到上游 401）。
MIN_KEY_LENGTH = 8
#: 上界：有的网关会发很长的 JWT。给一个数码上限防「贴错整段文本」。
MAX_KEY_LENGTH = 4096
DIR_NAME = "llm"

#: **服务端固定**的上游表（id → 完整 chat/completions 端点）。
#: 用户输入的是这里的 **key**（枚举），不是 URL —— 见模块 docstring 的 P0 收口说明。
#: 加一家 = 在这张表里加一行（运维改动）；改错 URL 只会 404，不会变成 SSRF 面。
PROVIDERS: dict[str, str] = {
    "deepseek": "https://api.deepseek.com/v1/chat/completions",
    "openai": "https://api.openai.com/v1/chat/completions",
    "siliconflow": "https://api.siliconflow.cn/v1/chat/completions",
    "openrouter": "https://openrouter.ai/api/v1/chat/completions",
    "moonshot": "https://api.moonshot.cn/v1/chat/completions",
    "zhipu": "https://open.bigmodel.cn/api/paas/v4/chat/completions",
}


class LlmKeyError(ValueError):
    """入参不合法（映射成 400，与本仓 `ValueError → 400` 的口径一致）。"""


def _root(data_dir: str | Path) -> Path:
    return Path(data_dir) / DIR_NAME


def _path(data_dir: str | Path, user: str) -> Path:
    """用户 → 文件路径（哈希命名，结构上不可能穿越目录）。"""
    digest = hashlib.sha256(user.encode("utf-8")).hexdigest()[:32]
    return _root(data_dir) / f"{digest}.json"


def resolve_provider_url(provider: str | None) -> str | None:
    """provider id → 端点。空 / 不在表里 ⇒ `None`（调用方回落实例默认）。"""
    if not provider:
        return None
    return PROVIDERS.get(provider.strip().lower())


def validate(provider: str | None, model: str | None, api_key: str) -> tuple[str, str, str]:
    """入参归一化 + 校验。返回 `(provider, model, api_key)`。

    `provider` **只能是 `PROVIDERS` 的 key 或空**（空 = 沿用实例默认上游）——
    用户给不出任何 URL，也就没有 SSRF 面（见模块 docstring）。
    """
    key = (api_key or "").strip()
    if len(key) < MIN_KEY_LENGTH:
        raise LlmKeyError(f"API key 太短（至少 {MIN_KEY_LENGTH} 位）")
    if len(key) > MAX_KEY_LENGTH:
        raise LlmKeyError(f"API key 太长（上限 {MAX_KEY_LENGTH} 位）")
    if any(ch.isspace() for ch in key):
        raise LlmKeyError("API key 里不该有空白字符（贴整段文本了？）")
    if not key.isascii():
        # ⚠️ 非 ASCII 的 key 会在 httpx 建请求时抛 UnicodeEncodeError（也是 ValueError），
        #    被 transport 记成 `sent=True, protocol_error` —— 三态失真：1 个字节都没发出去。
        #    在这里当场拒掉，错误信息才对得上。
        raise LlmKeyError("API key 只能是 ASCII 字符（是不是贴进中文了？）")

    prov = (provider or "").strip().lower()
    if prov and prov not in PROVIDERS:
        raise LlmKeyError(
            "不认识的提供商 id —— 只能是 " + " / ".join(sorted(PROVIDERS)) + "（留空 = 沿用实例默认）"
        )

    name = (model or "").strip()
    if len(name) > 200:
        raise LlmKeyError("模型名太长")
    if any(ch.isspace() for ch in name):
        raise LlmKeyError("模型名里不该有空白字符")
    if prov and not name:
        # 各家模型名不通用（实例默认那个是网关命名，发去官方端点必 404）⇒ 选了提供商就必须给模型名
        raise LlmKeyError("选了提供商就要填模型名（各家模型名不通用）")
    return prov, name, key


def write_user_llm(data_dir: str | Path, user: str, *, provider: str,
                   model: str, api_key: str) -> dict:
    """写一个用户的上游配置（**覆盖式**）。返回脱敏后的视图。"""
    prov, name, key = validate(provider, model, api_key)
    root = _root(data_dir)
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    with_suppress = 0o700
    try:
        os.chmod(root, with_suppress)
    except OSError:                        # 目录属主不对时不至于起不来（权限位会在下面写到文件上）
        pass
    payload = {"user": user, "provider": prov, "model": name, "api_key": key}
    path = _path(data_dir, user)
    fd, tmp = tempfile.mkstemp(dir=str(root), prefix=".llm-", suffix=".tmp")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return public_view(payload)


def read_user_llm(data_dir: str | Path, user: str) -> dict | None:
    """读一个用户的配置（**含 key 原文**，调用方不许回显）。没有则 None。"""
    path = _path(data_dir, user)
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError:
        return None
    try:
        obj = json.loads(raw)
    except json.JSONDecodeError:
        return None
    if not isinstance(obj, dict) or not isinstance(obj.get("api_key"), str):
        return None
    # ⚠️ 只认新形状（provider id）。老文件带的是用户自填的 `provider_url` ——
    #    那是 P0 面，**不认**（当作"没配"，回落实例默认），别让它复活。
    prov = obj.get("provider")
    if not isinstance(prov, str) or (prov and prov not in PROVIDERS):
        return None
    model = obj.get("model")
    return {
        "provider": prov,
        "model": model if isinstance(model, str) else "",
        "api_key": obj["api_key"],
    }


def delete_user_llm(data_dir: str | Path, user: str) -> bool:
    """删掉自己的配置。返回是否真的删了（幂等：没有也当成功）。"""
    path = _path(data_dir, user)
    try:
        os.unlink(path)
        return True
    except FileNotFoundError:
        return False


def key_hint(api_key: str) -> str:
    """只露末 4 位（`…abcd`）—— 给用户看得见「填的是哪一把」，同时不可还原。"""
    tail = api_key[-4:] if len(api_key) >= 4 else ""
    return f"…{tail}" if tail else "…"


def public_view(payload: dict | None) -> dict:
    """脱敏视图（API 响应形状）：**没有 `api_key` 字段**。

    `provider_url` 是**服务端查表的结果**（不是用户输入的回显）—— 给前端显示"你连到哪"。
    """
    if not payload:
        return {"configured": False, "provider": None, "provider_url": None,
                "model": None, "key_hint": None}
    prov = payload.get("provider") or None
    return {
        "configured": True,
        "provider": prov,
        "provider_url": resolve_provider_url(prov),
        "model": payload.get("model") or None,
        "key_hint": key_hint(payload.get("api_key") or ""),
    }


__all__ = [
    "LlmKeyError",
    "MIN_KEY_LENGTH",
    "PROVIDERS",
    "delete_user_llm",
    "key_hint",
    "public_view",
    "read_user_llm",
    "resolve_provider_url",
    "validate",
    "write_user_llm",
]
