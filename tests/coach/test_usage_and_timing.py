"""usage 拆桶 + 计时。

# 这个文件防的是什么

不是"函数返回了正确的字典"，而是**一批会静默说谎的数据**：

  · `prompt_tokens` 被当成未缓存输入 → 总量虚高近一倍，缓存率算出来是假的
  · `reasoning` 与 `output` 相加 → 输出翻倍
  · 首 token 只监听 `content` → 思考先于正文，TTFT 虚高数倍
  · `turn` 被当成轮次存进 meta → 100 轮单步对话算成 1 轮

这些错误的共同点：**界面照常渲染，数字全是错的**，没有任何报错。

# 基准数据从哪来

锚点全部是 2026-12 对 OpenCode Go（deepseek-v4.1-flash）实抓的真实帧，
原文抄在 `transport.normalize_usage` 的注释里。不是构造的理想输入。
"""

from __future__ import annotations

import json

import httpx

from coach.transport import chunk_from_frame, normalize_usage, stream_chat

# ============================================================
# 真实帧样本（逐字抄自实测，不要"美化"）
# ============================================================

# 缓存命中帧：连发两次字节级相同请求后的第二次
REAL_CACHE_HIT = {
    "prompt_tokens": 1367,
    "completion_tokens": 3,
    "total_tokens": 1370,
    "prompt_tokens_details": {"cached_tokens": 1280},
    "completion_tokens_details": {"reasoning_tokens": 0},
    "cost": 0,
    "opencode": {
        "billing_source": "go",
        "list_cost": 3.738e-05,
        "allowance": 2.243e-05,
        "tokens": {
            "input": 87,
            "output": 3,
            "reasoning": 0,
            "cache_read": 1280,
            "cache_write_5m": 0,
            "cache_write_1h": 0,
        },
    },
}

# 推理帧：鸡兔同笼，强制走思考
REAL_REASONING = {
    "prompt_tokens": 66,
    "completion_tokens": 86,
    "total_tokens": 152,
    "prompt_tokens_details": {"cached_tokens": 0},
    "completion_tokens_details": {"reasoning_tokens": 76},
    "cost": 0,
    "opencode": {
        "billing_source": "go",
        "tokens": {
            "input": 66,
            "output": 86,
            "reasoning": 76,
            "cache_read": 0,
            "cache_write_5m": 0,
            "cache_write_1h": 0,
        },
    },
}


# ============================================================
# 1. 拆桶口径
# ============================================================


def test_cache_hit_buckets_come_from_opencode_not_subtraction():
    """命中帧：未缓存输入取 `opencode.tokens.input`（87），不是 prompt_tokens（1367）。

    如果把 `prompt_tokens` 当未缓存输入，总量会算成
    `1367 + 1280 + 3 = 2650`（真实 1370），缓存率也从 99.4% 塌到 48%。
    这是最容易犯、最难发现的一处双算。
    """
    u = normalize_usage(REAL_CACHE_HIT)
    assert u is not None
    assert u["uncached_input"] == 87
    assert u["cache_read"] == 1280
    assert u["output"] == 3
    # 自洽锚点：上游两个桶之和必须精确等于它自己给的 prompt_tokens
    assert u["uncached_input"] + u["cache_read"] == u["prompt_total"] == 1367


def test_cache_hit_rate_formula_excludes_output():
    """缓存率分母是 prompt 侧三桶之和，不含 output。

    ⚠️ 这条测试曾经写错过：我把 `1280/1367` 手算成 99.3%，实际 93.6%。
       写测试时**手算数字是最容易出的错**，所以断言改用推导而非硬编码。

    为什么探针的 93.6% 与截图里的 99.8% 不矛盾：
        探针   prompt 1367，未缓存 87（6.4%）  → 93.6%
        截图   billed 877 万，未缓存 2.2 万（0.25%） → 99.75%
        prompt 越大，新内容占比越低，缓存率越高。两者各自自洽。

    分母若误含 output：1280/1370 = 93.43%，与此处 93.64% 在 0 位精度下
    都显示 94%，但在 1 位精度下分叉（93.6 vs 93.4）。
    """
    u = normalize_usage(REAL_CACHE_HIT)
    assert u is not None
    billed_excl_output = u["uncached_input"] + u["cache_read"] + u["cache_write"]
    billed_incl_output = billed_excl_output + u["output"]

    hit_excl = u["cache_read"] / billed_excl_output * 100
    hit_incl = u["cache_read"] / billed_incl_output * 100

    # 正确口径 = 分母不含 output
    assert round(hit_excl, 1) == 93.6
    # 错误口径确实不同（证明这条断言有区分力，不是摆设）
    assert round(hit_incl, 1) == 93.4
    assert hit_excl > hit_incl


