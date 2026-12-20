/**
 * CoachPage / CoachProvider / AppShell 的**行为**集成测试。
 *
 * 这一组钉的都是"接错线就整块功能废掉"的地方：
 *   ① 开关门控：`VITE_COACH_ENABLED=1` 才有第 6 项导航（否则 5 项）；
 *   ② **懒启动**：没进教练页 ⇒ `/coach-api/*` 一个请求都不发；
 *   ③ 三种门面（无权 / 口令 / 登录态失效）长得完全不一样 —— 尤其"无权"**没有**口令框；
 *   ④ HashRouter 深链：只建会话 + 预填，**submitRun 调用 0 次**（计费型 CSRF 红线）；
 *   505 切路由保活：切到题库再切回来，SSE 没被 stop、审批卡片还在、侧栏有提示点；
 *   ⑥ `notice` 点 ✕ 立刻消失（`store.notice === null`）。
 */

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act, fireEvent, screen, waitFor } from '@testing-library/react'
import { render } from '@testing-library/react'
import { StrictMode } from 'react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { Link, MemoryRouter, Route, Routes, useLocation } from 'react-router-dom'

import { BlobSyncProvider } from '../../state/blobSync'
import { CoachProvider } from '../CoachProvider'
import AppShell from '../../components/layout/AppShell'
import CoachPage from '../../pages/CoachPage'
import { makeQueryClient } from '../../test/harness'

// ============================================================
// 装置：可控的 fetch 桩
// ============================================================

interface Call {
  url: string
  init?: RequestInit
}

const json = (v: unknown, status = 200): Response =>
  new Response(JSON.stringify(v), {
    status,
    headers: { 'Content-Type': 'application/json' },
  })

/** 一条永不结束的 SSE 流（用来验"切路由时它没被 stop"）。 */
function openSse(frames: string[]): Response {
  const enc = new TextEncoder()
  const stream = new ReadableStream<Uint8Array>({
    start(controller) {
      for (const f of frames) controller.enqueue(enc.encode(f))
      // ⚠️ 故意不 close：这个流保持打开 ⇒ 组件如果被卸载并 stop()，
      //    signal 会 abort（由调用方在 fetch 桩里记下来）。
    },
  })
  return new Response(stream, {
    status: 200,
    headers: { 'Content-Type': 'text/event-stream' },
  })
}

type Route = (call: Call) => Response | Promise<Response> | undefined

function stubFetch(routes: Route[]): Call[] {
  const calls: Call[] = []
  globalThis.fetch = ((input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input)
    const call = { url, init }
    calls.push(call)
    for (const r of routes) {
      const res = r(call)
      if (res !== undefined) return Promise.resolve(res)
    }
    // 兜底：blobSync / 其它研数请求 —— 给一个空 JSON，别让它们抛
    return Promise.resolve(json({}))
  }) as typeof fetch
  return calls
}

const coachCalls = (calls: Call[]): Call[] =>
  calls.filter((c) => c.url.includes('/coach-api'))

/**
 * 把页面渲染在 `CoachProvider` + `AppShell` 里（= 生产结构的最小复刻）。
 *
 * `probe` 用来放跳转链接（"切到题库/切回教练"）与 `location.search` 观测点。
 */
function renderCoach(opts: {
  route: string
  withShell?: boolean
  probe?: boolean
  strict?: boolean
}) {
  const queryClient: QueryClient = makeQueryClient()
  const withShell = opts.withShell !== false

  function LocationProbe(): React.JSX.Element {
    const loc = useLocation()
    return <div data-testid="loc">{`${loc.pathname}${loc.search}`}</div>
  }

  const inner = (
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={[opts.route]}>
        <BlobSyncProvider debounceMs={0}>
          <CoachProvider>
            {opts.probe === true ? (
              <>
                <Link to="/qbank">去题库</Link>
                <Link to="/coach">回教练</Link>
                <Link to="/coach?qid=lin.det.05ea&action=explain">带题号进教练</Link>
                <LocationProbe />
              </>
            ) : null}
            {withShell ? (
              <AppShell>
                <Routes>
                  <Route path="/coach" element={<CoachPage />} />
                  <Route path="/qbank" element={<div data-testid="qbank-page">题库</div>} />
                </Routes>
              </AppShell>
            ) : (
              <Routes>
                <Route path="/coach" element={<CoachPage />} />
                <Route path="/qbank" element={<div data-testid="qbank-page">题库</div>} />
              </Routes>
            )}
          </CoachProvider>
        </BlobSyncProvider>
      </MemoryRouter>
    </QueryClientProvider>
  )
  // ⚠️ StrictMode 会双跑 effect（挂载 → 清理 → 再挂载）—— 用它专门验
  //    "深链只建一个会话"那条护栏。
  const tree = opts.strict === true ? <StrictMode>{inner}</StrictMode> : inner
  return { ...render(tree), queryClient }
}

