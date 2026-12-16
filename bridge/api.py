"""bridge/api.py —— HTTP **唯一持有者** + 进程入口（`python3 -m bridge.api`）。

规格：ARCHITECTURE §11.5（路由权威）/ §12（部署）/ §13（配置与凭据）。

规则（与文档一一对应）：
  · 自有端点恰好五个：`/api/state`、`/api/judge`、`/api/daily`、**`/api/kp`**、**`/api/attempts`**（另有引导端点 `/setup`）——
    ADR-015 决策 3 说"加鉴权路径不等于加端点"；**ADR-016 把只读端点从三个扩到五个**。
    改了端点集合 ⇒ 要同批改的**活载体名单以 ADR-016 代价 1 为准**（实测 6 处：本行只是其中之一），
    此处不再自列名单（旧版本自列的"三处"与 ADR 的"四处"、实测的"六处"三份互不相同，是 2026-10-07 复核 F2）。
  · `/api/*` 与 `/m/*` 一律过 **凭据门 + 限速**；凭据 = 浏览器会话 cookie **或** 服务间 Bearer，
    二者**互不可替代**；`/setup` 是**唯一不过门**的例外（它就是换凭证的入口）
  · 模块路由 `/m/<模块>/<rpc>` 的**入参** = JSON body ⊕ 查询串（同名查询串优先，ADR-017 决策 6）；
    当前已落地的模块路由只有 `qbank`（题库浏览，ADR-017）—— 它**不是**自有端点，端点集合不受影响
  · 静态面（`/`、`/js/*`、`/assets/*`）**匿名可读**；`web/tests/**` 与任何 dotfile → **403**
  · 次序：先路径合法性（越权 → 403），后鉴权（`/api/*`、`/m/*` **无任何凭据**（cookie 或 Bearer）→ 401）
  · token 从 `MATH_DRILL_TOKEN_FILE` 指向的文件读；**缺失或为空 → 拒绝启动**（fail-closed）
  · 会话 cookie = 派生值 `HMAC-SHA256(key=token, msg="md-session-v1")`（零存储；轮换 token 即失效）
  · 服务间凭据 = 派生值 `HMAC-SHA256(key=token, msg="md-agent-v1")`（**域分离**：与 cookie 同源不同域，
    互不可推导 / 互不可替代；ADR-015 决策 3 —— 轮换 token ⇒ 两条一起失效）
  · 限速桶键按**身份**（§13.1 注①）：浏览器与未鉴权 → `ip:<来源>`；服务间 → `agent:<sha256[:16]>`
    （桶表内**不存凭据原文**）；`/setup` 仍按来源 IP（鉴权前的引导入口）
  · 绑定与端口只读 `config/server.toml`，**没有** CLI / env 覆盖
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import sqlite3
import sys
import time
import tomllib
import traceback
from datetime import date
from dataclasses import dataclass
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from contracts.answer_types import ErrorCode
from core.judge import JudgeError, judge
from core.registry import Registry
from core.store import ConflictError, Store
from core.picker import pick as pick_daily

REPO = Path(__file__).resolve().parent.parent
SESSION_MSG = b"md-session-v1"
AGENT_MSG = b"md-agent-v1"          # 服务间凭据的域分离常量（ADR-015 决策 3；≠ SESSION_MSG）
MAX_BODY_BYTES = 1 * 1024 * 1024     # 请求体上限：鉴权后防内存读穿（Content-Length 超限即 400）


# ---------------------------------------------------------------- 配置与凭据

@dataclass(frozen=True)
class Config:
    bind_host: str
    port: int
    static_root: str
    data_dir: str
    cookie_name: str
    cookie_ttl_days: int
    token_file_env: str
    api_per_minute: int
    setup_max_failures: int
    setup_window_seconds: int
    owner_user: str = "owner"
    tau_days: int = 10


def load_config(repo: Path | str = REPO) -> Config:
    with open(Path(repo) / "config" / "server.toml", "rb") as f:
        c = tomllib.load(f)
    s, a, r = c["server"], c["auth"], c["ratelimit"]
    return Config(
        bind_host=s["bind_host"], port=int(s["port"]), static_root=s["static_root"],
        data_dir=s["data_dir"], cookie_name=a["cookie_name"],
        cookie_ttl_days=int(a["cookie_ttl_days"]), token_file_env=a["token_file_env"],
        api_per_minute=int(r["api_per_minute"]),
        setup_max_failures=int(r["setup_max_failures"]),
        setup_window_seconds=int(r["setup_window_seconds"]),
        owner_user=a.get("owner_user", "owner"),
        tau_days=int(c.get("picker", {}).get("tau_days", 10)),
    )


def load_token(cfg: Config, env: dict | None = None) -> str:
    """读 token 文件；**缺失或为空 → 拒绝启动**（§13.1，不设默认 token）。"""
    env = os.environ if env is None else env
    path = env.get(cfg.token_file_env, "")
    if not path:
        raise RuntimeError(f"拒绝启动：环境变量 {cfg.token_file_env} 未设置（见 ARCHITECTURE §13.1）")
    p = Path(path)
    if not p.exists():
        raise RuntimeError(f"拒绝启动：token 文件不存在 {p}")
    token = p.read_text(encoding="utf-8").strip()
    if not token:
        raise RuntimeError(f"拒绝启动：token 文件为空 {p}")
    return token


def session_value(token: str) -> str:
    """派生式会话值（§13.3）：零存储、可重算、轮换 token 自动失效。"""
    return hmac.new(token.encode("utf-8"), SESSION_MSG, hashlib.sha256).hexdigest()


def agent_value(token: str) -> str:
    """服务间凭据（ADR-015 决策 3）：与浏览器会话**同源不同域**。

    域分离：msg 与 `SESSION_MSG` 不同 ⇒ 两条凭据互不可推导、互不可替代。
    派生红利：轮换 token ⇒ 两条**同时自动失效**，无需额外吊销机制。
    已知取舍：派生式**放弃独立吊销** —— 泄露响应只能是整体轮换（N=1 接受）。
    """
    return hmac.new(token.encode("utf-8"), AGENT_MSG, hashlib.sha256).hexdigest()


# ---------------------------------------------------------------- 限速

class RateLimiter:
    """固定窗口限速（§13.1 尾注的语义）。

    · `/api/*` 与 `/m/*`：**计全部请求**（不论成败）
    · `/setup`：**只计失败**（成功即清零），窗口内超限 → 429
    """

    def __init__(self, api_per_minute: int, setup_max_failures: int, window: int) -> None:
        self.api_limit = api_per_minute
        self.setup_limit = setup_max_failures
        self.window = window
        self._api: dict[str, tuple[float, int]] = {}
        self._setup: dict[str, tuple[float, int]] = {}

    def hit_api(self, bucket: str, now: float | None = None) -> bool:
        """返回 True 表示放行；False = 429。`bucket` 由 `Bridge.bucket_key` 单点构造。"""
        now = time.time() if now is None else now
        start, count = self._api.get(bucket, (now, 0))
        if now - start >= 60:
            start, count = now, 0
        count += 1
        self._api[bucket] = (start, count)
        return count <= self.api_limit

    def blocked_setup(self, ip: str, now: float | None = None) -> bool:
        now = time.time() if now is None else now
        start, fails = self._setup.get(ip, (now, 0))
        if now - start >= self.window:
            self._setup[ip] = (now, 0)
            return False
        return fails >= self.setup_limit

    def record_setup_failure(self, ip: str, now: float | None = None) -> None:
        now = time.time() if now is None else now
        start, fails = self._setup.get(ip, (now, 0))
        if now - start >= self.window:
            start, fails = now, 0
        self._setup[ip] = (start, fails + 1)

    def clear_setup(self, ip: str) -> None:
        self._setup.pop(ip, None)


# ---------------------------------------------------------------- 业务面

class Bridge:
    """把 store / registry / 配置 绑在一起（handler 用它，不自己碰全局）。"""

    def __init__(self, cfg: Config, token: str, store: Store, registry: Registry) -> None:
        self.cfg = cfg
        self.token = token
        self.cookie_value = session_value(token)
        self.agent_value = agent_value(token)
        self.store = store
        self.registry = registry
        self.limiter = RateLimiter(cfg.api_per_minute, cfg.setup_max_failures,
                                   cfg.setup_window_seconds)
        self.static_root = (REPO / cfg.static_root).resolve() if not Path(cfg.static_root).is_absolute() \
            else Path(cfg.static_root).resolve()
        # **fail-closed 启动校验**（Stage 4.5 审计 P0-2）：静态根里没有 index.html ⇒ 拒绝启动。
        # 为什么要在**启动时**炸：`static_root` 指向一个还没构建/拷过来的目录时，服务会"起来了但
        # 首页 404"——线上表现是整站打不开，而 systemd 说 active、日志说"起在 …"，排查方向被带偏。
        # 早炸晚炸只能选早炸：运维在 `systemctl restart` 当场就能看到原因。
        if not (self.static_root / "index.html").is_file():
            raise RuntimeError(
                f"静态根 {self.static_root} 里没有 index.html —— 拒绝启动。"
                f"构建产物没拷上去（前端 `npm run build` → rsync `frontend/dist/`），"
                f"或 config/server.toml 的 static_root 写错了。"
            )

    # ---- 工具
    def cookie_header(self) -> str:
        """下发/续期会话 cookie 的唯一出处（/setup 与「滑动续期」共用，避免两处写法漂移）。"""
        c = self.cfg
        return (f"{c.cookie_name}={self.cookie_value}; HttpOnly; Secure; "
                f"SameSite=Strict; Max-Age={c.cookie_ttl_days * 86400}; Path=/")

    def cookies(self, handler: BaseHTTPRequestHandler) -> dict[str, str]:
        raw = handler.headers.get("Cookie", "")
        out = {}
        for part in raw.split(";"):
            if "=" in part:
                k, v = part.split("=", 1)
                out[k.strip()] = v.strip()
        return out

    def bearer_of(self, handler: BaseHTTPRequestHandler) -> str:
        """取 `Authorization: Bearer <值>` 的值；无此头或形状不符 ⇒ `""`（绝不抛）。"""
        raw = handler.headers.get("Authorization", "")
        prefix = "bearer "
        if raw[:len(prefix)].lower() == prefix:
            return raw[len(prefix):].strip()
        return ""

    def identity(self, handler: BaseHTTPRequestHandler) -> str:
        """每请求的**身份判定单点**（§3.4）：返回 `browser` / `agent` / `anon`。

        为什么必须单点且必须先于限速：桶键若采信**未验证**的头，未鉴权者每换一个
        Authorization 值就换一个新桶 ⇒ 限速形同虚设（评审 B1）。故只有**已验证**的
        凭据才分档，其余一律 `anon`（回落 IP 桶）。
        两条路径都用 `hmac.compare_digest`（常数时间）；同时有效时判 `browser`（它确实是浏览器）。

        **边缘鉴权（ADR-021，2026-10-07）**：Caddy 前面挂了 Authelia（`forward_auth`），
        鉴权通过后它会注入 `Remote-User`（官方集成文档的标准做法）。这里把该头认成浏览器身份。
        ⚠️ **只信回环来源**：服务只绑 `127.0.0.1`（config/server.toml），能从这个地址连过来的
        本来就有本机权限；外网客户端无法伪造（它们连不到 8081，只到 Caddy）。
        带 `Authorization` 头的服务间请求在 Caddy 侧已被排除在 `forward_auth` 之外，
        所以 agent 那条路不受影响（两者互不冒充的纪律不破）。
        """
        remote_user = handler.headers.get("Remote-User")
        if remote_user and handler.client_address[0] == "127.0.0.1":
            return "browser"
        got = self.cookies(handler).get(self.cfg.cookie_name, "")
        if got and hmac.compare_digest(got, self.cookie_value):
            return "browser"
        bearer = self.bearer_of(handler)
        if bearer and (hmac.compare_digest(bearer, self.agent_value)        # 旧的实例级那把（归 owner）
                       or self.store.user_of_agent_cred(bearer)):          # 每人一把（agent_creds）
            return "agent"
        return "anon"

    def user_of(self, handler: BaseHTTPRequestHandler) -> str:
        """当前请求属于**哪个用户**（多用户隔离的入口）。

        · Caddy 过 Authelia 后注入 `Remote-User`（且只信回环来源）⇒ 就是那个人；
        · 服务间 Bearer ⇒ **凭据的主人**（`agent_creds` 表，每人一把；旧的实例级那把仍是 `owner`）；
        · 浏览器兜底 cookie / 未鉴权 ⇒ `owner`（兜底）。
        """
        remote = handler.headers.get("Remote-User")
        if remote and handler.client_address[0] == "127.0.0.1":
            who = remote.strip() or "owner"
            # ⚠️ 管理员映射到 `owner`：历史数据（attempts/blob）都挂在 owner 名下，
            # 不做这个映射 = 换成 Authelia 登录后**自己看不见自己的进度**（config: auth.owner_user）
            return "owner" if who == getattr(self.cfg, "owner_user", "owner") else who
        bearer = self.bearer_of(handler)
        if bearer:
            who = self.store.user_of_agent_cred(bearer)
            if who:
                return "owner" if who == getattr(self.cfg, "owner_user", "owner") else who
        return "owner"

    def bucket_key(self, handler: BaseHTTPRequestHandler) -> str:
        """限速桶键（§3.5）：已验证的服务间凭据用**哈希桶**（表内不存原文），其余按来源 IP。"""
        if self.identity(handler) == "agent":
            # 用**请求里实际带的那把**凭据做桶键 ⇒ 每人一个桶（否则所有人共用一个桶、互相挤额度）
            bare = self.bearer_of(handler) or self.agent_value
            return "agent:" + hashlib.sha256(bare.encode("utf-8")).hexdigest()[:16]
        return "ip:" + handler.client_address[0]

    def authed(self, handler: BaseHTTPRequestHandler) -> bool:
        """凭据门：cookie **或** 服务间 Bearer（判定收敛在 `identity`，此处只做二值化）。"""
        return self.identity(handler) != "anon"

    def static_path(self, url_path: str) -> tuple[Path | None, int]:
        """返回 (文件路径 | None, HTTP 状态)。403 = 越权；404 = 不存在。"""
        rel = url_path.lstrip("/") or "index.html"
        rel = rel.split("?", 1)[0]
        parts = [p for p in rel.split("/") if p]
        if any(p.startswith(".") for p in parts):      # dotfile 一律 403
            return None, HTTPStatus.FORBIDDEN
        if parts and parts[0] == "tests":              # web/tests/** 一律 403
            return None, HTTPStatus.FORBIDDEN
        candidate = (self.static_root / rel).resolve()
        # 目录穿越 / **兄弟目录**一律 403。
        # ⚠️ 旧写法 `str(candidate).startswith(str(root))` 是个真漏洞（Stage 4.5 审计 P0-2）：
        # 前缀比较不认目录边界，`static_root=/srv/site` 时 `/srv/site-private/x` 也"startswith"
        # 通过 —— 而 `.resolve()` 已经展开了符号链接，所以一条指向兄弟目录的软链就能读到站外文件。
        # `is_relative_to()` 按**路径分量**比较，没有这个歧义（Python 3.9+）。
        if not candidate.is_relative_to(self.static_root):
            return None, HTTPStatus.FORBIDDEN          # 目录穿越 / 站外符号链接
        if not candidate.is_file():
            return None, HTTPStatus.NOT_FOUND
        return candidate, HTTPStatus.OK

    def judge_request(self, payload: dict, user: str = "owner") -> tuple[int, dict]:
        qid = payload.get("qid")
        raw = payload.get("raw_answer")
        if not isinstance(qid, str) or not isinstance(raw, str):
            return HTTPStatus.BAD_REQUEST, {"error": ErrorCode.MALFORMED_REQUEST.value,
                                            "message": "需要 qid 与 raw_answer（字符串）"}

        row = self.store.conn.execute(
            "SELECT answer_type, answer, type, kid FROM questions WHERE id=?", (qid,)
        ).fetchone()
        if row is None:
            return HTTPStatus.NOT_FOUND, {"error": ErrorCode.UNKNOWN_QID.value,
                                          "message": f"题库没有 {qid}"}
        try:
            result = judge(raw, answer_type=row["answer_type"], canonical=row["answer"],
                           q_type=row["type"])
        except JudgeError as exc:
            return HTTPStatus.BAD_REQUEST, {"error": exc.code, "message": str(exc)}

        self.store.record_attempt(qid=qid, kid=row["kid"], result=result,
                                  user_ms=payload.get("user_ms"), device=payload.get("device"),
                                  user=user)
        return HTTPStatus.OK, result

    def attempts_summary(self, *, days: int = 30, limit: int = 200,
                         user: str = "owner") -> dict:
        """做题记录的**聚合**（ADR-016 决策 2 的只读端点数据面）。

        为什么聚合而不是原样给：agent 要的是"你在哪弱"，不是流水账；
        且原样给会把上下文塞爆。**标题/答案一律不出**——只回判定结果与题号/考点。
        时间**降到天**（`day`），不给秒级时间戳：那会成为系统里第一个
        "能还原你几点在做题"的读面（评审 Q7②）。
        """
        since = time.time() - days * 86400
        rows = [r for r in self.store.list_attempts(user=user)
                if float(r.get("ts") or 0) >= since]
        by_qid = {q["id"]: q for q in self.store.list_questions()}
        # ADR-026：难度取**生效值**（agent 判定优先），与 /api/daily、qbank 同口径。
        # 只看原生 questions.difficulty（大多为空）⇒ byDifficulty 会把 agent 评过的题全归进 "None"。
        adiff = self.store.latest_difficulties()
        # ⚠️ `correct` 是**三态**：`1` 对 / `0` 错 / `None` **待自评**（ADR-030）。
        # 旧写法 `bool(r.get("correct"))` 把 None 归进"错"⇒ 同一道题 qbank 列表说"做错了"、
        # 详情说"待自评"；再自评一次还会变成"一次作答计两次、其中一次算错"
        # —— 复核报告 缺陷-10 的缝。`pending` 单独计数，正确率只按**判过的**算。
        totals = {"n": len(rows), "correct": 0, "wrong": 0, "pending": 0, "accuracy": None}
        kids: dict[str, dict] = {}
        diffs: dict[str, dict] = {}
        for r in rows:
            raw = r.get("correct")
            ok = raw == 1
            pending = raw is None
            if pending:
                totals["pending"] += 1
            else:
                totals["correct" if ok else "wrong"] += 1
            for bucket, key in ((kids, str(r.get("kid") or "?")), (None, None)):
                if bucket is None:
                    break
                slot = bucket.setdefault(key, {"kid": key, "n": 0, "wrong": 0, "pending": 0})
                slot["n"] += 1
                if pending:
                    slot["pending"] += 1
                elif not ok:
                    slot["wrong"] += 1
            q = by_qid.get(r.get("qid")) or {}
            eff = adiff.get(r.get("qid"), {}).get("difficulty", q.get("difficulty"))
            dk = str(eff if eff is not None else "?")
            slot = diffs.setdefault(dk, {"difficulty": dk, "n": 0, "wrong": 0, "pending": 0})
            slot["n"] += 1
            if pending:
                slot["pending"] += 1
            elif not ok:
                slot["wrong"] += 1
        judged = totals["n"] - totals["pending"]
        if judged:
            totals["accuracy"] = round(totals["correct"] / judged, 4)
        recent = [{
            "day": time.strftime("%Y-%m-%d", time.localtime(float(r.get("ts") or 0))),
            "qid": r.get("qid"), "kid": r.get("kid"),
            # 三态如实下发（前端据此显示「待自评」而不是"做错"）
            "correct": None if r.get("correct") is None else (r.get("correct") == 1),
            "verdict": r.get("verdict"),
            "user_ms": r.get("user_ms"),
            "type": (by_qid.get(r.get("qid")) or {}).get("type"),
            "difficulty": adiff.get(r.get("qid"), {}).get("difficulty",
                        (by_qid.get(r.get("qid")) or {}).get("difficulty")),
        } for r in rows[-limit:]]
        for slot in list(kids.values()) + list(diffs.values()):
            judged_slot = slot["n"] - slot["pending"]
            slot["accuracy"] = round((judged_slot - slot["wrong"]) / judged_slot, 4) if judged_slot else None
        return {"schemaVersion": 1, "window": {"days": days, "since": since},
                "totals": totals,
                "byKid": sorted(kids.values(), key=lambda x: (-x["wrong"], x["kid"])),
                "byDifficulty": sorted(diffs.values(), key=lambda x: x["difficulty"]),
                "recent": recent}

    # ---- 题库（替代 fork 的 data-questions.js；BOUNDARY §0 的「替换」裁定）
    @staticmethod
    def _question_json(row, *, with_answer: bool = True) -> dict:
        """DB 行 → 前端题目对象（形状与 fork 的 QDATA 一致：options 是数组）。"""
        opts = row["options"]
        try:
            options = json.loads(opts) if opts else None
        except (TypeError, json.JSONDecodeError):
            options = None
        q = {
            "id": row["id"], "kid": row["kid"], "type": row["type"],
            "stem": row["stem"], "options": options,
            "difficulty": row["difficulty"], "source": row["source"],
            # ADR-029：**题型要下发** —— 没有它，前端只能"有 options 就是选择题、否则就填空"，
            # 而语料题（answer_type='self_report'，占练习池 98%）只能自评、填什么都是 400。
            # 注意这是"题型"不是"答案"：不破答案分层（ADR-016 决策 4）。
            "answerType": row["answer_type"],
        }
        if with_answer:
            q["answer"] = row["answer"]
            q["analysis"] = row["analysis"] or ""
        return q

    def daily_questions(self, limit: int = 8, *, with_answer: bool = True,
                        user: str = "owner") -> list[dict]:
        """当日题单：交给 `modules/picker` 选（按天确定 · 跨章铺开 · 先新后旧 · 错题回炉）。

        端点只做两件事：**取数**（练习池 + **该用户**的作答统计 + 考点表）与**包装**（`_question_json`）。
        选题逻辑在模块里（`modules/picker/module.py`），有自己的性质测试；`tau_days` 来自配置（单源）。
        """
        # ADR-019 决策 4：**未审核的语料题不进练习池**。练习池 = practice_pool()（排除 verify='unverified'），
        # 而 `list_questions()` 仍给"题库栏目"用 —— "看得见"与"能拿来练"是两条不同的门。
        rows = self.store.practice_pool()
        if not rows:
            return []
        stats = {r["qid"]: r for r in self.store.list_attempt_stats(user=user)}
        # ADR-026：`kp` 多取一个 `title` —— 题单里每道题要能把 kid 翻成**人话**（agent 认得出"哪几道是概率"）。
        kp = {r["id"]: {"chapter": r["chapter"], "subject": r["subject"], "title": r["title"]}
              for r in self.store.conn.execute("SELECT id, chapter, subject, title FROM kp")}
        # ADR-026 修正：难度取**生效值**（agent 判定优先）—— 与题库页/控制台同一个口径。
        # 实测：`questions.difficulty` 原生列 6071/6120 为空、但 `agent_difficulty` 覆盖 6022 道；
        # 只看原生列 ⇒ 题单里 8/8 显示"难度没标"，而同一批题在题库页明明有难度（两处真值）。
        adiff = self.store.latest_difficulties()
        today = date.today()

        # ADR-027：**agent 排的题单优先** —— 写了几道就是几道（不补位），顺序即 plan 的顺序。
        # 用练习池反查（未审核的题在写入口就被 400 挡掉了）；查不到的题直接跳过、不编造。
        plan = self.store.get_daily_plan(day=today.isoformat(), user=user)
        if plan and plan["items"]:
            by_id = {r["id"]: r for r in rows}
            planned = []
            for item in plan["items"]:
                row = by_id.get(item["qid"])
                if row is None:
                    continue
                q = self._daily_question_json(row, stats, kp, adiff, with_answer=with_answer)
                q["planReason"] = item.get("reason")
                planned.append(q)
            return planned

        picked = pick_daily(rows, stats=stats, kp=kp, limit=limit,
                            today=today, tau_days=self.cfg.tau_days)
        return [self._daily_question_json(r, stats, kp, adiff, with_answer=with_answer) for r in picked]

    def daily_plan_meta(self, *, user: str = "owner") -> dict:
        """当天题单的**来源**（ADR-027）：控制台据此判断"我缓存的那份是不是过期了"。"""
        day = date.today().isoformat()
        plan = self.store.get_daily_plan(day=day, user=user)
        if not plan:
            return {"active": False, "day": day, "revision": 0, "count": 0, "rationale": None}
        items = plan["items"]
        return {"active": bool(items), "day": day, "revision": plan["revision"],
                "count": len(items), "rationale": plan.get("rationale")}

    def _daily_question_json(self, row: dict, stats: dict, kp: dict, adiff: dict, *,
                             with_answer: bool) -> dict:
        """题单里的一道题 = 题目本体 + **「它在哪、练没练过」**（ADR-026）。

        为什么要有这一层：题单以前只给 `kid` 码与题号，agent 拿它**分不出科目/章**
        （实测过：它按题号前缀猜科目，猜错 —— `imp.jmdw-gailv.*` 是**来源书**的 slug，不是科目），
        于是"按学过/没学过分堆"这件事在数据上根本不成立。

        ⚠️ 红线不变：`answer` / `analysis` 只由 `with_answer` 决定（agent 身份不给，ADR-016 决策 4）；
        `stem` 仍在（浏览器要渲染卡片）—— agent 侧由插件的 `summarizeDaily` 负责**不渲染**它。
        """
        q = self._question_json(row, with_answer=with_answer)
        node = kp.get(row.get("kid") or "") or {}
        st = stats.get(row["id"]) or {}
        attempts = int(st.get("n") or 0)
        correct = int(st.get("correct") or 0)
        q["chapter"] = node.get("chapter")          # 章（= 题目类型）
        q["subject"] = node.get("subject")          # 科目 id（calculus / linear / prob）
        q["kidTitle"] = node.get("title")           # 考点人话
        q["done"] = attempts > 0                    # 作答状态（该用户自己的）
        q["wrong"] = attempts > 0 and correct == 0  # 做过但从没做对过
        # 难度：**agent 判定优先**（ADR-018 决策 2 的读取口径，与 qbank 模块 `_difficulty_fields` 同源）
        agent_rated = adiff.get(row["id"]) or {}
        if agent_rated:
            q["difficulty"] = agent_rated.get("difficulty")
        q["difficultyBase"] = row.get("difficulty")
        q["difficultySource"] = ("agent" if agent_rated
                                 else ("question" if row.get("difficulty") is not None else "none"))
        return q


# ---------------------------------------------------------------- HTTP

class UserScopedStore:
    """把 `Store` 包一层，**把"我是谁"注入到所有按用户的方法上**（多用户隔离的收口点）。

    为什么用包装而不是改模块签名：`registry.dispatch(..., ctx=store)` 是**全体模块的统一入口**，
    改签名要动 10 个模块 + 各自测试；包装只动一处，且**新写的模块天然受保护**
    （只要它调的是 Store 上这批按用户的方法）。未列的方法原样透传。
    """

    _USER_KW = ("list_attempts", "list_attempt_stats", "record_attempt", "record_note",
                "list_notes", "get_blob", "put_blob", "put_settings",
                # ADR-027：当天题单是按人的（agent 给谁排、就只有谁看得见）
                "put_daily_plan", "get_daily_plan")

    def __init__(self, store, user: str) -> None:
        self._store = store
        self._user = user or "owner"

    def __getattr__(self, name: str):
        attr = getattr(self._store, name)
        if name not in self._USER_KW:
            return attr

        def scoped(*a, **kw):
            kw.setdefault("user", self._user)
            return attr(*a, **kw)

        return scoped


class Handler(BaseHTTPRequestHandler):
    server_version = "math-drill"
    bridge: Bridge          # 由 make_server 注入（类属性）

    def log_message(self, fmt, *args):
        """写访问日志到 stderr（systemd 收到 /var/log/math-drill.log）。

        ⚠️ **必须抹掉 query 串**（2026-10-07 修，既存缺陷）：`/setup?t=<主 token>` 会把
        **主 token 明文**写进日志（实测生产日志 10 处、文件 0644，与 §13.3⑤「不记 token 值」相反）。
        治本在这里（记不出原文）；治标是 `/etc/tmpfiles.d/math-drill.conf` 的 0640（见 deploy/tmpfiles.d/）
        —— ⚠️ **不是** unit 里的 `LogFileMode`：那个指令**不存在**（2026-10-07 复核 F1 实测
        `systemd-analyze verify` 报 `Unknown key name`），写了等于没写、还会让 PID1 每次启动抱怨。
        不采用"只对 /setup 特判"：任何端点将来带敏感 query 都会同样泄漏，一律不记 query 更稳。
        """
        msg = fmt % args
        msg = re.sub(r"(/[^\s?]*)\?[^\s]*", r"\1", msg)     # `GET /setup?t=xx HTTP/1.1` → `GET /setup HTTP/1.1`
        sys.stderr.write("%s - %s\n" % (self.address_string(), msg))

    # ---- 公共
    def _send(self, status: int, body: dict, *, extra_headers: list[tuple[str, str]] | None = None):
        self._responded = True          # 兜底层据此避免"发第二遍响应"（ADR-030）
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        headers = list(extra_headers or [])
        # 滑动续期（v2.12）：已鉴权的请求顺带把 cookie 的有效期续上。
        # 为什么需要：浏览器对 cookie 寿命有硬顶（Chrome ≤ 400 天），改大 Max-Age 没用；
        # 续期后"只要偶尔用一次就永不过期"，配合"token 本身无过期"= 永久鉴权。
        if getattr(self, "_refresh_cookie", False):
            headers.append(("Set-Cookie", self.bridge.cookie_header()))
        for k, v in headers:
            self.send_header(k, v)
        self.end_headers()
        if getattr(self, "_head_only", False):
            return                      # HEAD = GET 的头 + 空 body（Content-Length 仍是 GET 的值）
        self.wfile.write(data)

    def _send_file(self, path: Path):
        self._responded = True
        # 后缀统一小写再查表（Stage 4.5）：`.PNG` / `.HTML` 这类大写后缀在磁盘上真实存在
        # （OCR 语料与打包工具都会产出），大小写敏感地查表会静默落 octet-stream ——
        # 对 `.html` 更是会漏掉下面的 no-cache，退化成白屏那条路。
        suffix = path.suffix.lower()
        ctype = {
            ".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8",
            ".css": "text/css; charset=utf-8", ".json": "application/json; charset=utf-8",
            ".svg": "image/svg+xml", ".png": "image/png", ".ico": "image/x-icon",
            # ADR-034：frontend/dist 的构建产物需要这两行。缺了会退回 octet-stream ——
            # 字体被浏览器**静默不应用**（ADR-033 同类失效），.mjs 被 ESM 加载器拒收。
            ".woff2": "font/woff2", ".woff": "font/woff", ".ttf": "font/ttf",
            ".webp": "image/webp", ".mjs": "text/javascript; charset=utf-8",
        }.get(suffix, "application/octet-stream")
        data = path.read_bytes()
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", ctype)
        # HEAD 也要给出**与 GET 相同**的 Content-Length（`curl -I` 的验收就靠它），只是不发 body
        self.send_header("Content-Length", str(len(data)))
        # ADR-038：**HTML 一律 no-cache**。生产 Caddy 给 `/assets/*` 打了 `immutable` 长缓存，
        # 而 `index.html` 引用的 chunk 名带内容哈希 —— 发版后浏览器若拿旧 HTML，就会去拉
        # 已经被删掉的旧 chunk，结果不是"样式旧了"而是**整页白屏**。assets 由哈希兜住，
        # HTML 只能靠这个头。
        if suffix == ".html":
            self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        if not getattr(self, "_head_only", False):
            self.wfile.write(data)

    def _read_json(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0:
            return {}
        if n > MAX_BODY_BYTES:
            raise ValueError(f"请求体过大（上限 {MAX_BODY_BYTES} 字节）")
        try:
            return json.loads(self.rfile.read(n).decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            # **不许静默当空对象**（旧行为会把"客户端发错格式"变成"服务端说缺参数"，两边都糊涂）。
            # 抬成 ValueError ⇒ 模块路由与 `_safe_dispatch` 都映射 400。
            raise ValueError("请求体不是合法 JSON") from None

    # ---- 引导端点（唯一不过 token 门）
    def _handle_setup(self, query: dict) -> None:
        b = self.bridge
        ip = self.client_address[0]
        if b.limiter.blocked_setup(ip):
            self._send(HTTPStatus.TOO_MANY_REQUESTS, {"error": "rate_limited"})
            return
        given = (query.get("t") or [""])[0]
        if given and hmac.compare_digest(given, b.token):
            b.limiter.clear_setup(ip)
            self._send(HTTPStatus.FOUND, {"ok": True},
                       extra_headers=[("Set-Cookie", b.cookie_header()), ("Location", "/")])
            return
        b.limiter.record_setup_failure(ip)
        self._send(HTTPStatus.UNAUTHORIZED, {"error": "unauthorized"})   # 不回显任何信息

    # ---- 路由
    def _dispatch(self, method: str) -> None:
        b = self.bridge
        parsed = urlparse(self.path)
        path, query = parsed.path, parse_qs(parsed.query)

        if path == "/setup":
            self._handle_setup(query)
            return

        if path.startswith("/api/") or path.startswith("/m/"):
            if not b.limiter.hit_api(b.bucket_key(self)):
                self._send(HTTPStatus.TOO_MANY_REQUESTS, {"error": "rate_limited"})
                return
            if not b.authed(self):
                self._send(HTTPStatus.UNAUTHORIZED, {"error": "unauthorized"})
                return
            # 滑动续期**只对浏览器**（评审 B2）：无条件置位会把浏览器会话值
            # 经 Set-Cookie 发给持 agent 凭据者 ⇒ §3.2 的"互不可替代"单向失效。
            self._refresh_cookie = b.identity(self) == "browser"

            if path == "/api/state":
                if method == "GET":
                    self._send(HTTPStatus.OK, b.store.get_blob(b.user_of(self)))
                else:
                    payload = self._read_json()
                    try:
                        blob = b.store.put_blob(payload.get("base_version", -1),
                                                payload.get("data", {}),
                                                user=b.user_of(self))
                    except ConflictError as exc:
                        self._send(HTTPStatus.CONFLICT, {"error": "conflict", "latest": exc.latest})
                        return
                    self._send(HTTPStatus.OK, blob)
                return

            if path == "/api/daily" and method == "GET":
                blob = b.store.get_blob(b.user_of(self))
                # ADR-016 决策 4：**判定写死在这里** —— daily_questions/_question_json 都没有
                # request 上下文，identity 需要 handler ⇒ 只有这一层能算。
                # 判据 `== "browser"`（fail-closed）：只有已验证的浏览器会话拿得到 answer/analysis。
                # **不提供任何查询参数覆盖**（agent 无法自行索取答案）。
                with_answer = b.identity(self) == "browser"
                # ADR-027：`plan` 是**题单来源**（谁排的、第几版）；控制台据此决定要不要
                # 丢掉它缓存里的当天清单（详 §11.5 与 ADR-027 代价 2）。
                self._send(HTTPStatus.OK, {"server_version": blob["server_version"],
                                           "daily": blob["data"].get("daily"),
                                           "plan": b.daily_plan_meta(user=b.user_of(self)),
                                           "questions": b.daily_questions(with_answer=with_answer,
                                                                        user=b.user_of(self))})
                return

            if path == "/api/kp" and method == "GET":
                # ADR-016 决策 1：只读目录（把 kid 翻译成人话）。纯目录，无题目正文。
                self._send(HTTPStatus.OK, {"schemaVersion": 1, "items": b.store.list_kp()})
                return

            if path == "/api/attempts" and method == "GET":
                # ADR-016 决策 2：只读做题记录（复盘用）。只回判定结果与题号/考点，
                # **不回 stem/answer/analysis**；时间降粒度到"天"（不给秒级时间戳）。
                try:
                    days = max(1, min(365, int((query.get("days") or ["30"])[0])))
                    limit = max(1, min(500, int((query.get("limit") or ["200"])[0])))
                except ValueError:
                    self._send(HTTPStatus.BAD_REQUEST, {"error": ErrorCode.MALFORMED_REQUEST.value,
                                                        "message": "days/limit 必须是整数"})
                    return
                self._send(HTTPStatus.OK, b.attempts_summary(days=days, limit=limit, user=b.user_of(self)))
                return

            if path == "/api/judge" and method == "POST":
                status, body = b.judge_request(self._read_json(), user=b.user_of(self))
                self._send(status, body)
                return

            if path.startswith("/m/"):
                parts = [p for p in path.split("/") if p]
                if len(parts) != 3:
                    self._send(HTTPStatus.NOT_FOUND, {"error": "not_found"})
                    return
                root, name, rpc = parts
                # ⚠️ URL 的根段是 `m`（模块路由前缀），而装载器里的键是 `<根目录>/<名>`
                # （`modules/qbank`）—— **两者不是同一个字符串**。原实现直接拼 `m/<名>`，
                # 于是**任何**模块 rpc 都 404（既存用例只断言"没装载的模块要 404"，
                # 这条拼错就一直没红灯）。ADR-017 决策 7。
                key = next((k for k in (f"modules/{name}", f"generators/{name}")
                            if k in b.registry.loaded), f"modules/{name}")
                # 入参 = JSON body ⊕ 查询串（ADR-017 决策 6）。理由：模块 README 里写死的
                # 接口形态是 `GET /m/<模块>/<rpc>?k=v`，而 `_read_json()` 只读 body ——
                # 不合并的话查询串会被**静默丢弃**（模块只拿到 {}，还不报错）。
                # 同名参数**查询串优先**；GET 本来就没有 body，故不影响既有调用方。
                payload = self._read_json()
                payload.update({k: (v[-1] if isinstance(v, list) and v else v)
                                for k, v in query.items()})
                # 把"当前是谁"交给模块（保留键 `_user`）——放在合并之后 ⇒ **客户端传同名值会被覆盖**，
                # 不能靠它冒充别人。模块（ADR-022 的 feedback）需要它做归属。
                payload["_user"] = b.user_of(self)
                try:
                    out = b.registry.dispatch(key, rpc, payload,
                                              ctx=UserScopedStore(b.store, b.user_of(self)))
                except KeyError as exc:
                    self._send(HTTPStatus.NOT_FOUND, {"error": "no_such_rpc", "message": str(exc)})
                    return
                except ValueError as exc:
                    # 模块用 ValueError 表示"入参不合法"（ADR-018 起有写 rpc，需要 400 这个档位：
                    # 没有它，模块一抛错就没人接，连接被直接掐掉，调用方看不到任何原因）。
                    self._send(HTTPStatus.BAD_REQUEST,
                               {"error": ErrorCode.MALFORMED_REQUEST.value, "message": str(exc)})
                    return
                self._send(HTTPStatus.OK, out if isinstance(out, dict) else {"result": out})
                return

            self._send(HTTPStatus.NOT_FOUND, {"error": "not_found"})
            return

        # 静态面（匿名可读；越权 403）
        fp, status = b.static_path(path)
        if status != HTTPStatus.OK or fp is None:
            self._send(status, {"error": "forbidden" if status == HTTPStatus.FORBIDDEN else "not_found"})
            return
        self._send_file(fp)

    def do_GET(self) -> None:
        self._safe_dispatch("GET")

    def do_HEAD(self) -> None:
        """`curl -I` / 监控探活要用的**只回头不回 body**的 GET（Stage 4.5 审计 P0-2）。

        路由语义故意与 GET 完全一致（`_safe_dispatch` 里把 HEAD 映射成 GET 再记上
        `_head_only`）：否则 `HEAD /api/daily` 会因为 `method == "GET"` 的判断落到 404，
        线上验收就会看到一个"GET 好好的、HEAD 说没有"的幽灵 API。
        ⚠️ 不覆盖 `do_HEAD` 的旧行为是 `socketserver` 直接回 **501** —— 很多人以为"HEAD 不支持，
        无所谓"，但监控系统/负载均衡探活默认头就是 HEAD，501 会被当成后端挂了。
        """
        self._safe_dispatch("HEAD")

    def do_POST(self) -> None:
        self._safe_dispatch("POST")

    def do_PUT(self) -> None:
        self._safe_dispatch("PUT")

    def _safe_dispatch(self, method: str) -> None:
        """**统一异常兜底**（ADR-030）：路由里任何没被接住的异常，都不许变成"连接被掐掉"。

        为什么必须有：`socketserver` 的兜底行为是**直接关连接**，客户端只看到网络错误
        （实测：库被另一个连接锁住时，`POST /api/judge` 等了 5 秒后被掐断 ——
        用户视角是"网络问题"，实际是服务端 `sqlite3.OperationalError: database is locked`，
        而且 attempts 不落账、重试还会叠加重复记账）。
        ⇒ 这里把三类收成明确状态码：库忙 **503**、入参/契约 **400**、其它未预期 **500**（都留日志）。
        ⚠️ 回给客户端的正文**只有错误码**，绝不带 payload / 凭据 / SQL。

        ⚠️ 两条自查（复核报告 缺陷-05 的两个缝）：
        · **503 只给"忙/锁"**：`OperationalError` 的文案不含 busy/locked 时说明是**结构性故障**
          （表没了 / 库坏了 / schema 没迁上）——那种情况给 503 会让客户端按"可重试"契约
          **永远重试一个不会好的错误**，所以一律 500。
        · **`_responded` 每请求复位**：它是实例属性，而 `BaseHTTPRequestHandler` 一连接一个实例；
          今天 `protocol_version` 是默认的 HTTP/1.0（一连接一请求）所以不会串，
          但将来谁把它改成 HTTP/1.1（看起来像性能优化、不会有测试变红），残留标记就会吞掉
          后续请求的响应 ⇒ 在这里复位，把这个雷拆掉。
        · 新增 `do_*`（如 `do_DELETE`）**必须**也走本方法（现在 GET/HEAD/POST/PUT 都走）。
        · **HEAD 映射成 GET**：路由按 GET 走（否则 `HEAD /api/daily` 会落到 404），
          再由 `_head_only` 把 body 掐掉 —— 头与状态码与 GET 逐字一致。
        """
        self._responded = False
        self._head_only = method == "HEAD"   # 只发头，不发 body（`_send` / `_send_file` 各查一次）
        method = "GET" if self._head_only else method
        try:
            self._dispatch(method)
        except sqlite3.OperationalError as exc:
            busy = "busy" in str(exc).lower() or "locked" in str(exc).lower()
            self.log_error("%s %s %s: %s", "db_busy" if busy else "db_error",
                           method, urlparse(self.path).path, exc)
            if busy:
                self._send_if_not_sent(HTTPStatus.SERVICE_UNAVAILABLE,
                                       {"error": "locked", "message": "数据库忙（写锁未释放）—— 稍后重试"})
            else:
                # 结构性故障（表缺失/库损坏/迁移没跑）：**不是**"稍后重试"能好的事
                traceback.print_exc()
                self._send_if_not_sent(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "internal"})
        except ValueError as exc:
            # 模块路由已经自己接 ValueError → 400；这条兜住**端点侧**的同类（例如请求体不是 JSON）
            self._send_if_not_sent(HTTPStatus.BAD_REQUEST,
                                   {"error": ErrorCode.MALFORMED_REQUEST.value, "message": str(exc)})
        except Exception:                       # noqa: BLE001 —— 兜底就是它的职责
            # ⚠️ 用 `traceback` 自己打：`BaseHTTPRequestHandler.log_error(fmt, *args)` **不收 kwargs**
            #（曾经写成 `exc_info=True` ⇒ 兜底自己抛 TypeError，连接照样被掐断 —— 兜底必须比被兜的东西更结实）。
            self.log_error("unhandled %s %s", method, urlparse(self.path).path)
            traceback.print_exc()
            self._send_if_not_sent(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "internal"})

    def _send_if_not_sent(self, status: int, body: dict) -> None:
        """已经回过响应就别再发第二遍（HTTP 一次响应，重复 `_send` 会污染连接）。"""
        if getattr(self, "_responded", False):
            return
        self._send(status, body)


def make_server(cfg: Config, bridge: Bridge) -> ThreadingHTTPServer:
    """建服务（测试用 port=0 拿随机端口；生产读 server.toml）。"""
    handler = type("BoundHandler", (Handler,), {"bridge": bridge})
    return ThreadingHTTPServer((cfg.bind_host, cfg.port), handler)


def build(repo: Path | str = REPO, *, phase: str = "1") -> tuple[Config, Bridge]:
    """装配：配置 + token + store + registry（启动失败即抛，不给半活状态）。"""
    repo = Path(repo)
    cfg = load_config(repo)
    token = load_token(cfg)
    store = Store(cfg.data_dir)
    registry = Registry(repo, phase=phase)
    registry.load_all()
    return cfg, Bridge(cfg, token, store, registry)


def main() -> int:
    cfg, bridge = build()
    srv = make_server(cfg, bridge)
    print(f"math-drill 起在 http://{cfg.bind_host}:{srv.server_port}"
          f"（已装载 {len(bridge.registry.loaded)} 个模块；静态根 {bridge.static_root}）",
          flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        bridge.store.close()
        srv.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
