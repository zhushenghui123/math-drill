"""core/store.py —— 持久层：blob 读写 + 版本仲裁（ADR-002）+ 四张表的建表归属。

持久层分两类（ADR-007，别再混淆）：
  ① **blob**：服务端持有的**客户端自有状态** JSON（cards/daily/settings/checkins/game/notes/kp_state），
     落 `blob.json`（原子替换写入）。合并规则的真值是 `contracts/blob_merge.md`。
  ② **sqlite**：只保四件 —— `questions` / `kp` / `attempts` / `meta`。建表与 `schema_version`
     迁移归本文件（铁律 3：持久层在 core，模块不建表）。

关键不变量：
  I5 `attempts` 由判定器独占写入 —— 本模块只接受 `core.judge` 产出的判决结构，
     **不接受客户端提交的 `correct`**；`ts` 一律取服务端时间。
  冲突仲裁 = `server_version` 单调递增 + 客户端 `base_version` 匹配；不匹配 → `ConflictError`
     并回传服务端最新 blob（§3.5 / ADR-002）。

**并发模型（v2.75 片 2 重写，取代"单连接 + 全局 RLock"）**：
  · **一线程一连接**（`threading.local`）：HTTP 是每请求一线程，单连接 + 粗锁会把所有读
    串行化（大表查询挡住别人），而 SQLite 在 WAL 下本就能多读并发。
  · **写事务一律 `BEGIN IMMEDIATE`**：`isolation_level=None`（autocommit）下，sqlite3 的
    隐式 `DEFERRED` 会在"先读后写"时把读事务升级成写事务 ⇒ 撞上别的写者就抛
    `SQLITE_BUSY_SNAPSHOT` 且 **busy_timeout 不管用**（立刻失败）。显式 `BEGIN IMMEDIATE`
    一次性把写锁拿到手，等待走 busy_timeout（5s）⇒ 与「忙锁 → 503」的既有契约一致。
  · **fd 不许泄漏**：注册表是 `weakref.WeakSet[_ConnBox]`（`sqlite3.Connection` 本身
    不支持 weakref，所以包一层纯 Python 的 `_ConnBox`）。线程退出 ⇒ per-thread dict 被
    释放 ⇒ `_ConnBox.__del__` 关闭连接并自动从 WeakSet 摘除；`Store.close()` 兜住
    "线程还活着"的那些。**注册表绝不能是强引用容器**（否则 `__del__` 永不触发）。
  · **blob 仍是单进程文件**：`blob*.json` 的「读-比-写」由进程级 `_blob_lock` 保护
    （SQL 的并发靠 SQLite，不靠这把锁）。
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import sqlite3
import threading
import time
import uuid
import weakref
from pathlib import Path

from contracts.answer_types import Verdict

__all__ = ["ConflictError", "SchemaError", "Store", "SCHEMA_VERSION"]

#: 2 = 加 `agent_notes` 表（ADR-017）；3 = 加 `agent_difficulty` 表（ADR-018）；
#: 4 = 加 `question_provenance` 旁表（ADR-019，语料题出处/题号来源/验证状态）；
#: 5 = **加列**：`attempts.user_id` / `agent_notes.user_id`（多用户数据隔离第一步）；
#: 6 = 加 `agent_creds` 表（**每人一把 agent 凭据**：服务间请求按凭据解出是"谁"）。
#: 7 = 加 `question_reports` 表（**报错回流队列**：做题时一键报坏题，ADR-022）。
#: 8 = 加 `daily_plan` 表（**agent 排的当天题单**：写入即替换，ADR-027）。
#: **迁移现状（2026-10-14 更正，原话是"没有真正的步进迁移"，已过时）**：
#: v5/v6/v7 起 `_MIGRATIONS` **就是**步进迁移的落点（含 `ALTER TABLE … ADD COLUMN`）。
#: 两条纪律（缺陷-08 的教训）：
#: ① 迁移语句**必须幂等**——`_SCHEMA` 永远是最新形状，会在老库上把新列直接建出来，
#:    于是 `ALTER … ADD COLUMN` 会撞"duplicate column"⇒ 用 `_apply_migration()` 先查 `PRAGMA table_info`；
#: ② 加列那天要**同批**改 `_SCHEMA` + `_MIGRATIONS[N]` + `SCHEMA_VERSION`，并用历史形状的夹具库验证（见 tests/test_store.py）。
SCHEMA_VERSION = 9

#: **步进迁移**：加列/改类型只能写在这里（`CREATE TABLE IF NOT EXISTS` 只能加表）。
#: 键 = 目标版本；值 = 按序执行的 SQL；只在「库里记的版本 < 目标版本」时执行，
#: **成功后才前推版本号** ⇒ 失败不会留下"版本说迁移了、结构其实没动"的假象。
_MIGRATIONS: dict[int, list[str]] = {
    9: [
        # 结构归属（2026-12-14）：语料题从出生起就没有章/节/题型 —— segment_hybrid 从没算过
        # 章节栈，而 provenance 也没有列可放。这一版把 5 个结构列加到旁表（不加到 questions）。
        "ALTER TABLE question_provenance ADD COLUMN chapter TEXT",
        "ALTER TABLE question_provenance ADD COLUMN section TEXT",
        "ALTER TABLE question_provenance ADD COLUMN topic TEXT",
        "ALTER TABLE question_provenance ADD COLUMN number_label TEXT",
        "ALTER TABLE question_provenance ADD COLUMN answer_source TEXT",
    ],
    7: [
        # 报错回流队列（ADR-022）：**旁表**，不给 questions 加列（ADR-019 的同一条纪律）
        """CREATE TABLE IF NOT EXISTS question_reports (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            qid        TEXT    NOT NULL,
            user_id    TEXT    NOT NULL DEFAULT 'owner',
            kind       TEXT    NOT NULL,
            note       TEXT,
            status     TEXT    NOT NULL DEFAULT 'open',
            created_at REAL    NOT NULL
        )""",
        "CREATE INDEX IF NOT EXISTS idx_question_reports_status ON question_reports(status, id)",
    ],
    6: [
        # 每人一把 agent 凭据（多用户隔离的最后一个缺口）：**只存 sha256**，原文只在下发时出现一次
        """CREATE TABLE IF NOT EXISTS agent_creds (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id    TEXT    NOT NULL,
            cred_hash  TEXT    NOT NULL UNIQUE,
            label      TEXT,
            created_at REAL    NOT NULL,
            revoked_at REAL
        )""",
        "CREATE INDEX IF NOT EXISTS idx_agent_creds_user ON agent_creds(user_id, id)",
    ],
    5: [
        "ALTER TABLE attempts    ADD COLUMN user_id TEXT NOT NULL DEFAULT 'owner'",
        "ALTER TABLE agent_notes ADD COLUMN user_id TEXT NOT NULL DEFAULT 'owner'",
        "CREATE INDEX IF NOT EXISTS idx_attempts_user ON attempts(user_id, id)",
        "CREATE INDEX IF NOT EXISTS idx_agent_notes_user ON agent_notes(user_id, kind)",
    ],
}

#: §3.5 的合并规则（真值副本在 contracts/blob_merge.md；两处不一致以那份为准）
#: 复盘里属于**个人**的类型（只有本人看得到）；其余（如 `practiceable` 准入判定）是**题的属性**、全实例共享。
PERSONAL_NOTE_KINDS = ("grade", "review")

MERGE_RULES = {
    "cards": "newer_wins",
    "daily": "newer_wins",
    "checkins": "newer_wins",
    "game": "newer_wins",
    "notes": "newer_wins",
    "cardDeck": "newer_wins",
    "customQ": "newer_wins",
    "kp_state": "newer_wins",
    "classrooms": "newer_wins",
    "chats": "newer_wins",
    "settings": "server_authoritative",
    "attempts": "retired",          # ADR-007：已退役出 blob
}
DEFAULT_RULE = "newer_wins"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS questions (
    id             TEXT PRIMARY KEY,
    bundle_version INTEGER,
    kid            TEXT,
    type           TEXT,
    answer_type    TEXT NOT NULL,
    stem           TEXT,
    options        TEXT,
    answer         TEXT NOT NULL,
    analysis       TEXT,
    difficulty     INTEGER,
    gen_params     TEXT,
    source         TEXT
);
CREATE TABLE IF NOT EXISTS kp (
    id      TEXT PRIMARY KEY,
    title   TEXT,
    chapter TEXT,
    subject TEXT,
    exam    TEXT,
    related TEXT
);
CREATE TABLE IF NOT EXISTS attempts (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    ts      REAL    NOT NULL,
    qid     TEXT    NOT NULL,
    kid     TEXT,
    verdict TEXT    NOT NULL,
    correct INTEGER,
    user_ms INTEGER,
    device  TEXT,
    user_id TEXT    NOT NULL DEFAULT 'owner'
);
CREATE TABLE IF NOT EXISTS agent_notes (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    qid        TEXT    NOT NULL,
    attempt_id INTEGER,
    kind       TEXT    NOT NULL,
    summary    TEXT    NOT NULL,
    reason     TEXT,
    author     TEXT    NOT NULL,
    src        TEXT    NOT NULL,
    ts         REAL    NOT NULL,
    user_id    TEXT    NOT NULL DEFAULT 'owner'
);
CREATE INDEX IF NOT EXISTS idx_agent_notes_qid ON agent_notes(qid, id);
CREATE TABLE IF NOT EXISTS agent_difficulty (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    qid        TEXT    NOT NULL,
    difficulty INTEGER NOT NULL,
    reason     TEXT,
    author     TEXT    NOT NULL,
    src        TEXT    NOT NULL,
    ts         REAL    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_agent_difficulty_qid ON agent_difficulty(qid, id);
CREATE TABLE IF NOT EXISTS question_provenance (
    qid               TEXT PRIMARY KEY,
    bank              TEXT    NOT NULL,
    book_title        TEXT,
    page_idx          INTEGER,
    bbox              TEXT,
    blocks            TEXT,
    number_source     TEXT    NOT NULL,
    number_evidence   TEXT,
    verify            TEXT    NOT NULL,
    chapter           TEXT,                -- 第N章（来自 middle_json 的 doc_title），v9
    section           TEXT,                -- §N（同上），v9
    topic             TEXT,                -- 题型N（paragraph_title），v9
    number_label      TEXT,                -- 书上题号原文（【N.M】），v9
    answer_source     TEXT,                -- 答案是怎么来的（book_analysis / …），v9
    segment_schema    INTEGER NOT NULL,
    whitelist_version TEXT,
    created_at        REAL    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_question_provenance_verify ON question_provenance(verify);
CREATE TABLE IF NOT EXISTS agent_creds (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id    TEXT    NOT NULL,
    cred_hash  TEXT    NOT NULL UNIQUE,
    label      TEXT,
    created_at REAL    NOT NULL,
    revoked_at REAL
);
CREATE INDEX IF NOT EXISTS idx_agent_creds_user ON agent_creds(user_id, id);
CREATE TABLE IF NOT EXISTS question_reports (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    qid        TEXT    NOT NULL,
    user_id    TEXT    NOT NULL DEFAULT 'owner',
    kind       TEXT    NOT NULL,
    note       TEXT,
    status     TEXT    NOT NULL DEFAULT 'open',
    created_at REAL    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_question_reports_status ON question_reports(status, id);
CREATE TABLE IF NOT EXISTS daily_plan (
    user_id   TEXT    NOT NULL,
    day       TEXT    NOT NULL,
    revision  INTEGER NOT NULL,
    rationale TEXT,
    src       TEXT,
    ts        REAL    NOT NULL,
    items     TEXT    NOT NULL,   -- JSON: [{"qid": …, "reason": …}, …]；`[]` = 已清空（但 revision 继续涨）
    PRIMARY KEY (user_id, day)
);
"""
#: ⚠️ 这两条**曾经只在 `_MIGRATIONS[5]` 里**（2026-12-17 片 2 实测发现）：新建库直接写
#: `schema_version=9`、根本不走迁移 ⇒ fresh 库**从来没有**这两个索引，而老库有 ⇒
#: 「新建库」与「迁移库」两种形状分叉（按人过滤的查询在新库上退化成全表扫）。
#:
#: **不能**直接塞进 `_SCHEMA`：真·v1 老库的 `attempts` 还没有 `user_id` 列，而
#: `executescript(_SCHEMA)` 跑在迁移之前 ⇒ 立刻 `no such column: user_id`（实测，276 条
#: 单测里 `test_true_v1_db_gets_columns_and_tables` 当场红）。所以放在**迁移之后**单独补
#: （见 `ensure_schema` 的第 ②.5 步），两边都幂等。
_ENSURE_INDEXES = (
    "CREATE INDEX IF NOT EXISTS idx_attempts_user ON attempts(user_id, id)",
    "CREATE INDEX IF NOT EXISTS idx_agent_notes_user ON agent_notes(user_id, kind)",
    # ADR-068：题库浏览的 SQL 下推（`qbank_browse`）靠这三条走索引。
    # 缺 `idx_attempts_user_qid` 时按人聚合要扫全部作答；缺 `idx_questions_kid`
    # 时 JOIN kp 是 6120×68 的交叉扫描。
    "CREATE INDEX IF NOT EXISTS idx_attempts_user_qid ON attempts(user_id, qid)",
    "CREATE INDEX IF NOT EXISTS idx_questions_kid ON questions(kid)",
    "CREATE INDEX IF NOT EXISTS idx_agent_notes_qid_user ON agent_notes(qid, user_id, kind)",
)



