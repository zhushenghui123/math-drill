"""scripts/recheck_practiceable.py —— 确定性复核 + 已知缺陷批次修补（线代 676 题）。

两类事，都**不需要模型**：

**A. 被截断误杀的 313 题复核**
  `rate_practiceable.py` 曾把题干截在 220 字、解答截在 160 字再喂给模型"检查有没有截断"。
  截断的锅由脚本自己背 —— 这 313 题的 `unverified` 里 190 条拒因写着「截断」。
  复核判据（**结构完整性**，纯机械）：
      · 题干（choice 连选项一起算）≥ 20 字
      · `{}` 与 `\\begin/\\end` **按转义感知**配平（`\\{` 是字面花括号，不参与配平）
      · 不以悬空算符/半个括号/反斜杠结尾
      · 解答非空且配平
  通过 ⇒ `verify='agent_rated'`（进练习池）。**这是规则复核，不是重新跑模型**；
  判据写死在这里，可复算、可回滚。

**B. 已核实的坏账**
  · 重复题干（文本完全相同）⇒ 每组保留第一条，其余 `unverified`
  · `s0613` 是「顺序主子式」知识要点，不是题 ⇒ `unverified`
  · `s0215` 被 `clean_stems` 吞了 `= 0`（`= 0111线性代数习题精选精解` 的 `0` 是数学值）⇒ 补回

⚠️ 2026-12-16 外审第 2 轮实测纠正的两条判据（改回去就复发）：
  1. **花括号配平必须转义感知**：旧写法直接 `count("{") != count("}")`，把 `\\left\\{ \\begin{array}{l} …`
     的 `\\{` 算成未闭合花括号 ⇒ **62/80 条 unverified 是被这条误杀的**（真不配平 = 0 条）。
  2. **重复题去重必须按题干文本，不是按 `blocks`**：`s0622`/`s0623` 题干一字不差，只因
     `blocks` 差 4 个解答块就漏检（`blocks` 里有解答块，同一道题的两种切法必然不同）。
  3. choice 题的 `stem` 已被切掉选项 ⇒ 长度判据要把 `options` 一起算（否则 `s0442` 被 `<20` 误杀）。

用法：
    python3 scripts/recheck_practiceable.py                  # 只看
    python3 scripts/recheck_practiceable.py --apply
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
from collections import defaultdict
from pathlib import Path

__all__ = ["structurally_complete", "balanced", "DANGLING", "array_overflow"]

DANGLING = re.compile(r"[=+\-<>]\s*$")


def balanced(text: str | None) -> bool:
    """转义感知的 `{}` 配平：`\\{`（字面花括号）不算开括号，`\\\\` 吃掉两个字符。"""
    depth = 0
    i, n = 0, len(text or "")
    s = text or ""
    while i < n:
        ch = s[i]
        if ch == "\\":               # 转义：连同下一个字符一起跳过
            i += 2
            continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth < 0:
                return False
        i += 1
    return depth == 0


ARRAY_BEGIN = re.compile(r"\\begin\{array\}\s*\{")
ENV_BEGIN = re.compile(r"\\begin\{([a-zA-Z*]+)\}")


def _skip_group(s: str, i: int) -> int:
    """`s[i] == '{'` 的配对 `}` 之后的位置（不配对则返回 len）。"""
    depth = 0
    n = len(s)
    while i < n:
        if s[i] == "{":
            depth += 1
        elif s[i] == "}":
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    return n


ENV_TAG = re.compile(r"\\(begin|end)\{([a-zA-Z*]+)\}")


def env_balanced(text: str | None) -> bool:
    """`\\begin{X}` / `\\end{X}` 配平（**按名字配对**，不是数个数）。

    2026-12-16 外审第 7 轮实测：`structurally_complete()` 的 docstring 与
    CORPUS_REPAIR_METHOD 都写着「`{}` 与 `\\begin/\\end` 配平」，但**代码里只检了 `{}`**
    —— 其它 8 本有 3 题 `\\begin/\\end` 不配平会漏过。
    """
    stack: list[str] = []
    for m in ENV_TAG.finditer(text or ""):
        kind, name = m.group(1), m.group(2)
        if kind == "begin":
            stack.append(name)
        else:
            if not stack or stack.pop() != name:
                return False
    return not stack


def _spec_cols(spec: str) -> int:
    """`{cc|c|p{2cm}*{3}{c}}` → 列数。`|` `@{}` `>{}` 不算列；`*{k}{x}` 展开成 k 份 x。"""
    cols, i, n = 0, 0, len(spec)
    while i < n:
        ch = spec[i]
        if ch in "lcr":
            cols += 1
            i += 1
        elif ch in "pmbX":
            i += 1
            if i < n and spec[i] == "{":
                i = _skip_group(spec, i)
            cols += 1
        elif ch == "*":
            i += 1
            if i < n and spec[i] == "{":
                j = _skip_group(spec, i)
                k = int(spec[i + 1:j - 1].strip() or 0) if spec[i + 1:j - 1].strip().isdigit() else 0
                i = j
                if i < n and spec[i] == "{":
                    j2 = _skip_group(spec, i)
                    cols += k * _spec_cols(spec[i + 1:j2 - 1])
                    i = j2
        elif ch in "@!><":
            i += 1
            if i < n and spec[i] == "{":
                i = _skip_group(spec, i)
        else:                      # `|` 及其它修饰符：不算列
            i += 1
    return cols


def _mask_environments(body: str) -> str:
    """把**嵌套环境**（`\\begin{X}…\\end{X}`）整段换成空格 —— 里面的 `&`/`\\\\` 不算本层的。

    2026-12-16 第 6 轮外审实测：旧实现用 `tail.find("\\end{array}")`（**零深度**），外层
    `\\begin{array}{r l}`（2 列）里套一个 4 列的行列式 `\\begin{array}{c c c c}`，直接拿内层的
    4 列撞外层的 2 列上限 ⇒ 线代 676 题误报 **88 处**。
    """
    out: list[str] = []
    i, n = 0, len(body)
    while i < n:
        m = ENV_BEGIN.search(body, i)
        if not m:
            out.append(body[i:])
            break
        out.append(body[i:m.start()])
        name = m.group(1)
        open_tag, close_tag = "\\begin{%s}" % name, "\\end{%s}" % name
        j, depth = m.end(), 1
        while depth > 0:
            k = body.find(close_tag, j)
            if k < 0:
                return body          # 没闭合：原样返回（拿不准就不判）
            o = body.find(open_tag, j)
            if 0 <= o < k:
                depth += 1
                j = o + len(open_tag)
            else:
                depth -= 1
                j = k + len(close_tag)
        out.append(" ")
        i = j
    return "".join(out)


def array_overflow(text: str | None) -> bool:
    """`\\begin{array}{cc}` 声明了 n 列，某一行却有 **> n 个 `&`**（「超列」）。

    2026-12-16 第 5 轮外审：`array` 的列数声明是**机械可核**的 —— 只把「超列」这一种
    明确坏法纳入结构闸（别的 array 形态不动，免得把合法写法判死）。第 6 轮外审实测
    旧实现有 3 个 bug（已修）：嵌套 `array` 不深度感知 · `|` 被当列 · `*{k}{c}` 没展开。
    """
    s = text or ""
    i, n = 0, len(s)
    while i < n:
        m = ARRAY_BEGIN.search(s, i)
        if not m:
            break
        j = m.end() - 1                                  # 在 `{`
        k = _skip_group(s, j)
        ncol = _spec_cols(s[j + 1:k - 1])
        i = k
        if ncol == 0:
            continue
        # 该 array 的配对 `\end{array}`（**深度感知**：数同名的 begin/end）
        p, depth = k, 1
        end = -1
        while p < n:
            b = s.find("\\begin{array}", p)
            e = s.find("\\end{array}", p)
            if e < 0:
                break
            if 0 <= b < e:
                depth += 1
                p = b + len("\\begin{array}")
            else:
                depth -= 1
                p = e + len("\\end{array}")
                if depth == 0:
                    end = e
                    break
        if end < 0:
            continue
        body = _mask_environments(s[k:end]).replace("\\&", " ")   # 转义 `\&` 不算列分隔
        for row in re.split(r"\\\\", body):
            if "&" in row and row.count("&") + 1 > ncol:
                return True
    return False


def structurally_complete(text: str | None, extra: str = "") -> bool:
    """`extra` = 被切到 `options` 列里的文本（choice 题）：长度与配平都算上。"""
    t = (text or "").strip()
    e = (extra or "").strip()
    if len(t) + len(e) < 20:
        return False
    if not balanced(t + "\n" + e):
        return False
    if not env_balanced(t + "\n" + e):
        return False
    if DANGLING.search(t):
        return False
    if t.endswith(("(", "[", ",", "\\")):
        return False
    if array_overflow(t) or array_overflow(e):
        return False
    return True


def _stem_key(stem: str | None) -> str:
    return re.sub(r"\s+", "", stem or "")


def _opt_text(options: str | None) -> str:
    if not options:
        return ""
    try:
        return " ".join(o.get("t", "") for o in json.loads(options))
    except json.JSONDecodeError:
        return ""


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default="/home/myuser/math-drill-dev/data/math-drill.db")
    ap.add_argument("--book", default="jmdw-xiandai")
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()

    conn = sqlite3.connect(args.db if args.apply else f"file:{args.db}?mode=ro",
                           uri=not args.apply)   # dry-run 只读：不许碰库
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT q.id, q.stem, q.analysis, q.options, q.type, p.verify, p.blocks"
        " FROM questions q JOIN question_provenance p ON p.qid = q.id"
        " WHERE p.bank = ?", (args.book,)
    ).fetchall()

    flip = []
    for r in rows:
        if r["verify"] != "unverified":
            continue
        extra = _opt_text(r["options"]) if r["type"] == "choice" else ""
        if (structurally_complete(r["stem"], extra)
                and structurally_complete(r["analysis"])):
            flip.append(r["id"])

    # B. 重复题干（按文本去重，不看 blocks）
    by_stem = defaultdict(list)
    for r in rows:
        by_stem[_stem_key(r["stem"])].append(r)
    dup_drop = []
    for group in by_stem.values():
        if len(group) < 2:
            continue
        keep = min(group, key=lambda r: r["id"])          # 保留 id 最小的那条
        dup_drop += [r["id"] for r in group if r["id"] != keep["id"]]

    # ⚠️ 下面 B/C 两段（s0613 / s0114 / s0556 / s0215）是**线代一次性**的定点修补 ——
    #    其它书不许跑（2026-12-16 第 7 轮外审：硬编码 4 个线代 qid）。
    legacy = args.book == "jmdw-xiandai"
    extra_drop = ["imp.jmdw-xiandai.s0613"] if legacy else []

    print("可复核翻回 agent_rated:", len(flip))
    print("重复题干去重（保留 id 最小）:", dup_drop)
    print("非题正文:", extra_drop)

    if not args.apply:
        print("（未加 --apply，什么都没写）")
        return 0

    for qid in flip:
        conn.execute("UPDATE question_provenance SET verify='agent_rated' WHERE qid=?", (qid,))
    for qid in dup_drop + extra_drop:
        conn.execute("UPDATE question_provenance SET verify='unverified' WHERE qid=?", (qid,))

    # C. 错切修补（能确定切的 2 题；另外 2 题 s0012/s0043 结构太残，只能留 unverified）
    for qid, marker in ([] if not legacy else (("imp.jmdw-xiandai.s0114", " 解 "), ("imp.jmdw-xiandai.s0556", "\n证"))):
        row = conn.execute("SELECT stem, analysis FROM questions WHERE id=?", (qid,)).fetchone()
        # ⚠️ 旧条件的 `and not analysis.strip()` 让 s0556 **永远切不了**（它的 analysis 非空）——
        # 2026-12-16 第 4 轮外审实测：题干至今还留着 `\n证 因 A 为实对称, …` 半句
        if row and marker in row["stem"]:
            head, tail = row["stem"].split(marker, 1)
            new_an = (("解 " if marker.strip() == "解" else "证") + tail
                      + (("\n" + row["analysis"]) if row["analysis"] else ""))
            conn.execute("UPDATE questions SET stem=?, analysis=? WHERE id=?",
                         (head.rstrip(), new_an.strip(), qid))
            print(f"{qid}: 按 `{marker.strip()}` 重新切开")

    # s0215：补回被页眉清洗吞掉的 `= 0`
    row = conn.execute("SELECT stem FROM questions WHERE id='imp.jmdw-xiandai.s0215'").fetchone()
    if row and row["stem"].rstrip().endswith("="):
        conn.execute("UPDATE questions SET stem=? WHERE id='imp.jmdw-xiandai.s0215'",
                     (row["stem"].rstrip() + " 0",))
        print("s0215: 补回 `= 0`")
    conn.commit()
    print("已写库")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
