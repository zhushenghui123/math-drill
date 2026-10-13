# picker（当天题单：写入口 + 兜底选题）

## 一句话

**当天题单只有两份来源**：**agent 排的**（写进 `daily_plan`，**以它为准**）与**控制台自己的兜底抽题**（标「临时题单」）。
本模块是前者的**写入口**；后者的算法本体在 **`core/picker.py`** —— 依赖矩阵禁止 `bridge → modules`，
而 `/api/daily` 必须直接选题 ⇒ 算法住 core，这里保持再导出（稳定导入路径）。

## 对外接口（走既有模块路由，**不是新端点**）

```
POST /m/picker/plan_write  {items: [{qid, reason?}, …] | ["qid", …], rationale?, day?}
     # **幂等替换**当天的题单；`items: []` = 清空（回到兜底）
     # 返回 {ok, day, revision, count, cleared}
GET  /m/picker/plan_read   [?day=]
     # 读回当天题单：{active, day, revision, rationale, count, items}
```

## 三条纪律（改代码前先读）

1. **只认今天**：`day` 给了就必须等于今天；**预生成未来几天尚未立项**（ADR-027 代价 3）。
2. **写进去的必须练得了**：题号要真实存在（否则 404），且**不能是 `unverified`**
   —— ADR-019 决策 4 那道门：未审核的语料题不进练习池，排进题单也练不了 ⇒ 当场 400，**不留死项**。
3. **一次最多 30 道**；同一天同一道排两次 = 400；`revision` 每次写入 **+1（清空也涨）** ——
   控制台的当天清单**缓存在 blob 里**，靠它判断"我这份是不是过期了"（ADR-027 代价 2）。

## 谁读这份题单

| 读者 | 怎么读 |
|---|---|
| 控制台 | `/api/daily` 的 `plan` 字段 + `questions` 的**顺序**：有 plan ⇒ 照它给；没有 ⇒ 兜底抽题。界面在「每日一练」标「agent 排定 / 临时题单」 |
| agent | `math_drill_today`（看得见当天题单）、`math_drill_write_plan`（写的那只手） |
| 人工核对 | `GET /m/picker/plan_read`（Bearer） |

## 未做 / 已知限制

- **未来几天的预生成**（需求单 §3-A 的主路径）**没做**：只有今天。要做得先定"哪天以谁为准、什么时候取用"。
- 这是本项目**第 3 个 agent 写面**（ADR-018 难度 · ADR-023 复盘 · 本条题单）——
  加第四个必须先立 ADR；测试盯着 `WRITE_METHOD_NAMES` 不许长大。
