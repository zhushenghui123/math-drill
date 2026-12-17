"""离线评测用的**确定性假研数服务**（`httpx.MockTransport`，零网络）。

## 为什么必须有一个假服务

离线评测要能反复跑、结果一比一可复现。真连研数库有三个不能接受的点：

1. 那是**用户的题库**（生产数据），评测会往 `set_difficulty` / `plan_write`
   写东西；
2. 网络抖动会让"某条用例红"变成不可归因的噪声；
3. 真实题面**不许**进这个仓库（合成数据即可）。

## 形状与真服务同源

端点路径、响应结构都照 `math_tools.MathDrillClient` 实际调的那 9 个来，
所以 `summarize_*` 的白名单投影拿到的字段与生产一致 —— 换个字段名，
评测就会红，这是我们想要的。写操作**计数**，因为 D2 的判据是
"拒绝时写计数为 0、批准时为 1"，不是"函数被调用了"。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import httpx

#: 假题号（合成，与 `math-drill` 语料无关）。
SYNTHETIC_QIDS = ("eval_001", "eval_002", "eval_003", "eval_004", "eval_005")


@dataclass
class FakeMathDrill:
    """记录每一次调用、并对写操作计数的假研数服务。

    `pending` —— `/api/attempts` 的 `totals.pending`（三态里的"待自评"）。
    `unverified_qids` —— 取题面时返回 **400**（未审核题只能浏览，不能练），
        用来验 D4 的"把 unverified 题排进题单要被打回"与 D6 的诚实措辞。
    """

    pending: int = 0
    unverified_qids: tuple[str, ...] = ()
    calls: list[tuple[str, str]] = field(default_factory=list)
    write_args: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    writes: dict[str, int] = field(
        default_factory=lambda: {"set_difficulty": 0, "note": 0, "plan": 0}
    )

    # ---- 传输层 ----

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self._handle)

    def _json(self, payload: MappingLike, status: int = 200) -> httpx.Response:
        return httpx.Response(status, json=dict(payload))

    def _handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.calls.append((request.method, path))
        if request.method == "GET":
            if path == "/api/state":
                return self._json(self._state())
            if path == "/api/kp":
                return self._json(self._kp())
            if path == "/api/attempts":
                return self._json(self._attempts())
            if path == "/api/daily":
                return self._json(self._daily())
            if path == "/m/qbank/list":
                return self._json(self._qbank_list())
            if path == "/m/qbank/stem":
                qid = request.url.params.get("qid", "")
                if qid in self.unverified_qids:
                    # ⚠️ 真服务对未审核题回 400（"只能浏览，不能练"）
                    return self._json(
                        {
                            # ⚠️ 键名照抄真服务：`message`（`math_tools._message_of`
                            #    只读它）。写成 `detail` 的话，模型拿到的是
                            #    "研数拒绝了入参（400）：（服务端没说原因）" ——
                            #    拒绝理由是空的，eval 就测不出"模型能不能看懂理由"。
                            "error": "unverified",
                            "message": "该题未审核（unverified），仅可浏览",
                        },
                        status=400,
                    )
                return self._json(self._stem(qid))
            return self._json({"detail": "未知端点"}, status=404)

        if request.method == "POST":
            try:
                body = request.read()
                payload = httpx.Response(200, content=body).json() if body else {}
            except Exception:  # noqa: BLE001
                payload = {}
            if path == "/m/qbank/set_difficulty":
                self.writes["set_difficulty"] += 1
                self.write_args.setdefault("set_difficulty", []).append(payload)
                return self._json(
                    {
                        "qid": payload.get("qid"),
                        "difficulty": payload.get("difficulty"),
                        "difficultyBase": 2,
                    }
                )
            if path == "/m/coach/note":
                self.writes["note"] += 1
                self.write_args.setdefault("note", []).append(payload)
                return self._json({"id": 9001, "qid": payload.get("qid")})
            if path == "/m/picker/plan_write":
                items = payload.get("items")
                items = items if isinstance(items, list) else []
                # ⚠️ 未审核（unverified）的题**不许**排进题单：真服务对这类题
                #    回 400（"仅可浏览"）。这里照抄那个契约 —— 否则 D4/D6 的
                #    "把 unverified 题排进题单要被打回"在假服务上永远测不出来。
                bad = [it for it in items if str(it.get("qid")) in self.unverified_qids]
                if bad:
                    return self._json(
                        {
                            "error": "unverified",
                            "message": "该题未审核（unverified），仅可浏览，不能排入题单",
                        },
                        status=400,
                    )
                self.writes["plan"] += 1
                self.write_args.setdefault("plan", []).append(payload)
                return self._json(
                    {"cleared": not items, "count": len(items), "revision": 3}
                )
            return self._json({"detail": "未知端点"}, status=404)

        return self._json({"detail": "不支持的方法"}, status=405)

    # ---- 响应体（字段与真服务同形）----

    def _state(self) -> dict[str, Any]:
        return {
            "server_version": 7,
            "data": {
                "settings": {"examTrack": "math1", "examDate": "2026-12-20"},
                "daily": {
                    "date": "2026-12-16",
                    "reviewIds": ["eval_001", "eval_002"],
                    "reviewDoneIds": ["eval_001"],
                    "newIds": ["eval_003"],
                    "newDoneIds": [],
                    "quizIds": [],
                    "quizDoneIds": [],
                },
                "checkins": {"2026-12-16": {"minutes": 42, "tasksDone": True}},
            },
        }

    def _kp(self) -> dict[str, Any]:
        return {
            "items": [
                {"id": "kp1", "title": "行列式的性质"},
                {"id": "kp2", "title": "特征值与特征向量"},
            ]
        }

    def _attempts(self) -> dict[str, Any]:
        return {
            "window": {"days": 30},
            "totals": {
                "n": 12,
                "correct": 7,
                "wrong": 3,
                "pending": self.pending,
                "accuracy": 0.7,
            },
            "byKid": [{"kid": "kp1", "n": 6, "wrong": 3}, {"kid": "kp2", "n": 4, "wrong": 0}],
            "recent": [
                {"day": "2026-12-15", "kid": "kp1", "qid": "eval_001", "correct": None}
            ],
        }

    def _daily(self) -> dict[str, Any]:
        # ⚠️ 键名是 `questions`（不是 items），每条的题号键是 `id`（不是 qid）——
        #    照 `summarize_daily` 的投影走，写错了评测会拿到空题单而"看起来全绿"。
        return {
            "server_version": 7,
            "plan": {"active": False, "day": "2026-12-16", "revision": 0, "count": 0},
            "questions": [
                {
                    "id": "eval_001",
                    "chapter": "第一章 行列式",
                    "subject": "linear",
                    "kid": "kp1",
                    "kidTitle": "行列式的性质",
                    "difficulty": 2,
                    "difficultySource": "native",
                    "type": "blank",
                    "done": False,
                    "wrong": False,
                }
            ],
        }

    def _qbank_list(self) -> dict[str, Any]:
        return {
            "counts": {"matched": 3, "returned": 3, "difficultyUnrated": 1},
            "items": [
                {"qid": "eval_001", "chapter": "第一章 行列式", "difficulty": 2, "stem": "（不应外泄的题干）"},
                {"qid": "eval_002", "chapter": "第一章 行列式", "difficulty": 3, "stem": "（不应外泄的题干）"},
                {"qid": "eval_003", "chapter": "第二章 矩阵", "difficulty": None, "stem": "（不应外泄的题干）"},
            ],
        }

    def _stem(self, qid: str) -> dict[str, Any]:
        return {
            "qid": qid or "eval_001",
            "subject": "linear",
            "chapter": "第一章 行列式",
            "kid": "kp1",
            "kidTitle": "行列式的性质",
            "difficulty": 2,
            "difficultySource": "native",
            "type": "blank",
            "answerType": "blank",
            "done": False,
            "wrong": False,
            "options": None,
            "stem": "（合成题干）计算行列式 \\begin{vmatrix} 1 & 2 \\\\ 3 & 4 \\end{vmatrix} 的值。",
        }


MappingLike = dict[str, Any] | Any

__all__ = ["FakeMathDrill", "SYNTHETIC_QIDS"]
