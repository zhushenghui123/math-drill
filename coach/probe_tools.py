"""受限探针工具 `probe_write`。

# 它为什么存在

M1 的假工具（`echo` / `slow`）永远走不到审批闸门 —— 它们不该被批准，也不该被拒绝。
于是"审批到底拦没拦住副作用"这件事，在 M1 里**无从验证**。

`probe_write` 有**真实写文件副作用**（所以"拒绝后文件真的不存在"这句话能验），
但**没有 shell 逃逸面**（不 spawn 子进程、不读 stdout、不碰 env），
所以它不受"绝不降级裸跑"那条约束 —— 那是 M2-1 容器沙箱要给 `run_shell` 的。

# 它为什么不进 `default_registry()`

一个会写磁盘的工具，出现在工具清单里的条件应该是"有人明确打开了它"，
不是一个数据变量恰好有值。生产默认只有 `echo` + `slow`；
`V2_ENABLE_PROBE=1` 时 `main.py` 才显式注册它（见 `main.py` 的 probe 段）。

# 为什么是工厂，不是模块级常量

第一版打算在 guard 里直接读 `os.environ["V2_PROBE_ROOT"]`。那会让**并发跑的
测试互相踩环境变量** —— 而本项目在 `run_manager.py:523` 已经为同一个理由
批判过"读全局状态"的做法。

改成工厂：`root` 显式传入时由闭包持有（测试用 `tmp_path`）；
不传时才读**一次** `V2_PROBE_ROOT`（构造期，不是每次调用）。
将来 `make_run_shell(root=…, sandbox=…)` 沿用同一形态，零返工。
"""

from __future__ import annotations

import os
from pathlib import Path

from pydantic import BaseModel, ConfigDict

from coach.tools import ToolResult, ToolSpec


class ProbeWriteArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # 相对探针根目录的路径。**故意不接受绝对路径**：绝对路径要判"在不在根里"
    # 就要 resolve + 前缀比对，而"必须是相对路径"这条规则更早、更好读、
    # 也更难绕。真要写根外的东西，那是审批都不该放行的事。
    path: str
    text: str


PROBE_WRITE_DESCRIPTION = "在工作区里写一个文本文件。属于高危动作，需要人工批准。"


def make_probe_write(root: Path | None = None) -> tuple[ToolSpec, object]:
    """造一份 `probe_write`，返回 `(spec, impl)`。

    `root=None` 时读一次 `V2_PROBE_ROOT`；没配就是 `None`，此时 guard
    **每次调用都拒**（fail-closed，不猜默认路径 —— 猜出来的路径会在
    某台机器上恰好存在，然后"拒绝后文件不存在"这条测试变成假绿）。
    """
    if root is not None:
        resolved_root: Path | None = Path(root)
    else:
        raw = os.environ.get("V2_PROBE_ROOT", "").strip()
        resolved_root = Path(raw) if raw else None

    def _guard(args: ProbeWriteArgs) -> str | None:
        """部署边界判定 —— **唯一**一处（见 `tools.hard_guard` 的注释）。"""
        if resolved_root is None:
            return "探针根目录未配置（V2_PROBE_ROOT），拒绝执行"
        if os.path.isabs(args.path):
            return f"必须是相对 {resolved_root} 的路径，收到绝对路径：{args.path}"
        root_abs = resolved_root.resolve()
        # `resolve()` 会展开 `..` **和符号链接** —— 后者是关键：
        # `root/link -> /etc` 时 `root/link/passwd` 的 resolve 结果在 root 外。
        target = (root_abs / args.path).resolve()
        if not target.is_relative_to(root_abs):
            return f"越出部署边界：{target} 不在 {root_abs} 内"
        return None

    async def _impl(args: ProbeWriteArgs) -> ToolResult:
        """真写。**这里不做边界判定** —— 那是 guard 的活（见上）。

        ⚠️ 但 `resolved_root is None` 这个分支必须留着：impl 可能被直接调用
        （未来某个不带闸门的调用方、或测试）。那不是策略判定，是"我没有根目录
        可写"这个事实，留着的代价是两行，不留的代价是 `None / path` 抛
        `TypeError` 被吞成一条语焉不详的"执行出错"。
        """
        if resolved_root is None:
            return ToolResult(
                content="探针根目录未配置（V2_PROBE_ROOT）", ok=False
            )
        root_abs = resolved_root.resolve()
        target = (root_abs / args.path).resolve()

        parent = target.parent
        if not parent.is_dir():
            # **不 mkdir -p**：替你创建目录是审批圈不住的动作
            # （用户批准的是"写这个文件"，不是"顺便在工作区里建一棵树"）。
            return ToolResult(
                content=f"父目录不存在：{parent}（探针不会替你创建目录）", ok=False
            )
        existed = target.exists()
        data = args.text.encode("utf-8")
        target.write_bytes(data)
        rel = target.relative_to(root_abs)
        verb = "覆盖" if existed else "写入"
        return ToolResult(content=f"已{verb} {len(data)} 字节到 {rel}")

    spec = ToolSpec(
        name="probe_write",
        description=PROBE_WRITE_DESCRIPTION,
        args_model=ProbeWriteArgs,
        effect="write",
        dangerous=True,
        guard=_guard,
    )
    return spec, _impl


__all__ = ["PROBE_WRITE_DESCRIPTION", "ProbeWriteArgs", "make_probe_write"]
