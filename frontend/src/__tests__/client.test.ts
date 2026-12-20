/**
 * client —— 唯一 HTTP 出口的错误分档（401 / 409 / 429 / 503）与自评通道识别。
 *
 * 这组用例的价值不在"能调到"，而在**分档不许漂**：
 * 展示层按 `ApiError.kind` 决定文案与可恢复性，一旦某一档被漏接成 `http`，
 * 用户的症状就是"出错但看不出为什么"，而代码里看起来一切正常。
 */

import { afterEach, describe, expect, it, vi } from 'vitest'
import { api, ApiError, queryKeys, stripNonWritableSections } from '../api/client'
import { isAutoJudgedType, isPending, isSelfAssessedType, SELF_ASSESSED_TYPES } from '../api/types'

/** 造一个最小 Response 替身（不依赖 jsdom/undici 的 Response 实现）。 */
function fakeResponse(status: number, body: unknown) {
  return {
    ok: status >= 200 && status < 300,
    status,
    text: async () => (body === undefined ? '' : JSON.stringify(body)),
  } as unknown as Response
}

const fetchMock = vi.fn()

function stubFetch(impl: (url: string, init?: RequestInit) => Promise<Response>) {
  fetchMock.mockReset()
  fetchMock.mockImplementation(impl)
  vi.stubGlobal('fetch', fetchMock)
}

afterEach(() => {
  vi.unstubAllGlobals()
})

describe('错误分档', () => {
  it('401 → unauthorized（未登录是可读状态，不是"故障"）', async () => {
    stubFetch(async () => fakeResponse(401, { error: 'unauthorized' }))
    const err = await api.getKp().catch((e: unknown) => e)
    expect(err).toBeInstanceOf(ApiError)
    const apiErr = err as ApiError
    expect(apiErr.kind).toBe('unauthorized')
    expect(apiErr.status).toBe(401)
    expect(apiErr.code).toBe('unauthorized')
    expect(apiErr.message).toContain('/setup')
    expect(apiErr.retryable).toBe(false)
  })

  it('409 → conflict，且把服务端最新 blob 挂到 `.latest` 上（供上层重放）', async () => {
    const latest = { server_version: 7, data: { cards: { updated_at: 1 } } }
    stubFetch(async () => fakeResponse(409, { error: 'conflict', latest }))
    const err = (await api.putState({ cards: { a: 1 } }, 3).catch((e: unknown) => e)) as ApiError
    expect(err.kind).toBe('conflict')
    expect(err.status).toBe(409)
    expect(err.latest).toEqual(latest)
    expect(err.retryable).toBe(false)
  })

  it('429 → rate_limited，且**不可重试**（自动重试会一直踩住限速窗口）', async () => {
    stubFetch(async () => fakeResponse(429, { error: 'rate_limited' }))
    const err = (await api.getDaily().catch((e: unknown) => e)) as ApiError
    expect(err.kind).toBe('rate_limited')
    expect(err.code).toBe('rate_limited')
    expect(err.retryable).toBe(false)
  })

  it('503 → db_busy，且**可重试**（"稍后重试"是服务端的契约）', async () => {
    stubFetch(async () => fakeResponse(503, { error: 'locked', message: '数据库忙（写锁未释放）' }))
    const err = (await api.getAttempts().catch((e: unknown) => e)) as ApiError
    expect(err.kind).toBe('db_busy')
    expect(err.retryable).toBe(true)
    // 服务端给了 message 就用它，别让用户看通用文案
    expect(err.message).toContain('写锁')
  })

  it('5xx 其它 → server，且**不可重试**（结构性故障重试不会好，ADR-030）', async () => {
    stubFetch(async () => fakeResponse(500, { error: 'internal' }))
    const err = (await api.getState().catch((e: unknown) => e)) as ApiError
    expect(err.kind).toBe('server')
    expect(err.retryable).toBe(false)
  })

  it('400 → bad_request，并带出业务错误码（module 的 ValueError 走这条）', async () => {
    stubFetch(async () =>
      fakeResponse(400, { error: 'malformed_request', message: 'note 最多 500 字' }),
    )
    const err = (await api
      .feedbackFile({ qid: 'lin.det.1', kind: 'stem' })
      .catch((e: unknown) => e)) as ApiError
    expect(err.kind).toBe('bad_request')
    expect(err.code).toBe('malformed_request')
    expect(err.message).toBe('note 最多 500 字')
  })

  it('fetch 本身抛异常（离线 / bridge 没起）→ network，status 记 0', async () => {
    stubFetch(async () => {
      throw new TypeError('Failed to fetch')
    })
    const err = (await api.getKp().catch((e: unknown) => e)) as ApiError
    expect(err.kind).toBe('network')
    expect(err.status).toBe(0)
    expect(err.retryable).toBe(true)
  })

  it('非 JSON 响应体不会让解析炸掉（保留 _raw 供排障）', async () => {
    stubFetch(
      async () =>
        ({
          ok: false,
          status: 500,
          text: async () => '<html>bad gateway</html>',
        }) as unknown as Response,
    )
    const err = (await api.getKp().catch((e: unknown) => e)) as ApiError
    expect(err.kind).toBe('server')
    expect(err.body).toEqual({ _raw: '<html>bad gateway</html>' })
  })
})

