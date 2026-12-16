/**
 * labels.ts —— 服务端的枚举值 → 中文人话（**只此一份**）。
 *
 * 为什么集中：题型与答案类型的文案会同时出现在今日题单的元数据行、刷题页的标签行、
 * （Stage 3 的）题库卡片上。分开写就会出现"题单说'填空题'、详情页说'有理数'"这种
 * 同一道题两种描述，而用户会以为是两道不同的题。
 */

import type { AnswerType, DifficultySource, Verdict } from '../api/types'

/**
 * 学科 id 的人话（`kp.subject` 的三个取值 —— 与知识树**逐字一致**：
 * 树里是 `calculus` / `linear` / `prob`，**不是** `probability`，这一点曾让概率的 34 个考点
 * 被静默归进"线性代数"）。
 */
export const SUBJECT_LABEL: Record<string, string> = {
  calculus: '高等数学',
  linear: '线性代数',
  prob: '概率论与数理统计',
}

/**
 * 学科 id → 人话（认不出就原样返回 —— 宁可露出 id，也不伪造一个学科名）。
 *
 * 唯一的例外是 `"unknown"`：那是服务端给"`kid` 在 kp 里查不到"的题打的**兜底值**
 * （实测 6120 题里 808 道 OCR 语料的 `kid` 为空）。它是**数据缺口**，不是学科 ——
 * 原样显示 `unknown` 会让人以为是第四个学科。
 */
export function subjectLabel(subject: string | null | undefined): string | null {
  if (!subject) return null
  if (subject === 'unknown') return '未归类'
  return SUBJECT_LABEL[subject] ?? subject
}

/** 题目形态（`questions.type`，ARCHITECTURE §3.1：`choice` / `blank` / `solution` / `proof`）。 */
export function questionTypeLabel(type: string | null | undefined): string {
  switch (type) {
    case 'choice':
      return '选择题'
    case 'blank':
      return '填空题'
    case 'solution':
      return '解答题'
    case 'proof':
      return '证明题'
    default:
      return '题目'
  }
}

/**
 * 答案类型的人话（`contracts/answer_types.py::AnswerType`）。
 *
 * 自评四类统一写成"对照解析自评" —— 用户不需要知道 `interval` 与 `set` 在枚举层是
 * 两个值，他只需要知道"这题不会自动判，你自己看答案"。
 */
export const ANSWER_TYPE_LABEL: Record<AnswerType, string> = {
  rational: '有理数',
  vector: '向量',
  matrix: '矩阵',
  interval: '对照解析自评',
  set: '对照解析自评',
  symbolic: '对照解析自评',
  self_report: '对照解析自评',
}

/** 难度的来源标签（`difficultySource`，ADR-018）。 */
export function difficultySourceLabel(source: DifficultySource | null | undefined): string {
  switch (source) {
    case 'agent':
      return 'agent 评'
    case 'question':
      return '题库原生'
    default:
      return '未标'
  }
}

/** 判决 → 一行短标签（复盘区、作答史用）。 */
export function verdictLabel(verdict: Verdict | null | undefined): string {
  switch (verdict) {
    case 'server_true':
      return '判对'
    case 'server_false':
      return '判错'
    case 'self_reported':
      return '自评'
    case 'undecidable':
      return '未判定'
    default:
      return '—'
  }
}

/** `难度 3`（未标时就写 `难度 —`，不要伪造一个数）。 */
export function difficultyLabel(difficulty: number | null | undefined): string {
  return difficulty === null || difficulty === undefined ? '难度 —' : `难度 ${difficulty}`
}

// ---------------------------------------------------------------- Stage 3：题库 / 复习 / 知识树

/**
 * agent 复盘的类型标签（`agent_notes.kind`）。
 *
 * ⚠️ 入参是 `string` 而不是 `AgentNoteKind`，这是**故意的**：服务端写 `kind` 的只有
 * `modules/coach` 的 `KINDS` 白名单，但历史数据与未来的新类型都会以裸字符串出现。
 * 认不出就**原样显示那个字符串**，绝不吞掉或硬塞一个"其他"——那会让人以为数据丢了。
 */
