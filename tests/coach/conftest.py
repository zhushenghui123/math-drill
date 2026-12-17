"""pytest 全局夹具：收尾清理。

## 为什么需要这个文件

有两类"只在全量运行时出现"的问题：

1. **aiosqlite 连接线程跨测试存活** —— 表现为
   `PytestUnhandledThreadExceptionWarning: Exception in thread
   Thread-N (_connection_worker_thread)` + `Event loop is closed`。
   单跑每条测试都干净，全量跑到某个数量级才冒出来。

2. 未 await 的后台任务（测试里 create_task 丢引用）。

这类警告的危险不在于它本身，而在于它会成为**噪音**：一旦红过一次
没人管，后面真正的红也会被当成"这条老警告"而忽略。

所以：跑完最后一件事是 gc + 让事件循环有机会收尾。
"""

from __future__ import annotations

import gc

import pytest


@pytest.fixture(autouse=True)
def _gc_between_tests():
    """每条测试前后各收一次垃圾。

    ## 为什么

    症状：跑完大量测试后冒出
        SAWarning: The garbage collector is trying to clean up
        non-checked-in connection <AdaptedConnection ...>
        PytestUnhandledThreadExceptionWarning: Exception in thread
        Thread-N (_connection_worker_thread)

    这条 SAWarning 的措辞是关键：**GC 正在回收一个仍签出的连接**。
    也就是说它不是"我忘了 close"，而是"某个 Session 对象在
    engine 之后才被回收，那时连接池已经关了"。

    测试里每条都建 engine、用完 dispose。会话对象（AsyncSession）
    若在 dispose 之后才被 GC，就会走到这条路径。

    处理：在**每条测试边界**强制 gc，让泄漏（如果有）发生在
    engine 还活着的时候，而不是拖到整个 session 结束时。
    """
    gc.collect()
    yield
    gc.collect()


@pytest.fixture(scope="session", autouse=True)
def _final_cleanup():
    yield
    # 兜底回收：让遗留的循环引用（含 aiosqlite 的线程注册表）被清掉。
    # ⚠️ 这只治标。真正治本的是每条测试自己把 create_task 的引用收掉
    #    （见 test_loop.py 里 canceller 的注释）。
    gc.collect()
