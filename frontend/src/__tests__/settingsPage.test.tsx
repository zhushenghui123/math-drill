/**
 * SettingsPage 的用例（Stage 3）。
 *
 * 这一页的**唯一硬约束**：所有开关只写本机，**一次 `PUT /api/state` 都不发**。
 * 因为后端 `settings` 是 `server_authoritative`（`core/store.py` 的 `RULES`），
 * 前端根本没有合法写路径 —— 一旦这里偷偷发 PUT，就是"越权覆盖 + 下一次合并静默丢掉"。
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
      putSettings: vi.fn(),
    },
  }
})

import { api } from '../api/client'
import type { BlobData } from '../api/types'
import SettingsPage, { serializeSnapshot, snapshotFilename } from '../pages/SettingsPage'
import { renderWithProviders } from '../test/harness'
import { makeBlob } from '../test/fixtures'
import { PREFS_KEY, getLocalPrefs, setPrefs } from '../state/prefs'
import { todayStr } from '../lib/dates'

interface MockApi {
  getState: ReturnType<typeof vi.fn>
  putState: ReturnType<typeof vi.fn>
  putSettings: ReturnType<typeof vi.fn>
}

const mockApi = api as unknown as MockApi

beforeEach(() => {
  mockApi.getState.mockReset()
  mockApi.putState.mockReset()
  mockApi.putSettings.mockReset()
  mockApi.getState.mockResolvedValue(makeBlob([]))
  mockApi.putState.mockImplementation(async (data: BlobData, base: number) => ({ server_version: base + 1, data }))
  mockApi.putSettings.mockImplementation(async (payload: { base_version: number; settings: unknown }) => ({
    server_version: payload.base_version + 1,
    data: { settings: payload.settings as never },
  }))
})

describe('本机偏好：即时写入 localStorage，且绝不 PUT settings', () => {
  it('切考试范围 ⇒ 写进本机存储，且没有 PUT', async () => {
    const user = userEvent.setup()
    renderWithProviders(<SettingsPage />, { route: '/settings' })

    await user.click(await screen.findByRole('button', { name: '数学三' }))

    expect(getLocalPrefs().examTrack).toBe('math3')
    expect(window.localStorage.getItem(PREFS_KEY)).toContain('math3')
    expect(mockApi.putState).not.toHaveBeenCalled()
  })

  it('改目标考试日期 ⇒ 落盘；「清空」写空串（不是删键）', async () => {
    const user = userEvent.setup()
    renderWithProviders(<SettingsPage />, { route: '/settings' })

    const input = await screen.findByLabelText('目标考试日期')
    // 注意：`makeBlob` 的 settings 里本来就有 examDate=2027-12-20（服务端初始值），
    // 这里必须换一个**不同**的日期，否则 fireEvent.change 因"值没变"而不会触发 onChange。
    expect(input).toHaveValue('2027-12-20') // 先证明回落生效
    // `<input type="date">` 在 jsdom 里没有分段编辑行为，直接 change 才是可靠写法
    fireEvent.change(input, { target: { value: '2028-06-07' } })
    await waitFor(() => expect(getLocalPrefs().examDate).toBe('2028-06-07'))

    await user.click(screen.getByRole('button', { name: '清空' }))
    await waitFor(() => expect(getLocalPrefs().examDate).toBe(''))
    expect(mockApi.putState).not.toHaveBeenCalled()
  })

  it('「显示快捷键提示条」开关 ⇒ 写本机布尔', async () => {
    const user = userEvent.setup()
    renderWithProviders(<SettingsPage />, { route: '/settings' })

    const toggle = await screen.findByRole('switch', { name: '显示快捷键提示条' })
    expect(toggle).toHaveAttribute('aria-checked', 'true')

    await user.click(toggle)
    await waitFor(() => expect(getLocalPrefs().showKeyboardHints).toBe(false))
    expect(mockApi.putState).not.toHaveBeenCalled()
  })

  it('每日新学考点数：步进器夹在 1–6', async () => {
    const user = userEvent.setup()
    setPrefs({ dailyNew: 1 })
    renderWithProviders(<SettingsPage />, { route: '/settings' })

    expect(await screen.findByTestId('daily-new-value')).toHaveTextContent('1')
    expect(screen.getByRole('button', { name: '减少每日新学考点数' })).toBeDisabled()

    for (let i = 0; i < 7; i += 1) {
      const plus = screen.getByRole('button', { name: '增加每日新学考点数' })
      if ((plus as HTMLButtonElement).disabled) break
      await user.click(plus)
    }
    await waitFor(() => expect(screen.getByTestId('daily-new-value')).toHaveTextContent('6'))
    expect(getLocalPrefs().dailyNew).toBe(6)
    expect(screen.getByRole('button', { name: '增加每日新学考点数' })).toBeDisabled()
  })

  it('恢复默认偏好 ⇒ 清空本机存储（服务端 settings 重新生效）', async () => {
    const user = userEvent.setup()
    setPrefs({ examTrack: 'math3', dailyNew: 5 })
    renderWithProviders(<SettingsPage />, { route: '/settings' })

    await user.click(await screen.findByRole('button', { name: '恢复默认' }))
    await waitFor(() => expect(window.localStorage.getItem(PREFS_KEY)).toBeNull())
    expect(mockApi.putState).not.toHaveBeenCalled()
    // ADR-063：服务端那份 `settings` 也要清（只清本机的话，另一台设备的设置会兜回来）
    await waitFor(() => expect(mockApi.putSettings).toHaveBeenCalled())
    expect(mockApi.putSettings.mock.calls.at(-1)?.[0]).toMatchObject({ settings: {} })
  })

  it('改一项就推一份**生效值**到服务端（`PUT /api/settings`，不是 `/api/state`）', async () => {
    const user = userEvent.setup()
    // 本机没设过 examTrack；服务端 settings 里有 examTrack=math2 ⇒ 生效值是 math2
    mockApi.getState.mockResolvedValue(
      makeBlob([], { settings: { examTrack: 'math2', examDate: '2027-12-20', llm: { key: 'x' } } }),
    )
    renderWithProviders(<SettingsPage />, { route: '/settings' })

    const toggle = await screen.findByRole('switch', { name: '显示快捷键提示条' })
    await user.click(toggle)

    await waitFor(() => expect(mockApi.putSettings).toHaveBeenCalled())
    const payload = mockApi.putSettings.mock.calls.at(-1)?.[0] as {
      base_version: number
      settings: Record<string, unknown>
    }
    // 四个键**全量**（生效值），不是"本机显式设过的那两个"——
    // 只推显式键会把服务端那份 examTrack 抹掉，层叠兜底随即退回默认（这是真会发生的回归）
    expect(payload.settings).toMatchObject({
      examTrack: 'math2',
      examDate: '2027-12-20',
      showKeyboardHints: false,
    })
    // 旧控制台的遗留键（`llm`）不跟着推上去（settings 段现在只有这四个键）
    expect(payload.settings).not.toHaveProperty('llm')
    expect(mockApi.putState).not.toHaveBeenCalled()
  })
})

describe('数据管理：导出快照', () => {
  it('文件名与内容都是纯函数（可测）', () => {
    expect(snapshotFilename('2026-12-14')).toBe('math-drill-state-2026-12-14.json')
    expect(snapshotFilename('')).toBe(`math-drill-state-${todayStr()}.json`)
    expect(JSON.parse(serializeSnapshot({ daily: { quizIds: ['a'] } }))).toEqual({ daily: { quizIds: ['a'] } })
    expect(serializeSnapshot(undefined)).toBe('{}')
  })

  it('点「导出 JSON」不抛错，且真的发起一次下载', async () => {
    const user = userEvent.setup()
    const createObjectURL = vi.fn(() => 'blob:mock')
    const revokeObjectURL = vi.fn()
    // jsdom 没有 createObjectURL —— 这里临时补上，证明代码走的是"真下载"这一支
    Object.assign(URL, { createObjectURL, revokeObjectURL })
    const clickSpy = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {})

    renderWithProviders(<SettingsPage />, { route: '/settings' })
    await user.click(await screen.findByRole('button', { name: /导出 JSON/ }))

    await waitFor(() => expect(createObjectURL).toHaveBeenCalled())
    expect(clickSpy).toHaveBeenCalled()
    expect(revokeObjectURL).toHaveBeenCalledWith('blob:mock')
    clickSpy.mockRestore()
  })
})

describe('同步与渲染状态（只读）', () => {
  it('展示同步状态、KaTeX 字体闸与会话状态', async () => {
    renderWithProviders(<SettingsPage />, { route: '/settings' })

    expect(await screen.findByTestId('settings-sync-status')).toHaveTextContent(/已同步 v3/)
    // KaTeX 字体闸在 jsdom 里可能是 pending（字体探测不会真的完成），两种都算正常
    expect(screen.getByText(/^(ok|pending)$/)).toBeInTheDocument()
    expect(screen.getByText('已鉴权')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: /立即刷新状态/ })).toBeInTheDocument()
  })
})
