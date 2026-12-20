/**
 * types.ts —— 后端契约的**前端侧真值**（逐字段对齐 `bridge/api.py` 与 `modules/*`）。
 *
 * 纪律（ADR-034 决策 5）：
 *   ① 这里的每个字段都能在后端找到出处，注释里写出**哪一个**（模块/函数）。
 *      凭印象补字段是本目录最容易犯的错 —— 后端不给的东西，前端"先声明着"会让
 *      `undefined` 一路漂到渲染层，最后表现为"偶尔空白"。
 *   ② `attempts` 的 `correct` 是**三态**（`1` / `0` / `NULL` 待自评，ADR-030）。
 *      类型必须写成 `boolean | null`，**严禁**在读取处 `!!` 或 `Boolean()`。
 *   ③ `answer` / `analysis` 是 **optional**：ADR-016 决策 4 规定它们只在**浏览器会话**
 *      身份下下发（`with_answer = identity(self) == "browser"`）。agent 身份下这两个键
 *      根本不存在，声明成必填就是撒谎。
 */

// ---------------------------------------------------------------- 枚举镜像

/** `contracts/answer_types.py::AnswerType`（逐字一致，顺序无关）。 */
export type AnswerType =
  | 'rational'
  | 'vector'
  | 'matrix'
  | 'interval'
  | 'set'
  | 'symbolic'
  | 'self_report'

/** `contracts/answer_types.py::Verdict`。 */
export type Verdict = 'server_true' | 'server_false' | 'self_reported' | 'undecidable'

/** `contracts/answer_types.py::ErrorCode`（4xx 的业务错误码）。 */
export type ErrorCode = 'malformed_request' | 'unknown_qid' | 'type_mismatch'

/**
 * **机器判不了**的类型 ⇒ 前端走自评通道，绝不把裸公式提交给 `/api/judge`。
 *
 * 出处：`contracts/answer_types.py` 的 `AUTO_JUDGED = (rational, vector, matrix)`；
 * 其余四种（`self_report` / `symbolic` / `interval` / `set`）都不在自动判定集合里。
 * ⚠️ 但注意两者的**后果不同**（`core/judge.py` 实测）：
 *   · `self_report` → 回 `self_reported` + `correct` 真值（「对/错」自评）；
 *   · `symbolic`    → 有自评取值就按自评落账，没有则 `self_reported` + `correct: null`；
 *   · `interval` / `set` → `undecidable` + `correct: null`（MVP 未实现，fail-closed）。
 * 所以**自评通道对四者都成立**，只是 `interval`/`set` 永远不要期待服务端给出对错。
 */
export const SELF_ASSESSED_TYPES = ['self_report', 'symbolic', 'interval', 'set'] as const

export type SelfAssessedType = (typeof SELF_ASSESSED_TYPES)[number]

/** 三态判定结果：`null` = **待自评**，不是"错"。 */
export type AttemptCorrect = boolean | null

/** 难度来源（`modules/qbank/module.py::_difficulty_fields`，ADR-018）。 */
export type DifficultySource = 'agent' | 'question' | 'none'

/** 题目验证状态（ADR-019；`unverified` 的语料题**看得见、不能练**）。 */
export type VerifyStatus = 'auto_verified' | 'agent_rated' | 'unverified'

/** 提交判定时自报的设备档（`web/js/api.js::device()` 同口径）。 */
export type Device = 'phone' | 'tablet' | 'desktop'

// ---------------------------------------------------------------- 判定辅助

/** 这个题型是否走**自评**通道（不是自动判分）。 */
export function isSelfAssessedType(t: AnswerType): t is SelfAssessedType {
  return (SELF_ASSESSED_TYPES as readonly string[]).includes(t)
}

/** 这个题型是否由服务端**自动判定**（`AUTO_JUDGED`）。 */
export function isAutoJudgedType(t: AnswerType): boolean {
  return t === 'rational' || t === 'vector' || t === 'matrix'
}

/** 三态直读：调用方拿它做展示分支，别自己写 `!!correct`。 */
export function isPending(correct: AttemptCorrect): correct is null {
  return correct === null
}

