"""scripts/normalize_array_specs.py —— `\\begin{array}{…}` **列数声明**补齐（机械、可回滚）。

背景（2026-12-16 外审第 7 轮实测）：
`recheck_practiceable.array_overflow()` 重写后在线代命中 **18 题**真超列（`{cccc}` 里放 5 格、
`{cc}` 放 3 列对角阵……），但这个闸**没对 627 练习池重跑生效** ⇒ 16 题仍在 `agent_rated`。
逐条看下来全是 **OCR 写法问题**：矩阵的行里多出一个 `&`（或 spec 少写一列），
内容本身没坏（KaTeX 也不报错——所以渲染探针看不见）。

修法（**只改列声明，不动内容**）：
  `\\begin{array}{cc}` 命中 3 列 ⇒ 改成 `\\begin{array}{ccc}`；
  简单 spec（`[clr | 空格]`）按"最后一列的字母"补齐到实际列数；
  复杂 spec（`p{}` / `*{k}{c}` / `@{}`…）**跳过并报告**（不猜）。

用法：
    python3 scripts/normalize_array_specs.py                 # 只读干跑
    python3 scripts/normalize_array_specs.py --apply
"""
from __future__ import annotations

import argparse
import re
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import recheck_practiceable as R  # noqa: E402

FIELDS = ("stem", "analysis")
SIMPLE_SPEC = re.compile(r"^[\sclr:|]*$")


def _rows_cols(body: str) -> int:
    """masked body 里的最大列数（`\\&` 不算分隔）。"""
    masked = R._mask_environments(body).replace("\\&", " ")
    best = 0
    for row in re.split(r"\\\\", masked):
        best = max(best, row.count("&") + 1)
    return best


def _extend_spec(spec: str, need: int, have: int) -> str | None:
    """简单 spec 补齐到 need 列；不简单（含 `p{}` / `*` / `@{}` / `!{}`）返回 None。

    KaTeX 的 array 还认 `:`（虚线竖线，`{ccc:cc}` 就是 5 列）—— 它**不算列**但**是合法修饰符**，
    所以也在简单 spec 里（实测线代 s0140 就是这个写法）。
    """
    if not SIMPLE_SPEC.match(spec):
        return None
    letters = [ch for ch in spec if ch in "clr"]
    if not letters:
        return None
    fill = letters[-1]
    missing = need - have
    if missing <= 0:
        return spec
    return spec + fill * missing


def fix_text(text: str) -> tuple[str, list[tuple[str, str]]]:
    """把文本里所有「列声明 < 实际列」的 array 补齐。返回 (新文本, [(旧spec, 新spec)])。"""
    out = text
    changes: list[tuple[str, str]] = []
    pos = 0
    while True:
        m = R.ARRAY_BEGIN.search(out, pos)
        if not m:
            break
        brace = m.end() - 1
        spec_end = R._skip_group(out, brace)
        spec = out[brace + 1:spec_end - 1]
        have = R._spec_cols(spec)
        # 找配对的 \end{array}（深度感知）
        p, depth = spec_end, 1
        end = -1
        while p < len(out):
            b = out.find("\\begin{array}", p)
            e = out.find("\\end{array}", p)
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
        if end < 0 or have == 0:
            pos = spec_end
            continue
        need = _rows_cols(out[spec_end:end])
        if need <= have:
            pos = end + len("\\end{array}")
            continue
        new_spec = _extend_spec(spec, need, have)
        if new_spec is None:
            print(f"    ! 复杂 spec 跳过: {spec!r} (需 {need} 列)", file=sys.stderr)
            pos = end + len("\\end{array}")
            continue
        out = out[:brace + 1] + new_spec + out[spec_end - 1:]
        changes.append((spec, new_spec))
        pos = brace + 1 + len(new_spec) + 1
    return out, changes


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default="data/math-drill.db")
    ap.add_argument("--bank", default=None)
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()

    mode = "" if args.apply else "?mode=ro"
    con = sqlite3.connect(f"file:{args.db}{mode}", uri=True)
    sql = "select id, stem, analysis from questions"
    where, params = [], []
    if args.bank:
        where.append("id like ?")
        params.append(args.bank + "%")
    if where:
        sql += " where " + " and ".join(where)
    rows = con.execute(sql, params).fetchall()

    hit = 0
    if args.apply:
        con.execute("begin")
    for qid, stem, ana in rows:
        for field, text in (("stem", stem), ("analysis", ana)):
            if not text or "\\begin{array}" not in text:
                continue
            new, changes = fix_text(text)
            if not changes:
                continue
            hit += 1
            print(f"{qid} [{field}] " + ", ".join(f"{a!r}->{b!r}" for a, b in changes))
            if args.apply:
                con.execute(f"update questions set {field}=? where id=?", (new, qid))
    if args.apply:
        con.commit()
    con.close()
    print(f"\n{'已应用' if args.apply else '干跑'}: {hit} 个字段")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
