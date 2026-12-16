"""tests/test_store.py —— [T2] 持久层验收（规格：ADR-002 + ARCHITECTURE §3.5 / ADR-007）。

覆盖四组：
  1. 建表与 schema_version（本文件是唯一归属；模块不得建表）
  2. blob：原子写 + 重启不丢 + 版本仲裁（冲突 409 语义 = ConflictError 带最新 blob）
  3. 合并规则：newer-wins / settings 服务端为真相源 / attempts 退役出 blob
  4. attempts 独占写入（I5）：只收 judge 判决；客户端无法直接提交 correct
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import threading
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from core.store import SCHEMA_VERSION, ConflictError, Store  # noqa: E402


class TestSchema(unittest.TestCase):
    def test_schema_created_with_version(self) -> None:
        with TemporaryDirectory() as d:
            s = Store(d)
            self.assertEqual(s.schema_version, SCHEMA_VERSION)
            names = {r["name"] for r in s.conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
            for t in ("meta", "questions", "kp", "attempts"):
                self.assertIn(t, names, f"缺表 {t}")
            s.close()


class TestBlob(unittest.TestCase):
    def test_restart_keeps_data(self) -> None:
        with TemporaryDirectory() as d:
            s = Store(d)
            blob = s.put_blob(0, {"cards": {"a": {"updated_at": 1, "v": "x"}}})
            self.assertEqual(blob["server_version"], 1)
            s.close()
            s2 = Store(d)                      # 模拟进程重启
            again = s2.get_blob()
            self.assertEqual(again["server_version"], 1)
            self.assertEqual(again["data"]["cards"]["a"]["v"], "x")
            s2.close()

    def test_version_mismatch_raises_with_latest(self) -> None:
        with TemporaryDirectory() as d:
            s = Store(d)
            s.put_blob(0, {"cards": {"a": {"updated_at": 1}}})       # → v1
            with self.assertRaises(ConflictError) as cm:
                s.put_blob(0, {"cards": {"a": {"updated_at": 2}}})   # 用过期版本再写
            self.assertEqual(cm.exception.latest["server_version"], 1)
            self.assertEqual(s.get_blob()["server_version"], 1, "冲突不得改变服务端版本")
            s.close()

    def test_newer_wins_by_updated_at(self) -> None:
        with TemporaryDirectory() as d:
            s = Store(d)
            s.put_blob(0, {"daily": {"updated_at": 100, "v": "old"}})
            s.put_blob(1, {"daily": {"updated_at": 50, "v": "stale"}})   # 更旧 → 应被忽略
            self.assertEqual(s.get_blob()["data"]["daily"]["v"], "old")
            s.put_blob(2, {"daily": {"updated_at": 200, "v": "new"}})    # 更新 → 胜出
            self.assertEqual(s.get_blob()["data"]["daily"]["v"], "new")
            s.close()

    def test_settings_server_authoritative(self) -> None:
        with TemporaryDirectory() as d:
            s = Store(d)
            s.put_settings(0, {"theme": "dark"})
            s.put_blob(1, {"settings": {"theme": "light"}, "cards": {}})  # 整块 PUT 不得改 settings
            self.assertEqual(s.get_blob()["data"]["settings"]["theme"], "dark")
            s.put_settings(2, {"theme": "light"})                         # 显式 PUT 才生效
            self.assertEqual(s.get_blob()["data"]["settings"]["theme"], "light")
            s.close()

    def test_attempts_retired_from_blob(self) -> None:
        with TemporaryDirectory() as d:
            s = Store(d)
            s.put_blob(0, {"attempts": [{"id": 1, "correct": 1}], "cards": {}})
            self.assertNotIn("attempts", s.get_blob()["data"], "attempts 不得进 blob（ADR-007）")
            s.close()

    def test_two_device_conflict_flow(self) -> None:
        """双设备模拟：A 先写成功；B 拿旧 base_version 写 → 409 语义（ConflictError 带最新）。"""
        with TemporaryDirectory() as d:
            s = Store(d)
            base = s.get_blob()["server_version"]          # 两台设备都拿到 v0
            s.put_blob(base, {"cards": {"devA": {"updated_at": 10}}})
            with self.assertRaises(ConflictError) as cm:
                s.put_blob(base, {"cards": {"devB": {"updated_at": 20}}})
            latest = cm.exception.latest
            self.assertEqual(latest["server_version"], 1)
            self.assertIn("devA", latest["data"]["cards"])   # 客户端拿最新重放
            s.close()

    # ---- ADR-028：缺时间戳的处置 + 读-比-写同锁（这两条都是实测事故的回归）

    def test_unstamped_sections_keep_the_incoming_write(self) -> None:
        """两端都没有 `updated_at` ⇒ **写入方胜**（last-write-wins），并把这件事记进响应。

        真实事故：客户端一个段都没盖时间戳（全仓 `web/` 里 `updated_at` 零命中），
        服务端 `_updated_at` 双双为 0 ⇒ 旧行为"丢弃写入方" ⇒ 浏览器侧进度（卡片/打卡/每日练/成就）
        **自 09-17 起再没进过服务器**，56 个版本、0 个时间戳，而界面一路报"已同步"。
        """
        with TemporaryDirectory() as d:
            s = Store(d)
            s.put_blob(0, {"daily": {"date": "2026-09-17", "quizDoneIds": []}})
            out = s.put_blob(1, {"daily": {"date": "2026-10-13", "quizDoneIds": ["q1"]}})
            self.assertEqual(s.get_blob()["data"]["daily"]["date"], "2026-10-13")
            self.assertEqual(s.get_blob()["data"]["daily"]["quizDoneIds"], ["q1"])
            self.assertEqual(out["merge_report"]["unstamped"], ["daily"],
                             "漏盖时间戳要**看得见**，不能再静默")
            s.close()

    def test_stale_section_is_still_dropped_and_reported(self) -> None:
        """契约不变：带时间戳且更旧的一方仍然丢掉，只是**这次会报出来**。"""
        with TemporaryDirectory() as d:
            s = Store(d)
            s.put_blob(0, {"daily": {"updated_at": 200, "v": "new"}})
            out = s.put_blob(1, {"daily": {"updated_at": 100, "v": "stale"}})
            self.assertEqual(s.get_blob()["data"]["daily"]["v"], "new")
            self.assertEqual(out["merge_report"]["stale"], ["daily"])
            self.assertNotIn("merge_report", s.put_blob(
                2, {"daily": {"updated_at": 300, "v": "newest"}}),
                "没发生事时不多这个键（常见路径形状不变）")
            s.close()

    def test_concurrent_put_with_same_base_version_never_loses_a_write(self) -> None:
        """两个并发 PUT（同一个 base_version）必须**恰好一个成功、一个 409**。

        旧实现里"比版本 → 合并 → 递增 → 写"横跨两次加锁 ⇒ 两个都通过检查、后写的整份覆盖先写的，
        而 CAS（409）永远不触发 —— 丢更新且完全静默。
        """
        with TemporaryDirectory() as d:
            s = Store(d)
            barrier = threading.Barrier(2)
            results: list[tuple[str, str]] = []

            def writer(tag: str) -> None:
                barrier.wait()                     # 把交错点固定在"两边都要开始写"的那一刻
                try:
                    s.put_blob(0, {"cards": {tag: {"updated_at": 1}}})
                    results.append(("ok", tag))
                except ConflictError:
                    results.append(("conflict", tag))

            threads = [threading.Thread(target=writer, args=(tag,)) for tag in ("devA", "devB")]
            for t in threads:
                t.start()
            for t in threads:
                t.join()

            self.assertEqual(sorted(kind for kind, _ in results), ["conflict", "ok"],
                             "一个成功、一个拿 409（不许两个都成功）")
            blob = s.get_blob()
            self.assertEqual(blob["server_version"], 1, "只推进一版")
            self.assertEqual(len(blob["data"]["cards"]), 1, "赢的那份在；输的那份带 409 回去重放")
            s.close()


LEGACY_V1_DDL = """
CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE attempts(id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, qid TEXT NOT NULL,
                      kid TEXT, verdict TEXT NOT NULL, correct INTEGER, user_ms INTEGER, device TEXT);
