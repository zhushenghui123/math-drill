"""上游 LLM 传输层：流式 + 三态语义。

# 三态是这个模块存在的全部理由

`ok` 有三个值，不是两个：

    ok=True    确认成功
    ok=False   **确定没成功**（可以安全重试）
    ok=None    未确认（重试可能导致重复副作用）

v1 的血账：生产端只产出 `True` / `False`，把三种完全不同的事情压成
同一个 `False`：

    网关没启动        → False   ✅ 巧合正确（肯定没发出去）
    发完了、等响应超时 → False   ❌ 应该是 None（**可能**已被处理）
    发到一半连接断了   → False   ❌ 应该是 None（**可能**已被处理）

把它压成 `False` 的后果是具体的：上层看到"确定失败"就重试，
而那次请求**可能已经在上游产出了**（工具已执行、消息已写入），
于是重复。

# httpx 异常 → 三态的映射依据

这个映射不是猜的，是按"TCP 连接是否建立"划分的 —— 只有连接建立
**之后**出问题，才可能是"发出去了但不知道结果"：

| httpx 异常 | 连接状态 | ok | 理由 |
|---|---|---|---|
| `ConnectError` | 没建立 | False | 连不上，请求字节一个都没出去 |
| `ConnectTimeout` | 没建立 | False | 同上（超时发生在握手阶段） |
| `UnsupportedProtocol` | 没建立 | False | URL 都不对 |
| `ReadTimeout` | **已建立** | None | 请求发出去了，等响应超时 |
| `WriteTimeout` | **已建立** | None | 请求正在发，可能发完了一半 |
| `PoolTimeout` | 不确定 | None | 保守取 None（池里等不到连接，可能已排队） |
| `RemoteProtocolError` | **已建立** | None | 对端断连或吐了非法数据 |
| `ReadError` / `WriteError` | **已建立** | None | 传输中断 |
| `TooManyRedirects` | **已建立** | None | 请求被发出过多次 |

**没列进来的异常一律取 None**（保守）。理由：未知异常意味着我们对
"到底发生了什么"没有把握，而"没有把握"的正确表达就是 None，
不是 False。

# sent 与 ok 是两个独立事实

    sent=False  → 必然 ok=False（连都没连上）
    sent=True, ok=None → 合法（发了，不知道结果）

**不存在 `sent=False, ok=None`。** 这条不变量有测试守着
（`test_sent_false_implies_ok_false`）。

`sent` 的定义：**请求体是否已开始写出**。它在第一次拿到响应头或
第一个字节时为 True；在连接/握手阶段失败时保持 False。
"""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass, field
from typing import Any, Final

import httpx
import structlog

log = structlog.get_logger(__name__)

# ============================================================
# 异常 → 三态映射
# ============================================================

# 连接**未建立**时发生的错误：请求字节一个都没出去，确定没成功。
_NOT_SENT_EXC: Final[tuple[type[BaseException], ...]] = (
    httpx.ConnectError,
    httpx.ConnectTimeout,
    httpx.UnsupportedProtocol,
    httpx.InvalidURL,
    httpx.LocalProtocolError,  # 我方协议错误，请求没发出去
)

# 连接**已建立**之后发生的错误：可能已被上游接收，但拿不到结果。
_MAYBE_SENT_EXC: Final[tuple[type[BaseException], ...]] = (
    httpx.ReadTimeout,
    httpx.WriteTimeout,
    httpx.PoolTimeout,
    httpx.RemoteProtocolError,
    httpx.ReadError,
    httpx.WriteError,
    httpx.TooManyRedirects,
    httpx.DecodingError,
)


def classify_exception(exc: BaseException) -> tuple[bool, bool | None]:
    """把异常翻译成 `(sent, ok)`。

    返回 `(False, False)` 或 `(True, None)`。
    **不返回 `(False, None)`** —— 那是不变量的反面。

    ⚠️ 参数是 `BaseException` 而不是 `Exception`：
    `asyncio.CancelledError` 是 `BaseException`。它**不该**走到这里
    （取消是协作式的，不走异常路径），但签名收窄会让人以为它会被处理。
    """
    if isinstance(exc, _NOT_SENT_EXC):
        return (False, False)
    if isinstance(exc, _MAYBE_SENT_EXC):
        return (True, None)
    # 未知异常：保守取 None。不知道发生了什么，就不许声称"确定失败"。
    #
    # ⚠️ 这里**不能**返回 (False, False)。那等于说"我确定没发出去"，
    #    而我们对未知异常的把握不足以支撑这句话。
    return (True, None)


# ============================================================
# 流式增量
# ============================================================


