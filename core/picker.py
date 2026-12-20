"""core/picker.py —— 每日选题算法（纯函数，无 IO）。

**为什么在 core 而不是 `modules/picker/`**：依赖矩阵（ARCHITECTURE §11.4.1 / test_dep_rules）
禁止 **bridge → modules** —— bridge 是传输层，模块靠 registry 插拔；而 `/api/daily` 的取数层
必须能直接选题目，所以算法落在 core，模块那边只做再导出（将来给 picker 开 rpc 时，
模块仍是它对外的门面，见 `modules/picker/module.py`）。
"""

from __future__ import annotations

import hashlib
from datetime import date

#: 复习额度占每日题单的比例（错过的题回炉）；其余额度给"没做过"的题。
REVIEW_RATIO = 0.25

#: 考试轨道 → `kp.exam` 里用的缩写（与前端 `state/prefs.ts` 的 `TRACK_SHORT` 同一张表）。
#: `kp.exam` 的写法是 `all` / `m1` / `m3` / `m1,m3` —— 逗号分隔的"这个考点属于哪几科"。
EXAM_TRACKS: dict[str, str] = {"math1": "m1", "math2": "m2", "math3": "m3"}

__all__ = [
    "EXAM_TRACKS",
    "REVIEW_RATIO",
    "exam_matches",
    "filter_by_exam",
    "pick",
    "chapter_of",
]


def exam_matches(exam: str | None, track: str) -> bool:
    """这个考点在不在**这条考试轨道**的考纲里（口径与前端 `examMatches` 一字不差）。

    - `exam` 为空 / `all` ⇒ 所有轨道都算（历史数据里大量 `all`，也是"没标考纲"的兜底）；
    - 否则按逗号拆，看有没有 `track` 的缩写。

    ⚠️ 这是**服务端**第一次按考纲过滤（ADR-071）：在此之前 `exam` 只在知识树页面被前端
    过滤过 —— 于是选了「数学二」的人，每日题单里照样会冒出概率论。判断放这一层的原因：
    题单是**服务端**排的，只有它知道"哪些题在这个考纲里"。
    """
    raw = (exam or "").strip().lower()
    if not raw or raw == "all":
        return True
    # `track` 也归一化：HTTP 路由那边已经 lowercase 了，但这个函数会被直接调用 ——
    # `exam_matches("m2", "MATH2")` 不该给出 False（口径要在两个入口都一样）。
    key = (track or "").strip().lower()
    short = EXAM_TRACKS.get(key) or key
    return short in {part.strip() for part in raw.split(",")}


def filter_by_exam(rows: list[dict], kp: dict, track: str | None) -> list[dict]:
    """按考纲过滤题目行（`track` 为空 ⇒ 原样返回，**向后兼容**）。

    ## ⚠️ 查不到 `kid` 的题：**显式选了轨道时一律排除**（2026-12-20 复核实测的真漏网）

    第一版是"考纲未知 ⇒ 保留"（不给没有元数据的题判死刑）。生产真库一测就漏：
    练习池 2,779 题里有 **267 道**的 `kid` 不在 68 个考点里，其中 **34 道直接来自概率论书源**
    （`zheda-quanjie` 22 / `zheda-jiaocai` 10 / `jmdw-gailv` 2），另有 126 道是高数下册
    （含仅数一考的曲面积分/级数）。它们全落进「未归类」那一章参与跨章轮转 ⇒
    **数二用户约每 8 天就会刷到一道没标考点的概率题**（复核用只读查询在生产上数出来的）。

    所以：**`track` 为空时仍原样返回全量**（老行为、无考纲的部署不受影响）；
    **一旦显式给了轨道**，就按"查不到考点 = 不在考纲内"处理 —— 宁可少给几道，
    也不给数二的人塞概率论。这些题在题库浏览页仍**看得见**（那是浏览面，不受考纲约束）。
    """
    if not track:
        return rows
    out = []
    for r in rows:
        node = kp.get(r.get("kid") or "")
        if not node:
            continue                       # 考点查不到 ⇒ 无法证明在考纲内 ⇒ 排除
        if exam_matches(node.get("exam"), track):
            out.append(r)
    return out


