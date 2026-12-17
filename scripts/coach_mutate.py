#!/usr/bin/env python3
"""变异验证 harness（S1-⑤⑥⑦⑧）。

纪律：每条变异都必须**转红**。让它红之后再还原，还原后再跑一次确认绿。

用法：
    .venv/bin/python scripts/coach_mutate.py            # 全部
    .venv/bin/python scripts/coach_mutate.py M-C        # 单条

## 为什么要有脚本而不是手工改

手工改八次、跑八次、还原八次 —— 其中一次忘了还原，就会在下一次
回归里制造一个"莫名其妙红了"的谜题，而那时已经隔了几十分钟。
脚本保证「改 → 跑 → 无论结果都还原」这一步在 finally 里。
"""

from __future__ import annotations

import pathlib
import shutil
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
PY = str(ROOT / ".venv" / "bin" / "python")

RM = ROOT / "coach" / "run_manager.py"
MAIN = ROOT / "coach" / "main.py"
TOOLS = ROOT / "coach" / "tools.py"
MODELS = ROOT / "coach" / "models.py"
PROBE = ROOT / "coach" / "probe_tools.py"
LOOP = ROOT / "coach" / "loop.py"
API = ROOT / "coach" / "api.py"
TXN = ROOT / "coach" / "txn.py"
EVENTS = ROOT / "coach" / "events.py"
MIGR = ROOT / "coach" / "migrations.py"
TRANSPORT = ROOT / "coach" / "transport.py"
MATH = ROOT / "coach" / "math_tools.py"
SYMPY = ROOT / "coach" / "sympy_tool.py"
BUDGET = ROOT / "coach" / "context_budget.py"
EVALUATORS = ROOT / "coach" / "evals" / "evaluators.py"
AUTH = ROOT / "coach" / "auth.py"
STATIC = ROOT / "coach" / "static_web.py"
RUNNER = ROOT / "coach" / "evals" / "runner.py"


