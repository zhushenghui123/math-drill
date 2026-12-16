/**
 * CoachApprovalBar / CoachApprovalCard 的用例。
 *
 * 钉四件事（都是"少了它审批就变成了盖章"的那种）：
 *   ① 三个研数写工具的参数必须被翻成**人话**（认不出才回退原始 JSON，且**绝不抛**）；
 *   ② 认不出工具 / 畸形 JSON ⇒ 原始参数**默认展开**（那是用户唯一的判断依据）；
 *   ③ 只有两个按钮，`submitting` 时**两个一起** disabled（防连点双发）；
 *   ④ 卡片级 error 就地渲染（不是全局错误条 —— 用户注意力就在这张卡上）。
 */

import { describe, expect, it, vi } from 'vitest'
import { render, screen } from '@testing-library/react'
import {
  CoachApprovalCard,
  approvalTitle,
  describeApprovalArgs,
} from '../../components/coach/CoachApprovalBar'
import type { PendingApproval } from '../../coach/store'

function makeApproval(p: Partial<PendingApproval> = {}): PendingApproval {
  return {
    approvalId: 'a1',
    callId: 'c1',
    turn: 1,
    toolName: 'math_drill_write_plan',
    arguments: '{"items":[{"qid":"lin.det.01","reason":"补线代"}],"rationale":"今天补线代"}',
    reason: '写操作需要你确认',
    submitting: false,
    error: null,
    ...p,
  }
}

describe('describeApprovalArgs：结构化预览（纯函数）', () => {
  it('write_plan ⇒ 理由 + 题数 + 逐题（含 reason）', () => {
    const p = describeApprovalArgs(
      'math_drill_write_plan',
      '{"items":[{"qid":"q1","reason":"补线代"},"q2"],"rationale":"今天补线代"}',
    )
    expect(p).toEqual({
      kind: 'plan',
      rationale: '今天补线代',
      items: [
        { qid: 'q1', reason: '补线代' },
        { qid: 'q2', reason: null },
      ],
    })
  })

  it('write_plan 空题单 ⇒ 仍可预览（"清空今日题单"由组件文案负责）', () => {
    expect(describeApprovalArgs('math_drill_write_plan', '{"items":[]}')).toEqual({
      kind: 'plan',
      rationale: null,
      items: [],
    })
  })

  it('write_review ⇒ qid + 种类人话 + 摘录 + 依据 + attempt_id', () => {
    const p = describeApprovalArgs(
      'math_drill_write_review',
      '{"qid":"q1","kind":"review","summary":"卡在第二步","reason":"错两次","attempt_id":7}',
    )
    expect(p).toEqual({
      kind: 'review',
      qid: 'q1',
      kindLabel: '复盘',
      summary: '卡在第二步',
      reason: '错两次',
      attemptId: 7,
    })
  })

  it('set_difficulty ⇒ 难度数字翻成中文档位', () => {
    expect(describeApprovalArgs('math_drill_set_difficulty', '{"qid":"q1","difficulty":3}')).toEqual({
      kind: 'difficulty',
      qid: 'q1',
      difficulty: 3,
      difficultyLabel: '进阶',
      reason: null,
    })
  })

  it('★ 认不出就 null（不猜、不抛），由组件回退原始 JSON', () => {
    expect(describeApprovalArgs('math_drill_pick', '{"a":1}')).toBeNull()
    expect(describeApprovalArgs('math_drill_write_plan', '{not json')).toBeNull()
    expect(describeApprovalArgs('math_drill_write_plan', '[1,2]')).toBeNull()
    expect(describeApprovalArgs('math_drill_write_plan', '{"items":"q1"}')).toBeNull()
    expect(describeApprovalArgs('math_drill_write_review', '{"qid":"q1","kind":"weird","summary":"x"}')).toBeNull()
    expect(describeApprovalArgs('math_drill_set_difficulty', '{"qid":"q1","difficulty":9}')).toBeNull()
    expect(describeApprovalArgs('math_drill_set_difficulty', '{"qid":"q1","difficulty":"3"}')).toBeNull()
  })

  it('动作标题：三个写工具都有中文名，其它原样显示', () => {
    expect(approvalTitle('math_drill_write_plan')).toBe('写入今日题单')
    expect(approvalTitle('math_drill_write_review')).toBe('写回复盘评语')
    expect(approvalTitle('math_drill_set_difficulty')).toBe('标注题目难度')
    expect(approvalTitle('some_new_tool')).toBe('some_new_tool')
  })
})

describe('CoachApprovalCard：渲染与交互', () => {
  it('人话摘要渲染出来（题号与理由都在），且原始 JSON 是折叠的', () => {
    render(<CoachApprovalCard approval={makeApproval()} onDecide={vi.fn()} />)

    expect(screen.getByText(/需要你批准：写入今日题单/)).toBeInTheDocument()
    expect(screen.getByText('今天补线代')).toBeInTheDocument()
    expect(screen.getByText('lin.det.01')).toBeInTheDocument()
    expect(screen.getByText(/— 补线代/)).toBeInTheDocument()
    expect(screen.getByText('原始参数 JSON')).toBeInTheDocument()
  })

  it('★ 认不出的工具 ⇒ 原始参数默认展开（`<details open>`）', () => {
    const { container } = render(
      <CoachApprovalCard
        approval={makeApproval({ toolName: 'unknown_tool', arguments: '{"x":1}' })}
        onDecide={vi.fn()}
      />,
    )
    const details = container.querySelector('details')
    expect(details?.hasAttribute('open')).toBe(true)
    expect(screen.getByText('参数')).toBeInTheDocument()
  })

  it('★ 只有两个按钮（没有"以后都自动批准"）', () => {
    render(<CoachApprovalCard approval={makeApproval()} onDecide={vi.fn()} />)
    const buttons = screen.getAllByRole('button')
    // 卡片里：summary 不是 button（details/summary），所以只有拒绝 + 批准
    expect(buttons.map((b) => b.textContent)).toEqual(['拒绝', '批准本次'])
  })

  it('点批准/拒绝各自把正确的 decision 传出去', () => {
    const onDecide = vi.fn()
    render(<CoachApprovalCard approval={makeApproval()} onDecide={onDecide} />)

    screen.getByTestId('coach-approval-allow').click()
    expect(onDecide).toHaveBeenLastCalledWith('a1', 'allow')

    screen.getByTestId('coach-approval-deny').click()
    expect(onDecide).toHaveBeenLastCalledWith('a1', 'deny')
  })

  it('★ submitting ⇒ 两个按钮一起 disabled（防连点双发）', () => {
    render(<CoachApprovalCard approval={makeApproval({ submitting: true })} onDecide={vi.fn()} />)
    expect(screen.getByTestId('coach-approval-allow')).toBeDisabled()
    expect(screen.getByTestId('coach-approval-deny')).toBeDisabled()
    expect(screen.getByTestId('coach-approval-allow')).toHaveTextContent('已提交…')
  })

  it('卡片级 error 就地渲染（role=alert）', () => {
    render(<CoachApprovalCard approval={makeApproval({ error: '服务端挂了（500）' })} onDecide={vi.fn()} />)
    expect(screen.getByRole('alert')).toHaveTextContent('服务端挂了（500）')
  })

  it('空参数 ⇒ 不渲染参数区（不画一个空的 pre）', () => {
    const { container } = render(
      <CoachApprovalCard approval={makeApproval({ arguments: '' })} onDecide={vi.fn()} />,
    )
    expect(container.querySelector('details')).toBeNull()
  })
})
