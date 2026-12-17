"""tests/test_dep_rules.py —— 依赖纪律的机械执行者（H6 / ARCHITECTURE §11.4.1）。

五项检查（与 §11.4.1 一一对应）：
  1. AST 扫描：每个 .py 的 import 必须符合 `contracts/dep_matrix.toml` 的 **7×7**
     允许矩阵 + 分域**第三方白名单**（判据是四选一：stdlib / 域 / 本域白名单 / 相对导入）。
  2. 单点检查：`importlib` 只允许出现在矩阵声明的 dynamic_loader（core/registry.py）。
  3. 清单对齐：modules/ 与 generators/ 下每个目录必须有 manifest.json，且 name == 目录名。
  4. **连接归属**（v2.75 片 2）：运行域（`bridge/` `modules/` `generators/`）不许出现
     `.conn` 属性访问 —— 连接归 `core/store.py` 独占，运行域只能走 `Store` 的公开访问器。
  5. **白名单必须有出处**（2026-12-17 片 3）：`[third_party]` 里登记的每个包必须在根
     `pyproject.toml` 里被声明（dependencies 或某个 extra）。没有这条，白名单会变成
     "谁都能往里加"的许愿池，而"我 import 的其实是别人的传递依赖"没人看得见。

跑法：python3.12 -m unittest tests.test_dep_rules -v   （或 python3.12 tests/test_dep_rules.py）
"""

from __future__ import annotations

import ast
import json
import re
import sys
import tomllib
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
#: 被扫描的运行域（`web` 不在内：它是纯 CSS/JS 产物面，没有 .py；
#: 但矩阵里必须有它一列 —— 见 test_matrix_is_complete）
DOMAINS = ("core", "modules", "generators", "bridge", "contracts", "coach")

#: 运行域：**不许碰 `store.conn`**（片 2 的三处收口就是把它清零的那次）。
#: 为什么要有这条机械护栏：`store.conn.execute(...)` 在单连接时代"能用"，看起来无害，
#: 于是会不断有人抄它；而它绕过了 Store 的访问器契约（列白名单 / 按人过滤 / 事务边界）。
#: 人工评审逮不住这种复制粘贴，AST 逮得住。
#: ⚠️ `coach` 不在这张表里 —— 它压根不碰 `core.store`（矩阵里 core 列是 false）。
RUNTIME_DOMAINS = ("bridge", "modules", "generators")
#: 允许列表：真需要裸连接时在这里登记**文件+理由**（目前为空 —— 保持为空才是对的）
CONN_ALLOW: dict[str, str] = {}


def _load_matrix() -> dict:
    with open(REPO / "contracts" / "dep_matrix.toml", "rb") as f:
        return tomllib.load(f)


def _py_files(base: Path = REPO) -> list[Path]:
    """扫描**运行时代码**：跳过 tests/（测试不是运行域，不受矩阵约束）。

    为什么不扫 tests/：矩阵管的是"运行时谁能 import 谁"，而测试天生要 import 被测对象
    （例：生成器自测 import 自己的 generator）——那会被误判成 generators→generators 横向依赖。
    """
    out: list[Path] = []
    for d in DOMAINS:
        out += sorted(p for p in (base / d).rglob("*.py") if "tests" not in p.parts)
    return out


def _domain_of(path: Path, base: Path = REPO) -> str | None:
    rel = path.relative_to(base)
    return rel.parts[0] if rel.parts[0] in DOMAINS else None


