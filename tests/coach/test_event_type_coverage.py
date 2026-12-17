"""白名单 vs 生产者的双向对齐检查（v1 翻过两次的地方）。

## 为什么需要这个

`PERSISTED_EVENT_TYPES` 里列了 9 类事件。但**"列在集合里"和"真的有人发"是两件事**。

v1 的血账：
  · `answer`  声明了很久 → `loop.py` 从来没 emit 过（后来补上）
  · `error`   声明了很久 → 从来没 emit 过（后来删掉）

后果不是报错。后果是前端写了一段**永不执行**的 `switch` 分支，
而且它看起来像"已实现"。**缺功能会有人去找，假实现不会。**

## 这个检查怎么工作

扫 `coach/` 下的生产代码（排除本测试和 events.py 的声明本身），
用 AST 找 `log.append(` / `emit_transient(` / `Event(` 的**第一个参数**
如果是字符串字面量，收集起来。然后双向比对：

  · 声明了但没有生产者   → 红（假实现风险）
  · 有生产者但没声明     → 红（Event.__post_init__ 会抛，但提前发现更好）

## 已知不能自动判定的部分

有些事件的类型是**变量**（比如按状态机计算的 type）。这类不参与
自动比对，但必须显式列在 `_DYNAMIC_PRODUCERS` 里并说明原因 ——
否则"扫不到"和"没有"无法区分，正是 v1 的老问题。
"""

from __future__ import annotations

import ast
import pathlib

from coach.events import PERSISTED_EVENT_TYPES, TRANSIENT_EVENT_TYPES

SERVER_DIR = pathlib.Path(__file__).resolve().parents[2] / "coach"

# 类型来自变量的生产点。逐条写明为什么不能静态判定。
_DYNAMIC_PRODUCERS: dict[str, str] = {
    # 目前没有。加之前必须能回答："为什么这里的 type 不能是字面量？"
}

# ⚠️⚠️ 已声明、但生产者在**后续里程碑**的事件。
#
# 这张表不是"豁免名单"—— 它是**带截止日期的欠账表**。
# 每一条都必须写：属于哪个里程碑、为什么现在做不了。
# 加进来的代价是显式的：这份清单本身是可读的，评审能一条条问
# "这个真该等吗"。而把它们从白名单里删掉再在 M2 加回来的代价更小 ——
# 那才是默认做法。留在这里的，必须能说服人。
#
# 判据：如果一类事件**在 M1 有明确的语义位置**（只是还没写到），留下；
# 如果它连 M1 的状态机里都不该出现，就该删掉。
_PENDING_PRODUCERS: dict[str, str] = {
    # approval_requested / approval_resolved 已从这张表划掉 ——
    #   `RunManager.request_approval` / `resolve_approval` 接上了生产者（S1-⑤）。
    #   这是 `test_pending_producers_are_not_stale` 逼出来的：欠账表和
    #   "已还"在文件里不能长得一模一样。
    # stream_snapshot 已划掉 —— api.py 的 SSE 端点接上了生产者。
    # notice 也已划掉 —— 慢订阅者被踢时 `replay_then_live` 会发
    #   {"reason": "slow_consumer_dropped"}，明确告诉客户端"不是 Run 结束了，
    #   是你太慢，请带 after 重连"。
    # 这三次都是 test_pending_producers_are_not_stale 抓到的（它红了）。
}


# 函数名 → "事件类型字面量"在位置参数里的**下标**。
#
# ⚠️ 这张表的每一格都必须对。抄错一格不会报错，只会**静默漏扫**：
#    某个类型在结果里消失，然后 test_every_declared_type_has_producer
#    报"某事件没有生产者"—— 而它的生产者明明就在那儿。报错信息会把你
#    带到完全错误的方向。
#
# 加新原语时必须同时加进来。`_scan_literal_emit_types` 的文档里写着原因，
# `test_scanner_itself_works` 会对这里每一格做正向验证。
_EMIT_CALL_TYPE_ARG_INDEX: dict[str, int] = {
    "append": 1,          # append(run_id, "type", data)
    "emit_transient": 1,  # emit_transient(run_id, "type", data)
    "append_in": 2,       # append_in(session, run_id, "type", data, *, seq=…)
    "build_event": 2,     # build_event(run_id, seq, "type", data)
}


