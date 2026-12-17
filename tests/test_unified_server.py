"""tests/test_unified_server.py —— 片 5 的单进程合流验收（研数 + 教练在同一进程里）。

四组断言，对应施工单第四节：

  ① **进程内适配器与 HTTP 面同构**：同一个 `Bridge` 上，`InProcessMathDrillClient`
     的每个读方法返回的就是 HTTP 端点的那个 body（不是"差不多"，是逐键相等）。
  ② **答案隔离（红线）**：走**注册进 registry 的工具**（模型真正能调的那些）逐个取返回体，
     断言零 `answer` / `analysis` 字段。适配器里 `with_answer=False` 是硬编码，没有参数可传。
  ③ **SSE 不被中间件吞流**：慢上游 + 同时打研数端点。若中间件（或 uvicorn 之前的任何一层）
     缓冲了响应体，首帧会在"整轮结束"之后才到 —— 这里把它变成可断言的**时间差**。
  ④ **SIGTERM 优雅停机**：真进程 + 真信号，超时内退出、退出码 0、没有僵尸。

⚠️ 为什么 SSE 那条必须先于"并发打研数端点"：单进程里 SSE 与研数共用**一个事件循环**，
如果研数路由写成 `async def` 去调同步 `Store`，SSE 会被整段阻塞 —— 那时这条用例会红。
"""

from __future__ import annotations

import asyncio
import dataclasses
import io
import json
import os
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import httpx  # noqa: E402

from bridge.api import Bridge, build_coach_state, create_app, load_config  # noqa: E402
from bridge.coach_adapter import InProcessMathDrillClient  # noqa: E402
from core.registry import Registry  # noqa: E402
from core.store import Store  # noqa: E402
from server_harness import LiveServer  # noqa: E402

TOKEN = "unified-token-not-a-secret-0123456789"

QUESTION = {"id": "linalg.det.3x3.a", "answer_type": "rational", "answer": "-3",
            "stem": "计算三阶行列式的值", "analysis": "按第一行展开",
            "kid": "l1n1", "difficulty": 2, "type": "blank", "source": "generated"}
KP = {"id": "l1n1", "title": "行列式的定义", "chapter": "第八章 行列式",
      "subject": "linear", "exam": "kaoyan", "related": None}


def sse_frames(*parts: str) -> bytes:
    frames = [{"choices": [{"delta": {"content": p}}]} for p in parts]
    frames.append({"choices": [{"finish_reason": "stop", "delta": {}}]})
    return "".join(f"data: {json.dumps(f, ensure_ascii=False)}\n\n" for f in frames).encode() \
        + b"data: [DONE]\n\n"


class _SlowStream(httpx.AsyncByteStream):
    """按帧慢慢吐的上游（`delay` 秒一帧）。**慢**是这条用例的全部意义：
    只有"响应体真的边到边转发"，首帧才会早于整轮结束到达。"""

    def __init__(self, payload: bytes, delay: float) -> None:
        self._frames = [payload[i:i + 64] for i in range(0, len(payload), 64)]
        self._delay = delay

    async def __aiter__(self):
        for frame in self._frames:
            await asyncio.sleep(self._delay)
            yield frame


def _without_since(payload):
    """把 `window.since`（当下的时间戳）剥掉再比 —— 别的字段一个都不许豁免。"""
    out = json.loads(json.dumps(payload, ensure_ascii=False))
    if isinstance(out, dict) and isinstance(out.get("window"), dict):
        out["window"].pop("since", None)
    return out


