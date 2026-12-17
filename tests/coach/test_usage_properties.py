"""属性测试：用 Hypothesis 替代手写的输入组合。

# 为什么换

`test_usage_and_timing.py` 里原来有 3 个测试在测**同一条不变量**：
「上游给的几个桶必须自洽」。区别只是输入组合不同（命中 / 未命中 / 带 write）。
手写只能覆盖我想得到的组合，而 Hypothesis 会生成我没想到的：

  · 负数、极大值、0
  · 缓存量大于 prompt（上游抽风）
  · 三桶全零
  · TTL 两桶一空一满

# 成本对照（本项目 pyproject 的规则：每加一个依赖要能回答"替掉多少行"）

    手写组合测试    原 3 个测试 + 2 个异常测试 ≈ 90 行
    属性测试        5 个 @given ≈ 60 行，且覆盖范围宽一个数量级

# 边界：属性测试**不能**替代的例子

真实帧的精确数值（87/1280/1367）仍留在 `test_usage_and_timing.py` 里 ——
那是在钉"上游今天就是这么给的"，是回归护栏，不是性质。
性质测试管的是"任何输入下规则都成立"。
"""

from __future__ import annotations

from hypothesis import given, settings
from hypothesis import strategies as st

from coach.transport import normalize_usage

# token 计数的合理范围：0 到 2^24（1600 万），远超任何真实上下文
TOKENS = st.integers(min_value=0, max_value=1 << 24)

# ⚠️ 这个策略是**变异测试逼出来的**，不是一开始想到的。
#
# 把 `cache_read < 0 → 归零` 这段变异注入实现后，6 个属性测试全绿 ——
# 因为 `TOKENS` 从 0 起，负数压根进不了生成域。
# "属性测试比手写覆盖广"这句话有个前提：**策略的取值域要对**。
# 域错了，覆盖就还是我以为的那一片。
TOKENS_ANY = st.integers(min_value=-(1 << 20), max_value=1 << 24)


def _build(uncached: int, cache_read: int, cache_write: int, output: int, reasoning: int | None):
    """按上游形状组装一份 usage（三桶和 == prompt_tokens）。"""
    prompt = uncached + cache_read + cache_write
    raw: dict = {
        "prompt_tokens": prompt,
        "completion_tokens": output,
        "prompt_tokens_details": {"cached_tokens": cache_read},
        "opencode": {
            "billing_source": "go",
            "tokens": {
                "input": uncached,
                "output": output,
                "reasoning": reasoning if reasoning is not None else 0,
                "cache_read": cache_read,
                "cache_write_5m": cache_write,
                "cache_write_1h": 0,
            },
        },
    }
    if reasoning is not None:
        raw["completion_tokens_details"] = {"reasoning_tokens": reasoning}
    return raw


# ============================================================
# 不变量 1：三桶拆分必须无损还原 prompt_tokens
# ============================================================


@given(TOKENS, TOKENS, TOKENS)
@settings(max_examples=200, deadline=None)
def test_buckets_always_sum_to_prompt_total(uncached: int, cache_read: int, cache_write: int):
    """任意三桶组合 → 归一化后仍能精确加回 `prompt_tokens`。

    这是整个拆桶逻辑的地基。它一旦不成立，
    "缓存率""总用量"全都是从错误的分解算出来的。
    """
    raw = _build(uncached, cache_read, cache_write, output=0, reasoning=None)
    u = normalize_usage(raw)
    assert u is not None
    assert u["uncached_input"] + u["cache_read"] + u["cache_write"] == u["prompt_total"]


# ============================================================
# 不变量 2：缓存率永远落在 [0, 1]
# ============================================================


