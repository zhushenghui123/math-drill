/**
 * CoachToolCard 的用例。
 *
 * 钉三件**语义**（不是像素）：
 *   ① 五态可分，且 **`已拒绝` 优先于 `ok=false`**（否则用户会去重试自己刚拒掉的动作）；
 *   ② `ok === null` 是「未确认」**不是**「失败」（重试可能重复副作用）；
 *   ③ 「喂回模型已截断」这个标记必须在展开时可见（否则用户不懂模型为什么只见到头尾）。
 */

import { describe, expect, it, vi } from 'vitest'
import { render, screen } from '@testing-library/react'
import { CoachToolCard, prettyArgs, toolStatus } from '../../components/coach/CoachToolCard'
import type { ToolResult } from '../../coach/projection'

function makeResult(p: Partial<ToolResult> = {}): ToolResult {
  return {
    ok: true,
    preview: '输出内容',
    truncated: false,
    len: 12,
    ...p,
  } as ToolResult
}

describe('toolStatus：五态判据', () => {
  it('没有 result ⇒ 运行中', () => {
    expect(toolStatus(undefined, undefined).kind).toBe('running')
  })

  it('★ 已拒绝优先于 ok=false（否则会显示成"跑了但失败"）', () => {
    expect(toolStatus(makeResult({ ok: false }), 'rejected').kind).toBe('rejected')
    expect(toolStatus(makeResult({ ok: false }), 'rejected').label).toBe('已拒绝')
  })

  it('★ ok === null ⇒ 未确认（不是失败）', () => {
    const s = toolStatus(makeResult({ ok: null as unknown as boolean }), undefined)
    expect(s.kind).toBe('unconfirmed')
    expect(s.label).toBe('未确认')
  })

  it('ok=true 成功 / ok=false 失败', () => {
    expect(toolStatus(makeResult({ ok: true }), undefined).kind).toBe('ok')
    expect(toolStatus(makeResult({ ok: false }), undefined).kind).toBe('failed')
  })
})

describe('prettyArgs', () => {
  it('合法 JSON 缩进展开；非法原样返回；空串返回空', () => {
    expect(prettyArgs('{"a":1}')).toBe('{\n  "a": 1\n}')
    expect(prettyArgs('{oops')).toBe('{oops')
    expect(prettyArgs('   ')).toBe('')
  })
})

describe('CoachToolCard：渲染', () => {
  it('折叠态只显示头部（名称 + 状态），点一下才展开参数与输出', () => {
    const onToggle = vi.fn()
    render(
      <CoachToolCard
        id="c1"
        name="math_drill_pick"
        arguments='{"k":1}'
        result={makeResult({ preview: '结果预览' })}
        expanded={false}
        onToggle={onToggle}
      />,
    )

    expect(screen.getByText('math_drill_pick')).toBeInTheDocument()
    expect(screen.getByText('成功')).toBeInTheDocument()
    // 折叠时没有输出区
    expect(screen.queryByText('结果预览')).toBeNull()

    screen.getByRole('button').click()
    expect(onToggle).toHaveBeenCalledWith('c1')
  })

  it('展开态显示参数与输出', () => {
    render(
      <CoachToolCard
        id="c1"
        name="math_drill_pick"
        arguments='{"k":1}'
        result={makeResult({ preview: '结果预览' })}
        expanded
        onToggle={vi.fn()}
      />,
    )
    expect(screen.getByText('参数')).toBeInTheDocument()
    expect(screen.getByText('结果预览')).toBeInTheDocument()
  })

  it('★ 已批准（allowed-once）有轻标记', () => {
    render(
      <CoachToolCard
        id="c1"
        name="math_drill_write_plan"
        arguments="{}"
        result={makeResult({ approval: 'allowed-once' } as Partial<ToolResult>)}
        approval="allowed-once"
        expanded={false}
        onToggle={vi.fn()}
      />,
    )
    expect(screen.getByText('已批准')).toBeInTheDocument()
  })

  it('★ 「喂回模型已截断」标记在展开时可见', () => {
    render(
      <CoachToolCard
        id="c1"
        name="math_drill_stem"
        arguments="{}"
        result={makeResult({ modelOutputTruncated: true } as Partial<ToolResult>)}
        expanded
        onToggle={vi.fn()}
      />,
    )
    expect(screen.getByText('喂回模型已截断')).toBeInTheDocument()
  })

  it('★ 拒绝态：显示「已拒绝」而不是「失败」', () => {
    render(
      <CoachToolCard
        id="c1"
        name="math_drill_write_plan"
        arguments="{}"
        result={makeResult({ ok: false })}
        approval="rejected"
        expanded={false}
        onToggle={vi.fn()}
      />,
    )
    expect(screen.getByText('已拒绝')).toBeInTheDocument()
    expect(screen.queryByText('失败')).toBeNull()
  })

  it('没有 result ⇒ 展开后显示"等待工具返回…"', () => {
    render(
      <CoachToolCard id="c1" name="math_drill_stem" arguments="{}" expanded onToggle={vi.fn()} />,
    )
    expect(screen.getByText('等待工具返回…')).toBeInTheDocument()
  })

  it('预览被截断时显示「前 N / 共 M 字符」', () => {
    render(
      <CoachToolCard
        id="c1"
        name="math_drill_stem"
        arguments="{}"
        result={makeResult({ preview: 'abc', truncated: true, len: 900 })}
        expanded
        onToggle={vi.fn()}
      />,
    )
    expect(screen.getByText('前 3 / 共 900 字符')).toBeInTheDocument()
  })
})
