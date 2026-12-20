/**
 * DrillPage 的**护栏**用例（这几条比"能不能渲染"重要得多）：
 *   ① 自评四类绝不出现自由文本输入框，自评只发「对」/「错」；
 *   ② `undecidable` 时 DOM 里不出现 `detail.accepted_forms`，且输入可改可重交；
 *   ③ 判错会写 `cards`（错题卡）并把题记进 `daily.quizDoneIds`；
 *   ④ 今日全部做完 ⇒ `checkins[today].tasksDone = true`；
 *   ⑤ 报错弹窗载荷正确，备注夹到 500 字。
 */

import { beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, screen, waitFor } from '@testing-library/react'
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
      postJudge: vi.fn(),
      feedbackFile: vi.fn(),
      getQuestion: vi.fn(),
    },
  }
})

import { api } from '../api/client'
import type { BlobData, JudgeResult } from '../api/types'
import DrillPage from '../pages/DrillPage'
import { renderWithProviders } from '../test/harness'
import { makeBlob, makeDaily, makeQuestion } from '../test/fixtures'
import { clearSessionAnswers } from '../state/sessionAnswers'
import { setPrefs } from '../state/prefs'
import type { DailySection } from '../state/blobSync'
import { todayStr } from '../lib/dates'

interface MockApi {
  getState: ReturnType<typeof vi.fn>
  putState: ReturnType<typeof vi.fn>
  getDaily: ReturnType<typeof vi.fn>
  postJudge: ReturnType<typeof vi.fn>
  feedbackFile: ReturnType<typeof vi.fn>
  getQuestion: ReturnType<typeof vi.fn>
}

const mockApi = api as unknown as MockApi

/** 判定结果工厂（字段对齐 `core/judge.py::judge()` 的返回）。 */
function judgeResult(over: Partial<JudgeResult>): JudgeResult {
  return {
    canonical: '',
    answer_type: 'rational',
    verdict: 'server_true',
    correct: true,
    detail: { reason: 'string-exact', accepted_forms: [] },
    ...over,
  }
}

/** 最近一次 PUT 的载荷（类型放宽：测试要看的是形状而不是编译期契约）。 */
function lastPutPayload(): BlobData {
  const call = mockApi.putState.mock.calls.at(-1)
  if (!call) throw new Error('putState 没有被调用')
  return call[0] as BlobData
}

beforeEach(() => {
  clearSessionAnswers()
  mockApi.getState.mockReset()
  mockApi.putState.mockReset()
  mockApi.getDaily.mockReset()
  mockApi.postJudge.mockReset()
  mockApi.feedbackFile.mockReset()
  mockApi.getQuestion.mockReset()

  mockApi.putState.mockImplementation(async (data: BlobData, base: number) => ({
    server_version: base + 1,
    data,
  }))
})

