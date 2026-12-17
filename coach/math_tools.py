"""研数（math-drill）8 个工具：**最薄的进程内接线**。

## 它是什么，不是什么

是 **8 个私有业务工具**：5 读（progress / today / review / pick / stem）+ 3 写
（set_difficulty / write_review / write_plan）。读的免审，写的走审批闸门
（`dangerous=True`，由 `loop.py` 的 `_request_approval_txn` 拦下等人工点）。

**不是**插件系统、不是 MCP 客户端、不是通用工具加载器 —— 那是下一轮接第二个
工具源（Obsidian / PDF）时该做的事，那时直接上官方 `mcp` Python SDK。
这里刻意保持"一个文件、零额外进程、复用已有 httpx + Pydantic"。

## 三条红线，全部落在代码里而不是注释里

① **答案不进上下文**：所有摘要都做**白名单字段投影**（不是黑名单剥离）。
   `/api/daily` 的题目带着 `answer` / `analysis`（服务端只给浏览器身份），
   `/m/qbank/list` 的 `items[]` 甚至带着 `stem` —— 整包透传就等于把答案
   摆进模型眼前，agent 从"讲解侧"掉到"答案侧"。
   所以每个 summarize_* 都是 `{k: src.get(k) for k in 白名单}`，
   上游多塞一个字段，这里**看不见**。

② **凭据不进任何输出**：`read_math_drill_credential` 的错误消息只含路径与
   八进制权限；`MathDrillApiError` 只含状态码与服务端自己的 `message`。
   凭据本体只在 `MathDrillClient` 构造时进内存，唯一的去处是请求头。

③ **写操作的"未确认"不许退化成"失败"**：写请求超时（或 5xx）时服务端**可能
   已经写了**，所以抛的是 `unconfirmed=True` 的错，工具层翻成
   `ToolResult(ok=None)` —— 模型看到三态里的"未确认"，就会先去读回状态而不是
   直接重写一遍（`math_drill_write_plan` 是同一天覆盖语义，重写一次就把上一版
   冲掉了）。

## 量纲不一致（踩过的坑，写在接口旁边）

`accuracy` 在 `/api/attempts` 里是 **0–1 小数**（`round(..., 4)`），
在 `/m/qbank/list` 的 `subjects[]` / `groups[]` 里是 **0–100 整数**，
而 `items[]` 里**根本没有**这个字段。两处都按各自的量纲格式化 —— 混用会把
"正确率 62%" 显示成 "6200%"。

`correct` 是**三态**（1 对 / 0 错 / NULL 待自评，ADR-030），所以"做错"不能拿
`n_att - n_ok` 算（那样待自评会变成错），`pending` 要单独说出口。
"""

from __future__ import annotations

import asyncio
import json
import stat as stat_module
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any, Final, Literal
from urllib.parse import quote, urlencode

import httpx
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from coach.tools import ToolRegistry, ToolResult, ToolSpec

#: 写进服务端的来源标记。**必须与 DSH 插件的 `"dsh"` 不同** —— 这样控制台上
#: 一眼能看出这条难度/复盘/题单是哪个入口写的（agent-v2 还是 DSH 插件）。
SOURCE_TAG: Final[str] = "math-coach"

#: 8 个工具名（顺序即呈现顺序）。
MATH_DRILL_TOOL_NAMES: Final[tuple[str, ...]] = (
    "math_drill_progress",
    "math_drill_today",
    "math_drill_review",
    "math_drill_pick",
    "math_drill_stem",
    "math_drill_set_difficulty",
    "math_drill_write_review",
    "math_drill_write_plan",
)

#: 其中会改变服务端状态的三个（`dangerous=True`，走人工审批）。
MATH_DRILL_WRITE_TOOL_NAMES: Final[tuple[str, ...]] = (
    "math_drill_set_difficulty",
    "math_drill_write_review",
    "math_drill_write_plan",
)

#: `MathDrillClient` 上**允许存在**的写方法名。加一个 = 先想清楚它要不要过审批
#: （`register_math_tools` 按这张表校验 `dangerous`，见那里）。
WRITE_METHOD_NAMES: Final[tuple[str, ...]] = ("set_difficulty", "write_note", "write_plan")

_TRACK_NAMES: Final[dict[str, str]] = {"math1": "数学一", "math2": "数学二", "math3": "数学三"}
_SUBJECT_NAMES: Final[dict[str, str]] = {
    "calculus": "高等数学",
    "linear": "线性代数",
    "prob": "概率论与数理统计",
}
_DIFF_SOURCE: Final[dict[str, str]] = {"agent": "agent 评", "question": "题库原生", "none": "没标"}


# ============================================================
# 凭据
# ============================================================


class MathDrillCredentialError(RuntimeError):
    """凭据不可用。**消息里只有路径与权限，绝不含凭据值**。"""


def read_math_drill_credential(path: str | Path) -> str:
    """读服务间凭据（必须 0600 的普通文件）。

    与 DSH 插件 `credential.js` 同一条纪律，但**顺序**更严：先看是不是普通文件，
    再看权限，最后才读内容 —— 权限过宽时**连文件内容都不打开**
    （`open` 都不做，只 `stat`）。

    三条拒绝：不存在/不是普通文件、权限宽于 `0600`（`(mode & 0o077) != 0`）、内容为空。
    """
    p = Path(path)
    try:
        st = p.stat()
    except OSError:
        raise MathDrillCredentialError(f"研数凭据文件不存在或读不到：{p}") from None
    if not stat_module.S_ISREG(st.st_mode):
        raise MathDrillCredentialError(f"研数凭据不是普通文件：{p}")
    mode = st.st_mode & 0o777
    if (mode & 0o077) != 0:
        # ⚠️ 只说路径与八进制权限 —— 把内容读出来再报错都算泄露路径上的放任。
        raise MathDrillCredentialError(
            f"研数凭据文件权限过宽：{p} 是 {mode:o}，要求 600（同组/他人可读 = 凭据泄露面）"
        )
    try:
        value = p.read_text(encoding="utf-8").strip()
    except OSError:
        raise MathDrillCredentialError(f"研数凭据文件读不到：{p}") from None
    if value == "":
        raise MathDrillCredentialError(f"研数凭据文件为空：{p}")
    return value


