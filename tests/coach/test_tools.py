"""工具管线测试：`validate_tool_call` / `invoke_tool`。

## 为什么要把这两步分开测

审批门控接上之后，它们中间要插两个动作（硬护栏、人工审批），而
四种失败的**处置完全不同**：

    参数校验失败 → 模型能自己改，**不进审批、不发 tool_started**
    硬护栏拦截   → 越出部署边界，点批准也不算数
    审批拒绝     → 用户说不行，模型换个法子
    执行失败     → 只能重试或放弃

只测 `execute_tool`（合并入口）就永远测不出"校验失败没有进审批"，
因为合并版本里那个边界不存在。

## 这个文件还补了一个 M1 的真实窟窿

`execute_tool` 曾经向**不收 token** 的 `_echo` 强传 `token=`，
于是 echo 从第一天起就没成功执行过一次，每次都返回
`TypeError: _echo() got an unexpected keyword argument 'token'`，
而测试只断言了 `roles == [...]` —— **消息结构对了，内容是错的**。
`test_echo_really_returns_the_text` 就是钉这个的。
"""

from __future__ import annotations

import json

import pytest

from coach.run_manager import CancelToken
from coach.tools import (
    EchoArgs,
    ToolRegistry,
    ToolResult,
    ToolSpec,
    ValidatedCall,
    default_registry,
    execute_tool,
    invoke_tool,
    validate_tool_call,
)


async def test_echo_really_returns_the_text():
    """值级验收：echo 的 content 必须**真的是**输入那段字。

    只断言消息结构（roles 顺序）发现不了"工具其实每次都抛异常"。
    """
    r = await execute_tool(default_registry(), "echo", '{"text": "喂"}')
    assert r.ok is True, r.content
    assert r.content == "喂", "echo 没把文本原样返回 —— 工具链路是断的"


# ============================================================
# validate_tool_call：纯函数，不执行
# ============================================================


def test_validate_returns_call_without_executing():
    """校验成功返回 `ValidatedCall`，**副作用一次都不该发生**。

    判据不是"返回类型对"，而是"工具没被调用"。用一个会记账的工具来验。
    """
    calls: list[object] = []
    reg = ToolRegistry()

    async def spy(args):  # noqa: ANN001
        calls.append(args)
        return ToolResult(content="ran")

    reg.register(ToolSpec(name="spy", description="d", args_model=EchoArgs), spy)
    got = validate_tool_call(reg, "spy", '{"text": "hi"}')

    assert isinstance(got, ValidatedCall)
    assert got.name == "spy"
    assert got.args == EchoArgs(text="hi")
    assert calls == [], "validate 阶段就把工具跑了 —— 审批门控会被绕过"


def test_validate_unknown_tool():
    r = validate_tool_call(default_registry(), "nope", "{}")
    assert isinstance(r, ToolResult)
    assert r.ok is False
    assert "没有名为" in r.content


def test_validate_bad_json():
    r = validate_tool_call(default_registry(), "echo", "{not json")
    assert isinstance(r, ToolResult)
    assert r.ok is False
    assert "不是合法 JSON" in r.content


def test_validate_non_object_json():
    r = validate_tool_call(default_registry(), "echo", "[1,2]")
    assert isinstance(r, ToolResult)
    assert r.ok is False
    assert "必须是 JSON 对象" in r.content


def test_validate_missing_field_names_the_field():
    """参数错要给出**模型能照着改**的话：字段名 + 原因，压成一行。

    直接 `str(ValidationError)` 是多行 Python 报错，模型经常照着抄进
    下一次调用，于是同一个错反复出现。
    """
    r = validate_tool_call(default_registry(), "echo", "{}")
    assert isinstance(r, ToolResult)
    assert r.ok is False
    assert "text" in r.content, r.content
    assert "\n" not in r.content, "必须是压成一句的可读错误"


def test_validate_empty_string_is_empty_object():
    """`""` 当作 `{}`：上游有时给空字符串表示"没有参数"。"""
    r = validate_tool_call(default_registry(), "slow", "")
    assert isinstance(r, ValidatedCall)


