"""模型元信息探测：解析 + 端点反推 + 降级。

# 这个文件防什么

ContextMeter 的分母。它不是显示问题，是**正确性问题**：

  · 解析器路径写错 → `context_window=None` → 整块不显示（保守，可接受）
  · 解析器**猜**一个默认值 → 1M 窗口的模型显示成「已用 80%」→ 静默说谎

所以这里的断言集中在两件事：
  1. 真实响应结构能解析出正确值
  2. 任何"不知道"的情形都返回 None，**不回落成编造的默认值**

# 样本来源

`REAL_MODELS_RESPONSE` 是 2026-12 对 `https://opencode.ai/zen/go/v1/models`
的实抓响应（截取 3 个代表模型，字段一字未改）。不是构造的理想输入。

⚠️ 我第一版解析器照着**另一个网关**（gpt-load `/api/models` 的
   `data.items[].upstream_models[].catalog_reference.model.limits.context`）
   的结构写，字段路径全错。而它"测试通过"了 —— 因为样本也是照错结构造的。
   这条教训是写这个文件时最重要的一件事：**样本必须来自真实响应**。
"""

from __future__ import annotations

from coach.model_info import (
    SOURCE_ENV,
    SOURCE_MODELS,
    SOURCE_UNKNOWN,
    ModelInfo,
    _positive_int,
    models_endpoint,
    parse_models_response,
    probe_model_info,
    resolve_env_override,
)

# ============================================================
# 真实响应样本（逐字抄自实测，只截取 3 个模型）
# ============================================================

REAL_MODELS_RESPONSE = {
    "object": "list",
    "data": [
        {
            "id": "deepseek-v4.1-flash",
            "object": "model",
            "created": 1796357121,
            "owned_by": "opencode",
            "name": "DeepSeek V4.1 Flash 1017",
            "canonical_id": "deepseek/deepseek-v4.1-flash-1017",
            "type": "chat",
            "limit": {"context": 1000000, "output": 384000},
        },
        {
            "id": "gpt-5.6-luna",
            "object": "model",
            "created": 1796357121,
            "owned_by": "opencode",
            # 注意：这个模型有 input 中间层，结构比别人的多一层
            "limit": {"context": 1050000, "input": 922000, "output": 128000},
        },
        {
            "id": "jev-1.14",
            "object": "model",
            "created": 1796357121,
            "owned_by": "opencode",
            # 这个只有 context，没有 output
            "limit": {"context": 64000},
        },
    ],
}


# ============================================================
# 1. 解析真实结构
# ============================================================


def test_parses_real_response_for_our_model():
    """我们的模型：context=1000000, output=384000, source=models。"""
    info = parse_models_response(REAL_MODELS_RESPONSE, "deepseek-v4.1-flash")
    assert info is not None
    assert info.context_window == 1_000_000
    assert info.max_output == 384_000
    assert info.source == SOURCE_MODELS


def test_parses_model_with_extra_input_limit():
    """带 `limit.input` 中间层的模型也要能解析（只取 context/output）。"""
    info = parse_models_response(REAL_MODELS_RESPONSE, "gpt-5.6-luna")
    assert info is not None
    assert info.context_window == 1_050_000
    assert info.max_output == 128_000


def test_parses_model_without_output_limit():
    """只有 context、没有 output 时，max_output 是 None 而不是 0。

    ⚠️ 取 0 会让"最大输出 0 token"这种荒谬值流到前端。
    """
    info = parse_models_response(REAL_MODELS_RESPONSE, "jev-1.14")
    assert info is not None
    assert info.context_window == 64_000
    assert info.max_output is None


def test_unknown_model_returns_none_not_fabricated():
    """上游不认识这个模型 → `None`，让调用方继续降级。

    绝不能返回一个"典型值" —— 那是编造。
    """
    assert parse_models_response(REAL_MODELS_RESPONSE, "不存在的模型") is None


def test_model_present_but_no_limit_is_distinguishable():
    """模型存在但没有 limit ≠ 模型不存在。

    两者都让 context_window 为 None，但 `detail` 不同 ——
    排障时要能分清"网关不认识这个模型"和"认识了但没报容量"。
    """
    raw = {"object": "list", "data": [{"id": "mystery", "object": "model"}]}
    info = parse_models_response(raw, "mystery")
    assert info is not None
    assert info.context_window is None
    assert info.source == SOURCE_UNKNOWN
    assert info.detail is not None and "limit" in info.detail


def test_limit_present_but_no_context_key():
    """有 limit 但里面没有 context（比如只有 output）。"""
    raw = {"object": "list", "data": [{"id": "m", "limit": {"output": 100}}]}
    info = parse_models_response(raw, "m")
    assert info is not None
    assert info.context_window is None
    assert info.detail is not None and "context" in info.detail