def test_reasoning_is_subset_of_output_not_sibling():
    """`reasoning` ⊆ `output`。

    实测两帧：86 = 76 + 正文10；100 = 90 + 正文10。
    若 UI 把两者相加，输出会翻倍（86 → 162）。
    """
    u = normalize_usage(REAL_REASONING)
    assert u is not None
    assert u["output"] == 86
    assert u["reasoning"] == 76
    assert u["reasoning"] < u["output"]


def test_reasoning_zero_is_zero_not_absent():
    """上游给 0 与完全没给是两回事。

    命中帧的 `reasoning_tokens` 是 0（不是缺字段）——
    前端据此**不渲染**「（其中推理 0 tok）」，但也不该显示「无数据」。
    所以这里必须拿到 `0` 而不是 `None`。
    """
    u = normalize_usage(REAL_CACHE_HIT)
    assert u is not None
    assert u["reasoning"] == 0
    assert u["reasoning"] is not None


def test_cache_write_sums_both_ttl_buckets():
    """`cache_write` 是 5m 与 1h 两个 TTL 桶之和。

    Go 线路实测恒为 0，但字段必须能承载非零值 ——
    换到 Anthropic 那类线路时 `cache_creation_input_tokens` 是真的非零的。
    """
    raw = {
        "prompt_tokens": 100,
        "completion_tokens": 10,
        "opencode": {
            "tokens": {
                "input": 60,
                "output": 10,
                "cache_read": 20,
                "cache_write_5m": 10,
                "cache_write_1h": 10,
            }
        },
    }
    u = normalize_usage(raw)
    assert u is not None
    assert u["cache_write"] == 20
    # 60 + 20 + 20 == 100，三桶和等于 prompt_tokens
    assert u["uncached_input"] + u["cache_read"] + u["cache_write"] == 100


# ============================================================
# 2. 降级路径（没有 opencode 字段时）
# ============================================================


def test_falls_back_to_subtraction_without_opencode():
    """只有 OpenAI 标准字段时，`prompt_tokens - cached_tokens` 才是未缓存输入。

    这条是**降级**，不是首选：规范说 prompt_tokens 含 cached_tokens，
    所以减法能得出未缓存部分。但上游自己算好的值更可靠，优先用它。
    """
    u = normalize_usage(
        {
            "prompt_tokens": 1000,
            "completion_tokens": 50,
            "prompt_tokens_details": {"cached_tokens": 800},
            "completion_tokens_details": {"reasoning_tokens": 20},
        }
    )
    assert u is not None
    assert u["uncached_input"] == 200
    assert u["cache_read"] == 800
    assert u["output"] == 50
    assert u["reasoning"] == 20
    assert u["billing_source"] is None


def test_no_usage_at_all_returns_none_not_zeros():
    """上游没给 usage → `None`，不是全零字典。

    全零会被前端渲染成「本轮 0 tok」，那是凭空捏造的一次调用记录。
    `None` 才会让前端显示「无数据」。

    ⚠️ 空 dict `{}` 也必须是 `None`（外审抓出，本轮修正）。
       这一行原先写的是 `normalize_usage({}) is not None`，理由是
       "空 dict 仍是给了但全是 null"。那个语义解释站不住：
       上游发一个 `"usage": {}` 帧意味着它**什么都没报**，
       落库后前端 `steps_with_usage` 会 +1，底栏显示「0 tok」——
       和一个真实花掉 0 token 的调用无法区分。而唯一真实的
       "0 token 调用"就是空回复，那种情况下上游根本不会给 usage。
    """
    assert normalize_usage(None) is None
    assert normalize_usage({}) is None


def test_missing_details_does_not_crash():
    """缺 `prompt_tokens_details` / `completion_tokens_details` 不能抛。"""
    u = normalize_usage({"prompt_tokens": 10, "completion_tokens": 2})
    assert u is not None
    assert u["cache_read"] == 0
    assert u["reasoning"] is None


