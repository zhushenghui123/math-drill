"""`structlog` 配置与全链路关联（`request_id` / `run_id` / `session_id`）。

## 判据都是"日志文本里到底有什么"

不验"我调了 bind_contextvars"（那是实现细节），只验**真实输出**：

· JSON 形态可被 `json.loads` 解析，且带 `event / level / timestamp`；
· HTTP 请求的日志里带 `request_id`，响应头也把它回给客户端，
  且**同一条日志里没有 `Authorization` 的值**；
· 一轮对话里的日志（`context_trimmed`）自动带 `run_id` 与 `session_id`；
· 请求结束后 `contextvars` 被清干净（否则下一条请求会串上前一条的 request_id）。
"""

from __future__ import annotations

import io
import json
import logging
from typing import Any

import httpx
import pytest
import structlog
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from coach.api import build_state, create_app
from coach.context_budget import trim_request_messages  # noqa: F401 — 确保模块已加载
from coach.events import ActiveRunBuffer, EventBus, EventLog
from coach.logging_setup import (
    RequestContextMiddleware,
    configure_logging,
    want_json,
    _clean_request_id,
)
from coach.loop import LoopConfig, LoopDeps, run_loop
from coach.models import Base, Session, install_pragmas, new_id, now_iso
from coach.run_manager import RunManager
from coach.tools import default_registry


@pytest.fixture
def json_logs():
    """把日志接进一个 StringIO，并**在收尾恢复**（含 stdlib 的 root handlers）。

    ⚠️ 不恢复的话，后面任何测试里 third-party 的 logger 都会往这个已关闭的
    `StringIO` 写 → `ValueError: I/O operation on closed file`，而报错点
    与真正的污染源毫无关系。
    """
    buf = io.StringIO()
    root = logging.getLogger()
    saved_handlers = list(root.handlers)
    saved_level = root.level
    configure_logging(fmt="json", stream=buf)
    try:
        yield buf
    finally:
        structlog.reset_defaults()
        root.handlers = saved_handlers
        root.setLevel(saved_level)


def parsed(buf: io.StringIO) -> list[dict[str, Any]]:
    return [json.loads(line) for line in buf.getvalue().splitlines() if line.strip()]


# ============================================================
# 配置本身
# ============================================================


def test_want_json_prefers_explicit_then_env_then_tty(monkeypatch):
    monkeypatch.setenv("V2_LOG_FORMAT", "console")
    assert want_json("json") is True  # 显式参数优先
    assert want_json() is False  # 环境变量
    monkeypatch.setenv("V2_LOG_FORMAT", "json")
    assert want_json() is True

    monkeypatch.delenv("V2_LOG_FORMAT")
    class Tty(io.StringIO):
        def isatty(self) -> bool:
            return True

    assert want_json(stream=Tty()) is False
    assert want_json(stream=io.StringIO()) is True

    # 认不出的取值 → 按非 TTY 的口径（JSON）：服务器里的拼写错不该静默变人读格式
    monkeypatch.setenv("V2_LOG_FORMAT", "jsno")
    assert want_json() is True


def test_json_output_is_one_object_per_line(json_logs):
    log = structlog.get_logger("t")
    log.info("demo.event", answer=42)

    rows = parsed(json_logs)
    assert len(rows) == 1
    assert rows[0]["event"] == "demo.event"
    assert rows[0]["answer"] == 42
    assert rows[0]["level"] == "info"
    assert "timestamp" in rows[0]


def test_console_output_is_human_readable(json_logs):
    buf = io.StringIO()
    configure_logging(fmt="console", stream=buf)
    structlog.get_logger("t").warning("demo.console", detail="中文也行")

    out = buf.getvalue()
    assert "demo.console" in out
    assert "中文也行" in out
    assert "warning" in out


def test_bound_contextvars_appear_in_every_line(json_logs):
    log = structlog.get_logger("t")
    with structlog.contextvars.bound_contextvars(run_id="run_1", session_id="sess_1"):
        log.info("a")
        log.info("b")

    rows = parsed(json_logs)
    assert [r["run_id"] for r in rows] == ["run_1", "run_1"]
    assert [r["session_id"] for r in rows] == ["sess_1", "sess_1"]


def test_bound_contextvars_are_restored_after_the_block(json_logs):
    log = structlog.get_logger("t")
    with structlog.contextvars.bound_contextvars(run_id="run_1"):
        pass
    log.info("after")
    rows = parsed(json_logs)
    assert "run_id" not in rows[-1]


# ============================================================
# X-Request-ID 清洗
# ============================================================


@pytest.mark.parametrize(
    "raw,expected",
    [
        (b"abc12345", "abc12345"),
        (b"req-1.2_3-X", "req-1.2_3-X"),
        (b"short", None),  # 太短
        (b"a" * 65, None),  # 太长
        (b"has space123", None),  # 空格
        ("中文的请求号1234".encode(), None),  # 非 ASCII
        (b"line\nbreak123", None),  # 换行（日志注入）
    ],
)
def test_request_id_is_sanitized(raw, expected):
    assert _clean_request_id(raw) == expected


