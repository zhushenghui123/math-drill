"""`math_verify` 的**隔离子进程**（只读符号验算）。

## 这个文件为什么单独存在

主进程**不 import sympy**：sympy 首次 import 要 ~0.6s、常驻几十 MB 内存，
而对话主链路（FastAPI + httpx + SQLAlchemy）一次都不需要它。放进子进程之后：
  · 主进程启动不为它付钱
  · 一次验算崩了/超时了，死的是子进程
  · 权限与资源上限按**每次调用**施加（`resource.setrlimit` 是进程级的）

## 三道防线里的第 ② 道

防线 ①（AST 白名单）在父进程（`sympy_tool.py::validate_expression`）——
**解析前**就把 `.__class__` / 下划线标识符 / 非白名单调用拦掉。
本文件是第 ② 道：把子进程关进笼子。

    · `-I`（isolated）由父进程在 argv 里传：不读环境变量、不读 user site
    · `env={"PYTHONNOUSERSITE": "1"}`：**父进程的 env 一个都不传** ——
      `V2_API_KEY` / `MATH_DRILL_CRED_FILE` 这些不该出现在验算进程里
    · `start_new_session=True`：独立进程组，超时能**整组** kill
    · 下面 `_apply_limits()`：CPU 秒数 / 地址空间 / 不许写文件

## 为什么这里**还有**一份 AST 白名单

上面那道防线（①）在父进程。可 worker 是**独立进程**：谁都能 `python -I
sympy_worker.py` 直接喂一行 JSON 进去。所以这个文件里有一份**同源**（同样是
"枚举允许的语法节点"而非"禁几个危险词"）的纯 stdlib 校验，在 `parse_expr`
**之前**先跑 —— 让"绕过父进程直接调 worker"也**不是**一个通用 `eval`。
两份白名单由 `tests/coach/test_sympy_tool.py::test_worker_whitelist_is_in_sync_with_parent`
钉住不许漂移。

⚠️ 一份历史注释曾写"`global_dict={"__builtins__": {}}` 让它不是通用 eval" ——
**那是不实陈述**：Python 的对象反射不依赖 `__builtins__`，
`().__class__.__mro__[1].__subclasses__()` 照样能拿到任意类并读文件。
`global_dict` 只是"不给内建名字"这一点纵深，真正的防线是下面的 AST 白名单。

## 协议

stdin 一行 JSON：`{"op": "...", "args": {...}}`
stdout 一行 JSON：`{"ok": true, "lines": [...]}` 或 `{"ok": false, "error": "..."}`
（stdout 只写这一行；任何诊断信息走 stderr，父进程有字节上限地读。）
"""

from __future__ import annotations

import ast
import json
import re
import sys
from typing import Any

#: 单次验算的 CPU 秒数上限。墙钟超时（8s）在父进程，这个是**兜底**：
#: 万一 sumpy 卡在一个不释放 GIL 的循环里，父进程 kill 也可能慢半拍。
CPU_SECONDS = 6

#: 地址空间上限（字节）。512 MB 对符号计算绰绰有余，同时挡住
#: "构造一个巨大多项式把它撑爆" 这类输入。
ADDRESS_SPACE_BYTES = 512 * 1024 * 1024


def _apply_limits() -> None:
    """尽力施加资源上限。**失败不致命**（部分容器/内核不支持某些项）。

    为什么都 try 掉：`RLIMIT_AS` 在某些环境（已设 hard limit 更小、或
    非 Linux）会抛 `ValueError`/`OSError`。为了一个"允许失败"的加固而让整个
    工具不可用，是本末倒置 —— 但 `RLIMIT_CPU` 必须尽力设上（它是唯一
    能把"算死"的进程拉回来的东西），所以它单独再兜一层打印。
    """
    import resource

    for what, value in (
        (resource.RLIMIT_CPU, (CPU_SECONDS, CPU_SECONDS)),
        (resource.RLIMIT_AS, (ADDRESS_SPACE_BYTES, ADDRESS_SPACE_BYTES)),
        # 不许写文件：验算是只读的 —— 这一条把"万一逃逸"变成"也写不了磁盘"
        (resource.RLIMIT_FSIZE, (0, 0)),
    ):
        try:
            _, hard = resource.getrlimit(what)
            soft = value[0] if hard == resource.RLIM_INFINITY else min(value[0], hard)
            resource.setrlimit(what, (soft, hard if hard != resource.RLIM_INFINITY else soft))
        except (ValueError, OSError):
            continue


#: 允许出现在表达式里的名字（函数/常量/构造器）。
#:
#: ⚠️ **不用 `dict(sympy.__dict__)`**：那等于把整个 sympy 命名空间（含内部
#:    工具函数）交给 `eval`，是"白名单"名义下的黑名单。这里显式列举。
_ALLOWED_NAMES = (
    "sin", "cos", "tan", "cot", "sec", "csc",
    "asin", "acos", "atan", "acot",
    "sinh", "cosh", "tanh", "asinh", "acosh", "atanh",
    "exp", "log", "ln", "sqrt", "root", "Abs", "sign",
    "factorial", "binomial", "gamma", "Rational", "Integer", "Float",
    "Matrix", "eye", "zeros", "ones", "diag",
    "oo", "pi", "E", "I", "zoo", "nan",
    "Sum", "Product", "Integral", "Derivative", "Limit", "Eq",
    "Symbol", "simplify", "expand", "factor", "solve", "diff",
    "integrate", "limit", "series", "det", "MatrixSymbol",
)