/**
 * 打开顶栏的「会话」下拉。
 *
 * ⚠️ 段 6 起会话列表**不再是常驻侧栏**（那条 240px 的白玻璃在强制暗色下变成
 *    中灰孤岛，见 `CoachSessionMenu` 文件头）：列表只在 popover 打开时才在 DOM 里。
 *    所以要断言/点击任何会话行，先开这个下拉。
 */
const openSessionMenu = (): void => {
  fireEvent.click(screen.getByTestId('coach-session-trigger'))
}

const AUTH_READY = { auth_required: false, authenticated: true }
const META = {
  model: 'deepseek/deepseek-v4.1-flash',
  context_window: 128000,
  context_source: 'models',
  system_prompt_chars: 400,
  tool_schema_chars: 6000,
}

/** `'/coach-api/sessions/sess_1/messages?after_seq=0'` → `'/coach-api/sessions/sess_1/messages'`。 */
const pathOf = (url: string): string => new URL(url, 'http://x').pathname

/**
 * 基础路由：auth ready + meta + 会话列表。
 *
 * ⚠️ **必须按 pathname 精确匹配**，不能用 `includes('/sessions')` ——
 *    那样 `/sessions/sess_1/messages` 会被"会话列表"那条吃走，
 *    于是 messages 变成一堆 session 对象，投影读 `msg.payload.content` 直接炸。
 *    （这条本身就是我写这份测试时踩出来的。）
 */
const baseRoutes = (auth: unknown = AUTH_READY, sessions: unknown[] = []): Route[] => [
  (c) => (pathOf(c.url) === '/coach-api/auth/status' ? json(auth) : undefined) as unknown as Response,
  (c) => (pathOf(c.url) === '/coach-api/meta' ? json(META) : undefined) as unknown as Response,
  (c) =>
    (pathOf(c.url) === '/coach-api/sessions' && (c.init?.method ?? 'GET') === 'GET'
      ? json(sessions)
      : undefined) as unknown as Response,
]

beforeEach(() => {
  vi.stubEnv('VITE_COACH_ENABLED', '1')
})

afterEach(() => {
  vi.unstubAllEnvs()
  vi.restoreAllMocks()
  document.body.innerHTML = ''
})

// ============================================================
// ① 开关门控
// ============================================================

describe('① 侧栏第 6 项受 VITE_COACH_ENABLED 控制', () => {
  it('没设开关 ⇒ 只有 5 项（没有「教练」）', () => {
    vi.stubEnv('VITE_COACH_ENABLED', '')
    stubFetch(baseRoutes())
    renderCoach({ route: '/qbank' })

    // 桌面侧栏 + 移动底栏各一份，所以用 getAll
    expect(screen.getAllByRole('link', { name: '今日' }).length).toBeGreaterThanOrEqual(1)
    expect(screen.getAllByRole('link', { name: '知识树' }).length).toBeGreaterThanOrEqual(1)
    expect(screen.queryAllByRole('link', { name: '教练' }).length).toBe(0)
  })

  it('★ 设成 1 ⇒ 出现第 6 项「教练」，且移动 Tab 短名是「考点/教练」', () => {
    stubFetch(baseRoutes())
    renderCoach({ route: '/qbank' })

    // 桌面侧栏 5 项 + 教练 = 6；移动底栏也 6 项（短名不同）
    const coachLinks = screen.getAllByRole('link', { name: '教练' })
    expect(coachLinks.length).toBeGreaterThanOrEqual(1)
    // 知识树 → 移动短名改成「考点」，避免 6 项时折行
    expect(screen.getAllByRole('link', { name: '考点' }).length).toBeGreaterThanOrEqual(1)
  })
})

