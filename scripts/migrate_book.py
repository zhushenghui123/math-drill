"""scripts/migrate_book.py —— 一本书的 L2 迁移流水线（一条命令跑完 6 步，每步都留数字）。

按 `docs/CORPUS_REPAIR_METHOD.md` §6 的 SOP（第 7 轮外审后的版本）：
    backup → backfill_structure → strip_nonquestion_blocks → clean_ocr_junk
          → strip_title_fragments → dedupe_duplicates → split_question_types

用法：
    python3 scripts/migrate_book.py --book jmdw-gaoshu          # 干跑（不写库）
    python3 scripts/migrate_book.py --book jmdw-gaoshu --apply  # 写库（先自动备份）
"""
from __future__ import annotations

import argparse
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

# ⚠️ 不能用 `Path(__file__).resolve()`：`math-drill-dev/scripts` 与仓库 scripts 同 inode，
# resolve() 会跳到仓库那条路径 ⇒ DB 指到不存在的 data/。
REPO = Path("/home/myuser/math-drill-dev/scripts")
DEV = Path("/home/myuser/math-drill-dev")
DB = DEV / "data/math-drill.db"
BACKUP_DIR = DEV / "data/backups"


def run(script: str, book: str, apply: bool) -> None:
    cmd = [sys.executable, str(REPO / script), "--book", book]
    if apply:
        cmd.append("--apply")
    print(f"\n=== {script}{' --apply' if apply else ''}", flush=True)
    p = subprocess.run(cmd)
    if p.returncode != 0:
        raise SystemExit(f"{script} 失败（exit {p.returncode}）")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--book", required=True)
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()

    if args.apply:
        BACKUP_DIR.mkdir(parents=True, exist_ok=True)
        dst = BACKUP_DIR / f"math-drill-{time.strftime('%Y%m%d')}-pre-{args.book}.db"
        if dst.exists():
            print(f"备份已存在，跳过：{dst}")
        else:
            src = sqlite3.connect(DB)
            out = sqlite3.connect(dst)
            src.backup(out)
            out.close()
            src.close()
            print(f"备份：{dst}")
        con = sqlite3.connect(DB)
        cols = [r[1] for r in con.execute("pragma table_info(question_provenance)")]
        n = con.execute("select count(*) from question_provenance where bank=?", (args.book,)).fetchone()[0]
        con.close()
        print(f"book={args.book} 题数={n} 结构列={[c for c in cols if c in ('chapter','section','topic','number_label')]}")

    for script in [
        "backfill_structure.py",
        "strip_nonquestion_blocks.py",
        "clean_ocr_junk.py",
        "strip_title_fragments.py",
        "dedupe_duplicates.py",
        "split_question_types.py",
    ]:
        run(script, args.book, args.apply)

    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    print("\n=== 结果")
    print("type:", con.execute(
        "select q.type, count(*) from questions q join question_provenance p on p.qid=q.id"
        " where p.bank=? group by q.type", (args.book,)).fetchall())
    print("verify:", con.execute(
        "select verify, count(*) from question_provenance where bank=? group by verify",
        (args.book,)).fetchall())
    print("chapter 填充:", con.execute(
        "select count(*) from question_provenance where bank=? and chapter is not null",
        (args.book,)).fetchone()[0])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
