/**
 * QbankPage 的用例（Stage 3）。
 *
 * 这一页最该钉的是**契约**，不是像素：
 *   ① 筛选参数 fail-closed（`difficulty` 只 1–4、布尔只认 true/false）；
 *   ② 详情**绝不剧透答案**（ADR-017），且三态 `null` 显示"待自评"而不是"做错"；
 *   ③ `notes` 的 `kind` 含未知值时**原样输出**；
 *   ④ 报错弹窗真的打到 `POST /m/feedback/file`。
 */

import { beforeEach, describe, expect, it, vi } from 'vitest'
import { screen, waitFor } from '@testing-library/react'
import { useLocation, useNavigationType } from 'react-router-dom'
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
      qbankList: vi.fn(),
      qbankDetail: vi.fn(),
      feedbackFile: vi.fn(),
    },
  }
})

import { api } from '../api/client'
import type { BlobData } from '../api/types'
import QbankPage, { hasActiveFilters, readFilters, toListParams } from '../pages/QbankPage'
import { renderWithProviders } from '../test/harness'
import {
  makeBlob,
  makeDaily,
  makeKp,
  makeQbankDetail,
  makeQbankDetailQuestion,
  makeQbankItem,
  makeQbankList,
} from '../test/fixtures'

interface MockApi {
  getState: ReturnType<typeof vi.fn>
  putState: ReturnType<typeof vi.fn>
  getDaily: ReturnType<typeof vi.fn>
  getKp: ReturnType<typeof vi.fn>
  qbankList: ReturnType<typeof vi.fn>
  qbankDetail: ReturnType<typeof vi.fn>
  feedbackFile: ReturnType<typeof vi.fn>
}

const mockApi = api as unknown as MockApi

beforeEach(() => {
  // 只 reset 本文件真正 mock 掉的那七个（`api` 里还有真实方法，不能一把梭）
  for (const fn of [
    mockApi.getState,
    mockApi.putState,
    mockApi.getDaily,
    mockApi.getKp,
    mockApi.qbankList,
    mockApi.qbankDetail,
    mockApi.feedbackFile,
  ]) {
    fn.mockReset()
  }
  mockApi.getState.mockResolvedValue(makeBlob(['q1']))
  mockApi.putState.mockImplementation(async (data: BlobData, base: number) => ({ server_version: base + 1, data }))
  mockApi.getDaily.mockResolvedValue(makeDaily([]))
  mockApi.getKp.mockResolvedValue(makeKp([]))
  mockApi.qbankList.mockResolvedValue(makeQbankList([makeQbankItem({ qid: 'lin.det.1' })]))
  mockApi.qbankDetail.mockResolvedValue(makeQbankDetail(makeQbankDetailQuestion({ qid: 'lin.det.1' })))
  mockApi.feedbackFile.mockResolvedValue({ ok: true, id: 1, qid: 'lin.det.1', kind: 'stem', status: 'open' })
})

describe('筛选参数：URL → 请求（fail-closed）', () => {
  it('合法参数逐个透传，布尔是**真布尔**不是字符串', () => {
    const params = readFilters(
      new URLSearchParams('difficulty=3&learned=true&practiceable=false&done=false&subject=linear'),
    )
    expect(toListParams(params, 60)).toEqual({
      limit: 60,
      difficulty: 3,
      learned: true,
      practiceable: false,
      done: false,
      subject: 'linear',
    })
  })

  it('认不出的值一律不传（difficulty 9 / learned=maybe），绝不猜默认', () => {
    const params = readFilters(new URLSearchParams('difficulty=9&learned=maybe&done=1&wrong=yes'))
    expect(params).toEqual({})
    expect(hasActiveFilters(params)).toBe(false)
    expect(toListParams(params, 60)).toEqual({ limit: 60 })
  })

  it('limit 被夹在 1–200', () => {
    expect(toListParams({}, 999).limit).toBe(200)
    expect(toListParams({}, 0).limit).toBe(1)
  })

  it('页面带着非法 difficulty 打开时，请求里不出现这个参数', async () => {
    renderWithProviders(<QbankPage />, { route: '/qbank?difficulty=9' })
    await waitFor(() => expect(mockApi.qbankList).toHaveBeenCalled())
    expect(mockApi.qbankList.mock.calls[0]?.[0]).toEqual({ limit: 60 })
  })

  it('「另有 N 题未评难度」跟着 counts.difficultyUnrated 出现', async () => {
    mockApi.qbankList.mockResolvedValue(
      makeQbankList([makeQbankItem({ qid: 'a' })], { counts: { matched: 5, returned: 1, difficultyUnrated: 4 } }),
    )
    renderWithProviders(<QbankPage />, { route: '/qbank?difficulty=2' })

    expect(await screen.findByText(/另有 4 题未评难度/)).toBeInTheDocument()
    expect(screen.getByText(/共匹配 5 题（显示 1 题）/)).toBeInTheDocument()
  })
})

