/**
 * blobSync —— 写面的四条纪律（ADR-035），每条都对应一种**静默丢数据**的形态：
 *   ① 只上行改动段（不碰 attempts / settings）；
 *   ② `updated_at` 严格单调（服务端 `a <= b` 即丢）；
 *   ③ 409 用 `latest.server_version` 合并后重放**一次**；
 *   ④ `merge_report.stale` ⇒ `status = 'stale'`，不是 `'synced'`。
 */

import { describe, expect, it, vi } from 'vitest'
import type { BlobData, BlobEnvelope, BlobSection, PlanMeta } from '../api/types'
import {
  SyncEngine,
  allQuizDone,
  markQuizDone,
  mergeSection,
  nextUpdatedAt,
  reconcileDaily,
  syncStatusLabel,
  touchSection,
  unionIds,
  type DailySection,
  type SyncEngineOptions,
  type SyncNotice,
  type WritableSection,
} from '../state/blobSync'

/** 造响应；`merge_report` 不在 `BlobEnvelope` 的声明里（它是"只在真发生事时出现"的可选键）。 */
function envelope(version: number, data: BlobData, report?: { stale?: string[] }): BlobEnvelope {
  const base = { server_version: version, data }
  return (report ? { ...base, merge_report: report } : base) as unknown as BlobEnvelope
}

type PutFn = (data: BlobData, baseVersion: number) => Promise<BlobEnvelope>
type GetFn = () => Promise<BlobEnvelope>

function engineWith(overrides: {
  get?: GetFn
  put?: PutFn
  now?: number
  notices?: SyncNotice[]
}): SyncEngine {
  const options: SyncEngineOptions = {
    getState: overrides.get ?? (async () => envelope(0, {})),
    putState: overrides.put ?? (async (_data, base) => envelope(base + 1, {})),
    debounceMs: 0,
    now: () => overrides.now ?? 1000,
  }
  if (overrides.notices) options.onNotice = (notice) => overrides.notices!.push(notice)
  return new SyncEngine(options)
}

function lastCall<T>(fn: { mock: { calls: unknown[][] } }): T {
  return fn.mock.calls[fn.mock.calls.length - 1] as T
}

describe('时间戳：严格单调（ADR-028 / 服务端 a <= b 即丢）', () => {
  it('同一毫秒内连盖两次，第二次严格更大', () => {
    const section: BlobSection = { quizDoneIds: ['a'] }
    const first = touchSection(section, 0, 5000)
    const second = touchSection(first, first.updated_at, 5000)
    expect(first.updated_at).toBe(5000)
    expect(second.updated_at).toBe(5001)
    expect(second.updated_at).toBeGreaterThan(first.updated_at)
    // 不改入参（引擎会把同一个对象反复盖上）
    expect(section.updated_at).toBeUndefined()
  })

  it('nextUpdatedAt 对缺失 / 非法 / 落后 的 prev 都给出安全值', () => {
    expect(nextUpdatedAt(undefined, 7000)).toBe(7000)
    expect(nextUpdatedAt(null, 7000)).toBe(7000)
    expect(nextUpdatedAt(Number.NaN, 7000)).toBe(7000)
    expect(nextUpdatedAt(7000, 7000)).toBe(7001) // 相等也要前进
    expect(nextUpdatedAt(9000, 7000)).toBe(9001) // 时钟回拨时仍前进
  })

  it('引擎连推两次（now 不变）⇒ 第二次 PUT 的时间戳仍大于第一次', async () => {
    const put = vi.fn<PutFn>(async (_data, base) => envelope(base + 1, { daily: { updated_at: 0 } }))
    const engine = engineWith({
      get: async () => envelope(1, { daily: { updated_at: 10, quizDoneIds: [] } }),
      put,
      now: 4_000_000,
    })
    await engine.start()

    engine.mutate('daily', () => ({ quizDoneIds: ['a'] }))
    await engine.flush()
    engine.mutate('daily', () => ({ quizDoneIds: ['a', 'b'] }))
    await engine.flush()

    const first = (put.mock.calls[0]?.[0].daily as BlobSection).updated_at
    const second = (put.mock.calls[1]?.[0].daily as BlobSection).updated_at
    expect(typeof first).toBe('number')
    expect(second as number).toBeGreaterThan(first as number)
  })
})

