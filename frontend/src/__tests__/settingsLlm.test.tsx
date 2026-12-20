/**
 * 设置页的「AI 教练模型」分组（ADR-069，BYOK 前端入口）。
 *
 * 这一组用例盯的是**五条边界**，每条都是能悄悄坏掉的那种：
 *
 * ① 三种状态各自的话术（未配置 / 管理员默认凭据可用 / 已配置只露末 4 位）；
 * ② 保存 ⇒ 发 `PUT /coach-api/settings/llm`、**保存后输入框清空**、**localStorage 里没有 key**；
 * ③ 清除 ⇒ 发 `DELETE` 并回到"未配置"；
 * ④ 本地拦截（含空格 / 非 ASCII / 空）⇒ **一次请求都不发**；
 * ⑤ 懒：没开教练功能时整个分组不渲染（`/coach-api/*` 零请求）。
 */

import { beforeEach, describe, expect, it, vi } from 'vitest'
import { screen, waitFor } from '@testing-library/react'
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

vi.mock('../coach/transport', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../coach/transport')>()
  return {
    ...actual,
    getLlmSettings: vi.fn(),
    putLlmSettings: vi.fn(),
    deleteLlmSettings: vi.fn(),
  }
})

import { api } from '../api/client'
import * as transport from '../coach/transport'
import LlmModelGroup, { keyProblem } from '../components/settings/LlmModelGroup'
import SettingsPage from '../pages/SettingsPage'
import { renderWithProviders } from '../test/harness'
import { makeBlob } from '../test/fixtures'

const mockApi = api as unknown as {
  getState: ReturnType<typeof vi.fn>
  putState: ReturnType<typeof vi.fn>
  putSettings: ReturnType<typeof vi.fn>
}
const mockGet = vi.mocked(transport.getLlmSettings)
const mockPut = vi.mocked(transport.putLlmSettings)
const mockDelete = vi.mocked(transport.deleteLlmSettings)

const PROVIDERS = ['deepseek', 'moonshot', 'openai', 'siliconflow', 'zhipu']

function view(over: Partial<transport.LlmSettingsView> = {}): transport.LlmSettingsView {
  return {
    configured: false,
    provider: null,
    provider_url: null,
    model: null,
    key_hint: null,
    providers: PROVIDERS,
    fallback_available: false,
    ...over,
  }
}

beforeEach(() => {
  vi.unstubAllEnvs()
  mockApi.getState.mockReset()
  mockApi.putState.mockReset()
  mockApi.putSettings.mockReset()
  mockGet.mockReset()
  mockPut.mockReset()
  mockDelete.mockReset()
  mockApi.getState.mockResolvedValue(makeBlob([]))
  localStorage.clear()
})

describe('本地校验（纯函数）', () => {
  it('空 / 含空白 / 非 ASCII 各自有话说，正常 key 过', () => {
    expect(keyProblem('')).toContain('请先填入')
    expect(keyProblem('   ')).toContain('请先填入')
    expect(keyProblem('sk-ab cd1234')).toContain('空白')
    expect(keyProblem('sk-ab中文1234')).toContain('ASCII')
    expect(keyProblem('sk-1234567890abcdef')).toBeNull()
  })
})

describe('三种状态的话术', () => {
  it('未配置且没有回落 ⇒ 说清楚"填写后即可使用"', async () => {
    mockGet.mockResolvedValue(view())
    renderWithProviders(<LlmModelGroup />)
    expect(await screen.findByText(/尚未配置/)).toBeInTheDocument()
    expect(screen.getByTestId('llm-status-badge')).toHaveTextContent('未配置')
  })

  it('管理员默认凭据可用 ⇒ 说清楚"可以单独覆盖"', async () => {
    mockGet.mockResolvedValue(view({ fallback_available: true }))
    renderWithProviders(<LlmModelGroup />)
    expect(await screen.findByText(/管理员默认凭据可用/)).toBeInTheDocument()
    expect(screen.getByTestId('llm-status-badge')).toHaveTextContent('默认凭据')
  })

  it('已配置 ⇒ 只显示末 4 位（key_hint），绝不回显全文', async () => {
    mockGet.mockResolvedValue(
      view({ configured: true, provider: 'deepseek', model: 'deepseek-chat', key_hint: '…cdef' }),
    )
    renderWithProviders(<LlmModelGroup />)
    const text = await screen.findByTestId('llm-status-text')
    expect(text).toHaveTextContent('已配置 · deepseek · deepseek-chat · 密钥末位 …cdef')
    expect(text.textContent).not.toContain('sk-')
  })
})

