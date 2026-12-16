"""tests/test_corpus_mechanics.py —— 语料机械化三步（分轨 / 复核 / 清洗）的**字符串级**回归。

这些用例都来自 2026-12-16 第 2 轮外审的端到端实测（每一条都对应一个真的写坏过库的 bug）：

  · `r(A)` / `秩(A)` 里的 `(A)` 被当成选项起点 ⇒ 题干被拦腰切断（7 题）；
  · 「不能选(A)…故应选(C)」 取到最左匹配 ⇒ 标准答案写成 A（`s0400`）；
  · `\\{` 被 `count('{')` 数成未闭合 ⇒ 62/80 条 unverified 是被自己的判据误杀；
  · 重复题干按 `blocks` 去重 ⇒ `s0622/s0623` 漏检（两题题干一字不差）。
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from scripts.recheck_practiceable import array_overflow, balanced, structurally_complete  # noqa: E402
from scripts.strip_title_fragments import clean_text, merge_spans  # noqa: E402
from scripts.split_question_types import (  # noqa: E402
    answer_letter,
    find_option_block,
    split_choice,
)


class TestOptionBlock(unittest.TestCase):
    def test_rank_notation_is_not_an_option_start(self) -> None:
        """`r(A) = r < m < n ，则 ____ 成立.(A) …` —— 选项起点是 `成立.` 之后的那个。"""
        stem = ("【4.7】设 A 为  m \\times n  矩阵， r(A) = r < m < n ，则 ____ 成立."
                "(A) A 的所有 r 阶子式都不为0 (B) B (C) C (D) D")
        found = find_option_block(stem)
        self.assertIsNotNone(found)
        head, opts = found
        self.assertTrue(head.endswith("成立."), head)
        self.assertEqual(opts, ["A 的所有 r 阶子式都不为0", "B", "C", "D"])

    def test_zh_rank_notation_is_not_an_option_start(self) -> None:
        """`秩 (A) \\geqslant 秩 (B)` 里的 `(A)` 同样不是选项起点。"""
        stem = "设有 Ax=0 与 Bx=0，则秩 (A) \\geqslant 秩 (B).以上命题中正确的是____。(A)①② (B)①③ (C)②④ (D)③④"
        head, opts = find_option_block(stem)
        self.assertTrue(head.endswith("正确的是____。"), head)
        self.assertEqual(opts[0], "①②")

    def test_empty_options_are_not_a_choice(self) -> None:
        """`(A)(B)(C)(D)` 全是图（选项文本为空）⇒ 不是文本四选一。"""
        self.assertIsNone(find_option_block("三张平面的位置关系为____.(A)(B)(C)(D)"))


class TestAnswerLetter(unittest.TestCase):
    def test_negated_choices_do_not_win(self) -> None:
        """`s0400` 的原句：最左匹配会撞上「不能选(A)」。"""
        an = ("因为 \\alpha_{1}, \\alpha_{2} 可能是零解向量，不能成为基础解系，"
              "所以不能选(A)，(B)，(D).故应选(C).")
        self.assertEqual(answer_letter(an), "C")

    def test_negated_only_is_no_answer(self) -> None:
        """解析里只有「故不选(X)」这种否定句 ⇒ 拿不到答案（宁可不判）。"""
        self.assertIsNone(answer_letter("(A) 不对，故不选(A).(B) 也不对，故不选(B)."))

    def test_conclusion_sentence_beats_earlier_mentions(self) -> None:
        an = "故选 (B)，事实上 (\\lambda E - A)x = 0 的零解不是 A 的特征向量.故应选(B)."
        self.assertEqual(answer_letter(an), "B")


class TestSplitChoice(unittest.TestCase):
    def test_no_letter_means_no_split(self) -> None:
        """抄不到字母 ⇒ **不切**（切了用户无论选什么都会被判错）。"""
        stem = "设 A 为 n 阶方阵，则 ____。(A) 甲 (B) 乙 (C) 丙 (D) 丁"
        self.assertIsNone(split_choice(stem, "解 略。"))

    def test_letter_means_choice(self) -> None:
        stem = "设 A 为 n 阶方阵，则 ____。(A) 甲 (B) 乙 (C) 丙 (D) 丁"
        out = split_choice(stem, "解 由定义即得，故应选(C).")
        self.assertIsNotNone(out)
        head, opts, letter = out
        self.assertEqual(letter, "C")
        self.assertEqual([o["k"] for o in opts], ["A", "B", "C", "D"])
        self.assertTrue(head.endswith("则 ____。"))


class TestBalanced(unittest.TestCase):
    def test_escaped_braces_do_not_count(self) -> None:
        """`\\left\\{ … \\right.` 里的 `\\{` 是字面花括号，不该算进配平。"""
        t = "\\left\\{ \\begin{array}{l} x = 1 \\end{array} \\right."
        self.assertTrue(balanced(t))

    def test_unbalanced_is_caught(self) -> None:
        self.assertFalse(balanced("{ a"))          # 少了右花括号
        self.assertFalse(balanced("x}"))           # 多了右花括号

    def test_escaped_backslash_eats_two_chars(self) -> None:
        """`\\\\{` 里的 `{` 是**真**花括号（`\\\\` 是矩阵换行，先被吃掉）⇒ 要算进配平。"""
        self.assertTrue(balanced("a \\\\{ b }"))       # 有闭合 ⇒ 平
        self.assertFalse(balanced("a \\\\{ b"))        # `{` 开了没闭 ⇒ 不平

    def test_choice_options_count_toward_length(self) -> None:
        """choice 的 `stem` 已被切掉选项 ⇒ 长度要把 `options` 一起算（`s0442`）。"""
        short = "【1.15】下列结论正确的是____。"      # 19 字，单看会被判太短
        opts = "若 $\\alpha_{1}$ 与 $\\alpha_{2}$ 是 $\\lambda_{0}$ 的特征向量"
        self.assertFalse(structurally_complete(short))
        self.assertTrue(structurally_complete(short, opts))


class TestArrayOverflow(unittest.TestCase):
    """`array` 声明 n 列、某行却有 > n 个 `&`（「超列」）—— 2026-12-16 第 6 轮外审的 3 个 bug。"""

    def test_nested_array_is_not_a_false_positive(self) -> None:
        """外层 `{r l}` 里套 4 列的 `{c c c c}`：内层 `&` 不算外层的（旧实现误报 88 处）。"""
        t = ("\\begin{array}{r l} a & b \\\\ "
             "\\begin{array}{c c c c} 1&2&3&4\\\\5&6&7&8 \\end{array} \\end{array}")
        self.assertFalse(array_overflow(t))

    def test_pipe_in_spec_is_not_a_column(self) -> None:
        """`{cc|c}` 是 3 列不是 4 列（`|` 是竖线，不是列）。"""
        self.assertFalse(array_overflow("\\begin{array}{cc|c} a & b & c \\\\ d & e & f \\end{array}"))

    def test_real_overflow_is_caught(self) -> None:
        """`{cccc}` 却写了 5 个格子 ⇒ 超列。"""
        self.assertTrue(array_overflow("\\begin{array}{cccc} a & b & c & d & e \\\\ f & g & h & i \\end{array}"))

    def test_star_spec_expands(self) -> None:
        """`*{4}{c}` 等价 4 列：写 5 个格子要判超列。"""
        self.assertTrue(array_overflow("\\begin{array}{*{4}{c}} a & b & c & d & e \\end{array}"))


class TestTitleFragmentSpans(unittest.TestCase):
    """`strip_title_fragments` 的区间去重：同一片段被两只同义页眉各命中一次时不许连删两刀。"""

    def test_duplicate_spans_are_merged(self) -> None:
        self.assertEqual(merge_spans([(10, 21), (10, 21)]), [[10, 21]])
        self.assertEqual(merge_spans([(0, 5), (3, 9)]), [[0, 9]])

    def test_duplicate_hits_delete_once(self) -> None:
        """2026-12-16 第 6 轮外审：s0577 被重复 span 连删两刀，吃掉后面 11 字合法正文。"""
        text = "替换.二次型的标准形和规范形解法二 二次型的矩阵为:\mathbf{A}="
        s = text.index("二次型的标准形和规范形")
        e = s + len("二次型的标准形和规范形")
        hits = [("analysis", s, e, "二次型的标准形和规范形"), ("analysis", s, e, "二次型的标准形和规范形")]
        out, removed = clean_text(text, hits, "analysis")
        self.assertEqual(out, "替换.解法二 二次型的矩阵为:\mathbf{A}=")
        self.assertEqual(removed, ["二次型的标准形和规范形"])


if __name__ == "__main__":
    unittest.main()


class TestRound7Gates(unittest.TestCase):
    """第 7 轮外审（2026-12-16）抓到的三处 L2 缺口。"""

    def test_env_balanced_catches_unbalanced_begin_end(self) -> None:
        from scripts.recheck_practiceable import env_balanced
        self.assertTrue(env_balanced(r"\begin{array}{cc} 1 & 2 \end{array}"))
        self.assertFalse(env_balanced(r"\begin{array}{cc} 1 & 2"))          # 缺 \end
        self.assertFalse(env_balanced(r"\begin{array}{cc} \end{cases}"))    # 名字不配对
        self.assertTrue(env_balanced(r"\begin{cases}\begin{array}{c}\end{array}\end{cases}"))

    def test_option_mark_variants(self) -> None:
        """`(\\mathrm{A})` / `（A）` / `(Å)` / 全角括号 都要能切。"""
        for stem in [
            "设 f(x) = 2. (A) 1 (B) 2 (C) 3 (D) 4",
            "设 f(x) = 2. （A）1 （B）2 （C）3 （D）4",
            r"设 f(x) = 2. (\mathrm{A}) 1 (\mathrm{B}) 2 (\mathrm{C}) 3 (\mathrm{D}) 4",
            "设 f(x) = 2. (Å) 1 (B) 2 (C) 3 (D) 4",
        ]:
            found = find_option_block(stem)
            self.assertIsNotNone(found, stem)
            self.assertEqual(found[1], ["1", "2", "3", "4"], stem)

    def test_proof_by_analysis_lead(self) -> None:
        from scripts.split_question_types import is_proof
        self.assertTrue(is_proof("设 A 可逆，则 A^T 可逆.", "证 由 A 可逆知…"))
        self.assertFalse(is_proof("求极限.", "解 由洛必达…"))

    def test_backfill_profiles_per_book(self) -> None:
        from scripts.backfill_structure import BOOK_PROFILES, walk_sections
        blocks = [
            {"type": "paragraph_title", "text": "习题4-1"},
            {"type": "text", "text": "题干"},
            {"type": "paragraph_title", "text": "习题5-2"},
            {"type": "text", "text": "题干2"},
        ]
        path = walk_sections(blocks, BOOK_PROFILES["tongji-quanjie-1"])
        self.assertEqual(path[0][0], "第四章")      # 没有章标题 ⇒ 由 习题4-1 的 4 推出
        self.assertEqual(path[2][0], "第五章")
        self.assertEqual(path[0][1], "习题4-1")