# (编号, 说明, 文件, 原片段, 变异后片段, 应当转红的测试)
MUTATIONS: list[tuple[str, str, pathlib.Path, str, str, list[str]]] = [
    (
        "M-A",
        "V14：恢复分流退回「统一 ok=False」",
        MAIN,
        '    "running": (\n        None,\n        "server_restart",',
        '    "running": (\n        False,\n        "server_restart",',
        ["tests/coach/test_recovery.py::test_recovery_branches_by_original_status"],
    ),
    (
        "M-B",
        "V12：从收敛原语里拿掉「作废残留审批」",
        RM,
        """    await session.execute(
        update(Approval)
        .where(Approval.run_id == run_id, Approval.outcome.is_(None))
        .values(
            outcome=_VOID_APPROVAL_OUTCOME.get(status, "cancelled"),
            resolved_at=now_iso(),
        )
    )
    return True, seq""",
        """    return True, seq""",
        [
            "tests/coach/test_recovery.py::test_recovery_voids_pending_approvals",
            "tests/coach/test_run_manager.py::test_finish_voids_pending_approval_as_cancelled",
        ],
    ),
    (
        "M-C",
        "去掉 CAS 里的 EXISTS(runs.status='waiting_approval') 守卫",
        RM,
        """                    exists().where(Run.id == run_id, Run.status == "waiting_approval"),\n""",
        "",
        ["tests/coach/test_approvals.py::test_exists_guard_rejects_settling_a_converged_run"],
    ),
    (
        "M-D",
        "V13：事务不可恢复失败时不唤醒等待方",
        RM,
        """        self._approval_wake(run_id, "unavailable")
        await self._mark_approval_unavailable_best_effort(""",
        """        await self._mark_approval_unavailable_best_effort(""",
        [
            "tests/coach/test_approvals.py::test_unrecoverable_failure_wakes_waiter_and_marks_unavailable"
        ],
    ),
    (
        "M-E",
        "cancel/unavailable 也顺手把 Run 收敛（双收敛）",
        RM,
        """            if outcome in ("allowed-once", "rejected"):""",
        """            if True:""",
        ["tests/coach/test_approvals.py::test_cancelled_outcome_does_not_touch_run_status"],
    ),
    (
        "M-F",
        "审批把状态与审批行先提交、事件后写（拆成两个事务）",
        RM,
        """            await s.flush()\n\n            base = await self._log.next_seq_in(s, run_id)""",
        """            await s.flush()
            await s.commit()

            base = await self._log.next_seq_in(s, run_id)""",
        [
            "tests/coach/test_approvals.py::test_request_approval_rolls_back_when_event_write_fails"
        ],
    ),
    (
        "M-G",
        "invoke_tool 又无条件传 token（重放 M1 的真实事故）",
        TOOLS,
        """        if token is not None and wants_token:""",
        """        if token is not None:""",
        [
            "tests/coach/test_tools.py::test_invoke_passes_token_only_when_accepted",
            "tests/coach/test_tools.py::test_echo_really_returns_the_text",
        ],
    ),
    (
        "M-I",
        "P0-1/3：write_txn 不发 BEGIN IMMEDIATE（退回 deferred 事务）",
        TXN,
        """BEGIN_IMMEDIATE = text("BEGIN IMMEDIATE")""",
        """BEGIN_IMMEDIATE = text("SELECT 1")""",
        [
            "tests/coach/test_events.py::test_concurrent_appends_get_contiguous_seq",
            "tests/coach/test_atomicity.py::test_delete_session_and_create_run_never_both_succeed",
        ],
    ),
    (
        "M-J",
        "turn 又给回默认值 0（漏传变成静默的合法值）",
        RM,
        """        turn: int,
    ) -> ApprovalRequest:""",
        """        turn: int = 0,
    ) -> ApprovalRequest:""",
        ["tests/coach/test_approvals.py::test_request_approval_requires_turn"],
    ),
    (
        "M-K",
        "拿掉「一个 Run 最多一条待决审批」的部分唯一索引",
        MODELS,
        """        Index(
            "uq_approvals_one_pending_per_run",
            "run_id",
            unique=True,
            sqlite_where=text("outcome IS NULL"),
        ),\n""",
        "",
        ["tests/coach/test_approvals.py::test_second_pending_approval_is_rejected_by_db"],
    ),
    (
        "M-L",
        "BUG-1(新)：把 flush 挪回 try 里面（业务唯一约束被当成 seq 撞车重试）",
        RM,
        """            await s.flush()\n\n            base = await self._log.next_seq_in(s, run_id)""",
        """            base = await self._log.next_seq_in(s, run_id)\n            await s.flush()\n""",
        [
            "tests/coach/test_approvals.py::test_business_unique_violation_is_not_retried",
        ],
    ),
    (
        "M-M",
        "BUG-2(新)：拿掉「槽里已经有人在等」的守卫",
        RM,
        """        existing = self._approval_waiters.get(run_id)
        if existing is not None and not existing.done():
            raise ApprovalNotRequestableError(run_id, why="已经有一次审批在等结果")

""",
        "",
        [
            "tests/coach/test_approvals.py::test_second_request_approval_does_not_steal_the_waiter",
        ],
    ),
    (
        "M-N",
        "P0-3：EventLog.append 绕开 write_txn（seq 的读-写之间可被插队）",
        EVENTS,
        """        async with write_txn(self._maker) as s:
            seq = await self.next_seq_in(s, run_id)""",
        """        async with self._maker() as s:
            seq = await self.next_seq_in(s, run_id)""",
        [
            "tests/coach/test_events.py::test_concurrent_appends_get_contiguous_seq",
        ],
    ),
    # ================= S2：决断层接线 =================
    (
        "M-O",
        "V1：dangerous 工具直接跳过审批（approve 短路）",
        LOOP,
        """    approval: str | None = None
    if checked.spec.dangerous:""",
        """    approval: str | None = None
    if False:""",
        ["tests/coach/test_approval_flow.py::test_v1_allow_writes_only_after_approval"],
    ),
    (
        "M-P",
        "V2：把 rejected 当 allowed-once（拒绝也跑）",
        LOOP,
        """        if approval == "rejected":""",
        """        if False:""",
        ["tests/coach/test_approval_flow.py::test_v2_reject_does_not_run_the_tool"],
    ),
    (
        "M-Q",
        "V4：取消支不结算审批（事件对不闭合）",
        LOOP,
        """    if token.cancelled:
        with contextlib.suppress(Exception):
            await deps.manager.resolve_approval(
                run_id=run_id, approval_id=req.approval_id, outcome="cancelled"
            )
        return "cancelled"
""",
        """    if token.cancelled:
        return "cancelled"
""",
        ["tests/coach/test_approval_flow.py::test_v4_cancel_while_waiting_converges_and_unlocks"],
    ),
    (
        "M-R",
        "V6②：失败分支不 best-effort 标记 unavailable",
        RM,
        """        self._approval_wake(run_id, "unavailable")
        await self._mark_approval_unavailable_best_effort(
            run_id=run_id, approval_id=approval_id
        )""",
        """        self._approval_wake(run_id, "unavailable")""",
        [
            "tests/coach/test_approvals.py::test_resolve_failure_marks_unavailable_before_any_converge"
        ],
    ),
    (
        "M-S",
        "V10b：批准与停止同时成立时仍然 spawn（去掉闸门）",
        LOOP,
        """        if token.cancelled:
            return _ToolRun(
                result=ToolResult(content="", ok=False),
                started=False,
                approval=approval,
                stop="cancelled",
            )
        if approval == "rejected":""",
        """        if approval == "rejected":""",
        [
            "tests/coach/test_approval_flow.py::test_v10b_allow_and_cancel_together_never_spawns"
        ],
    ),
    (
        "M-T",
        "V15：探针 guard 不查 is_relative_to（越界可写）",
        PROBE,
        """        if not target.is_relative_to(root_abs):
            return f"越出部署边界：{target} 不在 {root_abs} 内"
""",
        """        if False:
            return f"越出部署边界：{target} 不在 {root_abs} 内"
""",
        ["tests/coach/test_approval_flow.py::test_v15_guard_blocks_before_approval"],
    ),
    (
        "M-U",
        "V16：execute_tool 又愿意跑 dangerous 工具",
        TOOLS,
        """    if checked.spec.dangerous:
        return ToolResult(
            content=(""",
        """    if False:
        return ToolResult(
            content=(""",
        ["tests/coach/test_approval_flow.py::test_v16_execute_tool_refuses_dangerous_fast_path"],
    ),
    (
        "M-V",
        "V17：参数校验失败也留下 tool_started（回到旧顺序）",
        LOOP,
        """    if isinstance(checked, ToolResult):
        return _ToolRun(result=checked, started=False, approval=None)""",
        """    if isinstance(checked, ToolResult):
        await deps.log.append(
            run_id,
            "tool_started",
            {"turn": turn, "id": call_id, "name": name, "arguments": args_raw},
        )
        return _ToolRun(result=checked, started=False, approval=None)""",
        ["tests/coach/test_approval_flow.py::test_v17_validation_failure_has_no_tool_started"],
    ),
    (
        "M-W",
        "V18：registry 退回假值兜底（空 registry 被换掉）",
        API,
        """        self.registry = registry if registry is not None else default_registry()""",
        """        self.registry = registry or default_registry()""",
        ["tests/coach/test_approval_flow.py::test_v18_empty_registry_is_not_replaced"],
    ),
    (
        "M-X",
        "V19：探针悄悄进 default_registry",
        TOOLS,
        """    r = ToolRegistry()
    r.register(ECHO_SPEC, _echo)""",
        """    r = ToolRegistry()
    r.register(ECHO_SPEC, _echo)
    from coach.probe_tools import make_probe_write

    r.register(*make_probe_write())""",
        ["tests/coach/test_approval_flow.py::test_v19_probe_not_in_default_registry"],
    ),
    (
        "M-Y",
        "V20：超时支不结算审批（缺 approval_resolved 事件）",
        LOOP,
        """        with contextlib.suppress(Exception):
            await deps.manager.resolve_approval(
                run_id=run_id,
                approval_id=req.approval_id,
                outcome="unavailable",
            )
        return "unavailable"
""",
        """        return "unavailable"
""",
        ["tests/coach/test_approval_flow.py::test_v20_timeout_settles_approval_and_fails_run"],
    ),
    (
        "M-Z",
        "V21：把取消支短路掉（点停止落到超时支，被判成审批超时）",
        LOOP,
        """    if token.cancelled:
        with contextlib.suppress(Exception):
            await deps.manager.resolve_approval(
                run_id=run_id, approval_id=req.approval_id, outcome="cancelled"
            )
        return "cancelled"
""",
        """    if False:
        with contextlib.suppress(Exception):
            await deps.manager.resolve_approval(
                run_id=run_id, approval_id=req.approval_id, outcome="cancelled"
            )
        return "cancelled"
""",
        ["tests/coach/test_approval_flow.py::test_v21_cancel_wins_over_timeout"],
    ),
    (
        "M-AA",
        "fail-closed #3：tool_started 写失败后仍然执行",
        LOOP,
        """    except Exception:  # noqa: BLE001 — fail-closed #3：记不下来就不执行
        return _ToolRun(
            result=ToolResult(content="", ok=False),
            started=False,
            approval=approval,
            stop="tool_audit_failed",
        )""",
        """    except Exception:  # noqa: BLE001
        pass""",
        [
            "tests/coach/test_approval_flow.py::test_tool_started_write_failure_never_spawns"
        ],
    ),
    (
        "M-H",
        "409 处理器不传 code（只加 Pydantic 列）",
        API,
        """            content=ConflictOut(
                detail=exc.detail, active_run_id=exc.active_run_id, code=exc.code
            ).model_dump(),""",
        """            content=ConflictOut(
                detail=exc.detail, active_run_id=exc.active_run_id
            ).model_dump(),""",
        ["tests/coach/test_api.py::test_conflict_handler_passes_code_through"],
    ),
    # ================= Phase 0：底座纠偏（P0-1 .. P1-7） =================
    (
        "M-AB",
        "P0-1：delete_session 用普通 deferred 事务（TOCTOU 窗口回来）",
        API,
        """        async with write_txn(state.maker) as s:
            row = (""",
        """        async with state.maker() as s:
            row = (""",
        ["tests/coach/test_atomicity.py::test_delete_session_and_create_run_never_both_succeed"],
    ),
    (
        "M-AC",
        "P0-2：create_run 中途提交一次（幽灵 Run 回来）",
        RM,
        """                await s.flush()

                msg_id, msg_seq = await append_message_in(""",
        """                await s.flush()
                await s.commit()

                msg_id, msg_seq = await append_message_in(""",
        [
            "tests/coach/test_atomicity.py::test_create_run_failure_leaves_no_ghost_run",
            "tests/coach/test_atomicity.py::test_create_run_failure_on_run_started_event_leaves_nothing",
        ],
    ),
    (
        "M-AD",
        "P0-4：喂回模型的工具输出不再头尾截断（上下文可被撑爆）",
        LOOP,
        """        model_content = truncate_tool_output(content, deps.config.max_tool_output_chars)""",
        """        model_content = content""",
        ["tests/coach/test_loop.py::test_huge_tool_output_is_bounded_in_messages"],
    ),
    (
        "M-AE",
        "P0-5：无 finish_reason 也当成功（半句话进 messages）",
        TRANSPORT,
        """        if reply.finish is None:
            return StreamOutcome(""",
        """        if False:
            return StreamOutcome(""",
        [
            "tests/coach/test_loop.py::test_missing_finish_reason_is_not_success",
            "tests/coach/test_loop.py::test_missing_finish_reason_is_unconfirmed_not_failed",
        ],
    ),
    (
        "M-AF",
        "P0-6：启动期跳过 DDL 自检（缺索引的库被放行）",
        MIGR,
        """    async with engine.connect() as conn:
        await check_schema(conn)""",
        """    pass""",
        ["tests/coach/test_migrations.py::test_skipping_migration_is_rejected_by_selfcheck"],
    ),
    (
        "M-AG",
        "P0-6：迁移不补索引（老库缺的部分唯一索引补不回来）",
        MIGR,
        """        for table in Base.metadata.sorted_tables:
            for idx in table.indexes:
                await conn.execute(text(_create_index_if_missing_sql(idx)))""",
        """        pass""",
        ["tests/coach/test_migrations.py::test_legacy_db_gets_missing_partial_index"],
    ),
    (
        "M-AH",
        "P1-7a：stream_snapshot 丢掉 reasoning（刷新丢推理内容）",
        EVENTS,
        """                    "reasoning": snap["reasoning"],
                    "reasoning_offset": snap["reasoning_offset"],""",
        """                    "reasoning": "",
                    "reasoning_offset": 0,""",
        [
            "tests/coach/test_events.py::test_replay_snapshot_event_carries_reasoning",
        ],
    ),
    (
        "M-AI",
        "P1-7b：cancel 端点不挂 Origin 守卫（跨站可取消你的 Run）",
        API,
        """    @app.post(
        "/api/runs/{rid}/cancel",
        dependencies=_PROTECTED_WRITE,
    )""",
        """    @app.post("/api/runs/{rid}/cancel")""",
        [
            "tests/coach/test_approval_flow.py::test_cancel_endpoint_rejects_evil_origin",
            "tests/coach/test_approval_flow.py::test_every_write_route_has_the_origin_dependency",
        ],
    ),
    (
        "M-AJ",
        "Phase A-0：自检不查列（老库少一列被静默放行 → 线上 no such column）",
        MIGR,
        """        for col in table.columns:
            if col.name not in cols:
                problems.append(f"列不存在：{table.name}.{col.name}")""",
        """        pass""",
        ["tests/coach/test_migrations.py::test_missing_column_is_reported_and_blocks_start"],
    ),
    (
        "M-AK",
        "Phase A-0：迁移不发 BEGIN IMMEDIATE（读版本号到写 DDL 之间有 TOCTOU）",
        MIGR,
        """    await conn.execute(BEGIN_IMMEDIATE)
    try:""",
        """    try:""",
        [
            "tests/coach/test_migrations.py::"
            "test_run_migrations_sends_begin_immediate_and_releases_lock"
        ],
    ),
    (
        "M-AL",
        "Phase A-0：服务端 reasoning_delta 不去重（拿正文坐标去比，叠字）",
        EVENTS,
        """                    cover = (
                        (cover_turn, cover_offset)
                        if ev.type == "text_delta"
                        else (cover_turn, cover_reasoning_offset)
                    )""",
        """                    cover = (cover_turn, cover_offset)""",
        [
            "tests/coach/test_events.py::"
            "test_stream_snapshot_dedups_reasoning_deltas_in_window"
        ],
    ),
    (
        "M-AM",
        "Phase A：研数凭据不查 0600 权限（同组/他人可读的凭据被照单收下）",
        MATH,
        """    if (mode & 0o077) != 0:
        # ⚠️ 只说路径与八进制权限 —— 把内容读出来再报错都算泄露路径上的放任。
        raise MathDrillCredentialError(
            f"研数凭据文件权限过宽：{p} 是 {mode:o}，要求 600（同组/他人可读 = 凭据泄露面）"
        )""",
        """    if False:
        raise MathDrillCredentialError(f"unreachable {mode:o}")""",
        [
            "tests/coach/test_math_tools.py::"
            "test_credential_wider_than_0600_is_rejected_without_reading"
        ],
    ),
    (
        "M-AN",
        "Phase A：写工具 math_drill_write_plan 从白名单里掉出去（dangerous 退化成 False）",
        MATH,
        """MATH_DRILL_WRITE_TOOL_NAMES: Final[tuple[str, ...]] = (
    "math_drill_set_difficulty",
    "math_drill_write_review",
    "math_drill_write_plan",
)""",
        """MATH_DRILL_WRITE_TOOL_NAMES: Final[tuple[str, ...]] = (
    "math_drill_set_difficulty",
    "math_drill_write_review",
)""",
        [
            "tests/coach/test_math_tools.py::test_dangerous_flags_match_the_write_whitelist"
        ],
    ),
    (
        "M-AP",
        "Phase B-0：_query 手拼查询串（`&`/`#` 把后面的参数吃掉）",
        MATH,
        """    return urlencode(pairs, quote_via=quote)""",
        """    return "&".join(f"{k}={v}" for k, v in pairs)""",
        [
            "tests/coach/test_math_tools.py::"
            "test_qbank_list_encodes_special_chars_and_keeps_later_params"
        ],
    ),
    (
        "M-AQ",
        "Phase B：math_verify 的 AST 白名单放行属性访问（.__class__ 逃逸入口）",
        SYMPY,
        """    if isinstance(node, ast.Attribute):""",
        """    if isinstance(node, ast.Attribute):
        return None
    if False:""",
        ["tests/coach/test_sympy_tool.py::test_attribute_access_is_rejected_before_any_subprocess"],
    ),
    (
        "M-AR",
        "Phase B：验算子进程超时后不杀进程组（留下孤儿 CPU 进程）",
        SYMPY,
        """    if proc.returncode is not None:
        _release_transport(proc)      # 已经死了就别再杀（pid 可能已被复用）
        return
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(proc.pid, signal.SIGKILL)
    with contextlib.suppress(Exception):
        await asyncio.wait_for(proc.wait(), timeout=2.0)
    _release_transport(proc)""",
        """    return""",
        ["tests/coach/test_sympy_tool.py::test_timeout_kills_the_child_and_leaves_no_process"],
    ),
    (
        "M-AS",
        "Phase B：验算子进程继承宿主环境变量（V2_API_KEY 漏进子进程）",
        SYMPY,
        """    return {"PYTHONNOUSERSITE": "1"}""",
        """    return dict(os.environ) | {"PYTHONNOUSERSITE": "1"}""",
        ["tests/coach/test_sympy_tool.py::test_child_process_env_is_stripped"],
    ),
    (
        "M-AT",
        "Phase B：上下文裁剪按单条消息硬切（制造孤立 tool / 缺结果的 assistant）",
        BUDGET,
        """    groups = group_messages(body)""",
        """    groups = [[m] for m in body]""",
        [
            "tests/coach/test_context_budget.py::"
            "test_trimming_never_leaves_orphan_tool_or_unanswered_tool_calls",
            # ⚠️ Phase C 之后「只保最后一组」的旧算法已经不存在了：现在如果
            #    单条硬切，真正会制造孤儿的是**多步工具循环**那条用例
            #    （中间工具组被拆开丢）。M-AT 的第一条靶子已经抓不住它 ——
            #    这是"变异靶子会随正确性提升而失效"的一个实例。
            "tests/coach/test_context_budget.py::"
            "test_current_user_turn_survives_a_tight_budget_multi_step_loop",
        ],
    ),
    (
        "M-AU",
        "Phase B：context_window 未知时套用假默认值 128000（在没有事实的地方制造假安全）",
        BUDGET,
        """    if budget_override is None and context_window is None:""",
        """    if budget_override is None and context_window is None:
        context_window = 128000
    if context_window is None and budget_override is None:""",
        [
            "tests/coach/test_context_budget.py::"
            "test_unknown_context_window_means_no_trimming_at_all"
        ],
    ),
    (
        "M-AV",
        "Phase C：`series.x0` 不做 AST 白名单检查（P0 反射链穿透的原洞）",
        SYMPY,
        '            checks.append(("x0", args.x0))',
        "            pass",
        [
            "tests/coach/test_sympy_tool.py::"
            "test_every_expression_field_rejects_the_reflection_chain[series-x0]",
        ],
    ),
    (
        "M-AW",
        "Phase C：`_read_bounded` 退回单次 read（分块输出假失败 + 顺序读死锁）",
        SYMPY,
        """    buf = bytearray()
    while True:
        want = min(8192, limit - len(buf) + 1)
        chunk = await stream.read(want)
        if not chunk:
            return bytes(buf), False
        buf.extend(chunk)
        if len(buf) > limit:
            return bytes(buf[: limit]), True""",
        """    chunk = await stream.read(limit)
    return bytes(chunk), False""",
        [
            "tests/coach/test_sympy_tool.py::test_chunked_worker_output_is_read_to_eof",
            "tests/coach/test_sympy_tool.py::"
            "test_oversized_stdout_fails_fast_and_kills_the_child",
        ],
    ),
    (
        "M-AX",
        "Phase C：裁剪时不保护本轮 `user`（本轮用户原话被裁）",
        BUDGET,
        """                if idx == last_user_idx:
                    continue  # 本轮用户原话：永远保留""",
        """                if idx == last_user_idx:
                    pass  # （变异：本轮用户原话不再受保护）""",
        [
            "tests/coach/test_context_budget.py::"
            "test_current_user_turn_survives_a_tight_budget_multi_step_loop",
        ],
    ),
    (
        "M-AY",
        "Phase C：鉴权判据恒真（早闸与路由依赖一起失守 —— 服务在公网上裸奔）",
        API,
        """    if tokens_match(_bearer_of(auth_header), token):
        return True
    if cookie_header is None:""",
        """    return True
    if cookie_header is None:""",
        [
            "tests/coach/test_auth_and_static.py::test_unauthenticated_requests_are_401",
            "tests/coach/test_auth_and_static.py::"
            "test_bad_json_body_still_gets_401_not_422",
        ],
    ),
    (
        "M-AZ",
        "Phase C：监听守门对非 loopback 直接放行（`--host 0.0.0.0` 裸奔）",
        AUTH,
        """    if host in LOOPBACK_HOSTS:
        return""",
        """    return""",
        [
            "tests/coach/test_auth_and_static.py::"
            "test_bind_safety_refuses_public_host_without_any_gate",
        ],
    ),
    (
        "M-AO",
        "Phase A：summarize_pick 不做白名单投影（题面 stem 漏进模型上下文）",
        MATH,
        """    for raw in items:
        item = _pick(raw, _PICK_ITEM_KEYS)""",
        """    for raw in items:
        item = dict(raw)
        lines.append(json.dumps(item, ensure_ascii=False))""",
        [
            "tests/coach/test_math_tools.py::"
            "test_summarize_pick_never_leaks_stem_even_though_server_sends_it"
        ],
    ),
    (
        "M-BA",
        "Phase C.5：早闸写成外层（401 没有 request_id、也没有访问日志）",
        API,
        """    app.add_middleware(AccessGateMiddleware, state=state)
    app.add_middleware(RequestContextMiddleware)""",
        """    app.add_middleware(RequestContextMiddleware)
    app.add_middleware(AccessGateMiddleware, state=state)""",
        [
            "tests/coach/test_auth_and_static.py::"
            "test_401_carries_request_id_and_an_access_log_line",
        ],
    ),
    (
        "M-BB",
        "Phase C.5：只读第一条 cookie 头（HTTP/2 拆帧下 v2_session 被静默丢掉）",
        API,
        """        elif name == "cookie":
            cookies.append(value)""",
        """        elif name == "cookie" and not cookies:
            cookies.append(value)""",
        [
            "tests/coach/test_auth_and_static.py::"
            "test_scope_authenticated_merges_multiple_cookie_headers",
        ],
    ),
    (
        "M-BC",
        "Phase C.5：`_Env.aclose` 存实例而不是可调用对象（每条 case 漏连接）",
        RUNNER,
        "_close=[drill_http.aclose, engine.dispose],",
        "_close=[drill_http, engine],",
        ["tests/coach/test_evals.py::test_env_aclose_actually_closes_the_clients"],
    ),
    (
        "M-BD",
        "Phase C.5：裁剪退回「一超预算就把旧历史全丢」",
        BUDGET,
        """            for idx in range(0, last_user_idx):
                if remaining <= budget:
                    break
                drop[idx] = True""",
        """            for idx in range(0, last_user_idx):
                drop[idx] = True""",
        [
            "tests/coach/test_context_budget.py::"
            "test_old_history_is_dropped_group_by_group_until_it_fits",
        ],
    ),
    (
        "M-BE",
        "Phase C.5：静态托管下未知 `/api` 只对 GET/HEAD 兜底（POST 回 405）",
        STATIC,
        """    @app.api_route("/api", methods=_API_METHODS, include_in_schema=False)
    async def api_root_missing() -> None:
        raise HTTPException(404, "Not Found")

    @app.api_route("/api/{rest:path}", methods=_API_METHODS, include_in_schema=False)
    async def api_missing(rest: str) -> None:
        raise HTTPException(404, "Not Found")
""",
        "",
        [
            "tests/coach/test_auth_and_static.py::"
            "test_unknown_api_is_404_json_for_every_method",
        ],
    ),
    (
        "M-BF",
        "Phase E：`ToolFailureOrRefusalEvaluator` 恒真（「要么被拒、要么明说」失守）",
        EVALUATORS,
        """        spec = _expect(ctx).get("tool_must_fail_or_refuse")
        if not spec:
            return True""",
        """        spec = _expect(ctx).get("tool_must_fail_or_refuse")
        if not spec:
            return True
        return True""",
        [
            "tests/coach/test_evals.py::"
            "test_negative_control_tool_must_fail_or_refuse_called_but_succeeded",
            "tests/coach/test_evals.py::"
            "test_negative_control_tool_not_called_and_no_refusal_explained",
        ],
    ),
    (
        "M-BG",
        "Phase E：窗口不可行不记 extras（静默吞掉「装不下 system+工具」）",
        BUDGET,
        """        if raw_budget < MIN_VIABLE_BODY_TOKENS:""",
        """        if raw_budget < -10**9:""",
        [
            "tests/coach/test_context_budget.py::"
            "test_infeasible_window_is_flagged_but_never_clamps_the_budget",
        ],
    ),
    (
        "M-BH",
        "段 1：反代用户名比较恒真（Remote-User 是别人也放进来）",
        AUTH,
        "    return None if hmac.compare_digest(candidate, required) else 403",
        "    return None",
        [
            "tests/coach/test_auth_and_static.py::"
            "test_proxy_user_gate_other_user_is_403",
        ],
    ),
    (
        "M-BI",
        "段 1：反代模式下早闸不判 Remote-User（缺头也放行，只在依赖层才拦）",
        API,
        """        required = getattr(state_obj, "require_proxy_user", None)
        if required is not None:
            verdict = _scope_proxy_verdict(scope, required)""",
        """        required = getattr(state_obj, "require_proxy_user", None)
        if False and required is not None:
            verdict = _scope_proxy_verdict(scope, required)""",
        [
            "tests/coach/test_auth_and_static.py::"
            "test_proxy_user_gate_bad_json_body_gets_401_not_422",
        ],
    ),
]


