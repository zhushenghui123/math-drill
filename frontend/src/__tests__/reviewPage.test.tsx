/**
 * ReviewPage 的用例（Stage 3）。
 *
 * 三个必须钉死的点：
 *   ① 30 天汇总里 `pending`（待自评）**不算做错**（三态纪律 ADR-030）；
 *   ② SM-2 队列的到期排序与"卡片库条目没了就跳过"；
 *   ③ 评分必须**经 blobSync 写回 `cards` 段**，且 `updated_at` 严格递增（ADR-035）。
 */

import { beforeEach, describe, expect, it, vi } from 'vitest'
import { screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'

vi.mock('../api/client', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../api/client')>()
  return {
    ...actual,
    api: {
      ...actual.api,
      getState: vi.fn(),
      putState: vi.fn(),
      getDaily: vi.fn(),
      getKp: vi.fn(),
      getAttempts: vi.fn(),
      qbankList: vi.fn(),
      qbankDetail: vi.fn(),
      getQuestion: vi.fn(),
    },
  }
})

import { api } from '../api/client'
import type { BlobData } from '../api/types'
import ReviewPage from '../pages/ReviewPage'
import { renderWithProviders } from '../test/harness'
import {
  makeAttempts,
  makeBlob,
  makeDaily,
  makeKp,
  makeKpItem,
  makeQbankDetail,
  makeQbankDetailQuestion,
  makeQbankItem,
  makeQbankList,
} from '../test/fixtures'
import { addDaysStr, todayStr } from '../lib/dates'

interface MockApi {
  getState: ReturnType<typeof vi.fn>
  putState: ReturnType<typeof vi.fn>
  getDaily: ReturnType<typeof vi.fn>
  getKp: ReturnType<typeof vi.fn>
  getAttempts: ReturnType<typeof vi.fn>
  qbankList: ReturnType<typeof vi.fn>
  qbankDetail: ReturnType<typeof vi.fn>
  getQuestion: ReturnType<typeof vi.fn>
}

const mockApi = api as unknown as MockApi

/** 一张卡（`blob.cards` 的值；字段与 `web/js/sm2.js` 逐字一致）。 */
function card(over: Record<string, unknown> & { id: string }): Record<string, unknown> {
  return {
    type: 'mistake',
    knowledgeId: 'l1n1',
    questionId: 'q1',
    ef: 2.5,
    interval: 0,
    reps: 0,
    lapses: 0,
    due: todayStr(),
    lastReview: null,
    createdAt: todayStr(),
    ...over,
  }
}

beforeEach(() => {
  for (const fn of [
    mockApi.getState,
    mockApi.putState,
    mockApi.getDaily,
    mockApi.getKp,
    mockApi.getAttempts,
    mockApi.qbankList,
    mockApi.qbankDetail,
    mockApi.getQuestion,
  ]) {
    fn.mockReset()
  }
  mockApi.getState.mockResolvedValue(makeBlob([]))
  mockApi.putState.mockImplementation(async (data: BlobData, base: number) => ({ server_version: base + 1, data }))
  mockApi.getDaily.mockResolvedValue(makeDaily([]))
  mockApi.getKp.mockResolvedValue(makeKp([makeKpItem({ id: 'l1n1', title: '行列式的定义' })]))
  mockApi.getAttempts.mockResolvedValue(makeAttempts())
  mockApi.qbankList.mockResolvedValue(makeQbankList([]))
  mockApi.qbankDetail.mockResolvedValue(makeQbankDetail(makeQbankDetailQuestion({ qid: 'q1' })))
  mockApi.getQuestion.mockResolvedValue({
    question: {
      ...makeQbankDetailQuestion({ qid: 'q1' }),
      id: 'q1',
      answer: '-3',
      analysis: '按第一行展开',
      done: false,
      wrong: false,
    },
  })
})