# ============================================================
# 3. 自检断言（脏数据入库前就炸）
# ============================================================


def test_inconsistent_buckets_degrade_not_raise():
    """拆桶不自洽 → **降级**，绝不抛异常。

    ⚠️⚠️ 这里原先是 `pytest.raises(ValueError)`。那是个 P0 缺陷（外审抓出）：
       `normalize_usage` 由 `build_step_meta` 在落库**之前**调用且无 try，
       所以抛异常 = 已经流完的整条回答永远不落库。
       一个观测字段的校验，把主对话链路变成了脆弱点。

    现在正确行为：输入侧置空（不敢用了），输出侧保留（它仍可信），
    并在 `problem` 里记下原因供事后排障。
    """
    bad = {
        "prompt_tokens": 100,
        "completion_tokens": 5,
        "prompt_tokens_details": {"cached_tokens": 80},
        # 50 + 80 = 130 ≠ 100
        "opencode": {"tokens": {"input": 50, "output": 5, "cache_read": 80}},
    }
    u = normalize_usage(bad)
    assert u is not None, "不能整份丢弃 —— output 仍然可信"
    assert u["uncached_input"] is None, "不可信的输入侧要置空"
    assert u["output"] == 5, "输出侧不受拆桶错误影响"
    assert u["problem"] is not None and "不自洽" in u["problem"]


def test_reasoning_exceeding_output_degrades():
    """`reasoning > output` → 弃用 reasoning，保留 output，不抛。

    两个数字至少有一个错，我们分不清是哪个；`output` 是计费口径的
    主字段，更可信，所以弃 `reasoning`。
    """
    bad = {
        "prompt_tokens": 10,
        "completion_tokens": 5,
        "completion_tokens_details": {"reasoning_tokens": 50},
    }
    u = normalize_usage(bad)
    assert u is not None
    assert u["output"] == 5
    assert u["reasoning"] is None
    assert u["problem"] is not None and "reasoning" in u["problem"]


def test_negative_bucket_never_persisted():
    """负桶不能进库 —— 实跑会算出 uncached_input=-1180 而自检恒真。

    ⚠️ 外审复现：`prompt_tokens=100, cached_tokens=1280` 走减法分支得
       `uncached = 100 - 1280 = -1180`，而 `-1180 + 1280 == 100`
       让"三桶和 == prompt_total"的断言**恰好成立**，脏数据静默入库。
    """
    u = normalize_usage(
        {"prompt_tokens": 100, "completion_tokens": 10, "prompt_tokens_details": {"cached_tokens": 1280}}
    )
    assert u is not None
    assert u["uncached_input"] is None, "负数绝不能落库"
    assert u["problem"] is not None and "负桶" in u["problem"]


def test_cache_write_nonzero_still_validated():
    """`cache_write > 0` 时自检不能关闭。

    ⚠️ 外审复现：原实现的条件里有 `and cache_write == 0`，
       于是 `input=999999, cache_write=1, prompt=100` 完全不报错。
    """
    u = normalize_usage(
        {
            "prompt_tokens": 100,
            "completion_tokens": 10,
            "opencode": {
                "tokens": {"input": 999999, "output": 10, "cache_read": 0, "cache_write_5m": 1}
            },
        }
    )
    assert u is not None
    assert u["uncached_input"] is None
    assert u["problem"] is not None and "不自洽" in u["problem"]


# ============================================================
# 4. 计时
# ============================================================


# ============================================================
# 4. 计时：必须**真的驱动 stream_chat**
# ============================================================
#
# ⚠️⚠️ 这一节重写过一次。原先的两个测试是这样写的：
#
#     ch = StreamChunk(reasoning="思考中")
#     visible = bool(ch.text or ch.reasoning or ch.tool_args or ch.tool_meta)
#     assert visible is True
#
#     也就是说：把 `stream_chat` 里的判定逻辑**抄进测试体**，
#     然后断言它自己为真。把 `stream_chat` 的首 token 计时全删光，
#     这两条依然全绿 —— 它们测的是测试自己的算术。
#
# 这是最坏的一种测试：看起来在保护一个不变量，实际什么都没保护。
# 现在改成走真实 HTTP 流（httpx.MockTransport），断言 `ttft_ms`。