def test_validate_extra_field_is_rejected():
    """`extra="forbid"`：多余字段不许静默丢弃。"""
    r = validate_tool_call(default_registry(), "echo", '{"text": "a", "nope": 1}')
    assert isinstance(r, ToolResult)
    assert r.ok is False


# ============================================================
# invoke_tool：只执行，永不抛
# ============================================================


async def test_invoke_passes_token_only_when_accepted():
    """见模块文档：`_echo` 不收 token，强传会把工具打成永久失败。"""
    reg = default_registry()
    got = validate_tool_call(reg, "echo", '{"text": "x"}')
    assert isinstance(got, ValidatedCall)

    # echo 不收 token，但这里传了 —— 必须被签名检查挡掉
    r = await invoke_tool(got, token=CancelToken())
    assert r.ok is True, r.content
    assert r.content == "x"


async def test_invoke_records_cancellation_as_unconfirmed():
    """被中断是 `ok=None`（未确认），不是 `False`（失败）。

    工具可能已经写了一半文件。记成"失败"会让人以为可以安全重试。
    """
    reg = default_registry()
    got = validate_tool_call(reg, "slow", '{"seconds": 5, "label": "s"}')
    assert isinstance(got, ValidatedCall)

    tok = CancelToken()
    tok.cancel()
    r = await invoke_tool(got, token=tok, timeout=10)
    assert r.ok is None, r.content
    assert "结果未确认" in r.content


async def test_invoke_timeout_is_unconfirmed():
    reg = default_registry()
    got = validate_tool_call(reg, "slow", '{"seconds": 3}')
    assert isinstance(got, ValidatedCall)
    r = await invoke_tool(got, timeout=0.05)
    assert r.ok is None
    assert "超时" in r.content


async def test_invoke_swallows_tool_exception():
    """工具内部炸了 ⇒ `ok=False`，异常不许冒到主循环。"""
    reg = ToolRegistry()

    async def boom(args):  # noqa: ANN001
        raise ZeroDivisionError("一除就炸")

    reg.register(ToolSpec(name="boom", description="d", args_model=EchoArgs), boom)
    got = validate_tool_call(reg, "boom", '{"text": "a"}')
    assert isinstance(got, ValidatedCall)
    r = await invoke_tool(got)
    assert r.ok is False
    assert "ZeroDivisionError" in r.content


async def test_invoke_rejects_non_toolresult_return():
    reg = ToolRegistry()

    async def bad(args):  # noqa: ANN001
        return {"content": "假装是结果"}

    reg.register(ToolSpec(name="bad", description="d", args_model=EchoArgs), bad)
    got = validate_tool_call(reg, "bad", '{"text": "a"}')
    assert isinstance(got, ValidatedCall)
    r = await invoke_tool(got)
    assert r.ok is False
    assert "非法类型" in r.content


# ============================================================
# 组合入口：execute_tool 只是两句话
# ============================================================


async def test_execute_tool_is_validate_plus_invoke():
    """合并入口的行为必须与分开调**完全一致** —— 否则两条路径会分叉。"""
    reg = default_registry()
    payload = '{"text": "一致"}'
    combined = await execute_tool(reg, "echo", payload)
    got = validate_tool_call(reg, "echo", payload)
    assert isinstance(got, ValidatedCall)
    apart = await invoke_tool(got)
    assert combined == apart


async def test_bundled_schema_wraps_in_function_object():
    """`tools` 线格式必须是 `{"type": "function", "function": {...}}`。

    这是 OpenAI 规范要求。裸 `{name, description, parameters}` 发出去
    就是 HTTP 400 —— 而这个错误曾因"所有测试都用自写 MockTransport、
    没人验过请求体形状"而长期全绿。
    """
    schemas = default_registry().schemas()
    assert len(schemas) == 2
    for item in schemas:
        assert set(item) == {"type", "function"}, item
        assert item["type"] == "function"
        assert set(item["function"]) == {"name", "description", "parameters"}
        # title/default 必须被剥掉
        dumped = json.dumps(item["function"]["parameters"])
        assert '"title"' not in dumped
        assert '"default"' not in dumped


@pytest.mark.parametrize("name", ["echo", "slow"])
def test_default_registry_names(name: str):
    assert name in default_registry().names()
