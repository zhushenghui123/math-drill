"""modules/qbank/module.py —— 题库浏览（栏目 / 分类 / 题卡 / 详情）+ agent 定难度。
规格：ADR-017（只读浏览）、ADR-018（agent 写难度的唯一动作）。

三个 rpc，走 bridge **既有**的模块路由 `/m/qbank/<rpc>`（**不加端点** —— bridge 自有
端点集合仍是五个，§11.5 与 refcheck 的 C2b 都不动）：

  · `list`            → 栏目页：学科聚合 + **按章的题目类型分组** + 题目卡片列表
  · `detail`          → 详情页：题面 + 难度 + 我的作答史 + agent 复盘
  · `set_difficulty`  → **唯一的写动作**（ADR-018）：把 agent 判定的难度记一条

`list` 的筛选（ADR-025 加了后三个）：

  subject / chapter / kid / done / wrong —— 老五个，缺省不过滤；
  **difficulty**（生效难度 1-4，agent 判定优先）/ **exclude_qids**（排重名单，上限 500）/
  **learned**（只看"本用户做过题的**章**"）/ **practiceable**（只回**能练的** —— 与
  `Store.practice_pool()` 同源的 `verify != 'unverified'`，agent 排题时该带上，否则候选里大半不能练）。

⚠️ **两套纪律是有意并存的**：老参数 `_bool_of` 认不出就"不过滤"（上线在先、调用方依赖它），
新参数一律 **fail-closed**（越界/认不出 ⇒ `ValueError` ⇒ bridge 转 **400**）—— 否则
`difficulty=abc` 会静默退化成"不过滤"，又是一次假绿（2026-10-11 教训：参数传了等于没传、还不报错）。

**难度的两条来源**（ADR-018 决策 2）：题库自带的 `questions.difficulty` 是数据管线的产物，
agent 判定另存 `agent_difficulty`（append-only，取最新）。读取时**agent 优先**：
`difficulty` = 生效值、`difficultyBase` = 题库原生、`difficultySource` = `agent` / `question`。
两者混写一列的话，重灌题库那天 agent 的判定会被静默抹掉。

四条纪律（写在这里，改代码前先读）：
  ① **只读为主**：`list`/`detail` 不写任何表、不做判定（判定一律 `core.judge`，铁律 3）；
     唯一的写动作是 `set_difficulty`，且**只写 `agent_difficulty` 一张表**。
  ② **不回答案**：题目行一律取 `store.list_question_views()` / `get_question_view()`
     —— 这两个访问器的列白名单里**根本没有 answer/analysis**（ADR-017 决策 3）。
     用结构保证，不靠"这里记得删"。
  ③ **时间降粒度到天**：与 `/api/attempts` 同口径 —— 不把"你几点在做题"发出去。
  ④ **两个指标的定义写死**（免得 UI 与后端各算一套）：
     · 完成度 `coverage` = **做过的题数 / 总题数**（做过一次就算，不重复计）
     · 综合评分 `score`  = **做对过的题数 / 总题数**（"掌握度"的口径：对过才算掌握）
     分母都是**该栏目当前题量**，都取百分比整数。
"""

from __future__ import annotations

from datetime import datetime, timezone

__all__ = ["on_request", "MAX_LIMIT", "DEFAULT_LIMIT", "DIFF_MIN", "DIFF_MAX", "MAX_EXCLUDE_QIDS"]

DIFF_MIN, DIFF_MAX = 1, 4        #: 难度值域（ARCHITECTURE §3.1：INT 1-4）

#: `exclude_qids` 的上限（ADR-025 风险 R4）：排重名单而已，超了就是调用方在往请求里塞上下文。
MAX_EXCLUDE_QIDS = 500

#: 一页最多返回多少题 —— 防止把浏览器/agent 的上下文一次塞爆（与 /api/attempts 的 limit 同理）。
MAX_LIMIT = 200
DEFAULT_LIMIT = 80