describe('自评通道：绝不出现自由文本输入框，只发「对」/「错」', () => {
  const SELF_TYPES = ['self_report', 'symbolic', 'interval', 'set'] as const

  it.each(SELF_TYPES)('%s：先揭晓再自评，raw_answer 严格是「对」', async (answerType) => {
    const user = userEvent.setup()
    const question = makeQuestion({
      id: `q-${answerType}`,
      answerType,
      type: 'solution',
      stem: '证明：$\\det A = \\det A^{\\mathsf T}$',
      answer: '标准答案文本',
      analysis: '转置不改变行列式。',
    })
    mockApi.getState.mockResolvedValue(makeBlob([question.id]))
    mockApi.getDaily.mockResolvedValue(makeDaily([question]))
    mockApi.postJudge.mockResolvedValue(
      judgeResult({ verdict: 'self_reported', correct: true, answer_type: answerType, canonical: '对' }),
    )

    renderWithProviders(<DrillPage />, { route: '/drill' })

    // 第一步：只有揭晓按钮，没有任何输入框
    await screen.findByRole('button', { name: '查看答案与解析' })
    expect(screen.queryByRole('textbox')).not.toBeInTheDocument()
    expect(screen.queryByRole('radio')).not.toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: '查看答案与解析' }))
    expect(screen.getByTestId('self-report-answer')).toHaveTextContent('标准答案文本')
    expect(screen.getByTestId('self-report-analysis')).toHaveTextContent('转置不改变行列式')
    // 第二步：依然没有自由文本输入框（这是本用例的核心断言）
    expect(screen.queryByRole('textbox')).not.toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: /做对了/ }))
    await waitFor(() =>
      expect(mockApi.postJudge).toHaveBeenCalledWith(
        expect.objectContaining({ qid: `q-${answerType}`, raw_answer: '对' }),
      ),
    )
    expect(await screen.findByText('已自评：做对了')).toBeInTheDocument()
  })

  it('「做错了」发的是「错」；错题卡按 correct === false 建（自评错与判错同待遇）', async () => {
    const user = userEvent.setup()
    const question = makeQuestion({ id: 'q-sym', answerType: 'symbolic', type: 'solution', answer: 'x = 1' })
    mockApi.getState.mockResolvedValue(makeBlob([question.id]))
    mockApi.getDaily.mockResolvedValue(makeDaily([question]))
    mockApi.postJudge.mockResolvedValue(
      judgeResult({ verdict: 'self_reported', correct: false, answer_type: 'symbolic', canonical: '错' }),
    )

    renderWithProviders(<DrillPage />, { route: '/drill' })
    await user.click(await screen.findByRole('button', { name: '查看答案与解析' }))
    await user.click(screen.getByRole('button', { name: /做错了/ }))

    await waitFor(() =>
      expect(mockApi.postJudge).toHaveBeenCalledWith(expect.objectContaining({ raw_answer: '错' })),
    )
    expect(await screen.findByText('已自评：做错了')).toBeInTheDocument()

    // 自评通道**不画「你的答案 / 标准答案」对比**：那里的"你的答案"只会是「错」两个字，没有信息
    expect(screen.queryByText('你的答案')).not.toBeInTheDocument()

    // 但账要记全：quizDoneIds + 错题卡（`web/js/app.js` 的 `addAttempt` 也是 !correct 就建卡，
    // 自评与判错走同一条路）+ 只有一道题 ⇒ 顺手打卡
    await waitFor(() => expect(mockApi.putState).toHaveBeenCalled())
    const payload = lastPutPayload()
    expect(Object.keys(payload).sort()).toEqual(['cards', 'checkins', 'daily'])
    expect((payload.daily as DailySection).quizDoneIds).toContain('q-sym')

    const cards = payload.cards as Record<string, unknown>
    const mistake = Object.values(cards).find(
      (card) => card && typeof card === 'object' && (card as { questionId?: string }).questionId === 'q-sym',
    ) as Record<string, unknown> | undefined
    expect(mistake).toMatchObject({ type: 'mistake', knowledgeId: 'l1n1', questionId: 'q-sym' })
  })
})

describe('undecidable：不落账、不标记、不泄题', () => {
  it('DOM 里没有 accepted_forms 的内容，且允许改输入重交', async () => {
    const user = userEvent.setup()
    const SECRET = 'SECRET_CANONICAL_42'
    const question = makeQuestion({ id: 'q-r', answerType: 'rational', answer: SECRET })
    mockApi.getState.mockResolvedValue(makeBlob([question.id]))
    mockApi.getDaily.mockResolvedValue(makeDaily([question]))
    mockApi.postJudge
      .mockResolvedValueOnce(
        judgeResult({
          verdict: 'undecidable',
          correct: null,
          canonical: SECRET,
          detail: { reason: 'parse_failed', accepted_forms: [SECRET] },
        }),
      )
      .mockResolvedValueOnce(judgeResult({ verdict: 'server_true', correct: true, canonical: '1/2' }))

    renderWithProviders(<DrillPage />, { route: '/drill' })

    const input = await screen.findByLabelText('你的答案')
    await user.type(input, '1/0')
    await user.click(screen.getByRole('button', { name: '提交答案' }))

    // ① 温和琥珀提示出现，文案按 reason 映射
    const issue = await screen.findByTestId('format-issue')
    expect(issue).toHaveTextContent('输入格式无法解析')
    // ② accepted_forms 里的标准答案**一个字都不许出现**
    expect(document.body.textContent).not.toContain(SECRET)
    expect(document.body.textContent).not.toContain('标准答案')
    // ③ 没有被标记成已做：没有反馈面板、没有"下一题"，输入框仍可编辑
    expect(screen.queryByText('回答正确')).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: '下一题' })).not.toBeInTheDocument()
    expect(screen.getByLabelText('你的答案')).toBeEnabled()

    // ④ 改一改能重交
    await user.clear(screen.getByLabelText('你的答案'))
    await user.type(screen.getByLabelText('你的答案'), '1/2')
    await user.click(screen.getByRole('button', { name: '提交答案' }))
    expect(await screen.findByText('回答正确')).toBeInTheDocument()
    expect(mockApi.postJudge).toHaveBeenCalledTimes(2)
  })
})

