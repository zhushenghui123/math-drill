/**
 * `coach/transport.ts` 的**加固判据**（迁入研数控制台时新增）。
 *
 * 这份文件只测三件在"独立站"时代不存在、合并之后必然出现的事：
 *
 * ① **所有请求都走 `/coach-api/*`** —— 同源还有研数自己的 `/api/*`，
 *    串过去的表现是"教练界面里弹出研数的报错"，而且不会有任何报错指向真正的错。
 * ② **SSE 遇 401/403/重定向/HTML 登录页 → 0 次重连** —— 老实现把它们当
 *    "网络抖动"，指数退避重连 6 次（约 10 秒）后才报一个与真实原因无关的网络
 *    错误。合并后这条路径会被 Authelia 频繁触发（会话过期、不是本人）。
 * ③ **JSON 请求遇重定向 / 登录页 → 结构化 `CoachAuthError`** —— 而不是
 *    "Unexpected token <" 这种把登录页当 JSON 解析出来的谜语。
 */

import { describe, expect, it, vi } from 'vitest'

import {
  COACH_API_PREFIX,
  CoachAuthError,
  cancelRun,
  createSession,
  decideApproval,
  deleteSession,
  getAuthStatus,
  getMeta,
  getSession,
  listAttempts,
  listMessages,
  listSessions,
  login,
  logout,
  patchSession,
  submitRun,
  subscribeRunEvents,
  type CoachAuthFailureKind,
} from '../transport'

const tick = (ms = 30) => new Promise((r) => setTimeout(r, ms))

interface Call {
  url: string
  init: RequestInit | undefined
}

/** 装一个可编程 fetch，并记录每次调用的 URL 与 init。 */
function stubFetch(handler: (url: string, init?: RequestInit) => Response | Promise<Response>) {
  const calls: Call[] = []
  globalThis.fetch = ((input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input)
    calls.push({ url, init })
    return Promise.resolve(handler(url, init))
  }) as typeof fetch
  return calls
}

/** 造一个"重定向"响应（浏览器给的是 opaqueredirect，拿不到状态码）。 */
function opaqueRedirect(): Response {
  return {
    type: 'opaqueredirect',
    status: 0,
    ok: false,
    headers: new Headers(),
    body: null,
  } as unknown as Response
}

const htmlLoginPage = (): Response =>
  new Response('<!doctype html><title>Authelia</title>', {
    status: 200,
    headers: { 'Content-Type': 'text/html; charset=utf-8' },
  })

const jsonOk = (v: unknown): Response =>
  new Response(JSON.stringify(v), {
    status: 200,
    headers: { 'Content-Type': 'application/json' },
  })

// ============================================================
// ① 前缀：一个都不能漏
// ============================================================

describe('所有请求都以 /coach-api/ 开头', () => {
  it('14 个 JSON 端点全部走前缀，且带 credentials + redirect:manual', async () => {
    const calls = stubFetch(() => jsonOk([]))
    const sig = new AbortController().signal

    await getAuthStatus(sig)
    await login('t0ken-value', sig)
    await logout(sig)
    await listSessions(sig)
    await createSession('标题', sig)
    await getSession('sess_1', sig)
    await patchSession('sess_1', '标题', sig)
    await deleteSession('sess_1', sig)
    await listMessages('sess_1', 7, sig)
    await listAttempts('sess_1', sig)
    await submitRun('sess_1', '你好', sig)
    await cancelRun('run_1', sig)
    await decideApproval('run_1', 'a1', 'allow', sig)
    await getMeta(sig)

    expect(calls.length).toBe(14)
    for (const c of calls) {
      expect(c.url.startsWith(`${COACH_API_PREFIX}/`), `漏了前缀：${c.url}`).toBe(true)
      // 研数自己的 /api/* 一个都不许碰
      expect(c.url.startsWith('/api/'), `打到研数桥上了：${c.url}`).toBe(false)
      expect(c.init?.credentials).toBe('same-origin')
      expect(c.init?.redirect).toBe('manual')
    }
    // 前缀常量本身也是纪律：它必须是单一段，不是 '/api'
    expect(COACH_API_PREFIX).toBe('/coach-api')
  })

  it('SSE 的 URL 也走前缀（并且带 after=断点）', async () => {
    const calls = stubFetch(() => {
      const enc = new TextEncoder()
      const finished = `id: 3\nevent: run_finished\ndata: ${JSON.stringify({
        type: 'run_finished',
        seq: 3,
        data: {},
      })}\n\n`
      const stream = new ReadableStream<Uint8Array>({
        start(c) {
          c.enqueue(enc.encode(finished))
          c.close()
        },
      })
      return new Response(stream, {
        status: 200,
        headers: { 'Content-Type': 'text/event-stream' },
      })
    })

    subscribeRunEvents(
      { runId: 'run_1', after: 2 },
      { onEvent: () => {}, onStateChange: () => {} },
    )
    await tick()

    expect(calls.length).toBe(1)
    expect(calls[0]?.url.startsWith(`${COACH_API_PREFIX}/runs/run_1/events`)).toBe(true)
    expect(calls[0]?.url).toContain('after=2')
    expect(calls[0]?.init?.credentials).toBe('same-origin')
    expect(calls[0]?.init?.redirect).toBe('manual')
  })
})