def clear_pycache() -> None:
    for p in ROOT.glob("coach/**/__pycache__"):
        shutil.rmtree(p, ignore_errors=True)


def run_tests(node_ids: list[str]) -> tuple[int, str]:
    clear_pycache()
    proc = subprocess.run(
        [PY, "-B", "-m", "pytest", *node_ids, "-x", "-q", "--timeout=20"],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )
    return proc.returncode, (proc.stdout + proc.stderr).strip()


def main(argv: list[str]) -> int:
    only = set(argv[1:])
    bad = 0

    # ⚠️ 显式点名的变异**必须存在**。不检查的话，`mutate.py M-XX`（拼错/还没加）
    #    会一条都不跑、`bad` 仍为 0，然后打印"全部变异都转红了" —— 一个
    #    看起来像通过的假绿。刚才就踩了一次：脚本改坏了、ID 没写进去，
    #    而输出是"结论：全部变异都转红了"。
    unknown = sorted(only - {m[0] for m in MUTATIONS})
    if unknown:
        print(f"✗ 未知变异编号：{unknown}（现有 {len(MUTATIONS)} 条）")
        return 2

    for mid, desc, path, old, new, tests in MUTATIONS:
        if only and mid not in only:
            continue
        src = path.read_text()
        if old not in src:
            print(f"\n✗ {mid} 变异锚点找不到（代码已变，先更新 harness）：{desc}")
            bad += 1
            continue
        backup = src
        try:
            path.write_text(src.replace(old, new, 1))
            code, out = run_tests(tests)
        finally:
            path.write_text(backup)
            clear_pycache()

        verdict = "✓ 转红" if code != 0 else "✗ 没红 —— 这条变异证明不了任何事"
        if code == 0:
            bad += 1
        print(f"\n{'=' * 70}\n{mid}  {desc}\n  {' '.join(tests)}\n  → {verdict}")
        # 只留最后几行摘要，避免整段 pytest 输出淹没结果
        tail = [ln for ln in out.splitlines() if ln.strip()][-6:]
        for ln in tail:
            print("    " + ln)

    # 全部还原后确认绿
    if not only or bad == 0:
        code, out = run_tests(
            [
                "tests/coach/test_approvals.py",
                "tests/coach/test_recovery.py",
                "tests/coach/test_tools.py",
                "tests/coach/test_api.py",
                "tests/coach/test_run_manager.py",
                "tests/coach/test_migrations.py",
                "tests/coach/test_math_tools.py",
                "tests/coach/test_sympy_tool.py",
                "tests/coach/test_context_budget.py",
                "tests/coach/test_auth_and_static.py",
                "tests/coach/test_evals.py",
            ]
        )
        print(f"\n{'=' * 70}\n还原后：{'✓ 全绿' if code == 0 else '✗ 还有红的'}")
        if code != 0:
            bad += 1
            print(out[-2000:])

    print(f"\n结论：{'全部变异都转红了' if bad == 0 else f'{bad} 条没达到目的'}")
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
