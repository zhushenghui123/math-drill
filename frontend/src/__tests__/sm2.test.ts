/**
 * sm2 —— 与 `web/js/sm2.js` 的**行为兼容**（Stage 4 切流前，两个前端读写同一份 blob 的 `cards`）。
 * 任何一个分支算出不同的 `due`，用户就会看到"旧页面刷过的卡，新页面明天又出现"。
 */

import { describe, expect, it } from 'vitest'
import { dueCards, grade, newCard, newCardId, upsertMistakeCard, type CardMap } from '../lib/sm2'

describe('newCard：字段名与默认值逐字对齐旧实现', () => {
  it('形状、默认调度值、due = 明天', () => {
    const card = newCard('l1n1', 'lin.det.05ea', 'mistake', { id: 'card_fixed', today: '2026-12-14' })
    expect(Object.keys(card).sort()).toEqual([
      'createdAt',
      'due',
      'ef',
      'id',
      'interval',
      'knowledgeId',
      'lapses',
      'lastReview',
      'questionId',
      'reps',
      'type',
    ])
    expect(card).toMatchObject({
      id: 'card_fixed',
      type: 'mistake',
      knowledgeId: 'l1n1',
      questionId: 'lin.det.05ea',
      ef: 2.5,
      interval: 0,
      reps: 0,
      lapses: 0,
      due: '2026-12-15', // 旧实现：今天学完，明天第一轮
      lastReview: null,
      createdAt: '2026-12-14',
    })
  })

  it('缺省参数按旧实现兜底（type=knowledge、空 id → null）', () => {
    const card = newCard(null, null, undefined, { today: '2026-12-14' })
    expect(card.type).toBe('knowledge')
    expect(card.knowledgeId).toBeNull()
    expect(card.questionId).toBeNull()
  })

  it('id 形态：card_<base36 时间>_<base36 随机>', () => {
    expect(newCardId(1_700_000_000_000, 0.5)).toMatch(/^card_[0-9a-z]+_[0-9a-z]+$/)
    expect(newCardId(1_700_000_000_000, 0)).toBe(newCardId(1_700_000_000_000, 0)) // 可复算（测试/日志用）
  })
})

describe('grade：quality 映射与间隔推进（rating 1..4）', () => {
  const fresh = { ef: 2.5, interval: 0, reps: 0, lapses: 0 }

  it('rating=4（Easy → quality 5）：首次 interval=1，ef 升到 2.6', () => {
    const patch = grade(fresh, 4, '2026-12-14')
    expect(patch.interval).toBe(1)
    expect(patch.reps).toBe(1)
    expect(patch.lapses).toBe(0)
    expect(patch.ef).toBeCloseTo(2.6, 10)
    expect(patch.due).toBe('2026-12-15')
    expect(patch.lastReview).toBe('2026-12-14')
  })

  it('rating=3（Good → quality 4）：ef 2.5', () => {
    const patch = grade(fresh, 3, '2026-12-14')
    expect(patch.interval).toBe(1)
    expect(patch.reps).toBe(1)
    expect(patch.ef).toBeCloseTo(2.5, 10)
  })

  it('rating=2（Hard → quality 3）：仍算记住（reps+1），但 ef 掉到 2.36', () => {
    const patch = grade(fresh, 2, '2026-12-14')
    expect(patch.interval).toBe(1)
    expect(patch.reps).toBe(1)
    expect(patch.ef).toBeCloseTo(2.36, 10)
  })

  it('rating=1（Again → quality 1）：reps 归零、interval 回到 1、lapses+1', () => {
    const patch = grade({ ef: 2.5, interval: 20, reps: 4, lapses: 2 }, 1, '2026-12-14')
    expect(patch.reps).toBe(0)
    expect(patch.interval).toBe(1)
    expect(patch.lapses).toBe(3)
    expect(patch.ef).toBeCloseTo(1.96, 10)
    expect(patch.due).toBe('2026-12-15')
  })

  it('间隔推进：reps=1 → 6 天；reps≥2 → round(interval × ef)', () => {
    expect(grade({ ef: 2.5, interval: 1, reps: 1, lapses: 0 }, 4, '2026-12-14').interval).toBe(6)
    const third = grade({ ef: 2.5, interval: 6, reps: 2, lapses: 0 }, 4, '2026-12-14')
    expect(third.interval).toBe(15) // round(6 × 2.5)
    expect(third.reps).toBe(3)
    expect(third.due).toBe('2026-12-29') // 14 + 15
  })

  it('ef 有 1.3 的下限（连续"忘了"不会把 ef 压到 0）', () => {
    let card = { ef: 1.4, interval: 3, reps: 2, lapses: 0 }
    for (let i = 0; i < 5; i += 1) {
      const patch = grade(card, 1, '2026-12-14')
      expect(patch.ef).toBeGreaterThanOrEqual(1.3)
      card = { ...card, ef: patch.ef, interval: patch.interval, reps: patch.reps, lapses: patch.lapses }
    }
    expect(card.ef).toBe(1.3)
  })

  it('不改入参（引擎会把同一个对象反复传进来）', () => {
    const card = { ef: 2.5, interval: 0, reps: 0, lapses: 0 }
    grade(card, 1, '2026-12-14')
    expect(card).toEqual({ ef: 2.5, interval: 0, reps: 0, lapses: 0 })
  })
})

