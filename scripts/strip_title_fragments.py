"""scripts/strip_title_fragments.py —— 去掉「**裸节标题残片**」（第 5 轮外审的 6 处 → 实测 43 处）。

## 问题（一手证据）

`strip_nonquestion_blocks.py` 按**整块文本**删 header/footer/…，但 OCR 把同一条页眉写成了
**十几种变体**（`第五章 矩阵的特征值与特征向量 §2. 矩阵的相似对角化` / `第六章 二次型  \\n§1. …`
/ `第五章 …§3.实对称…`），上一轮只删掉了整串对得上的那些。剩下的变体在 `clean_ocr_junk`
把「章名 + §N.」这一段削掉之后，**裸节名**（`矩阵的相似对角化`）就留在正文里了：

    `… = \\boldsymbol {0},矩阵的相似对角化则对任意实数 a, …`     ← s0465 题干
    `… 正交单位化 … 二次型的标准形和规范形将 \\xi_1,…`              ← s0575 解析
    `… a_{ij} =实对称矩阵的正交相似对角化-A_{ij}`                   ← s0523 题干

## 判据（**块**给证据，文本只当落点）

1. 取本题的 `question_provenance.blocks`，把**非题目区块**（header/doc_title/page_footnote…）
   的文本当「标题池」；
2. 在标题池里找**最长子串**（≥4 字）**同时出现在 stem/analysis 里**；
3. 但**排除**「也出现在本题正文块（题目区）里」的串 —— 那样它可能是题目自己的一句数学话
   （`齐次线性方程组`、`矩阵的秩` 都是常用词，**不能见字就删**）；
4. **只删接缝上的那一次出现**（前一个字符或后一个字符不是空格）—— 标题残片是被 OCR
   塞进句子里的（`…,矩阵的相似对角化则…`），正文里的正常用法两侧有空格；
5. 删完若左边紧贴着一串数字（页码 `283精选精解`）**一并删掉**。

用法：
    python3 scripts/strip_title_fragments.py            # 干跑（只读打开）
    python3 scripts/strip_title_fragments.py --apply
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

from scripts.segment_hybrid import NON_QUESTION_TYPES, load_blocks  # noqa: E402

__all__ = ["find_hits", "clean_text", "MIN_LEN"]

MIN_LEN = 4
#: 标题块至少要含几个汉字 —— 2026-12-16 实测：高数有 VLM 英文幻觉块
#: （`Theorem 1.2. (A) Let \mathcal{F}(x) …` / `The image contains no discernible text…`）
#: 当标题池用 ⇒ 拿 `(x) ` / `text` 这种 4~5 字符碎片当「标题残片」删，
#: 把数学公式切成 `F^{\prime= \pi`（q170/q493 两处，`strip_title_fragments` 的锅）。
_CJK = re.compile(r"[\u4e00-\u9fff]")
#: 标题块的**长度上限**：真标题 < 100 字。2026-12-16 实测 `jmdw-gailv` 有一块上万字符的
#: VLM 复读（`(1) 证明: \( \mathrm{H}_{2} + \mathrm{O}_{2} + …` 复了几千遍）——
#: `_longest_in` 是 O(L²)，遇到它直接卡死（干跑跑了 60s 不出）。超上限的直接当不了标题。
MAX_TITLE = 200


def _longest_in(title: str, text: str, exclude: str) -> str:
    """title 的**最长子串**（≥MIN_LEN）出现在 text 里、但**不在** exclude 里。"""
    best = ""
    for i in range(len(title)):
        for j in range(i + MIN_LEN, len(title) + 1):
            s = title[i:j]
            if len(s) <= len(best):
                continue
            if s in text and s not in exclude:
                best = s
    return best


def find_hits(blocks: list[dict], gids: list[int], fields: dict[str, str]) -> list[tuple]:
    """→ [(field, start, end, 片段)]，**只收接缝上的出现**。"""
    qtext = "".join(
        (blocks[g].get("text") or "")
        for g in gids
        if blocks[g]["type"] not in NON_QUESTION_TYPES
    )
    out: list[tuple] = []
    for g in gids:
        b = blocks[g]
        if b["type"] not in NON_QUESTION_TYPES:
            continue
        title = (b.get("text") or "").strip()
        if len(title) < MIN_LEN or len(title) > MAX_TITLE:
            continue
        if len(_CJK.findall(title)) < 3:      # 纯英文/数字的块不是标题（VLM 幻觉、页码）
            continue
        for field, txt in fields.items():
            if not txt:
                continue
            frag = _longest_in(title, txt, qtext)
            if not frag:
                continue
            at = txt.find(frag)
            while at >= 0:
                before = txt[at - 1] if at > 0 else ""
                after = txt[at + len(frag)] if at + len(frag) < len(txt) else ""
                if before != " " or after != " ":
                    out.append((field, at, at + len(frag), frag))
                at = txt.find(frag, at + 1)
    return out


def merge_spans(spans: list[tuple[int, int]]) -> list[list[int]]:
    """按区间**去重 + 合并重叠**（返回升序的 [start, end] 列表）。

    为什么必须合并（2026-12-16 第 6 轮外审实测）：`s0577` 的 provenance 里有**两块同义页眉**
    （gid 7490 / 7528 都写着 `第六章 二次型 \n§1. 二次型的标准形和规范形`）⇒ `find_hits()`
    给同一个 `(field, s, e)` 产出**两条**；不合并就同一偏移连切两刀 —— 第一刀删掉 11 字的标题残片，
    第二刀把紧跟其后的 11 字**合法解析**（`解法二 二次型的矩阵为`）吃掉。
    """
    out: list[list[int]] = []
    for s, e in sorted(set(spans)):
        if out and s <= out[-1][1]:
            out[-1][1] = max(out[-1][1], e)
        else:
            out.append([s, e])
    return out


def clean_text(text: str, hits: list[tuple], field: str) -> tuple[str, list[str]]:
    """按 hits 删；**顺带删掉紧贴左边的页码数字**。→ (新文本, 删掉的东西)"""
    removed: list[str] = []
    spans = merge_spans([(s, e) for (fld, s, e, _f) in hits if fld == field])
    for s, e in reversed(spans):
        frag = text[s:e]
        # 片段开头若是标点（`.` / `:` / `,` …）—— 那是句读，**留下**（删了句子就没断句了）
        while frag and frag[0] in ".:：,，、；;":
            s += 1
            frag = frag[1:]
        if not frag:
            continue
        # 左边紧贴的**页码数字**（`283精选精解`）→ 一起删。
        # ⚠️ 必须 ≥2 位：单数字是数学里的 `\neq 0.`，一位也不能吃（干跑抓到 s0238）。
        k = s
        while k > 0 and text[k - 1].isdigit():
            k -= 1
        if s - k >= 2:
            removed.append(text[k:e])
            s = k
        else:
            removed.append(frag)
        text = text[:s] + text[e:]
    return text, removed


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--book", default="jmdw-xiandai")
    ap.add_argument("--corpus", default="/home/myuser/文档/数学数据集")
    ap.add_argument("--db", default="/home/myuser/math-drill-dev/data/math-drill.db")
    ap.add_argument("--pages", type=int, default=None, help="只取前 N 页（默认整本）")
    ap.add_argument("--apply", action="store_true")
    a = ap.parse_args()

    conn = sqlite3.connect(
        f"file:{a.db}?mode=ro" if not a.apply else a.db, uri=not a.apply
    )
    blocks, _ = load_blocks(Path(a.corpus), a.book, 0, a.pages if a.pages is not None else 10 ** 6)
    rows = conn.execute(
        "SELECT q.id, q.stem, q.analysis, q.options, p.blocks"
        "  FROM questions q JOIN question_provenance p ON p.qid = q.id"
        " WHERE p.bank = ?",
        (a.book,),
    ).fetchall()

    todo = []
    for qid, stem, ana, opts, bl in rows:
        gids = json.loads(bl or "[]")
        # ⚠️ 2026-12-16 外审第 7 轮：`options` 是 **JSON 字符串**，旧实现把它当纯文本切片
        #    ⇒ 一旦命中片段或紧邻数字碰到 JSON 结构，直接写坏 JSON。现在解析后**逐项**洗 `t`。
        opt_items = None
        if opts:
            try:
                opt_items = json.loads(opts)
            except json.JSONDecodeError:
                opt_items = None
        # ⚠️ options **不参与**清洗：选项是纯中文句子、两侧没有空格，`find_hits` 的「接缝」
        # 判据在这里没有区分力 —— 实测 s0442 的「…的全部特征向量，其中…」会被当残片删掉。
        # （旧实现更糟：把 `options` 的 JSON 字符串当纯文本切，一旦命中就写坏 JSON。）
        fields = {"stem": stem or "", "analysis": ana or ""}
        hits = find_hits(blocks, gids, fields)
        if not hits:
            continue
        new = {"options": opts or ""}
        removed: list[str] = []
        for f in ("stem", "analysis"):
            t, r = clean_text(fields[f], hits, f)
            new[f] = t
            removed += r
        todo.append((qid, new, removed))

    print(f"命中 {len(todo)} 题 / 删除 {sum(len(x[2]) for x in todo)} 处")
    for qid, new, removed in todo[:50]:
        print(" ", qid.split(".")[-1], [x[:28] for x in removed])

    if not a.apply:
        print("（干跑，未写库）")
        return 0

    for qid, new, _ in todo:
        conn.execute(
            "UPDATE questions SET stem=?, analysis=?, options=? WHERE id=?",
            (new["stem"], new["analysis"], new["options"], qid),
        )
    conn.commit()
    print(f"已写库：{len(todo)} 题")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