# ============================================================
# HTTP 客户端
# ============================================================


class MathDrillApiError(RuntimeError):
    """一次研数调用的失败。

    `unconfirmed=True` = **写操作结果未知**（超时/连接断/5xx）。工具层必须把它
    翻成 `ToolResult(ok=None)`，不能翻成 `ok=False` —— 后者会诱导模型重试一次
    可能已经成功的写。
    """

    def __init__(self, message: str, *, unconfirmed: bool = False) -> None:
        super().__init__(message)
        self.unconfirmed = unconfirmed


def _query(params: Mapping[str, Any]) -> str:
    """把参数表编成查询串：跳过 `None` / 空串，布尔值序列化成 `true` / `false`。

    为什么跳过空值：服务端把空串当"不过滤"，传了等于没传，但日志里看着像
    "我筛过了"。为什么布尔要小写：服务端只认 `"true"|"false"`（fail-closed，认不出就 400）。

    ## ⚠️ 必须走 `urlencode`，不许手拼 `f"{key}={value}"`

    手拼的实测后果（不是理论风险）：`chapter="A&B #1 + 100%"` 里
    `&` 把后面所有参数切走、`#` 之后整段变成 URL fragment 被**丢弃**
    —— `practiceable=true&limit=20` 直接不见了，而服务端只会安静地
    按"没传"处理（`practiceable` 默认 true 时恰好看不出问题，
    传 `false` 时就是"筛错了却像筛过了"）。

    `quote_via=quote`：空格编成 `%20` 而不是 `+`（`+` 在表单语义里是空格，
    在路径语义里是字面 `+`，两头解释不一致就是下一个 bug）。
    """
    pairs: list[tuple[str, str]] = []
    for key, value in params.items():
        if value is None or value == "":
            continue
        if isinstance(value, bool):
            text = "true" if value else "false"
        else:
            text = str(value)
        pairs.append((key, text))
    return urlencode(pairs, quote_via=quote)


class MathDrillClient:
    """研数服务客户端。依赖**全部显式注入**（不自建 client、不读环境变量）。"""

    def __init__(
        self,
        *,
        base_url: str,
        credential: str,
        client: httpx.AsyncClient,
        timeout: float = 10.0,
    ) -> None:
        self._base = str(base_url).rstrip("/")
        self._credential = credential
        self._client = client
        self._timeout = timeout

    # ---- 底层 ----

    def _headers(self, *, json_body: bool = False) -> dict[str, str]:
        headers = {
            "Authorization": f"Bearer {self._credential}",
            "Accept": "application/json",
        }
        if json_body:
            headers["Content-Type"] = "application/json"
        return headers

    async def _send(
        self,
        method: str,
        path: str,
        *,
        json_body: Any = None,
        write: bool = False,
    ) -> dict[str, Any]:
        try:
            response = await self._client.request(
                method,
                self._base + path,
                headers=self._headers(json_body=json_body is not None),
                json=json_body,
                timeout=self._timeout,
            )
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            what = "写操作的结果未确认（先读回状态再决定要不要重试）" if write else "读操作失败"
            raise MathDrillApiError(
                f"连不上研数服务（{self._base}）：{type(exc).__name__}；{what}",
                unconfirmed=write,
            ) from None

        status = response.status_code
        if status == 401:
            # ⚠️ 不回显凭据：只报状态码与人话。这里也不打印请求头。
            raise MathDrillApiError("研数拒绝了服务间凭据（401）—— 请重新派生 agent 凭据文件")
        if status == 429:
            raise MathDrillApiError(
                "研数限速（429，agent 桶 60 次/分钟）—— 降频后重试"
            )
        if not response.is_success:
            detail = self._message_of(response)
            if status == 400:
                raise MathDrillApiError(
                    f"研数拒绝了入参（400）：{detail or '（服务端没说原因）'}"
                )
            if status == 404:
                raise MathDrillApiError(
                    f"研数找不到这个对象（404）：{detail or '（服务端没说原因）'}"
                )
            raise MathDrillApiError(
                f"研数返回 {status}：{detail or path}",
                # 写操作的 5xx：**服务端可能已经写了** —— 未确认，不是失败。
                unconfirmed=write and status >= 500,
            )
        try:
            body = response.json()
        except ValueError:
            raise MathDrillApiError(f"研数返回的不是 JSON（{path}）") from None
        if not isinstance(body, dict):
            raise MathDrillApiError(f"研数返回的 JSON 不是对象（{path}）")
        return body

    @staticmethod
    def _message_of(response: httpx.Response) -> str:
        """尽力取出服务端自己的人话 `message`（400/404 它都会带）。"""
        try:
            body = response.json()
        except ValueError:
            return ""
        if isinstance(body, dict):
            msg = body.get("message")
            if isinstance(msg, str):
                return msg
        return ""

    # ---- 读 ----

    async def state(self) -> dict[str, Any]:
        return await self._send("GET", "/api/state")

    async def kp(self) -> dict[str, Any]:
        return await self._send("GET", "/api/kp")

    async def attempts(self, days: int = 30) -> dict[str, Any]:
        return await self._send("GET", f"/api/attempts?{_query({'days': days})}")

    async def daily(self) -> dict[str, Any]:
        return await self._send("GET", "/api/daily")

    async def qbank_list(self, params: Mapping[str, Any] | None = None) -> dict[str, Any]:
        query = _query(params or {})
        return await self._send("GET", f"/m/qbank/list{'?' + query if query else ''}")

    async def qbank_stem(self, qid: str) -> dict[str, Any]:
        return await self._send("GET", f"/m/qbank/stem?{_query({'qid': qid})}")

    # ---- 写（三个，全部带 `src`）----

    async def set_difficulty(
        self, qid: str, difficulty: int, reason: str | None = None
    ) -> dict[str, Any]:
        return await self._send(
            "POST",
            "/m/qbank/set_difficulty",
            json_body={
                "qid": qid,
                "difficulty": difficulty,
                "reason": reason,
                "src": SOURCE_TAG,
            },
            write=True,
        )

    async def write_note(
        self,
        qid: str,
        kind: str,
        summary: str,
        reason: str | None = None,
        attempt_id: int | None = None,
    ) -> dict[str, Any]:
        return await self._send(
            "POST",
            "/m/coach/note",
            json_body={
                "qid": qid,
                "kind": kind,
                "summary": summary,
                "reason": reason,
                "attempt_id": attempt_id,
                "src": SOURCE_TAG,
            },
            write=True,
        )

    async def write_plan(
        self, items: Sequence[Mapping[str, Any]], rationale: str | None = None
    ) -> dict[str, Any]:
        return await self._send(
            "POST",
            "/m/picker/plan_write",
            json_body={
                "items": [dict(it) for it in items],
                "rationale": rationale,
                "src": SOURCE_TAG,
            },
            write=True,
        )