# ============================================================
# 2. 畸形输入不能炸，也不能编
# ============================================================


def test_malformed_shapes_return_none():
    """各种畸形响应一律 None，不抛异常。

    探测是启动路径上的一步，抛异常会让服务起不来 ——
    而"状态栏少一块"远好过"服务无法启动"。
    """
    for raw in (
        None,
        [],
        "string",
        42,
        {},
        {"data": None},
        {"data": "not a list"},
        {"data": [None, 1, "x"]},
        {"data": [{"id": 123}]},  # id 不是字符串
    ):
        assert parse_models_response(raw, "deepseek-v4.1-flash") is None


def test_bool_is_not_accepted_as_context():
    """`context: true` 不能被当成 1。

    ⚠️ `isinstance(True, int)` 为 True —— 不显式排除 bool 的话，
       `{"context": true}` 会得到一个"窗口 1 token"的模型。
    """
    assert _positive_int(True) is None
    assert _positive_int(False) is None
    raw = {"object": "list", "data": [{"id": "m", "limit": {"context": True}}]}
    info = parse_models_response(raw, "m")
    assert info is not None
    assert info.context_window is None


def test_zero_and_negative_context_rejected():
    """0 和负数不是"很小的窗口"，是"无效值"。"""
    assert _positive_int(0) is None
    assert _positive_int(-1) is None
    assert _positive_int(1) == 1


# ============================================================
# 3. 端点反推
# ============================================================


def test_endpoint_from_real_upstream():
    """我们的真实上游：`/zen/go/v1/chat/completions` → `/zen/go/v1/models`。

    ⚠️ 这里不能用"把最后一段换成 models"的字符串替换 ——
       前缀 `/zen/go/v1/` 必须原样保留，少了 `/zen/go` 会 404。
    """
    assert (
        models_endpoint("https://opencode.ai/zen/go/v1/chat/completions")
        == "https://opencode.ai/zen/go/v1/models"
    )


def test_endpoint_variants():
    """三种常见 base_url 形状都要处理对。"""
    cases = {
        "https://api.deepseek.com/v1/chat/completions": "https://api.deepseek.com/v1/models",
        "https://api.openai.com/v1": "https://api.openai.com/v1/models",
        "https://host/v1/": "https://host/v1/models",
        "https://host/chat/completions": "https://host/models",
        # 什么都没有：按 OpenAI 惯例补 /v1/models
        "https://host": "https://host/v1/models",
    }
    for given, expected in cases.items():
        assert models_endpoint(given) == expected, given


def test_endpoint_rejects_garbage():
    """不是 URL 的字符串返回 None，不硬拼。"""
    assert models_endpoint("bad") is None
    assert models_endpoint("") is None
    assert models_endpoint("/only/path") is None


# ============================================================
# 4. 降级顺序
# ============================================================


async def test_probe_falls_back_to_env_when_upstream_unreachable():
    """上游拿不到时用 `V2_CONTEXT_WINDOW`，source 标 `env`。

    ⚠️ source 必须如实标注。人手填的值和上游自报的值信任度不同 ——
       状态栏上看不出区别，但排障时这是第一个要看的字段。
    """
    info = await probe_model_info(
        "some-model",
        upstream_url="http://127.0.0.1:1/v1/chat/completions",  # 连不上
        api_key=None,
        env_override="200000",
    )
    assert info.context_window == 200_000
    assert info.source == SOURCE_ENV


async def test_probe_returns_unknown_when_nothing_available():
    """上游不通 + 没有环境变量 → `None`，不是某个默认值。

    这是最重要的一条：**不知道该返回不知道**。
    """
    info = await probe_model_info(
        "some-model",
        upstream_url="http://127.0.0.1:1/v1/chat/completions",
        api_key=None,
        env_override=None,
    )
    assert info.context_window is None
    assert info.source == SOURCE_UNKNOWN


async def test_probe_ignores_malformed_env_override():
    """`V2_CONTEXT_WINDOW=abc` 不能变成 0 或抛异常，只能当没设。"""
    info = await probe_model_info(
        "m",
        upstream_url="http://127.0.0.1:1/v1/chat/completions",
        api_key=None,
        env_override="abc",
    )
    assert info.context_window is None


def test_resolve_env_override():
    """空白字符串视同未设置。"""
    assert resolve_env_override({"V2_CONTEXT_WINDOW": "1000"}) == "1000"
    assert resolve_env_override({"V2_CONTEXT_WINDOW": "  1000  "}) == "1000"
    assert resolve_env_override({"V2_CONTEXT_WINDOW": "  "}) is None
    assert resolve_env_override({"V2_CONTEXT_WINDOW": ""}) is None
    assert resolve_env_override({}) is None


