# 第三方与红线清单

## 继承的第三方

| 组件 | 来源 | 许可 | 处置 |
|---|---|---|---|
| kaoyan-math-tutor（fork 基线） | 111wukong | MIT | 继承，见 `ATTRIBUTION`（含 commit pin） |
| KaTeX（前端公式渲染） | 上游随附 | MIT | **0.16.9 已入仓内置**：`web/assets/vendor/katex/`（`katex.min.js` + `katex.min.css` + 20 个 `*.woff2` 字体 + `LICENSE`）。不再走 `cdn.jsdelivr.net` —— 移动端/受限网络取不到 CDN 时公式会全部退化成 LaTeX 原文 |

## 明确排除

- ⛔ **GPL / AGPL 代码不得引入**（只可借鉴思路，不可抄码）——H9。
  （调研中出现的 GPL-3.0 / AGPL-3.0 项目仅作参照。）

## 数据红线（两条，均为硬约束）

1. **真题 / 书稿 OCR 内容一律不入仓**（含测试样本）——H8。
   开源仓里只允许：我方生成器产物 + 用户自备 `custom_json` 示例（合成样例）。
   带 provenance 的 OCR 资产停在本地 / 私有备份；`references/` 已在 `.gitignore` 中。
2. **任何 API key / token / 密码永不入仓**——H7。
   LLM key 由用户在客户端自持；服务端 token 落 `/etc/math-drill/token`（600），
   路径经 systemd 注入，**不落盘进仓库**。

## 服务端依赖

### 领域层（研数）—— 仍然零第三方

`core/` `modules/` `generators/` `contracts/` 四域**只 import 标准库**
（`sqlite3` + `hmac` + `json` + `fractions` + `tomllib` + `http` …）。
这条不是承诺，是**机械执法**：`tests/test_dep_rules.py` 用 AST 扫每个 `.py`，
四域的 `[third_party]` 白名单在 `contracts/dep_matrix.toml` 里是**空表**。

### 装配层与教练域（ADR-061，2026-12-17 片 3/4 起）

`bridge/`（HTTP 装配层）与 `coach/`（教练：托管 Run + SSE + 沙箱子进程）用下面
12 个运行期依赖（版本来自 `uv.lock`，`uv sync --frozen --no-dev` 装的就是这些）：

| 包 | 版本 | 许可 | 用在哪 |
|---|---|---|---|
| fastapi | 0.168.1 | MIT | 统一后端框架（研数 HTTP 面 + 教练路由） |
| starlette | 1.10.0 | BSD-3-Clause | FileResponse / 纯 ASGI 中间件 / Response（被我们**直接** import，故显式声明） |
| uvicorn | 0.58.0 | BSD-3-Clause | ASGI 服务器（`uvicorn[standard]` 带 uvloop/httptools） |
| httpx | 0.29.0 | BSD-3-Clause | 教练上游的异步流式 SSE |
| sqlalchemy | 2.1.10 | MIT | 教练的 `coach.db`（`sqlalchemy[asyncio]` + aiosqlite 驱动） |
| aiosqlite | 0.22.1 | MIT | `sqlite+aiosqlite://` 驱动（SQLAlchemy 不替你拉，必须显式装） |
| pydantic | 2.14.4 | MIT | 教练的请求/响应模型与工具实参 |
| pydantic-settings | 2.16.4 | MIT | 读 `config/server.toml`（只挂 TOML 源，无 env 覆盖） |
| limits | 5.8.0 | MIT | 限速（`MemoryStorage` + `FixedWindowRateLimiter`）；**不用** slowapi 的路由装饰器 |
| structlog | 26.1.0 | MIT OR Apache-2.0 | 结构化日志（脱敏 + request_id） |
| sympy | 1.14.0 | BSD | `math_verify` 工具——**只在隔离子进程**里 import |
| tiktoken | 0.14.0 | MIT | 教练的上下文预算 token 计数（拉不到词表时降级为保守估算） |

### 只在 extra 里（生产 venv 一个都不会有）

| extra | 包 | 许可 | 用途 |
|---|---|---|---|
| `eval` | pydantic-evals ≥0.2 | MIT | 30 题离线评测（会被拖进 `pydantic-ai-slim` 等约 15 个包，**必须**留 extra） |
| `dev` | pytest / pytest-asyncio / pytest-timeout / hypothesis / ruff | MIT / Apache-2.0 | 测试与 lint |

⚠️ **实测**（片 1 与片 6 各一次）：`uv sync --frozen --no-dev` 出来是 **39 个分发**，
`alembic` / `argon2-cffi` / `pydantic-evals` / `pydantic-ai-slim` / `httpx2` **全部 NOT FOUND**。
`uv.lock` 共解析 **63 包**（含 dev + eval）。

### 不是依赖的第三方

- **Node / npm 只在前端构建期**（`frontend/`）；生产机运行时零 Node。
- **`dsh/` 插件**的宿主依赖（`@deepseek-ai/*`）由 `link-dsh-deps.mjs` 链接，不进本仓依赖表。