// ============================================================
// ② 懒启动
// ============================================================

describe('② 懒启动：不进教练页就不发 /coach-api 请求', () => {
  it('★ 渲染控制台（题库路由，CoachPage 未挂载）⇒ /coach-api 请求 0 次', async () => {
    const calls = stubFetch(baseRoutes())
    renderCoach({ route: '/qbank' })

    // 等一等，让任何"挂载即发"的 effect 有机会跑出来
    await act(async () => {
      await new Promise((r) => setTimeout(r, 60))
    })

    expect(coachCalls(calls)).toEqual([])
    expect(screen.getByTestId('qbank-page')).toBeInTheDocument()
  })
})

// ============================================================
// ③ 三种门面
// ============================================================

describe('③ 门面：无权 / 口令 / 登录态失效', () => {
  it('★ proxy_user_required && !authenticated ⇒ 显示"无权使用教练"，且**没有**口令输入框', async () => {
    stubFetch(baseRoutes({ auth_required: false, authenticated: false, proxy_user_required: true }))
    renderCoach({ route: '/coach' })

    expect(await screen.findByText('当前账号无权使用教练')).toBeInTheDocument()
    // ⚠️ 关键：不许出现口令表单（那样用户会被困在一个永远进不去的表单里）
    expect(screen.queryByLabelText('访问口令')).toBeNull()
    expect(screen.queryByPlaceholderText('输入访问口令')).toBeNull()
  })

  it('★ auth_required && !authenticated ⇒ 口令框；登录成功后拉 meta 与 sessions', async () => {
    let loggedIn = false
    const calls = stubFetch([
      (c) =>
        c.url.includes('/auth/status')
          ? json({ auth_required: true, authenticated: loggedIn })
          : undefined,
      (c) => {
        if (c.url.includes('/auth/login')) {
          loggedIn = true
          return json({ ok: true })
        }
        return undefined
      },
      (c) => (c.url.includes('/meta') ? json(META) : undefined),
      (c) => (c.url.includes('/sessions') ? json([]) : undefined),
    ])
    renderCoach({ route: '/coach' })

    const input = await screen.findByLabelText('访问口令')
    fireEvent.change(input, { target: { value: 's3cret-token' } })
    await act(async () => {
      screen.getByRole('button', { name: '进入' }).click()
    })

    await waitFor(() => {
      expect(coachCalls(calls).some((c) => c.url.includes('/auth/login'))).toBe(true)
      expect(coachCalls(calls).some((c) => c.url.includes('/meta'))).toBe(true)
      expect(coachCalls(calls).some((c) => c.url.endsWith('/sessions'))).toBe(true)
    })
    // 登录门消失
    await waitFor(() => {
      expect(screen.queryByLabelText('访问口令')).toBeNull()
    })
  })

  it('★ CoachAuthError(redirect) ⇒ 显示登录态失效 + 「刷新页面」', async () => {
    stubFetch([
      () => new Response('', { status: 302, headers: { Location: '/authelia' } }),
    ])
    renderCoach({ route: '/coach' })

    expect(await screen.findByText('登录态已失效')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: /刷新页面/ })).toBeInTheDocument()
  })
})

// ============================================================
// ④ HashRouter 深链
// ============================================================

