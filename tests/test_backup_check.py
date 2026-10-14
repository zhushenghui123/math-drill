"""tests/test_backup_check.py —— 备份面必须**覆盖用户进度**（复核报告 缺陷-06 的回归）。

旧行为：`backup_check.sh` 只备 `math-drill.db` ⇒ 卡片 / 打卡 / 每日练 / 成就 / 设置 / 自定义题
（全在 `blob*.json` 里，最不可再生）**完全在备份面之外**，而且没人做过恢复演练。
本用例在一个临时数据目录上真跑一遍脚本，断言库与 blob 都被备到。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from core.store import Store  # noqa: E402

SCRIPT = REPO / "scripts" / "backup_check.sh"


class BackupCoverageCase(unittest.TestCase):
    def test_backup_covers_db_and_blob(self) -> None:
        with TemporaryDirectory() as data_dir, TemporaryDirectory() as backup_dir:
            store = Store(data_dir)
            store.put_blob(0, {"daily": {"updated_at": 1, "date": "2026-10-14"}},
                           user="owner")
            store.put_blob(0, {"cards": {"updated_at": 1, "a": 1}}, user="alice")
            store.close()
            self.assertTrue((Path(data_dir) / "blob.json").exists(), "owner 的 blob 落在数据目录")
            self.assertTrue((Path(data_dir) / "blob-alice.json").exists(), "按人的 blob 也落这儿")

            env = dict(os.environ, MATH_DRILL_DATA_DIR=data_dir, MATH_DRILL_BACKUP_DIR=backup_dir)
            proc = subprocess.run(["/bin/sh", str(SCRIPT)], env=env, capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)

            files = sorted(p.name for p in Path(backup_dir).iterdir())
            self.assertTrue(any(f.startswith("math-drill-") and f.endswith(".db") for f in files),
                            f"库要备：{files}")
            blobs = [f for f in files if f.startswith("blob-")]
            self.assertEqual(len(blobs), 2, f"两个 blob 都要备（owner + alice）：{files}")

            # 内容真的可读（不是空壳）：抽一个 blob 解析回 daily
            sample = next(Path(backup_dir) / f for f in blobs if "alice" not in f)
            self.assertEqual(json.loads(sample.read_text())["data"]["daily"]["date"], "2026-10-14")

    def test_rotation_covers_blob_too(self) -> None:
        """轮转不能只轮库：把 KEEP 设成 2，跑三次 ⇒ 三个模式的留存数各自 ≤ 2。"""
        with TemporaryDirectory() as data_dir, TemporaryDirectory() as backup_dir:
            store = Store(data_dir)
            store.put_blob(0, {"daily": {"updated_at": 1}}, user="owner")
            store.close()
            env = dict(os.environ, MATH_DRILL_DATA_DIR=data_dir,
                       MATH_DRILL_BACKUP_DIR=backup_dir, MATH_DRILL_BACKUP_KEEP="2")
            for _ in range(3):
                proc = subprocess.run(["/bin/sh", str(SCRIPT)], env=env,
                                      capture_output=True, text=True)
                self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
            files = sorted(p.name for p in Path(backup_dir).iterdir())
            self.assertLessEqual(len([f for f in files if f.endswith(".db")]), 2, files)
            self.assertLessEqual(len([f for f in files if f.startswith("blob-")]), 2, files)


if __name__ == "__main__":
    unittest.main()