def test_model_info_is_frozen():
    """`ModelInfo` 不可变 —— 探测结果一旦产出，任何地方都不该改它。

    改成可变的话，"是谁把 context_window 从 None 改成 128000 的"
    会变成一次跨模块的追踪。
    """
    import pytest

    info = ModelInfo(model="m", context_window=100)
    with pytest.raises(Exception):
        info.context_window = 200  # type: ignore[misc]


# ============================================================
# 成功路径：真的发 HTTP 拿到 /models 并解析出来
# ============================================================
#
# ⚠️ 上面所有用例都用 `upstream_url="http://127.0.0.1:1/..."`（必然连不上）
#    只测了**降级**。也就是说"探测成功"这条主干路径此前**零覆盖** ——
#    如果 `probe_model_info` 里 `resp.status_code == 200` 写成了 201，
#    或者忘了 `.json()`，全部测试依然绿。
#
# 下面用 `httpx.MockTransport` 驱动真实的 httpx 调用链（不是把
# `probe_model_info` 的逻辑抄进测试 —— 那种"测试"只会跟着实现一起错）。


async def test_probe_success_path_over_real_httpx():
    """200 + 真实响应体 → 解析出 context_window，且 source=models。"""
    import httpx

    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["auth"] = request.headers.get("authorization")
        seen["session"] = request.headers.get("x-opencode-session")
        return httpx.Response(200, json=REAL_MODELS_RESPONSE)

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        info = await probe_model_info(
            "deepseek-v4.1-flash",
            upstream_url="https://opencode.ai/zen/go/v1/chat/completions",
            api_key="test-key",
            extra_headers={"x-opencode-session": "sess-test"},
            client=client,
        )

    assert info.context_window == 1_000_000, info
    assert info.source == SOURCE_MODELS

    # 端点是从 chat/completions 反推出的 /models
    assert str(seen["url"]).endswith("/v1/models"), seen["url"]
    # 鉴权与网关额外头都要带上：只带 Authorization 会 401，
    # 然后被误判成"上游没这个端点"
    assert seen["auth"] == "Bearer test-key"
    assert seen["session"] == "sess-test"


async def test_probe_500_falls_back_to_env():
    """上游 500 → 不炸，降级到环境变量。"""
    import httpx

    transport = httpx.MockTransport(lambda _r: httpx.Response(500, text="boom"))
    async with httpx.AsyncClient(transport=transport) as client:
        info = await probe_model_info(
            "deepseek-v4.1-flash",
            upstream_url="https://opencode.ai/zen/go/v1/chat/completions",
            api_key=None,
            client=client,
            env_override="32768",
        )
    assert info.context_window == 32_768
    assert info.source == SOURCE_ENV


async def test_probe_invalid_json_falls_back():
    """200 但 body 不是 JSON → 不能抛，降级。"""
    import httpx

    transport = httpx.MockTransport(lambda _r: httpx.Response(200, text="<html>not json"))
    async with httpx.AsyncClient(transport=transport) as client:
        info = await probe_model_info(
            "deepseek-v4.1-flash",
            upstream_url="https://opencode.ai/zen/go/v1/chat/completions",
            api_key=None,
            client=client,
        )
    assert info.context_window is None
    assert info.source == SOURCE_UNKNOWN


async def test_probe_unknown_model_falls_back_to_env():
    """200 但模型不在目录里 → 降级。

    ⚠️ 这是最容易做错的一档：解析成功但**这个模型没有 limit**。
       不能拿目录里别的模型的值顶上。
    """
    import httpx

    transport = httpx.MockTransport(lambda _r: httpx.Response(200, json=REAL_MODELS_RESPONSE))
    async with httpx.AsyncClient(transport=transport) as client:
        info = await probe_model_info(
            "model-not-in-catalog",
            upstream_url="https://opencode.ai/zen/go/v1/chat/completions",
            api_key=None,
            client=client,
            env_override="65536",
        )
    assert info.context_window == 65_536
    assert info.source == SOURCE_ENV


async def test_probe_forwards_no_authorization_when_key_missing():
    """没有 key 时不应发出一个空的 `Authorization: Bearer `。"""
    import httpx

    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["auth"] = request.headers.get("authorization")
        return httpx.Response(200, json=REAL_MODELS_RESPONSE)

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        await probe_model_info(
            "deepseek-v4.1-flash",
            upstream_url="https://opencode.ai/zen/go/v1/chat/completions",
            api_key=None,
            client=client,
        )
    assert seen["auth"] is None