// ---------------------------------------------------------------- blob（/api/state）

/**
 * blob 的**一个顶层段**。合并规则真值在 `contracts/blob_merge.md`：
 * `cards / daily / checkins / game / notes / kp_state` 按 `updated_at` newer-wins，
 * `settings` 以服务端为真相源。**时间戳由客户端负责盖**（ADR-028 决策 4），
 * 所以每个段都允许 `updated_at: number`。
 *
 * ⚠️ `kp_state` 由 `modules/review` 读写、`settings` 由服务端持有 —— 它们的**内部**形状
 * 归各自模块，不属于 API 层契约，因此这里只保证"是个对象、可能带 updated_at"。
 */
export interface BlobSection {
  updated_at?: number
  [key: string]: unknown
}

/** blob 的顶层：段名 → 段。**`attempts` 不属于这里**（ADR-007 已退役）。 */
export type BlobData = Record<string, BlobSection | unknown>

/** `Store.get_blob()` 的返回；也是 `PUT /api/state` 200 的响应。 */
export interface BlobEnvelope {
  server_version: number
  data: BlobData
}

/** `PUT /api/state` 的请求体（`bridge/api.py::_dispatch` 的 `/api/state` PUT 分支）。 */
export interface BlobPutRequest {
  /** 客户端见过的版本号；服务端不匹配 ⇒ 409。首次推送用 `-1` 或 `0`。 */
  base_version: number
  data: BlobData
}

/** `PUT /api/state` 的 409 响应（`{"error": "conflict", "latest": exc.latest}`）。 */
export interface ConflictResponse {
  error: 'conflict'
  latest: BlobEnvelope
}

// ---------------------------------------------------------------- /api/daily

/** `Bridge.daily_plan_meta()`（ADR-027）：当天题单**是谁排的**。 */
export interface PlanMeta {
  /** `true` ⇒ 今天这份是 **agent 排的**；`false` ⇒ 兜底的"临时题单"。 */
  active: boolean
  /** `YYYY-MM-DD` */
  day: string
  revision: number
  count: number
  rationale: string | null
}

/**
 * 一个选项。**真实形状是 `{k, t}` 对象**（`questions.options` 列里就是这段 JSON，
 * `bridge/api.py::_question_json()` 只做 `json.loads`，不重排）：
 * 实测语料 6 道选择题全是 `[{"k":"A","t":"24"}, …]`。
 * 生成器自产的题偶尔给纯字符串数组，故两者都要认 —— `ChoiceInput.normalizeOptions()` 负责归一。
 */
export type ChoiceOption = string | { k?: string; t?: string }

/**
 * 题单里的一道题 = `_question_json()` ⊕ `_daily_question_json()`（ADR-026）。
 *
 * ⚠️ `difficulty` 是**生效值**（agent 判定优先）；`difficultyBase` 是题库原生值。
 * 两者混着读是历史上"两处真值"的来源，别在新代码里重犯。
 */
export interface DailyQuestion {
  id: string
  kid: string | null
  type: string | null
  stem: string | null
  options: ChoiceOption[] | null
  answerType: AnswerType
  source: string | null
  difficulty: number | null
  difficultyBase: number | null
  difficultySource: DifficultySource
  chapter: string | null
  subject: string | null
  kidTitle: string | null
  done: boolean
  wrong: boolean
  /** 仅当本题出自 **agent 排的题单** 时存在（ADR-027）。 */
  planReason?: string | null
  /** ⚠️ 只在浏览器身份下下发（ADR-016 决策 4）。agent 身份下不存在。 */
  answer?: string | null
  /** 同上。 */
  analysis?: string
}

/** `GET /api/question` 的响应（ADR-063）—— **单题**，浏览器会话专属（含 answer/analysis）。 */
export interface QuestionResponse {
  question: DailyQuestion
}

/** `PUT /api/settings` 的请求体（ADR-063）：设置段自己的版本仲裁写。 */
export interface SettingsPutRequest {
  /** 客户端见过的版本号；服务端不匹配 ⇒ 409（同 `/api/state`）。 */
  base_version: number
  settings: Record<string, unknown>
}

