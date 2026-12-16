"""scripts/apply_practiceable_ratings.py —— 把**模型判的可练性**写回库（verify + agent 难度）。

为什么要有它：`scripts/rate_practiceable.py` 的产品是**候选文件**（`*.rated.json`），
再由 `import_candidates.py` 整包灌库。可本轮（2026-12-16）库里的题干已经被
`clean_ocr_junk.py` / `split_question_types.py` 改过，整包灌库会把清洗成果**冲回清洗前**。
所以这里走**只写两处**的窄路：`question_provenance.verify` 与 `agent_difficulty`。

为什么这轮没用网关：`rate_practiceable.py` 走 `http://127.0.0.1:18766/go/v1`（本机
codex-proxy）+ `OPENCODE_API_KEY`；2026-12-16 实测**端口无监听、env 未设置**
⇒ 那一轮的可练性判定改由**本次对话的模型**逐批判定（`math-drill-qa/rate-2026-12-16/`）。
本脚本只负责把判定结果落库，判据本身在候选文件里留档。

输入（`--ratings`）：`{"ratings": [{"qid": "...", "practiceable": true, "difficulty": 3,
"difficulty_reason": "...", "reason": "...", "stem_ok": true, "solution_ok": true}, ...]}`

用法：
    python3 scripts/apply_practiceable_ratings.py --ratings <file>.json            # 只看
    python3 scripts/apply_practiceable_ratings.py --ratings <file>.json --apply
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from core.store import Store  # noqa: E402

__all__ = ["load_ratings", "main"]


def load_ratings(path: Path) -> list[dict]:
    data = json.loads(path.read_text(encoding="utf-8"))
    rows = data["ratings"] if isinstance(data, dict) else data
    for r in rows:
        if not isinstance(r.get("qid"), str) or not isinstance(r.get("practiceable"), bool):
            raise ValueError(f"ratings 行必须带 qid(str) 与 practiceable(bool): {r!r}")
    return rows


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--ratings", required=True)
    ap.add_argument("--book", default="jmdw-xiandai")
    ap.add_argument("--db", default="/home/myuser/math-drill-dev/data/math-drill.db")
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args(argv)

    rows = load_ratings(Path(args.ratings))
    if args.apply:
        # ⚠️ Store(data_dir) 默认 db_name='math-drill.db' —— 只传目录会把 `--db x/xx.db`
        # 的文件名吞掉（实测：传 backups/…pre-apply.db 会在 backups/ 下新建一个空库）。
        store = Store(Path(args.db).parent, db_name=Path(args.db).name)
        conn = store.conn
    else:
        # 只读打开：dry-run **不许**碰库（旧写法先 Store() ⇒ 会跑 ensure_schema() 把库迁到最新）
        conn = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        store = None
    have = {r["qid"] for r in conn.execute(
        "SELECT qid FROM question_provenance WHERE bank=?", (args.book,))}
    missing = have - {r["qid"] for r in rows}
    if missing:
        print(f"⚠️ 有 {len(missing)} 题没有判定（保持原 verify 不动）: {sorted(missing)[:5]}")
    extra = {r["qid"] for r in rows} - have
    if extra:
        print(f"⚠️ 判定里有 {len(extra)} 个不在本库: {sorted(extra)[:5]}")

    cur = {r["qid"]: r["verify"] for r in conn.execute(
        "SELECT qid, verify FROM question_provenance WHERE bank=?", (args.book,))}
    to_rated = [r["qid"] for r in rows if r["qid"] in have and r["practiceable"]]
    to_unv = [r["qid"] for r in rows if r["qid"] in have and not r["practiceable"]]
    back = [q for q in to_rated if cur.get(q) == "unverified"]      # 复核放回
    drop = [q for q in to_unv if cur.get(q) == "agent_rated"]       # 复核拉黑
    print(f"判定 {len(rows)} 条：可练 {len(to_rated)} / 不可练 {len(to_unv)}")
    print(f"Δ 状态：unverified→agent_rated {len(back)} · agent_rated→unverified {len(drop)}")

    if not args.apply:
        print("（未加 --apply，什么都没写）")
        for q in back[:10]:
            print("  放回:", q)
        for q in drop[:10]:
            print("  拉黑:", q)
        return 0

    for r in rows:
        if r["qid"] not in have:
            continue
        conn.execute("UPDATE question_provenance SET verify=? WHERE qid=?",
                     ("agent_rated" if r["practiceable"] else "unverified", r["qid"]))
    conn.commit()

    latest = {qid: row["difficulty"] for qid, row in store.latest_difficulties().items()}
    n_diff = 0
    for r in rows:
        d = r.get("difficulty")
        if not isinstance(d, int) or not (1 <= d <= 4) or r["qid"] not in have:
            continue
        if latest.get(r["qid"]) == d:
            continue
        store.record_difficulty(qid=r["qid"], difficulty=d,
                                reason=r.get("difficulty_reason"),
                                author="agent", src="offline:rate_practiceable/chat-2026-12-16")
        n_diff += 1
    print(f"已写 verify；agent 难度新增 {n_diff} 条（append-only，与最新相同则不写）")

    # 判定理由留档（候选文件，不进库）
    dest = Path(args.ratings).with_suffix(".applied.json")
    dest.write_text(json.dumps(rows, ensure_ascii=False, indent=1), encoding="utf-8")
    print("留档:", dest)
    if store is not None:
        store.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