@dataclass(slots=True)
class StreamChunk:
    """一段流式增量。

    ## 为什么 `tool_calls` 的 arguments 是**原始字符串**

    OpenAI 兼容协议的流式响应里，工具调用的参数是**分片下发**的：

        {"index":0,"function":{"arguments":"{\\"ci"}}
        {"index":0,"function":{"arguments":"ty\\":"}}
        {"index":0,"function":{"arguments":"北京\\"}"}}

    拼完才是合法 JSON。如果每片都尝试 `json.loads()`，前两片必然抛异常；
    如果"聪明地"猜结构去合并 dict，就会在嵌套对象、数组、转义字符上出错
    （v1 试过，`{"a":{"b":1}}` 跨片必错）。

    正确做法：**只做字符串拼接**，最后一次性 `json.loads`。
    这也是 DSH 的做法（`dsh-llm` 的增量组装）。
    """

    # 文本增量
    text: str = ""
    # 思考过程增量（DeepSeek/OpenAI o 系列的 `reasoning_content`）
    #
    # ⚠️ 这不是"额外信息"，是**模型真的在思考时唯一可见的信号**。
    #    在首个 content 到达之前，上游可能已经推了几十帧 reasoning ——
    #    不解析它们，前端就只能干等一个光标闪，用户以为卡住了。
    #
    #    ⚠️ 它**不能**混进 `text`：reasoning 不进对话历史（不回传给模型），
    #    也不该被当成回答渲染。两者必须分流。
    reasoning: str = ""
    # 工具调用参数增量：index → 累积的原始字符串
    tool_args: dict[int, str] = field(default_factory=dict)
    # 工具调用元信息：index → (id, name)。id/name 只在首片出现。
    tool_meta: dict[int, tuple[str, str]] = field(default_factory=dict)
    # finish_reason（只在最后一帧出现）
    finish: str | None = None
    # 用量（末帧到达；部分线路另起一帧 `choices: []` 单独下发）
    #
    # ⚠️ 实测（OpenCode Go / deepseek-v4.1-flash，2026-12）：
    #    `finish_reason` 与 `usage` **在同一帧**，该帧 `delta` 为空对象。
    #    但 OpenAI 规范允许 usage 晚一帧以 `choices: []` 到达 ——
    #    两种形状都要能收，`chunk_from_frame` 里 usage 的解析在
    #    `choices` 分支**之前**，就是为了这个。
    usage: dict[str, Any] | None = None

    # ---- 计时 ----
    #
    # `first_token_monotonic` 是**首个可见增量**到达的时刻。
    # 可见增量的四种形态都要算：text / reasoning / tool_args / tool_meta。
    #
    # ⚠️ 只监听 `text` 是错的：实测思考先于正文，一帧 reasoning 就
    #    占掉了几十帧，若等到 content 才记首 token，TTFT 会虚高数倍。
    first_token_monotonic: float | None = None

    def empty(self) -> bool:
        """这一帧有没有任何值得保留的信息。

        ⚠️⚠️ **必须把 `tool_meta` 也算上**，第一版漏了它，后果很严重：

        真实 OpenAI/DeepSeek 的工具调用首帧长这样：

            {"index":0,"id":"call_abc","function":{"name":"get_weather",
             "arguments":""}}          ← arguments 是空串！

        `arguments` 为空 → `tool_args` 不动；`text` 空；`finish` 无；
        `usage` 无 → 第一版判它"空帧"直接丢弃。

        而 `id` 和 `name` **只在首帧出现**，后续分片只有 `arguments`。
        丢掉首帧 = 丢掉工具的 id 和名字，最后拼出来的 tool_call 是：

            {"id": "", "type": "function", "function": {"name": "", "arguments": "..."}}

        发回上游必被拒。而我的测试用的是自己手写的
        `tool_call_frames()`（第一片就带了一半 arguments，非空），
        所以永远不会触发这条 —— **自己写的假数据测自己写的解析器**。
        """
        return (
            not self.text
            and not self.reasoning
            and not self.tool_args
            and not self.tool_meta
            and self.finish is None
            and self.usage is None
        )


