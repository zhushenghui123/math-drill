"""AgentLoop：一次 Run 的主循环。

# 这个模块守的三条不变量

## 一、中断不得伪造工具结果

中断发生在工具**派发之前**时，那一轮里模型声明的 `tool_calls`
必须**整批丢弃**，不能留在历史里。

为什么这是硬约束：OpenAI/Anthropic 协议要求
`assistant(tool_calls)` 后面必须有配对的 `tool` 消息。留一个没有
结果的 `tool_call`，下一轮请求就是**非法结构**；要让它合法，只能
**编一个结果**出来 —— 那就是伪造。

DSH 的原话（`BlockAssembler.interruptedBlocks()` 的注释）：
"Tool calls are omitted because interruption precedes dispatch;
retaining one would require a fabricated result."

## 二、半个回答不进 messages

一轮里出现了失败/中断 → 整轮记进 `attempts`，**不进 `messages`**。
模型不该看到自己的失败尝试 —— 那会污染上下文，让它以为那些话
已经说出口了。

## 三、`finish` 缺失不等于正常结束

上游没给 `finish_reason` 就断流 → 这一轮是**不完整的**，
记为 `attempt`（ok=None，未确认）。不伪造 `'stop'`。

# 循环形状

    for turn in range(max_turns):
        检查取消 → 若取消：记录 interrupted attempt，收尾，返回
        请求上游（流式）
        若 ok is not True：记 attempt，收尾，返回
        若有 tool_calls：
            检查取消 → 若取消：**整批丢弃** tool_calls，记 attempt，收尾
            逐个派发（每个之间再检查取消，且已派发的必须拿到配对结果）
            把 assistant(tool_calls) + 各 tool 结果落 messages
            继续下一轮
        否则：
            把 assistant 文本落 messages，收尾为 completed，返回

**关键细节**：工具派发是"要么全丢、要么全给结果"的原子单元。
如果第一个工具跑完了、第二个还没跑就中断了，**能**保留吗？
不能 —— 保留一半仍然会让 `assistant(tool_calls)` 有两个 call 但
只有一个 tool 结果。所以派发阶段一旦中断，整批 `tool_calls`
连同已产生的部分结果一起转成 attempt，描述里说明"部分执行"。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from dataclasses import dataclass, field
from typing import Any

import httpx
import structlog
from sqlalchemy import select

from coach.events import ActiveRunBuffer, EventLog
from coach.models import Message
from coach.run_manager import ApprovalRequest, CancelToken, RunManager
from coach.tools import (
    ToolRegistry,
    ToolResult,
    hard_guard,
    invoke_tool,
    validate_tool_call,
)
from coach.context_budget import trim_request_messages
from coach.transport import AssembledReply, normalize_usage, stream_chat

log = structlog.get_logger(__name__)


#: M1 的系统提示（默认值）。
#:
#: ⚠️ 它必须定义在 `LoopDeps` **之前** —— 那个 dataclass 的字段默认值就是它
#:    （写成 `system_prompt: str = SYSTEM_PROMPT_TEXT`），定义在后会直接
#:    `NameError` 炸在 import 期。
#:    之前它躺在文件末尾 `_system_message` 旁边，只因为那时没人把它当默认值用。
SYSTEM_PROMPT_TEXT: str = "你是一个助手。需要时调用工具。回答用中文，简洁直接。"


@dataclass
class LoopConfig:
    max_turns: int = 8
    tool_timeout: float = 60.0
    # 单轮里模型最多声明多少个工具调用。防"声明 500 个"把进程拖死。
    max_tool_calls_per_turn: int = 12
    # 审批等待超时（秒）。**默认 None = 永不超时**（规划 §5.7 的裁决：
    # DSH 自己也没有超时，本地单用户交互下"我要去接杯水再点批准"的代价
    # 远低于"审批被误判成失败、整轮作废"）。
    #
    # 只有测试（防 hang）与将来的无人值守模式才设它。
    # 由 `main.py` 从 `V2_APPROVAL_TIMEOUT` 解析后写入。
    approval_timeout: float | None = None
    # 工具输出喂回模型 / 落库的字符上限（**头尾截断**，中间带省略标记）。
    # 见 `truncate_tool_output` 的 docstring：这是"上下文与库有界"的唯一闸门。
    # 16000 大约 4-8k token，够放一段长 JSON/一批筛选结果，又不至于把
    # 上下文窗口的预算吃掉一大块。测试里可以覆写成很小的值。
    max_tool_output_chars: int = 16000
    # 上下文预算的**显式覆盖**（token）。`None` = 用 `ModelInfo.context_window` 算。
    #
    # 为什么要有这个口子：测试要能用"很小的预算"确定性地触发裁剪，
    # 而不是去造一个 128000 token 的历史（那要跑几十秒）。
    # 生产不设它 —— 预算该来自模型元信息，不是拍脑袋的常数。
    context_budget_tokens: int | None = None


@dataclass
class LoopOutcome:
    status: str  # completed / cancelled / failed / interrupted
    reason: str
    turns: int = 0
    final_text: str = ""


@dataclass
class LoopDeps:
    """循环的依赖，全部从外面注入。

    ## 为什么不是一个 `self.xxx` 大杂烩

    v1 的 `ask()` 是纯函数，所以 450+ 条断言能直接测它。
    v2 是异步 + 有状态，纯函数不可能了；但"每条依赖都显式"
    达到了同样的可测性 —— 测试可以塞假 transport、假 registry，
    不需要 monkey-patch 任何全局。
    """

    manager: RunManager
    log: EventLog
    # ⚠️ 这里**没有** `bus`。原来有，但 loop 全文件 0 处使用 ——
    # 事件都是通过 `log.append()` / `log.emit_transient()` 走的，
    # 它们内部各自持有 bus。多注入一个不用的依赖会让测试多传一个参数
    # （test_loop.py 里有 11 处构造），并暗示"loop 会直接广播事件"这个
    # 假信号。删掉。
    buffer: ActiveRunBuffer
    registry: ToolRegistry
    client: httpx.AsyncClient
    url: str
    headers: dict[str, str] = field(default_factory=dict)
    config: LoopConfig = field(default_factory=LoopConfig)
    # 上游要求的模型名。默认值 `"placeholder"` 只为让测试不必关心它 ——
    # 真实运行必须通过 `V2_MODEL` 注入，否则上游会 400。
    #
    # ⚠️ 它原本硬编码在 payload 里，意味着**跑真上游时改不了一行**。
    #    M2 接入真实 sandbox 之前，这是唯一必须由环境提供的运行时参数。
    model: str = "placeholder"
    # 模型的上下文窗口与最大输出（来自 `ModelInfo`，由 `api.py` 注入）。
    #
    # ⚠️ `None` = **不知道**（不是 0）。此时 `context_budget` **不裁剪** ——
    #    猜一个 128000 去裁是在没有事实的地方制造假安全（见 context_budget 文档 ②）。
    context_window: int | None = None
    max_output: int | None = None
    # token 计数器注入口（测试用确定性计数器；生产传 `None` 用 tiktoken）。
    count_tokens: Any = None
    # 系统提示词。默认是 M1 的那句，接上研数工具时由 `AppState.system_prompt` 换成
    # 考研数学教练的提示（`math_tools.MATH_COACH_SYSTEM_PROMPT`）。
    #
    # ⚠️ 它必须能注入，不能直接读模块常量：否则"换提示"这件事只能改源码，
    #    而 `/api/meta` 报的长度与真正发出去的那份会有两份真值。
    system_prompt: str = SYSTEM_PROMPT_TEXT


async def load_history(manager: RunManager, session_id: str) -> list[dict[str, Any]]:
    """从数据库重建 messages（**服务端是真相**）。

    v1 的反面教材：浏览器每次把整份 history POST 回来，撞 64KB 上限，
    而且"历史是什么"取决于客户端的诚实程度。
    """
    async with manager._maker() as s:  # noqa: SLF001 — 同包内，接受
        rows = (
            await s.execute(
                select(Message).where(Message.session_id == session_id).order_by(Message.seq)
            )
        ).scalars().all()
    out = []
    for r in rows:
        try:
            out.append(json.loads(r.payload_json))
        except json.JSONDecodeError:
            # 坏行不该让整个会话打不开。跳过并留痕。
            out.append({"role": r.role, "content": "[历史记录损坏，已跳过]"})
    return out


async def run_loop(deps: LoopDeps, run_id: str, session_id: str, token: CancelToken) -> LoopOutcome:
    """跑完一次 Run。任何结局都返回 LoopOutcome，不抛异常（除 CancelledError）。

    ⚠️ 这里只用 `bound_contextvars` 包一层：一轮对话里发生的**所有**日志
    （上游请求、上下文裁剪、工具调用与审批、异常收敛）都要自动带上
    `run_id` / `session_id` —— 否则排障时只能靠时间戳去猜"这条日志属于哪一轮"，
    而并发跑多个 Run 时那根本猜不出来。

    用 `with`（而不是 bind_contextvars + finally clear）：`contextvars` 的
    恢复是 `with` 语义的一部分，异常退出也会还原 —— 手工 clear 很容易漏掉
    取消路径（`CancelledError`）。
    """
    with structlog.contextvars.bound_contextvars(run_id=run_id, session_id=session_id):
        return await _run_loop(deps, run_id, session_id, token)


async def _run_loop(
    deps: LoopDeps, run_id: str, session_id: str, token: CancelToken
) -> LoopOutcome:
    cfg = deps.config
    try:
        messages = await load_history(deps.manager, session_id)
        system = _system_message(deps.system_prompt)
        if system is not None:
            messages = [system, *messages]
        # 上一轮通知过的裁剪条数（同一条 notice 不每轮重复发 —— 那会刷屏）
        _last_dropped = 0

        for turn in range(1, cfg.max_turns + 1):
            # ---- 检查点 1：请求上游之前 ----
            if token.cancelled:
                return await _finish_interrupted(deps, run_id, session_id, turn, token.reason)

            await deps.log.append(run_id, "turn_started", {"turn": turn})
            deps.buffer.start_turn(run_id, turn)

            tools_schema = deps.registry.schemas()
            plan = trim_request_messages(
                messages,
                tools=tools_schema,
                context_window=deps.context_window,
                max_output=deps.max_output,
                budget_override=cfg.context_budget_tokens,
                count_tokens=deps.count_tokens,
            )
            if plan.trimmed:
                # ⚠️ 裁剪的是**这次请求的视图**，不是库 —— `messages` 表不动。
                #    日志里必须同时有"裁了多少"与"预算多少"，否则排障时
                #    只能看到"模型好像忘了前面对话"而查不到原因。
                log.info(
                    "context_trimmed",
                    run_id=run_id,
                    dropped_groups=plan.dropped_groups,
                    dropped_messages=plan.dropped_messages,
                    tokens_before=plan.tokens_before,
                    tokens_after=plan.tokens_after,
                    budget=plan.budget,
                )
                if plan.dropped_messages != _last_dropped:
                    _last_dropped = plan.dropped_messages
                    # 前端要能解释"为什么它记不起前几轮"。
                    deps.log.emit_transient(
                        run_id,
                        "notice",
                        {
                            "reason": "context_trimmed",
                            "detail": (
                                f"已按窗口预算裁剪较早的 {plan.dropped_messages} 条历史消息"
                                "（数据库原文未删，可在历史里查看）"
                            ),
                        },
                    )

            payload = {
                "model": deps.model,
                "messages": plan.messages,
                "tools": tools_schema,
                "stream": True,
                "stream_options": {"include_usage": True},
            }

            reply, fail_status, fail_reason = await _request_once(
                deps, run_id, session_id, turn, payload, token
            )
            if reply is None:
                # status 是**终态**（completed/cancelled/failed/interrupted），
                # reason 是**原因**（ReadTimeout / upstream_http_error / ...）。
                # ⚠️ 这两者不能混：我第一版把 category 当 status 返回，
                #    于是 `outcome.status == "ReadTimeout"` —— 一个不是终态的值。
                return LoopOutcome(status=fail_status, reason=fail_reason, turns=turn)

            # ---- 无工具调用：一轮完成 ----
            if not reply.has_tool_calls:
                committed = {"role": "assistant", "content": reply.text}
                step_meta = build_step_meta(reply, deps.model, step=turn)
                msg_id, msg_seq = await deps.manager.append_message_full(
                    session_id, committed, run_id=run_id, meta=step_meta
                )
                await deps.log.append(
                    run_id,
                    "message_committed",
                    {
                        "role": "assistant",
                        "turn": turn,
                        # ★ 带上落库后的消息本身，形状与 GET /messages 的
                        #   MessageOut 完全一致。
                        #
                        #   为什么必须带：客户端收到这个事件后要**在同一事务里**
                        #   清空当前轮的 draft 并按 seq upsert 进 history。
                        #   如果只给 role/turn，客户端只能回头再拉一次
                        #   /messages —— 那个网络往返期间下一轮的 text_delta
                        #   可能已经到达，于是界面闪一下（提交闪烁），
                        #   或者同一段文字出现两次（重影）。
                        "messages": [
                            {
                                "id": msg_id,
                                "seq": msg_seq,
                                "role": "assistant",
                                "run_id": run_id,
                                "payload": committed,
                                # 与落库的同名 meta 一致 —— 前端据此渲染
                                # 「本轮用量」，不必等下一次 /messages。
                                "meta": step_meta,
                            }
                        ],
                    },
                )
                deps.buffer.clear(run_id)
                await deps.manager.finish(run_id, "completed", "completed")
                return LoopOutcome(
                    status="completed", reason="completed", turns=turn, final_text=reply.text
                )

            # ---- 有工具调用 ----
            if len(reply.tool_calls) > cfg.max_tool_calls_per_turn:
                await deps.manager.fail(
                    run_id,
                    "too_many_tool_calls",
                    f"单轮声明了 {len(reply.tool_calls)} 个工具调用，上限 {cfg.max_tool_calls_per_turn}",
                )
                return LoopOutcome(status="failed", reason="too_many_tool_calls", turns=turn)

            # ⚠️ 检查点 2：**派发之前**必须再查一次取消。
            #    这正是「中断先于派发」那个时刻 —— 此刻 tool_calls 整批丢弃。
            if token.cancelled:
                return await _finish_interrupted(
                    deps, run_id, session_id, turn, token.reason, drop_tool_calls=True
                )

            dispatched = await _dispatch_tools(deps, run_id, turn, reply, token)

            if dispatched.stop == "cancelled":
                # 派发了但没跑完（或被取消/审批作废）：整批转 attempt，
                # **不进 messages**。理由见模块文档「关键细节」。
                return await _finish_interrupted(
                    deps,
                    run_id,
                    session_id,
                    turn,
                    token.reason,
                    partial_tools=len(dispatched.messages),
                    total_tools=len(reply.tool_calls),
                )

            if dispatched.stop is not None:
                # 两类审计失败（审批写不进去 / 工具启动写不进去）。
                #
                # ⚠️ 这里**不能**让异常冒到 `run_in_background`：那里写出的
                # reason 是 `"RuntimeError: ..."` 而不是一个可判定的类别，
                # 而且**不写 Attempt** —— 用户看到一条没有任何说明的断线。
                # `fail()` 会先写 attempt（可追溯），再由 `finish('failed')` 收敛。
                await deps.manager.fail(
                    run_id, dispatched.stop, _STOP_DETAIL[dispatched.stop]
                )
                return LoopOutcome(
                    status="failed", reason=dispatched.stop, turns=turn
                )

            tool_msgs, tool_metas = dispatched.messages, dispatched.metas

            # 完整的一轮：assistant(tool_calls) + 各 tool 结果**单事务**落库。
            #
            # ⚠️⚠️ 不能逐条 append_message —— 那是每批独立提交，
            # 进程在第一条和第二条之间被 SIGKILL 时，数据库里会**永久**
            # 留下一条悬空 `assistant(tool_calls)`，直接击穿 P0 不变量，
            # 而且跨重启依然存在。用 append_messages_atomic 保证
            # "要么全都有，要么全都没有"。
            batch = [reply.to_message(), *tool_msgs]
            # assistant 那条带 usage/timing（这一步的模型调用开销），
            # tools 每条带 `ok` + `duration_ms`（各工具自己的开销）。
            # 等长是硬要求（writer 里按 `metas[i-1]` 取）。
            assistant_meta = build_step_meta(reply, deps.model, step=turn)
            batch_metas: list[dict[str, Any] | None] = [assistant_meta, *tool_metas]
            # ⚠️ 等长是**硬保证**，不是约定 —— writer 里按 metas[i-1] 取。
            #    这里显式断言，比让 dict/list 索引错位更早暴露。
            if len(batch_metas) != len(batch):
                raise RuntimeError(
                    f"batch({len(batch)}) 与 metas({len(batch_metas)}) 不等长 —— "
                    "工具观测元数据会和消息错位"
                )
            rows = await deps.manager.append_messages_atomic_full(
                session_id, batch, run_id=run_id, metas=batch_metas
            )
            await deps.log.append(
                run_id,
                "message_committed",
                {
                    "role": "assistant",
                    "turn": turn,
                    "tool_results": len(tool_msgs),
                    "messages": [
                        {
                            "id": msg_id,
                            "seq": seq,
                            "role": str(payload.get("role", "assistant")),
                            "run_id": run_id,
                            "payload": payload,
                            # 与 GET /messages 的 MessageOut **同形** ——
                            # 客户端收到这个事件就能零往返地把 draft 转成
                            # history，且 dissolve 后不会丢 ok。
                            "meta": meta,
                        }
                        for (msg_id, seq), payload, meta in zip(
                            rows, batch, batch_metas, strict=True
                        )
                    ],
                },
            )
            # ⚠️⚠️ 工具轮提交后**必须立刻**清 buffer，不能等到下一轮
            #    `start_turn` 才覆盖。
            #
            #    我原先在测试注释里写过"Turn 1 提交 → Turn 2 请求之间是
            #    同步流程，没有 await 让客户端插进来"—— **那是错的**。
            #    从这里到 `start_turn(run_id, turn+1)` 之间有三处 await：
            #        ① log.append("message_committed")  已在上方完成
            #        ② load_history()                   ← 查库
            #        ③ log.append("turn_started")       ← 下一轮开头
            #    在这三个挂起点里刷新页面，客户端会**同时**收到
            #    `message_committed(turn=1)` 和 `stream_snapshot(turn=1)`——
            #    同一段文字既是历史消息又是"正在生成"，界面出重影。
            deps.buffer.clear(run_id)
            # ⚠️⚠️ 这里**不要**再 `load_history()` 全量重读一次。
            #
            # 原来写的是：
            #     messages = await load_history(deps.manager, session_id)
            # 也就是刚把 `batch` 写进库，下一行就把整个会话的所有消息
            # 重新查一遍、逐条 `json.loads` 一遍。
            #
            # 代价是 O(N²)：第 k 轮重读 k-1 轮的全部历史。长会话 + 大工具
            # 输出（`output_preview` 上限 4096 字符/次，但历史里存的是完整
            # 输出）下，这个开销会明显压过网络往返。
            #
            # 而 `batch` 就在手上 —— 它**就是**刚提交的那些 payload，
            # 内容和 `load_history` 会读到的完全一致（同一个事务写的）。
            # 直接 extend 是 O(len(batch))。
            #
            # ⚠️ 前提：`append_messages_atomic_full` 是**单事务**提交
            #    （它确实是），所以"写成功"等价于"库里已有这些行"，
            #    不存在"内存里有、库里没有"的偏差。
            messages = [*messages, *batch]

        # 轮数用尽
        await deps.manager.fail(run_id, "max_turns_exceeded", f"超过 {cfg.max_turns} 轮")
        return LoopOutcome(status="failed", reason="max_turns_exceeded", turns=cfg.max_turns)
    finally:
        # ⚠️ 结构化清理：无论从哪个出口离开（含将来新增的出口），
        #    ActiveRunBuffer 都不会残留半成品文本。
        #    原先只有「无工具完成」和「中断」两条路径各自 clear，
        #    而 max_turns_exceeded / too_many_tool_calls 直接 return ——
        #    run 已 failed，buffer 里还存着最后一轮的文本，
        #    `stream_snapshot` 会把它当活跃内容发出去。
        #
        #    用 finally 而不是补两处 clear：下一个加出口的人不会记得补。
        deps.buffer.clear(run_id)



# ============================================================
# 请求上游
# ============================================================


async def _request_once(
    deps: LoopDeps,
    run_id: str,
    session_id: str,
    turn: int,
    payload: dict[str, Any],
    token: CancelToken,
) -> tuple[AssembledReply | None, str]:
    """请求一次上游。返回 `(reply, terminal_status, reason)`。

    reply 为 None 表示这一轮失败了。三个返回值分得很清楚：

        terminal_status ∈ {cancelled, failed, interrupted}
        reason          = 机器可读的原因标签（ReadTimeout / upstream_http_error / ...）

    ⚠️ 三态 → 终态的映射：
        ok=False（确定失败）  → failed
        ok=None（未确认）     → interrupted
    这个映射不是装饰：`failed` 意味着"可以安全重试"，
    `interrupted` 意味着"重试可能重复"。
    """
    import asyncio

    # 取消与请求赛跑：取消先到就主动关掉这次请求。
    #
    # ⚠️ 这里用 wait_for + 一个"取消即完成"的任务，而不是 task.cancel() ——
    #    后者会劈在 httpx 内部，导致连接没有正常关闭。
    task = asyncio.create_task(
        stream_chat(
            deps.client,
            deps.url,
            payload,
            deps.headers,
            on_chunk=_make_chunk_handler(deps, run_id, turn),
        )
    )
    cancel_task = asyncio.create_task(token.wait())
    done, _pending = await asyncio.wait(
        {task, cancel_task}, return_when=asyncio.FIRST_COMPLETED
    )
    if cancel_task in done and not task.done():
        # ============================================================
        # ⚠️⚠️ 这是外审抓到的最严重的一段，改动前的原文是：
        #
        #     task.cancel()
        #     try:
        #         await task
        #     except asyncio.CancelledError: pass
        #     except Exception: pass
        #     return None, "cancelled", "user_cancelled"
        #
        # 三个致命问题：
        #
        # 1. **返回后什么都没做**。调用方 `run_loop` 看到 reply is None
        #    就直接 `return LoopOutcome(...)` —— 于是：
        #      · 不写 Attempt（数据库零审计记录）
        #      · 不 clear ActiveRunBuffer（半成品文本永久残留）
        #      · 不调 manager.finish（**status 永远卡在 'running'**）
        #    最后一条最致命：数据库的部分唯一索引会**永久锁死该会话**，
        #    用户从此无法在这个会话里发任何消息。
        #
        # 2. **硬编码 "user_cancelled"**，把 `token.reason` 丢了。
        #    进程关闭时的取消会被记成"用户取消"，事实就错了。
        #
        # 3. `except Exception: pass` 静默吞错 —— 与我自己上一行
        #    注释写的"其它异常要记账而不是静默"直接矛盾。
        #
        # 为什么 137 条测试全绿却没抓到：`test_loop.py` 用的是瞬时返回的
        # MockTransport，取消永远发生在 `slow` 工具阶段，**从未在
        # HTTP 流式读取中途触发过取消**。也就是说 M1 最核心的场景
        # ——"模型正在吐字时点停止"—— 覆盖率是 0。
        # ============================================================
        task.cancel()
        # await 被取消的任务，让它的 finally / 连接清理真正跑完。
        try:
            await task
        except asyncio.CancelledError:
            pass
        except Exception:  # noqa: BLE001
            # ⚠️ 这里**必须**继续往下走，不能因为清理异常就跳过收尾。
            #
            # 清理异常（httpx 关连接失败）说明连接可能没被正确释放，
            # 但它**不改变业务结论** —— 这一轮已经是被中断。
            # 如果在这里 raise，`manager.finish()` 就不会执行，
            # 于是又回到"status 卡在 running、会话被永久锁死"的老路。
            #
            # 所以：吞掉，但**不静默 —— 下面照常写 Attempt**，
            # attempt.detail 里带上这一轮的原因，事故可追溯。
            pass

        # ★ 真正的收尾：走和"派发前中断"同一条路径。
        #   复用 `_finish_interrupted` 而不是另写一遍，因为它的语义
        #   已经有测试守着（写 interrupted Attempt、清 buffer、finish）。
        outcome = await _finish_interrupted(
            deps, run_id, session_id, turn, token.reason
        )
        return None, outcome.status, outcome.reason

    # ⚠️⚠️ 必须 await 被取消的 cancel_task。
    #
    # 只 `cancel()` 不 `await` 的后果（我踩了，症状很不明显）：
    #   · 任务一直挂在"取消中"状态，直到事件循环关闭
    #   · 关闭时抛出 `RuntimeError: Event loop is closed` 到**线程**里，
    #     不是抛给测试 —— 于是 pytest 只报一条
    #     PytestUnhandledThreadExceptionWarning
    #   · 单跑每条测试看不到（时序不同），全量跑才出 4 处
    #
    # 这种"只在全量时出现的警告"最容易被当成噪音忽略。
    # `contextlib.suppress` 而不是裸 try：CancelledError 是预期结局。
    cancel_task.cancel()
    with contextlib.suppress(asyncio.CancelledError, Exception):
        await cancel_task

    result = task.result()
    if result.ok is True and result.reply is not None:
        return result.reply, "completed", "completed"

    # ---- 失败路径：三态决定怎么记 ----
    #
    # ok=False → 确定失败，可安全重试
    # ok=None  → 未确认，重试可能重复
    category = result.error_category or ("unconfirmed" if result.ok is None else "failed")
    await _record_attempt(
        deps,
        run_id,
        session_id,
        turn=turn,
        ok=result.ok,
        category=str(category),
        detail=str(result.error_detail or ""),
        interrupted=False,
    )
    terminal = "failed" if result.ok is False else "interrupted"
    await deps.manager.finish(run_id, terminal, str(category))
    return None, terminal, str(category)


def _make_chunk_handler(deps: LoopDeps, run_id: str, turn: int):
    """把 delta 推给订阅者，并累积到 buffer（刷新续播用）。"""

    def on_chunk(chunk) -> None:
        # ---- 思考过程（reasoning）----
        #
        # ⚠️ 必须**先于** `text` 处理，且**独立发送**：
        #   · 它是模型在首个正文 token 之前的内部推理，不是回答
        #   · 不进对话历史（不回传给模型），也不该被渲染成答案
        #   · 坐标与正文分开计数（见 ActiveRunBuffer.start_turn）
        #
        # 不发它的话，用户在"模型正在思考"的那几秒里只能看到光标闪，
        # 会以为界面卡住了 —— 这正是前端「正在思考」动画要消费的信号。
        if chunk.reasoning:
            r_offset = deps.buffer.append_reasoning(run_id, chunk.reasoning)
            if r_offset >= 0:
                deps.log.emit_transient(
                    run_id,
                    "reasoning_delta",
                    {"turn": turn, "delta": chunk.reasoning, "offset": r_offset},
                )

        if not chunk.text:
            return
        # ⚠️⚠️ `buffer.append()` 的返回值**必须**转发给 text_delta。
        #
        # 它返回这段文本结束后的字符偏移，是 `replay_then_live` 做
        # `(turn, offset)` 去重的唯一坐标。原代码把返回值丢了，
        # 于是 `text_delta` 只有 `{turn, delta}`、**没有 `offset`**，
        # 消费端读到 `ev.data.get("offset")` 恒为 None，
        # `isinstance(ev_off, int)` 恒为 False —— 那套去重在生产里
        # **一次都没跑过，是 100% 死代码**。
        #
        # 症状：流式过程中刷新页面，客户端同时拿到
        #   stream_snapshot(offset=4, "你好世界")
        #   text_delta(turn=1, "你好")   ← 没有 offset，无法判定重叠
        #   text_delta(turn=1, "世界")
        # 于是界面变成「你好世界你好世界」。
        #
        # ⚠️ 181 条测试全绿是因为 `test_events.py` 里全是**手工伪造的、
        #    带 offset 的** text_delta —— 从来没接过真实 loop。
        #    `test_loop.py::test_text_delta_carries_offset_from_real_loop`
        #    是补上的真链路测试。
        offset = deps.buffer.append(run_id, chunk.text)
        if offset < 0:
            # ⚠️ `ActiveRunBuffer.append()` 在**没有 start_turn** 时返回 -1。
            #
            # 那是防御性返回值，正常流程不可能出现（每轮开头都 start_turn）。
            # 但如果它真出现，把 -1 发出去比不发更坏：
            # 消费端的坐标比较 `(turn, -1) <= (cover_turn, cover_offset)`
            # 在 cover=(0,0) 时是 False —— 这条 delta 会被**放行**，
            # 于是客户端收到一段没有坐标、无法去重的文本。
            #
            # 宁可丢这一段（下次能收全），也不要给出去一个坏坐标。
            return
        deps.log.emit_transient(
            run_id,
            "text_delta",
            {"turn": turn, "delta": chunk.text, "offset": offset},
        )

    return on_chunk


# ============================================================
# 派发工具
# ============================================================


# 工具输出**预览**（SSE 里的 `output_preview`）的字符上限。
#
# 一个 `ls -R` 能吐几 MB。整段塞进 SSE 帧会让帧体、前端状态、
# 浏览器的文本节点一起膨胀，而且用户也读不完。
#
# ⚠️ 注意它的范围：只管 `tool_finished` 事件里的预览。**落库的 tool 消息
# 与喂回模型的上下文**由 `truncate_tool_output` + `max_tool_output_chars`
# 管（见下）。以前只有这一道，于是 SSE 短了、库里和上下文里还是全文 ——
# 那道截断是给人看的，不是给上下文用的。
_TOOL_PREVIEW_CHARS = 4096

# 头尾截断的省略标记（见 `truncate_tool_output`）。
_OMIT_MARKER = (
    "\n\n…[工具输出过长，已省略中间 {omitted} 字符"
    "（原文 {total} 字符，保留头部 {head} / 尾部 {tail}）]…\n\n"
)


def truncate_tool_output(text: str, limit: int) -> str:
    """把工具输出头尾截断到 `limit` 字符以内，中间放可读的省略标记。

    ## 为什么是**头尾**，不是只留头

    `v2-invariants.md` 的那条需求：只保留头部会丢掉报错（错误通常在末尾），
    只保留尾部会丢掉上下文（参数、命令、请求长什么样）。两头都要。

    ## 为什么这件事非做不可

    工具的返回会同时进三个地方：`tool_finished` 事件（已由预览截断管着）、
    `messages` 表、**下一轮送给上游的上下文**。后两个以前**完全没有上界** ——
    一次 `ls -R` 或者一个几百 KB 的 JSON 就能把库和上下文窗口一起撑爆，
    而且是渐进的：前几轮看起来没事，到某一轮上游直接 400（超上下文）。
    这是 `v2-invariants.md` 里"大工具输出必须头尾截断 + 有界"的落点。

    `limit` 是**最终字符串**的上限（含省略标记）。标记里的省略字符数是算出来的，
    不会出现"说省了 100 实际省了 50"。
    """
    if limit <= 0:
        raise ValueError(f"limit 必须是正整数，收到 {limit!r}")
    total = len(text)
    if total <= limit:
        return text

    head = tail = limit // 2
    while True:
        omitted = total - head - tail
        marker = _OMIT_MARKER.format(
            omitted=omitted, total=total, head=head, tail=tail
        )
        out = text[:head] + marker + (text[total - tail :] if tail else "")
        if len(out) <= limit:
            return out
        if head + tail <= 2:
            # 连省略标记都放不下（limit 极小）：只留标记，保证不超过上限。
            return marker[:limit]
        # 超了多少就两边各砍一半 —— 收敛，且不会把一个循环变量的语义
        # 悄悄改掉（每次迭代都从"当前 out 的真实长度"重新算）。
        shrink = (len(out) - limit) // 2 + 1
        head = max(0, head - shrink)
        tail = max(0, tail - shrink)


# 两类审计失败给用户看的一句话。键必须与 `DispatchOutcome.stop` 的取值一一对应。
_STOP_DETAIL: dict[str, str] = {
    "approval_unavailable": "审批审计写不进去，本次工具调用未执行",
    "tool_audit_failed": "无法记录工具启动，未执行（fail-closed）",
}


@dataclass(frozen=True, slots=True)
class DispatchOutcome:
    """一次工具派发的结局。

    ## 为什么不能继续用一个 `bool cancelled_mid`

    `cancelled` 要让 Run 以 `cancelled` 收敛（"你自己停的"），另外两个要让
    Run 以 `failed` 收敛（"系统坏了"）。压成一个 `True`，三条路只剩一条 ——
    而它们对用户的含义完全不同。
    """

    messages: list[dict[str, Any]]
    metas: list[dict[str, Any]]
    # None | "cancelled" | "approval_unavailable" | "tool_audit_failed"
    stop: str | None = None


@dataclass(frozen=True, slots=True)
class _ToolRun:
    """单个工具调用的结局（`_gate_and_invoke` 的返回值）。"""

    result: ToolResult
    started: bool
    approval: str | None
    duration_ms: int = 0
    stop: str | None = None


async def _await_approval(
    deps: LoopDeps, run_id: str, req: ApprovalRequest, token: CancelToken
) -> str:
    """等一次审批。返回 outcome —— **永远有返回值，不抛异常**。

    ## ⚠️⚠️ `task.done()` 一个人不足以判"超时了没有"

    `finally` 里会对没完成的 waiter 调 `cancel()` + `await`，而**被取消的任务
    `done()` 也是 `True`**。实测：

        t = asyncio.ensure_future(asyncio.sleep(10))
        t.cancel(); await t          # suppress CancelledError
        → done=True cancelled=True

    于是 `if timeout_task.done():` 这条判据有个致命后果：**只要配了
    `V2_APPROVAL_TIMEOUT`，用户一点"停止"，超时支就误命中** —— Run 被收敛成
    `failed / approval_unavailable`（"系统审批坏了"）而不是
    `cancelled / user_cancelled`（"你自己停的"）。所以必须排除 `cancelled()`。

    ## 三支的顺序也是判据

    ① 审批有结果 → ② 用户取消 → ③ 超时。用户**显式**停止优先于**兜底**超时。
    """
    cancel_task = asyncio.ensure_future(token.wait())
    timeout = deps.config.approval_timeout
    timeout_task = asyncio.ensure_future(asyncio.sleep(timeout)) if timeout else None
    waiters: list[Any] = [req.future, cancel_task]
    if timeout_task is not None:
        waiters.append(timeout_task)
    try:
        await asyncio.wait(waiters, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in (cancel_task, timeout_task):
            if task is None:
                continue
            task.cancel()  # 已完成的 task 上调 cancel() 是 no-op
            with contextlib.suppress(asyncio.CancelledError):
                await task

    # ① 审批有结果了（含事务失败 / `_post_converge` 唤醒的 `unavailable`）。
    #
    # 优先级最高：让 loop 拿到**真实结局**，再由闸门决定跑不跑。
    # `allowed-once` 且 token 已取消 ⇒ 闸门拦住 **不 spawn**（这就是 V10b）。
    if req.future.done() and not req.future.cancelled():
        return req.future.result()

    # ② 用户点了停止。
    #
    # 这一句**不是可选优化**：`converge_run_in` 收敛 Run 时对残留审批只做一条
    # `UPDATE approvals`（`run_manager.py:242-251`），**它不写
    # `approval_resolved` 事件**。少了下面这一句，`run_events` 里就留下一个
    # 只有 `approval_requested`、没有配对 `approval_resolved` 的缺口：
    #   · 审计对不齐（规划 §9 要求 approval_* 成对落在开着的 Run 内）；
    #   · S3 的 `pendingApprovals` 靠重放这两条事件配对重建，缺口会画出一张
    #     点下去必然 409 的僵尸卡片。
    # 结算失败也不许影响返回值 —— 收敛与残留清理由既有机制兜底。
    if token.cancelled:
        with contextlib.suppress(Exception):
            await deps.manager.resolve_approval(
                run_id=run_id, approval_id=req.approval_id, outcome="cancelled"
            )
        return "cancelled"

    # ③ 超时（默认不挂这一支；只有测试与无人值守模式才开）
    #
    # ## 这里为什么**不再**加 `and not timeout_task.cancelled()`
    #
    # 我第一版加了它，理由是"`cancel()` 之后 `done()` 也是 True"。那个事实没错，
    # 但加了之后这条条件**永远为假**：能被取消的 `timeout_task` 只有在
    # `finally` 里才会被取消，而那时候典型情况是支②已经先返回了（用户取消）
    # 或支①已经先返回了（审批有结果）。也就是说它是一句**不可达的条件**，
    # 而"不可达的条件"和"没有条件"在评审眼里长得一模一样，却会让下一个人
    # 以为"这里有防护"。
    #
    # **真正的防护是顺序**：取消支在超时支之前。用户显式停止优先于兜底超时。
    # 这条顺序由 `test_v21_cancel_wins_over_timeout` + 变异 M-Z（把取消支短路掉，
    # 于是取消路径落到这里被判成"超时"）钉住。
    if timeout_task is not None and timeout_task.done():
        with contextlib.suppress(Exception):
            await deps.manager.resolve_approval(
                run_id=run_id,
                approval_id=req.approval_id,
                outcome="unavailable",
            )
        return "unavailable"

    # 兜底：正常路径不可达（`asyncio.wait` 至少完成一支，三支上面都判过了）。
    #
    # 但**不要**把它写成 `return "cancelled"` 把"我以为到不了"掩盖掉 ——
    # 它可达的唯一方式就是上面三支判漏了（比如有人把取消支短路掉），
    # 那时应该炸出来而不是猜一个结局。
    raise AssertionError("_await_approval 走到了不可达分支 —— 三支判定有漏")


async def _gate_and_invoke(
    deps: LoopDeps,
    run_id: str,
    turn: int,
    call_id: str,
    name: str,
    args_raw: str,
    token: CancelToken,
) -> _ToolRun:
    """校验 → 硬护栏 → 审批 → `tool_started` → 执行。

    顺序不是风格：**越严重的后果越靠后** ——
    校验（模型能自修）→ 边界（修不了）→ 审批（要人）→ 执行（不可逆）。
    """
    # ① 校验。失败 ⇒ **不进审批、不发 tool_started**。
    #
    # 为什么失败也不许发 `tool_started`：崩溃判定表的唯一依据就是它
    # （有 started 无 finished ⇒ "可能已执行，请检查副作用"）。
    # 一次 JSON 写错的调用若留下 `tool_started`，恢复时会让人去翻一个
    # 从没被碰过的文件 —— 那是对输入错误的误报。
    checked = validate_tool_call(deps.registry, name, args_raw)
    if isinstance(checked, ToolResult):
        return _ToolRun(result=checked, started=False, approval=None)

    # ② 硬护栏：越出部署边界 ⇒ 批准也救不回来，所以**连审批都不发起**。
    deny = hard_guard(checked)
    if deny is not None:
        return _ToolRun(
            result=ToolResult(content=f"拒绝执行 {name}：{deny}", ok=False),
            started=False,
            approval=None,
        )

    # ③ 审批：只有 dangerous 才问
    approval: str | None = None
    if checked.spec.dangerous:
        try:
            req = await deps.manager.request_approval(
                run_id=run_id,
                call_id=call_id,
                tool_name=name,
                args_json=args_raw,
                # `reason` 是给人看的一句话。本片统一用 spec.description ——
                # 动态摘要（把参数压成一句）要给 ToolSpec 加 formatter，
                # 那是 M2-2 的事，这里不留占位。
                reason=checked.spec.description,
                turn=turn,
            )
        except Exception:  # noqa: BLE001 — fail-closed #1：审计写不进去就不执行
            # ⚠️ 必须捕获**任意** Exception，不只是 ApprovalNotRequestableError：
            # V6① 注入的是事件写失败，抛出来的是 RuntimeError / 数据库异常。
            # 不接住它就会逃到 `run_in_background`，那里写出的 reason 是
            # `"RuntimeError: ..."` 而不是可判定的 `approval_unavailable`，
            # 而且**不写 Attempt** —— 用户看到一条没有任何说明的断线。
            return _ToolRun(
                result=ToolResult(content="", ok=False),
                started=False,
                approval=None,
                stop="approval_unavailable",
            )

        approval = await _await_approval(deps, run_id, req, token)
        if approval == "cancelled":
            return _ToolRun(
                result=ToolResult(content="", ok=False),
                started=False,
                approval=approval,
                stop="cancelled",
            )
        if approval == "unavailable":
            return _ToolRun(
                result=ToolResult(content="", ok=False),
                started=False,
                approval=approval,
                stop="approval_unavailable",
            )
        # ⚠️⚠️ V10b 的闸门：**批准与停止同时成立时不许跑**。
        #
        # `token.cancelled` 是独立信号，可能与审批结果交错。用户点停止的同时
        # 点了批准，若只看 outcome，就会出现"Run 已经取消、工具却还在跑"
        # —— 磁盘上留一个取消了却发生了的副作用。
        if token.cancelled:
            return _ToolRun(
                result=ToolResult(content="", ok=False),
                started=False,
                approval=approval,
                stop="cancelled",
            )
        if approval == "rejected":
            # 拒绝是**用户的回答**，不是取消：Run 继续本 step，模型换个办法。
            return _ToolRun(
                result=ToolResult(
                    content=(
                        f"用户拒绝执行 {name}。不要重试这个调用；"
                        "换一种方式，或先向用户说明为什么需要它。"
                    ),
                    ok=False,
                ),
                started=False,
                approval=approval,
            )
        # 只剩 allowed-once，往下走

    # ④ `tool_started` **必须在 spawn 之前**（write-ahead）。
    #
    # SQLite commit 与 fork/exec 之间没有跨系统原子事务，窗口消不掉，
    # 只能选"最坏情况偏向哪边"：记了但没跑 ⇒ 假"未确认"（保守，让人去查）；
    # 跑了但没记 ⇒ 假"确定未执行"（**会诱导重复执行**，直接击穿 fail-closed）。
    try:
        await deps.log.append(
            run_id,
            "tool_started",
            {
                "turn": turn,
                "id": call_id,
                "name": name,
                # 原样字符串，不解析成对象 —— 与持久化 messages 里的
                # OpenAI `arguments: string` 同形，前端只需一处理解方式。
                "arguments": args_raw,
            },
        )
    except Exception:  # noqa: BLE001 — fail-closed #3：记不下来就不执行
        return _ToolRun(
            result=ToolResult(content="", ok=False),
            started=False,
            approval=approval,
            stop="tool_audit_failed",
        )

    t0 = time.monotonic()
    res = await invoke_tool(checked, token=token, timeout=deps.config.tool_timeout)
    return _ToolRun(
        result=res,
        started=True,
        approval=approval,
        duration_ms=int((time.monotonic() - t0) * 1000),
    )


async def _dispatch_tools(
    deps: LoopDeps,
    run_id: str,
    turn: int,
    reply: AssembledReply,
    token: CancelToken,
) -> DispatchOutcome:
    """逐个派发工具。

    ⚠️ 中途取消时，调用方必须把**整批**（含已完成的）转 attempt。
    只保留已完成的那部分会让 `assistant(tool_calls)` 有 N 个 call
    但只有 M 个 tool 结果 —— 非法结构。
    """
    out: list[dict[str, Any]] = []
    # 与 `out` **等长一一对应**的观测元数据。
    #
    # ⚠️ `ok` 不能塞进 `out` 里 —— 那是发给上游的 OpenAI tool 消息，
    #    多一个字段就会被上游当非法输入（`role/tool_call_id/content`
    #    之外的东西它不认）。所以走独立的 `meta_json` 列。
    metas: list[dict[str, Any]] = []

    for tc in reply.tool_calls:
        # 每个工具之间都是一个取消检查点。
        # 第一个之前也查 —— 但调用方已经查过了，这里查的是"后面的"。
        if token.cancelled:
            return DispatchOutcome(out, metas, "cancelled")

        call_id = tc.get("id") or ""
        fn = tc.get("function") or {}
        name = fn.get("name") or ""
        args_raw = fn.get("arguments") or ""

        run = await _gate_and_invoke(
            deps, run_id, turn, call_id, name, args_raw, token
        )
        if run.stop is not None:
            return DispatchOutcome(out, metas, run.stop)

        content = str(run.result.content or "")
        await deps.log.append(
            run_id,
            "tool_finished",
            {
                "turn": turn,
                "id": call_id,
                "name": name,
                # `arguments` 与 `tool_started` 同名同形，**恒带**。
                # 校验失败与硬护栏拦截这两条路径**连 `approval_requested`
                # 都没有**，前端没有任何别的来源能拿到参数 ——
                # S3 要"找不到 draft 条目就追加一条"就得靠它。
                "arguments": args_raw,
                # 有没有真的进过执行。没有前置 `tool_started` 时前端靠它
                # 区分"从未开始"与"事件丢了"，重连（从中间开始）时也不会推断错。
                "started": run.started,
                "ok": run.result.ok,
                "output_preview": content[:_TOOL_PREVIEW_CHARS],
                # 真全长：前端靠它显示「还有 N 字未展示」。
                # 如果这里也填截断后的长度，前端就没法知道自己漏了多少。
                "output_len": len(content),
                # 注意这把尺子只管**预览**（前端显示"前 N / 共 M 字符"）。
                # 喂回模型那一份的截断是另一刀，见下面 `model_output_truncated`。
                "truncated": len(content) > _TOOL_PREVIEW_CHARS,
                # 上下文那一份有没有被头尾截断。真全长仍是 `output_len`。
                "model_output_truncated": len(content) > deps.config.max_tool_output_chars,
                "duration_ms": run.duration_ms,
            },
        )

        # ⚠️ 落库 + 喂回模型的那一份**必须有界**（`v2-invariants.md`：
        #    大工具输出必须头尾截断）。上面那个 `output_preview` 只截了
        #    SSE 那一帧；这里截的才是会进 `messages` 表和下一轮上下文的
        #    正文 —— 以前它一个字都不截。
        model_content = truncate_tool_output(content, deps.config.max_tool_output_chars)
        out.append(
            {
                "role": "tool",
                "tool_call_id": call_id,
                "content": model_content,
            }
        )
        meta: dict[str, Any] = {
            "ok": run.result.ok,
            "duration_ms": run.duration_ms,
        }
        # ⚠️ `approval` 只在**走过审批**时出现，不是恒 null。
        # 给 `echo`/`slow` 的历史加一个恒 null 的字段，会让人以为
        # "这个工具本来应该被审批，只是这次没有" —— 而它**不可能**被审批。
        if run.approval is not None:
            meta["approval"] = run.approval
        metas.append(meta)

        if token.cancelled:
            return DispatchOutcome(out, metas, "cancelled")

    return DispatchOutcome(out, metas, None)


# ============================================================
# 收尾辅助
# ============================================================


async def _finish_interrupted(
    deps: LoopDeps,
    run_id: str,
    session_id: str,
    turn: int,
    reason: str,
    *,
    drop_tool_calls: bool = False,
    partial_tools: int = 0,
    total_tools: int = 0,
) -> LoopOutcome:
    """中断收尾：记一条 interrupted attempt，**不碰 messages**。

    `attempts` 表里没有 tool_calls 字段（models.py 有测试扫列名守着），
    所以"整批丢弃"在结构上就是强制的，不依赖这里写不写。
    """
    detail_bits = [f"第 {turn} 轮被中断（{reason}）"]
    if drop_tool_calls:
        detail_bits.append("工具调用未派发，已整批丢弃")
    if total_tools:
        detail_bits.append(f"已派发 {partial_tools}/{total_tools} 个工具，整批丢弃")

    await _record_attempt(
        deps,
        run_id,
        session_id,
        turn=turn,
        ok=None,  # 中断 → 未确认，不是失败
        category="interrupted",
        detail="；".join(detail_bits),
        interrupted=True,
    )
    deps.buffer.clear(run_id)
    await deps.manager.finish(run_id, "cancelled", reason)
    return LoopOutcome(status="cancelled", reason=reason, turns=turn)


async def _record_attempt(
    deps: LoopDeps,
    run_id: str,
    session_id: str,
    *,
    turn: int,
    ok: bool | None,
    category: str,
    detail: str,
    interrupted: bool,
) -> None:
    # ⚠️ 唯一入口是 manager.record_attempt —— 不在这里自己拼 Attempt()。
    #    以前这里和 RunManager.fail() 各写一份，字段不一致
    #    （fail 的 turn 硬编码 0、没有 interrupted 传递）。两处实现
    #    就是两个未来：改一处忘一处就是静默的字段缺失。
    attempt = await deps.manager.record_attempt(
        run_id,
        session_id,
        turn=turn,
        ok=ok,
        category=category,
        detail=detail,
        interrupted=interrupted,
    )
    # ⚠️ payload **就是** AttemptOut，和 GET /attempts 完全同形。
    #    原来手拼一份子集，漏了 run_id / created_at ——
    #    前端走实时事件和走 HTTP 拿到的字段集合不同，必然有一边显示不全。
    await deps.log.append(run_id, "attempt_recorded", attempt)




def _system_message(content: str = SYSTEM_PROMPT_TEXT) -> dict[str, Any] | None:
    """M1 的系统提示。

    ⚠️ 这里**不抄** DSH 的 35 段段落注册表。那个设计服务于
    "可注册、可排序、可覆盖、可被插件替换"的需求 —— M1 没有那个需求。
    按"删掉它会不会让踩过的 bug 复活"判：会（v1 修过的那批 bug 与
    段落排序无关）。所以这里就是一个字符串。

    M3 引入插件系统时再谈注册表。

    ⚠️ 内容**只从 `deps.system_prompt` 来**（默认是 `SYSTEM_PROMPT_TEXT`），
       不在这里就地写字面量 —— `/api/meta` 报的 `system_prompt_chars` 取自
       同一个 `state.system_prompt`。两处各写一份字面量的话，改了一处忘了
       另一处，状态栏报的长度就和真正发出去的不是一回事，
       而它看起来完全正常。
    """
    return {"role": "system", "content": content}


def build_step_meta(reply: AssembledReply, model: str, *, step: int) -> dict[str, Any] | None:
    """把一次上游调用的观测元数据组装成 `meta_json` 的内容。

    三块：

        usage   归一化后的 token 拆桶（形状见 transport.normalize_usage）
        timing  三个耗时（毫秒）
        step    这是**本 Run 内的第几步**（1-based）

    `usage` 为 `None`（上游没给 usage）时**不编数字**，只写 timing。

    ## 为什么字段叫 `step` 而不是 `turn`

    ⚠️ [loop.py] 的循环变量叫 `turn`，但它每次 Run 从 1 重算，
       语义是 **DSH 的 `step`**，不是 DSH 的 `turn`
       （DSH 的 turn = 一次提问及其全部步骤）。
       把它存成 `turn` 再 `Set(turn).size` 算轮数，会得到
       "100 轮单步对话 = 1 轮"这种静默错误。

    所以：**轮数用 `run_id` 去重（`run_id` 已在 Message 上），
    步号用这个 `step`**。两者配合才能表达"第 3 轮第 2 步"。

    ⚠️ 现在前端**不消费**它。加它是为了将来能定位到具体步，
       而那时历史数据已经落库了 —— 补不回来。
    """
    usage = normalize_usage(reply.usage)
    if usage is not None:
        # 上游 usage 里通常没有 model（那是帧的顶层字段），补上
        usage["model"] = usage.get("model") or model

    timing: dict[str, Any] = {"llm_ms": reply.llm_ms}
    if reply.ttft_ms is not None:
        timing["ttft_ms"] = reply.ttft_ms
    if reply.decode_ms is not None:
        timing["decode_ms"] = reply.decode_ms

    if usage is None and timing.get("llm_ms") is None:
        return None
    return {"usage": usage, "timing": timing, "step": step}
