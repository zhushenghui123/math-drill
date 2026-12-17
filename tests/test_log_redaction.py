"""tests/test_log_redaction.py —— 访问日志**不得出现 query 串**（2026-10-07 既存缺陷的回归）。

缺陷原文：`/setup?t=<主 token>` 会把**主 token 明文**写进 `/var/log/math-drill.log`
（生产实测 10 处、文件 0644），与 ARCHITECTURE §13.3⑤「日志不记 token 值」的承诺相反。

## 片 4 之后这条护栏落在哪

旧实现是 `bridge/api.py` 的 `Handler.log_message` 里做正则替换。
换成 FastAPI 之后 `Handler` 没了 —— 但护栏必须还在，而且**要更强**：

  1. `bridge/middleware.py` 的访问日志**根本不写 query**（`access_path()` 一个函数剥掉）。
     "先记下来再删"不如"从来不记"—— 替换式修法漏一次正则会静默泄漏。
  2. 这里因此有两层断言：
     · **单元**：`access_path()` 对两个真实形状都把 query 剥干净（不是只对 /setup 特判）；
     · **端到端**：真起一个服务、把 structlog 的输出收进 StringIO、打一次
       `/setup?t=<真 token>`，断言那串 token **一个字都没进日志流**。

端到端那条是这一轮新加的：上一版只有单元断言，而"单元对了、真进程里走的却是另一条
代码路径"正是这类缺陷最常见的复发方式（`V2_LOG_FORMAT`、uvicorn 自己的 access log
都会绕开你的函数）。
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import io
import json
import structlog
import sys
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from tempfile import TemporaryDirectory

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from bridge.api import Bridge, create_app, load_config  # noqa: E402
from bridge.middleware import RequestContextMiddleware, access_path  # noqa: E402
from coach.logging_setup import configure_logging  # noqa: E402
from core.registry import Registry  # noqa: E402
from core.store import Store  # noqa: E402
from server_harness import LiveServer  # noqa: E402

TOKEN = "SECRETTOKEN123-not-a-real-secret"


class AccessPathCase(unittest.TestCase):
    def test_setup_token_never_reaches_log(self):
        self.assertEqual(access_path("/setup?t=SECRETTOKEN123"), "/setup",
                         "查询串里的 token 绝不能被写进日志")

    def test_any_query_is_stripped(self):
        """不是只对 /setup 特判：任何端点的 query 都不进日志（将来带敏感参数的端点自动受保护）。"""
        got = access_path("/m/qbank/list?subject=linear&wrong=true")
        self.assertEqual(got, "/m/qbank/list", got)
        self.assertNotIn("subject=linear", got)
        self.assertNotIn("wrong=true", got)

    def test_path_and_status_kept(self):
        """治的是泄漏，不是把日志废掉：路径本体必须留着（运维要靠它）。"""
        self.assertEqual(access_path("/api/daily"), "/api/daily")


class AccessLogStreamCase(unittest.TestCase):
    """端到端：真服务 + 真日志流。"""

    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        tmp = Path(self._tmp.name)
        site = tmp / "site"
        site.mkdir()
        (site / "index.html").write_text("<!doctype html><title>probe</title>", encoding="utf-8")
        (tmp / "data").mkdir()
        cfg = dataclasses.replace(load_config(REPO), data_dir=str(tmp / "data"),
                                  static_root=str(site), port=0)
        store = Store(cfg.data_dir)
        self.addCleanup(store.close)
        registry = Registry(REPO, phase="1")
        registry.load_all()
        self.bridge = Bridge(cfg, TOKEN, store, registry)

    def test_token_in_query_never_reaches_the_log_stream(self):
        buf = io.StringIO()
        configure_logging(fmt="json", stream=buf)
        self.addCleanup(configure_logging)          # 还原成默认链（别影响后续用例）
        self.addCleanup(configure_logging, "json")  # 再确认一次落到 stdout 的形态

        app = create_app(self.bridge.cfg, self.bridge)
        with LiveServer(app) as srv:
            try:
                urllib.request.urlopen(
                    f"http://127.0.0.1:{srv.port}/setup?t={TOKEN}", timeout=5.0)
            except urllib.error.HTTPError as exc:      # 302 会被 urllib 当重定向；这里不该发生
                exc.read()
        out = buf.getvalue()
        self.assertNotIn(TOKEN, out, f"token 明文进了日志流：{out[:400]}")
        self.assertIn("/setup", out, f"路径本体应留在日志里（治泄漏不是废日志）：{out[:400]}")
        # 顺带确认访问日志确实是**结构化**的一条（JSON 一行一事件），而不是纯文本拼接
        lines = [ln for ln in out.splitlines() if ln.strip()]
        parsed = [json.loads(ln) for ln in lines if ln.startswith("{")]
        self.assertTrue(any(row.get("event") == "http.access" and row.get("path") == "/setup"
                            for row in parsed),
                        f"缺一条结构化访问日志：{lines[:3]}")


SFX_HEADER_TOKEN = "Bearer SECRETBEARER-not-a-real-secret"
SFX_COOKIE_TOKEN = "md_session=SECRETCOOKIE-not-a-real-secret"


async def _explode(scope, receive, send):           # noqa: ANN001, ANN202
    """一个必然炸的 ASGI app：局部变量里就攥着带凭据的请求头（真实路由就是这样）。"""
    secret = b"".join(v for k, v in scope.get("headers") or ()
                      if k.lower() == b"cookie").decode("latin-1")
    bearer = b"".join(v for k, v in scope.get("headers") or ()
                      if k.lower() == b"authorization").decode("latin-1")
    raise RuntimeError(f"boom from a test route ({len(secret)}/{len(bearer)} bytes)")


class UnhandledErrorLogCase(unittest.TestCase):
    """端到端：**未处理异常**的那条日志不得把请求凭据打出来。

    缺陷原文（2026-12-17 架构师复核实测）：兜底 500 走 `log.exception(...)` ——
    异常**对象**交给渲染器。而 structlog 的默认配置里 `ConsoleRenderer` 的
    `exception_formatter` 是 `RichTracebackFormatter(show_locals=True)`：
    它会把 traceback 每一帧的**局部变量**整个 dump 出来。真实路由的栈帧里有
    `scope` / `request`，于是 `Cookie: md_session=…`、`Authorization: Bearer …`
    明文落进日志流（实测一次异常约 1MB，含 `b'md_session=…'`）。

    两条修法缺一不可：
      1. `bridge/middleware.py` 不再把异常对象交给渲染器，只写
         `traceback.format_exc()` 那个**字符串**（stdlib 的格式化结果里没有局部变量）；
      2. `coach/logging_setup.py` 的控制台渲染器改用 `plain_traceback`，从渲染器层面
         掐死 rich 的 `show_locals`（万一将来别处又传了异常对象）。

    三个 subtest 对应三条真实路径：
      · `console` / `json` = 走过 `configure_logging()` 的生产形态；
      · `default`      = **从没调过** `configure_logging()` 的裸 structlog 默认链
        （这正是 `unittest discover` 里那条 1MB dump 的实际来源）。
    """

    def _drive(self, fmt: str) -> str:
        buf = io.StringIO()
        scope = {
            "type": "http", "method": "GET", "path": "/api/state",
            "raw_path": b"/api/state", "root_path": "", "query_string": b"",
            "scheme": "http", "http_version": "1.1",
            "client": ("127.0.0.1", 51234), "server": ("127.0.0.1", 8081),
            "headers": [
                (b"host", b"127.0.0.1:8081"),
                (b"cookie", SFX_COOKIE_TOKEN.encode("latin-1")),
                (b"authorization", SFX_HEADER_TOKEN.encode("latin-1")),
            ],
        }

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message):
            return None

        app = RequestContextMiddleware(_explode)
        if fmt == "default":
            structlog.reset_defaults()                 # 裸默认链（rich + show_locals）
            self.addCleanup(structlog.reset_defaults)
            with contextlib.redirect_stdout(buf):
                asyncio.run(app(scope, receive, send))
        else:
            configure_logging(fmt=fmt, stream=buf)
            self.addCleanup(configure_logging)
            asyncio.run(app(scope, receive, send))
        return buf.getvalue()

    def test_credentials_never_in_unhandled_error_log(self):
        for fmt in ("console", "json", "default"):
            with self.subTest(fmt=fmt):
                out = self._drive(fmt)
                self.assertIn("http.unhandled", out, f"缺一条未处理异常日志：{out[:400]}")
                self.assertNotIn("SECRETCOOKIE", out,
                                 f"cookie 明文进了日志流（{fmt}）：{out[:400]}")
                self.assertNotIn("SECRETBEARER", out,
                                 f"Bearer 明文进了日志流（{fmt}）：{out[:400]}")
                self.assertNotIn("md_session=", out,
                                 f"cookie 键名+值进了日志流（{fmt}）：{out[:400]}")
                # locals dump 会把整个栈帧摊开 —— 正常一条异常日志是几百字符量级
                self.assertLess(len(out), 20000,
                                f"异常日志异常巨大（{len(out)} 字符，像是 locals dump）")


if __name__ == "__main__":
    unittest.main()
