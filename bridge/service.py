"""bridge/service.py —— 研数的**业务数据面**（与传输无关）：判定 / 做题聚合 / 题单。

这里原来长在 `bridge/api.py` 的 `Bridge` 类里，和 HTTP 混在一起。片 4 拆开：

    bridge/api.py        装配 + 进程入口（谁都不该 import 它的内部）
    bridge/service.py    业务数据面（Bridge / UserScopedStore）—— 片 5 的进程内
                         适配器（`bridge/coach_adapter.py`）直接打这里，不走 HTTP
    bridge/auth.py       身份判定
    bridge/static.py     静态面
    bridge/drill_routes.py  FastAPI 路由（把 HTTP 细节翻成对 service 的调用）

## 两条不能动的红线（就在这个文件里）

1. **`with_answer = (identity == "browser")`**：只有已验证的浏览器会话拿得到
   `answer` / `analysis`。`daily_questions()` 的入参就是这个值，**没有查询参数覆盖**
   （agent 无法自行索取答案 —— ADR-016 决策 4）。
2. **`_question_json(with_answer=False)` 一列也不多给**：判分与自评只要 `answer_type`
   与 `answer`，那走的是 `judge_request` 内部（`Store.question_for_judge`），
   **不经过 HTTP 响应**。
"""

from __future__ import annotations

import json
import time
from datetime import date
from http import HTTPStatus
from pathlib import Path

from bridge.auth import (
    AuthContext,
    agent_value,
    cookie_header,
    resolve_principal,
    session_value,
)
from bridge.config import REPO, Config
from bridge.middleware import RateLimiter
from bridge.static import StaticSite
from contracts.answer_types import ErrorCode
from core.judge import JudgeError, judge
from core.registry import Registry
from core.store import Store
from core.picker import filter_by_exam, pick as pick_daily