@dataclass(slots=True)
class AssembledReply:
    """流结束后组装好的完整结果。

    ⚠️ `finish` 允许为 `None`。
    DSH 的 `get finish()` 在流没有给出 finish 时返回 `{kind:'stop'}` ——
    **那个默认值是危险的**：它把"上游没说完就断了"伪装成"正常结束"。
    我们保留 `None`，让调用方自己决定怎么处理（M1 里是记成 attempt）。
    """

    text: str = ""
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    finish: str | None = None
    usage: dict[str, Any] | None = None

    # 计时（毫秒，`time.monotonic` 差值）。
    #
    # `ttft_ms` = 首 token 时刻 − 请求发出时刻。
    # `llm_ms`  = 流结束时刻 − 请求发出时刻（含 TTFT）。
    # `decode_ms` = 流结束时刻 − 首 token 时刻（纯解码段）。
    #
    # ⚠️ 三者都是**整数毫秒**，采集处用的是 `int()` 截断（不是 `round()`），
    #    所以恒等式只是 `|llm_ms - (ttft_ms + decode_ms)| <= 1`，不是严格相等 ——
    #    两次取整各丢最多 1ms。原先这里写"严格相等"是错的。
    #
    # 首 token 一直没来（空回复）时 ttft/decode 为 None，llm_ms 照样有值。
    ttft_ms: int | None = None
    llm_ms: int | None = None
    decode_ms: int | None = None

    @property
    def has_tool_calls(self) -> bool:
        return bool(self.tool_calls)

    def to_message(self) -> dict[str, Any]:
        """转成 OpenAI 形状的 assistant 消息。"""
        msg: dict[str, Any] = {"role": "assistant"}
        # ⚠️ 有 tool_calls 时 content 可能是空字符串，但**不能省略这个键**：
        #    某些兼容层会因此拒绝请求。空串是合法的。
        msg["content"] = self.text
        if self.tool_calls:
            msg["tool_calls"] = self.tool_calls
        return msg


def assemble(chunks: list[StreamChunk]) -> AssembledReply:
    """把增量拼成完整结果。

    工具调用按 `index` 升序输出 —— 模型的调用顺序由 index 决定，
    不是由到达顺序决定（虽然实际一致，但升序是规范）。
    """
    text_parts: list[str] = []
    args: dict[int, str] = {}
    meta: dict[int, tuple[str, str]] = {}
    finish: str | None = None
    usage: dict[str, Any] | None = None
    first_token: float | None = None

    for ch in chunks:
        if first_token is None and ch.first_token_monotonic is not None:
            first_token = ch.first_token_monotonic
        if ch.text:
            text_parts.append(ch.text)
        for idx, frag in ch.tool_args.items():
            args[idx] = args.get(idx, "") + frag
        for idx, m in ch.tool_meta.items():
            meta.setdefault(idx, m)
        if ch.finish is not None:
            finish = ch.finish
        if ch.usage is not None:
            usage = ch.usage

    tool_calls: list[dict[str, Any]] = []
    for idx in sorted(args.keys() | meta.keys()):
        cid, name = meta.get(idx, ("", ""))
        raw = args.get(idx, "")
        tool_calls.append(
            {
                "id": cid,
                "type": "function",
                "function": {"name": name, "arguments": raw},
            }
        )

    return AssembledReply(
        text="".join(text_parts),
        tool_calls=tool_calls,
        finish=finish,
        usage=usage,
    )


def assemble_with_timing(chunks: list[StreamChunk], t_start: float) -> AssembledReply:
    """`assemble` + 填三个耗时字段。

    为什么不把 `t_start` 塞进 `assemble`：`assemble` 是**纯函数**
    （输入 chunks，输出 reply），这是它好测的唯一原因。计时依赖外部
    时钟，混进纯函数会让每个测试都得注入假时钟。
    """
    reply = assemble(chunks)
    t_end = time.monotonic()

    first = next(
        (c.first_token_monotonic for c in chunks if c.first_token_monotonic is not None),
        None,
    )
    reply.llm_ms = int((t_end - t_start) * 1000)
    if first is not None:
        reply.ttft_ms = int((first - t_start) * 1000)
        reply.decode_ms = int((t_end - first) * 1000)
    return reply

# ============================================================
# 解析 OpenAI 兼容的流式帧
# ============================================================


def parse_sse_data_line(line: str) -> dict[str, Any] | None:
    """解析一帧 `data: {...}`；`[DONE]` 或空行返回 None。

    ⚠️ 遇到不认识的帧**不抛异常**，返回 None 跳过。
    理由：流里出现未知字段/新事件类型是上游的正常演进，
    为此中断整个对话是不成比例的。但**结构性错误**（data 不是 JSON）
    要显式报错 —— 那是真的出问题了，静默跳过会让"回答莫名其妙变短"。
    """
    s = line.strip()
    if not s:
        return None

    # ⚠️⚠️ SSE 协议里除了 `data:` 还有三种行，**都必须跳过**：
    #
    #   `: keep-alive`   ← 注释行（冒号开头）。DeepSeek 高负载时会发
    #   `event: xxx`     ← 事件名
    #   `id: 123`        ← 事件序号
    #
    # 第一版没处理它们，直接把 `: keep-alive` 喂给 json.loads →
    # 抛 ValueError → 整个流被打断报 protocol_error。
    # 也就是说：**真上游一旦发心跳，我的会话就死**。
    # 我的测试里没有心跳帧（自己写的假数据），所以没发现。
    if s.startswith(":"):
        return None
    if s.startswith("event:") or s.startswith("id:") or s.startswith("retry:"):
        return None

    if s.startswith("data:"):
        s = s[5:].strip()
    if not s or s == "[DONE]":
        return None
    try:
        obj = json.loads(s)
    except json.JSONDecodeError as e:
        raise ValueError(f"流帧不是合法 JSON：{s[:120]!r}") from e
    if not isinstance(obj, dict):
        raise ValueError(f"流帧不是对象：{type(obj).__name__}")
    return obj