describe('④ 深链：只建会话 + 预填，绝不自动发送', () => {
  it('★ /coach?qid=lin.det.05ea&action=explain ⇒ createSession + 预填 + query 清掉 + submitRun 0 次', async () => {
    const QID = 'lin.det.05ea'
    const calls = stubFetch([
      ...baseRoutes(),
      (c) => {
        if (c.url.includes('/sessions') && c.init?.method === 'POST') {
          return json({ id: 'sess_new', title: '新会话', created_at: '', updated_at: '' })
        }
        return undefined
      },
      (c) => (c.url.includes('/sessions/sess_new') ? json({ id: 'sess_new', title: '新会话', created_at: '', updated_at: '', active_run_id: null }) : undefined),
    ])

    renderCoach({ route: `/coach?qid=${QID}&action=explain`, withShell: false, probe: true })

    // 输入框被预填（**不是**发送）
    const textarea = await screen.findByLabelText('给教练发消息')
    await waitFor(() => {
      expect((textarea as HTMLTextAreaElement).value).toContain(QID)
    })

    // 建了会话
    expect(coachCalls(calls).some((c) => c.init?.method === 'POST' && c.url.endsWith('/sessions'))).toBe(true)
    // ★ 红线：submitRun（POST /runs）一次都没有
    expect(coachCalls(calls).some((c) => c.url.includes('/runs'))).toBe(false)

    // URL 的 query 被清掉（不留下来让刷新再建一个空会话）
    await waitFor(() => {
      expect(screen.getByTestId('loc').textContent).toBe('/coach')
    })
  })

  it('★ 非法题号（带空格）⇒ 不建会话、不预填', async () => {
    const calls = stubFetch(baseRoutes())
    renderCoach({ route: '/coach?qid=%20s1&action=explain', withShell: false, probe: true })

    await screen.findByLabelText('给教练发消息')
    await act(async () => {
      await new Promise((r) => setTimeout(r, 60))
    })
    expect(coachCalls(calls).some((c) => c.init?.method === 'POST' && c.url.endsWith('/sessions'))).toBe(false)
  })
})

// ============================================================
// ⑤ 切路由保活
// ============================================================

describe('⑤ 切路由保活：SSE 不被 stop、审批卡片还在、侧栏有提示点', () => {
  it('★ /coach → /qbank → /coach：流没断、审批卡片还在、导航有 dot', async () => {
    let aborted = false
    const SID = 'sess_1'
    const frame = (obj: unknown): string => `event: x\ndata: ${JSON.stringify(obj)}\n\n`

    const calls = stubFetch(
      [
        (c) => (c.url.includes('/messages') ? json([]) : undefined),
        (c) => (c.url.includes('/attempts') ? json([]) : undefined),
        (c) =>
          pathOf(c.url) === `/coach-api/sessions/${SID}`
            ? json({ id: SID, title: '会话一', created_at: '', updated_at: '', active_run_id: 'run_1' })
            : undefined,
        ...baseRoutes(AUTH_READY, [{ id: SID, title: '会话一', created_at: '', updated_at: '' }]),
        (c) =>
          c.url.includes('/events')
            ? openSse([
                frame({ type: 'run_started', seq: 1, data: { session_id: SID } }),
                frame({
                  type: 'approval_requested',
                  seq: 2,
                  data: {
                    approval_id: 'a1',
                    call_id: 'c1',
                    turn: 1,
                    tool_name: 'math_drill_write_plan',
                    arguments: '{"items":[{"qid":"q1"}]}',
                    reason: '写操作',
                  },
                }),
              ])
            : undefined,
      ],
    )

    renderCoach({ route: '/coach', probe: true })

    // 会话下拉里点开那个会话（active_run_id → 接上 SSE）
    await screen.findByTestId('coach-session-trigger')
    openSessionMenu()
    const row = await screen.findByText('会话一')
    await act(async () => {
      row.click()
    })
    // 审批条出现
    expect(await screen.findByTestId('coach-approval-allow')).toBeInTheDocument()

    // 记下 SSE 的 signal：之后验它没被 abort
    const sseCall = coachCalls(calls).find((c) => c.url.includes('/events'))
    const signal = sseCall?.init?.signal as AbortSignal | undefined
    signal?.addEventListener('abort', () => {
      aborted = true
    })

    // 切到题库
    await act(async () => {
      screen.getByRole('link', { name: '去题库' }).click()
    })
    expect(screen.getByTestId('qbank-page')).toBeInTheDocument()
    // ★ 侧栏出现待审批提示点
    expect(screen.getAllByTestId('coach-approval-dot').length).toBeGreaterThan(0)
    // ★ 流没被 stop
    expect(aborted).toBe(false)

    // 切回教练
    await act(async () => {
      screen.getByRole('link', { name: '回教练' }).click()
    })
    // ★ 审批卡片还在（store 没被清）
    expect(await screen.findByTestId('coach-approval-allow')).toBeInTheDocument()
    expect(aborted).toBe(false)
  })
})

// ============================================================
// ⑥ notice 关闭
// ============================================================