# ============================================================
# HTTP 中间件
# ============================================================


@pytest.fixture
async def app_state(tmp_path):
    st = await build_state(str(tmp_path / "log.db"))
    try:
        yield st
    finally:
        if st.http_client is not None:
            await st.http_client.aclose()
        if st.engine is not None:
            await st.engine.dispose()


async def test_request_id_is_bound_and_echoed_back(app_state, json_logs):
    app = create_app(app_state)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.get("/api/meta", headers={"X-Request-ID": "req-abcdefgh"})

    assert resp.status_code == 200
    assert resp.headers["x-request-id"] == "req-abcdefgh"

    rows = [r for r in parsed(json_logs) if r.get("event") == "http_request"]
    assert rows, "访问日志没打出来"
    assert rows[-1]["request_id"] == "req-abcdefgh"
    assert rows[-1]["method"] == "GET"
    assert rows[-1]["path"] == "/api/meta"
    assert rows[-1]["status"] == 200
    assert isinstance(rows[-1]["duration_ms"], (int, float))


async def test_request_id_is_generated_when_client_sends_none(app_state, json_logs):
    app = create_app(app_state)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.get("/api/meta")

    rid = resp.headers["x-request-id"]
    assert len(rid) == 32  # uuid4().hex
    rows = [r for r in parsed(json_logs) if r.get("event") == "http_request"]
    assert rows[-1]["request_id"] == rid


async def test_request_context_is_cleared_after_the_response(app_state, json_logs):
    """★ 不清理的话，下一条请求会带上上一条的 request_id（串号）。"""
    app = create_app(app_state)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        await client.get("/api/meta", headers={"X-Request-ID": "req-first0001"})

    assert structlog.contextvars.get_contextvars() == {}


async def test_authorization_and_cookies_never_reach_the_log(app_state, json_logs):
    """★ 访问日志只记 method/path/status/duration —— 凭据一个字符都不许进。"""
    app = create_app(app_state)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        await client.get(
            "/api/meta",
            headers={
                "Authorization": "Bearer SUPER_SECRET_TOKEN_123",
                "Cookie": "session=SECRET_COOKIE_VALUE",
            },
        )

    blob = json_logs.getvalue()
    assert "SUPER_SECRET_TOKEN_123" not in blob
    assert "SECRET_COOKIE_VALUE" not in blob


def test_middleware_is_registered_on_the_app(app_state):
    app = create_app(app_state)
    assert any(m.cls is RequestContextMiddleware for m in app.user_middleware)


# ============================================================
# Run 级：`run_id` / `session_id` 自动带在每条日志上
# ============================================================


@pytest.fixture
async def loop_env(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'logrun.db'}")
    install_pragmas(engine)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    bus = EventBus()
    log = EventLog(maker, bus)
    buf = ActiveRunBuffer()
    mgr = RunManager(maker, bus, log, buf)
    sid = new_id("sess")
    async with maker() as s:
        s.add(Session(id=sid, user_id="owner", title="t", created_at=now_iso(), updated_at=now_iso()))
        await s.commit()
    try:
        yield {"maker": maker, "log": log, "buf": buf, "mgr": mgr, "sid": sid}
    finally:
        await engine.dispose()


def test_loop_logs_carry_run_id_and_session_id(loop_env, json_logs):
    """★ 一轮对话里触发的日志（这里用 `context_trimmed`）必须带 run_id/session_id。"""
    import asyncio

    def handler(request: httpx.Request) -> httpx.Response:
        body = b'data: {"choices": [{"delta": {"content": "\xe5\xa5\xbd"}}]}\n\n'
        return httpx.Response(200, content=body)

    async def run() -> None:
        for i in range(3):
            await loop_env["mgr"].append_message_full(
                loop_env["sid"], {"role": "user", "content": f"历史 {i} " + "问" * 200}
            )
            await loop_env["mgr"].append_message_full(
                loop_env["sid"], {"role": "assistant", "content": f"回答 {i} " + "答" * 200}
            )
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        deps = LoopDeps(
            manager=loop_env["mgr"],
            log=loop_env["log"],
            buffer=loop_env["buf"],
            registry=default_registry(),
            client=client,
            url="http://up/v1/chat/completions",
            headers={},
            config=LoopConfig(context_budget_tokens=80),
            count_tokens=lambda t: max(1, len(t) // 4 + 1),
        )
        h = await loop_env["mgr"].create_run(loop_env["sid"], "新问题")
        async with client:
            await run_loop(deps, h.run_id, loop_env["sid"], h.token)

    asyncio.run(run())

    rows = [r for r in parsed(json_logs) if r.get("event") == "context_trimmed"]
    assert rows, "裁剪日志没打出来"
    assert rows[0]["run_id"]
    assert rows[0]["session_id"] == loop_env["sid"]
    assert rows[0]["dropped_groups"] >= 1
    assert rows[0]["tokens_before"] > rows[0]["tokens_after"]
    assert rows[0]["budget"] == 80