describe('保存与清除', () => {
  it('保存 ⇒ PUT，且保存成功之后输入框被清空、localStorage 里没有 key', async () => {
    const user = userEvent.setup()
    mockGet.mockResolvedValue(view())
    mockPut.mockResolvedValue(view({ configured: true, provider: 'deepseek', key_hint: '…cdef' }))
    renderWithProviders(<LlmModelGroup />)

    const keyInput = await screen.findByLabelText('API Key')
    await user.type(keyInput, 'sk-1234567890abcdef')
    await user.click(screen.getByRole('button', { name: /保存/ }))

    await waitFor(() => expect(mockPut).toHaveBeenCalledTimes(1))
    expect(mockPut).toHaveBeenCalledWith(
      expect.objectContaining({ api_key: 'sk-1234567890abcdef' }),
    )
    await waitFor(() => expect(screen.getByLabelText('API Key')).toHaveValue(''))
    // ★ 明文 key 不许落到任何浏览器存储里
    for (let i = 0; i < localStorage.length; i += 1) {
      const k = localStorage.key(i) ?? ''
      expect(localStorage.getItem(k) ?? '').not.toContain('sk-1234567890abcdef')
    }
    expect(sessionStorage.length).toBe(0)
  })

  it('清除 ⇒ DELETE，状态回到未配置', async () => {
    const user = userEvent.setup()
    mockGet.mockResolvedValue(view({ configured: true, provider: 'deepseek', key_hint: '…cdef' }))
    mockDelete.mockResolvedValue(view())
    renderWithProviders(<LlmModelGroup />)

    await screen.findByTestId('llm-status-text')
    await user.click(screen.getByRole('button', { name: /清除/ }))
    await waitFor(() => expect(mockDelete).toHaveBeenCalledTimes(1))
    expect(await screen.findByText(/尚未配置/)).toBeInTheDocument()
  })

  it('本地校验不过 ⇒ 一次 PUT 都不发', async () => {
    const user = userEvent.setup()
    mockGet.mockResolvedValue(view())
    renderWithProviders(<LlmModelGroup />)

    const keyInput = await screen.findByLabelText('API Key')
    await user.type(keyInput, 'sk-有中文')
    await user.click(screen.getByRole('button', { name: /保存/ }))

    expect(await screen.findByTestId('llm-form-error')).toHaveTextContent('ASCII')
    expect(mockPut).not.toHaveBeenCalled()
  })

  it('后端 400 ⇒ 把 detail 原样显示出来（不吞成"保存失败"）', async () => {
    const user = userEvent.setup()
    mockGet.mockResolvedValue(view())
    mockPut.mockRejectedValue(new transport.ApiError(400, '不认识的提供商 id', null, null))
    renderWithProviders(<LlmModelGroup />)

    await user.type(await screen.findByLabelText('API Key'), 'sk-1234567890abcdef')
    await user.click(screen.getByRole('button', { name: /保存/ }))
    expect(await screen.findByTestId('llm-form-error')).toHaveTextContent('不认识的提供商 id')
  })
})

describe('供应商枚举来自服务端（不抄一份）', () => {
  it('下拉选项 = 实例默认 + 服务端返回的 providers', async () => {
    const user = userEvent.setup()
    mockGet.mockResolvedValue(view({ providers: ['deepseek', 'moonshot'] }))
    renderWithProviders(<LlmModelGroup />)

    await user.click(await screen.findByRole('combobox', { name: '模型供应商' }))
    expect(await screen.findByRole('option', { name: 'moonshot' })).toBeInTheDocument()
    expect(screen.getByRole('option', { name: 'deepseek' })).toBeInTheDocument()
  })
})

describe('懒：没开教练功能时设置页不碰 /coach-api', () => {
  it('VITE_COACH_ENABLED 未设 ⇒ 整个分组不渲染，GET 零请求', async () => {
    vi.stubEnv('VITE_COACH_ENABLED', '')
    renderWithProviders(<SettingsPage />, { route: '/settings' })
    await screen.findByText('设置')
    expect(screen.queryByText('AI 教练模型')).toBeNull()
    expect(mockGet).not.toHaveBeenCalled()
  })

  it('VITE_COACH_ENABLED=1 ⇒ 分组出现并发一次 GET', async () => {
    vi.stubEnv('VITE_COACH_ENABLED', '1')
    mockGet.mockResolvedValue(view())
    renderWithProviders(<SettingsPage />, { route: '/settings' })
    expect(await screen.findByText('AI 教练模型')).toBeInTheDocument()
    await waitFor(() => expect(mockGet).toHaveBeenCalledTimes(1))
  })
})
