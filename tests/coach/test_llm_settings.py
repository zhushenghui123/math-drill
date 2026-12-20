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
        r = await c.put("/api/settings/llm",
                        json={"api_key": "sk-1234567890", "provider_url": "http://evil.example/v1"},
                        headers={"Remote-User": ALICE})
        assert r.status_code == 400, "非 https 的远端地址要拒（key 会明文过网）"
        r = await c.put("/api/settings/llm",
                        json={"api_key": "sk-1234567890", "provider_url": "https://api.example/v1"},
                        headers={"Remote-User": ALICE})
        assert r.status_code == 200, r.text
        # 未认证 → 401（依赖层先挡）
        r = await c.get("/api/settings/llm")
        assert r.status_code == 401


def test_file_name_is_hash_and_round_trips(mt_path=None):
    """`write_user_llm` 用哈希命名；用户名带 `../` 也只会是同目录下另一个普通文件。"""
    import tempfile

    with tempfile.TemporaryDirectory() as d:
        llm_keys.write_user_llm(d, "../../etc/passwd", provider_url="", model="m",
                                api_key="sk-abcdefgh")
        files = list((Path(d) / "llm").iterdir())
        assert len(files) == 1
        assert files[0].name.endswith(".json") and "passwd" not in files[0].name
        row = llm_keys.read_user_llm(d, "../../etc/passwd")
        assert row and row["api_key"] == "sk-abcdefgh"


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

        # 填了自己的 ⇒ 用他自己的（并保留实例那些非 Authorization 的头）
        state.upstream_headers = {"Authorization": "Bearer INSTANCE-KEY", "X-Extra": "1"}
        llm_keys.write_user_llm(d, ALICE, provider_url="https://mine.example/v1",
                                model="alice-model", api_key="sk-alice-key")
        url, headers, model = _upstream_for_actor(state, ALICE, is_admin=False)
        assert url == "https://mine.example/v1"
        assert headers["Authorization"] == "Bearer sk-alice-key"
        assert headers["X-Extra"] == "1"
        assert model == "alice-model"

        # 实例没配 key（自建网关 / mock）⇒ 谁都不拦
        state.upstream_headers = {}
        assert _upstream_for_actor(state, "carol", is_admin=False)[0] == "https://instance.example/v1"
