"""tests/test_daily_plan.py —— 当天题单（ADR-027）：存储 + 写入口。

测两层（接口层"`/api/daily` 以 plan 优先"在 `tests/test_api.py`）：
  ① **Store**：幂等替换 / **revision 单调**（清空也不回退 —— 否则控制台认不出"题单换了"）/ 按人隔离；
  ② **模块 rpc** `/m/picker/plan_write|plan_read`：只认今天 · 最多 30 道 · 题号必须存在 ·
     **必须可练**（`unverified` 排进去也练不了 ⇒ 当场 400，不留死项）· 重复题号要拒 · 清空生效。
"""

from __future__ import annotations

import sys
import unittest
from datetime import date, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from bridge.api import UserScopedStore  # noqa: E402
from core.registry import Registry  # noqa: E402
from core.store import Store  # noqa: E402

TODAY = date.today().isoformat()


def _q(qid: str, difficulty: int = 2) -> dict:
    return {"id": qid, "kid": "c1n1", "type": "blank", "answer_type": "rational",
            "stem": f"题面 {qid}", "answer": "1", "analysis": "解析", "difficulty": difficulty,
            "source": "generated"}


Q1, Q2, Q3 = _q("t.a"), _q("t.b"), _q("t.c")
KP = [{"id": "c1n1", "title": "两个重要极限（一）", "chapter": "第一章 函数、极限与连续",
       "subject": "calculus", "exam": "all", "related": None}]


class DailyPlanCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store = Store(self._tmp.name)
        self.addCleanup(self.store.close)
        self.store.load_kp(KP)
        self.store.load_questions([Q1, Q2, Q3])
        self.registry = Registry(REPO, phase="1")
        self.registry.load_all()

    def call(self, rpc: str, payload: dict, user: str = "owner") -> dict:
        return self.registry.dispatch("modules/picker", rpc, payload,
                                      ctx=UserScopedStore(self.store, user))

    def mark_unverified(self, qid: str) -> None:
        self.store.record_provenance([{"qid": qid, "bank": "t", "book_title": "某书", "page_idx": 1,
                                      "bbox": None, "blocks": None, "number_source": "ocr",
                                      "number_evidence": None, "verify": "unverified",
                                      "segment_schema": "corpus_segment@1"}])

    # ---- ① Store
    def test_store_replace_and_revision_monotonic(self) -> None:
        self.assertIsNone(self.store.get_daily_plan(day=TODAY), "没写过就是 None")
        first = self.store.put_daily_plan(day=TODAY, items=[{"qid": Q1["id"], "reason": "先补底"}],
                                          rationale="今天补极限")
        self.assertEqual((first["revision"], first["count"], first["cleared"]), (1, 1, False))
        got = self.store.get_daily_plan(day=TODAY)
        self.assertEqual(got["items"], [{"qid": Q1["id"], "reason": "先补底"}])
        self.assertEqual(got["rationale"], "今天补极限")

        # 同一天再写 = **覆盖**（不是追加），revision 前进
        second = self.store.put_daily_plan(day=TODAY, items=[{"qid": Q2["id"], "reason": None}])
        self.assertEqual((second["revision"], second["count"]), (2, 1))
        self.assertEqual([i["qid"] for i in self.store.get_daily_plan(day=TODAY)["items"]], [Q2["id"]])

        # **清空**：items 空、active 语义交给调用方判；但 revision **继续涨**（这条是控制台能认出"换了"的前提）
        cleared = self.store.put_daily_plan(day=TODAY, items=[])
        self.assertTrue(cleared["cleared"])
        self.assertEqual(cleared["revision"], 3)
        self.assertEqual(self.store.get_daily_plan(day=TODAY)["items"], [])

    def test_store_plan_is_per_user(self) -> None:
        self.store.put_daily_plan(day=TODAY, items=[{"qid": Q1["id"], "reason": None}], user="alice")
        self.assertEqual([i["qid"] for i in self.store.get_daily_plan(day=TODAY, user="alice")["items"]],
                         [Q1["id"]])
        self.assertIsNone(self.store.get_daily_plan(day=TODAY, user="bob"),
                          "题单是按人的：agent 给谁排、就只有谁看得见")

    # ---- ② 模块 rpc
    def test_loaded_in_phase_1_with_its_rpcs(self) -> None:
        self.assertIn("modules/picker", self.registry.loaded)
        self.assertEqual(sorted(self.registry.rpcs()["modules/picker"]), ["plan_read", "plan_write"])

    def test_write_then_read_roundtrip(self) -> None:
        out = self.call("plan_write", {"items": [{"qid": Q1["id"], "reason": "第一道"},
                                                 Q2["id"]],
                                       "rationale": "今天两道"})
        self.assertTrue(out["ok"])
        self.assertEqual((out["day"], out["count"], out["revision"]), (TODAY, 2, 1))
        read = self.call("plan_read", {})
        self.assertTrue(read["active"])
        self.assertEqual(read["rationale"], "今天两道")
        self.assertEqual(read["items"], [{"qid": Q1["id"], "reason": "第一道"},
                                         {"qid": Q2["id"], "reason": None}],
                         "顺序即题单顺序；只给 qid 的写成 reason=None")

    def test_clear_then_read(self) -> None:
        self.call("plan_write", {"items": [Q1["id"]]})
        cleared = self.call("plan_write", {"items": []})
        self.assertTrue(cleared["cleared"])
        read = self.call("plan_read", {})
        self.assertFalse(read["active"], "清空 ⇒ 不活跃（控制台回到兜底题单）")
        self.assertEqual(read["items"], [])
        self.assertEqual(read["revision"], 2, "revision 单调：清空也前进")

    def test_plan_is_per_user_via_the_scoped_store(self) -> None:
        self.call("plan_write", {"items": [Q1["id"]]}, user="alice")
        self.assertTrue(self.call("plan_read", {}, user="alice")["active"])
        self.assertFalse(self.call("plan_read", {}, user="bob")["active"],
                         "UserScopedStore 必须把身份注入 put/get_daily_plan（否则串号）")

    def test_rejects_bad_input(self) -> None:
        for payload, why in (
            ({}, "缺 items"),
            ({"items": "not-json"}, "items 字符串但不是 JSON"),
            ({"items": {"qid": Q1["id"]}}, "items 不是数组"),
            ({"items": [123]}, "元素既不是字符串也不是对象"),
            ({"items": [""]}, "空 qid"),
            ({"items": [Q1["id"], Q1["id"]]}, "同一天排两次同一道"),
            ({"items": [f"q{i}" for i in range(31)]}, "超过 30 道上限"),
            ({"items": [Q1["id"]], "day": (date.today() - timedelta(days=1)).isoformat()},
             "只支持今天"),
        ):
            with self.assertRaises(ValueError, msg=why):
                self.call("plan_write", payload)

    def test_unknown_qid_is_404(self) -> None:
        with self.assertRaises(KeyError):
            self.call("plan_write", {"items": ["no.such.qid"]})

    def test_unpracticeable_qid_is_rejected(self) -> None:
        """纪律②：写进去的必须练得了 —— 未审核的题排进题单也练不了，当场 400，不留死项。"""
        self.mark_unverified(Q2["id"])
        with self.assertRaises(ValueError) as ctx:
            self.call("plan_write", {"items": [Q1["id"], Q2["id"]]})
        self.assertIn(Q2["id"], str(ctx.exception))
        self.assertEqual(self.call("plan_read", {})["active"], False, "被拒的写入不留半份题单")

    def test_empty_items_is_a_valid_clear_not_an_error(self) -> None:
        out = self.call("plan_write", {"items": []})
        self.assertEqual((out["ok"], out["count"], out["cleared"]), (True, 0, True))

    def test_unknown_rpc_is_404(self) -> None:
        with self.assertRaises(KeyError):
            self.call("nope", {})


if __name__ == "__main__":
    unittest.main()
