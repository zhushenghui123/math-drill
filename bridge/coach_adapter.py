"""bridge/coach_adapter.py —— **进程内**研数适配器（片 5 的唯一合法桥）。

## 它替掉了什么

片 4 之前，教练侧调研数是**走 HTTP 回自己**：`coach/math_tools.py` 的
`MathDrillClient`（Bearer + `httpx`）打 `http://127.0.0.1:8081/api/*` 与 `/m/*`。
单进程合流之后这条回路是纯浪费：同一进程里既当服务端又当客户端，还要为它
维护一份 0600 的 agent 凭据文件（凭据轮换时两侧要同步）。

`InProcessMathDrillClient` 把同一批调用改成**直接调 `Bridge` / `Store` /
`registry.dispatch`**（`starlette.concurrency.run_in_threadpool` 把同步存储层
丢进线程池，不阻塞事件循环）。

## 与 `MathDrillClient` 的接口契约（九个方法，逐个同构）

    state() · kp() · attempts(days) · daily() · qbank_list(params) · qbank_stem(qid)
    set_difficulty(qid, difficulty, reason) · write_note(qid, kind, summary, reason, attempt_id)
    write_plan(items, rationale)

返回值形状**与 HTTP 端点逐字一致**（同一个 `Bridge` 生成的），失败一律
`MathDrillApiError`，且**写操作的 5xx/未知错误保持 `unconfirmed=True`**
（`math_tools._fail()` 据此给 `ToolResult(ok=None)` —— 三态不能塌成 False，
否则会诱导模型重试一次可能已经成功的写）。

## ⚠️ 结构性红线（两层，不是一层）

    with_answer = (identity == "browser")      ← HTTP 面：bridge/drill_routes.py 写死
    with_answer = False                        ← 本适配器：**硬编码**，没有参数可传

教练永远是 `identity="agent"`。`daily()` 打的是 `bridge.daily_questions(with_answer=False)`，
`qbank_stem` 也走 `modules/qbank/stem`（结构上就没有 answer/analysis 两个键）。
所以"agent 拿不到答案"这件事**不依赖调用方守规矩**：这个类的公开方法里
压根没有能把 `with_answer` 变成 True 的入口。

`tests/test_unified_server.py` 逐工具遍历返回体，断言零 `answer`/`analysis` 字段。
"""

from __future__ import annotations

import sqlite3
from typing import Any, Mapping, Sequence

from starlette.concurrency import run_in_threadpool

from bridge.service import Bridge, UserScopedStore
from coach.math_tools import MathDrillApiError

#: 教练写入研数的来源标记（与 `coach.math_tools.SOURCE_TAG` 同值 ——
#: 一眼能看出这条难度/复盘/题单是哪个入口写的）
try:                                  # pragma: no cover - 值只用于对齐报文
    from coach.math_tools import SOURCE_TAG as _SOURCE_TAG
except ImportError:                   # pragma: no cover
    _SOURCE_TAG = "agent-v2"