class UnifiedCase(unittest.IsolatedAsyncioTestCase):
    """单进程：研数 + `/coach-api/*` 同一个 app。"""

    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        tmp = Path(self._tmp.name)
        site = tmp / "site"
        site.mkdir()
        (site / "index.html").write_text("<!doctype html><title>unified</title>", encoding="utf-8")
        (tmp / "data").mkdir()

        # 零配置鉴权：`V2_REQUIRE_PROXY_USER` 置空（按未设处理）⇒ 教练闸门放行
        self._env_backup = {k: os.environ.get(k) for k in
                            ("V2_REQUIRE_PROXY_USER", "V2_ACCESS_TOKEN", "V2_API_KEY")}
        os.environ["V2_REQUIRE_PROXY_USER"] = ""
        os.environ.pop("V2_ACCESS_TOKEN", None)
        os.environ.pop("V2_API_KEY", None)
        self.addCleanup(self._restore_env)

        cfg = dataclasses.replace(load_config(REPO), data_dir=str(tmp / "data"),
                                  static_root=str(site), port=0)
        self.cfg = cfg
        self.store = Store(cfg.data_dir)
        self.addCleanup(self.store.close)
        self.store.load_kp([KP])
        self.store.load_questions([QUESTION])
        registry = Registry(REPO, phase="1")
        registry.load_all()
        self.bridge = Bridge(cfg, TOKEN, self.store, registry)

        self.coach_state = await build_coach_state(cfg, self.bridge)
        # 上游换成"慢慢吐"的假上游（真上游在测试里打不通，也不该被打）
        self.coach_state.http_client = httpx.AsyncClient(
            transport=httpx.MockTransport(self._upstream_handler)
        )
        self.app = create_app(cfg, self.bridge, coach_state=self.coach_state)
        self.server = LiveServer(self.app)
        self.server.start()
        self.addCleanup(self.server.stop)

    def _restore_env(self) -> None:
        for key, value in self._env_backup.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def _upstream_handler(self, request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=_SlowStream(sse_frames(*"答" * 6), 0.15))

    # ---- 工具
    def url(self, path: str) -> str:
        return f"http://127.0.0.1:{self.server.port}{path}"

    def http(self, path: str, *, method: str = "GET", body: dict | None = None,
             cookie: str | None = None, bearer: str | None = None) -> tuple[int, dict]:
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.url(path), data=data, method=method)
        if body is not None:
            req.add_header("Content-Type", "application/json")
        if cookie:
            req.add_header("Cookie", cookie)
        if bearer:
            req.add_header("Authorization", f"Bearer {bearer}")
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                raw = r.read().decode("utf-8") or "{}"
                return r.status, json.loads(raw)
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8") or "{}"
            try:
                return exc.code, json.loads(raw)
            except json.JSONDecodeError:
                return exc.code, {"_raw": raw[:120]}

    @property
    def cookie(self) -> str:
        from bridge.auth import session_value
        return f"{self.cfg.cookie_name}={session_value(TOKEN)}"

    @property
    def bearer(self) -> str:
        from bridge.auth import agent_value
        return agent_value(TOKEN)

    # ---------------------------------------------------------------- ① 同构
    async def test_01_adapter_matches_http_surface(self) -> None:
        """适配器每个读方法 == 对应 HTTP 端点的 body（逐键相等，不是"看着差不多"）。"""
        client = InProcessMathDrillClient(self.bridge)

        # 先造一条作答，让 attempts 有内容（否则比的是两个空壳）
        status, _ = self.http("/api/judge", method="POST", cookie=self.cookie,
                              body={"qid": QUESTION["id"], "raw_answer": "-3"})
        self.assertEqual(status, 200)

        _, state = self.http("/api/state", cookie=self.cookie)
        self.assertEqual(await client.state(), state, "state() 必须与 GET /api/state 同体")
        _, kp = self.http("/api/kp", cookie=self.cookie)
        self.assertEqual(await client.kp(), kp, "kp() 必须与 GET /api/kp 同体")
        _, att = self.http("/api/attempts?days=30", cookie=self.cookie)
        # `window.since` 是"响应生成那一刻"的时间戳（两边各调一次必然差几毫秒）——
        # 与 `tests/contract_diff.py` 的 VOLATILE_KEYS 同一个道理，只剥这一个字段
        self.assertEqual(_without_since(await client.attempts(30)), _without_since(att),
                         "attempts() 必须与 GET /api/attempts 同体（除时间戳）")
        _, daily_agent = self.http("/api/daily", bearer=self.bearer)
        self.assertEqual(await client.daily(), daily_agent,
                         "daily() 必须与 **agent 身份**的 GET /api/daily 同体（都不含答案）")
        _, listing = self.http("/m/qbank/list?limit=2", cookie=self.cookie)
        self.assertEqual(await client.qbank_list({"limit": 2}), listing,
                         "qbank_list() 必须与 /m/qbank/list 同体")
        _, stem = self.http(f"/m/qbank/stem?qid={QUESTION['id']}", cookie=self.cookie)
        self.assertEqual(await client.qbank_stem(QUESTION["id"]), stem,
                         "qbank_stem() 必须与 /m/qbank/stem 同体")

    async def test_02_writes_go_through_and_are_visible_over_http(self) -> None:
        """写操作走适配器 → 在 HTTP 面读得见（同一份库，不是两条路径各写各的）。"""
        client = InProcessMathDrillClient(self.bridge)
        out = await client.set_difficulty(QUESTION["id"], 4, reason="先配方再展开")
        self.assertTrue(out.get("ok"), out)
        out = await client.write_note(QUESTION["id"], "review", "适配器写的复盘", "fixture")
        self.assertTrue(out.get("ok"), out)
        out = await client.write_plan([{"qid": QUESTION["id"], "reason": "适配器排的"}], "fixture")
        self.assertTrue(out.get("ok"), out)

        _, daily = self.http("/api/daily", cookie=self.cookie)
        q = daily["questions"][0]
        self.assertEqual((q["difficulty"], q["difficultySource"]), (4, "agent"),
                         "agent 判定的难度必须立刻反映到 /api/daily（ADR-026 生效值口径）")
        self.assertEqual(q.get("planReason"), "适配器排的", "题单来源必须是 agent 排的那份")
        _, notes = self.http(f"/m/coach/list?qid={QUESTION['id']}", cookie=self.cookie)
        self.assertEqual(notes["n"], 1)

    # ---------------------------------------------------------------- ② 隔离
    async def test_03_no_tool_ever_returns_answer_or_analysis(self) -> None:
        """★ 红线：**工具层**逐个取返回体，零 `answer` / `analysis`。

        为什么不只测适配器：模型能调的只有 registry 里那些工具 ——
        如果哪天有人在工具层把 `qbank_detail` 之类的读口接上来，测适配器是测不出来的。
        """
        registry = self.coach_state.registry
        self.assertGreaterEqual(len(registry), 9, "教练应挂满 9 个工具（8 研数 + math_verify）")

        samples = {
            "math_drill_progress": {},
            "math_drill_today": {},
            "math_drill_review": {"days": 30},
            "math_drill_pick": {"limit": 3},
            "math_drill_stem": {"qid": QUESTION["id"]},
        }
        for name, args in samples.items():
            pair = registry.get(name)
            self.assertIsNotNone(pair, f"缺工具 {name}")
            spec, impl = pair
            # 工具的实参是 spec 上那个 pydantic 模型（模型那边是 JSON，loop 里也是这么调的）
            result = await impl(spec.args_model(**args))
            text = result.content if hasattr(result, "content") else str(result)
            for banned in ("answer", "analysis", "-3", "按第一行展开"):
                self.assertNotIn(banned, text,
                                 f"工具 {name} 的返回体里出现了 `{banned}`（答案隔离被破）")

    async def test_04_adapter_never_takes_with_answer(self) -> None:
        """适配器**没有**把 `with_answer` 变成 True 的入口（结构性，不是靠调用方守规矩）。"""
        import inspect

        for name in ("state", "kp", "attempts", "daily", "qbank_list", "qbank_stem",
                     "set_difficulty", "write_note", "write_plan"):
            sig = inspect.signature(getattr(InProcessMathDrillClient, name))
            self.assertNotIn("with_answer", sig.parameters,
                             f"{name}() 不该有 with_answer 参数")
        payload = await InProcessMathDrillClient(self.bridge).daily()
        blob = json.dumps(payload, ensure_ascii=False)
        self.assertNotIn('"answer"', blob)
        self.assertNotIn('"analysis"', blob)

    # ---------------------------------------------------------------- ③ SSE
    async def test_05_sse_is_not_swallowed_and_drill_stays_responsive(self) -> None:
        """慢上游下：**首帧必须早于整轮结束**到达；同时研数端点照常 200。"""
        status, session = self.http("/coach-api/sessions", method="POST",
                                    body={"title": "单进程"})
        self.assertEqual(status, 200, session)
        sid = session["id"]
        status, created = self.http(f"/coach-api/sessions/{sid}/runs", method="POST",
                                    body={"text": "在三阶行列式里说点什么"})
        self.assertIn(status, (200, 202), created)
        run_id = created["run_id"]

        first_frame_at: float | None = None
        finished_at: float | None = None
        drill_statuses: list[int] = []

        def read_sse() -> None:
            nonlocal first_frame_at, finished_at
            req = urllib.request.Request(
                self.url(f"/coach-api/runs/{run_id}/events?after=0"),
                headers={"Accept": "text/event-stream"})
            with urllib.request.urlopen(req, timeout=30) as resp:
                for raw in resp:
                    line = raw.decode("utf-8", "replace").strip()
                    if not line.startswith("data:"):
                        continue
                    try:
                        obj = json.loads(line[5:])
                    except json.JSONDecodeError:
                        continue
                    if obj.get("data", {}).get("__heartbeat__"):
                        continue
                    if first_frame_at is None:
                        first_frame_at = time.monotonic()
                        # 首帧到手就同时打研数 —— 若事件循环被阻塞在这条流上，这里会超时
                        for path, kw in (("/api/daily", {"cookie": self.cookie}),
                                         ("/api/judge", {"method": "POST",
                                                         "cookie": self.cookie,
                                                         "body": {"qid": QUESTION["id"],
                                                                  "raw_answer": "-3"}}),
                                         ("/m/qbank/list", {"cookie": self.cookie})):
                            drill_statuses.append(self.http(path, **kw)[0])
                    if obj.get("type") == "run_finished":
                        finished_at = time.monotonic()
                        return

        reader = threading.Thread(target=read_sse, daemon=True)
        reader.start()
        for _ in range(300):                      # 最多等 30s
            if finished_at is not None:
                break
            await asyncio.sleep(0.1)
        reader.join(timeout=5)

        self.assertIsNotNone(first_frame_at, "SSE 一帧都没收到（被中间件吞了？）")
        self.assertIsNotNone(finished_at, "没收到 run_finished")
        self.assertLess(first_frame_at, finished_at - 0.3,
                        f"首帧 {first_frame_at} 与终帧 {finished_at} 几乎同时 —— "
                        f"响应体被缓冲了（中间件/代理层），不是实时转发")
        self.assertEqual(drill_statuses, [200, 200, 200],
                         f"SSE 进行中研数端点必须照常 200，实际 {drill_statuses}")

    async def test_06_request_id_is_one_across_response_header_and_both_logs(self) -> None:
        """同一次 `/coach-api/*` 请求：响应头、外层 `http.access`、教练 `http_request`
        必须是**同一个** `request_id`。

        缺陷原文（2026-12-17 复核）：外层自己造了一个 id、教练的日志中间件又造了一个 ——
        于是按响应头 `X-Request-ID` 去 grep 日志，只能匹配到其中一条。
        修法：外层把 id **注入进请求头**给下游（下游认它就不再另造），并以下游设的
        响应头为准回填日志里的 id。
        """
        from coach.logging_setup import configure_logging

        buf = io.StringIO()
        configure_logging(fmt="json", stream=buf)
        self.addCleanup(configure_logging)

        req = urllib.request.Request(self.url("/coach-api/auth/status"))
        with urllib.request.urlopen(req, timeout=20) as resp:
            rid = resp.headers.get("X-Request-ID")
        self.assertTrue(rid, "响应必须带 X-Request-ID")

        rows = []
        for line in buf.getvalue().splitlines():
            line = line.strip()
            if line.startswith("{"):
                try:
                    rows.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
        access = [r for r in rows if r.get("event") == "http.access"
                  and str(r.get("path", "")).startswith("/coach-api")]
        coach = [r for r in rows if r.get("event") == "http_request"
                 and str(r.get("path", "")).startswith("/api/auth")]
        self.assertTrue(access, f"缺一条外层 http.access：{[r.get('event') for r in rows]}")
        self.assertTrue(coach, f"缺一条教练 http_request：{[r.get('event') for r in rows]}")
        self.assertEqual(access[-1].get("request_id"), rid,
                         "响应头与外层日志的 request_id 不是同一个")
        self.assertEqual(coach[-1].get("request_id"), rid,
                         "响应头与教练日志的 request_id 不是同一个（下游另造了一个 id）")