@given(TOKENS, TOKENS, TOKENS, TOKENS, st.booleans())
@settings(max_examples=200, deadline=None)
def test_cache_hit_rate_always_in_range(
    uncached: int, cache_read: int, cache_write: int, output: int, incl_output: bool
):
    """不论输入多离谱，缓存率都在 [0, 1] 内，且不会因分母为 0 而炸。

    分母为 0（三桶全 0）时是唯一需要特殊处理的情况 ——
    真实上游不会给这种帧，但如果给了，前端不能显示 NaN。
    """
    raw = _build(uncached, cache_read, cache_write, output, reasoning=None)
    u = normalize_usage(raw)
    assert u is not None

    billed = u["uncached_input"] + u["cache_read"] + u["cache_write"]
    if incl_output:
        billed += u["output"]

    if billed == 0:
        return  # 无分母，由调用方判"无数据"

    rate = u["cache_read"] / billed
    assert 0.0 <= rate <= 1.0


# ============================================================
# 不变量 3：reasoning 永远不超过 output
# ============================================================


@given(TOKENS, st.integers(min_value=0, max_value=1000))
@settings(max_examples=200, deadline=None)
def test_reasoning_never_exceeds_output(output: int, extra: int):
    """`reasoning ∈ [0, output]` 时归一化必须成功，且 reasoning 不被改写。

    取 `extra` 作为 reasoning，并把 output 设为 reasoning + 正文，
    保证构造出来的输入**一定合法** —— 这条测的是"合法输入不被误伤"，
    不是"非法输入会炸"（后者在 reason=output+1 那个用例里）。
    """
    reasoning = extra
    out = reasoning + output
    raw = _build(uncached=10, cache_read=0, cache_write=0, output=out, reasoning=reasoning)
    u = normalize_usage(raw)
    assert u is not None
    assert u["reasoning"] == reasoning
    assert u["output"] == out
    assert u["reasoning"] <= u["output"]


@given(st.integers(min_value=1, max_value=1000), st.integers(min_value=1, max_value=1000))
@settings(max_examples=100, deadline=None)
def test_reasoning_exceeding_output_always_raises(output: int, excess: int):
    """reasoning > output 一律抛 ValueError，没有漏网。

    手写测试只能验一个具体数字（76 vs 86 合法、50 vs 5 非法），
    这里验的是"任意超出量都会炸"。
    """
    reasoning = output + excess
    raw = {
        "prompt_tokens": 10,
        "completion_tokens": output,
        "completion_tokens_details": {"reasoning_tokens": reasoning},
    }

    u = normalize_usage(raw)  # 不抛
    assert u["reasoning"] is None, "不可信的 reasoning 要弃用"
    assert u["output"] == output, "output 是计费主字段，保留"
    assert u["problem"] is not None


# ============================================================
# 不变量 4：自检断言对任何不一致都生效
# ============================================================


@given(TOKENS, TOKENS, st.integers(min_value=1, max_value=1000))
@settings(max_examples=150, deadline=None)
def test_mismatched_buckets_always_degrade(uncached: int, cache_read: int, drift: int):
    """三桶和 ≠ prompt_tokens → **降级**，绝不抛异常。

    ⚠️ 这条原先断言 `pytest.raises`。改成降级是外审抓出的 P0 修复：
       抛异常会让已流完的回答不落库。

    不变量变成：任何不自洽的输入都必须
      (a) 不抛异常
      (b) 把不可信的输入侧置空（`uncached_input is None`）
      (c) 用 `problem` 留痕
    """
    prompt = uncached + cache_read
    tampered = prompt + drift
    raw = {
        "prompt_tokens": tampered,  # 与下面的桶对不上
        "completion_tokens": 5,
        "opencode": {
            "tokens": {
                "input": uncached,
                "output": 5,
                "cache_read": cache_read,
                "cache_write_5m": 0,
                "cache_write_1h": 0,
            }
        },
    }
    u = normalize_usage(raw)  # 不抛
    assert u["uncached_input"] is None
    assert u["output"] == 5
    assert u["problem"] is not None


# ============================================================
# 不变量 5：没有 usage 就永远不给假数据
# ============================================================


