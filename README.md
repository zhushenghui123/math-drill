# 📐 研数 · 考研数学自适应练题系统

> 不是又一个题库，是一台**记得住你错在哪**的练题机——服务端确定性判分、按天选题、错题按 SM-2 到期回炉、agent 在旁边陪你复盘。
>
> *adaptive math drill · server-side grading (no LLM in the judge) · local-first · agent-ready*

<p align="center">
  <a href="#"><img src="https://img.shields.io/badge/license-MIT-green.svg" alt="MIT License"/></a>
  <a href="#"><img src="https://img.shields.io/badge/python-3.12-blue.svg" alt="Python 3.12"/></a>
  <a href="#"><img src="https://img.shields.io/badge/core-stdlib--only-lightgrey.svg" alt="core stdlib only"/></a>
  <a href="#"><img src="https://img.shields.io/badge/backend-FastAPI%20(single%20process)-009688.svg" alt="FastAPI single process"/></a>
  <a href="#"><img src="https://img.shields.io/badge/console-React%2019%20%2B%20Vite-61dafb.svg" alt="React 19 + Vite"/></a>
</p>

研数把「做题」这件事拆成四件可验证的事：**题目从哪来**（题源生成器 + 自建语料）、
**怎么判**（服务端确定性判定，判定链路里没有 LLM）、**今天练什么**（按天确定的选题器 + 错题复习队列）、
**错在哪**（题卡、考点、agent 复盘）。手机浏览器可用。

> **依赖口径（ADR-061，2026-12-17 起）**：**领域层仍然零第三方依赖** —— `core/` `modules/`
> `generators/` `contracts/` 只 import 标准库（`tests/test_dep_rules.py` 用 AST 机械执法）。
> **装配层与教练域**用 FastAPI + SQLAlchemy 等 12 个运行期依赖（清单见
> [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md)）。一个 `python -m bridge.api`
> 同时托研数 HTTP 面与 `/coach-api/*`（教练），不再有第二个进程。

## 目录