class CoachMountRewriteCase(unittest.IsolatedAsyncioTestCase):
    """`CoachApiMount` 的**路径改写**：`path` 与 `raw_path` 必须一起改对。

    缺陷原文（2026-12-17 架构师复核）：Starlette 1.x 的 `Mount` 不改写 `raw_path`
    （和 `path` 一样，前缀留在 `root_path` 里）。旧写法 `b"/api" + raw` 于是拼出
    `b"/api/coach-api/auth/status"` —— `path` 对了、`raw_path` 错位；任何按
    `raw_path`（ASGI 访问日志 / 代理 / 编码还原）读路径的组件都看到一串不存在的路径。
    """

    async def _rewrite(self, scope: dict) -> dict:
        from bridge.api import CoachApiMount

        seen: dict = {}

        async def capture(child_scope, receive, send):   # noqa: ANN001, ANN202
            seen.update(child_scope)

        await CoachApiMount(capture)(scope, None, None)
        return seen

    @staticmethod
    def _scope(path: str, raw: bytes) -> dict:
        return {"type": "http", "method": "GET", "path": path, "raw_path": raw,
                "root_path": "/coach-api", "app_root_path": "", "headers": []}

    async def test_plain_path(self):
        got = await self._rewrite(self._scope("/coach-api/auth/status",
                                              b"/coach-api/auth/status"))
        self.assertEqual(got["path"], "/api/auth/status")
        self.assertEqual(got["raw_path"], b"/api/auth/status",
                         "raw_path 里还留着 /coach-api 前缀 ⇒ 拼成了 /api/coach-api/…")
        self.assertNotIn(b"/coach-api", got["raw_path"])
        self.assertEqual(got["root_path"], "")

    async def test_percent_encoded_path(self):
        """编码路径：`%20` 等**编码形态**必须原样留在 `raw_path` 里（不能被二次改写）。"""
        got = await self._rewrite(self._scope("/coach-api/sessions/a b/c%2Fd",
                                              b"/coach-api/sessions/a%20b/c%2Fd"))
        self.assertEqual(got["path"], "/api/sessions/a b/c%2Fd")
        self.assertEqual(got["raw_path"], b"/api/sessions/a%20b/c%2Fd")
        self.assertLessEqual(got["raw_path"].count(b"/coach-api"), 0)

    async def test_percent_encoded_prefix_still_strips(self):
        """`%63oach-api` 与 `coach-api` 是同一条路径 —— `raw_path` 的剥法不能靠字面量比。"""
        got = await self._rewrite(self._scope("/coach-api/auth/status",
                                              b"/%63oach-api/auth/status"))
        self.assertEqual(got["path"], "/api/auth/status")
        self.assertEqual(got["raw_path"], b"/api/auth/status",
                         "编码写法下 raw_path 没剥干净（字面量 startswith 不命中）")

    async def test_bare_mount_prefix(self):
        """`/coach-api` 本体（剩余段为空）→ `/api/`。"""
        got = await self._rewrite(self._scope("/coach-api", b"/coach-api"))
        self.assertEqual(got["path"], "/api/")
        self.assertEqual(got["raw_path"], b"/api/")