def on_request(rpc: str, payload: dict, ctx):
    """`/m/qbank/<rpc>` 的落点（`core.registry.Registry.dispatch` 调）。

    `ctx` 是 `Store`（bridge 传的），不是请求对象 —— 所以这里**拿不到请求身份**。
    这正是设计意图：本模块没有"分身份给不同数据"的需求，因为**答案对谁都不给**。
    """
    store = ctx
    payload = payload or {}
    if rpc == "list":
        return _list(store, payload)
    if rpc == "detail":
        return _detail(store, payload)
    if rpc == "stem":
        # ADR-032：给 agent 的**单题题面**（只读、不含答案、不接受批量）
        return _stem(store, payload)
    if rpc == "set_difficulty":
        return _set_difficulty(store, payload)
    raise KeyError(f"qbank 未声明 rpc {rpc!r}")     # bridge 会转成 404 no_such_rpc


# ---------------------------------------------------------------- 工具

def _day(ts: float | None) -> str | None:
    """秒级时间戳 → 本地日历日（与 /api/attempts 的降粒度口径一致）。"""
    if not ts:
        return None
    return datetime.fromtimestamp(float(ts), tz=timezone.utc).astimezone().strftime("%Y-%m-%d")


def _pct(n: int, d: int) -> int:
    return int(round(100.0 * n / d)) if d else 0


def _kp_index(store) -> dict[str, dict]:
    return {r["id"]: r for r in store.list_kp()}


def _attempt_index(store) -> dict[str, dict]:
    """qid → {n, correct, first_ts, last_ts}（SQL 聚合，不搬全表）。"""
    return {r["qid"]: r for r in store.list_attempt_stats()}


def _difficulty_index(store) -> dict[str, dict]:
    """qid → **最新一条 agent 判定难度**（ADR-018）。没有条目的题 = agent 还没评过。"""
    return store.latest_difficulties()


def _verify_index(store) -> dict[str, str]:
    """qid → 验证状态（ADR-019）。没有旁表行的生成器题 = `auto_verified`（能进练习池）。"""
    return store.verify_map()


def _difficulty_fields(qid: str, base, adiff: dict[str, dict]) -> dict:
    """难度的三个字段：生效值 / 题库原生 / 来源。UI 只认 `difficulty`，另两个用来说明。"""
    row = adiff.get(qid)
    return {
        "difficulty": row["difficulty"] if row else base,          # 生效值（agent 优先）
        "difficultyBase": base,                                     # 题库自带（可能为 None）
        "difficultySource": "agent" if row else ("question" if base is not None else "none"),
        "difficultyReason": (row or {}).get("reason"),
        "difficultyDay": _day((row or {}).get("ts")),
    }


def _chapter_order(store) -> dict[str, int]:
    """章的排序权重 = 知识树里的出现顺序。

    为什么不按章名字符串排：章名是「第八章 行列式」这种中文数字，字典序会把
    「第十八章」排到「第八章」前面。`kp` 按考点 id 升序（l1n1 → l2n1 → …）正好就是树序。
    """
    order: dict[str, int] = {}
    for i, r in enumerate(store.list_kp()):
        order.setdefault(r.get("chapter") or "未归类", i)
    return order


def _limit_of(payload: dict) -> int:
    try:
        n = int(payload.get("limit", DEFAULT_LIMIT))
    except (TypeError, ValueError):
        n = DEFAULT_LIMIT
    return max(1, min(MAX_LIMIT, n))


def _difficulty_of(payload: dict) -> int | None:
    """难度筛选（**生效值**，agent 判定优先，同 UI 口径）。

    缺省 = 不过滤；给了但越界/不是整数 ⇒ `ValueError`（bridge 转 400）。
    """
    raw = payload.get("difficulty")
    if raw is None or (isinstance(raw, str) and raw.strip() == ""):
        return None
    try:
        n = int(str(raw).strip())
    except (TypeError, ValueError):
        raise ValueError(f"difficulty 必须是 {DIFF_MIN}-{DIFF_MAX} 的整数，收到 {raw!r}") from None
    if not (DIFF_MIN <= n <= DIFF_MAX):
        raise ValueError(f"difficulty 超出值域 {DIFF_MIN}-{DIFF_MAX}：{n}")
    return n