// ============================================================
// ② SSE：不该重连的四种形态 → 0 次重连
// ============================================================

describe('SSE 被鉴权层拦下时 0 次重连', () => {
  const cases: Array<[string, () => Response, CoachAuthFailureKind]> = [
    ['401', () => new Response('{}', { status: 401 }), 'unauthorized'],
    ['403', () => new Response('{}', { status: 403 }), 'forbidden'],
    ['opaqueredirect', opaqueRedirect, 'redirect'],
    ['200 text/html', htmlLoginPage, 'login-page'],
  ]

  for (const [name, make, kind] of cases) {
    it(`${name} → 1 次请求、立即 onAuthExpired(${kind})、不进 onError`, async () => {
      const calls = stubFetch(make)
      const auth: CoachAuthFailureKind[] = []
      const errors: Error[] = []

      subscribeRunEvents(
        { runId: 'run_1', after: 0, baseDelayMs: 1, maxDelayMs: 2 },
        {
          onEvent: () => {},
          onAuthExpired: (k) => auth.push(k),
          onError: (e) => errors.push(e),
        },
      )

      await tick(60)
      expect(calls.length, `${name} 被重试了`).toBe(1)
      expect(auth).toEqual([kind])
      expect(errors).toEqual([])
    })
  }

  it('200 application/json（不是事件流）→ 1 次请求、0 次重连、进 onFatalError', async () => {
    const calls = stubFetch(
      () =>
        new Response(JSON.stringify({ detail: '挂错路由了' }), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        }),
    )
    const auth: CoachAuthFailureKind[] = []
    const errors: Error[] = []
    const fatal: Error[] = []

    subscribeRunEvents(
      { runId: 'run_1', after: 0, baseDelayMs: 1, maxDelayMs: 2 },
      {
        onEvent: () => {},
        onAuthExpired: (k) => auth.push(k),
        onError: (e) => errors.push(e),
        onFatalError: (e) => fatal.push(e),
      },
    )

    await tick(60)
    expect(calls.length).toBe(1)
    expect(auth).toEqual([])
    expect(errors).toEqual([])
    expect(fatal.length).toBe(1)
    expect(fatal[0]?.message).toContain('不是事件流')
  })

  it('200 application/json 且没接 onFatalError → 退到 onError（也不重连）', async () => {
    const calls = stubFetch(
      () => new Response('{}', { status: 200, headers: { 'Content-Type': 'application/json' } }),
    )
    const errors: Error[] = []
    subscribeRunEvents(
      { runId: 'run_1', after: 0, baseDelayMs: 1 },
      { onEvent: () => {}, onError: (e) => errors.push(e) },
    )
    await tick(60)
    expect(calls.length).toBe(1)
    expect(errors.length).toBe(1)
  })

  it('5xx 仍然是可重试的（不是把所有失败都停流）', async () => {
    const calls = stubFetch(() => new Response('boom', { status: 502 }))
    const auth: CoachAuthFailureKind[] = []

    subscribeRunEvents(
      { runId: 'run_1', after: 0, baseDelayMs: 1, maxDelayMs: 2, maxConsecutiveFailures: 3 },
      { onEvent: () => {}, onAuthExpired: (k) => auth.push(k) },
    )

    await tick(80)
    expect(calls.length).toBeGreaterThan(1)
    expect(auth).toEqual([])
  })

  it('没接 onAuthExpired 的调用方也不会静默死掉（退到 onError）', async () => {
    stubFetch(() => new Response('{}', { status: 403 }))
    const errors: Error[] = []
    subscribeRunEvents(
      { runId: 'run_1', after: 0, baseDelayMs: 1 },
      { onEvent: () => {}, onError: (e) => errors.push(e) },
    )
    await tick(40)
    expect(errors.length).toBe(1)
    expect(errors[0]).toBeInstanceOf(CoachAuthError)
    expect((errors[0] as CoachAuthError).kind).toBe('forbidden')
  })

  it('404 走 onError（不是 onAuthExpired）：重试无用但语义是"没有这条流"', async () => {
    const calls = stubFetch(() => new Response('{}', { status: 404 }))
    const auth: CoachAuthFailureKind[] = []
    const errors: Error[] = []
    subscribeRunEvents(
      { runId: 'run_missing', after: 0, baseDelayMs: 1 },
      { onEvent: () => {}, onAuthExpired: (k) => auth.push(k), onError: (e) => errors.push(e) },
    )
    await tick(40)
    expect(calls.length).toBe(1)
    expect(auth).toEqual([])
    expect(errors.length).toBe(1)
  })
})

