# 架构设计 v2（骨架冻结稿）

> 项目：`math-drill`（工作名）· 考研数学自适应练题系统
> 状态：**v2 冻结** —— 外部评审（Claude, GO WITH CHANGES）五条修改已全部采纳；本文是后续实现的唯一架构依据
> 性质：纯设计文档，无实现代码。字段表与签名是契约，不是可执行物
> 变更规则：此后任何架构级改动必须以 ADR 形式附记在 `docs/DECISIONS.md`，禁止无声变更

---

## 0. 已定案的四条架构决策（ADR 摘要，完整版见 docs/DECISIONS.md）

| ADR | 决策 | 裁判 |
|---|---|---|
| 001 | **基底 = fork kaoyan-math-tutor**（MIT），不选 gre2tor/OATutor/重构 | 外部评审：★0 不构成否决项；真正风险是继承面（已列边界表） |
| 002 | **存储同步 = 方案 A blob 同步**，废弃原子端点设计 | 评审定案；N=1 把 N=1000 的问题解掉属过度设计 |
| 003 | **判定 = 类型驱动 + fail-closed**；判分永在服务端；LLM 永不进判定链路 | 双方一致；MVP 不引 sympy |
| 004 | **调度起点 = SM-2 迁移版；FSRS 是 Phase 4 选项** | 一阶决策是粒度（KP 极）非算法；数据量不足喂不饱 FSRS optimizer |
| 005 | **服务端零第三方依赖**（纯 stdlib） | 部署简单性 > 功能丰富度；`drill/tests` 用 `unittest` 统一而非 pytest |

---

## 1. 分层架构（终版，含评审修正后的真实威胁模型）

```
┌─────────────────────────────────────────────────────────────┐
│ 客户端（fork 改造，KaTeX，手机优先）                            │
│   │ 废弃 localStorage —— 唯一存储交互 = api.js 同步桥          │
│   │ ① 进度数据: blob 去抖同步（PUT 带版本号）                   │
│   │ ② 判定: 原始输入上传 /api/judge，服务端独占判定             │
│   │ ③ LLM 讲解: 直连模型 API（用户自带 key，仅限讲解侧）         │
│   │    ⚠️ 此线路绕过服务端 —— 评审修正：威胁模型必须包含它        │
└──────────────────────┬──────────────────────────────────────┘
                       │ HTTPS（拉取式，无推送）
        Caddy(Docker, Cloudflare DNS-01, math.zhu2006.xyz)
                       │ reverse_proxy 127.0.0.1:8081
┌──────────────────────▼──────────────────────────────────────┐
│ math-drill server（Python 3.12 stdlib, 零依赖）               │
│   http.server 路由 + judge.py + store.py(假设 blob 持久化)     │
│   Phase 2: scheduler.py（KP 记忆状态 + 带时间衰减的选题）        │
│   sqlite3 (WAL) + meta.schema_version                        │
│   判定是唯一写入口，正确性必须由服务端保证                       │
└──────────────────────┬──────────────────────────────────────┘
                       │
        离线打包：scripts/gen_bundles.py 产出 bundle → 灌入 questions 表（⚠️ 非运行时端点，见 §11.5）
        generator 总线: 数学内核(generators/*) → 离线产出 JSON
                        ↓ 部署时灌入 questions 表
```

**威胁模型表（评审根因 4 修正）**

| 通道 | 控制面 | 位置 |
|---|---|---|
| 写入 API（state/judge/daily） | **凭据门**（两种，v2.15 补第二种）：**浏览器会话 = 长效 token cookie**（HttpOnly+Secure+SameSite=Strict）+ rate-limit；**服务间 = Bearer 凭据**（见下一行）——cookie 已**不再是唯一**控制面 | server |
| **服务间凭据（Bearer，ADR-015 决策 3）** | 跨网络传输的**长寿命**凭据，**只有 TLS**（无 HttpOnly 可依赖）；**可离线重算**（拿到 token 文件的人都能推出来）；泄露半径 = 该 token 全部权限。**落点与 cookie 不同**：agent 是软件 ⇒ 凭据必须是**可读明文**，会落在 **DSH 配置 / 进程环境 / 会话与工具回显 / 反代错误日志**。域分离派生（`msg=md-agent-v1`），与 cookie **互不可替代**；轮换 token ⇒ 两条同时失效（放弃独立吊销） | server + 客户端 |
| **写面（agent 可写的落点，ADR-018）** | 目前**四个**：`/api/judge`（判分落 attempts，judge 独占；**仅 browser 身份**，服务间 Bearer → 403，ADR-062）· `/m/qbank/set_difficulty`（难度标注，只写 `agent_difficulty` 一张 append-only 表）· **`/m/coach/note`**（复盘/评语落 `agent_notes`，按人可见、append-only，ADR-023）· **`/m/picker/plan_write`**（当天题单落 `daily_plan`，**幂等替换**、只能排今天，ADR-027）。**不碰**：`questions`（数据管线产物，只读）、blob（客户端自有状态）、`attempts` 的写入权。⇒ 凭据泄露的最大破坏 = 篡改你看到的难度标注 / 复盘 / 当天题单，**改不了分、改不了题、改不了作答记录**。⚠️ 代价：这是"agent 不碰写面"（ADR-015 决策 5）的**第一个例外**，此后每新增一个写动作都必须单独过 ADR，并同批扩这张表 | server |
| 静态读取 | **匿名只读**（不加门；`web/tests/**` 与 dotfile 一律 403）——定案见 §13.3「静态面是否过 token 门」；原写「见 §7 开放」为悬空引用（§7 无此项） | bridge |
| LLM 直连（出网） | 用户自带 key，只走讲解链路；服务端**不设**代理，**永不**存储 key | 客户端 |
| 运维面 SSH | fail2ban 已在跑（不复述用户职责） | 服务器已有 |

---

## 2.（SUPERSEDED，仅留演进对照）仓库骨架 v1 树

> ⚠️ **本节自 v2.1 起被 §10.B 取代，v2.2 起以 §11 修订树为真值**——保留仅为演进对照，禁止照此搭骨架。
> 质检官 S3 指出的「双真相源」已由本横幅闭合。

```
math-drill/                    ← 工作名（命名开放：可换 kanm-drill 等学生最终定）
├── docs/
│   ├── ARCHITECTURE.md        # ← 本文件 v2 冻结
│   ├── JUDGE_CONTRACT.md      # 判定契约（answer_type 语义 + fail-closed 规则）
│   ├── DECISIONS.md           # ADR 记录（001-005 + 后续）
│   └── BOUNDARY.md            # 继承面边界表（2,606 行存留裁决）
├── server/
│   ├── app.py                 # http.server 入口 + 路由表 + token 中间件
│   ├── judge.py               # fail-closed 判定器（类型驱动）— [Day-1]
│   ├── store.py               # sqlite3(WAL) blob 存储 + 版本仲裁
│   ├── scheduler.py           # [P2a/2b] kp_state + 带时间衰减的加权选题
│   ├── generator_bus.py       # 生成器总线（部署时把 bundle 灌入 questions）
│   ├── report.py              # [P3] 周度薄弱报告（服务端计算）
│   └── config.py              # 常量：端口/token TTL/τ 默认值/rate-limit
├── math/                      # ← 已完成部分迁移至此
│   ├── exact.py               # 已写（454 行/30 断言）—— 唯一存量代码
│   └── generators/            # [P1] Ch1-內行列式；Ch2 矩阵……逐章追加
├── web/                       # fork 自 kaoyan-math-tutor（见 BOUNDARY.md)
│   ├── index/html/css/js/*    # 继承（$保留$清单在边界表）
│   ├── js/api.js              # [新增，~100 行] 唯一存储交互桥
│   └── js/judge-client.js     # [迁移] 判定调用 → /api/judge（移除 parseFloat）
├── scripts/
│   ├── gen_bundles.py         # 生成器 CLI → data/bundle-vN.json（可复现 seed）
│   ├── db_init.py             # schema_version 初始化 + kp 表灌入
│   └── backup_check.sh        # sqlite .backup + integrity_check（systemd timer）
├── tests/
│   ├── test_exact.py          # 已有（迁移到 unittest 统一）
│   ├── test_judge.py          # 10 例回归 + 类型边界攻击组 [Day-1 先红后绿]
│   ├── test_api.py            # 端点契约（本地起服、无外网依赖）
│   ├── test_store.py          # blob 版本仲裁/冲突合并规则单测
│   └── test_scheduler.py      # [P2b 先写] 时间衰减/饱和/新颖性/确定性等
├── deploy/
│   ├── math-drill.service     # systemd：User=math-drill, NoNewPrivileges,
│   │                          #   PrivateTmp, ProtectSystem=strict + ReadWritePaths
│   ├── caddy.block            # 站点块（并入 /root/obsidian-livesync/Caddyfile）
│   └── backup.timer           # SQLite .backup → /var/backups, 保留 7 份
├── data/                      # 运行时数据（.gitignore）
└── README.md / LICENSE / ATTRIBUTION（fork 出处 + MIT 传承）
```

---

## 3. 数据契约（字段表 + 约束，非 DDL）

### 3.1 `questions` — 题库（服务端持有，客户端 bundle 同源离线生成）

> 命名统一（回应复核 M1）：v2 初稿此处写 `qa`，而 ADR-007 / JUDGE_CONTRACT §6 / §1 图用 `questions`。**统一定为 `questions`**，全仓不再出现 `qa` 作为表名。

| 字段 | 类型 | 约束/说明 |
|---|---|---|
| id | TEXT | 稳定 id = hash(gen_params)；同参数再生同题 |
| bundle_version | INT | 生成器产出包版本 |
| kid | TEXT | 知识点 id（与 kp.id 对齐；FK 软约束） |
| type | TEXT | 'choice' / 'blank' / 'solution' |
| **answer_type** | TEXT | **rational 一体化（integer 并入）** / vector / matrix / interval / set / symbolic / self_report |
| stem | TEXT | 题干（KaTeX 语法） |
| options | TEXT? | 选择题 JSON |
| answer | TEXT | 规范答案（可序列化） |
| analysis | TEXT? | 解析（pitfalls/kp 说明） |
| difficulty | INT | 1-4 |
| gen_params | TEXT? | 生成参数快照（可复现性保证） |
| source | TEXT | 'generated' / 'custom_json' / （未来）'textbook' |

**约束**：`answer_type='symbolic'` 的题 → 判定只走 self_report 通道，服务端不猜。

### 3.2 `kp`（知识点注册表 —— 从基底 68 考点树导入服务端，解关注册完整性）

| 字段 | 说明 |
|---|---|
| id | 'c1n1'…（与基底 kid 同构，白嫖评审认可的资产） |
| title / chapter / subject | 展示用 |
| exam | 'all' / ['m1'] / ['m1','m3']（基底现成的考纲作用域，Q6 补充 advantageous） |
| related | 知识点边（薄弱点传播用，Phase 2b） |

### 3.3 `attempts`（append-only，不可修改）

| 字段 | 说明 |
|---|---|
| id INTEGER PK | 单调递增（blob 合并的仲裁键之一） |
| ts | 服务端时间（**不接受客户端时间**，防时钟偏差） |
| qid / kid / correct(0/1/NULL) | |
| verdict | 'server_true' / 'server_false' / 'self_reported' / 'undecidable' |
| user_ms / device | 可选 |

### 3.4 `kp_state`（Phase 2a 才启用；先定粒度）

| 字段 | 说明 |
|---|---|
| kid PK | **粒度 = (user, kid) 一行**——评审定案：一阶决策就是粒度 |
| ef/interval/reps/lapses/due/last_review | SM-2 迁移版 |
| stability/difficulty（P4 可选） | FSRS 二阶字段（预留，不填） |

### 3.5 Sync 契约（blob 合并规则，N=1 简化版）

> ⚠️ **真值位置（v2.7）**：本表的真值已归入 `contracts/blob_merge.md`（§11.9 树）。此处为**人读摘录**；两处不一致时以 `contracts/blob_merge.md` 为准。

| 顶层字段 | 合并规则 |
|---|---|
| ~~attempts[]~~ | ~~append-only 按 id 合并~~ **← 已废弃（v2.5）：ADR-007 已将 attempts 退役出 blob**，服务端 `attempts` 表为唯一事实源；照本行实现会产生双写路径 |
| cards / daily | 按 updated_at **newer-wins** |
| settings | **server 是真相源**；客户端改设置=显式 PUT 特殊段（避免两个设备设置互踩） |
| checkins / game / notes | newer-wins |

冲突仲裁 = 服务端 server_version 单调递增 + 客户端 base_version 匹配；失败 → 返回 409 + 服务端最新 blob。

---

## 4. 判定契约（JUDGE_CONTRACT v0，Day-1 落地）

- **输入**：`{qid, kid, raw_answer:str, answer_type?, user_ms?}`
- **判定器行为**（fail-closed 三分支）：
  1. `rational/vector/matrix` → 服务端解析为规范型 → 精确比对 → correct ∈ {true,false}
  2. 解析失败或类型过界 → `undecidable` → **降级 self_report**（记录 verdict，绝不猜）
  3. `symbolic/self_report` → 一等公民通道，用户读标准答案后自评
- **回归命令**：评审给的 10 例（5 攻击 5 控制）→ `tests/test_judge.py` 首尾对齐；**目标 10/10 且 0 假阳性**
- `norm()` 保留（fork 里最值钱的资产），`parseFloat` 回退**删除**（评审根因 2）

---

## 5. 选题契约（Phase 2b，先写测试后实现）

**权重输入必须是当前时刻可计算的**（评审原话，强制约束）：

```
输入（全部可由服务端注入，无历史累计裸值）:
  win_rate(kid, N=8)          # 近 N 次（默认 8），无 recency-weight，暂不做注入
  days_since_last(kid)
  due_pressure(kid)           # SM-2 due 步迫度
  inherit_wrongs_id_content   # 历史 wrongs 计数必须经 exp(-Δdays/τ) 衰减
  τ 默认 10 天（`config/server.toml` → `[picker] tau_days`，见 §13）
禁止: 无时间边界的历史累计直接加权重（评审根因 1 的反面教材）
```

**先写的单测清单**（TDD 顺序锁死）：
1. 饱和：连续答对 8 次 → 权重不再上升（防"永久简单"）
2. 衰减：同错题 30 天后不再支配权重（防「永久惩罚」——评审立案的镜像病）
3. 新颖性：未练过的 KP 仍排前
4. 确定性：给定 seed 同输入同输出（防 UI 层依赖 rand 影响可复现性）
5. 空态：全新 KP 无状态时的默认权重（N=1 用户第一天的体验）
6. 数量守恒：N=1 升到每日 5-8 题时权重排序稳定（不翻转）

**降级总则**：任何时候判定失败或状态缺失，系统往**保守**侧掉（新 KP 默认权重=经典基底权重，不凭空造新数据）。

---

## 6. 验收门（Phase Gate，措辞要可测量）

| Phase | 验收门槛（不达标不进下一阶段） |
|---|---|
| **1 最小闭环** | ① blob 同步两台设备互通（手动验证清单）；② 判定 10/10 + 0 假阳性；③ **线代 Ch1（行列式）≥40 题可生成**（Ch2 移出 Phase 1 门槛，回应复核 M6）；④ systemd 正常重启自恢复；⑤ **连续 7 天 × 每天 2 题**真实使用 |
| **2a 粒度/状态** | ① state.cards 混合键迁移完成；② kp_state 主键定义 + 迁移脚本；③ 45 save() 全部经服务端（无本地写余留） |
| **2b 选题重写** | ① §5 全部单测先红后绿；② 判定链路无 LLM 参与（审计 grep 证）；③ 真实使用 2 周 |
| **3 反馈** | 周报字段成型 + 错题准入 Obsidian vault（走已知管道） |
| **4 题源扩展** | 高数 Ch ≥2 章机动 + sympy 评估报告（此时**才**决策是否引入） |
| **5 Agent 层** | **以 DSH 为宿主、考研数学做插件**——形态、分期、鉴权、代价与终态触发条件**全部见 `docs/DECISIONS.md` 的 ADR-015**（本行原写"可选 DSH 插件薄客户端"，v2.13 改指 ADR-015；两者不是同一形态，以 ADR-015 为准）。判定链路无 LLM **不变**。 |

---

## 7. 开放微决策（**v2.10 全部收口**）

> 状态：本表**已关闭**。关闭姿势 = 改行加结论，**不删行**（与本文件「不删除、追加状态」的 ADR 纪律一致）。

| # | 决策 | 结论 | 关闭时点 |
|---|---|---|---|
| D1 | 项目名 | **`math-drill`**（T0 起冻结）——⚠️ 原文「工作名，开源前可换」是**错的**：名字已硬编码进 `User/Group=math-drill`（§12.1）、`StateDirectory=math-drill`、`/etc/math-drill/token`、`/var/lib/math-drill`、`/var/log/math-drill.log`、`/opt/math-drill` ⇒ 真窗口是 **T0 前，或永不**；T0 是唯一零成本窗口（名字归 D1，域名子域 `math.zhu2006.xyz` 另计） | v2.10 |
| D2 | `integer` 是否独立于 `rational` | 已定：**合并**（减少类型面，ADR-003 侧） | v2.0 |
| D3 | classroom 处置 | 已定：**隐藏（`enabled=false`）、代码保留**——与 `BOUNDARY.md` 对 `js/classroom.js`（851 行）的既有裁定一致；执行面落在 **T4**（隐藏入口）与 **T5**（fork 测试面） | v2.10 |
| D4 | 认证方案 | 已定：**长效 token cookie（HttpOnly + Secure + SameSite=Strict）** + 派生式会话（§13.3）；CF Access 留待 Phase 3 评估 | v2.10 |
| D5 | τ 衰减常数 | 已定：**10 天**（落点 `config/server.toml` 的 `[picker] tau_days`，P2b 实测后可调）。⚠️ **2026-10-14 如实标注**：`core/picker.py` 的 `pick()` **尚未使用**这个参数（死参数，缺陷-23）—— 接上之前别当它在生效 | v2.10 |
| D6 | fork node 测试落点 | 已定：**`web/tests/`**（整目录搬迁；§11.9 树与 §13.2 的 403 规则已引用它） | v2.10 |

---

## 8. 明确不在 v1 范围（防 scope creep 的边界清单）

- ❌ 多用户 / auth 体系（单用户架构，blob 语义即自证）
- ❌ 推送通知（决策人明确拒绝——容易出 bug）
- ❌ sympy / 任何 CAS（P4 才评估，做能力增量不做阻塞）
- ❌ oplog（方案 A 定案；真实多端冲突 >0/月 才升级）
- ❌ 解答题自动判定（self_report 是一等公民通道，评审 Q7 已裁决）
- ❌ 教材课后题录入管道（P3+ 按需求，暂无数据源）
- ✅ 保留：fork 的 game.js / cards.js（无 key 降级）/ llm.js（讲解侧）/ agent.js（不接线保留）
- ⛔ **红线**：真题库（墨题库）的题目数据**永远不进开源仓库**；fork 作者未声明题目数据授权链——开源仓库里只舒服代码 + 我方生成器 + customQ 用户自带内容

---

## 9. 变更记录

