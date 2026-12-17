"""`math_verify`：AST 白名单 + 隔离子进程 + 超时强杀。

## 这四条断言，每一条都对应一次"真出过事"的形态

1. **逃逸拦截**（`().__class__.__mro__`、下划线标识符、非白名单调用）——
   在 **AST 层**就拒，连子进程都不起。判据是"子进程计数为 0"，
   不是"返回了 ok=False"（重试/报错也会 ok=False）。
2. **环境变量零泄露** —— 父进程塞假凭据，子进程环境里一个都不许有。
   判据是真把子进程的 `os.environ` 读回来。
3. **超时整组强杀** —— 用假 worker 睡死，判据是**它的 pid 真的没了**
   （`os.kill(pid, 0)` 抛 ProcessLookupError）。只 kill 主 pid 会留孤儿。
4. **只读无副作用** —— 没有 `exec`/`eval` 面：`open('x')`、`'str'`、
   属性访问全在 AST 层被拒。

假 worker 用 `run_worker_job(worker_path=...)` 注入（测试注入口，生产不传）。
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import textwrap

import pytest
from pydantic import ValidationError

from coach.sympy_tool import (
    MathVerifyArgs,
    SympyToolError,
    make_math_verify,
    run_worker_job,
    validate_args,
    validate_expression,
)

# ============================================================
# ① AST 白名单
# ============================================================


@pytest.mark.parametrize(
    "expr",
    [
        "().__class__",
        "x.__class__.__mro__[1]",
        "(1).real",
        "x.__dict__",
    ],
)
def test_attribute_access_is_rejected_before_any_subprocess(expr):
    """★ 属性访问一律拒 —— `().__class__.__mro__[1].__subclasses__()` 那条链的入口。"""
    problem = validate_expression(expr)
    assert problem is not None, f"{expr!r} 竟然通过了白名单"
    assert "属性访问" in problem or "Subscript" in problem or "语法" in problem


@pytest.mark.parametrize("expr", ["_x", "__import__", "_"])
def test_underscore_identifiers_are_rejected(expr):
    problem = validate_expression(expr)
    assert problem is not None
    assert "下划线" in problem


@pytest.mark.parametrize(
    "expr",
    ["open('x')", "eval('1')", "exec('x')", "__import__('os')", "getattr(x, 'a')"],
)
def test_calls_outside_the_whitelist_are_rejected(expr):
    problem = validate_expression(expr)
    assert problem is not None
    assert "不允许" in problem


@pytest.mark.parametrize("expr", ["'abc'", '"str"', "[i for i in (1,2)]", "lambda x: x", "(x := 1)"])
def test_non_numeric_constants_and_comprehensions_are_rejected(expr):
    assert validate_expression(expr) is not None


__all__ = []  # 下面是函数名别被当成测试收集


@pytest.mark.parametrize(
    "expr",
    [
        "x**2 + sin(x)",
        "-cos(pi*x)/2",
        "sqrt(2)*I",
        "Sum(x, (x, 1, n))",
        "Integral(x**2, (x, 0, 1))",
        "Matrix([[1, 2], [3, 4]])",
        "exp(-x**2/2)/sqrt(2*pi)",
        "oo",
    ],
)
def test_legit_math_expressions_pass_the_whitelist(expr):
    assert validate_expression(expr) is None, f"{expr!r} 被误拦了"


async def test_ast_rejection_never_spawns_a_subprocess(monkeypatch):
    """★ 判据是"子进程没被起过" —— 只看 ok=False 的话，语法错误也是 ok=False。"""
    calls: list[object] = []

    async def spy(*a, **kw):  # noqa: ANN002, ANN003
        calls.append((a, kw))
        raise AssertionError("不该起子进程")

    monkeypatch.setattr("coach.sympy_tool.run_worker_job", spy)

    spec, impl = make_math_verify()
    result = await impl(MathVerifyArgs(op="simplify", expr="().__class__"))

    assert result.ok is False
    assert "不允许" in result.content
    assert calls == [], "AST 拒绝之后仍然起了子进程"


# ============================================================
# ② 真算：正确性与 LaTeX
# ============================================================


async def _run(**kwargs):
    _spec, impl = make_math_verify()
    return await impl(MathVerifyArgs(**kwargs))


async def test_simplify_and_latex_output():
    r = await _run(op="simplify", expr="(x+1)**2 - x**2 - 2*x")
    assert r.ok is True
    assert "1" in r.content
    assert "LaTeX" in r.content


async def test_diff_with_order():
    r = await _run(op="diff", expr="x**4", var="x", order=2)
    assert r.ok is True
    assert "12*x**2" in r.content


async def test_definite_and_indefinite_integrate():
    definite = await _run(op="integrate", expr="x", var="x", lower="0", upper="1")
    assert definite.ok is True and "1/2" in definite.content

    indefinite = await _run(op="integrate", expr="cos(x)", var="x")
    assert indefinite.ok is True and "sin(x)" in indefinite.content


async def test_limit_and_series():
    lim = await _run(op="limit", expr="sin(x)/x", var="x", to="0")
    assert lim.ok is True and "1" in lim.content

    ser = await _run(op="series", expr="exp(x)", var="x", order=4)
    assert ser.ok is True and "x**2/2" in ser.content


async def test_equal_reports_equivalent_and_difference():
    yes = await _run(op="equal", expr="(x+1)**2", expected="x**2+2*x+1")
    assert yes.ok is True and "等价" in yes.content

    no = await _run(op="equal", expr="(x+1)**2", expected="x**2+1")
    assert no.ok is True
    assert "不等价" in no.content and "2*x" in no.content


async def test_solve_and_matrix_ops():
    sol = await _run(op="solve", exprs=["x**2-1"], vars=["x"])
    assert sol.ok is True and "1" in sol.content and "-1" in sol.content

    det = await _run(op="matrix_det", matrix=[["1", "2"], ["3", "4"]])
    assert det.ok is True and "-2" in det.content

    inv = await _run(op="matrix_inv", matrix=[["1", "2"], ["2", "4"]])
    assert inv.ok is True and "不可逆" in inv.content

    ev = await _run(op="matrix_eigenvals", matrix=[["2", "0"], ["0", "3"]])
    assert ev.ok is True and "2" in ev.content


async def test_wrong_syntax_returns_ok_false_with_a_fixable_message():
    """语法错是**模型能自己修**的（`^` 不是乘方）—— 所以 ok=False + 说清怎么改。"""
    r = await _run(op="simplify", expr="x^2 +")
    assert r.ok is False
    assert "语法错误" in r.content


async def test_matrix_dimension_limit():
    big = [[str(i + j) for j in range(9)] for i in range(9)]
    r = await _run(op="matrix_det", matrix=big)
    assert r.ok is False
    assert "8×8" in r.content


async def test_missing_required_args_are_reported_per_op():
    assert validate_args(MathVerifyArgs(op="simplify")) is not None
    assert validate_args(MathVerifyArgs(op="equal", expr="x")) is not None
    assert validate_args(MathVerifyArgs(op="solve", vars=["x"])) is not None
    assert validate_args(MathVerifyArgs(op="matrix_det")) is not None
    assert "lower" in (validate_args(MathVerifyArgs(op="integrate", expr="x", lower="0")) or "")


def test_extra_fields_are_forbidden():
    with pytest.raises(ValidationError):
        MathVerifyArgs(op="simplify", expr="x", code="print(1)")


# ============================================================
# ③ 环境变量零泄露（用假 worker 读回真实子进程环境）
# ============================================================


async def test_child_process_env_is_stripped(tmp_path, monkeypatch):
    """★ 父进程塞假凭据 ⇒ 子进程环境里**一个都没有**（只有 PYTHONNOUSERSITE）。"""
    monkeypatch.setenv("V2_API_KEY", "SECRET_KEY_DO_NOT_LEAK")
    monkeypatch.setenv("MATH_DRILL_CRED_FILE", "/tmp/secret-cred")
    monkeypatch.setenv("SOME_OTHER_SECRET", "xyz")

    worker = tmp_path / "env_worker.py"
    worker.write_text(
        textwrap.dedent(
            """
            import json, os, sys
            sys.stdin.readline()
            print(json.dumps({"ok": True, "lines": [json.dumps(sorted(os.environ))]}), flush=True)
            """
        ),
        encoding="utf-8",
    )

    result = await run_worker_job({"op": "noop", "args": {}}, timeout=15.0, worker_path=worker)

    keys = set(json.loads(result["lines"][0]))
    assert "V2_API_KEY" not in keys, f"子进程看到了宿主凭据：{keys}"
    assert "MATH_DRILL_CRED_FILE" not in keys
    assert "SOME_OTHER_SECRET" not in keys
    # ⚠️ `LC_CTYPE` 是**解释器自己**加进去的（PEP 538 的 locale coercion：
    #    环境里没有 locale 变量时它补一个 C.UTF-8），不是我们传的。
    #    所以判据是"除了这两个，什么都没有"。
    assert keys <= {"PYTHONNOUSERSITE", "LC_CTYPE"}, f"子进程环境不是最小集：{keys}"


# ============================================================
# ④ 超时整组强杀：pid 真的没了
# ============================================================


async def test_timeout_kills_the_child_and_leaves_no_process(tmp_path):
    """★ 睡死的 worker 必须在超时后被**整组**杀掉，且 pid 真的不存在了。"""
    pid_file = tmp_path / "child.pid"
    worker = tmp_path / "hang_worker.py"
    worker.write_text(
        textwrap.dedent(
            f"""
            import os, sys, time
            sys.stdin.readline()
            with open({str(pid_file)!r}, "w") as fh:
                fh.write(str(os.getpid()))
                fh.flush()
            time.sleep(120)
            """
        ),
        encoding="utf-8",
    )

    loop = asyncio.get_running_loop()
    start = loop.time()
    with pytest.raises(SympyToolError) as ei:
        await run_worker_job({"op": "noop", "args": {}}, timeout=0.8, worker_path=worker)
    elapsed = loop.time() - start

    assert "超时" in str(ei.value)
    assert elapsed < 10.0, f"超时没生效（等了 {elapsed:.1f}s）"

    pid = int(pid_file.read_text())
    # 给内核一点时间回收
    for _ in range(100):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            break
        await asyncio.sleep(0.05)
    else:
        os.kill(pid, 9)
        pytest.fail(f"超时后子进程 {pid} 还活着（孤儿 CPU 进程）")


async def test_timeout_through_the_tool_is_ok_false_not_unconfirmed(tmp_path):
    """工具层：超时 ⇒ `ok=False`（**不是** `None`）—— 纯只读没有副作用可"未确认"。"""
    worker = tmp_path / "hang_worker.py"
    worker.write_text(
        "import sys, time\nsys.stdin.readline()\ntime.sleep(60)\n", encoding="utf-8"
    )
    _spec, impl = make_math_verify(timeout=0.8, worker_path=worker)

    r = await impl(MathVerifyArgs(op="simplify", expr="x"))

    assert r.ok is False
    assert "超时" in r.content


async def test_cancel_token_kills_the_child(tmp_path):
    """`CancelToken` 一置位，验算进程立刻被整组杀掉（不等超时）。"""
    from coach.run_manager import CancelToken

    pid_file = tmp_path / "c.pid"
    worker = tmp_path / "hang_worker.py"
    worker.write_text(
        textwrap.dedent(
            f"""
            import os, sys, time
            sys.stdin.readline()
            with open({str(pid_file)!r}, "w") as fh:
                fh.write(str(os.getpid()))
                fh.flush()
            time.sleep(60)
            """
        ),
        encoding="utf-8",
    )

    token = CancelToken()
    task = asyncio.create_task(
        run_worker_job({"op": "noop", "args": {}}, timeout=30.0, token=token, worker_path=worker)
    )
    for _ in range(100):
        if pid_file.exists() and pid_file.read_text():
            break
        await asyncio.sleep(0.05)
    token.cancel("user_cancelled")

    with pytest.raises(SympyToolError):
        await asyncio.wait_for(task, timeout=10.0)

    pid = int(pid_file.read_text())
    for _ in range(100):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            break
        await asyncio.sleep(0.05)
    else:
        os.kill(pid, 9)
        pytest.fail(f"取消后子进程 {pid} 还活着")


# ============================================================
# ⑤ 工具契约与装配
# ============================================================


def test_tool_spec_is_readonly_and_not_dangerous():
    spec, _impl = make_math_verify()
    assert spec.name == "math_verify"
    assert spec.effect == "read"
    assert spec.dangerous is False, "只读验算不该走审批（会打断讲题节奏）"


async def test_real_worker_runs_under_isolated_python():
    """真 worker 是用 `-I` 起的：它必须还能 import sympy（site-packages 不受影响）。"""
    result = await run_worker_job(
        {"op": "simplify", "args": {"expr": "1+1"}}, timeout=30.0
    )
    assert result["ok"] is True


def test_worker_path_points_at_an_existing_file():
    from coach.sympy_tool import WORKER_PATH

    assert WORKER_PATH.exists(), f"worker 脚本不在：{WORKER_PATH}"


async def test_error_in_worker_is_reported_not_hidden(tmp_path):
    worker = tmp_path / "bad_worker.py"
    worker.write_text("import sys\nsys.stdin.readline()\nprint('not json', flush=True)\n")
    with pytest.raises(SympyToolError):
        await run_worker_job({"op": "noop"}, timeout=15.0, worker_path=worker)


async def test_empty_worker_output_is_reported(tmp_path):
    worker = tmp_path / "silent_worker.py"
    worker.write_text("import sys\nsys.stdin.readline()\n", encoding="utf-8")
    with pytest.raises(SympyToolError, match="没有输出"):
        await run_worker_job({"op": "noop"}, timeout=15.0, worker_path=worker)


def test_sys_executable_is_the_venv_python():
    """`-I` 起的必须是**同一个解释器**（venv 里才装了 sympy）。"""
    assert sys.executable and "python" in os.path.basename(sys.executable)


# ============================================================
# ⑥ 0.1 补审：**每一个**进 parse_expr 的字符串字段都必须过 AST 白名单
# ============================================================
#
# 历史缺陷：`validate_args` 里 `series` 的 `x0` 从来没被检查过，
# `x0="().__class__.__mro__[1].__subclasses__().__len__()"` 一路进到了子进程的
# `parse_expr`，真的跑了反射链并返回 `ok=True`。判据不能是"我又想了一遍有没有
# 漏字段"—— 必须是**遍历全部 op 的每一个字符串字段**的机械化枚举。

REFLECTION_CHAIN = "().__class__.__mro__[1].__subclasses__().__len__()"

#: op → (基础 kwargs, 这个 op 会进 parse_expr 的字符串字段)
_POLLUTION_MATRIX: dict[str, tuple[dict[str, object], tuple[str, ...]]] = {
    "simplify": ({"expr": "x+1"}, ("expr",)),
    "equal": ({"expr": "x+1", "expected": "1+x"}, ("expr", "expected")),
    "diff": ({"expr": "x**2", "order": 2}, ("expr",)),
    "integrate": ({"expr": "x", "lower": "0", "upper": "1"}, ("expr", "lower", "upper")),
    "limit": ({"expr": "sin(x)/x", "to": "0"}, ("expr", "to")),
    "series": ({"expr": "sin(x)", "x0": "0", "order": 3}, ("expr", "x0")),
    "solve": ({"exprs": ["x**2-1"], "vars": ["x"]}, ("exprs[0]",)),
    "matrix_det": ({"matrix": [["1", "2"], ["3", "4"]]}, ("matrix[0][0]",)),
    "matrix_rref": ({"matrix": [["1", "2"], ["3", "4"]]}, ("matrix[0][0]",)),
    "matrix_inv": ({"matrix": [["1", "2"], ["3", "4"]]}, ("matrix[0][0]",)),
    "matrix_eigenvals": ({"matrix": [["2", "0"], ["0", "3"]]}, ("matrix[0][0]",)),
}

_POLLUTED_CASES = [
    (op, field) for op, (_base, fields) in _POLLUTION_MATRIX.items() for field in fields
]


def _polluted_kwargs(op: str, field: str) -> dict[str, object]:
    base, _fields = _POLLUTION_MATRIX[op]
    kwargs = dict(base)
    if field == "exprs[0]":
        kwargs["exprs"] = [REFLECTION_CHAIN]
    elif field == "matrix[0][0]":
        kwargs["matrix"] = [[REFLECTION_CHAIN, "0"], ["0", "1"]]
    else:
        kwargs[field] = REFLECTION_CHAIN
    return kwargs


def test_the_pollution_matrix_covers_every_operation_and_field():
    """自检：11 个 op 全在，且每个 op 至少 1 个字段（否则这个枚举会悄悄缩水）。"""
    assert len(_POLLUTION_MATRIX) == 11
    assert {op for op, _ in _POLLUTED_CASES} == set(_POLLUTION_MATRIX)
    assert len(_POLLUTED_CASES) >= 16


@pytest.mark.parametrize(("op", "field"), _POLLUTED_CASES)
def test_every_expression_field_rejects_the_reflection_chain(op, field):
    """★ 反射链塞进任何字符串字段，`validate_args` 都必须拒绝。"""
    args = MathVerifyArgs(op=op, **_polluted_kwargs(op, field))
    problem = validate_args(args)
    assert problem is not None, f"op={op} field={field} 竟然放过了反射链"
    # ⚠️ 拒绝理由可能是"不允许属性访问"（先走到 Attribute 节点）或"只能直接调用
    #    白名单函数"（先走到那个 Call 节点）—— `ast.walk` 的顺序不定，两者都是
    #    AST 白名单的判词。
    assert "属性访问" in problem or "白名单" in problem, f"拒绝理由不是 AST 白名单：{problem}"
    assert field in problem or "expr" in problem or "matrix" in problem or "exprs" in problem


@pytest.mark.parametrize(("op", "field"), _POLLUTED_CASES)
async def test_rejected_fields_never_spawn_a_subprocess(op, field, monkeypatch):
    """★ 判据是**子进程计数为 0**（不是 ok=False —— 报错也是 ok=False）。"""
    calls: list[object] = []

    async def spy(*a, **kw):  # noqa: ANN002, ANN003
        calls.append((a, kw))
        raise AssertionError("AST 拒绝之后仍然起了子进程")

    monkeypatch.setattr("coach.sympy_tool.run_worker_job", spy)
    _spec, impl = make_math_verify()

    result = await impl(MathVerifyArgs(op=op, **_polluted_kwargs(op, field)))

    assert result.ok is False
    assert "拒绝" in result.content
    assert calls == [], f"op={op} field={field}：AST 层已拒绝却仍起了子进程"


async def test_worker_itself_rejects_the_reflection_chain(tmp_path):
    """★ 绕过父进程直接调 worker：worker 自己那道 AST 白名单必须挡住。"""
    result = await run_worker_job(
        {"op": "simplify", "args": {"expr": REFLECTION_CHAIN}}, timeout=30.0
    )

    assert result["ok"] is False, f"worker 竟然执行了反射链：{result}"
    assert "白名单" in result["error"] or "属性访问" in result["error"]


async def test_worker_itself_rejects_the_reflection_chain_in_x0():
    """`series.x0` 的同一个洞：直连 worker 也堵住。"""
    result = await run_worker_job(
        {
            "op": "series",
            "args": {"expr": "sin(x)", "var": "x", "x0": REFLECTION_CHAIN, "order": 2},
        },
        timeout=30.0,
    )
    assert result["ok"] is False


def test_worker_whitelist_is_in_sync_with_parent():
    """两份 AST 白名单（父进程 / worker 独立副本）不许漂移 —— 一份改一份不改就是洞。"""
    from coach import sympy_tool, sympy_worker

    assert set(sympy_worker.WORKER_ALLOWED_CALLS) == set(sympy_tool._ALLOWED_CALLS)
    assert {n.__name__ for n in sympy_worker.WORKER_ALLOWED_NODES} == {
        n.__name__ for n in sympy_tool._ALLOWED_NODES
    }


def test_order_limits_agree_between_parent_and_worker():
    """`order` 上限同一口径：模型允许 12 的话 worker 不许在 11 就报错。"""
    from coach import sympy_tool

    assert sympy_tool.MathVerifyArgs.model_fields["order"].metadata  # 有约束
    for order in (1, 11, 12):
        args = MathVerifyArgs(op="series", expr="exp(x)", var="x", order=order)
        assert sympy_tool.validate_args(args) is None


async def test_series_order_12_runs_in_the_real_worker():
    r = await _run(op="series", expr="exp(x)", var="x", order=12)
    assert r.ok is True, r.content


# ============================================================
# ⑦ 0.2 并发有界读取：分块输出不许假失败，超限不许拖到墙钟
# ============================================================


async def test_chunked_worker_output_is_read_to_eof(tmp_path):
    """★ 子进程分两段 `write+flush` 吐一行合法 JSON ⇒ 必须正常解析。

    缺陷形态：`await proc.stdout.read(MAX_STDOUT_BYTES)`（n>0）**有字节就返回**，
    于是父进程只拿到前半行，`json.loads` 直接炸。
    """
    worker = tmp_path / "chunked_worker.py"
    worker.write_text(
        textwrap.dedent(
            """
            import sys, time
            sys.stdin.readline()
            sys.stdout.write('{"ok": true, "lines": ["ha')
            sys.stdout.flush()
            time.sleep(0.05)
            sys.stdout.write('lf a line"]}')
            sys.stdout.flush()
            """
        ),
        encoding="utf-8",
    )

    result = await run_worker_job({"op": "noop"}, timeout=15.0, worker_path=worker)

    assert result["lines"] == ["half a line"]


async def test_oversized_stdout_fails_fast_and_kills_the_child(tmp_path):
    """★ stdout 超上限 ⇒ 立刻抛（远早于墙钟），且子进程已被杀。"""
    pid_file = tmp_path / "big.pid"
    worker = tmp_path / "big_worker.py"
    worker.write_text(
        textwrap.dedent(
            f"""
            import os, sys, time
            sys.stdin.readline()
            with open({str(pid_file)!r}, "w") as fh:
                fh.write(str(os.getpid()))
                fh.flush()
            sys.stdout.write("x" * 500000)
            sys.stdout.flush()
            time.sleep(120)
            """
        ),
        encoding="utf-8",
    )

    loop = asyncio.get_running_loop()
    start = loop.time()
    with pytest.raises(SympyToolError, match="超过上限"):
        await run_worker_job({"op": "noop"}, timeout=8.0, worker_path=worker)
    elapsed = loop.time() - start

    assert elapsed < 4.0, f"超限没有快速失败（等了 {elapsed:.1f}s，像是拖到了墙钟）"

    pid = int(pid_file.read_text())
    for _ in range(100):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            break
        await asyncio.sleep(0.05)
    else:
        os.kill(pid, 9)
        pytest.fail(f"输出超限后子进程 {pid} 还活着")


async def test_a_loud_stderr_cannot_deadlock_stdout(tmp_path):
    """★ stderr 灌 100KB 也不许把父进程卡住（顺序读会撞 64KB pipe 缓冲而死锁）。"""
    worker = tmp_path / "loud_stderr.py"
    worker.write_text(
        textwrap.dedent(
            """
            import sys
            sys.stdin.readline()
            sys.stderr.write("e" * 100000)
            sys.stderr.flush()
            sys.stdout.write('{"ok": true, "lines": ["fine"]}')
            sys.stdout.flush()
            """
        ),
        encoding="utf-8",
    )

    loop = asyncio.get_running_loop()
    start = loop.time()
    result = await run_worker_job({"op": "noop"}, timeout=8.0, worker_path=worker)

    assert result["lines"] == ["fine"]
    assert loop.time() - start < 4.0