class UnifiedProcessCase(unittest.TestCase):
    """④ 真进程 + **真 SIGTERM**：优雅停机、退出码 0、不留僵尸。"""

    def test_sigterm_shuts_down_cleanly(self) -> None:
        import contract_diff as CD          # 复用片 1 造的"仓影分身"（真拷贝 bridge/ + 临时配置）

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        token = "sigterm-token-0123456789abcdef"
        shadow = CD.make_shadow(Path(tmp.name) / "shadow", repo=REPO, api_per_minute=1000,
                                setup_max_failures=3, token=token)
        cmd = [sys.executable, "-m", "bridge.api"]
        srv = CD.Server(shadow, cmd, "main")

        # 起来就该能答话（研数 + 教练两条路都通）
        self.assertEqual(CD.send(srv, {"method": "GET", "path": "/api/state",
                                       "auth": "cookie"},
                                CD._build_env(token)).status, 200)
        self.assertEqual(CD.send(srv, {"method": "GET", "path": "/coach-api/auth/status"},
                                CD._build_env(token)).status, 200)

        self.addCleanup(srv.log.close)        # 测试自己开的日志文件要关（否则 ResourceWarning）
        srv.proc.terminate()                  # = SIGTERM
        try:
            code = srv.proc.wait(timeout=20)
        finally:
            if srv.proc.poll() is None:
                srv.proc.kill()
                srv.proc.wait(timeout=5)
        # ⚠️ 退出码是 **-15**（SIGTERM 杀掉的）而不是 0：uvicorn 在优雅收尾**之后**
        #    会把捕获到的信号重新抛给OS（这是它的设计，systemd 那边这才是标准的"停止"）。
        #    所以判据不是 `== 0`，而是"**收尾真的跑完了**" + 没有未处理异常。
        self.assertIn(code, (0, -15), f"退出码异常：{code}；日志尾：{srv.tail_log()}")
        self.assertIn("Application shutdown complete", srv.tail_log(60),
                      "优雅收尾没跑完（lifespan 的 shutdown 没被执行）")
        self.assertIsNotNone(srv.proc.poll(), "进程必须真的退出（不许留僵尸）")
        # ⚠️ 原来的写法是 `assertFalse(条目存在 and 且 stat 不存在)` —— 两个条件里
        #    第二个只要为假，整个表达式就恒假 ⇒ **永真假断言**（僵尸照样绿）。
        #    真判据是"`wait()` 已经把子进程回收掉 ⇒ `/proc/<pid>` 整个消失"；
        #    内核回收有短尾延迟，所以给它 <=5s 的窗口再判死。
        proc_dir = Path(f"/proc/{srv.proc.pid}")
        for _ in range(50):
            if not proc_dir.exists():
                break
            time.sleep(0.1)
        self.assertFalse(proc_dir.exists(),
                         f"/proc/{srv.proc.pid} 还在（子进程没被回收 / 留了僵尸）")
        log = srv.tail_log(80)
        self.assertNotIn("Traceback", log, f"关停路径不该有未处理异常：{log}")


if __name__ == "__main__":
    unittest.main()
