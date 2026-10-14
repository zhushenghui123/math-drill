"""tests/test_registry.py —— 模块装载器（`core/registry.py`）的直接测试。

⚠️ 这个文件曾经是**空壳**（1 行 docstring、0 个用例），却在 §11.9 真值树里被标成
「[T3] MANIFEST 校验与装载」⇒ 读树的人会以为装载面有护栏（复核报告 缺陷-34①）。
`core/registry.py` 是全仓**唯一的动态装载点**，所以这里补真测试：
  ① 真仓库：当前 phase 该装载的都装上、`rpcs()` 与清单一致、`dispatch` 打得通；
  ② 校验面：name 与目录名不一致 / 缺必填字段 / phase 非法 / deps 非法 —— 一律 `ManifestError`；
  ③ 门：phase 高于当前 ⇒ 进 `skipped` 且 `dispatch` 抛 `KeyError`；`enabled=false` 同理；
  ④ 缺逻辑文件（既无 module.py 也无 generator.py）⇒ `ManifestError`。
"""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from core.registry import ManifestError, PHASES, Registry  # noqa: E402
from core.store import Store  # noqa: E402


def _write_module(repo: Path, name: str, *, manifest: dict, with_logic: bool = True) -> Path:
    mdir = repo / "modules" / name
    mdir.mkdir(parents=True, exist_ok=True)
    (mdir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    if with_logic:
        (mdir / "module.py").write_text(
            "def on_request(rpc, payload, ctx):\n    return {'echo': rpc}\n", encoding="utf-8")
    return mdir


class _TmpRepo(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.repo = Path(self._tmp.name)

    def good_manifest(self, name: str = "alpha", **over) -> dict:
        base = {"name": name, "phase": "1", "enabled": True, "description": "测试用",
                "rpc": ["ping"]}
        base.update(over)
        return base


class RealRepoCase(unittest.TestCase):
    """真仓库的装载面（phase=1 就是生产用的那一档）。"""

    def setUp(self) -> None:
        self.registry = Registry(REPO, phase="1")
        self.registry.load_all()

    def test_loads_the_modules_that_are_supposed_to_be_on(self) -> None:
        for key in ("modules/qbank", "modules/coach", "modules/feedback", "modules/picker"):
            self.assertIn(key, self.registry.loaded, f"{key} 应该被装载（phase≤1 且 enabled）")
        self.assertIn("rpcs", dir(self.registry))

    def test_rpcs_match_the_manifests(self) -> None:
        rpcs = self.registry.rpcs()
        self.assertIn("list", rpcs["modules/qbank"])
        self.assertIn("note", rpcs["modules/coach"])
        self.assertIn("plan_write", rpcs["modules/picker"], "ADR-027 的写入口必须在装载面里")

    def test_dispatch_reaches_the_module(self) -> None:
        with TemporaryDirectory() as d:
            store = Store(d)
            self.addCleanup(store.close)
            out = self.registry.dispatch("modules/picker", "plan_read", {}, ctx=store)
            # 只断言"打得通、拿到结构"，不碰具体日期/状态（那由 tests/test_daily_plan.py 管）
            self.assertIn("active", out)

    def test_unknown_module_or_rpc_is_keyerror(self) -> None:
        with self.assertRaises(KeyError):
            self.registry.dispatch("modules/nope", "x", {}, ctx=None)
        with self.assertRaises(KeyError):
            self.registry.dispatch("modules/qbank", "nope", {}, ctx=None)


class ManifestValidationCase(_TmpRepo):
    def test_name_must_match_directory(self) -> None:
        _write_module(self.repo, "alpha", manifest=self.good_manifest(name="beta"))
        with self.assertRaises(ManifestError):
            Registry(self.repo, phase="1").load_all()

    def test_required_fields(self) -> None:
        for missing in ("phase", "enabled", "description"):
            with self.subTest(missing=missing):
                repo = Path(self._tmp.name) / missing
                manifest = self.good_manifest()
                manifest.pop(missing)
                _write_module(repo, "alpha", manifest=manifest)
                with self.assertRaises(ManifestError):
                    Registry(repo, phase="1").load_all()

    def test_bad_phase_and_deps(self) -> None:
        bad_phase = Path(self._tmp.name) / "phase"
        _write_module(bad_phase, "alpha", manifest=self.good_manifest(phase="9x"))
        with self.assertRaises(ManifestError):
            Registry(bad_phase, phase="1").load_all()

        bad_dep = Path(self._tmp.name) / "dep"
        _write_module(bad_dep, "alpha", manifest=self.good_manifest(deps=["不是事件名"]))
        with self.assertRaises(ManifestError):
            Registry(bad_dep, phase="1").load_all()

    def test_missing_logic_file(self) -> None:
        _write_module(self.repo, "alpha", manifest=self.good_manifest(), with_logic=False)
        with self.assertRaises(ManifestError):
            Registry(self.repo, phase="1").load_all()


class GatingCase(_TmpRepo):
    def test_phase_above_current_is_skipped(self) -> None:
        future = PHASES[-1]
        _write_module(self.repo, "alpha", manifest=self.good_manifest(phase=future))
        reg = Registry(self.repo, phase="1")
        reg.load_all()
        self.assertNotIn("modules/alpha", reg.loaded)
        self.assertIn("modules/alpha", reg.skipped)
        with self.assertRaises(KeyError):
            reg.dispatch("modules/alpha", "ping", {}, ctx=None)

    def test_disabled_module_is_skipped(self) -> None:
        _write_module(self.repo, "alpha", manifest=self.good_manifest(enabled=False))
        reg = Registry(self.repo, phase="1")
        reg.load_all()
        self.assertNotIn("modules/alpha", reg.loaded)
        self.assertIn("modules/alpha", reg.skipped)

    def test_toggle_table_overrides_manifest(self) -> None:
        """`config/modules.toml` 的启停表优先于清单里的 enabled（MODULE_TEMPLATE §2）。"""
        _write_module(self.repo, "alpha", manifest=self.good_manifest())
        cfg = self.repo / "config"
        cfg.mkdir(parents=True, exist_ok=True)
        (cfg / "modules.toml").write_text('[modules]\nalpha = false\n', encoding="utf-8")
        reg = Registry(self.repo, phase="1")
        reg.load_all()
        self.assertNotIn("modules/alpha", reg.loaded, "启停表说关就得关")


if __name__ == "__main__":
    unittest.main()
