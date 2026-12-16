"""scripts/strip_nonquestion_blocks.py —— 按**块**去掉非题目区的文本（根因修复的落地面）。

为什么要有它（2026-12-16 第 4 轮外审实测，一手证据）：

  · `segment_hybrid.py` 拼 `stem`/`solution` 时是
    `"".join(by_gid[g]["text"] for g in gids)` —— **没有过滤 `NON_QUESTION_TYPES`**，
    于是 MinerU 的 `header` / `footer` / `page_number` 文本被**原样缝进了题干/解答**；
  · 实测：676 题引用的块里 **header 593 + page_number 305 + footer 201 = 1099 块**，
    其中**合法数学正文 0 块**：全部 12 处 VLM 英文句 100% 是 `footer`（y0∈[.944,.953]）、
    8 处单字乱码 100% 是 `footer`、593 块 `header` 全部 y0<0.085；
  · 上一轮在**扁平字符串**上打正则（clean_ocr_junk.py）只是补丁：`options` 列没洗到
    （s0442 选项 A 还留着 `240□□第五章…`）、`s0571` 的 358 字「下一节知识要点」被误当成解法保下来。

所以这里按**块**来删 —— 判据不靠字符串猜，靠 `provenance.blocks` 的块类型：

  · `header` / `footer` / `doc_title` / `page_footnote` / `index`：**整段文本删**
    （去重后按长度倒序，长的先删）；
  · `page_number`：**只在接缝上删** —— 用相邻块的尾/头各 10 字做锚，
    `prev_tail + 页码 + next_head → prev_tail + next_head`。
    这一步是必须的：页码是 1-4 位纯数字，全局删 `151` / `91` / `275` 会把数学里的数字删掉。

用法：
    python3 scripts/strip_nonquestion_blocks.py                  # 只看（只读打开）
    python3 scripts/strip_nonquestion_blocks.py --apply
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

__all__ = ["strip_fields", "NON_QUESTION_TYPES"]

ANCHOR = 10          # 接缝锚定用相邻块文本的多少字

#: 「下一节的标题」块（`paragraph_title`）—— 落到这里说明**后面的块已经不属于本题**。
#: ⚠️ 不能写成「所有 paragraph_title」：MinerU 会把 7 个 `【N.M】`/`解`/`(2)` 开头的东西
#: 也标成 paragraph_title（实测 s0124/s0296/s0666），那是本题正文。
HEADING = re.compile(r"^\s*(§|知识要点|基本题型|综合提高|题型\s*\d+\s*[:：])")


def _loose(s: str) -> str:
    """把锚串变成**空白不敏感**的正则：OCR 会在 `<  3.` 里留两个空格，库里是 `< 3.`。"""
    import re
    return "".join(re.escape(ch) + r"\s*" for ch in s if not ch.isspace())


def _blocks_of(blocks: list[dict], gids: list[int]) -> list[dict]:
    return [blocks[g] for g in gids if 0 <= g < len(blocks)]


def _neighbour_text(qblocks: list[dict], i: int, direction: int, need: int = 16) -> str:
    """往 direction 方向收正文块（跳过非题目区）的文本，凑够 need 字为止。"""
    out, j = "", i + direction
    while 0 <= j < len(qblocks) and len(out) < need:
        b = qblocks[j]
        if b["type"] not in NON_QUESTION_TYPES:
            t = (b.get("text") or "").strip()
            out = (t + out) if direction < 0 else (out + t)
        j += direction
    return out


def _nq_texts(qblocks: list[dict]) -> list[str]:
    return [(b.get("text") or "").strip() for b in qblocks if b["type"] in NON_QUESTION_TYPES]


def strip_fields(fields: dict[str, str], qblocks: list[dict]) -> tuple[dict[str, str], list[str]]:
    """→ (清洗后的 fields, [删掉的片段…])。只在文本里**真的找到**才删，**迭代到不再变**。

    两档判据（都是 2026-12-16 干跑实测逼出来的）：
      · **长文本（≥8 字）**：整段删 —— 页眉 `第五章 矩阵的特征值与特征向量 §1. …`、
        VLM 英文句这类，字符串够独特，不会撞上数学正文；
      · **短文本 / 页码（<8 字）**：**只在接缝上删** —— 相邻**正文块**的尾/头各 ANCHOR 字做锚。
        不能全局删：`是`/`中`/`品` 这种单字页脚块全局替换会毁正文（干跑实测过）；
        锚点也必须取自**正文块** —— NQ 块文本在库里已经被删掉了，拿它当锚永远对不上。
    """
    removed: list[str] = []
    out = dict(fields)

    all_nq = _nq_texts(qblocks)
    longs = sorted({t for t in all_nq if len(t) >= 8 and t != "[NO TEXT]"}, key=len, reverse=True)
    shorts = [t for t in all_nq if t and len(t) < 8 and t != "[NO TEXT]"]

    for _round in range(4):
        before = dict(out)

        for t in longs:                         # 1) 长文本：全局删
            for k, v in out.items():
                if t in v:
                    out[k] = v.replace(t, "")
                    removed.append(t)

        for t in shorts:                        # 2) 短文本/页码：接缝删
            for i, b in enumerate(qblocks):
                if b["type"] not in NON_QUESTION_TYPES:
                    continue
                if (b.get("text") or "").strip() != t:
                    continue
                prev_text = _neighbour_text(qblocks, i, -1)
                next_text = _neighbour_text(qblocks, i, +1)
                prev_tail, next_head = prev_text[-ANCHOR:], next_text[:ANCHOR]
                if not (prev_tail or next_head):
                    continue
                pat, rep = prev_tail + t + next_head, prev_tail + next_head
                for k, v in out.items():
                    if pat in v:
                        out[k] = v.replace(pat, rep, 1)
                        removed.append(f"<{b['type']} {t!r}>")

        # 3) 同一段连续 NQ 块里的**短文本拼成一截**再试接缝（`347` + `名` 这种连着出现）
        i = 0
        while i < len(qblocks):
            if qblocks[i]["type"] not in NON_QUESTION_TYPES:
                i += 1
                continue
            j = i
            while j + 1 < len(qblocks) and qblocks[j + 1]["type"] in NON_QUESTION_TYPES:
                j += 1
            chunk = "".join((x.get("text") or "").strip() for x in qblocks[i:j + 1]
                            if len((x.get("text") or "").strip()) < 8)
            if chunk:
                prev_tail = _neighbour_text(qblocks, i, -1)[-ANCHOR:]
                next_head = _neighbour_text(qblocks, j, +1)[:ANCHOR]
                if prev_tail or next_head:
                    pat, rep = prev_tail + chunk + next_head, prev_tail + next_head
                    for k, v in out.items():
                        if pat in v:
                            out[k] = v.replace(pat, rep, 1)
                            removed.append(f"<chunk {chunk!r}>")
            i = j + 1

        # 4) 同一截再试一次**空白不敏感**的接缝（锚串的空格和库里的对不上时用）
        i = 0
        while i < len(qblocks):
            if qblocks[i]["type"] not in NON_QUESTION_TYPES:
                i += 1
                continue
            j = i
            while j + 1 < len(qblocks) and qblocks[j + 1]["type"] in NON_QUESTION_TYPES:
                j += 1
            chunk = "".join((x.get("text") or "").strip() for x in qblocks[i:j + 1]
                            if len((x.get("text") or "").strip()) < 8)
            if chunk:
                prev_tail = _neighbour_text(qblocks, i, -1)[-ANCHOR:]
                next_head = _neighbour_text(qblocks, j, +1)[:ANCHOR]
                if prev_tail and next_head:
                    import re as _re
                    rx = _re.compile("(" + _loose(prev_tail) + r")\s*" + _re.escape(chunk)
                                     + r"\s*(" + _loose(next_head) + ")")
                    for k, v in out.items():
                        m = rx.search(v)
                        if m:
                            out[k] = v[:m.start()] + m.group(1) + m.group(2) + v[m.end():]
                            removed.append(f"<loose {chunk!r}>")
            i = j + 1

        # 5) 收尾：chunk 挂在字段末尾（选项被切走之后没东西可当右锚）
        for k, v in list(out.items()):
            t = v.rstrip()
            for chunk in shorts + [c for c in ("".join(shorts),) if c]:
                # 只有「带数字（页码）或 □」的 chunk 才敢从尾巴上削 —— `是`/`中` 这类单字
                # 若当后缀削，会削掉正文结尾（干跑时 `是`/`中` 差点把 `故应填…` 的尾巴切了）
                if chunk and len(chunk) <= 8 and (any(c.isdigit() for c in chunk) or "□" in chunk) \
                        and t.endswith(chunk):
                    out[k] = t[: -len(chunk)].rstrip()
                    removed.append(f"<tail {chunk!r}>")

        if out == before:
            break
    return out, removed


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--book", default="jmdw-xiandai")
    ap.add_argument("--corpus", default="/home/myuser/文档/数学数据集")
    ap.add_argument("--db", default="/home/myuser/math-drill-dev/data/math-drill.db")
    ap.add_argument("--pages", type=int, default=None, help="只取前 N 页（默认整本）")
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()

    blocks, _src = load_blocks(Path(args.corpus).expanduser(), args.book, 0,
                              args.pages if args.pages is not None else 10 ** 6)
    if args.apply:
        conn = sqlite3.connect(args.db)
    else:
        conn = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)   # 只读：dry-run 不许碰库
    conn.row_factory = sqlite3.Row

    rows = conn.execute(
        "SELECT q.id, q.stem, q.analysis, q.options, p.blocks"
        " FROM questions q JOIN question_provenance p ON p.qid = q.id WHERE p.bank = ?",
        (args.book,)).fetchall()

    plan = []
    for r in rows:
        gids = json.loads(r["blocks"] or "[]")
        qb = _blocks_of(blocks, gids)
        fields = {"stem": r["stem"] or "", "analysis": r["analysis"] or ""}
        opts = json.loads(r["options"]) if r["options"] else None
        if opts:
            for o in opts:
                fields[f"opt{o['k']}"] = o["t"]
        new, removed = strip_fields(fields, qb)
        # 6) 「下一节标题」起头的块 ⇒ 它后面的块不属于本题，从 analysis 里截掉
        for k, b in enumerate(qb):
            if b["type"] == "paragraph_title" and HEADING.match(b.get("text") or ""):
                t = (b.get("text") or "").strip()
                idx = (new.get("analysis") or "").find(t)
                if idx >= 0 and len(new["analysis"]) - idx > len(t):
                    removed.append(f"<尾段 {t[:24]!r}>")
                    new["analysis"] = new["analysis"][:idx].rstrip()
                break
        if removed:
            plan.append((r["id"], removed, new, opts))

    print(f"命中 {len(plan)} 题 / 删 {sum(len(p[1]) for p in plan)} 处")
    for qid, removed, _new, _opts in plan:
        print(f"  {qid[-5:]:6s} 删 {removed[:4]}")

    if not args.apply:
        print("（未加 --apply，什么都没写）")
        return 0

    for qid, _removed, new, opts in plan:
        new_opts = None
        if opts:
            new_opts = json.dumps([{"k": o["k"], "t": new[f"opt{o['k']}"]} for o in opts],
                                  ensure_ascii=False)
        conn.execute("UPDATE questions SET stem=?, analysis=?, options=? WHERE id=?",
                     (new["stem"].rstrip(), new["analysis"].rstrip(), new_opts, qid))
    conn.commit()
    print("已写库")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