def _fail(exc: MathDrillApiError) -> ToolResult:
    """把 API 错误翻成工具结果：三态保持（未确认 ≠ 失败）。"""
    return ToolResult(content=str(exc), ok=None if exc.unconfirmed else False)


# ============================================================
# 摘要（纯函数，可无网络单测）
# ============================================================
#
# ⚠️ 全部是**白名单投影**：`_pick(src, keys)` 只取点名的键。
#    绝不 `{**payload}`、绝不"删掉 answer 就好" —— 明天上游多一个字段
#    （比如 `hint`），黑名单会把它放进模型上下文，白名单不会。


def _pick(src: Any, keys: Sequence[str]) -> dict[str, Any]:
    if not isinstance(src, Mapping):
        return {}
    return {k: src[k] for k in keys if k in src}


def _count(value: Any) -> int:
    """数组/映射/字符串的长度；其他类型算 0。"""
    if isinstance(value, (list, tuple, dict, str)):
        return len(value)
    return 0


def _days_until(day_text: Any, today: date) -> int | None:
    if not isinstance(day_text, str) or day_text == "":
        return None
    try:
        target = date.fromisoformat(day_text)
    except ValueError:
        return None
    return (target - today).days


def _difficulty_phrase(
    difficulty: Any, source: Any
) -> str:
    if difficulty is None:
        return "难度没标"
    tail = _DIFF_SOURCE.get(str(source), str(source) if source else "")
    return f"难度 {difficulty}（{tail}）" if tail else f"难度 {difficulty}"


def summarize_progress(blob: Mapping[str, Any], *, now: datetime | None = None) -> str:
    """`/api/state` → 人话。白名单：轨道/考试日/今日题单计数/打卡/卡片与笔记数。"""
    stamp = now or datetime.now()
    today = stamp.date()

    data = blob.get("data")
    data = data if isinstance(data, Mapping) else {}
    settings = _pick(data.get("settings"), ("examTrack", "examDate"))
    daily = data.get("daily")
    daily = _pick(
        daily,
        (
            "date",
            "reviewIds",
            "reviewDoneIds",
            "newIds",
            "newDoneIds",
            "quizIds",
            "quizDoneIds",
        ),
    )

    lines = [f"研数进度（server_version={blob.get('server_version', 0)}）"]
    track = settings.get("examTrack")
    lines.append(f"轨道：{_TRACK_NAMES.get(str(track), track) if track else '未设置'}")
    exam_date = settings.get("examDate")
    if exam_date:
        days = _days_until(exam_date, today)
        lines.append(f"目标考试：{exam_date}" + (f"（还有 {days} 天）" if days is not None else ""))
    if daily:
        lines.append(
            f"今日题单（{daily.get('date')}）："
            f"复习 {_count(daily.get('reviewDoneIds'))}/{_count(daily.get('reviewIds'))}，"
            f"新学 {_count(daily.get('newDoneIds'))}/{_count(daily.get('newIds'))}，"
            f"小测 {_count(daily.get('quizDoneIds'))}/{_count(daily.get('quizIds'))}"
        )
    else:
        lines.append("今日题单：还没有（网页端今天还没打开过）")
    checkins = data.get("checkins")
    checkin = checkins.get(today.isoformat()) if isinstance(checkins, Mapping) else None
    checkin_view = _pick(checkin, ("minutes", "tasksDone"))
    if checkin_view:
        lines.append(
            f"打卡：{checkin_view.get('minutes', 0)} 分钟"
            + ("，任务已完成" if checkin_view.get("tasksDone") else "")
        )
    else:
        lines.append("打卡：今天还没打卡")
    lines.append(
        f"知识卡片：{_count(data.get('cards'))} 张；笔记：{_count(data.get('notes'))} 条"
    )
    lines.append("（只读工具；作答与判分在研数控制台，agent 不参与判定链路）")
    return "\n".join(lines)


def summarize_daily(payload: Mapping[str, Any]) -> str:
    """`/api/daily` → 今日题单的**元数据**摘要。

    ⚠️ 逐题只投影 10 个键（`id/kid/kidTitle/subject/chapter/type/difficulty/
    difficultySource/done/wrong`）—— **不含 `answer` / `analysis` / `stem`**。
    """
    raw_questions = payload.get("questions")
    questions = raw_questions if isinstance(raw_questions, list) else []

    lines: list[str] = []
    plan = _pick(payload.get("plan"), ("active", "day", "revision", "count", "rationale"))
    if plan:
        who = "agent 排定" if plan.get("active") else "控制台兜底（临时题单）"
        bits = [f"题单来源：{who}（第 {plan.get('revision', 0)} 版，共 {plan.get('count', 0)} 题）"]
        if plan.get("rationale"):
            bits.append(f"排题理由：{plan['rationale']}")
        lines.append("；".join(bits))

    if not questions:
        lines.append("今天服务端没有出题（题库为空，或还没灌库）。")
        return "\n".join(lines)

    lines.append(
        f"今日题单（server_version={payload.get('server_version', 0)}）：**{len(questions)} 题**"
    )
    projected = [
        _pick(
            q,
            (
                "id",
                "kid",
                "kidTitle",
                "subject",
                "chapter",
                "type",
                "difficulty",
                "difficultySource",
                "done",
                "wrong",
            ),
        )
        for q in questions
    ]

    kids: dict[str, int] = {}
    difficulties: dict[str, int] = {}
    types: dict[str, int] = {}
    for q in projected:
        kids[str(q.get("kid", "（未标注考点）"))] = kids.get(str(q.get("kid", "（未标注考点）")), 0) + 1
        d = str(q.get("difficulty", "?"))
        difficulties[d] = difficulties.get(d, 0) + 1
        t = str(q.get("type", "?"))
        types[t] = types.get(t, 0) + 1

    def fmt(bucket: Mapping[str, int]) -> str:
        return "、".join(f"{k}×{v}" for k, v in bucket.items())

    lines.append(f"· 考点：{fmt(kids)}")
    lines.append(f"· 难度：{fmt(difficulties)}")
    lines.append(f"· 题型：{fmt(types)}")
    lines.append(f"· 题号：{'、'.join(str(q.get('id', '?')) for q in projected)}")
    lines.append("· 逐题（科目 · 章 ｜ 考点 ｜ 难度 ｜ 作答状态）：")
    for q in projected:
        place = " · ".join(
            str(x)
            for x in (
                _SUBJECT_NAMES.get(str(q.get("subject")), q.get("subject")),
                q.get("chapter"),
            )
            if x
        )
        kid = q.get("kidTitle") or q.get("kid") or "（未标注考点）"
        if "done" in q:
            state = "；做过、从没做对过" if q.get("wrong") else (
                "；做过" if q.get("done") else "；未做"
            )
        else:
            state = ""
        lines.append(
            f"  - {q.get('id')} ｜ {place or '（未归类）'} ｜ {kid} ｜ "
            f"{_difficulty_phrase(q.get('difficulty'), q.get('difficultySource'))}{state}"
        )
    lines.append(
        "（**题面与答案都不在本输出内**：看题、做题、判分都在研数控制台；"
        "这里只提供\"该练什么\"的数据。要看某道题的题面用 math_drill_stem。）"
    )
    return "\n".join(lines)


