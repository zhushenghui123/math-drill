/**
 * TodayPage 的用例：**题单来源的两种按语**、401 的登录引导、以及"点某一行就进那道题"。
 * 外加今日进度/连续打卡这两个数字的口径（它们最容易悄悄算错且没人发现）。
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
      getDaily: vi.fn(),
    },
  }
})

import { api, ApiError } from '../api/client'
import type { BlobData } from '../api/types'
import TodayPage from '../pages/TodayPage'
import { renderWithProviders } from '../test/harness'
import { makeBlob, makeDaily, makeQuestion } from '../test/fixtures'
import { addDaysStr, todayStr } from '../lib/dates'

interface MockApi {
  getState: ReturnType<typeof vi.fn>
  putState: ReturnType<typeof vi.fn>
  getDaily: ReturnType<typeof vi.fn>
}

const mockApi = api as unknown as MockApi

/** 落在 `/drill` 上的探针：证明"点这一行"真的把 qid 带进了路由。 */
function DrillProbe() {
  const [params] = useSearchParams()
  return <div data-testid="drill-probe">qid={params.get('qid') ?? ''}</div>
}

function renderToday() {
  return renderWithProviders(
    <Routes>
      <Route path="/" element={<TodayPage />} />
      <Route path="/drill" element={<DrillProbe />} />
      <Route path="/qbank" element={<div data-testid="qbank-probe">题库页</div>} />
    </Routes>,
    { route: '/' },
  )
}

beforeEach(() => {
  mockApi.getState.mockReset()
  mockApi.putState.mockReset()
  mockApi.getDaily.mockReset()
  mockApi.putState.mockImplementation(async (data: BlobData, base: number) => ({
    server_version: base + 1,
    data,
  }))
})

describe('题单来源：编辑按语（不是彩色横幅）', () => {
  it('plan.active=true ⇒ 「Agent 今日题单（v7 · 2 题）」+ rationale', async () => {
    const questions = [
      makeQuestion({ id: 'q1', answerType: 'rational', stem: '行列式第一题' }),
      makeQuestion({ id: 'q2', answerType: 'rational', stem: '行列式第二题' }),
    ]
    mockApi.getState.mockResolvedValue(
      makeBlob(['q1', 'q2'], { daily: { planActive: true, planRevision: 7 } }),
    )
    mockApi.getDaily.mockResolvedValue(
      makeDaily(questions, { active: true, revision: 7, count: 2, rationale: '先补行列式再上特征值' }),
    )

    renderToday()

    expect(await screen.findByText('Agent 今日题单')).toBeInTheDocument()
    expect(screen.getByText(/v7 · 2 题/)).toBeInTheDocument()
    expect(screen.getByText(/先补行列式再上特征值/)).toBeInTheDocument()
    expect(screen.queryByText('系统默认题单')).not.toBeInTheDocument()
  })

  it('plan.active=false ⇒ 「系统默认题单（Agent 今日未排题）」', async () => {
    const questions = [makeQuestion({ id: 'q1', answerType: 'rational' })]
    mockApi.getState.mockResolvedValue(makeBlob(['q1']))
    mockApi.getDaily.mockResolvedValue(makeDaily(questions))

    renderToday()

    expect(await screen.findByText('系统默认题单')).toBeInTheDocument()
    expect(screen.getByText('（Agent 今日未排题）')).toBeInTheDocument()
    expect(screen.queryByText('Agent 今日题单')).not.toBeInTheDocument()
  })
})

describe('401：安静的登录引导（不是红色故障块）', () => {
  it('给出 /setup 换 cookie 的说明与「重新检测」', async () => {
    const user = userEvent.setup()
    mockApi.getState.mockRejectedValue(
      new ApiError({ kind: 'unauthorized', status: 401, message: '未登录', code: 'unauthorized' }),
    )
    mockApi.getDaily.mockRejectedValue(
      new ApiError({ kind: 'unauthorized', status: 401, message: '未登录', code: 'unauthorized' }),
    )

    renderToday()

    expect(await screen.findByText('还没有登录会话')).toBeInTheDocument()
    expect(screen.getByText(/\/setup\?t=/)).toBeInTheDocument()
    const retry = screen.getByRole('button', { name: '重新检测' })
    await user.click(retry)
    await waitFor(() => expect(mockApi.getDaily).toHaveBeenCalledTimes(2))
    // 未登录时不该露出题单/主操作
    expect(screen.queryByRole('button', { name: /开始今日练题/ })).not.toBeInTheDocument()
  })
})