describe('视图 A：错题本', () => {
  it('30 天汇总：待自评单独计数，不算进"做错"', async () => {
    mockApi.getAttempts.mockResolvedValue(
      makeAttempts({ totals: { n: 10, correct: 6, wrong: 3, pending: 1, accuracy: 0.6 } }),
    )
    mockApi.qbankList.mockResolvedValue(
      makeQbankList([makeQbankItem({ qid: 'q1' }), makeQbankItem({ qid: 'q2' })]),
    )

    renderWithProviders(<ReviewPage />, { route: '/review' })

    const summary = await screen.findByTestId('wrong-view')
    expect(within(summary).getByText(/近 30 天作答/)).toBeInTheDocument()
    expect(within(summary).getByText('10')).toBeInTheDocument()
    // ⚠️ attempts 的 accuracy 是 **0–1 小数**（0.6），必须渲染成 60% 而不是 "0.6%"
    expect(within(summary).getByText('60%')).toBeInTheDocument()
    expect(within(summary).getByText('1')).toBeInTheDocument() // 待自评 1 次
    expect(within(summary).getByText('2')).toBeInTheDocument() // 待攻克错题 2 题

    // 错题清单来自 `wrong=true` 的那次查询
    expect(mockApi.qbankList).toHaveBeenCalledWith({ wrong: true, limit: 200 })
  })

  it('点一行 ⇒ 弹出详情 Sheet 并加载该题（复用 QuestionDetail）', async () => {
    const user = userEvent.setup()
    mockApi.qbankList.mockResolvedValue(makeQbankList([makeQbankItem({ qid: 'q1', stem: '第一道错题' })]))

    renderWithProviders(<ReviewPage />, { route: '/review' })
    await user.click(await screen.findByText('第一道错题'))

    await waitFor(() => expect(mockApi.qbankDetail).toHaveBeenCalledWith('q1'))
    expect(await screen.findByRole('dialog')).toBeInTheDocument()
    expect(await screen.findByTestId('qbank-stem')).toHaveTextContent('题干')
  })

  it('空错题 ⇒ 安静的鼓励态 + 去练题入口', async () => {
    renderWithProviders(<ReviewPage />, { route: '/review' })
    expect(await screen.findByText('当前没有未攻克的错题')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: /去今日练题/ })).toBeInTheDocument()
  })
})

