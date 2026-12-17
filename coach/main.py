"""教练域的**独立**启动入口（`python -m coach.main`）。

上线形态在片 5 之后是"单进程"：`python -m bridge.api` 一个进程同时托
研数 HTTP 面与 `/coach-api/*`（进程内走 `bridge/coach_adapter.py`，
不经过本文件）。本文件保留下来是为了**离线 evals** 与**教练域单独调试**
（`--fake-upstream-body` 那段只在独立进程里用得上）。

⚠️ 与 `bridge/api.py` 的端口不要混跑同一个：两者都占 8770/8081 会撞。
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import os
import secrets
from typing import Any
from collections.abc import AsyncIterator, Callable, Mapping
from pathlib import Path
from contextlib import asynccontextmanager

import uvicorn
from sqlalchemy import select

import structlog

from coach.api import AppState, build_state, create_app
from coach.events import Event
from coach.auth import (
    COOKIE_NAME,
    AuthConfigError,
    check_auth_config,
    check_bind_safety,
    normalize_proxy_user,
    read_access_token,
    read_require_proxy_user,
)
from coach.logging_setup import configure_logging
from coach.static_web import mount_web_dist
from coach.model_info import probe_model_info, resolve_env_override
from coach.models import ACTIVE_STATUSES, TERMINAL_STATUSES, Run
from coach.run_manager import converge_run_txn, record_attempt_in


# 重启时，「**原状态** → 该怎么写这条 Attempt」。
#
# ⚠️⚠️ 这张表不能压成一行 `ok=False`。两种原状态的**证据强度根本不同**：
#
# | 原状态 | 磁盘上有什么 | 能说死的话 |
# |---|---|---|
# | `waiting_approval` | 连 `approval_resolved` 都没有 | 按写入顺序不变量，**确定未执行** |
# | `running` | 可能有 `tool_started` 没有 `tool_finished` | 只能说**结果未确认** |
#
# 把 `running` 也写成"未执行"就是**静默撒谎** —— 它会诱导用户重跑一个
# 可能已经产生了副作用（写了一半文件、发了一次请求）的操作。
# 反过来把 `waiting_approval` 写成"未确认"则是无谓地制造恐慌。
#
# `ok` 的三态正是为这件事存在的：`None` = 未确认。
_RECOVERY_ATTEMPT: dict[str, tuple[bool | None, str, str]] = {
    "waiting_approval": (
        False,
        "approval_voided_by_restart",
        "服务重启，待你审批的这次工具调用已作废，未执行",
    ),
    "running": (
        None,
        "server_restart",
        "服务重启，这一轮结果未确认",
    ),
}


async def recover_interrupted(state: AppState) -> int:
    """**崩溃恢复**：启动时把残留的活跃 Run 收敛成 interrupted。

    ## 为什么必须有这一步

    进程被 kill -9（或 OOM、或断电）之后，数据库里留下的
    `status='running'` 行是**幽灵行**：

      · 那个 Run 永远不会再有人推进它
      · 数据库的部分唯一索引认为它仍然活跃
      · **于是该会话永久无法创建新 Run** —— 一个崩溃能让会话瘫痪

    这不是理论风险：`Run` 表上那条 `uq_runs_one_active_per_session`
    正是为此存在，它拦得住并发，也就拦得住幽灵行。所以恢复必须做。

    ## 按**原状态**分流，不搞一刀切

    见 `_RECOVERY_ATTEMPT` 的表。这里必须先 `select` 出 `status` 再决定
    写什么 —— 旧实现把所有活跃态塞进一条 `UPDATE`，于是
    `waiting_approval` 和 `running` 在磁盘上长得一模一样。

    ## 为什么走 `converge_run_in`

    与 `RunManager.finish()` 共用**同一个**收敛原语，于是
    「`runs.status` 变终态 + `run_finished` 事件 + 作废残留审批」
    这三件事自动同事务、自动一致。这里**不再自己写常量**：
    手写第三遍的时候，前两处的任何修补都不会跟着过来。

    ## 为什么 Attempt 也在同一个事务里

    "收敛成了 interrupted" 和 "为什么变成 interrupted" 必须同生共死。
    分开提交时，若 attempt 写失败，磁盘上就留下一句"这个 Run 被中断了"
    而没有任何原因 —— 前端界面上就是一条没有说明的断线。

    ## ⚠️ 用 `Ctrl+C` / `SIGTERM` 测不到这个函数

    `lifespan` 会先跑 `shutdown_active_runs`：发取消信号 → 等
    `_SHUTDOWN_GRACE_SECONDS` → ③ 强制 `finish(..., 'interrupted',
    'server_shutdown')`。活跃 Run 在进程退出前就被收敛成终态了，
    重启后这里查到 **0 行** —— 你以为测了恢复，其实测的是优雅关闭。
    **要测恢复必须 `kill -9`。**
    """
    # 先把 (id, session_id, status) 全部读出来。只读 id 是不够的 ——
    # 分流需要原状态，写 attempt 需要 session_id。
    async with state.maker() as s:
        rows = (
            await s.execute(
                select(Run.id, Run.session_id, Run.status).where(
                    Run.status.in_(ACTIVE_STATUSES)
                )
            )
        ).all()
    if not rows:
        return 0

    def _attempt_writer(rid_: str, sid_: str, ok_: bool | None, category_: str, detail_: str):
        """造一个"在收敛事务里写 attempt"的回调。

        用闭包而不是 `functools.partial`：`record_attempt_in` 的第一个位置参数
        是 session（由 `converge_run_txn` 注入），其余参数的绑定方式写成显式
        关键字更不容易错位 —— 传错一格是静默写进另一条记录，不会报错。
        """

        async def _write(sess) -> None:  # noqa: ANN001
            await record_attempt_in(
                sess,
                rid_,
                sid_,
                # `turn` 明文定死 0：`Run` 与 `approvals` **都没有** turn 列，
                # 重启后内存已清空，库里根本没有这个数。0 是既有约定
                # （`RunManager.fail()` 对上游失败也写 0）。想精确到 step 的
                # 正确做法是给 `approvals` 加一列，不是在这里猜一个。
                turn=0,
                ok=ok_,
                category=category_,
                detail=detail_,
                interrupted=True,
            )

        return _write

    recovered = 0
    for rid, sid, original_status in rows:
        # `.get(...)` 兜底走 `running` 那一支：将来若新增一种活跃态而
        # 忘了在这张表里登记，**偏向"不撒谎"**（未确认 > 说死没执行）。
        ok, category, detail = _RECOVERY_ATTEMPT.get(
            original_status, _RECOVERY_ATTEMPT["running"]
        )
        changed, seq = False, None
        try:
            # 走 `converge_run_txn`：与 `finish()` 共用**同一个**收敛入口，
            # 于是 seq 撞车重试、终态事件、孤儿审批作废三件事自动一致。
            # 启动时游标是冷的（走 `SELECT MAX(seq)`）通常撞不到，但"通常"
            # 不是不变量 —— 恢复跑在 lifespan 里，而后台任务可能已经在写。
            changed, seq = await converge_run_txn(
                state.maker,
                state.log,
                rid,
                "interrupted",
                "server_restart",
                on_converged=_attempt_writer(rid, sid, ok, category, detail),
            )
        except Exception:  # noqa: BLE001 — 恢复期尽力而为，不因单条失败中断
            continue

        if not changed:
            # 另一个进程刚好正常收尾了（多 worker）。不是错误，跳过。
            continue
        recovered += 1
        assert seq is not None
        # 事务外广播。启动时通常还没有订阅者，但**订阅者可能是后连的**：
        # 它靠重放 run_events 拿到这条终态，所以事件落库才是关键，
        # 广播只是让"已经在听的那一个"不必等重连。
        with contextlib.suppress(Exception):
            state.bus.publish(
                Event(
                    type="run_finished",
                    data={"status": "interrupted", "reason": "server_restart"},
                    seq=seq,
                    run_id=rid,
                )
            )
    return recovered


# 关闭时给活跃 Run 的优雅收尾窗口（秒）。
#
# 太短：run_loop 来不及写 Attempt / 清 buffer / 发终态事件，用户下次打开
#       会看到一条"没有任何收尾"的记录。
# 太长：K8s/systemd 的终止宽限期通常是 10-30 秒，超时会被 SIGKILL，
#       反而更糟（连 CAS 都没做完）。
_SHUTDOWN_GRACE_SECONDS: float = 3.0
_SHUTDOWN_FORCE_SECONDS: float = 2.0


async def shutdown_active_runs(state: AppState) -> int:
    """**优雅关闭**：把当前进程里仍然活跃的 Run 收敛成 interrupted。

    与 `recover_interrupted` 的区别：
      · `recover_interrupted` 处理**上一个进程**留下的幽灵行（启动路径）
      · 这个函数处理**当前进程**自己的活跃 Run（关闭路径）

    两者都走 CAS（`WHERE status IN 活跃态`），不无条件覆盖 ——
    否则会把另一进程已完成的 `completed` 改成 `interrupted`。
    """
    ids = list(state.manager._active)  # noqa: SLF001
    if not ids:
        return 0

    # ⚠️⚠️ 这里**必须走 `manager.finish()`**，不能自己手写 SQL。
    #
    # 原来的实现干了一件很不该干的事：直接掏 `manager._active`、自己
    # `UPDATE runs`、再自己 `log.append("run_finished")` ——
    # **拆成两个事务**。而 `RunManager.finish()` 里明明白白写着：
    #
    #     runs.status 变终态 与 run_finished 事件**必须同一事务**。
    #     ... 于是客户端永远收不到 run_finished，它的流在 t3 就关了，
    #     而事件在 t4 才出现 —— 再也不会有人推给它。
    #
    # 也就是说：**我在 run_manager.py 里论证过的不变量，被 main.py
    # 用完全相同的方式打破了。** 那段论证当时是为了修一个真实的
    # flaky（15% 概率客户端收不到终态），修完之后关闭路径又把坑挖回来。
    #
    # 而且它还漏了三件事：
    #   · 不发 `CancelToken` —— 后台 run_loop 协程不知道要停
    #   · 不清 `ActiveRunBuffer` —— 残留半成品文本
    #   · 不调 `log.forget()` / `bus.forget()` —— 内存记账两边都漏
    #
    # ## ⚠️⚠️ 但只调 finish() 也不行（我第一版就是这么写的，还是错的）
    #
    # `finish()` **不调 `handle.token.cancel()`** —— 它只是把 Run 从
    # `_active` 里弹走、CAS 改状态。后台 `run_loop` 协程**完全不知道**，
    # 会继续往上游请求、继续写库，直到下一行 `http_client.aclose()`
    # 或 `engine.dispose()` 把它正在用的连接粗暴掀翻。
    #
    # 于是我在注释里批评老代码"不发 CancelToken"，然后新的实现
    # 同样不发 —— **自相矛盾**。
    #
    # 正确顺序是「先请它自己体面退出，超时再强制执行」：
    #   ① 对所有活跃 Run 发取消信号（协作式，run_loop 会自己写
    #      Attempt、清 buffer、调 finish、发终态事件）
    #   ② 给一个有限的优雅窗口等它们收尾
    #   ③ 超时还没结束的，强制 CAS 收敛 + cancel 掉残留 task
    changed = 0

    # ① 发取消信号，收集它们的 task
    tasks = []
    for rid in ids:
        try:
            await state.manager.cancel(rid, "server_shutdown")
        except Exception:  # noqa: BLE001 — 关闭期尽力而为
            pass
        handle = state.manager.handle(rid)
        if handle is not None and handle.task is not None and not handle.task.done():
            tasks.append(handle.task)

    # ② 有限窗口等它们自己收尾（run_loop 会走完整的收尾路径）
    if tasks:
        await asyncio.wait(tasks, timeout=_SHUTDOWN_GRACE_SECONDS)

    # ③ 还活着的强制收敛
    for rid in ids:
        try:
            if await asyncio.wait_for(
                state.manager.finish(rid, "interrupted", "server_shutdown"),
                timeout=_SHUTDOWN_FORCE_SECONDS,
            ):
                changed += 1
        except (TimeoutError, Exception):  # noqa: BLE001 — 关闭期尽力而为
            pass

    # ④ 协程还没停就硬砍（它们是 asyncio.Task，cancel 会投 CancelledError）
    for t in tasks:
        if not t.done():
            t.cancel()
    return changed


log = structlog.get_logger(__name__)


#: 研数服务默认地址（本地 dev 端口）。可用 `MATH_DRILL_BASE_URL` 覆盖。
DEFAULT_MATH_DRILL_BASE_URL: str = "http://127.0.0.1:8081"


def configure_math_tools(
    state: AppState, environ: Mapping[str, str] | None = None
) -> str | None:
    """按环境变量把研数 8 个工具接进 `state`。返回一句状态（无动作时 `None`）。

    ## 三条规则

    1. **没配 `MATH_DRILL_CRED_FILE` ⇒ 什么都不做**：不换 registry、不换系统提示。
       所以现有 400+ 条测试与没接研数的部署**零影响**。
    2. **配了但凭据不可用 ⇒ fail-closed 零注册**，只打一行 `[warn]`（**只含路径与
       权限，绝不含凭据内容**）。半配状态下注册工具只会让人以为"接上了"，
       然后在第一次调用时拿到 401。
    3. **凭据可用 ⇒ 重置 registry**：只留 8 个研数工具（`V2_ENABLE_DEBUG_TOOLS=1`
       时才额外挂 `echo`/`slow` 供本地调试），系统提示换成教练提示。
       `V2_ENABLE_PROBE=1` 的 `probe_write` 由 `main()` 在这之后另挂 ——
       顺序反了会被这次重置清掉。

    抽成接受 `environ` 的纯辅助，是为了让测试能注入环境变量而不动 `os.environ`
    （并发跑的测试互相踩环境变量是本项目反复批判的做法）。
    """
    env = environ if environ is not None else os.environ

    cred_file = (env.get("MATH_DRILL_CRED_FILE") or "").strip()
    if cred_file == "":
        return None

    from coach.math_tools import (
        MATH_COACH_SYSTEM_PROMPT,
        MathDrillClient,
        MathDrillCredentialError,
        read_math_drill_credential,
        register_math_tools,
    )
    from coach.sympy_tool import make_math_verify

    try:
        credential = read_math_drill_credential(cred_file)
    except MathDrillCredentialError as exc:
        # ⚠️ `exc` 里只有路径与八进制权限（见 read_math_drill_credential）。
        log.warning("math_tools.not_registered", reason=str(exc))
        return None

    base_url = (env.get("MATH_DRILL_BASE_URL") or "").strip() or DEFAULT_MATH_DRILL_BASE_URL

    import httpx as _httpx

    from coach.tools import ToolRegistry, default_registry

    # 独立客户端，**不共用** `state.http_client`：
    #   · 上游超时预算是分钟级，研数是 10 秒（connect 5 秒）；
    #   · `--fake-upstream-body` 会把 `state.http_client` 换成 MockTransport，
    #     共用的话研数请求会被那个假上游劫持。
    math_client = _httpx.AsyncClient(timeout=_httpx.Timeout(10.0, connect=5.0))
    state.extra_http_clients.append(math_client)

    registry = ToolRegistry()
    if env.get("V2_ENABLE_DEBUG_TOOLS") == "1":
        debug_registry = default_registry()
        for name in debug_registry.names():
            pair = debug_registry.get(name)
            if pair is not None:
                registry.register(pair[0], pair[1])

    register_math_tools(
        registry,
        MathDrillClient(
            base_url=base_url,
            credential=credential,
            client=math_client,
            timeout=10.0,
        ),
    )
    # `math_verify`（SymPy 隔离子进程）：**教练模式的第 9 个工具**。
    #
    # ⚠️ 它不需要研数凭据（自己在子进程里算），但**只在教练模式注册** ——
    #    没接研数时保持默认 registry（echo+slow），既有 400+ 条测试零影响。
    #    为什么跟着教练模式走：它是给"讲题"用的，裸 echo/slow 的默认形态
    #    没有题目语境，注册它只会让模型对没有数学上下文的问题也去验算。
    _verify_spec, _verify_impl = make_math_verify()
    registry.register(_verify_spec, _verify_impl)
    state.registry = registry
    state.system_prompt = MATH_COACH_SYSTEM_PROMPT
    return (
        f"[math] 已注册 {len(registry)} 个工具（含 math_verify），"
        f"服务地址 {base_url}，凭据文件 {cred_file}"
    )


def parse_approval_timeout(raw: str | None) -> float | None:
    """把 `V2_APPROVAL_TIMEOUT` 解析成秒数。`None` / 空串 ⇒ `None`（不超时）。

    ## 为什么非法值要**启动即退出**

    这个变量唯一的用途就是把"永远没人点批准"变成"可断言的失败"。
    它被写错时（`0.2s`、`0`、负数），静默忽略的后果是相关测试变成 **hang** ——
    而 hang 是最难归因的失败形态（S1 里就有一条变异表现为超时而不是断言失败）。

    抽成模块级纯函数，是因为它必须能被单测直接调：
    写错环境变量的后果（进程起不来）在端到端测试里很难断言得干净。
    """
    if raw is None or raw.strip() == "":
        return None
    try:
        seconds = float(raw)
    except ValueError:
        raise SystemExit(f"[fatal] V2_APPROVAL_TIMEOUT 不是数字：{raw!r}") from None
    if seconds <= 0:
        raise SystemExit(f"[fatal] V2_APPROVAL_TIMEOUT 必须为正数：{seconds}")
    return seconds


def _bearer_from_headers(headers: dict[str, str]) -> str | None:
    """从已装配的 `upstream_headers` 里取出 Bearer token。

    ⚠️ 不读 `os.environ` —— 因为 key 可能来自 `V2_API_KEY`，也可能来自
       别的注入路径（将来若有）。唯一权威是**真正会发给上游的那份 header**。
       从这里取，探测用的密钥必然和对话用的同一个，不会出现
       "对话能过、探测 401"这种半坏状态。

    ⚠️ 返回值只用于当次请求，**不进日志、不进 `/api/meta`**。
    """
    auth = headers.get("Authorization") or headers.get("authorization") or ""
    if auth.lower().startswith("bearer "):
        return auth[7:].strip() or None
    return None


def coach_lifespan(state: AppState) -> Callable[[Any], Any]:
    """教练的启动/关停（**独立进程与统一进程共用同一段**）。

    统一进程（`bridge/api.py`）把这段套在自己的 lifespan 里 —— 两处各写一份的后果是
    "崩溃恢复只在独立模式跑"这种只在一半路径上成立的修复。返回一个
    `asynccontextmanager` 工厂（`app.router.lifespan_context = coach_lifespan(state)`）。
    """

    @asynccontextmanager
    async def lifespan(_app) -> AsyncIterator[None]:
        n = await recover_interrupted(state)
        if n:
            log.info("recovery.converged_stale_runs", count=n, to_status="interrupted")

        # ---- 模型元信息探测 ----
        #
        # ⚠️ 放在 lifespan 而不是 `build_state()`：
        #    `build_state` 是 async，但它在测试里被广泛直接调用，
        #    在里面做网络探测会让**每个测试**都去打一次上游（或超时 8 秒）。
        #    探测是"服务启动"这件事的一部分，不是"建对象"的一部分。
        #
        # 探测失败不影响启动 —— 状态栏少一块，服务照跑。
        try:
            state.model_info = await probe_model_info(
                state.model,
                upstream_url=state.upstream_url,
                api_key=_bearer_from_headers(state.upstream_headers),
                # 网关额外要求的头（如 x-opencode-session）也要带上 ——
                # `/models` 和 `/chat/completions` 的鉴权要求通常一致，
                # 只带 Authorization 会得到 401，然后被误判成"上游没这个端点"。
                extra_headers={
                    k: v
                    for k, v in state.upstream_headers.items()
                    if k.lower() != "authorization"
                },
                env_override=resolve_env_override(),
            )
            log.info(
                "model_info.probed",
                model=state.model,
                context_window=state.model_info.context_window,
                source=state.model_info.source,
            )
        except Exception as e:  # noqa: BLE001 — 探测是尽力而为
            log.warning("model_info.probe_failed", error=type(e).__name__)

        yield
        # ---- 关闭 ----
        #
        # ⚠️ 这里曾经是**空的**：拿了 yield 就结束，关闭时什么清理都没做。
        #    后果一：进程优雅退出时，内存里活跃的 Run 在 DB 里仍是 running，
        #            单活索引继续挡着该会话（重启后 recover 能救，但
        #            当前进程活着的这段时间会话是锁死的）。
        #    后果二：`engine` 从不 dispose，aiosqlite 的
        #            `_connection_worker` 线程不退出。
        #
        #    ⚠️ 判据**不是** `engine.pool.checkedout() == 0` ——
        #    那条放 dispose 之后是恒真的（regress.sh 已钉耻辱柱）。
        #    要验的是"Run 状态被收敛"和"线程归零"这两件可观察的事。
        await shutdown_active_runs(state)
        # 共享 HTTP 客户端的关闭也在这里 —— 它是 AppState 级对象，
        # 生命周期与进程一致。放在 `create_run` 里关会打断其他 Run。
        if getattr(state, "http_client", None) is not None:
            with contextlib.suppress(Exception):
                await state.http_client.aclose()
        # 研数工具用的独立 client 也要还（它们与 http_client 生命周期同长）。
        for extra in getattr(state, "extra_http_clients", []):
            with contextlib.suppress(Exception):
                await extra.aclose()
        if state.engine is not None:
            await state.engine.dispose()

    return lifespan


def build_app(state: AppState, *, on_startup=None):
    """教练独立进程的 app（`create_app` + 上面那段 lifespan）。"""
    app = create_app(state)
    # 替换 create_app 里的 lifespan（那里只有一个 sync 的清理钩子）
    app.router.lifespan_context = coach_lifespan(state)
    return app



#: 上游默认（没配就是它 —— 真实上游会 401，这是刻意的：宁可见到 401 也不要猜一个地址）
DEFAULT_UPSTREAM_URL: str = "http://upstream.invalid/v1/chat/completions"
#: 模型名默认
DEFAULT_MODEL: str = "placeholder"


def apply_env_configuration(
    state: AppState,
    environ: Mapping[str, str] | None = None,
    *,
    upstream: str | None = None,
    model: str | None = None,
    register_probe: bool = True,
) -> None:
    """把 `V2_*` 环境变量接到 `state`（**独立进程与统一进程共用同一段**）。

    为什么抽出来：统一进程（`bridge/api.py`）要跑同一套环境变量语义 —— 上游地址、
    模型名、`V2_API_KEY` → Authorization、`V2_HEADER_*` 注入、探针开关、审批超时。
    各写一份的后果是"口味漂移"：改了一侧、另一侧静默保持旧行为。

    ⚠️ 调用顺序有约束：**探针注册必须在本函数之前跑过工具注册**（
    `configure_math_tools` 会重置 `state.registry`，顺序反了会把 `probe_write` 清掉）。
    所以 `register_probe=False` 留给"想自己控顺序"的调用方。
    """
    env = environ if environ is not None else os.environ
    state.upstream_url = upstream or env.get("V2_UPSTREAM_URL") or DEFAULT_UPSTREAM_URL
    state.model = model or env.get("V2_MODEL") or DEFAULT_MODEL

    # 凭据纪律：**只从环境变量取，不接受命令行参数**。
    # 命令行会进 shell history 和 `ps` 输出；环境变量至少不进历史。
    # 这里不打印、不记录它的任何内容 —— 只在缺失时给一句提示。
    _key = env.get("V2_API_KEY")
    if _key:
        state.upstream_headers = {
            **state.upstream_headers,
            "Authorization": f"Bearer {_key}",
        }
    else:
        log.warning("upstream.no_api_key", detail="真实上游大概率会返回 401")

    # ⚠️ 有些网关要求**会话标识**头才能路由（OpenCode Go 的 `x-opencode-session`
    #    就是：缺了会返回 400 MissingSessionID）。这不是"某个厂商的怪癖"，而是
    #    一类网关的常见需求（按会话做粘性路由/计费归属），所以做成通用能力：
    #    用 `V2_HEADER_<NAME>=<value|:generate>` 声明要注入的头。
    #    `:generate` 表示每次进程启动生成一个新值（一个进程 = 一个会话），
    #    值是随机 hex，不含任何凭据。
    for _env_key, _env_val in list(env.items()):
        if not _env_key.startswith("V2_HEADER_"):
            continue
        _name = _env_key[len("V2_HEADER_") :].lower().replace("_", "-")
        if _env_val == ":generate":
            _env_val = f"ses_{secrets.token_hex(16)}"
        state.upstream_headers = {**state.upstream_headers, _name: _env_val}
        log.info("upstream.header_injected", header=_name)

    if register_probe and env.get("V2_ENABLE_PROBE") == "1":
        from coach.probe_tools import make_probe_write

        _probe_spec, _probe_impl = make_probe_write()
        state.registry.register(_probe_spec, _probe_impl)
        log.info(
            "probe.registered",
            tool=_probe_spec.name,
            root=env.get("V2_PROBE_ROOT") or "未配置（每次调用都会 fail-closed）",
        )

    _timeout = parse_approval_timeout(env.get("V2_APPROVAL_TIMEOUT"))
    if _timeout is not None:
        state.loop_config.approval_timeout = _timeout
        log.info("approval.timeout_enabled", seconds=_timeout)


async def main() -> None:
    # ⚠️ **最早处**配置日志：之后的每一行（包括参数解析期的告警）都要用同一套链。
    configure_logging()
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8770)
    ap.add_argument("--db", default="coach.db")
    ap.add_argument(
        "--upstream",
        default=os.environ.get("V2_UPSTREAM_URL", DEFAULT_UPSTREAM_URL),
        help="上游 chat completions 地址",
    )
    ap.add_argument(
        "--fake-upstream-body",
        default=None,
        help="测试用：从文件读原始 SSE 字节当作上游回答",
    )
    ap.add_argument(
        "--model",
        default=os.environ.get("V2_MODEL", DEFAULT_MODEL),
        help="上游要求的模型名（也可用 V2_MODEL 环境变量）",
    )
    ap.add_argument(
        "--static-dir",
        default=os.environ.get("V2_STATIC_DIR") or None,
        help="把构建好的前端（含 index.html）挂到同一个进程上；不传则不挂",
    )
    ap.add_argument(
        "--trust-proxy-auth",
        action="store_true",
        help="声明认证由前置反代（Caddy + Authelia）负责 —— 允许非本机监听且不带内置口令",
    )
    ap.add_argument(
        "--require-proxy-user",
        default=None,
        help=(
            "要求前置反代注入的 Remote-User 必须等于这个用户名（也可用 "
            "V2_REQUIRE_PROXY_USER 环境变量，CLI 优先；空串按未设处理）。"
            "与 V2_ACCESS_TOKEN 互斥"
        ),
    )
    args = ap.parse_args()

    # ---- 访问口令 + 监听守门（**必须在起服务之前**）----
    #
    # ⚠️ 顺序是判据：先读口令（配置歧义/权限过宽在这里炸），再判监听地址
    #    （非本机 + 没口令 + 没信任反代 ⇒ 拒启）。两条都是 **fail-closed**：
    #    宁可起不来，也不要一个"能访问但没有门"的进程。
    try:
        access_token = read_access_token()
    except AuthConfigError as exc:
        # 只报配置问题本身（路径/八进制权限/歧义），不回显口令内容。
        raise SystemExit(f"访问口令配置有问题：{exc}") from None
    # ---- 反代用户身份闸（`--require-proxy-user` / `V2_REQUIRE_PROXY_USER`）----
    #
    # CLI 优先于环境变量；空串按未设处理（`normalize_proxy_user` 把 "" → None）。
    # 非法值（太长/含空白或控制字符）在这里就炸，不静默纠正。
    try:
        _cli_pu = normalize_proxy_user(args.require_proxy_user)
        require_proxy_user = _cli_pu if _cli_pu is not None else read_require_proxy_user()
        check_auth_config(access_token=access_token, require_proxy_user=require_proxy_user)
    except AuthConfigError as exc:
        raise SystemExit(f"鉴权配置有问题：{exc}") from None
    try:
        check_bind_safety(
            args.host,
            access_token=access_token,
            trust_proxy_auth=args.trust_proxy_auth,
            require_proxy_user=require_proxy_user,
        )
    except AuthConfigError as exc:
        raise SystemExit(str(exc)) from None

    state = await build_state(args.db)
    state.access_token = access_token
    state.require_proxy_user = require_proxy_user
    if access_token is not None:
        log.info("auth.enabled", cookie=COOKIE_NAME)
    elif require_proxy_user is not None:
        # 只记"要求哪个用户名" —— 它是用户名，不是凭据；日志里这个值本身无害。
        log.info(
            "auth.proxy_user_required",
            header="Remote-User",
            user=require_proxy_user,
        )
    elif args.trust_proxy_auth:
        log.info("auth.delegated_to_proxy", host=args.host)

    # ---- 研数工具（配了凭据才接）----
    #
    # ⚠️ 必须在探针段**之前**：`configure_math_tools` 在凭据有效时会**重置**
    #    `state.registry`，顺序反了会把刚挂上的 `probe_write` 清掉。
    _math_msg = configure_math_tools(state)
    if _math_msg is not None:
        log.info("math_tools.registered", detail=_math_msg)

    # 环境变量接线（上游/模型/密钥/额外头/探针/审批超时）—— **必须在工具注册之后**：
    # 工具注册会重置 `state.registry`，探针挂早了会被清掉。
    apply_env_configuration(state, upstream=args.upstream, model=args.model)

    # ⚠️ 测试专用：`--fake-upstream-body FILE` 让进程用一个**假的**上游
    #    回答（文件内容是原始 SSE 字节）。
    #
    #    为什么生产入口要带这个开关：SSE 的端到端验证必须在**真进程**里做
    #    （TestClient.stream 在 py3.14 上有偶发 teardown 竞态，见
    #    tests/coach/test_api.py 末节）。而真进程又需要可控的上游。
    #    这个开关只在显式传参时生效，默认行为不变。
    # ⚠️⚠️ 这里**不再**篡改 `httpx.AsyncClient.__init__`。
    #
    # 原来的做法是：把全局 `__init__` 换成一个塞 `MockTransport` 的版本。
    # 它能用，但代价是：
    #   ① 全局生效 —— 进程里任何一处 `httpx.AsyncClient(...)` 都被劫持，
    #      包括将来可能加的、与上游无关的 HTTP 调用；
    #   ② 不可撤销 —— 没有还原点，进程活多久就劫持多久；
    #   ③ 测试与生产走不同的构造路径 —— 于是"测试通过"不能说明
    #      "生产的按钮会创建一个普通 client"。
    #
    # 而我在 transport.py / tools.py 的注释里反复批判 v1 的
    # `loop.ask = fake` 那 40 处 monkey-patch。根因不是"当时图方便"，
    # 而是**没有注入口**：client 是在路由函数内部就地 `httpx.AsyncClient()` 造的。
    #
    # 现在 `AppState.http_client` 是显式注入口，测试传假 transport，
    # 生产传普通 client。构造路径完全一致，只是 transport 不同。
    import httpx as _httpx

    if args.fake_upstream_body:
        from pathlib import Path as _Path

        _fake_path = _Path(args.fake_upstream_body)

        def _fake_handler(request: _httpx.Request) -> _httpx.Response:
            # ⚠️ **每次请求重读文件**，不在启动时读一次。
            #    测试需要在同一个进程里换上游回答（先慢工具、后正常回答），
            #    启动时读死会让"换答案"静默无效 —— 表现是
            #    `_wait_for(..., "tool_started")` 一直 False，看起来像
            #    "Run 没进工具执行"，非常难查。
            return _httpx.Response(200, content=_fake_path.read_bytes())

        # 替换掉 build_state 建的默认 client —— **关掉旧的再换**，
        # 否则那个 client 的连接池永远没人回收。
        with contextlib.suppress(Exception):
            await state.http_client.aclose()
        state.http_client = _httpx.AsyncClient(
            transport=_httpx.MockTransport(_fake_handler), timeout=30.0
        )

    app = build_app(state)

    # ---- 静态托管（**必须在 build_app 之后**：它要排在所有 /api 路由后面）----
    if args.static_dir:
        mount_web_dist(app, Path(args.static_dir))
        log.info("static.mounted", dir=str(args.static_dir))

    # ⚠️ `log_config=None` + `access_log=False`：
    #    ① `log_config=None` 让 uvicorn **不去改** root logger 的 handler ——
    #       否则它会把 `configure_logging()` 装好的 JSON/Console 链顶掉，
    #       于是同一次启动里，前半段是 JSON、后半段是 uvicorn 的纯文本。
    #    ② `access_log=False` 关掉 uvicorn 自带的纯文本访问日志：我们的
    #       `RequestContextMiddleware` 已经记了带 `request_id` 的结构化版本，
    #       两份日志同一件事，且格式不同（grep 时永远漏一条）。
    cfg = uvicorn.Config(
        app, host=args.host, port=args.port, log_config=None, access_log=False
    )
    server = uvicorn.Server(cfg)
    await server.serve()


if __name__ == "__main__":
    import asyncio

    asyncio.run(main())


__all__ = [
    "DEFAULT_MATH_DRILL_BASE_URL",
    "configure_logging",
    "build_app",
    "configure_math_tools",
    "main",
    "parse_approval_timeout",
    "recover_interrupted",
    "TERMINAL_STATUSES",
]
