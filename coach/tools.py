"""工具协议（M1 最简版）。

# 为什么 M1 就要有工具层

M1 最值钱的那条验收标准是：

> 中断后 `messages` 里零悬空 `tool_call`，下一轮请求结构合法。

没有工具就**没有 `tool_call` 可以悬空**，这条标准无法执行。
所以 M1 必须走通"模型声明工具 → 派发 → 拿结果 → 再问"这一整圈。

但 M1 **不引入真沙箱**。工具本身是假的（sleep / echo），
执行器是进程内的。M2 只换执行器，不换协议 —— 这样 M1 的
中断语义测试到 M2 依然有效。

# 与 v1 的关系

v1 用 `define_tool` 装饰器 + Pydantic 生成 schema，那套设计是对的
（参数校验必须发生在函数体之前）。这里保留同样的形状，但
**不搬运任何 v1 代码** —— v2 是独立工程（见 coach/__init__.py）。

# 参数校验的三态

工具参数校验失败与工具运行失败必须**分开**：

    参数错  → 模型能自己改（"你传的 city 是数字，要字符串"）
    运行错  → 模型只能重试或放弃

把它们混成一个"工具失败了"，模型会对着一个它本可以修的错反复重试。
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Final, Protocol

from pydantic import BaseModel, ConfigDict, ValidationError


class ToolArgError(Exception):
    """参数校验失败（模型可修）。"""

    def __init__(self, tool: str, detail: str) -> None:
        self.tool = tool
        self.detail = detail
        super().__init__(f"{tool} 参数不合法：{detail}")


class ToolResult(BaseModel):
    """工具返回值。

    ⚠️ `ok` 三态再次出现：工具可能"确定失败"（参数错、文件不存在）
    也可能"未确认"（超时，可能已经产生了副作用）。混成一个布尔
    会让重试变成不安全的操作。
    """

    model_config = ConfigDict(extra="forbid")

    content: str
    ok: bool | None = True


@dataclass(frozen=True, slots=True)
class ToolSpec:
    """工具的静态声明。"""

    name: str
    description: str
    args_model: type[BaseModel]
    effect: str = "read"  # "read" | "write"
    # 这个工具会不会产生副作用。M2 的审批门控按它分流。
    dangerous: bool = False
    # **硬护栏**：`-> str | None`。返回字符串 = 拒绝（**且人工批准也救不回来**）；
    # 返回 None = abstain，把判断交棒给审批。
    #
    # 它只回答一个问题："这次调用已经越出部署边界了吗？"
    # 它**不**回答"这个动作危险吗" —— 那是审批的活。把 `rm`、`/etc`、`sudo`
    # 这类"工作区内高危"塞进硬护栏，等于用代码剥夺人工覆盖权。
    guard: Callable[[Any], str | None] | None = None

    def schema(self) -> dict[str, Any]:
        """生成 OpenAI function schema。

        ⚠️ `title` 与 `default` 都要剥掉：
        · `title` 是 Pydantic 自动加的噪音，某些上游会把它当字段名
        · `default` 会让上游误以为字段可选（可选性由 `required` 表达）
        """
        raw = self.args_model.model_json_schema()

        def clean(node: Any) -> Any:
            if isinstance(node, dict):
                out = {}
                for k, v in node.items():
                    if k in {"title", "default"}:
                        continue
                    out[k] = clean(v)
                # anyOf:[X, null] → X（OpenAI 不认 null 联合）
                if "anyOf" in out and len(out["anyOf"]) == 2:
                    kinds = [a.get("type") for a in out["anyOf"] if isinstance(a, dict)]
                    if "null" in kinds:
                        non_null = [a for a in out["anyOf"] if a.get("type") != "null"]
                        if len(non_null) == 1:
                            return clean(non_null[0])
                return out
            if isinstance(node, list):
                return [clean(x) for x in node]
            return node

        return {
            "name": self.name,
            "description": self.description,
            "parameters": clean(raw),
        }


class ToolFunc(Protocol):
    async def __call__(self, args: BaseModel) -> ToolResult: ...


# ============================================================
# M1 的假工具（不是玩具，是仪器的探针）
# ============================================================


class EchoArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str


async def _echo(args: EchoArgs) -> ToolResult:
    return ToolResult(content=args.text)


class SlowArgs(BaseModel):
    """刻意慢的工具。

    ## 它存在的唯一目的

    造出"模型已经声明了 tool_calls，但工具还没跑完"这个**窗口**。
    中断不变量（不许留悬空 tool_call）只在这个窗口里才有意义 ——
    工具都跑完了还有什么可悬空的。

    这个窗口也是真实场景：真 bash 跑 60 秒时用户点停止，
    和在 M1 里 sleep 10 秒时点停止，是同一件事。
    """

    model_config = ConfigDict(extra="forbid")
    seconds: float = 10.0
    label: str = "slow"


# 全局取消钩子：让假工具也能被协作式取消打断。
# ⚠️ 这不是模块级全局状态污染 —— 它是**每个 Run 一份**的 token，
#    由 execute 时显式传入（见 tools.execute）。
async def _slow(args: SlowArgs, token: CancelLike | None = None) -> ToolResult:
    if token is not None:
        cancelled = await token.sleep(args.seconds)
        if cancelled:
            # ⚠️ 三态里的 None：我们**不知道**这 10 秒里有没有产生副作用
            #    （真工具可能已经写了一半文件）。所以是"未确认"，不是"失败"。
            return ToolResult(content=f"{args.label}: 被中断（结果未确认）", ok=None)
    else:
        await asyncio.sleep(args.seconds)
    return ToolResult(content=f"{args.label}: 完成")


class CancelLike(Protocol):
    async def sleep(self, seconds: float) -> bool: ...


ECHO_SPEC: Final[ToolSpec] = ToolSpec(
    name="echo",
    description="把传入的文本原样返回。用于验证工具链路。",
    args_model=EchoArgs,
)

SLOW_SPEC: Final[ToolSpec] = ToolSpec(
    name="slow",
    description="等待指定秒数后返回。用于测试中断。",
    args_model=SlowArgs,
)


class ToolRegistry:
    """名字 → (spec, 实现)。

    依赖注入：registry 由构造器传进 loop，不是模块全局。
    v1 的 40 处 `loop.ask = fake` 就是没有 DI 的直接后果。
    """

    def __init__(self) -> None:
        self._specs: dict[str, ToolSpec] = {}
        self._impls: dict[str, Any] = {}

    def register(self, spec: ToolSpec, fn: Any) -> None:
        if spec.name in self._specs:
            raise ValueError(f"工具名重复：{spec.name}")
        self._specs[spec.name] = spec
        self._impls[spec.name] = fn

    def get(self, name: str) -> tuple[ToolSpec, Any] | None:
        spec = self._specs.get(name)
        if spec is None:
            return None
        return spec, self._impls[name]

    def schemas(self) -> list[dict[str, Any]]:
        """包成 OpenAI `/v1/chat/completions` 要求的 `tools` 线格式。

        ## ⚠️⚠️ 这里曾经是错的，而且所有测试都没抓到

        `ToolSpec.schema()` 返回的是**裸**形状：

            {"name": "echo", "description": "...", "parameters": {...}}

        原代码把它直接塞进请求体 `"tools": [...]`。但 OpenAI 规范要求
        `tools` 数组里每一项都是：

            {"type": "function", "function": {"name": ..., ...}}

        （不带 `type`/`function` 那层的是 2023 年已废弃的 `functions` 字段。）

        **发出去就是 HTTP 400。** 而 181 条测试全绿，是因为所有测试都用
        自写的 `httpx.MockTransport`，**没有任何一条验证过请求体的形状** ——
        它只验证我们能不能解析上游的**响应**。第一次连真 DeepSeek/OpenAI
        就会 400，而那时的报错信息会指向"模型名不对"之类的地方。

        ## 为什么包在 registry 而不是 ToolSpec.schema()

        `schema()` 保持裸形状是**故意的**：M3 接 MCP 时，
        `tools/list` 下发的本来就是裸 JSON Schema，没有 OpenAI 那层包装。
        协议适配属于「我要发给谁」，不属于「这个工具长什么样」。
        """
        return [{"type": "function", "function": s.schema()} for s in self._specs.values()]

    def names(self) -> list[str]:
        return sorted(self._specs)

    def __len__(self) -> int:
        return len(self._specs)


def default_registry() -> ToolRegistry:
    """M1 的默认工具集：echo + slow。"""
    r = ToolRegistry()
    r.register(ECHO_SPEC, _echo)

    async def slow_impl(args: SlowArgs, token: CancelLike | None = None) -> ToolResult:
        return await _slow(args, token)

    r.register(SLOW_SPEC, slow_impl)
    return r


# ============================================================
# 执行：校验 → 跑 → 错误翻译
# ============================================================


def _format_validation_error(tool: str, err: ValidationError) -> str:
    """把 Pydantic 错误翻译成**模型能照着改**的话。

    ⚠️ 直接 `str(err)` 会给出多行 Python 报错，模型经常照着抄进下一次调用，
    于是同一个错反复出现。所以逐条压成一句。
    """
    parts = []
    for e in err.errors():
        loc = ".".join(str(x) for x in e.get("loc", ())) or "(根)"
        msg = e.get("msg", "")
        parts.append(f"{loc}: {msg}")
    return f"{tool} 参数不合法 — " + "；".join(parts)


def _accepts_token(fn: Any) -> bool:
    """工具实现是否接受 `token` 关键字参数。

    为什么不用 try/except TypeError 兜：那会把工具内部真实的 TypeError
    也当成"不支持 token"，从而**掩盖工具自己写错了**。
    静态看签名是唯一能区分这两种情况的办法。
    """
    import inspect

    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        # 内建/扩展对象拿不到签名 —— 保守当作不接受
        return False
    if "token" in params:
        return True
    # 接受 **kwargs 的也当作接受
    return any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())


@dataclass(frozen=True, slots=True)
class ValidatedCall:
    """一次**已通过参数校验**的调用。

    它存在的唯一理由：把"校验"和"执行"之间那道缝**显式化**。

    在审批门控接上之后，这两件事之间要插两个动作（硬护栏、人工审批），
    而它们的失败方式与"工具执行失败"完全不同：

        校验失败  → 模型能自己改，**不进审批、不发 tool_started**
        护栏拦截  → 越出部署边界，点批准也不算数
        审批拒绝  → 用户说不行，模型换个法子
        执行失败  → 只能重试或放弃

    如果只有一个 `execute_tool(name, args)`，这四件事只能挤在一个
    `try` 里，靠返回值的 `content` 前缀区分 —— 那等于没有区分。
    """

    name: str
    spec: ToolSpec
    fn: Any
    args: BaseModel


def hard_guard(call: ValidatedCall) -> str | None:
    """**部署边界**守卫。`None` = abstain（交棒给审批）；字符串 = 拒绝。

    ## 为什么它必须排在审批**之前**

    越出部署边界的调用，人工点批准也不算数 —— 那不是"用户想不想"的问题，
    是"这个进程根本没有权限去那儿"。排在审批之后，用户会先看到一张
    "要写 /etc/shadow，批准吗"的卡片，批准了才被告知不行。

    ## 为什么判定只做一次、实现里不重复

    重复的检查会**互相掩盖**：删掉任何一个，另一个还在，测试就不会红。
    那正是"保护是装饰"的形态 —— 代码里有两道锁，实际上只能证明一道。
    判定只在 guard 做一次，于是"删掉 guard ⇒ 越界写出去"这条变异成立。
    "实现被直接调用、绕过 guard"这条路，由 `execute_tool` 也过 guard 堵住。

    ## 反例：为什么 `dangerous` 不能代替它

    `dangerous=True` 只是"要问人"，问完就放行。而"这个路径在不在工作区里"
    不是人能不能决定的事。两者正交：`read_file` 可能 `dangerous=False` 但有路径边界。
    """
    return None if call.spec.guard is None else call.spec.guard(call.args)


def validate_tool_call(
    registry: ToolRegistry, name: str, args_json: str
) -> ValidatedCall | ToolResult:
    """纯函数：解析 + 校验，**不执行任何东西**。

    成功返回 `ValidatedCall`；失败返回 `ToolResult(ok=False)`（模型可修）。

    ## 为什么必须发生在审批**之前**

    不能让人先批准一坨坏 JSON 再报参数错 —— 那张待决卡片上写的
    "要执行的动作"根本不成立，用户是在批准一个不存在的东西。
    反过来，参数校验失败也**不该**产生 `tool_started`：
    那次调用从未接近执行，记一条 `tool_started` 会让崩溃判定表
    （有 started 无 finished ⇒ "可能已执行"）把一次纯粹的输入错误
    误报成"副作用未确认"。
    """
    entry = registry.get(name)
    if entry is None:
        return ToolResult(
            content=f"没有名为 {name!r} 的工具。可用：{', '.join(registry.names())}",
            ok=False,
        )
    spec, fn = entry

    # 1) 解析 JSON
    try:
        parsed = json.loads(args_json) if args_json.strip() else {}
    except json.JSONDecodeError as e:
        return ToolResult(content=f"{name} 的参数不是合法 JSON：{e}", ok=False)
    if not isinstance(parsed, dict):
        return ToolResult(content=f"{name} 的参数必须是 JSON 对象", ok=False)

    # 2) 校验（发生在函数体之前 —— 这就是 v1 define_tool 守的那条）
    try:
        args = spec.args_model.model_validate(parsed)
    except ValidationError as e:
        return ToolResult(content=_format_validation_error(name, e), ok=False)

    return ValidatedCall(name=name, spec=spec, fn=fn, args=args)


async def invoke_tool(
    call: ValidatedCall, *, token: CancelLike | None = None, timeout: float = 60.0
) -> ToolResult:
    """执行一个**已校验**的调用，**永不抛异常**。

        执行超时  → ok=None（**未确认**：可能已产生副作用）
        执行抛异常 → ok=False
        被中断    → ok=None（未确认）
    """
    name, fn, args = call.name, call.fn, call.args

    # ⚠️⚠️ 这里必须**看签名**决定要不要传 token，不能靠"传了再说"。
    #
    # 真实事故：第一版写的是
    #     if token is not None:
    #         res = await asyncio.wait_for(fn(args, token=token), ...)
    # 而 `_echo(args)` 根本不收 token —— 于是 echo 这个工具
    # **从第一天起就没成功执行过一次**，每次都返回
    #   "echo 执行出错：TypeError: _echo() got an unexpected keyword
    #    argument 'token'"，ok=False
    # 而测试只断言了 roles == ["user","assistant","tool","assistant"]，
    # 从没检查过 tool 消息的 content —— 于是全绿。
    #
    # 这是"只验壳不验值"最典型的形态：消息结构对了，内容是错的。
    wants_token = _accepts_token(fn)
    try:
        if token is not None and wants_token:
            res = await asyncio.wait_for(fn(args, token=token), timeout=timeout)
        else:
            res = await asyncio.wait_for(fn(args), timeout=timeout)
    except TimeoutError:
        # ⚠️ 超时是 None 不是 False：工具可能已经执行了一半并产生了副作用。
        return ToolResult(content=f"{name} 执行超时（超过 {timeout}s），结果未确认", ok=None)
    except Exception as e:  # noqa: BLE001 — 工具永不把异常抛给主循环
        return ToolResult(
            content=f"{name} 执行出错：{type(e).__name__}: {str(e)[:500]}", ok=False
        )

    if not isinstance(res, ToolResult):
        return ToolResult(content=f"{name} 返回了非法类型 {type(res).__name__}", ok=False)
    return res


async def execute_tool(
    registry: ToolRegistry,
    name: str,
    args_json: str,
    *,
    token: CancelLike | None = None,
    timeout: float = 60.0,
) -> ToolResult:
    """校验 + 执行，**永不抛异常**。

    所有失败都翻译成 `ToolResult(ok=...)`：

        未知工具      → ok=False（模型能改：换个名字）
        参数 JSON 坏  → ok=False（模型能改：修 JSON）
        参数校验失败  → ok=False（模型能改：修字段）
        执行超时      → ok=None（**未确认**：可能已产生副作用）
        执行抛异常    → ok=False
        被中断        → ok=None（未确认）

    ## 它现在只是一句组合

    `validate_tool_call` + `invoke_tool`。保留它是为了让**不需要审批**的
    调用方（单测、将来的一次性工具）仍然有一条不必自己拼两段的路径。

    需要审批的调用方**必须**分开调这两步 —— 中间要插硬护栏和审批，
    而那个位置恰恰是"合并成一个入口"最容易悄悄跳过的地方。

    ## 所以这个入口在本片之后收紧了两次

    1. **它自己过 `hard_guard`**：`dangerous=False` 但有路径边界的工具
       （M2-2 的 `read_file`）不能靠这个入口绕过边界。
    2. **它拒绝 `dangerous` 工具**：这个入口**不提供审批**。只要它还愿意跑探针，
       全项目就存在一条绕过审批的静默路径 —— 不报错、不告警，
       只在某天有人图方便时被用上。

    换句话说：本片之后它是一个「**无审批的安全捷径**」，而不是万能入口。
    """
    checked = validate_tool_call(registry, name, args_json)
    if isinstance(checked, ToolResult):
        return checked
    if (deny := hard_guard(checked)) is not None:
        return ToolResult(content=deny, ok=False)
    if checked.spec.dangerous:
        return ToolResult(
            content=(
                f"{name} 需要人工审批，必须经 _dispatch_tools 的闸门；"
                "这个入口不提供审批"
            ),
            ok=False,
        )
    return await invoke_tool(checked, token=token, timeout=timeout)
