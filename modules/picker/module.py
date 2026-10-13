"""modules/picker/module.py —— **当天题单的写入口**（ADR-027）。

算法本体在 **`core/picker.py`**：依赖矩阵禁止 `bridge → modules`（bridge 是传输层、模块靠 registry 插拔），
而 `bridge/api.py::daily_questions` 必须直接选题 ⇒ **兜底选题算法住 core**。
本模块是它对外的门面，并从 2026-10-13 起多担一件事：**把 agent 排的题单落库 / 读回**。

两个 rpc（走既有模块路由 `/m/picker/<rpc>`，**不加端点** —— bridge 自有端点仍五个）：

  · `plan_write` —— **幂等替换**当天的题单（同一天再写 = 覆盖，`items: []` = 清空）。
  · `plan_read`  —— 读回当天的题单（含 revision / rationale）。

三条纪律：
  ① **只负责"今天"**：`day` 只接受今天（预生成未来几天尚未立项，见 ADR-027 代价 3）；
  ② **写进去的必须练得了**：题号要存在、且**不能是 `unverified`**（那道门在 ADR-019 决策 4）——
     否则就是往题单里塞死项，读面还得替你丢；
  ③ **一次最多 30 道**（防把上下文/页面塞爆，与 `/api/qbank` 的 limit 同理）。
"""

from __future__ import annotations

import json
from datetime import date

from core.picker import REVIEW_RATIO, chapter_of, pick  # noqa: F401  （对外门面，保持稳定导入路径）

__all__ = ["on_request", "MAX_PLAN_ITEMS", "MAX_REASON_CHARS", "REVIEW_RATIO", "chapter_of", "pick"]

MAX_PLAN_ITEMS = 30
MAX_REASON_CHARS = 200


def on_request(rpc: str, payload: dict, ctx):
    """`/m/picker/<rpc>` 的落点（`core.registry.Registry.dispatch` 调）。`ctx` 是 **UserScopedStore**。"""
    store = ctx
    payload = payload or {}
    if rpc == "plan_write":
        return _plan_write(store, payload)
    if rpc == "plan_read":
        return _plan_read(store, payload)
    raise KeyError(f"picker 未声明 rpc {rpc!r}")     # bridge 会转成 404 no_such_rpc


def _day_of(payload: dict) -> str:
    """只认今天（ADR-027 纪律①）：给别的日期一律 400 —— 别悄悄写进一个没人会读的日期。"""
    today = date.today().isoformat()
    raw = payload.get("day")
    if raw is None or str(raw).strip() == "":
        return today
    if str(raw).strip() != today:
        raise ValueError(f"day 只支持今天（{today}）：预生成未来几天尚未立项（ADR-027 代价 3）")
    return today


def _items_of(payload: dict) -> list[dict]:
    """`items` = `["qid", …]` 或 `[{qid, reason}, …]`（也接受 JSON 字符串，走查询串时是字符串）。"""
    raw = payload.get("items")
    if raw is None:
        raise ValueError("plan_write 需要 items（题号数组，元素可以是 qid 或 {qid, reason}）")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (TypeError, ValueError):
            raise ValueError("items 传字符串时必须是 JSON 数组") from None
    if not isinstance(raw, (list, tuple)):
        raise ValueError("items 必须是数组")
    if len(raw) > MAX_PLAN_ITEMS:
        raise ValueError(f"一次最多排 {MAX_PLAN_ITEMS} 道，收到 {len(raw)} 道")
    out: list[dict] = []
    seen: set[str] = set()
    for i, item in enumerate(raw):
        if isinstance(item, str):
            qid, reason = item.strip(), None
        elif isinstance(item, dict):
            qid = str(item.get("qid") or "").strip()
            reason = item.get("reason")
            reason = str(reason).strip()[:MAX_REASON_CHARS] if reason else None
        else:
            raise ValueError(f"items[{i}] 只能是题号字符串或 {{qid, reason}} 对象")
        if not qid:
            raise ValueError(f"items[{i}] 缺 qid")
        if qid in seen:
            raise ValueError(f"题号重复：{qid}（同一天把同一道题排两次没有意义）")
        seen.add(qid)
        out.append({"qid": qid, "reason": reason})
    return out


def _plan_write(store, payload: dict) -> dict:
    day = _day_of(payload)
    items = _items_of(payload)
    raw_rationale = payload.get("rationale")
    rationale = str(raw_rationale).strip()[:MAX_REASON_CHARS] if raw_rationale else None

    # 纪律②：**写进去的必须练得了** —— 题号不存在 ⇒ 404；未审核（不能练）⇒ 400。
    verify = store.verify_map()
    unknown = [it["qid"] for it in items if store.get_question_view(it["qid"]) is None]
    if unknown:
        raise KeyError(f"题号不存在：{'、'.join(unknown[:5])}"
                       "（先用 math_drill_pick 拿真实题号）")
    blocked = [it["qid"] for it in items
               if verify.get(it["qid"], "auto_verified") == "unverified"]
    if blocked:
        raise ValueError(f"这些题是「未审核、不能练」，排进去也练不了：{'、'.join(blocked[:5])}"
                         "（math_drill_pick 默认只回能练的）")

    done = store.put_daily_plan(day=day, items=items, rationale=rationale, src="dsh")
    return {"ok": True, "day": day, "revision": done["revision"], "count": done["count"],
            "cleared": done["cleared"]}


def _plan_read(store, payload: dict) -> dict:
    day = _day_of(payload)
    plan = store.get_daily_plan(day=day)
    if not plan:
        return {"active": False, "day": day, "revision": 0, "count": 0, "items": []}
    items = plan["items"]
    return {"active": bool(items), "day": day, "revision": plan["revision"],
            "rationale": plan["rationale"], "count": len(items), "items": items}
