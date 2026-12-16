"""scripts/fuse_textbook.py —— 「教材 ↔ 全解」跨书匹配（去题号归一化 + 6-gram 倒排 + 比例精算）。

第 7 轮外审：3 本教材 **1242/1823 题 `analysis` 为空**，教材↔全解有 ≥585 道跨书重复。
本脚本只做**匹配与挂接**：
  1. 去题号归一化（去空白/数字/标点）→ 6-gram 倒排召回 → SequenceMatcher ≥ threshold 取最佳；
  2. `--apply`：把全解的分析**补进**教材的空 analysis（`answer_source='cross_book'`）；
     匹配上的教材题标 `verify='unverified'`（它是全解题的重复 —— 全解那条会进池，避免一题两练）；
  3. 未匹配的教材题不动（后面走 L3）。

用法：
    python3 scripts/fuse_textbook.py --textbook tongji-jiaocai-1 --solution tongji-quanjie-1
    python3 scripts/fuse_textbook.py ... --apply
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
from difflib import SequenceMatcher
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

DB = "/home/myuser/math-drill-dev/data/math-drill.db"


def norm(s: str) -> str:
    return re.sub(r"[\s【】\d.．,，:：()（）?？]", "", s or "")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--textbook", required=True)
    ap.add_argument("--solution", required=True)
    ap.add_argument("--threshold", type=float, default=0.9)
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--db", default=DB)
    args = ap.parse_args()

    con = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True) if not args.apply else sqlite3.connect(args.db)
    rows = {}
    for bank in (args.textbook, args.solution):
        rows[bank] = con.execute(
            "SELECT q.id, q.stem, q.analysis, p.verify FROM questions q"
            " JOIN question_provenance p ON p.qid = q.id WHERE p.bank = ?", (bank,)
        ).fetchall()

    A = rows[args.textbook]
    B = [(q, norm(s), a) for q, s, a, _v in rows[args.solution]]
    idx: dict[str, list[int]] = {}
    for i, (q, sn, an) in enumerate(B):
        for k in range(0, max(0, len(sn) - 5)):
            idx.setdefault(sn[k:k + 6], []).append(i)

    matches = {}
    for q, s, a, v in A:
        sn = norm(s)
        hits: dict[int, int] = {}
        for k in range(0, max(0, len(sn) - 5)):
            for j in idx.get(sn[k:k + 6], [])[:20]:
                hits[j] = hits.get(j, 0) + 1
        best = (0.0, None)
        for j, c in hits.items():
            if c < 3:
                continue
            r = SequenceMatcher(None, sn, B[j][1]).ratio()
            if r > best[0]:
                best = (r, j)
        if best[0] >= args.threshold:
            matches[q] = (best[0], B[best[1]][0], B[best[1]][2] or "")

    empty = sum(1 for q, s, a, v in A if not (a or "").strip())
    matched = len(matches)
    matched_empty = sum(1 for q, *_ in matches.items()
                        if not (next(a for i, s, a, v in A if i == q) or "").strip())
    print(f"{args.textbook}({len(A)}) ↔ {args.solution}({len(rows[args.solution])}): "
          f"匹配 {matched} · 其中空 analysis {matched_empty} · 教材空 analysis 共 {empty}")

    if not args.apply:
        for q, (r, q2, _a2) in list(matches.items())[:5]:
            print(f"  {q[-6:]} ↔ {q2[-6:]}  {r:.3f}")
        print("（未加 --apply，什么都没写）")
        return 0

    for q, (r, q2, a2) in matches.items():
        cur = con.execute("SELECT analysis FROM questions WHERE id=?", (q,)).fetchone()
        if cur and not (cur[0] or "").strip() and a2.strip():
            con.execute("UPDATE questions SET analysis=? WHERE id=?", (a2, q))
        con.execute("UPDATE question_provenance SET answer_source='cross_book' WHERE qid=?", (q,))
        con.execute("UPDATE question_provenance SET verify='unverified' WHERE qid=?", (q,))
    con.commit()
    print(f"已写库：补 analysis + 标 unverified（重复） {matched} 条")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
