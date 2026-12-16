/**
 * sm2.ts —— SM-2 间隔重复调度器的 TS 移植（`web/js/sm2.js`，**行为逐字段兼容**）。
 *
 * 为什么必须兼容而不是"重写一个更好的"：Stage 4 切流前，旧控制台（`web/`）与新前端会
 * **读写同一份 blob 的 `cards` 段**。两边的 `newCard` / `grade` 只要有一处算法不同，
 * 同一张卡在两边就会算出不同的 `due`，用户会看到"我在旧页面刷过的卡片，新页面明天又出现了"。
 * `web/tests/test-cards.js` 已经在守旧实现 —— 这里的每个分支都能在 `web/js/sm2.js` 找到对应行。
 *
 * rating 档位（旧实现注释原话）：**1=Again 2=Hard 3=Good 4=Easy**
 * 映射到 SM-2 的 quality：`rating<=1 → 1`、`2 → 3`、`3 → 4`、`4 → 5`。
 * `quality >= 3` 才算"记住了"；否则 reps 归零、lapses +1。
 */

import { addDaysStr, todayStr } from './dates'

export { addDaysStr, todayStr }

/** 评分档位（1 忘了 / 2 困难 / 3 记得 / 4 简单）。 */
export type Sm2Rating = 1 | 2 | 3 | 4

/** 卡片来源。旧实现只有这两种：`knowledge`（考点卡）与 `mistake`（错题卡）。 */
export type CardType = 'knowledge' | 'mistake'

/**
 * 一张卡。字段名与旧实现**逐字一致**（`knowledgeId` / `questionId` / `ef` / `interval`
 * / `reps` / `lapses` / `due` / `lastReview` / `createdAt`）—— 改名字就等于换契约。
 */
export interface Sm2Card {
  id: string
  type: CardType | string
  knowledgeId: string | null
  questionId: string | null
  ef: number
  interval: number
  reps: number
  lapses: number
  /** `YYYY-MM-DD`；`due <= today` 即到期（旧实现的判断就是这个字典序比较）。 */
  due: string
  /** `YYYY-MM-DD` 或 `null`（新卡还没复习过）。 */
  lastReview: string | null
  createdAt: string
}

/** `grade()` 的返回值：只含调度字段（旧实现同样只回这几个键）。 */
export interface Sm2GradePatch {
  ef: number
  interval: number
  reps: number
  lapses: number
  due: string
  lastReview: string
}

/** `cards` 段：卡 id → 卡（旧实现是普通对象，不是数组）。 */
export type CardMap = Record<string, Sm2Card>

/** 生成卡 id（`card_<base36 时间>_<base36 随机>`，与旧实现同形，便于日志里一眼认出）。 */
export function newCardId(now: number = Date.now(), rand: number = Math.random()): string {
  return `card_${now.toString(36)}_${Math.floor(rand * 1e6).toString(36)}`
}

export interface NewCardOptions {
  /** 覆盖 id（测试与"已知 id 的迁移"用；正常路径不要传）。 */
  id?: string
  /** 覆盖"今天"（测试用）。 */
  today?: string
  /** 覆盖随机源（测试用）。 */
  rand?: number
  /** 覆盖当前时刻（测试用）。 */
  now?: number
}

/**
 * 新建一张卡（**旧实现的默认 `due` 是"明天"**）。
 *
 * ⚠️ 错题卡不要直接用这个：错题要**今天立刻**进复习列表，见 `upsertMistakeCard()`。
 */
export function newCard(
  knowledgeId: string | null,
  questionId: string | null,
  cardType: CardType | string = 'knowledge',
  options: NewCardOptions = {},
): Sm2Card {
  const today = options.today ?? todayStr()
  return {
    id: options.id ?? newCardId(options.now, options.rand),
    type: cardType,
    knowledgeId: knowledgeId || null,
    questionId: questionId || null,
    ef: 2.5,
    interval: 0,
    reps: 0,
    lapses: 0,
    due: addDaysStr(today, 1),
    lastReview: null,
    createdAt: today,
  }
}