describe('⑥ 提示条：点 ✕ 立刻从 DOM 消失', () => {
  it('★ 注入 notice（context_trimmed）⇒ 渲染；点 aria-label=关闭提示 ⇒ 消失', async () => {
    const SID = 'sess_n'
    const frame = (obj: unknown): string => `event: x\ndata: ${JSON.stringify(obj)}\n\n`

    stubFetch([
      (c) => (c.url.includes('/messages') ? json([]) : undefined),
      (c) => (c.url.includes('/attempts') ? json([]) : undefined),
      (c) =>
        pathOf(c.url) === `/coach-api/sessions/${SID}`
          ? json({ id: SID, title: '会话N', created_at: '', updated_at: '', active_run_id: 'run_1' })
          : undefined,
      ...baseRoutes(AUTH_READY, [{ id: SID, title: '会话N', created_at: '', updated_at: '' }]),
      (c) =>
        c.url.includes('/events')
          ? openSse([
              frame({ type: 'run_started', seq: 1, data: { session_id: SID } }),
              frame({
                type: 'notice',
                seq: 2,
                data: { reason: 'context_trimmed', detail: '较早的历史已被裁剪' },
              }),
            ])
          : undefined,
    ])

    renderCoach({ route: '/coach' })

    await screen.findByTestId('coach-session-trigger')
    openSessionMenu()
    const row = await screen.findByText('会话N')
    await act(async () => {
      row.click()
    })

    const notice = await screen.findByText('较早的历史已被裁剪')
    expect(notice).toBeInTheDocument()

    await act(async () => {
      screen.getByLabelText('关闭提示').click()
    })
    await waitFor(() => {
      expect(screen.queryByText('较早的历史已被裁剪')).toBeNull()
    })
  })
})


// ============================================================
// 段 4：审计出的 4 处缺陷的回归
// ============================================================

describe('段 4-①：会话按钮遇鉴权失败必须切门面（不许静默吞掉）', () => {
  it('★ gate=ready 时点「新建对话」，POST /sessions 返 302 ⇒ 立刻切到「登录态已失效」', async () => {
    const calls = stubFetch([
      ...baseRoutes(AUTH_READY, [{ id: 'sess_1', title: '会话一', created_at: '', updated_at: '' }]),
      (c) =>
        pathOf(c.url) === '/coach-api/sessions' && c.init?.method === 'POST'
          ? new Response('', { status: 302, headers: { Location: '/authelia' } })
          : undefined,
    ])
    renderCoach({ route: '/coach' })

    // 等到顶栏出来（说明 gate 已是 ready）
    await screen.findByTestId('coach-session-trigger')

    await act(async () => {
      screen.getByTestId('coach-new-session').click()
    })

    // 302 被认成 redirect ⇒ CoachAuthError ⇒ 切门面（不是"点了没反应"）
    expect(await screen.findByText('登录态已失效')).toBeInTheDocument()
    expect(coachCalls(calls).some((c) => c.init?.method === 'POST' && c.url.endsWith('/sessions'))).toBe(true)
  })

  it('★ 删除会话遇 403 ⇒ 切到「当前账号无权使用教练」', async () => {
    const calls = stubFetch([
      ...baseRoutes(AUTH_READY, [{ id: 'sess_1', title: '会话一', created_at: '', updated_at: '' }]),
      (c) =>
        pathOf(c.url) === '/coach-api/sessions/sess_1' && c.init?.method === 'DELETE'
          ? json({ detail: '代理身份不符' }, 403)
          : undefined,
    ])
    renderCoach({ route: '/coach' })

    await screen.findByTestId('coach-session-trigger')
    openSessionMenu()
    await act(async () => {
      screen.getByLabelText('删除会话 会话一').click()
    })

    expect(await screen.findByText('当前账号无权使用教练')).toBeInTheDocument()
    expect(coachCalls(calls).some((c) => c.init?.method === 'DELETE')).toBe(true)
  })
})

