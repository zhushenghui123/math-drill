"""v2 数据模型：六张表 + 一条结构性不变量。

## 为什么先写这个

M1 的全部行为都挂在「同 session 单活」这一条约束上。而约束有两种实现方式：

1. **应用层自律**：`if await has_active(sid): raise Conflict` —— 检查与插入之间
   有窗口，两个请求同时通过检查就都进去了。前端双击发送、网络重试、
   未来多 worker，任一条就能踩。
2. **结构层锁死**：数据库部分唯一索引 —— 违反者在 `INSERT` 那一刻触发
   `IntegrityError`。不靠自律，靠结构。

选 2。索引定义见 `Run.__table_args__` 里的 `uq_runs_one_active_per_session`。

## 六张表的分工

| 表 | 一句话 |
|---|---|
| `sessions` | 会话；**`user_id` 从第一天就在**，为多租户留扩展位（M1 只用一个固定值） |
| `runs` | 一次托管执行；状态机 + 单活索引 |
| `messages` | **成功**对话消息；只追加，是模型的真相 |
| `attempts` | **失败/取消/重试**的尝试；与 messages 分开，永不混入 |
| `run_events` | 可回放事件；单调 `seq`，SSE 的 `after=N` 就靠它 |
| `approvals` | 一次高危工具调用的决断；`outcome IS NULL` = 待决（M2-0 新增） |

## messages / attempts 为什么必须分开

v1 踩过：三轮不同结局（成功 / 未确认 / 失败）被压成一个 `ok` 布尔，
于是"没确认"被渲染成"失败"→ 用户重试 → 重复写入。

v2 的分法来自 DSH 的取证：`assistant/message`（成功）与
`assistant/attempt`（失败/重试/取消/流错误）是**两个事件类型**。
一个 `attempt` 永远不进 `messages`，因为模型不该看到自己的失败尝试
——那会污染上下文，让它以为那些话已经说出口了。

## 中断时的 tool_calls

`attempts` 表有 `interrupted` 字段，但**不存 tool_calls**。
理由（DSH 原话的意思）：中断发生在派发之前，保留一个没有结果的
`tool_call` 只有两条路 —— 要么下一轮请求非法，要么编一个结果出来。
后者是伪造。所以整批丢掉，只留一句"这一轮被打断了"。
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from sqlalchemy import (
    CheckConstraint,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def now_iso() -> str:
    """统一的 UTC 时间戳字符串（毫秒精度，可直接排序）。"""
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def new_id(prefix: str) -> str:
    """服务端生成 ID。

    ⚠️ ID 由**服务端**生成，绝不用客户端传来的字符串拼路径。
    v1 的教训：`session_id = "../../../etc/passwd"` 会直接写到系统路径，
    因为 `history.py` 干了 `HISTORY_DIR / f"{session_id}.jsonl"`。

    这里用 uuid4 的 hex（无连字符、无点、无斜杠）—— 即使未来有人拿它
    拼文件名，也不可能有 `../`。这是**形态上安全**，不是靠校验拦。
    """
    return f"{prefix}_{uuid.uuid4().hex}"


class Base(DeclarativeBase):
    pass


# ============================================================
# sessions
# ============================================================


class Session(Base):
    __tablename__ = "sessions"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    # ⚠️ user_id 从第一天就在。M1 只有一个固定用户，但表里有这个字段，
    #    M4 加鉴权时不用改表结构 —— 这是"为 Level 2 留扩展位"的最小代价。
    user_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    title: Mapped[str] = mapped_column(String(200), nullable=False, default="新会话")
    created_at: Mapped[str] = mapped_column(String(32), nullable=False, default=now_iso)
    updated_at: Mapped[str] = mapped_column(String(32), nullable=False, default=now_iso)


# ============================================================
# runs —— 单活约束的载体
# ============================================================

# 什么状态算「活跃」。单活索引与状态机必须用**同一个**集合，
# 否则会出现「状态机认为已结束、索引认为仍活跃」的幽灵行。
ACTIVE_STATUSES = ("running", "waiting_approval")
TERMINAL_STATUSES = ("completed", "cancelled", "failed", "interrupted")
ALL_STATUSES = ACTIVE_STATUSES + TERMINAL_STATUSES

# 部分唯一索引的 WHERE 子句。**由 `ACTIVE_STATUSES` 拼出来，不写字面量。**
#
# 这里曾经是 `text("status IN ('running', 'waiting_approval')")` ——
# 一个和上面那个元组**长得一样、但不会跟着它变**的字符串。
# 于是"同一个定义"这件事只成立到下一次有人往元组里加状态为止：
# 状态机认了 `stopping`，索引不认，会话就能同时开两个活跃 Run，
# 而且是幽灵行 —— 状态机认为已结束，索引认为仍活跃。
#
# 同一个文件里 `CheckConstraint` 早就是拼出来的（见 `Run.__table_args__`），
# 只有索引在偷懒。现在两处都来自同一个元组。
_ACTIVE_STATUS_IN_SQL = ", ".join(f"'{s}'" for s in ACTIVE_STATUSES)


class Run(Base):
    __tablename__ = "runs"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    session_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("sessions.id", ondelete="CASCADE"), nullable=False
    )
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="running")
    # 这一轮用户说了什么（Run 的输入）。存下来是为了崩溃恢复时能重建上下文。
    user_message_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[str] = mapped_column(String(32), nullable=False, default=now_iso)
    finished_at: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # 终态原因的机器可读标签（如 "user_cancelled" / "upstream_timeout"）。
    # 人类可读的说明走 run_events，不在这里堆字符串。
    finish_reason: Mapped[str | None] = mapped_column(String(64), nullable=True)

    __table_args__ = (
        CheckConstraint(
            "status IN (" + ", ".join(f"'{s}'" for s in ALL_STATUSES) + ")",
            name="ck_runs_status",
        ),
        # 状态为终态时必须有 finished_at，活跃时必须没有 —— 让"忘了收尾"变成
        # 一个数据库会拒绝的动作，而不是一个靠人记得的约定。
        CheckConstraint(
            "(status IN ('"
            + "','".join(ACTIVE_STATUSES)
            + "') AND finished_at IS NULL) OR "
            "(status IN ('"
            + "','".join(TERMINAL_STATUSES)
            + "') AND finished_at IS NOT NULL)",
            name="ck_runs_finished_at_matches_status",
        ),
        # ============================================================
        # 核心不变量：同 session 同时最多一个活跃 Run
        # ============================================================
        #
        # SQLite 3.8+ 与 PostgreSQL 都支持带 WHERE 的部分索引。
        #
        # 为什么不是普通 UNIQUE(session_id)：那样同一会话永远只能有一条 Run，
        # 历史全废。必须是"只对活跃行唯一"。
        #
        # 为什么不在应用层判断：check-then-insert 之间永远有窗口。
        # 索引让违反者在 INSERT 那一刻就 IntegrityError，无法绕过。
        Index(
            "uq_runs_one_active_per_session",
            "session_id",
            unique=True,
            sqlite_where=text(f"status IN ({_ACTIVE_STATUS_IN_SQL})"),
            postgresql_where=text(f"status IN ({_ACTIVE_STATUS_IN_SQL})"),
        ),
        Index("ix_runs_session_created", "session_id", "created_at"),
    )


# ============================================================
# messages —— 成功的对话（模型的真相）
# ============================================================


class Message(Base):
    __tablename__ = "messages"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    session_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("sessions.id", ondelete="CASCADE"), nullable=False
    )
    # ⚠️ 用 autoincrement 的整数做主排序键，不用时间戳。
    #    时间戳会撞（同一毫秒两条），而消息顺序是**语义**，撞了就错。
    #    这个整数也是"历史下标"的唯一可靠来源。
    seq: Mapped[int] = mapped_column(Integer, nullable=False, autoincrement=True)
    run_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    role: Mapped[str] = mapped_column(String(16), nullable=False)
    # 原始 JSON（OpenAI 消息形状）。不拆字段：tool_calls / content 的多态
    # 拆开之后，重建时极容易漏字段（v1 试过，重建出的 history 前端解不动）。
    payload_json: Mapped[str] = mapped_column(Text, nullable=False)
    # 观测元数据：**发给上游时不用它**，只给前端看。
    #
    # ## ⚠️⚠️ 为什么必须和 payload_json 分开
    #
    # `payload_json` 是"发给模型的协议形状"（OpenAI message），
    # 多一个字段都会被上游当非法输入。而 `ok`（工具的三态结局）
    # 不是协议的一部分，是我们自己的观测事实。
    #
    # ## 不加这一列的后果（外审抓到的 P0）
    #
    # 实时 `tool_finished` 事件带 `ok: true | false | null`，用户看到
    # 超时黄色、失败红色。**一按 F5 刷新**，历史从 `/messages` 重建，
    # `ok` 没了 —— 失败和超时的工具全部"洗白"成成功。
    #
    # 这是最坏的一类 bug：不是崩，是**静默地说谎**。
    #
    # 形状：`{"ok": true|false|null}`，可空（旧行、非 tool 消息都是 NULL）
    meta_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[str] = mapped_column(String(32), nullable=False, default=now_iso)

    __table_args__ = (
        CheckConstraint("role IN ('system', 'user', 'assistant', 'tool')", name="ck_messages_role"),
        # 同一会话内 seq 唯一 —— 排序键不能重复，否则历史顺序不确定。
        UniqueConstraint("session_id", "seq", name="uq_messages_session_seq"),
        Index("ix_messages_session_seq", "session_id", "seq"),
    )


# ============================================================
# attempts —— 失败/取消/重试（永不进 messages）
# ============================================================


class Attempt(Base):
    """一次未成功的尝试。

    ⚠️ **这里没有 tool_calls 字段，而且不该加。**
    中断发生在工具派发之前时，那一轮声明的 tool_calls 必须整批丢弃。
    存下来只会诱导未来的代码"把它补回去"，补的方式就是伪造结果。
    """

    __tablename__ = "attempts"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    session_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("sessions.id", ondelete="CASCADE"), nullable=False
    )
    run_id: Mapped[str] = mapped_column(String(64), nullable=False)
    turn: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # 三态：ok=False（确定失败，可安全重试）/ ok=None（未确认，重试可能重复）。
    # 存成可空布尔，**不存成枚举** —— 它的语义就是"有没有确认"，那是布尔的三态。
    ok: Mapped[bool | None] = mapped_column(nullable=True)
    category: Mapped[str] = mapped_column(String(64), nullable=False)
    detail: Mapped[str] = mapped_column(Text, nullable=False, default="")
    # 这一轮是否被中断（用户取消 / 服务关闭）。
    interrupted: Mapped[bool] = mapped_column(nullable=False, default=False)
    # 写这条 attempt 时，该会话**当时**的最大 message.seq。
    #
    # ## 为什么要这个字段
    #
    # 前端要把它渲染在历史数组的正确位置。可选做法有三种，只有这一种可靠：
    #   · 用 created_at 排序 → 时间戳会撞（见 Message.seq 的注释），错位
    #   · 前端自己算 MAX(seq) → 那是**现在**的值，不是写 attempt 时的值，
    #     中间可能又落了新消息，于是插错位置
    #   · 写的时候把当时的 max_seq 记下来 → 精确
    #
    # 它和 `Run.user_message_id` 分工不同，不要混淆：
    #   · user_message_id → **归属**（这条 attempt 属于哪一轮提问）
    #   · after_message_seq → **定位**（插在历史数组的哪个下标之后）
    after_message_seq: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[str] = mapped_column(String(32), nullable=False, default=now_iso)

    __table_args__ = (
        CheckConstraint("turn >= 0", name="ck_attempts_turn_nonneg"),
        Index("ix_attempts_run", "run_id"),
        Index("ix_attempts_session_created", "session_id", "created_at"),
    )


# ============================================================
# run_events —— 可回放的里程碑（不含 token 级流帧）
# ============================================================


class RunEvent(Base):
    """可回放事件。

    ## 只存里程碑，不存 token

    `text_delta` 这类流式帧**不进这张表**。理由：
      · 50 token/s × 并发会话会把 SQLite WAL 写穿
      · 单次对话会多出几千条垃圾行

    但"用户在一轮回答吐到一半时刷新页面"怎么办？
    → 见 `coach/events.py` 的 `ActiveRunBuffer`：内存里保全成句
      的半成品文本，刷新时先回放 DB 事件，再补一帧 `stream_snapshot`。
    服务真的 kill -9 崩了，半轮本来就不该进 messages —— 与不变量自洽。

    ## seq 是每个 run 独立的单调序列

    它让 SSE 的 `after=N` 去重变成一行 `if ev.seq <= last_sent: continue`，
    100% 精确，不需要哈希、不需要比对内容。
    """

    __tablename__ = "run_events"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    run_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("runs.id", ondelete="CASCADE"), nullable=False
    )
    # 每个 run 内部从 1 开始单调递增。分配在同一个事务里做（见 events.py）。
    seq: Mapped[int] = mapped_column(Integer, nullable=False)
    type: Mapped[str] = mapped_column(String(32), nullable=False)
    data_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    created_at: Mapped[str] = mapped_column(String(32), nullable=False, default=now_iso)

    __table_args__ = (
        # 同一个 run 内 seq 唯一 —— after=N 的正确性完全依赖这一条。
        UniqueConstraint("run_id", "seq", name="uq_run_events_run_seq"),
        CheckConstraint("seq > 0", name="ck_run_events_seq_positive"),
        Index("ix_run_events_run_seq", "run_id", "seq"),
    )


# ============================================================
# approvals —— 一次工具调用的决断
# ============================================================

# 与 DSH 的 `OUTCOMES` 逐字一致：`["allowed-once", "rejected", "cancelled", "unavailable"]`。
# 和 `ACTIVE_STATUSES` 同一个做法 —— 闭合集只留**一个**定义处，
# 校验用的 CheckConstraint 也从它拼出来，不另写一份字面量。
APPROVAL_OUTCOMES = ("allowed-once", "rejected", "cancelled", "unavailable")


class Approval(Base):
    """一次高危工具调用的审批记录。

    ## 为什么必须落一张表，而不是从 run_events 派生

    "当前哪些调用在等审批"如果靠扫事件算（`approval_requested` 减去
    `approval_resolved`），在并发下不稳定：`EventLog.append` 撞
    `(run_id, seq)` 时会清游标、重读 `MAX(seq)`、**再写一次**，
    于是两个并发的兑现请求都能成功落库 —— 用户双击一次批准，
    工具就可能被执行两次。

    判定必须落在一条**能被 CAS 的单行**上：
    `UPDATE approvals SET outcome=? WHERE id=? AND outcome IS NULL`
    的 `rowcount` 就是"这次点击是否真的赢得了这次决断"，
    不带任何读-改-写窗口。

    ## outcome 与 resolved_at 必须成对

    `NULL / NULL` = 待决；非 NULL / 非 NULL = 已决。
    `outcome='allowed-once'` 但 `resolved_at=NULL` 的行没有任何合法语义，
    所以用 CheckConstraint 让它成为数据库会拒绝的动作 ——
    和 `runs` 用 `ck_runs_finished_at_matches_status` 让"忘了收尾"变非法，是同一种手法。

    ## 谁读它、谁不读它

    · **读**：`RunManager.resolve_approval` 的 CAS、收敛时的孤儿清理、排查与对账。
    · **不读**：前端。刷新页面时它重放 `run_events`（`approval_requested`
      在持久化白名单内）重建待决卡片，已决状态从 `messages.meta` 拿。
      所以这张表多存的信息（`args_json` / `reason`）不是给渲染用的，
      是给"事后到底批准了什么"用的 —— 事件流是审计，这张表是账本。
    """

    __tablename__ = "approvals"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    run_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("runs.id", ondelete="CASCADE"), nullable=False
    )
    # ⚠️ 这个是**上游给的** id（assistant 消息里 `tool_calls[i].id`），
    #    不是我们自己生成的，所以长度按上游的形态留宽，而不是 `String(64)`。
    #    与 `tool_started` / `tool_finished` 事件里的 `id` 是同一个值。
    call_id: Mapped[str] = mapped_column(String(128), nullable=False)
    tool_name: Mapped[str] = mapped_column(String(64), nullable=False)
    # 待审参数的**原始字符串**（OpenAI `arguments`），与 tool_started 同形。
    # 不解析成对象再存：解析失败时要存什么就成了新问题，而这里只需要"原样回声"。
    args_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    # 为什么这次要问（给人看的一句话）。
    # ⚠️ 不与 args_json 合并：前者是**模型给的**参数，后者是**运行时给的**判断依据。
    #    来源不同，混在一起以后没人分得清哪个是模型编的。
    reason: Mapped[str] = mapped_column(Text, nullable=False, default="")
    created_at: Mapped[str] = mapped_column(String(32), nullable=False, default=now_iso)
    # NULL = 待决。非 NULL 时必属 APPROVAL_OUTCOMES（下面的 CheckConstraint 保证）。
    outcome: Mapped[str | None] = mapped_column(String(24), nullable=True)
    resolved_at: Mapped[str | None] = mapped_column(String(32), nullable=True)

    __table_args__ = (
        CheckConstraint(
            "outcome IS NULL OR outcome IN ("
            + ", ".join(f"'{o}'" for o in APPROVAL_OUTCOMES)
            + ")",
            name="ck_approvals_outcome",
        ),
        CheckConstraint(
            "(outcome IS NULL AND resolved_at IS NULL) OR "
            "(outcome IS NOT NULL AND resolved_at IS NOT NULL)",
            name="ck_approvals_outcome_resolved_pair",
        ),
        # 一个 tool_call 只能有一条审批记录。
        # 重复插入 = 有人把"同一个动作"变成了"两次询问"，
        # 那会让 CAS 失去唯一目标（两次询问可以有不同的答案）。
        UniqueConstraint("run_id", "call_id", name="uq_approvals_run_call"),
        # ⚠️ 一个 Run 同时**最多一条待决**审批。
        #
        # 代码里那条隐含前提：`RunManager._approval_waiters` 是
        # `run_id -> Future` 的**单槽**字典。若对同一个 Run 连续调两次
        # `request_approval`，第二次会**静默覆盖**前一个 Future ——
        # 于是第一次那条审批永远等不到唤醒（点了批准什么也没发生），
        # 而第二次的卡片还画得出来。
        #
        # 这个前提原来是口头约定（规划 §5.2 里写成"断言"，但没落地成 DDL）。
        # 现在钉到数据库层：SQLite 支持带 `WHERE` 的部分唯一索引，
        # 于是"两条待决"变成数据库会拒绝的动作，与
        # `uq_runs_one_active_per_session` 用的是同一个手法。
        #
        # ⚠️ 与那条单活索引一样：`create_all` **不会**给已存在的表补索引。
        # 老库需要重建，或等 S5 的"实际 DDL vs 期望 DDL"启动自检。
        Index(
            "uq_approvals_one_pending_per_run",
            "run_id",
            unique=True,
            sqlite_where=text("outcome IS NULL"),
        ),
        # 收敛时按 `run_id + outcome IS NULL` 扫孤儿行，这是那条查询的索引。
        Index("ix_approvals_run_outcome", "run_id", "outcome"),
    )


# ============================================================
# SQLite 的两个致命默认值
# ============================================================

# ⚠️⚠️ 这两条不是优化，是**正确性**。v1 从单线程 sqlite3 切过来，
#      几乎必然踩，而且失败方式很阴（不是报错，是行为不对）。
#
# 1. `PRAGMA foreign_keys = ON`
#    SQLite **默认关闭外键检查**。不执行这句，模型里写的所有
#    `REFERENCES sessions(id)` 全是注释 —— 删掉的 session 留下孤儿 run，
#    外键违规静默通过。
#
# 2. `PRAGMA journal_mode = WAL` + `PRAGMA busy_timeout = 5000`
#    默认 rollback journal 下，两个会话同时写立刻
#    `OperationalError: database is locked`。WAL 让读不阻塞写；
#    busy_timeout 让偶发争用等待而不是立刻失败。
#
#    busy_timeout=0（默认）意味着"锁不上就报错"，在并发下这不是偶发，
#    是每次并发都报。
PRAGMA_SQL = (
    "PRAGMA foreign_keys = ON",
    "PRAGMA journal_mode = WAL",
    "PRAGMA busy_timeout = 5000",
    # NORMAL 在 WAL 下是安全的：崩溃丢的是最后几条已提交但未 checkpoint
    # 的事务，而我们的关键不变量有 run_events 的 seq 唯一约束兜底。
    "PRAGMA synchronous = NORMAL",
)


def install_pragmas(engine) -> None:
    """把 PRAGMA 挂到**每一条**连接建立时，而不是只在建表那条上执行一次。

    ## 真实事故（外审实测抓到）

    第一版的做法是：

        async with engine.begin() as conn:
            for pragma in PRAGMA_SQL:
                await conn.exec_driver_sql(pragma)
            await conn.run_sync(Base.metadata.create_all)

    只在**建表那一条连接**上执行了 PRAGMA。当时断言"外键生效"的测试
    也是在这个连接上跑的，于是绿了 —— 那是**假绿**。

    实测并发两条连接：

        连接1 foreign_keys = 1
        连接2 foreign_keys = 0   ← 假的

    也就是说生产环境里**除了一条连接，其余全部没有外键检查**。
    这正是我在 models.py 里写着"这两条不是优化，是正确性"的那段
    注释自己打自己脸的地方 —— 我说了它是正确性，然后只应用了一次。

    ## 为什么用事件钩子

    SQLite 的 PRAGMA 是**连接级**设置，不是库级。每条新连接都要设。
    `connect` 事件是唯一能保证"每条连接都设过"的位置。

    ⚠️ 注意 `journal_mode = WAL` 是**持久化到库文件**的（不是连接级），
    重复执行无害。`foreign_keys` / `busy_timeout` 是连接级，必须每条都设。
    """
    from sqlalchemy import event

    sync_engine = engine.sync_engine

    @event.listens_for(sync_engine, "connect")
    def _set_pragmas(dbapi_conn, _record):  # noqa: ANN001
        cur = dbapi_conn.cursor()
        try:
            for pragma in PRAGMA_SQL:
                cur.execute(pragma)
        finally:
            cur.close()

    # 已经连上来的那条（建表用的）不会被 connect 事件覆盖，
    # 所以这里补一次 —— 否则第一个连接仍然是"没设过"的状态。
    #
    # ⚠️ 但调用方通常已经建表完毕，这条补充放在这里意义不大；
    #    真正保证正确性的是上面的钩子。保留它是因为有些调用方
    #    会先 dispose 再重建，那时钩子会生效。