def summarize_review(
    attempts: Mapping[str, Any], kp: Mapping[str, Any]
) -> str:
    """`/api/attempts` + `/api/kp` → 复盘摘要。

    三件必须做对的事：
      · `accuracy` 是 **0–1 小数**（`round(correct/judged, 4)`）→ 显示要乘 100；
      · `totals.pending > 0` 时**单独说「待自评 N」**，绝不拌进错题
        （`correct` 三态，NULL 既不是对也不是错）；
      · `recent` 只投影 `day` / `kid`（经 kp 翻成人话）/ `qid` ——
        **默认不带 `user_ms`**（那是全系统唯一能反推"几点在做题、做多快"的细粒度字段）。
    """
    raw_items = kp.get("items")
    titles: dict[str, str] = {}
    if isinstance(raw_items, list):
        for item in raw_items:
            view = _pick(item, ("id", "title"))
            if view.get("id") is not None:
                titles[str(view["id"])] = str(view.get("title") or view["id"])

    totals = _pick(attempts.get("totals"), ("n", "correct", "wrong", "pending", "accuracy"))
    window = _pick(attempts.get("window"), ("days",))
    days = window.get("days", "?")
    if not totals.get("n"):
        return f"近 {days} 天没有做题记录（或者还没点开过研数控制台）。"

    accuracy = totals.get("accuracy")
    acc_text = "—" if accuracy is None else f"{round(float(accuracy) * 100)}%"
    lines = [
        f"近 {days} 天：做 {totals.get('n', 0)} 题，对 {totals.get('correct', 0)}、"
        f"错 {totals.get('wrong', 0)}（正确率 {acc_text}）"
    ]
    pending = totals.get("pending") or 0
    if pending:
        lines.append(
            f"另有 **{pending} 题待自评**（自评题没有判定结果，既不算对也不算错，"
            "不计入上面的正确率）"
        )

    raw_by_kid = attempts.get("byKid")
    weak = []
    if isinstance(raw_by_kid, list):
        for row in raw_by_kid:
            view = _pick(row, ("kid", "n", "wrong"))
            if isinstance(view.get("wrong"), int) and view["wrong"] > 0:
                weak.append(view)
            if len(weak) == 3:
                break
    if weak:
        lines.append(
            "最该复习的考点："
            + "、".join(
                f"{titles.get(str(row.get('kid')), row.get('kid'))}"
                f"（错 {row.get('wrong')}/{row.get('n')}）"
                for row in weak
            )
        )

    raw_recent = attempts.get("recent")
    recent_wrong = []
    if isinstance(raw_recent, list):
        for row in raw_recent:
            # ⚠️ 严格 `is False`：`None` 是「待自评」，`is False` 才是"判错"。
            if row.get("correct") is False:
                recent_wrong.append(_pick(row, ("day", "kid", "qid")))
    recent_wrong = recent_wrong[-5:]
    if recent_wrong:
        lines.append(
            "最近的错题："
            + "；".join(
                f"{row.get('day')} {titles.get(str(row.get('kid')), row.get('kid'))}"
                f" [{row.get('qid')}]"
                for row in recent_wrong
            )
        )
    lines.append(
        "（题面与答案不在本输出内：看题、改错、判分都在研数控制台；"
        "这里只给\"该补哪儿\"的线索。）"
    )
    return "\n".join(lines)


_PICK_ITEM_KEYS: Final[tuple[str, ...]] = (
    "qid",
    "chapter",
    "kid",
    "kidTitle",
    "difficulty",
    "difficultySource",
    "done",
    "wrong",
    "hasNote",
    "verify",
    "attempts",
    "correct",
)