describe('段 4-②：流式期的审批结论（approvalOutcomes）必须当场生效', () => {
  it('★ tool_started → approval_resolved(rejected) → tool_finished(ok:false)（还没 message_committed）⇒ 显示「已拒绝」', async () => {
    const SID = 'sess_ap'
    const frame = (obj: unknown): string => `event: x\ndata: ${JSON.stringify(obj)}\n\n`

    stubFetch([
      (c) => (c.url.includes('/messages') ? json([]) : undefined),
      (c) => (c.url.includes('/attempts') ? json([]) : undefined),
      (c) =>
        pathOf(c.url) === `/coach-api/sessions/${SID}`
          ? json({ id: SID, title: '会话AP', created_at: '', updated_at: '', active_run_id: 'run_ap' })
          : undefined,
      ...baseRoutes(AUTH_READY, [{ id: SID, title: '会话AP', created_at: '', updated_at: '' }]),
      (c) =>
        c.url.includes('/events')
          ? openSse([
              frame({ type: 'run_started', seq: 1, data: { session_id: SID } }),
              frame({ type: 'turn_started', seq: 2, data: { turn: 1 } }),
              frame({
                type: 'tool_started',
                seq: 3,
                data: { turn: 1, id: 'c1', name: 'math_drill_write_plan', arguments: '{"items":[]}' },
              }),
              frame({
                type: 'approval_resolved',
                seq: 4,
                data: { approval_id: 'a1', call_id: 'c1', outcome: 'rejected' },
              }),
              frame({
                type: 'tool_finished',
                seq: 5,
                data: {
                  turn: 1,
                  id: 'c1',
                  name: 'math_drill_write_plan',
                  ok: false,
                  output_preview: '用户拒绝',
                  output_len: 4,
                  truncated: false,
                },
              }),
            ])
          : undefined,
    ])

    renderCoach({ route: '/coach' })
    await screen.findByTestId('coach-session-trigger')
    openSessionMenu()
    await act(async () => {
      screen.getByText('会话AP').click()
    })

    // 卡片当场显示「已拒绝」而不是「失败」
    await waitFor(() => {
      expect(screen.getAllByText('已拒绝').length).toBeGreaterThan(0)
    })
    expect(screen.queryByText('失败')).toBeNull()
  })
})

describe('段 4-③：StrictMode 下深链只建一个会话', () => {
  /**
   * ⚠️ 这条用例的**前提**必须造对，否则它是假绿的（我第一版就是假绿）：
   *
   *   StrictMode 只在**组件挂载**时把 effect 双跑一次（更新时不双跑）。
   *   而 `gate` 是从 `idle` 一路异步变到 `ready` 的 —— 若测试一上来就带着
   *   `?qid=` 挂载，第一次消费发生在"gate 变 ready"的那次**更新**上，只跑一次，
   *   护栏根本用不上，去掉护栏也照样绿。
   *
   *   真实会出事的路径是：**gate 已经是 ready**（用户之前进过教练），
   *   然后从别的页面点「请教练讲这题」进来 —— CoachPage 重新挂载，
   *   effect 双跑 ⇒ 建两个会话。
   *
   * 所以这里：先 `/coach`（把 gate 拉成 ready）→ `/qbank`（CoachPage 卸载）
   * → 点「带题号进教练」（CoachPage 重新挂载，且此时 gate 已 ready）。
   */
  it('★ gate 已 ready 后重新挂载带 ?qid= ⇒ POST /sessions 恰好 1 次、POST /runs 0 次', async () => {
    const QID = 'lin.det.05ea'
    const calls = stubFetch([
      (c) => (c.url.includes('/messages') ? json([]) : undefined),
      (c) => (c.url.includes('/attempts') ? json([]) : undefined),
      (c) =>
        pathOf(c.url) === '/coach-api/sessions/sess_new'
          ? json({ id: 'sess_new', title: '新会话', created_at: '', updated_at: '', active_run_id: null })
          : undefined,
      (c) =>
        pathOf(c.url) === '/coach-api/sessions' && c.init?.method === 'POST'
          ? json({ id: 'sess_new', title: '新会话', created_at: '', updated_at: '' })
          : undefined,
      ...baseRoutes(),
    ])

    renderCoach({ route: '/coach', withShell: false, probe: true, strict: true })

    // ① 先把 gate 拉到 ready
    await screen.findByLabelText('给教练发消息')

    // ② 切走（CoachPage 卸载，但 Provider 还在 ⇒ gate 保持 ready）
    await act(async () => {
      screen.getByRole('link', { name: '去题库' }).click()
    })
    await screen.findByTestId('qbank-page')

    // ③ 带 ?qid= 重新进教练（此时是**挂载**，StrictMode 会双跑 effect）
    await act(async () => {
      screen.getByRole('link', { name: '带题号进教练' }).click()
    })

    const textarea = await screen.findByLabelText('给教练发消息')
    await waitFor(() => {
      expect((textarea as HTMLTextAreaElement).value).toContain(QID)
    })
    // 再等一等，给第二次 effect 机会（护栏失效时这里会看到第 2 次 POST）
    await act(async () => {
      await new Promise((r) => setTimeout(r, 60))
    })

    const posts = coachCalls(calls).filter(
      (c) => c.init?.method === 'POST' && c.url.endsWith('/sessions'),
    )
    expect(posts.length).toBe(1)
    expect(coachCalls(calls).some((c) => c.url.includes('/runs'))).toBe(false)
  })
})

