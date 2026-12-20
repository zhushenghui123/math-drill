"""tests/test_picker.py —— 选题器的六条性质（占位文件到这里才真正落地）。

被钉住的是 `modules/picker/module.py::pick`（P2b）：**按天确定 · 跨章铺开 · 先新后旧 ·
错题回炉有额度 · 不交白卷 · 不重复**。
第 2 条带反例对照：被替换掉的旧实现（按日期哈希取**连续**切片）在这一条上必红 —— 8 题挤在同一章。
"""

from __future__ import annotations

import sys
import unittest
from datetime import date
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from core.picker import EXAM_TRACKS, REVIEW_RATIO, exam_matches, filter_by_exam, pick  # noqa: E402
import modules.picker.module as picker_module  # 门面：算法在 core，模块再导出


def _pool(chapters: int = 6, per_chapter: int = 20) -> tuple[list[dict], dict]:
    """造一个多章的练习池：第 i 章有 `per_chapter` 道题（kid = `ki`）。"""
    rows, kp = [], {}
    for i in range(chapters):
        kid = f"k{i}"
        kp[kid] = {"chapter": f"第{i + 1}章", "subject": "linear"}
        for j in range(per_chapter):
            rows.append({"id": f"q{i}-{j}", "kid": kid})
    return rows, kp


class PickerPropertyCase(unittest.TestCase):
    def test_01_same_day_is_deterministic(self):
        rows, kp = _pool()
        a = pick(rows, stats={}, kp=kp, limit=8, today=date(2026, 10, 8))
        b = pick(rows, stats={}, kp=kp, limit=8, today=date(2026, 10, 8))
        c = pick(rows, stats={}, kp=kp, limit=8, today=date(2026, 10, 9))
        self.assertEqual([r["id"] for r in a], [r["id"] for r in b], "同一天必须同一批")
        self.assertNotEqual([r["id"] for r in a], [r["id"] for r in c], "换一天应当换一批")

    def test_02_spreads_across_chapters(self):
        rows, kp = _pool(chapters=6, per_chapter=20)
        got = pick(rows, stats={}, kp=kp, limit=8, today=date(2026, 10, 8))
        seen = sorted({kp[r["kid"]]["chapter"] for r in got})
        self.assertEqual(len(got), 8)
        self.assertGreaterEqual(len(seen), 4, f"8 题至少铺开到 4 个章，实际 {seen}")

    def test_03_prefers_undone(self):
        rows, kp = _pool(chapters=4, per_chapter=10)
        stats = {r["id"]: {"n": 1, "correct": 1} for r in rows[:8]}     # 8 题做过且做对
        got = pick(rows, stats=stats, kp=kp, limit=8, today=date(2026, 10, 8))
        self.assertTrue(all(r["id"] not in stats for r in got), "有没做过的题时不该选做对过的")

    def test_04_wrong_has_quota_but_exists(self):
        rows, kp = _pool(chapters=4, per_chapter=10)
        wrong = {r["id"]: {"n": 2, "correct": 0} for r in rows[:20]}    # 20 题错着
        got = pick(rows, stats=wrong, kp=kp, limit=8, today=date(2026, 10, 8))
        n_wrong = sum(1 for r in got if r["id"] in wrong)
        self.assertLessEqual(n_wrong, max(1, round(8 * REVIEW_RATIO)), "错题回炉不该挤满题单")
        self.assertGreaterEqual(n_wrong, 1, "有错题时至少回炉一道")

    def test_05_never_blank_when_pool_is_small(self):
        rows, kp = _pool(chapters=2, per_chapter=3)                     # 池子只有 6 题
        got = pick(rows, stats={r["id"]: {"n": 1, "correct": 1} for r in rows},
                   kp=kp, limit=8, today=date(2026, 10, 8))
        self.assertEqual(len(got), 6, "池子不够时宁可复习也不交白卷")

    def test_00_module_facade_reexports_same_implementation(self):
        """重排后钉住：模块是门面、不是第二份实现（两处 `pick` 必须是同一个函数对象）。"""
        self.assertIs(picker_module.pick, pick)
        self.assertEqual(picker_module.REVIEW_RATIO, REVIEW_RATIO)

    def test_06_no_duplicates_and_edge_cases(self):
        rows, kp = _pool(chapters=3, per_chapter=5)
        got = pick(rows, stats={}, kp=kp, limit=15, today=date(2026, 10, 8))
        ids = [r["id"] for r in got]
        self.assertEqual(len(ids), len(set(ids)), "不许重复")
        self.assertEqual(pick(rows, stats={}, kp=kp, limit=0), [])
        self.assertEqual(pick([], stats={}, kp={}, limit=8), [])


