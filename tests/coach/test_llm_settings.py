"""每用户的上游模型凭据（ADR-065）—— BYOK。

两条边界要钉死：

1. **不回显**：API 只回 `configured` / `model` / `key_hint`（末 4 位），响应里**没有** `api_key`；
   文件 0600、目录 0700、文件名是哈希（不拼用户名 ⇒ 结构上不可能穿越目录）。
2. **谁花钱**：自己的 key 优先 → 管理员（owner）回落到实例那份 → 其余人没有 key 且实例那份
   存在 ⇒ **400**（并说明去哪儿填）。实例根本没配 key（自建网关 / mock）时谁都不拦。
"""

from __future__ import annotations

import os
import stat
from pathlib import Path

import httpx
import pytest

from coach import llm_keys
from coach.api import AppState, _upstream_for_actor, create_app
from coach.auth import ProxyPolicy
from coach.events import ActiveRunBuffer, EventBus, EventLog
from coach.models import Base, install_pragmas
from coach.run_manager import RunManager
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

ADMIN = "zhu"
OWNER = "owner"
ALICE = "alice"


@pytest.fixture
async def mt(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'llm.db'}")
    install_pragmas(engine)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    bus = EventBus()
    log = EventLog(maker, bus)
    buf = ActiveRunBuffer()
    mgr = RunManager(maker, bus, log, buf)
    state = AppState(
        maker, bus, log, buf, mgr,
        engine=engine,
        proxy_policy=ProxyPolicy(None, frozenset({ADMIN})),
        user_map=lambda name: OWNER if name == ADMIN else name,
        data_dir=str(tmp_path),
    )
    try:
        yield state, tmp_path
    finally:
        await engine.dispose()


def _client(app):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


async def test_get_exposes_the_provider_enum_single_source(mt):
    """`GET /api/settings/llm` 的 `providers` 必须是 `PROVIDERS` 那张表本身（ADR-069）。

    为什么把它放进这个响应而不是前端写死一份：前端下拉框要跟服务端**同一份**枚举。
    前端抄一份之后，服务端加第七家时页面还只列六家（或者更糟：用户选了一个服务端不认的 id
    ⇒ 400 到脸上）。判据是"两边逐项相等"，不是"有个 providers 字段"。
    """
    state, _tmp = mt
    app = create_app(state)
    async with _client(app) as c:
        r = await c.get("/api/settings/llm", headers={"Remote-User": ALICE})
        assert r.status_code == 200, r.text
        assert r.json()["providers"] == sorted(llm_keys.PROVIDERS), (
            "providers 必须就是 PROVIDERS 表（加了新服务商这里应当自动跟上）"
        )
        assert "deepseek" in r.json()["providers"]
        # 脱敏边界不变：providers 不是"能看出 key 的东西"，但同样不许顺手带出 key
        assert "api_key" not in r.json()


async def test_fallback_available_is_false_once_you_have_your_own_key(mt):
    """`fallback_available` 只在**没配自己 key** 时才可能为 true（ADR-069 顺手对齐）。

    真实服务上实测过：`GET` 在 `configured=true` 时仍回 `fallback_available=true`
    （`PUT` 那条路回的是 `false`）—— 同一个字段两条路两个值，而前端恰好先看 `configured`
    才没露馅。这里把它钉死：自己配了 key，`_upstream_for_actor` 的规则 1 就优先于"管理员回落"，
    那个回落**永远不会发生**，说它"可用"是假陈述。
    """
    state, _tmp = mt
    state.upstream_headers = {"Authorization": "Bearer instance-key"}
    app = create_app(state)
    async with _client(app) as c:
        # 管理员（zhu→owner）没配自己的 key：确实能回落实例那份
        r = await c.get("/api/settings/llm", headers={"Remote-User": ADMIN})
        assert r.json()["configured"] is False
        assert r.json()["fallback_available"] is True

        # 配上自己的 key 之后，这句话就不成立了
        r = await c.put(
            "/api/settings/llm",
            json={"api_key": "sk-1234567890abcdef", "provider": "deepseek",
                  "model": "deepseek-chat"},
            headers={"Remote-User": ADMIN},
        )
        assert r.status_code == 200, r.text
        assert r.json()["configured"] is True
        assert r.json()["fallback_available"] is False

        r = await c.get("/api/settings/llm", headers={"Remote-User": ADMIN})
        assert r.json()["configured"] is True
        assert r.json()["fallback_available"] is False, "GET 与 PUT 必须同口径"