describe('判分链路：解析展示 + blob 增量同步', () => {
  it('选择题做错：展示解析、写 cards 错题卡、把题记进 quizDoneIds', async () => {
    const user = userEvent.setup()
    const wrong = makeQuestion({
      id: 'q-choice',
      answerType: 'rational',
      type: 'choice',
      options: ['$-1$', '$-2$', '$2$', '$1$'],
      answer: 'B',
      analysis: '对角线法则：$1 \\times 4 - 2 \\times 3 = -2$。',
    })
    const other = makeQuestion({ id: 'q-next', answerType: 'rational' })
    mockApi.getState.mockResolvedValue(makeBlob(['q-choice', 'q-next']))
    mockApi.getDaily.mockResolvedValue(makeDaily([wrong, other]))
    mockApi.postJudge.mockResolvedValue(
      judgeResult({ verdict: 'server_false', correct: false, canonical: 'B' }),
    )

    renderWithProviders(<DrillPage />, { route: '/drill' })

    await user.click(await screen.findByRole('radio', { name: '选项 A' }))
    await user.click(screen.getByRole('button', { name: '提交答案' }))

    // 解析就在纸面上展开（不是弹窗），并列展示"你的答案 / 标准答案"
    expect(await screen.findByText('回答错误')).toBeInTheDocument()
    expect(screen.getByTestId('answer-analysis')).toHaveTextContent('对角线法则')
    expect(screen.getByText('你的答案')).toBeInTheDocument()
    expect(screen.getByText('标准答案')).toBeInTheDocument()
    // 选项被锁定并标出对错
    expect(screen.getByRole('radio', { name: '选项 A' })).toBeDisabled()
    expect(screen.queryByRole('button', { name: '提交答案' })).not.toBeInTheDocument()

    await waitFor(() => expect(mockApi.putState).toHaveBeenCalled())
    const payload = lastPutPayload()
    // 只发改动段，且绝不含 attempts / settings
    expect(Object.keys(payload).sort()).toEqual(['cards', 'daily'])
    expect((payload.daily as DailySection).quizDoneIds).toContain('q-choice')

    const cards = payload.cards as Record<string, unknown>
    const mistake = Object.values(cards).find(
      (card) => card && typeof card === 'object' && (card as { questionId?: string }).questionId === 'q-choice',
    ) as Record<string, unknown> | undefined
    expect(mistake).toBeTruthy()
    expect(mistake).toMatchObject({
      type: 'mistake',
      knowledgeId: 'l1n1',
      questionId: 'q-choice',
      due: todayStr(), // 错题立刻回炉
      reps: 0,
      interval: 0,
      lapses: 0,
    })
  })

  it('做对不写错题卡；今日题单做完 ⇒ checkins[today].tasksDone = true', async () => {
    const user = userEvent.setup()
    const question = makeQuestion({ id: 'q-only', answerType: 'rational', answer: '1/2' })
    mockApi.getState.mockResolvedValue(makeBlob(['q-only']))
    mockApi.getDaily.mockResolvedValue(makeDaily([question]))
    mockApi.postJudge.mockResolvedValue(judgeResult({ verdict: 'server_true', correct: true, canonical: '1/2' }))

    renderWithProviders(<DrillPage />, { route: '/drill' })

    const input = await screen.findByLabelText('你的答案')
    await user.type(input, '1/2')
    await user.click(screen.getByRole('button', { name: '提交答案' }))

    expect(await screen.findByText('回答正确')).toBeInTheDocument()
    await waitFor(() => expect(mockApi.putState).toHaveBeenCalled())
    const payload = lastPutPayload()
    expect(Object.keys(payload).sort()).toEqual(['checkins', 'daily'])
    const checkins = payload.checkins as Record<string, Record<string, unknown>>
    expect(checkins[todayStr()]?.tasksDone).toBe(true)
  })

  it('判分接口报错时不当成功：给出错误、保留输入', async () => {
    const user = userEvent.setup()
    const question = makeQuestion({ id: 'q-err', answerType: 'rational' })
    mockApi.getState.mockResolvedValue(makeBlob([question.id]))
    mockApi.getDaily.mockResolvedValue(makeDaily([question]))
    mockApi.postJudge.mockRejectedValue(new Error('服务端数据库忙（写锁未释放），稍后重试'))

    renderWithProviders(<DrillPage />, { route: '/drill' })
    const input = await screen.findByLabelText('你的答案')
    await user.type(input, '1/2')
    await user.click(screen.getByRole('button', { name: '提交答案' }))

    expect(await screen.findByRole('alert')).toHaveTextContent('判定失败')
    expect(screen.getByLabelText('你的答案')).toHaveValue('1/2')
    expect(screen.queryByText('回答正确')).not.toBeInTheDocument()
  })
})