class InProcessMathDrillClient:
    """`MathDrillClient` 的进程内替身（同一套方法、同一套异常语义）。"""

    def __init__(self, bridge: Bridge, *, user: str = "owner") -> None:
        #: ⚠️ `user` 现在只是**兜底**（ADR-064）。多租户下每次工具调用都要按
        #: 「这一轮是谁发起的」切数据：`coach.run_context` 的 contextvar 在 Run
        #: 的协程里设好，工具走到这里现取（并发两个用户各有各的 context）。
        #: 取不到才回落到构造时的值 —— 那是单用户 / 测试 / 零配置的旧行为。
        self._bridge = bridge
        self._user = user or "owner"

    def _current_user(self) -> str:
        """这一轮的操作者（见 `coach/run_context.py`）。"""
        try:
            from coach.run_context import peek_user
        except Exception:                     # noqa: BLE001 —— 独立部署不该因此起不来
            return self._user
        return peek_user() or self._user

    # ---------------------------------------------------------------- 底层

    def _ctx(self) -> UserScopedStore:
        return UserScopedStore(self._bridge.store, self._current_user())

    def _rpc(self, key: str, rpc: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        """调一次模块 rpc（**与 HTTP 路由同一段语义**：`_user` 服务端覆写）。"""
        body = dict(payload)
        body["_user"] = self._current_user()
        out = self._bridge.registry.dispatch(key, rpc, body, ctx=self._ctx())
        return out if isinstance(out, dict) else {"result": out}

    async def _call(self, what: str, fn, *, write: bool = False) -> dict[str, Any]:
        """把同步存储层丢进线程池，并把异常翻成 `MathDrillApiError`。

        异常映射照抄 `MathDrillClient._send` 的**状态码语义**（不照抄它的文案，
        因为"连不上 127.0.0.1:8081"在进程内是假话）：
        `KeyError` → 404 · `ValueError` → 400 · `OperationalError` → 503/500 ·
        其余 → 500。**写操作的未确认语义必须保住**（`unconfirmed=write`）。
        """
        try:
            return await run_in_threadpool(fn)
        except MathDrillApiError:
            raise
        except KeyError as exc:                       # no_such_rpc / 未知模块
            raise MathDrillApiError(f"研数找不到这个对象（404）：{exc}") from None
        except ValueError as exc:                     # 模块用 ValueError 表示入参不合法
            raise MathDrillApiError(f"研数拒绝了入参（400）：{exc}") from None
        except sqlite3.OperationalError as exc:
            busy = "busy" in str(exc).lower() or "locked" in str(exc).lower()
            raise MathDrillApiError(
                f"研数{'忙' if busy else '出错'}（{503 if busy else 500}）：{exc}",
                unconfirmed=write,
            ) from None
        except Exception as exc:                      # noqa: BLE001 —— 兜底也要保持三态
            raise MathDrillApiError(
                f"研数内部错误：{type(exc).__name__}: {exc}", unconfirmed=write
            ) from None

    # ---------------------------------------------------------------- 读（六个）

    async def state(self) -> dict[str, Any]:
        user = self._current_user()          # 在提交线程池**之前**取（contextvar 不跨线程）
        return await self._call("state", lambda: self._bridge.store.get_blob(user))

    async def kp(self) -> dict[str, Any]:
        return await self._call(
            "kp", lambda: {"schemaVersion": 1, "items": self._bridge.store.list_kp()}
        )

    async def attempts(self, days: int = 30) -> dict[str, Any]:
        # 与 HTTP 端点的默认 `limit=200` 对齐（`/api/attempts` 的默认值）
        user = self._current_user()
        return await self._call(
            "attempts",
            lambda: self._bridge.attempts_summary(days=days, limit=200, user=user),
        )

    async def daily(self) -> dict[str, Any]:
        """当日题单 —— ★ `with_answer=False` **硬编码**（agent 身份，红线）。"""

        user = self._current_user()

        def _read() -> dict[str, Any]:
            bridge = self._bridge
            blob = bridge.store.get_blob(user)
            return {
                "server_version": blob["server_version"],
                "daily": blob["data"].get("daily"),
                "plan": bridge.daily_plan_meta(user=user),
                "questions": bridge.daily_questions(with_answer=False, user=user),
            }

        return await self._call("daily", _read)

    async def qbank_list(self, params: Mapping[str, Any] | None = None) -> dict[str, Any]:
        payload = {k: v for k, v in (params or {}).items() if v is not None and v != ""}
        return await self._call("qbank_list", lambda: self._rpc("modules/qbank", "list", payload))

    async def qbank_stem(self, qid: str) -> dict[str, Any]:
        return await self._call(
            "qbank_stem", lambda: self._rpc("modules/qbank", "stem", {"qid": qid})
        )

    # ---------------------------------------------------------------- 写（三个）

    async def set_difficulty(
        self, qid: str, difficulty: int, reason: str | None = None
    ) -> dict[str, Any]:
        # ⚠️ 角色闸（ADR-064）：难度是**所有人共用**的题库属性（`agent_difficulty`
        #    没有 user 列），所以只有管理员能改。普通用户（成员）走教练时**读**可以，
        #    写会被挡在这里 —— 挡在适配器而不是工具层：工具层只是 schema，
        #    换条路（脚本 / 别的客户端）就能绕。
        from coach.run_context import is_admin

        if not is_admin():
            raise MathDrillApiError(
                "只有管理员能改题库难度（403）：这个属性是所有人共用的，不属于个人设置。",
            )
        return await self._call(
            "set_difficulty",
            lambda: self._rpc("modules/qbank", "set_difficulty", {
                "qid": qid, "difficulty": difficulty, "reason": reason, "src": _SOURCE_TAG,
            }),
            write=True,
        )

    async def write_note(
        self,
        qid: str,
        kind: str,
        summary: str,
        reason: str | None = None,
        attempt_id: int | None = None,
    ) -> dict[str, Any]:
        return await self._call(
            "write_note",
            lambda: self._rpc("modules/coach", "note", {
                "qid": qid, "kind": kind, "summary": summary, "reason": reason,
                "attempt_id": attempt_id, "src": _SOURCE_TAG,
            }),
            write=True,
        )

    async def write_plan(
        self, items: Sequence[Mapping[str, Any]], rationale: str | None = None
    ) -> dict[str, Any]:
        return await self._call(
            "write_plan",
            lambda: self._rpc("modules/picker", "plan_write", {
                "items": [dict(it) for it in items], "rationale": rationale, "src": _SOURCE_TAG,
            }),
            write=True,
        )


def configure_coach_math_tools(state, bridge: Bridge, *, environ=None,
                               user: str = "owner") -> str:
    """把研数 8 个工具 + `math_verify` 挂到教练的 `state` 上（**进程内**版）。

    与 `coach/main.py:configure_math_tools` 的差别只有一处：那边要读 0600 的
    agent 凭据文件、建一个 `httpx` 客户端并 fail-closed 零注册；单进程里
    **不需要凭据**（同进程直调），所以这里不再有"配了但凭据不可用"这一档。

    其余逐条照抄：置空 registry → 按 `V2_ENABLE_DEBUG_TOOLS` 决定要不要带上
    echo/slow → 注册 8 个研数工具 → 注册 `math_verify`（教练第 9 个工具）→
    换系统提示词。
    """
    import os

    from coach.math_tools import MATH_COACH_SYSTEM_PROMPT, register_math_tools
    from coach.sympy_tool import make_math_verify
    from coach.tools import ToolRegistry, default_registry

    env = os.environ if environ is None else environ
    registry = ToolRegistry()
    if env.get("V2_ENABLE_DEBUG_TOOLS") == "1":
        debug_registry = default_registry()
        for name in debug_registry.names():
            pair = debug_registry.get(name)
            if pair is not None:
                registry.register(pair[0], pair[1])

    register_math_tools(registry, InProcessMathDrillClient(bridge, user=user))
    verify_spec, verify_impl = make_math_verify()
    registry.register(verify_spec, verify_impl)
    state.registry = registry
    state.system_prompt = MATH_COACH_SYSTEM_PROMPT
    return f"已注册 {len(registry)} 个工具（含 math_verify），走**进程内**适配器（无 HTTP 回路）"


__all__ = ["InProcessMathDrillClient", "configure_coach_math_tools"]
