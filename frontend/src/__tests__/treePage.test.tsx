/**
 * TreePage 的用例（Stage 3）。
 *
 * 重点：
 *   ① **章节顺序 = `/api/kp` 返回顺序**（「第八章」必须在「第十八章」之前 ——
 *      按中文字典序排会反过来，这是这类页面最常见的自伤）；
 *   ② 考试范围过滤（数学二整片滤掉只属于数一/数三的考点，并给出解释）；
 *   ③ 「加入复习」真的写入一张 `knowledge` 卡，「看题 →」真的带上 `kid`。
 */

import { beforeEach, describe, expect, it, vi } from 'vitest'
import { screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { Route, Routes, useSearchParams } from 'react-router-dom'

vi.mock('../api/client', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../api/client')>()
  return {
    ...actual,
    api: {
      ...actual.api,
      getState: vi.fn(),
      putState: vi.fn(),
      getKp: vi.fn(),
      qbankList: vi.fn(),
      getAttempts: vi.fn(),
    },
  }
})

import { api } from '../api/client'
import type { BlobData } from '../api/types'
import TreePage, { groupChapters, hasKnowledgeCard } from '../pages/TreePage'
import { renderWithProviders } from '../test/harness'
import { makeAttempts, makeBlob, makeKp, makeKpItem, makeQbankList } from '../test/fixtures'
import { setPrefs } from '../state/prefs'

interface MockApi {
  getState: ReturnType<typeof vi.fn>
  putState: ReturnType<typeof vi.fn>
  getKp: ReturnType<typeof vi.fn>
  qbankList: ReturnType<typeof vi.fn>
  getAttempts: ReturnType<typeof vi.fn>
}

const mockApi = api as unknown as MockApi

/** 探针：证明「看题 →」把 kid 带进了 `/qbank` 的查询串。 */
function QbankProbe() {
  const [params] = useSearchParams()
  return <div data-testid="qbank-probe">{`kid=${params.get('kid') ?? ''}`}</div>
}

function renderTree(route = '/tree') {
  return renderWithProviders(
    <Routes>
      <Route path="/tree" element={<TreePage />} />
      <Route path="/qbank" element={<QbankProbe />} />
      <Route path="/settings" element={<div data-testid="settings-probe" />} />
    </Routes>,
    { route },
  )
}

beforeEach(() => {
  for (const fn of [mockApi.getState, mockApi.putState, mockApi.getKp, mockApi.qbankList, mockApi.getAttempts]) {
    fn.mockReset()
  }
  mockApi.getState.mockResolvedValue(makeBlob([]))
  mockApi.putState.mockImplementation(async (data: BlobData, base: number) => ({ server_version: base + 1, data }))
  mockApi.getAttempts.mockResolvedValue(makeAttempts())
  mockApi.qbankList.mockResolvedValue(makeQbankList([]))
})

describe('groupChapters：顺序即知识树顺序', () => {
  it('按出现顺序分组，第八章排在第十八章前（不排序）', () => {
    const groups = groupChapters([
      makeKpItem({ id: 'c1n1', chapter: '第八章 行列式', subject: 'linear' }),
      makeKpItem({ id: 'c2n1', chapter: '第八章 行列式', subject: 'linear' }),
      makeKpItem({ id: 'c3n1', chapter: '第十八章 大数定律与中心极限定理', subject: 'prob' }),
    ])
    expect(groups.map((group) => group.chapter)).toEqual([
      '第八章 行列式',
      '第十八章 大数定律与中心极限定理',
    ])
    expect(groups[0]?.items).toHaveLength(2)
  })

  it('页面渲染顺序同样是原顺序（DOM 里「第八章」在「第十八章」之前）', async () => {
    mockApi.getKp.mockResolvedValue(
      makeKp([
        makeKpItem({ id: 'c8n1', chapter: '第八章 行列式', subject: 'calculus', title: '行列式的定义' }),
        makeKpItem({ id: 'c18n1', chapter: '第十八章 大数定律与中心极限定理', subject: 'calculus', title: '切比雪夫' }),
      ]),
    )
    const { container } = renderTree()
    await screen.findByText('第八章 行列式')

    // 章头是 `<button aria-expanded>`；按 DOM 顺序取文本即可验证"没被排序"
    const order = [...container.querySelectorAll('button[aria-expanded]')].map((node) => node.textContent ?? '')
    const eighth = order.findIndex((text) => text.includes('第八章'))
    const eighteenth = order.findIndex((text) => text.includes('第十八章'))
    expect(eighth).toBeGreaterThanOrEqual(0)
    expect(eighteenth).toBeGreaterThanOrEqual(0)
    expect(eighth).toBeLessThan(eighteenth)
  })
})

