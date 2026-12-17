"""传输层测试：三态语义 + 流式组装。

## 这个文件的核心是**异常 → 三态的映射**

这不是风格问题。映射错的后果是具体的：

  `ReadTimeout` 被判成 `False`（确定失败）
    → 上层重试
    → 而那次请求**可能已在上游执行完**
    → 重复副作用

所以这里的每条断言都指向一个**具体会造成的伤害**，不是"应该返回 X"。

## 装配测试用 `httpx.MockTransport`

不用起真服务器：`MockTransport` 能精确控制返回什么、在哪一步抛什么异常。
这比"连一个真上游再断网"可复现得多。
"""

from __future__ import annotations

import json

import httpx
import pytest

from coach.transport import (
    AssembledReply,
    StreamOutcome,
    assemble,
    chunk_from_frame,
    classify_exception,
    parse_sse_data_line,
    stream_chat,
)

URL = "http://upstream.test/v1/chat/completions"


# ============================================================
# 1. 异常 → 三态映射
# ============================================================


def test_connect_errors_are_definitely_not_sent():
    """连接阶段的错误 → `(False, False)`：请求字节一个都没出去。"""
    for exc in (
        httpx.ConnectError("refused"),
        httpx.ConnectTimeout("handshake timeout"),
        httpx.UnsupportedProtocol("ftp://x"),
        httpx.InvalidURL("::"),
    ):
        sent, ok = classify_exception(exc)
        assert (sent, ok) == (False, False), f"{type(exc).__name__} 映射错了"


def test_post_connect_errors_are_unconfirmed():
    """**连接已建立之后**的错误 → `(True, None)`：可能已被上游处理。

    这一条是整份文件里最重要的一条。它守的是"重试会不会造成重复"。
    """
    for exc in (
        httpx.ReadTimeout("slow"),
        httpx.WriteTimeout("stuck"),
        httpx.RemoteProtocolError("peer closed"),
        httpx.ReadError("reset"),
        httpx.WriteError("broken pipe"),
    ):
        sent, ok = classify_exception(exc)
        assert (sent, ok) == (True, None), f"{type(exc).__name__} 映射错了"


def test_read_timeout_is_explicitly_classified():
    """`ReadTimeout` 必须**显式**落在"已建立"列表里，不是靠未知分支兜底。

    变异测试发现的：我把 ReadTimeout 从 _MAYBE_SENT_EXC 里删掉，
    26 条测试**全绿** —— 因为未知分支也返回 (True, None)，恰好一样。
    "巧合正确"和"设计正确"的区别：前者在未来的实现调整中随时会失效。

    判据：直接检查它属于哪个显式集合。
    """
    from coach import transport as T

    assert httpx.ReadTimeout in T._MAYBE_SENT_EXC, (
        "ReadTimeout 不在 _MAYBE_SENT_EXC 里 —— 它现在靠未知分支兜底，"
        "那是巧合正确"
    )
    assert httpx.ConnectError in T._NOT_SENT_EXC
    # 两个集合不能有交集（有交集时 isinstance 顺序决定结果，隐蔽）
    assert not (set(T._NOT_SENT_EXC) & set(T._MAYBE_SENT_EXC))


def test_unknown_exception_is_unconfirmed_not_failure():
    """未知异常 → `(True, None)`，**不能**是 `(False, False)`。

    理由：返回 False 等于声称"我确定没发出去"。而我们对未知异常
    根本没有这个把握。宁可选保守的那个。

    ⚠️ 这条是人类直觉最容易写反的地方：直觉上"出错了就是 False"。
    """
    sent, ok = classify_exception(RuntimeError("谁知道发生了什么"))
    assert (sent, ok) == (True, None)


def test_sent_false_implies_ok_false():
    """不变量：`sent=False` 时 `ok` 必须是 `False`，不能是 `None`。

    这个组合 (`sent=False, ok=None`) 在语义上无意义：
    既然确定没发出去，就没有"未确认"这回事。
    允许它存在，会让上层写出 `if ok is None: 重试` 的代码，
    而实际根本没发过 —— 重试逻辑因此变得不可推理。
    """
    for exc in (
        httpx.ConnectError("x"),
        httpx.ReadTimeout("y"),
        RuntimeError("z"),
    ):
        sent, ok = classify_exception(exc)
        if not sent:
            assert ok is False, f"{type(exc).__name__}: sent=False 但 ok={ok!r}"


def test_stream_outcome_rejects_broken_invariant():
    """`StreamOutcome` 在**构造时**就拒绝破坏不变量。

    不依赖调用方自觉 —— 数据库层用 CHECK 约束，这里用 __post_init__。
    """
    with pytest.raises(ValueError, match="不变量被破坏"):
        StreamOutcome(sent=False, ok=None)
    # 反向控制：合法组合必须能构造
    assert StreamOutcome(sent=False, ok=False).sent is False
    assert StreamOutcome(sent=True, ok=None).ok is None


