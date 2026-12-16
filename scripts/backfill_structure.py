"""scripts/backfill_structure.py —— 给语料题补上**章 / 节 / 题型**（schema v9 的 5 个旁表列）。

做法：按 `load_blocks()` 的 gid 顺序走一遍块流，维护 (章, 节, 题型) 栈，
每道题取其**第一个 block 的 gid** 所处的栈值 —— 纯机械、可复算、零模型。

⚠️ 2026-12-16 第 7 轮外审：原实现**只认吉米多维奇（线代）那一套标题文法**
（`第X章` / `§` / `题型N`），迁其余 8 本会破：
  · 同济教材是 `第X章` + `第X节` + `习题N-M`；同济全解只有 `习题N-M`（第 1–3 章连章题都没有）
  · 浙大教材是 `第X章` + `§ N …`；浙大全解只有 `第X章`
  · `--pages` 默认 364 ⇒ 高数(501) / 同济教材(441) / 浙大教材(426) 页的书**被截掉 616 题**
⇒ 现在改成 **per-book Profile**（`BOOK_PROFILES`），且 `--pages` 默认 **None = 整本**。

用法：
    python3 scripts/backfill_structure.py --book jmdw-xiandai            # 只看
    python3 scripts/backfill_structure.py --book jmdw-xiandai --apply    # 写库
    python3 scripts/backfill_structure.py --book zheda-quanjie --apply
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

from scripts.segment_hybrid import load_blocks  # noqa: E402

__all__ = ["walk_sections", "BOOK_PROFILES", "chapter_of", "CHAPTER_RE", "SECTION_RE", "TOPIC_RE"]

CHAPTER_RE = re.compile(r"^第[一二三四五六七八九十]+章")
SECTION_RE = re.compile(r"^§")
TOPIC_RE = re.compile(r"^(题型\s*\d|基本题型|综合提高)")

#: 吉米多维奇三本（线代/高数/概率）的标题文法
_JMDW = {
    "chapter": CHAPTER_RE,
    "section": SECTION_RE,
    "topic": TOPIC_RE,
}

#: `习题N-M` 这种写法（同济全解/教材的节标题）—— 顺便能从 N 推出章号
EXERCISE_RE = re.compile(r"^习题\s*(\d+)\s*[-–]\s*(\d+)")
_CN = "零一二三四五六七八九十"
_CHAPTER_NUM_RE = re.compile(r"^第([一二三四五六七八九十]+)章")
_CN_DIGIT = {c: i for i, c in enumerate("零一二三四五六七八九")}


def chapter_number(text: str) -> int | None:
    """`第四章 不定积分` → 4；不是章标题 → None。"""
    m = _CHAPTER_NUM_RE.match(text or "")
    if not m:
        return None
    s = m.group(1)
    if s == "十":
        return 10
    if s.startswith("十"):
        return 10 + _CN_DIGIT.get(s[1], 0)
    if len(s) == 1:
        return _CN_DIGIT.get(s, None)
    if s.endswith("十"):
        return _CN_DIGIT.get(s[0], 0) * 10
    return _CN_DIGIT.get(s[0], 0) * 10 + _CN_DIGIT.get(s[-1], 0)


def chapter_of(n: int) -> str:
    """`n` → 「第N章」（`习题8-1` 里的 8 推出 `第八章`）。只处理 1–99。"""
    if n <= 10:
        s = _CN[n]
    elif n < 20:
        s = "十" + _CN[n - 10]
    else:
        s = _CN[n // 10] + "十" + (_CN[n % 10] if n % 10 else "")
    return f"第{s}章"


#: 每本书的标题文法（`chapter`/`section`/`topic` 三个正则；`chapter_from_exercise` 表示
#: 「章标题缺了就按 `习题N-M` 的 N 补章号」—— 同济全解上册第 1–3 章、下册全部）
BOOK_PROFILES: dict[str, dict] = {
    "jmdw-xiandai": _JMDW,
    "jmdw-gaoshu": _JMDW,
    "jmdw-gailv": _JMDW,
    "tongji-jiaocai-1": {
        "chapter": CHAPTER_RE,
        "section": re.compile(r"^第[一二三四五六七八九十]+节"),
        "topic": EXERCISE_RE,
    },
    "tongji-jiaocai-2": {
        "chapter": CHAPTER_RE,
        "section": re.compile(r"^第[一二三四五六七八九十]+节"),
        "topic": EXERCISE_RE,
    },
    "tongji-quanjie-1": {
        "chapter": CHAPTER_RE,
        "section": EXERCISE_RE,
        "topic": None,
        "chapter_from_exercise": True,
    },
    "tongji-quanjie-2": {
        "chapter": CHAPTER_RE,
        "section": EXERCISE_RE,
        "topic": None,
        "chapter_from_exercise": True,
    },
    "zheda-jiaocai": {
        "chapter": CHAPTER_RE,
        "section": re.compile(r"^§"),
        "topic": None,
    },
    "zheda-quanjie": {
        "chapter": CHAPTER_RE,
        "section": None,
        "topic": None,
    },
}


def walk_sections(
    blocks: list[dict], profile: dict | None = None
) -> list[tuple[str | None, str | None, str | None]]:
    """走一遍块流，返回**每个 gid** 对应的 (章, 节, 题型)。

    `profile` = `BOOK_PROFILES[book]`；缺省用吉米多维奇那套（向后兼容）。
    只在标题块上改栈；`chapter_from_exercise` 时，`习题N-M` 会同时**补章号**（如果章还没定）。
    """
    p = profile or _JMDW
    chapter_re = p.get("chapter")
    section_re = p.get("section")
    topic_re = p.get("topic")
    from_ex = p.get("chapter_from_exercise")

    out: list[tuple[str | None, str | None, str | None]] = []
    chapter: str | None = None
    section: str | None = None
    topic: str | None = None
    # 章号 → 书上的章标题（`第四章 不定积分`）。`chapter_from_exercise` 的书靠它
    # 把 `习题5-1` 的 5 对回「第五章 定积分」而不是造一个「第五章」。
    titles: dict[int, str] = {}
    for b in blocks:
        if b["type"] in ("doc_title", "paragraph_title"):
            t = (b.get("text") or "").strip().replace("\n", " ")
            if chapter_re is not None and chapter_re.search(t):
                chapter, section, topic = t, None, None
                n = chapter_number(t)
                if n is not None:
                    titles[n] = t
            elif section_re is not None and section_re.search(t):
                section = t
                topic = None
                if from_ex:
                    m = EXERCISE_RE.match(t)
                    if m:
                        n = int(m.group(1))
                        chapter = titles.get(n) or chapter_of(n)
            elif topic_re is not None and topic_re.search(t):
                topic = t
        out.append((chapter, section, topic))
    return out


def number_label_of(stem: str | None) -> str | None:
    """书上题号原文（`【1.1】`）—— 它**不唯一**（每章重算），只能当标签不能当主键。"""
    m = re.search(r"【\s*\d+\s*\.\s*\d+\s*】", stem or "")
    return m.group(0).replace(" ", "") if m else None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--book", default="jmdw-xiandai")
    ap.add_argument("--corpus", default="/home/myuser/文档/数学数据集")
    ap.add_argument("--db", default="/home/myuser/math-drill-dev/data/math-drill.db")
    ap.add_argument("--pages", type=int, default=None, help="只取前 N 页（默认整本）")
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()

    profile = BOOK_PROFILES.get(args.book)
    if profile is None:
        print(f"没有这本书的标题文法: {args.book}（先往 BOOK_PROFILES 里加）", file=sys.stderr)
        return 2

    hi = args.pages if args.pages is not None else 10 ** 6
    blocks, src = load_blocks(Path(args.corpus).expanduser(), args.book, 0, hi)
    path = walk_sections(blocks, profile)

    if args.apply:
        from core.store import Store          # 写库才需要 schema 迁移（幂等）
        store = Store(Path(args.db).parent, db_name=Path(args.db).name)
        conn = store.conn
        conn.row_factory = sqlite3.Row
    else:
        # 只读：**不加 --apply 不许碰库**（外审实测：旧写法连 dry-run 都把库迁到了 v9）
        conn = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT qid, blocks FROM question_provenance WHERE bank = ?", (args.book,)
    ).fetchall()

    todo = []
    skipped = 0
    for r in rows:
        gids = json.loads(r["blocks"] or "[]")
        if not gids or max(gids) >= len(path):
            skipped += 1
            continue
        ch, sec, top = path[gids[0]]
        todo.append((ch, sec, top, r["qid"]))

    covered = sum(1 for ch, sec, top, _ in todo if ch)
    print(f"{args.book}: {len(todo)} 题, 章命中 {covered}（越界跳过 {skipped}）")
    from collections import Counter

    print("章分布:", Counter(c for c, _, _, _ in todo if c).most_common(5))
    print("节命中:", sum(1 for _, s, _, _ in todo if s), "| 题型命中:", sum(1 for _, _, t, _ in todo if t))

    if not args.apply:
        print("（未加 --apply，什么都没写）")
        return 0

    for ch, sec, top, qid in todo:
        conn.execute(
            "UPDATE question_provenance SET chapter=?, section=?, topic=? WHERE qid=?",
            (ch, sec, top, qid),
        )
    # 题号标签（从题面取）
    for qid, stem in conn.execute(
        "SELECT qid, stem FROM questions JOIN question_provenance ON questions.id = question_provenance.qid"
        " WHERE bank=?", (args.book,)
    ).fetchall():
        conn.execute(
            "UPDATE question_provenance SET number_label=? WHERE qid=?",
            (number_label_of(stem), qid),
        )
    conn.commit()
    print("已写库")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