export function noteKindLabel(kind: string | null | undefined): string {
  switch (kind) {
    case 'grade':
      return 'Agent 评分'
    case 'review':
      return 'Agent 复盘'
    case 'review_wrong':
      return '错因复盘'
    case 'review_correct':
      return '正确思路'
    case 'practiceable':
      return '准入判定'
    default:
      return kind ? kind : '复盘'
  }
}

/** 复盘徽标的色调（只影响颜色，不影响文案）。 */
export function noteKindTone(kind: string | null | undefined): 'accent' | 'success' | 'danger' | 'neutral' {
  switch (kind) {
    case 'grade':
      return 'accent'
    case 'review':
      return 'accent'
    case 'review_correct':
      return 'success'
    case 'review_wrong':
      return 'danger'
    default:
      return 'neutral'
  }
}

/** 题目验证状态（ADR-019）：`unverified` 的语料题**看得见、不能练**。 */
export function verifyLabel(verify: string | null | undefined): string | null {
  switch (verify) {
    case 'unverified':
      return '未审核语料 · 仅浏览'
    case 'agent_rated':
      return 'agent 已评级'
    case 'auto_verified':
      return null // 正常的自动校验不占版面
    default:
      return null
  }
}

/** 三态作答结果（ADR-030）：`null` 是**待自评**，绝不写成"做错"。 */
export function attemptResultLabel(correct: boolean | null | undefined): string {
  if (correct === true) return '做对'
  if (correct === false) return '做错'
  return '待自评'
}

/** 三态作答结果的色调。 */
export function attemptResultTone(correct: boolean | null | undefined): 'success' | 'danger' | 'warning' {
  if (correct === true) return 'success'
  if (correct === false) return 'danger'
  return 'warning'
}

/** 难度筛选的四档（`ADR-025` 的 `difficulty` 参数只收 1–4）。 */
export const DIFFICULTY_FILTERS: readonly { value: number; label: string }[] = [
  { value: 1, label: 'D1 基础' },
  { value: 2, label: 'D2 常规' },
  { value: 3, label: 'D3 进阶' },
  { value: 4, label: 'D4 压轴' },
]

/** `3 → 'D3 进阶'`（认不出就 `D?`，不猜）。 */
export function difficultyFilterLabel(level: number | null | undefined): string {
  const hit = DIFFICULTY_FILTERS.find((item) => item.value === level)
  return hit ? hit.label : 'D?'
}

/** 卡片类型（`sm2.Sm2Card.type`）→ 人话。`deck` 是"卡片库"里的卡（旧控制台的 `cardDeck`）。 */
export function cardTypeLabel(type: string | null | undefined): string {
  switch (type) {
    case 'mistake':
      return '错题卡'
    case 'knowledge':
      return '知识点卡'
    case 'deck':
      return '复习卡'
    default:
      return type ? type : '复习卡'
  }
}

// ---------------------------------------------------------------- 百分比（两种量纲，别混）

/**
 * `/api/attempts` 的 `accuracy`（**0–1 小数**）→ `'40%'`；拿不到就给 `'—'`。
 *
 * ⚠️ 这是**踩过的坑**：`attempts.totals.accuracy` 是 `round(correct / judged, 4)`（0.4），
 * 而 `qbank.subjects[].accuracy` 是整数百分比（40）。同一份代码里两种量纲，
 * 直接 `{accuracy}%` 会渲染出 "0.4%" —— 数字看起来"很小很好"，实际低了两个数量级。
 */
export function fractionPct(accuracy: number | null | undefined): string {
  if (typeof accuracy !== 'number' || !Number.isFinite(accuracy)) return '—'
  return `${Math.round(accuracy * 100)}%`
}

/** `/m/qbank/list` 的聚合百分比（**已经是整数 0–100**）→ `'40%'`。 */
export function intPct(percent: number | null | undefined): string {
  if (typeof percent !== 'number' || !Number.isFinite(percent)) return '—'
  return `${Math.round(percent)}%`
}
