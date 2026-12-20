"""tests/test_gate_auth.py —— 闸门里**身份判定**的三条硬性质（2026-12-17 复核 P1/P2）。

三条都是"看起来没事、真跑才炸"的类型，所以每条都钉在这里：

  1. **查 `agent_creds` 不许跑在主事件循环上**：`DrillGateMiddleware.__call__` 是
     `async def`，而 `Store` 是同步 `sqlite3`。带**任意** Bearer（攻击者随手编一个也算）
     的请求都要查表 ⇒ 库被独占锁时整条循环（连同同进程里所有 `/coach-api/*` 的 SSE 流）
     被冻住（实测 5.0s）。修法 = 纯内存判定在主循环、查表那一段丢线程池。
  2. **闸门在 Starlette 的 `ExceptionMiddleware` 外面** ⇒ `api.py` 那些"把异常翻成契约
     形状"的处理器拦不到这里：`sqlite3.OperationalError` 若没人接，503 `locked`
     会退化成 500 `internal`（可重试语义丢失）。这里钉 503 / 500 两档。
  3. **`Remote-User` 的取值卫生**：纯空白头 / 多头歧义都不该买到一个
     `with_answer=True` 的 browser 档（`coach/auth.py` 一向这么判，这里对齐）。
"""

from __future__ import annotations

import sqlite3
import sys
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace

import structlog

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from bridge.auth import (  # noqa: E402
    AuthContext,
    context_from_scope,
    decide_without_lookup,
    parse_remote_groups,
    resolve_principal,
)
from bridge.middleware import (  # noqa: E402
    LOCKED_MESSAGE,
    DrillGateMiddleware,
)

INSTANCE_CRED = "instance-level-cred-0123456789"
SESSION_VALUE = "session-value-0123456789"


def _scope(*, cookie: str | None = None, bearer: str | None = None,
           remote_user: str | None = None, path: str = "/api/state",
           headers_extra: list[tuple[bytes, bytes]] | None = None) -> dict:
    headers: list[tuple[bytes, bytes]] = [(b"host", b"127.0.0.1:8081")]
    if cookie:
        headers.append((b"cookie", f"md_session={cookie}".encode("latin-1")))
    if bearer:
        headers.append((b"authorization", f"Bearer {bearer}".encode("latin-1")))
    if remote_user is not None:
        headers.append((b"remote-user", remote_user.encode("latin-1")))
    headers.extend(headers_extra or [])
    return {"type": "http", "method": "GET", "path": path, "raw_path": path.encode(),
            "root_path": "", "query_string": b"", "scheme": "http",
            "http_version": "1.1", "client": ("127.0.0.1", 51234),
            "server": ("127.0.0.1", 8081), "headers": headers}


class _Recv:
    """把请求体喂一次就 EOF 的假 `receive`。"""

    def __init__(self) -> None:
        self._sent = False

    async def __call__(self) -> dict:
        if not self._sent:
            self._sent = True
            return {"type": "http.request", "body": b"", "more_body": False}
        return {"type": "http.disconnect"}


class _App:
    """下游：只记"我被调到了"，然后回 200。"""

    def __init__(self) -> None:
        self.calls = 0

    async def __call__(self, scope, receive, send) -> None:   # noqa: ANN001
        self.calls += 1
        await send({"type": "http.response.start", "status": 200,
                    "headers": [(b"content-type", b"application/json; charset=utf-8")]})
        await send({"type": "http.response.body", "body": b'{"ok":true}'})


def _bridge(lookup) -> SimpleNamespace:
    """够闸门用的假 bridge（只放闸门真会碰到的属性）。"""
    limiter = SimpleNamespace(hit_api=lambda bucket: True)
    return SimpleNamespace(
        cfg=SimpleNamespace(cookie_name="md_session", owner_user="owner",
                            admin_group="admins"),
        cookie_value=SESSION_VALUE,
        agent_value=INSTANCE_CRED,
        limiter=limiter,
        store=SimpleNamespace(user_of_agent_cred=lookup),
        cookie_header=lambda: "md_session=x; Path=/",
    )