describe('局部 PUT：只发改动段，绝不发 attempts / settings', () => {
  it('改了 daily 就只发 daily，基准版本取本地已知版本', async () => {
    const put = vi.fn<PutFn>(async (_data, base) => envelope(base + 1, { daily: { updated_at: 1 } }))
    const engine = engineWith({
      get: async () => envelope(3, {
        daily: { updated_at: 10, quizIds: ['q1'], quizDoneIds: [] },
        settings: { updated_at: 1, examDate: '2026-12-20' },
        attempts: [],
        cards: { updated_at: 2 },
      }),
      put,
      now: 20_000,
    })
    await engine.start()

    engine.mutate('daily', (current) => markQuizDone(current as DailySection, 'q1'))
    await engine.flush()

    expect(put).toHaveBeenCalledTimes(1)
    const [data, baseVersion] = lastCall<[BlobData, number]>(put)
    expect(Object.keys(data)).toEqual(['daily'])
    expect(data).not.toHaveProperty('attempts')
    expect(data).not.toHaveProperty('settings')
    expect(baseVersion).toBe(3)
    expect((data.daily as BlobSection).updated_at as number).toBeGreaterThan(10)
  })

  it('白名单之外的段即使绕过类型也发不出去', async () => {
    const put = vi.fn<PutFn>(async (_data, base) => envelope(base + 1, {}))
    const engine = engineWith({ put })
    await engine.start()

    engine.mutate('attempts' as unknown as WritableSection, () => ({ a: 1 }))
    engine.mutate('settings' as unknown as WritableSection, () => ({ examDate: '2026-12-20' }))
    await engine.flush()

    expect(put).not.toHaveBeenCalled()
    expect(engine.getSnapshot().pending).toEqual([])
  })
})

describe('409 冲突：以 latest.server_version 合并后重放一次', () => {
  it('时间戳与 quizDoneIds 都按并集合并，基准版本换成服务端最新版本', async () => {
    const latest = envelope(9, {
      daily: { updated_at: 500, quizIds: ['q1', 'q2'], quizDoneIds: ['q2'] },
    })
    const conflict = Object.assign(new Error('base_version 不匹配'), { kind: 'conflict', latest })
    const put = vi.fn<PutFn>()
    put.mockRejectedValueOnce(conflict)
    put.mockResolvedValueOnce(envelope(10, {
      daily: { updated_at: 1001, quizIds: ['q1', 'q2'], quizDoneIds: ['q2', 'q1'] },
    }))

    const engine = engineWith({
      get: async () => envelope(3, { daily: { updated_at: 100, quizIds: ['q1', 'q2'], quizDoneIds: [] } }),
      put,
      now: 1000,
    })
    await engine.start()

    engine.mutate('daily', (current) => markQuizDone(current as DailySection, 'q1'))
    await engine.flush()

    expect(put).toHaveBeenCalledTimes(2)
    const [replayedData, replayedBase] = lastCall<[BlobData, number]>(put)
    expect(replayedBase).toBe(9) // ← latest.server_version
    const replayed = replayedData.daily as BlobSection
    expect(replayed.quizDoneIds).toEqual(['q2', 'q1']) // 服务端在前，我方新增续后
    expect(replayed.updated_at as number).toBeGreaterThan(500)

    const snapshot = engine.getSnapshot()
    expect(snapshot.status).toBe('synced')
    expect(snapshot.serverVersion).toBe(10)
  })

  it('重放仍冲突 ⇒ 状态切 conflict（不无限重试）', async () => {
    const latest = envelope(9, { daily: { updated_at: 500, quizDoneIds: [] } })
    const conflict = () => Object.assign(new Error('conflict'), { kind: 'conflict', latest })
    const put = vi.fn<PutFn>()
    put.mockRejectedValueOnce(conflict())
    put.mockRejectedValueOnce(conflict())

    const engine = engineWith({
      get: async () => envelope(3, { daily: { updated_at: 100, quizDoneIds: [] } }),
      put,
      now: 1000,
    })
    await engine.start()
    engine.mutate('daily', () => ({ quizDoneIds: ['q1'] }))
    await engine.flush()

    expect(put).toHaveBeenCalledTimes(2)
    expect(engine.getSnapshot().status).toBe('conflict')
  })
})

