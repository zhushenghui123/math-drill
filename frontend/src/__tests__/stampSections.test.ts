/**
 * stampSections —— blob 时间戳的**唯一盖戳点**（ADR-028 / ADR-034 决策 5）。
 *
 * 这组用例守的是那条花了 26 天才被发现的缝：
 * `contracts/blob_merge.md` 写了"按 `updated_at` newer-wins"，却没写**谁盖**；
 * 服务端把缺失当 0 ⇒ 任何段**首推之后永远不再更新**，而状态灯一路报"已同步 vN"
 * （每个 PUT 都 200、版本号还在涨，409 冲突检测因此永不触发）。
 */

import { describe, expect, it } from 'vitest'
import { stampSections, stripNonWritableSections } from '../api/client'

const NOW = 1_733_000_000_000

describe('stampSections', () => {
  it('给同一份 PUT 里的所有对象段盖**同一个**时间戳', () => {
    const out = stampSections(
      {
        cards: { a: 1 },
        daily: { b: 2 },
        checkins: {},
      },
      NOW,
    )
    expect(out.cards).toEqual({ a: 1, updated_at: NOW })
    expect(out.daily).toEqual({ b: 2, updated_at: NOW })
    expect(out.checkins).toEqual({ updated_at: NOW })
    // 段间共用一个时间戳 —— 否则合并时会互相踩
    const stamps = [out.cards, out.daily, out.checkins].map(
      (s) => (s as { updated_at: number }).updated_at,
    )
    expect(new Set(stamps).size).toBe(1)
  })

  it('已有**数字**时间戳时保留调用方的值（迁移 / 特殊场景要能指定）', () => {
    const out = stampSections({ cards: { updated_at: 42, a: 1 } }, NOW)
    expect((out.cards as { updated_at: number }).updated_at).toBe(42)
  })

  it('非数字的 updated_at 会被覆盖（服务端不认字符串时间戳）', () => {
    const out = stampSections({ cards: { updated_at: '2026-12-14' as unknown as number } }, NOW)
    expect((out.cards as { updated_at: number }).updated_at).toBe(NOW)
  })

  it('**不改入参**，且段是浅拷贝（原始对象与键序都不动）', () => {
    const original = { cards: { b: 2, a: 1 }, daily: { x: 1 } }
    const snapshot = JSON.parse(JSON.stringify(original))
    const out = stampSections(original, NOW)
    expect(original).toEqual(snapshot)
    expect(out.cards).not.toBe(original.cards)
    expect(Object.keys(out.cards as object)).toEqual(['b', 'a', 'updated_at'])
  })

  it('数组与标量原样透传，不被盖戳（`attempts` 这种数组段不参与 newer-wins）', () => {
    const out = stampSections(
      {
        attempts: [{ qid: 'a' }],
        settings: 3,
        nothing: null,
      },
      NOW,
    )
    expect(out.attempts).toEqual([{ qid: 'a' }])
    expect(out.settings).toBe(3)
    expect(out.nothing).toBeNull()
  })

  it('空对象 / 缺省输入不炸，返回空对象', () => {
    expect(stampSections({}, NOW)).toEqual({})
    expect(stampSections(undefined as unknown as Record<string, never>, NOW)).toEqual({})
  })
})

describe('stripNonWritableSections', () => {
  it('剥掉 attempts（ADR-007 已把它从 blob 退役），其余段保留', () => {
    const out = stripNonWritableSections({
      attempts: [{ qid: 'x' }],
      cards: { a: 1 },
    })
    expect(out).not.toHaveProperty('attempts')
    expect(out.cards).toEqual({ a: 1 })
  })
})