describe('请求形态', () => {
  it('带 credentials: same-origin（不带就等于没登录）', async () => {
    stubFetch(async () => fakeResponse(200, { schemaVersion: 1, items: [] }))
    await api.getKp()
    const init = fetchMock.mock.calls[0]?.[1] as RequestInit | undefined
    expect(init?.credentials).toBe('same-origin')
    expect(init?.method).toBe('GET')
  })

  it('putState：先剥 attempts、再统一盖时间戳（ADR-007 + ADR-028）', async () => {
    stubFetch(async () => fakeResponse(200, { server_version: 2, data: {} }))
    await api.putState({ attempts: [{ qid: 'x' }], cards: { a: 1 } }, -1)
    const init = fetchMock.mock.calls[0]?.[1] as RequestInit
    const body = JSON.parse(String(init.body)) as {
      base_version: number
      data: Record<string, unknown>
    }
    expect(body.base_version).toBe(-1)
    expect(body.data).not.toHaveProperty('attempts')
    expect(body.data.cards).toMatchObject({ a: 1 })
    expect(typeof (body.data.cards as { updated_at: number }).updated_at).toBe('number')
  })

  it('qbankList 全量透传筛选参数（不写死白名单 —— ADR-017 的教训）', async () => {
    stubFetch(async () =>
      fakeResponse(200, { schemaVersion: 1, subjects: [], groups: [], items: [], counts: {} }),
    )
    await api.qbankList({ subject: 'linear', chapter: '第八章 行列式', difficulty: 2, done: false })
    const url = String(fetchMock.mock.calls[0]?.[0])
    expect(url).toContain('subject=linear')
    expect(url).toContain(encodeURIComponent('第八章 行列式'))
    expect(url).toContain('difficulty=2')
    expect(url).toContain('done=false')
    // 空值不进查询串
    expect(url).not.toContain('undefined')
  })

  it('feedbackFile 本地先拦超长 note（不让用户白等一次往返）', async () => {
    stubFetch(async () => fakeResponse(200, {}))
    const long = 'x'.repeat(501)
    const err = (await api
      .feedbackFile({ qid: 'a', kind: 'other', note: long })
      .catch((e: unknown) => e)) as ApiError
    expect(err).toBeInstanceOf(ApiError)
    expect(err.kind).toBe('bad_request')
    expect(fetchMock).not.toHaveBeenCalled()
  })
})

describe('queryKeys', () => {
  it('同参数得到同一把键（invalidation 才不会失手）', () => {
    expect(queryKeys.qbankList({ subject: 'linear' })).toEqual(
      queryKeys.qbankList({ subject: 'linear' }),
    )
    expect(queryKeys.attempts({ days: 30 })).toEqual(['attempts', 30, 200])
    expect(queryKeys.qbankDetail('lin.det.1')).toEqual(['qbank', 'detail', 'lin.det.1'])
  })
})

describe('类型判别函数', () => {
  it('四种"机器判不了"的类型都走自评通道', () => {
    expect([...SELF_ASSESSED_TYPES]).toEqual(['self_report', 'symbolic', 'interval', 'set'])
    for (const t of SELF_ASSESSED_TYPES) {
      expect(isSelfAssessedType(t)).toBe(true)
      expect(isAutoJudgedType(t)).toBe(false)
    }
  })

  it('自动判定的三种不算自评', () => {
    for (const t of ['rational', 'vector', 'matrix'] as const) {
      expect(isSelfAssessedType(t)).toBe(false)
      expect(isAutoJudgedType(t)).toBe(true)
    }
  })

  it('三态读取：null 是**待自评**，绝不是 false', () => {
    expect(isPending(null)).toBe(true)
    expect(isPending(false)).toBe(false)
    expect(isPending(true)).toBe(false)
  })
})

describe('stripNonWritableSections', () => {
  it('只剥 attempts，其余段原样保留（且不改入参）', () => {
    const input = { attempts: [1], daily: { updated_at: 1 } }
    const out = stripNonWritableSections(input)
    expect(out).not.toHaveProperty('attempts')
    expect(input).toHaveProperty('attempts')
  })
})

describe('ADR-071 · 每日题单的考纲参数（?exam=）', () => {
  it('getDaily() 不带参数 ⇒ URL 里没有 exam（老调用方零改动）', async () => {
    const urls: string[] = []
    stubFetch(async (url) => {
      urls.push(url)
      return fakeResponse(200, { server_version: 1, daily: null, plan: null, questions: [] })
    })
    await api.getDaily()
    expect(urls[0]).toBe('/api/daily')
  })

  it('getDaily("math2") ⇒ /api/daily?exam=math2', async () => {
    const urls: string[] = []
    stubFetch(async (url) => {
      urls.push(url)
      return fakeResponse(200, { server_version: 1, daily: null, plan: null, questions: [] })
    })
    await api.getDaily('math2')
    expect(urls[0]).toBe('/api/daily?exam=math2')
  })

  it('queryKeys.daily(exam) 把轨道放进键里（换轨道必须重排，不能吃上一个轨道的缓存）', () => {
    expect(queryKeys.daily('math1')).not.toEqual(queryKeys.daily('math2'))
    expect(queryKeys.daily()).toEqual(['daily', null])
  })
})