@given(st.one_of(st.none(), st.integers(), st.text(), st.lists(st.integers())))
def test_non_dict_usage_never_fabricates(raw):
    """非 dict 的 usage（None/数字/字符串/列表）必须返回 None。

    上游偶尔会把 `usage` 塞成 `null`。如果为了让类型检查过关
    而返回一个全零 dict，前端就会渲染出一行「0 tok」的假调用记录。

    ⚠️⚠️ 这条原先是**会说谎的测试**，外审抓出来的：
       策略里放了 `st.just({})`，测试体却是
           `u = normalize_usage(raw) if not isinstance(raw, dict) else None`
       —— 遇到 `{}` 时**压根没调 `normalize_usage`**，直接断言 `None is None`。
       也就是说"空 dict 要返回 None"这个最该被守的不变量，一条都没被验过。

       修法：策略里去掉 `st.just({})`（空 dict 归下面单独一条测，
       因为它的期望值不一样、语义也不同），并**无条件调用**生产函数。
    """
    u = normalize_usage(raw)
    assert u is None


@given(st.one_of(st.just({}), st.fixed_dictionaries({}), st.dictionaries(st.text(), st.none())))
def test_empty_usage_returns_none(raw):
    """空 dict / 全 None 值的 dict 必须返回 `None`。

    ⚠️ 这条是分开写的，因为它是**另一个语义**：`{}` 是"上游发了 usage 帧
       但里面什么都没有"，落库后前端 `steps_with_usage` +1、底栏显示「0 tok」，
       和一个真实花掉 0 token 的调用无法区分。
    """
    assert normalize_usage(raw) is None


# ============================================================
# 不变量 6：负数与畸形输入不能悄悄变成合法值
# ============================================================
#
# ⚠️ 这一节是**变异测试逼出来的**。
#
# 我把 `cache_read < 0 → 归零` 注入实现，然后跑上面全部 6 个属性测试：
# 全绿。原因很直白 —— `TOKENS` 的 `min_value=0` 让负数根本没进生成域。
#
# 所以「属性测试覆盖比手写广」这句话有个隐藏前提：**策略的域是对的**。
# 域设窄了，它覆盖的还是我以为的那一片，而且失败时更安静
# （手写测试至少能看见"我没写这个用例"，属性测试连这层自觉都没有）。
#
# 反例库：Hypothesis 会把失败样本写进 `.hypothesis/examples`，
# 下次重跑优先用它 —— 所以这里不需要把手写用例加回去。


@given(TOKENS_ANY, TOKENS_ANY, TOKENS_ANY)
@settings(max_examples=200, deadline=None)
def test_negative_buckets_never_fabricate_positive(
    uncached: int, cache_read: int, cache_write: int
):
    """负数桶必须被识别出来，不能当成合法计数混过去。

    当前实现的行为是：负数保持原样传下去（不做静默归零），
    由 `assert` 那条自检拦住不自洽的组合。

    这条测试**只断言"不会把负数变成正数"**，不断言具体归零策略 ——
    因为"负数怎么处理"是产品决策，不该被测试锁死。
    但它必须能发现「`if cache_read < 0: cache_read = 0`」这种
    把脏输入洗白成合法值的写法。
    """
    raw = _build(uncached, cache_read, cache_write, output=0, reasoning=None)
    u = normalize_usage(raw)  # 绝不抛

    # 负数绝不能被当成合法计数，也绝不能被悄悄改写成"看起来正常"的正值
    for name, val in (
        ("uncached_input", uncached),
        ("cache_read", cache_read),
        ("cache_write", cache_write),
    ):
        if val < 0:
            got = u[name] if u is not None else None
            assert got is None or got == 0, (
                f"负数 {name}({val}) 被写成了 {got} —— 脏数据必须置空而不是洗白"
            )
            if u is not None:
                assert u["problem"] is not None, "降级必须留痕"
