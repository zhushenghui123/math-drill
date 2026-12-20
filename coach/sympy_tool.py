"""`math_verify` —— **隔离的符号验算工具**（`sympy` 子进程）。

## 为什么不是"让模型写 Python 跑一下"

本项目已经取消了 Docker 沙箱与 `run_shell`（见 `v2-invariants.md` 的
"明确丢弃"与 M2-1 取消的裁决）。在没有内核级隔离的前提下，**绝不允许**
执行模型给来的任意 Python 代码 —— 那是把整个进程交给它。

所以这个工具是**声明式**的：模型只给"运算 + 表达式字符串"（`op` 是
11 个枚举之一，算子写死在 `sympy_worker.py` 里），不写代码。
计算发生在**一次性的隔离子进程**里。

## 三道防线（各自独立，任一道失效仍有下一道）

① **AST 白名单**（本文件 `validate_expression`）—— **解析前**就拦：
   `ast.parse(mode="eval")` 后逐节点检查，只放行数值常量 / 一元二元算术 /
   元组列表 / 白名单名字 / 白名单函数调用。
   `ast.Attribute` **直接禁**：`().__class__.__mro__[1].__subclasses__()` 这一条
   链能把任何 `eval` 变成任意代码执行，而它的第一步永远是"点号取属性"。
   也不是黑名单式地"禁几个危险词" —— 只有枚举到的语法节点允许存在。

② **隔离子进程**（`sympy_worker.py`）—— 它**自己再跑一遍**同源 AST 白名单
   （纯 stdlib `ast.parse`，不 import 父进程模块），所以"绕过父进程直接调
   worker"不是通用 `eval`；
   `python -I`（isolated：不读 `PYTHONPATH`、不读 user site）、
   **`env={"PYTHONNOUSERSITE": "1"}`（父进程的环境变量一个都不传** ——
   `V2_API_KEY` / `MATH_DRILL_CRED_FILE` 不该出现在验算进程里）、
   `start_new_session=True`（独立进程组）、
   子进程自己 `setrlimit`（CPU 6s / 地址空间 512MB / `FSIZE=0` 不许写文件）、
   单次 JSON 进出、stdout 有字节上限。

③ **墙钟超时 + CancelToken 联动整组强杀**（本文件 `run_worker_job`）——
   默认 8 秒（远小于 `LoopConfig.tool_timeout=60`）。
   超时/取消时 `os.killpg(pid, SIGKILL)` + `wait()`：**不留孤儿、不留僵尸**。
   因为验算纯只读无副作用，超时返回的是 `ok=False`（确定失败），
   而不是外层 `invoke_tool` 那种 `ok=None`（未确认）—— 没有副作用可"未确认"。
"""

from __future__ import annotations

import ast
import asyncio
import contextlib
import json
import os
import signal
import sys
import weakref
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Final, Literal

from pydantic import BaseModel, ConfigDict, Field

from coach.tools import ToolResult, ToolSpec

#: 单次验算的墙钟超时（秒）。8s：考研题的量级里，算得出来的都在毫秒级；
#: 8s 还没完的表达式基本是"输入写错了/组合爆炸"，该让模型换个子式。
DEFAULT_TIMEOUT: Final[float] = 8.0

#: stdout 的字节上限。防止某个输出把父进程内存拖走。
MAX_STDOUT_BYTES: Final[int] = 64 * 1024

#: stderr 的字节上限（只为诊断，留一行报错就够）。
MAX_STDERR_BYTES: Final[int] = 4 * 1024

#: `order` 的上限。**父进程（`MathVerifyArgs.order`）与子进程（`sympy_worker`）
#: 必须同一个口径**：一边放行 11/12、另一边报错，就是把"参数已通过校验"变成假承诺。
MAX_ORDER: Final[int] = 12

#: 表达式长度上限（字符）。防"用超长表达式把 parse 拖死"。
MAX_EXPR_CHARS: Final[int] = 2000

