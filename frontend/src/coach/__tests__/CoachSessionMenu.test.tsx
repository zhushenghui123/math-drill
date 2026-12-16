/**
 * CoachSessionMenu —— 顶栏的「会话」下拉（段 6 起替换掉那条 240px 常驻会话侧栏）。
 *
 * 钉四件事：
 *   ① **默认没有列表**（只在 popover 打开时才有会话行）—— 这是撤掉侧栏的实质；
 *   ② 打开后焦点落在当前会话那一行，`↑↓` 在行间移动；
 *   ③ 点击一行 ⇒ 回调 + 弹层收起；
 *   ④ 行内重命名 / 列表级错误（删除 409）就地可见。
 */

import { describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { CoachSessionMenu } from '../../components/coach/CoachSessionMenu'
import type { Session } from '../types'

const sessions: Session[] = [
  { id: 's1', title: '会话一', created_at: '', updated_at: '' },
  { id: 's2', title: '会话二', created_at: '', updated_at: '' },
]

function setup(over: Partial<React.ComponentProps<typeof CoachSessionMenu>> = {}) {
  const onSelect = vi.fn()
  const onRename = vi.fn()
  const onDelete = vi.fn()
  render(
    <CoachSessionMenu
      sessions={sessions}
      currentSessionId="s2"
      onSelect={onSelect}
      onRename={onRename}
      onDelete={onDelete}
      {...over}
    />,
  )
  return { onSelect, onRename, onDelete }
}

const open = (): void => {
  fireEvent.click(screen.getByTestId('coach-session-trigger'))
}

const rowOf = (sid: string): HTMLElement => document.querySelector<HTMLElement>(`[data-session-row="${sid}"]`)!

describe('CoachSessionMenu', () => {
  it('★ 默认不渲染任何会话行（列表只在 popover 打开时存在）', () => {
    setup()
    expect(screen.queryByText('会话一')).toBeNull()
    expect(document.querySelector('[data-session-row]')).toBeNull()
    expect(screen.getByTestId('coach-session-trigger').getAttribute('aria-expanded')).toBe('false')
  })

  it('★ 点开 ⇒ 列出全部会话，当前会话带 aria-current，触发器 aria-expanded=true', async () => {
    setup()
    open()
    expect(await screen.findByText('会话一')).toBeInTheDocument()
    expect(screen.getByText('会话二')).toBeInTheDocument()
    expect(rowOf('s2').getAttribute('aria-current')).toBe('true')
    expect(rowOf('s1').getAttribute('aria-current')).toBeNull()
    expect(screen.getByTestId('coach-session-trigger').getAttribute('aria-expanded')).toBe('true')
  })

  it('★ 打开后焦点落在当前会话那一行；↓ 下移、↑ 回折（不是循环到底）', async () => {
    setup()
    open()
    await screen.findByText('会话一')
    // 焦点初始化走的是 `setTimeout(0)`
    await waitFor(() => {
      expect(document.activeElement).toBe(rowOf('s2'))
    })
    fireEvent.keyDown(document.activeElement!, { key: 'ArrowUp' })
    expect(document.activeElement).toBe(rowOf('s1'))
    // 已到第一行，再 ↑ 折到最后一行
    fireEvent.keyDown(document.activeElement!, { key: 'ArrowUp' })
    expect(document.activeElement).toBe(rowOf('s2'))
  })

  it('★ 点一行 ⇒ onSelect(sid) 且弹层收起', async () => {
    const { onSelect } = setup()
    open()
    fireEvent.click(await screen.findByText('会话一'))
    expect(onSelect).toHaveBeenCalledWith('s1')
    await waitFor(() => {
      expect(document.querySelector('[data-session-row]')).toBeNull()
    })
  })

  it('★ 行内重命名：点 ✎ → Enter ⇒ onRename(sid, 新标题)', async () => {
    const { onRename } = setup()
    open()
    fireEvent.click(await screen.findByLabelText('重命名会话 会话一'))
    const input = screen.getByLabelText('会话标题')
    fireEvent.change(input, { target: { value: '改过的标题' } })
    fireEvent.keyDown(input, { key: 'Enter' })
    expect(onRename).toHaveBeenCalledWith('s1', '改过的标题')
  })

  it('★ 列表级错误（删除 409）就地显示在弹层里', async () => {
    setup({ error: '不能删除正在运行的会话' })
    open()
    const alert = await screen.findByRole('alert')
    expect(alert.textContent).toBe('不能删除正在运行的会话')
  })
})