#: ⚠️ 形态覆盖要**宽于**它要防的风险（复核报告 缺陷-08 的缝）：
#: `ADD COLUMN` 与 `ADD`（省词）、带引号的表名/列名都要命中 ——
#: 否则将来有人换个拼法，`ALTER` 就会在半新库上抛 `duplicate column name`，
#: 而**那是同一个启动崩溃**。`RENAME/DROP COLUMN` 不在覆盖内：它们本身就不幂等，
#: 真要写必须自己保证（本助手只覆盖"加列"这类最常见的迁移）。
_ADD_COLUMN_RE = re.compile(
    r"""^\s*ALTER\s+TABLE\s+["'`]?(\w+)["'`]?\s+ADD\s+(?:COLUMN\s+)?["'`]?(\w+)""",
    re.IGNORECASE,
)


def _apply_migration(conn: sqlite3.Connection, stmt: str) -> None:
    """幂等执行一条迁移语句（ADR-031）。

    `ALTER TABLE x ADD COLUMN c …` 在列**已存在**时跳过：`_SCHEMA` 永远是最新形状
    （`CREATE TABLE IF NOT EXISTS` 会把新列**直接建出来**），而 `_MIGRATIONS[N]` 的 ALTER
    假设"表一定是老形状" ⇒ 两条源在**半新库**（表已新、版本号还老）上打架，
    实测直接 `duplicate column name: user_id` —— **老库/恢复的备份直接起不来**。
    其它语句（`CREATE TABLE/INDEX IF NOT EXISTS`）本来就幂等，原样执行。
    """
    m = _ADD_COLUMN_RE.match(stmt)
    if m:
        table, column = m.group(1), m.group(2)
        cols = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
        if column in cols:
            return                      # 已经是新形状 ⇒ 跳过（迁移必须幂等）
    conn.execute(stmt)

class ConflictError(Exception):
    """版本不匹配（§3.5）：携带服务端最新 blob，供客户端重放。"""

    def __init__(self, latest: dict) -> None:
        self.latest = latest
        super().__init__(f"base_version 不匹配，服务端最新 server_version={latest['server_version']}")


class SchemaError(RuntimeError):
    """启动期 **fail-closed** 的库结构自检失败（表/列/索引缺失，或版本倒挂）。

    为什么必须是独立异常类型、且**拒绝启动**：`sqlite3` 对缺表/缺列只会在**第一次用到那张表
    时**才抛 `OperationalError: no such table`，而那时服务已经"起来了"—— 表现是某个端点
    500、其它端点正常，运维看到 `systemctl active` 会往错方向查。这里把"半活状态"变成
    "起不来 + 一句说清缺什么"。
    """


#: `user` 的**唯一合法形状**（多用户文件名的第一道闸）。
#: 依据：`deploy/authelia/add-user.sh` 只放行 `^[A-Za-z0-9_-]{2,32}$`；这里放宽到
#: 字母/数字/下划线/点/连字符、首字符不能是点、上限 64 —— 足够覆盖 Authelia 用户名与
#: 既有测试里的 `alice` / `bob` / `u` / `zhu` / `owner`，同时挡死 `..`、`/`、`\`、NUL。
_USER_RE = re.compile(r"\A[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}\Z")

#: 期望的库形状（**表 → 全列**）。自检按这份清单逐项核 `PRAGMA table_info`；
#: 加列/加表那天必须**同批**改这里（`tests/test_store.py` 有一条断言"这份清单 == 全新库真实形状"，
#: 所以漏改会当场红，不会漂）。
_REQUIRED_SCHEMA: dict[str, tuple[str, ...]] = {
    "meta": ("key", "value"),
    "questions": ("id", "bundle_version", "kid", "type", "answer_type", "stem", "options",
                  "answer", "analysis", "difficulty", "gen_params", "source"),
    "kp": ("id", "title", "chapter", "subject", "exam", "related"),
    "attempts": ("id", "ts", "qid", "kid", "verdict", "correct", "user_ms", "device", "user_id"),
    "agent_notes": ("id", "qid", "attempt_id", "kind", "summary", "reason", "author", "src",
                    "ts", "user_id"),
    "agent_difficulty": ("id", "qid", "difficulty", "reason", "author", "src", "ts"),
    "question_provenance": ("qid", "bank", "book_title", "page_idx", "bbox", "blocks",
                            "number_source", "number_evidence", "verify", "chapter", "section",
                            "topic", "number_label", "answer_source", "segment_schema",
                            "whitelist_version", "created_at"),
    "agent_creds": ("id", "user_id", "cred_hash", "label", "created_at", "revoked_at"),
    "question_reports": ("id", "qid", "user_id", "kind", "note", "status", "created_at"),
    "daily_plan": ("user_id", "day", "revision", "rationale", "src", "ts", "items"),
}

#: 期望的索引（按人过滤 / 按题聚合的读路径依赖它们；缺了不报错但会全表扫）。
_REQUIRED_INDEXES: tuple[str, ...] = (
    "idx_attempts_user", "idx_agent_notes_user", "idx_agent_notes_qid",
    "idx_agent_difficulty_qid", "idx_agent_creds_user", "idx_question_reports_status",
    "idx_question_provenance_verify",
    # ADR-068：题库浏览 SQL 下推的读路径依赖这三条（缺了不报错，但会退化成全表扫）
    "idx_attempts_user_qid", "idx_questions_kid", "idx_agent_notes_qid_user",
)