def test_ok_true_requires_reply():
    """ok=True 却没有结果 = 逻辑错误，构造时炸。"""
    with pytest.raises(ValueError, match="ok=True 却没有 reply"):
        StreamOutcome(sent=True, ok=True, reply=None)


# ============================================================
# 2. 流帧解析
# ============================================================


def test_parse_done_and_blank():
    assert parse_sse_data_line("data: [DONE]") is None
    assert parse_sse_data_line("") is None
    assert parse_sse_data_line("   ") is None


def test_parse_plain_data_prefix():
    obj = parse_sse_data_line('data: {"choices":[]}')
    assert obj == {"choices": []}


def test_parse_malformed_json_raises():
    """结构性错误要显式报错，不静默跳过。

    静默的后果：回答莫名其妙变短，没有人知道为什么。
    """
    with pytest.raises(ValueError, match="不是合法 JSON"):
        parse_sse_data_line("data: {broken")


def test_parse_non_object_raises():
    with pytest.raises(ValueError, match="不是对象"):
        parse_sse_data_line("data: [1,2,3]")


# ============================================================
# 3. 增量组装：工具参数跨片拼接
# ============================================================


def test_tool_args_concatenate_across_chunks():
    """工具参数**只拼字符串**，最后一次性 json.loads。

    这是最容易写错的地方：每片都 json.loads 会在 `{"ci` 上抛；
    "聪明地"合并 dict 会在嵌套对象跨片时错。
    """
    frames = [
        {"choices": [{"delta": {"tool_calls": [
            {"index": 0, "id": "c1", "function": {"name": "get_weather", "arguments": '{"ci'}}
        ]}}]},
        {"choices": [{"delta": {"tool_calls": [
            {"index": 0, "function": {"arguments": 'ty":'}}
        ]}}]},
        {"choices": [{"delta": {"tool_calls": [
            {"index": 0, "function": {"arguments": '"北京"}'}}
        ]}}]},
    ]
    chunks = [chunk_from_frame(f) for f in frames]
    reply = assemble(chunks)

    assert len(reply.tool_calls) == 1
    tc = reply.tool_calls[0]
    assert tc["id"] == "c1"
    assert tc["function"]["name"] == "get_weather"
    raw = tc["function"]["arguments"]
    assert raw == '{"city":"北京"}'
    # 关键：拼完必须是合法 JSON（这正是"只拼字符串"要保证的）
    assert json.loads(raw) == {"city": "北京"}


def test_partial_fragment_is_not_valid_json_alone():
    """**每一片单独看都不是合法 JSON** —— 任何"每片都 loads"的实现会炸。

    这条测试是为变异测试补的：我最初写"聪明错法"变异时写错了，
    所以变异没被发现。真正要钉住的是：单片 `{"ci` 单独 loads 必然抛
    `JSONDecodeError`。任何在 chunk_from_frame / assemble 里对单片
    做 json.loads 的实现，都会在这条上抛异常。
    """
    frags = ['{"ci', 'ty":', '"北京"}']
    # 逐片验证：单片单独 loads 必须失败
    for f in frags:
        with pytest.raises(json.JSONDecodeError):
            json.loads(f)
    # 拼起来必须成功
    assert json.loads("".join(frags)) == {"city": "北京"}

    # 走完整链路：不允许抛
    frames = [
        {"choices": [{"delta": {"tool_calls": [
            {"index": 0, "id": "c", "function": {"name": "g", "arguments": f}}
        ]}}]}
        for f in frags
    ]
    reply = assemble([chunk_from_frame(f) for f in frames])
    assert json.loads(reply.tool_calls[0]["function"]["arguments"]) == {"city": "北京"}


def test_nested_object_across_chunks():
    """嵌套对象跨片也必须对 —— dict 合并版本会在这里错。"""
    frags = ['{"a":', '{"b":', '1}}']
    frames = [
        {"choices": [{"delta": {"tool_calls": [
            {"index": 0, "id": "c", "function": {"name": "f", "arguments": f}}
        ]}}]}
        for f in frags
    ]
    reply = assemble([chunk_from_frame(f) for f in frames])
    raw = reply.tool_calls[0]["function"]["arguments"]
    assert json.loads(raw) == {"a": {"b": 1}}


def test_multiple_tool_calls_sorted_by_index():
    """多个工具调用按 index 升序输出。"""
    frames = [
        {"choices": [{"delta": {"tool_calls": [
            {"index": 1, "id": "b", "function": {"name": "f2", "arguments": "{}"}}
        ]}}]},
        {"choices": [{"delta": {"tool_calls": [
            {"index": 0, "id": "a", "function": {"name": "f1", "arguments": "{}"}}
        ]}}]},
    ]
    reply = assemble([chunk_from_frame(f) for f in frames])
    assert [tc["id"] for tc in reply.tool_calls] == ["a", "b"]