describe('错题卡：新建 / 重置（对齐 web/js/app.js::ensureMistakeCard）', () => {
  it('新建：type=mistake，due 就是今天（错题立刻回炉，不是明天）', () => {
    const { cards, card, created, id } = upsertMistakeCard({}, {
      knowledgeId: 'l1n1',
      questionId: 'lin.det.05ea',
      today: '2026-12-14',
      id: 'card_x',
    })
    expect(created).toBe(true)
    expect(id).toBe('card_x')
    expect(card).toMatchObject({
      type: 'mistake',
      knowledgeId: 'l1n1',
      questionId: 'lin.det.05ea',
      due: '2026-12-14',
      interval: 0,
      reps: 0,
      lapses: 0,
      lastReview: null,
      createdAt: '2026-12-14',
    })
    expect(cards.card_x).toBe(card)
  })

  it('同一题再错一次：复用同一个 id，due 拉回今天、lapses+1、interval=1、reps=0', () => {
    const first = upsertMistakeCard({}, {
      knowledgeId: 'l1n1',
      questionId: 'q1',
      today: '2026-12-14',
      id: 'card_x',
    })
    const second = upsertMistakeCard(first.cards, {
      knowledgeId: 'l1n1',
      questionId: 'q1',
      today: '2026-12-16',
    })
    expect(second.created).toBe(false)
    expect(second.id).toBe('card_x')
    expect(second.card).toMatchObject({
      due: '2026-12-16',
      interval: 1,
      reps: 0,
      lapses: 1,
      createdAt: '2026-12-14', // 身份证与生日都不换
    })
    expect(Object.keys(second.cards)).toEqual(['card_x'])
  })

  it('不会把别的题的卡认成自己的', () => {
    const cards: CardMap = {
      card_k: { ...newCard('l1n1', null, 'knowledge', { id: 'card_k', today: '2026-12-14' }) },
    }
    const { created } = upsertMistakeCard(cards, { knowledgeId: 'l1n1', questionId: 'q1', today: '2026-12-14', id: 'card_m' })
    expect(created).toBe(true) // 同考点但不同题型 ⇒ 新卡
  })
})

describe('dueCards：到期筛选 + mistake 优先 + 日期升序', () => {
  const card = (id: string, due: string, type: string) => ({
    id,
    type,
    knowledgeId: null,
    questionId: null,
    ef: 2.5,
    interval: 1,
    reps: 1,
    lapses: 0,
    due,
    lastReview: null,
    createdAt: '2026-12-01',
  })

  it('只取 due <= today，mistake 排前面，再按 due 升序', () => {
    const cards: CardMap = {
      a: card('a', '2026-12-10', 'knowledge'),
      b: card('b', '2026-12-14', 'mistake'),
      c: card('c', '2026-12-20', 'mistake'),
      d: card('d', '2026-12-01', 'mistake'),
    }
    expect(dueCards(cards, '2026-12-14').map((x) => x.id)).toEqual(['d', 'b', 'a'])
  })
})