class _Collect:
    def __init__(self) -> None:
        self.messages: list[dict] = []

    async def __call__(self, message: dict) -> None:
        self.messages.append(message)

    @property
    def status(self) -> int | None:
        for m in self.messages:
            if m.get("type") == "http.response.start":
                return m["status"]
        return None

    @property
    def body(self) -> bytes:
        return b"".join(m.get("body", b"") for m in self.messages
                        if m.get("type") == "http.response.body")


class CredLookupOffLoopCase(unittest.IsolatedAsyncioTestCase):
    """① 查表必须离开事件循环线程。"""

    async def test_lookup_runs_in_a_worker_thread(self):
        idents: list[int] = []

        def lookup(cred: str):
            idents.append(threading.get_ident())
            return None                                  # 不认这把 ⇒ anon ⇒ 401

        app, sent = _App(), _Collect()
        mw = DrillGateMiddleware(app, bridge=_bridge(lookup))
        await mw(_scope(bearer="attacker-made-this-up"), _Recv(), sent)

        loop_ident = threading.get_ident()
        self.assertEqual(len(idents), 1, "带 Bearer 就该查一次表")
        self.assertNotEqual(idents[0], loop_ident,
                            "查 agent_creds 跑在主事件循环线程上了 —— 库一锁就冻住整条循环")
        self.assertEqual(sent.status, 401, "不认的 Bearer 仍是匿名 ⇒ 401")
        self.assertEqual(app.calls, 0, "401 不该进下游")

    async def test_anonymous_requests_never_dispatch_to_the_pool(self):
        """**完全没有凭据**的请求连线程池都不该进（匿名是最常见的一档）。

        缺陷原文（2026-12-17 复核 P2）：`decide_without_lookup` 对"啥也没带"也返回
        `None` ⇒ 闸门照样 `await run_in_threadpool(resolve_principal, …)`，进了工作线程
        才发现根本没 Bearer、直接返回 anon —— 一次纯浪费的线程切换。
        """
        def lookup(cred: str):                            # noqa: ANN202
            raise AssertionError("匿名请求不该查表")

        app, sent = _App(), _Collect()
        mw = DrillGateMiddleware(app, bridge=_bridge(lookup))
        await mw(_scope(), _Recv(), sent)                 # 无 cookie / 无 Bearer / 无 Remote-User
        self.assertEqual(sent.status, 401, "匿名带坏 JSON 也是 401（契约 G2/G3）")
        self.assertEqual(app.calls, 0)

    async def test_memory_only_paths_never_touch_the_table(self):
        """反代身份 / cookie / 实例级 Bearer 都是纯内存 ⇒ **零次**查表、**零次**线程切换。"""
        def lookup(cred: str):                            # noqa: ANN202
            raise AssertionError("这一档不该查表")

        cases = {
            "cookie": _scope(cookie=SESSION_VALUE),
            "remote-user": _scope(remote_user="zhu"),
            "instance-bearer": _scope(bearer=INSTANCE_CRED),
        }
        for name, scope in cases.items():
            with self.subTest(kind=name):
                app, sent = _App(), _Collect()
                mw = DrillGateMiddleware(app, bridge=_bridge(lookup))
                await mw(scope, _Recv(), sent)
                self.assertEqual(sent.status, 200, f"{name} 应放行")
                self.assertEqual(app.calls, 1)