describe('报错弹窗：载荷与 500 字上限', () => {
  it('选「排版 / 公式识别错误」并提交，载荷是 {qid, kind, note}，备注夹到 500 字', async () => {
    const user = userEvent.setup()
    const question = makeQuestion({ id: 'q-fb', answerType: 'rational' })
    mockApi.getState.mockResolvedValue(makeBlob([question.id]))
    mockApi.getDaily.mockResolvedValue(makeDaily([question]))
    mockApi.feedbackFile.mockResolvedValue({ ok: true, id: 1, qid: 'q-fb', kind: 'ocr', status: 'open' })

    renderWithProviders(<DrillPage />, { route: '/drill' })

    await user.click(await screen.findByRole('button', { name: '报错' }))
    const textarea = await screen.findByLabelText('补充说明（可选）')

    // 夹断：多打的字符进不去（服务端超长是 400，不能靠它兜）
    fireEvent.change(textarea, { target: { value: 'x'.repeat(520) } })
    expect(textarea).toHaveValue('x'.repeat(500))
    expect(screen.getByText('500 / 500')).toBeInTheDocument()

    await user.click(screen.getByRole('radio', { name: /排版 \/ 公式识别错误/ }))
    await user.click(screen.getByRole('button', { name: '提交反馈' }))

    await waitFor(() =>
      expect(mockApi.feedbackFile).toHaveBeenCalledWith({
        qid: 'q-fb',
        kind: 'ocr',
        note: 'x'.repeat(500),
      }),
    )
  })

  it('不写备注时不发 note 键（服务端对空串与非空串的处理不同）', async () => {
    const user = userEvent.setup()
    const question = makeQuestion({ id: 'q-fb2', answerType: 'rational' })
    mockApi.getState.mockResolvedValue(makeBlob([question.id]))
    mockApi.getDaily.mockResolvedValue(makeDaily([question]))
    mockApi.feedbackFile.mockResolvedValue({ ok: true, id: 2, qid: 'q-fb2', kind: 'stem', status: 'open' })

    renderWithProviders(<DrillPage />, { route: '/drill' })
    await user.click(await screen.findByRole('button', { name: '报错' }))
    await user.click(await screen.findByRole('button', { name: '提交反馈' }))

    await waitFor(() =>
      expect(mockApi.feedbackFile).toHaveBeenCalledWith({ qid: 'q-fb2', kind: 'stem' }),
    )
    expect(mockApi.feedbackFile.mock.calls[0]?.[0]).not.toHaveProperty('note')
  })
})

describe('深链与队列语义', () => {
  it('`?qid=` 直接定位到那一道题，题号切换点可跳题', async () => {
    const user = userEvent.setup()
    const first = makeQuestion({ id: 'q1', answerType: 'rational', stem: '第一题的题干' })
    const second = makeQuestion({ id: 'q2', answerType: 'rational', stem: '第二题的题干' })
    mockApi.getState.mockResolvedValue(makeBlob(['q1', 'q2']))
    mockApi.getDaily.mockResolvedValue(makeDaily([first, second]))

    renderWithProviders(<DrillPage />, { route: '/drill?qid=q2' })

    expect(await screen.findByText('第二题的题干')).toBeInTheDocument()
    expect(screen.getByText('2 / 2')).toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: /第 1 题/ }))
    expect(await screen.findByText('第一题的题干')).toBeInTheDocument()
    expect(screen.getByText('1 / 2')).toBeInTheDocument()
  })

  it('无深链时停在第一道未做题（已做过的跳过）', async () => {
    const done = makeQuestion({ id: 'q-done', answerType: 'rational', stem: '已做过的题', done: true })
    const fresh = makeQuestion({ id: 'q-fresh', answerType: 'rational', stem: '还没做的题' })
    mockApi.getState.mockResolvedValue(makeBlob(['q-done', 'q-fresh'], { daily: { quizDoneIds: ['q-done'] } }))
    mockApi.getDaily.mockResolvedValue(makeDaily([done, fresh]))

    renderWithProviders(<DrillPage />, { route: '/drill' })
    expect(await screen.findByText('还没做的题')).toBeInTheDocument()
    expect(screen.getByText('2 / 2')).toBeInTheDocument()
  })
})