// ============================================================
// ③ JSON 请求：三种"其实没到后端" → CoachAuthError
// ============================================================

describe('JSON 请求的鉴权失败是结构化错误', () => {
  it('opaqueredirect → CoachAuthError(redirect)', async () => {
    stubFetch(opaqueRedirect)
    await expect(listSessions()).rejects.toMatchObject({
      name: 'CoachAuthError',
      kind: 'redirect',
    })
  })

  it('302（Node 侧 manual 的形态）→ CoachAuthError(redirect)', async () => {
    stubFetch(
      () =>
        new Response('', {
          status: 302,
          headers: { Location: 'https://math.zhu2006.xyz/authelia' },
        }),
    )
    await expect(getMeta()).rejects.toMatchObject({ kind: 'redirect', status: 302 })
  })

  it('200 + text/html → CoachAuthError(login-page)（**不是** JSON 解析谜语）', async () => {
    stubFetch(htmlLoginPage)
    const err = await listSessions().catch((e: unknown) => e)
    expect(err).toBeInstanceOf(CoachAuthError)
    expect((err as CoachAuthError).kind).toBe('login-page')
    expect(String((err as Error).message)).not.toContain('Unexpected token')
  })

  it('401 / 403 → CoachAuthError（带上后端 detail，便于界面区分）', async () => {
    stubFetch(
      () =>
        new Response(JSON.stringify({ detail: '代理身份不符' }), {
          status: 403,
          headers: { 'Content-Type': 'application/json' },
        }),
    )
    const err = await createSession('x').catch((e: unknown) => e)
    expect(err).toBeInstanceOf(CoachAuthError)
    expect((err as CoachAuthError).kind).toBe('forbidden')
    expect((err as Error).message).toBe('代理身份不符')
  })

  it('正常 JSON 仍然照旧返回（加固没有把成功路径也判死）', async () => {
    stubFetch(() => jsonOk({ model: 'm', context_window: null, context_source: 'unknown', system_prompt_chars: 1, tool_schema_chars: 2 }))
    const meta = await getMeta()
    expect(meta.model).toBe('m')
  })

  it('409 仍然是 ApiError 带 conflict（不是 CoachAuthError）', async () => {
    stubFetch(
      () =>
        new Response(JSON.stringify({ detail: '已有活跃 Run', active_run_id: 'run_9' }), {
          status: 409,
          headers: { 'Content-Type': 'application/json' },
        }),
    )
    const err = await submitRun('sess_1', 'x').catch((e: unknown) => e)
    expect(err).not.toBeInstanceOf(CoachAuthError)
    expect((err as { status?: number }).status).toBe(409)
  })
})

// 防止 vi 未使用（保留 stub 能力给后续用例）
void vi