def _imports(path: Path) -> list[tuple[int, str, int]]:
    """返回 [(行号, 顶层模块名, level)]；level>0 表示相对导入。"""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    found: list[tuple[int, str, int]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                found.append((node.lineno, alias.name.split(".")[0], 0))
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                found.append((node.lineno, "." * node.level + (node.module or ""), node.level))
            elif node.module:
                found.append((node.lineno, node.module.split(".")[0], 0))
    return found


def _dep_problems(paths: list[Path], matrix: dict, base: Path = REPO) -> list[str]:
    """按矩阵 + 分域白名单判一批文件，返回问题列表（空 = 合规）。

    `base` 是为了让**负例**能在临时目录里造一个假仓库跑**同一段代码**
    （而不是另写一份判据 —— 校验器与本体用两份逻辑，那才是"一起绿"的常见来源）。
    """
    stdlib = set(sys.stdlib_module_names)
    domains = set(matrix["domains"]["list"])
    allow = matrix["allow"]
    third = matrix["third_party"]
    problems: list[str] = []
    for py in paths:
        src = _domain_of(py, base)
        if src is None:
            continue
        rel = py.relative_to(base).as_posix()
        for lineno, mod, level in _imports(py):
            if level:                       # 相对导入：同域内部，允许
                continue
            if mod in stdlib:               # 标准库：允许
                continue
            if mod in domains:              # 仓内域：查 7×7 矩阵
                if not allow.get(src, {}).get(mod, False):
                    problems.append(f"{rel}:{lineno} 违规依赖 {src} → {mod}（矩阵禁止）")
                continue
            if mod in set(third.get(src, [])):
                continue
            problems.append(
                f"{rel}:{lineno} 引入了未登记的第三方模块 `{mod}`"
                f"（{src} 域的白名单里没有它 —— 要么去掉，要么在 contracts/dep_matrix.toml 登记"
                f"并在根 pyproject.toml 声明依赖）"
            )
    return problems


def _conn_attribute_hits(paths) -> list[str]:
    """返回 `[(相对路径:行号, 形如 x.conn)]` —— AST 层看 `Attribute(attr="conn")`。"""
    hits: list[str] = []
    for py in paths:
        tree = ast.parse(py.read_text(encoding="utf-8"), filename=str(py))
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and node.attr == "conn":
                try:
                    where = py.relative_to(REPO).as_posix()
                except ValueError:          # 负例用的是临时目录里的文件
                    where = str(py)
                hits.append(f"{where}:{node.lineno}")
    return hits


def _runtime_py_files() -> list[Path]:
    out: list[Path] = []
    for d in RUNTIME_DOMAINS:
        out += sorted(p for p in (REPO / d).rglob("*.py") if "tests" not in p.parts)
    return out


def _declared_dependencies() -> set[str]:
    """根 `pyproject.toml` 里声明过的包名（import 名口径：小写 + 连字符转下划线）。"""
    with open(REPO / "pyproject.toml", "rb") as f:
        cfg = tomllib.load(f)
    project = cfg.get("project", {})
    raw: list[str] = list(project.get("dependencies", []))
    for group in (project.get("optional-dependencies") or {}).values():
        raw += list(group)
    out = set()
    for spec in raw:
        name = re.split(r"[<>=!~\[;, ]", spec.strip(), 1)[0].strip().lower().replace("-", "_")
        if name:
            out.add(name)
    return out


class TestRuntimeConnBan(unittest.TestCase):
    """④ 连接归属：运行域不许 `.conn` 裸访问（片 2 加固 ②的机械化执行点）。"""

    def test_no_runtime_conn_access(self) -> None:
        hits = [h for h in _conn_attribute_hits(_runtime_py_files())
                if h.rsplit(":", 1)[0] not in CONN_ALLOW]
        self.assertEqual(hits, [],
                         "运行域禁止 `store.conn` 裸访问（走 Store 的公开访问器）：\n  "
                         + "\n  ".join(hits))

    def test_guard_catches_injected_source(self) -> None:
        """**负例**：护栏自己必须有效 —— 内存里塞一段带 `store.conn` 的源码，必被命中。

        这条不是仪式：本项目已经出现过"校验器与被校验对象用了同一个错假设，于是一起绿"
        （DSH 插件桩自检那条）。护栏也要有自己的负例。
        """
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "sneaky.py"
            p.write_text("def f(store):\n    return store.conn.execute('SELECT 1')\n",
                         encoding="utf-8")
            hits = _conn_attribute_hits([p])
        self.assertEqual(len(hits), 1, f"注入的 `store.conn` 必须被逮住，实际 {hits}")
        self.assertTrue(hits[0].endswith(":2"), f"行号要对得上，实际 {hits[0]}")


class TestDepRules(unittest.TestCase):
    def setUp(self) -> None:
        self.matrix = _load_matrix()
        self.allow = self.matrix["allow"]
        self.loader = self.matrix["exemptions"]["dynamic_loader"]
        self.domains = list(self.matrix["domains"]["list"])

    def test_matrix_is_complete(self) -> None:
        """矩阵必须**真的**是 N×N：每行都要有每一列（缺格子 = 默认放行 = 假绿）。"""
        problems: list[str] = []
        if set(self.domains) != set(DOMAINS) | {"web"}:
            problems.append(
                f"[domains].list={sorted(self.domains)} 与扫描域 {sorted(DOMAINS)} ∪ web 不一致"
            )
        for row in self.domains:
            if row not in self.allow:
                problems.append(f"[allow] 缺 `{row}` 行")
                continue
            cols = set(self.allow[row])
            if cols != set(self.domains):
                problems.append(f"[allow].{row} 的列 {sorted(cols)} != {sorted(self.domains)}")
        third = self.matrix.get("third_party", {})
        for row in self.domains:
            if row not in third:
                problems.append(f"[third_party] 缺 `{row}` 行（没有它这一域的第三方就没法执法）")
        self.assertEqual(problems, [], "依赖矩阵本身不完整：\n  " + "\n  ".join(problems))

    def test_imports_follow_matrix(self) -> None:
        """① AST 扫描：域间 import 必须被矩阵允许；第三方必须在本域白名单里。"""
        problems = _dep_problems(_py_files(), self.matrix)
        self.assertEqual(problems, [], "依赖矩阵违规：\n  " + "\n  ".join(problems))

    def test_guard_catches_coach_reaching_into_core(self) -> None:
        """**负例 A**：`coach → core` 必须红（片 3 新加的那一格 false）。"""
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            base = Path(d)
            p = base / "coach" / "leaky.py"
            p.parent.mkdir(parents=True)
            p.write_text("from core.store import Store\n", encoding="utf-8")
            problems = _dep_problems([p], self.matrix, base=base)
        self.assertEqual(len(problems), 1, f"coach → core 必须被逮住，实际 {problems}")
        self.assertIn("违规依赖 coach → core", problems[0])

    def test_guard_catches_undeclared_third_party(self) -> None:
        """**负例 B**：领域层 import 一个第三方包（`core → fastapi`）必须红。"""
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            base = Path(d)
            p = base / "core" / "sloppy.py"
            p.parent.mkdir(parents=True)
            p.write_text("import fastapi\n", encoding="utf-8")
            problems = _dep_problems([p], self.matrix, base=base)
        self.assertEqual(len(problems), 1, f"core → fastapi 必须被逮住，实际 {problems}")
        self.assertIn("未登记的第三方模块 `fastapi`", problems[0])

    def test_whitelist_is_declared_in_pyproject(self) -> None:
        """⑤ 白名单里的包必须在根 pyproject.toml 被声明（不许 import 传递依赖）。"""
        declared = _declared_dependencies()
        problems = [
            f"[third_party].{dom} 登记了 `{name}`，但根 pyproject.toml 没有声明它"
            for dom, names in self.matrix.get("third_party", {}).items()
            for name in names
            if name not in declared
        ]
        self.assertEqual(problems, [], "依赖白名单与 pyproject 不同源：\n  " + "\n  ".join(problems))

    def test_importlib_single_point(self) -> None:
        """② 单点检查：importlib 只许出现在 registry（§11.4.1 的唯一豁免）。"""
        hits = [p.relative_to(REPO).as_posix() for p in _py_files() if "importlib" in p.read_text(encoding="utf-8")]
        self.assertLessEqual(
            set(hits), {self.loader},
            f"importlib 只允许出现在 {self.loader}，实际命中：{hits}",
        )

    def test_manifest_alignment(self) -> None:
        """③ 清单对齐：每个模块/生成器目录都有 manifest.json，且 name == 目录名。"""
        problems: list[str] = []
        for root in ("modules", "generators"):
            for d in sorted((REPO / root).iterdir()):
                if not d.is_dir() or d.name.startswith((".", "_")):
                    continue
                man = d / "manifest.json"
                if not man.exists():
                    problems.append(f"{root}/{d.name} 缺 manifest.json")
                    continue
                data = json.loads(man.read_text(encoding="utf-8"))
                if data.get("name") != d.name:
                    problems.append(f"{root}/{d.name}/manifest.json 的 name={data.get('name')!r} 与目录名不一致")
                for key in ("name", "phase", "enabled", "description"):
                    if key not in data:
                        problems.append(f"{root}/{d.name}/manifest.json 缺必填字段 {key}")
        self.assertEqual(problems, [], "清单对齐问题：\n  " + "\n  ".join(problems))


if __name__ == "__main__":
    unittest.main(verbosity=2)
