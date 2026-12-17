"""上下文窗口预算门控（`v2-invariants.md` M3「上下文压缩的配对锁」）。

## 这个模块解决的唯一问题

长会话刷题（几十轮、每轮带上工具输出）会把上下文窗口撑爆。撑爆的那一刻
上游回 400 `context_length_exceeded`，而**那一轮已经写进库里了** ——
用户看到的是"发出去就没反应了"。

所以要在**发请求之前**把历史裁到预算内。但裁剪有两件不许违反的事：

## ① 配对锁：`assistant(tool_calls)` 与它的 `tool` 结果必须同进同出

OpenAI 的协议要求每个 `tool_call_id` 都有一个对应的 `role="tool"` 消息，
反过来每个 `tool` 消息也必须挂在一个声明过它的 `assistant` 上。
按**单条消息**裁剪就会制造这两种孤儿：

    孤立的 tool 消息      → 400 "messages with role 'tool' must be a response to a preceding message with 'tool_calls'"
    缺结果的 assistant    → 400 "an assistant message with 'tool_calls' must be followed by tool messages"

而且它们都是**静默制造**的：裁剪逻辑本身不报错，报错发生在下一次 HTTP 请求，
错误信息还指向一个跟你改的地方毫无关系的位置。

所以裁剪的单位是**原子组**（`group_messages`）：
`assistant(tool_calls)` + 紧随其后属于它的全部 `tool` 消息 = 一个不可分割的单位。

## ② 诚实降级：不知道窗口多大就不裁

`ModelInfo.context_window` 为 `None` 表示"不知道"（见 `model_info.py` 的纪律：
不知道就报 unknown，不编数字）。这种情况下**不做任何裁剪** ——
猜一个 128000 去裁，会在真窗口是 32000 的模型上造成"多塞了一倍"的假安全，
而在真窗口 1M 的模型上白白丢掉历史。

## ③ 只改内存里的请求视图

`messages` 表**一行都不删**。裁剪只影响这一次请求发出去的那份列表：
刷新页面、回放历史，用户看到的仍是完整对话。

## token 计数

用 `tiktoken`（`cl100k_base`）。**不手写正则估**：估出来的预算不是预算。
跑测试时用 `count_tokens` 注入确定性计数器（不必依赖词表首次下载）。
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Final

import structlog

log = structlog.get_logger(__name__)

#: 给模型回复预留的 token 上限（不知道上游 max_output 时的默认值）。
DEFAULT_MAX_OUTPUT_TOKENS: Final[int] = 8192

#: 正文预算低于这个数就认为**这个窗口对这套提示+工具不可行**（只告警，不改数）。
#:
#: 为什么需要它：`system prompt + 工具 schema` 本身就要几千 token，窗口开得很小的
#: 模型上 `context_window - reserve - system - tools` 会算出个极小的 budget（甚至
#: 负数被 max(1, …) 兜成 1）。此时裁剪**永远达不到预算**，每轮都把上一轮的工具
#: 结果清掉 ⇒ 模型以为没查过 ⇒ 反复调同一对工具直到 `max_turns_exceeded`。
#: 真实事故形态见 `LiveRun-结果-DeepSeek-V4.1-Flash.md`（eval_021/022/023/025）。
#: ⚠️ 它是**告警**，不是 clamp：`budget_override`（显式指定正文预算）的语义不许动 ——
#: 把它 clamp 到 system+tools 会跟 `budget_override` 的量纲（只算正文）错位。
MIN_VIABLE_BODY_TOKENS: Final[int] = 256

#: 一段文本按字符估算的保守系数（**只在 tiktoken 拿不到词表时**用）。
#: 英文 ~4 字符/token、中文 ~1.5 字符/token —— 取**更费 token** 的那一档
#: （1 字符 = 1 token）才是"保守"：宁可多裁一点，不能少裁。
_FALLBACK_CHARS_PER_TOKEN: Final[int] = 1

_count_tokens_default: Callable[[str], int] | None = None


def default_count_tokens(text: str) -> int:
    """默认计数器：`tiktoken.get_encoding("cl100k_base")`。

    首次调用会加载词表（本地缓存，或从网上下载一次）。**拿不到就降级**：
    按字符数保守估算 + 打一条 warning（不让对话因此崩掉 —— 预算功能本身
    是加固，不该成为新的故障点）。
    """
    global _count_tokens_default
    if _count_tokens_default is None:
        _count_tokens_default = _make_tiktoken_counter()
    return _count_tokens_default(text)


def _make_tiktoken_counter() -> Callable[[str], int]:
    try:
        import tiktoken

        encoding = tiktoken.get_encoding("cl100k_base")
    except Exception as exc:  # noqa: BLE001 — 任何失败都降级（见 docstring）
        log.warning("context_budget.tiktoken_unavailable", error=type(exc).__name__)

        def _fallback(text: str) -> int:
            return max(1, len(text) // _FALLBACK_CHARS_PER_TOKEN + 1)

        return _fallback

    def _count(text: str) -> int:
        return len(encoding.encode(text, disallowed_special=()))

    return _count


# ============================================================
# 原子组
# ============================================================


def group_messages(
    messages: Sequence[Mapping[str, Any]],
) -> list[list[dict[str, Any]]]:
    """把 `messages`（**不含 system**）切成**原子组**。

    规则（与 OpenAI 协议的配对要求一一对应）：

        · 单条 user / system / assistant（无 tool_calls）  = 各自 1 组
        · assistant(tool_calls) + 紧随其后**属于它**的 tool 消息 = 1 组

    ⚠️ "属于它"按 `tool_call_id` 判，不是"后面所有 tool 都算"：
    `tool` 消息的 `tool_call_id` 不在这个 assistant 的 id 集里时，它是
    孤儿（畸形历史 / 中断残留），**不并进这一组**（那会让裁剪把别人的结果
    一起带走）。
    """
    groups: list[list[dict[str, Any]]] = []
    i = 0
    n = len(messages)
    while i < n:
        msg = dict(messages[i])
        role = msg.get("role")
        calls = msg.get("tool_calls")
        if role == "assistant" and isinstance(calls, list) and calls:
            ids = {
                str(c.get("id"))
                for c in calls
                if isinstance(c, Mapping) and c.get("id") is not None
            }
            group = [msg]
            i += 1
            while i < n and messages[i].get("role") == "tool":
                tool_msg = dict(messages[i])
                if str(tool_msg.get("tool_call_id")) not in ids:
                    break
                group.append(tool_msg)
                i += 1
            groups.append(group)
            continue
        groups.append([msg])
        i += 1
    return groups


def pairing_violations(messages: Sequence[Mapping[str, Any]]) -> list[str]:
    """检查配对锁：有没有孤儿 `tool` / 缺结果的 `assistant(tool_calls)`。

    **测试与自检用**（生产不调用）：裁剪之后必须为空列表。
    """
    problems: list[str] = []
    pending_ids: set[str] | None = None
    for idx, msg in enumerate(messages):
        role = msg.get("role")
        if role == "tool":
            cid = str(msg.get("tool_call_id"))
            if pending_ids is None:
                problems.append(f"[{idx}] 孤立的 tool 消息（前面没有 assistant(tool_calls)）：{cid}")
            elif cid not in pending_ids:
                problems.append(f"[{idx}] tool 消息的 id 不属于紧邻的 assistant：{cid}")
            else:
                pending_ids.discard(cid)
                if not pending_ids:
                    pending_ids = None
            continue
        if pending_ids:
            problems.append(f"[{idx}] 前一条 assistant(tool_calls) 缺结果：{sorted(pending_ids)}")
            pending_ids = None
        if role == "assistant" and isinstance(msg.get("tool_calls"), list) and msg["tool_calls"]:
            pending_ids = {
                str(c.get("id"))
                for c in msg["tool_calls"]
                if isinstance(c, Mapping) and c.get("id") is not None
            }
    if pending_ids:
        problems.append(f"结尾的 assistant(tool_calls) 缺结果：{sorted(pending_ids)}")
    return problems


# ============================================================
# 预算
# ============================================================


@dataclass(frozen=True)
class BudgetPlan:
    """一次请求的裁剪结果（**纯数据**，调用方负责把它塞进 payload）。"""

    messages: list[dict[str, Any]]
    trimmed: bool
    dropped_groups: int
    dropped_messages: int
    tokens_before: int
    tokens_after: int
    #: 实际生效的输入预算（token）。`None` = 没预算可依（未裁剪）。
    budget: int | None = None
    extras: dict[str, Any] = field(default_factory=dict)


def _message_tokens(msg: Mapping[str, Any], count: Callable[[str], int]) -> int:
    """一条消息的 token 数（把会发出去的所有字段都算上）。

    ⚠️ 不只是 `content`：`tool_calls` 的 `arguments` 往往比正文还长
    （一次 `write_plan` 带 30 道题），漏了它预算就是假的。
    """
    parts: list[str] = []
    content = msg.get("content")
    if isinstance(content, str):
        parts.append(content)
    elif isinstance(content, list):
        parts.append(json.dumps(content, ensure_ascii=False))
    calls = msg.get("tool_calls")
    if calls:
        parts.append(json.dumps(calls, ensure_ascii=False))
    name = msg.get("name")
    if isinstance(name, str):
        parts.append(name)
    # 每条消息有固定的协议开销（role / 分隔符）—— 按 4 token 记。
    return sum(count(p) for p in parts) + 4


def _extras(infeasible_window: bool) -> dict[str, Any]:
    """裁剪附带的诊断位。

    `infeasible_window=True` = 这个窗口撑不住「system + 工具 schema」
    （见 `MIN_VIABLE_BODY_TOKENS`）。测试与调用方据此显式看到它，而不是
    只能去翻日志 —— 一个只能靠翻日志发现的故障等于不存在。
    """
    return {"infeasible_window": True} if infeasible_window else {}


def trim_request_messages(
    messages: Sequence[Mapping[str, Any]],
    *,
    tools: Sequence[Mapping[str, Any]] | None = None,
    context_window: int | None = None,
    max_output: int | None = None,
    budget_override: int | None = None,
    count_tokens: Callable[[str], int] | None = None,
) -> BudgetPlan:
    """把 `messages` 裁到预算内，返回裁剪后的请求视图与统计。

    ## 输入

    `messages` 是**完整**的请求消息（`messages[0]` 若是 system 则被保护）。
    `tools` 是 `registry.schemas()` 的那份 JSON schema（也占预算）。

    ## 三种预算来源（优先级从高到低）

    1. `budget_override`（`LoopConfig.context_budget_tokens`）—— 显式覆盖，测试用；
    2. `context_window`（`ModelInfo.context_window`）；
    3. 都没有 ⇒ **不裁剪**（诚实降级，见模块文档 ②）。

    ## 裁剪顺序（三条硬约束）

    ① **当前 `user` 原话永远保留** —— 从**最早**的旧历史组开始逐组丢，
       刚好落进预算就停（不是"一超预算就把旧历史全清空"：讲题常常是
       「看题 → 写一步 → 纠错 → 追问变式」，只超一百来个 token 就抹掉前三轮，
       模型会突然不知道你在说什么）；旧历史丢光了还不够，才丢它在**之后**、
       **最后一组之前**的中间工具组（本轮正在跑的多步循环）；
       `groups[last_user_idx]` 与 `groups[-1]`（最新一步）**都不许丢**。
       历史缺陷：紧预算的多步工具循环里，`[system, old_u, old_a, current_u,
       assistant(tc1), tool1, ...]` 按"只保最后一组"裁剪，会把**本轮用户原话**
       一起丢掉，剩下 `['system', 'assistant', 'tool']` —— 首条非 system 变成
       `assistant`，兼容网关直接 400，或模型丢掉这一轮的意图。
    ② **首条非 system 必须是 `user`**（整段输入里根本没有 `user` 时才例外）。
       OpenAI / DeepSeek Reasoner / Anthropic / Gemini 这类协议都要求这个形状。
       逐组丢之后，"首条非 system 是 `user`"由**第 ④ 步**负责：被丢掉的旧轮
       可能在中间断开（`old_u` 留下、`old_a` 被丢），第 ④ 步会把前面这些
       不完整的组一路清掉，直到下一条完整的 `user` 组为止。
    ③ 配对锁：单位仍然是原子组 ⇒ 裁完 `pairing_violations(...) == []`。

    没有可裁的东西（窗口未知且无 override）时**最先早退**：连 token 都不数
    （数了也要扔掉，白付一次 tiktoken 编码的代价）。
    """
    all_msgs = [dict(m) for m in messages]

    if budget_override is None and context_window is None:
        # 诚实降级（模块文档 ②）：不知道窗口多大 ⇒ 一条都不裁。
        # ⚠️ 这一条必须**最先**：以前这里先跑了一遍 tiktoken 编码再早退。
        return BudgetPlan(
            messages=all_msgs,
            trimmed=False,
            dropped_groups=0,
            dropped_messages=0,
            tokens_before=0,
            tokens_after=0,
            budget=None,
            extras={"counted": False},
        )

    count = count_tokens or default_count_tokens

    has_system = bool(all_msgs) and all_msgs[0].get("role") == "system"
    system_msgs = all_msgs[:1] if has_system else []
    body = all_msgs[1:] if has_system else all_msgs

    system_tokens = sum(_message_tokens(m, count) for m in system_msgs)
    tools_tokens = count(json.dumps(list(tools or []), ensure_ascii=False)) if tools else 0

    groups = group_messages(body)
    group_tokens = [sum(_message_tokens(m, count) for m in g) for g in groups]
    body_tokens = sum(group_tokens)

    before = system_tokens + tools_tokens + body_tokens

    infeasible_window = False
    if budget_override is not None:
        budget = max(1, int(budget_override))
    else:
        assert context_window is not None  # 上面已早退
        reserve = min(max_output or DEFAULT_MAX_OUTPUT_TOKENS, context_window // 4)
        raw_budget = int(context_window) - reserve - system_tokens - tools_tokens
        budget = max(1, raw_budget)
        if raw_budget < MIN_VIABLE_BODY_TOKENS:
            # 窗口撑不住这套提示+工具：记下来（日志 + extras），**不静默吞掉**。
            # 这时裁剪救不了 —— 每轮都会把上一轮的工具结果清光，模型反复重查。
            infeasible_window = True
            log.warning(
                "context_budget.infeasible_window",
                context_window=context_window,
                reserve=reserve,
                system_tokens=system_tokens,
                tools_tokens=tools_tokens,
                raw_budget=raw_budget,
                min_viable=MIN_VIABLE_BODY_TOKENS,
            )

    n_groups = len(groups)
    drop = [False] * n_groups

    def _is_user_group(idx: int) -> bool:
        return any(m.get("role") == "user" for m in groups[idx])

    last_user_idx = next(
        (idx for idx in range(n_groups - 1, -1, -1) if _is_user_group(idx)), None
    )

    remaining = body_tokens
    if remaining > budget and n_groups > 1:
        # ① 先丢当前 user 之前的旧历史组 —— **从最早的开始逐组丢**，
        #    刚好落进预算就停。整段全清只在"真的一条都不剩"时才发生。
        #    剩下的那半截旧轮由第 ④ 步补齐首条非 system = user。
        if last_user_idx is not None:
            for idx in range(0, last_user_idx):
                if remaining <= budget:
                    break
                drop[idx] = True
                remaining -= group_tokens[idx]
        # ② 还不够：只允许丢 last_user 之后、最后一组之前的中间工具组。
        #    `groups[last_user_idx]`（本轮用户原话）与 `groups[-1]`（最新一步）不许丢。
        if remaining > budget:
            protected_first = last_user_idx if last_user_idx is not None else n_groups - 1
            for idx in range(max(protected_first, 0), n_groups - 1):
                if remaining <= budget:
                    break
                if drop[idx]:
                    continue
                if idx == last_user_idx:
                    continue  # 本轮用户原话：永远保留
                drop[idx] = True
                remaining -= group_tokens[idx]
        # ③ 没有 `user` 时退回"只保最后一组"
        if remaining > budget and last_user_idx is None:
            for idx in range(0, n_groups - 1):
                if remaining <= budget:
                    break
                if not drop[idx]:
                    drop[idx] = True
                    remaining -= group_tokens[idx]

    # ④ 首条非 system 必须是 `user`：跳过前导的 assistant / tool 组。
    #    ⚠️ 这一步不是"保险起见"：第 ① 步是**逐组**丢，留下的是某一轮的
    #    **后半截**（`old_u` 已丢、`old_a` 还在）—— 首条非 system 就成了
    #    `assistant`。这里把开头那些不是 `user` 打头的组一路清掉，
    #    直到下一条 `user` 组为止。（没有 user 的畸形输入保持原样。）
    if any(not drop[idx] for idx in range(n_groups)) and last_user_idx is not None:
        for idx in range(0, n_groups):
            if drop[idx]:
                continue
            if _is_user_group(idx):
                break
            drop[idx] = True
            remaining -= group_tokens[idx]

    dropped = sum(1 for flag in drop if flag)
    if dropped == 0:
        return BudgetPlan(
            messages=all_msgs,
            trimmed=False,
            dropped_groups=0,
            dropped_messages=0,
            tokens_before=before,
            tokens_after=before,
            budget=budget,
            extras=_extras(infeasible_window),
        )

    kept: list[dict[str, Any]] = []
    after_groups = 0
    dropped_messages = 0
    for idx, group in enumerate(groups):
        if drop[idx]:
            dropped_messages += len(group)
            continue
        kept.extend(group)
        after_groups += group_tokens[idx]
    out = [*system_msgs, *kept]
    after = system_tokens + tools_tokens + after_groups

    return BudgetPlan(
        messages=out,
        trimmed=True,
        dropped_groups=dropped,
        dropped_messages=dropped_messages,
        tokens_before=before,
        tokens_after=after,
        budget=budget,
        extras=_extras(infeasible_window),
    )


__all__ = [
    "DEFAULT_MAX_OUTPUT_TOKENS",
    "MIN_VIABLE_BODY_TOKENS",
    "BudgetPlan",
    "default_count_tokens",
    "group_messages",
    "pairing_violations",
    "trim_request_messages",
]