#: 标识符扫描（用来把"没见过的普通数学符号"自动变成 Symbol）。
_IDENT_RE = re.compile(r"(?<![A-Za-z0-9_])[A-Za-z][A-Za-z0-9_]*")

# ------------------------------------------------------------
# 防线 ①（worker 侧独立副本）—— 纯 stdlib，不 import 父进程模块
# ------------------------------------------------------------

#: 允许被"调用"的函数名。**与 `sympy_tool._ALLOWED_CALLS` 同源**（有测试钉住）。
WORKER_ALLOWED_CALLS: frozenset[str] = frozenset(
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

#: 允许存在的**语法节点**（枚举允许项，不是列黑名单）。
WORKER_ALLOWED_NODES: tuple[type[Any], ...] = (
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
    """单个节点的问题（`None` = 放行）。规则与 `sympy_tool._node_problem` 同源。"""
    if isinstance(node, ast.Attribute):
        return "不允许属性访问（`.` 运算符）"
    if isinstance(node, (ast.Lambda, ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
        return f"不允许 {type(node).__name__}"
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
            return "只能直接调用白名单函数"
        if node.func.id not in WORKER_ALLOWED_CALLS:
            return f"不允许调用 `{node.func.id}`"
        if node.keywords:
            return "函数调用不接受关键字参数"
        return None
    if isinstance(node, ast.Constant):
        if isinstance(node.value, (bool, int, float, complex)):
            return None
        return f"不允许 {type(node.value).__name__} 常量"
    if isinstance(node, WORKER_ALLOWED_NODES):
        return None
    return f"不允许的语法：{type(node).__name__}"


def validate_expression(text: str) -> str | None:
    """worker 自己的 AST 白名单校验。`None` = 安全，字符串 = 拒绝原因。"""
    if not isinstance(text, str) or text.strip() == "":
        return "表达式不能为空"
    try:
        tree = ast.parse(text, mode="eval")
    except SyntaxError as exc:
        return f"表达式语法错误：{exc.msg}"
    for node in ast.walk(tree):
        problem = _node_problem(node)
        if problem is not None:
            return problem
    return None


def _build_parser(sympy: Any, allowed: dict[str, Any]):
    from sympy.parsing.sympy_parser import parse_expr

    def parse(text: Any) -> Any:
        """把字符串解析成 SymPy 对象。

        ⚠️ `global_dict={"__builtins__": {}}`：**不许** `eval` 看到任何内建。
        这只是纵深防御的**一小层** —— 光靠它根本挡不住反射：
        `().__class__.__mro__[1].__subclasses__()` 不需要任何内建名字。
        真正让它不是通用 `eval` 的是上面那行 `validate_expression(s)`
        （枚举式 AST 白名单，禁 `ast.Attribute`）。

        ⚠️ 自动 Symbol：`alpha` 这种没在 `_ALLOWED_NAMES` 里的标识符按
        **符号**处理（`Symbol("alpha")`）。这条必须与父进程的 AST 判据一致
        （父进程放行的普通标识符，这里就不能让它 NameError）。
        """
        s = str(text)
        if len(s) > 4000:
            raise ValueError("表达式过长（> 4000 字符）")
        # ⚠️ 独立性就在这里：worker 自己先过 AST 白名单，**不依赖**父进程是否
        #    验过（有人直接 `python -I sympy_worker.py` 喂 JSON 绕过父进程）。
        problem = validate_expression(s)
        if problem is not None:
            raise ValueError(f"表达式被 worker 的 AST 白名单拒绝：{problem}")
        local = dict(allowed)
        for match in _IDENT_RE.finditer(s):
            name = match.group(0)
            if name not in local:
                local[name] = sympy.Symbol(name)
        out = parse_expr(
            s,
            local_dict=local,
            global_dict={"__builtins__": {}},
            evaluate=True,
        )
        return out

    return parse


def _dispatch(op: str, args: dict[str, Any]) -> list[str]:
    import sympy

    allowed = {name: getattr(sympy, name) for name in _ALLOWED_NAMES if hasattr(sympy, name)}
    allowed.setdefault("ln", sympy.log)  # `ln` 是 `log` 的人话别名
    parse = _build_parser(sympy, allowed)

    def expr_of(text: Any) -> Any:
        return parse(text)

    if op == "simplify":
        e = expr_of(args.get("expr"))
        s = sympy.simplify(e)
        return [f"simplify → {s}", f"LaTeX: {sympy.latex(s)}"]

    if op == "equal":
        left = expr_of(args.get("expr"))
        right = expr_of(args.get("expected"))
        diff = sympy.simplify(sympy.expand(left - right))
        if diff == 0:
            return ["等价：两边之差化简为 0", f"LaTeX: {sympy.latex(sympy.simplify(left))}"]
        return [
            "不等价：两边之差化简后不为 0",
            f"差值 = {diff}",
            f"LaTeX(差值): {sympy.latex(diff)}",
        ]

    if op == "diff":
        e = expr_of(args.get("expr"))
        var = sympy.Symbol(str(args.get("var") or "x"))
        order = int(args.get("order") or 1)
        if not 1 <= order <= 12:  # ⚠️ 与父进程 MathVerifyArgs.order 同一口径
            raise ValueError("order 必须在 1..12")
        d = sympy.diff(e, var, order)
        return [f"d^{order}/d{var}^{order} → {sympy.simplify(d)}", f"LaTeX: {sympy.latex(sympy.simplify(d))}"]

    if op == "integrate":
        e = expr_of(args.get("expr"))
        var = sympy.Symbol(str(args.get("var") or "x"))
        lower, upper = args.get("lower"), args.get("upper")
        if lower is not None and upper is not None:
            r = sympy.integrate(e, (var, expr_of(lower), expr_of(upper)))
        elif lower is None and upper is None:
            r = sympy.integrate(e, var)
            r = r + sympy.Symbol("C")
        else:
            raise ValueError("定积分要同时给 lower 与 upper；不定积分两个都别给")
        return [f"∫ → {r}", f"LaTeX: {sympy.latex(r)}"]

    if op == "limit":
        e = expr_of(args.get("expr"))
        var = sympy.Symbol(str(args.get("var") or "x"))
        to = expr_of(args.get("to"))
        direction = str(args.get("dir") or "+-")
        if direction not in ("+-", "+", "-"):
            raise ValueError('dir 只能是 "+-" / "+" / "-"')
        r = sympy.limit(e, var, to, dir=direction)
        return [f"lim = {r}", f"LaTeX: {sympy.latex(r)}"]

    if op == "series":
        e = expr_of(args.get("expr"))
        var = sympy.Symbol(str(args.get("var") or "x"))
        x0 = expr_of(args.get("x0") or "0")
        order = int(args.get("order") or 6)
        if not 1 <= order <= 12:
            raise ValueError("order 必须在 1..12")
        r = sympy.series(e, var, x0, order)
        return [f"展开到 o(({var}-{x0})^{order})：", str(r), f"LaTeX: {sympy.latex(r)}"]

    if op == "solve":
        raw = args.get("exprs")
        if isinstance(raw, str):
            raw = [raw]
        if not isinstance(raw, list) or not raw:
            raise ValueError("solve 需要 exprs（字符串或字符串列表）")
        vars_raw = args.get("vars")
        if not isinstance(vars_raw, list) or not vars_raw:
            raise ValueError("solve 需要 vars（字符串列表，如 [\"x\"]）")
        syms = [sympy.Symbol(str(v)) for v in vars_raw]
        eqs = [expr_of(t) for t in raw]
        sol = sympy.solve(eqs, syms) if len(eqs) > 1 or len(syms) > 1 else sympy.solve(eqs[0], syms[0])
        return ["解：", str(sol), f"LaTeX: {sympy.latex(sol)}"]

    if op in ("matrix_det", "matrix_rref", "matrix_inv", "matrix_eigenvals"):
        rows = args.get("matrix")
        if not isinstance(rows, list) or not rows:
            raise ValueError("matrix 需要二维列表（每行是字符串列表）")
        if len(rows) > 8 or any(not isinstance(r, list) or len(r) > 8 for r in rows):
            raise ValueError("矩阵最多 8×8")
        m = sympy.Matrix([[expr_of(c) for c in r] for r in rows])
        if op == "matrix_det":
            r = m.det()
            return [f"det = {r}", f"LaTeX: {sympy.latex(r)}"]
        if op == "matrix_rref":
            r = m.rref()[0]
            return ["rref =", str(r), f"LaTeX: {sympy.latex(r)}"]
        if op == "matrix_inv":
            if m.det() == 0:
                return ["矩阵不可逆（det = 0）"]
            r = m.inv()
            return ["逆矩阵 =", str(r), f"LaTeX: {sympy.latex(r)}"]
        ev = m.eigenvals()
        return ["特征值（值: 重数）：", str(ev), f"LaTeX: {sympy.latex(ev)}"]

    raise ValueError(f"不认识的操作：{op}")


def main() -> int:
    _apply_limits()

    raw = sys.stdin.readline()
    try:
        payload = json.loads(raw)
    except ValueError:
        print(json.dumps({"ok": False, "error": "worker 收到的不是 JSON"}), flush=True)
        return 0

    op = str(payload.get("op") or "")
    args = payload.get("args")
    args = args if isinstance(args, dict) else {}

    try:
        lines = _dispatch(op, args)
        out: dict[str, Any] = {"ok": True, "lines": lines}
    except Exception as exc:  # noqa: BLE001 — 任何失败都要**结构化**回给父进程
        out = {"ok": False, "error": f"{type(exc).__name__}: {exc}"[:2000]}

    print(json.dumps(out, ensure_ascii=False), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