async def test_put_get_delete_roundtrip_never_echoes_the_key(mt):
    state, tmp = mt
    app = create_app(state)
    secret = "sk-test-1234567890abcdef"
    async with _client(app) as c:
        r = await c.put("/api/settings/llm", json={"api_key": secret, "model": "m1"},
                        headers={"Remote-User": ALICE})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["configured"] is True
        assert body["model"] == "m1"
        assert body["key_hint"] == "…cdef"
        assert secret not in r.text, "响应里不许出现 key 全文"

        # 另一个用户看不到 alice 的配置
        r = await c.get("/api/settings/llm", headers={"Remote-User": "bob"})
        assert r.json()["configured"] is False

        r = await c.get("/api/settings/llm", headers={"Remote-User": ALICE})
        assert r.json()["configured"] is True
        assert r.json()["key_hint"] == "…cdef"

        r = await c.delete("/api/settings/llm", headers={"Remote-User": ALICE})
        assert r.status_code == 200 and r.json()["configured"] is False
        r = await c.get("/api/settings/llm", headers={"Remote-User": ALICE})
        assert r.json()["configured"] is False

    # 文件纪律：0600 / 目录 0700 / 文件名不是用户名
    llm_dir = tmp / "llm"
    assert stat.S_IMODE(os.stat(llm_dir).st_mode) == 0o700
    for leftover in llm_dir.iterdir():
        assert ALICE not in leftover.name, "文件名不许由用户名拼出来"
        assert stat.S_IMODE(os.stat(leftover).st_mode) == 0o600


async def test_validation_rejects_bad_input(mt):
    state, _ = mt
    app = create_app(state)
    async with _client(app) as c:
        r = await c.put("/api/settings/llm", json={"api_key": "short"},
                        headers={"Remote-User": ALICE})
        assert r.status_code == 400
        # ⚠️ 2026-12-20 安全收口（评审 P0）：**用户不再能填上游 URL**。
        #    多传一个 `provider_url` 会被 `extra="forbid"` 当成 422（写错了），
        #    而不是静默忽略 —— 静默忽略会让"我以为设置了"变成一次诡异排查。
        r = await c.put("/api/settings/llm",
                        json={"api_key": "sk-1234567890", "provider_url": "http://evil.example/v1"},
                        headers={"Remote-User": ALICE})
        assert r.status_code == 422, "自填 URL 这个入口已经不存在了"
        # 不认识的 provider id → 400（不是 500、更不是"照用"）
        r = await c.put("/api/settings/llm",
                        json={"api_key": "sk-1234567890", "provider": "evil", "model": "m"},
                        headers={"Remote-User": ALICE})
        assert r.status_code == 400
        # 选了提供商但没给模型名 → 400（各家模型名不通用，实例默认那个会 404）
        r = await c.put("/api/settings/llm",
                        json={"api_key": "sk-1234567890", "provider": "deepseek"},
                        headers={"Remote-User": ALICE})
        assert r.status_code == 400
        # 合法的 provider id + 模型名 → 200，且回给自己的 provider_url 是**服务端查表**得出的
        r = await c.put("/api/settings/llm",
                        json={"api_key": "sk-1234567890", "provider": "deepseek", "model": "deepseek-chat"},
                        headers={"Remote-User": ALICE})
        assert r.status_code == 200, r.text
        assert r.json()["provider"] == "deepseek"
        assert r.json()["provider_url"] == llm_keys.PROVIDERS["deepseek"]
        # 非 ASCII 的 key 当场拒（否则 httpx 建请求时 UnicodeEncodeError，被记成"发过了"）
        r = await c.put("/api/settings/llm",
                        json={"api_key": "sk-你好你好你好你好", "model": "m"},
                        headers={"Remote-User": ALICE})
        assert r.status_code == 400
        # 未认证 → 401（依赖层先挡）
        r = await c.get("/api/settings/llm")
        assert r.status_code == 401