| 版本 | 日期 | 内容 |
|---|---|---|
| **v2.76** | 2026-12-20 | **换 IdP（ADR-067）+ 角色判据按组（ADR-066）+ 评审 P0 止血（ADR-065 修订）**。① **片 18（P0）**：BYOK 删掉用户自填 `provider_url`（SSRF + `startswith` 前缀欺骗），改服务端 `PROVIDERS` 枚举表；用户 key 的请求只带 `Authorization`（不再合并实例 `V2_HEADER_*`）；`/m/feedback/list` 进 `admin_rpc`（跨租户泄漏）；`_USER_KW` 补 `record_report`；`Principal.edge` ⇒ 边缘身份不再下发 `md_session`（那值在 cookie 档判 owner+admin，可提权）；httpx/httpcore 日志降 WARNING。② **片 19（ADR-066）**：管理员判据统一到 `Remote-Groups` 的组（`bridge.auth.admin_group` / `coach` 的 `V2_ADMIN_GROUPS`，与 `V2_ADMIN_USERS` 互斥拒启）；保留名 `owner`/`local` 从代理送来一律 403。③ **片 20（ADR-067）**：Authelia 退役 → **Casdoor 4.38.0**（systemd）+ **oauth2-proxy 7.6.0**（docker，:4180）+ `sso-redis`；Caddy 16 块改写：`copy_headers` `X-Auth-Request-Preferred-Username>Remote-User` 等改名，后端零改动；`/api/*`·`/m/*`·`/coach-api/*` 保持 401，页面 401→302（`rd` 用 `{http.request.hostport}`）；4 个私有 DSH 站（8 块）加 `allowed_groups=admins` 并补上 `request_header -Remote-*`；邀请码注册（`disableSelfSignup`）、`admins`/`members` 组、`owner`/`local`/`root`/`system` 占位禁用。④ 生产实测：zhu 走完整 OIDC 登录后 `/api/state` 200、`set_difficulty` 过闸、`dsh:8443` 200；testmember 全部 403 面正确；邀请码注册建号 → 自动 members。⑤ 门禁：unittest **364** · coach pytest **690** · 契约 87/0/0 · refcheck 全绿。⚠️ 待办：SMTP 未配（注册邮箱当前 `No verification`）、`docs/ARCHITECTURE.md` 旧的 Authelia 叙述留待下片统一改 |
| **v2.77** | 2026-12-20 | **并发舱壁 + 题库热路径下推 SQL + IdP 运维收口（ADR-068，片 21）**。① **SymPy 全局并发闸**：`V2_SYMPY_MAX_CONCURRENCY`（默认 3）+ `V2_SYMPY_QUEUE_TIMEOUT`（默认 10s），闸在 `run_worker_job`（起子进程那层）；排队超时抛 `SympyBusy`（工具回人话、`ok=False`，**没起进程=确定没执行**）；闸**按事件循环分**（`WeakKeyDictionary`）—— 模块级单例会让第二条异步用例 `bound to a different event loop`；env 非法 fail-closed（`make_math_verify()` 构造时就读）。② **Run 并发准入**：`V2_MAX_CONCURRENT_RUNS`（12）+ `V2_MAX_RUNS_PER_USER`（2）⇒ `RunCapacityError` = **429**（带 `Retry-After: 5`；409 仍是"这个会话正忙，去看那一条"）；判据在 `write_txn` 之前 ⇒ 被拒的请求不留 `running` 幽灵；每用户计数**从 `_active` 现算**（不设第二份计数器）。顺手修掉 **原告订单 BUG**：`create_run` 先落库后 `_upstream_for_actor` ⇒ 没配 key 的普通用户得到 400 而那条 `running` 行没人收尾、会话被单活索引永久锁成 409。③ **`/m/qbank/list` 下推 SQL**（`Store.qbank_browse`）：聚合按 kid `GROUP BY` + 作答侧聚合 + 命中页 `LIMIT`；「最新 agent 判定」**必须物化成 CTE**（相关子查询会被每题重算一次）；附加条件走 `_where(extra)`（`where_sql + " AND …"` 在空 where 时是一个 LEFT JOIN 的 ON 条件 ⇒ 假绿）；新增三条索引。实测 `limit=1` p95 **3.7ms**（旧 41ms，11×）、`subject` 3.7ms（35ms）、`difficulty=2` 14.5ms（35ms）。④ **IdP 运维**：`casdoor` 只绑 `127.0.0.1:8000`（`httpaddr`）、`CPUQuota=150%`、**root-only `casdoor-backup.{sh,service,timer}`**（每日 04:20，`/var/backups/casdoor/`，保留 7 份，不读口令）；保留名扩到 `admin`（Casdoor 侧 `zhulab/admin` 已 `isForbidden`）；`casdoor_app` 的 PG 口令当场轮换。⑤ 门禁：unittest **366** · coach pytest **698** · 契约 87/0/0 · refcheck 全绿。⚠️ 待办：前端「设置 → 模型」界面（片 22/ADR-069）、SMTP 未配、`difficulty` 筛选仍 14.5ms |
| **v2.78** | 2026-12-20 | **前端 BYOK「设置 → AI 教练模型」面板 + 教练空 key 引导（ADR-069，片 22）**。① 后端：`GET /api/settings/llm` 增 `providers`（= `coach/llm_keys.PROVIDERS` 的 key 列表，**单源**下发，前端不抄枚举）；② 前端 `components/settings/LlmModelGroup.tsx`：供应商（`Select`，空 = 沿用实例默认）/ 模型名 / API Key（password + 显示切换，`autoComplete=off`）；状态三态（已配置只露末 4 位 / 管理员默认凭据可用 / 未配置）；**明文 key 不落地**（保存后立刻清输入框，不进 localStorage·URL·console）；本地先拦 空/含空白/非 ASCII（零请求）；`VITE_COACH_ENABLED !== 1` 时整块不渲染（保住「非教练/设置页 ⇒ `/coach-api/*` 零请求」）；`Group/Row/Divider` 抽到 `components/settings/group.tsx` 共用。③ `CoachPage.tsx`：`isMissingKeyError()` 命中后端那句 400 detail 时，错误条多一个「去设置模型密钥 →」（`#/settings`）；普通 400 不出这个链接。④ 门禁：tsc 干净 · vitest **635**（39 文件）· coach pytest **699** · unittest 366 · 契约 87/0/0 · refcheck 全绿 |
| **v2.79** | 2026-12-20 | **同 tick 竞态修补 + 构建防呆 + 本地压测基线（ADR-070，片 23）**。① `RunManager` 加**预占名额**（`_pending_global` / `_pending_by_user` / `_pending_sessions`，判定与占位在同一同步段、无 await）⇒ 同 tick 突发不再击穿 `V2_MAX_RUNS_PER_USER`，且同会话并发第二发回到 **409**（不是 429）；两条回归测试**拿旧代码是红的**；② `npm run build:prod`（`VITE_COACH_ENABLED=1` + `frontend/scripts/check-prod-dist.mjs` 产物自检：entry chunk 的开关必须 `return!0`、BYOK 文案必须在）；③ `scripts/loadtest_baseline.py`（只打本机隔离实例）：A 读阶梯 **146 rps@p95 80ms（c=10）→ 99 rps（c=100）**、`difficulty=2` 仅 45 rps；B 纯写 **1,775 写 QPS / 503 = 0.0**；C 教练闸 **2·4 / 12·8 / 恢复 202**；D SymPy 峰值子进程 **3**、排队压到 1s 得 **3 ok / 7 SympyBusy**；R 第 61 个 429、他人 200。报告：`math-drill-audit/loadtest-baseline-2026-12-20.md`。结论：**读路径 CPU 先饱和**，**不建议现在上 PG/Redis**（写锁 0 个 503）。④ `deploy/sso/retire-authelia.sh`（幂等、先归档再删；切流 <24h ⇒ **只提交不执行**）。⑤ 门禁：unittest 366 · coach pytest **702** · 契约 87/0/0 · refcheck 全绿 · frontend 635 + build:prod |
| **v2.80** | 2026-12-20 | **`examTrack` 接进每日题单 + `Bridge._principal` 补 admin_group（ADR-071，片 24）**。① `core/picker.py` 新增 `EXAM_TRACKS` / `exam_matches` / `filter_by_exam`（口径与前端 `examMatches` 一字不差；空或 `all` 全算；查不到 kid 的题保留）；`Bridge.daily_questions(..., exam=None)` **排题之前**收窄题池（agent 排的题单同样受约束：超纲的那道被跳过）。② `GET /api/daily?exam=math1|math2|math3` 可选、**fail-closed 400**（认不出的值不当"不过滤"）；缺省 = 全范围（老调用方/agent/契约零改动）；**响应体不加字段**（`test_unified_server` 的逐键相等会盯着）。③ 前端 `api.getDaily(exam?)` + `queryKeys.daily(exam)`（轨道进 key，换轨道要重排）+ `TodayPage`/`DrillPage` 传 `prefs.examTrack`。④ `Bridge._principal` 补透传 `admin_group`（此前这条路判出的 Principal 永远 admin=False）。⑤ 门禁：unittest **374** · 契约 87/0/0 · refcheck 全绿 · frontend vitest **639** + build:prod · plugin 33 · web 647。⚠️ 待办：DSH 两条今天/选题工具仍按全范围出题（`examTrack` 是本机偏好，服务端不知道） |
| **v2.81** | 2026-12-20 | **ADR-071 修订（片 24 验收回件）**：① **未标考点的题不再漏进有轨道的题单** —— `filter_by_exam` 在显式给 `track` 时排除 `kp` 查不到的 `kid`（生产实测：267 道未映射题里有 34 道概率论书源题，原规则让数二用户约每 8 天刷到一道）；`track` 为空仍全量。② `exam_matches` 归一化 `track`（`MATH2` 也认）；`__all__` 补 `filter_by_exam`。③ **抓到一处假绿**：`Config` 上原本没有 `admin_group` 字段（它在 `AuthSection`）⇒ `getattr(cfg, "admin_group", "admins")` 两条路都退回硬编码默认值，"改 server.toml 的 admin_group" 从未生效；现在 `Config.admin_group` 接上、去掉两处 `getattr` 兜底、新增 `BridgePrincipalAdminCase` 直测两条路同口径。④ `queryKeys.dailyAll()`（DrillPage 不再手写 `['daily']`）；设置页「考试范围」提示语改成"影响知识树与每日题单的考纲范围"。⑤ 冻结：不把 `examTrack` 做进服务端偏好（DSH 只有 admins 能进）。门禁：unittest **375** · 契约 87/0/0 · refcheck 全绿 · frontend 639 + build:prod · plugin 33 · web 647 |
| **v2.82** | 2026-12-20 | **注册改成「注册页 + 必填邀请码」(ADR-072)**。线上 Casdoor 两处配置：`zhu-sso` 的 `signupItems` 新增 `Invitation code`（visible/required，排在 Confirm password 后）并把 `disableSelfSignup` 改 `false` ⇒ 登录页出现「立即注册」链接、注册页有邀请码输入框。闸门从 `disableSelfSignup` 挪到 `CheckInvitationCode` 的 `IsSignupItemRequired("Invitation code")`：空码服务端回 `invitation-code-required`（实测），带码照旧入 `zhulab/members`。`/signup`（无 applicationName）落 `app-built-in` ⇒ `signup-disabled`，别发。文档：`deploy/sso/README.md` 关键配置表 + 注册入口段重写 |
| **v2.83** | 2026-12-21 | **登录回不到研数（ADR-073）**。① Casdoor 前端把**同源**的 `redirect_uri` 判成「自家页面」⇒ 登录 body type 被强制回 `login`、落 `/apps`；`OAUTH2_PROXY_REDIRECT_URL` 改到 `https://math.zhu2006.xyz:8443/oauth2/callback`，两个 math site block 加 `handle /oauth2/* -> 4180`，应用 `redirectUris` 补该条。② 跳回来了仍 401：`uvicorn` 默认 `proxy_headers=True` 把 `X-Forwarded-For` 写进 `scope["client"]`，而边缘身份判据是 `client_ip == 127.0.0.1` ⇒ `bridge/api.py` 传 `proxy_headers=False`。③ `scripts/prepush_check.sh` 快照补 `frontend/dist` 软链（修 4 个 static-root 假红）。门禁：unittest 375 · 702 · 契约 87/0/0 · refcheck 绿 · prepush --quick 绿 |
| **v2.75** | 2026-12-20 | **评审回件收口（片 9–15）：安全/运维 + 产品闭环 + 限速分桶 + 反熵增 + 文档刷新**。① **片 9**：`backup.service` 加 `UMask=0027` + `backup_check.sh` `umask 027`/目录 0750（主服务的 UMask 管不到备份单元）；`vite.config.ts` 的 `/coach-api` 代理回到 8081 并**删掉 rewrite**（8770 的旧目标已不存在）。② **片 10**：`/m/*` 写 rpc 只许 POST/PUT（`write_rpc` 声明进 manifest + registry 校验 + 方法闸，GET/HEAD → 404）；写方法带 `Origin` 就必须与 `Host` 同源（`Origin: null` 算不同源，缺 Origin 放行）；`deploy/caddy.block` 主 handle 补 `request_header -Remote-*`（与 `/coach-api/*` 块同款）；`deploy/authelia/README.md` 删掉教人加 `not header Authorization *` 的那行。③ **片 11（ADR-063）**：新增两个浏览器专属端点 —— `GET /api/question?qid=`（单题，含 answer/analysis，agent 一律 403）与 `PUT /api/settings`（`blob.settings` 的版本仲裁写，409 + latest）；端点集合 **五 → 七**，四处活载体 + `refcheck` 的 `ENDPOINT_SET_EXPECTED` 同批改齐（C2b 先红后绿）；新增 `Store.question_full()`（与 `_VIEW_COLS` 并列，不动白名单）。④ **片 12**：产品闭环三项 —— 任意题开练（`/drill?qid=…&any=1` 单题轮次：题目走 `/api/question`、判分仍走 `/api/judge`、**不读不写** blob 的 `daily` 段；`QuestionDetail` 的 `inDaily` 闸与「复制题号让 Agent 排题」的绕路文案删除）；SM-2 翻面答案（错题卡背面改从 `/api/question` 取，**只在翻面后请求**，「未在复习通道下发」那句删除）；设置落库（`SyncEngine.pushSettings()` 版本仲裁 + 409 重放一次；`usePrefsActions().set()` 推**生效值**四键全量，只推显式键会把服务端那份 `examTrack` 抹掉 —— 单测钉住）。⑤ **片 13**：限速**按用户** —— 边缘身份（`Remote-User`）桶键由 `ip:` 改 `user:<sha256[:16]>`（部署态来源 IP 恒为回环 ⇒ 按 IP 就是一个全局桶）；`/coach-api/*` 进限速（桶键 `coach:` 前缀，与研数面分账；**只吃限速**，凭据仍归教练）。⑥ **片 14**：`modules/{practice,daily}` 的 manifest 不再谎报 `enabled:true`（module.py 是空壳 ⇒ 声明了不存在的 rpc）；`/api/attempts` 的整表扫描（`list_questions()` 6120 行）改 `Store.questions_by_ids()` 分批 IN（500/批，避开 SQLite 999 参数上限）。⑦ **片 15**：§12.1/§12.2 的过时部署件（ExecStart 的 `/usr/bin/python3` → venv、Caddy 的 8770/strip_prefix/rewrite、vite 的 8770 注释）更正。⑧ 门禁：unittest **350** · 教练 pytest **676** · 契约 **87/0/0** · refcheck C1–C4 全绿 · vitest **622** · 插件 33 · web 647。⚠️ 仍未做：异地备份（要外网存储凭据）、失败心跳（决策人此前明确不要推送类功能 ⇒ 只留 `systemctl --failed` 可见）、题库 `/m/qbank/list` 的整表 + 内存过滤（改成 SQL 聚合 / FTS5 是独立一片）。 |
| **v2.74** | 2026-12-16 | **语料矫正方法论 v2 入仓（ADR-059）**：`docs/CORPUS_REPAIR_METHOD.md` 从「线代 676 题复盘」重写为**跨书通用版**（八本跑完后的账）—— 五层模型（新增 **L0 书契约** 与 **L4 审计**）· RUBRIC2 四条硬判据 + **追加口径表**（编号残字/水印/终式单处 OCR/尾挂尺度）· **回扫纪律**（`agent_rated` ⇔ 三栏 0 KaTeX 错 + 结构硬不变量全过）· **净退率 >10% 触发根因排查** · §0 收工快照（6072 题 / 池 **3661**）· 反模式与挂账；`docs/` 树行补齐 2 篇未入树的文档（CORPUS_PLAN / CORPUS_REPAIR_METHOD；原两行共列 8 篇，并成一行后 10 篇全） |
| **v2.73** | 2026-12-16 | **Caddy 鉴权追平（K1 · P0 线上洞）**：仓内 `deploy/caddy.block` 的 3 处 `@browser { not header Authorization * }` 条件豁免（`math.*` 主 handle / `math-dsh.*` / `dsh.*`）全部删掉 → 无条件 `forward_auth`。该 matcher **只判断头存在、不校验有效性**，带 `Authorization: x` 即绕过 Authelia；`dsh.*` 下游 `go-redirect.py` 零鉴权、直接回含明文 launch token 的跳转页。线上 **2026-12-03** 已修（10 站点块 × 443/8443），仓内模板是**漂移**的旧版 —— 本轮对齐。同时重启 `dsh-math`（11-11 起未换）与 `dsh-eng`（10-30 起未换）**轮换 launch token**；线上复测 443/8443 假头全 401、无 token 泄露；片段用 `caddy validate` 验过（Valid configuration）。§12.2 示例同步去掉 `@browser` |
| **v2.72** | 2026-12-16 | **教练顶栏承接会话：撤掉 240px 常驻会话侧栏（段 6）** —— 根因：整站是浅色 token 体系，浏览器一开强制暗色，导航那种 token 玻璃被整体反色，而 `bg-white/60 + backdrop-blur-xl` 这层**硬写**的半透明白被单独反色 ⇒ 一整条 `#494d4e` 中灰孤岛（**换色号无解**：暗色号在浅色模式下又成黑条）。改法：会话选择收进顶栏 `CoachSessionMenu`（base-ui Popover：当前会话带 `aria-current` 的圆角块、行内重命名/删除、↑↓ 行间移动、Esc 收起回焦、打开时焦点落在当前会话行、窄屏图标常显因为触屏没有 hover、列表 `max-h-[min(56vh,420px)]` 可滚）+「＋ 新建对话」进顶栏（窄屏只留图标）；删掉 `aside` / `sidebarCollapsed` / `PanelLeft` / 窄屏 `Dialog` 抽屉 / `coach-drawer-trigger`（净减 1 个组件文件 + 约 90 行）；窄屏把统计糖丸让位给「新建」。测试：`CoachPage.test.tsx` 7 处适配（4 处用 `openSessionMenu` 助手先开下拉再点行、3 处改等 `coach-session-trigger` 当 gate-ready 信号）+ 新增 `CoachSessionMenu.test.tsx`（6 条：默认无行/aria-current/↑↓ 焦点/点选即收/行内改名/409 就地提示）⇒ vitest **615** 项 / 38 文件；反向验证：强制暗色截图整屏只剩一种深色面，1255px 与 390px 两档实拍通过 |
| **v2.71** | 2026-12-16 | **教练（agent-v2）并入控制台：前并后分（ADR-057）**：第 6 个侧栏入口 `#/coach`（懒加载 `CoachPage` chunk）+ `CoachProvider` 顶层保活 + 站内深链（`coachRoute`，只预填不发送）+ 反代身份闸（`--require-proxy-user`，缺失 401 / 不符 403）+ Caddy `/coach-api/*` 段（`request_header -Remote-*` → Authelia `forward_auth` → `uri strip_prefix` → 8770、`flush_interval -1`）；vitest **609** 项 / 37 文件；`katex` 单份 0.16.47、仍唯一 `vendor-katex` chunk |
| **v2.70** | 2026-12-16 | **教材三本：L2 + 跨书融合 + 部分判定（ADR-056，按 YG 指示止步）**：三本全量 L2（结构/分轨）+ `fuse_textbook` 匹配 351/287/246（补 884 条 analysis，`cross_book`）· 可练性 16 批里跑了 7 批 → jiaocai-1 **158** / jiaocai-2 **62** agent_rated · 未跑 9 批（已切好）· 练池 **3661** · quanjie-2 盲抽 clean 26/minor 24/fatal 0 |
| **v2.69** | 2026-12-16 | **第五本 `tongji-quanjie-2` + quanjie-1 盲抽（ADR-055）**：14 批子代理 → 可练 410（78%）→ 闸回扫退 7（结构 2 + 渲染 5）⇒ **403 agent_rated**；quanjie-1 盲抽 clean 28/minor 22/fatal 0；练池 **3441** |
| **v2.68** | 2026-12-16 | **第四本 `tongji-quanjie-1` + 全解上册 segmentation 缺陷（ADR-054）**：19 批子代理 → 可练 472（62.3%）→ 闸回扫退 4 ⇒ **468 agent_rated**；根因：**题解分离 / 两块并一题 / 同 gid 重复**（空 analysis 154 · 空 stem 32，集中在 4-3/4-4/4-5/7-10）→ 41% false 是 segmentation 的锅，建议重做 segmentation；练池 **3038** |
| **v2.67** | 2026-12-16 | **第三本 `jmdw-gaoshu` + 渲染闸回扫（ADR-053）**：结构 1326/1338 · clean 221 题/180 处 · choice 185 / proof 181 · 34 批子代理 → 可练 1204（90.0%）→ 闸回扫退 11 ⇒ **1193 agent_rated**；**渲染闸回扫**发现 gailv 9 + zheda 14 + gaoshu 9 道 agent_rated 有 KaTeX 报错 → 全退（练池 1400→1377→**2570** 含 gaoshu）；`corpus_audit` FAIL 0 |
| **v2.66** | 2026-12-16 | **第二本 `jmdw-gailv` + cleaning 事故（ADR-052）**：gailv 章 641 · 清洗 · Union-Find 去重 56 组 · choice 77 / proof 43 · 15 批子代理 → 可练 526 → 结构闸回扫 2 ⇒ **524 agent_rated** · 难度 69/324/129/2；事故：`strip_title_fragments` 把 VLM 英文 footer 当标题池 ⇒ 删 `(x) `/`text` ⇒ 高数 q170/q493 公式被切（修：标题块须 ≥3 汉字 + `MAX_TITLE=200`；从 backup 恢复重跑，还要删掉坏状态写的 `pre-split` 快照）；新 `migrate_book.py` · `corpus_audit.py`（FAIL 0）· 全库硬错 82/87 |
| **v2.65** | 2026-12-16 | **金丝雀 `zheda-quanjie` 311 题跑完整 SOP（ADR-051）**：backfill 章 311/311 · block 清洗 109 题 / title 残片 2 · 分轨 proof 33 · 8 批子代理 RUBRIC2 判定 → 可练 **255** / 不可练 56 · 难度 24/173/111/3 · KaTeX 硬错 33/34→**25/26**；全库硬错 82/84（修前 161/167）。产物 `math-drill-qa/rate-2026-12-16-zhedaqj/` |
| **v2.64** | 2026-12-16 | **第 7 轮外审的迁移前置件：L2 通用化 + L1 余项（ADR-050）**：`backfill_structure` 加 **BOOK_PROFILES**（per-book 章节正则 + `习题N-M` 推章号）+ `--pages` 默认整本（旧默认 364 截了 616 题）· `recheck_practiceable` 补 `env_balanced()`（`\begin/\end` 按名配平）· `strip_title_fragments` options 不再当文本切（也不清洗）· `clean_ocr_junk` 章号到 15 + per-book snapshot · `split_question_types` 认 `（A）`/`\mathrm{A}`/`\tag{A}`/`(Å)` + `is_proof` 看 analysis 起「证」+ per-book snapshot · `dedupe_duplicates` 换 Union-Find（3+ 重复簇）+ 6-gram 倒排召回 · `autoLatex` 不吞 `\(`/`\[` · 全库硬错 161/167→**128/131**，vitest 297 / unittest **276** |
| **v2.63** | 2026-12-16 | **第 7 轮外审（方法论+开源对比）的处置（ADR-049）**：①数字纠正（难度 4 档 21→**20**、429→403）；②`normalize_array_specs.py` 补齐 18 处 `array` 列声明（池内 `array_overflow` 归零、池仍 627）；③孤儿题补 provenance；④`autoLatex` 分支2 加 `bracketDepthAt`（条件概率竖线不再被当绝对值 —— 30 字段静默错包）、分支1 闭括号只在有配对时吸收（深度下限 0）；⑤`stemSummary.findDelimitedEnv` 允许 `\end`→`\right` 夹缝 ≤200 字符 + 无 `\right` 也吃 `\left<d>`（摘要 KaTeX 错 65→**15**、`\left` 残留 121→89）；⑥`allbanks_scan` options 逐项/displayMode/`$` 字段单列。全库硬错 161/167→**128/131**；vitest **297**（含并行 coachLink 16）· tsc 0 · unittest 272 · refcheck 绿 |
| **v2.62** | 2026-12-16 | **「请教练讲这题」出站深链（ADR-048）**：题目详情页头部按钮列新增一个**外链**入口，跳到教练（agent v2）的 `/?qid=<题号>&action=explain`。① 新增纯函数 `frontend/src/lib/coachLink.ts`：`coachUrl(qid, action='explain', baseOverride?)` —— 读构建期 `VITE_COACH_URL`，用 `new URL()` 校验（**只认 `http:`/`https:`、拒 userinfo、带 query/hash 判为不是站根**），归一站根尾斜杠后用 `searchParams.set()` 装 `qid`/`action`（**不手拼 `?qid=`**，`: ` 走标准百分号编码）；题号过 `/^[A-Za-z0-9._:-]{1,64}$/` 且**绝不 trim**（与教练侧 `deepLink.ts::QID_RE` 逐字符一致）；任何一处不满足返回 `null` ⇒ **入口不渲染**（不留死链）。② `QuestionDetail.tsx` 头部那排按钮：新增 `<a target=_blank rel="noopener noreferrer">`，样式复用 `buttonClasses({variant:'secondary', size:'sm'})`（不手抄类名）；容器 `shrink-0` → `min-w-0` + `flex-wrap` （三颗按钮在 390px / 错题 Sheet 不再横向溢出；`shrink-0` 会让 `flex-wrap` 永远没机会生效）。③ 红线：只是一个 `<a href>` —— **不 fetch、不 prefetch、不带凭据**（教练侧也只新建会话 + 预填输入框，GET 触发的模型调用是计费型 CSRF）。④ 本轮 **math-drill 零后端改动**（不动 `bridge/`、`core/`、`/api/state`）。⑤ 新增 `frontend/src/vite-env.d.ts`：把 `VITE_COACH_URL` 声明成 `string \| undefined`（`vite/client` 的 `[key:string]: any` 太宽，漏判空值不会红）。⑥ 测试：新 `frontend/src/__tests__/coachLink.test.tsx` **+15**（配置 fail-closed 7 条 / 题号与动作 5 条 / 详情页渲染与安全属性 3 条：href 精确、`target=_blank`+`rel` 含 `noopener`、未配置时**页面上没有这个入口**、渲染不向教练站发请求）；vitest 282 → **297**；`tsc --noEmit` 0 错；`vite build` 无 >500 kB chunk；`python3 scripts/refcheck.py` 全绿。⑦ **未配置即不渲染**：生产构建目前**没有**设 `VITE_COACH_URL`（教练站还没上线），所以线上看不到这个按钮 —— 配了地址并重新 `npm run build` 之后才出现。 |
| **v2.61** | 2026-12-16 | **列表摘要：定界符包裹的环境块（ADR-047）**：题库列表整屏 `\left| 公式块 \right|`（`\left|` 单独进 KaTeX 是 ParseError ⇒ 红字）。根因 `stemSummary.scanStructure()` 只摘 `\begin{env}`，而 `array` 不在 `ENVIRONMENTS`、定界符留在正文。修：新 `readDelim`/`findDelimitedEnv`/`delimitedPlaceholder`，在 `\begin{` 之前整块吃 `\left<d>…\begin{env}…\right<d>`，语义取自定界符（`|`→行列式 · `[]`/`()`→矩阵 · `\{…\right.`→方程组）。实测线代：`[公式块]` 127→**3**、`\left/\right` 残留 128→**4**、1001 个 math 段 KaTeX 0 错；stemSummary.test.tsx 37 条（+7）· vitest 271→**278** |
| **v2.60** | 2026-12-16 | **第 6 轮外审收口：两个新闸门各 1 个 P1（ADR-046）**：① `strip_title_fragments` 的 `clean_text()` **不合并重复 span**（`s0577` 两块同义页眉 ⇒ 同一 `(s,e)` 两条命中 ⇒ 连切两刀吃掉后面 11 字合法解析 `解法二 二次型的矩阵为`）→ 新 `merge_spans()`（去重+合并）+ `options` 纳入清洗 + 从 `-pre-titlefrag.db` 重洗恢复（7115→7093→**7104**）；② `array_overflow()` 三个 bug（`tail.find("\end{array}")` 零深度 ⇒ 外层 `{r l}` 套 4 列 array 误报 **88 处**；`|` 被算作列；`*{k}{c}` 没展开）→ 重写为深度感知 + `_mask_environments()` + `_spec_cols()`（线代真超列 **18 题**）；③ `s0396` 与 `s0371` 重复（相似 0.9765）→ `unverified`；④ 尾修 6 处（s0214/s0503/s0501/s0144/s0378/s0413）；⑤ 5 个备份挪进 `data/backups/`；⑥ ADR-045 三处滞后已改；单测 266 → **272**（array 4 条 + span 2 条）；`verify` **627 / 49** |
| **v2.59** | 2026-12-16 | **第 5 轮外审 §4 的执行：线代收官（ADR-045）**：新 `strip_title_fragments.py` 清 **42 题 / 43 处裸节标题残片**（`矩阵的相似对角化`/`二次型的标准形和规范形`/`283精选精解`…，判据=「header 文本的最长子串、不在正文块里、只在接缝出现」）· `s0157` 题干尾巴「证 因为」挪回解析 · `s0036` 退 `unverified`（题干无设问）· `s0214` `s0556` 回 `agent_rated` · **24 道** `blank` 证明题（解析以「证」起头）改 `type='proof'` · **kid 重标 75 道**（29 NULL + 46 跨章 → 章节感知的 `section→kid` 映射 + 关键词兜底）· 洁净层**盲抽 50 题**（seed 20261216）：47 干净 / 3 轻微（2 处填空结尾 `=`、1 处「方法 8」尾）· `segment_hybrid.py` 把 **HEADING 尾段截断前移**（新 `join_question_blocks()`）· `recheck_practiceable.structurally_complete` 加 **array 超列** 闸 · 实测 `verify` 628/48 · `type` blank 387/choice 103/proof 186 · `kid` 0 NULL |
| **v2.58** | 2026-12-16 | **第 5 轮外审收口：字符守恒 + 假守卫 + 定界符家族（ADR-044）**：外审裁决「站得住」（全库 6120 题 0 回归、顺带修掉其它 bank 36 条硬错），但抓出 **P1 既有 bug**：分支 3 头尾裁剪 `a/b` 跳过后**没回写 `out`** ⇒ 全库 **1364 字段静默丢字符**（31 处非空白：线代 7 根 `|A|^{3}` 左竖线 + 6 个逗号），KaTeX 不报错所以三栏探针看不见。修法：`out += s.slice(st, a)` 回写 + 新 `barePipeCount()`（**成对** `|A|` 一根不剥，奇数根才剥边界）+ `isDelimPipe` 扩 `[bB]igg?[lr]?`/`\s*`/反斜杠奇偶 + `MATHY_AFTER` 加 `[` 与结构闸认 `[`（`\xlongequal [a]{b}`）+ **探针加字符守恒闸**；修假守卫测试（改用 `x^2\left( a 的 值为` 真进分支 3）；vitest 265 → **271**；**DB：其它 8 bank 2367 条旧 `agent_rated` → `unverified`**（备份 `math-drill-20261216-pre-downgrade-other-banks.db`），练习池 2994 → **627**；数字更正：其它 8 bank = 5395 题（非 4747）· `□` = 290 题/726 字符 · 看起来是选择题 429 |
| **v2.57** | 2026-12-16 | **第 4 轮外审的欠账：analysis 渲染 669/676 → 676/676（ADR-043）**：7 条 analysis 失败**不是 OCR 脏、是 `autoLatex.ts` 分段器错**（源码本身完全正确）。根因全是 `\|` 的两义性（绝对值 vs `\left|`/`\right|` 定界符）：① 分支 2 的 `|…|` 扫描把 `\left|` 的竖线当右界 ⇒ `$|\left|$`；② 分支 3 的尾部正则裁剪把 `\right|` 的竖线剥掉 ⇒ `…\end{array} \right`；③ 分支 3 在**空格**处收尾而 `\left(` 还开着（`= 4^3\left(1 - ` / `\dots a_{k}\left(1`）或 `\command` 的参数还没进来（`A^T A\pmb` ← `\pmb {` 中间有 OCR 空格）。修法：新 `isDelimPipe()`（`\left`/`\right`/`\middle` 后、或 `\` 后的竖线不算边界）+ 分支 2 右界扫描跳过它 + 分支 3 尾部裁剪改成按下标扫描 + 新 `delimBalance()` 结构闸（`\left` 净开数 >0 或以 `\command` 结尾且下个字符是 `{` 时**不许在空格处收尾**；只跨空格/制表符，绝不跨中文）。**否决了「无限跨空格」**（试过：539 字段分段变好但 probe 多出 2 条硬错 `s0019`/`s0067`）。实测全库 `autoLatex` 输出**只有那 7 个字段变了**（零附带）；vitest 259 → **265**（+6 条回归：`s0178`/`s0016`/`\|` 范数/`s0197`/`s0375`/中文边界）；unittest 266 · tsc 0 · build 0 · refcheck 全绿；探针 **stem 676/676 · options 412/412 · analysis 676/676** |
| **v2.56** | 2026-12-16 | **第 4 轮外审：块级根因 + 硬判据重判 + 双源对拍（ADR-042）**：`segment_hybrid.py` 拼 stem/solution 时**忘了过滤 `NON_QUESTION_TYPES`**（1099 块 header/footer/page_number 被缝进正文，合法正文 0 块）→ 已修；新 `strip_nonquestion_blocks.py` 对 676 题按块去噪（长文本全局删 / 短文本与页码只在接缝删 / 下一节标题起截断）→ `□` 0 · VLM 0 · fox 0；新 `dedupe_duplicates.py`（block gid 交集 ≥3 判重，8 组）；`recheck` 的 s0556 切分条件修复；dry-run 一律 `?mode=ro`、`Store(db_name=…)` 传文件名、`import_candidates` 加 `--replace-bank` 防覆写锁 |
| **v2.55** | 2026-12-16 | **可练性判定改由对话模型跑（ADR-041）**：网关定位 `127.0.0.1:18766` 无监听 + `OPENCODE_API_KEY` 未设 + `opencode.json` 的 apiKey 是 `{env:OPENCODE_API_KEY}` 占位；676 题按字符预算切 17 批交子代理（并发上限 8）→ 可练 **628/676**、难度 1/2/3/4 = 36/362/255/23；新 `scripts/apply_practiceable_ratings.py`（只写 `verify` + `agent_difficulty`，不整包灌库） |
| **v2.54** | 2026-12-16 | **第 2 轮外审后的止血（ADR-040）**：`core/judge.py` 的 `q_type=='choice'` 分支**没有 A–D 键就 `undecidable`**（fail-closed）；choice 的 `answer_type` 改 `rational`（`self_report` 会让前端渲染自评控件 ⇒ 选项不显示），没抄到字母的 2 道不再分轨；`find_option_block()` 从右往左找选项（`r(A)`/`秩(A)` 不再被当选项起点，7 题复原）· `answer_letter()` 结论句优先 + 否定过滤（`s0400` 答案 A→**C**）· `recheck_practiceable.balanced()` 转义感知（`\{` 不再算未闭合）→ **unverified 80 → 17** · 重复题按题干文本去重（`s0622/s0623`）· 新 `scripts/clean_ocr_junk.py`（页眉 `□□□`/fox/题型尾/`§` 段）`□□□` 134→0 · `backfill_structure.py` dry-run 只读 + `topic` 不再造合成值（82 题 NULL）· 探针扩到三栏（`analysis 669/676`，7 道是既有 `\left|` 切分残留）· 测试补 v8→v9 夹具 |
| **v2.53** | 2026-12-14 | **语料题结构/题型/可练性机械化 + autoLatex 三处截断（ADR-039）**：真实前端渲染 **374/676 → 676/676**（env 按同名配平 / 空格两侧数学 token 才跨 / `____` 当占位符 / `mathEnd` 硬边界 / 行内 `\tag` 降级 / `|…|` 含中文不判绝对值）；`question_provenance` 加 5 列（schema **v9**）；`backfill_structure.py` 回填章/节/题型（676/676，章分布 79/135/112/101/136/113）；`split_question_types.py` 105 choice / 162 proof；`recheck_practiceable.py` 去三处截断 + 结构复核（313 → 81 unverified）；测试 252 / 257 全绿 |
| v1 | 2026-09-14 | 初稿（见 PCA 记录） |
| v1.1 | 2026-09-17 | 外部评审请求发出前的技术请求文档 |
| v2 | 2026-09-17 | **冻结骨架**：吸收评审 5 条修改（判定契约/blob A/选题层重定位/边界表/数字校准） |
| **v2.1** | 2026-09-17 | **§2 仓库骨架被 §10 取代** —— 按决策人 whale-moe 项目的实践章法改为「一切皆模块」（ADR-006）；§1/§3/§4/§5/§6 契约不变 |
| **v2.2** | 2026-09-17 | **§11 追加**：质检官三条地基石定案（core 增 `exact/` / 配置 stdlib 化 TOML+JSON / kp_state=段+attempts 退役出 blob）；允许依赖矩阵 6×6；路由统一 bridge 挂载 `/m/*`；S3 全收 |
| **v2.3** | 2026-09-17 | **三份配套设计文档落地**：`docs/JUDGE_CONTRACT.md`（判定契约 v1：不变量 I1-I6、answer_type 表、fail-closed 决策树、10 例回归 + 6 例类型边界 + 3 条性质测试）、`docs/BOUNDARY.md`（继承面逐文件裁定：源码 9,609 行真值、三处硬接缝、状态字段处置、测试重整、删除候选、合规红线）、`docs/MODULE_TEMPLATE.md`（模块四件套 + MANIFEST 字段表 + 两回调契约 + 七步清单 + 七道质量门 + 反模式表）。另更正 §G 算术错误（源码 9,609 非 10,653） |
| **v2.4** | 2026-09-17 | **执行交接单落地**：`docs/IMPLEMENTATION_BRIEF.md`（角色与权限边界、施工前必读顺序、10 条硬约束及其验收方式、T0-T8 任务序列与每任务验收命令/证据/停止条件、提交规范、六类必须停下的情况、开放决策表、Phase 1 交付物清单）。配套产出：**v2.3** 的 `JUDGE_CONTRACT.md` / `BOUNDARY.md` / `MODULE_TEMPLATE.md`。设计侧至此冻结，执行交 Codex |
| **v2.5** | 2026-09-17 | **消歧补丁**（回应独立复核的 6 条硬悬空 + 7 条次要项，不动设计结论）：① 新增 **§11.9 真值树**（合并版，取代所有「§11.4 树」悬空引用）② 新增 **§12 部署规格**（T7 原先指向不存在的 §3.6）③ **入口点定案 = `python3 -m bridge.api`，删 `core/server.py`**（消除 core→bridge 违规边）④ 新增 **§11.4.1 装载豁免**（依赖纪律与激活器的接缝，含 test_dep_rules 三项检查）⑤ 矩阵 core 行补 `contracts ✓`（与 T1 冲突）⑥ `config/modules.yaml` → `.toml`（与禁 YAML 冲突）⑦ 表名统一 `questions`、§3.5 attempts 行标废弃、`/api/questions` 标注为非端点、Phase 1 题源统一为 Ch1 |
| **v2.6** | 2026-09-17 | **复核第二轮修复**（2 处字面矛盾 + 2 处新缺口 + 卫生）：① T3 产出改正（`core/server.py` → `core/registry.py`）② H10/T5 命令路径改 `node web/tests/run-all.js`③ 新增 **§13 配置与凭据落点**（常量入 `config/server.toml`、token 入 `/etc/math-drill/token` 600 + env 注入 + 缺失拒启、`/setup?t=` 一次性下发 HttpOnly+Secure+SameSite=Strict、轮换流程、验收四项）④ 静态根定案 = `web/`（入口 `web/index.html`，`web/tests/**` 与 dotfile 一律 403），取消含糊的 `web/pages/`⑤ §10.B 补 SUPERSEDED 标记、行内星号误用修正、τ 引用改指 §13） |
| **v2.7** | 2026-09-17 | **第三轮定点修正**（4 条阻塞 + 3 条清单；含 v2.6 补丁自身引入的 2 条）：① §11.9 `config/` 补 `server.toml` + `server.example.toml`（树 ↔ §13 对撞，B1）② `/setup` 定性为**唯一不过 token 门的引导端点**（B2）③ §12.1 `Environment` 补 `MATH_DRILL_TOKEN_FILE` + 增 `StateDirectory` + `data_dir` 改单源（B3a/c/d）④ §13.3 会话值改 **HMAC 派生**（零存储，「轮换即失效」首次真正成立，B4）⑤ 限速语义写死（按 IP / 固定窗口 / **只计失败** / 成功清零，C-1）⑥ 上游 pin `82c0144`（C-2）⑦ §3.5 标注真值归 `contracts/blob_merge.md`（C-3）⑧ T7 验收 6 → **12 项** + 禁止 `docker compose up -d`、`caddy validate` 先行、回滚 sha256 校验。**驳回** B3b（`append:` 日志由 PID 1 在单元命名空间外打开，不受 `ProtectSystem=strict` 限制，`man 5 systemd.exec` 佐证） |
| **v2.8** | 2026-09-17 | **第四轮复核修复**（2 阻塞 + **13 清单**）——15 处逐条见 `DECISIONS.md`「ADR-012 · v2.8 追加」；此处只点前 6 类：① **端口单源**（§12.1 `ExecStart` 去参，绑定只读 `config/server.toml`）② **施工单 T3 验收**补 `/setup` 例外（原「无例外面」字面不可满足；v2.7 漏改的第三处）③ §13.3 写死静态面与鉴权次序（越权 403 先于鉴权 401，静态面匿名可读）④ §13.3 补 T3 凭据注入合规解（临时 token 文件 + monkeypatch，不落夹具）⑤ 真值树补 `core/exact/__init__.py`（实测：无它 `from core.exact import det` 报 ImportError）、补 `tests/test_registry.py`、Ch2–Ch6 省略号改为「Phase 1 不预建」⑥ 顶层域清单补 `data/`；§1 威胁模型「见 §7 开放」悬空改指 §13.3；限速语义按端点分域。**维持** v2.7 对 B3b 的驳回。⚠️ v2.9 更正：本行表头原写「6 清单」，实为 13（账本漏记 5 条，其中含 logrotate 残值） |
| **v2.9** | 2026-09-17 | **第四轮定点复核的三条同型回归 + 护栏立项**：① 账本更正（上行的「6 清单」→ 13，并补指针）② `tests/test_registry.py` 从 `[T0]` 改标 **`[T3]`**（`core/registry.py` 是 T3 产出，T0 无被测对象；原并列写法会被读成"越界/空壳/红"三解）③ `config/server.toml` 的 `data_dir` 注释「开发态可覆盖」改为「改本文件即可（无 env/CLI 覆盖）」，与 §13.1 单源口径对齐 ④ **新增 §14：`scripts/refcheck.py` 立项**（三类机械检查 + 豁免表 + 负例自测要求），把四轮来的"改 A 没回扫 B"从人眼核对改为机器红/绿 |
| **v2.13** | 2026-09-19 | **ADR-015 入库同批**：① **§11.9 真值树新增顶层域 `dsh/`**（DSH 插件集宿主层，形态全以 ADR-015 为准；目录尚未创建）② **三条纪律第 1 条的顶层域清单补 `dsh`** ③ **§6 验收门第 5 行「Agent 层」由"可选 DSH 插件薄客户端"改指 ADR-015** —— 两句不是同一形态。⚠️ **账本更正**：本表此前跳号——`v2.10` / `v2.11` / `v2.12` 三个版本号已在正文中使用（§7 标题、§12.2 注、§13.3 注）却**从未入表**，为既有漂移，此处如实记录，不补造内容。 |
| **v2.14** | 2026-09-19 | **Bearer 施工前置的仓库侧两处修正（回应 Bearer 设计规格第二轮评审的 L1，与既存泄露面实测）**：① **§13.1 限速语义注①改计数键**：原写「计数键 = 来源 IP」，与 **ADR-015 决策 3「按凭据分桶」正相反**（评审核实 L1：两条**曾同时在本仓库里**，且全文 grep `Bearer\|服务间\|凭据分桶` = 0 命中）⇒ 改为「**按身份分桶**（浏览器/未鉴权 → 来源 IP；**服务间凭据 → `agent:<sha256[:16]>`**）」并**如实标注落地状态**：该档在 Bearer 落地前**实现里是空的**。⚠️ **不改任何数值**（`api_per_minute = 60` 原样）⇒ refcheck 的 C2 单源值清单**不受影响**；本处**无机械护栏**（C2 只比值不查语义），只能靠 ADR 纪律。② **新增实测依据**：部署态 `client_address` 恒为 `127.0.0.1`（反代在后、未读 `X-Forwarded-For`）⇒ 现有"来源 IP"档**退化为单一全局桶**。③ **§13.3⑤ 加实测更正（既存缺陷，登记不修）**：请求行整条进日志 ⇒ `/setup?t=` 的**主 token 已明文落盘 10 次**；文件权限 **0644**；处置待办 = 不记 query + 收 0640 + 显式 。④ **第三轮评审 N1/N2 顺带修正**：§13.1 代码块内 `api_per_minute` 的注释与 `config/server.toml:15` 的「每来源 IP」一并改「**每桶**」（与注① 相隔 8 行、原为自相打架；C2 只比值不查语义 ⇒ 改前改后都全绿，属无护栏处）；§13.3⑤ 注追加 **④「`/setup` 的锁在部署态也是全局的」**（任何人 3 次错 `?t=` ⇒ 对所有人锁 1 小时，含运营者，窗口内无法自救除重启），**键不改但登记在明处**。 |
| **v2.15** | 2026-09-19 | **ADR-015 决策 3 落地：服务间 Bearer 凭据（施工前置第 4 条完成）**。规格 = `~/workspaces/claude/任务-math-drill-Bearer设计评审-20260919.md`（三轮评审：v1「不可施工，2 阻塞」→ v2「仍不可施工，B3′/B4」→ v3 三问全过 → v3.1 收 7 条清单）。① **凭据派生**：新增 `AGENT_MSG = b"md-agent-v1"` 与 `agent_value()`（域分离；与 `session_value` 同源不同域、互不可推导）② **身份判定单点**：新增 `bearer_of()` / `identity()`（`browser`/`agent`/`anon`）/ `bucket_key()`，`authed()` 改为 `identity != "anon"`（不再自己比 cookie）③ **限速分桶**：`hit_api` 形参 `ip` → `bucket`，唯一调用点 `:321` 改传 `bucket_key(self)`；**`/setup` 三个调用点仍按 IP**（鉴权前的引导入口，改了会静默失效）④ **修既存 B2**：`_refresh_cookie` 由**无条件**改为**仅 `browser`** —— 原实现会把浏览器会话值经 `Set-Cookie` 发给持 agent 凭据者 ⑤ **同批文档回扫（本变更自己的"兄弟项"）**：§1 威胁模型表**新增「服务间凭据」一行并改写 `:53`**；§11.5 两处、§11.9 树注、§13.2 端点表、§13.3 静态面注、T7 验收②、`IMPLEMENTATION_BRIEF` 验收段的「token 门」措辞一并改「**凭据门**」 ⑥ **测试**：`tests/test_api.py` 新增 12 条（规格 §3.8 用例 1–15 的可自动化部分），并**修测试自身结构** —— `RateLimitCase` 原继承整套契约用例，额度压到 3/min 后会把"4 次错凭据都该 401"变成限速 429（假红），故拆出 `ServerCase` 只放夹具。**⚠️ 部署态尚未生效**（仓库已改，服务器仍是旧构建，随下次部署生效）。 |

| **v2.16** | 2026-09-19 | **`dsh/` 骨架落地：桥接插件的宿主半边（ADR-015 分期 Phase A）**。① **目录建成**：`dsh/README.md` + `dsh/math-drill-plugin/`（`package.json` 声明 `dsh.bundle.patch`；`cordis.patch.yml` 只 `insert` 一行；`src/` 五个文件；`tools/link-dsh-deps.mjs`；`tests/`）② **接入面**：`dsh plugin --profile <name> add <本地路径>` ⇒ pnpm 链接 + loader 按 `dsh.bundle.patch` **自动 reconcile 进 `dsh.profile.bundles`**（实测：profile 的 `dsh.profile.bundles` 由 2 → 3 项，`--dump-config` 里出现 `id: math-drill-dsh`）③ **能力**：两个**只读**工具 `math_drill_progress` / `math_drill_today`（Bearer 凭据，0600 文件 + 环境变量覆盖）④ **红线进代码**：`src/client.js` **只有 GET**（写面不存在，ADR-015 决策 5/代价 5）；`src/summarize.js` 的 `stripQuestionAnswers` **剥掉 `/api/daily` 的 `answer`/`analysis`**（agent 在讲解侧，不在答案侧）；⑤ **护栏**：`node --test` **17 条**（凭据纪律 / wire 行为 / 红线 / 接线；含真调 `apply()` 与真 `defineTool`）⑥ **机械护栏补位**：`scripts/refcheck.py` 的 `TOP_DOMAINS` 补 `dsh`（v2.13 登记的"本行的正确性不靠检查器"到此闭合）；`.gitignore` 增 `node_modules/`（插件依赖链接可再生产）。⚠️ **两条实测发现（都是跑出来的，不是读出来的）**：**(a)** `link:` 装的插件**必须自带可解析的 `@deepseek-ai/*`** —— Node 按包的真实路径做父级查找，走不到 `$DSH_HOME/profiles/node_modules`，缺失时**整个插件树拒绝加载**（宿主启动失败，不是"功能没开"）；故有 `tools/link-dsh-deps.mjs`（照生态惯例建插件自己的 `node_modules`，但**不联网**：链到本机 DSH 的同名包，版本必然等于宿主）。**(b)** 本机 `$DSH_HOME/profiles/node_modules` **整目录悬空**（435 条断链，指向已卸载的 AppImage 挂载点 `/tmp/.mount_…`）—— 它只是"扁平回退目录"，**不是真源**；脚本因此改从安装树（`harness-versions/<hash>/packages/*/*`、`vendor/*`）取。⚠️ **部署态与仓库态**：插件读 `https://math.zhu2006.xyz`，服务器仍是 v2.15 之前的构建（Bearer 随下次部署生效）。**Phase B（客户端半边 / UI 槽位面板）未开工**：它需要 DSH 的浏览器构建产物格式（`window.__ModuleLoader__.load`），因此要先装 `tsdown` 工具链 —— 明确**不**手写 `lib/client.js` 包装（那是把构建产物当源码维护）。 |

| **v2.17** | 2026-09-19 | **Bearer 上生产 + 桥接插件装进真实 profile（ADR-015 决策 1/3 的端到端打通）**。① **生产部署面只有一个文件**：先核对 `/opt/math-drill/bridge/api.py` 的 md5 = 本地 `HEAD` 版（`62cb4827`，逐字节相同，**说明服务器无未登记的本地改动**）⇒ 备份为 `api.py.bak-20260919-233619-pre-bearer` ⇒ 覆盖新文件（md5 `592f9f5e`，644 ubuntu:netdev，**用目标机的 `/usr/bin/python3` 3.12 编译 + import 自检通过后**才重启）⇒ `systemctl restart math-drill`。**回滚 = 把 `.bak` 覆盖回去再 restart**（一条命令，见 §12）。② **生产机七项实测**（凭据值在服务器进程内派生，**全程不回显**）：匿名 `/api/state` **401** / 正确 Bearer **200 且响应不含 `Set-Cookie`**（B2 修复生效）/ cookie 值当 Bearer **401** / Bearer 值当 cookie **401** / 真 cookie **200 且仍带 `Set-Cookie`**（滑动续期未受影响）/ `/api/daily` 匿名 401·Bearer 200；静态面 `GET /` 200、`/js/app.js` 200、`/tests/run-all.js` **403**、公网入口 `https://math.zhu2006.xyz/` **200** ⇒ **手机主场景零影响**。③ **服务间凭据落到本机** `~/.dsh/math-drill/agent-credential`（**600**，65 字节；值经 ssh 管道直落文件，**不进任何会话/命令/文档**），并用该文件走**公网**实测 `/api/state`、`/api/daily` 均 200。④ **插件装进真实 web profile**：`dsh plugin --profile web add …/dsh/math-drill-plugin` ⇒ `dsh.profile.bundles` 追加 `@math-drill/dsh-plugin`（**追加在末尾，其余 11 项一字未动**）⇒ `--dump-config` 145 条目含 `math-drill-dsh` ⇒ **真实 profile 启动实测干净无错**（`dsh web --no-open --port 0`）。⚠️ **两条如实登记**：**(a)** 改前已备份 `~/.dsh/profiles/web/package.json` 与 `cordis.patch.yml`（`.bak-20260919-233544-pre-math-drill`）；`pnpm add` 顺带重写了该 profile 的 `pnpm-lock.yaml`（pnpm 自身行为，非手改）。**(b)** 生产机 `/opt/math-drill` 的 `bridge/api.py` 现在**领先其 git HEAD（fb8af77）**——本次是"文件对文件"的部署，工具链里没有 `git pull` 这一步；下次部署时须把这一步补进流程，否则 `git pull` 会静默覆盖它。 |

| **v2.18** | 2026-09-19 | **Phase B 落地：客户端半边（UI 槽位面板）—— ADR-015 分期到此两半俱全**。① **注册点**：`src/client/index.ts` 往 `conversation.input.dock`（**`list` 型 = 追加位**，官方与 ui-goal 都只 append）插一条「考研数学」状态条；**不碰任何 `single` 型槽位**（决策 6）。② **凭据不出宿主**：宿主半边新增只读路由 `GET /math-drill/summary`（`ctx.webServer.register`），浏览器只拿到**已剥掉答案**的文本摘要 —— 服务间凭据永远不进浏览器。③ **构建按生态既有路线**：官方 per-package 预设（`packages/client/tsdown.client.ts`）**不在安装包里**，故按生态惯例**镜像**它到 `tsdown.config.ts`（去掉我们用不到的 CSS Modules 段；loader 契约那三行 banner/intro/footer **逐字照搬**），产物 `lib/client.js` = `window.__ModuleLoader__.load({id, factory})` 包装；`tools/build-client.mjs` 是壳，tsdown **从本机已有的一份链入**（不联网装新依赖）。④ **实测（真机，非推理）**：真实 profile 启动干净；页面 boot graph 含 `@math-drill/dsh-plugin`；`GET /plugins/@math-drill/dsh-plugin/client.js` → **200 / 3285 B / text/javascript**；`GET /math-drill/summary` → `{"ok":true,...}` 回真数据（当时 `server_version=7`、8 道题、**无 answer/analysis**）。⑤ ⚠️ **本批自己引入过一次"宿主起不来"**（如实登记）：我把宿主路由注册的方法名猜成 `ctx.webServer.registerRoute`，真名是 **`register`**（`@deepseek-ai/dsh-host-webserver` 的 `WebServer`）⇒ **真实 profile 启动直接失败**；更糟的是**测试桩用了同一个错名字**，于是测试全绿。**修法（不是改对了就算）**：测试的桩改锚在**真实服务原型**上（`WebServer` / `ToolRuntime`），并加一条**桩自检**用例 —— 真原型上不存在的方法名必须当场抛（本项目"校验器必须先被校验"的第五条的又一次应用）。⑥ **命名更正**：原 `src/client.js`（math-drill HTTP 客户端）改名 `src/math-drill-api.js` —— 生态约定里 `src/client/` 专指**浏览器半边**，同名两义必然误读。⑦ 插件测试 **21 条**（新增：客户端产物 shape 4 项断言 + 摘要路由正/反例 + 桩自检）。 |

| **v2.19** | 2026-09-20 | **DSH 插件对标改进（B1–B4 落地 / C1 驳回 / C5 维持）** —— 依据 2026-09-20 独立评审（`~/workspaces/claude/复核报告-math-drill-DSH插件对标改进-20260920.md`，判"有保留地可施工：2 阻塞 + 13 清单 + 2 改判"）。① **B4 消掉两处真值**：新增 **`dsh/math-drill-plugin/src/shared/contract.js`**（`STATE_PATH` + `STATE_SCHEMA_VERSION` + `isStateResponse`），宿主与客户端**相对 import** ⇒ tsdown 内联；**并实测**（评审 Z1 要求）：产物里仍只 `require("react")`，purity 闸门未拦。响应体加 `schemaVersion`，客户端遇未知版本**明说**而不是硬读。② **B1 文案进 locale 字典**：`src/client/index.ts` 注册 `math-drill` 命名空间（zh/en **键对齐**，有测试），槽位注册带 `locale: NS`，组件优先用座位 `t`、无座位时回退**同一份字典**（不是第二份真值）；源码里产品可见字符串**只剩字典**（验收口径含"注释除外"）。③ **B2 样式换语义 token**：改用 `--dsw-alias-border-l2` / `--dsw-alias-brand-primary`，中性边框 `0.5px`；**不**用 `--dsw-elevation-*` —— 评审实测该前缀在本机 0.1.1-rc.1 **全树零命中**，且本元素是扁平行不是浮层。④ **B3 信息边补全包名**：`dsh.client.inject` 由 `[]` 改为 `["@deepseek-ai/dsh-client-ui-slots","@deepseek-ai/dsh-client-locale"]`（评审 Q1：该字段定义是 **package-name** 边，官方 40+ 例与本机 4 个第三方插件**无一例外**）。⑤ **C1 驳回并接受**：`immediately: true` 是**基础设施行**专用（官方 10 例全是 locale/runtime/theme/hmr 之类），我们的追加型状态条用它=滥用 ⇒ **不加**。⑥ **C5 维持不换槽位**：`composition.dock` 带 `!hero` 守卫（`ConversationRoot.tsx:156`）、`input.dock` 没有（`:164`），而 hero 对"刚开但空白的会话"也为真 ⇒ 换过去会在最该出现的时刻消失。⑦ **评审自身纠正一条**：list 型槽位**确有**影子化优先级（`ui-slots/src/index.ts:490-496` "Cell shadowing rank"）—— 我原先的担忧成立。⑧ **同批修掉评审点出的账本漂移**：真值树里的测试条数（原写 17，实为 **27**，"以实跑为准"）；`dsh/参考-官方文档与生态.md` 的素材文件名/路径对照、`--dsw-alias-*` 计数改为**两个口径**（定义 78 / 出现去重 80）、补"升级宿主前重取 `PLATFORM_MODULES`"前置条件。⑨ **未做**（评审判该做但需先查契约）：C2 工具卡片、C3 设置页、C4 斜杠命令 —— 开工前先查 `Slots.listSubTree` 与 `slash.registerSource`（`packages/extensions/ui-cordis/src/client/index.ts:168`）。 |

| **v2.20** | 2026-09-20 | **定点复查（第二轮）的账本修复：3 阻塞 + 7 清单全部就地改** —— 复查报告 `~/workspaces/claude/复核报告-math-drill-DSH插件对标改进-定点复查-20260920.md`（落地面 **14/14 全对**，账本面 3 阻塞；其判词："账本自身的假落点比落点错更毒 —— 下一轮的开工依据就是账本"）。① **假落点**：任务书 §12 声称"§5 B1 已改引 `:115`"而 §5 实际仍写 `:113` ⇒ **§5 依据行就地改成 `:115`**（并注明原值），§12 那句由假变真。② **被推翻的原句留着**（`§5` 仍引 `:24` elevation、仍写"79 个"、仍是不可执行的"从宿主导出"）⇒ **三处全部就地改写**（不追加）：改引 `web-styling.zh.md:21`+`:25`、计数改两口径（定义 78 / 出现去重 80）、B4 验收改为"共用契约 + 实测 build"。**这是本项目第二次记录"在别处追加说明、被修正原句原样留着"的形态**。③ **新文件未进真值树**：`src/shared/contract.js`（B4 契约的唯一真源）与既存的 `src/summarize.js` 都缺席 ⇒ 两处真值树（本文 §11.9 的 `dsh/` 段 + `dsh/README.md` 目录树）已补。④ **代码侧两条**：删掉**无引用方**的死导出 `SUMMARY_PATH`；`locale` **移出 `inject`** 改走 `ctx.get('locale')` —— 硬 inject 会让宿主缺该服务时**整块面板静默不激活**（比"没座位就回退"糟），并新增 1 条测试专测"没有 locale 服务也照常激活、照常注册槽位"。⑤ **live 陈述扫干净**：`dsh/README.md`（分期段/目录树/构建提醒/明确不做）、`dsh/math-drill-plugin/README.md`（"还没做 Phase B"→ 已落地那节；它进 `files`）、`DECISIONS.md:271`（"Phase B 未开工"→"也已完成"）。⚠️ **本轮我自己又踩一次同型坑**：改完 `src/client/index.ts` 直接跑测试 ⇒ 全红，因为**产物 `lib/client.js` 不会自己更新**；已在两处 README 写明"改了 `src/client/**` 必须重跑 `node tools/build-client.mjs`"。⑥ 插件测试 **28** 条（本行即当前口径）。 |

| **v2.21** | 2026-09-20 | **第三轮定点复查（复查2）的 4 条清单：2 补登记 / 1 删死码 / 1 回扫** —— 复查报告 `~/workspaces/claude/复核报告-math-drill-DSH插件对标改进-定点复查2-20260920.md`（**0 阻塞**）。① **locale 失败模式换位置了，登记旧的** ⇒ 补登记：`ctx.get('locale')` 是**一次性读取、不重试** —— 缺 locale 时面板照常出现（这是我们要的），但**locale 晚到的宿主会永久走中文回退**（新路径）。官方第三条路 `ctx.inject(deps, cb)` 能等到服务再回调，但**把槽位注册挪进回调会退回"面板可能永不出现"** ⇒ 评审判"当前实现是局部最优、不建议照搬"，**只登记**（写在插件 README 的"已知取舍"）。② ⚡ **`dsh.client.inject`（包名边）与运行期 `inject` 故意分叉，不要去"对齐"**：前者是**信息性包名边**（`manifest.ts:58`），我们留着 `@deepseek-ai/dsh-client-locale` 是"确实碰过 locale 包"的唯一记录，一致性驱动的下一轮会顺手删掉它 ⇒ 两处 README 都写明"不要对齐"。③ **删死码**：`src/client/index.ts` 的 `typeof ctx.get === 'function' ? … : ctx.locale` 兜底分支**永不执行**（`context.d.ts:28-29` 证明 `ctx.get` 恒为函数），且真执行时会报 `service "locale" is not declared`（未声明 inject 按服务名访问）⇒ 删掉，只留 `ctx.get?.('locale')`，注释里留依据。④ **回扫残留**：`dsh/math-drill-plugin/README.md` 的标题/首段与 `package.json` 的 `description` 三处同义陈述（原写"宿主半边"）一并改成"宿主半边 + 客户端半边"；任务书 §5 加"读法声明"（该节"现状"是提案时点快照，判落地看 §12–§14 与代码）。⑤ 产物重建 **7825 B**，插件测试 **28** 条全绿。⚠️ **留给下次复核前的必做项**（复查方按红线不启进程、点名要生成方跑）：**真机测挂载顺序** —— locale 相对本插件的激活先后、已注册槽位的 `locale` 选项能否事后补、`dsh.client.inject` 包边是否驱动预取；这三条同时决定 ① 与 ② 的严重度。 |

| **v2.22** | 2026-09-20 | **C2 落地：`math_drill_*` 的工具卡片**（对标清单里评审判"该做且风险最低"的一条；C3 设置页 / C4 斜杠命令仍待）。① **契约先查后写**（官方 Skill 的第一条纪律）：`tool.call.toolview` 是 **`keyed` + `scope: session`**、owner props 是 `ToolCallOwnerProps = { callId, toolName, block, cwd?, home?, openFile, inspect? }`（`packages/client/ui-tool/src/client/contract/slots.ts:29-44`），`block` 用 `'kind' in block` 判落定、落定节点带 `content: ContentBlock[]` / `isError` / `error`（`packages/client/runtime/lib/types/client/sessions/conversation.d.ts:165-185`）—— 两处出处写进新文件 `src/client/MathDrillCard.ts` 的文件头。② ⚠️ **关键发现（决定实现形态）**：官方源码注释明写 **"a keyed hit REPLACES the generic row"**（`ui-tool/.../tool-call-model.ts:29-36`）⇒ **注册了 key 却不自己渲染输出，用户就看不到工具结果**；卡片因此自己画标题 + 状态记号（⏳/✓/⚠️）+ 正文（>12 行折叠）。③ **卡片文案也进字典**（新增 5 个键，zh/en 仍键对齐），**`dsh.client.inject` 补 `@deepseek-ai/dsh-client-ui-tool` 包边**（信息性边，说明我们确实依赖该槽位）。④ **测试 30 条**：新增 2 条（落定结果画出正文；运行中/出错两档不空白），并把原断言从"只注册 1 条"改为"1 条状态条 + 2 张卡片"（含"没有 locale 服务时三条都照常注册、都不声明命名空间"）。⑤ 产物重建 **11139 B**，`require` 仍只有 `react`（新增卡片走相对 import ⇒ 内联，未破 purity 闸门）。 |

| **v2.23** | 2026-09-20 | **C4 落地：`/math` 斜杠命令**（对标清单里"契约先查再写"的第二项）。① **契约（本机 0.1.1-rc.1 逐字核过）**：`ctx.commands.register({ name, description, input:{hint}, handler })`；handler 收 `CommandInvocation{ commandId, agent, rawInput, attachments, signal }`、返回 `{kind:'success', text?}` / `{kind:'error', text}`；名字须匹配 `^[a-z][a-z0-9_-]*$`（`packages/interaction/commands/src/index.ts:28/34-48`、`…/types.ts:27-34`；本机现成用例 `/goal` = `command-goal/src/index.ts:190`、`/feedback` = `command-feedback/src/index.ts:101`）。② **三条分支**：`/math`·`/math progress` → 进度；`/math today` → 今日题单（**答案与解析不在内**）；其它参数 → `{kind:'error'}` + 用法提示；失败（缺凭据 / 401 / 连不上）也回 `error` 文本而**不抛**。③ ⚠️ **`commands` 走 `ctx.get` 而非 `inject`** —— 沿用 locale 那条教训：硬 inject 会在缺该服务的宿主上把**工具与路由一起拖住**（静默不激活）；现在只是少一条命令，且有测试专门盯这条路径。④ **测试 33 条**（+3：三分支 / 缺凭据报错 / 无 commands 服务时不拖住工具与路由）；`tools/link-dsh-deps.mjs` 增链 `@deepseek-ai/dsh-commands`，让测试桩仍锚在**真实服务原型**上（不自己发明方法名）。 |

| **v2.24** | 2026-09-20 | **本地"干净环境"测试台 + 两个工具链 bug**。决策人要求"别在日常 DSH（插件很多）上验证，要模拟服务器那种轻量新环境、走 web 端口" ⇒ 新增 **`dsh/tools/local-test-env.sh`**：独立 `DSH_HOME`（默认 `~/dsh-math-test`）＋最小 profile（**只 `@deepseek-ai/dsh-base` + `dsh-web-app` + 本插件**，实测 bundles 恰好 3 项）＋凭据复制为 0600；子命令 `setup / start / check / stop`，默认端口 **39192**（避开日常 39191），**完全不碰 `~/.dsh`**。**实测通过**：首页 200、boot roster 含 `@math-drill/dsh-plugin`、`/plugins/…/client.js` 200、`/math-drill/summary` 回真数据（`schemaVersion:1`）。② ⚠️ **新环境立刻抓出两个工具链 bug（都不是插件本身的）**：**(a)** 脚本原先只赋 `DSH_HOME` 未 `export` ⇒ 子进程 `dsh plugin add` 跑到**真实 `~/.dsh`** 上，"干净 profile"根本没建，而自检还在真 profile 上"通过"（自检与被检对象错位）；**(b)** `tools/link-dsh-deps.mjs` 的安装树扫描白名单只含**运行期**依赖 ⇒ 两份**测试期**依赖（`dsh-host-webserver` / `dsh-commands`）只能靠 profile 的扁平回退目录解析，而该目录指向 **AppImage 挂载点的临时链接**（桌面端一退出就断）⇒ 桌面端没在跑时 setup 直接失败；同时 `tsdown` 的搜索根必须**同时**看真实 `~/.dsh` 与 `$DSH_HOME`（它住在 `~/.dsh/dsh-browser` 的 store 里）。两处均已修 + 注释留因。③ ⚠️ **另一条环境事实（非本仓库问题，但影响验证）**：决策人日常桌面端是 **Aug-21 的 AppImage（旧一代 harness）**，而 `~/.dsh/.credentials.yaml` 自 9/8 起是 **versioned 格式**（`version: 1` + `refs:`）⇒ 桌面端启动即失败；**已把该文件退回旧格式（扁平映射）并留备份**，同时告知"新版 CLI 会自动迁移回 versioned ⇒ 两个入口别混用"。 |

| **v2.25** | 2026-09-20 | **UI 美化 + 公式渲染（回应决策人「公式没渲染出来 / 不够好看」）**。① **渲染件换官方的**：`@deepseek-ai/dsh-client-ui-primitives` 的 `MarkdownText({ text })`（内置 KaTeX）—— 该包**本来就在 `build/web-platform.ts` 的平台表里**、其 CSS 随宿主加载 ⇒ **零新依赖、零新机制**；卡片与状态条共用。产物 `require` 从 1 件（react）变 2 件（+ui-primitives），**都在平台表内**，purity 闸门未破。② **裸 LaTeX 包定界符**：题库题面是中文与数学式混排、`\begin{vmatrix}…\end{vmatrix}` **没有 `$`** ⇒ markdown 不当数学渲染、用户看到反斜杠；宿主侧 `summarize.js` 新增 `toMarkdownMath()` 把数学环境包成 `$$…$$`（实测：状态路由文本出现 **16** 处 `$$`，题面渲染为「计算范德蒙德行列式 `$$\begin{vmatrix}…\end{vmatrix}$$` 的值。」）。③ **卡片正文不再按行截断**（按行截会把矩阵公式截半）。④ 状态条加 `--dsw-alias-bg-layer-1` 底色与 10px 圆角，正文由 `<pre>` 纯文本改为 markdown。⑤ **测试 35 条**（+2：`toMarkdownMath` 单测 + `summarizeDaily` 端到端）。⑥ 客户端测试的 `require` 桩同步允许平台表内的第二件模块（表外仍当场报错）。 |

| **v2.26** | 2026-09-20 | **UI 第二轮：换成官方组件形态（状态丸 + 折叠行）**。① **状态条改一行式**：原来是多行正文塞在窄条里（顶开输入区、难扫）⇒ 现在 `[考研数学] ⚡ 今日 0/7 · 🎯 还有 N 天 · 🔥 N 分钟 · 数学一 [↻]`，明细留给 `/math` 与卡片（对标 `statusbar-config` / `lookatstudy` 的形态）。为此**契约加字段 `brief` 并升 `STATE_SCHEMA_VERSION: 1 → 2`**（本插件两半同包同批更新；客户端遇未知版本仍会**明说**而不是硬读）。② **标签用官方 `Pill`**（无 `onClick` 时渲染 `<span>`），状态条圆角 999px、底色 `--dsw-alias-bg-layer-1`。③ **卡片改用官方 `DisclosureRow`**（**受控**：`open` / `onToggle`；我们默认**展开** —— 决策人的抱怨正是"看不到东西"），头部 `icon` 是 `Pill`（✓/⏳/⚠️）+ 标题带首行摘要，正文仍由 `MarkdownText` 渲染（公式）。④ **测试 37 条**（+2：`summarizeBrief` 单行/无开局两例；另在接线测试里断言响应带单行 `brief`）。⑤ 实测（干净测试环境，端口 39192）：`{"schemaVersion":2,"ok":true,"brief":"⚡ 今日 0/7",…}`。 |

| **v2.27** | 2026-09-20 | **方向校正（决策人定调）：DSH 不做"题目的第二展示面"，插件只做"数据桥 + 小组件"**。决策人原话：题目/做题/解析**都在研数控制台**；DSH 的价值是 **agent**，插件要做的是**实时与研数 web 互通**、用**几个小组件**展示必要进度数据，并在"真正交流产生数据"后**写回控制台**。① 据此**工具改为只回数据**：`math_drill_today` 现在回「题数 / 考点分布 / 难度分布 / 题型分布 / **题号**」，**不回题面、不回答案**（实测：`今日题单：8 题 · 考点：l1n1×8 · 难度：3×4、4×2… · 题号：lin.det.af13…`）。② **删除 `toMarkdownMath()` 及其测试**：题面不再进 DSH ⇒ 那个"把裸 LaTeX 包成 `$$`"的函数成了死码（本项目对死码零容忍——上轮刚删过一个死导出）；将来若做"按需取单题"（`math_drill_question <id>`）再把它加回来。③ `MarkdownText`（公式/markdown 渲染件）**保留**：进度条、复盘、考点分布这些**数据**仍然要排版渲染。④ 测试 35 条（−2 公式包裹、+2 数据面口径；红线断言改为"连题面都不回"）。⚠️ **下一步的形状（待决策人拍板）**：agent **写回控制台**需要**服务端新增读写面**（attempts 按 ADR-007 由 judge 独占写入、且当前**没有任何 attempts 读端点**）——那属于 bridge/core 侧的改动，不在插件内。 |
| **v2.29** | 2026-09-21 | **题库浏览（栏目 / 题卡 / 详情）+ agent 复盘落点 —— ADR-017**。决策人 2026-09-21 口述：左侧栏按学科分「栏目」，栏目内每题一张卡片、点进详情看**难度系数**；**没做过只给题面**，**做对/做错给 agent 写的复盘**；栏目内另有完成度 / 综合评分。① **落点用既有模块路由**：`modules/qbank/` 由 P3 预留窗口（`enabled=false`、`rpc` 空）变为 **`phase:"1"` + `rpc:["list","detail"]`**，只走 `/m/qbank/*` ⇒ **bridge 自有端点集合仍是五个**（§11.5 不动，refcheck C2b 不受影响）。② **新增表 `agent_notes`**（`qid/attempt_id/kind/summary/reason/author/src/ts`，core 建表）——**只读暴露，无写端点**（ADR-015 决策 5 与 ADR-007 都不破；⚠️ **写权后来由 v2.38/ADR-023 开放**，本节描述的是本批当时的状态）；`Store.record_note()` 目前只有离线灌库/演示调用。③ **不回答案用结构保证**：新增 `Store.list_question_views()/get_question_view()`，其**列白名单 `_VIEW_COLS` 里根本没有 answer/analysis**（不靠"调用方记得删"）。④ ⚠️ **修一处静默丢弃**：`/m/` 分支原来只把 JSON body 当入参（`_read_json()`），模块 README 里写死的 `GET /m/<模块>/<rpc>?k=v` 形态下**查询串被无声丢掉**（模块只拿到 `{}` 还不报错）⇒ 入参改为 **body ⊕ 查询串**（查询串优先）。⑤ **前端**：`web/js/qbank.js`（新增；栏目页 = 4 个小组件 + 题卡墙，详情页 = 题面 + 作答史 + 复盘）＋ `index.html` 的「题库」栏目组（**学科清单不写死**，按接口现填）＋ `api.js` 的两个薄封装（**唯一 HTTP 出口不变**）＋ `app.js` 开一扇窄窗 `MDShell`（只有 esc/md/head/toast 四个成员）给题库页借用,并把 `/s/*`、`/q/*` 的高亮交给 qbank 自己判。⑥ ⚠️ **同批登记三处既存账本缺口（本批不补）**：**ADR-016 只有引用没有正文**（`DECISIONS.md` 全文无此条，`git log -S` 零命中，而 `2ce67ee` 的提交标题写着"ADR-016 落地"）；**§14 引用的 `v2.28` 也没有对应变更记录行**；`modules/qbank/README.md` 原写"输入原文 ✅ 已有"与 `attempts` 表结构不符（该表**不存作答原文**，故"我当时怎么错的"在数据层无来源 —— ADR-017 代价 1 已订正）。⑦ **同批更正**：§11.9 树里 `bridge/api.py` 的"挂载 /m/* 与**三个** /api/*"是 ADR-016 扩到五个之后漏改的陈旧计数（这正属 C2b 要防的"端点计数"类，实测 C2b **没抓到**——因为它的计数短语正则只认 `恰好` 那一路）；`modules/qbank/README.md` 整份重写为落地形态。 |
| **v2.30** | 2026-09-21 | **题库浏览：首轮真机截图复核修掉三处**（同日，与 v2.29 同一批未发布）。① **卡片退化成显示题号**：`/m/qbank/list` 的 item **漏了 `stem` 字段** ⇒ 前端 `preview(item.stem \|\| item.qid)` 兜到题号（是"漏字段"，不是"渲染错"）。已补，并把断言写进测试：**题面要给、答案仍不给**。② **做完的题被压到列表尾部**：排序写成 `key=(i["done"], qid)` ⇒ `False` 先排 ⇒ 48 张未做的把 2 张做过的压到最后（截图才发现）；改成 `not i["done"]`，同组按题号。③ ⚠️ **既存 bug（非本批引入）**：`.nav-item .badge` 的 `display:flex` 是**作者样式**，会盖掉 UA 的 `[hidden]{display:none}` ⇒ `db.hidden = true` 根本藏不住，侧栏长期挂着几个红色的「0」，手机版还压在图标上；补 `.nav-item .badge[hidden], #nav-ach-badge[hidden] { display:none }`。**验证方式**：本机没有可用的 playwright 驱动（MCP 浏览器工具在本会话不可用），改用 `google-chrome --headless=new --screenshot` 逐页截屏 + `--enable-logging=stderr` 收控制台；五个页面（仪表盘 / 两个栏目页 / 三种详情状态 / 手机 390×844）**页面级 JS 报错 0 条**（唯一 CONSOLE 命中是 KDE 浏览器扩展的 portal 报错，与本站无关）。⚠️ **未验**：真实指针点击（headless 无驱动）—— 卡片是 `<a href="#/q/…">` 走既有 hashchange 路由，与直接开链接同一条代码路径。 |
| **v2.31** | 2026-09-21 | **题库栏目 + 第一道真题上生产**（本批第一次部署；首次把「题库浏览」推到 `https://math.zhu2006.xyz`）。① **备份先行**：`/var/backups/math-drill/pre-qbank-20260921/` 存了被覆盖的 11 个文件 + 用 `sqlite3.Connection.backup()` 做的库副本（部署前：`questions 48 / kp 68 / attempts 4 / schema_version 1`）。② **落地面**：`bridge/api.py`、`core/store.py`、`modules/qbank/{manifest.json,module.py,README.md}`、`web/index.html`、`web/js/{api.js,app.js,qbank.js}`、`web/assets/{style.css,mobile.css}`，另把 OCR 题源 bundle 放到 `/var/lib/math-drill/import-ocr-v1.json`（**版权件：只在私有服务器，不入仓**）。③ **导入按服务属主执行**：`su -s /bin/bash math-drill -c "python3 scripts/db_init.py --data-dir /var/lib/math-drill --load-bundle …"` —— 以 root 跑会在数据目录里留下 root 属主的 WAL/SHM，服务（`User=math-drill`）随后可能写不进去。④ **实测六项冒烟（全部通过）**：静态首页 200 · `/js/qbank.js` 200 · `/tests/run-all.js` **403** · 匿名 `/m/qbank/list` **401** · Bearer `/m/qbank/list` 200（`linear 48 / calculus 1`，JSON 内**无 `answer`/`analysis` 键**）· Bearer `/m/qbank/detail` 200（考点「两个重要极限（一）」、难度 1、`done=false`）。⑤ **红线回归**：Bearer `/api/daily` 首题 `answer=None`、浏览器 cookie 首题 `answer` 存在（ADR-016 决策 4 未破）；`/api/kp` 68 · `/api/attempts` `{n:4, correct:2, wrong:2}` 与部署前一致。⑥ 库末态：`questions 49 · agent_notes 0（表已建）· schema_version 2`。**回滚** = 把 `pre-qbank-20260921/` 里的文件 cp 回去 + `systemctl restart math-drill`（库若也要回滚，用同目录的 `math-drill.db`，需连 `-wal`/`-shm` 一并替换或先停服）。 |
| **v2.32** | 2026-09-21 | **题库：题目类型分组 + agent 定难度（ADR-018，第一个写权）**。决策人 2026-09-21：「难度判断肯定不准 ⇒ 接口都保留、已做过的先不管，但**我和 agent 交流时以 agent 最后写入的难度为准**」＋「点线性代数应该**先出题目类型**，点进去才是那类题」。① **修一个静默数据 bug**：`scripts/db_init.py` 的 `CATEGORY_RE` 写死 `(calculus\|linear\|probability)`，而知识树里概率的 id 是 **`prob`** ⇒ 匹配不上，`subject` 停在 `linear` 上，**概率的 34 个考点全被归进「线性代数」**（实测 kp 只有 `calculus 34 / linear 34`，没有 `prob`）。修后 `calculus 34 / linear 16 / prob 18`，并新增 `tests/test_kp_parse.py` 按**真实知识树文件**断言三类都在、概率章节不许分裂到 linear。② **两级导航**：`/m/qbank/list` 新增 `groups[]`（按 **kp 的章** = 题目类型：行列式/矩阵/向量组/线性方程组/特征值与相似/二次型），**零题的章照样列出**（它是"这个学科还有哪些类型"的地图 + 数据提炼的待办清单），顺序取**知识树序**（章名是中文数字，字典序会把"第十八章"排到"第八章"前）；前端路由加 `#/s/<学科>/<章>`。③ **agent 定难度**：新表 `agent_difficulty`（append-only，取最新生效，`schema_version 2 → 3`）+ rpc `set_difficulty`（**唯一的写动作**）；读取面统一 `difficulty`(生效) / `difficultyBase`(题库原生) / `difficultySource`；**绝不覆盖 `questions.difficulty`**（混写一列 ⇒ 重灌题库那天 agent 判定被静默抹掉）。④ **bridge 补 `ValueError → 400`**：模块路由原先只接 `KeyError → 404`，模块抛别的异常会让连接被直接掐掉、调用方拿不到原因。⑤ **指标口径抓错一次**：类型页的"做题正确率"我一开始写成"做对过的题 ÷ 题量"，正解是"**答对次数 ÷ 作答次数**"⇒ `groups[]` 补 `accuracy`/`attempts` 并由服务端算（前端不自己推），测试里把两个口径分开断言。⑥ **写权的结构性保证作废（如实登记）**：ADR-015 决策 5 的"插件里没有写方法"从此不成立 ⇒ 按 ADR-018 代价 2 降级为**可枚举白名单**（插件允许存在的写方法只有难度标注，测试断言这个集合）。⑦ 测试：Python **114** 项（+10）· Node **569** 项（+3）· refcheck 全绿。 |
| **v2.33** | 2026-09-21 | **题目类型分组 + agent 定难度上生产**（本批第二次部署）。备份 `/var/backups/math-drill/pre-types-difficulty-20260921/`（12 个被覆盖文件 + 库副本）。上线内容 = v2.32 全部 + **修 kp 分类**（部署前线上 kp 只有 `calculus 34 / linear 34`，概率的 34 个考点挂在"线性代数"名下；部署后 `calculus 34 / linear 16 / prob 18`）。**实测八项**：静态首页 200 · `/js/qbank.js` 200 · `/tests/**` 403 · `subjects` = `linear 48 / calculus 1` · `groups` 按章（无学科过滤时铺满 19 章，带 `subject` 时只剩该学科）· `POST /m/qbank/set_difficulty` 200 且**读回生效**（`difficulty=2 来源 agent`，题库原生仍 `1`）· 非法入参 `400` / 未知题 `404` / **匿名写 401** · 红线回归（Bearer `/api/daily` 无 answer、浏览器有；`/api/kp` 200、`/api/attempts` 4 条不变）。库末态：`questions 49 · agent_difficulty 1 · kp 分类已修 · schema_version 3`。⚠️ **写入那条难度是冒烟产物**（`src=server-smoke`，`difficulty=2`，理由注明"直接套第一个重要极限，但要先看出 2x/5x 的配凑"）—— 真值以决策人/agent 后续写入为准，可以覆盖。**回滚** = `pre-types-difficulty-20260921/` 的 12 个文件 cp 回去 + `systemctl restart math-drill`（库若要回滚同目录有副本）。 |
| **v2.52** | 2026-12-14 | **前端 Stage 4.5：上线前 P0/P1 收口（6 项，纯修复、零新功能）**。① **CI 解耦（P0）**：`tests/test_api.py` 的 `ServerCase.setUp()` 自建**临时静态站点**（`index.html` + `assets/app-test1234.js` + `.css`）并用 `dataclasses.replace(..., static_root=…)` 注入 —— 以前能跑绿靠的是「本机正好 build 过 `frontend/dist`」，干净仓库/CI 上必红；实测把 `frontend/dist` 移走后 `python3 -m unittest discover -s tests` 仍 **252 项全绿**（再移回）。② **后端静态面加固（P0，`bridge/api.py`）**：**(a)** `static_path()` 的目录穿越判定从 `str(candidate).startswith(str(root))` 换成 **`candidate.is_relative_to(root)`** —— 前缀比较不认目录边界，且 `resolve()` 已展开软链，于是「站点内一条指向兄弟目录（`static-site-private/`）的链接」就能读到站外文件；补 1 条符号链接回归用例。**(b)** `_send_file()` 的后缀统一 `path.suffix.lower()` 后再查 MIME 与 `.html` 的 `Cache-Control`（`.PNG`/`.HTML` 会静默落 octet-stream、并漏掉 no-cache）。**(c)** 新增 `do_HEAD` → `_safe_dispatch("HEAD")`（内部映射成 GET 路由 + `_head_only` 只发头），代价是以前 `socketserver` 对 HEAD 直接回 **501**，而监控探活默认发的就是 HEAD。**(d)** `Bridge.__init__` 增加 **fail-closed 启动校验**：静态根里没有 `index.html` ⇒ `RuntimeError` 拒绝启动（否则表现是「服务 active、日志说起来了、首页 404」）。仍不动文件里既有的历史 hunk。③ **摘要引擎根治（P0，`frontend/src/components/math/stemSummary.ts` + `StemPreview.tsx` 重写）**：**删掉哨兵字符 `\u0001` 二次解析**，改为**栈式扫描器**（`scanStructure()` 产出 `placeholder`/`raw`/`math` 三种 part）：`\begin{env}…\end{env}` 按**深度配平**（`cases` 里套 `pmatrix` 不再在内层收尾）、`$$…$$`（内部恰为已知环境时保留其标签）、行内 `$…$` 内嵌环境（劈成「公式 + 占位」）；**只对 `raw` 段**跑 `autoLatex` + `parseRichText`。占位升级为**淡灰微胶囊**：视觉不带方括号（`2×2 行列式`，维数由纯 LaTeX 的 `\\` 行数与 `&` 列数算出），`aria-label` 保留 `[行列式]`。`DrillPage` 结算页的「本轮错题」摘要同批换成 `StemPreview`（最后一处裸 LaTeX 列表）。5 条审计回归用例全覆盖（`…)^T` / `$A=\begin{pmatrix}…` / 嵌套 `cases` / `$$vmatrix$$` / 跨行 `$x_1 +\n x_2$`）。④ **符号条与断点（P0）**：`SymbolBar` 放弃「原生 `value` setter + 合成 `input` 事件」，改**纯受控回调** `onInsert(sym)` + `useCaretInsertion()`（读 `selectionStart/End` → 改自己的 state → `useLayoutEffect` 恢复光标）；防失焦只留 `onMouseDown={e => e.preventDefault()}`（iOS Safari 里取消 `pointerdown` 会连带吞掉 `click`）。移动端答题输入框字号由 CSS 统一抬到 **16px**（`@media (max-width: 767px)` 覆盖 `.field`/`.cell`，= `text-base md:text-sm` 的唯一来源版），否则 Safari 聚焦即缩放。`QbankPage` 主从阈值**回到 `lg`(1024)**：`AppShell` 侧栏在 `md`(768) 已占 216px，再并排「列表 380 + 详情」就是三栏挤压；打开详情改 **push**（否则手机系统返回键会直接退出题库页），显式「返回题库」用 replace。⑤ **草稿纸细节与内存（P1）**：`⌘/Ctrl+Z` 严格守卫（`Shift`＝重做 / 可编辑焦点 / `repeat` / IME 组字）；`D` 快捷键排除组合键、长按重复、组字中与`role=listbox|menu|dialog|alertdialog` 打开态（新模块 `frontend/src/lib/hotkeyGuards.ts` 收口判据）；`simulatePressure` 改为**每笔**按 `pointerType` 决定（真笔用真压感、鼠标/手指交给库模拟）；严格跟踪 `activePointerId` 并处理 `pointercancel`/`lostpointercapture`（多指不飞笔、取消不卡笔）。`state/scratchpad.ts`：撤销栈 **40 → 30** 且由「整份快照」改**增量记录**（`add` / `erase{index,stroke}` / `clear{items}`，回放逆序原位复原，引用共享不深拷贝），题目 `Map` 加 **LRU 上限 30**（写路径 `delete+set` 挪到队尾，超限淘汰最久没写过的题）。⑥ **护栏补漏（P1，`scripts/refcheck.py`）**：`check_c1` 的 `repo.rglob("*")` 排除 `node_modules`（第三方包同名文件会把「树里点名的文件是否存在」变成恒真）；`SINGLE_SOURCE_KEYS` 补 `static_root`；`GITIGNORED_PREFIXES` 补 `frontend/dist/` 与 `frontend/node_modules/`。⚠️ **同批抓到并修掉一条「护栏自己失明」**：`ASSIGN_RE` 的 `[^#\n]+?` 无法跨过行尾注释，而 8 个单源键在 `config/server.toml`/§13.1 里**全都带行尾注释** ⇒ C2 实际只看得见 `port` 与 `setup_window_seconds`。补成可吃行尾注释后，9 个键（含新加的 `static_root`）真正进入比对且取值一致（`refcheck` 与 `--selftest` 全绿）。⑦ **测试与产物**：`frontend` 227 → **250 项**（+23：摘要 21→30（含 5 条审计回归 + 字体闸订阅）× 草稿 13→23 × 符号条 +2）；Python 243 → **252**（+3 条用例 × 3 个继承子类：符号链接 403 / HEAD / fail-closed 启动）；web **647** / 插件 **33** 不变；`refcheck --selftest` 六类负例全绿。build 无 >500 kB chunk：`Scratchpad` **13.46**（仍为独立懒加载 chunk）/ `index` 168.28（+4.07）/ `vendor-ui` 209.89 / `vendor-katex` 261.07 / `vendor-react` 263.58 kB；`index.css` 54.50 → 54.81 kB。⑧ **真视口四档核验**（真 bridge + iframe 定宽探针，390/768/1024/1440 × 列表/详情两态）：横向溢出 **0**（`scrollWidth == innerWidth`）、裸 LaTeX **0**、控制台错误 **0**；<1024 恒为**一栏**（768 详情态 = 侧栏 216 + 详情 552 + 返回栏；390 列表态 = 390 单栏）、≥1024 为**两栏**（侧栏 216 + 列表 380 + 详情 428/844）且无返回栏；390 下 `.field` 计算字号 **16px**、符号条按钮高 **44px**。⚠️ `web/`、`core/`、`modules/`、`/api/*` 端点集合仍**零改动**；`static_root` 仍是 `frontend/dist`。|
| **v2.51** | 2026-12-14 | **前端 Stage 4：摘要排版升级 + 原生草稿纸 + 移动端打磨 + 双轨切流（ADR-038）**。① **题干摘要不再是裸 LaTeX**（`frontend/src/components/math/stemSummary.ts` + `StemPreview.tsx`）：三层纯函数 —— **(a) 块级先占位再切分**（`vmatrix/Vmatrix` → `[行列式]`、`pmatrix/bmatrix/Bmatrix/matrix/smallmatrix` → `[矩阵]`、`cases` → `[分段式]`、其余环境与 `$$…$$` → `[公式块]`）；**(b) 公式边界**复用 `autoLatex()` / `parseRichText()`，公式按「源码长度 + 2」计入预算；**(c) 预算裁剪**（默认 80 等效长度）：普通文本可在字符边界裁并补 `…`，**行内公式绝不劈开** —— 单条超过 60 字符整段换成 `[公式]`，放不下剩余预算就提前收尾。实现关键：块级占位先换成哨兵 `\u0001占位\u0001`、切分后再还原成独立的 `placeholder` 段（否则占位符落在 `$…$` 内部会变成「tex 是中文的数学段」，而 KaTeX 在数学模式下遇到中日韩字符会乱排）。**字体闸 failed ⇒ 整段降级纯文本**（公式回源码），与 ADR-033 同源。接入三处列表：今日题单（76）/ 题库左栏（68）/ 错题本（78）；`previewText()` **保留**为 `aria-label` 与原生 `title`（纯文本降级）。② **草稿纸（懒加载）**（`frontend/src/components/drill/Scratchpad.tsx` + `state/scratchpad.ts`）：`perfect-freehand` 的 `getStroke()` 算轮廓 → `<path>`（矢量高清、Retina 不必管 DPR、窗口缩放不重绘历史笔画）；`e.pressure` 一路传入（触控笔真值，鼠标 0.5）、`touch-action:none` + `setPointerCapture`、0.8px 距离去重；画笔三色（`#1D1D1F` / `#007AFF` / `#FF3B30`）、**整笔**擦除（一次拖擦 = 一步撤销）、三档底纹（点阵/方格/纯白，纯 CSS）、撤销/清空/关闭 + `⌘/Ctrl+Z`，**清空也进撤销栈**；浮动胶囊工具栏 `bg-white/85 backdrop-blur-xl ring-1 shadow-sm rounded-full`。**必须 `React.lazy`**：不打开时 `perfect-freehand` **不进首屏 chunk**（实测独立 chunk `Scratchpad-*.js` 13.10 kB / gzip 5.00；`index` 里 0 处 `simulatePressure`）。草稿落在 `state/scratchpad.ts` 的会话级 `Map<qid, Stroke[]>`（**不写 localStorage、不进 blob、刷新即清**）；放这里而不放页面，是因为「这题有没有草稿」页面侧也要用（按钮小圆点），而 `Stroke` 类型不能把 lazy chunk 拉回首屏。⚠️ 顺带修掉一个只有 StrictMode 才暴露的坑：**不许把副作用塞进 state 更新函数**（`setDraft(prev => { addStroke(...) })` 会被重放 ⇒ 画一笔变两笔），改为手势期间以 `ref` 为准、落笔只在 `pointerup`。桌面（≥1024px）主区下方展开、移动端全屏弹层（顶部可折叠题干速览条）；快捷键 `D`，输入框/弹窗聚焦时不抢键。③ **移动端打磨**：`index.html` viewport 加 `viewport-fit=cover`（`env(safe-area-inset-*)` 的前提）；底栏 `pb-[env(safe-area-inset-bottom)]`、顶栏 `pt-[env(safe-area-inset-top)]`、导航与主要动作**全部 `min-h-[44px]`**（选择题选项 / 自评两步 / SM-2 四档评分逐项补）；题库主从分界 `lg`(1024) → **`md`(768)**：`<768px` 只有筛选条 + 列表，选中后整块换详情 + 磨砂返回栏「返回题库」（返回 = 去掉 URL 的 `qid`）；三个数学输入控件 `inputMode` **必须是 `text`**（iOS 数字键盘没有 `-` / `/`）+ `autoCorrect/autoCapitalize/spellCheck` 关掉；新增窄屏**符号条** `SymbolBar.tsx`（`-` `/` `,` `;` 空格，插到**光标处**、`onMouseDown/onPointerDown` 都 `preventDefault()` 防抢焦点、写回走**原生 value setter + `input` 事件**，否则受控输入会把值擦回去）。④ **后端唯一补丁（2 行）**：`bridge/api.py` 的 `_send_file()` 对 `.html` 发 `Cache-Control: no-cache` —— 生产 Caddy 给 `/assets/*` 打了 `immutable`，发版后旧 HTML 会去拉已删除的旧 chunk（现象是**整页白屏**，不是「样式没更新」）；`tests/test_api.py` 的 `test_03c_html_no_cache_header` 用临时静态根钉住。端点集合仍是五个（§11.5 / C2b 不动）。⑤ **双轨切流**：`config/server.toml` 的 `static_root` 由 `web` 改为 **`frontend/dist`**，**`web/` 完整保留**（一行配置 10 秒回滚，`web/tests/run-all.js` 647 项继续全绿；退役另开 PR）。部署与回滚流程写进 ADR-038（生产机仍零 Node 运行时）。⑥ **量纲别名**（架构师裁决，不改后端）：`frontend/src/api/types.ts` 新增 `Ratio01` / `Percent100`，`/api/attempts` 三桶用前者、`/m/qbank/list` 两聚合用后者。⑦ **测试与产物**：`frontend` 188 → **227 项**（+39：摘要排版 21 · 草稿纸 13 · 符号条 5）；Python 240 → **243**（+1 条用例；因三个子类继承基类，计数 +3，与既有 `test_03*` 同款）；web **647** / 插件 **33** / refcheck 与 `--selftest` 全绿。build 无 >500 kB chunk：`vendor-react` 263.58 / `vendor-katex` 261.07 / `vendor-ui` 209.89（+3.30 图标）/ `index` 164.19（+9.43：摘要 + 符号条 + 草稿存储）/ `vendor-query` 38.47 / **`Scratchpad` 13.10（新，懒加载）** kB；`index.css` 50.92 → 54.50 kB（gzip 9.92）。⑧ **偏差（如实登记）**：**(a)** 草稿的 `Map` 落在 `state/scratchpad.ts`（任务书写「在 DrillPage 会话内存中」，行为一致、层次不同，理由见 ②）；**(b)** 符号条可见档位取 `md:hidden`（任务书举例 `sm:hidden`），多覆盖 640–767px 的平板竖屏；**(c)** `previewText()` 与 `StemPreview` **并存**（前者继续服务 `aria-label` / `title`）。⚠️ `web/`、`core/`、`modules/`、`/api/*` 端点集合 **零改动**（`web/` 仅作为回滚目录存在，未改一行）。|
| **v2.50** | 2026-12-14 | **前端 Stage 3：题库 / 错题与复习 / 知识树 / 设置四页 + 本机偏好层（ADR-037）—— 五个主业务页面全部闭环**。① **本机偏好层**（`frontend/src/state/prefs.ts`）：`localStorage['math_drill_prefs_v1']`（键名固定，改名=丢用户偏好），字段 `examTrack` / `examDate` / `dailyNew`(1–6) / `showKeyboardHints`；三层合并 `DEFAULT ← blob.settings ← localStorage`（`mergePrefs()` 是唯一合并点，存储里**只存用户显式设过的键**，否则"改一次设置就把服务端初始值永久盖成默认"）；`usePrefs()` 用 `useSyncExternalStore` 订阅、跨标签页由 `storage` 事件桥接；新增 `blobSync.useOptionalSyncSnapshot()` 让"没有 Provider"成为合法空值（单测可脱离 Provider 渲染叶子组件）。**联动**：今日页倒计时改读 `usePrefs().examDate`（原 `examDateOf()` 删除，避免两处读同一个字段），刷题页与各输入控件的快捷键文案受 `showKeyboardHints` 控制。② **题库页**（`frontend/src/pages/QbankPage.tsx`，双栏 Split View）：顶部**一个**磨砂筛选区收完全部筛选（学科分段器带题数 / 章节与考点用 base-ui Select / 状态与难度分段器 / `仅已学章节` `仅可练` 两个按钮态胶囊 / 有筛选时的重置）；**URL 即筛选真值**（`?subject&chapter&kid&done&wrong&difficulty&learned&practiceable&qid`），知识树与错题本跳过来能精准定位、刷新不丢；参数 **fail-closed**（`difficulty` 只 1–4、布尔只认 `true|false`，认不出**不传这个参数**而不是猜默认）；左栏题卡（状态点 / `previewText(stem,68)` 安全截断 / `考点·D·次数` / 有复盘·仅浏览微标 / 选中柔蓝高亮）+ `matched > returned && limit < 200` 时的「加载至 200 题」；右栏详情用**共用组件** `components/qbank/QuestionDetail.tsx`（元数据徽标 + agent 定级说明条 + 完整题面 + 只读选项 + 作答史胶囊 + 复盘批注；**结构上不接收 `detail` ⇒ 不泄题**，ADR-017）。③ **错题与复习页**（`frontend/src/pages/ReviewPage.tsx`）：一排头两视图。**错题本** = 30 天概况**一行文字**（作答 N 次 · 正确率 % · 待自评 N 次 · 待攻克 M 题，`pending` 单独计数**绝不算做错**，ADR-030）+ 薄弱考点胶囊（点选即按考点过滤）+ Inset Grouped 错题列表 + 详情 Sheet（复用 `QuestionDetail`，附「在题库中打开 →」）。**SM-2 队列** = `lib/reviewQueue.ts` 纯逻辑（错题卡优先、同类型按 `due` 升序、`deck` 卡与 `blob.cardDeck` 对齐、**卡片库条目被删就整张跳过**）+ 单卡专注纸面（正面题面/考点/卡面，Space 翻面）+ 背面（复盘 + 作答史 + 今日题单内才给标准答案/解析，否则**诚实说明**）+ 4 档触感评分（1 忘了 / 2 困难 / 3 记得 / 4 轻松，键盘 1–4），评分经 `blobSync` **局部段写** `cards`（ADR-035 严格单调 `updated_at`），命中今日 `daily.reviewIds` 时一并 `markReviewDone()`；新增 `blobSync.markReviewDone()` 导出。④ **知识树页**（`frontend/src/pages/TreePage.tsx`）：章序 **= `/api/kp` 返回顺序**（`groupChapters()` 只按出现顺序分组、**绝不 sort** —— 按中文字典序会把第八章排到第十八章后面，单测钉住）；考试范围过滤在客户端（`examMatches()`，`kp.exam` 实测只有 `all` / `m1` / `m1,m3`，所以数学二整片滤掉概率统计并给出解释）；题量/覆盖率复用 `qbankList({limit:1})`（`subjects`/`groups` 恒为全量聚合，`limit` 只切 `items` ⇒ 零多余流量）；考点行有「加入复习」（写一张 `knowledge` 卡进 `blob.cards`）与「看题 →」（带 subject/chapter/kid 跳题库）。⑤ **设置页**（`frontend/src/pages/SettingsPage.tsx`）：macOS 系统设置骨架（组标题 + `Surface group` + 左缩进分隔线 + 右对齐控件）：学习计划（考试范围分段器 / `input[type=date]` 联动倒计时 / 每日新学步进器 1–6）、刷题体验（`base-ui` Switch 拨动开关）、同步与渲染状态（只读诊断：同步状态 + server_version + `立即刷新状态` / KaTeX 字体闸徽标 / 会话状态）、数据管理（导出状态快照 JSON `math-drill-state-YYYY-MM-DD.json` / 恢复默认偏好）、关于（脚注说明"偏好在本机、做题记录在服务端"）。**这一页一次 `PUT /api/state` 都不发**（`settings` 是 `server_authoritative`，前端没有合法写路径）—— 单测直接断言 `putState` 未被调用。旧控制台的 LLM/API Key/自定义 JSON 导入/RPG 全部清除。⑥ **新原语**：`ui/Select.tsx` 与 `ui/Switch.tsx`（都基于 `@base-ui/react`，键盘与 aria 由库负责，文件里只有外观），`ui/index.ts` 扩到六个。⑦ **测试基建两个真陷阱（同批修掉，写进 ADR-037）**：**(a)** 在 `setup.ts` 里**静态** `import` 了 `state/prefs`（它 → `blobSync` → `api/client`），于是 setup 抢在 `vi.mock` 之前把**真实** client 实例化，`blobSync` 抓到真 `api`、`GET /api/state` 真的发出去并失败 ⇒ 症状是"今日进度 1/3、连续打卡 0 天"这种**看着像页面 bug 的静默数据缺失**；改为 `afterEach` 里**动态** `import`。**(b)** Node 22 自带的实验性 `localStorage`（未配 `--localstorage-file` 时为 `undefined`）**盖住了 jsdom 的实现**，且 jsdom 没有 `PointerEvent`（base-ui 用它把点击转发给内部隐藏 input）⇒ 测试里"偏好写不进去、开关点不动"，真浏览器却完全正常；`setup.ts` 补了内存版 `localStorage` 与最小 `PointerEvent` 两个 shim。⑧ **测试与产物**：`frontend` 144 → **188 项**（+44：`prefs` 10 · `QbankPage` 12 · `ReviewPage` 7 · `TreePage` 6 · `SettingsPage` 8 · 结构化输入 +1）；typecheck 静默、build 无 >500 kB chunk（`vendor-react` 263.58 / `vendor-katex` 261.07 / `vendor-ui` 206.59（+47，Select+Switch+Dialog）/ `index` 154.14 / `vendor-query` 38.47 kB；`index.css` 42.46 → 50.75 kB / gzip 9.29）。其余三条基线（Python 240 / web 647 / 插件 33）与 refcheck 保持全绿。⚠️ `web/`、`bridge/`、`core/`、`modules/`、`config/server.toml` **零改动**（`static_root` 仍是 `web`）。⑨ **偏差与取舍**：**(a)** 复习队列在进入本轮时**冻结快照** —— 评完一张卡它的 `due` 就被推到明天，实时队列会瞬间清空，收尾态会显示成"今天没有到期的复习卡"（像什么都没做）；**(b)** 题卡副行的难度写 `D{难度 ?? '—'}` 而不是 `difficultyFilterLabel()`（后者在没有难度时返回 `D?`，那是筛选器文案，不是卡片文案）；**(c)** `blob.cards` 里 `deck` 卡的两个额外字段（`deckId` / `kid`）在 `lib/reviewQueue.ts` 的 `ReviewCard` 上扩展声明，**没有**污染 `lib/sm2.ts` 的 `Sm2Card`（旧控制台的追加字段不该变成通用契约）；**(d)** `makeBlob()` 测试夹具补了 `cardDeck` 段（否则 ReviewPage 的 deck 卡永远查不到正文）。⑩ **未做（Stage 4）**：草稿纸、移动端细磨与切流归档（`static_root` 切到 `frontend/dist`）；题单摘要仍显示裸 LaTeX（`previewText()` 契约，待裁决）。|
| **v2.49** | 2026-12-14 | **前端 Stage 2.5：视觉体系切到 macOS 原生质感（ADR-036）+ 抽出 4 个基础原语**。① **tokens 重写**（`frontend/src/styles/tokens.css`）：纸/墨/墨蓝 → **材质分层**（画布 `#f7f7f9` / 纯白浮起面 / 半透明磨砂侧栏 `rgb(242 242 245 / .84)`）、文字按 Apple HIG 用**透明度**分三级、唯一强调色换苹果系统蓝 `#007aff`、语义色换 Apple System Colors；新增 **5 层景深变量**（btn / card / sheet / popover / dialog，每层都是"近距 1px 硬投影 + 远距极淡投影"的叠法）。字体栈换系统无衬线（`-apple-system` / `SF Pro Text` / `PingFang SC`…），并**删掉 `--font-serif`** ⇒ 全站只剩两处 `font-family` 声明（`body` 与 `code/kbd/pre/samp`），ADR-033 的 `.katex` 禁令从"约定"变成"结构上做不到"。② **4 个原语**（`frontend/src/components/ui/`）：`Button`（4 变体 × 3 尺寸，`active:scale-[0.98]`；另导出 `buttonClasses()` 给 base-ui 的 `render` 位置复用同一份样式）、`Surface`（group 14px / sheet 18px 两种浮起高度，明令禁止卡片套娃）、`SegmentedControl`（泛型 `<T extends string>`，`aria-pressed` 而非 radiogroup —— 它切的是输入模式不是表单值）、`Badge`（五档极淡胶囊）。**判定按钮样式的唯一来源从 CSS 迁到 TypeScript**：`.btn` / `.btn-primary` / `.btn-quiet` / `.btn-danger-quiet` 全部删除。③ **壳**（`frontend/src/components/layout/AppShell.tsx`）：侧栏 208 → **216px** + `backdrop-blur-xl`；选中态从"左 2px 竖线"改**内缩 8px 圆角块**（`bg-accent/11`）；品牌区改 24×24 深色圆角图标 + 14px 字标；移动底栏改磨砂白 + 苹果蓝选中。④ **今日工作台**（`frontend/src/pages/TodayPage.tsx`）：740px 单栏；排头去掉分割线靠留白、主 CTA 挪进排头右侧；编辑按语 → **柔润提示条**（Agent 排定给极浅系统蓝）；题单 → **Inset Grouped 分组列表**（14px 圆角白卡 + **内缩 44px 发丝线** + 悬停极淡 + 右侧弱 chevron），状态标记三档**分量不同**（完成＝实心绿底白勾 / 做错＝淡红环 / 未做＝空心环），序号改内联弱色、与状态标记首行对齐。⑤ **刷题页**（`frontend/src/pages/DrillPage.tsx` + 六个子组件）：磨砂工具栏 52px + 苹果蓝 2px 进度线；题面与答题区收进一张 `Surface sheet`；五个输入控件去方正（选项＝独立圆角行 + 24px 圆形徽标；有理数＝macOS 原生文本域 + 柔润预览条；向量/矩阵的模式切换改用 `SegmentedControl`；矩阵外侧改 **SVG 圆弧括号**，`preserveAspectRatio="none"` + `non-scaling-stroke` 让它随行数拉伸且描边不被拉粗）；判分反馈从"左 3px 竖线批注"改 **`.verdict-card`**（13px 圆角 + 极淡语义底 + 极淡同色环）；报错弹窗改 macOS Sheet（遮罩 `black/22` + 2px 模糊、面板 16px 圆角 + 深投影、2×2 圆角点选卡）。⑥ **动效零新增依赖**：弹层出场全部走 base-ui 的 `data-[starting-style]` / `data-[ending-style]` + Tailwind `data-[]` 变体（95%→100% 缩放 + 淡入，150ms `ease-out`），**没有引入任何动画库**。⑦ **无障碍**：新增 `@media (prefers-reduced-motion: reduce)` 把过渡/动画压到 0.01ms（macOS「减弱动态效果」的 Web 对应；顺带让截图基线不再取决于"过渡跑到哪一帧"）。⑧ **截屏复核抓出两个真缺陷（同批修掉）**：**(a) 选择题提前泄题** —— 选项徽标按 `markedCorrect` 无条件染色，答题前正确答案那一项就已经是绿色徽标（`data-state` 那一路有 `submitted ?` 守卫，漏的是 className 这一路）。修法：加 `submitted &&` 守卫 + 1 条**行为不变量**测试（答题前正确项与错误项的徽标 className 必须相同）。**(b) 同步诊断浮层被侧栏盖住一半** —— base-ui 的 `Popover.Positioner` 用 `transform: translate(...)` 定位，而 **transform 会创建层叠上下文**（`z-index: auto`），`Popup` 自己的 `z-index: 50` 被关进这个上下文，于是在根层叠里输给侧栏的 `z-30`。修法：把 `z-50` 写在**创建上下文的那一层**（Positioner）而不是 Popup。两处都只有真开页面（headless Chrome 截屏）才看得见。⑨ **测试与产物**：`frontend` 143 → **144 项**（+1 泄题回归）；typecheck 静默、build 无 >500 kB chunk（最大仍是 `vendor-react` 263.58 kB / gzip 83.76 kB）；`index.css` 24.15 → 41.59 kB（gzip 8.01，工具类用量上升）。其余三条基线（Python 240 / web 647 / 插件 33）与 refcheck 保持全绿。⚠️ `web/`、`bridge/`、`core/`、`config/server.toml` **零改动**（`static_root` 仍是 `web`）。⑩ **未做**：题库 / 错题与复习 / 知识树 / 设置四页仍是占位（Stage 3）；题单摘要仍显示裸 LaTeX（`previewText()` 的"绝不切出半个命令"契约，Stage 2 遗留项，待裁决）。|
| **v2.48** | 2026-12-14 | **前端 Stage 2：应用壳 + 今日工作台 + 专注刷题页 + blob 增量写面（ADR-035）**。① **壳**（`frontend/src/components/layout/AppShell.tsx`）：桌面 208px 细侧栏 + 5 项主导航（选中态 = 左 2px 墨蓝细线，不是色块）+ 移动底部 5 Tab（点击目标 ≥44px、带 `env(safe-area-inset-bottom)`）；路由为 `#/drill` 时**自动进专注模式**（藏两侧 chrome，视口全给答题纸面）。Stage 1 验证壳的三块诊断（连接态 / `server_version` / KaTeX 字体闸）**收进** `SyncPopover.tsx` 的浮层，主界面不再有调试卡片。② **今日工作台**（`frontend/src/pages/TodayPage.tsx`）：单栏 760px 阅读宽；排头 = 中文日期 + 「今日练题」衬线标题 + **一行**纯文字元数据（距考研 N 天 · 连续打卡 N 天 · 今日进度 X / Y 题，与 `web/js/app.js` 的 `checkinOK` / `calcStreak` 同口径）；题单来源用**编辑按语**（左 2px 线，`plan.active` 决定墨蓝还是灰）而不是彩色横幅；题单是**细线分隔目录**（序号 + 空心圆/苔绿勾/朱砂叉 + 单行摘要 + 科目·考点·题型·难度·选入理由），点一行直接进那道题。③ **专注刷题页**（`frontend/src/pages/DrillPage.tsx`）：顶部专注条 + 2px 细进度条 + 可点的题号切换点；答题区按 `(type, answerType)` 分流成五个组件 —— 选择题（点选预选 + Enter 确认，防手滑）、有理数（实时 KaTeX 预览**不改 `raw_answer`**）、向量（分量格 ↔ 纯文本，序列化 `c1 c2 c3`）、矩阵（格阵 ↔ 纯文本，序列化 `r1c1 r1c2; r2c1 r2c2`，方向键/Tab 走格）、**自评通道**（揭晓 → 两个按钮，**绝无自由文本输入框**）；判分反馈是学术批注式面板（左 3px 竖线 + 极浅底），错题并列「你的答案 / 标准答案」+ 解析；报错走 `@base-ui/react` 的 Dialog（`KINDS` 与 `modules/feedback` 同源、备注夹 500 字）。④ **写面（ADR-035）**：只上行 `daily` / `checkins` / `cards` 三段（**不发** `attempts`：judge 独占；**不发** `settings`：服务端权威）；`updated_at = max(now, prev + 1)` 严格单调（服务端 `a <= b` 即静默丢弃）；409 用 `latest.server_version` 语义合并后**重放一次**；`merge_report.stale` ⇒ 状态切 `stale` + toast，绝不静默报「已同步」。去抖 600ms，`pagehide` / 切后台立刻 flush。⑤ **两条结构性护栏**：`undecidable` 时**不落账、不标记、不显示** `accepted_forms`（该字段此时含标准答案）；`AnswerFeedback` **结构上不接收 `detail`**（从入参断掉泄题路）。答题后**不重排题单**：`queryKeys.daily` / `attemptsAll` 的失效推迟到离开刷题页。⑥ **依赖与分包**：新增 `@base-ui/react` / `sonner` / `react-hotkeys-hook`（**不装 MathLive**：`core/judge.py` 只认那套文法，结构化输入 + 预览就够）；卸载冗余的 `@types/katex`（katex 0.16 自带类型）；`vite.config.ts` 加 `manualChunks` 拆出 `vendor-react` / `vendor-query` / `vendor-katex` / `vendor-ui` 四桶 ⇒ 打包**再无 >500 kB chunk 警告**（最大 263.58 kB / gzip 83.76 kB）。⑦ **测试**：`frontend` 由 69 项增至 **143 项**（+74：`blobSync` 16 · `sm2` 14 · 结构化输入 18 · `DrillPage` 护栏 14 · `TodayPage` 9 · `autoLatex` 回归 3），其余三条基线（Python / web / 插件）与 refcheck 保持全绿。⑧ **偏差（如实登记）**：`allQuizDone()` 要求 `quizIds` 非空（旧 `dailyProgress()` 把空数组当「全做完」，照抄会让题库为空的那天自动打卡）；自评「做错了」也建错题卡（与 `web/js/app.js` 的 `addAttempt` 里 `if (!correct)` 同一条路）；`previewText()` 入参类型放宽到 `string \| null \| undefined`（实现内部本来就 `?? ''`）。⑨ **拿真语料开页面，抓出两个只有真数据才暴露的缺陷（同批修掉）**：**(a)** `questions.options` 的真实形状是 `[{"k":"A","t":"24"}, …]`（`_question_json()` 只 `json.loads` 不重排，语料 6 道选择题全是这个形状），而 Stage 1 的 `types.ts` 把它声明成 `string[]` ⇒ 选择题会渲染成 `[object Object]`。修法：`ChoiceOption = string | {k?,t?}` + `ChoiceInput.normalizeOptions()` 唯一归一化点（键取 `o.k`，缺省回退 A/B/C/D），补 4 条测试。**(b)** 语料 **1064/6120 题**含 `\left`/`\right`，而 `autoLatex()` 把 `\left` 当完整命令就收尾 ⇒ 产出不平衡的 `$\left$`，KaTeX 在 `throwOnError:false` 下把命令名当字母画出来，屏幕上就是「线性方程组left\{ … \right.有」。修法：分支 1 增「控制符号（`\{`/`\}`/`\|`/`\!`/`\,`/`\\`）两字符吸收」+「`\left|\right|\middle` 家族后允许吸收空定界符 `.`」，补 3 条回归。⑩ **未做（Stage 3）**：题库 / 错题与复习 / 知识树 / 设置四页仍为占位；`daily.reviewIds` / `newIds` 留空，复习与新学两条线归复习页。⚠️ `web/`、`bridge/`、`core/`、`config/server.toml` **零改动**（`static_root` 仍是 `web`）。|
| **v2.47** | 2026-12-14 | **前端并行重建的地基（ADR-034）：新增顶层域 `frontend/`，先双轨后切流**。① **新域**：`frontend/` = Vite + React 19 + TS(`strict`) + Tailwind v4，构建产物 `frontend/dist/`（.gitignore）；`web/` **零改动**、`config/server.toml` 的 `static_root` **仍是 `web`**（切流归 Stage 4，届时同批改 §13.2/§11.9/ADR）。② **同批回扫四处顶层域清单**：本文件 §11.9 树新增 `frontend/` 段 + 三条纪律第 1 条补 `frontend` + §14.1 C1 行的域清单补 `frontend/` + `scripts/refcheck.py` 的 `TOP_DOMAINS` 补 `frontend`（少一处 C1 就把它当"非仓库路径"放过去 —— 这正是护栏该防的）。③ **后端只有一处 2 行补丁**：`_send_file()` 的 `ctype` 补 `.woff2`/`.woff`/`.ttf`/`.webp`/`.mjs`（字体与 ESM 分片必需），**端点集合仍是五个**（§11.5 / C2b 不动），并补 1 条单测钉 `.woff2` 的 `Content-Type`。④ **路由定死为 Hash**：`static_path()` 不做 history fallback ⇒ `HistoryRouter` 深链必 404，这不是风格问题。⑤ **Stage 1 只交地基**：类型契约 + 唯一 HTTP 出口 + 学术出版物 token + KaTeX 字体闸迁移 + 验证壳；**业务页留 Stage 2/3**。⚠️ 本条是本项目**第二次**经 ADR 新增顶层域（上一次是 ADR-015 的 `dsh/`），纪律 2 的"不得新增顶层域"照旧成立 —— 例外只走 ADR。|
| **v2.46** | 2026-10-14 | **复核回件落地：三条「缝」+ 假绿面补钉 + A 类文档第二批 + 17/18/14/26/27/23**（把 `b0758c8` 起的每次提交都登记在此，满足 C3 的「账本不许缺行」）。① **b0758c8**：「复盘写权未开」的过期文案（写回通道 2026-10-08 就由 ADR-023 开了）+ 复盘卡片标签/reason 标签错位。② **bdc790d**（复核回件的三条缝 + 三条假绿面）：**(a)** `correct=NULL` 被四处下游当「错」（`/api/attempts` 的 totals/recent、`store.list_attempt_stats`、qbank 的 `wrong`）——实测同一道题 qbank 列表说「做错」而详情说「待自评」，再自评一次 = 一次作答计两次且一次算错；现在三处**显式数** `correct=1/0/IS NULL`（新 `pending` 字段）、正确率只按判过的算、recent 如实下发 `null`，并把「机器判不了」的四种类型（`self_report`/`symbolic`/`interval`/`set`）都接到自评通道（客户端不再把 null 当 false）。**(b)** `OperationalError` 一律回 503「稍后重试」⇒ 表没了/库坏了也让客户端永远重试；现在**只有 busy/locked 才 503、其余 500**，并把 SQLite 忙等预算显式写进 `connect(timeout=5.0)`。**(c)** `_ADD_COLUMN_RE` 覆盖到「省 COLUMN」与引号形态（半新库照样 duplicate column 的坑）。**(d)** 备份轮转改为**按 STAMP 成对**留/删（`cp -p` 保留源 mtime 会把配对拆散，三实验实测）+ 清 `-wal/-shm` 边车。**(e)** 三条**假绿面**补真断言：坏 JSON→400（M6）· 「响应已发出又抛异常」不许写第二个响应（M7）· 轮转用例原本同秒连跑 ⇒ 断言恒真（M9，改为预置配对 + 集合相等）。③ **2df0447**（A 类第二批）：§14.1 标题与行数**三类→五类**、表体补 C2b/C4 两行、「另 5 组无校验」→「另 3 组」并点明 pin sha/端点集合其实在 C3/C2b 里、refcheck 绿字补 C2b；写 C4 行时 C1 立刻报红 ⇒ 把树外文件 `deploy/tmpfiles.d/` 补进 §11.9；README 工具表 **5→7**（补 `pick`/`write_plan`）；自陈测试数 155/578/23 → 231/613/30；§11.6 模块自测纪律按实况改写（顶层）+ 10 个 0 用例空壳移出仓库（`/media/user/1234/backups/math-drill-module-tests-shells-20261014`）。④ **649340b** + 本批：**17（在坑用户）** 内置引擎 `var ok = Judge.check(...)` 把 **Promise 当布尔** ⇒ 对话式验收/练习**永远判「答对」**、`attempt.correct` 恒 true；改 `builtinRespond` 为 async + `await`（调用点 `idleRespond`/`sendChat` 一并 await），并**真跑** engine.js 的回归（服务端说错必须判错）。**18（合规红线）** `web/js/data-questions.js` 头注释说「204 道上游题不再随仓分发」、正文却把 204 题赋给 `window.QDATA`（101 KB 数据在公开仓里）⇒ **内容真删**（原件移出到 `/media/user/1234/backups/math-drill-upstream-questions-20261014/`），并加机械护栏 `web/tests/test-no-corpus-in-repo.js`（不许出现 `stem:`/`answer:`/`options:`、只许一个空数组赋值、体积 < 5 KB）。**14** blob 临时名带 `pid`+随机后缀（两个写者共用 `blob.json.tmp` ⇒ `os.replace` FileNotFoundError）。**26** 难度「取最新」按 `ts` 排（id 只做同刻兜底）—— 回填历史数据时不再取错。**27** `mint_agent_cred.py` 不再打印原文前 8 字符（自述矛盾 + 削弱熵）。**23** `tau_days` 是**死参数**（签名有、函数体零使用）⇒ 从 `SINGLE_SOURCE_KEYS` 与 §13.1 单源清单摘掉、两处标注「预留」。**20** 本条即变更记录补行。⑤ 测试：Python **233** · web **626** · 插件 30 · refcheck C1–C4 全绿。⑥ **仍未做**（复核报告里还开着的）：12（settings 写路径是死路 —— 注意：采纳「400」会打断控制台设置页，需先定 UI 归属）、15（写面幂等键）、16（plan 三态）、19（其余假绿面）、25（请求体上限与入参类型）、A 类剩余的 30④/32/34②④/35②-⑦、11/21/22/24/28/29、异地备份副本与恢复演练。 |
| **v2.45** | 2026-10-14 | **按质检复核报告修 6 条（写面 / 备份 / 迁移 / 日志轮转）**。① **缺陷-04 写事务**（ADR-030）：`set_agent_cred` 等多语句写没有 rollback，`isolation_level=""` 下失败语句的事务**还开着** ⇒ 半成品被后来某个无关的 commit 一起发布（实测：某用户凭据被吊销、新凭据没入库，肇事操作早已结束）。新增 `Store._write_tx()`，**10 个写方法全部收敛**；类注释钉死"凡读-改-写必须在同一把锁里"。② **缺陷-05 HTTP 兜底**（同 ADR）：路由里未接住的异常原本 = **连接被掐断**（实测：库被另一连接锁住时 `POST /api/judge` 静默等 5 秒后断连，而 attempts 不落账）。新增 `_safe_dispatch()`：`OperationalError`→**503 locked**、`ValueError`→400、其它→**500 internal**（traceback 进日志、正文只有错误码）；`_read_json` 对坏 JSON 不再静默当 `{}`。⚠️ 兜底自身也踩过一次：`log_error(..., exc_info=True)` 不被接受（`log_error(fmt,*args)`）⇒ 已改 `traceback.print_exc()`。③ **缺陷-10 symbolic 打崩连接**（同 ADR）：`judge` 对 symbolic 一律回 `correct=None`，而 `record_attempt` 见 `self_reported+None` 抛 ValueError ⇒ 断连。现在 judge **先认自评取值**（对/错→True/False），`record_attempt` 允许 **`correct=NULL` = 待自评**（不是 0、不抛异常）。④ **缺陷-06 备份面**（ADR-031）：`backup_check.sh` 原来只备 `.db`，用户进度面（卡片/打卡/每日练/成就/设置/自定义题—— 全在 `blob*.json`）**完全在备份面之外**。现在同 `STAMP` 一并备 blob、两套文件名各自轮转；**真机实跑**已验证（`/var/backups/math-drill/` 出现同一时刻的 `math-drill-*.db` + `blob-*.json`）。⑤ **缺陷-08 老库升级即崩**：`_MIGRATIONS[5]` 的 `ALTER … ADD COLUMN user_id` 撞上"已由新 `_SCHEMA` 建出列"的库 ⇒ `duplicate column` **拒绝启动**。新增 `_apply_migration()`（先查 `PRAGMA table_info`，列在就跳过）；`store.py` 顶部那句"没有真正的步进迁移"已过时、同批更正；补三条夹具回归（半新库 / 真 v1 老库 / 迁移可重入）。⑥ **缺陷-09 日志轮转停摆 34 天**：`logrotate.service` 自 09-09 起每天 `226/NAMESPACE`（`/dev: Invalid argument`，`/var/lib/logrotate/status` mtime 停在 09-09）⇒ **全机日志从未轮转**。加 drop-in `PrivateDevices=no`（其余加固项保留）后首跑成功；新增 `/etc/logrotate.d/dsh-math`（`/root/dsh-math.log` 含 launch token、此前**无任何轮转**）；⚠️ 同批修掉两处连带：**`deploy/logrotate.d/math-drill` 的 `su math-drill` 是错的**（`/var/log` 是 `root:syslog 0755`，math-drill 不能在其中建 `.1` ⇒ 实测 Permission denied；已删 `su`，copytruncate 本来就不需要它，原文件属主/权限不变）；**一键入口的 token 来源就是那份日志** ⇒ `go-redirect.py` 加"轮转容忍"（当前文件读不到就翻 `.1`/`.N.gz`），否则每天轮转后的第一个请求会 503。⑦ **实测**（真机）：备份含 blob ✓；强制轮转两份日志成功（`math-drill.log.1` 32885B、`dsh-math.log.1` 1909B，两个原文件都被 truncate 且属主不变、服务无感）✓；轮转后**一键入口仍 200 且能找到 token** ✓；`/var/lib/logrotate/status` mtime 由 09-09 → 10-14 ✓。⑧ 测试：Python **210**（+9：写事务回滚 2 · HTTP 五层兜底 3 · symbolic 3 · 迁移 3 · 门脚本 4 —— 含各子类重复执行）· web **613** · 插件 **30** · refcheck 全绿。⑨ 部署：`core/{store,judge}.py` + `bridge/api.py` + `scripts/backup_check.sh`（备份 `/var/backups/math-drill/pre-tx-*/`）→ 重启 `math-drill`；服务器侧另改 `logrotate` drop-in 与两份轮转配置、`go-redirect.py`（备份见 `/root/*.bak-20261014`）。⑩ **仍未做**：异地备份副本（登记在 ADR-031 代价 2）、恢复演练（代价 3）、A 类文档 6 条（缺陷-30~35）与 11~29 的其余条目。 |
| **v2.44** | 2026-10-13 | **按质检复核报告修两条"现在就在坑用户"的缺陷（ADR-028 / ADR-029）**。① **缺陷-02（阻断）**：契约（`contracts/blob_merge.md`）写了"按 `updated_at` newer-wins"却**没写谁盖时间戳**，服务端把缺失当 0、客户端一个都不盖 ⇒ 任何段**首推之后永远不再更新**（生产实证：56 个版本、10 个段零时间戳、`daily.date` 停在 09-17），而每个 PUT 都 200、版本号还在涨 ⇒ **409 永不触发**、错误全静默。② **缺陷-03（高）**：`put_blob`/`put_settings` 的"读-比-写"**横跨两次加锁** ⇒ 并发 PUT 都过检查、一个静默覆盖另一个；同文件的 `put_daily_plan()` 一直是对的，这里是漏改。③ **修法**：客户端出发前给每个对象段补 `updated_at`（只补缺、不覆盖，同一份 PUT 共用一个 now）；服务端在**双方都缺时间戳**时按 last-write-wins 收下并回 `merge_report.unstamped`（旧行为是必丢且静默），更旧的写入仍丢但记 `merge_report.stale`；两处读-比-写收进**同一把锁**。④ **同批堵住修复自身的副作用**：`bootstrap()` 原以服务端为真相源 ⇒ 会把本机"从未上云"的那 26 天进度在下次加载时抹掉（陈旧的服务端段缺 `updated_at`）⇒ 现在：服务端段缺时间戳就**保留本机那份并推上去**，带时间戳才以服务端为准（ADR-028 决策 4）。⑤ **缺陷-01（阻断）**：练习池 2779 道里 **2730 道（98%）** 是 `self_report` 语料题，而控制台只有"选择/填空"两分支、`/api/daily` 也不下发 `answer_type` ⇒ 用户输入真实答案一律 **400**（不落账、答案也不显示）——"每日一练"对 98% 的题是堵的。修法：`/api/daily` 加 `answerType`（**题型**，不破答案分层）；`renderQBody` 增加自评分支（看答案 / 做对了 / 做错了 → `raw_answer='对'|'错'`），走**同一条判定链**（不新增端点/写面）。⑥ **同批修 XSS（缺陷-07，高）**：`head()` 是拼 HTML 的窄窗却把 `title/sub` **裸拼**，而它们来自路由参数（`#/s/<学科>/<章>`）⇒ `#/s/linear/%3Cimg%20src=x%20onerror=…%3E` **未登录即执行**（同源可顺走 `/api/daily` 的答案面）。修法：`head()` 内转义 `title/sub`（`actions` 保持 HTML）；三处裸拼 `answerText()` 统一走 `md()`；错题本「我的答案」补 `esc()`。⑦ **实测**（生产）：blob 探针 —— PUT（daily 原样、不带时间戳）→ **200 + `merge_report.unstamped:["daily"]`**、版本 56→57、内容保留（旧代码下这一写会被静默丢弃）；`/api/daily` 首题 `answerType="self_report"` 且 **仍无 `answer`**（红线未破）。⑧ 测试：Python **191**（+3）· web **613**（+14）（+3：缺时间戳不再丢 / 旧时间戳仍丢但报出 / 并发 PUT 恰好一成一冲突）· 从 app.js **抽出真 `head()` 跑**的安全回归 10 条 + `bootstrap` 复活本机进度 2 条· 插件 30 · refcheck 全绿。⑨ 部署：`core/store.py` + `bridge/api.py` + `web/js/{app.js,api.js}`（备份 `/var/backups/math-drill/pre-blobfix-20261013-234012/`）→ 重启 `math-drill`。⚠️ 浏览器要**硬刷新**。**回滚** = 备份四个文件 cp 回去 + 重启。⑩ **本批未修（复核报告里仍开着的）**：写面多语句无 rollback（缺陷-04/05）、老库升级即崩（08）、logrotate 停摆（09）、`/root/dsh-math.log` 零轮转、A 类自陈层 6 条文档缺陷（30–35）等 —— 见报告清单。 |
| **v2.43** | 2026-10-13 | **"手"落地：agent 排的当天题单以它为准（ADR-027）上生产**。① 这是 agent 需求单 §2.2 的 `plan_write` —— 决策人 2026-10-13「全部推进完、一步到位」。② **落点用模块路由**：`POST /m/picker/plan_write` · `GET /m/picker/plan_read` ⇒ **不加端点**（bridge 自有端点仍**五个**，ADR-016 六处活载体与 C2b 不动）——比需求单原先假设的"端点 5→6"省一大截；`modules/picker` 由 P2b 预留窗升为 **phase 1 / enabled**（算法本体仍在 core/picker.py）。③ **存储**：新表 `daily_plan`（`schema_version 7 → 8`），**幂等替换**；`items: []` = 清空，且**清空不删行、revision 继续涨**（否则"清空后再写"revision 回到 1，控制台认不出题单换了）。④ **谁为准**：`/api/daily` 先看当天有没有 plan —— **有就返回它**（顺序即题单顺序、**不补位**）+ 顶层 `plan` 元信息；没有则走兜底选题目器。控制台「每日一练」页顶标「**agent 排定（N 题）**」或「**临时题单**」。⑤ **客户端也要认账**：当天的清单**缓存在 blob 里**（早上开页面、agent 中午才排题）⇒ 客户端按 `plan.revision` 比对，变了就照服务端给的题号与顺序重排；plan 被撤 ⇒ 回到兜底（这条正是最经典的两处真值，已进测试）。⑥ **插件**：第 3 个写工具 `math_drill_write_plan`（写面白名单 2 → 3）；同批修一处**误导性文案** —— 客户端原先把服务端的 400 message 盖成通用参数清单，实测把"未审核、不能练"这句真话藏掉了 ⇒ 现在**优先透出服务端 message**。⑦ **实测**（真机、工具路径）：写 3 道 ⇒ `/api/daily` **就按那 3 道、按给定顺序**返回（`plan.active=true count=3` + 首题 `planReason`）；`plan_read` 读回一致；未审核题 **400**（文案是"未审核、不能练"那句）、不存在题 **404**；清空 ⇒ revision +1 且回到兜底 8 题；冒烟 **5/5**。⑧ 测试：Python **188**（+17）· web **592**（+7）· 插件 **30**（+1）· refcheck C1–C4 全绿。⑨ 部署：`core/store.py` + `bridge/api.py` + `modules/picker/*` + `web/js/{api.js,app.js}`（备份 `/var/backups/math-drill/pre-plan-20261013-225403/`）→ 重启 `math-drill`（实测 schema 7→8、表已建）；插件 rsync + agent skill 同步 → 重启 `dsh-math`。⚠️ 浏览器要**硬刷新**才会看到题单来源那行。⑩ ⚠️ **未做**：需求单 §3-A 的「预生成未来 3–7 天」—— **只有今天**；做它要先定"哪天以谁为准、什么时候取用"。**回滚** = `pre-plan-*/` 六个文件 cp 回去 + `systemctl restart math-drill`（新表留着无妨：旧代码不读它）；插件侧 rsync 回上一版 + restart `dsh-math`。 |
| **v2.42** | 2026-10-13 | **题库筛选补 `practiceable` + 难度进 UI（ADR-025 补）上生产**。① 起因：agent 拿到「眼睛」后立刻报两条 —— (a) 候选里大半**"未审核、不能练"**（真机第一页 12 道里只有 3 道能练）；(b) 「难度不进 UI」那条理由不成立（它读的是题库原生列，而生效难度覆盖 6022 道）。② **API**：`/m/qbank/list` 加 `practiceable`（严格布尔、fail-closed），判据与 `Store.practice_pool()` **同源**（`COALESCE(verify,"auto_verified") != "unverified"`）；**不加端点**（仍五个）。③ **插件**：`math_drill_pick` **默认 `practiceable=true`** —— API 默认仍是"不过滤"（题库页要看得见未审核的题、并在界面标出来："看得见"与"能练"是两条门，ADR-019 决策 4）。④ **UI**：难度筛选进类型页（全部 / 1 入门 / 2 基础 / 3 进阶 / 4 挑战），取**生效难度**（agent 判定优先），空状态写明"**没标难度的题必然筛不出来**"（与 API 的 `counts.difficultyUnrated` 同口径）。⑤ **实测**（真机、工具路径）：`linear` 全量 **708** → `practiceable=true` **399**（挡掉 309 道未审核）；`practiceable=maybe` → **400**（文案已含该参数）；pick 默认输出示例 = 第八章行列式 5 道（难度 1/2、agent 评、全未做）；静态 `qbank.js` 里 `setDiff` 已在位；冒烟 **5/5**；`dsh-web` 全程 active。⑥ 测试：Python **171**（+2）· web **585**（+4）· 插件 **29**（+1）· refcheck C1–C4 全绿。⑦ 部署：`modules/qbank/{module.py,README.md}` + `web/js/qbank.js`（备份 `/var/backups/math-drill/pre-practiceable-*/`）→ 重启 `math-drill`；插件树 rsync + agent skill 同步 → 重启 `dsh-math`。⚠️ 浏览器要**硬刷新**才会看到难度档位（静态文件有缓存）。**回滚** = `pre-practiceable-*/` 三个文件 cp 回去 + `systemctl restart math-drill`；插件 rsync 回上一版 + restart `dsh-math`。 |
| **v2.41** | 2026-10-12 | **今日题单给 agent 补「它在哪、练没练过」（ADR-026）上生产**。① 起因：agent 拿到「眼睛」（v2.40）后立刻报缺口 —— `math_drill_today` 只给 kid 码与题号，它「按学过/没学过分堆」在数据上不成立；它实测猜错过一次：以为 `imp.jmdw-gailv.*` 里的 `gailv` 是概率，实际归**线代·第十章 向量组**（那个 slug 是**来源书**，不是科目）⇒ 「靠题号猜科目」这条路是死的。② **API**：`/api/daily` 每题加 5 个字段 —— `chapter` / `subject` / `kidTitle` / `done` / `wrong`（**端点集合不变**，仍五个；只是响应加字段，ADR-016 活载体不动）。取数集中在 `Bridge._daily_question_json`：`kp` 多选一个 `title`，`done/wrong` 复用题单**已经算好**的该用户作答统计 —— 不新增查询。③ ⚠️ **上线实测抓到一处口径分裂（同批修掉）**：`difficulty` 必须取**生效值**（agent 判定优先）。第一版读的是题库原生列 `questions.difficulty` —— 那一列实测 **6071/6120 为空**，而 `agent_difficulty` 覆盖 **6022** 道 ⇒ 同一批题「题库页有难度、题单里没标」（8/8 全错）。修后题单带 `difficultyBase` + `difficultySource`，实测输出由「难度没标×8」变成「3×2、2×4、1×2」。④ **红线未松**：`answer`/`analysis` 仍只看 `with_answer`（agent 身份不给）；`stem` 仍在响应里，agent 侧由 `summarizeDaily` **不渲染** —— 实测 agent 视角 `answer=undefined` ✓。⑤ **插件渲染**：原聚合三行保留不动，**新增**一段逐题行（科目 · 章 ｜ 考点 ｜ 难度（来源） ｜ 作答状态）；对缺字段的老服务端是**退化**行为（回 kid 码、不编造状态），已进测试。⑥ **实测**（真机，工具路径）：8 题逐题行全部带科目/章/考点人话/难度（agent 评）/未做；首题 `imp.tongji-quanjie-1.s0531` = 高等数学 · 第七章 微分方程 · 可降阶的高阶方程与全微分方程 · 难度 3（agent 评）。⚠️ 8 题里 **1 题「未归类」**（其 kid 不在 68 考点树里）—— 语料侧待补，不是本次引入。⑦ 部署面：`bridge/api.py`（备份 `/var/backups/math-drill/pre-dailymeta-*/`）+ 插件树 rsync + agent skill 同步 → 重启 `math-drill` 与 `dsh-math`；冒烟 **5/5**；`dsh-web` 全程 active。⑧ 测试：Python **169**（+6）· web **581** · 插件 **28**（+1）· refcheck C1–C4 全绿。**回滚** = `pre-dailymeta-*/api.py` 覆盖回去 + `systemctl restart math-drill`；插件侧 rsync 回上一版 + restart `dsh-math`。 |
| **v2.40** | 2026-10-12 | **题库筛选参数 + agent 排题的「眼睛」（ADR-025）上生产**。① **API**：`/m/qbank/list` 加三个参数 —— `difficulty`（按**生效难度** 1-4，agent 判定优先）/ `exclude_qids`（逗号串或 list，**上限 500**）/ `learned`（只看"本用户做过题的**章**"）；**不加端点**（bridge 自有端点仍**五个**，ADR-016 代价 1 的六处活载体与 C2b 都不动）。② **两套纪律并存（有意）**：老参数 `_bool_of` 认不出就"不过滤"（上线在先、调用方依赖）；**新参数一律 fail-closed**（越界/认不出 ⇒ `ValueError` ⇒ **400**）—— 上线前实测过同型假绿：这仨当时"传了等于没传、还不报错"，谁接谁做出假绿工具。③ **C1（可解释的空结果）**：带 `difficulty` 时响应多一个 `counts.difficultyUnrated`（不带时不存在）——"筛出 0 题"要能分清是筛没了还是数据没有难度。④ **UI**：类型页加**一个**控件「只看我学过的」（与"全部/未做/做错"是 **AND**，不是第四档互斥；难度筛选**不进 UI** —— 库里绝大多数题还没难度）。⑤ **插件**：新增**只读**工具 `math_drill_pick`（透传九项）⇒ 工具表 **3 读 2 写 → 4 读 2 写**、客户端门面 4 读 → 5 读（`createToolClient` 与工厂同形的断言同步扩）；`summarizePick` **连 `stem` 都不给模型**（服务端本来就不回 answer/analysis；题面仍是控制台的事）。⑥ ⚠️ **仍然不做**写题单接口（端点 5→6，架构级）：agent 现在能筛题却**不能落账**，排完只能讲给用户、由用户在控制台按章找 —— 这个落差是 ADR-025 代价 1 明确认下的。⑦ **实测**（真机，agent 凭据）：基线 200（`matched=708`）· `difficulty=2` 200（`difficultyUnrated=0`）· `difficulty=0`/`abc` **400** · `learned=true` 200（`matched=133`）· `learned=maybe` **400** · `exclude_qids=<首个 qid>` 该题消失 · `exclude_qids` 501 个 **400** · **匿名 `/m/qbank/list` 401 / Bearer 200 / 坏参数 Bearer 400**（回环直连实测）。⑧ **agent 侧**：实例那份 skill（`/home/mathdsh/.dsh/skills/math-drill-console/`）同步为"六个工具"，并加一条"筛题只给候选、落账仍在控制台，不许说'我已经把今天的题排好了'"。⑨ 部署面：控制台 `modules/qbank/{module.py,README.md}` + `web/js/qbank.js`（备份 `/var/backups/math-drill/pre-pick-*/`）→ 重启 `math-drill`；插件树 rsync + skill 拷贝 → 重启 `dsh-math`，本地仓 ↔ 实例 **11 文件 md5 全同**，冒烟 **5/5**（state/kp/attempts/daily/**qbank**）。⑩ 测试：Python **163**（+8）· web **581**（+3）· 插件 **27**（+3）· refcheck C1–C4 全绿。**回滚** = `pre-pick-*/` 三个文件 cp 回去 + `systemctl restart math-drill`；插件侧 rsync 回 `48f0027` 那版 + `systemctl restart dsh-math`。 |
| **v2.39** | 2026-10-08 | **DSH 插件收敛为「只做数据面」（ADR-024）**：删掉客户端半边（状态条 / 小组件 / `lib/client.js` / `tsdown` / 平台表 / 只读摘要路由 / 两半共用契约），`inject` 由 `[tools, webServer]` 收成 `['tools']`，`package.json` 去掉 `dsh.client` 与 `lib`。保留：三个读工具 + 两个写白名单工具（ADR-018/023）+ `/math` 命令 + 凭据纪律。插件测试 **37 → 23** 条（删掉的都是客户端半边用例）。理由：展示都在控制台里，插件重复一遍是多余的（决策人原话）。 |
| **v2.39** | 2026-12-17 | **单仓单进程统一现代架构（ADR-061）—— 片 1–6**。① **片 1** 依赖真值止血（删 `alembic`/`argon2-cffi`，补 `aiosqlite`/`starlette`/`pydantic-settings`/`limits`，`uv.lock` 落地）+ **黑盒契约对拍引擎**入仓（`tests/contract_diff.py` / `contract_cases.py`：87 条 = MUST 84 + NEW 3）；② **片 2** `core/store.py` 原位加固（一线程一连接 + 显式 `BEGIN IMMEDIATE` + blob 路径闸 + v9 五列 + 启动期 fail-closed 自检 + 运行域 `.conn` AST 禁令），unittest 276 → 302；③ **片 3** 教练域合仓 `coach/`（原 `Agent project/v2/server/` 快照）+ 根 `pyproject.toml`/`uv.lock` + **7×7 依赖矩阵**（新增 `coach` 域：`coach → core/modules/generators/bridge` **全 false**）+ 分域第三方白名单；④ **片 4** Drill HTTP 层迁 FastAPI（`bridge/` 分七件；**429→401→400** 由纯 ASGI `DrillGateMiddleware` 保证、**方法不对→404 不是 405**、**永不出 422**）+ 双服对拍 **MUST 84 条 0 diff**、`--strict-new` **87/0/0**；⑤ **片 5** 单进程合流：`/coach-api/*` 挂进同一 app（`CoachApiMount`）+ 进程内 `bridge/coach_adapter.py`（`identity=agent`/`with_answer=False` **硬编码**）+ 删 `_legacy_http.py`；⑥ **片 6** 部署件（单进程 unit + caddy 不再 strip_prefix）+ `THIRD_PARTY_NOTICES` 12 依赖表 + README/OPEN_SOURCE/BRIEF 口径统一 + **ADR-061**。⑦ 门禁：unittest **313** · coach pytest **676** · evals **30/30** · 契约 **87/0/0** · refcheck C1–C4 + selftest 全绿 · ruff F,E9 全绿。 |
| **v2.38** | 2026-10-08 | **agent 复盘/评分写回（ADR-023）**。① 新模块 `modules/coach`（`rpc:["note","list"]`，只走 `/m/*` ⇒ bridge 自有端点**仍是五个**）；② 落 `agent_notes` 旁表（ADR-020 原话「复用即可、不加表」），带 `user_id`、属**个人类**（只有本人可见）；③ **同批补一个既有泄漏**：`list_notes()` 原先不按人过滤，而 qbank 详情页直接渲染它 ⇒ 多用户下会串账；现在 `list_notes(user=…)` + `UserScopedStore` 注入（`list_notes` 进注入表）；④ 红线：不碰 `questions`（判分依据）、不进 blob、类型白名单 `grade/review`（`practiceable` 不在其列）、篇幅上限 500、`attempt_id` 必须属于当前用户；⑤ 测试 Python **155**（+5）· refcheck C1–C4 全绿。 |
| **v2.37** | 2026-10-08 | **报错回流（ADR-022）：做题时一键入队**。① 新模块 `modules/feedback`（`rpc: ["file","list"]`，只走 `/m/*` ⇒ bridge 自有端点**仍是五个**）；② 旁表 `question_reports`（`schema_version 6 → 7`，**不给 questions 加列**）；③ 原因**白名单** `stem/answer/ocr/other` + `note` 上限 500（校验从严：404 题不存在 / 400 白名单与长度）；④ 归属靠 bridge 注入的保留键 `_user`，**在合并入参之后写** ⇒ 客户端同名值被覆盖（防冒充，有结构断言）；⑤ 前端：题库详情页三个按钮（题干有误 / 答案·解析有误 / OCR 噪声）+ `api.js` 的 `feedbackFile`（唯一 HTTP 出口不变）；⑥ 测试 Python **150**（+5）· refcheck C1–C4 全绿。 |
| **v2.36** | 2026-10-08 | **每人一把 agent 凭据（多用户隔离最后一个缺口）+ 每日选题器 P2b + 难度入库链路**。① **`agent_creds` 表**（`schema_version 5 → 6`）：`user_id / cred_hash(sha256 唯一) / label / created_at / revoked_at`，**只存哈希**；`set_agent_cred()` 重登即轮换（旧的置 `revoked_at`），`user_of_agent_cred()` 原文→用户。② **bridge 三处**：`identity()` 的 Bearer 分支认这张表（**旧的实例级凭据仍归 `owner`**，不打断既有部署）；`user_of()` 由凭据解出**主人**（管理员名映射 `owner`）；`bucket_key()` 改为**按请求里实际带的凭据**分桶（原先共用一个桶、互相挤额度）。③ 下发工具 `scripts/mint_agent_cred.py`（原文只在**下发这一刻**出现，落 600 文件或不落）。④ **10-07 晚同批**：`import_candidates.py` 接 `agent_difficulty`（幂等：只在与最新一条不同时写 append-only 表）⇒ 1288 条难度落库、练习池 212 → **963**；选题器 `core/picker.py` + `modules/picker/module.py`（门面）⇒ 8 题从「挤在同一章」变成**铺开 8 个章**（旧实现实测只铺 2 个）；`refcheck` 新增 **C4 部署件入树**（含假阳性负例）+ `deploy/{authelia,dsh-math}` 树登记。⑤ 跑批提速：batch 20 / 并发 16（实测 2.2×）+ 每批退避重试 3 次抗 502 + 看门狗每 10 分钟快照。⑥ 测试 Python **145** · refcheck C1–C4 全绿。 |
| **v2.35** | 2026-10-07 | **边缘鉴权 + 多用户数据隔离（ADR-021）**。① **认证交给边缘层**：新增 Authelia 容器（`docker run`，不动既有 compose）+ Caddy `forward_auth`（照 Authelia 官方 `integration/proxies/caddy.md` 抄），登录页 `auth.zhu2006.xyz`、"记住我" 1 个月；带 `Authorization` 头的服务间请求在 Caddy 侧排除（`not header Authorization *`）⇒ DSH 插件不被登录页拦。② **身份下沉单点**：`Bridge.identity()` 认 `Remote-User`，**只信回环来源**（外网伪造无效，已行为验证）；`/setup` 降级为兜底入口。③ **多用户隔离**：`attempts`/`agent_notes` 加 `user_id` + **补步进迁移机制 `_MIGRATIONS`**（`store.py` 自己警告过的"加列那天"，生产实测 `schema_version 4→5`、4 行老数据归 `owner`）；blob 按用户分文件（owner 沿用 `blob.json`，**老数据零迁移**）；`UserScopedStore` 在模块分发处收口用户 → 题库页标记各归各。④ **admin 映射**：`[auth] owner_user = "zhu"`（否则换登录方式后自己看不见自己进度）。⑤ **同批修既有缺陷**：主 token 明文进日志（治本：`log_message` 抹 query，回归 `tests/test_log_redaction.py` 3 条；治标：**`LogFileMode` 不是 systemd 指令** ⇒ 改 `/etc/tmpfiles.d/math-drill.conf` 0640 + 属主归 `math-drill`）· token 轮换（旧值含 9 行明文副本，轮换后作废）。⑥ **踩坑登记**：`caddy-for-ols` 跑 host 网络 ⇒ `forward_auth` 上游必须写 `127.0.0.1:9091`，写容器名整站 **502**。⑦ 测试 Python **134** · Node **573** · refcheck 全绿。 |
| **v2.34** | 2026-09-21 | **修：类型页串题（决策人实测报的）** —— 点「矩阵 / 向量组」这些**零题的题目类型**，打开显示的是行列式的题。**根因**：服务端 `list` 支持 `chapter` 过滤，但 `web/js/api.js` 的 `qbankList` 是**逐条 if 拼参数**，加 `chapter` 时漏了这一条 ⇒ 请求退化成"整个线性代数" ⇒ 每个类型显示同一批题。**修法不是补一行 if**，而是**取消参数白名单**：`opts` 全量透传（服务端支持什么就传什么），把"漏参数"从靠记性变成不会发生。两条回归断言：`test-api-bridge.js`（chapter 必须进查询串）、`test-qbank.js`（类型页必须传 chapter）。**线上实测**：行列式 `items=48/group.total=48`，矩阵、特征值与相似、二次型 均为 `0/0` ✅。⚠️ 教训归档：**前后端各持一份参数清单**就是本次的病灶形态 —— 本项目已经栽过同型的坑（`_read_json` 只读 body 而 README 写 `?k=v`）。 |

---

## 10.（v2.1 追加）模块化骨架 —— 吸收决策人 whale-moe 项目的排版章法（ADR-006）

> 决策人要求：参考其 whale-moe 项目的实践（`console/modules/` 一块=一目录、`agent/widgets` 加功能=加文件、bridge 单通道、壳/内容分离）+ DSH「一切皆插件」模式，追求**强可扩展、低耦合、块状叠加**。本章取代 §2 的旧目录树成为组织真值；数据契约（§3）、判定契约（§4）、选题契约（§5）、验收门（§6）**全部不变**。

### 10.1 决策人项目的 8 条章法 → 本项目落法

| 章法（whale-moe 源码实证） | 本项目落法 |
|---|---|
| 块 = 自包含目录（`console/modules/appearance/` = module.py + page.html） | **模块 = `modules/<name>/` 目录**：module.py（接线）+ page.html（如有 UI）+ MANIFEST + 自述 + 自测 |
| 加功能=加文件骨架零改动（`agent/widgets/base.py` 基类 + `WIDGETS=[MyWidget()]`） | **加功能 = 加一个目录 + 启停表勾一行**；启停表决定显隐（隐藏 classroom 就是改这里，不改内核） |
| 扩展配方 = README 一等章节（「🧩 开发：加一个小组件」写明新文件自动获得的接线） | `docs/MODULE_TEMPLATE.md`——「加一个模块」配方，与你的 🧩 节同骨 |
| bridge = 唯一跨界通道（control_api.py：静态资源原路径 + 127.0.0.1 JSON API，mutating 入队） | `bridge/api.py` 唯一进出通道；写操作过 token 门 + rate-limit |
| 壳与内容分离（shell/ ≠ console/ ≠ agent/） | `web/`（前端壳）‖ `core/`（命脉）‖ `modules/`（功能）‖ `generators/`（题源）四分 |
| 域内再分层（agent/memory = store/retriever/extractor/embeddings） | scheduler 域内同姿势拆分（P2a）：state / due 算术 / picker / migrate 四件套 |
| patches/ 与 references/ 隔离位 | 同名采纳（fork 上游补丁留痕 + 调研材料隔离） |
| THIRD_PARTY_NOTICES.md 单独成文 | 直接采纳（正好承我们的 GPL/AGPL 传染红线） |

### 10.A 三条铁律

1. **单向依赖**：`module → core` 允许，`core → module` 禁止。core 只认 MANIFEST 不认模块名——启动由 registry 扫描装载。纪律由 `tests/test_dep_rules.py` 机械化执行（依赖方向违规 => 测试红）
2. **块内自治**：每模块 = 逻辑 + UI 如有 + 清单 + 自述 + 自己的测试；跨模块通信只有两种合法姿势（调 core 契约 / registry 事件表）
3. **命脉不插件化**：HTTP 服务、存储持久化、判定契约仲裁进 core——不可替换、不可插件（N3 属于内核不属于功能面）

### 10.B 仓库骨架 v2.1（**SUPERSEDED（v2.5）→ 见 §11.9 真值树**；仅留演进对照，禁止照此搭骨架）

> ⚠️ 与 §2 同待遇：本节自 v2.5 起降级为演进留档，**唯一真值树是 §11.9**。

```text
math-drill/
├── core/                          # 命脉，极薄
│   （无 server.py —— 进程入口 = bridge/api.py，见 §11.9 与 ADR-010）
│   ├── registry.py                # scanners: modules/ generators/ MANIFEST 校验
│   ├── store.py                   # blob 读写+版本仲裁（ADR-002）
│   └── judge.py                   # fail-closed 判定器（ADR-003）
├── modules/                       # 一切功能
│   ├── practice/                  # 答题会话（judge 客户端逻辑+记录）
│   ├── daily/                     # 每日任务单（首建锁定）
│   ├── review/                    # [P2a] SM-2/kp_state（含迁移）
│   ├── picker/                    # [P1] 当天题单：**agent 排的题单写入口**（plan_write/plan_read，ADR-027）+ 兜底选题门面（算法在 core/picker.py）
│   ├── report/                    # [P3] 周度薄弱报告
│   ├── vault_export/              # [P3] 错题→Obsidian vault
│   ├── explain_llm/               # [P5] 讲解（客户端直连，服务端零代理）
│   ├── gamifier/                  # game.js 的服务端配套（默认启用）
│   └── classroom/                 # [P5, enabled=false] 隐藏入口
│      （每处 MANIFEST: name/phase/routes/tables/deps/enabled）
├── generators/                    # 插件第二现场：题源
│   ├── linalg_det/ … linalg_quad/ # 线代 Ch1-6（linalg-drill 产线并入）
│   ├── custom_json/               # 外部题源（兼容基底 customQ 格式）
│   └── textbook_import/           # [远期] 教材课后题管道
│      （每生成器 = 逻辑 + MANIFEST + 自述 + 自测）
├── web/                           # 前端壳（fork；你的 shell/ 语义）
│   ├── pages/                     # fork js 按功能块挂载
│   ├── assets/
│   └── js/api.js                  # 唯一新增接线：blob 同步桥 + judge 客户端
├── bridge/                        # 你的 bridge/ 章
│   └── api.py                     # web↔core 控制 API：token 门/限速/队列化写
├── contracts/                     # 跨块契约唯一真相源
│   ├── answer_types.py            # answer_type 枚举与结构（纯声明）
│   ├── events.md                  # registry 事件名注册表
│   └── blob_merge.md              # 合并规则真值（§3.5 移入）
├── tests/                         # 每模块同目录自测 + 跨块集中测试
│   ├── test_judge.py / test_store.py / test_api.py
│   ├── test_dep_rules.py          # 铁律 1 的机械执行者
│   ├── test_picker.py             # [P2b 先写] §5 六条
│   └── coach/                     # ★ 教练域 pytest 套件（24 个文件 / 676 项；**故意不是包**：没有 __init__.py）
│                                  #   为什么要这个不设 __init__.py：`python -m unittest discover -s tests` 只递归进
│                                  #   有 __init__.py 的目录 ⇒ 它天然看不见 tests/coach；一旦加了包标记，
│                                  #   `test_api` 这个模块名会撞上 `tests/test_api.py`（两份套件互相顶掉）
│       ├── conftest.py            # 每条测试边界 gc（aiosqlite 连接线程不许跨测试存活）
│       ├── test_api.py            # 应用层：SSE / 409 带 active_run_id / auth / 静态面
│       ├── test_loop.py           # run_loop 里程碑
│       ├── test_run_manager.py    # 收敛 / 审批 / 单活唯一索引
│       ├── test_approvals.py      # 审批状态机
│       ├── test_approval_flow.py  # 审批闸门端到端（V1..V21 编号场景）
│       ├── test_events.py         # EventLog / EventBus / Buffer + 并发 seq 连续
│       ├── test_atomicity.py      # 删会话与建 Run 不许都成功
│       ├── test_migrations.py     # 迁移幂等 + fail-closed
│       ├── test_recovery.py       # 崩溃恢复按原状态分流
│       ├── test_lifespan.py       # 优雅关闭 / 连接线程归零
│       ├── test_math_tools.py     # 研数 8 工具客户端
│       ├── test_sympy_tool.py     # math_verify 隔离子进程
│       ├── test_capacity.py       # 并发舱壁（ADR-068）：SymPy 闸 / Run 准入 429 / 400 不留半截 Run
│       ├── test_multitenant.py    # 多租户隔离（ADR-064）：跨用户 404 / 角色闸 / 老行收纳 / 工具上下文
│       ├── test_llm_settings.py   # 每用户上游凭据（ADR-065）：不回显 · 0600/哈希命名 · 谁花钱的回落规则
│       ├── test_context_budget.py # 预算门控 / pairing / tiktoken 降级
│       ├── test_models.py         # 数据模型与不变量
│       ├── test_tools.py          # registry / 工具调用
│       ├── test_transport.py      # 上游 SSE 三态
│       ├── test_auth_and_static.py# 身份闸 + 静态面
│       ├── test_logging.py        # 脱敏日志
│       ├── test_evals.py          # 评测器可反证
│       ├── test_event_type_coverage.py # 事件白名单 ↔ 生产者双向对齐
│       ├── test_model_info.py     # 上游 /models 探测
│       ├── test_usage_and_timing.py     # 用量/耗时字段
│       └── test_usage_properties.py     # hypothesis 不变量
├── scripts/                       # gen_bundles / db_init / backup_check
├── deploy/                        # systemd / caddy.block / backup.timer
├── docs/                          # ARCHITECTURE / JUDGE / DECISIONS / BOUNDARY
│   └── MODULE_TEMPLATE.md         # 「加一个模块」配方（同你的 🧩 会话甸）
├── patches/                       # fork 上游补丁留痕（你的 patches/ 章）
├── references/                    # 隔离位（调研/第三方材料）
├── data/  .gitignore
├── LICENSE / ATTRIBUTION
└── THIRD_PARTY_NOTICES.md         # 合规单（重申真题库数据永不入开源仓）
```

### 10.C 「加一个模块」四件套（配方骨架，P1 落地时按此填）

同你的 `base.py + WIDGETS=[...]` 姿势：
1. **MANIFEST**（声明单）：`name`（全局唯一）/ `phase` / `routes[]` / `tables[]` / `deps[]`（只许 core + events）/ `enabled`
2. **module.py**：注册路由；两个回调（`on_request` / `on_schedule`），用不到的显式声明无声回调
3. **自述 + 自测**：README.md + `tests/modules/<name>/`
4. **启停表**：`config/modules.toml` 默认开关（⚠️ v2.1 原文写 `.yaml` 与 ADR-005「全仓禁 YAML」冲突，v2.5 更正；`config/` 目录已补入 §11.9 真值树）——隐藏 classroom 时改这里，不改内核

### 10.D 生成器作为插件（题源第一现场）

- 输入 `{chapter, params, seed}` → 输出**稳定题目对象**（§3.1 字段含 `gen_params` 快照）
- **可复现门**：同输入含 seed 同输出——错题重练的前提
- 打包：`scripts/gen_bundles.py` 扫描 generators/ → `data/bundle-vN.json` → 部署灌 question 表
- **合规红线（第三次重申）**：一切真题源的 generator 令牌**只允许个人使用**，永不进开源仓库
- 修正：§5 选题契约的代码归属由 server/Modules/scheduler.py 改为 `modules/picker/`（测试仍挂 tests/test_picker.py）


---

## 11.（v2.2 追加）质检官三条地基石的裁决 —— P1/P2/P3 定案

> 质检官（冷启动复核）判定：八条章法全部为真、零代码属实、但**暂缓立骨架**直到三块地基石答完。本节即答案。裁决完成后仓库树以本节为准（**合并后的唯一真值树在 §11.9**——v2.2 初稿误写为「§11.4」，该节实为依赖矩阵）。

### 11.1 P1 · 唯一存量资产程序归属 —— **答：core 增第 5 命脉，`core/exact/`**

- **裁决**：`exact.py` 归入 **core 第 5 项**（`core/exact/`，package 存量 `drill/exact.py` P1 脚手架时迁入）。判据引用我们自己的铁律 3 原文：**「判定正确性属于内核」**——而 exact 正是让判定「精确」的那部分（det/rank/rref 供判定与生成共用），它就是命脉，按质检官的论证闭环。
- **一句话回答**：**生成器经 core 唯一导出面取得精确算术——`from core.exact import ...`；`generators → core` 这条边合法。**
- 否决掉的另两路（含代价，承接质检官论证）：塞进某个 generator ⇒ 制造 generator 横向依赖，恰是承诺不存在的边；每 generator 带副本 ⇒ 多份真值，给 N3 开缝（与 ADR-006「命脉不做可替换件」正面互斥）。
- 连带：旧 §2 的 `math/` 顶级域与 §10.B 的悬空引用一并修正（**真值树见 §11.9**）。

### 11.2 P2 · 配置格式 stdlib 化 —— **答：TOML（tomllib）为配置、JSON 为清单；YAML 全仓禁用**

- **实测证据（质检官无法登机、我方补的）**：服务器 Python 3.12.3 实跑三连——`tomllib: OK (stdlib)` / `yaml: 存在（系统级安装）/ version 3.12.3`
- **校准质检官的「部署必炸」**：在当前服务器上 yaml 恰好**在**（Ubuntu 24.04 系统附带），所以「当场炸」不成立。但质检官推理的骨架是对的：**yaml 的存在是环境随机产物**（换发行版/镜像即消失），依赖它=依赖运气。纪律不变：**全仓禁止 import yaml；若 import 必须进 deploy 说明并显式钉版**。
- 定案：
  - 模块清单 `MANIFEST` = **`manifest.json`**（stdlib json 解析；人类注释写进模块 README，不塞清单文件）
  - 启停表 = **`config/modules.toml`**（tomllib 只读解析，3.11+ stdlib；开发机 3.12.13 / 3.14.7 与服务器 3.12.3 双绿已验证）
  - `manifest` 的 schema 校验由 registry 启动时做 + `tests/test_dep_rules.py` 固化——格式错误启动即红，不给静默

### 11.3 P3 · 单一真相源的边界 —— **答：kp_state 是 blob 的段；MANIFEST 的 `tables[]` 删除**

- **裁决**：blob 持有**一切客户端自有状态**（cards/daily/settings/checkins/game/notes/**kp_state**）；`modules/review` 的 kp_state 是 blob 里的段，**不是 sqlite 表**。质检官给的二选一按「段」答——ADR-002 **无需重开**，§3.5 合并规则 **无需重写**。
- **连带修正（质检官连带揪出的真矛盾，必须写明）**：`attempts` 在 blob 合并规则 v1 表里是「append-only」——但这与「服务端 judge 独占写入事实日志」口径冲突（客户端可带病提交 attempts 数组）。**v2.2 修订：attempts 从 blob 合并规则中退役**——blob 是客户端视图（retained 为 UI 快照），**服务端 `attempts` 表为唯一事实源**（append-only，按 id 幂等并入；judge 是唯一写入者）。blob 与日志分歧以日志为准。这把「单源」语义从姿势性表述变成了可测边界。
- **MANIFEST 变更**：`tables[]` 删除，**改为 `blob_fields[]`**（声明模块读写的 blob 段名，供启停审计与 P2a 迁移扫描用）。
- **P2a 迁移形状（答质检官悬空问）**：**blob 内键迁移**——旧 `state.cards{kid 与 card.id 混键}` 迁为 `state.kp_state{kid}` 单键段；迁移器对 blob 只做纯函数变换（同引用可回滚），不触碰表。

### 11.4 允许依赖矩阵（7×7，落 `contracts/dep_matrix.toml`，`test_dep_rules.py` 读表执法）

| 域 ＼ 域 | core | modules | generators | bridge | contracts | web |
|---|---|---|---|---|---|---|
| **core** | — | ✗ | ✗ | ✗ | **✓** | ✗ |
| **modules** | ✓ | ✗（走事件） | ✗ | ✗ | ✓ | ✗ |
| **generators** | ✓ | ✗ | ✗（同侪经公共算子） | ✗ | ✓ | ✗ |
| **bridge** | ✓ | ✗ | ✗ | — | ✓ | ✗ |
| **contracts** | ✗（纯数据叶，被所有人只读依赖） | | | | — | |
| **web** | ✗（前端只经 bridge 的 HTTP 面） | ✗ | ✗ | ✓ | ✓ | |

> 注：`contracts` 是**被依赖的数据叶**——`core / modules / generators / bridge / web` 五域均可只读依赖它（列全 ✓），**它自身零依赖**。⚠️ v2.2 初稿把 core 行这一格误标为 ✗，与 T1（`core/judge.py` 必须 import `contracts/answer_types.py`）直接冲突，v2.5 已修正。另：「generators→modules 横向边」为 P1 否决项，**显式焊死为 ✗**。

### 11.4.1 装载豁免（回应复核 B5 —— 依赖纪律与激活器的接缝）

**规则**（可机械执行，`test_dep_rules.py` 据此实现）：

| 允许 | 禁止 |
|---|---|
| `core` 的**静态** import：标准库 + `core.*` + `contracts.*` | `core` 静态 import `modules.*` / `bridge.*` / `generators.*` |
| **唯一豁免**：`core/registry.py` 内的**动态装载**（运行时按清单发现并载入 bundle） | 任何其它文件出现动态装载 |
| `modules/generators` 静态 import：标准库 + `core.*` + `contracts.*` | `modules` ↔ `modules`、`generators` ↔ `modules`、`modules → bridge`、`modules → web` |
| `bridge` 静态 import：标准库 + `core.*` + `contracts.*` | `bridge → modules`（模块靠 registry 装载，不靠 import） |

**`test_dep_rules.py` 的三项检查**：
1. **AST 扫描**：解析每个 `.py` 的顶层与函数内 `import`/`from ... import`，按上表比对（`load_bundles()` 的动态路径除外）。
2. **单点检查**：`grep -rn "importlib" core/ modules/ bridge/ generators/` 只允许命中 `core/registry.py`。
3. **清单对齐**：动态载入的路径必须逐个出自 `manifest.json` 声明（不允许硬编码模块名）。

> 这条豁免是**必要的**：激活器与依赖纪律天然打架（复核 B5 指出）。写死才有测试可写。

### 11.5 路由权威与权限门的落位（质检官 S2 定案）

- **HTTP 面唯一持有者 = `bridge/api.py`**，且**它就是进程入口**（`python3 -m bridge.api`）。对齐决策人 whale-moe 的 `bridge/control_api.py` 章（一台轻服务器 = 静态资源 + JSON API）。**原 v2.2 的 `core/server.py` 已从树中删除**——它会造成 `core→bridge` 违规边（ADR-010）。`core/registry.py` 仍是被 bridge 调用的装载器。
- **MANIFEST 不再声明 routes**（撤回 v2.1 §10.C#2 的「注册路由」表述），模块只声明回调 `rpc[]`（函数名清单）；bridge 统一以 **`/m/<module>/<rpc>`** 挂载；**bridge 自有端点恰好七个**：`/api/state`、`/api/judge`、`/api/daily`、**`/api/kp`**、**`/api/attempts`**、**`/api/question`**、**`/api/settings`**（v2.52/ADR-063 加后两个，均只给 browser 会话；⚠️ 原「固定四个」为笔误；§1 图中的 `/api/questions` 是**离线打包路径**，非运行时端点——已修正）。
- **引导端点 `/setup` 是唯一不过凭据门的入口**（v2.7 补，回应复核 B2；**v2.15 措辞对齐**：门里现在有两种凭据）：它就是「换取凭证」的入口，若也过门则永远拿不到 cookie（部署死锁）。它只受 §13.3 的独立限速，不参与统一过滤器；上一句的「恰好七个」专指 `/api/*` 自有端点，**不含 `/setup`**。
- **片 4（2026-12-17）分层的落位**：`bridge/api.py` 仍是**唯一的 HTTP 持有者与进程入口**，但内部拆成七件（见 §11.9 的 bridge 段）。三条实现层面的契约跟着分层搬家：① **429 → 401 → 400** 的次序由 `middleware.py` 的 `DrillGateMiddleware`（限速 → 鉴权 → 请求体上限）保证，旧实现是 `_dispatch` 里的三段 `if`；② **方法不对 → 404 `not_found`（不是 405）** 由 `api.py` 的 `StarletteHTTPException` 处理器折出来（Starlette 默认是 405 + `Allow`）；③ **这一面永远不出 422** —— 请求体不用 pydantic 模型（FastAPI 的校验在读体之后且返 422），由闸门缓冲成字节、路由自己 `json.loads`。中间件一律**纯 ASGI**（`@app.middleware("http")` / `BaseHTTPMiddleware` 会整块吞掉响应体 ⇒ 片 5 之后同一进程里的教练 SSE 流会被缓冲到结束才吐）。
- **安全后果（质检官警告的正解）**：全部 `/m/*` 与 `/api/*` 经 **bridge 单点凭据门 + rate-limit**（凭据 = 浏览器会话 cookie **或** 服务间 Bearer，二者互不可替代；**加鉴权路径不加端点**，见 ADR-015 决策 3）——test_api.py 现在可以写了（单一过滤器；**唯一例外见上一条**）。

### 11.6 文档卫生定案（S3 中三条 + 一行级全收）

| 项 | 定案 |
|---|---|
| §2 双真相源 | 已加 SUPERSEDED 横幅（见 §2 顶部） |
| 模块自测位置 | 定案（**2026-10-14 更正，采纳复核报告选项 A**）：**模块测试放顶层 `tests/test_<模块>_module.py`**。原定案「`modules/<name>/tests/`（同目录法）」**从未被执行** —— 实测 10 个 `modules/*/tests/*.py` 全是 **0 用例的空壳**（已删），真测试全部在顶层（`test_qbank_module.py` / `test_coach_module.py` / `test_feedback_module.py` / `test_daily_plan.py` / `test_picker.py` …）⇒ 纪律按**实况**改写；registry 仍跳过 `tests/` 与 `docs/`（防将来有人再建，是**防御**不是死代码） |
| events 执法挂点 | 定案：`contracts/events.py`（枚举）为唯一真值 + `events.md` 仅人话注解；事件改名走 `test_dep_rules.py` 红灯（拼错=导入点不存在=红） |
| 日期 | 统一纠正为 2026-09-17（v2/v2.1/v2.2） |
| 解释器矩阵 | **目标**：服务器 3.12.3（部署面）；**开发**：3.12.13 / 3.14.7（CI 面）。骨架要求所有测试在两栏解释器下双绿（质检官已在 3.12.13 首证，我方补 3.14.7 存量真值 = 30 断言） |
| 「个险 duration」 | 已改：「state / due 算术 / picker / migrate 四件套」 |
| whale-moe 双副本 | 实测**仅一副本**（`math-practice-survey/clones/whale-moe`，mtime 09-17 16:18，207 文件）；`_whale-moe-ref` 在本环境不存在（或为质检者自身环境的另名副本）——锚点以本路径为准，其它环境副本不作证据 |
| 30/1,320 断言精度 | 采纳质检官口径：「30 是 check() 调用点（自建断言器），聚合循环实跑 ≈1,320 组随机样本」——比「30 项断言」更精确，文档措辞升级 |

### 11.7 质检官「无法判断」三条的闭环记录

| 项 | 质检管状态 | 我方闭环 |
|---|---|---|
| 服务器 3.12.3 | 登不了机 | **SSH 实跑三连**：3.12.3 ✓ / tomllib ✓ / yaml 存在（但纪律不用） |
| 评审原文转录忠实度（含 10/10 复验表） | 不可读 | 原件在 `adaptive-practice-survey/评审对齐-执行清单v2.md`（§A 复验记录表）——按需开放读取权限即可 |
| 🧩 节「三重接线」细节 | 只核到标题 | 我方当时的阅读证据：README.md「开发：加一个小组件」节原文——「一个小组件就是一个文件…自动获得：语音工具（LLM 可调用）+ Web 面板卡片 + 桌宠联动」——内容级为真，非粉饰 |

### 11.8 对「暂缓立骨架」的响应

**同意暂缓，且与决策人「规划期不写代码」的指令同向。** P1/P2/P3 的三个答案（§11.1-11.3）已把目录形状的三个变数钉死；**§11.9 真值树**（＝§10.B + 本节五处修正的合并结果）可以作为**唯一真值树**被质检官依其承诺复跑全契约一致性。质检官内建「第二意见 agent」可选——建议待 v2.2 复核时若有分歧，再一并挂。


### 11.9 v2.5 真值树（唯一可执行目录树 —— 回应复核 B1）

> 背景：v2.2 只写了「§10.B + 五处修正」的**增量描述**，从未落成一张合并后的树，导致 T0 的验收标准不可执行。
> 本节即**合并后的唯一真值树**；§10.B（v2.1 树）与 §2（旧树）均自此降级为演进留档。

```text
math-drill/                        # 仓库根（落盘路径见 IMPLEMENTATION_BRIEF §0.6）
├── core/                          # 命脉，极薄；不含 HTTP（被 bridge 调用）
│   ├── registry.py                # 清单扫描与装载（★ 全仓唯一的动态装载点，豁免见 §11.4.1）
│   ├── store.py                   # blob 读写 + 版本仲裁（ADR-002）；**建表与 `schema_version` 迁移的唯一归属**（铁律 3：持久层在 core，模块不建表——v2.8 回应清单③）
│                                  #   业务表 = questions / kp / attempts / **agent_notes**（复盘，ADR-017，只读）
│                                  #           + **agent_difficulty**（agent 标注难度，ADR-018，append-only，取最新生效）
│   ├── judge.py                   # fail-closed 判定器（ADR-003 / JUDGE_CONTRACT）
│   ├── picker.py                  # ★ 每日选题算法（P2b，纯函数无 IO）：按天确定 · 跨章铺开 · 先新后旧 · 错题回炉
│                                  #   **为什么在 core**：依赖矩阵禁止 `bridge → modules`，而 `/api/daily` 的取数层必须直接选题；
│                                  #   `modules/picker/module.py` 只做再导出（将来开 rpc 时用它当门面）
│   └── exact/                     # ★ 第 5 命脉：精确算术（原型 drill/exact.py 迁入；T0.5 执行）
│       ├── __init__.py            # ★ 导出面：`from core.exact import det, rank, rref, ...`（P1 钦定的调用形式；v2.8 实测：无此文件该 import 报 ImportError）
│       ├── exact.py
│       └── README.md
├── bridge/                        # ★ 装配层（片 4 分七件；HTTP 面仍**只有它**持有）
│   ├── api.py                     # ★ 进程入口（python3 -m bridge.api）+ FastAPI 装配：HTTP 唯一持有者
│                                  #   （凭据门 + rate-limit + 挂载 /m/* 与**七个** /api/*；v2.15 措辞对齐、v2.20 更正"三个"这个陈旧计数）
│                                  #   ⚠️ 模块路由入参 = JSON body ⊕ 查询串（ADR-017 决策 6）
│                                  #   片 4 起只做装配：create_app / build / main + 异常处理器 + 中间件接线
│   ├── config.py                  # config/server.toml → Config（pydantic-settings，**只挂 TOML 源**；无 env/CLI 覆盖）
│   ├── auth.py                    # 身份判定单点：两条派生凭据（域分离）+ AuthContext + resolve_principal
│                                  #   ★ merge_cookie_headers()：合并**全部** Cookie 头（HTTP/2 拆行；契约 G9.1）
│   ├── middleware.py              # **纯 ASGI** 中间件（禁 BaseHTTPMiddleware：会吞教练的 SSE 流）：
│                                  #   RequestContextMiddleware（X-Request-ID 全响应 · 访问日志只记无 query 的路径 · HEAD 掐 body · 兜底 500）
│                                  #   DrillGateMiddleware（限速 → 鉴权 → 请求体上限：**这个次序就是契约**）
│                                  #   RateLimiter（limits 的 MemoryStorage + FixedWindowRateLimiter）+ json_response()
│   ├── static.py                  # StaticSite：路径合法性（dotfile / tests/** / 兄弟目录软链 403）+ MIME 表 + HTML no-cache
│   ├── service.py                 # 业务数据面（Bridge / UserScopedStore）：判定 · 做题聚合 · 题单（片 5 的进程内适配器打这里）
│   ├── drill_routes.py            # 研数路由（FastAPI APIRouter）：/setup · 七个 /api/* · /m/{rest} · 静态兜底（端点全同步 def）
│   ├── coach_adapter.py           # ★ 片 5：进程内适配器（唯一同时碰 core/bridge 与 coach 的桥；
│                                  #   `identity=agent` / `with_answer=False` **硬编码**，九个方法与 `MathDrillClient` 同构）
├── modules/                       # 一切功能：每处 = manifest.json + module.py + [page.html] + README.md + tests/
│   ├── practice/                  # [P1] 答题会话
│   ├── daily/                     # [P1] 每日任务单
│   ├── gamifier/                  # [P1] 游戏化（承接 game.js 配置）
│   ├── review/                    # [P2a] SM-2 + kp_state 迁移
│   ├── picker/                    # [P2b] 时间衰减选题（测试先行）
│   ├── report/                    # [P3] 周度薄弱报告
│   ├── feedback/                  # [P3, 已启用] 报错回流（ADR-022）：file 写一条 / list 看队列；旁表 question_reports，不动 questions
│   ├── coach/                     # [P1, 已启用] agent 复盘/评分写回（ADR-023）：note 写一条 / list 按人读回；落 agent_notes 旁表
│   ├── vault_export/              # [P3] 错题 → Obsidian vault
│   ├── explain_llm/               # [P5] 讲解通道（客户端直连，服务端零代理）
│   ├── classroom/                 # [P5] enabled=false（D3）
│   └── qbank/                     # [P1·ADR-017/018] 题库浏览（栏目/**题目类型**/题卡/详情）+ agent 定难度
│                                  #   rpc = list/detail/**set_difficulty**（唯一的写动作）；栏目页先按「章」出题目类型
│                                  #   （含零题的章 = 这个学科还有哪些类型的地图），点进去才是该类型的题。**不加端点**
├── generators/                    # 题源插件：每处 = manifest.json + 生成逻辑 + README.md + tests/
│   ├── linalg_det/                # [P1] 线代 Ch1 行列式（Phase 1 唯一题源，见 T6/M6）
│   ├── linalg_mat/ … linalg_quad/ # [P4] Ch2-Ch6 —— Phase 1 **不预建**这些目录（T0 只建已列出的 linalg_det / custom_json / textbook_import），P4 按需新增（v2.8 消解省略号歧义）
│   ├── custom_json/               # 外部题源（兼容基底 customQ 格式）
│   └── textbook_import/           # [远期]
├── contracts/                     # 跨域契约真值（数据叶，五域只读依赖；自身零依赖）
│   ├── answer_types.py            # answer_type 枚举（JUDGE_CONTRACT §2 的机器可读化）
│   ├── events.py                  # 事件名枚举（唯一真值）
│   ├── dep_matrix.toml            # 7×7 允许依赖矩阵 + 分域第三方白名单（test_dep_rules 读它执法；片 3 由 6×6 扩来）
│   ├── blob_merge.md              # blob 合并规则真值（ADR-002/007）
│   └── corpus_segment.md          # ② 切题段产物契约（字段清单 + 旁表 DDL 骨架；ADR-019）
├── config/
│   ├── modules.toml               # 启停表（tomllib 只读；全仓禁 YAML）
│   ├── server.toml                # ★ 运行时常量真值（§13.1：绑定/端口/cookie TTL/限速/data_dir/τ）
│   └── server.example.toml        # 对照样例（随仓提交；**不含任何凭据**）
├── web/                           # ⚠️ **双轨回滚保留目录**（ADR-038 起静态根是 `frontend/dist`，见 §13.2）
│                                  #   bridge **不再**服务这个目录；保留它 = 把 `static_root` 改回来就是 10 秒回滚
│                                  #   `node web/tests/run-all.js`（647 项）仍必须全绿；退役走独立 PR（不混在功能轮里）
│   ├── index.html                 # ★ 入口页（fork 的 index.html；T4 在此加同步状态、隐藏 classroom 入口）
│   ├── js/                        # fork 的 js（app.js/engine.js/…）+ ★ api.js（唯一新增接线：存储桥 + judge 客户端 + qbank 客户端）
│   │                              #   + ★ qbank.js（题库栏目/题卡/详情页；渲染借 app.js 的 MDShell，不许自己发 HTTP；ADR-017）
│   ├── assets/                    # style.css（正文排版）/ mobile.css / katex/（本地化的 KaTeX 与字体）/ 图标
│                                  #   ⚠️ 任何规则**不许**给 .katex 设 font-family（会压掉 KaTeX 字体栈，符号静默消失；ADR-033）
│   └── tests/                     # node 测试落点（D6；run-all.js 按 __dirname 扫描 test-*.js）
│                                  #   ⚠️ bridge 必须拒绝暴露 web/tests/** 与 dotfile
├── frontend/                      # ★ **现行前端与静态根**（Vite + React 19 + TS + Tailwind v4；**ADR-034**）
│                                  #   **ADR-038 起 `config/server.toml` 的 `static_root = "frontend/dist"`**：
│                                  #   静态根唯一（§13.2），`web/` 降级为回滚保留目录。
│                                  #   纪律：业务页面只进这里；`web/` 冻结（改它 = 造出第二个真值）。
│   ├── package.json               #   脚本：dev / build / **build:prod**（带 `VITE_COACH_ENABLED=1` + 产物自检，ADR-070）/ typecheck(tsc --noEmit) / test(vitest run)
│   ├── scripts/check-prod-dist.mjs #  ★ 生产产物自检：entry chunk 里的教练开关必须编译成 `return!0`、BYOK 文案必须在（拦住"忘加 VITE_COACH_ENABLED=1"的坏包）
│   ├── vite.config.ts             #   base:'./' · build.outDir:'dist' · proxy /api /m /setup → 127.0.0.1:8081
│                                  #   + **/coach-api → 127.0.0.1:8081**（同一后端端口，**无 rewrite**；ADR-061 单进程）
│   ├── dist/                      #   ★ **静态根**（`npm run build` 的产物；**.gitignore 忽略，可再生产**）
│   │                              #   ADR-038 起 `static_root` 指向这里；`index.html` 由 bridge 发 `Cache-Control: no-cache`
│   ├── index.html                 #   Vite 入口（**Hash 路由**：bridge 的 static_path() 不做 history fallback）
│   ├── tsconfig.json              #   strict: true（**单份**：src 与 vite.config.ts 同属一个 project，无 composite）
│   ├── vite-env.d.ts              #   `import.meta.env` 显式声明：`VITE_COACH_ENABLED?: string`（**严格 '1' 才算开**，ADR-057 取代 ADR-048 的 VITE_COACH_URL）
│   └── src/
│       ├── main.tsx               #   挂载点（QueryClientProvider + HashRouter）
│       ├── App.tsx                #   路由表 + 全局 Provider（BlobSyncProvider / **CoachProvider** / Toaster）；壳在 components/layout
│       │                          #   `#/coach` = React.lazy(`CoachPage`) 独立 chunk；开关关着时该路由落进 404（ADR-057）
│       ├── styles/
│       │   ├── tokens.css         #   ★ macOS 材质语板（ADR-036）：表面分层 / 文字透明度分级 / 5 层景深 / 系统无衬线（@theme → Tailwind v4）
│       │   └── index.css          #   全局基线 + 跨文件组件类 + prefers-reduced-motion；⚠️ 任何规则**不许**给 .katex 设 font-family（ADR-033 禁令继承）
│       ├── api/
│       │   ├── types.ts           #   逐字段对齐 bridge/api.py 与 modules/*（三态 correct / answerType）
│       │   └── client.ts          #   ★ 本仓 HTTP 出口之一（研数桥）+ stampSections；**另一处**是教练的 coach/transport.ts（ADR-057）
│       │                          #   两者都不许被绕过：`__tests__/fetch-surface.test.ts` 的白名单只认这两个文件
│       ├── lib/
│       │   ├── cn.ts              #   clsx + tailwind-merge 的唯一合并点（别再手写第二份）
│       │   ├── dates.ts           #   YYYY-MM-DD 原语（**本地时区**，与 web/js/app.js 同口径）
│       │   ├── sm2.ts             #   SM-2 调度器 TS 移植（与 web/js/sm2.js 逐字段兼容，双轨期共用同一份 cards）
│       │   ├── checkins.ts        #   checkinOk / calcStreak（连续天数两边必须是同一个数）
│       │   ├── device.ts          #   deviceOf（按视口宽分档，不看 UA）
│       │   ├── labels.ts          #   枚举 → 中文人话（题型 / 答案类型 / 难度 / 判决 / 复盘 kind / 三态结果）
│       │   ├── reviewQueue.ts     #   ★ SM-2 队列纯逻辑（ADR-037）：到期排序 / deck 卡与卡片库对齐 / 缺失即跳过
│       │   ├── hotkeyGuards.ts    #   快捷键该不该抢键的判据（Stage 4.5）：组合键 / 长按重复 / IME 组字 / 打开的浮层
│       │   └── coachLink.ts      #   ★ 教练**站内**深链（ADR-057 取代 ADR-048）：`isCoachEnabled()`（严格 '1'）+ `coachRoute(qid,action)`
│       │                          #   ⇒ `/coach?qid=…&action=…`（不含 `#`）；未开/题号非法 ⇒ null（详情页不渲染入口）；题号白名单单源在 coach/deepLink.ts
│       ├── state/
│       │   ├── blobSync.ts        #   ★ 增量同步引擎（ADR-035）：段白名单 + 严格单调 updated_at + 409 重放 + stale 可见
│       │   ├── sessionAnswers.ts  #   本次会话已判记录（**内存态**，不入 blob —— attempts 归 judge 独占，ADR-007）
│       │   ├── prefs.ts          #   ★ 本机偏好层（ADR-037）：DEFAULT ← blob.settings ← localStorage 三层合并（settings 是 server_authoritative，前端不写）
│       │   └── scratchpad.ts     #   ★ 草稿纸会话存储（ADR-038）：Map<qid, Stroke[]> + 撤销栈；不落盘 / 不进 blob / 零绘图依赖（故可在首屏引）
│       ├── pages/
│       │   ├── TodayPage.tsx      #   今日工作台（#/）：排头 + 元数据一行 + 题单来源提示条 + 分组列表
│       │   ├── DrillPage.tsx      #   专注刷题页（#/drill）：一屏一题 · 键盘流 · undecidable 不落账
│       │   ├── QbankPage.tsx      #   题库（#/qbank）：双栏 Split View + URL 即筛选真值 + 浏览不剧透（ADR-017）
│       │   ├── ReviewPage.tsx     #   错题与复习（#/review）：30 天概况 + 薄弱考点 + SM-2 单卡专注复习
│       │   ├── TreePage.tsx       #   知识树（#/tree）：19 章 / 68 考点，顺序即 /api/kp 顺序，考试范围过滤
│       │   ├── SettingsPage.tsx   #   设置（#/settings）：macOS 系统设置风格；偏好只写本机（一次 `PUT /api/state` 都不发）+ 「AI 教练模型」分组走 `/coach-api/settings/llm`（ADR-069，未开教练则整块不渲染）
│       │   ├── CoachPage.tsx      #   ★ 教练页（#/coach，ADR-057）：门面分发（无权/登录态失效/口令/错误）+ 顶栏布局；「没配模型 key」的 400 在错误条给「去设置模型密钥 →」（`#/settings`，ADR-069）（「会话」下拉 + 标题 + ＋新建｜**无常驻侧栏、无抽屉**）
│       │   │                      #   + 深链消费（`useSearchParams`，StrictMode 去重；**只预填不发送**）+ 粘滞审批条
│       │   └── PlaceholderPage.tsx#   仅剩 404 兜底（五个主页面已全部落地）
│       ├── components/
│       │   ├── ui/                 #   ★ macOS 基础原语（ADR-036/037）：全站共用这六个，别再各写一套
│       │   │   ├── Button.tsx      #   primary/secondary/ghost/danger × sm/md/lg；另导出 buttonClasses() 供 base-ui render 位置复用
│       │   │   ├── Surface.tsx     #   Inset Grouped 容器：group(14px) / sheet(18px) 两种浮起高度（**禁止卡片套娃**）
│       │   │   ├── SegmentedControl.tsx # 泛型凹槽分段器（aria-pressed，不是 radiogroup —— 它切的是输入模式）
│       │   │   ├── Badge.tsx       #   五档极淡胶囊（分类信息；判分结论归 .verdict-card）
│       │   │   ├── Select.tsx      #   macOS 弹出菜单（base-ui select）：键盘 / aria-activedescendant 由库负责，这里只管外观
│       │   │   ├── Switch.tsx      #   macOS 拨动开关（base-ui switch，38×22，开启态窗口绿 #34C759）
│       │   │   └── index.ts        #   桶导出（只有这六个）
│       │   ├── layout/
│       │   │   ├── AppShell.tsx   #   侧栏 216px 磨砂 / 内缩圆角选中块 / 移动底部 Tab（safe-area，6 项时「知识树」短名「考点」）/ #/drill 专注模式
│       │   │   │                  #   第 6 项「教练」受 `VITE_COACH_ENABLED` 控；待审批时导航出现 `coach-approval-dot`；`#/coach` 视口锁定（h-dvh，防双滚动条）
│       │   │   └── SyncPopover.tsx#   同步状态一行 + 诊断浮层（收掉 Stage 1 验证壳的诊断面）
│       │   ├── settings/           #   ★ 设置页的分组骨架 + **AI 教练模型**（BYOK，ADR-069）
│       │   │   ├── group.tsx       #   Group / Row / Divider（从 SettingsPage 抽出，本机偏好与模型凭据共用一套骨架）
│       │   │   └── LlmModelGroup.tsx # 「AI 教练模型」分组：GET/PUT/DELETE `/coach-api/settings/llm`；明文 key 不落地（保存后立刻清输入框）、供应商枚举只认服务端 `providers`
│       │   ├── qbank/
│       │   │   └── QuestionDetail.tsx # ★ 题库右栏与错题详情 Sheet **共用**的学术详情纸面（不接收 detail ⇒ 结构上不泄题）
│       │   │                      #   「请教练讲这题」= 站内 `<Link>`（`coachRoute()`，ADR-057；不再开新窗口）
│       │   ├── coach/              #   ★ 教练的 9 个组件（ADR-057）：macOS 轻材质版，业务能力对齐 agent-v2 的独立前端
│       │   │   ├── CoachMarkdown.tsx   # 单渲染器：流式 stable 段与落库正文共用 ReactMarkdown+remark-gfm/remark-math+rehype-katex（ADR-033：**不许**给 .katex 设 font-family）
│       │   │   ├── CoachToolCard.tsx   # 工具卡片五态（运行中/成功/失败/未确认/**已拒绝优先于 ok=false**）+ 喂回模型已截断标记
│       │   │   ├── CoachApprovalBar.tsx# 粘滞审批条：结构化人话预览（三个研数写工具）+ 原始 JSON 折叠；只有「拒绝」「批准本次」两个按钮
│       │   │   ├── CoachAssistantTurn.tsx # 一轮助手：思考块 / 工具卡片 / 正文 / 末步「本轮用量」；审批结论两来源（落库 + 流式 approvalOutcomes）
│       │   │   ├── CoachMessageList.tsx # 时间线：只在用户贴底时自动吸底；按整条时间线聚合每轮用量
│       │   │   ├── CoachTurnUsagePanel.tsx # 「本轮用量」内联面板（展开态组件本地 useState，不跨会话泄漏）
│       │   │   ├── CoachComposer.tsx   # 输入框：Enter 发送 / Shift+Enter 换行 / **IME 组字时不发**；prefill 只覆盖不发送
│       │   │   ├── CoachSessionMenu.tsx# ★ 顶栏「会话」下拉（段 6，取代 240px 常驻侧栏）：popover 里选中/行内重命名（Enter 存 Esc 取消）/删除（活跃会话 409 就地提示）；↑↓ 行间移动、Esc 收起、窄屏图标常显
│       │   │   └── CoachStatsPopover.tsx # 统计浮层（base-ui Popover，z-50 写在 Positioner）+ CoachContextMeter（context_window 未知则不渲染）
│       │   ├── drill/
│       │   │   ├── ChoiceInput.tsx#   选择题：点击预选 + Enter 提交（一步提交是误触机器）
│       │   │   ├── RationalInput.tsx #  有理数：实时 KaTeX **预览不改 raw_answer**
│       │   │   ├── VectorInput.tsx   #  向量：分量格 ↔ 纯文本（SegmentedControl 切换），序列化 `c1 c2 c3`
│       │   │   ├── MatrixInput.tsx   #  矩阵：格阵（SVG 圆弧括号）↔ 纯文本，序列化 `r1c1 r1c2; r2c1 r2c2`
│       │   │   ├── SelfReportInput.tsx # ★ 自评通道：**两个按钮，没有自由文本输入框**
│       │   │   ├── AnswerFeedback.tsx  # 圆角反馈卡（.verdict-card；结构上拿不到 accepted_forms）
│       │   │   ├── FeedbackDialog.tsx  # 报错回流（base-ui Dialog；KINDS 与 modules/feedback 同源）
│       │   │   ├── Scratchpad.tsx      # ★ 草稿纸（ADR-038）：perfect-freehand → SVG path；**React.lazy 独立 chunk**
│       │   │   └── SymbolBar.tsx       #   移动端符号条（- / , ; 空格）：插到**光标处** + 不抢焦点（**纯受控回调**，Stage 4.5）
│       │   └── math/
│       │       ├── katexFonts.ts  #   ★ 迁移 probeKatexFonts()：pending/ok/failed + 二维数组展平（ADR-033）
│       │       ├── autoLatex.ts   #   裸 LaTeX 自动包裹 + 安全分段解析器（防 XSS）+ previewText()（纯文本降级）
│       │       ├── stemSummary.ts #   ★ 题干摘要纯函数核（ADR-038）：**栈式结构扫描**（嵌套环境）→ 只对正文跑 autoLatex → 预算裁剪
│       │       ├── StemPreview.tsx#   列表题面摘要组件（行内 KaTeX；字体闸失败降级纯文本；两行截断）
│       │       └── MathText.tsx   #   KaTeX 渲染组件（字体闸失败 ⇒ 退回原文，绝不静默改数学）
│       ├── coach/                 #   ★ 教练纯逻辑核（ADR-057 迁入；零 DSH 样式、零 React 之外的依赖）
│       │   ├── transport.ts       #   ★ 教练的唯一 HTTP 出口：`COACH_API_PREFIX='/coach-api'` + `credentials:'same-origin'` + `redirect:'manual'`
│       │   │                      #   `CoachAuthError`（redirect/unauthorized/forbidden/login-page）与 200 非事件流 → 0 重试
│       │   ├── store.ts           #   状态容器（useSyncExternalStore）：history / draft / pendingApprovals / authFailure / notice
│       │   ├── runtime.ts         #   副作用编排：fetch / SSE / AbortController；`convergeAuthFailure` 与 `noteAuthFailure` 的唯一处
│       │   ├── projection.ts      #   纯函数投影：事件+消息 → 时间线（draft 合批的判据在 applyEventToDraft）
│       │   ├── turnUsage.ts       #   每轮用量聚合（collectTurnSteps / aggregateTurnSteps）
│       │   ├── stats.ts           #   会话统计（tokens / cache hit / TPS / TTFT）
│       │   ├── context.ts         #   上下文三段估算（system / tools / messages）
│       │   ├── cachePercent.ts    #   缓存命中率格式化（1 位精度档）
│       │   ├── usage.ts           #   单步用量口径（billedInputTokens / formatHitRate）
│       │   ├── deepLink.ts        #   ★ 站内深链解析（`COACH_QID_RE` 单源）+ 预填模板（**深链只预填，绝不自动发送**）
│       │   ├── format.ts          #   数字/时长格式化（缺失一律 —，不显示 0）
│       │   ├── types.ts           #   与 agent-v2 后端对齐的类型（Session / Message / AgentEvent）
│       │   ├── react-store.ts     #   独立站点遗留的 selector 绑定（核迁入时保留）
│       │   ├── useCoachStore.ts   #   Provider 注入版 `useSyncExternalStore` 绑定（getSnapshot 引用必须稳定）
│       │   ├── CoachProvider.tsx  #   ★ 顶层接线：gate 状态机（idle/checking/ready/login/forbidden/session-expired/error）
│       │   │                      #   **懒启动**（进 /coach 才首次请求）+ `useOptionalCoachStatus`（侧栏提示点）+ 卸载才 dispose
│       │   └── __tests__/         #   核迁入的 12 个单测 + CoachPage / CoachApprovalBar / CoachToolCard / CoachMarkdown / transport（见下）
│       ├── test/                  #   harness（Provider 三件套）/ fixtures（对齐真实响应形状）/ setup
│       └── __tests__/             #   Vitest **635** 项（39 文件，含 `src/coach/__tests__/`）：同步 / SM-2 / 结构化输入（含符号条光标）/ 摘要排版（含 5 条审计回归）/ 草稿纸（含内存加固）/ 五页护栏 / 教练深链（`frontend/src/__tests__/coachLink.test.tsx`，ADR-057 改为站内路由）；`autoLatex.test.ts`（45 条，ADR-043/044）· `settingsLlm.test.tsx`（11 条，设置页 BYOK 面板，ADR-069）
│                                  #   教练侧新增：`CoachPage.test.tsx`（门面/懒启动/深链去重/保活/提示条）、`CoachApprovalBar.test.tsx`、`CoachToolCard.test.tsx`、`CoachMarkdown.test.tsx`、`transport.test.ts`（SSE 0 重连）
├── coach/                          # ★ 教练域（ADR-061；片 3 合仓：原 `Agent project/v2/server/` 快照迁入）
│                                  #   **七域之一**：`coach → core/modules/generators/bridge` 在 `contracts/dep_matrix.toml` 里全 false
│                                  #   进程内与研数说话的唯一通道 = `bridge/coach_adapter.py`（桥在 bridge 侧）
│   ├── api.py                     # FastAPI 应用：HTTP/SSE 契约（create_app / AppState；sessions/runs/events/approvals/meta + /healthz）
│   ├── main.py                    # 教练**独立**进程入口（`python -m coach.main`，8770）；上线形态是单进程（见 bridge/api.py）
│   ├── auth.py                    # 身份闸：口令 Bearer / `v2_session` cookie / 反代 `Remote-User`（单人闸 + **多用户 `ProxyPolicy`**：V2_PROXY_USERS/V2_ADMIN_USERS/**V2_ADMIN_GROUPS**，ADR-064/066）
│   ├── run_context.py             # 这一轮的操作者 + 角色（contextvar：`run_as(user, admin=)` —— 多租户下工具按发起者读写）
│   ├── llm_keys.py                # 每用户自己的上游模型凭据（ADR-065）：0600 文件 + 哈希文件名，只回 key_hint
│   ├── models.py                  # 六张表（sessions/messages/runs/run_events/approvals/attempts）+ PRAGMA + 单活唯一索引
│   ├── migrations.py              # 教练库的显式版本 + 幂等 + 启动期 fail-closed 自检
│   ├── txn.py                     # write_txn：写事务边界（跨 await 不持事务）
│   ├── events.py                  # EventBus / EventLog / ActiveRunBuffer / replay_then_live（三态事件 + after=N 续播）
│   ├── loop.py                    # run_loop：托管 Run 的驱动（工具调用 → 审批 → 收尾）
│   ├── run_manager.py             # RunManager：创建 / 取消 / 收敛 / 审批
│   ├── transport.py               # 上游 SSE 传输（httpx 流式 + 三态语义）
│   ├── tools.py                   # ToolRegistry / default_registry（echo · slow）
│   ├── math_tools.py              # ★ 研数 8 个工具（MathDrillClient：HTTP 打 bridge 的 /api/* 与 /m/*，Bearer 凭据）
│   ├── probe_tools.py             # probe_write（审批闸门仪器，默认不注册）
│   ├── sympy_tool.py              # math_verify（SymPy 隔离子进程；教练第 9 个工具）
│   ├── sympy_worker.py            # 子进程侧（只 import 白名单模块）
│   ├── context_budget.py          # 上下文预算门控 + token 计数（tiktoken）+ pairing_violations
│   ├── model_info.py              # 模型元信息探测（上游 /models）
│   ├── logging_setup.py           # 结构化脱敏日志（configure_logging / RequestContextMiddleware）
│   ├── static_web.py              # 教练独立进程的静态托管（统一进程里用 bridge 自己的静态面）
│   ├── __init__.py
│   └── evals/                     # 离线评测（pydantic-evals；30 题 6 维度，`--mode deterministic` 30/30）
│       ├── runner.py              # 跑手（deterministic = 脚本化假上游 / live = 真模型）
│       ├── evaluators.py          # 确定性打分器（全布尔判据，零 LLM-as-a-judge）
│       ├── fake_math_drill.py     # 假研数（MockTransport；评测永不打真服务）
│       ├── cases.json             # 30 条**合成**用例（题号 eval_001..eval_030）
│       └── __init__.py
├── tests/                         # 跨域与内核测试（unittest；**25 个 .py** —— 全部列出，不留"8/19"这种账）
│   ├── test_exact.py              # 原型迁移后落此（T0.5）
│   ├── test_judge.py              # [T1] 10 例回归 + 6 例边界 + 性质测试
│   ├── test_store.py              # [T2] 存储内核（片 2 加固后 302 项里的主体：连接/并发/写事务/blob 路径/v9 五列/自检）
│   ├── test_api.py                # [T3] bridge 端点契约（**真 uvicorn 线程**起服；片 4 迁到 FastAPI 后仍是真端口 + 真 HTTP）
│   ├── test_dep_rules.py          # [T0] 依赖纪律 §11.4.1：7×7 矩阵 + 分域第三方白名单 + `.conn` 禁令（各带负例自证）
│   ├── test_registry.py           # [T3] MANIFEST 校验与装载（被测对象 `core/registry.py` 是 T3 产出；T0 建骨架，v2.9 改标——原标 [T0] 会造成"越界/空壳/红"三解）
│   ├── test_clean_stems.py        # 语料题面清洗器行为契约（DATA_PIPELINE §10；含"短条目不许吃掉长条目""`i<n` 不许被当 HTML 标签"两条反向断言）
│   ├── test_corpus_mechanics.py   # 语料机械化三步的字符串级回归（选项起点 / 答案字母 / balanced / structurally_complete / array_overflow / strip_title_fragments 的 span 合并），272 项
│   ├── test_picker.py             # [P2b 先写]
│   ├── test_coach_module.py       # 模块 rpc `note` / `list`（复盘写回，ADR-023）
│   ├── test_qbank_module.py       # 模块 rpc `list` / `detail` / `stem` / `set_difficulty`（ADR-017/018）
│   ├── test_feedback_module.py    # 模块 rpc `file` / `list`（报错回流，ADR-022）；含「`_user` 必须在入参合并之后写入」的源码锚点断言
│   ├── test_daily_plan.py         # agent 排的题单优先（ADR-027）+ `UserScopedStore` 的按人注入
│   ├── test_wrong_filter_behavior.py  # 「做过但从没做对过」的口径（含三态 pending 不算错）
│   ├── test_agent_creds.py        # 每人一把 agent 凭据（schema v6 / 重登轮换 / 桶键按凭据分）
│   ├── test_coach_adapter_user.py # 进程内适配器按 Run 的操作者切数据（ADR-064）+ 跨用户写只给管理员
│   ├── test_kp_parse.py           # 考点表解析（data-knowledge.js → kp 行）
│   ├── test_backup_check.py       # deploy/backup_check.sh 的验收口径
│   ├── test_gate_auth.py          # 闸门鉴权（限速先于鉴权 / 环回校验 / 403 次序）
│   ├── test_go_redirect.py        # deploy/dsh-math/go-redirect.py（一键入口，零鉴权但那页只有 token 链接）
│   ├── test_log_redaction.py      # ★ 访问日志**不得出现 query 串**（单元 + **端到端**：真服务 + 真日志流，token 一字不进）
│   ├── test_unified_server.py     # ★ 片 5 单进程集成：适配器与 HTTP 同构 · 答案隔离（遍历 registry 工具）· SSE 不吞流 · SIGTERM 优雅停机
│   ├── server_harness.py          # 测试夹具：在**线程**里起真 uvicorn（`port=0` + `LiveServer`），不是 `TestClient`（ASGI 直连会把线缆级契约顺手做对）
│   ├── contract_diff.py           # **黑盒契约对拍**（片 1 立，施工单 §2.5 的机器化）：自己起临时"仓影分身" + 随机端口 + 独立 data_dir/静态根，不碰工作区；单端口基线 / 双端口逐项对拍
│   └── contract_cases.py          # 上面那台的**用例表**（MUST = 现状基线必须逐字不变；NEW = 第 2.5 节明文要求、现状缺失的三项，只许装这三项）
├── scripts/                       # gen_bundles.py（打包 bundle）· db_init.py（**建表 + schema_version + 灌 bundle**，T7 部署前置）· backup_check.sh · refcheck.py（**文档自洽护栏，规格见 §14**） · bench_qbank_list.py（题库浏览读路径基准，同库对比改造前实现；ADR-068） · loadtest_baseline.py（**本地隔离压测基线**：题库读阶梯 / SQLite 写锁拐点 / 教练并发闸 / SymPy 闸，ADR-070；只打 127.0.0.1 临时端口） · prepush_check.sh（**推送前门禁**：暂存区快照 + 四类扫描 + 门禁组，ADR-060 / GIT_WORKFLOW §4） · mint_agent_cred.py（下发 **per-user** agent 凭据，ADR-021） · verify_and_import.sh（跑批收尾：核对条数 → 补齐缺口 → 灌库；规格见 DATA_PIPELINE §10/§9）
│                                  #   ★ 数据管线（ADR-019）：segment_corpus.py（② A 组基线·纯正则）· segment_ab.py（② A/B 实验台）
│                                  #     · segment_hybrid.py（② **生产**：机械锚点+模型语义+校验）· annotate_kp.py（④ 68 考点标注）
│                                  #     · normalize_candidates.py（题号归一 + qid 重建成阅读序 s0001…）· clean_stems.py（**题面/解析清洗**：页眉·水印·表格标签·`<eq>`·不平衡 `$`，规格见 DATA_PIPELINE §10）
│                                  #     · rate_practiceable.py（④.b 可练性判定 ⇒ verify=agent_rated，ADR-020）· import_candidates.py（灌库：questions + question_provenance 旁表）
│                                  #     · backfill_structure.py（**结构回填**：章/节/题型 ← middle_json 的 doc_title/paragraph_title，schema v9）· split_question_types.py（**题型分轨**：choice / proof）· recheck_practiceable.py（**确定性复核**：结构完整性规则 + 已知坏账修补）· clean_ocr_junk.py（**版面噪声清洗**：页码页眉 `□□□` / fox 页分隔句 / 题型尾 / `§` 段）· apply_practiceable_ratings.py（**模型判定落库**：只写 verify + agent_difficulty）· strip_nonquestion_blocks.py（**按块去非题目区**：header/footer/page_number + 下一节标题）· dedupe_duplicates.py（**块级去重**：gid 交集）· strip_title_fragments.py（**标题残片**：header/doc_title 的残片按接缝删，43 处） · normalize_array_specs.py（**array 列声明补齐**：`{cc}`→实际列数，`:` 也算简单 spec，ADR-049） · corpus_audit.py（**数据契约断言**：只读 12 条，FAIL 0，ADR-051 追加） · migrate_book.py（**一本书的 L2 流水线**：backup→backfill→strip→clean→title→dedupe→split，一条命令，ADR-052）
├── deploy/                        # math-drill.service / caddy.block / backup.timer + backup.service（timer 必须配对 oneshot）/ logrotate.d/math-drill（**必须 copytruncate**，见 §12.1 注①）
│   ├── authelia/                  # ★ 边缘鉴权（ADR-021）：服务器文件布局 / docker run 命令 / 开户改密 / 回滚（README 只有模板，密钥与用户文件永不入仓）
│   ├── sso/                        # ★ 换 IdP（ADR-067）：Casdoor（OIDC IdP，systemd）+ oauth2-proxy（forward_auth 桥）的拓扑/密钥落点/踩坑/回滚（deploy/sso/README.md）
│                                  #   + **casdoor 库的独立备份**（ADR-068，root-only）：casdoor-backup.sh / casdoor-backup.service / casdoor-backup.timer
│                                  #   + retire-authelia.sh（旧 IdP 退役**幂等**脚本：先归档再删，ADR-070；切流满 24h 后才许跑）
│   ├── tmpfiles.d/                # 日志与状态文件的权限位（§13.3⑤ 的脱敏配套）：math-drill.conf
│   └── dsh-math/                  # ★ 服务器上的「数学 DSH」实例：README（形态表 · 已知缺口更正 · 复验命令）+ dsh-math.service + setup.sh（幂等脚本）
├── docs/                          # ARCHITECTURE / DECISIONS / JUDGE_CONTRACT / BOUNDARY / CORPUS_PLAN / CORPUS_REPAIR_METHOD / DATA_PIPELINE / IMPLEMENTATION_BRIEF / MODULE_TEMPLATE / OPEN_SOURCE / GIT_WORKFLOW（**Git 四档制度 + 更新单 + 推送前门禁**，ADR-060）（11 篇，全）
│   └── screenshots/               # README 的三张 fixture 实例截图：`generators/` 固定 seed 产物 + 独立 data 目录；画面无真题原文 / 凭据 / IP / 真名
│       ├── 01-today.png           #   今日题单
│       ├── 02-qbank.png           #   题库（三维筛选）
│       └── 03-detail.png          #   题目详情（题面 + 作答与 Agent 复盘）
├── data/                          # 运行时数据（.gitignore：data/、*.db、*.db-wal）
├── references/                    # 调研/对拍留档（含版权样本）——**.gitignore 排除，不入版本控制**（与 data/ 同待遇，v2.8 消解与 H8「版权数据零入仓」的冲突；不进仓库即不进远端）
├── patches/                       # fork 上游补丁留痕（ADR-006 / §10.1；Phase 1 为空占位目录）
├── dsh/                           # ★ DSH 插件集宿主层（**ADR-015**；**2026-10-08 起只做数据面**，ADR-024 去掉了客户端半边）
│   ├── README.md                  #   目录定位、安装/凭据步骤、收敛后的形态、已知限制
│   ├── 参考-官方文档与生态.md      #   官方 Skill/文档 + 社区对标物 + 逐条对照（2026-09-20 调研，含素材哈希清单）
│   └── math-drill-plugin/         #   桥接插件（**只剩宿主半边**）：数据通路 + agent 工具（读进度/题单/复盘 · 写难度/复盘）
│       ├── package.json           #   `dsh.bundle.patch` 声明 ⇒ `dsh plugin add` 自动进 profile 的 bundles
│       ├── cordis.patch.yml       #   bundle 补丁：只 `insert` 一行（不放凭据值，只有路径/环境变量名）
│       ├── src/index.js           #   cordis 插件：name / inject(['tools']) / Config / apply（注册工具 + `/math` 命令）
│       ├── src/credential.js      #   服务间凭据读取（0600 校验；**永不打印**）
│       ├── src/math-drill-api.js  #   HTTP 客户端（读五个 + **写三个**：setDifficulty / writeNote / writePlan，白名单可枚举）
│       ├── src/summarize.js       #   纯函数核（无 harness 依赖 ⇒ 仓库内可直接测）
│       ├── src/tools.js           #   `defineTool` 接线层
│       ├── tools/link-dsh-deps.mjs #  把 `@deepseek-ai/*` 链到本机 DSH（`link:` 装的插件必须自带可解析依赖）
│       └── tests/                 #   node --test（当前 **23** 条：凭据纪律 / wire 行为 / 红线 / 接线；条数以实跑为准）
│                                  #   ⚠️ 客户端半边（状态条 / 小组件面板 / tsdown 构建链 / 平台模块表）**已整体删除**
│                                  #      —— 展示都在控制台里，插件重复一遍是多余的（ADR-024，2026-10-08）
│                                  #   ⚠️ 目录已创建（v2.16）；refcheck 的 TOP_DOMAINS 已补 `dsh`（v2.16，机械护栏就位）
│                                  #   2026-12-17 片 3：`TOP_DOMAINS` 再补 `coach`（与 dsh 同一条机械通道）
├── README.md  LICENSE  ATTRIBUTION  THIRD_PARTY_NOTICES.md  .gitignore
├── pyproject.toml                 # ★ 根依赖真值（片 3；七域的第三方白名单在同一份文件里被声明）
├── uv.lock                        # ★ 机器生成的锁（`uv sync --frozen` 的唯一输入；64 包，含 dev/eval extra）
```

**树的三条纪律**（施工时不得自行增删顶层域）：
1. 顶层域固定为 `core / bridge / modules / generators / contracts / config / web / **frontend** / **dsh** / **coach** / tests / scripts / deploy / docs / data / references / patches` + 若干仓库文件（v2.8 补 `data/`——它在树里但原清单漏列；**`dsh/` 由 ADR-015 新增**、**`frontend/` 由 ADR-034 新增**，这两次都走了 ADR 这条合法通道）。
2. 新增功能一律落在 `modules/`；新增题源一律落在 `generators/`；**不得新增顶层域**。⚠️ `frontend/` 是**既有 `web/` 的并行重建**（ADR-034），不是第二个"任意前端落点" —— 新页面请先确认它属于哪条轨（Stage 4 切流前，业务页面只进 `frontend/`，`web/` 冻结）。
3. `web/tests/` 是 node 测试的唯一落点（`run-all.js` 用 `__dirname` 扫描，搬迁必须整目录）。

**上游 pin（v2.7 补，回应复核 C-2）**：`web/` 的内容来自 fork **`111wukong/kaoyan-math-tutor`（MIT）@ `82c014479f712a88b43fc147ab92d824c0ccc784`（master, 2026-09-14）**。
T5 的「511 项全绿」基线即该 commit 的实测值（复核者本机复跑：工作区洁净、`node tests/run-all.js` → 511 项全通过）。
clone 后删 `.git`（上游以 `ATTRIBUTION` 声明，见 `IMPLEMENTATION_BRIEF §0.6`）；**上游漂移不自动跟随**——升级 commit 须更新 `ATTRIBUTION` 并重跑 T5。


---

## 12.（v2.5 追加）部署规格（回应复核 B6：T7 原先指向不存在的 §3.6）

> 目标主机：腾讯云轻量 `<your-server>`（Ubuntu 24.04 / 4C / 3.6G / 27G 可用 / Python 3.12.3 实测）
> 前提：该主机已有 Caddy(Docker) + CouchDB + dsh-web 在跑 —— **本项目的部署只允许「追加」，不得改动既有服务**

### 12.1 systemd 单元（`deploy/math-drill.service`）

| 字段 | 值 | 理由 |
|---|---|---|
| `User` / `Group` | `math-drill`（专用系统用户，非 root、非 reader） | 最小权限 |
| `WorkingDirectory` | `/opt/math-drill` | 与既有项目分离 |
| `ExecStart` | `/opt/math-drill/.venv/bin/python -m bridge.api`（**不是** `/usr/bin/python3`，v2.52 更正 —— 生产跑的是 `uv sync --frozen --no-dev` 装的那份 venv，解释器钉在 `/usr/bin/python3.12`） | ★ 入口 = bridge（ADR-010）。**不带绑定类参数**——绑定/端口只有 `config/server.toml` 一个真源（v2.8 回应复核阻塞1；原写 `--host 127.0.0.1 --port 8081` 与 §13.1 构成双源） |
| `Environment` | `PYTHONUNBUFFERED=1`、`MATH_DRILL_TOKEN_FILE=/etc/math-drill/token` | 日志实时；**token 路径必须在此注入**（缺失/空 → 拒启，见 §13.1/§13.3②）。数据目录**不用 env**——单源在 `config/server.toml` 的 `data_dir`（v2.7，回应 B3a/B3c） |
| `Restart` / `RestartSec` | `on-failure` / `5` | 对齐既有 `dsh-web.service` 习惯 |
| `NoNewPrivileges` | `true` | 对齐既有服务加固 |
| `PrivateTmp` | `true` | 同上 |
| `ProtectSystem` / `ReadWritePaths` | `strict` / `/var/lib/math-drill` | 只允许写数据目录 |
| `StateDirectory` | `math-drill` | systemd 自动创建 `/var/lib/math-drill`（属主与权限正确）并从 `ProtectSystem` 效果中豁免——**不要手工 `mkdir`**（v2.7 补，回应 B3d） |
| `StandardOutput`/`Error` | `append:/var/log/math-drill.log` | 单文件日志；**必须同时部署 logrotate 片段**（否则无限增长）。与 `ProtectSystem=strict` 不冲突，理由见注①。⚠️ 该片段**必须用 `copytruncate`**（或轮转后重启服务）：日志是 fd 继承写入，默认 `create` 式轮转会让进程继续写已改名的旧 inode，**新日志静默不增长**（v2.8 补，回应清单⑧） |

**强制**：只绑 `127.0.0.1:8081`，**绝不绑 `0.0.0.0`**（公网面只由 Caddy 提供）。

> **注①（v2.7，复核实测澄清——驳回复核 B3b）**：`append:` 指定的日志文件**由 PID 1（service manager）在单元命名空间之外打开**，因此 `ProtectSystem=strict` **不影响**它。依据 `man 5 systemd.exec` 原文："the target path is opened by the service manager before the executable is invoked … The resulting descriptor is then inherited … into the unit's own domain."
> 该结论成立的前提是**日志只经 stdout/stderr 走 fd 继承**；若将来应用自行 `open()` 写日志文件，才需要 `LogsDirectory=math-drill`（该设置会自动从 `ProtectSystem` 效果中豁免）或把路径加进 `ReadWritePaths=`。
> **注②**：`data_dir` 单源在 `config/server.toml`；systemd **不再**注入 `MATH_DRILL_DATA`（v2.6 的双源于 v2.7 消除）。

### 12.2 Caddy 站点块（`deploy/caddy.block`，**追加**到 `/root/obsidian-livesync/Caddyfile`）

> **2026-12-20（ADR-067）换 IdP 之后本节的样本块已整体更换**：Authelia（`:9091`，
> `/api/authz/forward-auth`）退役 → **oauth2-proxy（`:4180`，`/oauth2/auth`）+ Casdoor（`:8000`，systemd）**。
> 拓扑、密钥落点、踩过的坑、回滚 → **`deploy/sso/README.md`**；本节只留"站点块长什么样"。

**实测（2026-09-17，复核者登机只读核查）**：Caddy 是 **Docker 容器 `caddy-for-ols`**（compose 服务名 `caddy`，
镜像 `caddy-cloudflare:2.11.4`；宿主**没有** caddy systemd 单元，`systemctl is-active caddy` = inactive）；
Caddyfile 确在 `/root/obsidian-livesync/Caddyfile`（单文件 bind mount 进容器 → `/etc/caddy/Caddyfile`，ro）。
**16 个站点块**（5 个业务域名 + auth 域，各 443 + 8443）；每个业务块里 `/api/*`、`/m/*`、`/coach-api/*`
与兜底 `handle` 四个落点各自**无条件** `forward_auth`。

auth 域（`auth.zhu2006.xyz`）—— 换 IdP 后它归 Casdoor：

```caddy
auth.zhu2006.xyz {
	encode zstd gzip
	tls {
		dns cloudflare {env.CLOUDFLARE_API_TOKEN}
	}
	# /oauth2/* 归 oauth2-proxy（4180），其余归 Casdoor（8000，systemd casdoor.service）
	handle /oauth2/* {
		reverse_proxy 127.0.0.1:4180
	}
	# Casdoor 的高危 API 面在网关层封死（评审提的 CVE 面）
	handle /api/mcp*  { respond 404 }
	handle /api/saml* { respond 404 }
	handle /api/ldap* { respond 404 }
	handle /api/scim* { respond 404 }
	handle /static/* {
		header Cache-Control "public, max-age=31536000, immutable"
		reverse_proxy 127.0.0.1:8000
	}
	handle {
		reverse_proxy 127.0.0.1:8000
	}
}
```

业务域（`math.zhu2006.xyz`）—— 与 R1 的 block 相比只有三处变化（前缀 `route` + 头名）：

```caddy
math.zhu2006.xyz {
	encode zstd gzip
	tls {
		dns cloudflare {env.CLOUDFLARE_API_TOKEN}
	}
	@static path /assets/* /plugins/* /favicon.svg /manifest.webmanifest
	header @static Cache-Control "public, max-age=31536000, immutable"

	# ⚠️ `handle` 在 Caddy 的默认指令序里排在 `route` **之前** ⇒ forward_auth 必须与 handle
	#    写在**同一个 `route {}`** 里（写在顶层 route 会被后面的 handle 抢走 —— 实测：DSH 站
	#    302 到了自己的一键入口，鉴权整层没跑）。
	handle /coach-api/* {
		route {
			request_header -Remote-User
			request_header -Remote-Groups
			request_header -Remote-Email
			request_header -Remote-Name
			request_header -X-Auth-Request-User
			request_header -X-Auth-Request-Preferred-Username
			request_header -X-Auth-Request-Groups
			request_header -X-Auth-Request-Email
			forward_auth 127.0.0.1:4180 {
				uri /oauth2/auth
				copy_headers {
					X-Auth-Request-Preferred-Username>Remote-User
					X-Auth-Request-Groups>Remote-Groups
					X-Auth-Request-Email>Remote-Email
				}
			}
			reverse_proxy 127.0.0.1:8081 {
				flush_interval -1
			}
		}
	}
	handle /api/* { /* 同上，reverse_proxy 127.0.0.1:8081（无 flush_interval） */ }
	handle /m/*   { /* 同上 */ }
	handle {
		forward_auth 127.0.0.1:4180 {
			uri /oauth2/auth
			copy_headers {
				X-Auth-Request-Preferred-Username>Remote-User
				X-Auth-Request-Groups>Remote-Groups
				X-Auth-Request-Email>Remote-Email
			}
		}
		reverse_proxy 127.0.0.1:8081
	}
}
```

> **v2.78（2026-12-20，ADR-067/068）· 换 IdP 之后的硬纪律**（改任何一块之前先读）：
> ① **先剥客户端自带的 `Remote-*` 与 `X-Auth-Request-*`，再 `forward_auth`** —— 否则伪造头直通
>    （`request_header -X` 必须在 `forward_auth` 之前；每个 handle 都要写，不能只写一处）；
> ② **`forward_auth` 与 `handle` 同一个 `route`**（见上）；**`/coach-api/*` 不许挂 `@browser` 豁免** ——
>    一旦豁免，「伪造 Authorization + 伪造 Remote-User」就绕过 IdP；**API 路由保持 401 不跳转**
>    （`/api/*`、`/m/*`、`/coach-api/*` —— 302 会把 agent 打懵），页面路由才 302 到
>    `https://auth.zhu2006.xyz:8443/oauth2/start?rd={scheme}://{http.request.hostport}{uri}`
>    （**必须 `hostport`**：用 `host` 会把 8443 的 rd 写成 443 的地址，而 443 在移动蜂窝下被掐）；
> ③ **`flush_interval -1`** 是 SSE 的必要条件（少了它教练的流式输出会攒成一坨再吐）；
> ④ 4 个私有 DSH 站（`math-dsh` / `dsh` / `english-dsh` / `eng`，各 443+8443）**强制 `allowed_groups=admins`**
>    —— 否则任何新注册的 `members` 用户都能拿到含明文 launch token 的跳转页；
> ⑤ **不再** `strip_prefix` / `rewrite`：单进程（ADR-061）里 `bridge/api.py` 的 `CoachApiMount`
>    自己把 `/coach-api/<x>` 映射到 `/api/<x>`，Caddy 再改一次就是 `/api/api/...` 全线 404。
>
> **操作纪律**：① 改前 `cp Caddyfile Caddyfile.bak-<date>` 并记 `sha256sum`
> ② 只追加/只改目标块，不动 `obsidian.*` / `reader.*` ③ **先 validate 再 reload**：
> `docker exec caddy-for-ols caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile`
> ④ 只准 `caddy reload` 或 `docker restart caddy-for-ols`；**禁止** `docker compose up -d` / `restart`
> ⑤ 失败立刻回滚备份 ⑥ **单文件 bind mount 换 inode**：`sed -i` / `mv` 之后容器读的还是旧内容
> （必须就地重写那个 inode，或 `docker restart caddy-for-ols`）。
> **DNS（决策人手动）**：Cloudflare 加 `math.zhu2006.xyz` A 记录 → `<your-server>`，**DNS only（灰云）**。
>
> ⚠️ **v2.73（2026-12-16）· 仓内模板与线上会漂移**：`deploy/caddy.block` 曾一直留着 3 处 `@browser` 条件豁免，
> 而线上 2026-12-03 已全部改成无条件 `forward_auth`。教训：**一个域名有 N 个站点块**（443 + 8443），
> 改鉴权按块改、按块验；每次动鉴权都要顺手核对 `deploy/caddy.block` 与线上真身。

### 12.3 备份与自检（`deploy/backup.timer` → `deploy/backup.service` → `scripts/backup_check.sh`）

> 注（v2.10 实测补）：systemd 的 timer **必须**有配对的 service 单元，故 deploy/ 下是 4 个文件
> （timer 只是触发器）。本地已实测：生成 → `integrity_check` ok → 轮转保留 N 份 → 用备份恢复可查。
> `/var/backups/math-drill/` 需可写（`backup.service` 的 `ReadWritePaths`），数据目录只读即可。

| 项 | 规格 |
|---|---|
| 频率 | 每日一次（避开整点） |
| 动作 | **在线备份到 `/var/backups/math-drill/` + `PRAGMA integrity_check`**（实现用 Python stdlib `sqlite3.Connection.backup()`——见下方 v2.11 实测注，**目标机没有 `sqlite3` 命令行**） |
| 保留 | 最近 7 份（轮转） |
| 失败处理 | 退出码非 0 写日志（**不做告警推送**——决策人明确不要推送类功能） |

> **v2.11 部署实测补两条（都是"照文档做会撞上"的坑）**：
> ① **目标机没有 `sqlite3` CLI**（2026-09-17 实测 `command not found`）——故 `backup_check.sh` 改用
>   Python 标准库的 `Connection.backup()`（就是 SQLite 官方在线备份 API，不是自造）；好处是不用往服务器装任何包。
> ② **`ReadWritePaths=` 指向的路径必须已存在**，否则 systemd 的 mount 命名空间直接失败
>   （实测报错 `Failed to set up mount namespacing: /var/backups/math-drill: No such file or directory`，`status=226/NAMESPACE`）。
>   故：`backup.service` 里该路径写成 **`-/var/backups/math-drill`**（不存在时不致命），
>   且部署时先 `install -d -m 750 -o math-drill -g math-drill /var/backups/math-drill`。

### 12.4 部署验收（T7 的执行标准）

```
① systemctl status math-drill → active (running)（若此处就失败：先查 §12.1 注②与 `MATH_DRILL_TOKEN_FILE` 是否注入）
② curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:8081/api/state → 401（**无任何凭据**被拒，证凭据门生效；v2.15 补第二种凭据后，这条断言的值没变）
③ `/setup` 连续 4 次错误 token → 429（独立限速生效；语义见 §13.1 尾注）
④ 经 `/setup?t=<token>` 拿到 cookie 后访问 → 200；手机浏览器打开 https://math.zhu2006.xyz → 做题 2 道
⑤ 服务端：attempts 出现 2 行；systemctl restart → 数据仍在**且 cookie 仍有效**（派生式会话，重启不掉登录）
⑥ 静态暴露面正确：`/tests/run-all.js` 与任一 dotfile → 均 403
⑦ DNS：`dig +short math.zhu2006.xyz` → `<your-server>`（A 记录由决策人手动添加）
⑧ **Caddy 改动可证伪**：`git diff` 显示 Caddyfile 为**纯追加**（0 删行、0 改行）——只多出一个站点块
⑨ **既有服务未受影响**：`https://obsidian.<域名>/_up` 与 `https://reader.<域名>/` 各一次 `curl -s -o /dev/null -w '%{http_code}'` → 均 200（**必须走 https 公网面，不许只打本地端口或 http**）
⑩ 回滚可证：改前记录的 Caddyfile `sha256sum` 与备份文件一致（未回滚时以 ⑧ 的 diff 作为"只追加"证据）
⑪ 备份链路：`systemctl list-timers` 对照（既有 timer 未变）+ 手动触发一次 `backup_check.sh` → 退出码 0 且 `/var/backups/math-drill/` 出现新文件
⑪b 日志轮转生效：`logrotate -d /etc/logrotate.d/math-drill` 干跑无错，且片段含 **`copytruncate`**；轮转一次后新日志仍在增长（`ls -l` 前后对比，v2.8 补清单⑧）
⑫ 证据留档：上述全部命令输出
```


---

## 13.（v2.6 追加）配置与凭据落点（回应复核第二轮「新缺口 1/2」）

> 背景：v1 树里的 `server/config.py` 随树废弃后无人接替，导致「τ 默认 10 天(config)」悬空；
> 且 token 的**签发与存放全仓无定义**，而 H7 禁止入仓、T3 与 §12.4② 又都要求 token 门生效——
> 执行方到 T3 只能自行发明，属设计层决定，故在此定案。

### 13.1 常量与凭据的分家

| 类别 | 落点 | 是否入仓 | 说明 |
|---|---|---|---|
| **运行时常量**（绑定地址/端口、cookie 名与 TTL、限速参数、数据目录、τ） | **`config/server.toml`** | ✅ **随仓库提交**（非机密） | 由 `bridge/api.py` 启动时读取（tomllib）；另备 `config/server.example.toml` 供对照。**绑定类参数无 CLI / env 覆盖**（单源：`bind_host` / `port` / `data_dir` 一律以 toml 为准；systemd 单元不带参数，见 §12.1） |
| **访问 token** | **`/etc/math-drill/token`**（`chmod 600`，属主 `math-drill`） | ⛔ **绝不入仓**（H7） | 路径经 systemd `Environment=MATH_DRILL_TOKEN_FILE=...` 注入；**文件缺失或为空 → 进程拒绝启动**（不设默认 token） |
| **LLM key** | 客户端 localStorage（用户自持）；**教练侧**的上游 key = `V2_API_KEY`，落 `/etc/math-drill/coach.env`（600，由 systemd `EnvironmentFile` 注入） | ⛔ 绝不入仓 | 研数侧服务端不代理、不存储（`explain_llm` 红线）；教练侧只在进程内作上游鉴权头，**不打印、不进日志**（`V2_*` 契约与独立进程时代一字未改） |
| **教练库** | **`<data_dir>/coach.db`**（与 `math-drill.db` **两个文件**） | ⛔ 绝不入仓（`*.db` 在 .gitignore） | 两域各有自己的迁移账本（`PRAGMA user_version` vs `schema_version`）与并发假设 ⇒ 不共表、不共版本号（ADR-061） |
| **教练的身份闸** | **多用户**：`V2_PROXY_USERS=*`（或白名单）+ `V2_ADMIN_GROUPS=admins`（按组，ADR-066；旧的 `V2_ADMIN_USERS` 按人仍成立、互斥拒启） + `V2_ALLOWED_ORIGINS=https://<域名>`；旧的单人闸 `V2_REQUIRE_PROXY_USER=<名>` 仍成立（与 `V2_PROXY_USERS` 同时设 ⇒ 拒启） | ✅ 键值**非机密**（用户名/域名），随 systemd 单元入仓 | 只认 Authelia 注入的 `Remote-User`；与 `V2_ACCESS_TOKEN` **启动期互斥**；不配就退回"本机零配置"（只剩 Caddy 一道门）——所以生产**必须**配（ADR-057/061/064）。**多用户**：`V2_PROXY_USERS=*` 放行任意已认证用户、管理员按 `Remote-Groups` 里的组（`V2_ADMIN_GROUPS=admins`）定；教练所有查询按 `user_id` 作用域（ADR-064） |

`config/server.toml` 字段（契约，实现按此读）：

```toml
[server]
bind_host = "127.0.0.1"          # 绝不改 0.0.0.0
port = 8081
static_root = "frontend/dist"    # §13.2（ADR-038 起；回滚 = 改回 "web"）
data_dir = "/var/lib/math-drill"  # 部署态；开发态就改本文件这一行（**无 env / CLI 覆盖**，见 §13.1 单源口径——v2.9 消歧）

[auth]
cookie_name = "md_session"
cookie_ttl_days = 365
token_file_env = "MATH_DRILL_TOKEN_FILE"

[ratelimit]
api_per_minute = 60          # /api/* 与 /m/*：每**桶**每分钟允许次数；桶键见下方语义注①（整数）
setup_max_failures = 3       # /setup：窗口内允许的**失败**次数（整数，不用 "3/hour" 这类字符串）
setup_window_seconds = 3600  # 固定窗口长度

[picker]
tau_days = 10                     # ⚠️ 预留：选题器当前**未使用**（死参数，缺陷-23）；接上前不要当真
```

> **限速语义（v2.7 补 / v2.8 按端点分域，回应复核 C-1 与清单⑥；v2.14 改计数键 / v2.15 落地 / v2.17 上生产）**：① 计数键 = **按身份分桶**（v2.14 定，v2.15 落地）：**边缘身份（反代 `Remote-User`）→ 用户哈希桶**（`user:<sha256[:16]>`，v2.52 起 —— 部署态来源 IP 恒为回环，按 IP 就是全站一个桶，一个人刷满会把所有人挡在 429）；**浏览器会话 cookie（单用户 / 开发态）与未鉴权请求 → 来源 IP**；**服务间凭据（Bearer）→ 凭据哈希桶**（`agent:<sha256[:16]>`，桶表内不存凭据原文）。**教练面 `/coach-api/*` 同进程 mount、另计一档**（桶键加 `coach:` 前缀，与研数面额度分开；它只吃限速，凭据仍归教练自己的鉴权）。N=1 单用户，不做全局计数。⚠️ **落地状态（v2.17 更新：已上生产并实测）**：**仓库与生产机都已生效** —— `bridge/api.py` 有 `identity()` / `bucket_key()` / `bearer_of()` / `agent_value()`，`hit_api` 形参已由 `ip` 改 `bucket`，唯一调用点 `:321` 改传 `bucket_key(self)`，`/setup` 三个调用点**仍按 IP**（鉴权前的引导入口）；验收 12 条在 `tests/test_api.py` 全绿，另在**生产机**上实测七项：匿名 `/api/state` 401、正确 Bearer 200 **且响应不含 `Set-Cookie`**、cookie 值当 Bearer 401、Bearer 值当 cookie 401、真 cookie 200 且仍带 `Set-Cookie`（滑动续期未受影响）、`/api/daily` 匿名 401 / Bearer 200；静态面与公网入口（`https://math.zhu2006.xyz/` → 200、`/tests/run-all.js` → 403）**零影响**。⚠️ **v2.14 登记的实测依据（仍成立）**：部署态下 bridge 只监听 `127.0.0.1`、其后是 Caddy 反代且实现**未读** `X-Forwarded-For` ⇒ `client_address` 恒为回环地址，**原先的"来源 IP"档实际退化为单一全局桶**（实测 `/var/log/math-drill.log` 全文请求行来源均为 `127.0.0.1`）——这是"分桶维度必须换"的实证，不只是优化。② 窗口 = 固定窗口 ③ **`/setup` 只计失败**——成功即清零，故窗口内第 4 次即使携带正确 token 也不会被拒（否则 NAT 邻居连坐、合法用户被自己锁死）④ 而 **`/api/*` 与 `/m/*` 的 `api_per_minute` 计的是全部请求**（不论成败）——这不是互斥而是分域：前者防爆破、后者防滥用 ⑤ 命中 429 后窗口内不再放行 ⑥ 进程重启清零（N=1 可接受，且不会造成锁死）⑦ 参数统一为整数 + 秒。

### 13.2 静态根与暴露面

> **ADR-038 起静态根是 `frontend/dist`**（`config/server.toml` 的 `static_root`）。
> `web/` **完整保留**、但不再是静态根：保留它只为"一行配置 10 秒回滚"，
> `web/tests/run-all.js`（647 项）仍必须全绿。静态根**永远只有一处真值**，
> "顺手先切过去看看"这类操作一律算违规（回滚手段是改配置，不是并行写两套页面）。

| 路径 | 归属 | 规则 |
|---|---|---|
| `frontend/dist/` | **静态根**（唯一，ADR-038） | bridge 只从此目录提供静态文件；产物由 `npm run build` 再生产，`.gitignore` 忽略 |
| `frontend/dist/index.html` | 入口页 | `GET /` → 该文件；**`Cache-Control: no-cache`**（发版后旧 HTML 会去拉已删除的旧 chunk ⇒ 白屏） |
| `frontend/dist/assets/**` | 前端资源（文件名带内容哈希） | 直接映射（`/assets/...`）；生产 Caddy 打 `immutable` 长缓存，靠哈希兜住 |
| `web/` | **双轨回滚保留**（不是静态根） | bridge 不服务它；回滚 = `static_root` 改回 `"web"` + 重启。退役走独立 PR（观察期后另开） |
| `tests/**`（任何静态根下）| node 测试 | ⛔ **禁止对外暴露**（403）；同时对任何 dotfile 一律 403（规则按 URL 前缀判定，与静态根无关） |
| `/api/state`、`/api/judge`、`/api/daily`、`/api/kp`、`/api/attempts`、`/api/question`、`/api/settings` | bridge 自有端点（七个；只读两个见 ADR-016；`/api/question` 与 `/api/settings` 只给浏览器会话，见 ADR-063） | 经**凭据门**（浏览器 cookie **或** 服务间 Bearer）+ 限速（桶键按身份，见 §13.1 注①） |
| `/m/<module>/<rpc>` | 模块 RPC（bridge 统一挂载） | 同上，无例外面 |
| `/setup` | 一次性凭据入口 | ⚠️ **不过 token 门**（唯一例外——它就是换取凭证的入口）；见 §13.3，**独立限速** |

### 13.3 Token 的签发、下发与轮换（T3/T7 的执行依据）

```
① 生成（部署时，一次）：openssl rand -hex 32 > /etc/math-drill/token
                          chown math-drill:math-drill /etc/math-drill/token && chmod 600 该文件
② 启动：systemd 注入 MATH_DRILL_TOKEN_FILE=/etc/math-drill/token → bridge 读取；缺失/空 → 拒绝启动
③ 下发（客户端，一次）：浏览器打开 https://math.zhu2006.xyz/setup?t=<token>
                        → 服务端 hmac.compare_digest 常数时间比对 token
                        → 成功则 Set-Cookie: md_session=<派生会话值>; HttpOnly; Secure; SameSite=Strict; Max-Age=365d
                          【派生会话值 = HMAC-SHA256(key=token, msg="md-session-v1")；其后每个请求由服务端重算并 compare_digest 校验】
                        → 302 跳转 /  ；失败仅返回 401（不回显任何信息）
④ 轮换：重新 ①，然后各设备重走 ③（token 变 ⇒ 派生值变 ⇒ **旧 cookie 自动失效**）
⑤ 纪律：token 只出现在 ① 的本地命令与 ③ 的浏览器地址栏（一次性）；**不得写入任何文件、日志、git**
        服务端日志对 `/setup` 只记「成功/失败 + 来源 IP」，**不记 token 值**  ← ⚠️ v2.14 实测：此承诺现实现未做到，见下注
```

> ⚠️ **v2.14 实测更正（既存缺陷，如实登记，不在本次修）**：
> ① **请求行整条进了日志（含 query 串）** —— `bridge/api.py:251-252` 把 `log_message(fmt, *args)` 的 `fmt % args` 原样写 stderr，而 `BaseHTTPRequestHandler` 传进来的 args 里含 `self.path`；`deploy/math-drill.service:41-42` 又把 stderr `append:` 到 `/var/log/math-drill.log`。实测 `grep -c "GET /setup?t=" /var/log/math-drill.log` = **10** ⇒ **主 token 已明文落盘 10 次**，上句「不记 token 值」被现有实现打破。
> ② **文件权限 0644**（实测 `stat`：`644 math-drill:math-drill 14354`）—— service 未设 ，重建后仍是默认位。
> ③ **`来源 IP` 这一半在部署态没有信息量**：实测全文 290 行请求行来源**均为 `127.0.0.1`**（Caddy 反代在后、实现未读 `X-Forwarded-For`）。
> ④ ⚠️ **同一实测在 `/setup` 上是反向后果（v2.14 追加，回应 Bearer 规格第三轮评审 N2）**：`/setup` 的失败计数也走 `client_address[0]`（`:297`/`:302`/`:306`），判据是 `fails >= setup_max_failures`（`bridge/api.py:123`，现值 3 / 3600s）⇒ **部署态这个键也是同一个回环地址 ⇒ 任何人 3 次带错 `?t=` 的请求，就把 `/setup` 对所有人锁一小时（含运营者自己）**；窗口内除重启服务**无法自救**（正确 token 也被 429 挡在门外 —— §13.1 注③ 的「成功即清零」要先过门才谈得上清零）。
> **此处"键不改"**（鉴权前的引导入口**必须**按 IP 防爆破），但**必须登记**：运营者须知「3 次错就等一小时，或重启服务」。候选修法（**未定案，须走 ADR**）：bridge 只监听回环 ⇒ 可安全采信 Caddy 注入的 `X-Forwarded-For` 首项作为键；或把 429 从静默改为带 `Retry-After`。
> **处置（待办，与 Bearer 施工同批或独立立项）**：请求行**不记 query**（直接消灭 ①）＋ 权限收紧到 **0640** 并显式设  ③ 轮转产物权限同步核对。**在此之前，本行按"已知未修"读**，不得当作已实现的保证。

> **为什么是派生值而不是随机会话值（v2.7 定案，回应复核 B4）**：随机值要么存内存（重启即掉，且**轮换 token 不会使任何已发 cookie 失效**——④ 的安全性质不成立），要么落库（§3 无 sessions 表，新增表需走 ADR，与 ADR-007/铁律 3 的单源边界摩擦）。派生方案**零存储**：无表、无文件、重启不掉登录、轮换自动失效、可测（`hmac.compare_digest` 恒定时间）。N=1 单用户不需要按设备独立撤销；将来若要，再引入设备注册并写 ADR。

> **滑动续期（v2.12 补，回应决策人「不要老让我重新认证」）**：已鉴权的请求会**顺带重发一次 cookie**
> （`Max-Age` 从当下重新起算）。原因：浏览器对 cookie 寿命有硬顶（Chrome ≤ 400 天），
> 单方面调大 `cookie_ttl_days` 没用；而 token 本身**永不过期**（它就是个静态文件）。
> 两者合起来的实际效果 = **只要偶尔用一次，登录永不掉**；就算换了设备/清了 cookie，
> 把 `/setup?t=<token>` 存成书签点一下即可恢复——所以那条 URL 值得当"永久钥匙"收藏。

**验收（T3 可测）**：无 cookie 访问 `/api/state` → 401；`/setup` 连续 4 次失败 → 429；
带 cookie 访问 → 200；`GET /tests/run-all.js` → 403（静态暴露面正确）。

> **静态面是否过凭据门（v2.8 写死，回应清单⑤）**：**不过门**。静态面（`/`、`/js/*`、`/assets/*`、`web/index.html`）**匿名可读**——因为验收预期的是 **403**（路径规则）而不是 401（鉴权失败）；若静态面也过门，`/tests/run-all.js` 就该返回 401，验收条自相矛盾。次序定死：**先路径合法性（越权路径 → 403），后鉴权（`/api/*`、`/m/*` 无凭据 → 401）**。数据 API 与模块 RPC 一律要凭据 —— **v2.15 更正**：凭据有**两种**（浏览器会话 cookie / 服务间 Bearer），故原写「一律要 cookie」在 ADR-015 之后**不完整**；两者**互不可替代**，`/setup` 仍是唯一不过门的路由。
>
> **T3 测试如何注入凭据（v2.8 补，回应清单⑦）**：H7 禁止把 token 写进夹具，而「缺失/空 → 拒启」又要求 T3 实测失败路径。唯一合规解——测试在临时目录生成一次性 token 文件，用 monkeypatch 把 `MATH_DRILL_TOKEN_FILE` 指向它（夹具里只出现路径与桩值，不出现真实 token）。必须覆盖三条：**环境变量缺失 → 拒启；文件为空 → 拒启；token 不匹配 → 401**。

### 13.4 与其它约束的关系

- **H7 不变**：凭据零入仓——本节把「零入仓」落成**可执行的存放路径 + 注入方式**，而非仅禁令。
- **H1 不变**：读 TOML 用 stdlib `tomllib`（3.11+），dev 机 3.12.13/3.14.7 与服务器 3.12.3 均已实测可用。
- **fail-closed 一致**：token 缺失拒绝启动、`/setup` 失败不回显、静态目录越权一律 403——三处都是「无法证明合法即拒绝」。

---

## 14.（v2.9 追加）文档自洽护栏：`scripts/refcheck.py`（立项规格）

> 触发：四轮复核下来抓到的问题**没有一条是设计错**，全部是「改了 A 没回扫 B」——v2.6 两次、v2.7 两次、v2.8 两次，v2.9 这次是账本本身的数目自相矛盾。这类核对不该靠人眼，它是机械活。

### 14.1 五类检查（缺一即不算完成）

> ⚠️ **本表标题与行数（v2.9 立项时写「三类」）已于 2026-10-14 更正为五类**：C2b（端点集合，v2.28 前加）与 C4（部署件入树，v2.36 加）是后来加的，加检查时**没回写本表** —— 这正是本节要防的「改了 A 没回扫 B」发生在护栏自己身上（复核报告 缺陷-30）。

| 类 | 检查内容 | 抓什么 | 已知命中 |
|---|---|---|---|
| **C1 树 ↔ 契约双向映射** | **路径 token 的语法（v2.10 定死）**：反引号包裹 **且** 满足其一 —— (a) 以已知顶层域开头（`core/ bridge/ modules/ generators/ contracts/ config/ web/ frontend/ dsh/ tests/ scripts/ deploy/ docs/ data/ references/ patches/`，见 §11.9 纪律 1）(b) 仓库根文件（`README.md` / `LICENSE` / `ATTRIBUTION` / `THIRD_PARTY_NOTICES.md` / `.gitignore`）。每命中一条 ⇒ 必须在 §11.9 树里出现；反向：树里每个条目至少被引用一次 | 悬空引用 / 树外文件 | v2.6 `config/server.toml`；v2.8 `patches/`、`tests/test_registry.py`；v2.47 `frontend/`（加 TOP_DOMAINS 时同批补的） |
| **C2 同值多定义** | **单源清单**（`bind_host` / `port` / `data_dir` / token 路径 / `cookie_name` / `cookie_ttl_days` / 限速参数 / 表名 / `schema_version` / 上游 pin sha / `/api/*` 端点集合 = **11 组**；⚠️ `tau_days` 2026-10-14 移出（**死参数**，见缺陷-23））的**合法定义域只有 3 处**：① §13.1 的表 ② §11.9 树的注释 ③ `config/server.toml` / `server.example.toml` 样本。域外出现 → 红；域内两处**数值不一致** → 红；toml 样本行必须带可正则标记 `# 单源：<key>`（把"优先级声明"变成能 grep 到的短语）。⚠️ **机械校验覆盖面（v2.28 如实标注）**：`scripts/refcheck.py` 的 `SINGLE_SOURCE_KEYS` 覆盖 **7 组**（`bind_host` / `port` / `data_dir` / `cookie_name` / `cookie_ttl_days` / 限速参数）；**另 3 组目前无机械校验**（**token 路径** / 表名 / `schema_version`）—— 这 3 组全靠人工与 ADR 纪律。⚠️ 原写「另 5 组」里，**上游 pin sha 由 C3 查**（本表 C3 行④）、**`/api/*` 端点集合由 C2b 查**（`ENDPOINT_SET_EXPECTED`）—— 那两条不是「无校验」，是「校验在别的类里」（复核报告 缺陷-30） | 双真源 | v2.6 `data_dir`；v2.8 端口；**v2.28 清单补 `tau_days`（11 → 12 组）并如实标注 5 组无校验**（原表声明与实现不符：`tau_days` 在 `SINGLE_SOURCE_KEYS` 里却不在本表） |
| **C3 文档自陈数字** | **声明式清单（v2.10 定死真值来源）**：① 「共 N 行」→ `wc -l docs/*.md` 合计 ② 「N 条清单 / N 项」→ 同批次 ADR 编号项计数（`DECISIONS.md` 对应小节）③ 测试基线 `511` → 在 fork 里实跑 `node web/tests/run-all.js` ④ 上游 pin sha → 在 fork 里 `git rev-parse HEAD` ⑤ 验收项数（§12.4 的 ①..⑫/⑪b）→ 逐条计数。任一不符 → 红 | 账本漂移 | v2.8「6 清单 vs 13 清单」；行数自陈 1724 vs 1744 |
| **C2b 端点集合与计数短语** | `ENDPOINT_SET_EXPECTED`（`/api/attempts` `/api/daily` `/api/judge` `/api/kp` `/api/question` `/api/settings` `/api/state` 七个）与文档里「恰好七个」类**计数短语**必须一致；绿的输出必须自报这一类（漏报 == 该类「不存在」） | 端点集合漂移（加/删端点却漏改活载体） | v2.28 加；⚠️ v2.29 实测**漏抓**一处陈旧计数（§11.9 的「挂载 /m/* 与三个 /api/*」），因为计数短语正则只认「恰好」那一路 —— 见复核报告 缺陷-30 |
| **C4 部署件入树** | `deploy/` 下的**顶层条目**必须在 §11.9 树里被点名（内部文件由 C1 的反向检查兜） | 磁盘上新增了部署件、树里没写（C1 的两个方向都扫不到） | v2.36 加；⚠️ 判据目前是**子串匹配**（复核报告 缺陷-30④：`deploy/tmpfiles.d/` 靠变更行里的宿主路径 `/etc/tmpfiles.d/math-drill.conf` 蒙混过关） |

**豁免表（C1 必须内置）**：§2、§10.B、§9 变更记录、ADR 背景段里的历史旧名（`qa` 表名、`server/config.py`、`web/pages`、`core/server.py`、`config/modules.yaml`）；**规划期路径 `linalg-drill/**`**（`IMPLEMENTATION_BRIEF` §0.6/§1 用它指代"现行位置"，T0 迁移后即不存在——v2.10 加入，否则首跑当天报红）；以及**宿主态路径白名单**——`/etc/math-drill/**`、`/opt/math-drill`、`/var/lib/math-drill`、`/var/log/math-drill.log`、`/var/backups/math-drill/`、`/root/obsidian-livesync/Caddyfile`（这些本就不在仓库树里，不豁免首跑会被几十条假红淹没，第二次就没人跑了）。

### 14.2 验收（T0 交付的一部分；负例优先）

```
① 正例：对当前 docs/ 跑出全绿（若红，先修文档再交付）
② 负例（必须，缺此不算交付）：
   fixture A：从树里删掉一个仍被引用的文件 → C1 必须红
   fixture B：同一单源值写两处且无优先级声明 → C2 必须红
   fixture C：把一个自陈数字改错（如 511 → 512）→ C3 必须红
③ 回归集：三类各至少回放一条历史案例（上表"已知命中"列）
```

> 依据：v2.8 清单⑬的教训——**不能红的 checker 比没有更糟**，它给的是假绿。

### 14.3 归属与调用时机

- **归属**：`scripts/refcheck.py`（树内条目）；契约出处 = 本节；验收 = §14.2；零依赖（stdlib，双解释器下可跑）
- **调用时机**：① 每次改完 `docs/` 之后 ② 每个 T 轮交付前（与 `tests/test_dep_rules.py` 同批）
- **自指要求**：本节与树行必须互为出处——否则它第一个抓到的就是它自己