/**
 * 推进一张卡（纯函数，**不改入参**）。
 *
 * @param card   现有卡（缺字段按旧实现的默认值兜：`ef 2.5 / interval 0 / reps 0 / lapses 0`）
 * @param rating 1–4
 * @param today  `YYYY-MM-DD`（默认今天；测试可注入 —— 旧实现直接读 `new Date()`，无法测）
 */
export function grade(card: Partial<Sm2Card>, rating: Sm2Rating, today: string = todayStr()): Sm2GradePatch {
  const quality = rating <= 1 ? 1 : rating === 2 ? 3 : rating === 3 ? 4 : 5
  let ef = typeof card.ef === 'number' && Number.isFinite(card.ef) ? card.ef : 2.5
  let interval = card.interval || 0
  let reps = card.reps || 0
  let lapses = card.lapses || 0

  if (quality >= 3) {
    interval = reps === 0 ? 1 : reps === 1 ? 6 : Math.max(1, Math.round(interval * ef))
    reps += 1
  } else {
    reps = 0
    interval = 1
    lapses += 1
  }
  ef = Math.max(1.3, ef + 0.1 - (5 - quality) * (0.08 + (5 - quality) * 0.02))

  return { ef, interval, reps, lapses, due: addDaysStr(today, interval), lastReview: today }
}

export interface MistakeCardInput {
  /** 考点 id（题目的 `kid`，可能为空）。 */
  knowledgeId: string | null
  /** 题号。 */
  questionId: string
  /** 覆盖"今天"（测试用）。 */
  today?: string
  /** 覆盖新卡 id（测试用）。 */
  id?: string
  /** 覆盖随机源（测试用）。 */
  rand?: number
  /** 覆盖当前时刻（测试用）。 */
  now?: number
}

/**
 * 建/重置一道题的**错题卡**（对应 `web/js/app.js::ensureMistakeCard`）。
 *
 * 旧实现的两种分支，这里逐条照抄：
 *   · **已有**该 `questionId` 的卡 ⇒ `due = 今天`、`lapses += 1`、`interval = 1`、`reps = 0`
 *     （保留原 `id` / `createdAt` / `ef` —— 同一道题的错题卡不该换身份证）；
 *   · **没有** ⇒ 新建 `type: 'mistake'` 并把 `due` 改成**今天**（旧实现：`card.due = t`，
 *     注释原话"错题明天再见（今天立刻出现在复习列表）"）。
 */
export function upsertMistakeCard(
  cards: CardMap,
  input: MistakeCardInput,
): { cards: CardMap; card: Sm2Card; id: string; created: boolean } {
  const today = input.today ?? todayStr()
  const existingId = Object.keys(cards).find((key) => cards[key]?.questionId === input.questionId
    && cards[key]?.type === 'mistake')

  if (existingId) {
    const before = cards[existingId] as Sm2Card
    const card: Sm2Card = {
      ...before,
      due: today,
      lapses: (before.lapses || 0) + 1,
      interval: 1,
      reps: 0,
    }
    return { cards: { ...cards, [existingId]: card }, card, id: existingId, created: false }
  }

  const card = newCard(input.knowledgeId, input.questionId, 'mistake', {
    today,
    ...(input.id === undefined ? {} : { id: input.id }),
    ...(input.rand === undefined ? {} : { rand: input.rand }),
    ...(input.now === undefined ? {} : { now: input.now }),
  })
  card.due = today
  return { cards: { ...cards, [card.id]: card }, card, id: card.id, created: true }
}

/** 到期（`due <= today`）的卡，`mistake` 排前面（旧实现 `dueCards()` 的排序）。 */
export function dueCards(cards: CardMap, today: string = todayStr()): Sm2Card[] {
  return Object.keys(cards)
    .map((id) => cards[id])
    .filter((c): c is Sm2Card => !!c && typeof c.due === 'string' && c.due <= today)
    .sort((a, b) => {
      if (a.type !== b.type) return a.type === 'mistake' ? -1 : 1
      return a.due < b.due ? -1 : a.due > b.due ? 1 : 0
    })
}