def chunk_from_frame(frame: dict[str, Any]) -> StreamChunk:
    """把一帧 OpenAI 兼容响应翻译成 StreamChunk。"""
    ch = StreamChunk()

    if u := frame.get("usage"):
        if isinstance(u, dict):
            ch.usage = u

    choices = frame.get("choices")
    if not isinstance(choices, list) or not choices:
        return ch
    c0 = choices[0]
    if not isinstance(c0, dict):
        return ch

    if fr := c0.get("finish_reason"):
        ch.finish = str(fr)

    delta = c0.get("delta")
    if not isinstance(delta, dict):
        return ch

    if (t := delta.get("content")) and isinstance(t, str):
        ch.text = t

    # 思考过程。字段名各家略有差异，都收：
    #   · `reasoning_content` —— DeepSeek / OpenCode Go 实测用这个
    #   · `reasoning`          —— 部分 OpenAI 兼容网关
    if (r := delta.get("reasoning_content")) and isinstance(r, str):
        ch.reasoning = r
    elif (r := delta.get("reasoning")) and isinstance(r, str):
        ch.reasoning = r

    tcs = delta.get("tool_calls")
    if isinstance(tcs, list):
        for tc in tcs:
            if not isinstance(tc, dict):
                continue
            idx = tc.get("index")
            if not isinstance(idx, int):
                idx = 0
            fn = tc.get("function")
            if isinstance(fn, dict):
                # ⚠️ 只拼字符串，绝不在这里 json.loads（见 StreamChunk 文档）
                if isinstance(frag := fn.get("arguments"), str) and frag:
                    ch.tool_args[idx] = frag
                name = fn.get("name")
                cid = tc.get("id")
                if name or cid:
                    prev = ch.tool_meta.get(idx, ("", ""))
                    ch.tool_meta[idx] = (
                        cid if isinstance(cid, str) and cid else prev[0],
                        name if isinstance(name, str) and name else prev[1],
                    )
    return ch


# ============================================================
# 结果封装
# ============================================================


@dataclass(slots=True)
class StreamOutcome:
    """一次流式调用的结果。

    `ok` 的三态与 `sent` 的关系由 `classify_exception` 保证。
    """

    sent: bool
    ok: bool | None
    reply: AssembledReply | None = None
    error_category: str | None = None
    error_detail: str | None = None

    def __post_init__(self) -> None:
        # 不变量：sent=False → ok 必须是 False（不是 None）
        if not self.sent and self.ok is not False:
            raise ValueError(
                f"不变量被破坏：sent=False 时 ok 必须是 False，实际 {self.ok!r}"
            )
        if self.ok is True and self.reply is None:
            raise ValueError("ok=True 却没有 reply")

    @property
    def interrupted_like(self) -> bool:
        """是不是"未确认"（重试可能重复）。"""
        return self.ok is None


