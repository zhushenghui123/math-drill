"""scripts/clean_ocr_junk.py —— 线代语料的 MinerU 版面噪声清洗（确定性，无模型）。

三类噪声，全部来自 OCR 的**版面层**，与数学内容无关：

1. **页码页眉**：`234□□□第五章 矩阵的特征值与特征向量 §1. 矩阵的特征值与特征向量`
   —— `□□□` 是 MinerU 对页眉里无法识别的字的占位。它落在题干/解析中间，把句子切断。
   清洗判据：从 `□□□`（连同它前面的页码）起，按**页眉文法**往后吃掉：
   `[章名] [§N.] [节名]`，三者都必须命中 `question_provenance` 里的已知
   `chapter` / `section` 值（不手写清单）。
2. **页分隔句**：`The quick brown fox jumps over the lazy dog.`（MinerU 的页码占位句，
   有时带 `#` 与页码）—— 整句删。
3. **下一个题型的标题**：`… 故应选(D).题型2:初等变换求矩阵的秩` —— 切题时把下一节/下一题型
   的标题吞进了上一题的解析尾。

⚠️ 实测纪律（2026-12-16 外审第 2 轮踩的坑，改回去就复发）：
  · **只能吃「已知的」节名/章名**，不能用「从 □□□ 往后扫到某个标题为止」——
    s0014 的 `\\right|8□□□…` 曾因为「前 2 个字符都算页码」把 `|` 与 `\\xlongequal` 的 `\\x` 删掉；
  · **题型标题只在「短且位于末尾」时才截**：s0571 的
    `题型2:二次型的标准形化二次型为标准形通常有三种方法…` 是一整段真正的解法，
    长 358 字，按旧规则会被整段切掉；
  · 页眉删除后必须复查 `□□□` 剩余 0、渲染探针仍 676/676；
  · 只改 `stem` / `analysis` 两列；可回滚（`--apply` 落一份 affected 快照）。

用法：
    python3 scripts/clean_ocr_junk.py            # 只看（打印每一处要删的串）
    python3 scripts/clean_ocr_junk.py --apply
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

__all__ = ["clean_text", "titles_of"]

#: 页码（1~6 位）+ 至多一个杂字（`早`/`#`）+ 2~3 个 □
ANCHOR = re.compile(r"\d{1,6}\s*[^\s\d\\|{}()\[\]]{0,1}\s*□{2,4}")
#: fox 句删掉之后，页眉可能只剩下 `40第一章 行列式 §6. 综合提高题型` —— 页码单独也能当锚。
ANCHOR2 = re.compile(r"\d{1,6}\s*(?=第[一二三四五六七八九十]+章)")
FOX = re.compile(r"#?\s*The quick brown fox jumps over the lazy dog\.\s*#?\d{0,4}")
TOPIC_TAIL = re.compile(r"(?:基本题型|综合提高题型)?\s*题型\s*\d+\s*[:：][^\n]*$")
SECTION_MARK = re.compile(r"§\s*\d+\s*[.．]?\s*")
#: 光秃秃的节标题残留（`…为综合提高题型\left\{`）—— 它们是 `§ N. 综合提高题型` 被吃掉 § 之后的残渣
BARE_TITLE = re.compile(r"综合提高题型|基本题型")
TOPIC_TAIL_MAX = 40          # 题型标题最长多少字（超过 ⇒ 是正文，不切）


def _norm(s: str) -> str:
    """去空白 + 全角括号归一：`行列式按行（列）展开` == `行列式按行(列)展开`。"""
    return re.sub(r"\s+", "", s.replace("（", "(").replace("）", ")"))


def titles_of(conn: sqlite3.Connection, bank: str) -> tuple[list[str], list[str]]:
    """→ (节名, 章名) 的归一化候选，按长度倒序。"""
    secs, chaps = set(), set()
    for (sec,) in conn.execute(
            "SELECT DISTINCT section FROM question_provenance WHERE bank=? AND section IS NOT NULL",
            (bank,)):
        t = _norm(re.sub(r"^§\s*\d+\s*[.．]?\s*", "", sec or ""))
        if t:
            secs.add(t)
    for (ch,) in conn.execute(
            "SELECT DISTINCT chapter FROM question_provenance WHERE bank=? AND chapter IS NOT NULL",
            (bank,)):
        t = _norm(ch or "")
        if t:
            chaps.add(t)
    return sorted(secs, key=len, reverse=True), sorted(chaps, key=len, reverse=True)


def _norm_map(window: str) -> tuple[str, list[int]]:
    chars, idx = [], []
    for i, ch in enumerate(window):
        if ch.isspace():
            continue
        chars.append(ch.replace("（", "(").replace("）", ")"))
        idx.append(i)
    return "".join(chars), idx


def _header_span(window: str, secs: list[str], chaps: list[str]) -> int:
    """吃一段页眉，返回**原文坐标**里要删到哪（0 = 没认出页眉，只删 anchor 本身）。"""
    n, idx = _norm_map(window)
    pos = 0

    chap_tail = ""
    for t in chaps:                       # [章名]
        if n.startswith(t, pos):
            pos += len(t)
            chap_tail = re.sub(r"^第[一二三四五六七八九十]+章", "", t)
            break
    m = SECTION_MARK.match(n, pos)        # [§N.]
    if m:
        pos = m.end()
    hit = False
    for t in secs:                        # 节名
        if n.startswith(t, pos):
            pos += len(t)
            hit = True
            break
    if not hit and chap_tail:
        # 节名里含章名（`第一章 行列式 按行（列）展开`，节名是 `行列式按行(列)展开`）——
        # 章名把节名的前缀先吃掉了，按剩余部分对上就算命中
        for t in secs:
            if t.startswith(chap_tail) and n.startswith(t[len(chap_tail):], pos):
                pos += len(t) - len(chap_tail)
                hit = True
                break
    if not hit and pos == 0:              # 连章名都没认出来 ⇒ 不敢往后吃
        return 0
    return idx[pos - 1] + 1 if pos else 0


def _strip_anchors(text: str, secs: list[str], chaps: list[str], removed: list[str]) -> str:
    """删 `页码 + □□□ + [章名][§N.][节名]` 的页眉。"""
    out, pos = [], 0
    for m in ANCHOR.finditer(text):
        if m.start() < pos:
            continue
        end = m.end() + _header_span(text[m.end():], secs, chaps)
        removed.append(text[m.start(): end])
        out.append(text[pos:m.start()])
        pos = end
    out.append(text[pos:])
    return "".join(out)


def _strip_section_tail(text: str, secs: list[str]) -> str:
    """`§ N. <节名>` 起头 ⇒ 后面整段是下一节的「知识要点」，不是本题的解。"""
    for m in re.finditer(r"§\s*\d+\s*[.．]?\s*", text):
        rest = _norm(text[m.end(): m.end() + 40])
        if not rest or any(rest.startswith(t) for t in secs):
            return text[: m.start()]
    return text


def clean_text(text: str, secs: list[str], chaps: list[str]) -> tuple[str, list[str]]:
    """→ (清洗后文本, [删掉的片段…])。幂等（跑两遍结果一样）。"""
    removed: list[str] = []
    if not text:
        return text, removed

    for _ in range(3):
        before = text
        text = _strip_anchors(text, secs, chaps, removed)
        text, n = FOX.subn("", text)
        if n:
            removed.append(f"<fox ×{n}>")
        m = ANCHOR2.search(text)
        if m:                                        # fox 删掉后露出的 `40第一章 …`
            end = m.end() + _header_span(text[m.end():], secs, chaps)
            removed.append(text[m.start(): end])
            text = text[:m.start()] + text[end:]
        text = _strip_section_tail(text, secs)
        text = BARE_TITLE.sub("", text)
        m = TOPIC_TAIL.search(text)
        if m and len(m.group(0)) <= TOPIC_TAIL_MAX:  # 短 = 真是标题；长 = 正文，不切
            removed.append(text[m.start():])
            text = text[: m.start()]
        if text == before:
            break

    return text.rstrip(), removed


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default="/home/myuser/math-drill-dev/data/math-drill.db")
    ap.add_argument("--book", default="jmdw-xiandai")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--snapshot", default=None, help="受影响快照（默认 data/candidates/<book>.post-junkclean.json）")
    args = ap.parse_args()

    conn = sqlite3.connect(args.db if args.apply else f"file:{args.db}?mode=ro",
                           uri=not args.apply)   # dry-run 只读：不许碰库
    conn.row_factory = sqlite3.Row
    secs, chaps = titles_of(conn, args.book)
    rows = conn.execute(
        "SELECT q.id, q.stem, q.analysis FROM questions q JOIN question_provenance p ON p.qid = q.id"
        " WHERE p.bank = ?", (args.book,)).fetchall()

    plan = []
    for r in rows:
        new_stem, rem_s = clean_text(r["stem"] or "", secs, chaps)
        new_an, rem_a = clean_text(r["analysis"] or "", secs, chaps)
        if (new_stem, new_an) != (r["stem"] or "", r["analysis"] or ""):
            plan.append((r["id"], r["stem"] or "", r["analysis"] or "", new_stem, new_an,
                         rem_s + rem_a))

    print(f"节名 {len(secs)} / 章名 {len(chaps)}；受影响 {len(plan)} 题 / "
          f"共 {sum(len(p[5]) for p in plan)} 处")
    for qid, _s, _a, _ns, _na, rem in plan:
        for x in rem:
            print(f"  {qid:30s} 删 {len(x):4d}: {x[:100]!r}")
    print(f"剩余 □□□: {sum((r['stem'] or '').count('□') + (r['analysis'] or '').count('□') for r in rows)}"
          f" → 预计 {sum(p[3].count('□') + p[4].count('□') for p in plan) + sum((r['stem'] or '').count('□') + (r['analysis'] or '').count('□') for r in rows if r['id'] not in {p[0] for p in plan})}")
    if not args.apply:
        print("（未加 --apply，什么都没写）")
        return 0

    if args.snapshot is None:
        # 2026-12-16 第 7 轮外审：旧实现把快照路径硬编码成 xiandai.post-junkclean.json ——
        # 跑别的书会把线代那份**覆盖成空**（本次实测：zheda-quanjie 的 0 命中覆盖了它）。
        args.snapshot = str(Path(args.snapshot or
            "/home/myuser/workspaces/DeepSeek/math-drill/data/candidates") / f"{args.book}.post-junkclean.json")
    Path(args.snapshot).parent.mkdir(parents=True, exist_ok=True)
    json.dump([{"id": p[0], "stem": p[1], "analysis": p[2]} for p in plan],
              open(args.snapshot, "w"), ensure_ascii=False)
    for qid, _s, _a, ns, na, _rem in plan:
        conn.execute("UPDATE questions SET stem=?, analysis=? WHERE id=?", (ns, na, qid))
    conn.commit()
    print("已写库；快照:", args.snapshot)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