describe('详情：不剧透 + 三态 + 复盘 kind', () => {
  it('agent 定级说明条、三态作答（null = 待自评）、未知 kind 原样输出、unverified 徽标', async () => {
    mockApi.qbankDetail.mockResolvedValue(
      makeQbankDetail(makeQbankDetailQuestion({ qid: 'lin.det.1', verify: 'unverified' }), {
        attempts: [
          { id: 1, day: '2026-12-01', verdict: 'server_false', correct: false },
          { id: 2, day: '2026-12-02', verdict: 'self_reported', correct: null },
        ],
        notes: [
          { id: 11, kind: 'grade', summary: '步骤不完整', reason: '缺少一步恒等变形', author: 'agent', src: 'dsh', day: '2026-12-02' },
          // ⚠️ 未知 kind：服务端白名单之外的历史值，必须原样显示
          { id: 12, kind: 'legacy_review' as never, summary: '旧数据', reason: null, author: 'agent', src: 'dsh', day: null },
        ],
      }),
    )

    renderWithProviders(<QbankPage />, { route: '/qbank?qid=lin.det.1' })

    expect(await screen.findByTestId('qbank-stem')).toHaveTextContent('题干')
    expect(screen.getByText(/Agent 评定 D3 进阶/)).toBeInTheDocument()
    expect(screen.getByText(/需要先展开再比较/)).toBeInTheDocument()
    expect(screen.getByText('未审核语料 · 仅浏览')).toBeInTheDocument()

    const chips = screen.getAllByTestId('attempt-chip')
    expect(chips[0]).toHaveTextContent('做错')
    expect(chips[1]).toHaveTextContent('待自评')
    expect(chips[1]).not.toHaveTextContent('做错')

    expect(screen.getByText('Agent 评分')).toBeInTheDocument()
    expect(screen.getByText('legacy_review')).toBeInTheDocument() // 未知 kind 原样
    expect(screen.getByText(/缺少一步恒等变形/)).toBeInTheDocument()
  })

  it('不在今日题单里也**能练**（ADR-063）—— 入口常在，浏览面仍然不剧透', async () => {
    renderWithProviders(<QbankPage />, { route: '/qbank?qid=lin.det.1' })

    // 练题入口与"在不在今日题单"**无关**了：不在题单也给（走 `/drill?qid=…&any=1` 单题轮次）
    const entry = await screen.findByRole('link', { name: /练这道题/ })
    expect(entry).toHaveAttribute('href', '/drill?qid=lin.det.1&any=1')
    // 但**浏览这一面**照旧不剧透：结构上就不该出现"标准答案"这一块
    expect(screen.queryByText('标准答案')).not.toBeInTheDocument()
    expect(screen.queryByText('解析')).not.toBeInTheDocument()
  })

  it('在今日题单里 ⇒ 同一个入口（不再有两套按钮）', async () => {
    mockApi.getDaily.mockResolvedValue(makeDaily([{ ...makeQbankDetailQuestion({ qid: 'lin.det.1' }) } as never]))
    // 题单里那道题的形状是 DailyQuestion（`id` 而不是 `qid`）
    mockApi.getDaily.mockResolvedValue(
      makeDaily([
        {
          id: 'lin.det.1',
          kid: 'l1n1',
          type: 'blank',
          stem: '题干',
          options: null,
          answerType: 'rational',
          source: 'smoke',
          difficulty: 3,
          difficultyBase: 2,
          difficultySource: 'agent',
          chapter: '第八章 行列式',
          subject: 'linear',
          kidTitle: '行列式的定义',
          done: false,
          wrong: false,
        },
      ]),
    )

    renderWithProviders(<QbankPage />, { route: '/qbank?qid=lin.det.1' })
    const entry = await screen.findByRole('link', { name: /练这道题/ })
    expect(entry).toHaveAttribute('href', '/drill?qid=lin.det.1&any=1')
  })

  it('选择题详情：`options` 是 JSON 字符串时也渲染出只读选项（不白屏、不标答案）', async () => {
    mockApi.qbankDetail.mockResolvedValue(
      makeQbankDetail(
        makeQbankDetailQuestion({
          qid: 'lin.det.1',
          type: 'choice',
          answerType: 'rational',
          // ⚠️ 真实形状：JSON 字符串（`/m/qbank/detail` 不 json.loads）
          options: '[{"k": "A", "t": "28"}, {"k": "B", "t": "-33"}, {"k": "C", "t": "31"}]' as never,
        }),
      ),
    )

    renderWithProviders(<QbankPage />, { route: '/qbank?qid=lin.det.1' })
    expect(await screen.findByTestId('qbank-stem')).toBeInTheDocument()
    expect(screen.getByText('28')).toBeInTheDocument()
    expect(screen.getByText('-33')).toBeInTheDocument()
    // 只读选项**不标答案**：不该出现"正确/答案"这类判定文案
    expect(screen.queryByText('标准答案')).not.toBeInTheDocument()
  })

  it('报错弹窗打到 /m/feedback/file（qid + kind + note）', async () => {
    const user = userEvent.setup()
    renderWithProviders(<QbankPage />, { route: '/qbank?qid=lin.det.1' })

    await user.click(await screen.findByRole('button', { name: /报错/ }))
    await user.click(await screen.findByRole('radio', { name: /排版 \/ 公式识别错误/ }))
    await user.click(screen.getByRole('button', { name: '提交反馈' }))

    await waitFor(() => expect(mockApi.feedbackFile).toHaveBeenCalledWith({ qid: 'lin.det.1', kind: 'ocr' }))
  })
})