def _updated_at(section) -> float:
    """取分段的 updated_at（缺失/非法一律当 0，即最旧）。"""
    if isinstance(section, dict):
        v = section.get("updated_at")
        if isinstance(v, (int, float)):
            return float(v)
        if isinstance(v, str):
            try:
                return float(v)
            except ValueError:
                return 0.0
    return 0.0


class _ConnBox:
    """一条线程专属连接的**所有权盒子**（生存期 = 创建它的线程）。

    为什么要有它：`sqlite3.Connection` **不支持 weakref**（实测 `TypeError`），所以没法直接把
    连接放进 `WeakSet`；而如果注册表用 `list`/`set` **强引用**连接，线程退出后连接仍被注册表
    攥着 ⇒ `__del__` 永不触发 ⇒ 每个退出线程漏一个 fd（ThreadingHTTPServer 下线程数无上限）。

    ⇒ 包一层纯 Python 对象：`threading.local` 持强引用，注册表持 **weakref**。
    线程退出时 CPython 释放 per-thread dict（实测 `__del__` 当场触发）⇒ 连接关闭 + 自动摘除。
    """

    __slots__ = ("conn", "_closed", "__weakref__")   # `__weakref__` 必须显式列出：有 __slots__ 的类默认不可弱引用

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn
        self._closed = False

    def close(self) -> None:
        """幂等关闭（`__del__` 与 `Store.close()` 会撞车，谁先到都行）。"""
        if self._closed:
            return
        self._closed = True
        try:
            self.conn.close()
        except sqlite3.Error:
            pass

    def __del__(self) -> None:
        self.close()


