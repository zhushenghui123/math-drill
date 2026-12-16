"""scripts/dedupe_duplicates.py —— 确定性去重（**按块**，不靠模型肉眼）。

为什么按块：`question_provenance.blocks` 是**同一道题被切了两次**时唯一稳定的身份 ——
2026-12-16 第 4 轮外审实测：`s0618`/`s0619` 题干只差 4 个字（`333中` 这类页眉残留），
按题干文本去重抓不到；而两者的 block gid **共享 21 个**，一眼就看出来。

判据（两层，**只有第一层会自动动库**）：
  1. `blocks` gid 交集 ≥ 3 且 ≥ 较小集合的 50% ⇒ 判为重复组，留一条、其余 `verify='unverified'`
     （留谁：先看 `verify='agent_rated'` 的那条，再取 id 小的）；
  2. 题干文本（去空白/数字/标点）相似度 ≥ 0.98 ⇒ **只报不删**（"【2.1】齐次 Ax=0 仅有零解"
     与 "【2.2】齐次 Ax=0 有非零解" 就是靠一个字的差别，自动删会误杀）。

用法：
    python3 scripts/dedupe_duplicates.py                # 只看
    python3 scripts/dedupe_duplicates.py --apply
"""

from __future__ import annotations

import argparse
import itertools
import json
import sqlite3
import sys
from difflib import SequenceMatcher
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

__all__ = ["block_duplicate_groups", "text_similar_pairs"]


class _UF:
    """并查集（Union-Find）—— 用来把「两两命中」合成**连通分量**。"""

    def __init__(self, items):
        self.p = {x: x for x in items}

    def find(self, x):
        while self.p[x] != x:
            self.p[x] = self.p[self.p[x]]
            x = self.p[x]
        return x

    def union(self, a, b):
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.p[rb] = ra


def block_duplicate_groups(rows: list[dict], min_shared: int = 3, ratio: float = 0.5):
    """块级重复组 = gid 交集的**连通分量**（不是贪心两两配对）。

    ⚠️ 2026-12-16 外审第 7 轮：旧实现 `used.update([a, b])` 的贪心配对
    **3 条以上同题重复只抓 2 条、漏第 3 条**（`jmdw-gailv` 单本就有 56 组块重复）。
    """
    sets = {r["id"]: set(json.loads(r["blocks"] or "[]")) for r in rows}
    ids = [r["id"] for r in rows]
    uf = _UF(ids)
    for a, b in itertools.combinations(ids, 2):
        sa, sb = sets[a], sets[b]
        shared = len(sa & sb)
        if shared >= min_shared and shared / max(1, min(len(sa), len(sb))) >= ratio:
            uf.union(a, b)
    groups: dict[str, list[str]] = {}
    for i in ids:
        groups.setdefault(uf.find(i), []).append(i)
    return [g for g in groups.values() if len(g) > 1]


def _shingles(s: str, k: int = 6) -> set[str]:
    if len(s) < k:
        return {s} if s else set()
    return {s[i:i + k] for i in range(len(s) - k + 1)}


def text_similar_pairs(rows: list[dict], threshold: float = 0.98, max_bucket: int = 40):
    """题干文本相似（**只报不删**）。候选召回走 6-gram 倒排，精算才用 SequenceMatcher。

    ⚠️ 2026-12-16 外审第 7 轮：旧实现是 O(N²) 全量 `SequenceMatcher`
    （单本 `jmdw-gaoshu` 就 89 万对、全库 1840 万对，不可扩）。现在：
    只有**共享至少 2 个 6-gram**（且 shingle 的倒排桶 ≤ `max_bucket`）的对才精算。
    """
    import re
    norm = lambda x: re.sub(r"[\s【】\d.．]", "", x or "")
    sh: dict[str, set[str]] = {}
    stems: dict[str, str] = {}
    for r in rows:
        stems[r["id"]] = norm(r["stem"])
        sh[r["id"]] = _shingles(stems[r["id"]])
    index: dict[str, list[str]] = {}
    for qid, ss in sh.items():
        for g in ss:
            index.setdefault(g, []).append(qid)
    counter: dict[tuple[str, str], int] = {}
    for g, bucket in index.items():
        if len(bucket) > max_bucket:        # 太常见的 shingle（`\frac` 之类）不参与召回
            continue
        for a, b in itertools.combinations(bucket, 2):
            key = (a, b) if a < b else (b, a)
            counter[key] = counter.get(key, 0) + 1
    out = []
    for (a, b), shared in counter.items():
        if shared < 2:
            continue
        sa, sb = sh[a], sh[b]
        jaccard = shared / max(1, len(sa | sb))
        if jaccard < 0.5:                    # 先粗筛，再精算
            continue
        ratio = SequenceMatcher(None, stems[a], stems[b]).ratio()
        if ratio >= threshold:
            out.append((a, b, round(ratio, 3)))
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default="/home/myuser/math-drill-dev/data/math-drill.db")
    ap.add_argument("--book", default="jmdw-xiandai")
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()

    conn = sqlite3.connect(args.db if args.apply else f"file:{args.db}?mode=ro",
                           uri=not args.apply)
    conn.row_factory = sqlite3.Row
    rows = [dict(r) for r in conn.execute(
        "SELECT q.id, q.stem, p.blocks, p.verify FROM questions q"
        " JOIN question_provenance p ON p.qid = q.id WHERE p.bank = ?", (args.book,))]

    groups = block_duplicate_groups(rows)
    print(f"块级重复组: {len(groups)}")
    drop = []
    by_id = {r["id"]: r for r in rows}
    for g in groups:
        keep = sorted(g, key=lambda i: (by_id[i]["verify"] != "agent_rated", i))[0]
        drop += [i for i in g if i != keep]
        print("  ", [i[-5:] for i in g], "→ 留", keep[-5:],
              [by_id[i]["verify"] for i in g])

    print("文本相似度 ≥0.98（只报不删）:")
    for a, b, r in text_similar_pairs(rows)[:20]:
        print(f"   {a[-5:]} ↔ {b[-5:]}  {r}")

    if not args.apply:
        print("（未加 --apply，什么都没写）")
        return 0
    for qid in drop:
        conn.execute("UPDATE question_provenance SET verify='unverified' WHERE qid=?", (qid,))
    conn.commit()
    print(f"已写库：{len(drop)} 条重复副本置 unverified")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