describe('视图 B：SM-2 复习队列', () => {
  it('到期排序（错题卡优先）+ 卡片库条目缺失的 deck 卡被优雅跳过', async () => {
    const user = userEvent.setup()
    const today = todayStr()
    mockApi.getState.mockResolvedValue(
      makeBlob([], {
        cards: {
          // 知识点卡：due 更早，但错题卡必须排前面（旧控制台 dueCards() 的口径）
          kc: card({ id: 'kc', type: 'knowledge', questionId: null, due: addDaysStr(today, -5) }),
          mc: card({ id: 'mc', type: 'mistake', questionId: 'q1', due: today }),
          // deck 卡：卡片库里有 ⇒ 进队列
          dc: card({ id: 'dc', type: 'deck', questionId: null, knowledgeId: null, deckId: 'd1', due: today }),
          // deck 卡：卡片库里没有 ⇒ 跳过（不崩、不静默删数据）
          orphan: card({ id: 'orphan', type: 'deck', questionId: null, knowledgeId: null, deckId: 'gone', due: today }),
          // 未到期 ⇒ 不进队列
          later: card({ id: 'later', type: 'mistake', questionId: 'q9', due: addDaysStr(today, 3) }),
        },
        cardDeck: { l1n1: [{ id: 'd1', kid: 'l1n1', front: '正面内容', back: '背面内容' }] },
      }),
    )

    renderWithProviders(<ReviewPage />, { route: '/review' })
    await user.click(await screen.findByRole('button', { name: /复习队列 · 3/ }))

    const view = await screen.findByTestId('sm2-view')
    // 第一张是错题卡
    expect(within(view).getByText('错题卡')).toBeInTheDocument()
    expect(within(view).getByText(/已评 0 \/ 3/)).toBeInTheDocument()
  })

  it('翻面 → 4 档评分 ⇒ 经 blobSync 写回 cards 且 updated_at 严格递增', async () => {
    const user = userEvent.setup()
    const today = todayStr()
    mockApi.getState.mockResolvedValue(
      makeBlob([], { cards: { mc: card({ id: 'mc', questionId: 'q1', due: today }) } }),
    )

    renderWithProviders(<ReviewPage />, { route: '/review' })
    await user.click(await screen.findByRole('button', { name: /复习队列 · 1/ }))

    // 正面：题面 + 翻面按钮
    expect(await screen.findByTestId('review-stem')).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: '翻面查看' }))

    // 翻面后：评分条出现，题面仍在
    await user.click(await screen.findByRole('button', { name: /评分 3 记得/ }))

    await waitFor(() => expect(mockApi.putState).toHaveBeenCalled())
    const payload = mockApi.putState.mock.calls.at(-1)?.[0] as BlobData
    const cards = payload.cards as Record<string, unknown>
    const graded = cards.mc as Record<string, unknown>

    expect(graded.reps).toBe(1)
    expect(graded.lastReview).toBe(today)
    expect(graded.due).toBe(addDaysStr(today, 1)) // 首次"记得" ⇒ 1 天后
    // ADR-035：段的时间戳必须**严格大于**服务端那份（100）
    expect(Number(cards.updated_at)).toBeGreaterThan(100)
    // 队列清空 ⇒ 收尾态
    expect(await screen.findByText('这一轮复习做完了')).toBeInTheDocument()
  })

  it('翻面 ⇒ 标准答案与解析来自 `/api/question`（不在今日题单也能看到，ADR-063）', async () => {
    const user = userEvent.setup()
    mockApi.getState.mockResolvedValue(
      makeBlob([], { cards: { mc: card({ id: 'mc', questionId: 'q1', due: todayStr() }) } }),
    )

    renderWithProviders(<ReviewPage />, { route: '/review' })
    await user.click(await screen.findByRole('button', { name: /复习队列 · 1/ }))

    // 正面**不发**答案请求（连请求都不发，不只是不渲染）
    expect(await screen.findByTestId('review-stem')).toBeInTheDocument()
    expect(mockApi.getQuestion).not.toHaveBeenCalled()

    await user.click(screen.getByRole('button', { name: '翻面查看' }))

    await waitFor(() => expect(mockApi.getQuestion).toHaveBeenCalledWith('q1'))
    const answer = await screen.findByTestId('review-answer')
    expect(answer).toHaveTextContent('标准答案')
    expect(answer).toHaveTextContent('-3')
    expect(answer).toHaveTextContent('按第一行展开')
    // 老那句"未在复习通道下发"的兜底文案不再出现
    expect(screen.queryByText(/未在复习通道下发/)).not.toBeInTheDocument()
  })

  it('知识点卡：正面是考点名，背面是 30 天统计 + 去题库入口', async () => {
    const user = userEvent.setup()
    mockApi.getAttempts.mockResolvedValue(
      makeAttempts({
        byKid: [{ kid: 'l1n1', n: 4, wrong: 2, pending: 1, accuracy: 0.5 }],
      }),
    )
    mockApi.getState.mockResolvedValue(
      makeBlob([], {
        cards: { kc: card({ id: 'kc', type: 'knowledge', questionId: null, due: todayStr() }) },
      }),
    )

    renderWithProviders(<ReviewPage />, { route: '/review' })
    await user.click(await screen.findByRole('button', { name: /复习队列 · 1/ }))

    expect(await screen.findByTestId('review-kp-title')).toHaveTextContent('行列式的定义')
    await user.click(screen.getByRole('button', { name: '翻面查看' }))
    // byKid 的 accuracy 同样是 0–1 小数（0.5 ⇒ 50%）
    expect(await screen.findByText(/近 30 天作答 4 次 · 正确率 50%/)).toBeInTheDocument()
    expect(screen.getByRole('button', { name: /去题库练本考点/ })).toBeInTheDocument()
  })

  it('没有到期卡 ⇒ 干净的祝贺态', async () => {
    renderWithProviders(<ReviewPage />, { route: '/review' })
    await screen.findByTestId('wrong-view')
    expect(screen.getByRole('button', { name: '复习队列' })).toBeInTheDocument()
  })
})