async def stream_chat(
    client: httpx.AsyncClient,
    url: str,
    payload: dict[str, Any],
    headers: dict[str, str],
    *,
    on_chunk: Any = None,
) -> StreamOutcome:
    """发一次流式请求，全程三态。

    `on_chunk(chunk)` 是可选的同步回调，用于把 delta 推给订阅者。
    它**抛异常不能中断传输** —— 推给前端失败不该让模型回答作废，
    所以回调异常被吞掉并计数（`callback_errors`）。

    这样设计的原因：v1 里 SSE 推送是在事务里同步做的，
    一个卡住的浏览器能让整个 Run 停住。
    """
    chunks: list[StreamChunk] = []
    callback_errors = 0

    # 请求发出前的时刻。用 `monotonic` 而不是 `time.time()` ——
    # 墙钟会被 NTP 校准跳变，算出来的耗时会变成负数。
    t_start = time.monotonic()

    def emit(ch: StreamChunk) -> None:
        nonlocal callback_errors
        # 首个可见增量：四种形态任一非空就算。
        # ⚠️ 判定放在 `emit` 里，因为 `emit` 只在 `not ch.empty()` 时被调用 ——
        #    `empty()` 已经把"四种形态全空且无 finish/usage"的帧挡掉了。
        #    但 finish/usage 帧也是非空帧却**不含内容**，不能算首 token。
        if ch.first_token_monotonic is None and (
            ch.text or ch.reasoning or ch.tool_args or ch.tool_meta
        ):
            ch.first_token_monotonic = time.monotonic()
        chunks.append(ch)
        if on_chunk is None:
            return
        try:
            on_chunk(ch)
        except Exception:  # noqa: BLE001 — 故意吞：推送失败不该废掉回答
            callback_errors += 1

    try:
        async with client.stream("POST", url, json=payload, headers=headers) as resp:
            if resp.status_code >= 400:
                # HTTP 层明确失败：请求确实发出去了（所以 sent=True），
                # 但结果确定是失败（不是"未确认"）。
                body = (await resp.aread()).decode("utf-8", "replace")[:2000]
                return StreamOutcome(
                    sent=True,
                    ok=False,
                    error_category="upstream_http_error",
                    error_detail=f"HTTP {resp.status_code}: {body}",
                )

            async for line in resp.aiter_lines():
                frame = parse_sse_data_line(line)
                if frame is None:
                    continue
                ch = chunk_from_frame(frame)
                if not ch.empty():
                    emit(ch)

        reply = assemble_with_timing(chunks, t_start)

        # ⚠️⚠️ 上游静默断流时**没有** `finish_reason` —— 那不是"正常结束"。
        #
        # 只检查"传输有没有出错"是不够的：连接干净关闭、chunk 也收到了一部分，
        # 于是 `ok=True` + `reply.finish is None`。上层（loop）拿到 ok=True 就把
        # 半句话当 completed 落进 messages —— 用户看到的是一个戛然而止的回答，
        # 而系统认为它成功了，**没有任何地方说得出哪里不对**。
        #
        # 判据必须是"有没有明确的结束标记"，不是"有没有报错"：
        #   · 有 finish_reason → ok=True（确定的成功）
        #   · 没有 finish_reason → ok=None（**未确认**，三态里的第三态）
        #     loop.py 收到 ok=None 会落成 interrupted 而不是 completed，
        #     并且**绝不把半句话写进 messages**。
        #
        # 为什么是 None 而不是 False：请求确实发出去了、也确实收到了一部分，
        # 说"肯定没执行"同样是撒谎（与 M1 的传输三态同源）。
        if reply.finish is None:
            return StreamOutcome(
                sent=True,
                ok=None,
                reply=reply,
                error_category="missing_finish_reason",
                error_detail=(
                    "上游 SSE 流结束但没有 finish_reason（静默断流）："
                    f"已收到 {len(reply.text)} 字正文 / {len(reply.tool_calls)} 个工具调用，"
                    "不当作成功"
                ),
            )

        return StreamOutcome(sent=True, ok=True, reply=reply)

    except asyncio.CancelledError:
        # 协作式取消不应该走到异常路径（见 run_manager），
        # 万一走到了：已发出的部分不能算成功，也不能算失败。
        raise
    except httpx.HTTPError as e:
        sent, ok = classify_exception(e)
        return StreamOutcome(
            sent=sent,
            ok=ok,
            error_category=type(e).__name__,
            error_detail=str(e)[:2000],
        )
    except ValueError as e:
        # 流帧结构错误：连接已建立、确实收到了数据
        return StreamOutcome(
            sent=True,
            ok=False,
            error_category="protocol_error",
            error_detail=str(e)[:2000],
        )


# ============================================================
# usage 归一化
# ============================================================

# 各字段的口径**由实测确定，不是从文档猜的**（OpenCode Go 线路，
# deepseek-v4.1-flash，2026-12）：
#
#   缓存命中帧：
#     prompt_tokens                       1367
#     prompt_tokens_details.cached_tokens 1280
#     opencode.tokens.input                 87   ← 已减掉缓存
#     opencode.tokens.cache_read          1280
#     87 + 1280 == 1367                        ← 精确相等
#
#   推理帧：
#     completion_tokens       86
#     completion_tokens_details.reasoning_tokens 76
#     opencode.tokens.output  86   ← 含 reasoning
#     opencode.tokens.reasoning 76
#
# 由这两组样本确定的拆桶规则：
#
#   1. `prompt_tokens` **包含** `cached_tokens`（OpenAI 规范如此，
#      实测的 87+1280==1367 也印证 `opencode.tokens.input` 是减过的）。
#      所以**绝不能用 `prompt_tokens` 当未缓存输入** —— 会双算。
#   2. 优先取 `opencode.tokens.*`（上游自己减好的），
#      只有在没有这些字段时才退回 `prompt_tokens - cached_tokens`。
#   3. `output` **包含** `reasoning`，两者不能相加。
#   4. `cache_write` 在 Go 线路恒为 0（含首次写缓存那次），字段保留
#      是因为别的线路（如 Anthropic 的 `cache_creation_input_tokens`）非零。