class Bridge:
    """把 store / registry / 配置绑在一起（路由用它，不自己碰全局）。"""

    def __init__(self, cfg: Config, token: str, store: Store, registry: Registry) -> None:
        self.cfg = cfg
        self.token = token
        self.cookie_value = session_value(token)
        self.agent_value = agent_value(token)
        self.store = store
        self.registry = registry
        self.limiter = RateLimiter(cfg.api_per_minute, cfg.setup_max_failures,
                                   cfg.setup_window_seconds)
        root = Path(cfg.static_root)
        self.site = StaticSite(root if root.is_absolute() else (REPO / cfg.static_root))

    # ---- 静态根：**单一真相**在 `self.site.root`（测试会就地把它换到临时站点）
    @property
    def static_root(self) -> Path:
        return self.site.root

    @static_root.setter
    def static_root(self, value: Path | str) -> None:
        self.site.root = Path(value).resolve()

    # ---- 身份（薄授权：判定本体在 bridge/auth.py 的单点）
    def _principal(self, ctx: AuthContext):
        return resolve_principal(
            ctx, cookie_name=self.cfg.cookie_name, cookie_value=self.cookie_value,
            agent_value_=self.agent_value, user_of_agent_cred=self.store.user_of_agent_cred,
            owner_user=getattr(self.cfg, "owner_user", "owner"),
            # ADR-071：顺手补透传。此前这里没传 ⇒ `Bridge._principal` 判出来的 Principal
            # 永远 `admin=False`（只有走 `DrillGateMiddleware` 的那条路才带组）。
            # 目前没有调用方读这个 `admin`，但"两条路判同一件事却给出不同答案"本身就是雷。
            admin_group=getattr(self.cfg, "admin_group", "admins"),
        )

    def identity(self, ctx: AuthContext) -> str:
        """`browser` / `agent` / `anon` —— 每请求身份判定的单点（§3.4）。"""
        return self._principal(ctx).identity

    def user_of(self, ctx: AuthContext) -> str:
        """当前请求属于**哪个用户**（多用户隔离的入口）。"""
        return self._principal(ctx).user

    def bucket_key(self, ctx: AuthContext) -> str:
        """限速桶键（§3.5）：已验证的服务间凭据用**哈希桶**（表内不存原文），其余按 IP。"""
        return self._principal(ctx).bucket

    def authed(self, ctx: AuthContext) -> bool:
        """凭据门：cookie **或** 服务间 Bearer（判定收敛在 `resolve_principal`）。"""
        return self.identity(ctx) != "anon"

    def cookie_header(self) -> str:
        """下发/续期会话 cookie 的唯一出处（`/setup` 与「滑动续期」共用）。"""
        c = self.cfg
        return cookie_header(c.cookie_name, self.cookie_value, c.cookie_ttl_days)

    # ---- 判分
    def judge_request(self, payload: dict, user: str = "owner") -> tuple[int, dict]:
        qid = payload.get("qid")
        raw = payload.get("raw_answer")
        if not isinstance(qid, str) or not isinstance(raw, str):
            return HTTPStatus.BAD_REQUEST, {"error": ErrorCode.MALFORMED_REQUEST.value,
                                            "message": "需要 qid 与 raw_answer（字符串）"}

        row = self.store.question_for_judge(qid)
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
        # 只取**这几条作答**涉及的题（`questions_by_ids` 分批 IN）——
        # 原来这里是 `list_questions()`，把整张题表拉进内存只为查 type/difficulty
        by_qid = self.store.questions_by_ids({str(r.get("qid")) for r in rows if r.get("qid")})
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
            key = str(r.get("kid") or "?")
            slot = kids.setdefault(key, {"kid": key, "n": 0, "wrong": 0, "pending": 0})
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
                        user: str = "owner", exam: str | None = None) -> list[dict]:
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
        # 走 `Store.list_kp()`（公开访问器）：**运行域不许碰 `store.conn`**（片 2 的机械护栏，
        # tests/test_dep_rules.py 的 `.conn` 静态扫描）。表小，一次给全。
        #
        # ADR-071：`exam` 也带上 —— 考纲过滤要在**排题之前**做（见下）。
        kp = {r["id"]: {"chapter": r["chapter"], "subject": r["subject"],
                        "title": r["title"], "exam": r.get("exam")}
              for r in self.store.list_kp()}
        # ADR-071：**按考纲收窄题池**（`exam` 为空 ⇒ 原样，向后兼容）。
        # 为什么在这儿（服务端）而不是前端筛：题单是服务端排的，前端拿到 8 道再筛会剩 3 道；
        # 而"数二的人每日题单里冒出概率论"就是这么来的（复核点名的第 1 天就会撞到的产品 Bug）。
        rows = filter_by_exam(rows, kp, exam)
        if not rows:
            return []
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

    def single_question(self, qid: str, *, with_answer: bool, user: str = "owner") -> dict | None:
        """**单题**（`/api/question`，ADR-063）—— 任意题都能拿到「题目本体 + 它在哪 + 练没练过」。

        复用 `_daily_question_json` 的整形（**同一个形状**，不是第二套契约）：
        题面 / 选项 / 题型 / 章节考点 / 生效难度 / done·wrong，`with_answer` 决定
        answer+analysis 在不在（判据在路由那层，和 `/api/daily` / `/api/judge` 一样写死）。

        为什么要有它：之前 answer/analysis **只随今日题单下发** ⇒ 两道产品缝
        （复核回件 2026-12-20）：① 题库里任何一道题只能"看着"、不能练（不在今日题单
        ⇒ 拿不到答案）；② SM-2 复习翻面时，不在今日题单的卡只能写一句"标准答案未在复习
        通道下发"。不是缺数据，是缺一条**浏览器会话可用的单题读法**。
        """
        row = self.store.question_full(qid)
        if row is None:
            return None
        stats = {r["qid"]: r for r in self.store.list_attempt_stats(user=user)}
        kp = {r["id"]: {"chapter": r["chapter"], "subject": r["subject"], "title": r["title"]}
              for r in self.store.list_kp()}
        return self._daily_question_json(row, stats, kp, self.store.latest_difficulties(),
                                         with_answer=with_answer)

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


class UserScopedStore:
    """把 `Store` 包一层，**把"我是谁"注入到所有按用户的方法上**（多用户隔离的收口点）。

    为什么用包装而不是改模块签名：`registry.dispatch(..., ctx=store)` 是**全体模块的统一入口**，
    改签名要动 10 个模块 + 各自测试；包装只动一处，且**新写的模块天然受保护**
    （只要它调的是 Store 上这批按用户的方法）。未列的方法原样透传。
    """

    _USER_KW = ("list_attempts", "list_attempt_stats", "record_attempt", "record_note",
                "list_notes", "get_blob", "put_blob", "put_settings",
                # ADR-027：当天题单是按人的（agent 给谁排、就只有谁看得见）
                "put_daily_plan", "get_daily_plan",
                # 2026-12-20 安全收口（评审 #4）：报错回流是**按人**写的
                #（`question_reports.user_id`）—— 漏了它，`record_report` 只能靠
                # 模块自己从 payload 里取 `_user` 侥幸没串。列进来 = 结构上收口。
                "record_report",
                # ADR-068：题库浏览的 SQL 下推查询也是按人的（`att` CTE / `learned` /
                # 笔记可见性都吃 `user_id`）—— 漏进这张表就是**全体用户的作答混在一起**。
                "qbank_browse")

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


__all__ = ["Bridge", "UserScopedStore"]