def _sse(frames: list[dict]) -> bytes:
    """把帧列表拼成 SSE 字节流。"""
    return ("".join(f"data: {json.dumps(f, ensure_ascii=False)}\n\n" for f in frames) + "data: [DONE]\n\n").encode()


async def _run_stream(frames: list[dict], **kwargs):
    """驱动一次真实 `stream_chat`，返回 AssembledReply。

    用 MockTransport 而不是真上游：要精确控制帧序与内容。
    """
    transport = httpx.MockTransport(lambda request: httpx.Response(200, content=_sse(frames)))
    async with httpx.AsyncClient(transport=transport) as client:
        outcome = await stream_chat(
            client, "http://upstream.test/v1/chat/completions", {}, {}, **kwargs
        )
    assert outcome.ok is True, outcome.error_detail
    assert outcome.reply is not None
    return outcome.reply


async def test_first_token_is_reasoning_not_content():
    """首 token 由 `reasoning_content` 触发 —— 走真实 stream_chat 验证。

    ⚠️ 实测（鸡兔同笼那条）：思考先于正文，28 帧里前面全是
    `reasoning_content`。若等到 `content` 才记首 token，
    TTFT 会把整段思考时间算进去（实测虚高数倍）。
    """
    frames = [
        {"choices": [{"delta": {"reasoning_content": "先想"}}]},
        {"choices": [{"delta": {"reasoning_content": "再想"}}]},
        # 正文在很久之后才来。为了能区分，中间插入大量 reasoning 帧。
        *[{"choices": [{"delta": {"reasoning_content": "想"}}]} for _ in range(20)],
        {"choices": [{"delta": {"content": "答案"}}]},
        {"choices": [{"delta": {}, "finish_reason": "stop"}], "usage": {"prompt_tokens": 10, "completion_tokens": 2}},
    ]
    # ⚠️ 不能用 "ttft_ms < llm_ms" 来判 —— MockTransport 秒回，
    #    两个值都被 int() 截成 0，差值不可见。
    #    改用**帧级证据**：拦截 on_chunk，看哪个 chunk 被标了首 token 时刻。
    seen: list[tuple[str, bool]] = []

    def on_chunk(ch) -> None:
        kind = "reasoning" if ch.reasoning else ("text" if ch.text else "other")
        seen.append((kind, ch.first_token_monotonic is not None))

    reply = await _run_stream(frames, on_chunk=on_chunk)

    assert reply.text == "答案"
    assert reply.ttft_ms is not None, "首 token 时间必须被记录"
    # 第一个被标记的 chunk 必须是 reasoning 帧
    flagged = [i for i, (_, f) in enumerate(seen) if f]
    assert flagged, "至少有一帧被标为首 token"
    first_kind = seen[flagged[0]][0]
    assert first_kind == "reasoning", f"首 token 应由 reasoning 触发，实际：{first_kind}"


async def test_frame_with_only_finish_is_not_first_token():
    """末帧带 finish/usage 但无内容 —— 不能算首 token。

    ⚠️ 这帧 `empty()` 返回 False（有 finish/usage），会进 `emit`。
    如果按"非空帧"判首 token，空回复的 TTFT 会等于 0
    （末帧立即到达），看起来像"模型瞬间响应"，实际是一个字都没输出。
    """
    frames = [
        # 一个字都没有，只有末帧
        {"choices": [{"delta": {}, "finish_reason": "stop"}], "usage": {"prompt_tokens": 5, "completion_tokens": 0}},
    ]
    reply = await _run_stream(frames)

    assert reply.text == ""
    # 没有任何可见增量 → 不该有首 token 时间
    assert reply.ttft_ms is None
    assert reply.decode_ms is None
    # 但总耗时照样有值
    assert reply.llm_ms is not None


async def test_tool_meta_counts_as_first_token():
    """工具调用首帧（只有 id/name，arguments 是空串）也算首 token。

    这条来自 `StreamChunk.empty()` 文档里记的那次事故：
    首帧 `arguments` 为空 → 被误判成空帧丢弃 → 工具的 id/name 丢失。
    计时侧同理：工具调用的首帧必须算作"模型开始响应了"。
    """
    frames = [
        {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "c1", "function": {"name": "echo", "arguments": ""}}]}}]},
        {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": "{}"}}]}}]},
        {"choices": [{"delta": {}, "finish_reason": "tool_calls"}]},
    ]
    reply = await _run_stream(frames)

    assert reply.tool_calls != []
    assert reply.ttft_ms is not None


