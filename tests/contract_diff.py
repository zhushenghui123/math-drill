#!/usr/bin/env python3
"""tests/contract_diff.py —— 研数 HTTP 面的**黑盒契约对拍**（施工单片 1 / 片 4 共用）。

为什么要有它：片 4 要把 `bridge/api.py` 从 `BaseHTTPRequestHandler` 换成 FastAPI，
而三家调用方（`frontend/src/api/client.ts`、`frontend/src/coach/transport.ts`、
`dsh/math-drill-plugin/src/math-drill-api.js`）**零改动**通过。人眼比对必漏，
所以先把「现状是什么」冻成机器可判的用例，再用同一套用例去对拍新实现。

## 两种模式

单端口基线（片 1）：
    python3 tests/contract_diff.py --target "python3 -m bridge.api"
    对**当前实现**跑用例表：MUST 必须 100% 绿（这就是"现状基线"）；
    NEW 档（施工单第 2.5 节明文要求、现状缺失的三项）只逐条打印原始响应，不判红。

双端口对拍（片 4）：
    python3 tests/contract_diff.py --a "python3 -m bridge._legacy_http" --b "python3 -m bridge.api"
    同一套用例、同一份种子数据分别打两个实现，逐项比对状态码 / 关键头 / body 字节；
    任何一处不同都算 diff。此时 NEW 档也能判红（它正是"新实现该做到"的部分）。

## 隔离性（**绝不碰工作区**）

每个 target 起两份「仓影分身」：临时目录里 `cp` 一份 `bridge/`、symlink `core/modules/
generators/contracts/coach`、生成临时 `config/server.toml`（空闲端口 + 临时 data_dir + 独立静态根）、
独立 token 文件（0600）。所以：不改 `config/server.toml`、不写 `data/`、不占 8081。
`--repo /tmp/negX` 可指向任意副本 —— 负例变异实验就是这么做的。

## 凭据

token 每次随机；会话值 / 服务间值由**本脚本自己按契约重算**（`HMAC-SHA256(key=token,
msg=md-session-v1 / md-agent-v1)`），**不 import 被测实现** —— 否则"两者一起错"会被测成绿。
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import http.client
import json
import os
import random
import shutil
import socket
import sqlite3
import string
import subprocess
import sys
import tempfile
import time
import traceback
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "tests"))

import contract_cases as C  # noqa: E402

SESSION_MSG = b"md-session-v1"
AGENT_MSG = b"md-agent-v1"
MAX_BODY_BYTES = 1024 * 1024
#: 影分身需要的仓内域（片 4 起加 `coach`：`bridge/api.py` 复用教练的
#: `logging_setup.configure_logging`，而教练是独立一域、不在 bridge/ 里）
DOMAINS = ("core", "modules", "generators", "contracts", "coach")


# ---------------------------------------------------------------- 凭据（契约重算）
def session_value(token: str) -> str:
    return hmac.new(token.encode(), SESSION_MSG, hashlib.sha256).hexdigest()


def agent_value(token: str) -> str:
    return hmac.new(token.encode(), AGENT_MSG, hashlib.sha256).hexdigest()


# ---------------------------------------------------------------- 临时环境
def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def build_site(site: Path) -> None:
    """造静态根 + 两条越权软链（站外 / 兄弟目录）。"""
    site.mkdir(parents=True, exist_ok=True)
    for rel, (content, _ct) in C.STATIC_FILES.items():
        _write(site / rel, content)
    root = site.parent
    _write(root / "outside.txt", "outside-of-static-root\n")
    _write(root / "site-private" / "private.txt", "sibling-dir-secret\n")
    (site / "link-out.txt").symlink_to("../outside.txt")
    (site / "link-sibling.txt").symlink_to("../site-private/private.txt")


def seed_db(data_dir: Path) -> None:
    """先用真 Store 建 schema（版本/迁移归它），再用裸 sqlite3 灌种子数据。"""
    from core.store import Store   # 仓内零依赖模块，延迟导入

    Store(str(data_dir)).close()
    db = data_dir / "math-drill.db"
    conn = sqlite3.connect(db)
    try:
        conn.executemany(
            "INSERT INTO kp (id, title, chapter, subject, exam, related) VALUES (?,?,?,?,?,?)",
            C.KP_ROWS)
        conn.executemany(
            "INSERT INTO questions (id, kid, type, answer_type, stem, options, answer,"
            " analysis, difficulty, source) VALUES (?,?,?,?,?,?,?,?,?,?)",
            C.QUESTION_ROWS)
        p = C.PROVENANCE_ROW
        conn.execute(
            "INSERT INTO question_provenance (qid, bank, book_title, page_idx, bbox, blocks,"
            " number_source, number_evidence, verify, segment_schema, whitelist_version,"
            " created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (p["qid"], p["bank"], p["book_title"], p["page_idx"], p["bbox"], p["blocks"],
             p["number_source"], p["number_evidence"], p["verify"], p["segment_schema"],
             p["whitelist_version"], p["created_at"]))
        conn.commit()
    finally:
        conn.close()


def make_shadow(dst: Path, *, repo: Path, api_per_minute: int, setup_max_failures: int,
                token: str) -> dict:
    """一个临时"仓影分身"：能 `python3 -m bridge.api` 跑起来的最小目录。"""
    dst.mkdir(parents=True, exist_ok=True)
    # bridge/ 必须**真拷贝**：`bridge/api.py` 用 `Path(__file__).resolve()` 算 REPO，
    # symlink 会被 resolve 回真仓 ⇒ 静态根/data_dir 全部指回工作区（隔离失效）。
    shutil.copytree(repo / "bridge", dst / "bridge",
                    ignore=shutil.ignore_patterns("__pycache__"))
    for d in DOMAINS:
        if (repo / d).exists():
            (dst / d).symlink_to(repo / d, target_is_directory=True)
    # 配置：端口/目录全部临时化（生产配置一字不动）
    site = dst / "site"
    data = dst / "data"
    build_site(site)
    data.mkdir(parents=True, exist_ok=True)
    token_file = dst / "token"
    _write(token_file, token + "\n")
    token_file.chmod(0o600)
    _write(dst / "config" / "server.toml", f"""# 临时配置（contract_diff 生成；不入仓）