def _seed(today: date, salt: str) -> int:
    """按日期取确定性伪随机数（**不是随机**：同一天同一 salt 恒等）。"""
    return int(hashlib.sha1(f"{today.isoformat()}|{salt}".encode("utf-8")).hexdigest()[:8], 16)


def chapter_of(row: dict, kp: dict) -> str:
    """题目所属的「题目类型」（= kp 的章；查不到就落「未归类」）。"""
    node = kp.get(row.get("kid") or "") or {}
    return node.get("chapter") or "未归类"


def _kind(row: dict, stats: dict) -> str:
    """这道题对**这个人**来说是哪种：没做过 / 做错过（从没做对）/ 做对过。"""
    st = stats.get(row.get("id")) or {}
    n = int(st.get("n") or 0)
    ok = int(st.get("correct") or 0)
    if n == 0:
        return "new"
    return "wrong" if ok == 0 else "ok"


def pick(rows: list[dict], *, stats: dict, kp: dict, limit: int = 8,
         today: date | None = None, tau_days: int = 10) -> list[dict]:
    """选出**当天题单**（返回被选中的行，顺序即题单顺序）。

    rows  : `Store.practice_pool()` 的行（至少含 `id` / `kid`）
    stats : `{qid: {"n", "correct", "last_ts"}}`（`list_attempt_stats()` 的产物；**按用户过滤后**传进来）
    kp    : `{kid: {"chapter", "subject"}}`（把 kid 翻成人话）
    """
    today = today or date.today()
    if limit <= 0 or not rows:
        return []

    # 1) 按章分桶（桶内顺序稍后按日期打散）
    buckets: dict[str, list[dict]] = {}
    for r in rows:
        buckets.setdefault(chapter_of(r, kp), []).append(r)

    # 2) 章的顺序按日期打散（否则"第一个章"永远先出）
    order = sorted(buckets, key=lambda name: _seed(today, f"chapter|{name}"))

    # 3) 每章内部按 kind 分三队，队内按日期打散
    groups: dict[str, dict[str, list[dict]]] = {}
    for name in order:
        g: dict[str, list[dict]] = {"new": [], "wrong": [], "ok": []}
        for r in buckets[name]:
            g[_kind(r, stats)].append(r)
        for k in g:
            g[k].sort(key=lambda r: _seed(today, f"{name}|{k}|{r['id']}"))
        groups[name] = g
    ptr = {name: {"new": 0, "wrong": 0, "ok": 0} for name in order}

    def take(name: str, kinds: tuple[str, ...]) -> dict | None:
        for k in kinds:
            g, i = groups[name][k], ptr[name][k]
            if i < len(g):
                ptr[name][k] = i + 1
                return g[i]
        return None

    review_quota = max(0, round(limit * REVIEW_RATIO))
    picked: list[dict] = []
    wrong_count = 0

    # 4) 跨章轮转：先"新题"；复习额度没满时也允许"错题回炉"
    while len(picked) < limit:
        progressed = False
        kinds = ("new",) if wrong_count >= review_quota else ("new", "wrong")
        for name in order:
            if len(picked) >= limit:
                break
            r = take(name, kinds)
            if r is None:
                continue
            picked.append(r)
            progressed = True
            if _kind(r, stats) == "wrong":
                wrong_count += 1
        if progressed:
            continue
        # 5) 新题/错题都取完 ⇒ 用"做对过的"补位（池子小时不交白卷）
        for name in order:
            if len(picked) >= limit:
                break
            r = take(name, ("ok",))
            if r is not None:
                picked.append(r)
                progressed = True
        if not progressed:
            break

    return picked
