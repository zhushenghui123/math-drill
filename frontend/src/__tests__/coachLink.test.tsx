/**
 * coachLink 的用例（ADR-048，段 3 改写：外链 → 站内路由）。
 *
 * 这一组钉的是**契约**，不是像素：
 *   ① 构建期开关 `VITE_COACH_ENABLED` 只有字面量 `'1'` 算开（fail-closed）；
 *   ② 题号**不 trim**、不过白名单 ⇒ `null`（脏参数唯一来源是别人构造的链接）；
 *   ③ 产出的必须是**站内 path**（`/coach?qid=…&action=…`，**不含 `#`**），
 *      否则 HashRouter 会拼出两段 hash；
 *   ④ 详情页那个入口是 `<Link>`（站内导航），**不触发任何打向教练的请求**；
 *   ⑤ 开关没开时，页面上**根本没有**这个入口。
 */

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { screen, waitFor } from '@testing-library/react'

vi.mock('../api/client', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../api/client')>()
  return {
    ...actual,
    api: {
      ...actual.api,
      qbankDetail: vi.fn(),
      getDaily: vi.fn(),
      feedbackFile: vi.fn(),
    },
  }
})

import { api } from '../api/client'
import { coachAction, coachRoute, isCoachEnabled } from '../lib/coachLink'
import { QuestionDetail } from '../components/qbank/QuestionDetail'
import { renderWithProviders } from '../test/harness'
import { makeDaily, makeQbankDetail, makeQbankDetailQuestion } from '../test/fixtures'

const QID = 'lin.det.05ea473736a6'

// ============================================================
// ① 纯函数：开关与路由
// ============================================================

describe('isCoachEnabled：只有 "1" 算开（fail-closed）', () => {
  it('★ 未设 / 空串 / true / 0 一律关', () => {
    expect(isCoachEnabled()).toBe(false) // 测试环境里没有设
    expect(isCoachEnabled('')).toBe(false)
    expect(isCoachEnabled('true')).toBe(false)
    expect(isCoachEnabled('0')).toBe(false)
    expect(isCoachEnabled('yes')).toBe(false)
    expect(isCoachEnabled(' 1 ')).toBe(false)
  })

  it('只有字面量 "1" 算开', () => {
    expect(isCoachEnabled('1')).toBe(true)
  })
})

describe('coachRoute：站内路由（不含 #）', () => {
  it('开着 ⇒ 给出 `/coach?qid=…&action=…`', () => {
    expect(coachRoute(QID, 'explain', true)).toBe(`/coach?qid=${QID}&action=explain`)
  })

  it('★ 关着 ⇒ 一律 null（入口不渲染）', () => {
    expect(coachRoute(QID, 'explain', false)).toBeNull()
  })

  it('★ 产出不含 `#`（HashRouter 自己会加，自己再加就成两段 hash）', () => {
    const route = coachRoute(QID, 'explain', true) as string
    expect(route.startsWith('/coach?')).toBe(true)
    expect(route).not.toContain('#')
  })

  it('★ 题号不 trim：`" s1"` 这类值一律 null', () => {
    expect(coachRoute(' s1', 'explain', true)).toBeNull()
    expect(coachRoute('s1 ', 'explain', true)).toBeNull()
    expect(coachRoute('s 1', 'explain', true)).toBeNull()
  })

  it('白名单外的题号 => null（一次只带一个题号，不含逗号/引号/尖括号）', () => {
    for (const bad of ['', 's1,s2', 's1;drop', '<script>', 'a'.repeat(65), '题1', 's1&qid=x']) {
      expect(coachRoute(bad, 'explain', true)).toBeNull()
    }
  })

  it('三个合法动作都放行，未知动作回退 explain', () => {
    for (const action of ['explain', 'review', 'hint']) {
      expect(coachRoute(QID, action, true)).toBe(`/coach?qid=${QID}&action=${action}`)
    }
    expect(coachRoute(QID, 'nope', true)).toBe(`/coach?qid=${QID}&action=explain`)
    expect(coachRoute(QID, 'EXPLAIN', true)).toBe(`/coach?qid=${QID}&action=explain`)
  })

  it('coachAction 自己也是 fail-closed 的', () => {
    expect(coachAction('hint')).toBe('hint')
    expect(coachAction(undefined)).toBe('explain')
    expect(coachAction(42)).toBe('explain')
    expect(coachAction('<script>')).toBe('explain')
  })

  it('★ 题号里的 `:` 走标准百分号编码（不是手拼参数的证据）', () => {
    const route = coachRoute('lin:det', 'explain', true) as string
    expect(route).toBe('/coach?qid=lin%3Adet&action=explain')
    // 解回来还是原题号 —— 两端各用各的标准库，中间没有自定义转义
    expect(new URLSearchParams(route.split('?')[1] ?? '').get('qid')).toBe('lin:det')
  })
})