describe('主从联动', () => {
  it('点左栏一行 ⇒ 右栏加载该题的详情', async () => {
    const user = userEvent.setup()
    mockApi.qbankList.mockResolvedValue(
      makeQbankList([makeQbankItem({ qid: 'lin.det.1', stem: '第一题' }), makeQbankItem({ qid: 'lin.det.2', stem: '第二题' })]),
    )
    mockApi.qbankDetail.mockResolvedValue(makeQbankDetail(makeQbankDetailQuestion({ qid: 'lin.det.2', stem: '第二题题干' })))

    renderWithProviders(<QbankPage />, { route: '/qbank' })
    // 未选题：右栏是空态
    expect(await screen.findByTestId('qbank-empty-detail')).toBeInTheDocument()

    await user.click(await screen.findByText('第二题'))
    await waitFor(() => expect(mockApi.qbankDetail).toHaveBeenCalledWith('lin.det.2'))
    expect(await screen.findByTestId('qbank-stem')).toHaveTextContent('第二题题干')
  })

  it('双栏阈值是 `lg`(1024)：768px 上不许出现「侧栏 + 列表 + 详情」三栏挤压', async () => {
    // Stage 4.5 审计 P0-4：`AppShell` 的侧栏在 md(768px) 就展开 216px，若这里也在 md 展开双栏，
    // 768px 视口就是三栏挤压。断点写错在 jsdom 里看不出（没有 CSS），所以直接钉 className。
    mockApi.qbankList.mockResolvedValue(makeQbankList([makeQbankItem({ qid: 'lin.det.1', stem: '第一题' })]))
    renderWithProviders(<QbankPage />, { route: '/qbank?qid=lin.det.1' })
    const aside = await screen.findByLabelText('题目列表')

    expect(aside.className).toContain('lg:w-[380px]')
    expect(aside.className).not.toContain('md:w-[380px]')
    // "藏列表 / 藏详情"与移动返回栏必须同一个阈值，否则会有一档宽度没有任何出口
    expect(aside.className).toContain('hidden lg:block')
    const backBar = screen.getByRole('button', { name: '返回题库' }).parentElement
    expect(backBar?.className).toContain('lg:hidden')
    expect(backBar?.className).not.toContain('md:hidden')
  })

  it('打开详情是 **push**、返回是 **replace**（手机系统返回键必须能退回列表）', async () => {
    const user = userEvent.setup()
    mockApi.qbankList.mockResolvedValue(
      makeQbankList([makeQbankItem({ qid: 'lin.det.1', stem: '第一题' }), makeQbankItem({ qid: 'lin.det.2', stem: '第二题' })]),
    )
    mockApi.qbankDetail.mockResolvedValue(makeQbankDetail(makeQbankDetailQuestion({ qid: 'lin.det.2' })))

    function NavProbe() {
      const location = useLocation()
      const type = useNavigationType()
      return <span data-testid="nav" data-type={type} data-search={location.search} />
    }

    renderWithProviders(
      <>
        <QbankPage />
        <NavProbe />
      </>,
      { route: '/qbank' },
    )

    await user.click(await screen.findByText('第二题'))
    await waitFor(() => expect(screen.getByTestId('nav').getAttribute('data-search')).toContain('qid=lin.det.2'))
    // `replace` 会把列表那条历史就地替换 ⇒ 系统返回直接退出题库页，用户回不到列表
    expect(screen.getByTestId('nav').getAttribute('data-type')).toBe('PUSH')

    await user.click(screen.getByRole('button', { name: '返回题库' }))
    await waitFor(() => expect(screen.getByTestId('nav').getAttribute('data-search')).not.toContain('qid='))
    expect(screen.getByTestId('nav').getAttribute('data-type')).toBe('REPLACE')
  })

  it('列表计数行与「加载至 200 题」按钮（matched > returned 时）', async () => {
    mockApi.qbankList.mockResolvedValue(
      makeQbankList([makeQbankItem({ qid: 'a' })], { counts: { matched: 120, returned: 60, difficultyUnrated: 0 } }),
    )
    renderWithProviders(<QbankPage />, { route: '/qbank' })

    expect(await screen.findByText(/共匹配 120 题（显示 60 题）/)).toBeInTheDocument()
    expect(screen.getByRole('button', { name: /加载至 200 题/ })).toBeInTheDocument()
  })
})