def _exclude_of(payload: dict) -> set[str]:
    """`exclude_qids`：逗号分隔串（也接受 list）。空 = 不过滤；超过 `MAX_EXCLUDE_QIDS` ⇒ 400。"""
    raw = payload.get("exclude_qids")
    if raw is None:
        return set()
    parts = [str(x) for x in raw] if isinstance(raw, (list, tuple)) else str(raw).split(",")
    out = {p.strip() for p in parts if p.strip()}
    if len(out) > MAX_EXCLUDE_QIDS:
        raise ValueError(f"exclude_qids 最多 {MAX_EXCLUDE_QIDS} 个，收到 {len(out)} 个")
    return out


def _learned_of(payload: dict) -> bool:
    """`learned=true` ⇒ 只看"该题所属**章**里、本用户有作答记录"的题（ADR-025：按章，不按 kid）。

    ⚠️ 判据来自 `_attempt_index(store)`，而 bridge 传进来的 store 是 **`UserScopedStore`**
    ⇒ `user` 由包装层注入。**别在本模块里绕开它去拿全局作答**（那就回全量 = 假绿）。
    """
    return _strict_bool_of(payload, "learned")


def _strict_bool_of(payload: dict, key: str) -> bool:
    """**新参数专用**的严格布尔解析（ADR-025 的 fail-closed 纪律）：缺省/空串 = False；
    认不出的值一律 `ValueError`（⇒ 400），**不许**像老参数那样静默退化成"不过滤"。
    """
    raw = payload.get(key)
    if raw is None or (isinstance(raw, str) and raw.strip() == ""):
        return False
    v = _bool_of(raw)
    if v is None:
        raise ValueError(f"{key} 只认 true/false（1/0/yes/no 也认），收到 {raw!r}")
    return bool(v)


def _practiceable_of(payload: dict) -> bool:
    """`practiceable=true` ⇒ 只回**能进练习池**的题（ADR-019 决策 4 的那道门，反过来用）。

    为什么要有它：agent 排题时拿到的候选里**大头是不能练的**（`unverified` 语料题看得见、练不了，
    且每日一练也不会给它们）—— 实测真机第一页 12 道里只有 3 道能练。判据与 `Store.practice_pool()`
    完全同源：`COALESCE(verify,'auto_verified') != 'unverified'`（没有旁表行的生成器题算可练）。
    """
    return _strict_bool_of(payload, "practiceable")


def _bool_of(v):
    """查询串进来的是**字符串** —— `bool("false") is True`，直接用会静默把筛选反过来。

    返回 True / False / None（None = 不过滤；认不出的值一律当"不过滤"，不猜）。
    """
    if v is None or isinstance(v, bool):
        return v
    s = str(v).strip().lower()
    if s in ("1", "true", "yes", "y"):
        return True
    if s in ("0", "false", "no", "n"):
        return False
    return None


# ---------------------------------------------------------------- list