def _scan_literal_emit_types(root: pathlib.Path) -> dict[str, list[str]]:
    """扫出所有 `xxx.append(run, "type", ...)` / `emit_transient(run, "type", ...)`
    以及 `Event(type="x")` 里第一/关键字参数为字符串字面量的类型。

    返回 {type: [文件:行, ...]}。
    """
    found: dict[str, list[str]] = {}
    for path in sorted(root.rglob("*.py")):
        if "tests" in path.parts:
            continue
        src = path.read_text(encoding="utf-8")
        try:
            tree = ast.parse(src)
        except SyntaxError:  # pragma: no cover
            continue

        def record(t: str, line: int) -> None:
            found.setdefault(t, []).append(f"{path.name}:{line}")

        # ⚠️ events.py 曾经被整个跳过 —— 于是 `stream_snapshot` 的生产者
        #    一旦从 api.py 挪进 `replay_then_live`，本测试立刻报"无生产者"，
        #    而那个生产者其实就在文件里。
        #
        #    但也不能整文件扫：events.py 里有
        #      · `class Event` 的定义本身（不是调用）
        #      · 模块级的 `_HEARTBEAT = Event(type="text_delta", ...)` 哨兵
        #        —— 它不是业务事件，扫进来会污染结果
        #
        #    正确做法：扫 events.py 时**只认函数体内部的调用**，
        #    模块级（col_offset == 0 的语句树之外）一律不算。
        only_function_bodies = path.name == "events.py"

        if only_function_bodies:
            targets = [
                n for n in ast.walk(tree)
                if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
            ]
        else:
            targets = [tree]

        for target in targets:
            for node in ast.walk(target):
                if not isinstance(node, ast.Call):
                    continue
                fn = node.func
                fname = getattr(fn, "attr", None) or getattr(fn, "id", None)

                # log.append(run_id, "type", data)  /  emit_transient(...)
                # log.append_in(s, run_id, "type", data)  /  build_event(run_id, seq, "type", data)
                arg_idx = _EMIT_CALL_TYPE_ARG_INDEX.get(fname) if fname else None
                if arg_idx is not None and len(node.args) > arg_idx:
                    a = node.args[arg_idx]
                    if isinstance(a, ast.Constant) and isinstance(a.value, str):
                        record(a.value, node.lineno)

                # Event(type="x", ...)
                if fname == "Event":
                    for kw in node.keywords:
                        if kw.arg == "type" and isinstance(kw.value, ast.Constant):
                            if isinstance(kw.value.value, str):
                                record(kw.value.value, node.lineno)
    return found


def test_every_declared_type_has_producer():
    """声明了的每一类，必须有生产者。

    ⚠️ 这条在 M1 早中期会红 —— 那时 events.py 刚写完，生产代码还没接。
    这是**预期的红**，不是要关掉的噪音。假绿比红危险得多。
    """
    producers = _scan_literal_emit_types(SERVER_DIR)
    declared = set(PERSISTED_EVENT_TYPES) | set(TRANSIENT_EVENT_TYPES)

    # 排除 events.py 自身测试用的内部事件
    # （_CLOSED_SENTINEL / _HEARTBEAT 构造 Event 时 type 是字面量，
    #   但那在 events.py 里，已被 rglob 排除）
    missing = sorted(declared - set(producers))
    # 允许显式登记的动态生产点
    missing = [t for t in missing if t not in _DYNAMIC_PRODUCERS]
    # 减去带截止日期的欠账（每一条都在 _PENDING_PRODUCERS 里写了理由）
    missing = [t for t in missing if t not in _PENDING_PRODUCERS]

    assert not missing, (
        f"这些类型声明了但没有生产者：{missing}\n"
        "  → 要么补生产者，要么从白名单里删掉。\n"
        "  → 不要为了让测试变绿而把它们加进 _DYNAMIC_PRODUCERS。"
    )


def test_pending_producers_are_not_stale():
    """欠账表的反向检查：**已经补上生产者的，必须从欠账表里划掉**。

    ⚠️ 没有这条，_PENDING_PRODUCERS 会变成真正的豁免名单 ——
    M2 把 approval_requested 接上了，这里的记录还留着，
    于是"欠账"和"已还"在文件里长得一模一样。那正是 v1
    `answer`/`error` 两类事件活下来的形态：声明在、注释在、
    但没人知道它到底有没有生产者。
    """
    producers = _scan_literal_emit_types(SERVER_DIR)
    stale = sorted(set(_PENDING_PRODUCERS) & set(producers))
    assert not stale, (
        f"这些类型已经有生产者了，请从 _PENDING_PRODUCERS 里删掉：{stale}"
    )


def test_pending_producers_have_reason():
    """欠账表的每一条都必须写明归属里程碑。"""
    for t, reason in _PENDING_PRODUCERS.items():
        assert t in PERSISTED_EVENT_TYPES | TRANSIENT_EVENT_TYPES, f"{t} 不在白名单里"
        assert len(reason) > 10, f"{t} 的理由太短：{reason!r}"
        assert any(k in reason for k in ("M1", "M2", "M3")), f"{t} 没写归属里程碑"


