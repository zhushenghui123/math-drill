"""tests/test_backup_check.py —— 备份面必须**覆盖用户进度**（复核报告 缺陷-06 的回归）。

旧行为：`backup_check.sh` 只备 `math-drill.db` ⇒ 卡片 / 打卡 / 每日练 / 成就 / 设置 / 自定义题
（全在 `blob*.json` 里，最不可再生）**完全在备份面之外**，而且没人做过恢复演练。
本用例在一个临时数据目录上真跑一遍脚本，断言库与 blob 都被备到。
"""

from __future__ import annotations

import json
import os
import re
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

    def test_backup_covers_coach_db(self) -> None:
        """教练库 `coach.db` 也在备份面里（2026-12-17 复核 P1）。

        缺陷原文：单进程合流后教练的历史对话住在 `data_dir/coach.db`，
        而 §12.3 承诺"两个库同一个 data_dir、备份与权限同一套"—— 脚本却只备
        `math-drill.db` ⇒ 停掉旧 `agent-v2` 之后，教练历史**没有任何自动备份**。
        """
        with TemporaryDirectory() as data_dir, TemporaryDirectory() as backup_dir:
            Store(data_dir).close()
            # 造一个像样的 coach.db（cheap: 用 sqlite3 直接建表塞一行）
            import sqlite3
            conn = sqlite3.connect(str(Path(data_dir) / "coach.db"))
            conn.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, title TEXT)")
            conn.execute("INSERT INTO sessions VALUES ('s1', '历史对话')")
            conn.commit()
            conn.close()

            env = dict(os.environ, MATH_DRILL_DATA_DIR=data_dir, MATH_DRILL_BACKUP_DIR=backup_dir)
            proc = subprocess.run(["/bin/sh", str(SCRIPT)], env=env, capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)

            files = sorted(p.name for p in Path(backup_dir).iterdir())
            coach = [f for f in files if f.startswith("coach-") and f.endswith(".db")]
            self.assertEqual(len(coach), 1, f"coach.db 必须被备到：{files}")

            # 备份真的可读，且内容就是那一行
            got = sqlite3.connect(str(Path(backup_dir) / coach[0]))
            rows = got.execute("SELECT id, title FROM sessions").fetchall()
            got.close()
            self.assertEqual(rows, [("s1", "历史对话")], "备份必须是可读的完整库（不是空壳）")

            # 同一个 STAMP ⇒ 与研数库是同一时刻的一组（STAMP 含连字符，用模式提）
            db_stamp = re.search(r"(\d{8}-\d{6})",
                                 next(f for f in files if f.startswith("math-drill-"))).group(1)
            self.assertEqual(coach[0], f"coach-{db_stamp}.db",
                             "coach 备份必须与研数库同一个 STAMP（同一时刻的一组）")

    def test_coach_backup_rotates_with_math_drill(self) -> None:
        """轮转时 coach 备份按**同一个 KEEP_STAMPS** 一起清（不越积越多）。"""
        with TemporaryDirectory() as data_dir, TemporaryDirectory() as backup_dir:
            Store(data_dir).close()
            import sqlite3
            conn = sqlite3.connect(str(Path(data_dir) / "coach.db"))
            conn.execute("CREATE TABLE t (x INT)")
            conn.commit()
            conn.close()
            for stamp in ("20260101-000001", "20260102-000002", "20260103-000003"):
                (Path(backup_dir) / f"coach-{stamp}.db").write_bytes(b"")

            env = dict(os.environ, MATH_DRILL_DATA_DIR=data_dir,
                       MATH_DRILL_BACKUP_DIR=backup_dir, MATH_DRILL_BACKUP_KEEP="2")
            proc = subprocess.run(["/bin/sh", str(SCRIPT)], env=env,
                                  capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
            left = sorted(f for f in (p.name for p in Path(backup_dir).iterdir())
                          if f.startswith("coach-"))
            self.assertLessEqual(len(left), 2, f"coach 备份也要按 KEEP 轮转：{left}")

    def test_rotation_keeps_pairs_together(self) -> None:
        """轮转要**按 STAMP 成对**保留（复核报告 缺陷-06 的旁支 / 假绿面 M9）。

        ⚠️ 旧用例在同一秒里连跑三次脚本 —— 只产生一个 STAMP ⇒ 目录里只有 1 个 `.db` 和 1 个 blob
        ⇒ `assertLessEqual(len(...), 2)` 是**空泛断言**（1 ≤ 2 永真），**从来没有执行过轮转**。
        正确做法：**预置**几组不同 STAMP 的配对，再跑脚本，断言"库与 blob 的保留集合一致"。
        """
        with TemporaryDirectory() as data_dir, TemporaryDirectory() as backup_dir:
            store = Store(data_dir)
            store.put_blob(0, {"daily": {"updated_at": 1}}, user="owner")
            store.close()
            # 预置三组旧备份（.db + blob 成对），STAMP 各不相同且旧于今天
            for stamp in ("20260101-000001", "20260102-000002", "20260103-000003"):
                (Path(backup_dir) / f"math-drill-{stamp}.db").write_bytes(b"")
                (Path(backup_dir) / f"blob-{stamp}.json").write_text("{}", encoding="utf-8")

            env = dict(os.environ, MATH_DRILL_DATA_DIR=data_dir,
                       MATH_DRILL_BACKUP_DIR=backup_dir, MATH_DRILL_BACKUP_KEEP="2")
            proc = subprocess.run(["/bin/sh", str(SCRIPT)], env=env,
                                  capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)

            files = sorted(p.name for p in Path(backup_dir).iterdir())
            db_stamps = {f[len("math-drill-"):-len(".db")] for f in files
                         if f.startswith("math-drill-") and f.endswith(".db")}
            # STAMP 自带一个连字符（`YYYYmmdd-HHMMSS`），用模式提而不是按 `-` 切
            blob_stamps = {m.group(1) for f in files if f.startswith("blob-")
                           for m in [re.search(r"(\d{8}-\d{6})", f)] if m}
            self.assertLessEqual(len(db_stamps), 2, files)
            self.assertEqual(blob_stamps, db_stamps,
                             f"库与 blob 的保留集合必须成对（实测被拆散过）：{files}")


if __name__ == "__main__":
    unittest.main()
