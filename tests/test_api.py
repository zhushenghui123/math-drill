"""tests/test_api.py —— [T3] bridge 端点契约（本地起服，无外网依赖）。

对齐 ARCHITECTURE §11.5 / §13.2 / §13.3 与 §12.4 的验收项：
  ① 无 cookie → `/api/*` 401      ② 静态面匿名可读、`web/tests/**` 与 dotfile → 403
  ③ `/setup` 错误 token 连续失败 → 429；正确 token → 302 + Set-Cookie
  ④ 带 cookie → 200              ⑤ judge 落库（attempts）⑥ 未知 qid → 404
  ⑦ blob 版本冲突 → 409 + 最新 blob ⑧ 限速（api_per_minute）→ 429
  ⑨ 派生式会话：重启服务 cookie 仍有效；换 token 后旧 cookie 失效
  ⑩ 服务间凭据（ADR-015 决策 3 / 规格 §3.8 用例 1–16）：Bearer → 200 且**不发 cookie**、
     域分离双向 401、两个桶互不挤爆、未验证 Bearer 落回 IP 桶、桶键不含凭据原文、
     `/setup` 锁定期内正确 token 也 429、轮换 token ⇒ **两条凭据同时失效**
"""

from __future__ import annotations

import dataclasses
import json
import sqlite3
import sys

import unittest
import urllib.error
import urllib.request
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
#: tests/ 自己也在 path 上：`python -m unittest tests.test_api` 这条跑法下
#: `unittest discover -s tests` 加的 top_level_dir 并不生效（harness 是 tests/ 里的同级模块）
sys.path.insert(0, str(Path(__file__).resolve().parent))

from bridge.api import (Bridge, agent_value, create_app, load_config,  # noqa: E402
                        session_value)
from server_harness import LiveServer  # noqa: E402
from core.registry import Registry  # noqa: E402
from core.store import Store  # noqa: E402

TOKEN = "test-token-not-a-secret-1234567890"
QUESTION = {"id": "linalg.det.3x3.a", "answer_type": "rational", "answer": "-3",
            "stem": "计算三阶行列式的值", "analysis": "按第一行展开",
            "kid": "c1n1", "difficulty": 2, "type": "blank", "source": "generated"}