class GateSqliteErrorCase(unittest.IsolatedAsyncioTestCase):
    """② 闸门里的 `sqlite3.OperationalError` 要自己翻成契约形状。"""

    async def _drive(self, exc: Exception) -> tuple[_Collect, _App]:
        def lookup(cred: str):
            raise exc

        app, sent = _App(), _Collect()
        mw = DrillGateMiddleware(app, bridge=_bridge(lookup))
        await mw(_scope(bearer="whoever"), _Recv(), sent)
        return sent, app

    async def test_busy_is_503_locked(self):
        with structlog.testing.capture_logs() as logs:
            sent, app = await self._drive(sqlite3.OperationalError("database is locked"))
        self.assertEqual(sent.status, 503,
                         "写锁未释放必须是可重试的 503（闸门在 ExceptionMiddleware 外面，没人替它翻）")
        body = sent.body.decode("utf-8")
        self.assertIn('"error": "locked"', body.replace('":"', '": "'))
        self.assertIn(LOCKED_MESSAGE, body)
        self.assertEqual(app.calls, 0)
        # 闸门自己打的诊断：线上排障只看得到 http.access 是不够的（2026-12-17 复核 P2）
        busy = [e for e in logs if e.get("event") == "db_busy"]
        self.assertTrue(busy, f"缺一条 db_busy 诊断日志：{[e.get('event') for e in logs]}")
        self.assertIn("locked", str(busy[-1].get("error", "")))
        self.assertEqual(busy[-1].get("path"), "/api/state")

    async def test_structural_is_500_internal(self):
        with structlog.testing.capture_logs() as logs:
            sent, app = await self._drive(sqlite3.OperationalError("no such table: agent_creds"))
        self.assertEqual(sent.status, 500, "结构性故障给 503 会让客户端永久重试")
        self.assertIn('"error"', sent.body.decode("utf-8"))
        self.assertIn("internal", sent.body.decode("utf-8"))
        self.assertEqual(app.calls, 0)
        errs = [e for e in logs if e.get("event") == "db_error"]
        self.assertTrue(errs, f"缺一条 db_error 诊断日志：{[e.get('event') for e in logs]}")
        self.assertIn("agent_creds", str(errs[-1].get("error", "")))
        self.assertIn("trace", errs[-1], "结构性故障要带 trace（不带局部变量，只有栈与行号）")


class EdgeIdentityHygieneCase(unittest.TestCase):
    """③ `Remote-User` 的卫生（对齐 `coach/auth.py`）。"""

    def _principal(self, *, owner_user: str = "owner", **kw):
        return resolve_principal(
            AuthContext(cookies={}, authorization="", client_ip="127.0.0.1", **kw),
            cookie_name="md_session", cookie_value=SESSION_VALUE,
            agent_value_=INSTANCE_CRED, user_of_agent_cred=lambda c: None,
            owner_user=owner_user)

    def test_blank_remote_user_is_not_a_browser(self):
        """纯空白头不该换来 browser 档（`with_answer=True` 那一层）。"""
        for raw in (" ", "   ", "\t"):
            with self.subTest(raw=repr(raw)):
                p = self._principal(remote_user=raw)
                self.assertEqual(p.identity, "anon", f"{raw!r} 不该被当成已登录")

    def test_blank_remote_user_is_not_fast_path_either(self):
        """`decide_without_lookup` 也必须拒它（否则主循环上先把它当 browser 定了）。"""
        ctx = AuthContext(cookies={}, authorization="", client_ip="127.0.0.1",
                          remote_user=" ")
        got = decide_without_lookup(
            ctx, cookie_name="md_session", cookie_value=SESSION_VALUE,
            agent_value_=INSTANCE_CRED)
        self.assertIsNotNone(got)
        self.assertNotEqual(got.identity, "browser", "纯空白 Remote-User 不该被定成 browser")

    def test_conflicting_remote_user_headers_are_dropped(self):
        scope = _scope(headers_extra=[(b"remote-user", b"zhu"), (b"remote-user", b"alice")])
        self.assertIsNone(context_from_scope(scope).remote_user,
                          "两个不同的 Remote-User ⇒ 不知道该信谁 ⇒ 不当可信")

    def test_same_remote_user_twice_is_fine(self):
        scope = _scope(headers_extra=[(b"remote-user", b"zhu"), (b"remote-user", b" zhu ")])
        self.assertEqual(context_from_scope(scope).remote_user, "zhu",
                         "同值重复（含空白差异）不算歧义")

    def test_single_remote_user_still_wins(self):
        p = self._principal(remote_user="zhu")
        self.assertEqual(p.identity, "browser")
        self.assertEqual(p.user, "zhu", "非管理员名照旧当作用户名")
        # 管理员（config `auth.owner_user`）映射到 owner —— 历史数据挂在 owner 名下
        self.assertEqual(self._principal(remote_user="zhu", owner_user="zhu").user, "owner")