class ExamScopeCase(unittest.TestCase):
    """考纲范围（ADR-071）：`kp.exam` 的口径与服务端过滤。

    这一组钉的是**第 1 天数二的用户就会撞到的产品 Bug**：每日题单曾经完全不看
    `exam`，于是"数学二"的人会在「今日题单」里刷到概率论。
    """

    def test_01_exam_matches_follows_kp_wording(self):
        self.assertTrue(exam_matches("all", "math2"), "`all` 是所有轨道都算")
        self.assertTrue(exam_matches(None, "math2"), "没有考纲元数据 ⇒ 不排除")
        self.assertTrue(exam_matches("", "math2"))
        self.assertTrue(exam_matches("m1", "math1"))
        self.assertFalse(exam_matches("m1", "math2"), "数一独有的考点不该进数二")
        self.assertTrue(exam_matches("m1,m3", "math3"), "逗号分隔：m3 在列表里")
        self.assertFalse(exam_matches("m1,m3", "math2"), "数二不含概率论（kp 写的是 m1,m3）")
        self.assertTrue(exam_matches(" M3 ", "math3"), "大小写与空白都容忍")
        # 也认缩写直接传进来（`m2`），与 track id 两个入口同一结果
        self.assertTrue(exam_matches("m2", "math2"))

    def test_02_filter_by_exam_drops_unknown_kid_when_track_given(self):
        """★ 显式给轨道时，**考点查不到的题一律排除**（复核实测的生产真漏网）。

        原因：生产练习池 2,779 题里 267 道 `kid` 不在 68 考点里，其中 34 道直接来自
        概率论书源 —— 第一版"考纲未知 ⇒ 保留"让它们全进了「未归类」章参与轮转，
        数二用户约每 8 天刷到一道没标考点的概率题。判据：给 `track` ⇒ 未映射的**不出现**；
        不给 ⇒ 原样（老行为，无考纲的部署不受影响）。
        """
        rows = [{"id": "a", "kid": "k1"}, {"id": "b", "kid": "k2"},
                {"id": "c", "kid": "k-missing"}, {"id": "d", "kid": None}]
        kp = {"k1": {"exam": "all"}, "k2": {"exam": "m1,m3"}}
        got = filter_by_exam(rows, kp, "math2")
        self.assertEqual([r["id"] for r in got], ["a"],
                         "数二：`all` 留、`m1,m3` 走、**考点查不到/没有 kid 的一律排除**")
        self.assertEqual([r["id"] for r in filter_by_exam(rows, kp, None)],
                         ["a", "b", "c", "d"], "不传轨道 ⇒ 原样返回（向后兼容）")

    def test_03_filter_never_empties_a_mixed_pool_for_math1(self):
        rows = [{"id": f"q{i}", "kid": f"k{i}"} for i in range(3)]
        kp = {"k0": {"exam": "all"}, "k1": {"exam": "m1"}, "k2": {"exam": "m1,m3"}}
        self.assertEqual(len(filter_by_exam(rows, kp, "math1")), 3, "数一拿到全部三类")
        self.assertTrue(exam_matches("m2", "MATH2"), "track 大小写也要归一化（直调入口）")
        self.assertEqual(len(filter_by_exam(rows, kp, "math2")), 1, "数二只剩 all")
        self.assertIn("math2", EXAM_TRACKS)

    def test_04_pick_over_filtered_pool_still_respects_limit_and_uniqueness(self):
        rows, kp = _pool(chapters=3, per_chapter=6)
        for node in kp.values():
            node["exam"] = "all"
        kp[next(iter(kp))]["exam"] = "m1"
        scoped = filter_by_exam(rows, kp, "math2")
        got = pick(scoped, stats={}, kp=kp, limit=8, today=date(2026, 10, 8))
        self.assertEqual(len(got), min(8, len(scoped)))
        self.assertEqual(len({r["id"] for r in got}), len(got))
        excluded = {r["id"] for r in rows} - {r["id"] for r in scoped}
        self.assertFalse(excluded & {r["id"] for r in got}, "超纲的题一道都不许出现在题单里")


if __name__ == "__main__":
    unittest.main()