[server]
bind_host = "127.0.0.1"
port = {0}
static_root = "{site}"
data_dir = "{data}"

[auth]
cookie_name = "md_session"
cookie_ttl_days = 365
token_file_env = "MATH_DRILL_TOKEN_FILE"
owner_user = "zhu"

[ratelimit]
api_per_minute = {api_per_minute}
setup_max_failures = {setup_max_failures}
setup_window_seconds = 3600

[picker]
tau_days = 10
""")
    if (repo / "config" / "modules.toml").exists():
        shutil.copy2(repo / "config" / "modules.toml", dst / "config" / "modules.toml")
    seed_db(data)
    return {"dir": dst, "site": site, "data": data, "token_file": token_file,
            "db": data / "math-drill.db", "config": dst / "config" / "server.toml"}


class Server:
    """起一个目标进程（`python3 -m bridge.api` 之类），等它接受 TCP 连接。"""

    def __init__(self, shadow: dict, cmd: list[str], name: str) -> None:
        self.shadow = shadow
        self.name = name
        self.port = free_port()
        cfg = shadow["config"]
        cfg.write_text(cfg.read_text(encoding="utf-8").replace("port = 0", f"port = {self.port}"),
                       encoding="utf-8")
        env = dict(os.environ)
        env["MATH_DRILL_TOKEN_FILE"] = str(shadow["token_file"])
        env["PYTHONPATH"] = str(shadow["dir"])
        env.pop("PYTHONDONTWRITEBYTECODE", None)
        self.log = open(shadow["dir"] / f"server-{name}.log", "wb")
        self.proc = subprocess.Popen(cmd, cwd=str(shadow["dir"]), env=env,
                                     stdout=self.log, stderr=subprocess.STDOUT)
        self._wait_ready()

    def _wait_ready(self, budget: float = 30.0) -> None:
        deadline = time.time() + budget
        while time.time() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError(f"[{self.name}] 进程提前退出：{self.tail_log()}")
            try:
                with socket.create_connection(("127.0.0.1", self.port), timeout=0.5):
                    time.sleep(0.15)      # 让 serve_forever 真正就位
                    return
            except OSError:
                time.sleep(0.05)
        raise RuntimeError(f"[{self.name}] 30s 内没起来：{self.tail_log()}")

    def tail_log(self, n: int = 40) -> str:
        try:
            self.log.flush()
            text = (self.shadow["dir"] / f"server-{self.name}.log").read_text(
                encoding="utf-8", errors="replace")
        except OSError:
            return "<无日志>"
        return "\n".join(text.splitlines()[-n:])

    def stop(self) -> None:
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        try:
            self.log.close()
        except Exception:      # noqa: BLE001
            pass


# ---------------------------------------------------------------- HTTP
class Resp:
    __slots__ = ("status", "headers", "body")

    def __init__(self, status: int, headers: list[tuple[str, str]], body: bytes) -> None:
        self.status = status
        self.headers = headers
        self.body = body

    def header(self, name: str) -> str | None:
        low = name.lower()
        for k, v in self.headers:
            if k.lower() == low:
                return v
        return None

    def header_all(self, name: str) -> list[str]:
        low = name.lower()
        return [v for k, v in self.headers if k.lower() == low]


def _auth_headers(req: dict, env: dict) -> list[tuple[str, str]]:
    auth = req.get("auth")
    if auth is None:
        return []
    if auth == "cookie":
        return [("Cookie", f"md_session={env['session']}")]
    if auth == "bearer":
        return [("Authorization", f"Bearer {env['agent']}")]
    if auth == "session_as_bearer":
        return [("Authorization", f"Bearer {env['session']}")]
    if auth == "agent_as_cookie":
        return [("Cookie", f"md_session={env['agent']}")]
    if auth == "bad_bearer":
        return [("Authorization", "Bearer deadbeef")]
    if auth == "remote":
        return [("Remote-User", "zhu")]
    raise AssertionError(f"未知 auth {auth!r}")


def send(server: Server, req: dict, env: dict) -> Resp:
    method = req["method"]
    path = req.get("path", "/")
    timeout = req.get("timeout", 15)
    body_spec = req.get("body")
    headers = list(req.get("headers") or []) + _auth_headers(req, env)

    if "chunked_body" in req:
        return send_chunked(server, req, env)
    if req.get("raw"):
        return _raw_exchange(server.port, method, path, headers, body_spec, timeout)

    if isinstance(body_spec, dict):
        body = json.dumps(body_spec, ensure_ascii=False).encode("utf-8")
        headers.append(("Content-Type", "application/json"))
    elif isinstance(body_spec, str):
        body = body_spec.encode("utf-8")
        headers.append(("Content-Type", "application/json"))
    elif isinstance(body_spec, bytes):
        body = body_spec
        headers.append(("Content-Type", "application/json"))
    else:
        body = b""

    conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=timeout)
    try:
        conn.putrequest(method, path, skip_accept_encoding=True)
        for k, v in headers:
            conn.putheader(k, v)
        if body:
            conn.putheader("Content-Length", str(len(body)))
        conn.endheaders()
        if body:
            try:
                conn.send(body)
            except (BrokenPipeError, ConnectionResetError):
                pass
        r = conn.getresponse()
        return Resp(r.status, list(r.getheaders()), r.read())
    finally:
        conn.close()


def _raw_exchange(port: int, method: str, path: str, headers: list[tuple[str, str]],
                  body, timeout: float) -> Resp:
    """裸 socket 交换：用于未规范化路径 / chunked（http.client 会替我们"修正"掉的问题）。"""
    if isinstance(body, dict):
        payload = json.dumps(body, ensure_ascii=False).encode()
    elif isinstance(body, str):
        payload = body.encode()
    elif isinstance(body, bytes):
        payload = body
    else:
        payload = b""
    head = f"{method} {path} HTTP/1.0\r\nHost: 127.0.0.1\r\n"
    for k, v in headers:
        head += f"{k}: {v}\r\n"
    if payload:
        head += f"Content-Length: {len(payload)}\r\n"
    head += "\r\n"
    with socket.create_connection(("127.0.0.1", port), timeout=timeout) as s:
        s.settimeout(timeout)
        s.sendall(head.encode() + payload)
        chunks = []
        while True:
            try:
                b = s.recv(65536)
            except (socket.timeout, ConnectionResetError):
                break
            if not b:
                break
            chunks.append(b)
    raw = b"".join(chunks)
    head_raw, _, body_raw = raw.partition(b"\r\n\r\n")
    lines = head_raw.decode("latin-1").split("\r\n")
    status = int(lines[0].split()[1]) if lines and len(lines[0].split()) > 1 else 0
    hs: list[tuple[str, str]] = []
    for line in lines[1:]:
        if ":" in line:
            k, v = line.split(":", 1)
            hs.append((k.strip(), v.strip()))
    return Resp(status, hs, body_raw)


def send_chunked(server: Server, req: dict, env: dict) -> Resp:
    """chunked 请求体（无 Content-Length）：现状实现直接当空体，新实现必须拒 >1MB。"""
    body = req["chunked_body"]
    if isinstance(body, str):
        body = body.encode()
    frame = b"%x\r\n" % len(body) + body + b"\r\n0\r\n\r\n"
    head = f"{req['method']} {req['path']} HTTP/1.0\r\nHost: 127.0.0.1\r\n"
    head += "Transfer-Encoding: chunked\r\nContent-Type: application/json\r\n"
    for k, v in _auth_headers(req, env):
        head += f"{k}: {v}\r\n"
    head += "\r\n"
    with socket.create_connection(("127.0.0.1", server.port), timeout=20) as s:
        s.settimeout(20)
        try:
            s.sendall(head.encode() + frame)
        except (BrokenPipeError, ConnectionResetError):
            pass
        chunks = []
        while True:
            try:
                b = s.recv(65536)
            except (socket.timeout, ConnectionResetError):
                break
            if not b:
                break
            chunks.append(b)
    raw = b"".join(chunks)
    head_raw, _, body_raw = raw.partition(b"\r\n\r\n")
    lines = head_raw.decode("latin-1").split("\r\n")
    status = int(lines[0].split()[1]) if len(lines[0].split()) > 1 else 0
    hs = []
    for line in lines[1:]:
        if ":" in line:
            k, v = line.split(":", 1)
            hs.append((k.strip(), v.strip()))
    return Resp(status, hs, body_raw)


# ---------------------------------------------------------------- 期望判定
class Fail(Exception):
    pass


def _match(expected, actual, path="") -> None:
    """结构匹配：支持 ANY / ANY_STR / ANY_INT / ANY_NUM / keys_only 哨兵。"""
    if expected == C.ANY:
        return
    if expected == C.ANY_STR:
        if not isinstance(actual, str):
            raise Fail(f"{path}: 期望字符串，实际 {actual!r}")
        return
    if expected == C.ANY_INT:
        if not isinstance(actual, int) or isinstance(actual, bool):
            raise Fail(f"{path}: 期望整数，实际 {actual!r}")
        return
    if expected == C.ANY_NUM:
        if not isinstance(actual, (int, float)) or isinstance(actual, bool):
            raise Fail(f"{path}: 期望数字，实际 {actual!r}")
        return
    if isinstance(expected, dict) and "=KEYS=" in expected:
        if not isinstance(actual, dict):
            raise Fail(f"{path}: 期望对象，实际 {type(actual).__name__}")
        if sorted(actual) != sorted(expected["=KEYS="]):
            raise Fail(f"{path}: 键集合不符\n      期望 {sorted(expected['=KEYS='])}"
                       f"\n      实际 {sorted(actual)}")
        return
    if isinstance(expected, dict):
        if not isinstance(actual, dict):
            raise Fail(f"{path}: 期望对象，实际 {actual!r}")
        for k, v in expected.items():
            if k not in actual:
                raise Fail(f"{path}: 缺键 {k!r}（实际键 {sorted(actual)}）")
            _match(v, actual[k], f"{path}.{k}")
        return
    if isinstance(expected, list):
        if not isinstance(actual, list):
            raise Fail(f"{path}: 期望数组，实际 {actual!r}")
        for i, v in enumerate(expected):
            if i >= len(actual):
                raise Fail(f"{path}: 数组短了（期望 ≥{len(expected)}，实际 {len(actual)}）")
            _match(v, actual[i], f"{path}[{i}]")
        return
    if expected != actual:
        raise Fail(f"{path}: 期望 {expected!r}，实际 {actual!r}")


def _parse_set_cookie(values: list[str]) -> list[dict]:
    out = []
    for raw in values:
        parts = [p.strip() for p in raw.split(";") if p.strip()]
        if not parts:
            continue
        name, _, value = parts[0].partition("=")
        attrs: dict[str, str | None] = {}
        for p in parts[1:]:
            k, _, v = p.partition("=")
            attrs[k.strip()] = v.strip() if v else None
        out.append({"name": name.strip(), "value": value, "attrs": attrs})
    return out


def _json_of(resp: Resp):
    text = resp.body.decode("utf-8", "replace")
    try:
        return json.loads(text) if text.strip() else None
    except json.JSONDecodeError:
        raise Fail(f"body 不是合法 JSON：{text[:120]!r}") from None


def check(expect: dict, resp: Resp, prev: Resp | None) -> None:
    if "status" in expect and resp.status != expect["status"]:
        raise Fail(f"状态码 期望 {expect['status']}，实际 {resp.status}"
                   f"（body {resp.body[:160]!r}）")
    if "ct" in expect:
        want = expect["ct"]
        got = resp.header("content-type")
        if want == "absent":
            if got:
                raise Fail(f"Content-Type 应缺省，实际 {got!r}")
        elif got != want:
            raise Fail(f"Content-Type 期望 {want!r}，实际 {got!r}")
    if "cache_control" in expect:
        want = expect["cache_control"]
        got = resp.header("cache-control")
        if want == "absent":
            if got is not None:
                raise Fail(f"Cache-Control 应缺省，实际 {got!r}")
        elif got != want:
            raise Fail(f"Cache-Control 期望 {want!r}，实际 {got!r}")
    if "location" in expect:
        want = expect["location"]
        got = resp.header("location")
        if want == "absent":
            if got is not None:
                raise Fail(f"Location 应缺省，实际 {got!r}")
        elif got != want:
            raise Fail(f"Location 期望 {want!r}，实际 {got!r}")
    if "set_cookie" in expect:
        want = expect["set_cookie"]
        cookies = _parse_set_cookie(resp.header_all("set-cookie"))
        if want == "absent":
            if cookies:
                raise Fail(f"不该下发 Set-Cookie，实际 {cookies}")
        else:
            if len(cookies) != 1:
                raise Fail(f"Set-Cookie 条数 期望 1，实际 {len(cookies)}：{cookies}")
            got = cookies[0]
            if got["name"] != want["name"]:
                raise Fail(f"cookie 名 期望 {want['name']!r}，实际 {got['name']!r}")
            if "value" in want and got["value"] != want["value"]:
                raise Fail(f"cookie 值不符（期望 {want['value'][:8]}…，实际 {got['value'][:8]}…）")
            for k, v in (want.get("attrs") or {}).items():
                if k not in got["attrs"]:
                    raise Fail(f"cookie 缺属性 {k!r}（实际 {sorted(got['attrs'])}）")
                if v is not None and got["attrs"][k] != v:
                    raise Fail(f"cookie 属性 {k} 期望 {v!r}，实际 {got['attrs'][k]!r}")
    for h in expect.get("header_present", []):
        if resp.header(h) is None:
            raise Fail(f"缺响应头 {h!r}（实际头 {[k for k, _ in resp.headers]}）")
    if "headers_equal_prev" in expect:
        if prev is None:
            raise Fail("headers_equal_prev 需要前面有一步")
        for h in expect["headers_equal_prev"]:
            a, b = prev.header(h), resp.header(h)
            if a != b:
                raise Fail(f"头 {h} 与上一步不一致（GET {a!r} / HEAD {b!r}）")
    if expect.get("empty_body"):
        if resp.body:
            raise Fail(f"HEAD 应无 body，实际 {len(resp.body)} 字节")
    if "body_prefix" in expect:
        pref = expect["body_prefix"].encode()
        if not resp.body.startswith(pref):
            raise Fail(f"body 前缀不符：期望以 {pref[:40]!r} 开头，实际 {resp.body[:60]!r}")

    has_json_assert = any(k in expect for k in
                          ("json", "json_keys", "json_sub", "json_lacks", "list_min",
                           "list_len", "list_each_has"))
    if not has_json_assert:
        return
    data = _json_of(resp)
    if "json" in expect:
        _match(expect["json"], data, "$")
    if "json_keys" in expect:
        _match(C.keys_only(*expect["json_keys"]), data, "$")
    if "json_sub" in expect:
        _match(expect["json_sub"], data, "$")
    if "json_lacks" in expect:
        banned = set(expect["json_lacks"])

        def walk(node, path="$"):
            if isinstance(node, dict):
                bad = banned & set(node)
                if bad:
                    raise Fail(f"{path}: 出现了禁止的键 {sorted(bad)}")
                for k, v in node.items():
                    walk(v, f"{path}.{k}")
            elif isinstance(node, list):
                for i, v in enumerate(node):
                    walk(v, f"{path}[{i}]")

        walk(data)
    for key, n in (expect.get("list_min") or {}).items():
        got = (data or {}).get(key)
        if not isinstance(got, list) or len(got) < n:
            raise Fail(f"{key} 期望至少 {n} 条，实际 "
                       f"{len(got) if isinstance(got, list) else got!r}")
    for key, n in (expect.get("list_len") or {}).items():
        got = (data or {}).get(key)
        if not isinstance(got, list) or len(got) != n:
            raise Fail(f"{key} 期望恰好 {n} 条，实际 "
                       f"{len(got) if isinstance(got, list) else got!r}")
    for key, fields in (expect.get("list_each_has") or {}).items():
        got = (data or {}).get(key)
        if not isinstance(got, list) or not got:
            raise Fail(f"{key} 期望非空数组，实际 {got!r}")
        for i, item in enumerate(got):
            missing = [f for f in fields if not isinstance(item, dict) or f not in item]
            if missing:
                raise Fail(f"{key}[{i}] 缺字段 {missing}（实际 {sorted(item or [])}）")


# ---------------------------------------------------------------- 归一化（双端口比对用）
INTERESTING_HEADERS = ("content-type", "content-length", "cache-control", "location",
                       "set-cookie")


#: 双服对拍时**不可比**的字段（时间戳）：两个进程各自 `time.time()`，值必然不同。
#: ⚠️ 只清这一张白名单里的键 —— 名单必须能逐条说服人（都是"服务器当下时刻"），
#:    不能"顺手多清几个"（多清一个就等于放过一条真差异）。
VOLATILE_KEYS = frozenset({"since", "created_at", "updated_at", "ts", "server_time"})


def _scrub(obj):
    if isinstance(obj, dict):
        return {k: ("<volatile>" if k in VOLATILE_KEYS else _scrub(v)) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_scrub(v) for v in obj]
    return obj


def diffable_body(resp: Resp) -> bytes:
    """双服对拍用的 body 归一化：JSON 里**白名单字段**的值换成占位符；非 JSON 原样比字节。

    为什么需要：`/api/attempts` 的 `window.since` 与 `feedback/list`、`coach/list` 的
    `created_at` 都是"响应生成那一刻"的值 —— A、B 两个进程不可能相同。不归一化的话
    "0 diff" 这条门禁会永远红，然后所有人都会开始忽略它。
    """
    try:
        parsed = json.loads(resp.body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return resp.body
    return json.dumps(_scrub(parsed), ensure_ascii=False, sort_keys=True).encode("utf-8")


def norm_diff(resp: Resp) -> dict:
    """`norm` 的**双服对拍**版本（body 走 `diffable_body`）。基线模式不用它。"""
    out = norm(resp)
    out["body"] = diffable_body(resp)
    return out


def norm(resp: Resp) -> dict:
    return {
        "status": resp.status,
        "content-type": resp.header("content-type"),
        "cache-control": resp.header("cache-control"),
        "location": resp.header("location"),
        "set-cookie": _parse_set_cookie(resp.header_all("set-cookie")),
        "body": resp.body,
    }


# ---------------------------------------------------------------- 用例执行
def _prepare_case_side_effects(case_id: str, srv: Server) -> tuple[object, object]:
    """G10.1 需要外部写锁、G10.2 需要删表 —— 返回 (锁连接, 待恢复动作)。"""
    if case_id == C.LOCK_CASE_ID:
        conn = sqlite3.connect(srv.shadow["db"], timeout=0.5, isolation_level=None)
        conn.execute("BEGIN IMMEDIATE")
        return conn, None
    if case_id == C.DROP_TABLE_CASE_ID:
        conn = sqlite3.connect(srv.shadow["db"], timeout=5)
        conn.execute("DROP TABLE kp")
        conn.commit()
        conn.close()
        return None, None
    return None, None


def _release(lock_conn) -> None:
    if lock_conn is None:
        return
    try:
        lock_conn.execute("ROLLBACK")
    except sqlite3.Error:
        pass
    lock_conn.close()


def run_cases(cases: list[dict], servers: dict[str, Server], env: dict, *, verbose: bool):
    """返回 [(case, status, detail)]；status ∈ PASS / FAIL / GAP（NEW 档在基线模式）。"""
    results = []
    for case in cases:
        srv = servers[case["srv"]]
        prev: Resp | None = None
        detail = ""
        status = "PASS"
        lock_conn = None
        try:
            lock_conn, _ = _prepare_case_side_effects(case["id"], srv)
            for step in case["steps"]:
                resp = send(srv, step["req"], env)
                if verbose:
                    print(f"    · {step['req']['method']} {step['req']['path']}"
                          f" → {resp.status} {resp.body[:160]!r}")
                check(step["expect"], resp, prev)
                prev = resp
        except Fail as exc:
            status = "FAIL"
            detail = str(exc)
        except Exception as exc:       # noqa: BLE001 —— 引擎自身异常必须显形，不许吞
            status = "FAIL"
            detail = f"引擎异常：{exc!r}\n{traceback.format_exc(limit=3)}"
        finally:
            _release(lock_conn)
        results.append((case, status, detail))
    return results


def diff_cases(cases: list[dict], a: dict[str, Server], b: dict[str, Server], env: dict,
               *, verbose: bool):
    """双端口对拍：同一用例分别打 A / B，比对归一化响应。"""
    results = []
    for case in cases:
        detail = ""
        status = "PASS"
        lock_a = lock_b = None
        if case["tag"] == "NEW":
            # ⚠️ NEW 档**天生**是"旧实现没有、新实现必须有"的差异：拿它做 A↔B 对拍
            #    只会得到一条必然红的结论（G9.1：A=401 / B=200）。NEW 的判据是
            #    `--strict-new` 单端口基线（期望值逐条写明），不是 A↔B 相等。
            results.append((case, "SKIP", "NEW 档：不是 A↔B 相等，而是 B 必须满足期望（--strict-new）"))
            continue
        try:
            lock_a, _ = _prepare_case_side_effects(case["id"], a[case["srv"]])
            lock_b, _ = _prepare_case_side_effects(case["id"], b[case["srv"]])
            for step in case["steps"]:
                ra = send(a[case["srv"]], step["req"], env)
                rb = send(b[case["srv"]], step["req"], env)
                if verbose:
                    print(f"    · {step['req']['method']} {step['req']['path']}")
                    print(f"      A → {ra.status} {ra.body[:160]!r}")
                    print(f"      B → {rb.status} {rb.body[:160]!r}")
                na, nb = norm_diff(ra), norm_diff(rb)
                if na != nb:
                    diffs = [k for k in na if na[k] != nb[k]]
                    parts = []
                    for k in diffs:
                        x, y = na[k], nb[k]
                        if isinstance(x, bytes):
                            x, y = x[:200], y[:200]
                        parts.append(f"{k}: A={x!r} / B={y!r}")
                    raise Fail("；".join(parts))
        except Fail as exc:
            status = "FAIL"
            detail = str(exc)
        except Exception as exc:      # noqa: BLE001
            status = "FAIL"
            detail = f"引擎异常：{exc!r}"
        finally:
            _release(lock_a)
            _release(lock_b)
        results.append((case, status, detail))
    return results


# ---------------------------------------------------------------- CLI
def _build_env(token: str) -> dict:
    rnd = "".join(random.choice(string.ascii_lowercase) for _ in range(24))
    big = json.dumps({"padding": "x" * MAX_BODY_BYTES, "note": rnd})
    assert len(big.encode()) > MAX_BODY_BYTES
    return {"token": token, "session": session_value(token), "agent": agent_value(token),
            "big_body": big}


def _make_station(repo: Path, prefix: str, cmd: str, token: str) -> dict[str, Server]:
    """一个 target = 两份影分身（main：正常限速；rl：5/min 专测限速）。"""
    main = make_shadow(Path(prefix) / "main", repo=repo, api_per_minute=1000,
                       setup_max_failures=3, token=token)
    rl = make_shadow(Path(prefix) / "rl", repo=repo, api_per_minute=5,
                     setup_max_failures=3, token=token)
    argv = cmd.split()
    return {"main": Server(main, argv, "main"), "rl": Server(rl, argv, "rl")}


def main() -> int:
    ap = argparse.ArgumentParser(description="研数 HTTP 黑盒契约对拍")
    ap.add_argument("--repo", default=str(REPO), help="被测仓（负例实验时指向副本）")
    ap.add_argument("--target", help='单端口基线：起服命令，如 "python3 -m bridge.api"')
    ap.add_argument("--a", help="双端口对拍：A 命令（旧实现）")
    ap.add_argument("--b", help="双端口对拍：B 命令（新实现）")
    ap.add_argument("--tag", default="ALL", choices=["ALL", "MUST", "NEW"],
                    help="只跑某一档（默认全部）")
    ap.add_argument("--strict-new", action="store_true",
                    help="基线模式里把 NEW 档的失败也判红（片 4 用）")
    ap.add_argument("--verbose", action="store_true", help="打印每一步的原始响应")
    ap.add_argument("--keep", action="store_true", help="保留临时目录（排障用）")
    ap.add_argument("--show-server-log", action="store_true", help="失败时附服务端日志尾")
    args = ap.parse_args()

    if bool(args.target) == bool(args.a or args.b):
        ap.error('二选一：--target（单端口基线）或 --a/--b（双端口对拍）')
    repo = Path(args.repo).resolve()
    token = "".join(random.choice(string.hexdigits.lower()) for _ in range(32))
    env = _build_env(token)
    cases = [c for c in C.build_cases(env) if args.tag == "ALL" or c["tag"] == args.tag]
    # NEW 档在基线模式里只登记，不判红（除非 --strict-new）
    tmp = Path(tempfile.mkdtemp(prefix="md-contract-"))
    stations: dict[str, dict[str, Server]] = {}
    try:
        if args.target:
            stations["A"] = _make_station(repo, str(tmp / "A"), args.target, token)
            results = run_cases(cases, stations["A"], env, verbose=args.verbose)
            mode = "baseline"
        else:
            stations["A"] = _make_station(repo, str(tmp / "A"), args.a, token)
            stations["B"] = _make_station(repo, str(tmp / "B"), args.b, token)
            results = diff_cases(cases, stations["A"], stations["B"], env,
                                 verbose=args.verbose)
            mode = "diff"

        hard_fail = soft_gap = passed = skipped = 0
        print(f"\n=== 契约对拍（{mode}）== 用例 {len(results)} 条 · repo {repo} ===")
        for case, status, detail in results:
            if status == "PASS":
                passed += 1
                print(f"  PASS  {case['id']:8s} [{case['tag']}] {case['note']}")
                continue
            if status == "SKIP":
                # 双服对拍里的 NEW 档：不是"通过了"，是"这条不该拿 A↔B 相等来判"
                skipped += 1
                print(f"  SKIP  {case['id']:8s} [{case['tag']}] {case['note']}")
                print(f"        为什么不比：{detail}")
                continue
            if mode == "baseline" and case["tag"] == "NEW" and not args.strict_new:
                soft_gap += 1
                print(f"  GAP   {case['id']:8s} [{case['tag']}] {case['note']}")
                print(f"        现状 → {detail}")
                continue
            hard_fail += 1
            print(f"  FAIL  {case['id']:8s} [{case['tag']}] {case['note']}")
            print(f"        {detail}")
            if args.show_server_log:
                for name, srv in stations["A"].items():
                    print(f"        --- [{name}] 服务端日志尾 ---")
                    print("        " + srv.tail_log().replace("\n", "\n        "))

        tail = f"GAP {soft_gap}" if mode == "baseline" else "DIFF"
        if skipped:
            tail += f" · SKIP {skipped}（NEW 档：判据在 --strict-new 单端口）"
        print(f"\n合计：PASS {passed} · FAIL {hard_fail} · "
              f"{tail} · 共 {len(results)}")
        if soft_gap:
            print("（GAP = 施工单第 2.5 节要求、现状实现尚未具备的 NEW 档；"
                  "片 4 起用 --strict-new 判红）")
        return 0 if hard_fail == 0 else 1
    finally:
        for station in stations.values():
            for srv in station.values():
                srv.stop()
        if args.keep:
            print(f"\n临时目录保留：{tmp}")
        else:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