describe('考试范围过滤', () => {
  it('数学二 ⇒ 概率统计的考点全被滤掉，并给出解释', async () => {
    setPrefs({ examTrack: 'math2' })
    mockApi.getKp.mockResolvedValue(
      makeKp([
        makeKpItem({ id: 'c1n1', chapter: '第一章 函数', subject: 'calculus', exam: 'all', title: '极限' }),
        makeKpItem({ id: 'p1n1', chapter: '第十四章 随机事件', subject: 'prob', exam: 'm1,m3', title: '古典概型' }),
      ]),
    )

    const user = userEvent.setup()
    renderTree()
    // 默认在「高等数学」：能看到 calc 的考点
    expect(await screen.findByText('极限')).toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: '概率论与数理统计' }))
    expect(await screen.findByText(/数学二不含概率论与数理统计考点/)).toBeInTheDocument()
    expect(screen.queryByText('古典概型')).not.toBeInTheDocument()
  })
})

describe('操作', () => {
  it('「加入复习」⇒ 写入一张 knowledge 卡并上行', async () => {
    const user = userEvent.setup()
    mockApi.getKp.mockResolvedValue(
      makeKp([makeKpItem({ id: 'c1n1', chapter: '第一章 函数', subject: 'calculus', title: '极限' })]),
    )
    renderTree()

    await user.click(await screen.findByRole('button', { name: /加入复习/ }))

    await waitFor(() => expect(mockApi.putState).toHaveBeenCalled())
    const payload = mockApi.putState.mock.calls.at(-1)?.[0] as BlobData
    const cards = payload.cards as Record<string, { type: string; knowledgeId: string | null }>
    const created = Object.values(cards).find((item) => item.type === 'knowledge')
    expect(created?.knowledgeId).toBe('c1n1')
    expect(Number((payload.cards as Record<string, unknown>).updated_at)).toBeGreaterThan(100)
    // 已有卡之后按钮变成「复习中」
    expect(await screen.findByText('复习中')).toBeInTheDocument()
  })

  it('「看题 →」带上 subject / chapter / kid 跳题库', async () => {
    const user = userEvent.setup()
    mockApi.getKp.mockResolvedValue(
      makeKp([makeKpItem({ id: 'c1n1', chapter: '第一章 函数', subject: 'calculus', title: '极限' })]),
    )
    renderTree()

    await user.click(await screen.findByRole('button', { name: /看题/ }))
    expect(await screen.findByTestId('qbank-probe')).toHaveTextContent('kid=c1n1')
  })

  it('hasKnowledgeCard 只认 knowledge 类型的卡', () => {
    const cards = {
      a: { id: 'a', type: 'mistake', knowledgeId: 'c1n1' },
      b: { id: 'b', type: 'knowledge', knowledgeId: 'c2n1' },
    }
    expect(hasKnowledgeCard(cards, 'c1n1')).toBe(false)
    expect(hasKnowledgeCard(cards, 'c2n1')).toBe(true)
    expect(hasKnowledgeCard(null, 'c2n1')).toBe(false)
  })
})
