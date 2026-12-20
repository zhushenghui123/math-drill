#!/usr/bin/env python3
"""本地隔离阶梯压测基线（ADR-070）。

## 为什么要有它

在它之前，"这个站能扛多少人"只能靠拍脑袋。第一批同学进来之前，需要四条真实数据：
题库读路径的吞吐、**SQLite 写锁到底在多少写并发开始报 503**（这才是"要不要上 PG"的判据）、
教练并发闸能不能守住、SymPy 子进程闸有没有守住内存。

## 纪律：**它永远只打本机隔离实例**

本脚本**不碰**生产机（`101.43.18.37`）与公网域名。它自己在 `/tmp/md-loadtest-<ts>/` 里
搭一个"临时仓库根"：`bridge/ core/ modules/ …` 是软链接（代码就是仓库那份），但
`config/`（端口、data_dir、限速）与 `data/`（**一份库的副本**）是它自己的 —— 与
`~/math-drill-dev` 同一个套路（那边是给人看的，这边是给压测看的）。

跑完你可以留着现场看（`--keep`），默认自动清理临时目录与子进程。

用法：

    .venv/bin/python scripts/loadtest_baseline.py                 # 跑全部场景
    .venv/bin/python scripts/loadtest_baseline.py --scenario a    # 只跑某一场
    .venv/bin/python scripts/loadtest_baseline.py --db-src <path> # 换题库副本（默认用 dev 库）
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import re
import secrets
import shutil
import signal
import socket
import subprocess
import statistics
import sys
import tempfile
import time
from pathlib import Path

import httpx

REPO = Path(__file__).resolve().parents[1]
DEFAULT_DB_SRC = Path.home() / "math-drill-dev" / "data" / "math-drill.db"
SLINK = ("bridge", "core", "modules", "generators", "contracts", "docs", "dsh", "web", "scripts")
USER = "u"


# ============================================================
# 临时环境
# ============================================================


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def _patch_toml(text: str, port: int, data_dir: Path, rate: int | None) -> str:
    """改 server.toml 的三两行（不引入 toml 写库）。"""
    text = re.sub(r"^port = .*$", f"port = {port}", text, count=1, flags=re.M)
    text = re.sub(r"^data_dir = .*$", f'data_dir = "{data_dir}"', text, count=1, flags=re.M)
    if rate is not None:
        text = re.sub(r"^api_per_minute = .*$", f"api_per_minute = {rate}", text, count=1, flags=re.M)
    return text


class Sandbox:
    """一个临时仓库根 + 一个 bridge 进程。"""

    def __init__(self, db_src: Path, *, rate: int | None, env_extra: dict[str, str] | None = None):
        self.root = Path(tempfile.mkdtemp(prefix="md-loadtest-"))
        self.port = _free_port()
        for name in SLINK:
            src = REPO / name
            if src.exists():
                (self.root / name).symlink_to(src)
        (self.root / "config").mkdir()
        src_toml = (REPO / "config" / "server.toml").read_text(encoding="utf-8")
        (self.root / "config" / "server.toml").write_text(
            _patch_toml(src_toml, self.port, self.root / "data", rate), encoding="utf-8"
        )
        (self.root / "data").mkdir()
        shutil.copy2(db_src, self.root / "data" / f"{db_src.name}")
        # 副本库必须就叫 math-drill.db（Config 拼的就是这个名字以外的东西也无妨，先对齐真名）
        copied = self.root / "data" / db_src.name
        if copied.name != "math-drill.db":
            copied.rename(self.root / "data" / "math-drill.db")
        (self.root / "token").write_text(secrets.token_hex(16), encoding="utf-8")
        (self.root / "launch.py").write_text(
            "import asyncio, sys\n"
            f"sys.path.insert(0, {str(REPO)!r})\n"
            "import uvicorn\n"
            "from bridge.api import build, build_coach_state, create_app, configure_logging\n"
            "\n"
            "async def _main():\n"
            f"    cfg, bridge = build(repo={str(self.root)!r})\n"
            "    state = await build_coach_state(cfg, bridge)\n"
            "    app = create_app(cfg, bridge, coach_state=state)\n"
            "    server = uvicorn.Server(uvicorn.Config(app, host=cfg.bind_host, port=cfg.port,\n"
            "                                           log_config=None, access_log=False))\n"
            "    print('READY', cfg.port, flush=True)\n"
            "    await server.serve()\n"
            "\n"
            "configure_logging()\n"
            "asyncio.run(_main())\n",
            encoding="utf-8",
        )
        self.env = dict(os.environ)
        self.env.update({
            "MATH_DRILL_TOKEN_FILE": str(self.root / "token"),
            "PYTHONPATH": str(REPO),
            # 压测实例是**隔离**的：多用户身份靠本地 loopback 的 Remote-User 头
            "V2_PROXY_USERS": "*",
            "V2_ADMIN_GROUPS": "admins",
            "V2_MODEL": "loadtest-model",
            # 上游指到一个不存在的地方：教练场景只关心**准入闸**，不关心真上游
            "V2_UPSTREAM_URL": "http://127.0.0.1:9/v1/chat/completions",
        })
        if env_extra:
            self.env.update(env_extra)
        self.proc: subprocess.Popen | None = None

    async def start(self) -> None:
        # ⚠️ **stdout 必须落文件，不能用 PIPE**：压测一分钟就能刷出几十万字节日志，
        #    没人读的 PIPE 写满 64KB 之后**子进程会阻塞在 write 上** —— 整个服务"卡死"，
        #    而客户端看到的是 ReadTimeout（我第一版就是这样，排查了半天）。
        self.log_path = self.root / "server.log"
        self._log = self.log_path.open("w", encoding="utf-8")
        self.proc = subprocess.Popen(
            [sys.executable, str(self.root / "launch.py")],
            env=self.env, stdout=self._log, stderr=subprocess.STDOUT, text=True,
        )
        deadline = time.time() + 60
        while time.time() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError(f"bridge 起不来：{self.log_path.read_text()[-2000:]}")
            if "READY" in self.log_path.read_text():
                break
            time.sleep(0.1)
        else:
            raise RuntimeError(f"bridge 60s 内没 READY：{self.log_path.read_text()[-2000:]}")
        # 等它真的能应答
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{self.port}") as c:
            for _ in range(200):
                try:
                    r = await c.get("/healthz")
                    if r.status_code < 500:
                        return
                except Exception:  # noqa: BLE001
                    await asyncio.sleep(0.05)
        raise RuntimeError("bridge 起来了但不响")

    def rss_mib(self) -> float:
        """bridge 主进程的 RSS（MiB）。Linux `/proc`。"""
        if self.proc is None:
            return 0.0
        try:
            for line in Path(f"/proc/{self.proc.pid}/status").read_text().splitlines():
                if line.startswith("VmRSS:"):
                    return round(int(line.split()[1]) / 1024, 1)
        except Exception:  # noqa: BLE001
            pass
        return 0.0

    def stop(self) -> None:
        if getattr(self, "_log", None) is not None:
            try:
                self._log.close()
            except Exception:  # noqa: BLE001
                pass
        if self.proc is not None and self.proc.poll() is None:
            self.proc.send_signal(signal.SIGINT)
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=5)

    def cleanup(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)


# ============================================================
# 计时工具
# ============================================================


class FakeUpstream:
    """假上游：按 OpenAI 的 SSE 形状慢慢吐（默认 20 片 × 0.075s ≈ 1.5s）。

    **为什么必须有它**：教练的准入闸压的是"**正在生成中**"的 Run。上游要是直接拒连
    （127.0.0.1:9），一个 Run 几毫秒就结束了 —— 名额随手就还回去，
    并发上限根本来不及被压到（测出来的"全部 202"是假象，不是闸失效）。
    """

    def __init__(self, chunks: int = 20, delay: float = 0.075):
        self.chunks = chunks
        self.delay = delay
        self.port = _free_port()
        self.server: asyncio.AbstractServer | None = None

    async def start(self) -> "FakeUpstream":
        self.server = await asyncio.start_server(self._handle, "127.0.0.1", self.port)
        return self

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            headers = b""
            while b"\r\n\r\n" not in headers:
                chunk = await reader.read(4096)
                if not chunk:
                    return
                headers += chunk
            head, _, rest = headers.partition(b"\r\n\r\n")
            length = 0
            for line in head.split(b"\r\n"):
                if line.lower().startswith(b"content-length:"):
                    length = int(line.split(b":", 1)[1].strip() or 0)
            while len(rest) < length:
                more = await reader.read(4096)
                if not more:
                    break
                rest += more

            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n"
                b"Cache-Control: no-cache\r\nTransfer-Encoding: chunked\r\n\r\n"
            )
            await writer.drain()

            def frame(obj: dict) -> bytes:
                payload = ("data: " + json.dumps(obj, ensure_ascii=False) + "\n\n").encode()
                return f"{len(payload):x}\r\n".encode() + payload + b"\r\n"

            for i in range(self.chunks):
                writer.write(frame({"choices": [{"delta": {"content": f"片{i} "}}]}))
                await writer.drain()
                await asyncio.sleep(self.delay)
            writer.write(frame({"choices": [{"finish_reason": "stop", "delta": {}}]}))
            writer.write(b"0\r\n\r\n")
            await writer.drain()
        except Exception:  # noqa: BLE001
            pass
        finally:
            with contextlib.suppress(Exception):
                writer.close()

    async def stop(self) -> None:
        if self.server is not None:
            self.server.close()
            with contextlib.suppress(Exception):
                await self.server.wait_closed()


class Recorder:
    """按请求记 (状态码, 秒)；按 100ms 采一次 RSS。"""

    def __init__(self, sandbox: Sandbox) -> None:
        self.sb = sandbox
        self.codes: dict[int, int] = {}
        self.lat: list[float] = []
        self.peak_rss = 0.0
        self._sampling = False

    async def sample_rss(self) -> None:
        self._sampling = True
        while self._sampling:
            self.peak_rss = max(self.peak_rss, self.sb.rss_mib())
            await asyncio.sleep(0.1)

    def stop_sampling(self) -> None:
        self._sampling = False

    def add(self, code: int, seconds: float) -> None:
        self.codes[code] = self.codes.get(code, 0) + 1
        self.lat.append(seconds)

    def pct(self, q: float) -> float:
        if not self.lat:
            return 0.0
        s = sorted(self.lat)
        i = min(len(s) - 1, max(0, int(round(q * (len(s) - 1)))))
        return s[i] * 1000

    def summary(self, seconds: float) -> dict:
        n = len(self.lat)
        return {
            "requests": n,
            "rps": round(n / seconds, 1) if seconds else 0,
            "p50_ms": round(self.pct(0.50), 1),
            "p95_ms": round(self.pct(0.95), 1),
            "p99_ms": round(self.pct(0.99), 1),
            "codes": {str(k): v for k, v in sorted(self.codes.items())},
            "peak_rss_mib": round(self.peak_rss, 1),
        }


async def run_ramp(
    sb: Sandbox,
    *,
    path: str,
    concurrency: int,
    seconds: float,
    headers: dict[str, str] | None = None,
    method: str = "GET",
    body=None,
) -> dict:
    """固定并发跑一段时间（每 worker 一个 AsyncClient 复用连接池）。"""
    rec = Recorder(sb)
    stop_at = time.perf_counter() + seconds
    sample = asyncio.create_task(rec.sample_rss())

    async def worker(i: int) -> None:
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{sb.port}", timeout=30.0, limits=httpx.Limits(max_connections=4)
        ) as c:
            while time.perf_counter() < stop_at:
                t0 = time.perf_counter()
                try:
                    if method == "GET":
                        r = await c.get(path, headers=headers)
                    else:
                        r = await c.post(path, headers=headers, json=body)
                    rec.add(r.status_code, time.perf_counter() - t0)
                except Exception:  # noqa: BLE001
                    rec.add(-1, time.perf_counter() - t0)

    t0 = time.perf_counter()
    await asyncio.gather(*[worker(i) for i in range(concurrency)])
    elapsed = time.perf_counter() - t0
    rec.stop_sampling()
    sample.cancel()
    return rec.summary(elapsed)


# ============================================================
# 场景 A：题库读路径
# ============================================================


async def scenario_a(sb: Sandbox) -> list[dict]:
    out = []
    for path in ("/m/qbank/list?limit=20", "/m/qbank/list?difficulty=2&limit=20"):
        for conc in (10, 50, 100):
            r = await run_ramp(sb, path=path, concurrency=conc, seconds=15, headers={"Remote-User": "zhu", "Remote-Groups": "admins"})
            r.update({"scenario": "A", "path": path, "concurrency": conc})
            out.append(r)
            print(f"  A {path:46s} c={conc:3d} rps={r['rps']:7.1f} p95={r['p95_ms']:7.1f}ms "
                  f"codes={r['codes']} rss={r['peak_rss_mib']}MiB")
    return out


# ============================================================
# 场景 B：SQLite 写锁拐点（读多写少混合 + 纯写）
# ============================================================


async def _qids(c: httpx.AsyncClient) -> list[str]:
    r = await c.get("/m/qbank/list?limit=200", headers={"Remote-User": "zhu", "Remote-Groups": "admins"})
    return [i["qid"] for i in r.json()["items"]]


async def scenario_b(sb: Sandbox) -> list[dict]:
    out = []
    async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{sb.port}", timeout=30.0) as c:
        qids = await _qids(c)
    if not qids:
        print("  B 跳过：题库取不到 qid")
        return out

    for mix, write_ratio in (("读多写少 80/20", 0.2), ("纯写 /api/judge", 1.0)):
        for conc in (5, 20, 50):
            rec = Recorder(sb)
            sample = asyncio.create_task(rec.sample_rss())
            stop_at = time.perf_counter() + 15
            writes = 0

            async def worker(i: int) -> None:
                nonlocal writes
                async with httpx.AsyncClient(
                    base_url=f"http://127.0.0.1:{sb.port}", timeout=30.0,
                    limits=httpx.Limits(max_connections=4),
                ) as c:
                    n = 0
                    while time.perf_counter() < stop_at:
                        n += 1
                        t0 = time.perf_counter()
                        try:
                            if write_ratio >= 1.0 or (n * 0.7919) % 1 < write_ratio:
                                qid = qids[(i * 7 + n) % len(qids)]
                                r = await c.post(
                                    "/api/judge",
                                    headers={"Remote-User": f"{USER}{i % 10}"},
                                    json={"qid": qid, "raw_answer": "1"},
                                )
                                writes += 1
                            else:
                                r = await c.get(
                                    "/m/qbank/list?limit=20",
                                    headers={"Remote-User": f"{USER}{i % 10}"},
                                )
                            rec.add(r.status_code, time.perf_counter() - t0)
                        except Exception:  # noqa: BLE001
                            rec.add(-1, time.perf_counter() - t0)

            t0 = time.perf_counter()
            await asyncio.gather(*[worker(i) for i in range(conc)])
            elapsed = time.perf_counter() - t0
            rec.stop_sampling()
            sample.cancel()
            s = rec.summary(elapsed)
            with_lock = s["codes"].get("503", 0)
            s.update({
                "scenario": "B", "mix": mix, "concurrency": conc,
                "write_qps": round(writes / elapsed, 1),
                "locked_503_ratio": round(with_lock / max(1, s["requests"]), 4),
            })
            out.append(s)
            print(f"  B {mix:16s} c={conc:3d} rps={s['rps']:7.1f} 写qps={s['write_qps']:6.1f} "
                  f"p95={s['p95_ms']:7.1f}ms 503={with_lock} codes={s['codes']}")
    return out


# ============================================================
# 场景 C：教练并发闸（同 tick 突发 + 全局上限）
# ============================================================


async def _mk_sessions(c: httpx.AsyncClient, user: str, n: int) -> list[str]:
    out = []
    for i in range(n):
        r = await c.post("/coach-api/sessions", headers={"Remote-User": user}, json={"title": f"lt-{user}-{i}"})
        if r.status_code == 200:
            out.append(r.json()["id"])
    return out


async def scenario_c(sb: Sandbox) -> list[dict]:
    out = []
    async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{sb.port}", timeout=60.0) as c:
        # ---- C1 同一用户同 tick 突发 6 个 ----
        sids = await _mk_sessions(c, "alice", 6)
        if len(sids) < 6:
            print(f"  C 跳过：会话只建出 {len(sids)} 个")
            return out
        rs = await asyncio.gather(*[
            c.post(f"/coach-api/sessions/{sid}/runs", headers={"Remote-User": "alice"},
                   json={"text": f"lt {i}"})
            for i, sid in enumerate(sids)
        ])
        codes = [r.status_code for r in rs]
        out.append({"scenario": "C1", "burst": 6, "codes": codes,
                    "ok": codes.count(202), "limited": codes.count(429)})
        print(f"  C1 同一用户突发 6 个 ⇒ {codes}（应严格 2 × 202 与 4 × 429）")

        for r in rs:
            if r.status_code == 202:
                rid = r.json().get("run_id")
                if rid:
                    await c.post(f"/coach-api/runs/{rid}/cancel", headers={"Remote-User": "alice"})
        await asyncio.sleep(1.5)

        # ---- C2 10 个用户各 2 个会话，共 20 个并发（全局上限 12）----
        pairs: list[tuple[str, str]] = []
        for u in range(10):
            user = f"lt{u}"
            for sid in await _mk_sessions(c, user, 2):
                pairs.append((user, sid))
        rs2 = await asyncio.gather(*[
            c.post(f"/coach-api/sessions/{sid}/runs", headers={"Remote-User": user}, json={"text": f"g{i}"})
            for i, (user, sid) in enumerate(pairs)
        ])
        codes2 = [r.status_code for r in rs2]
        out.append({"scenario": "C2", "burst": len(pairs), "codes": codes2,
                    "ok": codes2.count(202), "limited": codes2.count(429)})
        print(f"  C2 10 用户各 2 个（共 {len(pairs)}）⇒ 202={codes2.count(202)} 429={codes2.count(429)}"
              f"（应严格 12 / {len(pairs) - 12}）")
        for r in rs2:
            if r.status_code == 202:
                rid = r.json().get("run_id")
                if rid:
                    await c.post(f"/coach-api/runs/{rid}/cancel", headers={"Remote-User": "lt0"})
        await asyncio.sleep(2.0)

        # ---- C3 名额还回来没有 ----
        sid = (await _mk_sessions(c, "after", 1))[0]
        r = await c.post(f"/coach-api/sessions/{sid}/runs", headers={"Remote-User": "after"},
                         json={"text": "恢复后"})
        out.append({"scenario": "C3", "code": r.status_code})
        print(f"  C3 清空后再发 ⇒ {r.status_code}（应 202，说明名额都还回去了）")
    return out


# ============================================================
# 场景 D：SymPy 并发闸（进程内，闸就是 `run_worker_job` 里那个）
# ============================================================


async def scenario_d() -> list[dict]:
    sys.path.insert(0, str(REPO))
    from coach import sympy_tool  # noqa: PLC0415

    tmp = Path(tempfile.mkdtemp(prefix="md-sympy-load-"))
    worker = tmp / "slow_worker.py"
    worker.write_text(
        "import json, sys, time\n"
        "json.loads(sys.stdin.readline() or '{}')\n"
        "time.sleep(1.5)\n"
        "print(json.dumps({'ok': True, 'lines': ['1']}))\n",
        encoding="utf-8",
    )

    # 采「同时在跑的子进程数」+ 父进程 RSS
    peak = {"children": 0, "rss": 0.0}
    sample_stop = False

    async def sampler() -> None:
        while not sample_stop:
            # 扫 /proc 找我们的直接子进程（验收 worker 就是 python 子进程）
            kids = []
            try:
                for p in os.listdir("/proc"):
                    if not p.isdigit():
                        continue
                    try:
                        stat = Path(f"/proc/{p}/stat").read_text()
                        ppid = int(stat.rsplit(")", 1)[1].split()[1])
                    except Exception:  # noqa: BLE001
                        continue
                    if ppid == os.getpid():
                        kids.append(p)
            except Exception:  # noqa: BLE001
                pass
            peak["children"] = max(peak["children"], len(kids))
            try:
                for line in Path(f"/proc/{os.getpid()}/status").read_text().splitlines():
                    if line.startswith("VmRSS:"):
                        peak["rss"] = max(peak["rss"], round(int(line.split()[1]) / 1024, 1))
            except Exception:  # noqa: BLE001
                pass
            await asyncio.sleep(0.05)

    task = asyncio.create_task(sampler())
    t0 = time.perf_counter()
    results = await asyncio.gather(*[
        sympy_tool.run_worker_job({"op": "simplify", "args": {"expr": "x"}},
                                  timeout=10.0, worker_path=worker)
        for _ in range(10)
    ], return_exceptions=True)
    elapsed = time.perf_counter() - t0
    sample_stop = True
    task.cancel()

    busy = sum(1 for r in results if isinstance(r, sympy_tool.SympyBusy))
    ok = sum(1 for r in results if isinstance(r, dict))
    gate = sympy_tool._gate()

    # ---- 子用例：排队上限压到 1s ⇒ 必须出现 SympyBusy（不是 500、不是 OOM）----
    os.environ["V2_SYMPY_QUEUE_TIMEOUT"] = "1.0"
    try:
        results2 = await asyncio.gather(*[
            sympy_tool.run_worker_job({"op": "simplify", "args": {"expr": "x"}},
                                      timeout=10.0, worker_path=worker)
            for _ in range(10)
        ], return_exceptions=True)
    finally:
        os.environ.pop("V2_SYMPY_QUEUE_TIMEOUT", None)
    busy2 = sum(1 for r in results2 if isinstance(r, sympy_tool.SympyBusy))
    ok2 = sum(1 for r in results2 if isinstance(r, dict))
    other2 = [type(r).__name__ for r in results2
              if isinstance(r, BaseException) and not isinstance(r, sympy_tool.SympyBusy)]
    print(f"  D' 排队上限 1.0s ⇒ ok={ok2} busy={busy2} 其它异常={other2}（应 3 / 7 / 无）")
    gate_value2 = sympy_tool._gate()._value
    shutil.rmtree(tmp, ignore_errors=True)
    out = [{
        "scenario": "D", "requests": 10, "ok": ok, "busy": busy,
        "peak_child_processes": peak["children"], "parent_peak_rss_mib": peak["rss"],
        "elapsed_s": round(elapsed, 2),
        "gate_value_after": gate._value,
        "busy_case": {"ok": ok2, "busy": busy2, "other": other2,
                      "gate_value_after": gate_value2},
        "max_concurrency_env": sympy_tool.max_concurrency(),
        "queue_timeout_env": sympy_tool.queue_timeout(),
    }]
    print(f"  D 10 并发验算 ⇒ ok={ok} busy={busy} 峰值子进程={peak['children']} "
          f"（应 ≤ {sympy_tool.max_concurrency()}）父进程峰值 RSS={peak['rss']}MiB "
          f"闸归还后 _value={gate._value}")
    return out


# ============================================================
# 额外一轮：默认限速桶（60 rpm）行为
# ============================================================


async def scenario_ratelimit(db_src: Path) -> list[dict]:
    sb = Sandbox(db_src, rate=None)      # 用仓库默认 60
    await sb.start()
    try:
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{sb.port}", timeout=30.0) as c:
            codes = []
            for _ in range(61):
                r = await c.get("/api/kp", headers={"Remote-User": "ratelimit-a"})
                codes.append(r.status_code)
            other = (await c.get("/api/kp", headers={"Remote-User": "ratelimit-b"})).status_code
        out = [{"scenario": "R", "first_60": sorted(set(codes[:60])), "61st": codes[60],
                "other_user": other}]
        print(f"  R 默认 60rpm ⇒ 前 60 个 {sorted(set(codes[:60]))} · 第 61 个 {codes[60]} · "
              f"另一个用户 {other}")
        return out
    finally:
        sb.stop()
        sb.cleanup()


# ============================================================
# main
# ============================================================


def _env_specs() -> dict[str, str]:
    import platform  # noqa: PLC0415

    return {
        "cpu_count": str(os.cpu_count()),
        "cpu": platform.processor() or "unknown",
        "python": sys.version.split()[0],
        "sqlite": __import__("sqlite3").sqlite_version,
        "platform": platform.platform(),
    }


async def amain(args: argparse.Namespace) -> int:
    db_src = Path(args.db_src or DEFAULT_DB_SRC)
    if not db_src.exists():
        print(f"题库副本不存在：{db_src}（用 --db-src 指一份 6120 题的库）")
        return 2

    report: dict = {"env": _env_specs(), "db_src": str(db_src), "scenarios": {}}
    import sqlite3

    with sqlite3.connect(f"file:{db_src}?mode=ro", uri=True) as c:
        report["db_counts"] = {
            "questions": c.execute("SELECT COUNT(*) FROM questions").fetchone()[0],
            "attempts": c.execute("SELECT COUNT(*) FROM attempts").fetchone()[0],
            "agent_difficulty": c.execute("SELECT COUNT(*) FROM agent_difficulty").fetchone()[0],
        }
    print(f"环境：{report['env']}\n题库：{report['db_counts']}\n")

    want = args.scenario
    out: list[dict] = []

    if want in ("all", "a", "b", "c"):
        fake = await FakeUpstream().start()
        sb = Sandbox(db_src, rate=1_000_000,      # 限速放宽：压的是被压系统的能力，不是限速桶
                     env_extra={"V2_UPSTREAM_URL": f"http://127.0.0.1:{fake.port}/v1/chat/completions"})
        await sb.start()
        try:
            if want in ("all", "a"):
                print("场景 A · 题库读路径")
                out += await scenario_a(sb)
            if want in ("all", "b"):
                print("场景 B · SQLite 写锁拐点")
                out += await scenario_b(sb)
            if want in ("all", "c"):
                print("场景 C · 教练并发闸")
                out += await scenario_c(sb)
        finally:
            sb.stop()
            await fake.stop()
            if not args.keep:
                sb.cleanup()
            else:
                print(f"（现场保留在 {sb.root}）")

    if want in ("all", "d"):
        print("场景 D · SymPy 并发闸")
        out += await scenario_d()
    if want in ("all", "r"):
        print("额外 · 默认限速桶")
        out += await scenario_ratelimit(db_src)

    report["scenarios"] = out
    dest = Path(args.out or (REPO.parent / "math-drill-audit" / "loadtest-baseline-raw.json"))
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n原始数据 → {dest}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--scenario", default="all", choices=["all", "a", "b", "c", "d", "r"])
    ap.add_argument("--db-src", default=None)
    ap.add_argument("--out", default=None)
    ap.add_argument("--keep", action="store_true", help="保留临时仓库根（默认清理）")
    args = ap.parse_args()
    return asyncio.run(amain(args))


if __name__ == "__main__":
    raise SystemExit(main())