def _list(store, payload: dict) -> dict:
    """题库栏目页：**筛选/统计/分页全部下推到 SQLite**（ADR-068）。

    改造前这里把 `questions` 整表（6,120 行、连通题面）拉进 Python 再过滤分页，
    `limit=1` 也要搬 6,120 行 —— 50 并发时把 AnyIO 的 40 线程池堵了 ~23 秒。
    现在只有**命中页那 ≤200 行**进 Python（`Store.qbank_browse`），
    学科/章/考点的计数用 SQL `GROUP BY` 算。

    响应形状、筛选语义、排序（做过的在前，同组按题号）、错误码、`with_answer=False`
    的答案零泄露**都与改造前一致** —— 契约与既有单测是判据。
    """
    subject = payload.get("subject") or None
    chapter = payload.get("chapter") or None      # 题目类型（= kp 的章，如「第八章 行列式」）
    kid = payload.get("kid") or None
    done_filter = _bool_of(payload.get("done"))           # None / True / False
    wrong_filter = _bool_of(payload.get("wrong"))         # None / True / False（"错过且没做对过"）
    # ADR-025 的三个新参数：**fail-closed**（越界/认不出 ⇒ ValueError ⇒ 400）
    difficulty_filter = _difficulty_of(payload)
    exclude_qids = _exclude_of(payload)
    learned_filter = _learned_of(payload)
    practiceable_filter = _practiceable_of(payload)   # ADR-025 补：只回能练的（与 practice_pool 同源）
    limit = _limit_of(payload)

    # ⚠️ `user` 由 `UserScopedStore` 注入（bridge 传的就是那个包装）—— 模块自己拿不到身份，
    #    这也正是"按人过滤"必须靠包装层的原因（绕开它去查全局作答 = 假绿）。
    data = store.qbank_browse(
        subject=subject,
        chapter=chapter,
        kid=kid,
        done=None if done_filter is None else bool(done_filter),
        wrong=None if wrong_filter is None else bool(wrong_filter),
        difficulty=difficulty_filter,
        exclude=exclude_qids,
        learned=learned_filter,
        practiceable=practiceable_filter,
        limit=limit,
    )

    # ---------- 聚合：学科 / 章 / 考点（全量口径，**不含任何筛选**）----------
    # 数据库只按 kid 分组（那是唯一真的分组键）；「kid → 学科 / 章 / 考点名」是知识树的
    # 属性，从 `store.list_kp()`（68 行）查。这样那条聚合不必 JOIN kp —— 6120 行的
    # 三表 JOIN 换成了 6120 行的单表 GROUP BY + 68 次 dict 查找（0.26ms vs 4.9ms）。
    kp = _kp_index(store)
    buckets: dict[str, dict] = {}
    chapter_buckets: dict[tuple[str, str], dict] = {}
    for r in data["kids"]:
        node = kp.get(r["kid"] or "", {}) or {}
        subj = node.get("subject") or "unknown"
        chap = node.get("chapter") or "未归类"
        b = buckets.setdefault(subj, {"id": subj, "total": 0, "done": 0, "mastered": 0,
                                      "attempts": 0, "correct": 0})
        b["total"] += r["total"]
        b["done"] += r["done"]
        b["mastered"] += r["mastered"]
        b["attempts"] += r["attempts"]
        b["correct"] += r["correct"]

        cb = chapter_buckets.setdefault((subj, chap), {
            "chapter": chap, "subject": subj, "total": 0, "done": 0, "mastered": 0,
            "attempts": 0, "correct": 0, "kids": {}})
        cb["total"] += r["total"]
        cb["done"] += r["done"]
        cb["mastered"] += r["mastered"]
        cb["attempts"] += r["attempts"]
        cb["correct"] += r["correct"]
        # 考点桶的键 = kp 的 id，查不到就退回题上的 kid，再没有才是「未归类」——
        # 与改造前 `node.get("id") or q.get("kid") or "未归类"` 同口径。
        kid_key = node.get("id") or r["kid"] or "未归类"
        entry = cb["kids"].setdefault(
            kid_key, {"kid": kid_key, "title": node.get("title"), "total": 0})
        entry["total"] += r["total"]

    subjects = []
    for b in buckets.values():
        subjects.append({
            "id": b["id"],
            "total": b["total"],
            "done": b["done"],
            "mastered": b["mastered"],
            "attempts": b["attempts"],
            "coverage": _pct(b["done"], b["total"]),
            "score": _pct(b["mastered"], b["total"]),
            "accuracy": _pct(b["correct"], b["attempts"]),
        })
    subjects.sort(key=lambda s: (-s["total"], s["id"]))

    # 「题目类型」分组：**先按知识树铺满这个学科的所有章**（含零题的章 ——
    # 它们是"这个学科还有哪些类型"的地图，也是数据还没提炼出来的空状态入口），
    # 再把有题的章的计数填进去。顺序取知识树顺序，不按章名字典序（中文数字会排乱）。
    order = _chapter_order(store)
    for r in store.list_kp():
        subj = r.get("subject") or "unknown"
        if subject and subj != subject:
            continue
        cb = chapter_buckets.setdefault((subj, r.get("chapter") or "未归类"), {
            "chapter": r.get("chapter") or "未归类", "subject": subj,
            "total": 0, "done": 0, "mastered": 0, "attempts": 0, "correct": 0, "kids": {}})
        cb["kids"].setdefault(r["id"], {"kid": r["id"], "title": r.get("title"), "total": 0})
    groups = []
    for (subj, chap), cb in chapter_buckets.items():
        if subject and subj != subject:
            continue
        groups.append({
            "chapter": chap,
            "subject": subj,
            "total": cb["total"],
            "done": cb["done"],
            "mastered": cb["mastered"],
            "coverage": _pct(cb["done"], cb["total"]),
            "score": _pct(cb["mastered"], cb["total"]),
            # ⚠️ accuracy 的口径与 subjects 一致 = **答对次数 ÷ 作答次数**，
            # 不是"做对过的题 ÷ 题量"（后者是 score）。写错过一次就被人抓到过。
            "accuracy": _pct(cb["correct"], cb["attempts"]),
            "attempts": cb["attempts"],
            "kids": sorted(cb["kids"].values(), key=lambda k: str(k["kid"])),
        })
    groups.sort(key=lambda g: (order.get(g["chapter"], 10 ** 6), g["chapter"]))

    # ---------- 命中页（≤ limit 行）拼卡片 ----------
    items: list[dict] = []
    for r in data["rows"]:
        n_att = int(r.get("n") or 0)
        n_ok = int(r.get("correct") or 0)
        n_wrong = int(r.get("wrong") or 0)     # **显式数"错"**（见模块头 ④ 与缺陷-10）
        done = n_att > 0
        # 「做错」= 做过但**从没做对过**（`correct = 0` 的行数 > 0）
        wrong = n_wrong > 0 and n_ok == 0
        base_diff = r.get("difficulty")
        if r.get("adiff") is not None:
            diff = {
                "difficulty": r["adiff"],
                "difficultyBase": base_diff,
                "difficultySource": "agent",
                "difficultyReason": r.get("areason"),
                "difficultyDay": _day(r.get("ats")),
            }
        else:
            diff = {
                "difficulty": base_diff,
                "difficultyBase": base_diff,
                "difficultySource": "question" if base_diff is not None else "none",
                "difficultyReason": None,
                "difficultyDay": None,
            }
        items.append({
            "qid": r["id"],
            "kid": r.get("kid"),
            "kidTitle": r.get("kid_title"),
            "chapter": r.get("chapter"),
            "subject": r.get("subject") or "unknown",
            "done": done,
            "wrong": wrong,
            "type": r.get("type"),
            "answerType": r.get("answer_type"),
            **diff,
            # 题面**给**（卡片要显示它）；答案与解析不在 `_VIEW_COLS` 白名单里，结构上出不来。
            "stem": r.get("stem"),
            "attempts": n_att,
            "correct": n_ok,
            "lastDay": _day(r.get("last_ts")),
            "hasNote": bool(r.get("has_note")),
            # ADR-019：`unverified` 的语料题**看得见、不能练** —— 界面必须标出来
            "verify": r.get("verify") or "auto_verified",
            "source": r.get("source"),
        })

    counts = {"matched": data["matched"], "returned": len(items)}
    if difficulty_filter is not None:
        # C1（复核清单）：难度筛选下"没标难度的题必然不可见"，把这一类**单独报数** ——
        # 否则调用方分不清"被筛没了"还是"数据里本来就没有难度"，前者要改条件、后者要补数据。
        counts["difficultyUnrated"] = data["unrated"] or 0

    return {
        "schemaVersion": 1,
        "subjects": subjects,
        "groups": groups,
        "items": items,
        "counts": counts,
    }