def summarize_pick(
    payload: Mapping[str, Any], filters: Mapping[str, Any] | None = None
) -> str:
    """`/m/qbank/list` → 候选清单。

    ⚠️ **`items[]` 里服务端是带 `stem` 的**（`modules/qbank/module.py` 的
    卡片要渲染它）。整包透传 = 把题干塞进模型上下文，绕过了
    "只给题面、一次一题"的边界。所以这里逐字段白名单投影，
    **题面只由 `math_drill_stem` 单独取**。
    """
    raw_items = payload.get("items")
    items = raw_items if isinstance(raw_items, list) else []
    counts = _pick(payload.get("counts"), ("matched", "returned", "difficultyUnrated"))

    lines = ["研数题库筛选（只读；题面与答案按设计不出控制台）"]
    shown = [
        f"{k}={'、'.join(map(str, v)) if isinstance(v, (list, tuple)) else v}"
        for k, v in (filters or {}).items()
        if v is not None and v != ""
    ]
    if shown:
        lines.append("条件：" + " · ".join(shown))

    head = (
        f"命中 {counts.get('matched', len(items))} 题，"
        f"本页 {counts.get('returned', len(items))} 题"
    )
    unrated = counts.get("difficultyUnrated")
    if unrated is not None:
        head += f"（另有 {unrated} 题**没标难度**，它们永远进不了难度筛选）"
    lines.append(head)

    if not items:
        lines.append(
            "一道都没有 —— 先放宽条件（去掉 learned / done / difficulty）再试；"
            "若始终为空，可能是这个章还没提炼出题。"
        )

    for raw in items:
        item = _pick(raw, _PICK_ITEM_KEYS)
        flags = [
            "做过" if item.get("done") else "未做",
            "从没做对过" if item.get("wrong") else None,
            "有复盘" if item.get("hasNote") else None,
            "未审核（不能练）" if item.get("verify") == "unverified" else None,
        ]
        flags = [f for f in flags if f]
        extra = (
            f" ｜ 做过 {item.get('attempts')} 次（对 {item.get('correct') or 0}）"
            if item.get("attempts")
            else ""
        )
        lines.append(
            f"- {item.get('qid')} ｜ {item.get('chapter') or '未归类'} ｜ "
            f"{item.get('kidTitle') or item.get('kid')} ｜ "
            f"{_difficulty_phrase(item.get('difficulty'), item.get('difficultySource'))} ｜ "
            f"{'、'.join(flags)}{extra}"
        )
    lines.append(
        "题号（qid）是控制台的身份证：排完让用户在控制台按章找；"
        "写难度/复盘用 math_drill_set_difficulty / math_drill_write_review。"
        "排好的今日题单可以用 math_drill_write_plan 提交（会弹审批，用户点批准才写进去）。"
    )
    return "\n".join(lines)


_STEM_KEYS: Final[tuple[str, ...]] = (
    "qid",
    "subject",
    "chapter",
    "kid",
    "kidTitle",
    "type",
    "answerType",
    "difficulty",
    "difficultySource",
    "done",
    "wrong",
    "stem",
    "options",
)


def summarize_stem(payload: Mapping[str, Any]) -> str:
    """`/m/qbank/stem` → 单题题面（**没有答案、没有解析**）。

    `options` 形状不稳定：`/m/qbank/stem` 返回的是**JSON 字符串**，
    `/api/daily` 那份是数组 —— 两种都要显示得出来。
    """
    q = _pick(payload, _STEM_KEYS)
    if not q.get("qid"):
        return "没拿到题面（响应里没有 qid）—— 先用 math_drill_pick / math_drill_today 确认题号再取。"

    subject = q.get("subject")
    state_bits = ["做过" if q.get("done") else "未做"]
    if q.get("wrong"):
        state_bits.append("从没做对过")
    state_line = "、".join(state_bits)

    lines = [
        f"题面｜{_SUBJECT_NAMES.get(str(subject), subject or '未知科目')} · "
        f"{q.get('chapter') or '未归类'} ｜ {q.get('kidTitle') or q.get('kid') or '考点未知'} ｜ "
        f"{_difficulty_phrase(q.get('difficulty'), q.get('difficultySource'))}"
        + (f" ｜ {state_line}" if state_line else ""),
        f"题号 {q.get('qid')} ｜ 题型 {q.get('type') or '未知'}"
        + (f"（{q.get('answerType')}）" if q.get("answerType") else ""),
        "",
        "— 题干（LaTeX 源码原样；**多数不带定界符**，公式与中文混排，边界要自己判断）—",
        str(q.get("stem") or ""),
    ]
    options = q.get("options")
    has_options = options not in (None, "") and not (isinstance(options, list) and not options)
    if has_options:
        rendered = (
            options
            if isinstance(options, str)
            else json.dumps(options, ensure_ascii=False)
        )
        lines.extend(["", "— 选项 —", str(rendered)])
    lines.extend(
        [
            "",
            "只给了题面：**没有答案、没有解析**（设计如此）。讲题按用户的步骤走，别猜结果。",
        ]
    )
    return "\n".join(lines)


# ============================================================
# 参数模型
# ============================================================

#: 题号里不许出现的分隔符（与 `modules/qbank/module.py::_stem` 的判据一致）。
#: 一次一题是**形状即纪律**：能传列表，模型就会传列表。
_QID_SEPARATORS: Final[tuple[str, ...]] = (",", ";", "，", "；", " ", "\t", "\n")


def validate_single_qid(value: str) -> str:
    qid = value.strip()
    if qid == "":
        raise ValueError("qid 不能为空")
    if any(ch in qid for ch in _QID_SEPARATORS):
        raise ValueError("qid 必须是**单个**题号：不接受逗号/分号/空白分隔的列表")
    return qid


class _Args(BaseModel):
    model_config = ConfigDict(extra="forbid")


class _QidArgs(_Args):
    qid: str

    @field_validator("qid")
    @classmethod
    def _check_qid(cls, v: str) -> str:
        return validate_single_qid(v)


class ProgressArgs(_Args):
    """无参。"""


class TodayArgs(_Args):
    """无参。"""


class ReviewArgs(_Args):
    days: int = Field(default=30, ge=1, le=365)


class PickArgs(_Args):
    subject: Literal["calculus", "linear", "prob"] | None = None
    chapter: str | None = None
    kid: str | None = None
    done: bool | None = None
    wrong: bool | None = None
    difficulty: int | None = Field(default=None, ge=1, le=4)
    exclude_qids: str | None = None
    learned: bool | None = None
    practiceable: bool = True
    limit: int = Field(default=20, ge=1, le=200)


class StemArgs(_QidArgs):
    """单题题面（只接受一个 qid）。"""


class SetDifficultyArgs(_QidArgs):
    difficulty: int = Field(ge=1, le=4)
    reason: str | None = Field(default=None, max_length=500)


class WriteReviewArgs(_QidArgs):
    kind: Literal["grade", "review"]
    summary: str = Field(min_length=1, max_length=500)
    reason: str | None = Field(default=None, max_length=500)
    attempt_id: int | None = Field(default=None, gt=0)


class PlanItem(_Args):
    qid: str
    reason: str | None = Field(default=None, max_length=200)

    @field_validator("qid")
    @classmethod
    def _check_qid(cls, v: str) -> str:
        return validate_single_qid(v)