describe('merge_report.stale：状态是 stale，绝不静默报"已同步"', () => {
  it('把 stale 段记进快照、状态切 stale，并抛一条 warn 提示', async () => {
    const notices: SyncNotice[] = []
    const put = vi.fn<PutFn>(async () => envelope(5, { daily: { updated_at: 9_999_999, quizDoneIds: [] } }, { stale: ['daily'] }))
    const engine = engineWith({
      get: async () => envelope(4, { daily: { updated_at: 5, quizDoneIds: [] } }),
      put,
      now: 1000,
      notices,
    })
    await engine.start()
    engine.mutate('daily', () => ({ quizDoneIds: ['q1'] }))
    await engine.flush()

    const snapshot = engine.getSnapshot()
    expect(snapshot.status).toBe('stale')
    expect(snapshot.staleSections).toEqual(['daily'])
    expect(syncStatusLabel(snapshot.status, snapshot.serverVersion)).toBe('未收下')
    expect(notices).toHaveLength(1)
    expect(notices[0]?.tone).toBe('warn')
    expect(notices[0]?.message).toContain('daily')
  })
})

describe('失败分档：离线 / 未登录 各自的状态', () => {
  it('network ⇒ offline，且待写段留在队列里等着重推', async () => {
    const put = vi.fn<PutFn>().mockRejectedValue(Object.assign(new Error('连不上'), { kind: 'network' }))
    const engine = engineWith({
      get: async () => envelope(1, { daily: { updated_at: 1, quizDoneIds: [] } }),
      put,
      now: 1000,
    })
    await engine.start()
    engine.mutate('daily', () => ({ quizDoneIds: ['q1'] }))
    await engine.flush()

    expect(engine.getSnapshot().status).toBe('offline')
    expect(engine.getSnapshot().pending).toEqual(['daily'])
  })

  it('首屏 401 ⇒ unauth', async () => {
    const engine = engineWith({
      get: async () => {
        throw Object.assign(new Error('未登录'), { kind: 'unauthorized' })
      },
    })
    await engine.start()
    expect(engine.getSnapshot().status).toBe('unauth')
  })
})

describe('今日题单对齐（ADR-027）与收敛性', () => {
  const plan: PlanMeta = {
    active: true,
    day: '2026-12-14',
    revision: 7,
    count: 2,
    rationale: '先补行列式再上特征值',
  }

  it('跨天新建；再对齐必须是 changed=false（否则界面自激）', () => {
    const first = reconcileDaily(null, plan, ['q1', 'q2'], '2026-12-14')
    expect(first.created).toBe(true)
    expect(first.daily).toMatchObject({
      date: '2026-12-14',
      quizIds: ['q1', 'q2'],
      planRevision: 7,
      planActive: true,
      quizDoneIds: [],
    })

    const again = reconcileDaily(first.daily, plan, ['q1', 'q2'], '2026-12-14')
    expect(again.changed).toBe(false)
    expect(again.daily).toBe(first.daily) // 同一个引用：调用方据此判断"别上行"
  })

  it('agent 中午排了题（revision 变）⇒ 换题号与顺序；plan 被撤 ⇒ 回兜底', () => {
    const base = reconcileDaily(null, { ...plan, active: false, revision: 0, count: 0 }, ['q1'], '2026-12-14')
    expect(base.daily.planActive).toBe(false)

    const bumped = reconcileDaily(base.daily, plan, ['q2', 'q1'], '2026-12-14')
    expect(bumped.changed).toBe(true)
    expect(bumped.daily.quizIds).toEqual(['q2', 'q1']) // 服务端给的顺序，不自己再抽
    expect(bumped.daily.planRevision).toBe(7)

    const revoked = reconcileDaily(bumped.daily, { ...plan, active: false, revision: 0 }, ['q9'], '2026-12-14')
    expect(revoked.changed).toBe(true)
    expect(revoked.daily.planActive).toBe(false)
    expect(revoked.daily.planRevision).toBe(0)
    expect(revoked.daily.quizIds).toEqual(['q9'])
  })

  it('markQuizDone 幂等；allQuizDone 要求 quizIds 非空', () => {
    const once = markQuizDone({ quizIds: ['q1', 'q2'], quizDoneIds: [] }, 'q1')
    const twice = markQuizDone(once, 'q1')
    expect(twice).toBe(once)
    expect(once.quizDoneIds).toEqual(['q1'])
    expect(allQuizDone({ quizIds: ['q1'], quizDoneIds: ['q1'] })).toBe(true)
    expect(allQuizDone({ quizIds: ['q1', 'q2'], quizDoneIds: ['q1'] })).toBe(false)
    // 空题单不算"全做完"（否则题库为空的那天打开页面就自动打卡）
    expect(allQuizDone({ quizIds: [], quizDoneIds: [] })).toBe(false)
  })
})