#: 矩阵维数上限。8×8 的行列式/逆已经够考研用；再大就是组合爆炸。
MAX_MATRIX_DIM: Final[int] = 8

WORKER_PATH: Final[Path] = Path(__file__).with_name("sympy_worker.py")

#: 同时在跑的验算子进程上限（ADR-068 舱壁）。每个子进程 `setrlimit` 512MB ——
#: 3.7G 的宿主机上，10 个人各开一个验算就是 5G，OOM Killer 会去杀同机的
#: CouchDB / Casdoor，那不是"教练慢一点"，是"整个站挂了"。3 是留出余量的值：
#: 验算本身是毫秒级，真正的瓶颈从来不是并发数而是**病态表达式**（一个卡满 8s）。
DEFAULT_MAX_CONCURRENCY: Final[int] = 3
#: 并发闸的取值上限（env 只允许在 1..8 之间；再高就等于没有闸）。
MAX_CONCURRENCY_LIMIT: Final[int] = 8
#: 排队等待上限（秒）。超了**不排队**，直接按"队列繁忙"回一句人话 ——
#: 让模型/用户改小式子重试，而不是把 40 线程的 AnyIO 池堵在门口。
DEFAULT_QUEUE_TIMEOUT: Final[float] = 10.0
MAX_QUEUE_TIMEOUT: Final[float] = 120.0


# ============================================================
# 防线 ①：严格 AST 白名单
# ============================================================

#: 允许被"调用"的函数名（其余名字只能当符号用）。
_ALLOWED_CALLS: Final[frozenset[str]] = frozenset(
    {
        "sin", "cos", "tan", "cot", "sec", "csc",
        "asin", "acos", "atan", "acot",
        "sinh", "cosh", "tanh", "asinh", "acosh", "atanh",
        "exp", "log", "ln", "sqrt", "Abs", "sign",
        "factorial", "binomial", "gamma", "Rational", "Integer", "Float",
        "Matrix", "eye", "zeros", "ones", "diag",
        "Sum", "Product", "Integral", "Derivative", "Limit", "Eq",
        "simplify", "expand", "factor", "solve", "diff", "integrate", "limit", "series",
    }
)

#: 允许出现的**语法节点**（白名单，不是黑名单）。
#: 只列算子/语法骨架；`Attribute` / `Lambda` / 推导式 / `JoinedStr` 等一律不在其中 ——
#: 它们会落到 `_node_problem` 的兜底分支里被拒。
_ALLOWED_NODES: Final[tuple[type[ast.AST], ...]] = (
    ast.Expression,
    ast.BinOp,
    ast.UnaryOp,
    ast.Constant,
    ast.Name,
    ast.Load,
    ast.Call,
    ast.Tuple,
    ast.List,
    ast.Add,
    ast.Sub,
    ast.Mult,
    ast.Div,
    ast.Pow,
    ast.Mod,
    ast.FloorDiv,
    ast.UAdd,
    ast.USub,
)