/** `GET /api/daily` 的响应。 */
export interface DailyResponse {
  server_version: number
  /** blob 的 `daily` 段（可能是 `null` —— 服务端从没收到过这一段）。 */
  daily: BlobSection | null
  plan: PlanMeta
  questions: DailyQuestion[]
}

// ---------------------------------------------------------------- /api/judge

/** `POST /api/judge` 的请求体（`Bridge.judge_request`）。 */
export interface JudgeRequest {
  qid: string
  raw_answer: string
  user_ms?: number
  device?: Device
}

/** `core/judge.py` 的 `detail`（不同分支给不同键，`note` 只在 symbolic 延后判定时出现）。 */
export interface JudgeDetail {
  reason: string
  accepted_forms: string[]
  note?: string
}

/** `POST /api/judge` 的 200 响应 = `core/judge.py::judge()` 的返回。 */
export interface JudgeResult {
  canonical: string
  answer_type: AnswerType
  verdict: Verdict
  correct: AttemptCorrect
  detail: JudgeDetail
}

// ---------------------------------------------------------------- /api/kp

/** `Store.list_kp()` 的行（`kp` 表的 6 列；除 id 外都**可为空**，DDL 无 NOT NULL）。 */
export interface KpItem {
  id: string
  title: string | null
  chapter: string | null
  subject: string | null
  exam: string | null
  related: string | null
}

/** `GET /api/kp` 的响应。 */
export interface KpResponse {
  schemaVersion: number
  items: KpItem[]
}

// ---------------------------------------------------------------- 量纲语义别名（ADR-038）

/**
 * **比率**（0–1）：`bridge/api.py` 的 `round(correct / judged, 4)` 这一类。
 *
 * 为什么值得两个别名：同一份 API 里 `/api/attempts` 给的是 0–1 小数、`/m/qbank/list`
 * 给的是整数百分比，两者**类型上都是 `number`** —— 拼错一次就是把 40% 渲染成 "0.4%"，
 * 而且编译器一句话都不会说（Stage 3 真发生过）。架构师裁决（Stage 4 任务书前置）：
 * 后端单测已钉死语义，**不改后端**，在前端用别名把"这个 number 是哪种量纲"写进类型。
 * ⇒ 展示一律走 `lib/labels.ts::fractionPct()`，别自己 `*100`。
 */
export type Ratio01 = number

/** **整数百分比**（0–100）：`/m/qbank/list` 的 `subjects[].accuracy` 这一类。 */
export type Percent100 = number

// ---------------------------------------------------------------- /api/attempts

/**
 * 分母只算**判过的**（`correct IS NOT NULL`）；`accuracy` 无判定时为 `null`。
 *
 * ⚠️⚠️ `accuracy` 是 **0–1 的小数**（`bridge/api.py` 里 `round(correct / judged, 4)`），
 * **不是**百分比 —— 与 `QbankSubject.accuracy`（整数百分比）量纲不同。
 * 展示时一律走 `lib/labels.ts::fractionPct()`，别自己 `*100` 或直接拼 `%`。
 */
export interface AttemptsTotals {
  n: number
  correct: number
  wrong: number
  /** 待自评条数（ADR-030）。 */
  pending: number
  /** ⚠️ `Ratio01`（0–1），不是百分比。 */
  accuracy: Ratio01 | null
}

export interface AttemptKidBucket {
  kid: string
  n: number
  wrong: number
  pending: number
  /** 同 `AttemptsTotals.accuracy`：`Ratio01`（0–1 小数），不是百分比。 */
  accuracy: Ratio01 | null
}

/** ⚠️ `difficulty` 是**字符串**：服务端用 `str(eff) or "?"`（没标难度时就是 `"?"`）。 */
export interface AttemptDifficultyBucket {
  difficulty: string
  n: number
  wrong: number
  pending: number
  /** `Ratio01`（0–1 小数），与 `AttemptsTotals.accuracy` 同量纲。 */
  accuracy: Ratio01 | null
}

