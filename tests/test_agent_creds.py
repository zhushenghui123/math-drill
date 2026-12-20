"""tests/test_agent_creds.py —— 每人一把 agent 凭据（多用户隔离的最后一块）。

锁住四件事：
  1. `agent_creds` 表随 `schema_version = 6` 建起来；
  2. 登记 / 查回 / **重登即轮换**（旧的原立即失效）/ 未知凭据 ⇒ None；
  3. `Bridge.identity()` 认这把凭据（⇒ `agent`），且 `Bridge.user_of()` 解出**主人**；
     旧的**实例级**凭据仍归 `owner`（不能把原有部署打断）；
  4. 限速桶键**按凭据**分（每人一个桶，不再所有人共用一个）。
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from bridge.api import Bridge  # noqa: E402
from bridge.auth import AuthContext, resolve_principal  # noqa: E402
from core.store import SCHEMA_VERSION, Store  # noqa: E402


def _ctx(*, bearer: str | None = None, remote_user: str | None = None,
         ip: str = "127.0.0.1") -> AuthContext:
    """够用的假请求上下文（片 4：`identity()` 的入参从 `BaseHTTPRequestHandler` 换成
    `AuthContext` —— 身份判定本体在 `bridge/auth.py` 的 `resolve_principal`）。"""
    return AuthContext(
        cookies={},
        authorization=f"Bearer {bearer}" if bearer else "",
        remote_user=remote_user,
        client_ip=ip,
    )


def _bridge(store: Store) -> Bridge:
    b = Bridge.__new__(Bridge)          # 只装 identity/user_of/bucket_key 需要的那几个属性
    b.store = store
    b.cfg = SimpleNamespace(cookie_name="md_session", owner_user="zhu", admin_group="admins")
    b.cookie_value = "session-value"
    b.agent_value = "legacy-instance-cred"
    return b


class AgentCredCase(unittest.TestCase):
    def test_01_table_created_with_schema_6(self):
        with TemporaryDirectory() as td:
            st = Store(td)
            self.assertGreaterEqual(SCHEMA_VERSION, 6)
            tabs = {r[0] for r in st.conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            self.assertIn("agent_creds", tabs)
            st.close()

    def test_02_set_lookup_and_rotate(self):
        with TemporaryDirectory() as td:
            st = Store(td)
            st.set_agent_cred(user="alice", raw="CRED-1")
            self.assertEqual(st.user_of_agent_cred("CRED-1"), "alice")
            st.set_agent_cred(user="alice", raw="CRED-2")            # 重登 ⇒ 轮换
            self.assertIsNone(st.user_of_agent_cred("CRED-1"), "旧凭据必须失效")
            self.assertEqual(st.user_of_agent_cred("CRED-2"), "alice")
            self.assertIsNone(st.user_of_agent_cred("NOPE"))
            self.assertIsNone(st.user_of_agent_cred(""))
            st.close()

    def test_03_identity_and_user_mapping(self):
        with TemporaryDirectory() as td:
            st = Store(td)
            st.set_agent_cred(user="alice", raw="CRED-ALICE")
            b = _bridge(st)
            self.assertEqual(b.identity(_ctx(bearer="CRED-ALICE")), "agent")
            self.assertEqual(b.user_of(_ctx(bearer="CRED-ALICE")), "alice")
            # 旧实例级凭据：仍然有效，且仍归 owner（不能打断既有部署）
            self.assertEqual(b.identity(_ctx(bearer="legacy-instance-cred")), "agent")
            self.assertEqual(b.user_of(_ctx(bearer="legacy-instance-cred")), "owner")
            # 管理员映射：Authelia 用户 zhu ⇒ owner
            self.assertEqual(b.user_of(_ctx(remote_user="zhu")), "owner")
            self.assertEqual(b.user_of(_ctx(remote_user="alice")), "alice")
            # 伪造头 + 非回环来源 ⇒ 不认（回落到 owner）
            self.assertEqual(b.user_of(_ctx(remote_user="alice", ip="1.2.3.4")), "owner")
            # 未鉴权
            self.assertEqual(b.identity(_ctx()), "anon")
            st.close()

    def test_04_rate_bucket_is_per_credential(self):
        with TemporaryDirectory() as td:
            st = Store(td)
            st.set_agent_cred(user="alice", raw="CRED-ALICE")
            st.set_agent_cred(user="bob", raw="CRED-BOB")
            b = _bridge(st)
            k_alice = b.bucket_key(_ctx(bearer="CRED-ALICE"))
            k_bob = b.bucket_key(_ctx(bearer="CRED-BOB"))
            k_legacy = b.bucket_key(_ctx(bearer="legacy-instance-cred"))
            self.assertEqual(len({k_alice, k_bob, k_legacy}), 3, "每人一个桶（不许共用）")
            self.assertTrue(all(k.startswith("agent:") and len(k) == len("agent:") + 16
                                for k in (k_alice, k_bob, k_legacy)), "桶键只含哈希前缀")
            st.close()


class SingleLookupCase(unittest.TestCase):
    """每请求**最多查一次** `agent_creds`（2026-12-17 回归钉）。

    缺陷原文：`resolve_principal` 写成
    `if bearer and (compare_digest(...) or user_of_agent_cred(bearer)): who = user_of_agent_cred(bearer)` ——
    短路的 `or` 命中不了时先查一次、取 `who` 又查一次；实例级那把凭据更是**白查一次库**
    才知道自己不在表里。每请求两条 SQL 打同一张表，纯属多余。
    现在：实例级命中 ⇒ **零次**查库；其余 ⇒ 恰好**一次**。
    """

    def _count(self, bearer: str) -> tuple[object, list[str]]:
        calls: list[str] = []

        def lookup(cred: str):
            calls.append(cred)
            return "alice" if cred == "CRED-ALICE" else None

        principal = resolve_principal(
            _ctx(bearer=bearer), cookie_name="md_session", cookie_value="session-value",
            agent_value_="legacy-instance-cred", user_of_agent_cred=lookup,
            owner_user="zhu")
        return principal, calls

    def test_instance_cred_does_no_lookup(self):
        principal, calls = self._count("legacy-instance-cred")
        self.assertEqual(calls, [], "实例级凭据不该碰 agent_creds 表（0 次查询）")
        self.assertEqual((principal.identity, principal.user), ("agent", "owner"))
        self.assertTrue(principal.bucket.startswith("agent:"))

    def test_per_user_cred_looks_up_exactly_once(self):
        principal, calls = self._count("CRED-ALICE")
        self.assertEqual(calls, ["CRED-ALICE"], "每人一把的凭据恰好查一次库")
        self.assertEqual((principal.identity, principal.user), ("agent", "alice"))

    def test_unknown_bearer_looks_up_once_then_is_anon(self):
        principal, calls = self._count("NOPE")
        self.assertEqual(len(calls), 1, "不认的凭据查一次就该收手（不是两次）")
        self.assertEqual(principal.identity, "anon")
        self.assertTrue(principal.bucket.startswith("ip:"))


if __name__ == "__main__":
    unittest.main()