# ---------------------------------------------------------------- detail

def _detail(store, payload: dict) -> dict:
    qid = (payload.get("qid") or "").strip()
    if not qid:
        raise KeyError("detail 需要 qid")
    q = store.get_question_view(qid)
    if q is None:
        raise KeyError(f"未知题目 {qid!r}")

    node = _kp_index(store).get(q.get("kid") or "", {})
    attempts = store.list_attempts(qid=qid)
    notes = store.list_notes(qid=qid)
    adiff = _difficulty_index(store)
    vmap = _verify_index(store)

    return {
        "schemaVersion": 1,
        "question": {
            "qid": q["id"],
            "kid": q.get("kid"),
            "kidTitle": node.get("title"),
            "chapter": node.get("chapter"),
            "subject": node.get("subject") or "unknown",
            "type": q.get("type"),
            "answerType": q.get("answer_type"),
            **_difficulty_fields(q["id"], q.get("difficulty"), adiff),
            "stem": q.get("stem"),
            "options": q.get("options"),
            "source": q.get("source"),
            "verify": vmap.get(q["id"], "auto_verified"),
        },
        # 作答史：只回**日粒度** + 判决，不回秒级时间戳（与 /api/attempts 同口径）
        "attempts": [
            {
                "id": a["id"],
                "day": _day(a["ts"]),
                "verdict": a["verdict"],
                "correct": bool(a["correct"]) if a["correct"] is not None else None,
            }
            for a in attempts
        ],
        "done": len(attempts) > 0,
        "correct": any(a["correct"] == 1 for a in attempts) if attempts else None,
        # agent 复盘：**谁写的、从哪来的都带出来**（"agent 说的话"必须有溯源，不能像系统事实）
        "notes": [
            {
                "id": n["id"],
                "kind": n["kind"],
                "summary": n["summary"],
                "reason": n["reason"],
                "author": n["author"],
                "src": n["src"],
                "day": _day(n["ts"]),
            }
            for n in notes
        ],
    }