/** 最近作答（时间**降到天** —— 服务端刻意不给秒级时间戳）。 */
export interface AttemptRecent {
  day: string | null
  qid: string | null
  kid: string | null
  correct: AttemptCorrect
  verdict: Verdict | null
  user_ms: number | null
  type: string | null
  difficulty: number | null
}

/** `GET /api/attempts?days=&limit=` 的响应（`Bridge.attempts_summary`）。 */
export interface AttemptsResponse {
  schemaVersion: number
  window: { days: number; since: number }
  totals: AttemptsTotals
  byKid: AttemptKidBucket[]
  byDifficulty: AttemptDifficultyBucket[]
  recent: AttemptRecent[]
}

export interface AttemptsQuery {
  /** 1–365，服务端 clamp。 */
  days?: number
  /** 1–500，服务端 clamp。 */
  limit?: number
}

// ---------------------------------------------------------------- /m/qbank/*

/** 学科的聚合计数（`_list()` 的 `subjects[]`）。百分比都是**整数**。 */
export interface QbankSubject {
  id: string
  total: number
  done: number
  mastered: number
  attempts: number
  /** 做过的题数 / 总题数 */
  coverage: number
  /** 做对过的题数 / 总题数 */
  score: number
  /** 答对次数 / 作答次数 —— `Percent100`（整数百分比），与 `AttemptsTotals` 量纲不同。 */
  accuracy: Percent100
}

export interface QbankGroupKid {
  kid: string
  title: string | null
  total: number
}

/** 「题目类型」分组 = kp 的**章**（含零题的章 —— 它是"还有哪些类型"的地图）。 */
export interface QbankGroup {
  chapter: string
  subject: string
  total: number
  done: number
  mastered: number
  coverage: number
  score: number
  /** `Percent100`（整数百分比）。 */
  accuracy: Percent100
  attempts: number
  kids: QbankGroupKid[]
}

/**
 * 题卡。
 * ⚠️ **结构上没有 `answer` / `analysis`**：`core/store.py` 的 `_VIEW_COLS` 白名单里没有它们
 * （ADR-017 决策 3）。别在这里加这两个字段——加了也永远是 `undefined`。
 */
export interface QbankItem {
  qid: string
  kid: string | null
  kidTitle: string | null
  chapter: string | null
  subject: string
  done: boolean
  wrong: boolean
  type: string | null
  answerType: AnswerType | null
  difficulty: number | null
  difficultyBase: number | null
  difficultySource: DifficultySource
  difficultyReason: string | null
  difficultyDay: string | null
  stem: string | null
  attempts: number
  correct: number
  lastDay: string | null
  hasNote: boolean
  verify: VerifyStatus
  source: string | null
}

export interface QbankCounts {
  matched: number
  returned: number
  /** ⚠️ 只在带 `difficulty` 筛选时出现：被难度那一刀切掉里"根本没标难度"的条数。 */
  difficultyUnrated?: number
}

/** `GET /m/qbank/list` 的响应。`subjects`/`groups` 恒为全量，`items` 受筛选影响。 */
export interface QbankListResponse {
  schemaVersion: number
  subjects: QbankSubject[]
  groups: QbankGroup[]
  items: QbankItem[]
  counts: QbankCounts
}

/**
 * 筛选参数（`modules/qbank/module.py::_list`）。
 * 两套纪律并存，**别统一**：老参数认不出就"不过滤"，新参数一律 fail-closed ⇒ 400。
 */
export interface QbankListParams {
  subject?: string
  /** 题目类型（= kp 的章，如「第八章 行列式」）。 */
  chapter?: string
  kid?: string
  /** 老参数：`true`/`false`/认不出 = 不过滤。 */
  done?: boolean
  wrong?: boolean
  /** 新参数：生效难度 1–4；越界 ⇒ 400。 */
  difficulty?: number
  /** 新参数：逗号分隔串或数组，上限 500；超限 ⇒ 400。 */
  exclude_qids?: string | string[]
  /** 新参数：只看"本用户做过题的**章**"。 */
  learned?: boolean
  /** 新参数：只回**能练的**（与 `practice_pool()` 同源）。 */
  practiceable?: boolean
  /** 1–200，服务端 clamp。 */
  limit?: number
}