def test_timing_identity_holds():
    """`llm_ms == ttft_ms + decode_ms`（误差 ≤1ms，整型取整）。

    ⚠️ 允许 1ms 误差：两次 `int()` 截断的方向可能不同。
    """
    from coach.transport import StreamChunk, assemble_with_timing
    import time as _t

    t0 = _t.monotonic()
    chunks = [
        StreamChunk(text="你"),
        StreamChunk(text="好"),
    ]
    chunks[0].first_token_monotonic = t0 + 0.1
    reply = assemble_with_timing(chunks, t0)

    assert reply.llm_ms is not None
    assert reply.ttft_ms is not None
    assert reply.decode_ms is not None
    assert abs(reply.llm_ms - (reply.ttft_ms + reply.decode_ms)) <= 1


def test_no_first_token_leaves_ttft_none():
    """空回复（一个可见增量都没有）→ ttft/decode 为 None，llm_ms 照样有值。

    编一个 0 会让 TPS 计算除零，也会让「首 token 平均」被 0 拉低。
    """
    from coach.transport import assemble_with_timing
    import time as _t

    t0 = _t.monotonic()
    reply = assemble_with_timing([], t0)
    assert reply.ttft_ms is None
    assert reply.decode_ms is None
    assert reply.llm_ms is not None