// ============================================================
// ② 详情页：入口的渲染条件与安全属性
// ============================================================

interface MockApi {
  qbankDetail: ReturnType<typeof vi.fn>
  getDaily: ReturnType<typeof vi.fn>
}

const mockApi = api as unknown as MockApi

beforeEach(() => {
  mockApi.qbankDetail.mockResolvedValue(makeQbankDetail(makeQbankDetailQuestion({ qid: QID })))
  // 这道题**不在**今日题单里 —— 顺带钉住：给不给「请教练讲这题」与题单无关
  mockApi.getDaily.mockResolvedValue(makeDaily([]))
})

afterEach(() => {
  // ⚠️ 必须还原：stubEnv 改的是 import.meta.env，不还原会污染后面的用例
  vi.unstubAllEnvs()
  vi.restoreAllMocks()
})

describe('QuestionDetail：请教练讲这题', () => {
  it('★ 开关打开 ⇒ 渲染**站内**链接（href 是 hash 路由的 `#/coach?...`）', async () => {
    vi.stubEnv('VITE_COACH_ENABLED', '1')

    renderWithProviders(<QuestionDetail qid={QID} />)

    const link = await screen.findByTestId('coach-link')
    // ⚠️ href 的形态取决于 router：测试装置用 `MemoryRouter`（`/coach?...`），
    //    生产用 `HashRouter`（`#/coach?...`）。所以这里只钉**路径与 query**，
    //    不钉 `#` 前缀 —— 第一种写法会把"装置的差异"当成"功能的回归"。
    const href = link.getAttribute('href') ?? ''
    expect(href.replace(/^#/, '')).toBe(`/coach?qid=${QID}&action=explain`)
    // 站内导航：不再是新窗口外链
    expect(link).not.toHaveAttribute('target', '_blank')
    expect(link).toHaveTextContent('请教练讲这题')
  })

  it('★ 开关没开 ⇒ **根本没有**这个入口（不留死链）', async () => {
    vi.stubEnv('VITE_COACH_ENABLED', '')

    renderWithProviders(<QuestionDetail qid={QID} />)

    // 先等页面真的渲染出来（否则"没有这个按钮"可能只是因为还在 loading）
    await screen.findByTestId('qbank-stem')
    expect(screen.queryByTestId('coach-link')).toBeNull()
    expect(screen.queryByText('请教练讲这题')).toBeNull()
  })

  it('★ 开关只认 "1"：设成 true 仍然不渲染', async () => {
    vi.stubEnv('VITE_COACH_ENABLED', 'true')

    renderWithProviders(<QuestionDetail qid={QID} />)

    await screen.findByTestId('qbank-stem')
    expect(screen.queryByTestId('coach-link')).toBeNull()
  })

  it('★ 入口只是 `<Link>` —— 渲染它不会向教练后端发任何请求', async () => {
    vi.stubEnv('VITE_COACH_ENABLED', '1')
    const fetchSpy = vi.fn((..._args: unknown[]) => Promise.reject(new Error('不该有 fetch')))
    vi.stubGlobal('fetch', fetchSpy)

    renderWithProviders(<QuestionDetail qid={QID} />)

    const link = await screen.findByTestId('coach-link')
    expect(link.tagName).toBe('A')
    await waitFor(() => {
      expect(screen.getByTestId('coach-link')).toBeInTheDocument()
    })
    // ⚠️ 不能断言"一次 fetch 都没有"：测试装置自己会 GET /api/state（blobSync）。
    //    要钉的是"**没有打向教练后端**的请求"。
    const urls = fetchSpy.mock.calls.map((args) => String(args[0]))
    expect(urls.filter((u) => u.includes('/coach-api'))).toEqual([])
    vi.unstubAllGlobals()
  })
})
