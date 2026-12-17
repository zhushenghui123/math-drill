"""教练（原 agent-v2）：可上线的 Web Agent —— 托管 Run + 可回放事件流。

## 它在这个仓里的位置

本目录 2026-12-17（片 3）由 `Agent project/v2/server/` **原样快照迁入**，
与研数（`bridge/` + `core/` + `modules/` + `generators/`）合成**单仓**。

- 依赖方向（`contracts/dep_matrix.toml`，机械执法）：
  `coach` 只许 `coach.*` / `coach.evals.*` / 白名单第三方；
  **不许** import `core` / `modules` / `generators` / `bridge`
  （`bridge/coach_adapter.py` 是唯一的桥，桥在 bridge 那一侧）。
- 运行时形态（片 5 之后）：由 `bridge/api.py` 同一个进程托管；
  独立进程 `python -m coach.main` 仍保留（离线 evals 与单域调试用）。

## 为什么当年不复用 v1（`agent/`）

v1 的四个底座全部要换：同步线程 → asyncio；浏览器存历史 → 服务端存会话；
模块级全局变量 → 依赖注入；笔记工具 → 容器沙箱执行。四个同时变的前提下
"原地重构 v1"，最坏的结果是两边都不成立。

v1 里真正跨语言成立的**需求不变量**已提取到设计文档，按里程碑分桶，
在这里用 pytest 重新兑现（`tests/coach/`）。
"""
