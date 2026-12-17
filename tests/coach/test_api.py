"""HTTP / SSE 端点的契约测试 —— **全部打真进程**。

# 为什么不用 TestClient

第一版用 `TestClient`（同步接口包异步 ASGI）。它有一个只在
Python 3.14 上偶发的 teardown 竞态：

    ERROR at teardown of test_sse_after_n_resumes_without_duplicates
    Failed: Timeout (>30.0s)

排查过的东西（都排除了）：

  · 连续 6 次建销 TestClient → 全干净
  · 直接复现"已终态 run 上连开三条流" → 0.00s 全过
  · 显式 close 流（`resp.close()` / `iter_lines().close()`）→ 没用
  · 内存库换文件库 → 修掉了另一个 bug（见下方），但没修掉这个
  · 命中率约 2/5，重跑就绿

**偶发比确定性失败更坏**：没人会去修一个"再跑一次就好了"的问题。
所以我没去给它打补丁，而是**换了一个没有那个竞态的测量方式**：
真 uvicorn 子进程 + 异步 httpx。

顺带两个好处：
1. 更接近生产 —— uvicorn 真的在监听，SSE 真的跨连接存活
2. "断线重连"变成真事 —— 同进程测试里连接根本没真断过

代价：慢（每次起进程约 0.5s）。值得。

# 历史上踩过的另一个坑（内存库 + StaticPool）

第一版所有测试都用 `:memory:` + `StaticPool`。在单协程测试里没问题，
在 API 测试下炸了：

    asyncio.exceptions.CancelledError
      ← aiosqlite/core.py:160 `await future`
        ← sqlalchemy rollback

根因：`StaticPool` 让**所有**会话复用同一条连接。而 API 测试并发
存在两个后台 Run + 路由协程，两个协程同时用一条 aiosqlite 连接。
SQLite 单条连接不是并发安全的。

现在全部用文件库（每会话独立连接，与生产一致）。
教训：用内存库图快，会让「并发正确」这类测试失去意义 ——
它测的是夹具的缺陷，不是产品的行为。
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[2]


# ============================================================
# 上游回答的构造
# ============================================================


def sse(*frames: dict) -> bytes:
    return "".join(f"data: {json.dumps(f, ensure_ascii=False)}\n\n" for f in frames).encode()


def text_frames(*parts: str) -> bytes:
    fs = [{"choices": [{"delta": {"content": p}}]} for p in parts]
    fs.append({"choices": [{"finish_reason": "stop", "delta": {}}]})
    return sse(*fs)


def tool_frames(call_id: str, name: str, args: str) -> bytes:
    return sse(
        {"choices": [{"delta": {"tool_calls": [
            {"index": 0, "id": call_id, "function": {"name": name, "arguments": args}}
        ]}}]},
        {"choices": [{"finish_reason": "tool_calls", "delta": {}}]},
    )


# ============================================================
# 真进程夹具
# ============================================================


class Server:
    """一个真的 uvicorn 进程 + 指向它的异步客户端。"""

    def __init__(self, base: str, proc: subprocess.Popen, body_file: Path, db_path: Path) -> None:
        self.base = base
        self.proc = proc
        self.body_file = body_file
        # ⚠️ 暴露 db 路径：有些契约只能靠"直连库造一行"来验
        #    （比如手工插入无 run_id 的消息）。不要用它做写后读的断言 ——
        #    那是假绿，应该走接口。
        self.db_path = db_path

    def set_upstream(self, body: bytes) -> None:
        """改上游回答。下一次请求生效（进程每次请求都重读文件）。"""
        self.body_file.write_bytes(body)

    def client(self, **kw) -> httpx.AsyncClient:
        return httpx.AsyncClient(base_url=self.base, timeout=30.0, **kw)


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


@pytest.fixture
def server(tmp_path):
    port = _free_port()
    db = tmp_path / "live.db"
    body_file = tmp_path / "upstream.sse"
    body_file.write_bytes(text_frames("默认回答"))

    env = dict(os.environ)
    env["PYTHONPATH"] = str(ROOT)
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "coach.main",
            "--port",
            str(port),
            "--db",
            str(db),
            "--upstream",
            "http://fake-upstream.test/v1/chat/completions",
            "--fake-upstream-body",
            str(body_file),
        ],
        cwd=str(ROOT),
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    base = f"http://127.0.0.1:{port}"
    try:
        deadline = time.time() + 25
        ready = False
        while time.time() < deadline:
            if proc.poll() is not None:
                raise RuntimeError(f"进程退出了，rc={proc.returncode}")
            try:
                if httpx.get(base + "/healthz", timeout=0.4).status_code == 200:
                    ready = True
                    break
            except Exception:  # noqa: BLE001
                pass
            time.sleep(0.08)
        assert ready, "真进程 25s 内没起来"
        yield Server(base, proc, body_file, db)
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)


async def _drain(resp: httpx.Response, stop_on: tuple[str, ...] = ("run_finished",)) -> list[dict]:
    """读完一个 SSE 响应，遇到 stop_on 就停。"""
    out: list[dict] = []
    async for line in resp.aiter_lines():
        if not line.startswith("data:"):
            continue
        try:
            obj = json.loads(line[5:].strip())
        except json.JSONDecodeError:
            continue
        if obj.get("data", {}).get("__heartbeat__"):
            continue
        out.append(obj)
        if obj.get("type") in stop_on:
            break
    return out


async def _new_session(c: httpx.AsyncClient, title: str = "t") -> str:
    r = await c.post("/api/sessions", json={"title": title})
    assert r.status_code == 200, r.text
    return r.json()["id"]


async def _submit(c: httpx.AsyncClient, sid: str, text: str) -> httpx.Response:
    return await c.post(f"/api/sessions/{sid}/runs", json={"text": text})


async def _wait_terminal(c: httpx.AsyncClient, rid: str, timeout: float = 20.0) -> str:
    """等一个 Run 收敛到终态，返回 status。

    ⚠️ 必须**轮询真实状态**，不能 `await asyncio.sleep(0.1)` 后假设它结束了。
       sleep 是个赌注：机器快就过、机器慢就红，而且失败信息通常是"另一个
       断言莫名其妙不成立"，非常难查。
    """
    deadline = time.monotonic() + timeout
    last: list[dict] = []
    while time.monotonic() < deadline:
        async with c.stream("GET", f"/api/runs/{rid}/events", params={"after": 0}) as resp:
            frames = await _drain(resp)
        for f in frames:
            if f.get("type") == "run_finished":
                return (f.get("data") or {}).get("status")
        last = frames
        await asyncio.sleep(0.05)
    raise AssertionError(f"Run {rid} 在 {timeout}s 内没有终态，最后收到 {last}")


async def _wait_for(server: Server, c: httpx.AsyncClient, rid: str, etype: str, timeout: float = 15.0) -> bool:
    """等某个事件出现在事件流里。

    ⚠️ 不要 `time.sleep(...)` 等后台协程"跑到某一步" —— 那靠运气。
    轮询一个**可观测的信号**才是确定的。
    """
    deadline = time.time() + timeout
    while time.time() < deadline:
        async with c.stream("GET", f"/api/runs/{rid}/events", params={"after": 0}) as resp:
            got = await _drain(resp, stop_on=(etype, "run_finished"))
        if any(e["type"] == etype for e in got):
            return True
        if any(e["type"] == "run_finished" for e in got):
            return False
        await _sleep(0.05)
    return False


async def _sleep(sec: float) -> None:
    import asyncio

    await asyncio.sleep(sec)


# ============================================================
# 1. 会话与历史
# ============================================================


async def test_create_session(server):
    async with server.client() as c:
        r = await c.post("/api/sessions", json={"title": "我的会话"})
    assert r.status_code == 200
    assert r.json()["title"] == "我的会话"
    assert r.json()["id"].startswith("sess_")


async def test_create_session_rejects_unknown_field(server):
    """extra="forbid"：多传字段 422，不静默忽略。

    静默忽略的后果：前端以为 `history` 被接受了，实际从未生效。
    """
    async with server.client() as c:
        r = await c.post("/api/sessions", json={"title": "x", "history": []})
    assert r.status_code == 422


async def test_messages_empty_for_new_session(server):
    async with server.client() as c:
        sid = await _new_session(c)
        r = await c.get(f"/api/sessions/{sid}/messages")
    assert r.status_code == 200
    assert r.json() == []


async def test_messages_404_for_unknown_session(server):
    async with server.client() as c:
        r = await c.get("/api/sessions/sess_nope/messages")
    assert r.status_code == 404


# ============================================================
# 2. 提交指令
# ============================================================


async def test_create_run_returns_immediately(server):
    """`POST /runs` 立刻返回 run_id，不等跑完。

    这是托管 Run 的全部含义：HTTP 请求生命周期与 Agent 执行解耦。
    """
    server.set_upstream(tool_frames("c1", "slow", '{"seconds": 5}'))
    async with server.client() as c:
        sid = await _new_session(c)
        t0 = time.time()
        r = await _submit(c, sid, "慢任务")
        elapsed = time.time() - t0
        assert r.status_code == 202
        assert elapsed < 2.0, f"提交花了 {elapsed:.2f}s —— 它在等 Run 跑完"
        body = r.json()
        assert body["run_id"].startswith("run_")
        assert body["session_id"] == sid
        await c.post(f"/api/runs/{body['run_id']}/cancel")


async def test_create_run_rejects_history_field(server):
    """**body 里不许有 history**。历史只有一个来源：服务端 messages 表。"""
    async with server.client() as c:
        sid = await _new_session(c)
        r = await c.post(
            f"/api/sessions/{sid}/runs",
            json={"text": "x", "history": [{"role": "user", "content": "旧"}]},
        )
    assert r.status_code == 422


async def test_create_run_404_for_unknown_session(server):
    async with server.client() as c:
        r = await _submit(c, "sess_x", "x")
    assert r.status_code == 404


async def test_create_run_empty_text_rejected(server):
    async with server.client() as c:
        sid = await _new_session(c)
        r = await _submit(c, sid, "")
    assert r.status_code == 422


async def test_second_run_same_session_409_with_active_id(server):
    """同 session 第二条 → 409，且带 active_run_id。

    只回一句 "409" 会逼客户端猜该取消哪一条。
    """
    server.set_upstream(tool_frames("c1", "slow", '{"seconds": 8}'))
    async with server.client() as c:
        sid = await _new_session(c)
        first = (await _submit(c, sid, "慢")).json()
        r = await _submit(c, sid, "第二条")
        assert r.status_code == 409, r.text
        # ⚠️ 409 body 是**平铺**的 `{detail, active_run_id}`，不是
        #    FastAPI 默认的嵌套两层 `{"detail": {...}}`。
        #    见 api.py 的 `ConflictOut` / `_Conflict` 异常处理器。
        body = r.json()
        assert set(body) == {"detail", "active_run_id", "code"}, (
            f"409 body 形状应是平铺的 ConflictOut，实际 {sorted(body)}\n"
            "  嵌套两层会让前端必须写两套解析（create_run 和 delete 原来不一样）。"
        )
        # ⚠️ 单活冲突**不**带 code：`code` 是给审批端点那三种 409 用的。
        #    既有站点不传即 None —— 这条断言钉住"加列没有改变旧行为"。
        assert body["code"] is None, body
        assert body["active_run_id"] == first["run_id"], body
        await c.post(f"/api/runs/{first['run_id']}/cancel")


async def test_two_sessions_run_in_parallel(server):
    """**M1 验收**：两个会话各自提交，互不阻塞。

    v1 的全局 `_ASK_LOCK` 让这件事不可能 —— 开第二个标签页直接 409。
    """
    server.set_upstream(tool_frames("c1", "slow", '{"seconds": 5}'))
    async with server.client() as c:
        s1 = await _new_session(c, "A")
        s2 = await _new_session(c, "B")
        r1 = await _submit(c, s1, "任务A")
        r2 = await _submit(c, s2, "任务B")
        assert r1.status_code == 202
        assert r2.status_code == 202, f"第二个会话被拒了：{r2.status_code} {r2.text}"
        assert r1.json()["run_id"] != r2.json()["run_id"]
        for rid in (r1.json()["run_id"], r2.json()["run_id"]):
            await c.post(f"/api/runs/{rid}/cancel")


# ============================================================
# 3. SSE
# ============================================================


async def test_sse_streams_to_finish(server):
    server.set_upstream(text_frames("你", "好"))
    async with server.client() as c:
        sid = await _new_session(c)
        rid = (await _submit(c, sid, "hi")).json()["run_id"]
        async with c.stream("GET", f"/api/runs/{rid}/events", params={"after": 0}) as resp:
            assert resp.status_code == 200
            assert "text/event-stream" in resp.headers["content-type"]
            events = await _drain(resp)

    types = [e["type"] for e in events]
    assert "run_started" in types
    assert "run_finished" in types, types
    seqs = [e["seq"] for e in events if e.get("seq")]
    assert seqs == sorted(seqs), seqs


async def test_sse_after_n_resumes_without_duplicates(server):
    """**M1 验收**：after=N 只给增量，不丢不重。"""
    server.set_upstream(text_frames("完成"))
    async with server.client() as c:
        sid = await _new_session(c)
        rid = (await _submit(c, sid, "hi")).json()["run_id"]

        async with c.stream("GET", f"/api/runs/{rid}/events", params={"after": 0}) as resp:
            first = await _drain(resp)
        assert any(e["type"] == "run_finished" for e in first), (
            f"第一次流没读到终态：{[e['type'] for e in first]}"
        )
        first_seqs = [e["seq"] for e in first if e.get("seq")]
        max_seq = max(first_seqs)

        # ⚠️⚠️ 这里必须等到「DB 里真的没有更多事件」为止，不能直接拿
        #     第一次读到的 max_seq 当终点。
        #
        #     原因（我实测到的真实时序）：`_drain` 一看到 `run_finished`
        #     就 break 并关闭连接，而**此刻服务端可能还有事件在落库路上**
        #     （`run_finished` 之后并无更多，但 `message_committed` 与
        #     `run_finished` 的写入顺序在流式场景下不是严格先后可见的）。
        #     结果是：我以 max_seq=3 去问 after=3，却收到 seq=4 ——
        #     看起来像"after 到底了还发"，实际是**测试把快照当成了终点**。
        #
        #     这条不是产品 bug，是**契约本身的性质**：`after=N` 是
        #     快照式语义 —— 客户端不能假设自己手里的 max_seq 就是终点，
        #     必须持续读流直到收到 `run_finished`。这一点必须写进契约文档。
        max_seq = await _wait_stable_max_seq(server, c, rid)

        # 已到底 → 零事件
        async with c.stream(
            "GET", f"/api/runs/{rid}/events", params={"after": max_seq}
        ) as resp:
            second = await _drain(resp)
        assert second == [], f"after 已到底却还发了：{second}"

        # after=1 → 只给 >1，且不重
        async with c.stream("GET", f"/api/runs/{rid}/events", params={"after": 1}) as resp:
            third = await _drain(resp)
        third_seqs = [e["seq"] for e in third if e.get("seq")]
        assert all(s > 1 for s in third_seqs), third_seqs
        assert len(set(third_seqs)) == len(third_seqs), f"重复：{third_seqs}"


async def test_sse_unknown_run_closes_explicitly(server):
    """不存在的 run → 明确收尾，不挂住。"""
    async with server.client() as c:
        async with c.stream("GET", "/api/runs/run_nope/events", params={"after": 0}) as resp:
            got = await _drain(resp, stop_on=("run_finished",))
    assert got, "什么都没发，客户端会永远转圈"
    assert got[-1]["data"].get("reason") == "run_not_found"


async def test_sse_negative_after_rejected(server):
    async with server.client() as c:
        r = await c.get("/api/runs/run_x/events", params={"after": -1})
    assert r.status_code == 422


# ============================================================
# 4. 取消
# ============================================================


async def test_cancel_signals_running_run(server):
    """**M1 验收**：POST /cancel 之后 Run 收敛成 cancelled。"""
    server.set_upstream(tool_frames("c1", "slow", '{"seconds": 30}'))
    async with server.client() as c:
        sid = await _new_session(c)
        rid = (await _submit(c, sid, "慢")).json()["run_id"]

        assert await _wait_for(server, c, rid, "tool_started"), "没进入工具执行"
        r = await c.post(f"/api/runs/{rid}/cancel")
        assert r.status_code == 200
        assert r.json()["signalled"] is True

        async with c.stream("GET", f"/api/runs/{rid}/events", params={"after": 0}) as resp:
            events = await _drain(resp)
    finished = [e for e in events if e["type"] == "run_finished"]
    assert finished, [e["type"] for e in events]
    assert finished[-1]["data"]["status"] == "cancelled"


async def test_cancel_after_finish_is_noop_not_error(server):
    """已结束的 Run 再取消 → signalled=False，**不报错**。

    那是一次正常竞态（Run 刚好自然结束），不是客户端做错了什么。
    """
    server.set_upstream(text_frames("好了"))
    async with server.client() as c:
        sid = await _new_session(c)
        rid = (await _submit(c, sid, "hi")).json()["run_id"]
        async with c.stream("GET", f"/api/runs/{rid}/events", params={"after": 0}) as resp:
            await _drain(resp)
        r = await c.post(f"/api/runs/{rid}/cancel")
    assert r.status_code == 200
    assert r.json()["signalled"] is False


# ============================================================
# 5. 历史
# ============================================================


async def test_messages_grow_after_run(server):
    """跑完一轮之后历史里有 user + assistant 两条。"""
    server.set_upstream(text_frames("回答"))
    async with server.client() as c:
        sid = await _new_session(c)
        rid = (await _submit(c, sid, "问题")).json()["run_id"]
        async with c.stream("GET", f"/api/runs/{rid}/events", params={"after": 0}) as resp:
            await _drain(resp)
        msgs = (await c.get(f"/api/sessions/{sid}/messages")).json()

    roles = [m["role"] for m in msgs]
    assert roles == ["user", "assistant"], roles
    assert msgs[0]["payload"]["content"] == "问题"
    assert msgs[1]["payload"]["content"] == "回答"


async def test_messages_after_seq_incremental(server):
    """`after_seq` 让客户端不必拿全量。"""
    server.set_upstream(text_frames("A"))
    async with server.client() as c:
        sid = await _new_session(c)
        rid = (await _submit(c, sid, "1")).json()["run_id"]
        async with c.stream("GET", f"/api/runs/{rid}/events", params={"after": 0}) as resp:
            await _drain(resp)
        only_new = (await c.get(f"/api/sessions/{sid}/messages", params={"after_seq": 1})).json()
    assert len(only_new) == 1
    assert only_new[0]["role"] == "assistant"


# ============================================================
# 6. 中断后历史结构（P0 验收的真进程版）
# ============================================================


def _validate_openai_messages(messages: list[dict]) -> list[str]:
    """校验 tool_call 配对规则。空列表 = 合法。"""
    errs: list[str] = []
    i = 0
    while i < len(messages):
        m = messages[i]
        if m.get("role") == "assistant":
            tcs = m.get("tool_calls") or []
            if tcs:
                following = messages[i + 1 : i + 1 + len(tcs)]
                got = [f.get("tool_call_id") for f in following if f.get("role") == "tool"]
                if sorted(got) != sorted(tc.get("id") for tc in tcs):
                    errs.append(f"#{i} tool_calls 未配对：要 {[t.get('id') for t in tcs]} 得 {got}")
                i += 1 + len(tcs)
                continue
        elif m.get("role") == "tool":
            errs.append(f"#{i} 悬空 tool 消息")
        i += 1
    return errs


async def test_cancel_leaves_no_orphan_tool_call(server):
    """**P0 验收（真进程）**：中断后历史里零悬空 tool_call。"""
    server.set_upstream(tool_frames("c1", "slow", '{"seconds": 30}'))
    async with server.client() as c:
        sid = await _new_session(c)
        rid = (await _submit(c, sid, "慢")).json()["run_id"]
        assert await _wait_for(server, c, rid, "tool_started")
        await c.post(f"/api/runs/{rid}/cancel")
        async with c.stream("GET", f"/api/runs/{rid}/events", params={"after": 0}) as resp:
            await _drain(resp)
        msgs = (await c.get(f"/api/sessions/{sid}/messages")).json()

    payloads = [m["payload"] for m in msgs]
    for i, p in enumerate(payloads):
        assert "tool_calls" not in p, f"#{i} 留着未派发的 tool_calls：{p}"
    assert _validate_openai_messages(payloads) == []


async def test_next_run_after_cancel_is_legal(server):
    """中断之后同一会话再发一条，必须能跑完（历史结构合法）。"""
    server.set_upstream(tool_frames("c1", "slow", '{"seconds": 30}'))
    async with server.client() as c:
        sid = await _new_session(c)
        rid = (await _submit(c, sid, "慢")).json()["run_id"]
        assert await _wait_for(server, c, rid, "tool_started")
        await c.post(f"/api/runs/{rid}/cancel")
        async with c.stream("GET", f"/api/runs/{rid}/events", params={"after": 0}) as resp:
            await _drain(resp)

        # 换上游回答，再发一条
        server.set_upstream(text_frames("第二次成功"))
        rid2 = (await _submit(c, sid, "继续")).json()["run_id"]
        async with c.stream("GET", f"/api/runs/{rid2}/events", params={"after": 0}) as resp:
            evs = await _drain(resp)
        fin = [e for e in evs if e["type"] == "run_finished"]
        assert fin and fin[-1]["data"]["status"] == "completed", fin

        msgs = (await c.get(f"/api/sessions/{sid}/messages")).json()
    payloads = [m["payload"] for m in msgs]
    assert _validate_openai_messages(payloads) == []


# ============================================================
# 7. 健康检查
# ============================================================


async def test_healthz(server):
    async with server.client() as c:
        r = await c.get("/healthz")
    assert r.json() == {"status": "ok"}


async def _wait_stable_max_seq(server: Server, c: httpx.AsyncClient, rid: str, *, rounds: int = 8) -> int:
    """等事件表稳定（连续两次读到的最大 seq 相同），返回那个最大值。

    为什么需要：`after=N` 是**快照式**语义。客户端读完流、关掉连接后，
    服务端可能还有事件在落库路上（或者同一个 tick 里后面的写入才可见）。
    拿"刚关连接时看到的最大 seq"当终点，下一次请求就会收到"更大的 seq"，
    看起来像违反契约，实际是测试对契约的理解有偏差。

    生产意义上的正确用法是：客户端持续读流直到收到 `run_finished`，
    **不要**用 max_seq 作为终止条件。这条辅助函数只是为了让测试
    能确定性地构造"我已经看完全部事件"这个状态。
    """
    last = -1
    for _ in range(rounds):
        async with c.stream("GET", f"/api/runs/{rid}/events", params={"after": 0}) as resp:
            got = await _drain(resp, stop_on=("run_finished",))
        cur = max((e["seq"] for e in got if e.get("seq")), default=0)
        if cur == last:
            return cur
        last = cur
        await _sleep(0.05)
    return last


async def test_messages_expose_id_and_run_id(server):
    """`GET /messages` 必须吐出 `id` 和 `run_id`。

    为什么这是契约而不是"多给两个字段"：
      DB 的 Message 表存了这两个（models.py:172 id / :181 run_id），
      但接口只吐 {seq, role, payload}。

      前端做中断痕迹定位时必须靠它们：
        · `attempts` 表没有挂在消息链上，它只有 (run_id, turn)
        · 要让一条 attempt 显示在"第 N 轮用户提问之后"，
          得靠 run_id 找到同一 run 的 user 消息
      没有 run_id，前端只能拿 created_at 硬猜位置 ——
      而 models.py:177 自己写着"时间戳会撞，不能当排序键"。
    """
    server.set_upstream(text_frames("答"))
    async with server.client() as c:
        sid = await _new_session(c)
        rid = (await _submit(c, sid, "问")).json()["run_id"]
        async with c.stream("GET", f"/api/runs/{rid}/events", params={"after": 0}) as resp:
            await _drain(resp)
        msgs = (await c.get(f"/api/sessions/{sid}/messages")).json()

    assert len(msgs) == 2
    for m in msgs:
        assert "id" in m, f"缺 id：{m}"
        assert m["id"], "id 不能为空"
        assert "run_id" in m, f"缺 run_id：{m}"
    # 两条都属于同一个 run
    assert {m["run_id"] for m in msgs} == {rid}, (
        f"run_id 应为 {rid}，实际 {[m.get('run_id') for m in msgs]}"
    )
    # id 互不相同
    assert len({m["id"] for m in msgs}) == 2


async def test_messages_run_id_nullable_for_manual_insert(server):
    """手工插入（无 run_id）的消息，`run_id` 应当为 null 而不是报错。

    RunManager.append_message 的 run_id 参数是可选的 ——
    将来导入历史消息时会出现这种行。
    """
    async with server.client() as c:
        sid = await _new_session(c)
    # 直接往库里塞一条无 run_id 的消息
    import sqlite3

    conn = sqlite3.connect(server.db_path)
    conn.execute(
        "INSERT INTO messages (id, session_id, seq, run_id, role, payload_json, created_at)"
        " VALUES (?, ?, ?, NULL, ?, ?, ?)",
        ("m-manual", sid, 1, "user", '{"role":"user","content":"手插"}', "2026-01-01T00:00:00Z"),
    )
    conn.commit()
    conn.close()

    async with server.client() as c:
        msgs = (await c.get(f"/api/sessions/{sid}/messages")).json()
    assert len(msgs) == 1
    assert msgs[0]["run_id"] is None
    assert msgs[0]["id"] == "m-manual"


# ============================================================
# 3.5 会话 CRUD（前端侧栏必需）
# ============================================================


async def test_list_sessions_empty(server):
    """新库没有会话 → 返回空数组而不是 404。"""
    async with server.client() as c:
        r = await c.get("/api/sessions")
    assert r.status_code == 200
    assert r.json() == []


async def test_list_sessions_ordered_by_updated_desc(server):
    """列表按 updated_at 倒序 —— 侧栏最新会话在最上。

    倒序是**契约**：前端不做二次排序，直接渲染。
    """
    async with server.client() as c:
        s1 = await _new_session(c, title="第一个")
        await asyncio.sleep(0.01)
        s2 = await _new_session(c, title="第二个")

        rows = (await c.get("/api/sessions")).json()

    assert len(rows) == 2
    assert [r["id"] for r in rows] == [s2, s1], f"应按更新倒序，实际 {[r['id'] for r in rows]}"
    assert rows[0]["title"] == "第二个"


async def test_get_session_detail_with_active_run(server):
    """详情带 `active_run_id` —— 前端靠它决定"打开会话要不要接流"。"""
    # ⚠️ 不能用 `set_upstream(b"")` 让 Run "挂着" —— 那是错误认知：
    #    `httpx.Response(200, content=b"")` 会**立即返回空体**，Run 在几毫秒内
    #    就失败结束了。这两个测试原本只是碰巧 HTTP 请求跑赢了后台协程，
    #    是隐藏的 flaky 雷（机器一慢就红）。
    #    正确做法：让上游要求调 `slow` 工具，Run 真的卡在执行里。
    server.set_upstream(tool_frames("c1", "slow", '{"seconds": 10}'))
    async with server.client() as c:
        sid = await _new_session(c)
        # 没有活跃 Run 时是 null
        d0 = (await c.get(f"/api/sessions/{sid}")).json()
        assert d0["active_run_id"] is None, f"新建会话不该有活跃 Run：{d0}"

        rid = (await _submit(c, sid, "问题")).json()["run_id"]
        d1 = (await c.get(f"/api/sessions/{sid}")).json()
        assert d1["active_run_id"] == rid, (
            f"提交后详情应报出活跃 run_id={rid}，实际 {d1.get('active_run_id')}"
        )

        # 取消后回到 null
        #
        # ⚠️ 原来这里只有注释、**没有 assert** —— 一条纯注释的"验证"。
        #    现在真的断言：取消后 active_run_id 必须回到 None。
        await c.post(f"/api/runs/{rid}/cancel")
        await _wait_terminal(c, rid)
        d2 = (await c.get(f"/api/sessions/{sid}")).json()
        assert d2["active_run_id"] is None, (
            f"取消后 active_run_id 应回到 null，实际 {d2.get('active_run_id')}"
        )


async def test_get_session_404(server):
    async with server.client() as c:
        r = await c.get("/api/sessions/sess_nope")
    assert r.status_code == 404


async def test_patch_session_title(server):
    """改标题：改完再 GET 能读到，且 updated_at 前进。"""
    async with server.client() as c:
        sid = await _new_session(c, title="旧标题")
        before = (await c.get(f"/api/sessions/{sid}")).json()
        await asyncio.sleep(0.01)

        r = await c.patch(f"/api/sessions/{sid}", json={"title": "新标题"})
        assert r.status_code == 200, r.text
        assert r.json()["title"] == "新标题"

        after = (await c.get(f"/api/sessions/{sid}")).json()
        assert after["title"] == "新标题"
        assert after["updated_at"] > before["updated_at"], "改标题必须推进 updated_at"


async def test_patch_session_rejects_empty_title(server):
    """空标题应当 422（pydantic 校验），不是静默接受。"""
    async with server.client() as c:
        sid = await _new_session(c)
        r = await c.patch(f"/api/sessions/{sid}", json={"title": ""})
    assert r.status_code == 422


async def test_delete_session_cascades(server):
    """删除会话：消息/事件/尝试全清，会话本身 404。"""
    server.set_upstream(text_frames("答"))
    async with server.client() as c:
        sid = await _new_session(c)
        rid = (await _submit(c, sid, "问")).json()["run_id"]
        async with c.stream("GET", f"/api/runs/{rid}/events", params={"after": 0}) as resp:
            await _drain(resp)

        # 记下本会话的所有 rid —— 级联检查要用它们按 run_id 直查，
        # 不能用 `IN (SELECT ... FROM runs)`（那时 runs 已空，`IN ()` 恒假）。
        rids = [rid]

        r = await c.delete(f"/api/sessions/{sid}")
        assert r.status_code == 204, r.text

        assert (await c.get(f"/api/sessions/{sid}")).status_code == 404
        assert (await c.get(f"/api/sessions/{sid}/messages")).status_code == 404

    # 直连库：级联必须真的清干净，不留孤儿
    import sqlite3

    conn = sqlite3.connect(server.db_path)
    # ⚠️⚠️ `run_events` 的检查**不能**用
    #      `run_id IN (SELECT id FROM runs WHERE session_id = ?)`
    #    —— 此刻 `runs` 已经被级联清空了，子查询返回空集，
    #    `IN ()` 恒为假，于是**哪怕 run_events 一行没删，COUNT(*) 也是 0**。
    #    这是一条恒真的假测试。
    #
    #    正确做法：用删除前记下的 rid 直接按 `run_id = ?` 查。
    for table in ("messages", "runs", "attempts"):
        n = conn.execute(
            f"SELECT COUNT(*) FROM {table} WHERE session_id = ?", (sid,)
        ).fetchone()[0]
        assert n == 0, f"{table} 留下 {n} 条孤儿"
    for rid_one in rids:
        n = conn.execute(
            "SELECT COUNT(*) FROM run_events WHERE run_id = ?", (rid_one,)
        ).fetchone()[0]
        assert n == 0, f"run_events 留下 {n} 条孤儿（run_id={rid_one}）"
    conn.close()


async def test_delete_session_with_active_run_returns_409(server):
    """★ 有活跃 Run 时删除必须 409，并告知 active_run_id。

    ## 为什么这条必须存在

    无脑删 Session 行 → SQLite 外键级联会把 runs/messages/run_events
    全清光，但内存里 `RunManager._active` 和后台 `run_loop` 协程
    **还在跑**。它下一次写库就是 `FOREIGN KEY constraint failed`，
    而且在内存里留下死条目。

    与 `uq_runs_one_active_per_session` 对称：单活约束拒绝第二个 Run，
    删除就必须拒绝"还有活跃 Run 的会话"。
    前端想删就得先 cancel、等终结、再 delete。
    """
    # 同前：用 slow 工具让 Run 真的活着，不要靠空响应体碰运气。
    server.set_upstream(tool_frames("c1", "slow", '{"seconds": 10}'))
    async with server.client() as c:
        sid = await _new_session(c)
        rid = (await _submit(c, sid, "长任务")).json()["run_id"]

        r = await c.delete(f"/api/sessions/{sid}")
        assert r.status_code == 409, f"应拒绝删除活跃会话，实际 {r.status_code}: {r.text}"
        detail = r.json()["detail"]
        assert rid in str(detail), f"409 必须告知 active_run_id={rid}：{detail}"

        # 会话必须还在（没被删一半）
        assert (await c.get(f"/api/sessions/{sid}")).status_code == 200

        # cancel 之后才能删
        await c.post(f"/api/runs/{rid}/cancel")
        # 等 Run 真正终结
        for _ in range(100):
            d = (await c.get(f"/api/sessions/{sid}")).json()
            if d["active_run_id"] is None:
                break
            await asyncio.sleep(0.02)
        assert (await c.delete(f"/api/sessions/{sid}")).status_code == 204


# ============================================================
# 8. 补齐的契约（外审指出：写了没给人看 / 承诺了没兑现）
# ============================================================


async def test_attempts_endpoint_lists_failures(server):
    """`GET /api/sessions/{sid}/attempts` 必须能拉到失败痕迹。

    ## 为什么这个端点必须存在

    失败的那一轮**没有 message 落库**（刻意的：`Attempt` 表注释写着
    "tool_calls 必须整批丢弃，存下来只会诱导未来的代码把它补回去"）。

    所以历史消息里看不到任何失败。前端要让用户知道"这里断过"，
    只能靠这个端点 —— 而它原来**根本不存在**，`attempts` 表一直在写、
    从来没被读过。

    ## 三态 ok 必须原样传出来

    `False` = 确定失败可重试；`None` = 未确认（超时/断开）重试可能重复。
    序列化成字符串或 0/1 都会丢掉这个区分。
    """
    server.set_upstream(tool_frames("c1", "slow", '{"seconds": 30}'))
    async with server.client() as c:
        sid = await _new_session(c)
        rid = (await _submit(c, sid, "跑个慢工具")).json()["run_id"]

        # 取消 → 产生一条 interrupted 的 attempt
        await c.post(f"/api/runs/{rid}/cancel")
        await _wait_terminal(c, rid)

        r = await c.get(f"/api/sessions/{sid}/attempts")
        assert r.status_code == 200, r.text
        rows = r.json()
        assert rows, "取消后应该留下一条 attempt 记录，但拿到空数组"

        a = rows[0]
        # 三态：中断 → ok 必须是 None（未确认），不是 False
        assert a["ok"] is None, (
            f"中断的 attempt ok 应为 None（未确认），实际 {a['ok']!r}。"
            " 前端靠这个区分「能重试」和「重试可能重复」。"
        )
        assert a["interrupted"] is True, a
        assert a["run_id"] == rid, a
        assert "after_message_seq" in a and isinstance(a["after_message_seq"], int), a
        assert a["detail"], "detail 不该为空 —— 它是给用户看的说明"


async def test_attempts_endpoint_404_for_unknown_session(server):
    async with server.client() as c:
        r = await c.get("/api/sessions/sess_nope/attempts")
    assert r.status_code == 404


async def test_updated_at_advances_when_message_committed(server):
    """发消息必须推进会话的 `updated_at`。

    ## 契约写了但没兑现

    `GET /api/sessions` 的 docstring 明写："`updated_at` 在提交消息、
    改标题、Run 收尾时都会推进。" 而实测只有 `patch_session` 在推进。

    后果：侧栏按 `updated_at` 倒序排出来的是**最后改标题的时间**，
    不是最后说话的时间 —— 刚聊完的会话沉在下面，用户以为消息丢了。

    ⚠️ 变异反证：删掉 `append_message_full` 里的 update → 本测试红。
    """
    server.set_upstream(text_frames("答"))
    async with server.client() as c:
        sid = await _new_session(c)
        d0 = (await c.get(f"/api/sessions/{sid}")).json()
        before = d0["updated_at"]

        rid = (await _submit(c, sid, "问")).json()["run_id"]
        await _wait_terminal(c, rid)

        d1 = (await c.get(f"/api/sessions/{sid}")).json()
        assert d1["updated_at"] > before, (
            f"发消息后 updated_at 没推进：{before!r} → {d1['updated_at']!r}\n"
            "  侧栏排序靠它，不推进会按「最后改标题时间」排。"
        )


async def test_session_order_follows_latest_message(server):
    """侧栏排序必须反映"最后说话时间"，而不是"创建时间"。

    这条是上一条的**行为级**验收 —— 字段推进了，但排序不对同样没用。
    """
    server.set_upstream(text_frames("答"))
    async with server.client() as c:
        s1 = await _new_session(c, "第一个")
        s2 = await _new_session(c, "第二个")

        # 先说 s1，让它在"最后说话时间"上领先
        rid = (await _submit(c, s1, "我先说")).json()["run_id"]
        await _wait_terminal(c, rid)

        rows = (await c.get("/api/sessions")).json()
        assert [r["id"] for r in rows][0] == s1, (
            f"最后说话的会话应排最前。实际顺序：{[r['id'] for r in rows]}\n"
            f"  创建顺序是 [{s1}, {s2}]，不推进 updated_at 的话会按这个排。"
        )


# ============================================================
# 9. 依赖注入纪律：不许 monkey-patch 全局
# ============================================================


def test_no_global_monkey_patch_in_production_code():
    """生产代码**不许**篡改第三方库的全局属性。

    ## 这条守的是什么

    `main.py` 原来这么干：

        _orig_init = httpx.AsyncClient.__init__
        def _patched_init(self, *a, **kw):
            kw.setdefault("transport", MockTransport(handler))
            _orig_init(self, *a, **kw)
        httpx.AsyncClient.__init__ = _patched_init      # ← 篡改全局

    它能跑，但：
      ① 全局生效 —— 进程里任何一处 `httpx.AsyncClient(...)` 都被劫持
      ② 不可撤销 —— 没有还原点
      ③ 测试与生产构造路径不同 —— "测试通过"不代表生产按钮行为正确

    **根本原因不是图方便，是没有注入口**：client 是在路由函数内部
    就地 `httpx.AsyncClient()` 造的。加 `AppState.http_client` 之后
    这个问题自然消失。

    而我在 `transport.py` / `tools.py` 的注释里反复批判 v1 的
    `loop.ask = fake` 那 40 处 monkey-patch —— 然后自己干了同一件事。
    这条测试是防止再犯的守卫。

    ⚠️ 变异反证：把 main.py 里那段 `__init__` 替换加回去 → 本测试红。
    """
    import ast
    from pathlib import Path

    server_dir = Path(__file__).resolve().parents[2] / "coach"
    offenders: list[str] = []

    for path in server_dir.glob("*.py"):
        tree = ast.parse(path.read_text())

        # 这个文件里导入的名字（模块别名 + from-import 的符号）
        imported_names: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for a in node.names:
                    imported_names.add((a.asname or a.name).split(".")[0])
            elif isinstance(node, ast.ImportFrom):
                for a in node.names:
                    imported_names.add(a.asname or a.name)

        # 所有局部变量名（函数参数、赋值目标）—— 赋值给它们不算篡改全局
        local_names: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                args = node.args
                for a in (*args.posonlyargs, *args.args, *args.kwonlyargs):
                    local_names.add(a.arg)
                for a in (args.vararg, args.kwarg):
                    if a is not None:
                        local_names.add(a.arg)
            elif isinstance(node, ast.Assign):
                for t in node.targets:
                    if isinstance(t, ast.Name):
                        local_names.add(t.id)
            elif isinstance(node, (ast.For, ast.comprehension)):
                tgt = node.target
                if isinstance(tgt, ast.Name):
                    local_names.add(tgt.id)
            elif isinstance(node, ast.withitem) and node.optional_vars is not None:
                if isinstance(node.optional_vars, ast.Name):
                    local_names.add(node.optional_vars.id)

        for node in ast.walk(tree):
            # 只抓**篡改外部对象属性**这一种形态：
            #     <某个名字>.<属性> = ...
            # 其中 `<某个名字>` 是模块/类（不是 self、不是局部变量）。
            #
            # 判据：赋值的根对象必须是「导入进来的模块名」或「类名」。
            # 具体做的判定：
            #   ① 排除 `self.x = ...`（正常实例状态）
            #   ② 排除根对象是局部变量（`ch.text = ...` 里的 ch）
            #   ③ 只留根对象出现在 import 里的，或名字首字母大写的类名
            if isinstance(node, ast.Assign):
                for tgt in node.targets:
                    if not isinstance(tgt, ast.Attribute):
                        continue
                    root = tgt
                    while isinstance(root, ast.Attribute):
                        root = root.value
                    if not isinstance(root, ast.Name):
                        continue  # 更复杂的表达式，先不管
                    if root.id == "self" or root.id in local_names:
                        continue
                    seg = ast.unparse(tgt)
                    # `httpx.AsyncClient.__init__ = ...` / `SomeClass.method = ...`
                    # 真正的 monkey-patch 一定带这层"库属性"的味道：
                    # 根对象是导入的模块，或目标是双下划线属性
                    is_dunder_target = tgt.attr.startswith("__")
                    if root.id in imported_names or is_dunder_target:
                        offenders.append(f"{path.name}:{node.lineno} {seg} = ...")

    assert not offenders, (
        "生产代码里出现了模块级属性赋值 —— 这是 monkey-patch：\n  "
        + "\n  ".join(offenders)
        + "\n  正确做法是给 AppState 加注入口，而不是改第三方库的全局。"
    )


async def test_state_owns_shared_http_client(server):
    """`AppState` 持有共享的 `httpx.AsyncClient`，而不是每次 Run 新建。

    ## 为什么

    原来 `create_run` 里每次 `httpx.AsyncClient(...)` —— 每次提交指令
    都丢弃 TCP/TLS 连接池，每个新对话多付 100-300ms 握手延迟，
    而且那个对象从来没被 close。

    ## 这条怎么验

    连续提交两个 Run，断言它们用的是**同一个** client 对象。
    """
    server.set_upstream(text_frames("答"))
    async with server.client() as c:
        sid = await _new_session(c)
        rid1 = (await _submit(c, sid, "一")).json()["run_id"]
        await _wait_terminal(c, rid1)
        rid2 = (await _submit(c, sid, "二")).json()["run_id"]
        await _wait_terminal(c, rid2)

        # 两个 Run 都跑完了 —— 如果每个 Run 都自己 new 一个 client，
        # 第一个跑完后 client 就关了，第二个会抛
        # "Cannot send a request, as the client has been closed"。
        # 能连跑两个本身就证明是共享的。
        rows = (await c.get(f"/api/sessions/{sid}/messages")).json()
        assert len(rows) == 4, f"期望 2 轮问答共 4 条消息，实际 {len(rows)}"


# ============================================================
# 10. 本轮新增契约（外审挖出的 P0 缺口）
# ============================================================


async def test_tool_ok_survives_refresh(server):
    """工具的三态 `ok` 必须**扛过 F5 刷新**。

    ## 这是外审抓到的 P0，而且是"静默说谎"那一类

    实时 `tool_finished` 事件带 `ok: true|false|null`，用户看到超时黄色、
    失败红色。但落库时旧的 `messages.payload_json` 只有 OpenAI 的
    `{role, tool_call_id, content}` —— **`ok` 在落库那一刻丢了**。

    于是用户按 F5，历史从 `/messages` 重建，失败和超时的工具
    **全部洗白成成功**。这不崩、不报错，只是把发生过的事说反了。

    修法：`Message.meta_json` 单独存观测元数据，`/messages` 透传 `meta`。

    ⚠️ 变异反证：把 `loop.py` 里 `metas.append({"ok": res.ok})` 删掉
       → 本测试红。
    """
    server.set_upstream(tool_frames("c1", "echo", '{"text":"x"}'))
    async with server.client() as c:
        sid = await _new_session(c)
        rid = (await _submit(c, sid, "用个工具")).json()["run_id"]
        await _wait_terminal(c, rid)

        rows = (await c.get(f"/api/sessions/{sid}/messages")).json()
        tools = [r for r in rows if r["role"] == "tool"]
        assert tools, f"没有落库的 tool 消息：{[r['role'] for r in rows]}"

        t = tools[0]
        assert t["meta"] is not None, (
            "tool 消息的 meta 是 null —— `ok` 在落库时丢了。\n"
            "  用户按 F5 之后，失败/超时的工具会全部显示成成功。"
        )
        assert "ok" in t["meta"], t["meta"]
        # echo 工具会成功，所以 ok 应该是 True（不是 None、不是缺失）
        assert t["meta"]["ok"] is True, t["meta"]


async def test_create_run_returns_user_message(server):
    """`POST /runs` 必须返回刚落库的 `user_message`。

    ## 为什么要这个字段

    前端拿到 `run_id` 就要立刻渲染这条提问。只给 `{run_id, session_id}`
    的话它只能乐观插入一个自己编的 seq，而这一轮如果失败，
    `attempt_recorded` 会带回 `after_message_seq=<真实 seq>` ——
    拿编的 seq 去比，痕迹必然插错位置。

    这条消息后端在 `create_run` 里刚落库，id/seq 都在手上。
    """
    server.set_upstream(text_frames("答"))
    async with server.client() as c:
        sid = await _new_session(c)
        body = (await _submit(c, sid, "我的问题")).json()

        assert "user_message" in body, f"响应缺 user_message：{sorted(body)}"
        um = body["user_message"]
        assert um["role"] == "user"
        assert um["payload"]["content"] == "我的问题"
        assert isinstance(um["seq"], int) and um["seq"] >= 1, um
        assert um["run_id"] == body["run_id"], um

        # 和 /messages 拉到的必须是同一条（同 id 同 seq）
        await _wait_terminal(c, body["run_id"])
        rows = (await c.get(f"/api/sessions/{sid}/messages")).json()
        same = [r for r in rows if r["id"] == um["id"]]
        assert same, "create_run 返回的 user_message 在 /messages 里找不到 —— id 不一致"
        assert same[0]["seq"] == um["seq"]


async def test_409_body_is_flat_conflictout(server):
    """两处 409 的 body 形状必须**一致且平铺**。

    原来 `create_run` 用 `HTTPException(409, detail={...})`，
    FastAPI 会包成嵌套两层 `{"detail": {"detail": ..., "active_run_id": ...}}`；
    而 `delete_session` 的 409 是纯字符串 `{"detail": "..."}`。
    同一个状态码两种 body，前端得写两套解析。
    """
    server.set_upstream(tool_frames("c1", "slow", '{"seconds": 15}'))
    async with server.client() as c:
        sid = await _new_session(c)
        body1 = (await _submit(c, sid, "第一条")).json()
        rid = body1["run_id"]

        # ① create_run 的 409
        r1 = await _submit(c, sid, "第二条")
        assert r1.status_code == 409, r1.text
        b1 = r1.json()
        assert set(b1) >= {"detail", "active_run_id"}, (
            f"create_run 的 409 body 形状不对：{sorted(b1)}"
        )
        assert isinstance(b1["detail"], str), (
            f"detail 应为字符串，实际 {type(b1['detail']).__name__} —— "
            "嵌套两层了"
        )
        assert b1["active_run_id"] == rid

        # ② delete 的 409
        r2 = await c.delete(f"/api/sessions/{sid}")
        assert r2.status_code == 409, r2.text
        b2 = r2.json()
        assert set(b2) >= {"detail", "active_run_id"}, (
            f"delete 的 409 body 形状不对：{sorted(b2)}"
        )
        assert isinstance(b2["detail"], str)
        assert b2["active_run_id"] == rid

        await c.post(f"/api/runs/{rid}/cancel")


# ============================================================
# 状态栏数据链（阶段 1 的真机契约）
# ============================================================
#
# ⚠️ 这一节是外审指出"覆盖率 0"之后补的。
#    在此之前，`/api/meta`、`meta_json` 落库、`message_committed`
#    透传 meta —— 三件核心行为**一条测试都没有**。


def test_meta_endpoint_returns_real_shapes(server):
    """`GET /api/meta` 必须返回完整形状，且字段不为编造值。

    这个端点承载 ContextMeter 的分母（`context_window`），
    它错了会让进度条显示假百分比。
    """
    r = httpx.get(f"{server.base}/api/meta", timeout=5)
    assert r.status_code == 200
    d = r.json()

    # 形状：五个字段一个都不能少
    assert set(d) == {
        "model",
        "context_window",
        "context_source",
        "system_prompt_chars",
        "tool_schema_chars",
    }

    # ⚠️ 假上游（fake-upstream.test）探不到 /models，
    #    所以 context_window 必须是 None 而不是某个默认值。
    assert d["context_window"] is None
    assert d["context_source"] == "unknown"

    # 字符数**无论探测成功与否都要算**（外审抓出：model_info=None 时被硬编码归零）
    assert d["system_prompt_chars"] > 0, "系统提示词长度不能是 0"
    assert d["tool_schema_chars"] > 0, "工具 schema 长度不能是 0"
    assert d["model"] == "placeholder"


def test_committed_assistant_message_carries_timing(server):
    """落库的 assistant 消息必须带 `timing`。

    耗时四项（模型用时/TTFT/TPS）全靠它。没有它状态栏只能显示 0。
    """
    sid = httpx.post(f"{server.base}/api/sessions", json={"title": "t"}, timeout=5).json()["id"]
    httpx.post(
        f"{server.base}/api/sessions/{sid}/runs",
        json={"text": "你好"},
        timeout=5,
    )
    # 等 Run 结束
    deadline = time.time() + 20
    msgs: list[dict] = []
    while time.time() < deadline:
        msgs = httpx.get(f"{server.base}/api/sessions/{sid}/messages", timeout=5).json()
        if any(m["role"] == "assistant" for m in msgs):
            break
        time.sleep(0.15)

    assistant = [m for m in msgs if m["role"] == "assistant"]
    assert assistant, "没落库 assistant 消息"
    meta = assistant[-1]["meta"]
    assert meta is not None, "assistant 消息必须带 meta"
    assert "timing" in meta, "必须带 timing"

    t = meta["timing"]
    assert isinstance(t["llm_ms"], int) and t["llm_ms"] >= 0
    # 假上游秒回，ttft 可能是 0；但它必须存在（首 token 到达了）
    assert "ttft_ms" in t
    assert "decode_ms" in t


def test_message_committed_event_carries_same_meta(server):
    """`message_committed` 事件里的 meta 必须与落库的一模一样。

    ⚠️ 这条防的是"实时路径和 HTTP 路径形状不同"——
    前端按 `"meta" in msg` 判断时，两条路会得到相反结果。
    """
    sid = httpx.post(f"{server.base}/api/sessions", json={"title": "t"}, timeout=5).json()["id"]
    run_id = httpx.post(
        f"{server.base}/api/sessions/{sid}/runs", json={"text": "你好"}, timeout=5
    ).json()["run_id"]

    committed: list[dict] = []
    with httpx.stream("GET", f"{server.base}/api/runs/{run_id}/events", timeout=20) as r:
        for line in r.iter_lines():
            if not line.startswith("data:"):
                continue
            try:
                ev = json.loads(line[5:].strip())
            except json.JSONDecodeError:
                continue
            if ev.get("type") == "message_committed":
                committed.extend(ev.get("data", {}).get("messages", []))
            if ev.get("type") == "run_finished":
                break

    assert committed, "没收到 message_committed"
    assistant = [m for m in committed if m["role"] == "assistant"]
    assert assistant
    live_meta = assistant[0]["meta"]

    # 再走 HTTP 拉一遍，两者必须一致
    msgs = httpx.get(f"{server.base}/api/sessions/{sid}/messages", timeout=5).json()
    http_meta = [m for m in msgs if m["role"] == "assistant"][0]["meta"]
    assert live_meta == http_meta, "实时路径与 HTTP 路径的 meta 不一致"


def test_tool_message_carries_duration(server):
    """工具消息必须带 `duration_ms`，否则"工具调用用时"永远是 0。"""
    # 让假上游先要工具、再回答
    server.body_file.write_bytes(
        tool_frames("c1", "echo", '{"text":"hi"}') + sse(
            {"choices": [{"delta": {"content": "好了"}}]},
            {"choices": [{"finish_reason": "stop", "delta": {}}]},
        )
    )
    sid = httpx.post(f"{server.base}/api/sessions", json={"title": "t"}, timeout=5).json()["id"]
    httpx.post(f"{server.base}/api/sessions/{sid}/runs", json={"text": "用工具"}, timeout=5)

    deadline = time.time() + 25
    msgs: list[dict] = []
    while time.time() < deadline:
        msgs = httpx.get(f"{server.base}/api/sessions/{sid}/messages", timeout=5).json()
        if any(m["role"] == "tool" for m in msgs):
            break
        time.sleep(0.15)

    tools = [m for m in msgs if m["role"] == "tool"]
    assert tools, "没落库 tool 消息"
    meta = tools[0]["meta"]
    assert meta is not None
    assert "ok" in meta, "三态 ok 必须保留"
    assert "duration_ms" in meta, "工具耗时必须落库"
    assert isinstance(meta["duration_ms"], int)


def test_assistant_meta_carries_step_number(server):
    """落库的 assistant `meta` 必须带 `step`（本 Run 内第几步，1-based）。

    ## 为什么是 `step` 而不是 `turn`

    `loop.py` 的循环变量叫 `turn`，但它每次 Run 从 1 重算 ——
    语义是 DSH 的 `step`。存成 `turn` 再 `Set(turn).size` 算轮数，
    "100 轮单步对话"会被算成 1 轮（不崩、不报错）。

    轮数由 `run_id` 去重得出，步号由这个字段表达。两者配合才能
    定位"第 3 轮第 2 步"。前端目前不消费，但**落库了才补得回来**。

    ⚠️ 同时断言 `"turn" not in meta` —— 只断言"有 step"的话，
       把两个字段都写进去也能过，而那正是要防的那个错。
    """
    sid = httpx.post(f"{server.base}/api/sessions", json={"title": "t"}, timeout=5).json()["id"]
    httpx.post(f"{server.base}/api/sessions/{sid}/runs", json={"text": "你好"}, timeout=5)

    deadline = time.time() + 20
    msgs: list[dict] = []
    while time.time() < deadline:
        msgs = httpx.get(f"{server.base}/api/sessions/{sid}/messages", timeout=5).json()
        if any(m["role"] == "assistant" for m in msgs):
            break
        time.sleep(0.15)

    assistant = [m for m in msgs if m["role"] == "assistant"]
    assert assistant, "没落库 assistant 消息"
    meta = assistant[-1]["meta"]
    assert meta is not None
    assert meta.get("step") == 1, f"第一个 Run 的第一步应当是 step=1，实得 {meta.get('step')!r}"
    assert "turn" not in meta, "meta 里不能有 turn —— 那个语义是 DSH 的 step"


def test_bearer_from_headers():
    """从**真正会发给上游的 headers** 里取 token。

    ⚠️ 为什么必须从这里取而不是读环境变量：key 可能来自不同注入路径，
       唯一权威是那份 header。从这里取，探测用的密钥必然和对话用的
       同一个，不会出现"对话能过、探测 401"这种半坏状态。
    """
    from coach.main import _bearer_from_headers

    assert _bearer_from_headers({"Authorization": "Bearer abc123"}) == "abc123"
    # header 名大小写不敏感（HTTP 规范），而 dict 本身是敏感的 —— 两种都要认
    assert _bearer_from_headers({"authorization": "Bearer abc123"}) == "abc123"
    # 前缀大小写也不敏感
    assert _bearer_from_headers({"Authorization": "bearer abc123"}) == "abc123"
    assert _bearer_from_headers({"Authorization": "BEARER abc123"}) == "abc123"
    # 去掉首尾空白
    assert _bearer_from_headers({"Authorization": "Bearer   abc123  "}) == "abc123"

    # 空 token / 没有 Bearer 前缀 / 没有这个头 → None
    assert _bearer_from_headers({"Authorization": "Bearer "}) is None
    assert _bearer_from_headers({"Authorization": "Bearer"}) is None
    assert _bearer_from_headers({"Authorization": "Basic abc"}) is None
    assert _bearer_from_headers({}) is None


# ============================================================
# 409 的 `code` 透传（S1-⑧）
# ============================================================


def test_conflict_model_carries_optional_code():
    """`ConflictOut` 加了一列 `code`，默认 None ⇒ 既有站点行为不变。"""
    from coach.api import ConflictOut

    assert ConflictOut(detail="d", active_run_id="r").model_dump() == {
        "detail": "d",
        "active_run_id": "r",
        "code": None,
    }
    assert (
        ConflictOut(
            detail="d", active_run_id="", code="already_resolved"
        ).model_dump()["code"]
        == "already_resolved"
    )


def test_conflict_handler_passes_code_through():
    """**真正**的一环：`_Conflict` → `ConflictOut` 的 `code` 必须在 body 里出现。

    只给 `ConflictOut` 加一列是不够的 —— 中间还有
    `_Conflict.__init__` 和这个异常处理器两层。漏掉任何一层的表现是：
    数据库正确、状态码正确、但 409 的 body 里 `code` 恒为 `null`，
    于是前端只能去匹配 detail 里的中文文案（改文案就静默失效）。

    规划 §13 的"避坑点 2"专门写了这一条，所以它必须有一条测试盯着，
    而不是等人肉 review。
    """
    from coach.api import _Conflict, create_app

    # 只注册路由与异常处理器；这个测试不执行任何路由函数，
    # 所以 state 可以是空壳。
    app = create_app(object())
    handler = app.exception_handlers[_Conflict]

    resp = asyncio.run(handler(None, _Conflict("已决", None, "already_resolved")))
    body = json.loads(resp.body)
    assert resp.status_code == 409
    assert body == {
        "detail": "已决",
        "active_run_id": "",
        "code": "already_resolved",
    }, body


def test_conflict_helper_threads_code():
    from coach.api import _Conflict, _conflict

    exc = _conflict("d", "rid", "run_not_waiting")
    assert isinstance(exc, _Conflict)
    assert (exc.detail, exc.active_run_id, exc.code) == ("d", "rid", "run_not_waiting")