describe('段 4-④：界面微修', () => {
  it('★ 无权门面里没有 `**` 字面星号（JSX 写错会把它当文本渲染出来）', async () => {
    stubFetch(baseRoutes({ auth_required: false, authenticated: false, proxy_user_required: true }))
    renderCoach({ route: '/coach' })

    await screen.findByText('当前账号无权使用教练')
    expect(document.body.textContent ?? '').not.toContain('**')
    expect(document.body.textContent ?? '').toContain('不影响')
  })

  it('★ 非口令模式下没有「退出」按钮；口令模式登录后有', async () => {
    stubFetch(baseRoutes(AUTH_READY, [{ id: 'sess_1', title: '会话一', created_at: '', updated_at: '' }]))
    const view = renderCoach({ route: '/coach' })
    await screen.findByTestId('coach-session-trigger')
    expect(screen.queryByTestId('coach-logout')).toBeNull()
    view.unmount()

    // 口令模式：登录成功后出现
    let loggedIn = false
    stubFetch([
      (c) => (c.url.includes('/auth/status') ? json({ auth_required: true, authenticated: loggedIn }) : undefined),
      (c) => {
        if (c.url.includes('/auth/login')) {
          loggedIn = true
          return json({ ok: true })
        }
        return undefined
      },
      (c) => (pathOf(c.url) === '/coach-api/meta' ? json(META) : undefined),
      (c) => (pathOf(c.url) === '/coach-api/sessions' ? json([]) : undefined),
    ])
    renderCoach({ route: '/coach' })
    const input = await screen.findByLabelText('访问口令')
    fireEvent.change(input, { target: { value: 's3cret-token' } })
    await act(async () => {
      screen.getByRole('button', { name: '进入' }).click()
    })
    expect(await screen.findByTestId('coach-logout')).toBeInTheDocument()
  })
})


describe('段 4 联调抓到的真 BUG：新建会话后标题栏必须立刻显示它的标题', () => {
  it('★ 点「新建对话」⇒ 重建会话后 sessions 列表被重拉，标题栏显示「新会话」而不是「未选择会话」', async () => {
    let sessionsList: unknown[] = []
    stubFetch([
      (c) => (c.url.includes('/messages') ? json([]) : undefined),
      (c) => (c.url.includes('/attempts') ? json([]) : undefined),
      (c) =>
        pathOf(c.url) === '/coach-api/sessions' && c.init?.method === 'POST'
          ? json({ id: 'sess_new', title: '新会话', created_at: '', updated_at: '' })
          : undefined,
      (c) =>
        pathOf(c.url) === '/coach-api/sessions/sess_new'
          ? json({ id: 'sess_new', title: '新会话', created_at: '', updated_at: '', active_run_id: null })
          : undefined,
      (c) => {
        if (pathOf(c.url) === '/coach-api/sessions' && (c.init?.method ?? 'GET') === 'GET') {
          return json(sessionsList)
        }
        return undefined
      },
      (c) => (pathOf(c.url) === '/coach-api/auth/status' ? json(AUTH_READY) : undefined),
      (c) => (pathOf(c.url) === '/coach-api/meta' ? json(META) : undefined),
    ])

    renderCoach({ route: '/coach', withShell: false })

    await screen.findByTestId('coach-new-session')
    // 建完之后列表里就多了这一条（服务端语义）
    sessionsList = [{ id: 'sess_new', title: '新会话', created_at: '', updated_at: '' }]
    await act(async () => {
      screen.getByTestId('coach-new-session').click()
    })

    // 标题栏按钮立刻显示标题（`title="点击重命名当前会话"`）
    await waitFor(() => {
      expect(screen.getByTitle('点击重命名当前会话').textContent).toBe('新会话')
    })
    expect(screen.queryByText('未选择会话')).toBeNull()
    // 会话下拉里也有这一条（段 6 起列表在 popover 里，不开就看不见）
    openSessionMenu()
    expect(await screen.findByLabelText('重命名会话 新会话')).toBeInTheDocument()
    // Esc 收起（顺带验弹层是"用完就走"，不是常驻的面）
    fireEvent.keyDown(document.activeElement ?? document.body, { key: 'Escape' })
    await waitFor(() => {
      expect(screen.queryByLabelText('重命名会话 新会话')).toBeNull()
    })
  })
})


