"""模型元信息：上下文窗口等静态能力的探测与降级。

# 这一层为什么存在

ContextMeter 要画「已用 30% ~304K / 1M」，其中 `1M` 必须是真的。
DSH 的纪律是**拿不到容量就什么都不渲染** —— 不画假百分比。

# 数据从哪来（本项目实测，2026-12）

`GET {upstream_base}/models` 返回**标准 OpenAI 形状**，且每条带 `limit`：

    {"object": "list", "data": [
        {"id": "deepseek-v4.1-flash",
         "object": "model", "created": ..., "owned_by": "opencode",
         "limit": {"context": 1000000, "output": 384000},
         "cost": {"text": {"input": {"price": 0.15,
                                     "cache": {"read": 0.003}},
                           "output": {"price": 0.6}}},
         "capabilities": {"reasoning": {"supported": true,
                                        "effort": ["low","high","max"]}}}
    ]}

⚠️ 关键：`limit` 是**顶层字段**，不是嵌套在 catalog/model 里面。
   我最初照着另一个网关（gpt-load `/api/models`）的结构写了一版解析器，
   字段路径全错 —— 而在那份错结构上"测试通过"，因为样本也是照错结构造的。
   这条教训写在这里：**解析器的结构必须对着真实响应写，不能对着想象写**。

# 三级降级

    1. `{base}/models` 的 `limit.context`    ← 最准，上游自报
    2. `V2_CONTEXT_WINDOW` 环境变量          ← 人工决策，比猜默认值诚实
    3. `None`                                ← 不知道，前端整块不渲染

**绝不填"常见默认值"**（如 128000）：那会让 1M 窗口的模型显示成「已用 80%」，
比不显示坏得多。
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from typing import Any, Final
from urllib.parse import urlsplit, urlunsplit

import httpx
import structlog

log = structlog.get_logger(__name__)

SOURCE_MODELS: Final = "models"  # 上游 /models 自报
SOURCE_ENV: Final = "env"  # V2_CONTEXT_WINDOW 手填
SOURCE_UNKNOWN: Final = "unknown"  # 都不知道


@dataclass(frozen=True, slots=True)
class ModelInfo:
    """模型的静态元信息。

    ⚠️ `context_window=None` 表示**不知道**，不是 0。
       这个区分是 ContextMeter 的开关。
    """

    model: str
    context_window: int | None = None
    max_output: int | None = None
    source: str = SOURCE_UNKNOWN
    # 探测过程的人类可读说明，进日志和 /api/meta 的排障字段。
    detail: str | None = None


def _positive_int(v: Any) -> int | None:
    """转成正整数，非法一律 `None`。

    ⚠️ `bool` 是 `int` 的子类（`isinstance(True, int)` 为 True）。
       不排除它的话 `context_window: true` 会被当成 1 ——
       一个荒谬但静默生效的值。
    """
    if isinstance(v, bool) or not isinstance(v, int):
        return None
    return v if v > 0 else None


def parse_models_response(raw: Any, model: str) -> ModelInfo | None:
    """从 `/models` 的响应里取指定模型的上下文窗口。

    返回 `None` 表示**没找到这个模型**（调用方继续降级）。
    返回 `ModelInfo(context_window=None)` 表示找到了但没 `limit` ——
    这个区分让日志能说清"上游不认识这个模型"还是"认识但没报容量"。
    """
    if not isinstance(raw, dict):
        return None
    data = raw.get("data")
    if not isinstance(data, list):
        return None

    for item in data:
        if not isinstance(item, dict):
            continue
        if item.get("id") != model:
            continue

        limit = item.get("limit")
        if not isinstance(limit, dict):
            return ModelInfo(model=model, source=SOURCE_UNKNOWN, detail="模型存在但无 limit")

        ctx = _positive_int(limit.get("context"))
        if ctx is None:
            return ModelInfo(model=model, source=SOURCE_UNKNOWN, detail="limit 里没有 context")

        return ModelInfo(
            model=model,
            context_window=ctx,
            max_output=_positive_int(limit.get("output")),
            source=SOURCE_MODELS,
        )

    return None


def models_endpoint(upstream_url: str) -> str | None:
    """从 chat/completions 的 URL 反推 `/models` 的地址。

        https://opencode.ai/zen/go/v1/chat/completions
          → https://opencode.ai/zen/go/v1/models

    ⚠️ 不是简单地把最后一段换成 `models` —— 要处理 base_url 已经带 `/v1`
       的情况，也要处理完全没有 `/v1` 的情况。用 `urlsplit` 拼，
       不靠字符串 replace（那会在 query/hash 上出错）。

    返回 `None` 表示这个 URL 不像 OpenAI 兼容端点。
    """
    p = urlsplit(upstream_url)
    if not p.scheme or not p.netloc:
        return None
    path = p.path.rstrip("/")
    if path.endswith("/chat/completions"):
        path = path[: -len("/chat/completions")] + "/models"
    elif path.endswith("/v1"):
        path = path + "/models"
    else:
        # 没有 /v1 也没有 /chat/completions：按 OpenAI 惯例补 /v1/models
        path = path + "/v1/models"
    return urlunsplit((p.scheme, p.netloc, path, "", ""))


async def probe_model_info(
    model: str,
    *,
    upstream_url: str,
    api_key: str | None,
    extra_headers: dict[str, str] | None = None,
    client: httpx.AsyncClient | None = None,
    env_override: str | None = None,
) -> ModelInfo:
    """按 models → env → unknown 的顺序确定上下文窗口。

    `client` 传 `None` 时临时建一个 —— 探测是启动时的一次性动作，
    不该占用主 client 的连接池（那会挤掉正在进行的对话）。
    """
    endpoint = models_endpoint(upstream_url)
    if endpoint is not None:
        own_client = client is None
        c = client or httpx.AsyncClient(timeout=httpx.Timeout(10.0))
        try:
            headers: dict[str, str] = dict(extra_headers or {})
            if api_key:
                headers["Authorization"] = f"Bearer {api_key}"
            resp = await c.get(endpoint, headers=headers)
            if resp.status_code == 200:
                info = parse_models_response(resp.json(), model)
                if info is not None and info.context_window is not None:
                    return info
                if info is not None:
                    log.info("model_info.no_limit", model=model, detail=info.detail)
            else:
                log.info("model_info.models_unavailable", endpoint=endpoint, status=resp.status_code)
        except (httpx.HTTPError, json.JSONDecodeError, ValueError) as e:
            # 探测失败**不影响启动** —— 状态栏少一块，服务照跑。
            # ⚠️ 只记异常类型和截断的消息：响应体可能含上游内部信息。
            log.info("model_info.probe_error", error=type(e).__name__, detail=str(e)[:200])
        finally:
            if own_client:
                await c.aclose()

    if env_override:
        digits = env_override.strip()
        ctx = _positive_int(int(digits)) if digits.isdigit() else None
        if ctx is None:
            log.warning("model_info.bad_env_override", length=len(env_override))
        else:
            return ModelInfo(model=model, context_window=ctx, source=SOURCE_ENV)

    return ModelInfo(model=model, source=SOURCE_UNKNOWN, detail="无可用的上下文窗口来源")


def resolve_env_override(environ: dict[str, str] | None = None) -> str | None:
    """读 `V2_CONTEXT_WINDOW`。独立成函数是为了可测（不依赖真实环境）。"""
    env = environ if environ is not None else dict(os.environ)
    v = env.get("V2_CONTEXT_WINDOW")
    return v.strip() if v and v.strip() else None
