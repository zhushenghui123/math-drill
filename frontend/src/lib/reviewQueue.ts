/**
 * reviewQueue.ts —— SM-2 复习队列的**纯逻辑**（Stage 3，ADR-037）。
 *
 * 为什么单独一层：队列的排序与"跳过"规则全是可测的纯函数，而它们恰好是最容易悄悄错的地方
 * （`due` 是字符串日期，比大小靠字典序；`deck` 卡要跟卡片库对齐；`mistake` 要优先）。
 * 页面只负责渲染 —— 这样单测不用起 DOM 就能把规则钉住。
 *
 * 三种卡（`blob.cards[*].type`）：
 *   · `mistake`   —— 错题卡，正面 = 题面，背面 = Agent 复盘 + 作答史；
 *   · `knowledge` —— 知识点卡，正面 = 考点名 + 章节，背面 = 该考点统计；
 *   · `deck`      —— 卡片库（`blob.cardDeck[kid][]`）里的卡，靠 `card.deckId` 关联。
 *                    **卡片库里那条被删了就整张跳过** —— 队列里留一张没有正反面的卡，
 *                    用户会以为是坏了；而"顺手把 blob.cards 里那条删掉"是替用户做决定。
 */

import { dueCards, type CardMap, type Sm2Card } from './sm2'

/** `blob.cardDeck` 里的一条（形状来自 `web/js/cards.js::makeCard`）。 */
export interface DeckCard {
  id: string
  kid?: string
  type?: string
  title?: string
  front?: string
  back?: string
}

/** `blob.cardDeck`：考点 id → 该考点的卡片数组。 */
export type CardDeckMap = Record<string, DeckCard[]>

/**
 * `blob.cards` 里的卡**可能带两个旧控制台追加的字段**：
 * `deckId`（关联卡片库）与 `kid`（考点）。TS 的 `Sm2Card` 没声明它们，
 * 因为它们只在 `deck` 卡上出现 —— 声明成必填会撒谎，所以在这里扩展。
 */
export interface ReviewCard extends Sm2Card {
  deckId?: string
  kid?: string
}

/** 队列项的卡种类（与 `cardTypeLabel()` 的入参一致）。 */
export type ReviewKind = 'mistake' | 'knowledge' | 'deck'

export interface ReviewQueueItem {
  card: ReviewCard
  kind: ReviewKind
  /** `deck` 卡的正文来源；其余为 `null`。 */
  deckCard: DeckCard | null
}

/** `blob.cards` 段 → `CardMap`（脏数据就地丢掉，不抛）。 */
export function toCardMap(raw: unknown): CardMap {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return {}
  const out: CardMap = {}
  for (const [id, value] of Object.entries(raw as Record<string, unknown>)) {
    if (!value || typeof value !== 'object' || Array.isArray(value)) continue
    const card = value as Sm2Card
    if (typeof card.due !== 'string') continue // 没有 due 的卡不参与调度（历史脏数据）
    out[id] = card
  }
  return out
}

/** `blob.cardDeck` → `deckCardId → DeckCard`（按考点分组存的，队列里要摊平查）。 */
export function flattenDeck(raw: unknown): Map<string, DeckCard> {
  const out = new Map<string, DeckCard>()
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return out
  for (const list of Object.values(raw as Record<string, unknown>)) {
    if (!Array.isArray(list)) continue
    for (const card of list) {
      if (!card || typeof card !== 'object') continue
      const deckCard = card as DeckCard
      if (typeof deckCard.id === 'string' && deckCard.id) out.set(deckCard.id, deckCard)
    }
  }
  return out
}

/** 卡种类：认不出的 `type` 当 `knowledge`（旧数据里 `type` 只有这三种）。 */
export function kindOf(card: ReviewCard): ReviewKind {
  if (card.type === 'mistake') return 'mistake'
  if (card.type === 'deck') return 'deck'
  return 'knowledge'
}

/**
 * 建今天的复习队列。
 *
 * 排序直接复用 `sm2.dueCards()` —— **错题卡优先，同类型按 `due` 升序**
 * （旧控制台的 `dueCards()` 就是这个顺序；两边算出不同顺序会让"今天刷哪张"看起来随机）。
 */
export function buildReviewQueue(cards: unknown, deck: unknown, today: string): ReviewQueueItem[] {
  const due = dueCards(toCardMap(cards), today) as ReviewCard[]
  const flat = flattenDeck(deck)
  const out: ReviewQueueItem[] = []
  for (const card of due) {
    const kind = kindOf(card)
    if (kind === 'deck') {
      const deckCard = card.deckId ? flat.get(card.deckId) : undefined
      if (!deckCard) continue // 卡片库条目已被删：跳过，不崩也不改数据
      out.push({ card, kind, deckCard })
      continue
    }
    out.push({ card, kind, deckCard: null })
  }
  return out
}

/** 评分后的下次间隔文案（`sonner` 提示用）。 */
export function intervalHint(interval: number, due: string): string {
  const days = Number.isFinite(interval) && interval > 0 ? Math.round(interval) : 1
  return `已记录 · ${days} 天后再复习（${due}）`
}

/** 队列里"已评"计数用：一个 id 是否已经评过。 */
export function scoreboard(queue: readonly ReviewQueueItem[], graded: ReadonlySet<string>): { done: number; total: number } {
  return { done: queue.filter((item) => graded.has(item.card.id)).length, total: queue.length }
}
