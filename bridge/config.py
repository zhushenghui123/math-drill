"""bridge/config.py —— 运行时常量真值（`config/server.toml` 单源，ARCHITECTURE §13.1）。

## 为什么用 `pydantic-settings` 而不是继续 `tomllib.load()` + 手写取值

旧写法有四个真实会咬人的口子（都在这一年的复核里出现过）：

1. **错键静默**：`c["auth"]["cookie_ttl_days"]` 写成 `cookie_ttl_day` 只是 KeyError，
   而 `c.get("picker", {}).get("tau_days", 10)` 连 KeyError 都没有 —— 配置写错了，
   服务照起，然后按默认值跑。
2. **类型不校验**：`port = "8081"`（带引号）在旧写法里一路传到 `ThreadingHTTPServer`
   才炸；`api_per_minute = "60"` 更是会变成字符比较。
3. **没有范围**：`port = 99999`、`cookie_ttl_days = -1` 都能过。
4. **环境变量会偷偷覆盖**（一旦有人加了 env 源就没有护栏）。

`pydantic-settings` 一次解决四条：TOML 源 + 强类型 + `Field(ge/le)` 范围 + fail-closed。
**只挂 TOML 源，不挂 env / dotenv 源** —— 这一点是刻意的：`bind_host` / `port` 是
单源值，`config/server.toml` 之外**没有任何 CLI / env 覆盖**（见 ARCHITECTURE §13.1 的规则段）。

## 为什么还保留 `Config` 这个 frozen dataclass

它是**运行期对象**（`Bridge`、测试、`dataclasses.replace` 都在用它）。settings 只负责
"从 TOML 读出来 + 校验"，读完落成 `Config` —— 这样：
  · `tests/` 里 20 多处 `dataclasses.replace(base, port=0, ...)` 一字不改；
  · pydantic 不出现在任何业务代码的类型签名里（换库不牵连领域层）。
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field
from pydantic_settings import (
    BaseSettings,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
    TomlConfigSettingsSource,
)

REPO = Path(__file__).resolve().parent.parent

#: 请求体上限：鉴权后防内存读穿（Content-Length 超限即 400；chunked 走流式累计）。
#: ⚠️ 片 4 起**流式也算**（旧实现只读 Content-Length，chunked 会被整块当空体 → 契约 NEW G9.2）。
MAX_BODY_BYTES = 1 * 1024 * 1024


class ServerSection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    bind_host: str = "127.0.0.1"
    port: int = Field(default=8081, ge=0, le=65535)
    static_root: str = "frontend/dist"
    data_dir: str = "/var/lib/math-drill"


class AuthSection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    cookie_name: str = "md_session"
    cookie_ttl_days: int = Field(default=365, gt=0)
    token_file_env: str = "MATH_DRILL_TOKEN_FILE"
    owner_user: str = "zhu"
    #: 管理员的**边缘组名**（`Remote-Groups` 里含它 ⇒ `Principal.admin=True`）。
    #: 空串 ⇒ 退回老判据（`user == owner_user` 映射出来的 `owner`）。ADR-066。
    admin_group: str = "admins"


class RateLimitSection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    api_per_minute: int = Field(default=60, gt=0)
    setup_max_failures: int = Field(default=3, gt=0)
    setup_window_seconds: int = Field(default=3600, gt=0)


class PickerSection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tau_days: int = Field(default=10, ge=0)


def read_server_settings(toml_path: Path) -> BaseSettings:
    """按**指定路径**的 TOML 读配置（路径是参数而不是类常量：测试与契约对拍要换根）。"""

    class ServerSettings(BaseSettings):
        """`[server]` / `[auth]` / `[ratelimit]` / `[picker]` 四段，逐字段校验。"""

        model_config = SettingsConfigDict(extra="ignore")
        server: ServerSection
        auth: AuthSection
        ratelimit: RateLimitSection
        picker: PickerSection = PickerSection()

        @classmethod
        def settings_customise_sources(
            cls,
            settings_cls: type[BaseSettings],
            init_settings: PydanticBaseSettingsSource,
            env_settings: PydanticBaseSettingsSource,
            dotenv_settings: PydanticBaseSettingsSource,
            file_secret_settings: PydanticBaseSettingsSource,
        ) -> tuple[PydanticBaseSettingsSource, ...]:
            # ⚠️ **只返回 TOML 源**：不挂 env/dotenv。
            #    这不是"忘了挂"——「单源：无 env / CLI 覆盖」是 §13.1 的规则，
            #    挂上 env 源之后 `SERVER__PORT=9999` 就能把线上端口改掉，而文档还说单源。
            return (TomlConfigSettingsSource(settings_cls, toml_file=toml_path),)

    return ServerSettings()


@dataclass(frozen=True)
class Config:
    """运行期配置对象（字段与旧 `bridge/api.py` 的 `Config` **一字不差**）。"""

    bind_host: str
    port: int
    static_root: str
    data_dir: str
    cookie_name: str
    cookie_ttl_days: int
    token_file_env: str
    api_per_minute: int
    setup_max_failures: int
    setup_window_seconds: int
    owner_user: str = "owner"
    #: 管理员的**边缘组名**（`Remote-Groups` 里含它 ⇒ `Principal.admin=True`；ADR-066）。
    #: ⚠️ 2026-12-20 补：`AuthSection` 上一直有这个字段，但 `Config` **没接** ——
    #:    于是 `getattr(cfg, "admin_group", "admins")` 在两条路上都悄悄退回硬编码默认值，
    #:    "改 server.toml 的 admin_group" 从来没有生效过（假绿；被 `BridgePrincipalAdminCase` 抓到）。
    admin_group: str = "admins"
    tau_days: int = 10


def load_config(repo: Path | str = REPO) -> Config:
    """读 `config/server.toml` → `Config`（校验失败即抛，不给半活状态）。"""
    settings = read_server_settings(Path(repo) / "config" / "server.toml")
    s, a, r, p = settings.server, settings.auth, settings.ratelimit, settings.picker
    return Config(
        bind_host=s.bind_host, port=int(s.port), static_root=s.static_root,
        data_dir=s.data_dir, cookie_name=a.cookie_name,
        cookie_ttl_days=int(a.cookie_ttl_days), token_file_env=a.token_file_env,
        api_per_minute=int(r.api_per_minute),
        setup_max_failures=int(r.setup_max_failures),
        setup_window_seconds=int(r.setup_window_seconds),
        owner_user=a.owner_user,
        admin_group=a.admin_group,
        tau_days=int(p.tau_days),
    )


def load_token(cfg: Config, env: dict | None = None) -> str:
    """读 token 文件；**缺失或为空 → 拒绝启动**（§13.1，不设默认 token）。"""
    env = os.environ if env is None else env
    path = env.get(cfg.token_file_env, "")
    if not path:
        raise RuntimeError(f"拒绝启动：环境变量 {cfg.token_file_env} 未设置（见 ARCHITECTURE §13.1）")
    p = Path(path)
    if not p.exists():
        raise RuntimeError(f"拒绝启动：token 文件不存在 {p}")
    token = p.read_text(encoding="utf-8").strip()
    if not token:
        raise RuntimeError(f"拒绝启动：token 文件为空 {p}")
    return token


def config_of(repo: Path | str = REPO) -> dict[str, Any]:
    """诊断用：把 `Config` 打回纯 dict（**不含 token**，token 只走 `load_token`）。"""
    import dataclasses

    return dataclasses.asdict(load_config(repo))
