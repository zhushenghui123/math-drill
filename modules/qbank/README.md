# qbank（题库浏览：栏目 / 题卡 / 详情）

## 一句话

控制台左侧「题库」栏目的数据面：**按学科列出题目卡片**、**进详情看难度与我的复盘**。
聚合 `questions` + `attempts` + `agent_notes` + `kp`；**不建表**、不判定（判定一律 `core.judge`）。唯一的写动作 = `set_difficulty`（ADR-018），且**只写 `agent_difficulty` 一张 append-only 表**。

> 规格 = **ADR-017**（2026-09-21）。本模块原来是 `enabled=false` 的 P3 预留窗口，
> 该 ADR 把**只读浏览子集**提前到 P1；P3 的其余部分（融合去重、订正链、报错回流）仍未做。

## 对外接口（**走既有模块路由，不是新端点**）

```
GET /m/qbank/list?subject=linear&chapter=第八章 行列式&kid=l1n1&done=false&wrong=true&limit=80
                 &difficulty=2&exclude_qids=lin.det.a,lin.det.b&learned=true
# 栏目页：**八个筛选**（ADR-025 加了后三个），`items` 受筛选，`subjects[]`/`groups[]` 恒为全量
#   · done=false 未做 · done=true 已做 · wrong=true **做错**（做过且从没做对过）
#   · difficulty=1-4 按**生效难度**筛（agent 判定优先）· exclude_qids 排重名单（上限 500）
#   · learned=true 只看"我做过题的**章**"（按章，不是按考点；身份由 UserScopedStore 注入）
#   · practiceable=true 只回**能练的**（与 practice_pool 同判据 `verify != 'unverified'`）——
#     agent 排题要带它，否则候选里大半是"未审核、练不了"的题；不带则全量可见（题库页要标出未审核）
#   · ⚠️ **两套纪律并存（ADR-025 有意为之）**：done/wrong 认不出就"不过滤"（老行为，调用方依赖）；
#     difficulty/exclude_qids/learned **fail-closed**（越界或认不出 ⇒ 400），不许静默退化
#   · ⚠️ 用 difficulty 筛时，**没标难度的题必然进不来** ⇒ 响应 `counts.difficultyUnrated` 单独报数
#     （不带该参数时这个键不出现），避免"筛出 0 题"分不清是筛没了还是数据没有难度
#   · ⚠️ wrong 的判据只能按"对/错计数"（attempts 不存作答原文，ADR-017 代价 1）⇒
#     "最后一次做错"这类口径**做不到**，要新列，属架构级改动，本期不做（见 `module.py` `_list` 注释）
#   · **已知限制（2026-10-07 复核 S4）**：前端筛选是 `qbank.js` 的文件内状态、**不进路由**
#     ⇒ 刷新页面或分享链接会回到"全部"。要保状态可用 sessionStorage（零路由改动）；挂 hash 会
#     逼着改 app.js 的两参调用与测试里的路由正则，收益不值。
GET /m/qbank/detail?qid=<qid>                                   # 详情页（题面 + 作答史 + agent 复盘）
GET /m/qbank/stem?qid=<一个题号>                                 # **给 agent 的单题题面**（ADR-032）
#   · 只回题面（`stem` 原样 LaTeX + `options`）+ 章/考点/难度/作答状态；
#     **结构上没有 answer/analysis**（列白名单在 `Store._VIEW_COLS`）。
#   · **一次一题**：传 `qids`、或用逗号/分号/空白拼一串 ⇒ 400。形状即纪律：
#     agent 承诺"单次最多讲五道"，批量口子会让承诺当场失效。
#   · 不预渲染：给图片/HTML 等于把结构化文本毁掉（模型要读条件原文、还要能引用某一行）。
```

三条都过 bridge 的**凭据门 + 限速**（`/m/*` 与 `/api/*` 同待遇），且**不加端点** ——
bridge 自有端点集合仍是五个（ARCHITECTURE §11.5 与 refcheck C2b 都不受影响）。
入参 = JSON body ⊕ 查询串（查询串优先，ADR-017 决策 6：原实现只读 body，查询串会被**静默丢弃**）。

