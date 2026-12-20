"""coach/run_context.py —— **一次 Run 的操作者**（多租户上下文，2026-12-20）。

## 为什么需要它

教练的 9 个工具里，研数那 8 个是通过 `MathDrillClient` 调 `bridge` 的，而
`bridge` 的每个读/写方法都按 **user** 切数据（`UserScopedStore`）。这层作用域
在单用户时代是"构造时定死 owner"（`InProcessMathDrillClient(bridge, user="owner")`）。

一旦有人把账号发出去（N>1），那个单例就是**串号源**：alice 在教练里问
"我最近错哪了"，工具读的是 owner 的 attempts；她点「批准」，写回覆盖的是
owner 今天的题单（复核回件 2026-12-20 点名）。

工具函数是**在启动时注册一次**的闭包（`register_math_tools(registry, client)`），
拿不到"这次 Run 是谁发起的"。所以用 `contextvars`：Run 的协程在**自己那份
context 副本**里设一次，工具调用时读 —— 不传参、不改 8 个工具签名、也不依赖
全局可变状态（每个 asyncio task 有独立 context）。

## 纪律

· 只在 `run_in_background` → `body_run` 那一层设，**不**在 HTTP 处理器里设
  （那会让并发的另一个 Run 读到别人的身份）。
· 默认值 `None` ⇒ 调用方必须回落到"只有单用户时才安全"的旧默认（`owner`），
  并在日志里能看出来（`current_user()` 的 docstring 记着这条）。
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

#: 当前 Run 的操作者（bridge 侧的 user id：管理员映射成 `owner`，其余是用户名）。
_CURRENT_USER: ContextVar[str | None] = ContextVar("coach_run_user", default=None)

#: 这次 Run 的操作者**是不是管理员**（ADR-064 角色闸）。默认 True：
#: 单用户 / 零配置 / 口令模式下进来的人本来就是 owner。
_CURRENT_ADMIN: ContextVar[bool] = ContextVar("coach_run_admin", default=True)


def current_user(default: str = "owner") -> str:
    """这次调用的操作者。没有设过 ⇒ `default`（单用户 / 零配置 / 测试的旧行为）。"""
    value = _CURRENT_USER.get()
    return value if value else default


def peek_user() -> str | None:
    """没设过就返回 `None`（测试与诊断用：分得清"默认 owner"与"真的 owner"）。"""
    return _CURRENT_USER.get()


def is_admin() -> bool:
    """这次调用的操作者是不是管理员（`False` ⇒ 跨用户写要被挡掉）。"""
    return _CURRENT_ADMIN.get()


@contextmanager
def run_as(user: str | None, *, admin: bool = True) -> Iterator[None]:
    """把这段代码绑到一个操作者（+ 角色）上（Run 的执行体用它）。"""
    token = _CURRENT_USER.set(user)
    token_admin = _CURRENT_ADMIN.set(admin)
    try:
        yield
    finally:
        _CURRENT_USER.reset(token)
        _CURRENT_ADMIN.reset(token_admin)


__all__ = ["current_user", "is_admin", "peek_user", "run_as"]