def test_no_undeclared_type_produced():
    """反过来：有生产者但没声明 → 红。

    `Event.__post_init__` 会在运行期抛，但那是**跑到才炸**。
    静态提前发现，省一次调试。
    """
    producers = _scan_literal_emit_types(SERVER_DIR)
    declared = set(PERSISTED_EVENT_TYPES) | set(TRANSIENT_EVENT_TYPES)
    extra = sorted(set(producers) - declared)
    assert not extra, f"这些类型有生产者但没进白名单：{extra}"


# ⚠️ 探针源码必须写**真实调用形态**，不能从 `_EMIT_CALL_TYPE_ARG_INDEX` 生成。
#
# 我第一版是生成的（`args[idx] = '"t"'`），结果变异测试**不转红** ——
# 因为改表里的下标，探针里的字面量也跟着挪，两边永远自洽。
# 那测的是"扫描器用了表里的下标"，不是"表里的下标是对的"。同义反复。
#
# 唯一权威是生产代码里的签名。表里每一格都必须能在这个串里找到对应调用，
# 由 `test_scanner_probe_covers_every_registered_call_form` 强制。
_PROBE_SRC = (
    'log.append("r", "run_started", {})\n'
    'log.emit_transient("r", "text_delta", {})\n'
    'log.append_in(s, "r", "tool_started", {}, seq=1)\n'
    'row = build_event("r", 1, "turn_started", {})\n'
    'ev = Event(type="run_finished")\n'
)


def test_scanner_itself_works():
    """反向控制：扫描器必须能扫到东西，且每个原语的真实调用形态都要被认出来。

    ⚠️ 这条是防"扫描器坏掉 → 返回空 → 前两条因为空集而通过"。
    v1 的 `instrument_audit` 就是因为没人验扫描器本身而长期假绿。

    探针里是**按生产签名**写的调用（`append_in(session, run_id, type, data, *, seq)`
    的类型在第 3 个位置参数），所以表里下标抄错会立刻漏扫 → 这里红。
    """
    import tempfile

    with tempfile.TemporaryDirectory() as td:
        p = pathlib.Path(td) / "probe.py"
        p.write_text(_PROBE_SRC, encoding="utf-8")
        got = _scan_literal_emit_types(pathlib.Path(td))

    expected = {"run_started", "text_delta", "tool_started", "turn_started", "run_finished"}
    assert set(got) == expected, (
        f"扫描器漏了这些类型：{sorted(expected - set(got))}\n"
        f"  → 多半是 _EMIT_CALL_TYPE_ARG_INDEX 里某个下标不对\n"
        f"多扫了这些：{sorted(set(got) - expected)}"
    )


def test_scanner_probe_covers_every_registered_call_form():
    """表里登记的每个原语，探针里必须有一份**真实调用形态**。

    没有这条，"加了一个新原语但忘了扩探针"会让那一格的下标永远没人验证 ——
    而它恰恰是唯一会错的地方。
    """
    for fn in _EMIT_CALL_TYPE_ARG_INDEX:
        assert f"{fn}(" in _PROBE_SRC, (
            f"_EMIT_CALL_TYPE_ARG_INDEX 里登记了 {fn!r}，但 _PROBE_SRC 里没有它的调用。\n"
            f"  → 按生产签名补一行，否则 {fn} 的下标永远没人验"
        )


def test_every_type_has_explanation():
    """每一类都要在白名单里有注释说明它是什么。

    这条防的不是代码 bug，是**半年后没人知道这一类的语义**。
    ⊆ 事件类型是前端 switch 的契约，语义不清就会各写各的。
    """
    src = (SERVER_DIR / "events.py").read_text(encoding="utf-8")
    body_start = src.index("PERSISTED_EVENT_TYPES")
    body = src[body_start : src.index("}", src.index("TRANSIENT_EVENT_TYPES"))]
    for t in sorted(set(PERSISTED_EVENT_TYPES) | set(TRANSIENT_EVENT_TYPES)):
        if t in {"text_delta"}:
            continue
        assert f'"{t}"' in body, f"{t} 没在声明处出现（不可能）"
        # 同一行必须带中文注释
        line = next(ln for ln in body.splitlines() if f'"{t}"' in ln)
        assert "#" in line and any("\u4e00" <= c <= "\u9fff" for c in line), (
            f"{t} 那行没有中文说明：{line.strip()!r}"
        )