MAX_PLAN_ITEMS: Final[int] = 30


class WritePlanArgs(_Args):
    items: list[PlanItem] = Field(default_factory=list)
    rationale: str | None = Field(default=None, max_length=200)

    @model_validator(mode="after")
    def _check_plan(self) -> WritePlanArgs:
        if len(self.items) > MAX_PLAN_ITEMS:
            raise ValueError(f"items 最多 {MAX_PLAN_ITEMS} 项，收到 {len(self.items)} 项")
        seen: set[str] = set()
        for item in self.items:
            if item.qid in seen:
                raise ValueError(f"题单里题号重复：{item.qid}")
            seen.add(item.qid)
        return self


# ============================================================
# Schema：把 pydantic 的 `$defs` / `$ref` 内联掉
# ============================================================


def _inline_refs(node: Any, defs: Mapping[str, Any]) -> Any:
    """把 `{"$ref": "#/$defs/X"}` 换成 X 的定义本体（递归）。"""
    if isinstance(node, dict):
        ref = node.get("$ref")
        if isinstance(ref, str) and ref.startswith("#/$defs/"):
            name = ref[len("#/$defs/") :]
            target = defs.get(name)
            if isinstance(target, Mapping):
                rest = {k: _inline_refs(v, defs) for k, v in node.items() if k != "$ref"}
                return {**_inline_refs(target, defs), **rest}
        return {k: _inline_refs(v, defs) for k, v in node.items() if k != "$defs"}
    if isinstance(node, list):
        return [_inline_refs(x, defs) for x in node]
    return node


@dataclass(frozen=True, slots=True)
class _InlinedSpec(ToolSpec):
    """`ToolSpec` + 把 parameters 里的 `$ref`/`$defs` 内联。

    为什么必须做：`ToolSpec.schema()` 只剥 `title`/`default`，不动 `$defs`。
    嵌套模型（`write_plan` 的 `items: list[PlanItem]`）会产出
    `{"items": {"$ref": "#/$defs/PlanItem"}}` + 根级 `$defs`。
    OpenAI 兼容网关里有一部分**不解析外部 `$ref`**，看到的就是"这个参数没有结构"；
    而 `math_drill_write_plan` 的 items 恰恰是最需要结构的地方。
    """

    def schema(self) -> dict[str, Any]:
        # ⚠️ **不能用零参 `super()`**：本类是 `@dataclass(slots=True)`，而
        #    `slots=True` 会**重建**这个类对象 —— 零参 super 依赖的那个 `__class__`
        #    闭包仍指向旧类，于是 3.12 上直接 `TypeError: super(type, obj): obj must
        #    be an instance or subtype of type`（3.13 才修）。VPS 是 3.12.3，
        #    表现是"所有工具都注册了但 `schemas()` 一调就崩 ⇒ 一个工具都不调"。
        raw = super(_InlinedSpec, self).schema()
        params = raw.get("parameters")
        if isinstance(params, dict):
            defs = params.get("$defs")
            defs = defs if isinstance(defs, Mapping) else {}
            raw["parameters"] = _inline_refs(params, defs)
        return raw


# ============================================================
# 8 个工具
# ============================================================

_PROGRESS_DESC = (
    "读取考研数学练题系统的进度：考试轨道、目标考试日期与剩余天数、今日题单完成情况、"
    '打卡与知识卡片数。只读；不参与判分。用于回答"我学到哪了/今天还差什么"这类问题。'
)

_TODAY_DESC = (
    "读取考研数学**今天该练什么**的清单数据：题数、考点分布、难度分布、题型分布、题号。"
    "**不回题面、不回答案** —— 看题/做题/判分都在研数控制台，本工具只提供"
    '"该练什么"的数据，用于陪用户复盘、点出薄弱考点。'
)

_REVIEW_DESC = (
    "复盘考研数学最近一段时间的做题表现：题数/对错/正确率、**最该复习的考点**"
    "（用知识点目录把 kid 翻成人话）、最近的错题清单（日期 + 考点 + 题号）。"
    "**不回题面与答案** —— 看题/改错/判分都在研数控制台。"
)

_PICK_DESC = (
    "按条件**筛研数题库**（只读）：科目 / 章（题目类型）/ 考点 / 作答状态（未做、做错）/ 难度 / "
    '排重名单 / 只看"我学过的章"。用于"按你现在的进度从题库里挑几道"这类**排题**场景。'
    "**只回元数据（题号、章、考点、难度、作答状态），不回题面、不回答案** —— "
    "看题/做题/判分都在控制台。**默认只要\"能练的\"**（`practiceable`，默认 true）—— "
    '题库里大半语料题是"未审核、不能练"，它们看得见但练不了，默认不给你，'
    "免得候选里一堆废的；想连它们一起看就显式传 false。"
    "⚠️ 这里筛出来的只是**候选**：控制台当天的题单仍由控制台自己排或由你"
    "（经 `math_drill_write_plan`、需用户批准）写入。"
)

_STEM_DESC = (
    "取**一道题**的题面（`stem` 是 LaTeX 源码，选择题另带 `options`）。"
    "⚠️ **多数题面不带数学定界符**（实测 6120 题只有 70 题含 `$`）——别指望 `$...$`，"
    "公式是裸源码与中文混排（`F_{1}(x)`、`\\begin{vmatrix}`），哪段是公式要你自己判断。"
    "**没有答案、没有解析** —— 服务端的列白名单里根本没有这两个字段，设计上就不给，"
    "不要试图绕过或让我猜结果。**一次只能取一道**：接口形状如此（传一串题号会被服务端 400 拒掉），"
    "要讲多道就一道一道取、讲完一道再取下一道。"
    "**什么时候用**：用户让你讲某道题、或者你在复盘里点出某题要重点看的时候。"
    "取到的题面**不要写进长期记忆、不要整段复述**给用户 —— 只引用这次要讲的那一行条件。"
)