# ------------------------------------------------------ 读：单题题面（ADR-032，给 agent）

def _stem(store, payload: dict) -> dict:
    """**只回一道题的题面**（ADR-032）：LaTeX 源码原样，结构上不含 `answer` / `analysis`。

    为什么开这个口子：agent 要讲题就必须看得见题面，而在此之前它只有"该练什么"的元数据
    （ADR-025 的 `pick` 只有题号）。用户明确划了边界 —— **只给题面，不给答案**：
    教练看你的步骤比看标准答案有用，眼前摆着答案就会退化成"对答案工具"。

    形状即纪律（三条，改之前先看 ADR-032）：

      ① **一次一题**：只认 `qid`；传 `qids`、或用逗号/分号/空白拼一串 ⇒ `ValueError`（bridge 转 400）。
         "单次最多讲五道"是 agent 给用户的承诺，**接口形状本身就该让它做不到批量**，
         而不是靠调用方自律。
      ② **不含答案**：走 `store.get_question_view()`，它的列白名单 `_VIEW_COLS` 里
         根本没有 answer/analysis（ADR-017 决策 3）—— 结构保证，不靠"这里记得删"。
      ③ **不预渲染**：`stem` 原样返回（题库源码本来就是 `$...$` 行内 / `$$...$$` 块级）。
         换成图片或 HTML 就等于把结构化文本毁掉，agent 读不了条件、也引用不了某一行。
    """
    if payload.get("qids") is not None:
        raise ValueError("stem 一次只接受一个 qid —— 要批量请在调用方逐题发（形状即纪律）")
    raw = payload.get("qid")
    qid = (raw if isinstance(raw, str) else "").strip()
    if not qid:
        raise ValueError("stem 需要 qid")
    if any(ch in qid for ch in ",;，； \t\n"):
        raise ValueError("stem 的 qid 必须是**单个**题号：不接受逗号/分号/空白分隔的列表")
    q = store.get_question_view(qid)
    if q is None:
        raise KeyError(f"未知题目 {qid!r}")

    node = _kp_index(store).get(q.get("kid") or "", {})
    st = _attempt_index(store).get(qid, {})
    n_all = int(st.get("n") or 0)
    n_ok = int(st.get("correct") or 0)
    # 显式数"错"（`correct = 0` 的条数），**不是** `n_all - n_ok`：`correct` 有三种取值
    # （1 / 0 / NULL=待自评，ADR-030），"没做对" ≠ "做错了"（与 `_list` 同口径，缺陷-10 的教训）。
    n_wrong = int(st.get("wrong") or 0)
    return {
        "schemaVersion": 1,
        "qid": q["id"],
        "subject": node.get("subject") or "unknown",
        "chapter": node.get("chapter"),
        "kid": q.get("kid"),
        "kidTitle": node.get("title"),
        "type": q.get("type"),
        "answerType": q.get("answer_type"),
        **_difficulty_fields(q["id"], q.get("difficulty"), _difficulty_index(store)),
        # ---- 题面本体：原样吐出，不加工、不裁剪、不转义 ----
        "stem": q.get("stem"),
        "options": q.get("options"),
        # ---- 作答状态（与 list / 今日题单同口径）：讲法要按"做过没、做错过没"调整 ----
        "done": n_all > 0,
        "wrong": n_wrong > 0 and n_ok == 0,
    }