/** 防止 `SELF_ASSESSED_TYPES` 的清单一改而这边悄悄失守。 */
describe('自评类型清单与 api/types 同源', () => {
  it('四类自评与上面对齐', async () => {
    const { SELF_ASSESSED_TYPES: TYPES } = await import('../api/types')
    expect([...TYPES]).toEqual(['self_report', 'symbolic', 'interval', 'set'])
  })
})


describe('单题模式：`/drill?qid=…&any=1`（ADR-063）', () => {
  it('不在今日题单也能练：题目来自 `/api/question`，判分照常，**不碰 blob 的 daily 段**', async () => {
    const user = userEvent.setup()
    const question = makeQuestion({
      id: 'lin.det.77',
      answerType: 'rational',
      type: 'blank',
      stem: '计算三阶行列式',
      answer: '-3',
      analysis: '按第一行展开',
    })
    // 今日题单里**没有**这道题（这就是过去"只能看不能练"的那个场景）
    mockApi.getDaily.mockResolvedValue(makeDaily([]))
    mockApi.getState.mockResolvedValue(makeBlob([]))
    mockApi.getQuestion.mockResolvedValue({ question: { ...question, done: false, wrong: false } })
    mockApi.postJudge.mockResolvedValue(judgeResult({ correct: true, canonical: '-3' }))

    renderWithProviders(<DrillPage />, { route: '/drill?qid=lin.det.77&any=1' })

    // 题面来自单题端点，不是今日题单
    expect(await screen.findByText('计算三阶行列式')).toBeInTheDocument()
    expect(mockApi.getQuestion).toHaveBeenCalledWith('lin.det.77')

    fireEvent.change(screen.getByRole('textbox'), { target: { value: '-3' } })
    await user.click(screen.getByRole('button', { name: /提交/ }))

    await waitFor(() => expect(mockApi.postJudge).toHaveBeenCalled())
    expect(mockApi.postJudge.mock.calls.at(-1)?.[0]).toMatchObject({
      qid: 'lin.det.77',
      raw_answer: '-3',
    })

    // 答对 ⇒ **一次 blob 写都不该发生**：单题模式不碰 `daily`（这题不在今日题单里，
    // 把它标成"今日已完成"就是撒谎）、答对也不建错题卡。判分本身由 `/api/judge` 落 attempts。
    await waitFor(() => expect(mockApi.postJudge).toHaveBeenCalled())
    expect(mockApi.putState).not.toHaveBeenCalled()
  })

  it('单题取不到 ⇒ 明说原因，不是转圈', async () => {
    mockApi.getDaily.mockResolvedValue(makeDaily([]))
    mockApi.getState.mockResolvedValue(makeBlob([]))
    mockApi.getQuestion.mockRejectedValue(new Error('题库没有 lin.det.404'))

    renderWithProviders(<DrillPage />, { route: '/drill?qid=lin.det.404&any=1' })

    expect(await screen.findByText(/这道题没拿到/)).toBeInTheDocument()
  })
})

describe('ADR-071 · 考纲范围跟着本机 prefs 走', () => {
  it('设置里选了「数学二」⇒ /api/daily 带 exam=math2（否则题单里会冒出概率论）', async () => {
    setPrefs({ examTrack: 'math2' })
    const question = makeQuestion({ id: 'q-exam', answerType: 'rational' })
    mockApi.getState.mockResolvedValue(makeBlob([question.id]))
    mockApi.getDaily.mockResolvedValue(makeDaily([question]))

    renderWithProviders(<DrillPage />, { route: '/drill' })

    await waitFor(() => expect(mockApi.getDaily).toHaveBeenCalled())
    const firstCall = mockApi.getDaily.mock.calls[0] as unknown[] | undefined
    expect(firstCall?.[0]).toBe('math2')
  })
})
