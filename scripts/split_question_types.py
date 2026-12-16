"""scripts/split_question_types.py —— 题型分轨：四选一 → `choice`、证明题 → `proof`、其余 `blank`。

语料实测（2026-12-14，线代 676 题）：
  · **105 道四选一**被一刀切成 `type='blank'`，选项 (A)(B)(C)(D) 全糊在题干里 ——
    而 `core/judge.py` **原生支持** `q_type == 'choice'` 的确定性判分（走选项键精确相等）。
  · 其中 **103 道** `analysis` 里写着「故应选(B)」这类明确结论 → 答案字母可**确定性提取**。
  · **162 道**含「证明/求证/试证」→ 无法自动判分，单列 `proof`。

⚠️ 2026-12-16 复核（外审第 2 轮）修掉的三处硬伤 —— 都是**字符串层面**的，别退回去：

  1. **选项起点不能只看 `(A)`**：`r(A)` / `秩(A)` / `秩 (A)` 里也有 `(A)`。旧写法用
     `OPT_RE.search` 取**最左**匹配 ⇒ 7 道题的题干被拦腰切在 `r(A)` 上，`r(A) = r < m < n`
     变成题干尾 `r` + 选项 A `= r < m < n …`（s0149/s0333/s0356/s0358/s0364/s0376/s0400）。
     现在 `find_option_block()` **从右往左**找候选，并拒掉「前一个字符是 ASCII 字母/数字、
     或是 `\\` `|`、或是 `秩` 且紧跟算符」的候选（`秩` 单独看不够：s0259 的节标题
     「向量组的极大线性无关组和秩」正好贴在选项前）。
  2. **答案字母不能取最左匹配**：s0400 的解析写着「所以**不能选(A)**，(B)，(D). 故应选(C).」，
     旧 `LETTER_RE.search` 撞上 `不能选(A)` ⇒ 标准答案被写成 A（原书 C）。
     现在 **结论句优先**（`应选(X)`，且前 4 字无否定词），退而求其次才取
     「最后一个没被否定的 `选(X)`」。
  3. **没抄到字母的 choice 一律不分轨**：`(A)…(D)` 全抠出来却不知道答案，用户无论选什么
     都会被 `q_type=='choice'` 分支判成 `server_false`（s0296/s0647）。宁可不切。

判分契约（`core/judge.py` docstring 已写明）：选择题的规范型就是选项键，`q_type=='choice'`
分支是判分的 owner。`answer_type` 在这条路径上只决定**前端控件分组**（`isSelfAssessedType`
为真会渲染自评控件 ⇒ 选项根本不显示），所以 choice 题写 `rational`（与仓里既有的 6 道
demo choice 题一致），**不能写 `self_report`**。

纪律：
  · 只动 `type` / `options` / `answer` / `answer_type` / `analysis` 这几列；
  · `stem` 只在 choice 上被**切掉选项尾巴**，其余一字不动；
  · 全部改动可从 `data/candidates/*.pre-split.json` 回滚；
  · **快照只写一次**（已存在就不覆盖）：它是「切之前」的唯一底本，覆盖了就再也回不去。
    重跑一律从快照读 `stem`（`--source auto`），否则第二次跑会把已经切过的题干再切一遍。

用法：
    python3 scripts/split_question_types.py                  # 只看（从快照读，--source auto）
    python3 scripts/split_question_types.py --apply
    python3 scripts/split_question_types.py --source db --apply    # 明知库里的 stem 还没切过
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

__all__ = ["find_option_block", "answer_letter", "split_choice", "PROOF_RE"]

#: 选项标记的**各种写法**（2026-12-16 外审第 7 轮：旧实现只认半角 `(A)`，
#: 6 道变形四选一 —— `(\mathrm{A})` / `（A）` / `\tag{A}` / `(Å)` —— 全没命中切分正则）。
#: 三条分支：`(X)` / `（X）`（可带 `\mathrm{}`、可缺右括号）· `\tag{X}` · OCR 把 A 写成 Å。
_OPT_MARK_RE = re.compile(
    r"(?:[（(]\s*(?:\\mathrm\s*\{\s*)?([A-DÅ])\s*\}?\s*[）)]?"
    r"|\\tag\s*\{\s*([A-DÅ])\s*\})"
)


def _option_marks(stem: str) -> list[tuple[str, int, int]]:
    """→ [('A', start, end), …]（字母归一：Å → A）。"""
    out: list[tuple[str, int, int]] = []
    for m in _OPT_MARK_RE.finditer(stem or ""):
        letter = (m.group(1) or m.group(2) or "").replace("Å", "A")
        out.append((letter, m.start(), m.end()))
    return out


#: 向后兼容：旧代码（测试）引用的符号仍在
OPT_MARK = _OPT_MARK_RE
OPT_BLOCK = re.compile(r"\(A\)(.*?)\(B\)(.*?)\(C\)(.*?)\(D\)(.*)", re.S)

#: 结论句：「故应选(B)」「所以应选(C)」「应选(D)」。最强证据，优先用。
STRONG_LETTER = re.compile(r"(?:故\s*)?应\s*选\s*[（(]?\s*([ABCD])\s*[)）]?")
#: 弱证据：「故选 (B)」「选(A)」。必须排除「不能选(A)」「排除(A)」这类否定上下文。
WEAK_LETTER = re.compile(r"选\s*[（(]?\s*([ABCD])\s*[)）]?")
#: 兜底：解析里直接写「答案为 C」的少数题。
ANSWER_LETTER = re.compile(r"答案\s*(?:是|为|应为)?\s*[（(]?\s*([ABCD])\s*[)）]?")
#: 出现在 `选(X)` 前即视为**否定**上下文
NEG_BEFORE = ("不", "非", "勿", "排除", "误选")

PROOF_RE = re.compile(r"证明|试证|求证")
#: 解析**以「证」开头** ⇒ 也是证明题（2026-12-16 外审第 7 轮：ADR-045 手工补的 24 道线代
#: 证明题 stem 里没写「证明」二字，规则不补的话其余 8 本还会再漏 20+ 道）
PROOF_LEAD = re.compile(r"^\s*证\s*(?:明|[:：])?")


def is_proof(stem: str | None, analysis: str | None) -> bool:
    return bool(PROOF_RE.search(stem or "") or PROOF_LEAD.match(analysis or ""))


def _negated(text: str, pos: int) -> bool:
    """`pos` 是「选」字所在位置；前面 4 个字里有否定词就认为这句是在排除选项。"""
    return any(k in text[max(0, pos - 4):pos] for k in NEG_BEFORE)


def answer_letter(analysis: str | None) -> str | None:
    """从解析里拿选项字母。结论句优先 → 最后一个未被否定的「选(X)」→ 「答案为 X」。"""
    text = analysis or ""

    strong = [m for m in STRONG_LETTER.finditer(text) if not _negated(text, m.start())]
    if strong:
        return strong[-1].group(1)

    weak = [m for m in WEAK_LETTER.finditer(text) if not _negated(text, m.start())]
    if weak:
        return weak[-1].group(1)

    ans = ANSWER_LETTER.findall(text)
    return ans[-1] if ans else None


def find_option_block(stem: str) -> tuple[str, list[str]] | None:
    r"""→ (题干头, [A,B,C,D 四段文本]) 或 None。**从右往左**找，避开 `r(A)` 这类秩记号。

    2026-12-16 外审第 7 轮：改成**先收集所有选项标记**（含全角/`\mathrm{A}`/`\tag{A}`/`Å`），
    再在它们之间切片 —— 旧实现用一条 `\(A\)(.*?)\(B\)…` 的 `OPT_BLOCK` 只认半角括号。
    """
    marks = _option_marks(stem or "")
    for i in range(len(marks) - 1, -1, -1):
        if marks[i][0] != "A":
            continue
        nxt = i + 1
        picked: list[tuple[str, int, int]] = [marks[i]]
        for want in "BCD":
            while nxt < len(marks) and marks[nxt][0] != want:
                nxt += 1
            if nxt >= len(marks):
                break
            picked.append(marks[nxt])
            nxt += 1
        if len(picked) != 4:
            continue
        start = picked[0][1]
        opts = []
        for k in range(4):
            a = picked[k][2]
            b = picked[k + 1][1] if k + 1 < 4 else len(stem)
            opts.append(stem[a:b].strip())
        if not all(opts):                      # 空选项：(A)(B)(C)(D) 全是图 ⇒ 不是文本四选一
            continue
        head = stem[:start].rstrip()
        if len(head) < 8:                      # 题干头太短 ⇒ 这不是切点
            continue
        last = head[-1]
        if last.isascii() and last.isalnum():  # `r(A)` / `A(A)`
            continue
        if last in "\\|":
            continue
        if last == "秩" and re.match(r"[（(]\s*(?:\\mathrm\s*\{\s*)?A", stem[start:]):
            continue
        return head, opts
    return None


def split_choice(stem: str, analysis: str | None):
    """→ (stem_without_options, options, letter) 或 None（不是四选一 / 抄不到答案）。"""
    found = find_option_block(stem)
    if not found:
        return None
    head, opts = found
    letter = answer_letter(analysis)
    if not letter:                             # 没答案 ⇒ 不切，交给自评
        return None
    return head, [{"k": k, "t": t} for k, t in zip("ABCD", opts)], letter


def _rows(conn: sqlite3.Connection, book: str) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT q.id, q.stem, q.analysis, q.type, q.answer, q.answer_type"
        " FROM questions q JOIN question_provenance p ON p.qid = q.id"
        " WHERE p.bank = ?", (book,)
    ).fetchall()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--book", default="jmdw-xiandai")
    ap.add_argument("--db", default="/home/myuser/math-drill-dev/data/math-drill.db")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--snapshot", default=None,
                    help="切之前底本（默认 data/candidates/<book>.pre-split.json）")
    ap.add_argument("--source", choices=("auto", "db", "snapshot"), default="auto",
                    help="题干底本：快照（切之前）/ 库（还没切过）")
    args = ap.parse_args()

    conn = sqlite3.connect(args.db if args.apply else f"file:{args.db}?mode=ro",
                           uri=not args.apply)   # dry-run 只读：不许碰库
    conn.row_factory = sqlite3.Row
    rows = _rows(conn, args.book)

    source = args.source
    # 2026-12-16 外审第 7 轮：旧实现把快照路径硬编码成 `xiandai.pre-split.json` ——
    # 别的书会「读不到快照 → 退回 db」，而在已切过的库上再切一次。
    snap_path = Path(args.snapshot) if args.snapshot else Path(
        "/home/myuser/workspaces/DeepSeek/math-drill/data/candidates") / f"{args.book}.pre-split.json"
    if args.snapshot is None:
        legacy = snap_path.with_name("xiandai.pre-split.json")
        if args.book == "jmdw-xiandai" and legacy.exists() and not snap_path.exists():
            snap_path = legacy
    if source == "auto":
        source = "snapshot" if snap_path.exists() else "db"
    if source == "snapshot":
        if not snap_path.exists():
            print(f"快照不存在: {snap_path}")
            return 2
        snap = {r["id"]: r for r in json.load(open(snap_path))}
        missing = [r["id"] for r in rows if r["id"] not in snap]
        if missing:
            print(f"快照里缺 {len(missing)} 题（拒绝对不全的底本动手）: {missing[:5]}")
            return 2
    else:
        snap = {r["id"]: dict(r) for r in rows}

    plan = []
    for r in rows:
        base = snap[r["id"]]
        stem, an = base["stem"] or "", base["analysis"]
        c = split_choice(stem, an)
        if c:
            head, opts, letter = c
            plan.append((r["id"], "choice", head, json.dumps(opts, ensure_ascii=False), letter,
                         "rational", base["type"]))
            continue
        if is_proof(stem, an):
            plan.append((r["id"], "proof", stem, None, None, None, base["type"]))

    n_choice = sum(1 for p in plan if p[1] == "choice")
    print(f"source={source} | choice: {n_choice} | choice 带答案字母: "
          f"{sum(1 for p in plan if p[1] == 'choice' and p[4])} | "
          f"proof: {sum(1 for p in plan if p[1] == 'proof')}")

    # 「有选项但抄不到答案」的题：报出来，提醒它们是**故意**不切的
    skipped = [r["id"] for r in rows
               if find_option_block(snap[r["id"]]["stem"] or "")
               and not answer_letter(snap[r["id"]]["analysis"])]
    if skipped:
        print(f"有 (A)-(D) 但解析里没答案 ⇒ 保持自评、不切: {len(skipped)} 题 {skipped}")

    if not args.apply:
        print("（未加 --apply，什么都没写）")
        for p in plan[:2]:
            print(" ", p[0], p[1], repr(p[2])[:80], "|", p[4])
        return 0

    if source == "db" and not snap_path.exists():
        snap_path.parent.mkdir(parents=True, exist_ok=True)
        json.dump([dict(r) for r in rows], open(snap_path, "w"), ensure_ascii=False)
        print("已落快照（切之前底本）:", snap_path)
    else:
        print("快照已存在，不覆盖:", snap_path)

    by_id = {r["id"]: r for r in rows}
    for r in rows:                              # answer_source 由本脚本独占 ⇒ 先按底本清一遍
        conn.execute("UPDATE question_provenance SET answer_source=NULL WHERE qid=?", (r["id"],))
        base = snap[r["id"]]
        conn.execute("UPDATE questions SET stem=?, analysis=?, type=?, options=NULL,"
                     " answer=?, answer_type=? WHERE id=?",
                     (base["stem"], base["analysis"], base["type"], base["answer"],
                      base["answer_type"], r["id"]))

    for qid, typ, head, opts, letter, atype, _base_type in plan:
        if typ == "choice":
            conn.execute("UPDATE questions SET type='choice', stem=?, options=?, "
                         "answer=?, answer_type=? WHERE id=?",
                         (head, opts, letter, atype, qid))
            conn.execute("UPDATE question_provenance SET answer_source='book_analysis' WHERE qid=?",
                         (qid,))
        else:
            conn.execute("UPDATE questions SET type='proof' WHERE id=?", (qid,))
    conn.commit()
    print("已写库（choice/answer_type=rational；未抄到答案的不切）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