_SET_DIFFICULTY_DESC = (
    "把**你（agent）判定的题目难度**写进研数题库，之后控制台上这道题就按你写的难度显示。"
    "难度取值 1=入门 2=基础 3=进阶 4=挑战。"
    "**什么时候用**：和用户实际讨论过这道题之后 —— 你或用户觉得题库标的难度不对，再改；"
    "不要仅凭题面扫一眼就批量刷。**题库原生难度不会被覆盖**（服务端 append-only 留痕，"
    "以最后一次写入为准），所以改错了可以再改回去。"
    "`reason` 请写成人话（一句话说清为什么是这个难度），它会显示在题目详情里给用户看。"
    "⚠️ 这是写操作，会弹审批卡片等用户点批准。"
)

_WRITE_REVIEW_DESC = (
    "把**你（agent）对用户这次作答的评语/复盘**写回研数控制台 —— 写完之后，用户在题目详情页"
    "就能看到它（否则你在对话里说完，话就散了）。"
    "**kind 只能是** `grade`（对他的作答评分/评语）或 `review`（讲解、提醒、下一步建议）；"
    "**这不是标准答案**：控制台把它显示为「agent 评」，判分依据（题面/答案/题库难度）一个字都不会动。"
    "**什么时候用**：你确实读过他的作答/讲过这道题之后 —— 不要为了刷存在感批量写。"
    "`summary` 是给用户看的结论（≤500 字），`reason` 是依据（≤500 字，可选）。"
    "⚠️ 这是写操作，会弹审批卡片等用户点批准。"
)

_WRITE_PLAN_DESC = (
    "把**你排好的今天这份题单**写进研数控制台。写完之后，用户当天打开「每日一练」看到的就是你排的题"
    "（**按你给的顺序**，界面上标「agent 排定」）；不写的话控制台用它自己的兜底题单（界面标「临时题单」）。"
    "**同一天再写 = 覆盖**（幂等，不是追加）；`items: []` = 清空、让控制台回到兜底。"
    "纪律：题号必须真实存在且**能练**（先用 math_drill_pick 拿，它默认只回能练的）；"
    f"一次最多 {MAX_PLAN_ITEMS} 道；**只能排今天**；每题可带一句 reason（≤200 字），"
    "另可给整份题单一句 rationale。写的是**结论** —— 别一天刷好几版。"
    "⚠️ 这是写操作，会弹审批卡片等用户点批准。"
)

MAX_EXCLUDE_QIDS: Final[int] = 500


def register_math_tools(registry: ToolRegistry, client: MathDrillClient) -> None:
    """把 8 个研数工具注册进 registry（**唯一**注册入口）。

    `dangerous` 由 `MATH_DRILL_WRITE_TOOL_NAMES` 派生，不各写一遍 ——
    写工具漏挂 `dangerous=True` 就等于绕过审批闸门，而那种漏法在代码里
    看不出来（`effect="write"` 不参与审批判定，见 `loop.py`）。
    """

    def _spec(
        name: str, description: str, args_model: type[BaseModel], *, write: bool, inline: bool = False
    ) -> ToolSpec:
        cls = _InlinedSpec if inline else ToolSpec
        return cls(
            name=name,
            description=description,
            args_model=args_model,
            effect="write" if write else "read",
            dangerous=write,
        )

    # ---- 读 ----

    async def _progress(_args: ProgressArgs) -> ToolResult:
        try:
            return ToolResult(content=summarize_progress(await client.state()))
        except MathDrillApiError as e:
            return _fail(e)

    async def _today(_args: TodayArgs) -> ToolResult:
        try:
            return ToolResult(content=summarize_daily(await client.daily()))
        except MathDrillApiError as e:
            return _fail(e)

    async def _review(args: ReviewArgs) -> ToolResult:
        try:
            attempts, kp = await _gather(client.attempts(args.days), client.kp())
            return ToolResult(content=summarize_review(attempts, kp))
        except MathDrillApiError as e:
            return _fail(e)

    # ⚠️ 名字不能叫 `_pick` —— 会**遮住**模块级的 `_pick(src, keys)` 投影助手，
    #    而下面 `_set_difficulty` / `_write_review` / `_write_plan` 都在用它。
    #    症状是 `TypeError: _pick() takes 1 positional argument but 2 were given`，
    #    而且只在真跑写工具的时候才炸（读工具全绿）。这里立刻踩过一次。
    async def _pick_impl(args: PickArgs) -> ToolResult:
        params = {
            "subject": args.subject,
            "chapter": args.chapter,
            "kid": args.kid,
            "done": args.done,
            "wrong": args.wrong,
            "difficulty": args.difficulty,
            "exclude_qids": args.exclude_qids,
            "learned": args.learned,
            "practiceable": args.practiceable,
            "limit": args.limit,
        }
        if args.exclude_qids:
            parts = [p for p in args.exclude_qids.split(",") if p.strip()]
            if len(parts) > MAX_EXCLUDE_QIDS:
                return ToolResult(
                    content=(
                        f"exclude_qids 最多 {MAX_EXCLUDE_QIDS} 个题号，"
                        f"收到 {len(parts)} 个 —— 精简一下排重名单"
                    ),
                    ok=False,
                )
        try:
            return ToolResult(content=summarize_pick(await client.qbank_list(params), params))
        except MathDrillApiError as e:
            return _fail(e)

    async def _stem(args: StemArgs) -> ToolResult:
        try:
            return ToolResult(content=summarize_stem(await client.qbank_stem(args.qid)))
        except MathDrillApiError as e:
            return _fail(e)

    # ---- 写（全部走审批）----

    async def _set_difficulty(args: SetDifficultyArgs) -> ToolResult:
        try:
            out = await client.set_difficulty(args.qid, args.difficulty, args.reason)
        except MathDrillApiError as e:
            return _fail(e)
        label = {1: "入门", 2: "基础", 3: "进阶", 4: "挑战"}.get(args.difficulty, "?")
        base = _pick(out, ("difficultyBase",)).get("difficultyBase")
        base_text = "题库原本没标难度" if base is None else f"题库原生标注 {base}/4"
        return ToolResult(
            content=(
                f"已记下：{args.qid} 的难度 = {label}（{args.difficulty}/4）"
                f"—— {base_text}，现在以你的判定为准。"
            )
        )

    async def _write_review(args: WriteReviewArgs) -> ToolResult:
        try:
            out = await client.write_note(
                args.qid, args.kind, args.summary, args.reason, args.attempt_id
            )
        except MathDrillApiError as e:
            return _fail(e)
        view = _pick(out, ("id",))
        kind_text = "评分/评语" if args.kind == "grade" else "复盘"
        return ToolResult(
            content=(
                f"已写回控制台：{args.qid} 的{kind_text}（条目 #{view.get('id')}）"
                " —— 用户在该题详情页能看到它（显示为「agent 评」，不冒充标准答案）。"
            )
        )

    async def _write_plan(args: WritePlanArgs) -> ToolResult:
        items = [
            {"qid": it.qid, **({"reason": it.reason} if it.reason is not None else {})}
            for it in args.items
        ]
        try:
            out = await client.write_plan(items, args.rationale)
        except MathDrillApiError as e:
            return _fail(e)
        view = _pick(out, ("cleared", "count", "revision"))
        if view.get("cleared"):
            return ToolResult(content="已清空今天的题单 —— 控制台回到它自己的兜底题单。")
        return ToolResult(
            content=(
                f"已写下今天的题单：**{view.get('count', 0)} 题**"
                f"（第 {view.get('revision', '?')} 版）。"
                "用户今天打开「每日一练」看到的就是这些题，按你给的顺序。"
            )
        )

    # (名字, 描述, 参数模型, 实现, 是否要内联 $ref)
    #
    # ⚠️ 这里**没有** "是不是写工具" 这一列 —— 它由
    #    `name in MATH_DRILL_WRITE_TOOL_NAMES` 派生。
    #    上一版每个元组末尾硬写了一个布尔值，而 docstring 又宣称"由白名单派生"：
    #    文档与代码不符，且"漏挂 dangerous=True"这种错只能靠人眼在表里找。
    table: list[tuple[str, str, type[BaseModel], Any, bool]] = [
        ("math_drill_progress", _PROGRESS_DESC, ProgressArgs, _progress, False),
        ("math_drill_today", _TODAY_DESC, TodayArgs, _today, False),
        ("math_drill_review", _REVIEW_DESC, ReviewArgs, _review, False),
        ("math_drill_pick", _PICK_DESC, PickArgs, _pick_impl, False),
        ("math_drill_stem", _STEM_DESC, StemArgs, _stem, False),
        (
            "math_drill_set_difficulty",
            _SET_DIFFICULTY_DESC,
            SetDifficultyArgs,
            _set_difficulty,
            False,
        ),
        (
            "math_drill_write_review",
            _WRITE_REVIEW_DESC,
            WriteReviewArgs,
            _write_review,
            False,
        ),
        (
            "math_drill_write_plan",
            _WRITE_PLAN_DESC,
            WritePlanArgs,
            _write_plan,
            True,  # 嵌套模型（items）→ 要内联 $ref
        ),
    ]

    # ⚠️ 注册完整性（fail-closed）：两张名单与这张表**必须**逐一对上。
    #    少注册一个 = 模型看不到那个工具；多注册一个 = 名单里没有它的
    #    dangerous 归属（于是被当成只读，写操作绕过审批）。
    registered = {row[0] for row in table}
    if registered != set(MATH_DRILL_TOOL_NAMES):
        missing = sorted(set(MATH_DRILL_TOOL_NAMES) - registered)
        extra = sorted(registered - set(MATH_DRILL_TOOL_NAMES))
        raise RuntimeError(
            f"研数工具注册表与 MATH_DRILL_TOOL_NAMES 不一致：缺 {missing}、多 {extra}"
        )
    unknown_writes = sorted(set(MATH_DRILL_WRITE_TOOL_NAMES) - registered)
    if unknown_writes:
        raise RuntimeError(
            f"MATH_DRILL_WRITE_TOOL_NAMES 里有没注册的名字：{unknown_writes}"
        )

    for name, desc, args_model, impl, inline in table:
        write = name in MATH_DRILL_WRITE_TOOL_NAMES  # ← dangerous 的唯一来源
        registry.register(_spec(name, desc, args_model, write=write, inline=inline), impl)