## 需求侧对照（决策人 2026-09-17 与 2026-09-21 两次口述）

| 决策人要的 | 现在的落点 | 状态 |
|---|---|---|
| 按学科分栏目 | `list` 的 `subjects[]` + 前端侧栏（学科清单**不写死**，由接口现填） | ✅ |
| 每题一张卡片、可点进去 | `list.items[]` → `#/s/<学科>` 卡片墙 → `#/q/<题号>` | ✅ |
| 难度系数评级 | `questions.difficulty`（1-4）→ 前端显示 ★ + 文字（数值才是真值） | ✅ |
| 没做过 → 只展示题目 | 详情页**只有题面**（服务端不回 answer/analysis，见下） | ✅ |
| 做对 / 做错 → agent 写的复盘 | `agent_notes`（`kind / summary / reason / author / src`） | ✅ **读写**（写回通道 = `modules/coach` 的 `note`，ADR-023；本模块只读它） |
| 完成度 / 综合评分小组件 | `subjects[].coverage`（做过的题 ÷ 总题数）/ `.score`（做对过的题 ÷ 总题数）/ `.accuracy` | ✅ 定义写死在 `module.py` 顶部 |
| 出自哪本书 / 哪一页 | `questions.source` 单列（如 `ocr:tongji-quanjie-1 p27 习题1-6 1(3)`） | 🟡 单列承载；结构化 provenance 待灌库 ADR |
| "我当时怎么错的"（**作答原文**） | ❌ **没有落点** —— `attempts` 表只有 `verdict/correct/user_ms/device`，**不存输入原文**（本 README 旧版写"输入原文 ✅ 已有"是**错的**，ADR-017 代价 1 已订正） | ❌ 待定 |

## 红线（改本模块前先读）

1. **不回答案**：题目行只从 `Store.list_question_views()` / `get_question_view()` 取 ——
   这两个访问器的**列白名单里没有 answer/analysis**（ADR-017 决策 3）。要"结构上不可能泄露"，
   不要"调用方记得删"。
2. **只有一处写**：不建表（铁律 3）、不判定；**唯一的写动作是 `set_difficulty`**（ADR-018，只写 `agent_difficulty`）—— 别再写成「只读、不写表」，那与代码互相打脸（复核报告 缺陷-33）。
3. **时间降粒度到天**：与 `/api/attempts` 同口径（不把"你几点在做题"发出去）。
4. **写权不在本模块**：复盘/评语的唯一写入口是 `modules/coach` 的 `note`（`/m/coach/note`，ADR-023），
   qbank 自己**只写 `agent_difficulty` 一张表**（浏览是只读的，难度是本模块唯一的写）。⚠️ 这条曾经的表述是"写权仍关闭"——
   那是 ADR-017 当时的状态，**2026-10-08 已由 ADR-023 开放**（别再照旧话判断）。

## 未做 / 已知限制

- 融合去重（DATA_PIPELINE §3）、订正/重做链、**报错按钮回流**（ADR-014 的第二项最小投资）——都还没做。
- `agent_notes` 的写入通道**已经开了**（`/m/coach/note`，ADR-023）：离线灌库/演示只是另一条路。插一条
  `Store.record_note(qid=…, kind=…, summary=…, reason=…, src='offline')`。
- 存量库的 `schema_version` 由 `ensure_schema` 一路前推到当前版本（现为 **8**；迁移必须幂等，见 ADR-031 与 `core/store.py` 顶部）；
  **加列那天必须先补真正的步进迁移**（ADR-017 代价 5）。

## 验收

- `tests/test_qbank_module.py`：只读聚合、列白名单（**结构上无 answer/analysis**）、
  指标定义、日粒度、未知 qid → 404。
- `tests/test_api.py`：`/m/qbank/list` 走凭据门；GET 查询串真的进了 payload。