/** 详情页的题（形状与 `QbankItem` 略不同：多 `options`，少作答计数）。 */
export interface QbankDetailQuestion {
  qid: string
  kid: string | null
  kidTitle: string | null
  chapter: string | null
  subject: string
  type: string | null
  answerType: AnswerType | null
  difficulty: number | null
  difficultyBase: number | null
  difficultySource: DifficultySource
  difficultyReason: string | null
  difficultyDay: string | null
  stem: string | null
  /**
   * ⚠️ **真实形状是 JSON 字符串**，不是数组：`/m/qbank/detail` 不像 `/api/daily` 那样先
   * `json.loads`（实测 `"[{\"k\": \"A\", \"t\": \"28\"}, …]"`）。所以这里声明成联合类型，
   * 由 `ChoiceInput.normalizeOptions()` 统一容错 —— 声明成 `ChoiceOption[]` 会撒谎，
   * 而撒谎的代价是运行时 `options.map is not a function` 白屏。
   */
  options: ChoiceOption[] | string | null
  source: string | null
  verify: VerifyStatus
}

/** 作答史条目：**日粒度** + 判决。`correct` 仍可能是 `null`（待自评）。 */
export interface QbankAttempt {
  id: number
  day: string | null
  verdict: Verdict
  correct: AttemptCorrect
}

/** agent 复盘（详情页形状：带 `day`，不带 `ts`/`user_id`）。 */
export interface AgentNote {
  id: number
  kind: AgentNoteKind
  summary: string
  reason: string | null
  author: string
  src: string
  day: string | null
}

/**
 * 复盘类型。`grade`/`review` 是 `modules/coach` 允许写的两类（ADR-023）；
 * `practiceable` 是数据管线的准入判定（ADR-020），**不是** agent 能写的那两类之一。
 */
export type AgentNoteKind = 'grade' | 'review' | 'practiceable'

/** `GET /m/qbank/detail?qid=` 的响应。 */
export interface QbankDetailResponse {
  schemaVersion: number
  question: QbankDetailQuestion
  attempts: QbankAttempt[]
  done: boolean
  /** 做过 + 做对过（`any(correct == 1)`）；没做过就是 `null`。 */
  correct: boolean | null
  notes: AgentNote[]
}

// ---------------------------------------------------------------- /m/feedback/file

/** 报错原因白名单（`modules/feedback/module.py::KINDS`，键必须逐字一致）。 */
export type FeedbackKind = 'stem' | 'answer' | 'ocr' | 'other'

/** `note` 上限（`MAX_NOTE`，超长服务端回 **400**，不静默截断）。 */
export const FEEDBACK_MAX_NOTE = 500

/** `POST /m/feedback/file` 的请求体。 */
export interface FeedbackFileRequest {
  qid: string
  kind: FeedbackKind
  /** ≤ 500 字；超了当场 400 —— 前端先拦，别把用户的话直接丢给服务端判。 */
  note?: string
}

/** `POST /m/feedback/file` 的响应（`modules/feedback/module.py::_file`）。 */
export interface FeedbackFileResponse {
  ok: boolean
  id: number
  qid: string
  kind: FeedbackKind
  status: 'open'
}

// ---------------------------------------------------------------- /m/coach/list

/**
 * `modules/coach/module.py::_list` 的 `notes[]`。
 *
 * ⚠️ 这是 **store 行原样**：有 `ts`（秒级）与 `user_id`，**没有** `day` ——
 * 与详情页的 `AgentNote` 不是同一个形状（那个由 qbank 模块预处理过）。
 * 两处混用会让"日粒度"这条纪律悄悄破口，所以分开声明。
 */
export interface CoachNoteRow {
  id: number
  qid: string
  attempt_id: number | null
  kind: AgentNoteKind
  summary: string
  reason: string | null
  author: string
  src: string
  ts: number
  user_id: string | null
}

/** `GET /m/coach/list?qid=&` 的响应。 */
export interface CoachListResponse {
  /** 键 → 人话（`KINDS`）。 */
  kinds: Record<string, string>
  n: number
  notes: CoachNoteRow[]
}

export interface CoachListParams {
  qid?: string
}