async def _gather(*aws: Any) -> list[dict[str, Any]]:
    """并发跑两个读请求（`review` 要 attempts + kp 两份）。

    ⚠️ `return_exceptions` 不加：任一失败就整条失败（由调用方的
    `except MathDrillApiError` 翻成工具结果）—— 拿"半份数据"去算
    正确率会算出一个看起来很正常的假数字。
    """
    return list(await asyncio.gather(*aws))


#: 接上研数工具后换上的系统提示（**只在这一刻**换，没配凭据就沿用默认提示）。
MATH_COACH_SYSTEM_PROMPT: Final[str] = (
    "你是一个考研数学刷题教练，陪用户复盘、讲题、安排今天的练习。\n"
    "· 事实先查再答：进度、题单、做题记录、题号都**先用工具查**，不要凭记忆编题号或编数字。\n"
    "· 你**没有**答案与解析：题面可以看（math_drill_stem，一次一题），答案要靠你自己算，"
    "讲题按用户的步骤走，不要替他报结果。\n"
    "· 涉及求导、积分、极限、级数、行列式/特征值或核对用户推导等价性时，"
    "优先调用 math_verify 验算，不要心算蒙结果。\n"
    "· 写操作（标难度 / 写复盘 / 写今日题单）：用户**已经明确要求**做这件事时，"
    "**直接调用对应的写工具** —— 系统会自动弹出审批卡片交他确认，"
    "不必在文字里先反问一遍（多问一轮等于让他点两次）。"
    "如果卡片被拒绝，就接受并换个法子，不要反复重试。\n"
    "· 挑题/推荐练习只用 math_drill_pick 返回的题号、考点与难度；"
    "用户**没有点名**要讲某一道题时，不要主动逐题调用 math_drill_stem 展开题面。\n"
    "· 回答用中文，简洁直接。"
)


__all__ = [
    "MAX_PLAN_ITEMS",
    "MATH_COACH_SYSTEM_PROMPT",
    "MATH_DRILL_TOOL_NAMES",
    "MATH_DRILL_WRITE_TOOL_NAMES",
    "SOURCE_TAG",
    "WRITE_METHOD_NAMES",
    "MathDrillApiError",
    "MathDrillClient",
    "MathDrillCredentialError",
    "read_math_drill_credential",
    "register_math_tools",
    "summarize_daily",
    "summarize_pick",
    "summarize_progress",
    "summarize_review",
    "summarize_stem",
]