def test_file_name_is_hash_and_round_trips(mt_path=None):
    """`write_user_llm` 用哈希命名；用户名带 `../` 也只会是同目录下另一个普通文件。"""
    import tempfile

    with tempfile.TemporaryDirectory() as d:
        llm_keys.write_user_llm(d, "../../etc/passwd", provider="", model="m",
                                api_key="sk-abcdefgh")
        files = list((Path(d) / "llm").iterdir())
        assert len(files) == 1
        assert files[0].name.endswith(".json") and "passwd" not in files[0].name
        row = llm_keys.read_user_llm(d, "../../etc/passwd")
        assert row and row["api_key"] == "sk-abcdefgh"


def test_legacy_provider_url_file_is_ignored():
    """老形状（用户自填 `provider_url`）的文件**不认** —— 当作没配，别让它复活成 SSRF 面。"""
    import json
    import tempfile

    with tempfile.TemporaryDirectory() as d:
        root = Path(d) / "llm"
        root.mkdir(mode=0o700)
        digest = __import__("hashlib").sha256(b"alice").hexdigest()[:32]
        (root / f"{digest}.json").write_text(
            json.dumps({"user": "alice", "provider_url": "http://127.0.0.1:2019",
                        "model": "m", "api_key": "sk-abcdefgh12"}),
            encoding="utf-8",
        )
        assert llm_keys.read_user_llm(d, "alice") is None


def test_upstream_resolution_rules():
    """谁花钱：自己的 key → 管理员回落实例 → 其余 400；实例没配 key 时谁都不拦。"""
    with __import__("tempfile").TemporaryDirectory() as d:
        state = AppState.__new__(AppState)      # 只测这个纯函数，不建库
        state.data_dir = d
        state.upstream_url = "https://instance.example/v1"
        state.model = "instance-model"
        state.upstream_headers = {"Authorization": "Bearer INSTANCE-KEY"}

        # 成员没填 key ⇒ 400，且文案告诉他去哪儿填
        with pytest.raises(HTTPException) as exc:
            _upstream_for_actor(state, ALICE, is_admin=False)
        assert exc.value.status_code == 400 and "API key" in exc.value.detail

        # 管理员没填 ⇒ 用实例那份
        assert _upstream_for_actor(state, OWNER, is_admin=True)[1]["Authorization"] == "Bearer INSTANCE-KEY"

        # 填了自己的 ⇒ 用他自己的；⚠️ **实例的私有头一个都不许带**（评审 P0 #3）
        state.upstream_headers = {"Authorization": "Bearer INSTANCE-KEY", "X-Extra": "1"}
        llm_keys.write_user_llm(d, ALICE, provider="deepseek",
                                model="alice-model", api_key="sk-alice-key")
        url, headers, model = _upstream_for_actor(state, ALICE, is_admin=False)
        assert url == llm_keys.PROVIDERS["deepseek"], "URL 只能来自服务端那张表"
        assert headers == {"Authorization": "Bearer sk-alice-key"}, headers
        assert "X-Extra" not in headers, "实例级 V2_HEADER_* 不许发给用户自己的上游（会外泄）"
        assert model == "alice-model"

        # 实例没配 key（自建网关 / mock）⇒ 谁都不拦
        state.upstream_headers = {}
        assert _upstream_for_actor(state, "carol", is_admin=False)[0] == "https://instance.example/v1"