# ---------------------------------------------------------------- 写：agent 定难度

def _set_difficulty(store, payload: dict) -> dict:
    """**本模块唯一的写动作**（ADR-018）：把 agent 判定的难度记一条。

    - 只写 `agent_difficulty` 一张表（append-only，取最新）；**不碰** `questions.difficulty`
      （题库原生难度是数据管线的产物，重灌时要能还原）。
    - 未知题号 → `KeyError`（bridge 转 404）；难度不在 1-4 → `ValueError`（bridge 转 400）。
    - `src` 由调用方自报（如 `dsh` / `ui` / `offline`），默认 `agent`。⚠️ 模块拿不到请求身份
      （`ctx` 只有 store），所以**这是自报不是鉴权** —— 单用户下可接受，登记在 ADR-018 代价 1。
    """
    qid = (payload.get("qid") or "").strip()
    if not qid:
        raise ValueError("set_difficulty 需要 qid")
    if store.get_question_view(qid) is None:
        raise KeyError(f"未知题目 {qid!r}")
    try:
        d = int(payload.get("difficulty"))
    except (TypeError, ValueError):
        raise ValueError(f"difficulty 必须是 {DIFF_MIN}-{DIFF_MAX} 的整数，"
                         f"收到 {payload.get('difficulty')!r}")
    if not DIFF_MIN <= d <= DIFF_MAX:
        raise ValueError(f"difficulty 必须是 {DIFF_MIN}-{DIFF_MAX}，收到 {d}")
    src = str(payload.get("src") or "agent")[:32]
    nid = store.record_difficulty(qid=qid, difficulty=d,
                                  reason=payload.get("reason"), src=src)
    return {
        "ok": True,
        "id": nid,
        "qid": qid,
        "difficulty": d,
        "difficultySource": "agent",
        "difficultyBase": store.get_question_view(qid).get("difficulty"),
        "day": _day(store.latest_difficulties().get(qid, {}).get("ts")),
    }