CREATE TABLE agent_notes(id INTEGER PRIMARY KEY AUTOINCREMENT, qid TEXT NOT NULL, attempt_id INTEGER,
                         kind TEXT NOT NULL, summary TEXT NOT NULL, reason TEXT, author TEXT NOT NULL,
                         src TEXT NOT NULL, ts REAL NOT NULL);
"""

#: **真 v8 形状**的 `question_provenance`：没有 chapter/section/topic/number_label/answer_source
#: 那 5 列。2026-12-16 外审第 2 轮实测发现的缺口 —— 旧夹具里 `LEGACY_V1_DDL` 根本没有这张表，
#: `executescript(_SCHEMA)` 会直接建出 v9 形状，`_MIGRATIONS[9]` 在测试里**一条都没真跑过**。
LEGACY_V8_PROVENANCE_DDL = """
CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE question_provenance (
    qid               TEXT PRIMARY KEY,
    bank              TEXT    NOT NULL,
    book_title        TEXT,
    page_idx          INTEGER,
    bbox              TEXT,
    blocks            TEXT,
    number_source     TEXT    NOT NULL,
    number_evidence   TEXT,
    verify            TEXT    NOT NULL,
    segment_schema    INTEGER NOT NULL,
    whitelist_version TEXT,
    created_at        REAL    NOT NULL
);
"""


class TestBlobTmpAndOrdering(unittest.TestCase):
    """两条「小但会咬人」的回归：临时名唯一（缺陷-14）· 难度取最新按 ts（缺陷-26）。"""

    def test_blob_tmp_name_is_unique_per_write(self) -> None:
        """`_write_blob` 的临时名必须唯一 —— 两个写者共用 `blob.json.tmp` 时，
        先 `os.replace` 的把文件移走、后一个就抛 `FileNotFoundError`（写丢 + 断连，缺陷-14）。"""
        import core.store as cs
        seen: list[str] = []
        real_replace = os.replace

        def spy(src, dst):                       # noqa: ANN001
            seen.append(str(src))
            return real_replace(src, dst)

        with TemporaryDirectory() as d:
            s = Store(d)
            self.addCleanup(s.close)
            cs.os.replace = spy
            try:
                s.put_blob(0, {"daily": {"updated_at": 1}})
                s.put_blob(1, {"daily": {"updated_at": 2}})
            finally:
                cs.os.replace = real_replace

        self.assertEqual(len(seen), 2)
        self.assertNotEqual(seen[0], seen[1], "两次写的临时名不许相同（这是本条的判据）")
        self.assertIn(str(os.getpid()), seen[0], "名字里要带 pid —— 跨进程也不能撞")

    def test_latest_difficulty_follows_ts_not_id(self) -> None:
        """「最新一条难度」按 **ts** 排（id 只做同刻兜底）—— 回填历史数据（ts 与 id 不同序）也要取对。"""
        with TemporaryDirectory() as d:
            s = Store(d)
            self.addCleanup(s.close)
            s.record_difficulty(qid="q1", difficulty=2, ts=200.0)   # ts 较新、id 较小
            s.record_difficulty(qid="q1", difficulty=4, ts=100.0)   # ts 较旧、id 较大
            self.assertEqual(s.latest_difficulties()["q1"]["difficulty"], 2,
                             "按 id 排会取到 4（错）—— 这条就是缺陷-26 的回归")


class TestMigrations(unittest.TestCase):
    """ADR-031：迁移必须**幂等** —— 老库 / 半新库 / 恢复来的备份都要能起来（复核报告 缺陷-08）。"""

    def _cols(self, s, table: str) -> set:
        return {r["name"] for r in s.conn.execute(f"PRAGMA table_info({table})")}

    def test_half_new_db_opens(self) -> None:
        """**实测的崩法**：表已由新 `_SCHEMA` 建出（含 user_id），meta 却记着老版本号 ⇒
        迁移里的 `ALTER TABLE … ADD COLUMN user_id` 撞 duplicate column ⇒ 启动即崩。"""
        with TemporaryDirectory() as d:
            s = Store(d)
            s.conn.execute("UPDATE meta SET value='1' WHERE key='schema_version'")
            s.conn.commit()
            s.close()
            s2 = Store(d)                      # ← 旧代码在这一行 CRASH
            self.addCleanup(s2.close)
            self.assertEqual(s2.schema_version, SCHEMA_VERSION)
            self.assertIn("user_id", self._cols(s2, "attempts"))

    def test_true_v1_db_gets_columns_and_tables(self) -> None:
        """真·老形状（没有 user_id 的 attempts/agent_notes）⇒ 迁移要把列与后续表都补出来。"""
        with TemporaryDirectory() as d:
            conn = sqlite3.connect(Path(d) / "math-drill.db")
            conn.executescript(LEGACY_V1_DDL)
            conn.execute("INSERT INTO meta(key, value) VALUES('schema_version','1')")
            conn.commit()
            conn.close()
            s = Store(d)
            self.addCleanup(s.close)
            self.assertEqual(s.schema_version, SCHEMA_VERSION)
            self.assertIn("user_id", self._cols(s, "attempts"))
            self.assertIn("user_id", self._cols(s, "agent_notes"))
            for t in ("agent_creds", "question_reports", "daily_plan", "question_provenance"):
                self.assertTrue(self._cols(s, t), f"{t} 表要建出来（迁移一路补到当前版本）")

    def test_migration_statement_is_reentrant(self) -> None:
        """同一条 ALTER 再跑一遍不许炸（迁移可以重入 —— 这正是幂等的可执行定义）。"""
        from core.store import _MIGRATIONS, _apply_migration
        with TemporaryDirectory() as d:
            s = Store(d)
            self.addCleanup(s.close)
            for stmt in _MIGRATIONS[5]:
                _apply_migration(s.conn, stmt)
            s.conn.commit()
            self.assertIn("user_id", self._cols(s, "attempts"))

    def test_true_v8_provenance_gets_structure_columns(self) -> None:
        """真 v8 库（provenance 没有那 5 个结构列）⇒ v9 迁移补列，且**旧行不许丢**。

        2026-12-16 外审实测：这一条在 `_MIGRATIONS[9]` 落地时**缺席** —— 旧夹具从没建过
        `question_provenance`，`executescript(_SCHEMA)` 直接建出 v9 形状，把
        `_apply_migration` 的 `PRAGMA table_info` 自查路径整条跳过了。
        """
        from core.store import _MIGRATIONS, _apply_migration
        with TemporaryDirectory() as d:
            conn = sqlite3.connect(Path(d) / "math-drill.db")
            conn.executescript(LEGACY_V8_PROVENANCE_DDL)
            conn.execute("INSERT INTO meta(key, value) VALUES('schema_version','8')")
            conn.execute(
                "INSERT INTO question_provenance(qid, bank, number_source, verify,"
                " segment_schema, created_at) VALUES('q1','jmdw-xiandai','book','agent_rated',8,1.0)")
            conn.commit()
            conn.close()

            s = Store(d)                       # ← 真迁移路径
            self.addCleanup(s.close)
            self.assertEqual(s.schema_version, SCHEMA_VERSION)
            cols = self._cols(s, "question_provenance")
            for c in ("chapter", "section", "topic", "number_label", "answer_source"):
                self.assertIn(c, cols, f"v9 要补出 {c}（旁表，不改 questions）")
            row = s.conn.execute(
                "SELECT bank, verify, chapter FROM question_provenance WHERE qid='q1'").fetchone()
            self.assertEqual((row["bank"], row["verify"], row["chapter"]),
                             ("jmdw-xiandai", "agent_rated", None), "旧行要还在（列是 NULL 但行不丢）")

            for stmt in _MIGRATIONS[9]:        # 再跑一遍：必须静默跳过（幂等）
                _apply_migration(s.conn, stmt)
            s.conn.commit()
            self.assertEqual(self._cols(s, "question_provenance"), cols)

    def test_add_column_spellings_are_all_idempotent(self) -> None:
        """`ADD COLUMN` 的**各种拼法**都要幂等：省 `COLUMN`、带引号也要（复核报告 缺陷-08 的缝）。

        旧正则要求 `ADD COLUMN` 字面量 ⇒ 换成省词的写法就漏检，一条 `ALTER` 会在半新库上抛
        `duplicate column name` —— 与缺陷-08 是**同一个启动崩溃**，只是换了个拼法。
        """
        from core.store import _apply_migration
        with TemporaryDirectory() as d:
            s = Store(d)
            self.addCleanup(s.close)
            for stmt in (
                "ALTER TABLE attempts ADD COLUMN user_id TEXT NOT NULL DEFAULT 'owner'",
                "ALTER TABLE attempts ADD user_id TEXT NOT NULL DEFAULT 'owner'",
                'ALTER TABLE "attempts" ADD COLUMN "user_id" TEXT',
                "ALTER TABLE attempts ADD COLUMN user_id TEXT",
            ):
                _apply_migration(s.conn, stmt)     # 列已在 ⇒ 每一步都必须静默跳过
            s.conn.commit()
            self.assertIn("user_id", self._cols(s, "attempts"))


class TestWriteTransaction(unittest.TestCase):
    """ADR-030：多语句写要么整体成功、要么整体回滚（复核报告 缺陷-04 的回归）。"""

    def test_failed_multi_statement_write_rolls_back(self) -> None:
        """实测过的现场：`set_agent_cred` 先吊销旧凭据、再插新凭据；
        第二步撞 UNIQUE 失败后**第一步没回滚** ⇒ 半成品被后来某个无关的 commit 一起发布
        ⇒ 该用户凭据被全部吊销、新凭据却没入库（从此 401），而肇事操作早已结束。
        """
        with TemporaryDirectory() as d:
            s = Store(d)
            s.set_agent_cred(user="u", raw="R1")
            self.assertEqual(s.user_of_agent_cred("R1"), "u")

            with self.assertRaises(sqlite3.IntegrityError):
                s.set_agent_cred(user="u", raw="R1")     # 同一个 raw 再登记 ⇒ 第二步必然失败

            self.assertEqual(s.user_of_agent_cred("R1"), "u", "旧凭据不许被吊销在半路上")
            self.assertFalse(s.conn.in_transaction, "失败后不许留下开着的事务")
            # 之后一次无关的写不应把半成品带出去
            s.record_attempt(qid="q1", kid="c1n1",
                             result={"verdict": "server_true", "correct": True})
            self.assertEqual(s.user_of_agent_cred("R1"), "u")
            s.close()

    def test_bulk_load_failure_leaves_no_half_rows(self) -> None:
        """灌库同理：一条坏行不许把前面的行留在库里（否则"半个题库"静默登场）。"""
        with TemporaryDirectory() as d:
            s = Store(d)
            good = {"id": "q.good", "kid": "c1n1", "type": "blank", "answer_type": "rational",
                    "stem": "题面", "answer": "1", "analysis": None, "difficulty": 1,
                    "source": "t"}
            bad = {"id": "q.bad", "kid": "c1n1", "type": "blank"}      # 缺 answer_type ⇒ 取值时就炸
            with self.assertRaises((KeyError, sqlite3.IntegrityError)):
                s.load_questions([good, bad])
            self.assertEqual(s.list_questions(), [], "整体回滚：good 也不许留在库里")
            self.assertFalse(s.conn.in_transaction)
            s.close()


class TestAttempts(unittest.TestCase):
    def test_self_reported_without_verdict_correct_lands_as_null(self) -> None:
        """`correct=None`（"待自评"）**要能落账**，不是抛异常 ——
        旧行为抛 ValueError 而调用点不在 try 内 ⇒ 用户点 symbolic 题时连接被掐断（缺陷-10）。"""
        with TemporaryDirectory() as d:
            s = Store(d)
            rid = s.record_attempt(qid="q-sym", kid="c1n1",
                                   result={"verdict": "self_reported", "correct": None})
            self.assertIsInstance(rid, int)
            row = s.list_attempts(qid="q-sym")[0]
            self.assertEqual(row["verdict"], "self_reported")
            self.assertIsNone(row["correct"], "待自评 = NULL，不是 0（不能算错）")
            s.close()

    def _result(self, verdict: str, correct=None) -> dict:
        return {"verdict": verdict, "correct": correct, "canonical": "1", "answer_type": "rational",
                "detail": {"reason": "test", "accepted_forms": []}}

    def test_only_judge_output_accepted(self) -> None:
        with TemporaryDirectory() as d:
            s = Store(d)
            with self.assertRaises(ValueError):
                s.record_attempt(qid="q1", kid="c1n1", result={"correct": True})   # 客户端直接提交结论
            s.close()

    def test_correct_derived_from_verdict(self) -> None:
        with TemporaryDirectory() as d:
            s = Store(d)
            s.record_attempt(qid="q1", kid="c1n1", result=self._result("server_true", True))
            s.record_attempt(qid="q2", kid="c1n1", result=self._result("server_false", False))
            s.record_attempt(qid="q3", kid="c1n1", result=self._result("undecidable"))
            rows = s.list_attempts()
            self.assertEqual([r["correct"] for r in rows], [1, 0, None])
            self.assertEqual([r["verdict"] for r in rows],
                             ["server_true", "server_false", "undecidable"])
            s.close()

    def test_self_report_records_the_user_verdict(self) -> None:
        """自评带用户判定 ⇒ 落 1/0。

        ⚠️ 这里原先是 `assertRaises(ValueError)`（"self_reported 必须带 correct"）——
        2026-10-14 按复核报告 缺陷-10 放开：**`correct=None` = "待自评"**（symbolic 这类 MVP 判不了的题），
        落 NULL 而不是抛异常（旧行为会把整条作答链掐断）。新契约见 ADR-030。
        """
        with TemporaryDirectory() as d:
            s = Store(d)
            s.record_attempt(qid="q1", kid=None, result=self._result("self_reported", True))
            self.assertEqual([r for r in s.list_attempts() if r["qid"] == "q1"][0]["correct"], 1)
            s.record_attempt(qid="q2", kid=None, result=self._result("self_reported", False))
            self.assertEqual([r for r in s.list_attempts() if r["qid"] == "q2"][0]["correct"], 0)
            s.record_attempt(qid="q3", kid=None, result={"verdict": "self_reported"})
            row = [r for r in s.list_attempts() if r["qid"] == "q3"][0]
            self.assertIsNone(row["correct"], "缺自评 = 待自评（NULL），不是 0")
            s.close()

    def test_server_side_timestamp_and_durability(self) -> None:
        with TemporaryDirectory() as d:
            before = time.time()
            s = Store(d)
            s.record_attempt(qid="q1", kid=None, result=self._result("server_true", True),
                             user_ms=1234, device="phone")
            s.close()
            s2 = Store(d)
            rows = s2.list_attempts()
            self.assertEqual(len(rows), 1, "重启后 attempts 不丢")
            self.assertGreaterEqual(rows[0]["ts"], before)
            self.assertLessEqual(rows[0]["ts"], time.time() + 1)
            self.assertEqual(rows[0]["user_ms"], 1234)
            self.assertEqual(rows[0]["device"], "phone")
            s2.close()


class TestQuestions(unittest.TestCase):
    def test_load_and_lookup(self) -> None:
        with TemporaryDirectory() as d:
            s = Store(d)
            n = s.load_questions([
                {"id": "linalg.det.3x3.a", "answer_type": "rational", "answer": "-3",
                 "kid": "c1n1", "difficulty": 2, "type": "blank", "source": "generated",
                 "bundle_version": 1, "gen_params": '{"seed":1}', "stem": "求行列式",
                 "options": None, "analysis": None},
            ])
            self.assertEqual(n, 1)
            self.assertEqual(s.question_count(), 1)
            self.assertEqual(s.get_question("linalg.det.3x3.a"), ("rational", "-3"))
            self.assertIsNone(s.get_question("nope"))
            s.load_kp([{"id": "c1n1", "title": "行列式", "chapter": "c1", "subject": "linalg",
                        "exam": "all", "related": None}])
            self.assertEqual(s.kp_count(), 1)
            s.close()

    def test_question_rows_are_valid_json_ish(self) -> None:
        """灌库的 json 字段必须能被 json.loads 回去（防止半截数据入表）。"""
        with TemporaryDirectory() as d:
            s = Store(d)
            s.load_questions([{"id": "x", "answer_type": "rational", "answer": "1",
                               "gen_params": json.dumps({"seed": 7})}])
            row = s.conn.execute("SELECT gen_params FROM questions WHERE id='x'").fetchone()
            self.assertEqual(json.loads(row["gen_params"]), {"seed": 7})
            s.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