// ============================================================
// 段 5 · 没配自己的模型 key（ADR-069）：400 之后必须给一条可点的路
// ============================================================

describe('段 5：空 key 的 400 给「去设置模型密钥」的入口', () => {
  const MISSING_KEY = '还没有配置你自己的模型 API key —— 到「设置 → 模型」里填上就能用了'

  it('★ POST /runs 返 400（detail 指向设置）⇒ 错误条里出现跳转链接，且 href 指向 #/settings', async () => {
    const SID = 'sess_key'
    stubFetch([
      (c) => (c.url.includes('/messages') ? json([]) : undefined),
      (c) => (c.url.includes('/attempts') ? json([]) : undefined),
      (c) =>
        pathOf(c.url) === `/coach-api/sessions/${SID}/runs`
          ? json({ detail: MISSING_KEY }, 400)
          : undefined,
      (c) =>
        pathOf(c.url) === `/coach-api/sessions/${SID}`
          ? json({ id: SID, title: '会话K', created_at: '', updated_at: '', active_run_id: null })
          : undefined,
      ...baseRoutes(AUTH_READY, [{ id: SID, title: '会话K', created_at: '', updated_at: '' }]),
    ])

    renderCoach({ route: '/coach' })

    await screen.findByTestId('coach-session-trigger')
    openSessionMenu()
    const row = await screen.findByText('会话K')
    await act(async () => {
      row.click()
    })

    const box = await screen.findByLabelText('给教练发消息')
    fireEvent.change(box, { target: { value: '这题怎么做' } })
    await act(async () => {
      screen.getByLabelText('发送').click()
    })

    const link = await screen.findByTestId('coach-goto-model-settings')
    expect(link).toHaveAttribute('href', '#/settings')
    expect(link).toHaveTextContent('去设置模型密钥')
  })

  it('★ 普通报错（不是"没配 key"）⇒ **没有**这个跳转链接（不许误报）', async () => {
    const SID = 'sess_err'
    stubFetch([
      (c) => (c.url.includes('/messages') ? json([]) : undefined),
      (c) => (c.url.includes('/attempts') ? json([]) : undefined),
      (c) =>
        pathOf(c.url) === `/coach-api/sessions/${SID}/runs`
          ? json({ detail: '上游连接被重置' }, 400)
          : undefined,
      (c) =>
        pathOf(c.url) === `/coach-api/sessions/${SID}`
          ? json({ id: SID, title: '会话E', created_at: '', updated_at: '', active_run_id: null })
          : undefined,
      ...baseRoutes(AUTH_READY, [{ id: SID, title: '会话E', created_at: '', updated_at: '' }]),
    ])

    renderCoach({ route: '/coach' })

    await screen.findByTestId('coach-session-trigger')
    openSessionMenu()
    const row = await screen.findByText('会话E')
    await act(async () => {
      row.click()
    })

    const box = await screen.findByLabelText('给教练发消息')
    fireEvent.change(box, { target: { value: '这题怎么做' } })
    await act(async () => {
      screen.getByLabelText('发送').click()
    })

    expect(await screen.findByText(/上游连接被重置/)).toBeInTheDocument()
    expect(screen.queryByTestId('coach-goto-model-settings')).toBeNull()
  })
})