class _CIHeaders(dict):
    """大小写不敏感的响应头视图（片 4 实测的坑）。

    `http.server` 当年按 `Cache-Control` 这种**标题大小写**发头，`dict(r.headers)` 也就
    保留了那个大小写；换成 uvicorn 之后 HTTP/1.1 的下线全小写（`cache-control`）——
    而 `dict(...)` 按原样存键，于是 `headers.get("Cache-Control")` 静默变 `None`。
    用 HTTP 语义上的"头名不区分大小写"来兜：不改成小写键（那会把 30 多处断言全翻一遍，
    翻的过程里就可能把某条断言改松）。
    """

    def __init__(self, raw) -> None:                 # noqa: ANN001
        super().__init__({str(k).lower(): v for k, v in dict(raw).items()})

    def get(self, key, default=None):                # noqa: ANN001
        return super().get(str(key).lower(), default)

    def __contains__(self, key) -> bool:             # noqa: ANN001
        return super().__contains__(str(key).lower())

    def __getitem__(self, key):                      # noqa: ANN001
        return super().__getitem__(str(key).lower())


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """不自动跟随重定向（我们要断言 302 本身，以及读它带的 Set-Cookie）。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def _req(url: str, *, method: str = "GET", body: dict | None = None,
         cookie: str | None = None, bearer: str | None = None,
         headers: dict | None = None,
         timeout: float = 5.0, follow: bool = False) -> tuple[int, dict, dict]:
    """`cookie` / `bearer` 是本测试的**两个独立凭据通道**；都不传 = 匿名。

    注意：这里用裸 `urlopen`（**无 cookie jar**）—— 规格 §3.8 用例 5 要求
    "Bearer 值当 cookie 用 → 401"必须在无 jar 的前提下测，否则真 cookie 会把用例救活。
    """
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    if body is not None:
        req.add_header("Content-Type", "application/json")
    if cookie:
        req.add_header("Cookie", cookie)
    if bearer is not None:
        req.add_header("Authorization", f"Bearer {bearer}")
    for hk, hv in (headers or {}).items():
        req.add_header(hk, hv)
    try:
        opener = urllib.request.urlopen if follow else _OPENER.open
        with opener(req, timeout=timeout) as r:
            payload = r.read().decode("utf-8") or "{}"
            try:
                parsed = json.loads(payload)
            except json.JSONDecodeError:
                parsed = {"_raw": payload[:80]}
            return r.status, parsed, _CIHeaders(r.headers)
    except urllib.error.HTTPError as e:
        payload = e.read().decode("utf-8") or "{}"
        try:
            parsed = json.loads(payload)
        except json.JSONDecodeError:
            parsed = {"_raw": payload[:80]}
        return e.code, parsed, _CIHeaders(e.headers)


class ServerCase(unittest.TestCase):
    """起一个真服务的最小基类 —— **只提供夹具，不含用例**。

    为什么要拆出来：`RateLimitCase` 把额度压到 3/分钟，若它还继承整套契约用例，
    那些用例会因为**限速**（而非被测性质）变成 429 而假红。夹具与用例集分开后，
    "限速档"就只跑限速用例。
    """

    token = TOKEN
    api_per_minute = 60
    setup_max_failures = 3

    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.data_dir = Path(self._tmp.name)

        # ---- 静态根：**测试自带一个最小站点**，不读仓库里的 `frontend/dist`（Stage 4.5 P0-1）
        #
        # 为什么必须这样：`config/server.toml` 的 `static_root` 是 `frontend/dist`，而那是
        # **构建产物**（.gitignore 里，干净仓库 / CI 上不存在）。以前能跑绿靠的是"本机正好 build 过"，
        # 换台机器就是 clone 下来测试全红（而且只在没 build 的机器上红，最容易被当成环境问题）。
        # 夹具自己造一个临时站点之后，契约（匿名可读 / dotfile 与 `tests/**` 403 / 404 /
        # MIME 表 / HTML no-cache）与"前端有没有构建"彻底解耦。
        self.static_dir = Path(self._tmp.name) / "static-site"
        (self.static_dir / "assets").mkdir(parents=True)
        (self.static_dir / "index.html").write_text(
            '<!doctype html><link rel="stylesheet" href="/assets/app-test1234.css">'
            '<div id="root"></div><script type="module" src="/assets/app-test1234.js"></script>',
            encoding="utf-8")
        (self.static_dir / "assets" / "app-test1234.js").write_text("export const x = 1;\n", encoding="utf-8")
        (self.static_dir / "assets" / "app-test1234.css").write_text(":root{--x:1}\n", encoding="utf-8")

        base = load_config(REPO)
        self.cfg = dataclasses.replace(base, data_dir=str(self.data_dir),
                                       static_root=str(self.static_dir), port=0,
                                       api_per_minute=self.api_per_minute,
                                       setup_max_failures=self.setup_max_failures)
        self.store = Store(self.data_dir)
        self.addCleanup(self.store.close)
        self.store.load_questions([QUESTION])

        self.registry = Registry(REPO, phase="1")
        self.registry.load_all()
        self.bridge = Bridge(self.cfg, self.token, self.store, self.registry)
        # 片 4：起服换成**真 uvicorn 线程**（真端口 + 真 h11 解析，见 tests/server_harness.py）
        self.app = create_app(self.cfg, self.bridge)
        self.server = LiveServer(self.app)
        self.server.start()
        self.port = self.server.port
        self.addCleanup(self.server.stop)

    # ---- 工具
    def url(self, path: str) -> str:
        return f"http://127.0.0.1:{self.port}{path}"

    @property
    def cookie(self) -> str:
        return f"{self.cfg.cookie_name}={session_value(self.token)}"

    @property
    def bearer(self) -> str:
        """服务间凭据 —— 用**与服务器同一个函数**派生（规格 §3.8 用例 14 的保真要求）。"""
        return agent_value(self.token)


class APITestCase(ServerCase):
    """默认额度下的完整契约用例集（继承 ServerCase 的夹具）。"""

    # ---- ① 鉴权门
    def test_01_api_requires_cookie(self) -> None:
        status, body, _ = _req(self.url("/api/state"))
        self.assertEqual(status, 401, body)

    def test_01b_cookie_slides_on_use(self) -> None:
        """滑动续期：已鉴权请求要带回新的 Set-Cookie（永久鉴权的关键）。"""
        status, _, headers = _req(self.url("/api/state"), cookie=self.cookie)
        self.assertEqual(status, 200)
        cookie = headers.get("Set-Cookie", "")
        self.assertIn(self.cfg.cookie_name, cookie, "已鉴权请求应顺带续期 cookie")
        self.assertIn("Max-Age=", cookie)

    def test_02_with_cookie_ok(self) -> None:
        status, body, _ = _req(self.url("/api/state"), cookie=self.cookie)
        self.assertEqual(status, 200)
        self.assertIn("server_version", body)

    # ---- ② 静态面与 403 规则
    def test_03_static_anonymous_and_403_rules(self) -> None:
        status, _, _ = _req(self.url("/"))
        self.assertEqual(status, 200, "静态入口应匿名可读")
        for path in ("/tests/run-all.js", "/.gitignore", "/js/../.gitignore"):
            with self.subTest(path=path):
                status, _, _ = _req(self.url(path))
                self.assertEqual(status, 403, f"{path} 应 403")
        status, _, _ = _req(self.url("/no-such-file.js"))
        self.assertEqual(status, 404)

    def test_03b_static_mime_types(self) -> None:
        """`_send_file()` 的 MIME 表（ADR-034 的唯一一处后端补丁）。

        为什么这条值得单独钉：这些扩展名**以前没有表项**，一律落 `application/octet-stream`。
        对字体而言后果不是"下载慢"，而是浏览器**静默不应用**该字体 —— 正是 ADR-033 那类
        「符号被静默改掉」的失效模式；对 `.mjs` 则是 ESM 加载器按 MIME 直接拒收。
        落点是**临时静态根**（不往仓库 `web/` 里写测试文件）。
        """
        tmp = Path(self._tmp.name) / "static"
        tmp.mkdir()
        expect = {".woff2": "font/woff2", ".woff": "font/woff", ".ttf": "font/ttf",
                  ".webp": "image/webp", ".mjs": "text/javascript; charset=utf-8"}
        for ext in expect:
            (tmp / f"probe{ext}").write_bytes(b"probe-body")
        self.bridge.static_root = tmp        # 静态面匿名可读，无需凭据
        for ext, ctype in expect.items():
            with self.subTest(ext=ext):
                with urllib.request.urlopen(self.url(f"/probe{ext}"), timeout=5.0) as r:
                    self.assertEqual(r.status, 200)
                    self.assertEqual(r.headers.get("Content-Type"), ctype,
                                     f"{ext} 的 MIME 表项丢了 ⇒ 字体/ESM 会静默失效")
                    self.assertEqual(r.read(), b"probe-body")

    def test_03c_html_no_cache_header(self) -> None:
        """HTML 必须 `Cache-Control: no-cache`（ADR-038）。

        为什么这条值得单独钉：生产 Caddy 对 `/assets/*` 打的是 `immutable` 长缓存，
        而 `index.html` 里引用的 chunk 名带内容哈希 —— 发版后浏览器若拿**旧 HTML**，
        就会去拉已经被删掉的旧 chunk，现象是**整页白屏**（不是"样式没更新"）。
        静态面用**临时静态根**验，所以这条不依赖 `frontend/dist` 是否构建过。
        """
        tmp = Path(self._tmp.name) / "static-html"
        tmp.mkdir()
        (tmp / "index.html").write_text("<!doctype html><title>probe</title>", encoding="utf-8")
        self.bridge.static_root = tmp

        with urllib.request.urlopen(self.url("/"), timeout=5.0) as r:
            self.assertEqual(r.status, 200)
            self.assertEqual(r.headers.get("Cache-Control"), "no-cache",
                             "缺这个头 ⇒ 发版后旧 HTML 会去拉已删除的旧 chunk（白屏）")
            self.assertIn("text/html", r.headers.get("Content-Type", ""))

    def test_03d_static_symlink_escaping_to_sibling_dir_is_403(self) -> None:
        """站点内指向**兄弟目录**的符号链接 → 403（Stage 4.5 P0-2 的回归钉）。

        为什么这条值得单独钉：老写法是 `str(candidate).startswith(str(static_root))`，
        **前缀比较不认目录边界** —— 静态根 `<tmp>/static-site` 时，`<tmp>/static-site-private/secret`
        的字符串确实"startswith"静态根。而 `static_path()` 先 `.resolve()` 展开了软链，
        所以"站点里放一条指向兄弟目录的链接"就能读到站外文件。
        兄弟目录名故意取成静态根的**前缀扩展**，否则这条用例在旧代码上也会绿（假阴性）。
        """
        sibling = Path(self._tmp.name) / "static-site-private"
        sibling.mkdir(exist_ok=True)
        (sibling / "secret.txt").write_text("do-not-serve-me", encoding="utf-8")
        link = self.static_dir / "leak.txt"
        try:
            link.symlink_to(sibling / "secret.txt")
        except (OSError, NotImplementedError):
            self.skipTest("该文件系统不支持符号链接")
        status, body, _ = _req(self.url("/leak.txt"))
        self.assertEqual(status, 403, f"站点内软链指向站外 ⇒ 必须 403，实际 {status}：{body}")
        self.assertNotIn("do-not-serve-me", json.dumps(body))

    def test_03e_head_sends_headers_only(self) -> None:
        """HEAD = GET 的**状态码与头** + 空 body（`curl -I` 的线上验收就靠它）。

        覆盖 `do_HEAD` 曾经缺失的代价：`socketserver` 对未实现的 HEAD 直接回 **501**，
        而监控探活 / 负载均衡默认发的就是 HEAD ⇒ 会被判成"后端挂了"。
        """
        status, body, headers = _req(self.url("/"), method="HEAD")
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Cache-Control"), "no-cache", "HEAD 也要带 no-cache（它头与 GET 一致）")
        self.assertEqual(headers.get("Content-Type"), "text/html; charset=utf-8")
        self.assertGreater(int(headers.get("Content-Length", "0")), 0, "HEAD 必须给出与 GET 相同的长度")
        self.assertEqual(body, {}, "HEAD 不许回 body")

        status, _, headers = _req(self.url("/assets/app-test1234.js"), method="HEAD")
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Content-Type"), "text/javascript; charset=utf-8")

        # 鉴权面同样按 GET 走：匿名 HEAD 也是 401（不是 501、也不是 404）
        status, _, _ = _req(self.url("/api/state"), method="HEAD")
        self.assertEqual(status, 401)

    def test_03f_bridge_refuses_to_start_without_index_html(self) -> None:
        """静态根没有 `index.html` ⇒ 构造期就 `RuntimeError`（fail-closed，Stage 4.5 P0-2）。

        没有这道闸，静态根指错时的表现是"服务 active、日志说起来了、首页 404" ——
        排查方向会被带偏；早炸晚炸只能选早炸。
        """
        empty = Path(self._tmp.name) / "no-index-here"
        empty.mkdir()
        cfg = dataclasses.replace(self.cfg, static_root=str(empty))
        with self.assertRaises(RuntimeError):
            Bridge(cfg, self.token, self.store, self.registry)

    def test_03g_unknown_api_paths_never_fall_through_to_static(self) -> None:
        """未知的 `/api/*` 一律 `404 not_found` —— **不许穿透到静态面**（2026-12-17 回归钉）。

        缺陷原文（架构师复核）：静态兜底路由 `/{full_path:path}` 会吃下**所有**路径，
        所以 `/api/<未知>` 也走静态解析。后果两档：
          · 静态根里恰好有个 `api/` 目录（或将来加了）⇒ **文件真被端出来**（穿透）；
          · `/api/.env` 这种名字 ⇒ 静态面按 dotfile 规则回 **403 forbidden**，
            而旧实现的语义是 `404 not_found`（同一条不存在的路径不该有两种答复）。
        用例**故意**在静态根下造一个 `api/` 目录 + 一个真文件，否则这条会被假阴性放过。
        """
        leak = self.static_dir / "api"
        (leak / "sub").mkdir(parents=True, exist_ok=True)
        (leak / "leak.txt").write_text("SHOULD-NOT-BE-SERVED", encoding="utf-8")
        (leak / ".env").write_text("SECRET=1", encoding="utf-8")
        # `coach-api` 也是个命名空间前缀（单进程挂载之后）—— 2026-12-17 复核 P2
        coach_dir = self.static_dir / "coach-api"
        coach_dir.mkdir(parents=True, exist_ok=True)
        (coach_dir / "leak.txt").write_text("COACH-API-LEAK", encoding="utf-8")

        # ⚠️ 双斜杠 `//api/*` 也要在内：`/{full_path:path}` 收到的是带前导 `/` 的
        #    `/api/leak.txt`，而闸门又因为 `//api/x` 不以 `/api/` 开头整段跳过 ——
        #    两头都不设防（2026-12-17 复核实测 `//api/leak.txt` 直接 200 端出文件）。
        for path in ("/api/leak.txt", "/api/sub/leak.txt", "/api/.env", "/api/nope",
                     "/api/state/deeper",
                     "//api/leak.txt", "//api/.env", "//api/sub/leak.txt", "//api",
                     "//m/leak.txt", "//coach-api/leak.txt", "///coach-api/leak.txt",
                     "/coach-api/leak.txt"):
            with self.subTest(path=path):
                status, body, _ = _req(self.url(path), cookie=self.cookie)
                self.assertEqual(status, 404, f"{path} 必须 404（不是 403、更不是 200）")
                self.assertEqual(body.get("error"), "not_found", f"{path} 的错误体形状也钉住")
                self.assertNotIn("SHOULD-NOT-BE-SERVED", json.dumps(body))
                self.assertNotIn("COACH-API-LEAK", json.dumps(body))

        # 顺带确认这道闸**没把静态面本身弄坏**：`/assets/*` 照旧 200
        status, _, _ = _req(self.url("/assets/app-test1234.js"), cookie=self.cookie)
        self.assertEqual(status, 200, "别把正常静态资源一起掐死")

        # NUL 字节（`/%00`）不该把 `lstat` 的系统调用报错原文回显给匿名请求者
        status, body, _ = _req(self.url("/%00"))
        self.assertEqual(status, 403, f"/%00 应 403：{status} {body}")
        self.assertNotIn("lstat", json.dumps(body, ensure_ascii=False),
                         "底层 lstat 的报错文案不该出现在响应里")

    # ---- ③ /setup
    def test_04_setup_wrong_token_then_rate_limited(self) -> None:
        for i in range(self.setup_max_failures):
            with self.subTest(attempt=i + 1):
                status, body, _ = _req(self.url("/setup?t=wrong"))
                self.assertEqual(status, 401)
                self.assertNotIn("token", json.dumps(body))
        status, body, _ = _req(self.url("/setup?t=wrong"))
        self.assertEqual(status, 429, "第 4 次应被限速（§12.4 ③）")

    def test_05_setup_correct_sets_cookie(self) -> None:
        status, _, headers = _req(self.url(f"/setup?t={self.token}"))
        self.assertEqual(status, 302)
        cookie = headers.get("Set-Cookie", "")
        self.assertIn(self.cfg.cookie_name, cookie)
        for attr in ("HttpOnly", "Secure", "SameSite=Strict", "Max-Age="):
            self.assertIn(attr, cookie)

    # ---- ④⑤⑥ judge
    def test_06_judge_and_attempt_recorded(self) -> None:
        status, body, _ = _req(self.url("/api/judge"), method="POST",
                               body={"qid": QUESTION["id"], "raw_answer": "  -3  ",
                                     "user_ms": 1200, "device": "test"},
                               cookie=self.cookie)
        self.assertEqual(status, 200, body)
        self.assertEqual(body["verdict"], "server_true")
        self.assertIs(body["correct"], True)
        rows = self.store.list_attempts()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["verdict"], "server_true")
        self.assertEqual(rows[0]["correct"], 1)
        self.assertEqual(rows[0]["device"], "test")

    def test_07_judge_attack_case_is_false(self) -> None:
        self.store.load_questions([{**QUESTION, "id": "attack.1", "answer": "1+sqrt(2)"}])
        status, body, _ = _req(self.url("/api/judge"), method="POST",
                               body={"qid": "attack.1", "raw_answer": "1"}, cookie=self.cookie)
        self.assertEqual(status, 200)
        self.assertEqual(body["verdict"], "server_false")

    def test_08_judge_unknown_qid(self) -> None:
        status, body, _ = _req(self.url("/api/judge"), method="POST",
                               body={"qid": "nope", "raw_answer": "1"}, cookie=self.cookie)
        self.assertEqual(status, 404)
        self.assertEqual(body["error"], "unknown_qid")

    def test_09_judge_malformed(self) -> None:
        status, body, _ = _req(self.url("/api/judge"), method="POST",
                               body={"qid": QUESTION["id"]}, cookie=self.cookie)
        self.assertEqual(status, 400)
        self.assertEqual(body["error"], "malformed_request")

    # ---- ⑦ 版本冲突
    def test_10_blob_conflict_returns_latest(self) -> None:
        status, body, _ = _req(self.url("/api/state"), method="PUT",
                               body={"base_version": 0, "data": {"daily": {"updated_at": 5}}},
                               cookie=self.cookie)
        self.assertEqual(status, 200)
        self.assertEqual(body["server_version"], 1)
        status, body, _ = _req(self.url("/api/state"), method="PUT",
                               body={"base_version": 0, "data": {"daily": {"updated_at": 9}}},
                               cookie=self.cookie)
        self.assertEqual(status, 409)
        self.assertEqual(body["latest"]["server_version"], 1)

    # ---- ⑩ 模块路由（phase 门）
    def test_10b_daily_questions_payload(self) -> None:
        """题库端点：替代 fork 的 data-questions.js（BOUNDARY §0 的替换裁定）。"""
        status, body, _ = _req(self.url("/api/daily"), cookie=self.cookie)
        self.assertEqual(status, 200, body)
        qs = body.get("questions")
        self.assertIsInstance(qs, list)
        self.assertGreaterEqual(len(qs), 1, "题库非空（test_07 已灌 2 题）")
        for f in ("id", "kid", "type", "stem", "options", "answer", "difficulty", "answerType"):
            self.assertIn(f, qs[0])
        self.assertEqual(qs[0]["answerType"], QUESTION["answer_type"],
                         "ADR-029：题型必须下发 —— 前端靠它区分「选择题 / 填空 / 语料题自评」")
        # ADR-026：题单每题还要带「它在哪、练没练过」—— agent 靠这几个字段分堆，
        # 光有 kid 码它分不出科目（实测按题号前缀猜还猜错了）。
        for f in ("chapter", "subject", "kidTitle", "done", "wrong"):
            self.assertIn(f, qs[0])
        # 同一天同一批：两次请求顺序与内容一致（确定性）
        _, body2, _ = _req(self.url("/api/daily"), cookie=self.cookie)
        self.assertEqual([q["id"] for q in qs], [q["id"] for q in body2["questions"]])
        # 未登录拿不到题库
        status_noauth, _, _ = _req(self.url("/api/daily"))
        self.assertEqual(status_noauth, 401)

    def test_10c_daily_carries_where_and_progress(self) -> None:
        """ADR-026 的行为面：科目/章/考点人话要对 ✓，作答状态要按**该用户**算 ✓。"""
        self.store.load_kp([{"id": "c1n1", "title": "两个重要极限（一）",
                             "chapter": "第一章 函数、极限与连续", "subject": "calculus",
                             "exam": "all", "related": None}])
        _, body, _ = _req(self.url("/api/daily"), cookie=self.cookie)
        q = body["questions"][0]
        self.assertEqual((q["subject"], q["chapter"], q["kidTitle"]),
                         ("calculus", "第一章 函数、极限与连续", "两个重要极限（一）"))
        self.assertEqual((q["done"], q["wrong"]), (False, False), "没做过的题不能显示成做过")

        # 判错一次（判定的唯一入口是 /api/judge，这里直接把判决喂给 store）
        self.store.record_attempt(qid=QUESTION["id"], kid="c1n1",
                                  result={"verdict": "server_false", "correct": False})
        _, body2, _ = _req(self.url("/api/daily"), cookie=self.cookie)
        self.assertEqual((body2["questions"][0]["done"], body2["questions"][0]["wrong"]),
                         (True, True), "做过且从没做对过 ⇒ wrong=True")

        # 红线不变：agent 身份仍拿不到 answer，但**这些元数据要给**（否则它没法分堆）
        _, agent_body, _ = _req(self.url("/api/daily"), bearer=self.bearer)
        aq = agent_body["questions"][0]
        self.assertIsNone(aq.get("answer"), "agent 不得拿到答案（ADR-016 决策 4）")
        self.assertEqual((aq["subject"], aq["chapter"], aq["kidTitle"]),
                         ("calculus", "第一章 函数、极限与连续", "两个重要极限（一）"))
        self.assertEqual((aq["done"], aq["wrong"]), (True, True))

    def test_10e_daily_prefers_the_agent_plan(self) -> None:
        """ADR-027：agent 排的题单**优先** —— 顺序照 plan、**不补位**，并带上来源元信息。"""
        second = dict(QUESTION, id="linalg.det.3x3.b", difficulty=3)
        self.store.load_questions([second])
        today = date.today().isoformat()

        # 没排题 ⇒ 兜底题单（plan.active=False），题还是有的
        _, body, _ = _req(self.url("/api/daily"), cookie=self.cookie)
        self.assertFalse(body["plan"]["active"])
        self.assertGreaterEqual(len(body["questions"]), 1)

        # agent 排两道、**指定顺序** ⇒ 题单就是它（不重排、不补位到 8）
        self.store.put_daily_plan(day=today, rationale="今天补行列式", items=[
            {"qid": second["id"], "reason": "先补这个"}, {"qid": QUESTION["id"], "reason": None}])
        _, body2, _ = _req(self.url("/api/daily"), cookie=self.cookie)
        self.assertTrue(body2["plan"]["active"])
        self.assertEqual((body2["plan"]["count"], body2["plan"]["rationale"]), (2, "今天补行列式"))
        self.assertEqual([q["id"] for q in body2["questions"]], [second["id"], QUESTION["id"]])
        self.assertEqual(body2["questions"][0]["planReason"], "先补这个")

        # 清空 ⇒ 回到兜底；revision **继续前进**（控制台据此认出"题单换了"）
        self.store.put_daily_plan(day=today, items=[])
        _, body3, _ = _req(self.url("/api/daily"), cookie=self.cookie)
        self.assertFalse(body3["plan"]["active"])
        self.assertGreater(body3["plan"]["revision"], body2["plan"]["revision"])

    def test_10f_plan_items_that_left_the_pool_are_skipped(self) -> None:
        """plan 里的题若后来"不能练"了（撤回审核/重灌题库），读面**跳过**它，而不是硬塞给用户。"""
        today = date.today().isoformat()
        second = dict(QUESTION, id="linalg.det.3x3.b", difficulty=3)
        self.store.load_questions([second])
        self.store.put_daily_plan(day=today, items=[{"qid": QUESTION["id"]}, {"qid": second["id"]}])
        self.store.record_provenance([{"qid": QUESTION["id"], "bank": "t", "book_title": "某书",
                                      "page_idx": 1, "bbox": None, "blocks": None,
                                      "number_source": "ocr", "number_evidence": None,
                                      "verify": "unverified", "segment_schema": "corpus_segment@1"}])
        _, body, _ = _req(self.url("/api/daily"), cookie=self.cookie)
        self.assertEqual([q["id"] for q in body["questions"]], [second["id"]],
                         "离开练习池的那道被跳过（不编造、不报错）")

    def test_10g_unexpected_errors_become_5xx_not_disconnects(self) -> None:
        """ADR-030：路由里没接住的异常必须变成**明确状态码**，不许掐断连接。

        实测事故：库被另一个连接锁住时 `POST /api/judge` 静默等 5 秒后连接被关，
        客户端只看到网络错误（重试还会叠加重复记账）——"看起来像网络问题、实际是服务端异常"。
        """
        original = self.bridge.judge_request
        try:
            self.bridge.judge_request = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom"))
            status, body, _ = _req(self.url("/api/judge"), method="POST",
                                   body={"qid": QUESTION["id"], "raw_answer": "-3"}, cookie=self.cookie)
            self.assertEqual((status, body.get("error")), (500, "internal"),
                             "未预期异常 → 500，且正文只有错误码（不回显 payload）")

            self.bridge.judge_request = lambda *a, **k: (_ for _ in ()).throw(
                sqlite3.OperationalError("database is locked"))
            status2, body2, _ = _req(self.url("/api/judge"), method="POST",
                                     body={"qid": QUESTION["id"], "raw_answer": "-3"}, cookie=self.cookie)
            self.assertEqual((status2, body2.get("error")), (503, "locked"), "库忙 → 503（可重试）")
        finally:
            self.bridge.judge_request = original

    def test_10h_symbolic_question_answers_through_http(self) -> None:
        """symbolic 题走真 HTTP：自评取值 → 200 且落账；仍不许断连（缺陷-10）。"""
        sym = dict(QUESTION, id="sym.1", answer_type="symbolic", answer="x^2")
        self.store.load_questions([sym])
        status, body, _ = _req(self.url("/api/judge"), method="POST",
                               body={"qid": "sym.1", "raw_answer": "对"}, cookie=self.cookie)
        self.assertEqual(status, 200, body)
        self.assertEqual((body["verdict"], body["correct"]), ("self_reported", True))
        self.assertEqual(len(self.store.list_attempts(qid="sym.1")), 1, "作答要落账")

        _, state, _ = _req(self.url("/api/state"), cookie=self.cookie)
        self.assertNotIn("attempts", state.get("data", {}), "attempts 仍不进 blob（ADR-007 未破）")

    def test_10j_null_correct_is_pending_not_wrong(self) -> None:
        """三态口径（复核报告 缺陷-10 的缝）：`correct=NULL` = **待自评**，四处消费者都不许算成"错"。

        实测过的现场：同一道题、同一时刻，qbank 列表说"做错了"、详情说"待自评"；
        再自评一次后一次真实作答被计两次、其中一次算错。
        """
        sym = dict(QUESTION, id="sym.pending", answer_type="symbolic", answer="x^2")
        self.store.load_questions([sym])

        # ① 判不了的答案 ⇒ correct=None（待自评）
        status, body, _ = _req(self.url("/api/judge"), method="POST",
                               body={"qid": "sym.pending", "raw_answer": "x^2"}, cookie=self.cookie)
        self.assertEqual(status, 200, body)
        self.assertIsNone(body["correct"])

        # ② store 聚合：pending 单列，wrong **不许**含它
        st = [r for r in self.store.list_attempt_stats(user="owner") if r["qid"] == "sym.pending"][0]
        self.assertEqual((st["n"], st["correct"], st["wrong"], st["pending"]), (1, 0, 0, 1))

        # ③ /api/attempts：totals 有 pending、accuracy 不按它算；recent 如实给 null
        _, att, _ = _req(self.url("/api/attempts"), bearer=self.bearer)
        self.assertEqual((att["totals"]["n"], att["totals"]["wrong"], att["totals"]["pending"]),
                         (1, 0, 1))
        self.assertIsNone(att["totals"]["accuracy"], "一次都没判过 ⇒ 正确率是「没有」，不是 0")
        rec = [r for r in att["recent"] if r["qid"] == "sym.pending"][0]
        self.assertIsNone(rec["correct"], "recent 也要如实给 null（前端据此显示「待自评」）")

        # ④ 题库列表：只有 pending ⇒ **不是**"做错"
        _, qb, _ = _req(self.url("/m/qbank/list"), bearer=self.bearer)
        item = [i for i in qb["items"] if i["qid"] == "sym.pending"][0]
        self.assertTrue(item["done"])
        self.assertFalse(item["wrong"], "待自评 ≠ 做错（这正是那条缝）")

        # ⑤ 再自评「对」⇒ 两次作答 = 一次对 + 一次待自评，**不许**出现"错"
        status2, body2, _ = _req(self.url("/api/judge"), method="POST",
                                 body={"qid": "sym.pending", "raw_answer": "对"}, cookie=self.cookie)
        self.assertEqual((status2, body2["correct"]), (200, True))
        _, att2, _ = _req(self.url("/api/attempts"), bearer=self.bearer)
        self.assertEqual((att2["totals"]["n"], att2["totals"]["correct"],
                          att2["totals"]["wrong"], att2["totals"]["pending"]), (2, 1, 0, 1))
        self.assertEqual(att2["totals"]["accuracy"], 1.0, "正确率只按**判过的**算")

    def test_10k_bad_json_body_is_400_not_silent_empty(self) -> None:
        """假绿面 M6 的补钉：坏 JSON 必须 400（旧行为静默当 `{}` ⇒ 变成"服务端说缺参数"）。"""
        req = urllib.request.Request(self.url("/api/judge"), method="POST",
                                     data=b"{bad json")
        req.add_header("Content-Type", "application/json")
        req.add_header("Cookie", self.cookie)
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                status, payload = r.status, json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            status, payload = e.code, json.loads(e.read() or b"{}")
        self.assertEqual(status, 400, payload)
        self.assertIn("error", payload)

    def test_10l_double_response_is_prevented(self) -> None:
        """假绿面 M7 的补钉：「响应已发出、随后又抛异常」时，不许写第二个响应污染连接。

        构造法（片 4 换成 ASGI 版）：把 `/api/state` 那条路由的 **ASGI 端点**换成
        "先发 `http.response.start` + body、再抛 `OperationalError`" ⇒
        `RequestContextMiddleware` 见到"已经发过头"就**不能再发第二个响应**，
        客户端拿到的仍是那第一个 200（而不是 503）。
        """
        from starlette.routing import Route

        payload = b'{"first": true}'

        class _Naughty:
            """⚠️ 必须是**类**（实例是 ASGI app）。`Route` 对"函数"会当成
            `request → Response` 的端点包一层 `request_response` —— 传个
            `async def (scope, receive, send)` 进去会被当端点调、返回 None，
            然后 500（片 4 实测踩的一次）。"""

            async def __call__(self, scope, receive, send):     # noqa: ANN001
                await send({"type": "http.response.start", "status": 200, "headers": [
                    (b"content-type", b"application/json; charset=utf-8"),
                    (b"content-length", str(len(payload)).encode()),
                ]})
                await send({"type": "http.response.body", "body": payload})
                raise sqlite3.OperationalError("database is locked")

        naughty = _Naughty()

        # 插到最前面（Starlette 每请求都重新匹配 `routes`，运行期插一条是安全的）：
        # FastAPI 1.x 把 include_router 的结果包成 `_IncludedRouter`，掏内部再去改
        # 那条 route 的 `.app` 是碰私有结构 —— 直接在前面多加一条 ASGI 路由更干净。
        probe = Route("/api/state", naughty, methods=["GET", "HEAD"])
        self.app.router.routes.insert(0, probe)
        try:
            status, body, _ = _req(self.url("/api/state"), cookie=self.cookie)
            self.assertEqual((status, body.get("first")), (200, True),
                             "已发出的响应不许被第二个响应覆盖/污染")
        finally:
            self.app.router.routes.remove(probe)

    def test_10m_base_version_must_be_a_number(self) -> None:
        """显式 `"base_version": null` 是入参错 ⇒ 400；别掉进 `int(None)` 的 500 里。

        缺字段的语义仍然是 -1（契约 G5.2），但 `null` 不是"没给" —— 是给错了。
        """
        for bad in (None, True, [], {}):
            with self.subTest(base_version=bad):
                status, body, _ = _req(self.url("/api/state"), method="POST",
                                       cookie=self.cookie,
                                       body={"base_version": bad, "data": {"x": 1}})
                self.assertEqual(status, 400, f"base_version={bad!r} 应 400，实际 {status}")
                self.assertEqual(body.get("error"), "malformed_request")

        # 缺字段仍是 -1（老契约 G5.2）：库在 v0 ⇒ 与 -1 不符 ⇒ **409 + latest**
        status, body, _ = _req(self.url("/api/state"), method="POST", cookie=self.cookie,
                               body={"data": {"x": 1}})
        self.assertEqual(status, 409, f"缺 base_version 应照旧当 -1（⇒409）：{status} {body}")
        self.assertEqual(body.get("error"), "conflict")

    def test_10n_judge_is_browser_only(self) -> None:
        """`POST /api/judge` 只给 browser 身份（ADR-062）—— 它是**答案面**的门。

        缺陷原文（2026-12-17 复核 P1-4，重构前既有）：持任意 agent Bearer 调它就拿到
        `canonical`；即便剥掉 `canonical`，也能靠反复提交选项看 `correct` 枚举答案、
        并污染 `attempts`。进程内教练链路本来就不调它，前端两条实现走浏览器身份。
        """
        before = self.bridge.attempts_summary(days=30, limit=500, user="owner")

        # agent 凭据（实例级那把）⇒ 403，且**不落账**
        status, body, _ = _req(self.url("/api/judge"), method="POST", bearer=self.bearer,
                               body={"qid": QUESTION["id"], "raw_answer": "-3"})
        self.assertEqual(status, 403, f"agent 不该能调 /api/judge：{status} {body}")
        self.assertEqual(body.get("error"), "forbidden")
        self.assertNotIn("canonical", body, "403 的响应体里不许夹带任何答案字段")
        after = self.bridge.attempts_summary(days=30, limit=500, user="owner")
        self.assertEqual(after["totals"]["n"], before["totals"]["n"],
                         "被拒的请求不许写 attempts")

        # 空体 + agent 凭据：403 先于读体（与 429→401→400 的次序一致，不给 400）
        status, body, _ = _req(self.url("/api/judge"), method="POST", bearer=self.bearer,
                               body={})
        self.assertEqual(status, 403, f"agent + 空体也应 403（不是 400）：{status} {body}")

        # 浏览器身份照旧 200 且带 canonical（前端依赖这个）
        status, body, _ = _req(self.url("/api/judge"), method="POST", cookie=self.cookie,
                               body={"qid": QUESTION["id"], "raw_answer": "-3"})
        self.assertEqual(status, 200, f"浏览器判分不能坏：{status} {body}")
        self.assertIn("canonical", body)

    def test_10d_daily_difficulty_uses_effective_value(self) -> None:
        """口径一致：题单的 `difficulty` = **生效值**（agent 判定优先），与题库页同源。

        这是上线实测抓出来的坑：原生列 `questions.difficulty` 大面积为空（实测 6071/6120），
        而 `agent_difficulty` 覆盖 6022 道 ⇒ 只看原生列会让 agent 在题单里看到"难度没标"，
        而**同一批题**在题库页明明有难度 —— 两处真值。
        """
        _, body, _ = _req(self.url("/api/daily"), cookie=self.cookie)
        q = body["questions"][0]
        self.assertEqual((q["difficulty"], q["difficultyBase"], q["difficultySource"]),
                         (2, 2, "question"), "没有 agent 判定时，题库原生值就是生效值")

        self.store.record_difficulty(qid=QUESTION["id"], difficulty=4,
                                     reason="先配方再用夹逼", src="dsh")
        _, body2, _ = _req(self.url("/api/daily"), cookie=self.cookie)
        q2 = body2["questions"][0]
        self.assertEqual((q2["difficulty"], q2["difficultyBase"], q2["difficultySource"]),
                         (4, 2, "agent"), "agent 判定优先，题库原生值只作留痕")

    def test_11_module_rpc_phase_gating(self) -> None:
        status, body, _ = _req(self.url("/m/review/sync"), method="POST", body={},
                               cookie=self.cookie)
        self.assertEqual(status, 404, "phase 2a 的模块在 Phase 1 不该被装载")

    # ---- ⑩ 服务间凭据（ADR-015 决策 3；规格 §3.8 用例 1–16）
    def test_14_bearer_ok_and_no_cookie_back(self) -> None:
        """规格 §3.8 用例 3 + **11**：正确 Bearer → 200，且响应**不含 Set-Cookie**。

        用例 11 是**唯一能测出 B2 的用例**：滑动续期若无条件置位，持 agent 凭据者
        一次成功请求就能读到浏览器会话值（§3.2「互不可替代」单向失效）。
        """
        status, body, headers = _req(self.url("/api/state"), bearer=self.bearer)
        self.assertEqual(status, 200, body)
        self.assertNotIn("Set-Cookie", headers, "agent 路径不得收到浏览器会话 cookie")
        self.assertEqual(self.bridge.agent_value, agent_value(self.token),
                         "用例 14 保真：两边派生必须逐字相等")

    def test_15_wrong_bearer_is_401(self) -> None:
        """规格 §3.8 用例 2（另覆盖"形状不符"的四种头）。"""
        for bad in ("", "x", self.bearer[:-1], self.bearer.upper()):
            with self.subTest(bad=bad[:8]):
                status, _, _ = _req(self.url("/api/state"), bearer=bad)
                self.assertEqual(status, 401)

    def test_16_domain_separation_both_directions(self) -> None:
        """规格 §3.8 用例 4 + 5：cookie 值当 Bearer 用 → 401；Bearer 值当 cookie 用 → 401。"""
        status, _, _ = _req(self.url("/api/state"), bearer=session_value(self.token))
        self.assertEqual(status, 401, "浏览器会话值不得能当服务间凭据")
        status, _, _ = _req(self.url("/api/state"),
                            cookie=f"{self.cfg.cookie_name}={self.bearer}")
        self.assertEqual(status, 401, "服务间凭据不得能当 cookie（客户端无 jar）")

    def test_17_setup_lockout_blocks_correct_token(self) -> None:
        """规格 §3.8 用例 15（**专测 B4 那条静默失效**）。

        失败计数与锁定检查若用了不同的键，锁**永不命中**且无报错 —— 这里断言
        "锁定期内连正确 token 也 429"；若实现改成了 `ip:<ip>` 而写入侧仍是裸 IP，
        本用例会看到 302/401。
        """
        for _ in range(self.setup_max_failures):
            _req(self.url("/setup?t=wrong"))
        status, _, _ = _req(self.url(f"/setup?t={self.token}"))
        self.assertEqual(status, 429, "锁定期内正确 token 也必须 429（否则两侧键不对称）")


class RateLimitCase(ServerCase):
    # ⚠️ 继承 ServerCase 而非 APITestCase：本档把额度压到 3/分钟，
    # 跑整套契约用例会让"4 次错凭据都该 401"因限速变 429（假红）。
    api_per_minute = 3

    def test_12_api_rate_limit(self) -> None:
        codes = []
        for _ in range(self.api_per_minute + 1):
            status, _, _ = _req(self.url("/api/state"), cookie=self.cookie)
            codes.append(status)
        self.assertEqual(codes[-1], 429, f"超出 api_per_minute 应 429，实际 {codes}")
        self.assertEqual(codes[0], 200)

    def test_18_buckets_are_independent(self) -> None:
        """规格 §3.8 用例 6 + 7：浏览器桶与 agent 桶**互不挤爆**（同 IP 下也一样）。

        这是分桶维度必须换的直接原因：部署态 `client_address` 恒为 `127.0.0.1`
        （Caddy 反代在后），按 IP 分桶 = 全站共享一个桶。
        """
        for _ in range(self.api_per_minute):
            self.assertEqual(_req(self.url("/api/state"), cookie=self.cookie)[0], 200)
        self.assertEqual(_req(self.url("/api/state"), cookie=self.cookie)[0], 429,
                         "浏览器桶应已打满")
        self.assertEqual(_req(self.url("/api/state"), bearer=self.bearer)[0], 200,
                         "浏览器桶满不得影响 agent 桶")
        for _ in range(self.api_per_minute - 1):
            self.assertEqual(_req(self.url("/api/state"), bearer=self.bearer)[0], 200)
        self.assertEqual(_req(self.url("/api/state"), bearer=self.bearer)[0], 429)

    def test_19_unverified_bearer_does_not_buy_new_buckets(self) -> None:
        """规格 §3.8 用例 12（**测 B1**）：未验证的 Bearer 随便换值 ⇒ 桶数**不增长**。"""
        for i in range(self.api_per_minute + 2):
            status, _, _ = _req(self.url("/api/state"), bearer=f"bogus-{i}")
            self.assertIn(status, (401, 429), "未鉴权请求不该拿到数据")
        keys = self.bridge.limiter.api_bucket_ids()
        self.assertEqual(keys, ["ip:127.0.0.1"], f"未鉴权者换头不得换桶，实际 {keys}")

    def test_20_bucket_keys_carry_no_credential(self) -> None:
        """规格 §3.8 用例 10：桶键里**不含凭据原文**（限速表会被 dump/日志化）。"""
        self.assertEqual(_req(self.url("/api/state"), bearer=self.bearer)[0], 200)
        keys = self.bridge.limiter.api_bucket_ids()
        self.assertEqual(len(keys), 1, f"一次 agent 请求应只建一个桶：{keys}")
        self.assertTrue(keys[0].startswith("agent:"), keys)
        for secret in (self.token, self.bearer, session_value(self.token)):
            self.assertNotIn(secret, keys[0])


class RotatedTokenCase(APITestCase):
    """规格 §3.8 用例 8 + 13：轮换 token ⇒ **两条凭据同时失效**（派生红利，无独立吊销）。"""

    token = TOKEN + "-rotated"

    def test_21_rotation_kills_both_credentials(self) -> None:
        old_cookie = f"{self.cfg.cookie_name}={session_value(TOKEN)}"
        self.assertEqual(_req(self.url("/api/state"), bearer=agent_value(TOKEN))[0], 401,
                         "旧服务间凭据必须失效")
        self.assertEqual(_req(self.url("/api/state"), cookie=old_cookie)[0], 401,
                         "旧 cookie 必须同时失效（用例 13）")
        self.assertEqual(_req(self.url("/api/state"), bearer=self.bearer)[0], 200)
        self.assertEqual(_req(self.url("/api/state"), cookie=self.cookie)[0], 200)


class CookieDerivationCase(unittest.TestCase):
    def test_13_cookie_survives_restart_but_dies_on_rotation(self) -> None:
        old = session_value(TOKEN)
        self.assertEqual(old, session_value(TOKEN), "同 token 必须派生出同值（重启不掉登录）")
        self.assertNotEqual(old, session_value(TOKEN + "x"), "换 token 必须换派生值（轮换即失效）")

    def test_22_domain_separation_is_structural(self) -> None:
        """两域**结构上**不可能相等（msg 不同）—— 域分离不靠"约定"，靠派生式本身。"""
        self.assertNotEqual(session_value(TOKEN), agent_value(TOKEN), "两条凭据必须不同值")
        self.assertNotEqual(agent_value(TOKEN), agent_value(TOKEN + "x"), "轮换 ⇒ 服务间凭据也变")
        self.assertEqual(agent_value(TOKEN), agent_value(TOKEN), "同 token 同域必须稳定（可离线重算）")


if __name__ == "__main__":
    unittest.main(verbosity=2)


class AgentReadSurfaceCase(APITestCase):
    """ADR-016：只读端点 + 服务端分层剥答案（agent 拿不到 answer/analysis）。"""

    def test_30_kp_readonly(self) -> None:
        status, body, _ = _req(self.url("/api/kp"), bearer=self.bearer)
        self.assertEqual(status, 200, body)
        self.assertEqual(body["schemaVersion"], 1)
        self.assertIsInstance(body["items"], list)

    def test_31_attempts_aggregate_no_stem_no_seconds(self) -> None:
        _req(self.url("/api/judge"), method="POST",
             body={"qid": QUESTION["id"], "raw_answer": "-3"}, cookie=self.cookie)
        status, body, _ = _req(self.url("/api/attempts?days=7&limit=10"), bearer=self.bearer)
        self.assertEqual(status, 200, body)
        self.assertEqual(body["totals"]["n"], 1)
        self.assertEqual(body["totals"]["correct"], 1)
        self.assertEqual(body["window"]["days"], 7)
        row = body["recent"][0]
        self.assertEqual(row["qid"], QUESTION["id"])
        self.assertIn("day", row, "时间必须降到天")
        self.assertNotIn("ts", row, "不给秒级时间戳（否则能还原作息）")
        blob = json.dumps(body, ensure_ascii=False)
        self.assertNotIn(QUESTION["answer"], blob)
        self.assertNotIn("analysis", blob)

    def test_32_agent_gets_no_answer_from_daily(self) -> None:
        status, agent_body, _ = _req(self.url("/api/daily"), bearer=self.bearer)
        self.assertEqual(status, 200)
        self.assertEqual(agent_body["questions"][0].get("answer"), None,
                         "agent 身份不得拿到 answer（服务端分层，ADR-016 决策 4）")
        status, browser_body, _ = _req(self.url("/api/daily"), cookie=self.cookie)
        self.assertEqual(status, 200)
        self.assertEqual(browser_body["questions"][0]["answer"], QUESTION["answer"],
                         "浏览器仍要拿到答案（控制台判分依赖它）")

    def test_33_attempts_rejects_bad_params(self) -> None:
        status, body, _ = _req(self.url("/api/attempts?days=abc"), bearer=self.bearer)
        self.assertEqual(status, 400, body)


class BridgePrincipalAdminCase(ServerCase):
    """`Bridge._principal` 必须与 middleware 那条路**同口径**地判 admin（ADR-071 顺手补的）。

    此前 `Bridge._principal` 调 `resolve_principal` 时没传 `admin_group` ⇒ 这条路判出的
    Principal **永远 `admin=False`**，而 `DrillGateMiddleware` 那条路是带组的。
    今天没有调用方读这个 `admin`，但"两条路判同一件事给出不同答案"本身就是雷 ——
    这条用例就是让那颗雷没法再回来。
    """

    def test_60_bridge_principal_honours_admin_group(self):
        from bridge.auth import AuthContext

        def ctx(groups: frozenset[str]) -> AuthContext:
            return AuthContext(cookies={}, authorization="", client_ip="127.0.0.1",
                               remote_user="someone", remote_groups=groups)

        self.assertTrue(self.bridge._principal(ctx(frozenset({"admins"}))).admin,
                        "Remote-Groups 里有 admins ⇒ admin=True（与中间件同口径）")
        self.assertFalse(self.bridge._principal(ctx(frozenset({"members"}))).admin)
        self.assertEqual(self.cfg.admin_group, "admins",
                         "判据的组名来自 config（单源），别在调用的地方写死")


class DailyExamScopeCase(ServerCase):
    """`?exam=` —— 每日题单按考试轨道收窄考纲（ADR-071）。

    复核点名的**第 1 天就会撞到的产品 Bug**：设置里选了「数学二」，今日题单照样推概率论。
    这组用例把它钉死：数二拿不到 `m1,m3` 的考点题；数一拿得到；不传 `exam` 行为不变；
    认不出的值 **fail-closed 400**（不是静默当"不过滤"）。
    """

    def setUp(self) -> None:
        super().setUp()
        self.store.load_kp([
            {"id": "c1n1", "title": "极限（全科）", "chapter": "第一章 函数、极限与连续",
             "subject": "calculus", "exam": "all", "related": None},
            {"id": "p1n1", "title": "随机事件（数一/数三）", "chapter": "第七章 随机事件",
             "subject": "prob", "exam": "m1,m3", "related": None},
        ])
        # 再加一道概率题（原夹具那道 linalg 题的 kid=c1n1 已在库里）
        self.store.load_questions([{"id": "prob.event.a", "kid": "p1n1", "type": "single",
                                    "answer_type": "rational", "stem": "概率题",
                                    "options": None, "answer": "1/2", "analysis": None,
                                    "difficulty": 2, "source": "test"}])

    def _qids(self, query: str) -> list[str]:
        status, body, _ = _req(self.url("/api/daily" + query), cookie=self.cookie)
        self.assertEqual(status, 200, body)
        return [q["id"] for q in body["questions"]]

    def test_50_math2_never_gets_probability(self) -> None:
        self.assertIn("prob.event.a", self._qids(""), "不带 exam ⇒ 全范围（含概率题）")
        self.assertIn("prob.event.a", self._qids("?exam=math1"), "数一含概率论")
        self.assertNotIn("prob.event.a", self._qids("?exam=math2"),
                         "★ 数二不该拿到 `m1,m3` 考点的题（复核点名的那个 Bug）")
        self.assertEqual(self._qids("?exam=math2"), [QUESTION["id"]], "剩下的仍要照常出题")

    def test_51_unknown_exam_is_400_not_silently_ignored(self) -> None:
        status, body, _ = _req(self.url("/api/daily?exam=math9"), cookie=self.cookie)
        self.assertEqual(status, 400, body)
        self.assertEqual(body["error"], "malformed_request")
        # 空串 = 未传（不是 400）—— query 串里 `?exam=` 常见于前端拼参数
        status, _, _ = _req(self.url("/api/daily?exam="), cookie=self.cookie)
        self.assertEqual(status, 200)

    def test_52_exam_does_not_relax_the_answer_boundary(self) -> None:
        """带 `exam` 时 agent 身份**仍然**拿不到 answer（答案分层没被新参数撬开）。"""
        status, body, _ = _req(self.url("/api/daily?exam=math1"), bearer=self.bearer)
        self.assertEqual(status, 200, body)
        self.assertIsNone(body["questions"][0].get("answer"))

    def test_53_plan_items_outside_the_syllabus_are_skipped(self) -> None:
        """agent 排的题单里有超纲题 ⇒ 那道题**被跳过**（而不是塞给数二的人）。"""
        today = date.today().isoformat()
        self.store.put_daily_plan(day=today, user="owner", src="agent",
                                  items=[{"qid": "prob.event.a"}, {"qid": QUESTION["id"]}])
        qids = self._qids("?exam=math2")
        self.assertEqual(qids, [QUESTION["id"]], "超纲的那道不进题单，另一道照排")
        self.assertEqual(self._qids("?exam=math1"), ["prob.event.a", QUESTION["id"]],
                         "数一两条都在（顺序即 plan 顺序）")


class QBankSurfaceCase(ServerCase):
    """ADR-017：题库浏览走**模块路由** `/m/qbank/*`（不是新端点）。

    这里只测"路由这一层"的三件事：凭据门是否覆盖它、**查询串是否真的进了 payload**、
    以及详情页是否**结构上**拿不到答案。聚合逻辑本身的用例在 `test_qbank_module.py`。

    继承 `ServerCase`（**只取夹具**）而不是 `APITestCase` —— 后者带着整套契约用例，
    继承它会让那 17 条在本类里再跑一遍（`ServerCase` 的注释里正是为这类事拆的夹具）。
    """

    def setUp(self) -> None:
        super().setUp()
        # QUESTION.kid = c1n1 ⇒ 归到 calculus（不建 kp 的话每题都是 unknown，筛选就测不出东西）
        self.store.load_kp([{"id": "c1n1", "title": "数列极限的定义",
                             "chapter": "第一章 函数、极限与连续", "subject": "calculus",
                             "exam": "all", "related": None}])

    def test_40_module_route_behind_credential_gate(self) -> None:
        status, body, _ = _req(self.url("/m/qbank/list"))
        self.assertEqual(status, 401, "模块路由与 /api/* 同待遇：无凭据必 401")
        self.assertEqual(body["error"], "unauthorized")

    def test_41_list_for_browser_has_no_answer(self) -> None:
        status, body, _ = _req(self.url("/m/qbank/list"), cookie=self.cookie)
        self.assertEqual(status, 200, body)
        self.assertEqual([i["qid"] for i in body["items"]], [QUESTION["id"]])
        blob = json.dumps(body, ensure_ascii=False)
        self.assertNotIn('"answer"', blob)
        self.assertNotIn('"analysis"', blob)
        self.assertNotIn(QUESTION["answer"], blob)

    def test_42_query_string_reaches_module_payload(self) -> None:
        """**回归用例（ADR-017 决策 6）**：原实现只把 JSON body 当入参，
        模块 README 写的 `GET …?subject=` 形态下查询串会被静默丢弃 ——
        那样这条 URL 会返回 1 条（筛选失效），而不是 0 条。"""
        status, hit, _ = _req(self.url("/m/qbank/list?subject=calculus"), cookie=self.cookie)
        self.assertEqual(status, 200, hit)
        self.assertEqual(len(hit["items"]), 1)
        status, miss, _ = _req(self.url("/m/qbank/list?subject=linear"), cookie=self.cookie)
        self.assertEqual(status, 200, miss)
        self.assertEqual(miss["items"], [], "筛选参数没进 payload 时这里会是 1 条（假绿）")

    def test_43_detail_keeps_stem_strips_answer(self) -> None:
        status, body, _ = _req(self.url(f"/m/qbank/detail?qid={QUESTION['id']}"),
                               bearer=self.bearer)
        self.assertEqual(status, 200, body)
        self.assertEqual(body["question"]["stem"], QUESTION["stem"])
        self.assertNotIn('"answer"', json.dumps(body, ensure_ascii=False))
        # 未知题号 → 404（URL 必须是 ASCII：urllib 不做百分号编码，中文要自己 encode）
        status, body, _ = _req(self.url("/m/qbank/detail?qid=no-such-qid"), cookie=self.cookie)
        self.assertEqual(status, 404)
        self.assertEqual(body["error"], "no_such_rpc")

    def test_44_detail_reflects_attempt_day_only(self) -> None:
        _req(self.url("/api/judge"), method="POST",
             body={"qid": QUESTION["id"], "raw_answer": QUESTION["answer"]}, cookie=self.cookie)
        status, body, _ = _req(self.url(f"/m/qbank/detail?qid={QUESTION['id']}"),
                               cookie=self.cookie)
        self.assertEqual(status, 200, body)
        self.assertTrue(body["done"])
        self.assertTrue(body["correct"])
        self.assertIn("day", body["attempts"][0])
        self.assertNotIn("ts", body["attempts"][0])

    def test_45_set_difficulty_is_gated_and_persists(self) -> None:
        """ADR-018：**唯一的写 rpc** —— 也要过凭据门（`/m/*` 与 `/api/*` 同待遇）。"""
        body = {"qid": QUESTION["id"], "difficulty": 4, "reason": "要用两次配方", "src": "dsh"}
        status, out, _ = _req(self.url("/m/qbank/set_difficulty"), method="POST", body=body)
        self.assertEqual(status, 401, "匿名不得写")

        status, out, _ = _req(self.url("/m/qbank/set_difficulty"), method="POST", body=body,
                              bearer=self.bearer)
        self.assertEqual(status, 200, out)
        self.assertTrue(out["ok"])
        self.assertEqual(out["difficultyBase"], QUESTION["difficulty"])

        status, body2, _ = _req(self.url("/m/qbank/detail?qid=" + QUESTION["id"]), cookie=self.cookie)
        q = body2["question"]
        self.assertEqual((q["difficulty"], q["difficultyBase"], q["difficultySource"]), (4, 2, "agent"))

        # 题库原生那一列没被动（重灌题库不抹 agent 判定）
        row = self.store.conn.execute("SELECT difficulty FROM questions WHERE id = ?",
                                      (QUESTION["id"],)).fetchone()
        self.assertEqual(row["difficulty"], QUESTION["difficulty"])

    def test_46_set_difficulty_bad_params_are_400(self) -> None:
        """模块抛 ValueError → bridge 转 **400**（没有这条映射，模块一报错连接就被掐掉）。"""
        status, body, _ = _req(self.url("/m/qbank/set_difficulty"), method="POST",
                               body={"qid": QUESTION["id"], "difficulty": 9}, cookie=self.cookie)
        self.assertEqual(status, 400, body)
        self.assertEqual(body["error"], "malformed_request")
        status, body, _ = _req(self.url("/m/qbank/set_difficulty"), method="POST",
                               body={"qid": "no-such-qid", "difficulty": 2}, cookie=self.cookie)
        self.assertEqual(status, 404, body)
        self.assertEqual(body["error"], "no_such_rpc")

    def test_47_list_groups_are_chapters(self) -> None:
        status, body, _ = _req(self.url("/m/qbank/list?subject=calculus"), cookie=self.cookie)
        self.assertEqual(status, 200, body)
        self.assertTrue(body["groups"], "栏目页要拿到题目类型（章）分组")
        g = body["groups"][0]
        for f in ("chapter", "total", "done", "mastered", "coverage", "score",
                  "accuracy", "attempts", "kids"):
            self.assertIn(f, g)


class WriteMethodGateCase(ServerCase):
    """写 rpc 的方法闸 + 写方法的 Origin 闸（2026-12-20 安全收口）。

    两条各挡一类 CSRF：
      · `/m/<模块>/<rpc>` 此前四种方法全放行 ⇒ `GET /m/qbank/set_difficulty?…` 能写库
        （一条链接 / 一个 `<img src>` 就行）。现在写 rpc 只许 POST/PUT，其余回 **404**
        （与本仓「方法不对 → 404 不是 405」同口径）。
      · 写方法（POST/PUT/PATCH/DELETE）带了 `Origin` 就必须与 `Host` 同源，否则 **403**。
        缺 `Origin` 放行（curl / 测试 / 同机脚本）；`Origin: null` 一律视为不同源。
    """

    def _difficulty(self, qid: str) -> int:
        row = self.store.conn.execute(
            "SELECT difficulty FROM questions WHERE id = ?", (qid,)).fetchone()
        return int(row["difficulty"])

    def test_48_write_rpc_rejects_get_and_head(self) -> None:
        url = self.url(f"/m/qbank/set_difficulty?qid={QUESTION['id']}&difficulty=4"
                       f"&reason=csrf&src=dsh")
        for method in ("GET", "HEAD"):
            status, body, _ = _req(url, method=method, cookie=self.cookie)
            self.assertEqual(status, 404, f"{method} 打写 rpc 必须是 404：{body}")
        self.assertEqual(self._difficulty(QUESTION["id"]), QUESTION["difficulty"],
                         "被拒的 GET 不许真的写进库")

        # 只读 rpc 仍然 GET 可用（别把读接口一起闸死）
        status, _, _ = _req(self.url("/m/qbank/list?limit=1"), cookie=self.cookie)
        self.assertEqual(status, 200)

        # POST 照旧能写
        status, out, _ = _req(self.url("/m/qbank/set_difficulty"), method="POST",
                              body={"qid": QUESTION["id"], "difficulty": 4,
                                    "reason": "ok", "src": "dsh"}, cookie=self.cookie)
        self.assertEqual(status, 200, out)

    def test_49_write_requires_same_origin_when_origin_present(self) -> None:
        host = f"127.0.0.1:{self.port}"
        body = {"qid": QUESTION["id"], "raw_answer": QUESTION["answer"]}

        # 跨源 Origin ⇒ 403，且**不产生** Set-Cookie（滑动续期只给真通过的写请求）
        status, out, hdrs = _req(self.url("/api/judge"), method="POST", body=body,
                                 cookie=self.cookie,
                                 headers={"Origin": "https://evil.example"})
        self.assertEqual(status, 403, out)
        self.assertIsNone(hdrs.get("set-cookie"))
        self.assertEqual(self._difficulty(QUESTION["id"]), QUESTION["difficulty"])

        # `Origin: null`（沙箱 iframe / 隐私模式）同样拒
        status, out, _ = _req(self.url("/api/judge"), method="POST", body=body,
                              cookie=self.cookie, headers={"Origin": "null"})
        self.assertEqual(status, 403, out)

        # 同源 Origin ⇒ 正常
        status, out, _ = _req(self.url("/api/judge"), method="POST", body=body,
                              cookie=self.cookie,
                              headers={"Origin": f"http://{host}"})
        self.assertEqual(status, 200, out)

        # 不带 Origin ⇒ 放行（curl / 同机脚本 / 测试的默认姿势）
        status, out, _ = _req(self.url("/api/judge"), method="POST", body=body,
                              cookie=self.cookie)
        self.assertEqual(status, 200, out)

        # 写 rpc 也一样：跨源 POST 403
        status, out, _ = _req(self.url("/m/qbank/set_difficulty"), method="POST",
                              body={"qid": QUESTION["id"], "difficulty": 4,
                                    "reason": "x", "src": "dsh"}, cookie=self.cookie,
                              headers={"Origin": "https://evil.example"})
        self.assertEqual(status, 403, out)

        # 读方法不看 Origin（GET 无 Origin 或跨源都照旧）
        status, out, _ = _req(self.url("/m/qbank/list?limit=1"), cookie=self.cookie,
                              headers={"Origin": "https://evil.example"})
        self.assertEqual(status, 200, out)


class SingleQuestionAndSettingsCase(ServerCase):
    """ADR-063：单题面（`/api/question`）与设置写口（`/api/settings`）。

    两条都**只给浏览器会话**（和 `/api/judge` 同一条判据）：
      · `/api/question` 回的是 `answer` + `analysis` ⇒ 给 agent 就是绕开 ADR-016 决策 4；
      · `/api/settings` 改的是人自己的偏好，控制台是唯一编辑面。
    闸门是 fail-closed 的：Bearer（agent）→ **403**，匿名 → **401**（凭据门先挡）。
    """

    def setUp(self) -> None:
        super().setUp()
        self.store.load_kp([{"id": "c1n1", "title": "数列极限的定义",
                             "chapter": "第一章 函数、极限与连续", "subject": "calculus",
                             "exam": "all", "related": None}])

    def test_50_question_gives_answer_only_to_browser(self) -> None:
        url = self.url(f"/api/question?qid={QUESTION['id']}")

        status, body, _ = _req(url, cookie=self.cookie)
        self.assertEqual(status, 200, body)
        q = body["question"]
        self.assertEqual(q["id"], QUESTION["id"])
        self.assertEqual(q["stem"], QUESTION["stem"])
        self.assertEqual(q["answer"], QUESTION["answer"], "浏览器会话该拿得到答案")
        self.assertEqual(q["analysis"], QUESTION["analysis"])
        # 形状与今日题单同一份整形（不是第二套契约）
        self.assertEqual(q["kidTitle"], "数列极限的定义")
        self.assertEqual(q["chapter"], "第一章 函数、极限与连续")
        self.assertEqual(q["subject"], "calculus")
        self.assertIs(q["done"], False)
        self.assertEqual(q["difficultySource"], "question")

        # agent（服务间 Bearer）→ 403，**一个答案字段都不给**
        status, out, _ = _req(url, bearer=self.bearer)
        self.assertEqual(status, 403, out)
        self.assertEqual(out, {"error": "forbidden"})

        # 匿名 → 401（凭据门在前）
        status, out, _ = _req(url)
        self.assertEqual(status, 401, out)
        self.assertEqual(out["error"], "unauthorized")

        # 入参：缺 qid → 400；不存在的 qid → 404
        status, out, _ = _req(self.url("/api/question"), cookie=self.cookie)
        self.assertEqual(status, 400, out)
        status, out, _ = _req(self.url("/api/question?qid=no-such-qid"), cookie=self.cookie)
        self.assertEqual(status, 404, out)
        self.assertEqual(out["error"], "unknown_qid")

        # 作答之后 done/wrong 跟着变（同一份统计口径，不另算）
        _req(self.url("/api/judge"), method="POST",
             body={"qid": QUESTION["id"], "raw_answer": QUESTION["answer"]},
             cookie=self.cookie)
        status, body, _ = _req(url, cookie=self.cookie)
        self.assertEqual(status, 200, body)
        self.assertIs(body["question"]["done"], True)
        self.assertIs(body["question"]["wrong"], False)

    def test_51_settings_put_is_version_checked(self) -> None:
        status, blob, _ = _req(self.url("/api/state"), cookie=self.cookie)
        self.assertEqual(status, 200, blob)
        base = blob["server_version"]

        want = {"examTrack": "math2", "examDate": "2027-12-25", "dailyNew": 3}
        status, out, _ = _req(self.url("/api/settings"), method="PUT",
                              body={"base_version": base, "settings": want},
                              cookie=self.cookie)
        self.assertEqual(status, 200, out)
        self.assertEqual(out["server_version"], base + 1)
        self.assertEqual(out["data"]["settings"], want)

        # 读回：`GET /api/state` 的 settings 段就是它（不是第二份真值）
        status, blob2, _ = _req(self.url("/api/state"), cookie=self.cookie)
        self.assertEqual(status, 200, blob2)
        self.assertEqual(blob2["data"]["settings"], want)

        # 版本仲裁：拿旧版本号再写 → 409 + latest（与 /api/state 同一形状）
        status, out, _ = _req(self.url("/api/settings"), method="PUT",
                              body={"base_version": base, "settings": {"dailyNew": 1}},
                              cookie=self.cookie)
        self.assertEqual(status, 409, out)
        self.assertEqual(out["latest"]["server_version"], base + 1)

        # 入参：settings 不是对象 / base_version 是 bool → 400
        status, out, _ = _req(self.url("/api/settings"), method="PUT",
                              body={"base_version": base + 1, "settings": [1, 2]},
                              cookie=self.cookie)
        self.assertEqual(status, 400, out)
        status, out, _ = _req(self.url("/api/settings"), method="PUT",
                              body={"base_version": True, "settings": {}},
                              cookie=self.cookie)
        self.assertEqual(status, 400, out)

        # 只给浏览器：agent → 403、匿名 → 401；方法不对 → 404（本仓口径）
        status, out, _ = _req(self.url("/api/settings"), method="PUT",
                              body={"base_version": base + 1, "settings": {}},
                              bearer=self.bearer)
        self.assertEqual(status, 403, out)
        status, out, _ = _req(self.url("/api/settings"), method="PUT",
                              body={"base_version": base + 1, "settings": {}})
        self.assertEqual(status, 401, out)
        status, out, _ = _req(self.url("/api/settings"), cookie=self.cookie)
        self.assertEqual(status, 404, out)

        # settings 是 server_authoritative：整块 PUT /api/state 仍然**动不了它**
        status, out, _ = _req(self.url("/api/state"), method="PUT",
                              body={"base_version": base + 1,
                                    "data": {"settings": {"dailyNew": 6}}},
                              cookie=self.cookie)
        self.assertEqual(status, 200, out)
        self.assertEqual(out["data"]["settings"], want,
                         "整块 PUT 必须仍然跳过 settings（否则两台设备互踩）")


class CoachFaceAndPerUserBucketCase(ServerCase):
    """2026-12-20 收口：限速**按用户**（边缘身份）+ 教练面独立限速。

    两件事同一个病因：部署态 `client_address` 恒为 `127.0.0.1`（Caddy 反代在后）。
      · 浏览器桶按 IP ⇒ 全站一个桶：一个人刷满就把所有人挡在 429（评审回件点名）。
        边缘身份（`Remote-User`，只信回环来源）⇒ 桶键改 `user:<sha256[:16]>`（**用户名不进键**）。
      · `/coach-api/*` 在同进程内 mount，但 `GATE_PREFIXES` 不含它 ⇒ **一条限速都没有**。
        现在它只吃限速（凭据门仍归教练自己），桶键加 `coach:` 前缀与研数面分账。
    """

    api_per_minute = 3

    def test_52_edge_identity_is_bucketed_per_user(self) -> None:
        alice = [self.url("/api/state"), {"Remote-User": "alice"}]
        bob = [self.url("/api/state"), {"Remote-User": "bob"}]

        for _ in range(self.api_per_minute):
            status, body, _ = _req(alice[0], headers=alice[1])
            self.assertEqual(status, 200, body)
        self.assertEqual(_req(alice[0], headers=alice[1])[0], 429, "alice 的桶该打满了")

        # ⚠️ 本用例的要害：bob 不该被 alice 的额度连累（按 IP 分桶时这里会 429）
        status, body, _ = _req(bob[0], headers=bob[1])
        self.assertEqual(status, 200, body)

        keys = self.bridge.limiter.api_bucket_ids()
        self.assertEqual(len([k for k in keys if k.startswith("user:")]), 2, keys)
        for key in keys:
            self.assertNotIn("alice", key)
            self.assertNotIn("bob", key)

    def test_53_coach_face_is_rate_limited_in_its_own_bucket(self) -> None:
        statuses = []
        for _ in range(self.api_per_minute + 1):
            status, _, _ = _req(self.url("/coach-api/auth/status"), cookie=self.cookie)
            statuses.append(status)
        self.assertNotEqual(statuses[0], 429, "前几次不该被限速")
        self.assertEqual(statuses[-1], 429, f"教练面必须有上限，实际 {statuses}")

        # 与研数面分账：教练桶打满之后研数面照旧（同一个用户、同一个 IP）
        self.assertEqual(_req(self.url("/api/state"), cookie=self.cookie)[0], 200)

        keys = self.bridge.limiter.api_bucket_ids()
        self.assertTrue(any(k.startswith("coach:") for k in keys), keys)


class RoleGateCase(ServerCase):
    """角色闸（ADR-064）：**跨用户**写只有管理员能调，个人写不受影响。

    判据都是行为：同一个 `POST /m/qbank/set_difficulty`，`Remote-User` 换个人就 403。
    管理员 = `owner`（`zhu` 经 `owner_user` 映射过来，`Principal.admin=True`）。
    """

    def setUp(self) -> None:
        super().setUp()
        self.store.load_kp([{"id": "c1n1", "title": "数列极限的定义",
                             "chapter": "第一章 函数、极限与连续", "subject": "calculus",
                             "exam": "all", "related": None}])

    def test_54_difficulty_write_is_admin_only(self) -> None:
        body = {"qid": QUESTION["id"], "difficulty": 4, "reason": "role-gate", "src": "test"}
        # 普通成员（边缘身份 alice）→ 403，且**没有**写库
        status, out, _ = _req(self.url("/m/qbank/set_difficulty"), method="POST",
                              body=body, headers={"Remote-User": "alice"})
        self.assertEqual(status, 403, out)
        self.assertEqual(out, {"error": "forbidden"})
        row = self.store.conn.execute(
            "SELECT COUNT(*) AS c FROM agent_difficulty").fetchone()
        self.assertEqual(int(row["c"]), 0, "被拒的请求不许留下难度记录")

        # 管理员（zhu → owner，**且** Remote-Groups 里有 admins）→ 200
        status, out, _ = _req(self.url("/m/qbank/set_difficulty"), method="POST",
                              body=body,
                              headers={"Remote-User": "zhu", "Remote-Groups": "admins"})
        self.assertEqual(status, 200, out)

        # 个人写不受影响：成员照旧能写**自己**的复盘（按 `_user` 归属）
        status, out, _ = _req(self.url("/m/coach/note"), method="POST",
                              body={"qid": QUESTION["id"], "kind": "review",
                                    "summary": "alice 的复盘"},
                              headers={"Remote-User": "alice"})
        self.assertEqual(status, 200, out)
        self.assertEqual(out.get("user"), "alice")
        self.assertEqual(len(self.store.list_notes(qid=QUESTION["id"], user="alice")), 1)
        self.assertEqual(len(self.store.list_notes(qid=QUESTION["id"], user="owner")), 0)

        # 读面没有角色闸：成员照样能看题库列表
        status, _, _ = _req(self.url("/m/qbank/list?limit=1"),
                            headers={"Remote-User": "alice"})
        self.assertEqual(status, 200)

    def test_55_feedback_queue_is_admin_only(self) -> None:
        """报错队列是**别人的**备注与题号（评审 #4）：`list` 进 `admin_rpc`。

        2026-12-20 前：普通成员 `GET /m/feedback/list` 能读到全站所有人的
        `user_id` / `qid` / `note` / 时间戳（实测复现）；现在成员 403、管理员照旧能看。
        写（`file`）不受影响 —— 那是**自己**的反馈。
        """
        status, out, _ = _req(self.url("/m/feedback/file"), method="POST",
                              body={"qid": QUESTION["id"], "kind": "stem",
                                    "note": "alice 的私密备注"},
                              headers={"Remote-User": "alice"})
        self.assertEqual(status, 200, out)

        status, out, _ = _req(self.url("/m/feedback/list"),
                              headers={"Remote-User": "alice"})
        self.assertEqual(status, 403, out)
        self.assertEqual(out, {"error": "forbidden"})

        status, out, _ = _req(self.url("/m/feedback/list"),
                              headers={"Remote-User": "zhu",
                                       "Remote-Groups": "admins"})
        self.assertEqual(status, 200, out)
        self.assertEqual(out.get("n"), 1)

    def test_56_remote_user_gets_no_md_session_cookie(self) -> None:
        """边缘身份（`Remote-User`）**不再下发** `md_session`（评审 #5，提权隐患）。

        那张 cookie 的派生值在 cookie 档被判成 `user="owner", admin=True`；
        普通成员拿到它、再从绕过边缘的路径重放 = 直接当 owner（实测 200）。
        纯 cookie 档（dev / 单用户，没有 Remote-User）**照旧**下发 —— 否则本地开发就断粮。
        """
        status, _, hdrs = _req(self.url("/api/state"),
                               headers={"Remote-User": "alice"})
        self.assertEqual(status, 200)
        self.assertIsNone(hdrs.get("set-cookie"),
                          "边缘来的请求不许发 md_session")

        status, _, hdrs = _req(self.url("/api/state"), cookie=self.cookie)
        self.assertEqual(status, 200)
        self.assertIn("md_session", (hdrs.get("set-cookie") or ""),
                      "纯 cookie 档要保留滑动续期")

    def test_57_admin_is_decided_by_remote_groups(self) -> None:
        """ADR-066：管理员 = `Remote-Groups` 里的 `admins`，不是"名字是 zhu"。"""
        body = {"qid": QUESTION["id"], "difficulty": 4, "reason": "group-gate", "src": "test"}
        # zhu 但**没进 admins 组** ⇒ 不是管理员 → 403
        status, out, _ = _req(self.url("/m/qbank/set_difficulty"), method="POST",
                              body=body,
                              headers={"Remote-User": "zhu", "Remote-Groups": "members"})
        self.assertEqual(status, 403, out)
        # 名字不同但进了 admins 组 ⇒ 管理员（写的是**自己**的判定，不串数据）
        status, out, _ = _req(self.url("/m/qbank/set_difficulty"), method="POST",
                              body=body,
                              headers={"Remote-User": "alice", "Remote-Groups": "admins,members"})
        self.assertEqual(status, 200, out)
        # 多个同名 `Remote-Groups` 头（HTTP/2 会拆帧）也要认出 admins
        status, out, _ = _req(self.url("/m/qbank/set_difficulty"), method="POST",
                              body=body,
                              headers={"Remote-User": "zhu", "Remote-Groups": "members, admins"})
        self.assertEqual(status, 200, out)

    def test_58_reserved_proxy_users_are_403(self) -> None:
        """代理送来 `owner` / `local` ⇒ 403（不是"当成历史数据的主人"）。"""
        for name in ("owner", "local"):
            with self.subTest(name=name):
                status, out, _ = _req(self.url("/api/state"),
                                      headers={"Remote-User": name})
                self.assertEqual(status, 403, out)
                self.assertEqual(out, {"error": "forbidden"})