def test_text_across_chunks():
    frames = [
        {"choices": [{"delta": {"content": "你"}}]},
        {"choices": [{"delta": {"content": "好"}}]},
    ]
    reply = assemble([chunk_from_frame(f) for f in frames])
    assert reply.text == "你好"


def test_usage_before_finish():
    """`usage` 与 `finish` 都要保留；顺序是协议约定（usage 先）。"""
    frames = [
        {"choices": [{"delta": {"content": "x"}}]},
        {"choices": [{"finish_reason": "stop", "delta": {}}], "usage": {"total_tokens": 9}},
    ]
    reply = assemble([chunk_from_frame(f) for f in frames])
    assert reply.finish == "stop"
    assert reply.usage == {"total_tokens": 9}


def test_finish_none_when_upstream_never_sent_it():
    """上游没给 finish → `finish is None`，**不伪造 'stop'**。

    DSH 的 `get finish()` 在这种情况下返回 `{kind:'stop'}`。
    那是有害的默认值：把"上游没说完就断了"伪装成"正常结束"，
    于是调用方以为可以继续下一轮，而实际上这一轮是不完整的。
    我们保留 None，让调用方显式处理。
    """
    chunks = [chunk_from_frame({"choices": [{"delta": {"content": "半句"}}]})]
    reply = assemble(chunks)
    assert reply.finish is None
    assert reply.text == "半句"


def test_tool_call_message_shape():
    """组装出的 assistant 消息形状必须能直接发回上游。"""
    frames = [
        {"choices": [{"delta": {"content": "我来查"}}]},
        {"choices": [{"delta": {"tool_calls": [
            {"index": 0, "id": "c1", "function": {"name": "f", "arguments": "{}"}}
        ]}}]},
    ]
    reply = assemble([chunk_from_frame(f) for f in frames])
    msg = reply.to_message()
    assert msg["role"] == "assistant"
    assert msg["content"] == "我来查"
    assert msg["tool_calls"][0]["id"] == "c1"


def test_empty_content_present_in_message():
    """有 tool_calls 时 content 是空串，但**键必须在**。

    省略 content 键会让某些 OpenAI 兼容层拒绝请求。
    """
    frames = [{"choices": [{"delta": {"tool_calls": [
        {"index": 0, "id": "c", "function": {"name": "f", "arguments": "{}"}}
    ]}}]}]
    msg = assemble([chunk_from_frame(f) for f in frames]).to_message()
    assert "content" in msg
    assert msg["content"] == ""


# ============================================================
# 4. 端到端：MockTransport 制造真实故障
# ============================================================


def _client(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


async def test_stream_success_collects_all_chunks():
    body = (
        'data: {"choices":[{"delta":{"content":"你"}}]}\n\n'
        'data: {"choices":[{"delta":{"content":"好"}}]}\n\n'
        'data: {"choices":[{"finish_reason":"stop","delta":{}}]}\n\n'
        "data: [DONE]\n\n"
    ).encode()

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=body)

    async with _client(handler) as c:
        out = await stream_chat(c, URL, {"messages": []}, {})

    assert out.sent is True
    assert out.ok is True
    assert out.reply is not None
    assert out.reply.text == "你好"
    assert out.reply.finish == "stop"


async def test_stream_connect_error_is_false_false():
    """连不上 → `(False, False)`：确定没发出去，可安全重试。"""

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    async with _client(handler) as c:
        out = await stream_chat(c, URL, {}, {})

    assert (out.sent, out.ok) == (False, False)
    assert out.error_category == "ConnectError"


async def test_stream_read_timeout_is_true_none():
    """连上了但读超时 → `(True, None)`：未确认，重试可能重复。

    ⚠️ 这是三态存在的**唯一理由**。压成 False 会导致重复副作用。
    """

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=request)

    async with _client(handler) as c:
        out = await stream_chat(c, URL, {}, {})

    assert (out.sent, out.ok) == (True, None)
    assert out.interrupted_like is True


async def test_stream_http_500_is_true_false():
    """上游返回 500：请求确实发出去了（sent=True），结果确定失败（ok=False）。

    ⚠️ 与超时不同：HTTP 错误码是**明确的**失败信号，
    重试是安全的（上游明确告诉你它没成功）。
    """

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, content=b"internal error")

    async with _client(handler) as c:
        out = await stream_chat(c, URL, {}, {})

    assert (out.sent, out.ok) == (True, False)
    assert out.error_category == "upstream_http_error"
    assert "500" in (out.error_detail or "")


async def test_stream_malformed_frame_is_true_false():
    """流帧结构错误：收到数据了（sent=True），但这次是确定失败。"""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"data: {broken\n\n")

    async with _client(handler) as c:
        out = await stream_chat(c, URL, {}, {})

    assert (out.sent, out.ok) == (True, False)
    assert out.error_category == "protocol_error"