if __name__ == "__main__":
    unittest.main()


class AdminGroupCase(unittest.TestCase):
    """④ 管理员判据走边缘组（ADR-066）—— 与 `bridge` 侧老判据的差别钉在这里。

    · `Remote-Groups` 含 `admins` ⇒ `Principal.admin`；不含 ⇒ 不是（哪怕名字是 `zhu`）。
    · `admin_group=""` 才退回老判据（`user == ADMIN_USER`）—— 那是没配组的部署的退路。
    · 保留名 `owner` / `local` / `admin` 被代理送来 ⇒ identity=`forbidden`（中间件翻 403）。
    """

    def _p(self, *, owner_user: str = "zhu", admin_group: str = "admins", **kw):
        return decide_without_lookup(
            AuthContext(cookies={}, authorization="", client_ip="127.0.0.1", **kw),
            cookie_name="md_session", cookie_value=SESSION_VALUE,
            agent_value_=INSTANCE_CRED, owner_user=owner_user, admin_group=admin_group)

    def test_groups_header_parsing(self):
        self.assertEqual(parse_remote_groups(["admins,members"]), {"admins", "members"})
        # HTTP/2 会把同名头拆多帧 —— 要合并全部取值
        self.assertEqual(parse_remote_groups(["admins", "members, ops"]),
                         {"admins", "members", "ops"})
        self.assertEqual(parse_remote_groups(["  ", ",,"]), set())
        # 控制字符的脏值丢弃（fail-closed：不因为脏头多给一个组）
        self.assertEqual(parse_remote_groups(["admins,\x01evil"]), {"admins"})

    def test_group_is_the_admin_criterion(self):
        p = self._p(remote_user="zhu", remote_groups=frozenset({"admins"}))
        self.assertEqual(p.user, "owner", "zhu 仍映射到历史数据 owner")
        self.assertTrue(p.admin)
        # 同一个人、没组 ⇒ 不是管理员（按组判，不是按名判）
        p = self._p(remote_user="zhu", remote_groups=frozenset({"members"}))
        self.assertFalse(p.admin)
        # 换个名字但进了 admins 组 ⇒ 管理员（数据还是他自己的 user）
        p = self._p(remote_user="alice", remote_groups=frozenset({"admins"}))
        self.assertEqual(p.user, "alice")
        self.assertTrue(p.admin)

    def test_empty_admin_group_falls_back_to_owner_user(self):
        p = self._p(remote_user="zhu", admin_group="", remote_groups=frozenset())
        self.assertTrue(p.admin, "没配组 ⇒ 退回 user == owner_user 的老判据")
        p = self._p(remote_user="alice", admin_group="", remote_groups=frozenset())
        self.assertFalse(p.admin)

    def test_reserved_names_are_forbidden(self):
        for name in ("owner", "local", "admin"):
            with self.subTest(name=name):
                p = self._p(remote_user=name)
                self.assertEqual(p.identity, "forbidden")
                self.assertFalse(p.admin)
        # owner_user 本身就是 "owner"（本地/测试）⇒ 那是自己人，不算保留名冲突
        p = self._p(remote_user="owner", owner_user="owner")
        self.assertEqual(p.identity, "browser")

    def test_context_reads_groups_header(self):
        scope = _scope(remote_user="zhu",
                       headers_extra=[(b"remote-groups", b"admins,members")])
        self.assertEqual(context_from_scope(scope).remote_groups, {"admins", "members"})