def normalize_usage(raw: dict[str, Any] | None) -> dict[str, Any] | None:
    """把上游五花八门的 usage 归一化成我们落库的形状。

    返回 `None` 表示上游压根没给 usage（不是给了全零）。
    这个区分很重要：`None` 时前端显示"无数据"，全零时显示真实的 0。

    ## `{}` 也返回 `None`

    ⚠️ 一个空字典是"上游发了 usage 帧但里面什么都没有"。原先它会被
    归一化成一份**全空**的字典落库，于是前端 `steps_with_usage` 变成 1、
    底栏显示「0 tok · 缓存命中 —」—— 一个凭空出现的"这一步花了 0 token"。
    真实语义是"这一步没有数据"，和没发 usage 帧没有区别。

    输出形状见 `plan/状态栏规划-对齐DSH.md` §四·0.4。
    """
    if not isinstance(raw, dict):
        return None
    if not raw:
        return None

    details = raw.get("prompt_tokens_details")
    prompt_details = details if isinstance(details, dict) else {}
    completion_details = raw.get("completion_tokens_details")
    comp_details = completion_details if isinstance(completion_details, dict) else {}
    oc = raw.get("opencode")
    oc_dict = oc if isinstance(oc, dict) else {}
    oc_tokens = oc_dict.get("tokens")
    oc_tok = oc_tokens if isinstance(oc_tokens, dict) else {}

    def as_int(v: Any) -> int | None:
        return v if isinstance(v, int) and not isinstance(v, bool) else None

    prompt_total = as_int(raw.get("prompt_tokens"))
    output = as_int(raw.get("completion_tokens"))
    cached = as_int(prompt_details.get("cached_tokens"))
    reasoning = as_int(comp_details.get("reasoning_tokens"))

    # 优先 opencode.tokens（已减好），缺了再退回减法
    oc_input = as_int(oc_tok.get("input"))
    oc_read = as_int(oc_tok.get("cache_read"))
    oc_out = as_int(oc_tok.get("output"))
    oc_reason = as_int(oc_tok.get("reasoning"))

    cache_read = oc_read if oc_read is not None else cached
    # ⚠️ 缺 `cached_tokens` 时取 0，**不取 None**。
    #
    # 语义区别：上游没给缓存字段 = 这次调用没有缓存读取（0），
    # 不是"缓存读取量未知"。取 None 会让前端 `cache_read / billed`
    # 得到 NaN，百分比显示成「NaN%」。
    #
    # 而 `reasoning` 反过来 —— 那个确实是"未知"，取 None 才对。
    if cache_read is None:
        cache_read = 0
    # ---- 缓存写入：先收集**所有**候选原始值，最后再定口径 ----
    #
    # ⚠️⚠️ 这里被外审打回改写了一次，两个 bug 都出在"边读边累加"这个写法上：
    #
    #   bug A（双算）：我原先写 `cache_write += v` 遍历三个别名，
    #     注释却写着"按优先级（前一处非零就不看后面）"—— **注释在撒谎**。
    #     于是常见网关把同一份量同时镜像到顶层 `cache_creation_input_tokens`
    #     和 `prompt_tokens_details.cache_write_tokens` 时，两处都被加上：
    #       实测 {"prompt_tokens":1500, "cache_creation_input_tokens":400,
    #             "prompt_tokens_details":{"cached_tokens":1000,"cache_write_tokens":400}}
    #       → cache_write=800 → uncached=1500-1000-800=-300
    #       → 触发"负桶"降级 → **整个输入侧被清空**，状态栏那几行全没了。
    #
    #   bug B（洗白负数）：筛选条件写成 `if v and v > 0`，
    #     于是结构上 `cache_write` 永远 >= 0，
    #     下面 `or cache_write < 0` 那条校验成了**死代码**。
    #     上游吐负值时被无声变成合法的 0 落库，零告警零留痕。
    #
    # 现在：先收原始值（含负数），再按"分桶可加 / 别名单选"的口径合并。
    #   ① `opencode.tokens.cache_write_5m/_1h` —— 两个 **TTL 桶**，
    #      语义上互相独立，必须相加（这是唯一可加的）
    #   ② `cache_creation_input_tokens` / `cache_write_tokens` /
    #      `cache_creation_tokens` —— 同一份量的**别名**，只取第一个出现的
    ttl_buckets: list[int] = []
    for k in ("cache_write_5m", "cache_write_1h"):
        v = as_int(oc_tok.get(k))
        if v is not None:
            ttl_buckets.append(v)

    alias_value: int | None = None
    for src in (raw, prompt_details):
        if alias_value is not None:
            break
        for k in ("cache_creation_input_tokens", "cache_write_tokens", "cache_creation_tokens"):
            v = as_int(src.get(k))
            if v is not None:
                alias_value = v
                break

    if ttl_buckets:
        # opencode 形状优先：它的 TTL 桶是真分桶
        #
        # ⚠️⚠️ 必须**逐桶查负**，不能直接 `sum()` 了事。
        #
        #     外审实测反例：`cache_write_5m=100, cache_write_1h=-50`
        #     → `sum() = 50`，负数被正数**抵消**掉了。
        #     然后 `100 + 0 + 50 == 150` 恰好通过三桶和自检，
        #     于是零告警、零 `problem`、落库一个错数。
        #
        #     "负桶校验"这个机制存在的全部意义就是不信任上游数字；
        #     只要有一个子桶是负的，这份数据就该判脏 ——
        #     两个数字一正一负，我们无法知道哪个对。
        #     实现方式：累加时**先把负桶的位置记下来**，负桶用它的原值参与
        #     求和的绝对值会让正数抵掉它 —— 所以一旦发现负桶，
        #     直接令 `cache_write` 为负（用最负的那个），确保下面
        #     `cache_write < 0` 那条校验一定能命中。
        negative_ttl = [v for v in ttl_buckets if v < 0]
        cache_write = sum(ttl_buckets) if not negative_ttl else min(negative_ttl)
    elif alias_value is not None:
        cache_write = alias_value
    else:
        cache_write = 0

    if oc_input is not None:
        uncached_input = oc_input
    elif prompt_total is not None:
        # 上游只给了 OpenAI 标准字段：`prompt_tokens` **含**缓存部分，
        # 减掉 read 与 write 才是未缓存部分。
        #
        # ⚠️ 原先只减了 `cache_read`，于是任何 `cache_write > 0` 的线路
        #    （Anthropic 的 cache_creation、部分兼容网关的 cache_write_tokens）
        #    三桶和必然 > prompt_tokens → 被判成"拆桶不自洽" → 输入侧整组置空
        #    → 状态栏那几行全部消失。缓存写入那一桶白加了。
        #    实测就是这样被抓出来的：`{prompt:1500, read:1000, create:400}`
        #    被算成 500+1000+400=1900。
        uncached_input = prompt_total - cache_read - cache_write
    else:
        uncached_input = prompt_total

    if oc_out is not None:
        output = oc_out
    if oc_reason is not None:
        reasoning = oc_reason

    # ---- 校验：**只降级，绝不抛** ----
    #
    # ⚠️⚠️ 这里曾经 `raise ValueError`，那是个 P0 缺陷（外审抓出）：
    #
    #    `normalize_usage` 由 `loop.build_step_meta` 在
    #    `append_message_full` **之前**调用，没有 try 包裹。
    #    所以上游只要出现 1 token 的统计偏差、或者换了网关口径，
    #    这个**观测字段**的校验就会抛异常 → 已经流完的整条回答
    #    永远不落库 → 用户看完的内容从历史里消失。
    #
    #    一个辅助性的状态栏，把主对话链路变成了脆弱点。
    #
    # 正确做法：观测数据不可信时**如实降级**（返回 None = 没有数据），
    # 而不是拒绝整次落库。前端按"无数据"渲染，比丢掉回答好一万倍。
    #
    # `problem` 用**列表**而不是单个字符串：多处同时降级时，
    # 单个字符串会被后一条覆盖，排障时丢掉第一条原因（外审指出）。
    # 落库时拼成 `; ` 连接的字符串，形状保持不变。
    #
    # 校验分四类：
    #   1. 负桶 —— 上游给了负数，直接判脏，整份弃用
    #   2. 拆桶不自洽 —— 弃用拆桶结果，但保留 output/reasoning
    #      （那两个字段是独立的，不该因拆桶错就一起丢）
    #   3. output/reasoning 为负 —— 同样只降级，不阻断
    #   4. reasoning > output —— 同上，只降级不阻断
    problems: list[str] = []

    if (uncached_input is not None and uncached_input < 0) or cache_read < 0 or cache_write < 0:
        detail = f"负桶：uncached={uncached_input} read={cache_read} write={cache_write}"
        problems.append(detail)
        log.warning("usage.negative_bucket", model=raw.get("model"), detail=detail)
        # 输入侧不敢用了，但 output 仍是独立的可信字段 —— 丢掉它
        # 会让状态栏少一个真实数字，那是过度反应
        uncached_input = None
        cache_read = 0
        cache_write = 0

    # ⚠️ 输出侧也要查负值 —— 原先只查了输入侧三个桶。
    #    上游给 `completion_tokens: -5` 时，它会一路落库，前端拿它算
    #    总量与 TPS（`output / decode` 变负数），显示成「-5 tok」「-12 tok/s」。
    #    负数 token 不存在，宁可说"没有数据"。
    if output is not None and output < 0:
        detail = f"负输出：output={output}"
        problems.append(detail)
        log.warning("usage.negative_output", model=raw.get("model"), detail=detail)
        output = None
    if reasoning is not None and reasoning < 0:
        detail = f"负推理：reasoning={reasoning}"
        problems.append(detail)
        log.warning("usage.negative_reasoning", model=raw.get("model"), detail=detail)
        reasoning = None

    # ⚠️ `prompt_total` 本身也要查负值（外审指出它原样泄漏进落库字典）。
    #    它是给前端对账用的锚点，负数没有意义，留着只会让下游算出更奇怪的东西。
    #    注意：这里只是把它置空，**不影响**上面的三桶自检 ——
    #    自检用的是置空前读到的原值做判断，那时已经判过了。
    if prompt_total is not None and prompt_total < 0:
        detail = f"负 prompt_total：{prompt_total}"
        problems.append(detail)
        log.warning("usage.negative_prompt_total", model=raw.get("model"), detail=detail)
        prompt_total = None

    # ⚠️ 三桶齐全时校验三桶和（原先 `and cache_write == 0` 让 write>0 直接
    #    关掉自检，实测 `input=999999, cache_write=1, prompt=100` 不抛不报）
    if (
        prompt_total is not None
        and uncached_input is not None
        and uncached_input + cache_read + cache_write != prompt_total
    ):
        detail = (
            f"拆桶不自洽：{uncached_input}+{cache_read}+{cache_write} "
            f"!= prompt_tokens={prompt_total}"
        )
        problems.append(detail)
        log.warning("usage.bucket_mismatch", model=raw.get("model"), detail=detail)
        # 拆桶不敢用了，但输出侧字段仍然可信 → 只把输入侧置空
        uncached_input = None
        cache_read = 0
        cache_write = 0

    if reasoning is not None and output is not None and reasoning > output:
        detail = f"reasoning({reasoning}) > output({output})"
        problems.append(detail)
        log.warning("usage.reasoning_exceeds_output", model=raw.get("model"), detail=detail)
        # 两个数字至少有一个错，我们分不清是哪个 → reasoning 更可疑，弃用它
        reasoning = None

    # ---- 全空：这份 usage 什么都没报，等同于"没给" ----
    #
    # ⚠️ 外审指出：`{}` 我修成 `None` 了，但**非空却没有任何有效字段**的 dict
    #    仍然会返回一份全空的字典。实测 `{"prompt_tokens": null,
    #    "completion_tokens": null}` 就是这样 —— 前端 `steps_with_usage` +1，
    #    底栏显示「0 tok」，和我修 `{}` 想解决的问题**一模一样**。
    #    所以判据不能只看"字典空不空"，要看"有没有真的读到东西"。
    nothing_read = (
        prompt_total is None
        and uncached_input is None
        and output is None
        and reasoning is None
        and cache_read == 0
        and cache_write == 0
    )

    # ⚠️⚠️ 降级到"什么都没有"时也要返回 `None` —— 不能因为 `problems` 非空就留着。
    #
    #     外审实测：`normalize_usage({"prompt_tokens": -5})` 返回一份
    #     `{uncached_input: None, output: None, cache_read: 0, cache_write: 0,
    #       problem: "负桶：...; 负 prompt_total：-5"}` 的字典。
    #
    #     它落库后，前端 `stats.ts` / `turnUsage.ts` 只判 `usage` 非空就
    #     `steps_with_usage += 1` → 底栏显示「0 tok」、展开后「— tok」。
    #     **和我修 `{}` 想消除的假 `0 tok` 完全同症状。**
    #
    #     `problem` 的排障价值靠日志保留（上面每处降级都 `log.warning` 过），
    #     不需要靠"留一个空壳字典"来实现。
    if nothing_read:
        if problems:
            log.warning("usage.all_fields_dropped", model=raw.get("model"), detail="; ".join(problems))
        return None

    return {
        "uncached_input": uncached_input,
        "cache_read": cache_read,
        "cache_write": cache_write,
        "output": output,
        "reasoning": reasoning,
        "prompt_total": prompt_total,
        "billing_source": oc_dict.get("billing_source"),
        "model": raw.get("model"),
        # 非 None 表示这份 usage 被降级过（前端可显示提示，也可忽略）。
        # 落库保留它是为了排障：事后能查出"那天为什么数字对不上"。
        # 多处降级时用 `; ` 连接 —— 保留全部原因，不只最后一条。
        "problem": "; ".join(problems) if problems else None,
    }