def _node_problem(node: ast.AST) -> str | None:
    """单个节点的问题（`None` = 放行）。**

    每条拒绝都带**为什么**：模型看到"不允许属性访问"才知道换成 `**`；
    只看到"参数非法"它会原样重试。
    """
    if isinstance(node, ast.Attribute):
        # ⚠️ 这是整个白名单里最重要的一条：`().__class__.__mro__[1].__subclasses__()`
        #    的第一步就是点号取属性。禁掉它，那条链在语法层就断了。
        return "不允许属性访问（`.` 运算符）—— 乘方用 `**`，取函数用白名单名字（如 `Abs(x)`）"
    if isinstance(node, (ast.Lambda, ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
        return f"不允许 {type(node).__name__}（匿名函数/推导式）"
    if isinstance(node, ast.NamedExpr):
        return "不允许赋值表达式（`:=`）"
    if isinstance(node, ast.JoinedStr):
        return "不允许 f-string"
    if isinstance(node, ast.Name):
        if node.id.startswith("_"):
            return f"不允许下划线开头的标识符：`{node.id}`"
        return None
    if isinstance(node, ast.Call):
        if not isinstance(node.func, ast.Name):
            return "只能直接调用白名单函数（不允许 `f()[...]` 或 `a.b()` 这类调用）"
        if node.func.id not in _ALLOWED_CALLS:
            return f"不允许调用 `{node.func.id}`（可用：{', '.join(sorted(_ALLOWED_CALLS))}）"
        if node.keywords:
            return "函数调用不接受关键字参数（用位置参数，如 `Sum(x, (x, 1, n))`）"
        return None
    if isinstance(node, ast.Constant):
        if isinstance(node.value, (bool, int, float, complex)):
            return None
        return f"不允许 {type(node.value).__name__} 常量（表达式里只能有数）"
    if isinstance(node, _ALLOWED_NODES):
        return None
    return f"不允许的语法：{type(node).__name__}"


def validate_expression(expr: str) -> str | None:
    """跑 `ast.parse` 并逐节点核对白名单。`None` = 安全，字符串 = 拒绝原因。"""
    if not isinstance(expr, str) or expr.strip() == "":
        return "表达式不能为空"
    if len(expr) > MAX_EXPR_CHARS:
        return f"表达式过长（{len(expr)} 字符，上限 {MAX_EXPR_CHARS}）"
    try:
        tree = ast.parse(expr, mode="eval")
    except SyntaxError as exc:
        return f"表达式语法错误：{exc.msg}"
    for node in ast.walk(tree):
        problem = _node_problem(node)
        if problem is not None:
            return problem
    return None


# ============================================================
# 防线 ②③：隔离子进程
# ============================================================


class SympyToolError(RuntimeError):
    """验算基础设施层面的失败（起不来 / 输出不可解析）。"""


class SympyTimeout(SympyToolError):
    """墙钟超时（子进程已被整组强杀）。"""


class SympyCancelled(SympyToolError):
    """被 `CancelToken` 取消（同样整组强杀）。"""


class SympyBusy(SympyToolError):
    """在并发闸前排队超时（**没有**启动子进程 ⇒ 确定没执行，不是"未确认"）。"""


# ------------------------------------------------------------
# 并发闸（ADR-068）
# ------------------------------------------------------------

#: 每个事件循环一个闸。**不能**做成模块级单例：`asyncio.Semaphore` 会绑住
#: 第一次 await 它的那个 loop，而测试（`IsolatedAsyncioTestCase`）每个用例都是
#: 一个新 loop —— 单例会让第二个用例直接 `bound to a different event loop`。
#: `WeakKeyDictionary` 保证 loop 回收时闸也一起回收，不会在长跑进程里累积。
_GATES: "weakref.WeakKeyDictionary[Any, asyncio.Semaphore]" = weakref.WeakKeyDictionary()


def max_concurrency() -> int:
    """`V2_SYMPY_MAX_CONCURRENCY`（默认 3）。**非法值 fail-closed**：抛而不是悄悄用默认值。

    悄悄回落默认值的话，运维把 `12` 写错成 `1O`（字母 O）就"看起来改了其实没改"，
    而这类静默降级正是本仓最恨的那一类假绿。
    """
    raw = os.environ.get("V2_SYMPY_MAX_CONCURRENCY", "").strip()
    if not raw:
        return DEFAULT_MAX_CONCURRENCY
    try:
        n = int(raw)
    except ValueError:
        raise ValueError(f"V2_SYMPY_MAX_CONCURRENCY 必须是整数，收到 {raw!r}") from None
    if not 1 <= n <= MAX_CONCURRENCY_LIMIT:
        raise ValueError(
            f"V2_SYMPY_MAX_CONCURRENCY 必须在 1..{MAX_CONCURRENCY_LIMIT} 之间，收到 {n}"
        )
    return n


def queue_timeout() -> float:
    """`V2_SYMPY_QUEUE_TIMEOUT`（秒，默认 10）。同样 fail-closed。"""
    raw = os.environ.get("V2_SYMPY_QUEUE_TIMEOUT", "").strip()
    if not raw:
        return DEFAULT_QUEUE_TIMEOUT
    try:
        v = float(raw)
    except ValueError:
        raise ValueError(f"V2_SYMPY_QUEUE_TIMEOUT 必须是数字，收到 {raw!r}") from None
    if not (0 < v <= MAX_QUEUE_TIMEOUT):
        raise ValueError(
            f"V2_SYMPY_QUEUE_TIMEOUT 必须在 (0, {MAX_QUEUE_TIMEOUT:g}] 秒之间，收到 {v}"
        )
    return v


def _gate() -> asyncio.Semaphore:
    """当前事件循环的闸（首次用的时候按 env 建）。"""
    loop = asyncio.get_running_loop()
    sem = _GATES.get(loop)
    if sem is None:
        sem = asyncio.Semaphore(max_concurrency())
        _GATES[loop] = sem
    return sem


def _child_env() -> dict[str, str]:
    """子进程的环境：**只有一项**。

    ⚠️ 不是 `os.environ.copy()` 再去掉几个 —— 那挡不住"以后有人往环境里加
    一个新凭据变量"。父进程的所有环境变量（`V2_API_KEY`、
    `MATH_DRILL_CRED_FILE`、代理设置……）都**不该**出现在验算进程里。
    `PYTHONNOUSERSITE=1` 是唯一需要给它的：告诉我别 import 用户 site。
    """
    return {"PYTHONNOUSERSITE": "1"}


def _release_transport(proc: asyncio.subprocess.Process) -> None:
    """显式释放子进程 transport 的管道（Python 3.12 上**没有** `Process.close()`）。

    不显式关的后果：transport 只能等 GC 里的 `BaseSubprocessTransport.__del__`
    去关管道，而那时事件循环往往**已经关了** ⇒
    `RuntimeError: Event loop is closed`，在 pytest 下就是一条
    `PytestUnraisableExceptionWarning`（3.12 有、3.14 无 —— `Process.close()`
    是 3.13 才加的）。
    """
    transport = getattr(proc, "_transport", None)
    if transport is None:
        return
    with contextlib.suppress(Exception):
        transport.close()


async def _terminate(proc: asyncio.subprocess.Process) -> None:
    """**整组**强杀 + 回收 + 释放管道。

    ⚠️ `os.killpg(proc.pid, SIGKILL)` 而不是 `proc.kill()`：
    `start_new_session=True` 让子进程成为进程组长（pgid == pid），
    所以 killpg 恰好只杀这一组 —— 它自己 spawn 的东西（当前没有，但将来可能有）
    也会一起死。只 kill 主 pid 会留下孤儿 CPU 进程。
    """
    if proc.returncode is not None:
        _release_transport(proc)      # 已经死了就别再杀（pid 可能已被复用）
        return
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(proc.pid, signal.SIGKILL)
    with contextlib.suppress(Exception):
        await asyncio.wait_for(proc.wait(), timeout=2.0)
    _release_transport(proc)


async def _read_bounded(stream: asyncio.StreamReader, limit: int) -> tuple[bytes, bool]:
    """**读到 EOF** 或读超 `limit` 为止，返回 `(字节, 是否超限)`。

    ⚠️ 为什么不能一次 `await stream.read(limit)`：`StreamReader.read(n)` 在
    `n > 0` 时**只要有任何字节可读就返回**（它不等到 EOF）。子进程把 JSON
    分两次 `write+flush`（比如先写半行再写后半行）时，父进程读到的是半行，
    然后 `json.loads` 直接炸 —— 这是一次实证复现的假失败（工具本身没错，
    错是我们没读完）。
    """
    buf = bytearray()
    while True:
        want = min(8192, limit - len(buf) + 1)
        chunk = await stream.read(want)
        if not chunk:
            return bytes(buf), False
        buf.extend(chunk)
        if len(buf) > limit:
            return bytes(buf[: limit]), True


async def _talk(proc: asyncio.subprocess.Process, payload: bytes) -> tuple[bytes, bytes]:
    """把 payload 写进 stdin，读回 stdout（**有字节上限**）与一段 stderr。

    ⚠️ stdout / stderr 必须**并发**读、且各自读到 EOF：顺序读时，子进程写满
    Linux 64KB pipe 缓冲就会阻塞在 write 上，而父进程正卡在等 stdout 的 EOF —
    —— 双方互等，只能干等到 8s 墙钟强杀。并发读让 stderr 永远不会堵住子进程。
    """
    assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
    proc.stdin.write(payload)
    await proc.stdin.drain()
    proc.stdin.close()

    out_task = asyncio.create_task(_read_bounded(proc.stdout, MAX_STDOUT_BYTES))
    err_task = asyncio.create_task(_read_bounded(proc.stderr, MAX_STDERR_BYTES))
    out: bytes | None = None
    err: bytes = b""
    try:
        pending: set[asyncio.Task[Any]] = {out_task, err_task}
        while pending:
            done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                if task is out_task:
                    got, exceeded = task.result()
                    if exceeded:
                        # ⚠️ 立刻抛：不 `proc.wait()`，也不等 stderr 读完。交给
                        #    `run_worker_job` 的 `finally` 强杀 —— 否则要等满 8s 墙钟，
                        #    一个往 stdout 灌垃圾的 worker 能把每轮对话拖住。
                        raise SympyToolError(
                            f"验算子进程输出超过上限（>{MAX_STDOUT_BYTES} 字节）"
                        )
                    out = got
                else:
                    err, _ = task.result()
    finally:
        for task in (out_task, err_task):
            if not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task

    await proc.wait()
    return out or b"", err


async def run_worker_job(
    payload: dict[str, Any],
    *,
    timeout: float = DEFAULT_TIMEOUT,
    token: Any = None,
    worker_path: Path | None = None,
    extra_args: Sequence[str] = (),
    queue_timeout_override: float | None = None,
    gate: asyncio.Semaphore | None = None,
) -> dict[str, Any]:
    """跑一次隔离子进程验算，返回它那行 JSON（`{"ok": ..., ...}`）。

    超时 / 取消 / 协议错误都抛 `SympyToolError` 的子类；**无论怎么退出都强杀并回收**。
    `worker_path` / `extra_args` 是**测试注入口**（用假 worker 验"超时会杀干净"
    与"环境变量没漏"），生产不传。

    **并发闸**（ADR-068）：起子进程前先抢一个名额（全局 ≤ `V2_SYMPY_MAX_CONCURRENCY`），
    排队超过 `V2_SYMPY_QUEUE_TIMEOUT` 就抛 `SympyBusy`（**不排队硬等** —— 门口的
    那 40 个 AnyIO 线程等不起）。`gate` / `queue_timeout_override` 是测试注入口。
    """
    sem = gate if gate is not None else _gate()
    qtimeout = queue_timeout() if queue_timeout_override is None else queue_timeout_override
    try:
        await asyncio.wait_for(sem.acquire(), timeout=qtimeout)
    except (TimeoutError, asyncio.TimeoutError):
        raise SympyBusy(
            f"当前符号验算队列繁忙，请稍后重试（排队已超过 {qtimeout:g}s）"
        ) from None

    try:
        return await _run_worker_job_holding_slot(
            payload,
            timeout=timeout,
            token=token,
            worker_path=worker_path,
            extra_args=extra_args,
        )
    finally:
        # ⚠️ 无论如何都要还名额：异常/超时/取消都不许把闸吃掉 —— 漏一次就永久少一格，
        #    直到重启进程，而那种"越用越慢"的故障没人查得出来。
        sem.release()


async def _run_worker_job_holding_slot(
    payload: dict[str, Any],
    *,
    timeout: float,
    token: Any,
    worker_path: Path | None,
    extra_args: Sequence[str],
) -> dict[str, Any]:
    """真的起子进程那一段（调用方已持有并发名额）。"""
    argv = [sys.executable, "-I", str(worker_path or WORKER_PATH), *extra_args]
    proc = await asyncio.create_subprocess_exec(
        *argv,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=_child_env(),
        start_new_session=True,
    )

    talk = asyncio.create_task(_talk(proc, json.dumps(payload, ensure_ascii=False).encode()))
    timer = asyncio.create_task(asyncio.sleep(timeout))
    waiter = asyncio.create_task(token.wait()) if token is not None else None
    waiters: set[asyncio.Task[Any]] = {talk, timer}
    if waiter is not None:
        waiters.add(waiter)

    try:
        done, _pending = await asyncio.wait(waiters, return_when=asyncio.FIRST_COMPLETED)
        if talk in done:
            out, err = talk.result()
        elif waiter is not None and waiter in done:
            raise SympyCancelled("符号验算被取消")
        else:
            raise SympyTimeout(f"符号验算超时（{timeout:g}s）")
    finally:
        for task in (timer, waiter, talk):
            if task is not None and not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
        # ⚠️ 无论正常、超时、取消还是异常，都走这里。验算进程绝不许留在后台。
        await _terminate(proc)

    if not out.strip():
        detail = err.decode("utf-8", "replace").strip().splitlines()[-1:] or ["（无输出）"]
        raise SympyToolError(f"验算子进程没有输出：{detail[0][:300]}")
    try:
        result = json.loads(out.decode("utf-8", "replace").splitlines()[0])
    except ValueError as exc:
        raise SympyToolError(f"验算子进程输出不是 JSON：{exc}") from None
    if not isinstance(result, dict):
        raise SympyToolError("验算子进程输出不是对象")
    return result


# ============================================================
# 参数模型
# ============================================================

Operation = Literal[
    "simplify",
    "equal",
    "diff",
    "integrate",
    "limit",
    "series",
    "solve",
    "matrix_det",
    "matrix_rref",
    "matrix_inv",
    "matrix_eigenvals",
]


class MathVerifyArgs(BaseModel):
    """`math_verify` 的参数（**没有代码**，只有运算名与表达式字符串）。"""

    model_config = ConfigDict(extra="forbid")

    op: Operation
    expr: str | None = Field(default=None, description="表达式（如 ``x**2+sin(x)``）")
    expected: str | None = Field(default=None, description="op=equal 时要比较的另一边")
    var: str | None = Field(default=None, description="变量名（默认 x）")
    order: int | None = Field(default=None, ge=1, le=MAX_ORDER, description="求导阶数/展开阶数")
    lower: str | None = Field(default=None, description="定积分下限")
    upper: str | None = Field(default=None, description="定积分上限")
    to: str | None = Field(default=None, description="极限趋向的点（如 0、oo）")
    dir: Literal["+-", "+", "-"] | None = Field(default=None, description="极限方向")
    x0: str | None = Field(default=None, description="展开中心（默认 0）")
    exprs: list[str] | None = Field(default=None, description="op=solve：方程列表")
    vars: list[str] | None = Field(default=None, description="op=solve：未知数列表")
    matrix: list[list[str]] | None = Field(default=None, description="矩阵（字符串二维列表，≤8×8）")


def _check_var(name: str) -> str | None:
    """变量名只能是一个普通标识符（不能是表达式/属性/下划线开头）。"""
    if not isinstance(name, str) or name.strip() == "":
        return "变量名不能为空"
    if not name.isidentifier() or name.startswith("_"):
        return f"变量名必须是不以下划线开头的标识符：{name!r}"
    return None


def validate_args(args: MathVerifyArgs) -> str | None:
    """按 `op` 检查必填项 + 每个表达式都过 AST 白名单。"""
    op = args.op
    expr_ops = {"simplify", "equal", "diff", "integrate", "limit", "series"}
    if op in expr_ops:
        if args.expr is None:
            return f"op={op} 需要 `expr`"
        checks: list[tuple[str, str | None]] = [("expr", args.expr)]
        if op == "equal":
            if args.expected is None:
                return "op=equal 需要 `expected`（要比较的另一边）"
            checks.append(("expected", args.expected))
        if op == "integrate":
            for name, value in (("lower", args.lower), ("upper", args.upper)):
                if value is not None:
                    checks.append((name, value))
            if (args.lower is None) != (args.upper is None):
                return "定积分要同时给 lower 与 upper；不定积分两个都别给"
        if op == "limit":
            if args.to is None:
                return "op=limit 需要 `to`（趋向的点）"
            checks.append(("to", args.to))
        if op == "series" and args.x0 is not None:
            # ⚠️ 这一条是**补上的漏洞**：`x0` 一旦直接进 `parse_expr`，
            #    `().__class__.__mro__[1].__subclasses__().__len__()` 就能在
            #    子进程里真的跑起来（实证复现过，返回真实子类数）。凡是进
            #    `parse_expr` 的**字符串**字段都必须过同一道 AST 白名单。
            checks.append(("x0", args.x0))
        for name, value in checks:
            problem = validate_expression(value)
            if problem is not None:
                return f"{name}：{problem}"
    elif op == "solve":
        if not args.exprs:
            return "op=solve 需要 `exprs`（方程字符串列表）"
        if not args.vars:
            return "op=solve 需要 `vars`（未知数字符串列表）"
        for i, text in enumerate(args.exprs):
            problem = validate_expression(text)
            if problem is not None:
                return f"exprs[{i}]：{problem}"
        for name in args.vars:
            problem = _check_var(name)
            if problem is not None:
                return problem
    else:  # matrix_*
        if not args.matrix:
            return f"op={op} 需要 `matrix`（字符串二维列表）"
        if len(args.matrix) > MAX_MATRIX_DIM or any(
            len(row) > MAX_MATRIX_DIM for row in args.matrix
        ):
            return f"矩阵最多 {MAX_MATRIX_DIM}×{MAX_MATRIX_DIM}"
        for r, row in enumerate(args.matrix):
            for c, cell in enumerate(row):
                problem = validate_expression(cell)
                if problem is not None:
                    return f"matrix[{r}][{c}]：{problem}"

    if args.var is not None:
        problem = _check_var(args.var)
        if problem is not None:
            return problem
    return None


def _worker_args(args: MathVerifyArgs) -> dict[str, Any]:
    """只把**这个 op 用得上**的字段送给子进程（多送的字段等于给它更多攻击面）。"""
    op = args.op
    out: dict[str, Any] = {}
    if op in {"simplify", "equal", "diff", "integrate", "limit", "series"}:
        out["expr"] = args.expr
        if op == "equal":
            out["expected"] = args.expected
        if op in {"diff", "integrate", "limit", "series"}:
            out["var"] = args.var or "x"
        if op == "diff" and args.order is not None:
            out["order"] = args.order
        if op == "integrate":
            out["lower"] = args.lower
            out["upper"] = args.upper
        if op == "limit":
            out["to"] = args.to
            out["dir"] = args.dir or "+-"
        if op == "series":
            out["x0"] = args.x0 or "0"
            out["order"] = args.order or 6
    elif op == "solve":
        out["exprs"] = args.exprs
        out["vars"] = args.vars
    else:
        out["matrix"] = args.matrix
    return out


_VERIFY_DESCRIPTION = (
    "**符号验算**（SymPy，只读、隔离、无副作用）。研数服务端按防剧透规则**不给标准答案**，"
    "所以涉及求导、积分、极限、级数展开、方程求解、行列式/逆矩阵/特征值，或要核对"
    "用户推导与你的结果是否等价时，**先来这里验算**，不要心算蒙结果。\n"
    "`op` 只能是：simplify（化简）、equal（判等价，需 expected）、diff（求导，可给 order）、"
    "integrate（不定/定积分，定积分给 lower+upper）、limit（极限，需 to，可选 dir）、"
    "series（展开，可给 x0/order）、solve（解方程，需 exprs+vars）、"
    "matrix_det / matrix_rref / matrix_inv / matrix_eigenvals（需 matrix，≤8×8）。\n"
    "表达式写 SymPy 语法：`**` 是乘方（不是 `^`），`sin(x)`、`sqrt(2)`、`pi`、`oo`、`E`、`I`。"
    "**没有代码执行能力**：只接受数学表达式，`.__class__` 之类会被直接拒绝。"
    "返回纯文本 + LaTeX 形式，可直接引用给用户。"
)


def make_math_verify(
    *, timeout: float = DEFAULT_TIMEOUT, worker_path: Path | None = None
) -> tuple[ToolSpec, Any]:
    """造一份 `math_verify`，返回 `(spec, impl)`（与 `probe_tools` 同形）。

    ⚠️ 构造时就把并发闸的两个 env 读一遍（`max_concurrency()` / `queue_timeout()`）——
    **写错了要在这里炸，不是等第一个用户来验算时才炸**（ADR-068 fail-closed）。
    """
    max_concurrency()
    queue_timeout()

    async def _impl(args: MathVerifyArgs, token: Any = None) -> ToolResult:
        problem = validate_args(args)
        if problem is not None:
            # ⚠️ AST 层拒绝 = 确定没执行（连子进程都没起）⇒ ok=False，不是 None。
            return ToolResult(content=f"math_verify 拒绝了这次调用：{problem}", ok=False)

        payload = {"op": args.op, "args": _worker_args(args)}
        try:
            result = await run_worker_job(
                payload, timeout=timeout, token=token, worker_path=worker_path
            )
        except SympyTimeout as exc:
            # 纯只读无副作用 ⇒ 超时是**确定失败**（不是外层 invoke_tool 那种 ok=None）
            return ToolResult(
                content=f"{exc} —— 表达式可能过于复杂；换更小的子式，或对矩阵降维后再试",
                ok=False,
            )
        except SympyBusy as exc:
            # 没起子进程 ⇒ 确定没执行。给一句能给用户照念的话，别让它去猜"是不是我式子写错了"。
            return ToolResult(content=str(exc), ok=False)
        except SympyCancelled:
            return ToolResult(content="math_verify 被取消（本轮停止）", ok=False)
        except SympyToolError as exc:
            return ToolResult(content=f"math_verify 失败：{exc}", ok=False)

        if result.get("ok") is not True:
            return ToolResult(
                content=f"验算失败：{result.get('error') or '（子进程没说原因）'}", ok=False
            )
        lines = result.get("lines")
        text = "\n".join(str(x) for x in lines) if isinstance(lines, list) else str(lines)
        return ToolResult(content=text or "（验算没有输出）")

    spec = ToolSpec(
        name="math_verify",
        description=_VERIFY_DESCRIPTION,
        args_model=MathVerifyArgs,
        effect="read",
        dangerous=False,
    )
    return spec, _impl


__all__ = [
    "DEFAULT_TIMEOUT",
    "MAX_MATRIX_DIM",
    "MAX_ORDER",
    "MAX_STDERR_BYTES",
    "MAX_STDOUT_BYTES",
    "MathVerifyArgs",
    "DEFAULT_MAX_CONCURRENCY",
    "DEFAULT_QUEUE_TIMEOUT",
    "SympyBusy",
    "SympyCancelled",
    "SympyTimeout",
    "SympyToolError",
    "make_math_verify",
    "max_concurrency",
    "queue_timeout",
    "run_worker_job",
    "validate_args",
    "validate_expression",
]
