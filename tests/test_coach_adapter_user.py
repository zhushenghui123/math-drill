"""`bridge/coach_adapter.py` 的**按人切数据**（ADR-064）。

复核回件实测：`InProcessMathDrillClient(bridge, user="owner")` 是启动时建的一个
**全局单例**，而构造参数被注释写着"单租户"。一旦第 2 个用户进教练，
他问"我最近错哪了"、工具读的是 owner 的 attempts；点「批准」写回的是 owner 的题单。

修法：`coach.run_context` 的 contextvar 在 Run 的协程里设好，适配器**每次调用**现取
（`_current_user()`）—— 构造时的 `user` 只是兜底（单用户 / 测试 / 零配置）。
"""

from __future__ import annotations

import asyncio
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from bridge.api import Bridge, load_config  # noqa: E402
from bridge.coach_adapter import InProcessMathDrillClient  # noqa: E402
from coach.run_context import run_as  # noqa: E402
from core.registry import Registry  # noqa: E402
from core.store import Store  # noqa: E402

QUESTION = {"id": "q1", "answer_type": "rational", "answer": "-3",
            "stem": "题干", "analysis": "解析", "kid": None, "difficulty": 2,
            "type": "blank", "source": "generated"}


class AdapterUserScopeCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        cfg = load_config(REPO)
        self.store = Store(self._tmp.name)
        self.addCleanup(self.store.close)
        self.store.load_questions([QUESTION])
        registry = Registry(REPO, phase="1")
        registry.load_all()
        self.bridge = Bridge(cfg, "test-token-1234567890", self.store, registry)
        # 构造时的 user 是 **owner**（就是那个"单租户单例"的形状）
        self.client = InProcessMathDrillClient(self.bridge, user="owner")
        # alice 做过一道（对），owner 一道没做
        self.store.record_attempt(qid="q1", kid=None,
                                  result={"verdict": "server_true", "correct": True},
                                  user="alice")

    async def test_same_client_reads_different_users_by_run_actor(self) -> None:
        owner_view = await self.client.attempts()
        self.assertEqual(owner_view["totals"]["n"], 0, "默认（没设 run 上下文）落到兜底 owner")

        with run_as("alice"):
            alice_view = await self.client.attempts()
        self.assertEqual(alice_view["totals"]["n"], 1,
                         "同一份适配器，run 里是 alice 就该读 alice 的数据")
        self.assertEqual(alice_view["totals"]["correct"], 1)

    async def test_write_rpcs_use_the_run_actor(self) -> None:
        """写路径同样按人：`_user` 注入的是当前 run 的操作者（不是构造时的 owner）。"""
        with run_as("alice"):
            out = await self.client.write_note(
                qid="q1", kind="review", summary="alice 的复盘", reason=None
            )
        self.assertTrue(out.get("ok"), out)
        self.assertEqual(out.get("user"), "alice")
        # 落库归属也是 alice（owner 看不到）
        self.assertEqual(len(self.store.list_notes(qid="q1", user="alice")), 1)
        self.assertEqual(len(self.store.list_notes(qid="q1", user="owner")), 0)

    async def test_cross_user_write_is_admin_only(self) -> None:
        """难度是**所有人共用**的题库属性 ⇒ 只有管理员能改（ADR-064 角色闸）。"""
        from bridge.coach_adapter import MathDrillApiError

        with run_as("alice", admin=False):
            with self.assertRaises(MathDrillApiError) as ctx:
                await self.client.set_difficulty(qid="q1", difficulty=4, reason="x")
        self.assertIn("管理员", str(ctx.exception))

        # 管理员（默认 admin=True，也是单用户/零配置的旧行为）可以
        with run_as("owner"):
            out = await self.client.set_difficulty(qid="q1", difficulty=4, reason="ok")
        self.assertTrue(out.get("ok"), out)

    async def test_two_concurrent_runs_do_not_cross(self) -> None:
        """并发两轮各带各的身份 —— contextvar 是 task 级的，不会互相串。"""

        async def read_as(user: str) -> int:
            with run_as(user):
                await asyncio.sleep(0.01)
                return (await self.client.attempts())["totals"]["n"]

        both = await asyncio.gather(read_as("alice"), read_as("owner"))
        self.assertEqual(both, [1, 0])


if __name__ == "__main__":
    unittest.main()
