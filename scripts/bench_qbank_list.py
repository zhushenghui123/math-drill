"""题库栏目页的读路径基准（ADR-068）：`/m/qbank/list` 下推 SQL 前后对比。

用法：

    .venv/bin/python scripts/bench_qbank_list.py                 # 合成 6120 题
    .venv/bin/python scripts/bench_qbank_list.py --db <真库副本>  # 拿生产库副本

判据（ADR-068 的验收数）：`limit=1` 的 p95 要落到 10ms 以内。
改造前这条路径把 `questions` 整表拉进 Python 再过滤分页 —— 单发 77ms 起，
50 并发把 AnyIO 的 40 线程池堵了 ~23 秒。

改造前的实现用 `git show <基线>:modules/qbank/module.py` 取出来跑同一个库
（`--legacy <path>`），所以这是**同库对比**，不是"我记得以前很慢"。
"""

from __future__ import annotations

import argparse
import importlib.util
import statistics
import tempfile
import time
from pathlib import Path

import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core.store import Store  # noqa: E402

CHAPTERS = ["第一章 函数极限连续", "第八章 行列式", "第十八章 随机事件"]


def _sync_store(store: Store, legacy: bool) -> None:
    """合成数据：6120 题 / 68 考点 / 3 科 / 3 章 + 若干作答与 agent 判定。"""
    kps = []
    for i in range(68):
        kps.append({
            "id": f"k{i:02d}",
            "title": f"考点{i}",
            "chapter": CHAPTERS[i % len(CHAPTERS)],
            "subject": ["calculus", "linear", "prob"][i % 3],
            "exam": "math1",
            "related": None,
        })
    store.load_kp(kps)

    rows = []
    for i in range(6120):
        rows.append({
            "id": f"q{i:05d}",
            "kid": f"k{i % 68:02d}",
            "type": "single",
            "answer_type": "value",
            "stem": ("$\\int_0^1 x^{%d} dx$ 的值为多少？" % i) * 3,
            "options": None,
            "answer": f"A{i}",
            "analysis": "略" * 50,
            "difficulty": (i % 4) + 1,
            "source": "bench",
            "bundle_version": 1,
            "gen_params": None,
        })
    store.load_questions(rows)

    for i in range(20000):
        store.record_attempt(qid=f"q{i % 6120:05d}", kid=f"k{i % 68:02d}",
                             result={"verdict": "server_true" if i % 3 else "server_false"},
                             user="owner")
    for i in range(600):
        store.record_difficulty(qid=f"q{i:05d}", difficulty=(i % 4) + 1,
                                reason="bench", src="bench")
    for i in range(300):
        store.record_note(qid=f"q{i:05d}", kind="review", summary="复盘", author="agent")
    _ = legacy


def _load_module(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


def _bench(fn, payload: dict, store, n: int = 30) -> tuple[float, float, int]:
    ts = []
    for _ in range(n):
        t0 = time.perf_counter()
        out = fn(payload, store)
        ts.append((time.perf_counter() - t0) * 1000)
    ts.sort()
    p50 = statistics.median(ts)
    p95 = ts[int(len(ts) * 0.95) - 1]
    return p50, p95, len(out["items"])


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", help="用现成的库目录（只读！）")
    ap.add_argument("--legacy", help="改造前的 modules/qbank/module.py 路径")
    ap.add_argument("--n", type=int, default=30)
    ap.add_argument("--keep-db", help="把合成库留在这个目录里（可重复对比）")
    args = ap.parse_args()

    from modules.qbank import module as new_mod

    legacy_mod = _load_module(Path(args.legacy), "qbank_legacy") if args.legacy else None

    tmpdir = None
    if args.db:
        data_dir = Path(args.db)
    elif args.keep_db:
        data_dir = Path(args.keep_db)
    else:
        tmpdir = tempfile.TemporaryDirectory()
        data_dir = Path(tmpdir.name)

    fresh = not (data_dir / "math-drill.db").exists()
    store = Store(data_dir)
    if fresh:
        print(f"合成 6120 题到 {data_dir} …")
        _sync_store(store, legacy=False)

    if not store.list_question_views():
        # 空库（既没有 --db 又已经存在 db 文件）：补一次数据
        _sync_store(store, legacy=False)

    payloads = {
        "limit=1": {"limit": 1},
        "subject=calculus&limit=20": {"subject": "calculus", "limit": 20},
        "chapter+done&limit=20": {"chapter": CHAPTERS[0], "done": "true", "limit": 20},
        "difficulty=2&limit=20": {"difficulty": 2, "limit": 20},
        "practiceable&limit=20": {"practiceable": "true", "limit": 20},
    }

    print(f"{'case':32s} {'impl':8s} {'p50 ms':>9s} {'p95 ms':>9s} {'items':>6s}")
    for name, payload in payloads.items():
        for impl_name, fn in (("new", new_mod.on_request), ("legacy", legacy_mod.on_request if legacy_mod else None)):
            if fn is None:
                continue
            p50, p95, n = _bench(
                lambda p, s, f=fn: f("list", p, s), payload, store, args.n
            )
            print(f"{name:32s} {impl_name:8s} {p50:9.2f} {p95:9.2f} {n:6d}")

    store.close()
    if tmpdir is not None:
        tmpdir.cleanup()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