def test_usage_and_finish_in_same_frame():
    """末帧同时带 `finish_reason` 与 `usage`，`delta` 为空对象。

    实测形状（OpenCode Go）：
        {"choices":[{"delta":{},"finish_reason":"stop"}],"usage":{...}}
    解析器必须两种都认：同帧到，或随后单独一帧 `choices: []`。
    """
    frame = {
        "choices": [{"delta": {}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 2},
    }
    ch = chunk_from_frame(frame)
    assert ch.finish == "stop"
    assert ch.usage == {"prompt_tokens": 10, "completion_tokens": 2}


def test_usage_in_separate_frame_without_choices():
    """usage 以 `choices: []` 单独一帧到达也要能收（OpenAI 规范的常见形状）。"""
    frame = {"choices": [], "usage": {"prompt_tokens": 10, "completion_tokens": 2}}
    ch = chunk_from_frame(frame)
    assert ch.usage == {"prompt_tokens": 10, "completion_tokens": 2}
    assert ch.finish is None


# ============================================================
# 5. build_step_meta：绝不写 turn，但必须写 step
# ============================================================


def test_build_step_meta_has_no_turn_field():
    """`meta` 里绝不能有 `turn`，但**必须有 `step`**。

    [loop.py] 的 `turn` 每次 Run 从 1 重算，语义是 DSH 的 `step`
    （DSH 的 turn = 一次提问 + 它的全部步骤）。
    存进 meta 后如果有人用 `Set(turn).size` 算轮数，100 轮单步对话
    会永远显示「1 轮 100 步」—— 不崩、不报错、数字全错。

    ⚠️ 但**步号本身是有信息的**：将来要把用量定位到"第 3 轮第 2 步"
       就必须有它。所以改名的不是这个信息，而是字段名：
       `turn` → `step`（与它真实的语义一致）。
       轮数继续由 `run_id` 去重得出（`run_id` 已在 Message 上）。

       这两个断言必须**一起**存在 —— 只断言"没有 turn"的话，
       把字段彻底删掉也能通过，而那会丢掉步号。
    """
    from coach.loop import build_step_meta
    from coach.transport import AssembledReply

    reply = AssembledReply(text="hi", usage=REAL_CACHE_HIT, llm_ms=1200, ttft_ms=300, decode_ms=900)
    meta = build_step_meta(reply, "deepseek-v4.1-flash", step=2)
    assert meta is not None
    assert "turn" not in meta
    assert meta["step"] == 2
    assert "usage" in meta and "timing" in meta


def test_build_step_meta_fills_model_when_upstream_omits_it():
    """上游 usage 里没有 model 字段（它在帧的顶层），meta 要补上。"""
    from coach.loop import build_step_meta
    from coach.transport import AssembledReply

    reply = AssembledReply(text="hi", usage=REAL_CACHE_HIT, llm_ms=1)
    meta = build_step_meta(reply, "deepseek-v4.1-flash", step=1)
    assert meta is not None
    assert meta["usage"]["model"] == "deepseek-v4.1-flash"


def test_build_step_meta_without_usage_keeps_timing():
    """上游没给 usage 时只写 timing，不编造 token 数字。"""
    from coach.loop import build_step_meta
    from coach.transport import AssembledReply

    reply = AssembledReply(text="hi", usage=None, llm_ms=500, ttft_ms=100, decode_ms=400)
    meta = build_step_meta(reply, "m", step=1)
    assert meta is not None
    assert meta["usage"] is None
    assert meta["timing"]["llm_ms"] == 500


# ============================================================
# 3b. 本轮修正的三个降级缺口
# ============================================================


def test_empty_usage_dict_returns_none():
    """`{}` → `None`（不是全空字典）。

    ⚠️ 原先这里断言的是 `is not None`，理由是"空 dict 仍是给了但全是 null"。
       那个理由站不住：上游发 `"usage": {}` 意味着**什么都没报**。
       落库后前端 `steps_with_usage` 会 +1，底栏显示「0 tok」——
       和一个真实花掉 0 token 的调用无法区分。

       唯一真实的"0 token 调用"是空回复，而那种情况上游根本不给 usage 帧。
    """
    assert normalize_usage({}) is None


def test_negative_output_degrades_not_leaks():
    """`completion_tokens: -5` 必须降级成 None。

    ⚠️ 原先只校验了输入侧三个桶，输出侧的负值会一路落库：
      前端拿它算总量（偏小）和 TPS（`output/decode` 变负数），
      显示成「-5 tok」「-12 tok/s」。负数 token 不存在。
    """
    u = normalize_usage({"prompt_tokens": 100, "completion_tokens": -5})
    assert u is not None, "不该整份丢弃 —— 输入侧仍然可用"
    assert u["output"] is None, "负输出必须置空"
    assert u["uncached_input"] == 100
    assert u["problem"] is not None and "负输出" in u["problem"]


def test_negative_reasoning_degrades_not_leaks():
    """`reasoning_tokens` 为负同样置空（不影响 output）。"""
    u = normalize_usage(
        {
            "prompt_tokens": 100,
            "completion_tokens": 20,
            "completion_tokens_details": {"reasoning_tokens": -3},
        }
    )
    assert u is not None
    assert u["output"] == 20
    assert u["reasoning"] is None
    assert u["problem"] is not None and "负推理" in u["problem"]


def test_anthropic_cache_creation_is_counted():
    """Anthropic 形状的 `cache_creation_input_tokens` 必须进 `cache_write`。

    ⚠️ 注释里早就写着"cache_write 字段保留是因为别的线路（如 Anthropic 的
       cache_creation_input_tokens）非零"，但代码**只读了 opencode.tokens** ——
       那段注释是个空头承诺：真走 Anthropic 形状时这一桶恒为 0，
       前端整个「缓存写入」行消失（而且没有任何报错）。
    """
    u = normalize_usage(
        {
            "prompt_tokens": 1_500,
            "completion_tokens": 10,
            "cache_read_input_tokens": 1_000,
            "cache_creation_input_tokens": 400,
            "prompt_tokens_details": {"cached_tokens": 1_000},
        }
    )
    assert u is not None
    assert u["cache_write"] == 400, u
    # 三桶和必须自洽：prompt_tokens 含 read 与 write，
    # 所以未缓存 = 1500 - 1000 - 400 = 100。
    #
    # ⚠️ 原先只减 `cache_read`，算出 500 + 1000 + 400 = 1900 ≠ 1500
    #    → 被判成"拆桶不自洽" → 输入侧整组置空 → 状态栏那几行全消失。
    #    缓存写入那一桶白加了。
    assert u["uncached_input"] == 100, u
    assert u["problem"] is None, u


def test_cache_write_tokens_variant_is_counted():
    """部分 OpenAI 兼容网关用 `prompt_tokens_details.cache_write_tokens`。

    ⚠️⚠️ 这条原先是**会说谎的测试**，外审变异验证抓出来的：
       测试名写着 `is_counted`，传入的却是 `cache_write_tokens: 0`，
       断言 `cache_write == 0`。于是把 `transport.py` 里读
       `prompt_details` / `cache_write_tokens` / `cache_creation_tokens`
       的那一整块**删掉，35 条后端 usage 测试全绿**。

       这正是我最经典的失败模式（所有 fixture 的 cache_write 都是 0）。
       现在改成**非零值**：删掉读取代码必然红。
    """
    u = normalize_usage(
        {
            "prompt_tokens": 120,
            "completion_tokens": 5,
            "prompt_tokens_details": {"cached_tokens": 20, "cache_write_tokens": 35},
        }
    )
    assert u is not None, u
    assert u["cache_write"] == 35, u
    # 三桶和必须自洽：prompt 含 read 与 write → 未缓存 = 120 - 20 - 35 = 65
    assert u["uncached_input"] == 65, u
    assert u["problem"] is None, u


def test_opencode_cache_write_wins_over_anthropic_field():
    """两种形状同时出现时，`opencode.tokens` 优先（各线路不该混算）。"""
    u = normalize_usage(
        {
            "prompt_tokens": 500,
            "completion_tokens": 5,
            "cache_creation_input_tokens": 999,
            "opencode": {"tokens": {"input": 400, "cache_read": 50, "cache_write_5m": 50}},
        }
    )
    assert u is not None
    # 400 + 50 + 50 = 500，与 prompt_tokens 自洽
    assert u["uncached_input"] == 400
    assert u["cache_write"] == 50
    assert u["problem"] is None


# ============================================================
# 3c. 外审打回的四处：别名双算 / 洗白负数 / 全空 dict / 负 prompt_total
# ============================================================


def test_cache_write_alias_is_not_double_counted():
    """同一份量被镜像到顶层和 details 两处时，**只能算一次**。

    ⚠️ 外审实测反例：常见网关会把 cache_creation 同时写进顶层
       `cache_creation_input_tokens` 和 `prompt_tokens_details.cache_write_tokens`。
       我原先用 `cache_write += v` 遍历三个别名，注释却写"按优先级"——
       结果是 400 变成 800 → uncached 算出 -300 → 触发负桶降级 →
       **整个输入侧被清空**，状态栏那几行全消失。
    """
    u = normalize_usage(
        {
            "prompt_tokens": 1500,
            "completion_tokens": 10,
            "cache_creation_input_tokens": 400,
            "prompt_tokens_details": {"cached_tokens": 1000, "cache_write_tokens": 400},
        }
    )
    assert u is not None
    assert u["cache_write"] == 400, f"别名被双算了：{u}"
    assert u["uncached_input"] == 100, u
    assert u["problem"] is None, u


def test_negative_cache_write_is_not_silently_washed():
    """负的 cache_write 必须被 L696 的负桶校验识别，不能悄悄变成 0。

    ⚠️ 原先读取处写 `if v and v > 0`，结构上 `cache_write` 永远 >= 0，
       于是 `or cache_write < 0` 成了**死代码**。上游吐负值时
       被无声洗白成合法的 0 落库，零告警零留痕。
    """
    u = normalize_usage({"prompt_tokens": 100, "completion_tokens": 10, "cache_creation_input_tokens": -50})
    assert u is not None
    assert u["problem"] is not None and "负桶" in u["problem"], u
    # 输入侧降级（不敢用），但输出侧保留
    assert u["uncached_input"] is None
    assert u["output"] == 10


def test_negative_cache_write_in_opencode_bucket_also_caught():
    """opencode 的 TTL 桶里出现负数，同样要被识别。"""
    u = normalize_usage(
        {
            "prompt_tokens": 100,
            "opencode": {"tokens": {"input": 100, "output": 10, "cache_read": 0, "cache_write_5m": -50}},
        }
    )
    assert u is not None
    assert u["problem"] is not None and "负桶" in u["problem"], u


def test_dict_with_no_valid_fields_returns_none():
    """非空 dict、但没有任何有效 token 字段 → `None`（等同于没给）。

    ⚠️ 外审指出：我把 `{}` 修成 `None` 了，却漏了"非空但全空"的形状。
       实测 `{"prompt_tokens": null, "completion_tokens": null}` 会返回一份
       全空字典 → 前端 `steps_with_usage` +1 → 底栏显示「0 tok」，
       和我修 `{}` 想解决的问题**一模一样**。
    """
    assert normalize_usage({"prompt_tokens": None, "completion_tokens": None}) is None
    assert normalize_usage({"cost": 0}) is None
    assert normalize_usage({"foo": "bar"}) is None


def test_negative_prompt_total_does_not_leak():
    """负的 `prompt_total` 不能原样进落库字典（它是前端对账的锚点）。"""
    u = normalize_usage({"prompt_tokens": -10, "completion_tokens": 5})
    assert u is not None
    assert u["prompt_total"] is None, u
    assert u["problem"] is not None and "负 prompt_total" in u["problem"], u


def test_multiple_problems_are_all_kept():
    """多处降级时，`problem` 不能只留最后一条。

    ⚠️ 原先 `problem` 是单个字符串、每处降级都覆盖写，
       同时出现负输入 + 负输出时会丢掉第一条原因（外审指出）。
    """
    u = normalize_usage(
        {
            "prompt_tokens": 100,
            "completion_tokens": -5,
            "completion_tokens_details": {"reasoning_tokens": -3},
        }
    )
    assert u is not None
    assert u["problem"] is not None
    assert "负输出" in u["problem"], u["problem"]
    assert "负推理" in u["problem"], u["problem"]
    # 两条原因都在，用 '; ' 分隔
    assert ";" in u["problem"], u["problem"]


# ============================================================
# 3d. 第四轮外审打回的两处
# ============================================================


def test_ttl_buckets_negative_cancellation_is_caught():
    """一个 TTL 桶正、一个负时，负数不能被正数**抵消**掉。

    ⚠️ 外审实测反例：`cache_write_5m=100, cache_write_1h=-50`
       → `sum() = 50`，负数消失。而 `100 + 0 + 50 == 150` 恰好通过
       三桶和自检，于是零告警、零 `problem`、落库一个错数。

    "负桶校验"存在的全部意义就是不信任上游数字 ——
    两个数一正一负，我们无法知道哪个对，只能判脏。
    """
    u = normalize_usage(
        {
            "prompt_tokens": 150,
            "completion_tokens": 10,
            "opencode": {
                "tokens": {
                    "input": 100,
                    "output": 10,
                    "cache_read": 0,
                    "cache_write_5m": 100,
                    "cache_write_1h": -50,
                }
            },
        }
    )
    assert u is not None
    assert u["problem"] is not None and "负桶" in u["problem"], u
    assert u["uncached_input"] is None, "输入侧必须降级"


def test_ttl_buckets_both_positive_still_sum():
    """两个 TTL 桶都为正时，必须照常相加（别把修 bug 修成新 bug）。"""
    u = normalize_usage(
        {
            "prompt_tokens": 150,
            "completion_tokens": 10,
            "opencode": {
                "tokens": {
                    "input": 100,
                    "output": 10,
                    "cache_read": 0,
                    "cache_write_5m": 30,
                    "cache_write_1h": 20,
                }
            },
        }
    )
    assert u is not None
    assert u["cache_write"] == 50, u
    assert u["uncached_input"] == 100, u
    assert u["problem"] is None, u


def test_all_fields_dropped_returns_none_even_with_problem():
    """降级到"什么都没有"时必须返回 `None`，不能因为 `problems` 非空就留空壳。

    ⚠️ 外审实测：`{"prompt_tokens": -5}` 原先返回
       `{uncached_input: None, output: None, cache_read: 0, cache_write: 0,
         problem: "负桶：…; 负 prompt_total：-5"}`
       —— 一个非空字典。落库后前端只判 `usage` 非空就 `steps_with_usage += 1`
       → 底栏显示「0 tok」、展开后「— tok」，**和我修 `{}` 想消除的假 0 tok
       完全同症状**。

    `problem` 的排障价值靠日志（每处降级都 `log.warning`），
    不需要靠"留一个空壳字典"实现。
    """
    assert normalize_usage({"prompt_tokens": -5}) is None
    # 输出侧也被负值清空的情形
    assert normalize_usage({"completion_tokens": -3}) is None
    # 但只丢输入侧、输出侧仍有真实值时，必须保留
    u = normalize_usage({"prompt_tokens": -5, "completion_tokens": 7})
    assert u is not None
    assert u["output"] == 7
