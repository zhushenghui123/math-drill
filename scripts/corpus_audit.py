"""scripts/corpus_audit.py —— 语料库的**数据契约断言**（只读 · 零依赖 · 一条命令跑完）。

2026-12-16 第 7 轮外审的教训：**写了闸门却没跑**（线代 16 题 `array_overflow` 还留在 627 池里）、
**文档数字滞后**（难度 21 vs 20、429 vs 403）、**孤儿题**（无 provenance 的 imp.*）没人看。
与其靠人记账，不如把不变量写成断言：`python3 scripts/corpus_audit.py`（退出码 1 = 有 FAIL）。

只读；不装包；只用 stdlib + 仓内 `recheck_practiceable` 的结构闸。
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections import defaultdict
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from scripts.recheck_practiceable import (  # noqa: E402
    array_overflow,
    balanced,
    env_balanced,
    structurally_complete,
)

OK, FAIL, WARN = "PASS", "FAIL", "WARN"


def _opt_text(options: str | None) -> str:
    if not options:
        return ""
    try:
        return " ".join(o.get("t", "") for o in json.loads(options))
    except json.JSONDecodeError:
        return ""


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default="/home/myuser/math-drill-dev/data/math-drill.db")
    ap.add_argument("--verbose", action="store_true")
    args = ap.parse_args(argv)

    con = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    rows = [
        dict(r)
        for r in con.execute(
            "SELECT q.id, q.kid, q.stem, q.options, q.analysis, q.type, q.answer, q.answer_type,"
            "       p.bank, p.verify, p.blocks, p.chapter, p.section, p.topic"
            "  FROM questions q LEFT JOIN question_provenance p ON p.qid = q.id"
        )
    ]
    results: list[tuple[str, str, str]] = []

    def check(name: str, bad: list, total: int | None = None) -> None:
        if bad:
            results.append((FAIL, name, f"{len(bad)} 条：{bad[:5]}"))
        else:
            results.append((OK, name, f"（{total}）" if total is not None else ""))

    # A. 孤儿：imp.* 必须有 provenance
    orphans = [r["id"] for r in rows if r["id"].startswith("imp.") and not r["bank"]]
    check("A1 imp.* 都有 provenance", orphans, len(rows))

    # B. agent_rated 不许挂**硬不变量**（配平 / env 配平 / array 超列）。
    #    ⚠️ 不含 `structurally_complete` 的「长度 / 悬空」启发式 —— 填空题题干合法地以 `=` 结尾
    #    （`则 |aE - A^n| =` 那 14 道线代题就是），拿启发式当契约会误判。
    rated = [r for r in rows if r["verify"] == "agent_rated"]
    bad_struct = []
    bad_heur = []
    for r in rated:
        extra = _opt_text(r["options"]) if r["type"] == "choice" else ""
        t = (r["stem"] or "") + "\n" + extra
        if (array_overflow(r["stem"]) or array_overflow(r["analysis"]) or array_overflow(extra)
                or not balanced(t) or not balanced(r["analysis"] or "")
                or not env_balanced(t) or not env_balanced(r["analysis"] or "")):
            bad_struct.append(r["id"])
        if (not structurally_complete(r["stem"], extra) or not structurally_complete(r["analysis"])):
            bad_heur.append(r["id"])
    check("B1 agent_rated 全过硬不变量（brace/env/array）", bad_struct, len(rated))
    results.append((WARN if bad_heur else OK, "B2 agent_rated 启发式 structurally_complete",
                    f"{len(bad_heur)} 条（填空尾= 属正常）：{bad_heur[:4]}"))

    # C. agent_rated 必须有 blocks 与 analysis
    no_blocks = [r["id"] for r in rated if not (r["blocks"] or "").strip() or r["blocks"] == "[]"]
    check("C1 agent_rated 有 blocks", no_blocks, len(rated))
    no_ana = [r["id"] for r in rated if not (r["analysis"] or "").strip()]
    check("C2 agent_rated 有 analysis", no_ana, len(rated))

    # D. choice 契约：options 是 4 项 JSON、答案是 A-D 单字母、answer_type=rational
    bad_choice = []
    for r in rated:
        if r["type"] != "choice":
            continue
        try:
            opts = json.loads(r["options"] or "[]")
        except json.JSONDecodeError:
            bad_choice.append(r["id"])
            continue
        if (len(opts) != 4 or [o.get("k") for o in opts] != ["A", "B", "C", "D"]
                or r["answer"] not in ("A", "B", "C", "D") or r["answer_type"] != "rational"):
            bad_choice.append(r["id"])
    check("D1 choice 四选项 + 答案字母 + answer_type=rational", bad_choice)

    # E. type 取值合法
    bad_type = [r["id"] for r in rows if r["bank"] and r["type"] not in ("blank", "choice", "proof")]
    check("E1 type ∈ {blank, choice, proof}", bad_type)

    # F. 同一 bank 内的「块级重复」在 agent_rated 里应该是 0（Union-Find 版）
    def dup_groups(bank_rows):
        sets = {r["id"]: set(json.loads(r["blocks"] or "[]")) for r in bank_rows}
        ids = [r["id"] for r in bank_rows]
        parent = {i: i for i in ids}

        def find(x):
            while parent[x] != x:
                parent[x] = parent[parent[x]]
                x = parent[x]
            return x

        for i in range(len(ids)):
            sa = sets[ids[i]]
            for j in range(i + 1, len(ids)):
                sb = sets[ids[j]]
                sh = len(sa & sb)
                if sh >= 3 and sh / max(1, min(len(sa), len(sb))) >= 0.5:
                    ra, rb = find(ids[i]), find(ids[j])
                    if ra != rb:
                        parent[rb] = ra
        groups = defaultdict(list)
        for i in ids:
            groups[find(i)].append(i)
        return [g for g in groups.values() if len(g) > 1]

    by_bank = defaultdict(list)
    for r in rated:
        by_bank[r["bank"]].append(r)
    dups = []
    for bank, brs in by_bank.items():
        for g in dup_groups(brs):
            dups.append(f"{bank}:{g[:3]}")
    check("F1 agent_rated 内无块级重复", dups)

    # G. 结构列填充率（报告，不判 FAIL）
    for bank in sorted(by_bank):
        brs = by_bank[bank]
        n = len(brs)
        filled = sum(1 for r in brs if r["chapter"])
        results.append((WARN if filled < n else OK, f"G {bank} chapter 填充",
                        f"{filled}/{n}"))

    # H. agent_rated 必须有难度（agent_difficulty）
    diff = {r[0] for r in con.execute("SELECT qid FROM agent_difficulty")}
    no_diff = [r["id"] for r in rated if r["id"] not in diff]
    check("H1 agent_rated 有 agent_difficulty", no_diff, len(rated))

    # I. kid 非空（agent_rated）—— 按 bank：没做过 kid 标注的 bank 只报 WARN（不是契约）
    kid_by_bank = defaultdict(list)
    for r in rated:
        if not (r["kid"] or "").strip():
            kid_by_bank[r["bank"]].append(r["id"])
    if kid_by_bank:
        for bank, ids in kid_by_bank.items():
            results.append((WARN, f"I1 {bank} agent_rated 缺 kid", f"{len(ids)}/{len(by_bank[bank])}"))
    else:
        results.append((OK, "I1 agent_rated 都有 kid", f"（{len(rated)}）"))

    # 输出
    n_fail = sum(1 for s, _, _ in results if s == FAIL)
    for status, name, detail in results:
        print(f"[{status}] {name}  {detail}")
    print(f"\n合计 {len(results)} 条断言 · FAIL {n_fail}")
    return 1 if n_fail else 0


if __name__ == "__main__":
    raise SystemExit(main())