describe('题单目录：点击一行直接进那道题', () => {
  it('导航到 /drill?qid=<encodeURIComponent(id)>', async () => {
    const user = userEvent.setup()
    const first = makeQuestion({ id: 'lin.det.05ea', answerType: 'rational', stem: '行列式的值是' })
    const second = makeQuestion({ id: 'q2', answerType: 'rational', stem: '第二题' })
    mockApi.getState.mockResolvedValue(makeBlob(['lin.det.05ea', 'q2']))
    mockApi.getDaily.mockResolvedValue(makeDaily([first, second]))

    renderToday()

    const row = await screen.findByRole('link', { name: /第 1 题/ })
    await user.click(row)

    expect(await screen.findByTestId('drill-probe')).toHaveTextContent('qid=lin.det.05ea')
  })

  it('主按钮在未开始时是「开始今日练题」，跳到 /drill（不带 qid，由刷题页自己定位）', async () => {
    const user = userEvent.setup()
    mockApi.getState.mockResolvedValue(makeBlob(['q1']))
    mockApi.getDaily.mockResolvedValue(makeDaily([makeQuestion({ id: 'q1', answerType: 'rational' })]))

    renderToday()

    await user.click(await screen.findByRole('button', { name: /开始今日练题/ }))
    expect(await screen.findByTestId('drill-probe')).toHaveTextContent('qid=')
  })

  it('已做部分时按钮变成「继续第 K 题」（K 是第一道未做）', async () => {
    const done = makeQuestion({ id: 'q1', answerType: 'rational', done: true })
    const fresh = makeQuestion({ id: 'q2', answerType: 'rational' })
    mockApi.getState.mockResolvedValue(makeBlob(['q1', 'q2'], { daily: { quizDoneIds: ['q1'] } }))
    mockApi.getDaily.mockResolvedValue(makeDaily([done, fresh]))

    renderToday()
    expect(await screen.findByRole('button', { name: /继续第 2 题/ })).toBeInTheDocument()
  })
})

describe('元数据行：三个数字的口径', () => {
  it('今日进度 = 服务端 done ∪ 本地 quizDoneIds；连续打卡按 checkins 同口径', async () => {
    const today = todayStr()
    const questions = [
      makeQuestion({ id: 'q1', answerType: 'rational', done: true }),
      makeQuestion({ id: 'q2', answerType: 'rational' }),
      makeQuestion({ id: 'q3', answerType: 'rational' }),
    ]
    mockApi.getState.mockResolvedValue(
      makeBlob(['q1', 'q2', 'q3'], {
        // 本地账本里 q2 也做过（服务端 done 还没刷新）⇒ 进度应是 2/3 而不是 1/3
        daily: { quizDoneIds: ['q2'] },
        checkins: {
          [today]: { minutes: 0, tasksDone: true },
          [addDaysStr(today, -1)]: { minutes: 31, tasksDone: false },
          [addDaysStr(today, -2)]: { minutes: 40, tasksDone: true },
          [addDaysStr(today, -3)]: { minutes: 0, tasksDone: false },
        },
        settings: { examDate: addDaysStr(today, 371) },
      }),
    )
    mockApi.getDaily.mockResolvedValue(makeDaily(questions))

    renderToday()

    expect(await screen.findByText('今日进度 2 / 3 题')).toBeInTheDocument()
    expect(screen.getByText('连续打卡 3 天')).toBeInTheDocument()
    expect(screen.getByText('距考研 371 天')).toBeInTheDocument()
  })

  it('题单为空时给出去题库的入口', async () => {
    mockApi.getState.mockResolvedValue(makeBlob([]))
    mockApi.getDaily.mockResolvedValue(makeDaily([]))

    renderToday()

    expect(await screen.findByText(/今天没有可练的题/)).toBeInTheDocument()
    expect(screen.getByRole('link', { name: /去题库看看/ })).toBeInTheDocument()
  })

  it('题目的元数据行包含 科目（人话，不是 id） · 考点 · 题型 · 难度，以及选入理由', async () => {
    mockApi.getState.mockResolvedValue(makeBlob(['q1']))
    mockApi.getDaily.mockResolvedValue(
      makeDaily([
        makeQuestion({
          id: 'q1',
          answerType: 'matrix',
          type: 'blank',
          subject: 'linear',
          kidTitle: '行列式的性质',
          difficulty: 3,
          planReason: '上周错过同型题',
        }),
      ]),
    )

    renderToday()

    // 学科要说人话（`linear` 是 kp.subject 的 id，不该漏到界面上）
    expect(await screen.findByText(/线性代数 · 行列式的性质 · 填空题 · 矩阵 · 难度 3/)).toBeInTheDocument()
    expect(screen.queryByText(/linear ·/)).not.toBeInTheDocument()
    expect(screen.getByText('选入理由：上周错过同型题')).toBeInTheDocument()
  })
})
