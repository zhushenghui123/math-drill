"""研数 8 工具接线（第 2 节）。

## 这个文件要证明的四件事

1. **凭据不被泄露、不被滥用**：0600 是硬门槛（宽了就**连读都不读**），
   错误消息里只有路径与八进制权限；`configure_math_tools` 在凭据不可用时
   **fail-closed 零注册**。
2. **答案不进上下文**：所有摘要都是白名单投影。假响应里塞满
   `SECRET_ANS` / `SECRET_ANA` / `SECRET_STEM` / `user_ms=98765`，
   输出里**一个都不许出现**。（黑名单剥离做不到这件事：明天上游多一个
   字段就漏了。）
3. **写操作真的被闸门拦住**：批准前 0 次 HTTP 写请求；点了拒绝 0 次；
   批准后恰好 1 次，且带 `src="math-coach"`。
4. **契约形状对**：8 个工具的 OpenAI schema 合法（无 `$ref` 悬空、无裸 `null`），
   `dangerous` 与写工具白名单一致。

全部用 `tmp_path` 假凭据 + `httpx.MockTransport`，**绝不碰真凭据与外部网络**。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from coach.api import build_state
from coach.events import ActiveRunBuffer, EventBus, EventLog
from coach.loop import LoopConfig, LoopDeps, run_loop
from coach.math_tools import (
    MATH_COACH_SYSTEM_PROMPT,
    MATH_DRILL_TOOL_NAMES,
    MATH_DRILL_WRITE_TOOL_NAMES,
    SOURCE_TAG,
    MathDrillApiError,
    MathDrillClient,
    MathDrillCredentialError,
    read_math_drill_credential,
    register_math_tools,
    summarize_daily,
    summarize_pick,
    summarize_progress,
    summarize_review,
    summarize_stem,
)
from coach.models import (
    Approval,
    Base,
    Message,
    RunEvent,
    Session,
    install_pragmas,
    new_id,
    now_iso,
)
from coach.run_manager import RunManager
from coach.tools import ToolRegistry, default_registry

SECRET_ANS = "SECRET_ANS"
SECRET_ANA = "SECRET_ANA"
SECRET_STEM = "SECRET_STEM"
SECRET_MS = 98765
FAKE_CRED = "fake-agent-value-do-not-leak"


# ============================================================
# 夹具与助手
# ============================================================


def write_cred(path: Path, value: str = FAKE_CRED, mode: int = 0o600) -> Path:
    path.write_text(value, encoding="utf-8")
    path.chmod(mode)
    return path


def _client(handler, *, credential: str = FAKE_CRED):
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    client = MathDrillClient(
        base_url="http://math.test", credential=credential, client=http, timeout=1.0
    )
    return client, http


def _json(body: Any, status: int = 200) -> httpx.Response:
    return httpx.Response(status, json=body)


async def _impl(registry: ToolRegistry, name: str, args: Any):
    """取出工具实现并调用（绕开 loop 的校验层，直接测工具本体）。"""
    pair = registry.get(name)
    assert pair is not None, f"registry 里没有 {name}"
    return await pair[1](args)


# ============================================================
# ① 凭据
# ============================================================


def test_credential_missing_file_is_rejected(tmp_path):
    missing = tmp_path / "nope"
    with pytest.raises(MathDrillCredentialError) as ei:
        read_math_drill_credential(missing)
    assert str(missing) in str(ei.value)
    assert FAKE_CRED not in str(ei.value)


@pytest.mark.parametrize("mode", [0o644, 0o640, 0o660, 0o604])
def test_credential_wider_than_0600_is_rejected_without_reading(tmp_path, mode):
    """权限过宽 ⇒ 直接拒。**错误消息里只有路径与八进制权限，没有值**。"""
    path = write_cred(tmp_path / "cred", mode=mode)
    with pytest.raises(MathDrillCredentialError) as ei:
        read_math_drill_credential(path)
    msg = str(ei.value)
    assert FAKE_CRED not in msg
    assert f"{mode & 0o777:o}" in msg
    assert str(path) in msg


def test_credential_empty_file_is_rejected_and_error_has_no_value(tmp_path):
    path = tmp_path / "empty"
    path.write_text("   \n", encoding="utf-8")
    path.chmod(0o600)
    with pytest.raises(MathDrillCredentialError) as ei:
        read_math_drill_credential(path)
    assert "为空" in str(ei.value)
    assert FAKE_CRED not in str(ei.value)


def test_credential_0600_succeeds_and_strips(tmp_path):
    path = write_cred(tmp_path / "cred", value=f"  {FAKE_CRED}\n")
    assert read_math_drill_credential(path) == FAKE_CRED


def test_credential_directory_is_rejected(tmp_path):
    with pytest.raises(MathDrillCredentialError, match="不是普通文件"):
        read_math_drill_credential(tmp_path)


# ============================================================
# ② configure_math_tools：fail-closed 与"只暴露 8 个"
# ============================================================


@pytest.fixture
async def state(tmp_path):
    st = await build_state(str(tmp_path / "cfg.db"))
    try:
        yield st
    finally:
        for extra in st.extra_http_clients:
            with contextlib.suppress(Exception):
                await extra.aclose()
        if st.http_client is not None:
            with contextlib.suppress(Exception):
                await st.http_client.aclose()
        if st.engine is not None:
            await st.engine.dispose()


async def test_no_cred_env_means_no_registration(state):
    """没配 `MATH_DRILL_CRED_FILE` ⇒ 什么都不动（既有测试与部署零影响）。"""
    from coach.main import configure_math_tools

    before = state.registry
    prompt_before = state.system_prompt

    assert configure_math_tools(state, environ={}) is None
    assert state.registry is before
    assert state.system_prompt == prompt_before
    assert state.extra_http_clients == []


@pytest.mark.parametrize("case", ["missing", "wide", "empty"])
async def test_bad_credential_is_fail_closed(state, tmp_path, case, capsys):
    from coach.main import configure_math_tools

    if case == "missing":
        path = tmp_path / "nope"
    elif case == "wide":
        path = write_cred(tmp_path / "cred", mode=0o644)
    else:
        path = tmp_path / "cred"
        path.write_text("", encoding="utf-8")
        path.chmod(0o600)

    before = state.registry
    prompt_before = state.system_prompt
    assert configure_math_tools(state, environ={"MATH_DRILL_CRED_FILE": str(path)}) is None

    assert state.registry is before, "凭据不可用时注册了工具 —— 半配状态比没配更坏"
    assert state.system_prompt == prompt_before
    assert state.extra_http_clients == []

    # ⚠️ 这一行本来是 `print("[warn] 研数工具未注册：…")`；Phase B 把它迁到了
    #    structlog（`math_tools.not_registered`）。断言跟着改，但**判据不变**：
    #    必须有那条警告、且输出里绝不许出现凭据值。
    out = capsys.readouterr().out
    assert "math_tools.not_registered" in out
    assert FAKE_CRED not in out, "warn 里出现了凭据值"
    assert out.count("math_tools.not_registered") == 1


async def test_good_credential_registers_exactly_the_eight(state, tmp_path):
    """教练模式的工具集 = **8 个研数 + 1 个 math_verify**（Phase B 起的第 9 个）。

    `math_verify` 不需要研数凭据（它自己在子进程里算），但只在教练模式注册 ——
    没接研数时 registry 仍是默认的 echo+slow。
    """
    from coach.main import configure_math_tools

    path = write_cred(tmp_path / "cred")
    msg = configure_math_tools(
        state,
        environ={
            "MATH_DRILL_CRED_FILE": str(path),
            "MATH_DRILL_BASE_URL": "http://127.0.0.1:9999",
        },
    )
    assert msg is not None and "9" in msg
    assert sorted(state.registry.names()) == sorted([*MATH_DRILL_TOOL_NAMES, "math_verify"])
    assert state.system_prompt == MATH_COACH_SYSTEM_PROMPT
    assert len(state.extra_http_clients) == 1
    # 研数用的是**独立** client，不与 LLM 共用
    assert state.extra_http_clients[0] is not state.http_client


async def test_debug_tools_switch_adds_echo_and_slow_but_off_by_default(state, tmp_path):
    from coach.main import configure_math_tools

    path = write_cred(tmp_path / "cred")
    env = {"MATH_DRILL_CRED_FILE": str(path)}
    configure_math_tools(state, environ=env)
    assert state.registry.names() == sorted([*MATH_DRILL_TOOL_NAMES, "math_verify"])

    state.registry = default_registry()
    configure_math_tools(state, environ={**env, "V2_ENABLE_DEBUG_TOOLS": "1"})
    names = set(state.registry.names())
    assert {"echo", "slow"} <= names
    assert set(MATH_DRILL_TOOL_NAMES) <= names


# ============================================================
# ③ 摘要：白名单投影（防泄漏）+ 量纲 + 三态
# ============================================================


def _daily_payload() -> dict[str, Any]:
    return {
        "server_version": 7,
        "plan": {
            "active": True,
            "day": "2026-12-16",
            "revision": 2,
            "count": 2,
            "rationale": "补线代那两章",
        },
        "questions": [
            {
                "id": "s0014",
                "kid": "l1n1",
                "kidTitle": "行列式的定义",
                "subject": "linear",
                "chapter": "第八章 行列式",
                "type": "choice",
                "difficulty": 2,
                "difficultySource": "agent",
                "done": True,
                "wrong": False,
                "stem": SECRET_STEM,
                "answer": SECRET_ANS,
                "analysis": SECRET_ANA,
                "options": ["A", "B"],
            },
            {
                "id": "s0015",
                "kid": "l1n2",
                "kidTitle": "行列式的性质",
                "subject": "linear",
                "chapter": "第八章 行列式",
                "type": "blank",
                "difficulty": None,
                "difficultySource": "none",
                "done": False,
                "wrong": False,
                "stem": SECRET_STEM,
                "answer": SECRET_ANS,
                "analysis": SECRET_ANA,
            },
        ],
    }


def test_summarize_daily_never_leaks_answer_analysis_or_stem():
    out = summarize_daily(_daily_payload())
    for leaked in (SECRET_ANS, SECRET_ANA, SECRET_STEM):
        assert leaked not in out, f"daily 摘要里漏了 {leaked}"
    # plan 元信息（谁排的 / 第几版 / 理由）要出现
    assert "第 2 版" in out and "补线代那两章" in out
    assert "s0014" in out and "行列式的定义" in out
    assert "难度 2（agent 评）" in out
    assert "难度没标" in out


def _pick_payload() -> dict[str, Any]:
    return {
        "counts": {"matched": 40, "returned": 2, "difficultyUnrated": 12},
        "items": [
            {
                "qid": "s0014",
                "kid": "l1n1",
                "kidTitle": "行列式的定义",
                "chapter": "第八章 行列式",
                "subject": "linear",
                "done": True,
                "wrong": True,
                "hasNote": True,
                "verify": "auto_verified",
                "attempts": 3,
                "correct": 0,
                "difficulty": 3,
                "difficultySource": "question",
                "stem": SECRET_STEM,
                "answer": SECRET_ANS,
                "analysis": SECRET_ANA,
            },
            {
                "qid": "s0015",
                "kid": "l1n2",
                "kidTitle": "行列式的性质",
                "chapter": "第八章 行列式",
                "done": False,
                "wrong": False,
                "verify": "unverified",
                "stem": SECRET_STEM,
            },
        ],
    }


def test_summarize_pick_never_leaks_stem_even_though_server_sends_it():
    """`/m/qbank/list` 的 `items[]` 是**带 `stem`** 的（服务端卡片要渲染它）。

    整包透传 = 题干进上下文，绕过"一次一题取题面"的边界。
    """
    out = summarize_pick(_pick_payload(), {"subject": "linear", "limit": 20})
    for leaked in (SECRET_ANS, SECRET_ANA, SECRET_STEM):
        assert leaked not in out, f"pick 摘要里漏了 {leaked}"
    assert "12 题**没标难度**" in out
    assert "未审核（不能练）" in out
    assert "条件：subject=linear · limit=20" in out
    assert "math_drill_write_plan" in out  # 旧插件那句"写题单接口尚未立项"已更新


def _stem_payload(**over: Any) -> dict[str, Any]:
    payload = {
        "qid": "lin.det.05ea473736a6",
        "subject": "linear",
        "chapter": "第八章 行列式",
        "kid": "l1n1",
        "kidTitle": "行列式的定义",
        "type": "choice",
        "answerType": "choice",
        "difficulty": 3,
        "difficultySource": "agent",
        "done": True,
        "wrong": False,
        "stem": "设 $A$ 是三阶方阵，则 |A| = SECRET_STEM",
        "options": '["A. 1", "B. 2"]',
        "answer": SECRET_ANS,
        "analysis": SECRET_ANA,
    }
    payload.update(over)
    return payload


def test_summarize_stem_keeps_stem_but_drops_answer_and_analysis():
    out = summarize_stem(_stem_payload())
    assert "SECRET_STEM" in out, "题面本体必须原样给出（那是讲题的眼睛）"
    assert SECRET_ANS not in out and SECRET_ANA not in out
    assert "多数不带定界符" in out
    # options 是**字符串**（/m/qbank/stem 的形状）→ 原样展示
    assert '["A. 1", "B. 2"]' in out


def test_summarize_stem_accepts_options_as_list_too():
    """`/api/daily` 那份 options 是数组 —— 两种形状都要显示得出来。"""
    out = summarize_stem(_stem_payload(options=["A. 1", "B. 2"]))
    assert '["A. 1", "B. 2"]' in out or "A. 1" in out


def test_summarize_stem_without_qid_returns_hint():
    assert "没拿到题面" in summarize_stem({})


def _attempts_payload(**over: Any) -> dict[str, Any]:
    payload = {
        "window": {"days": 30},
        "totals": {
            "n": 12,
            "correct": 7,
            "wrong": 3,
            "pending": 2,
            "accuracy": 0.7,
        },
        "byKid": [
            {"kid": "l1n1", "n": 5, "wrong": 2, "pending": 0},
            {"kid": "l1n2", "n": 4, "wrong": 0, "pending": 1},
            {"kid": "l2n1", "n": 3, "wrong": 1, "pending": 0},
        ],
        "recent": [
            {"day": "2026-12-10", "qid": "s0014", "kid": "l1n1", "correct": False,
             "user_ms": SECRET_MS},
            {"day": "2026-12-11", "qid": "s0015", "kid": "l1n2", "correct": None,
             "user_ms": SECRET_MS},
        ],
    }
    payload.update(over)
    return payload


_KP = {"items": [{"id": "l1n1", "title": "行列式的定义"}, {"id": "l1n2", "title": "行列式的性质"}]}


def test_summarize_review_formats_accuracy_as_percent_and_keeps_pending_separate():
    out = summarize_review(_attempts_payload(), _KP)
    # accuracy 是 0–1 小数 → 显示成 70%（不是 0.7、也不是 7000%）
    assert "正确率 70%" in out
    # pending 单独说出口，不混进错题
    assert "**2 题待自评**" in out
    assert "错 3" in out
    # kid 译成人话
    assert "行列式的定义" in out
    assert "错 2/5" in out


def test_summarize_review_recent_only_lists_judged_wrong_and_never_user_ms():
    out = summarize_review(_attempts_payload(), _KP)
    assert "最近的错题" in out
    assert "s0014" in out
    # 待自评那一条（correct=None）不算错题
    assert "s0015" not in out.split("最近的错题")[-1]
    # `user_ms` 默认不传 —— 全系统唯一能反推作答节奏的细粒度字段
    assert str(SECRET_MS) not in out


def test_summarize_review_empty_window():
    out = summarize_review(
        {"window": {"days": 7}, "totals": {"n": 0, "correct": 0, "wrong": 0, "pending": 0}},
        _KP,
    )
    assert "近 7 天没有做题记录" in out


def test_summarize_progress_reads_only_whitelisted_fields():
    blob = {
        "server_version": 3,
        "data": {
            "settings": {"examTrack": "math1", "examDate": "2026-12-20", "secret": SECRET_ANS},
            "daily": {
                "date": "2026-12-16",
                "reviewIds": ["s1", "s2"],
                "reviewDoneIds": ["s1"],
                "newIds": ["s3"],
                "newDoneIds": [],
                "quizIds": [],
                "quizDoneIds": [],
                "answer": SECRET_ANS,
            },
            "checkins": {"2026-12-16": {"minutes": 45, "tasksDone": True}},
            "cards": {"a": {}, "b": {}},
            "notes": {"n1": {}},
            "answer": SECRET_ANS,
        },
    }
    import datetime as _dt

    out = summarize_progress(blob, now=_dt.datetime(2026, 12, 16, 9, 0))
    assert "数学一" in out
    assert "还有 4 天" in out
    assert "复习 1/2" in out
    assert "45 分钟" in out and "任务已完成" in out
    assert "知识卡片：2 张；笔记：1 条" in out
    assert SECRET_ANS not in out


# ============================================================
# ④ 客户端：错误翻译、写操作的 `src`、未确认三态
# ============================================================


async def test_queries_skip_none_and_empty_and_serialize_bools():
    """`practiceable=true` 必须是**小写**的 `true`（服务端 fail-closed）。"""
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return _json({"items": [], "counts": {"matched": 0, "returned": 0}})

    client, http = _client(handler)
    try:
        await client.qbank_list(
            {
                "subject": "linear",
                "chapter": None,
                "kid": "",
                "done": False,
                "wrong": True,
                "difficulty": 2,
                "practiceable": True,
                "limit": 20,
            }
        )
    finally:
        await http.aclose()

    query = dict(seen[0].url.params.items())
    assert "chapter" not in query and "kid" not in query
    assert query["done"] == "false"
    assert query["wrong"] == "true"
    assert query["practiceable"] == "true"
    assert query["limit"] == "20"
    assert seen[0].headers["authorization"] == f"Bearer {FAKE_CRED}"


async def test_three_write_calls_all_send_src_math_coach_and_bearer():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path == "/m/qbank/set_difficulty":
            return _json({"ok": True, "id": 1, "difficultyBase": None})
        if request.url.path == "/m/coach/note":
            return _json({"ok": True, "id": 7})
        return _json({"ok": True, "day": "2026-12-16", "revision": 1, "count": 2, "cleared": False})

    client, http = _client(handler)
    try:
        await client.set_difficulty("s0014", 3, "步骤多")
        await client.write_note("s0014", "review", "先看行列式定义", None, 5)
        await client.write_plan([{"qid": "s0014"}], "补线代")
    finally:
        await http.aclose()

    paths = [r.url.path for r in seen]
    assert paths == ["/m/qbank/set_difficulty", "/m/coach/note", "/m/picker/plan_write"]
    for request in seen:
        assert request.method == "POST"
        assert request.headers["authorization"] == f"Bearer {FAKE_CRED}"
        body = json.loads(request.content)
        assert body["src"] == SOURCE_TAG == "math-coach"
    assert json.loads(seen[0].content)["src"] != "dsh", "不能冒充 DSH 插件的来源标记"


async def test_400_and_404_surface_the_server_message():
    def handler(request: httpx.Request) -> httpx.Response:
        if "list" in request.url.path:
            return _json(
                {"error": "bad_request", "message": "这些题是「未审核、不能练」：s0015"}, 400
            )
        return _json({"error": "unknown_qid", "message": "题库没有 s9999"}, 404)

    client, http = _client(handler)
    try:
        with pytest.raises(MathDrillApiError) as ei400:
            await client.qbank_list({"kid": "l1n1"})
        assert "未审核、不能练" in str(ei400.value)
        assert ei400.value.unconfirmed is False

        with pytest.raises(MathDrillApiError) as ei404:
            await client.qbank_stem("s9999")
        assert "题库没有 s9999" in str(ei404.value)
    finally:
        await http.aclose()


async def test_401_and_429_never_echo_the_credential():
    def handler(request: httpx.Request) -> httpx.Response:
        if "state" in request.url.path:
            return _json({"error": "unauthorized"}, 401)
        return _json({"error": "rate_limited"}, 429)

    client, http = _client(handler)
    try:
        with pytest.raises(MathDrillApiError) as ei401:
            await client.state()
        assert "401" in str(ei401.value)
        assert FAKE_CRED not in str(ei401.value)

        with pytest.raises(MathDrillApiError) as ei429:
            await client.daily()
        assert "429" in str(ei429.value) and "限速" in str(ei429.value)
    finally:
        await http.aclose()


async def test_write_timeout_is_unconfirmed_but_read_timeout_is_definite():
    """写超时 ⇒ `ok=None`（未确认）；读超时 ⇒ `ok=False`（确定失败）。"""

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timeout", request=request)

    registry = ToolRegistry()
    client, http = _client(handler)
    try:
        register_math_tools(registry, client)
        from coach.math_tools import ProgressArgs, SetDifficultyArgs

        write = await _impl(
            registry, "math_drill_set_difficulty", SetDifficultyArgs(qid="s0014", difficulty=3)
        )
        read = await _impl(registry, "math_drill_progress", ProgressArgs())
    finally:
        await http.aclose()

    assert write.ok is None, "写操作超时被当成失败 ⇒ 模型会再写一次（同日覆盖）"
    assert "未确认" in write.content
    assert read.ok is False
    assert FAKE_CRED not in write.content and FAKE_CRED not in read.content


async def test_server_5xx_on_write_is_unconfirmed():
    client, http = _client(lambda r: httpx.Response(500, text="boom"))
    try:
        with pytest.raises(MathDrillApiError) as ei:
            await client.write_plan([{"qid": "s0014"}])
    finally:
        await http.aclose()
    assert ei.value.unconfirmed is True


# ============================================================
# ⑤ 参数校验与 OpenAI schema
# ============================================================


@pytest.mark.parametrize("bad", ["s0014,s0015", "s0014;s0015", "s0014 s0015", "  ", "a，b"])
def test_single_qid_validation_rejects_lists(bad):
    from coach.math_tools import StemArgs

    with pytest.raises(ValidationError):
        StemArgs(qid=bad)


def test_write_plan_args_validate_count_duplicates_and_length():
    from coach.math_tools import WritePlanArgs

    with pytest.raises(ValidationError):
        WritePlanArgs(items=[{"qid": f"s{i}"} for i in range(31)])
    with pytest.raises(ValidationError, match="重复"):
        WritePlanArgs(items=[{"qid": "s1"}, {"qid": "s1"}])
    with pytest.raises(ValidationError):
        WritePlanArgs(items=[{"qid": "s1", "reason": "x" * 201}])
    with pytest.raises(ValidationError):
        WritePlanArgs(rationale="x" * 201)
    # 空 items = 清空，**合法**
    assert WritePlanArgs(items=[]).items == []


def test_extra_args_are_rejected_for_every_tool():
    """`extra="forbid"`：模型多传一个字段必须报错，不能静默忽略。"""
    from coach.math_tools import PickArgs, ProgressArgs

    with pytest.raises(ValidationError):
        ProgressArgs(unexpected=1)
    with pytest.raises(ValidationError):
        PickArgs(subject="calculus", nonsense="x")


def _schema_client():
    http = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: _json({})))
    return MathDrillClient(base_url="http://math.test", credential=FAKE_CRED, client=http), http


async def test_openai_schemas_are_well_formed_for_all_eight():
    registry = ToolRegistry()
    client, http = _schema_client()
    try:
        register_math_tools(registry, client)
    finally:
        await http.aclose()

    schemas = registry.schemas()
    assert len(schemas) == 8
    names = {s["function"]["name"] for s in schemas}
    assert names == set(MATH_DRILL_TOOL_NAMES)

    for entry in schemas:
        assert entry["type"] == "function"
        fn = entry["function"]
        assert fn["description"], f"{fn['name']} 没有描述"
        params = fn["parameters"]
        assert params.get("type") == "object", fn["name"]
        blob = json.dumps(params, ensure_ascii=False)
        assert '"$ref"' not in blob, f"{fn['name']} 的 schema 里有悬空 $ref：{blob}"
        assert '"$defs"' not in blob, f"{fn['name']} 的 schema 里还留着 $defs"
        assert '"null"' not in blob, f"{fn['name']} 的 schema 里有裸 null：{blob}"

    # write_plan 的 items 内联之后应该看得到 qid / reason 两个字段
    plan = next(s["function"] for s in schemas if s["function"]["name"] == "math_drill_write_plan")
    items = plan["parameters"]["properties"]["items"]
    assert items["type"] == "array"
    assert items["items"]["properties"]["qid"]["type"] == "string"
    assert "reason" in items["items"]["properties"]


#: 写工具白名单**字面量钉子**（不是从代码里推出来的）。
#:
#: 为什么两处各写一遍：`dangerous` 现在**派生**自 `MATH_DRILL_WRITE_TOOL_NAMES`，
#: 所以"白名单被删掉一项"在代码内部是自洽的（那个工具就静静变成只读，
#: 绕过审批）。只有把这个集合**钉成字面量**，删项才会被抓住 ——
#: 变异 M-AN 就是删 `math_drill_write_plan`。
_EXPECTED_WRITE_TOOLS = {
    "math_drill_set_difficulty",
    "math_drill_write_review",
    "math_drill_write_plan",
}


async def test_dangerous_flags_match_the_write_whitelist():
    """写工具必须 `dangerous=True`（否则审批闸门不拦），读工具必须 False。

    两向都钉住：
      · `dangerous=True` 的集合 **恰好** 等于白名单（多一个 = 有只读工具混进审批；
        少一个 = 写操作绕过审批）；
      · 白名单本身 **恰好** 是那三个名字（防"删项/加项"在自洽中静默生效）。
    """
    registry = ToolRegistry()
    client, http = _schema_client()
    try:
        register_math_tools(registry, client)
    finally:
        await http.aclose()

    assert set(MATH_DRILL_WRITE_TOOL_NAMES) == _EXPECTED_WRITE_TOOLS, (
        f"写工具白名单变了：{MATH_DRILL_WRITE_TOOL_NAMES}"
    )

    specs = {}
    for name in MATH_DRILL_TOOL_NAMES:
        pair = registry.get(name)
        assert pair is not None
        specs[name] = pair[0]

    dangerous = {name for name, spec in specs.items() if spec.dangerous}
    assert dangerous == _EXPECTED_WRITE_TOOLS, (
        f"挂了 dangerous 的工具不是那三个写工具：{sorted(dangerous)}"
    )

    for name, spec in specs.items():
        if name in MATH_DRILL_WRITE_TOOL_NAMES:
            assert spec.dangerous is True, f"{name} 会写服务端状态却没挂 dangerous"
            assert spec.effect == "write"
        else:
            assert spec.dangerous is False, f"{name} 是只读工具，不该走审批"
            assert spec.effect == "read"


# ============================================================
# ⑥ 端到端：审批闸门上的研数写工具
# ============================================================


def _sse(*frames: dict) -> bytes:
    return "".join(f"data: {json.dumps(f, ensure_ascii=False)}\n\n" for f in frames).encode()


def _tool_frames(call_id: str, name: str, args: str) -> bytes:
    return _sse(
        {
            "choices": [
                {
                    "delta": {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": call_id,
                                "function": {"name": name, "arguments": args},
                            }
                        ]
                    }
                }
            ]
        },
        {"choices": [{"finish_reason": "tool_calls", "delta": {}}]},
    )


def _text_frames(*parts: str) -> bytes:
    frames = [{"choices": [{"delta": {"content": p}}]} for p in parts]
    frames.append({"choices": [{"finish_reason": "stop", "delta": {}}]})
    return _sse(*frames)


def _upstream(*bodies: bytes):
    seq = list(bodies)
    state = {"i": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        i = state["i"]
        state["i"] = i + 1
        return httpx.Response(200, content=seq[min(i, len(seq) - 1)])

    return handler


PLAN_ARGS = json.dumps(
    {"items": [{"qid": "s0014", "reason": "补线代"}], "rationale": "今天补线代"},
    ensure_ascii=False,
)


@pytest.fixture
async def env(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'math.db'}")
    install_pragmas(engine)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    bus = EventBus()
    log = EventLog(maker, bus)
    buf = ActiveRunBuffer()
    mgr = RunManager(maker, bus, log, buf)

    writes: list[httpx.Request] = []

    def math_handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            writes.append(request)
            return _json({"ok": True, "day": "2026-12-16", "revision": 1, "count": 1, "cleared": False})
        if request.url.path == "/api/state":
            return _json(
                {
                    "server_version": 1,
                    "data": {
                        "settings": {"examTrack": "math1", "examDate": "2026-12-20"},
                        "daily": None,
                        "checkins": {},
                        "cards": {},
                        "notes": {},
                    },
                }
            )
        return _json({})

    math_http = httpx.AsyncClient(transport=httpx.MockTransport(math_handler))
    math_client = MathDrillClient(
        base_url="http://math.test", credential=FAKE_CRED, client=math_http, timeout=1.0
    )
    registry = ToolRegistry()
    register_math_tools(registry, math_client)

    sid = new_id("sess")
    async with maker() as s:
        s.add(Session(id=sid, user_id="owner", title="t", created_at=now_iso(), updated_at=now_iso()))
        await s.commit()
    try:
        yield {
            "maker": maker,
            "log": log,
            "buf": buf,
            "mgr": mgr,
            "sid": sid,
            "registry": registry,
            "writes": writes,
            "http": math_http,
        }
    finally:
        await math_http.aclose()
        await engine.dispose()


async def _ev_types(env, rid: str) -> list[str]:
    async with env["maker"]() as s:
        rows = (
            await s.execute(select(RunEvent).where(RunEvent.run_id == rid).order_by(RunEvent.seq))
        ).scalars().all()
    return [r.type for r in rows]


async def _ev_data(env, rid: str, type_: str) -> list[dict]:
    async with env["maker"]() as s:
        rows = (
            await s.execute(select(RunEvent).where(RunEvent.run_id == rid).order_by(RunEvent.seq))
        ).scalars().all()
    return [json.loads(r.data_json) for r in rows if r.type == type_]


async def _wait_pending(env, rid: str, timeout: float = 6.0) -> str:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        async with env["maker"]() as s:
            aid = (
                await s.execute(
                    select(Approval.id).where(
                        Approval.run_id == rid, Approval.outcome.is_(None)
                    )
                )
            ).scalar_one_or_none()
        if aid is not None:
            return aid
        await asyncio.sleep(0.02)
    raise AssertionError(f"{timeout}s 内没有出现待决审批（Run {rid}）")


async def _drive(env, handler, script=None, timeout: float = 20.0):
    up = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    deps = LoopDeps(
        manager=env["mgr"],
        log=env["log"],
        buffer=env["buf"],
        registry=env["registry"],
        client=up,
        url="http://up/v1/chat/completions",
        headers={},
        config=LoopConfig(),
        system_prompt=MATH_COACH_SYSTEM_PROMPT,
    )
    h = await env["mgr"].create_run(env["sid"], "帮我排今天的题")
    task = asyncio.create_task(run_loop(deps, h.run_id, env["sid"], h.token))
    try:
        if script is not None:
            await script(h)
        outcome = await asyncio.wait_for(task, timeout)
    finally:
        if not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        await up.aclose()
    return outcome, h


def _write_plan_upstream() -> Any:
    return _upstream(
        _tool_frames("call_plan", "math_drill_write_plan", PLAN_ARGS),
        _text_frames("今天先补线代。"),
    )


async def test_write_tool_does_nothing_before_approval_then_writes_once(env):
    """批准前 **0 次** HTTP 写；批准后恰好 **1 次**，且带 `src="math-coach"`。"""
    seen_before: list[int] = []

    async def script(h):
        aid = await _wait_pending(env, h.run_id)
        seen_before.append(len(env["writes"]))
        await env["mgr"].resolve_approval(
            run_id=h.run_id, approval_id=aid, outcome="allowed-once"
        )

    outcome, h = await _drive(env, _write_plan_upstream(), script)

    assert seen_before == [0], "审批还没放行，写请求就已经发出去了"
    assert len(env["writes"]) == 1
    req = env["writes"][0]
    assert req.url.path == "/m/picker/plan_write"
    body = json.loads(req.content)
    assert body["src"] == "math-coach"
    assert body["items"] == [{"qid": "s0014", "reason": "补线代"}]
    assert req.headers["authorization"] == f"Bearer {FAKE_CRED}"

    assert outcome.status == "completed"
    types = await _ev_types(env, h.run_id)
    assert types.index("approval_requested") < types.index("tool_started")

    async with env["maker"]() as s:
        msgs = (
            await s.execute(
                select(Message).where(
                    Message.session_id == env["sid"], Message.role == "tool"
                )
            )
        ).scalars().all()
    assert msgs and "已写下今天的题单" in msgs[-1].payload_json
    assert json.loads(msgs[-1].meta_json)["approval"] == "allowed-once"


async def test_rejecting_the_write_tool_sends_zero_http_writes(env):
    async def script(h):
        aid = await _wait_pending(env, h.run_id)
        await env["mgr"].resolve_approval(run_id=h.run_id, approval_id=aid, outcome="rejected")

    outcome, h = await _drive(env, _write_plan_upstream(), script)

    assert env["writes"] == [], "用户拒绝了，却还是发出了写请求"
    types = await _ev_types(env, h.run_id)
    assert "tool_started" not in types
    finished = (await _ev_data(env, h.run_id, "tool_finished"))[0]
    assert finished["started"] is False and finished["ok"] is False
    assert json.loads(finished["arguments"]) == json.loads(PLAN_ARGS)

    async with env["maker"]() as s:
        msgs = (
            await s.execute(
                select(Message).where(
                    Message.session_id == env["sid"], Message.role == "tool"
                )
            )
        ).scalars().all()
    assert msgs and json.loads(msgs[-1].meta_json)["approval"] == "rejected"
    assert outcome.status == "completed"


async def test_read_tool_runs_without_any_approval(env):
    """读工具（`math_drill_progress`）**不走审批**直接执行。"""
    upstream = _upstream(
        _tool_frames("call_p", "math_drill_progress", "{}"),
        _text_frames("你还在数学一。"),
    )

    outcome, h = await _drive(env, upstream)

    assert outcome.status == "completed"
    types = await _ev_types(env, h.run_id)
    assert "approval_requested" not in types
    assert "tool_started" in types
    assert env["writes"] == []

    async with env["maker"]() as s:
        msgs = (
            await s.execute(
                select(Message).where(
                    Message.session_id == env["sid"], Message.role == "tool"
                )
            )
        ).scalars().all()
    assert msgs and "研数进度" in msgs[-1].payload_json
    # 读工具的 meta 里**不该**有 approval 这个键（不是恒 null）
    assert "approval" not in json.loads(msgs[-1].meta_json)


# ============================================================
# ⑦ 系统提示单源：`/api/meta` 与真正发出去的那份是同一个
# ============================================================


async def test_meta_reports_the_length_of_the_active_system_prompt(state, tmp_path):
    """接上研数工具后，`/api/meta.system_prompt_chars` 必须跟着换。

    ContextMeter 的「系统提示词」那一段读的就是它。两处各写一份字面量的话，
    状态栏会报旧数字，而它看起来完全正常。
    """
    from coach.api import create_app
    from coach.main import configure_math_tools

    path = write_cred(tmp_path / "cred")
    configure_math_tools(state, environ={"MATH_DRILL_CRED_FILE": str(path)})

    app = create_app(state)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get("/api/meta")

    assert response.status_code == 200
    assert response.json()["system_prompt_chars"] == len(MATH_COACH_SYSTEM_PROMPT)


async def test_loop_sends_the_injected_system_prompt(env):
    """`LoopDeps.system_prompt` 真的进到上游请求体的第一条 system 消息里。"""
    bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return httpx.Response(200, content=_text_frames("好的"))

    outcome, _h = await _drive(env, handler)

    assert outcome.status == "completed"
    system = bodies[0]["messages"][0]
    assert system["role"] == "system"
    assert system["content"] == MATH_COACH_SYSTEM_PROMPT


# ============================================================
# 第 0 节尾项：`_query` 必须真的做 URL 编码
# ============================================================


async def test_qbank_list_encodes_special_chars_and_keeps_later_params():
    """章名里带 `& # + % 中文` 时，后面的参数必须一个都不丢、值也不许变形。

    手拼 `f"{key}={value}"` 的实测后果：`&` 把后面所有参数切走、`#` 之后整段
    变成 URL fragment 被丢弃 —— `practiceable=true&limit=20` 直接不见了，
    而服务端只当"没传"（于是 fail-closed 与默认值在静默中混过去）。
    """
    from urllib.parse import parse_qs

    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return _json({"items": [], "counts": {"matched": 0, "returned": 0}})

    nasty = "A&B #1 + 100% 概率论"
    client, http = _client(handler)
    try:
        await client.qbank_list(
            {"chapter": nasty, "practiceable": True, "limit": 20, "kid": "l1n1"}
        )
    finally:
        await http.aclose()

    request = seen[0]
    # 未编码的 `#` 会被 httpx 当成 fragment 起点，`&` 会切走参数 ——
    # 所以这条断言同时证明"URL 是活的"与"参数值等于原串"。
    query = parse_qs(request.url.query.decode(), keep_blank_values=True)
    assert query.get("chapter") == [nasty], f"章名被改坏了：{query.get('chapter')}"
    assert query.get("practiceable") == ["true"], f"practiceable 丢了：{query}"
    assert query.get("limit") == ["20"]
    assert query.get("kid") == ["l1n1"]
    assert "#" not in request.url.fragment, f"`#` 之后变成了 fragment：{request.url}"


async def test_qbank_stem_qid_with_plus_and_percent_is_encoded():
    """`qid` 里带 `+` / `%` 时同样要编码（题号来自语料 slug，不能假定干净）。"""
    from urllib.parse import parse_qs

    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return _json({"qid": "imp.x+1%2", "stem": "题面"})

    client, http = _client(handler)
    try:
        await client.qbank_stem("imp.x+1%2")
    finally:
        await http.aclose()

    query = parse_qs(seen[0].url.query.decode(), keep_blank_values=True)
    assert query.get("qid") == ["imp.x+1%2"], query