- [✨ 特性](#-特性)
- [🖼️ 形态展示](#️-形态展示)
- [🚀 快速开始](#-快速开始)
- [🧠 判分与选题](#-判分与选题)
- [🤖 接一个 agent](#-接一个-agent)
- [🎓 教练（可选的下一层）](#-教练可选的下一层)
- [🏗️ 架构](#️-架构)
- [🧩 开发：加一个模块](#-开发加一个模块)
- [🔒 安全与数据设计](#-安全与数据设计)
- [❓ FAQ](#-faq)
- [🗺️ 路线图](#️-路线图)
- [📜 致谢与许可](#-致谢与许可)

## ✨ 特性

**题库与练题**
- 自建语料：教材/习题集/真题经 OCR → 切题 → 知识点映射 → 入库（**语料本身不入仓**，入仓的是生成器与格式契约）；**入库后的矫正方法论**（乱码噪声 / 错切错标 / 错判 / 假绿闸）见 [`docs/CORPUS_REPAIR_METHOD.md`](docs/CORPUS_REPAIR_METHOD.md)
- 题库 **6072 题**（截至 2026-12），其中**可练池 3661 题**（练习池 = 经过结构 / 渲染 / 可练性三道闸的那部分）；难度分 **D1 基础 / D2 常规 / D3 进阶 / D4 压轴**（界面上就是这么标的）
- 题库页三维筛选：**章 / 状态 / 按考点**；每题一张卡，点进详情看难度系数与复盘
- 没做过只给题面；做过的题给「agent 评」——判分依据（题面/答案/题库难度）一个字都不动
- **错题按 SM-2 排期**：做错的题进复习队列，按到期时间排序，不靠「凭感觉回头翻」

**判分与选题**
- **判定链路无 LLM**：对错由服务端确定性判定（三态：对 / 错 / 判不了），答案只下发给浏览器会话（agent 永远拿不到答案）
- 按天确定的选题器：跨章铺开 + 先新后旧 + **错题回炉 25%**（同一天同一份题单，谁打开都一样）
- 每道题可点「报错」，进反馈队列（人工/agent 都看得到）

**控制台**
- 入口：**今日 / 刷题 / 题库 / 错题与复习 / 知识树**（五项）+ **教练**（第六项，受构建开关 `VITE_COACH_ENABLED=1` 控制，**默认关**）
- React 19 + Vite + TypeScript + Tailwind 4，macOS 材质语汇（磨砂侧栏 / 发丝线 / 四层微阴影）；`KaTeX` 渲染公式
- 移动端按 390px 视口设计过（底部 Tab：默认五项；开了教练是六项），桌面端是侧栏 + 画布的 Split View

**多用户与 agent**
- 邀请制开户 + 边缘鉴权（Authelia）；**每人一套**作答、笔记、题库标记，互不可见
- 每人一把 **agent 凭据**：agent 用自己的身份读写，不与别人混淆
- DSH（DeepSeek Harness）插件**只做数据面**：5 个只读工具 + 3 个白名单写工具（共 8 个）
- **难度以 agent 的判断为准**：agent 讨论过这道题后写回难度，题库原生值保留留痕（append-only）

**工程**
- **领域层零第三方依赖**（`core/` `modules/` `generators/` `contracts/` 只有 stdlib：`sqlite3` + `hmac` + `json` + `fractions` + `tomllib`）—— AST 白名单机械执法；**装配层/教练域**用 FastAPI + SQLAlchemy 等 12 个依赖（见 [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md)）。
  前端是现代工具链但**只产出静态产物**（生产机运行时仍零 Node）
- **单进程单仓**（ADR-061）：教练（原独立 `agent-v2` 进程）并进同一个 FastAPI 应用，挂 `/coach-api/*`；
  两个 SQLite 文件仍分开（`math-drill.db` / `coach.db`）。进程内教练调研数走 `bridge/coach_adapter.py`（不走 HTTP）
- 五道护栏：文档自洽 `refcheck.py`（树↔契约 / 单源值 / 自陈数字 / 部署件入树，带 `--selftest` 负例）·
  语料审计 `corpus_audit.py` · Python 套件 · 前端套件（新/旧双轨）· DSH 插件套件
- 一切皆模块：**加功能 = 加一个目录**（`manifest` + `module.py` + `README` + `tests`），内核不动

## 🖼️ 形态展示

| 今日题单 | 题库（三维筛选） |
|:---:|:---:|
| ![今日题单](docs/screenshots/01-today.png) | ![题库](docs/screenshots/02-qbank.png) |

![题目详情：题面 + 作答与 Agent 复盘](docs/screenshots/03-detail.png)

> 截图取**fixture 实例**（`generators/` 题源生成器固定 seed 产出 → 独立 data 目录），
> 画面里**没有**真题原文、token / 二维码、IP、真名 —— 口径见 [`docs/OPEN_SOURCE.md`](docs/OPEN_SOURCE.md)。

## 🚀 快速开始

服务端要 **Python 3.12+** 与 [`uv`](https://docs.astral.sh/uv/)（装依赖）；前端构建要 **Node 22+**。

**顺序不能换**：`bridge` 是 **fail-closed** 的 —— 静态根里没有 `index.html` 就拒绝启动，
所以「先建库、再构建前端、最后起服务」。

```bash
# 0) 装依赖（**一根命令**：依赖真值在 pyproject.toml，锁在 uv.lock —— 见 THIRD_PARTY_NOTICES.md）
uv sync --frozen --extra dev --extra eval     # 开发（含 pytest/ruff/评测）
#   生产：uv sync --frozen --no-dev            # 只有 12 个运行期依赖（实测 39 个分发）

# 1) 改配置：config/server.toml 已在仓里，只需改这一行（`data_dir`；端口同文件）
#    ⚠️ 不要 `cp config/server.example.toml config/server.toml` —— 那个 example 只有两行注释，抄了会把配置写空
#    data_dir = "/var/lib/math-drill"   →   data_dir = "$PWD/data"

# 2) 建库（--repo 必须指向本仓，否则会写到生产路径）
python3 scripts/db_init.py --repo "$PWD" --data-dir "$PWD/data" --load-kp-js web/js/data-knowledge.js
python3 scripts/gen_bundles.py --repo "$PWD" --out "$PWD/data/bundle-v1.json"
python3 scripts/db_init.py --repo "$PWD" --data-dir "$PWD/data" --load-bundle "$PWD/data/bundle-v1.json"

# 3) 构建控制台（`static_root` 指向 frontend/dist，不构建起不来）
cd frontend && npm ci && npm run build && cd ..

# 4) 起服务（token 只从文件读；`MATH_DRILL_TOKEN_FILE` 未设/为空 → 拒绝启动）
#    ⚠️ **单进程**：这一个命令同时托研数 HTTP 面与 `/coach-api/*`（教练，ADR-061）
MATH_DRILL_TOKEN_FILE=/path/to/token .venv/bin/python -m bridge.api
#    教练侧的上游/密钥走 `V2_*` 环境变量（`V2_UPSTREAM_URL` / `V2_MODEL` / `V2_API_KEY`）；
#    生产还要 `V2_PROXY_USERS=*` + `V2_ADMIN_GROUPS=admins` 与 `V2_ALLOWED_ORIGINS=https://<你的域名>`
#    （多用户，ADR-064；旧的单人闸 `V2_REQUIRE_PROXY_USER=zhu` 仍成立但要二选一）
#    （见 deploy/math-drill.service）。不配上游密钥也能起 —— 教练会明确报 401，不会假装能用

# 5) 打开 http://127.0.0.1:8081/ （手机浏览器同网段也能用）
```

> 只想看旧版零构建界面？把 `config/server.toml` 的 `static_root` 改回 `"web"` 即可 ——
> `web/` 完整保留，两套前端**双轨**并存（ADR-038）；新控制台在 `frontend/`。

改完代码**先跑护栏**（全绿再提交）：

```bash
python3 scripts/refcheck.py                      # 文档自洽（C1–C4）
python3 scripts/refcheck.py --selftest           # 护栏自己的负例自测
python3 scripts/corpus_audit.py --db "$PWD/data/math-drill.db"   # 语料审计（24 条断言；--db 必给，默认值是作者本机路径）
.venv/bin/python -m unittest discover -s tests   # 后端 343 项（含统一进程集成 11 项）
.venv/bin/python -m pytest tests/coach -q        # 教练 676 项（pytest 风格，**故意不在** tests/ 顶层）
.venv/bin/python -m coach.evals.runner --mode deterministic   # 离线评测 30/30
# ⚠️ `--target` 必须给**绝对路径**：对拍引擎以"仓影分身"为 cwd 起进程，相对路径的
#    `.venv/bin/python` 会 FileNotFoundError
.venv/bin/python tests/contract_diff.py --target "$PWD/.venv/bin/python -m bridge.api" --strict-new  # 黑盒契约 87 条
node web/tests/run-all.js                        # 旧版前端 647 项
cd frontend && npm run typecheck && npm test     # 新控制台 615 项 / 38 文件
cd dsh/math-drill-plugin && node --test tests/*.test.mjs   # 插件 33 项
```

## 🧠 判分与选题

**判分**：答案是纯数据（精确算术 + 题型判定器），不调用任何模型；`answer/analysis`
只在**浏览器会话**下发——服务端按身份分流（`with_answer = (identity == "browser")`），
**不留查询参数入口**，所以 agent 侧永远看不到答案（它在讲解侧，不在答案侧）。
判不了的时候给「判不了」（三态），**不伪造对错**：答案键缺失、解析失败一类一律 `undecidable`。

**选题**：`core/picker.py` 按「日期 + 目标」确定性地生成今天的题单：跨章铺开、先新后旧、
错题按比例回炉。同一天重复打开是同一份，便于复盘与打卡。错题复习队列按 **SM-2** 排到期日。

## 🤖 接一个 agent

`dsh/math-drill-plugin/` 是给 [DeepSeek Harness](https://github.com/deepseek-ai) 用的桥接插件，
**只做数据面**（展示一律在控制台里）：

| 工具 | 作用 |
|---|---|
| `math_drill_progress` | 进度、目标考试与剩余天数、今日完成度、打卡 |
| `math_drill_today` | 今天该练什么（题数/考点分布/难度分布/题型/题号，**不回题面**） |
| `math_drill_review` | 最近对错与正确率、最该复习的考点（kid→人话）、最近错题 |
| `math_drill_pick` | 按学科/章/难度/学过与否**筛题**（只给候选；落账在 `write_plan`） |
| `math_drill_stem` | 只给**题面**（不含答案与解析）—— 让 agent 能「讲这道题」 |
| `math_drill_set_difficulty` | 把 agent 判定的难度写回题库（`reason` 会显示在题目详情） |
| `math_drill_write_review` | 把 agent 的评语写回控制台（`kind=grade|review`） |
| `math_drill_write_plan` | 排**当天**题单（`/api/daily` 以它为准；`items: []` = 清空） |

（**5 读 3 写，共 8 个**；以 `dsh/math-drill-plugin/src/tools.js` 的 `defineTool` 登记为准。）

两条红线写在代码里：**答案不进上下文**（进模型前剥掉 `answer/analysis`）、
**写面白名单**（`WRITE_METHOD_NAMES` 由测试盯着，不许长大）。

## 🎓 教练（可选的下一层）

控制台里有第 6 个入口 **教练**（`#/coach`）——一个把「讲题 / 排题 / 写回」串成对话的 agent 前端：

- **可选、且默认关**：构建期开关 `VITE_COACH_ENABLED=1` 才出现。没开就没有这个入口、路由也不注册（fail-closed）
- **同一进程**（ADR-061）：前端在 `frontend/src/coach/`（与其它页面同一套壳、同一个路由）；
  后端代码就在本仓的 `coach/`，由**同一个 Python 进程**挂在同源前缀 `/coach-api/*` 下
  （`bridge/api.py` 的 `CoachApiMount` 在进程内把 `/coach-api/<x>` 改写成 `/api/<x>`）；
  教练调研数走进程内的 `bridge/coach_adapter.py`，不经 HTTP，也不再需要 agent 凭据文件
- **流式对话**：SSE 逐帧渲染（思考块 / 工具卡片 / 正文），公式走 KaTeX；切到别的页面不中断
- **写操作要人批**：agent 想写难度 / 评语 / 题单时，先弹审批条（「批准本次」/「拒绝」）；拒绝会明确显示「已拒绝」而不是「失败」
- **站内深链**：题库详情页点「请教练讲这题」→ 跳到 `#/coach?qid=…`，**只预填不自动发送**
  （GET 参数不许触发模型调用 —— 那是计费型 CSRF）
- **鉴权同源**：随控制台一起过边缘鉴权；后端侧还有一层「代理身份」闸（缺头 401 / 不符 403）

不想要这一层，什么都不用做：不开开关它就不存在。

## 🏗️ 架构

```text
core/           命脉：装载器 · 存储 · 判定 · 精确算术（不含 HTTP，**零第三方依赖**）
bridge/         HTTP 唯一持有者 + 进程入口（.venv/bin/python -m bridge.api）
coach/          教练域（对话循环 / 工具 / 审批 / SSE；单进程后挂在 /coach-api/*）
                依赖方向由 contracts/dep_matrix.toml 机械执法：coach 只准依赖自己与 contracts
modules/        功能块（每块 = manifest + module.py + README + tests）
generators/     题源插件（同上四件套：生成题 → bundle → 入库）
contracts/      跨域契约真值（数据叶，各域只读依赖）
frontend/       控制台（React 19 + Vite + TS + Tailwind 4）；产物 → frontend/dist（static_root）
                含 src/coach/ 教练前端；npm run build 才产出，dist 不入仓
web/            旧版零构建前端（双轨保留，回滚即切回）＋ 它自己的 647 项测试
dsh/            DSH 插件（只做数据面）+ 部署件
deploy/         systemd / Caddy 站点块（含 /coach-api/* 反代段）/ 备份 / logrotate
docs/           设计文档（ARCHITECTURE=唯一真值 · DECISIONS=ADR · 其余按主题）
scripts/        建库 / 切题 / 跑批 / 护栏（含语料审计 corpus_audit.py）
```

设计哲学：**服务端判分 + 一切皆模块**。题目、判定、选题、反馈各是一块；
新能力落在一个目录里，内核（`core/`）不改。

## 🧩 开发：加一个模块

加功能不需要懂内核——新建一个目录，补齐四件套即可：

```text
modules/<name>/
├── manifest.json     # 声明 id/版本/依赖的契约
├── module.py         # 实现（只依赖 contracts/ 与 core/ 的公开面）
├── README.md         # 这块是什么、边界在哪
└── tests/            # 必须自带测试
```

七步流程与七道质量门见 [`docs/MODULE_TEMPLATE.md`](docs/MODULE_TEMPLATE.md)；
加一个**题源**则是 `generators/<name>/` 同构四件套（生成 → bundle → 入库，可 sha256 复现）。

加一个**只读端点**是架构级改动：`bridge/api.py` 的 docstring 写着"自有端点恰好 N 个"，
必须同批改四处（主句 / 同段回指 / 路由表 / docstring），`refcheck.py` 的集合检查会当场报红。

## 🔒 安全与数据设计

- **判定无 LLM**：分数不来自模型；agent 的评语在控制台显示为「agent 评」，不是官方判分
- **答案不出浏览器**：`/api/daily` 只对浏览器会话下发答案，agent 侧永远拿不到
- **凭据不入仓**：API key / 服务 token / agent 凭据只落 `600` 文件，部署件里只写**路径**不写值；
  仓库历史经过全量扫描（无任何真凭据），见 [`docs/OPEN_SOURCE.md`](docs/OPEN_SOURCE.md)
- **语料不入仓**：教材/真题 OCR 产物与数据库一律 gitignore，对外只放**生成器**与**格式契约**
- **多用户隔离**：每人一套作答/笔记/标记 + 每人一把 agent 凭据；身份来自边缘鉴权注入的请求头
- **写面白名单**：agent 只有**三个**写工具（`set_difficulty` / `write_review` / `write_plan`），由 `dsh/math-drill-plugin/tests/plugin.test.mjs` 的 `WRITE_METHOD_NAMES` 断言盯着不许扩张；写**落点**共四个（含 `/api/judge` 由判定器独占），见 `docs/ARCHITECTURE.md` §1 的「写面」表

## ❓ FAQ

**要 GPU 吗？**
不需要。2C/4G 的小机器就够：**核心域（判定 / 存储 / 选题）零第三方依赖**（纯 stdlib），
HTTP 面与教练域才用第三方（FastAPI / SQLAlchemy / sympy 等 12 个运行期依赖，见
[`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md)）。OCR 语料是离线一次性工作，不参与运行时。

**前端明明要用 Node，为什么说「运行时零依赖」？**
Node 只在**构建期**用（`npm run build` 出静态产物）。跑起来的是一个 Python 进程 + 一堆静态文件，
生产机上没有 Node 运行时，也没有数据库服务（SQLite 是文件）。

**题目从哪来？会带着教材内容一起开源吗？**
题目来自自建题源生成器 + 自建语料（自己扫描/OCR 的教材与真题）。**语料与题库数据不入仓**——
开源的是**怎么生产、怎么判定、怎么选题**这套东西，不是受版权保护的题目本身。

**为什么判分不用 LLM？**
因为分数要可复现、可追责、可回归测试。模型放在**讲解侧**（agent 陪复盘、定难度、写评语），
而不是判定侧；这也是它能长时间稳定跑的原因。

**手机能用吗？**
能，控制台按 390px 视口设计过（底部 Tab 默认五项、开教练六项；窄屏下公式块可横向滚动）。

**能不用 DSH 吗？**
能。DSH 插件只是**一个客户端**；控制台本身自带 HTTP API（Bearer 鉴权），谁都能接。

**教练必须要吗？**
不要。它是构建期开关（`VITE_COACH_ENABLED=1`）决定的**可选层**，不开就完全不出现。

## 🗺️ 路线图

- [x] 服务端判分 + 题库 + 今日题单 + 打卡
- [x] 题库三维筛选 / 题卡 / 详情（难度系数 + agent 复盘）
- [x] 多用户 + 边缘鉴权 + 每人一把 agent 凭据
- [x] DSH 插件（只做数据面）+ 难度/复盘写回白名单
- [x] 护栏：文档自洽 `refcheck` + 语料审计 + 多套件测试
- [x] **SM-2 错题复习**（到期排序的复习队列）
- [x] **控制台重写（React + Vite）** + 双轨保留旧界面
- [x] **教练页**（可选开关；流式对话 + 写操作审批）
- [ ] 语料入库后的矫正流水线做成可复跑的脚本（现在写在 `docs/CORPUS_REPAIR_METHOD.md` 的方法论里）
- [ ] 报错队列的管理界面
- [ ] 学习报表（周报/月报）

## 📜 致谢与许可

- 本项目 fork 自 [111wukong/kaoyan-math-tutor](https://github.com/111wukong/kaoyan-math-tutor)（MIT），
  上游 commit 已钉定，继承面逐文件裁定见 [`docs/BOUNDARY.md`](docs/BOUNDARY.md) 与 [`ATTRIBUTION`](ATTRIBUTION)
- 第三方与红线清单：[`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md)
- 本项目代码：**MIT**（见 [`LICENSE`](LICENSE)）

---

欢迎 Star / Issue / PR —— 把它改成你自己的练题机 📐