class Store:
    """一个数据目录 = 一份状态（部署态 `/var/lib/math-drill`，开发态随便指）。"""

    def __init__(self, data_dir: str | os.PathLike, *, db_name: str = "math-drill.db",
                 blob_name: str = "blob.json") -> None:
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.data_dir / db_name
        self.blob_path = self.data_dir / blob_name
        # 线程局部：每线程一条连接（见模块文档的「并发模型」）
        self._local = threading.local()
        # 注册表**必须**是弱引用容器 —— 强引用会让 _ConnBox.__del__ 永不触发（fd 泄漏）
        self._boxes: "weakref.WeakSet[_ConnBox]" = weakref.WeakSet()
        self._boxes_lock = threading.Lock()
        # blob 的读-比-写（文件，不是 SQL）由这把进程级锁保护
        self._blob_lock = threading.RLock()
        self._closed = False
        self.ensure_schema()

    # ------------------------------------------------------------ 连接
    @property
    def conn(self) -> sqlite3.Connection:
        """**当前线程**的连接（`tests/` 与 `scripts/` 的兼容访问器；运行时域不许用，见护栏）。"""
        return self._conn()

    def _conn(self) -> sqlite3.Connection:
        if self._closed:
            raise RuntimeError("Store 已关闭")
        box = getattr(self._local, "box", None)
        if box is None:
            box = _ConnBox(self._open_conn())
            self._local.box = box
            with self._boxes_lock:
                self._boxes.add(box)          # 加进去的是弱引用，不延长寿命
        return box.conn

    def _open_conn(self) -> sqlite3.Connection:
        """开一条新连接并设齐 PRAGMA。

        ⚠️ **PRAGMA 顺序有讲究**：先 `busy_timeout` 再动 `journal_mode`。反过来则是
        "还没等到锁就抛 locked" —— 并发起服/首次建库时会直接启动失败。
        `journal_mode=WAL` 是**库级持久设置**，只在第一条连接上设一次（每次新连接重设要抢 exclusive）。
        """
        conn = sqlite3.connect(
            self.db_path,
            timeout=5.0,             # 忙等预算：5s 后抛 "database is locked" ⇒ bridge 映射 503（可重试）
            isolation_level=None,    # autocommit：写事务由 _write_tx() 显式 BEGIN IMMEDIATE
            check_same_thread=False,  # 只为让 Store.close() 能从别的线程回收（D1 拍板口径）
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000")
        if not getattr(self, "_wal_ready", False):
            conn.execute("PRAGMA journal_mode=WAL")
            self._wal_ready = True
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA temp_store=MEMORY")
        return conn

    # ------------------------------------------------------------ 写事务（ADR-030）
    @contextlib.contextmanager
    def _write_tx(self):
        """**写事务**：多语句写要么整体成功、要么整体回滚（ADR-030，缺陷-04 的回归）。

        为什么必须有这层：一条语句失败后事务还开着，半成品会被**后来某个无关的 commit
        一起发布**（实测事故：某用户的凭据被全部吊销、新凭据却没入库）。

        为什么是 `BEGIN IMMEDIATE`：autocommit 下 sqlite3 的隐式事务是 `DEFERRED` ——
        "先读后写"会把读事务升级成写事务，撞上别的写者直接抛 `SQLITE_BUSY_SNAPSHOT`，
        **busy_timeout 对快照冲突不生效**（立刻失败，不是等 5 秒）。显式 IMMEDIATE
        一次性拿写锁，等待走 busy_timeout ⇒「忙 → 503」的既有契约继续成立。

        重入：同线程嵌套只计数，只有最外层 BEGIN/COMMIT —— 本文件今天没有嵌套调用点，
        这条规矩是给将来的人看的（嵌套不提供 SAVEPOINT 语义，别指望内层单独回滚）。
        """
        conn = self._conn()
        depth = getattr(self._local, "tx_depth", 0)
        if depth == 0:
            conn.execute("BEGIN IMMEDIATE")
        self._local.tx_depth = depth + 1
        try:
            yield conn
        except BaseException:
            self._local.tx_depth = depth
            if depth == 0:
                conn.execute("ROLLBACK")
            raise
        else:
            self._local.tx_depth = depth
            if depth == 0:
                conn.execute("COMMIT")

    # ------------------------------------------------------------ 建表
    def ensure_schema(self) -> int:
        """建表 + 迁移 + **fail-closed 结构自检**（本文件的独占职责；模块不得建表）。

        三段（顺序不能换）：
          ① `executescript(_SCHEMA)` —— **必须在事务外**：`executescript` 会隐式 COMMIT
             当前事务（实测：`BEGIN IMMEDIATE` → INSERT → executescript 之后
             `in_transaction` 变回 False），放在 `_write_tx` 里等于把事务撕开。
          ② 版本前推 + 步进迁移（`_write_tx` 内，幂等）。
          ③ 结构自检：缺表/缺列/缺索引/版本倒挂 ⇒ 抛 `SchemaError`（拒绝半活状态）。
        崩溃在 ①与②之间：结构已齐、版本号还老 ⇒ 下次启动重跑迁移（幂等），不落半活态。
        """
        conn = self._conn()
        pre_tables = {r["name"] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        pre_row = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone() \
            if "meta" in pre_tables else None
        pre_version = int(pre_row["value"]) if pre_row else 0
        # **丢表检测**：库**已经是最新版本**、却少了必需的表 ⇒ 数据掉了，不许静默重建一张空表。
        # 为什么只在"已是最新版本"时判定：本仓的迁移模型是「`_SCHEMA` 幂等补齐」，
        # 老版本库（v1/v8 之类）本来就缺后加的表，靠迁移建出来是**正常路径**；
        # 而"记着 v9 却少表"没有第二种解释 —— 那是数据没了，静默重建只会把它藏起来。
        lost = [t for t in _REQUIRED_SCHEMA if pre_version >= SCHEMA_VERSION and t not in pre_tables]
        if lost:
            raise SchemaError(
                f"库记着 schema_version={pre_version}，但这些早该存在的表不见了：{lost}"
                f"（数据库 {self.db_path}）。看起来是数据丢失 —— 拒绝启动；"
                f"要重建请先备份并显式删掉库文件。")
        conn.executescript(_SCHEMA)                       # ① 事务外（会隐式 COMMIT）
        with self._write_tx():                            # ② 迁移（幂等）
            row = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
            if row is None:
                conn.execute("INSERT INTO meta(key, value) VALUES('schema_version', ?)",
                             (str(SCHEMA_VERSION),))
            else:
                have = int(row["value"])
                if have < SCHEMA_VERSION:
                    for ver in range(have + 1, SCHEMA_VERSION + 1):
                        for stmt in _MIGRATIONS.get(ver, []):
                            _apply_migration(conn, stmt)
                    conn.execute("UPDATE meta SET value = ? WHERE key='schema_version'",
                                 (str(SCHEMA_VERSION),))
            # ②.5 补齐"只在迁移里出现过"的索引（新建库不走迁移，会漏 —— 见 _ENSURE_INDEXES）
            for stmt in _ENSURE_INDEXES:
                conn.execute(stmt)
        self._assert_schema_complete()                    # ③ fail-closed
        return self.schema_version

    def _assert_schema_complete(self) -> None:
        """启动期结构自检：表/列/索引齐不齐、版本有没有倒挂。**不齐就拒启**。"""
        conn = self._conn()
        row = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
        have = int(row["value"]) if row else 0
        if have > SCHEMA_VERSION:
            raise SchemaError(
                f"库结构版本倒挂：库里记着 {have}，代码只认到 {SCHEMA_VERSION}"
                f"（库比代码新 —— 多半是用旧版代码打开了新版库）。拒绝启动。")
        tables = {r["name"] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        missing = [t for t in _REQUIRED_SCHEMA if t not in tables]
        if missing:
            raise SchemaError(
                f"库缺表 {missing}（数据库 {self.db_path}，schema_version={have}）。"
                f"拒绝启动：缺表的库会让对应端点 500、其它端点正常，运维会往错方向查。")
        bad: list[str] = []
        for table, cols in _REQUIRED_SCHEMA.items():
            have_cols = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
            lost = [c for c in cols if c not in have_cols]
            if lost:
                bad.append(f"{table} 缺列 {lost}")
        indexes = {r["name"] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index'")}
        lost_idx = [i for i in _REQUIRED_INDEXES if i not in indexes]
        if lost_idx:
            bad.append(f"缺索引 {lost_idx}")
        if bad:
            raise SchemaError(
                "库结构不完整（数据库 " + str(self.db_path) + f"，schema_version={have}）："
                + "；".join(bad) + "。拒绝启动。")

    @property
    def schema_version(self) -> int:
        row = self.conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
        return int(row["value"]) if row else 0

    # ------------------------------------------------------------ blob
    def _blob_path_of(self, user: str) -> Path:
        """每个用户一个 blob 文件；**owner 沿用历史路径 `blob.json`**（老数据零迁移）。

        `user` 来自 HTTP 头（`Remote-User`）⇒ 它是**不可信输入落到路径上**的唯一一处。
        三道闸（全部 fail-closed，非法抛 `ValueError`，由 bridge 映射成 400）：
          ① 形状白名单（`_USER_RE`）：挡死 `..` / `/` / `\\` / NUL / 前导点 / 空 / 超长；
          ② 拼出来的路径 `resolve()` 后必须仍在 `data_dir` 之内（挡"data_dir 里预置一条
             指向站外的软链 `blob-alice.json`"这类攻击 —— 形状合法也救不了它）；
          ③ 非法输入一律**不静默降级**成 owner（降级 = 用户 A 读到用户 B 的 blob）。
        """
        if user in ("", "owner", None):
            path = self.blob_path
        else:
            if not isinstance(user, str) or not _USER_RE.match(user):
                raise ValueError(f"非法的 user（不允许作为 blob 文件名）：{user!r}")
            path = self.data_dir / f"blob-{user}.json"
        if not path.resolve().is_relative_to(self.data_dir.resolve()):
            raise ValueError(f"非法的 user（解析后越出 data_dir）：{user!r}")
        return path

    def get_blob(self, user: str = "owner") -> dict:
        """返回**该用户**持有的完整 blob（含 server_version）。"""
        path = self._blob_path_of(user)
        with self._blob_lock:
            if not path.exists():
                return {"server_version": 0, "data": {}}
            with open(path, encoding="utf-8") as f:
                blob = json.load(f)
            blob.setdefault("server_version", 0)
            blob.setdefault("data", {})
            return blob

    def _write_blob(self, blob: dict, user: str = "owner") -> None:
        """原子替换 + fsync（断电不产生半个文件）。**按用户落到各自的文件**。"""
        path = self._blob_path_of(user)
        with self._blob_lock:
            # ⚠️ 临时名**必须唯一**（复核报告 缺陷-14）：两个写者（服务 + 运维脚本 / 两个实例）
            # 用同一个 `blob.json.tmp` 时，先 `os.replace` 的那个会把文件移走，
            # 后一个就抛 `FileNotFoundError` ⇒ 写丢 + 连接被掐断。带 pid + 随机后缀即可。
            tmp = path.with_name(f"{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(blob, f, ensure_ascii=False, sort_keys=True)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
            dir_fd = os.open(self.data_dir, os.O_DIRECTORY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)

    def put_blob(self, base_version: int, incoming: dict, user: str = "owner") -> dict:
        """客户端整块 PUT。成功返回新 blob；版本不匹配抛 ConflictError（带最新 blob）。

        ⚠️ **读-比-写必须在同一把锁里**（ADR-028）：`get_blob` / `_write_blob` 各自持锁，
        但它们之间那段（比 `base_version` → 合并 → 递增 → 写）曾经**不在临界区** ⇒
        两个并发 PUT 都通过版本检查、后写的整份覆盖先写的，而 CAS（409）**永远不会触发**。
        正确形状照 `put_daily_plan()`（它从一开始就是这么写的）。锁是 RLock ⇒ 这里可安全重入。
        """
        if not isinstance(incoming, dict):
            raise ValueError("incoming 必须是 dict")
        with self._blob_lock:
            current = self.get_blob(user)
            if int(base_version) != int(current["server_version"]):
                raise ConflictError(current)

            merged = dict(current["data"])
            report: dict[str, list[str]] = {"unstamped": [], "stale": []}
            for key, value in incoming.items():
                rule = MERGE_RULES.get(key, DEFAULT_RULE)
                if rule == "retired":
                    continue                     # attempts 永不进 blob（ADR-007）
                if rule == "server_authoritative":
                    continue                     # settings：服务端是真相源，客户端整块 PUT 不动它
                if rule == "newer_wins" and key in merged:
                    a, b = _updated_at(value), _updated_at(merged[key])
                    if a <= b:
                        if a == 0.0 and b == 0.0:
                            # **双方都没时间戳** ⇒ 没有任何排序信息可用。旧行为是"丢弃写入方"，
                            # 实测把浏览器侧的进度**冻结了 26 天**（`daily.date` 停在 09-17、
                            # 56 个版本里 0 个段带时间戳）且全程静默；现在按 last-write-wins 收下，
                            # 并把这件事记进响应，让下次有人漏盖时间戳时**看得见**（ADR-028）。
                            merged[key] = value
                            report["unstamped"].append(key)
                            continue
                        report["stale"].append(key)
                        continue
                merged[key] = value

            blob = {"server_version": int(current["server_version"]) + 1, "data": merged}
            if report["unstamped"] or report["stale"]:
                blob["merge_report"] = report       # 只在真发生事时出现（常见路径的形状不变）
            self._write_blob(blob, user)
            return blob

    def put_settings(self, base_version: int, settings: dict, user: str = "owner") -> dict:
        """§3.5：客户端改设置 = **显式 PUT 特殊段**（避免两设备互踩）。"""
        if not isinstance(settings, dict):
            raise ValueError("settings 必须是 dict")
        with self._blob_lock:                   # ADR-028：读-比-写同锁（同 put_blob）
            current = self.get_blob(user)       # ← 必须是**该用户**的 blob（否则版本比 owner 的）
            if int(base_version) != int(current["server_version"]):
                raise ConflictError(current)
            merged = dict(current["data"])
            merged["settings"] = settings
            blob = {"server_version": int(current["server_version"]) + 1, "data": merged}
            self._write_blob(blob, user)
            return blob

    # ------------------------------------------------------------ attempts（I5）
    _VERDICT_TO_CORRECT = {
        Verdict.SERVER_TRUE.value: 1,
        Verdict.SERVER_FALSE.value: 0,
        Verdict.UNDECIDABLE.value: None,
    }

    def record_attempt(self, *, qid: str, kid: str | None, result: dict,
                       user_ms: int | None = None, device: str | None = None,
                       user: str = "owner") -> int:
        """写入一条 attempt。**只接受 core.judge 的输出结构**（I5）。

        `result` 必须带 `verdict`；`correct` 由本方法按判决推导，客户端无法直接提交——
        传 `correct` 而不传 `verdict` 会直接报错（不是"忽略"）。
        """
        if not isinstance(result, dict) or "verdict" not in result:
            raise ValueError("attempt 必须来自 core.judge 的判决（缺 verdict 字段）")
        verdict = result["verdict"]
        allowed = {v.value for v in Verdict}
        if verdict not in allowed:
            raise ValueError(f"未知 verdict: {verdict!r}")
        if verdict == Verdict.SELF_REPORTED.value:
            # **允许 `correct=None`**（"延缓自评"）：symbolic 这类题 MVP 判不了，落 NULL 表示
            # "待自评"，而不是抛异常把整条作答链掐断（复核报告 缺陷-10：调用点不在 try 内 ⇒ 断连）。
            reported = result.get("correct")
            correct = None if reported is None else (1 if reported else 0)
        else:
            correct = self._VERDICT_TO_CORRECT[verdict]

        with self._write_tx():
            cur = self.conn.execute(
                "INSERT INTO attempts(ts, qid, kid, verdict, correct, user_ms, device, user_id) "
                "VALUES(?,?,?,?,?,?,?,?)",
                (time.time(), qid, kid, verdict, correct, user_ms, device, user or "owner"),
            )
            return int(cur.lastrowid)

    def list_attempts(self, *, qid: str | None = None, user: str | None = None) -> list[dict]:
        """`user` 给了就只回该用户的记录（**多用户隔离**）；不给 = 全量（离线工具/迁移用）。"""
        sql = "SELECT * FROM attempts"
        where, args = [], []
        if qid:
            where.append("qid = ?"); args.append(qid)
        if user:
            where.append("user_id = ?"); args.append(user)
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY id"
        return [dict(r) for r in self.conn.execute(sql, tuple(args)).fetchall()]

    def list_attempt_stats(self, *, user: str | None = None) -> list[dict]:
        """按题聚合的只读视图：`[{qid, n, correct, wrong, pending, first_ts, last_ts}, …]`。

        为什么在 SQL 里聚合：题库视图要回答"这题做了没有 / 对几次错几次"，
        而 `list_attempts()` 会把**全部**行搬进内存——题量上去后这是 O(全部历史)。

        ⚠️ **`correct` 有三种取值**：`1` 对 · `0` 错 · `NULL` **待自评**（判不了的类型，ADR-030）。
        所以"错几次"必须**显式数 `correct = 0`**，不能用 `n - correct` ——
        后者会把 NULL 归进"错"（复核报告 缺陷-10 的缝：同一道题 qbank 列表说"做错"、详情说"待自评"）。
        """
        rows = self.conn.execute(
            "SELECT qid, COUNT(*) AS n,"
            " SUM(CASE WHEN correct = 1 THEN 1 ELSE 0 END) AS correct,"
            " SUM(CASE WHEN correct = 0 THEN 1 ELSE 0 END) AS wrong,"
            " SUM(CASE WHEN correct IS NULL THEN 1 ELSE 0 END) AS pending,"
            " MIN(ts) AS first_ts, MAX(ts) AS last_ts FROM attempts"
            + (" WHERE user_id = ?" if user else "") + " GROUP BY qid",
            ((user,) if user else ()),
        ).fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------ agent 复盘（ADR-017）
    def record_note(self, *, qid: str, kind: str, summary: str, reason: str | None = None,
                    author: str = "agent", src: str = "offline", attempt_id: int | None = None,
                    ts: float | None = None, user: str = "owner") -> int:
        """写入一条 agent 复盘。**唯一调用方是 `modules/coach` 的 `note` rpc**（`/m/coach/note`，ADR-023）。

        ⚠️ 这句曾经写的是"没有任何 HTTP 端点调它（写权仍关闭）" —— 那是 ADR-017 当时的状态，
        **2026-10-08 已由 ADR-023 开放**（`kind ∈ {grade, review}`、按人过滤、篇幅上限、归属校验）。
        若将来再给别的调用方开写权，必须先按
        ADR-015 代价 5 重开 ADR-002（blob 双写者），本方法是那一步的落点。
        """
        if not qid or not summary:
            raise ValueError("agent_notes 至少要 qid 与 summary")
        with self._write_tx():
            cur = self.conn.execute(
                "INSERT INTO agent_notes(qid, attempt_id, kind, summary, reason, author, src, ts, user_id) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (qid, attempt_id, kind, summary, reason, author, src,
                 time.time() if ts is None else ts, user or "owner"),
            )
            return int(cur.lastrowid)

    def list_notes(self, *, qid: str | None = None, user: str | None = None) -> list[dict]:
        """agent 复盘（按 id 升序；一次给全或按题过滤）。

        `user` 给了 ⇒ **按人过滤**：**个人类**复盘（`PERSONAL_NOTE_KINDS`，如 agent 给你的评分/评语）
        只看自己的；**题类**（如 `practiceable` 的准入判定）全实例共享可见 —— 与 ADR-019/020 的口径一致：
        准入是**题的属性**，评语是**人的账**。
        """
        sql = ("SELECT id, qid, attempt_id, kind, summary, reason, author, src, ts, user_id "
               "FROM agent_notes")
        where: list[str] = []
        args: list = []
        if qid:
            where.append("qid = ?"); args.append(qid)
        if user:
            marks = ",".join("?" * len(PERSONAL_NOTE_KINDS))
            where.append(f"(user_id = ? OR kind NOT IN ({marks}))")
            args.append(user); args.extend(PERSONAL_NOTE_KINDS)
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY id"
        return [dict(r) for r in self.conn.execute(sql, tuple(args)).fetchall()]

    def note_count(self) -> int:
        return int(self.conn.execute("SELECT COUNT(*) AS c FROM agent_notes").fetchone()["c"])

    # ------------------------------------------------------------ 每人一把 agent 凭据（多用户隔离）
    def record_report(self, *, qid: str, kind: str, note: str | None = None,
                      user: str = "owner") -> int:
        """把一条"这题有问题"的记录入队（ADR-022）。**旁表**，不动 `questions`（ADR-019 同纪律）。"""
        with self._write_tx():
            cur = self.conn.execute(
                "INSERT INTO question_reports(qid, user_id, kind, note, status, created_at)"
                " VALUES(?,?,?,?,'open',?)",
                (qid, user or "owner", kind, note, time.time()),
            )
            return int(cur.lastrowid)

    def list_reports(self, *, status: str = "open", limit: int = 200) -> list[dict]:
        """修复队列（默认只看未处理的），按入队顺序。"""
        rows = self.conn.execute(
            "SELECT id, qid, user_id, kind, note, status, created_at FROM question_reports"
            " WHERE status = ? ORDER BY id LIMIT ?",
            (status, max(1, int(limit))),
        ).fetchall()
        return [dict(r) for r in rows]

    def set_agent_cred(self, *, user: str, raw: str, label: str | None = None) -> None:
        """给某用户登记一把 agent 凭据（**只存 sha256**）。

        重登即轮换：同一 user 已有的未吊销凭据会被置 `revoked_at`（append-only 表的常规用法）。
        """
        h = hashlib.sha256(raw.encode("utf-8")).hexdigest()
        with self._write_tx():
            self.conn.execute("UPDATE agent_creds SET revoked_at=? WHERE user_id=? AND revoked_at IS NULL",
                              (time.time(), user))
            self.conn.execute(
                "INSERT INTO agent_creds(user_id, cred_hash, label, created_at) VALUES(?,?,?,?)",
                (user, h, label, time.time()),
            )

    def user_of_agent_cred(self, raw: str) -> str | None:
        """凭据原文 → 用户 id（查不到或已吊销 ⇒ None）。

        拿原文**算哈希再查表**：表里不存原文，也不做逐字节比对（哈希相等即命中）。
        """
        if not raw:
            return None
        h = hashlib.sha256(raw.encode("utf-8")).hexdigest()
        row = self.conn.execute(
            "SELECT user_id FROM agent_creds WHERE cred_hash=? AND revoked_at IS NULL", (h,)
        ).fetchone()
        return row["user_id"] if row else None

    def record_difficulty(self, *, qid: str, difficulty: int, reason: str | None = None,
                          author: str = "agent", src: str = "agent",
                          ts: float | None = None) -> int:
        """写入一条 **agent 判定的难度**（ADR-018）。append-only：**取最新一条为准**。

        为什么不覆盖 `questions.difficulty`：题库自带难度是**数据管线**的产物（来源可溯、可重灌），
        agent 判定是**使用中产生的标注**。两者混在一列里，重新灌库那天 agent 的判定就会被抹掉，
        而且再也分不清"这个数字是谁说的"。所以并存两处，读取时**agent 优先**。
        """
        d = int(difficulty)
        if not 1 <= d <= 4:
            raise ValueError(f"difficulty 必须是 1-4 的整数，收到 {difficulty!r}")
        if not qid:
            raise ValueError("qid 不能为空")
        with self._write_tx():
            cur = self.conn.execute(
                "INSERT INTO agent_difficulty(qid, difficulty, reason, author, src, ts) "
                "VALUES(?,?,?,?,?,?)",
                (qid, d, reason, author, src, time.time() if ts is None else ts),
            )
            return int(cur.lastrowid)

    def latest_difficulties(self) -> dict[str, dict]:
        """qid → **最新一条** agent 难度。

        ⚠️ 「最新」按 **`ts`** 排、`id` 只在 ts 相同时兜底（复核报告 缺陷-26：原实现只按 `id`，
        一旦回填历史数据（ts 与 id 不同序）就会取到"错的最后一条"）。
        """
        out: dict[str, dict] = {}
        rows = self.conn.execute(
            "SELECT id, qid, difficulty, reason, author, src, ts "
            "FROM agent_difficulty ORDER BY ts, id"     # 后写覆盖前者 ⇒ 最后一条 = 最新
        ).fetchall()
        for r in rows:
            out[r["qid"]] = dict(r)
        return out

    # ------------------------------------------------------------ questions / kp
    def load_questions(self, rows: list[dict]) -> int:
        """灌库（T6 的 `scripts/db_init.py` 调用）——幂等 upsert。"""
        n = 0
        with self._write_tx():
            for r in rows:
                self.conn.execute(
                    "INSERT INTO questions(id, bundle_version, kid, type, answer_type, stem, options,"
                    " answer, analysis, difficulty, gen_params, source) VALUES(?,?,?,?,?,?,?,?,?,?,?,?) "
                    "ON CONFLICT(id) DO UPDATE SET bundle_version=excluded.bundle_version, kid=excluded.kid,"
                    " type=excluded.type, answer_type=excluded.answer_type, stem=excluded.stem,"
                    " options=excluded.options, answer=excluded.answer, analysis=excluded.analysis,"
                    " difficulty=excluded.difficulty, gen_params=excluded.gen_params, source=excluded.source",
                    (r["id"], r.get("bundle_version"), r.get("kid"), r.get("type"),
                     r["answer_type"], r.get("stem"), r.get("options"), r["answer"],
                     r.get("analysis"), r.get("difficulty"), r.get("gen_params"), r.get("source")),
                )
                n += 1
            return n

    def get_question(self, qid: str) -> tuple[str, str] | None:
        """给判定器用的 lookup：返回 (answer_type, answer)，没有则 None。"""
        row = self.conn.execute(
            "SELECT answer_type, answer FROM questions WHERE id = ?", (qid,)
        ).fetchone()
        return (row["answer_type"], row["answer"]) if row else None

    def question_count(self) -> int:
        return int(self.conn.execute("SELECT COUNT(*) AS c FROM questions").fetchone()["c"])

    #: 单题**全列**（含 answer / analysis）—— 和 `_VIEW_COLS` 是**两个**访问器，别合并。
    _FULL_COLS = ("id, kid, type, answer_type, stem, options, answer, analysis,"
                  " difficulty, source")

    def question_full(self, qid: str) -> dict | None:
        """单题全列（**含** answer / analysis）；没有则 None（ADR-063）。

        为什么不能复用 `get_question_view()`：那个访问器**结构上就没有** answer/analysis
        （ADR-017 决策 3，题库浏览用）。也为什么不能把列加回去：那是"看得见"的面，
        而这一条只服务**浏览器会话的单题面**（`/api/question`，判据在路由那层写死）。
        两个访问器并存、各自只被一条路调用 —— 想泄题得**同时**改错两处。
        """
        row = self.conn.execute(
            f"SELECT {self._FULL_COLS} FROM questions WHERE id = ?", (qid,)
        ).fetchone()
        return dict(row) if row else None

    # ------------------------------------------------------------ 语料出处（ADR-019）
    #: v9 的 5 个**结构列**（旁表，不在 `questions`）。`backfill_structure.py` 写
    #: chapter/section/topic/number_label，`split_question_types.py` 写 answer_source。
    _PROVENANCE_V9_COLS = ("chapter", "section", "topic", "number_label", "answer_source")

    def record_provenance(self, rows: list[dict]) -> int:
        """写入语料题出处（旁表，幂等 upsert）。`questions` 表**不加列**（ADR-019 决策 1）。

        v9 的 5 个结构列（`_PROVENANCE_V9_COLS`）**一并写入**，但 UPSERT 用
        `COALESCE(excluded.X, question_provenance.X)`：

        ⚠️ 为什么必须 COALESCE：既有调用方（`scripts/import_candidates.py`、`tests/test_api.py`、
        `tests/test_daily_plan.py`）**不传**这 5 列。直接写 `chapter=excluded.chapter` 会让
        "重新灌一次候选"把 `backfill_structure.py` / `split_question_types.py` 辛苦回填的
        章/节/题型/题号/答案来源**整列抹成 NULL** —— 一次静默的数据回退。
        COALESCE 的口径：**传了就覆盖，没传（或传 None）保持原值**。
        """
        n = 0
        cols = self._PROVENANCE_V9_COLS
        set_extra = ", ".join(f"{c}=COALESCE(excluded.{c}, question_provenance.{c})" for c in cols)
        with self._write_tx():
            for r in rows:
                self.conn.execute(
                    "INSERT INTO question_provenance(qid, bank, book_title, page_idx, bbox, blocks,"
                    " number_source, number_evidence, verify, segment_schema, whitelist_version,"
                    " created_at, chapter, section, topic, number_label, answer_source)"
                    " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
                    " ON CONFLICT(qid) DO UPDATE SET bank=excluded.bank, book_title=excluded.book_title,"
                    " page_idx=excluded.page_idx, bbox=excluded.bbox, blocks=excluded.blocks,"
                    " number_source=excluded.number_source, number_evidence=excluded.number_evidence,"
                    " verify=excluded.verify, segment_schema=excluded.segment_schema,"
                    " whitelist_version=excluded.whitelist_version, " + set_extra,
                    (r["qid"], r["bank"], r.get("book_title"), r.get("page_idx"), r.get("bbox"),
                     r.get("blocks"), r["number_source"], r.get("number_evidence"), r["verify"],
                     r["segment_schema"], r.get("whitelist_version"), time.time(),
                     r.get("chapter"), r.get("section"), r.get("topic"), r.get("number_label"),
                     r.get("answer_source")),
                )
                n += 1
            return n

    def list_provenance(self, *, qid: str | None = None) -> list[dict]:
        sql = ("SELECT qid, bank, book_title, page_idx, bbox, blocks, number_source,"
               " number_evidence, verify, segment_schema, whitelist_version,"
               " chapter, section, topic, number_label, answer_source FROM question_provenance")
        args: tuple = ()
        if qid:
            sql += " WHERE qid = ?"
            args = (qid,)
        return [dict(r) for r in self.conn.execute(sql + " ORDER BY qid", args).fetchall()]

    # ------------------------------------------------------------ 判定器的 lookup（bridge 的收口点）
    def question_for_judge(self, qid: str) -> dict | None:
        """判定器需要的四列：`{answer_type, answer, type, kid}`；题不存在 → None。

        为什么不复用 `get_question()`：它返回 `(answer_type, answer)` **二元组**，
        被 `modules/coach`、`modules/feedback` 与 `tests/test_store.py` 断言着；判定链还要
        `type`（题型影响判定分支）与 `kid`（落 attempt 用）。改老签名会一次拖三处调用方 + 测试。
        """
        row = self.conn.execute(
            "SELECT answer_type, answer, type, kid FROM questions WHERE id = ?", (qid,)
        ).fetchone()
        return dict(row) if row else None

    def attempt_user_of(self, attempt_id: int) -> str | None:
        """某条作答的**归属用户**（`user_id` 为空 → `owner`）；没有这条记录 → None。

        调用方（`modules/coach`）靠 None 区分「404 没有这条作答」与「400 不是你的」——
        所以**必须**把两种情形分开返回，不能统一成 ""。
        """
        row = self.conn.execute(
            "SELECT user_id FROM attempts WHERE id = ?", (attempt_id,)).fetchone()
        if row is None:
            return None
        return row["user_id"] or "owner"

    def practice_pool(self) -> list[dict]:
        """**练习池**：排除 `verify='unverified'` 的语料题（ADR-019 决策 4 / DATA_PIPELINE §2）。

        没有 provenance 行的题（生成器自产）视为 `auto_verified` ⇒ 照旧进池。
        为什么不改 `list_questions()`：那个方法还有别的调用方（题库栏目要**看得见**未审核的题），
        两件事必须分开 —— "看得见"与"能拿来练"是两条不同的门。
        """
        rows = self.conn.execute(
            "SELECT q.id, q.kid, q.type, q.answer_type, q.stem, q.options, q.answer, q.analysis,"
            " q.difficulty, q.source FROM questions q"
            " LEFT JOIN question_provenance p ON p.qid = q.id"
            " WHERE COALESCE(p.verify, 'auto_verified') != 'unverified'"
            " ORDER BY q.id"
        ).fetchall()
        return [dict(r) for r in rows]

    def verify_map(self) -> dict[str, str]:
        """qid → 验证状态（没有旁表行的生成器题视为 `auto_verified`）。

        为什么要单独一个方法：题库栏目要**在界面上标出"未审核"**（ADR-019 代价 3）——
        这些题看得见、点得开，但**不进每日一练**，用户必须能一眼看出区别。
        """
        rows = self.conn.execute("SELECT qid, verify FROM question_provenance").fetchall()
        return {r["qid"]: r["verify"] for r in rows}

    # ------------------------------------------------------------ 当天题单（ADR-027）

    def put_daily_plan(self, *, day: str, items: list[dict], user: str = "owner",
                       rationale: str | None = None, src: str = "agent") -> dict:
        """**幂等替换**当天的题单（ADR-027）：同一天再写 = 覆盖，不追加。

        `items=[]` = **清空**（回到控制台自己的选题器）；清空**不删行**、`revision` 继续 +1 ——
        否则"清空后再写一份新的"会让 revision 回到 1，而控制台缓存里存的也是 1 ⇒
        **它认不出题单已经换了**（这正是本表要防的那类两处真值）。
        """
        payload = json.dumps(items or [], ensure_ascii=False)
        with self._write_tx():
            prev = self.conn.execute(
                "SELECT revision FROM daily_plan WHERE user_id=? AND day=?", (user, day)).fetchone()
            revision = int(prev["revision"]) + 1 if prev else 1
            self.conn.execute(
                "INSERT INTO daily_plan(user_id, day, revision, rationale, src, ts, items)"
                " VALUES(?,?,?,?,?,?,?) ON CONFLICT(user_id, day) DO UPDATE SET"
                " revision=excluded.revision, rationale=excluded.rationale, src=excluded.src,"
                " ts=excluded.ts, items=excluded.items",
                (user, day, revision, rationale, src, time.time(), payload))
        return {"revision": revision, "cleared": not items, "count": len(items or [])}

    def get_daily_plan(self, *, day: str, user: str = "owner") -> dict | None:
        """当天题单（从没写过 = None；写过但已清空 = `items: []`）。

        `items` 是 `[{"qid": …, "reason": …}, …]`，**顺序即题单顺序**。
        """
        row = self.conn.execute(
            "SELECT revision, rationale, src, ts, items FROM daily_plan"
            " WHERE user_id=? AND day=?", (user, day)).fetchone()
        if row is None:
            return None
        return {"revision": int(row["revision"]), "rationale": row["rationale"],
                "src": row["src"], "ts": row["ts"],
                "items": json.loads(row["items"]) if row["items"] else []}

    def list_questions(self) -> list[dict]:
        """按 id 排序返回全部题目（题库视图；给 bridge 的 /api/daily 用）。"""
        rows = self.conn.execute(
            "SELECT id, kid, type, answer_type, stem, options, answer, analysis,"
            " difficulty, source FROM questions ORDER BY id"
        ).fetchall()
        return [dict(r) for r in rows]

    #: 题库浏览视图的列 —— **结构上不含 answer / analysis**（ADR-017 决策 3）。
    #: 用"列白名单"而不是"调用方记得删"：漏删是静默泄露，漏加是当场报错。
    _VIEW_COLS = "id, kid, type, answer_type, stem, options, difficulty, source"

    def questions_by_ids(self, qids) -> dict[str, dict]:
        """按题号批量取行（`attempts` 聚合反查用）。**分批 `IN`**（SQLite 参数上限 999）。

        为什么要有它：`attempts_summary` 原来用 `list_questions()` 把**整张题表**
        （实测 6120 行）拉进内存，只为查几百条作答里的 `type` / `difficulty` ——
        那是一条 O(全库) 的暗礁，题量再涨一倍就会变成每次 `/api/attempts` 都拖慢。
        分批是因为 SQLite 的绑定参数有硬上限（老版本 999）：超了会 `OperationalError`，
        而这条路径上的 `OperationalError` 会被翻成 503 —— 那比"慢"更难查。
        """
        out: dict[str, dict] = {}
        ids = [str(q) for q in dict.fromkeys(qids or []) if q]
        for i in range(0, len(ids), 500):
            chunk = ids[i:i + 500]
            marks = ",".join("?" * len(chunk))
            rows = self.conn.execute(
                f"SELECT id, type, difficulty FROM questions WHERE id IN ({marks})", chunk
            ).fetchall()
            for r in rows:
                out[r["id"]] = dict(r)
        return out

    # ------------------------------------------------------------ 题库浏览的 SQL 下推（ADR-068）

    def qbank_browse(
        self,
        *,
        user: str | None = None,
        subject: str | None = None,
        chapter: str | None = None,
        kid: str | None = None,
        done: bool | None = None,
        wrong: bool | None = None,
        difficulty: int | None = None,
        exclude: frozenset[str] | set[str] = frozenset(),
        learned: bool = False,
        practiceable: bool = False,
        limit: int = 80,
    ) -> dict:
        """题库栏目页的**一次**查询：聚合 + 命中数 + **命中页那几行**。

        为什么要有它（ADR-068）：原来的 `modules/qbank._list` 把 `questions` 整表
        （实测 6,120 行、连通题面）拉进 Python 再过滤分页 —— `limit=1` 也要搬 6,120 行。
        50 并发时实测把 AnyIO 的 40 线程池堵了 ~23 秒。

        **列白名单**：题目列只从 `_VIEW_COLS` 生成（`q.` 前缀），所以 `answer` /
        `analysis` 在结构上就进不来 —— 与 `list_question_views` 同一个真值。

        **口径**（与改造前 `_list` 一字不差，改这里先看 `modules/qbank/module.py` 的文档）：
        · `done` = 该用户有作答记录；`wrong` = 有错记录且**从未做对过**（`correct=0` 的行 > 0）；
        · `mastered` = 做对过（`correct=1` 的行 > 0）；`accuracy` = 答对次数 ÷ 作答次数；
        · 难度取**生效值** = `COALESCE(最新 agent 判定, 题库原生)`。

        ## 为什么拆成五条小查询（而不是一条大 JOIN）

        实测（6,120 题 / 6,022 条 agent 难度 / 5 条作答，见 `scripts/bench_qbank_list.py`）：
        一条"把 kp + 作答聚合 + 最新难度 + 出处全 JOIN 上"的大查询要 **~9ms**，其中
        `latest_ad` 那一跳就占 4ms 以上（每行一次相关子查询），而**那 9ms 里绝大部分
        与本次请求无关**。拆开之后：

        · 学科/章/考点的计数 = 按 kid 的 `GROUP BY`（0.26ms）+ **作答侧**按 kid 的聚合（0.01ms）
          —— 后者的代价只跟"我这个用户有多少条作答"成正比，不跟题量成正比；
        · 命中页：只有需要 `difficulty` 那一刀时才 JOIN 最新难度（否则单独按 qid 取这一页的，
          200 个 qid 走 `idx_agent_difficulty_qid`，0.01ms）；
        · `matched`：**没有任何筛选条件时就是 `COUNT(*) FROM questions`**（0.01ms），
          有筛选条件才算一遍。

        返回 `{"kids": [...], "matched": int, "unrated": int | None, "rows": [...]}`。
        `kids` 是**全量口径**的分组计数（不含任何筛选 —— 页面上那几个百分比的分母）。
        """
        cols = ", ".join("q." + c.strip() for c in self._VIEW_COLS.split(","))

        # ---------- ① 全量口径的计数：按 kid（学科/章在 Python 里查 kp 拼）----------
        kids: dict[str, dict] = {}
        for r in self.conn.execute(
            "SELECT COALESCE(kid, '') AS kid, COUNT(*) AS total FROM questions GROUP BY 1"
        ):
            kids[r["kid"]] = {"kid": r["kid"], "total": int(r["total"]), "done": 0,
                              "mastered": 0, "attempts": 0, "correct": 0}
        # ---------- ② 我这个用户的作答，按 kid 聚合（代价 ∝ 我的作答数）----------
        ustat_sql = (
            "SELECT COALESCE(q.kid, '') AS kid,"
            " COUNT(DISTINCT a.qid) AS done,"
            " COUNT(DISTINCT CASE WHEN a.correct = 1 THEN a.qid END) AS mastered,"
            " COUNT(*) AS attempts,"
            " SUM(CASE WHEN a.correct = 1 THEN 1 ELSE 0 END) AS correct"
            " FROM attempts a JOIN questions q ON q.id = a.qid"
            + (" WHERE a.user_id = ?" if user else "")
            + " GROUP BY 1"
        )
        for r in self.conn.execute(ustat_sql, ((user,) if user else ())):
            slot = kids.setdefault(
                r["kid"], {"kid": r["kid"], "total": 0, "done": 0, "mastered": 0,
                           "attempts": 0, "correct": 0}
            )
            slot["done"] = int(r["done"] or 0)
            slot["mastered"] = int(r["mastered"] or 0)
            slot["attempts"] = int(r["attempts"] or 0)
            slot["correct"] = int(r["correct"] or 0)

        # ---------- ③ 命中页 ----------
        cte_args: list = [user] if user else []
        cte = (
            "WITH att AS (SELECT qid, COUNT(*) AS n,"
            " SUM(CASE WHEN correct = 1 THEN 1 ELSE 0 END) AS correct,"
            " SUM(CASE WHEN correct = 0 THEN 1 ELSE 0 END) AS wrong,"
            " MIN(ts) AS first_ts, MAX(ts) AS last_ts FROM attempts"
            + (" WHERE user_id = ?" if user else "")
            + " GROUP BY qid)"
        )
        base = (
            " FROM questions q"
            " LEFT JOIN kp k ON k.id = q.kid"
            " LEFT JOIN att a ON a.qid = q.id"
            " LEFT JOIN question_provenance p ON p.qid = q.id"
        )
        eff = "COALESCE(ad.difficulty, q.difficulty)"
        need_diff = difficulty is not None
        if need_diff:
            # 只有"按难度筛"才需要把**最新一条** agent 判定 JOIN 进来。
            #
            # ⚠️ 必须是**先物化成 CTE 再 LEFT JOIN**，不能写成 `LEFT JOIN (相关子查询) ad`：
            #    后者会让那条 NOT EXISTS 被**每道题重算一次**（6,120 × 6,022 的索引查找）——
            #    实测 16ms，而物化后整条语句只算一遍（2.2ms）。
            cte += (
                ", ad AS MATERIALIZED (SELECT a2.qid, a2.difficulty, a2.reason, a2.ts"
                " FROM agent_difficulty a2 WHERE NOT EXISTS ("
                "SELECT 1 FROM agent_difficulty b WHERE b.qid = a2.qid"
                " AND (b.ts > a2.ts OR (b.ts = a2.ts AND b.id > a2.id))))"
            )
            base += " LEFT JOIN ad ON ad.qid = q.id"

        where, args = self._qbank_where(
            user=user, subject=subject, chapter=chapter, kid=kid, done=done, wrong=wrong,
            exclude=exclude, learned=learned, practiceable=practiceable,
        )
        where_sql = (" WHERE " + " AND ".join(where)) if where else ""

        def _where(extra: str | None = None) -> str:
            """把"基础条件 + 一条附加条件"拼成 WHERE。

            ⚠️ 不能写成 `where_sql + " AND " + extra`：**空 where 时那会变成一个
            JOIN 的 ON 条件**（`LEFT JOIN … ad ON ad.qid = q.id AND COALESCE(...) = ?`），
            于是"筛难度"退化成"不过滤"，而且不报错 —— 最难查的那一类假绿。
            """
            parts = where + ([extra] if extra else [])
            return (" WHERE " + " AND ".join(parts)) if parts else ""

        has_note = (
            "CASE WHEN EXISTS (SELECT 1 FROM agent_notes nt WHERE nt.qid = q.id"
            + (
                " AND (nt.user_id = ? OR nt.kind NOT IN ("
                + ",".join("?" * len(PERSONAL_NOTE_KINDS))
                + ")))"
                if user
                else ")"
            )
            + " THEN 1 ELSE 0 END"
        )
        note_args: list = [user, *PERSONAL_NOTE_KINDS] if user else []

        if need_diff:
            rows_sql = (
                cte
                + f" SELECT {cols},"
                " k.title AS kid_title, k.chapter AS chapter, k.subject AS subject,"
                " COALESCE(a.n, 0) AS n, COALESCE(a.correct, 0) AS correct,"
                " COALESCE(a.wrong, 0) AS wrong, a.last_ts AS last_ts,"
                " COALESCE(p.verify, 'auto_verified') AS verify,"
                " ad.difficulty AS adiff, ad.reason AS areason, ad.ts AS ats,"
                f" {has_note} AS has_note"
                + base
                + _where(f"{eff} = ?")
                + " ORDER BY CASE WHEN COALESCE(a.n, 0) > 0 THEN 0 ELSE 1 END, q.id"
                + " LIMIT ?"
            )
            rows_args = cte_args + note_args + args + [difficulty, int(limit)]
        else:
            rows_sql = (
                cte
                + f" SELECT {cols},"
                " k.title AS kid_title, k.chapter AS chapter, k.subject AS subject,"
                " COALESCE(a.n, 0) AS n, COALESCE(a.correct, 0) AS correct,"
                " COALESCE(a.wrong, 0) AS wrong, a.last_ts AS last_ts,"
                " COALESCE(p.verify, 'auto_verified') AS verify,"
                " NULL AS adiff, NULL AS areason, NULL AS ats,"
                f" {has_note} AS has_note"
                + base
                + where_sql
                + " ORDER BY CASE WHEN COALESCE(a.n, 0) > 0 THEN 0 ELSE 1 END, q.id"
                + " LIMIT ?"
            )
            rows_args = cte_args + note_args + args + [int(limit)]
        rows = [dict(r) for r in self.conn.execute(rows_sql, tuple(rows_args)).fetchall()]

        # ---------- ④ 命中数（有难度筛选时顺带数出"根本没标难度"的，一次扫描）----------
        unrated: int | None = None
        if not where and not need_diff:
            matched = int(
                self.conn.execute("SELECT COUNT(*) AS c FROM questions").fetchone()["c"]
            )
        elif need_diff:
            # 一次扫描同时得到 matched 与 unrated（`difficultyUnrated`）——
            # 分两条 SQL 就要把这 6,120 行连四张表扫两遍。
            row = self.conn.execute(
                cte + f" SELECT COALESCE(SUM(CASE WHEN {eff} = ? THEN 1 ELSE 0 END), 0),"
                f" COALESCE(SUM(CASE WHEN {eff} IS NULL THEN 1 ELSE 0 END), 0)"
                + base + where_sql,
                tuple(cte_args + [difficulty] + args),
            ).fetchone()
            matched, unrated = int(row[0]), int(row[1])
        else:
            matched = int(
                self.conn.execute(
                    cte + " SELECT COUNT(*)" + base + where_sql,
                    tuple(cte_args + args),
                ).fetchone()[0]
            )

        # ---------- ⑤ 命中页的最新生效难度（按 qid 取这一页的，走索引）----------
        page_ids = [r["id"] for r in rows]
        if page_ids and not need_diff:
            marks = ",".join("?" * len(page_ids))
            for r in self.conn.execute(
                "SELECT a.qid, a.difficulty, a.reason, a.ts FROM agent_difficulty a"
                f" WHERE a.qid IN ({marks}) AND NOT EXISTS ("
                "SELECT 1 FROM agent_difficulty b WHERE b.qid = a.qid"
                " AND (b.ts > a.ts OR (b.ts = a.ts AND b.id > a.id)))",
                page_ids,
            ):
                for row in rows:
                    if row["id"] == r["qid"]:
                        row["adiff"], row["areason"], row["ats"] = (
                            r["difficulty"], r["reason"], r["ts"]
                        )
                        break

        return {"kids": list(kids.values()), "matched": matched,
                "unrated": unrated, "rows": rows}

    def _qbank_where(
        self,
        *,
        user: str | None,
        subject: str | None,
        chapter: str | None,
        kid: str | None,
        done: bool | None,
        wrong: bool | None,
        exclude: frozenset[str] | set[str],
        learned: bool,
        practiceable: bool,
    ) -> tuple[list[str], list]:
        """题库浏览的 WHERE 片段（与 `qbank_browse` 拆开只为让它短一点）。

        **每个条件只在需要时才加对应的 JOIN 依赖** —— `subject`/`chapter` 要 `k` 表，
        `done`/`wrong` 要 `att`，`practiceable` 要 `p`。没加的条件里那些 LEFT JOIN
        仍然在（LEFT JOIN 不筛行，只在最后 LIMIT 之后才被真实用上）。
        """
        where: list[str] = []
        args: list = []
        if subject:
            where.append("COALESCE(k.subject, 'unknown') = ?"); args.append(subject)
        if chapter:
            where.append("COALESCE(k.chapter, '未归类') = ?"); args.append(chapter)
        if kid:
            where.append("q.kid = ?"); args.append(kid)
        if done is not None:
            where.append("COALESCE(a.n, 0) > 0" if done else "COALESCE(a.n, 0) = 0")
        if wrong is not None:
            cond = "(COALESCE(a.wrong, 0) > 0 AND COALESCE(a.correct, 0) = 0)"
            where.append(cond if wrong else f"NOT {cond}")
        if practiceable:
            where.append("COALESCE(p.verify, 'auto_verified') != 'unverified'")
        if exclude:
            qs = ",".join("?" * len(exclude))
            where.append(f"q.id NOT IN ({qs})")
            args.extend(sorted(exclude))
        if learned:
            where.append(
                "COALESCE(k.chapter, '未归类') IN ("
                "SELECT COALESCE(k2.chapter, '未归类') FROM questions q2"
                " JOIN attempts a2 ON a2.qid = q2.id"
                " LEFT JOIN kp k2 ON k2.id = q2.kid"
                + (" WHERE a2.user_id = ?" if user else "")
                + ")"
            )
            if user:
                args.append(user)
        return where, args

    def list_question_views(self) -> list[dict]:
        """题库浏览用的题目行（不含答案与解析）。"""
        rows = self.conn.execute(
            f"SELECT {self._VIEW_COLS} FROM questions ORDER BY id"
        ).fetchall()
        return [dict(r) for r in rows]

    def get_question_view(self, qid: str) -> dict | None:
        """单题浏览视图（不含答案与解析）；没有则 None。"""
        row = self.conn.execute(
            f"SELECT {self._VIEW_COLS} FROM questions WHERE id = ?", (qid,)
        ).fetchone()
        return dict(row) if row else None

    def load_kp(self, rows: list[dict]) -> int:
        n = 0
        with self._write_tx():
            for r in rows:
                self.conn.execute(
                    "INSERT INTO kp(id, title, chapter, subject, exam, related) VALUES(?,?,?,?,?,?) "
                    "ON CONFLICT(id) DO UPDATE SET title=excluded.title, chapter=excluded.chapter,"
                    " subject=excluded.subject, exam=excluded.exam, related=excluded.related",
                    (r["id"], r.get("title"), r.get("chapter"), r.get("subject"),
                     r.get("exam"), r.get("related")),
                )
                n += 1
            return n

    def list_kp(self) -> list[dict]:
        """知识点目录（只读端点 `/api/kp` 的数据源；表小，一次给全）。

        为什么需要它：`attempts`/`/api/daily` 里只有 `kid`（如 `l1n1`），
        没有这张目录，agent 只能说"你在 l1n1 上错得多"，说不出人话。
        """
        return [dict(r) for r in self.conn.execute(
            "SELECT id, title, chapter, subject, exam, related FROM kp ORDER BY id"
        ).fetchall()]

    def kp_count(self) -> int:
        return int(self.conn.execute("SELECT COUNT(*) AS c FROM kp").fetchone()["c"])

    # ------------------------------------------------------------ 收尾
    def close(self) -> None:
        """关闭**所有线程建过**的连接（幂等）。

        ⚠️ 关闭会跨线程发生（关停在主线程、连接是 request 线程建的）⇒ 连接必须是
        `check_same_thread=False`（D1）。线程归属仍由 `_ConnBox` 的生存期保证：
        存活的线程各自的连接在 `self._boxes`（弱引用）里，这里逐个关掉；
        已退出的线程早就在 `__del__` 里关过并从注册表摘除了。
        关掉之后再摸 `conn` 抛 `RuntimeError`（fail-closed，不许"关了又活过来"）。
        """
        if self._closed:
            return
        self._closed = True
        with self._boxes_lock:
            boxes = list(self._boxes)
            self._boxes.clear()
        for box in boxes:
            box.close()
        # 本线程的 thread-local 引用也清掉（否则 close 后本地还攥着一个已关连接）
        if getattr(self._local, "box", None) is not None:
            self._local.box = None

    @property
    def closed(self) -> bool:
        return self._closed

    def open_connections(self) -> int:
        """当前**存活**的连接数（给 fd 泄漏回归用；弱引用集合，线程一退出就掉）。"""
        with self._boxes_lock:
            return len(list(self._boxes))

    def __enter__(self) -> "Store":
        return self

    def __exit__(self, *exc) -> None:
        self.close()