describe('合并原语', () => {
  it('unionIds 保持先出现者在前、去重、忽略非字符串', () => {
    expect(unionIds(['a', 'b'], ['b', 'c'])).toEqual(['a', 'b', 'c'])
    expect(unionIds(null, ['x'])).toEqual(['x'])
    expect(unionIds(['a', 1, null, 'a'], [])).toEqual(['a'])
  })

  it('checkins 按天合并：tasksDone 取"或"、minutes 取大（打过的卡不会被抹掉）', () => {
    const merged = mergeSection(
      'checkins',
      { '2026-12-14': { minutes: 12, tasksDone: false }, '2026-12-15': { minutes: 5 } },
      { '2026-12-14': { minutes: 40, tasksDone: true }, '2026-12-13': { minutes: 31 } },
    )
    expect(merged['2026-12-14']).toEqual({ minutes: 40, tasksDone: true })
    expect(merged['2026-12-15']).toEqual({ minutes: 5 })
    expect(merged['2026-12-13']).toEqual({ minutes: 31 })
  })

  it('cards 按 key 合并：两边都有时取时间戳新的，同刻我方优先', () => {
    const mine = { c1: { updated_at: 5, due: 'm' }, c2: { updated_at: 99, due: 'm' } }
    const theirs = { c1: { updated_at: 9, due: 't' }, c3: { due: 't' } }
    const merged = mergeSection('cards', mine, theirs)
    expect((merged.c1 as { due: string }).due).toBe('t') // 服务端更新
    expect((merged.c2 as { due: string }).due).toBe('m') // 我方更新
    expect(merged.c3).toEqual({ due: 't' }) // 只服务端有
  })
})

describe('设置段：`pushSettings`（ADR-063）', () => {
  it('走自己的端点写、采纳返回的版本，并把 settings 落到快照里', async () => {
    const putSettings = vi.fn(async (settings: Record<string, unknown>, base: number) =>
      envelope(base + 1, { settings: settings as BlobSection }),
    )
    const engine = new SyncEngine({
      getState: async () => envelope(5, {}),
      putState: vi.fn(async () => envelope(99, {})),
      putSettings,
      now: () => 1000,
    })
    await engine.start()

    const ok = await engine.pushSettings({ dailyNew: 3 })

    expect(ok).toBe(true)
    expect(putSettings).toHaveBeenCalledWith({ dailyNew: 3 }, 5)
    expect(engine.getSnapshot().serverVersion).toBe(6)
    expect((engine.getData().settings as Record<string, unknown>).dailyNew).toBe(3)
  })

  it('409（另一台设备刚写过）⇒ 用 latest 的版本号重放一次', async () => {
    const putSettings = vi
      .fn()
      .mockRejectedValueOnce(
        Object.assign(new Error('conflict'), {
          kind: 'conflict',
          status: 409,
          latest: envelope(42, {}),
        }),
      )
      .mockResolvedValueOnce(envelope(43, { settings: { dailyNew: 4 } as BlobSection }))
    const engine = new SyncEngine({
      getState: async () => envelope(7, {}),
      putState: vi.fn(async () => envelope(99, {})),
      putSettings,
      now: () => 1000,
    })
    await engine.start()

    const ok = await engine.pushSettings({ dailyNew: 4 })

    expect(ok).toBe(true)
    expect(putSettings).toHaveBeenNthCalledWith(1, { dailyNew: 4 }, 7)
    expect(putSettings).toHaveBeenNthCalledWith(2, { dailyNew: 4 }, 42)
    expect(engine.getSnapshot().serverVersion).toBe(43)
  })

  it('没有注入 `putSettings` 的引擎 ⇒ 老实返回 false（不假装写成功）', async () => {
    const engine = new SyncEngine({
      getState: async () => envelope(0, {}),
      putState: vi.fn(async () => envelope(1, {})),
    })
    expect(await engine.pushSettings({ dailyNew: 2 })).toBe(false)
  })
})