async def test_callback_exception_does_not_kill_stream():
    """推送回调抛异常不能废掉这次回答。

    场景：SSE 客户端已断开，`on_chunk` 往死队列里 put 抛错。
    正确行为是记账，然后继续收流 —— 模型说的话不能因为
    "某个浏览器关了"而作废。
    """
    body = (
        'data: {"choices":[{"delta":{"content":"a"}}]}\n\n'
        'data: {"choices":[{"delta":{"content":"b"}}]}\n\n'
        'data: {"choices":[{"finish_reason":"stop","delta":{}}]}\n\n'
    ).encode()

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=body)

    def boom(chunk):
        raise RuntimeError("订阅者死了")

    async with _client(handler) as c:
        out = await stream_chat(c, URL, {}, {}, on_chunk=boom)

    assert out.ok is True
    assert out.reply is not None
    assert out.reply.text == "ab"


async def test_on_chunk_receives_incrementally():
    """`on_chunk` 是**增量**调用的，不是最后一次性给。"""
    body = (
        'data: {"choices":[{"delta":{"content":"1"}}]}\n\n'
        'data: {"choices":[{"delta":{"content":"2"}}]}\n\n'
        'data: {"choices":[{"finish_reason":"stop","delta":{}}]}\n\n'
    ).encode()
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=body)

    async with _client(handler) as c:
        await stream_chat(c, URL, {}, {}, on_chunk=lambda ch: seen.append(ch.text or ""))

    assert "1" in seen and "2" in seen


# ============================================================
# 5. AssembledReply 的边界
# ============================================================


def test_assemble_empty_is_valid():
    r = assemble([])
    assert r == AssembledReply()
    assert r.finish is None
    assert not r.has_tool_calls


# ============================================================
# 思考过程（reasoning）
# ============================================================
#
# ⚠️ 这一组是补的。上一轮我加了 reasoning 解析，但**一条测试都没写** ——
#    `195 passed` 覆盖的是旧行为，跟我新改的三行代码毫无关系。
#    「测试全绿」≠「新代码被测到了」，这是我这轮最大的教训。


def test_reasoning_content_is_parsed():
    """`delta.reasoning_content` 必须被收集（DeepSeek / OpenCode Go 的字段名）。"""
    frames = [
        {"choices": [{"delta": {"reasoning_content": "先想"}}]},
        {"choices": [{"delta": {"reasoning_content": "一下"}}]},
    ]
    chunks = [chunk_from_frame(f) for f in frames]
    assert [c.reasoning for c in chunks] == ["先想", "一下"]
    # 不能污染 text
    assert all(c.text == "" for c in chunks)


def test_reasoning_field_alias():
    """部分 OpenAI 兼容网关用 `reasoning`（不带 _content），也要收。"""
    frame = {"choices": [{"delta": {"reasoning": "想一想"}}]}
    assert chunk_from_frame(frame).reasoning == "想一想"


def test_reasoning_only_frame_is_not_empty():
    """⚠️ 只有 reasoning 的帧**不是空帧**。

    这条非有不可：`empty()` 原本只检查 text/tool_args/finish/usage，
    纯 reasoning 帧会被判空丢弃 —— 表现是"模型明明在思考，界面一片空白"。
    """
    frame = {"choices": [{"delta": {"reasoning_content": "嗯"}}]}
    ch = chunk_from_frame(frame)
    assert ch.text == ""
    assert ch.reasoning == "嗯"
    assert ch.empty() is False


def test_reasoning_does_not_leak_into_text():
    """reasoning 绝不能进 `AssembledReply.text` —— 那会污染对话历史。"""
    frames = [
        {"choices": [{"delta": {"reasoning_content": "内部推理"}}]},
        {"choices": [{"delta": {"content": "正式回答"}}]},
        {"choices": [{"finish_reason": "stop", "delta": {}}]},
    ]
    reply = assemble([chunk_from_frame(f) for f in frames])
    assert reply.text == "正式回答"
    assert "内部推理" not in reply.text


def test_tool_first_frame_still_not_empty():
    """回归护栏：加了 reasoning 判断后，工具调用的首帧仍然不算空帧。

    （那段代码有一段血泪注释：首帧只有 id/name、arguments 是空串，
      漏掉 tool_meta 会导致工具 id 丢失、拼出的 tool_call 被上游拒收。）
    """
    frame = {
        "choices": [
            {"delta": {"tool_calls": [{"index": 0, "id": "c1", "function": {"name": "echo", "arguments": ""}}]}}
        ]
    }
    ch = chunk_from_frame(frame)
    assert ch.text == ""
    assert ch.reasoning == ""
    assert ch.empty() is False
