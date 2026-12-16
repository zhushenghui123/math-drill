/**
 * MathText —— 渲染组件本体：字体闸放行 / 降级、公式与正文的注入边界。
 *
 * 这组用例守的是 ADR-033 的**最终形态**：
 *   字体闸判 `failed` ⇒ 用户看到的是 `\neq 0` 原文，**不是** `=0`。
 * 顺带守 XSS：`<script>` 只能作为文本出现在页面上，不能成为节点。
 */

import { beforeEach, describe, expect, it } from 'vitest'
import { render } from '@testing-library/react'
import { MathText, previewText } from '../components/math/MathText'
import { resetKatexFonts } from '../components/math/katexFonts'

describe('MathText', () => {
  beforeEach(() => {
    // 组件挂载时会 ensureKatexFontsProbed()：先落定状态，就它就不会真去 load 字体。
    resetKatexFonts('ok')
  })

  it('字体闸 ok：行内公式交给 KaTeX 排版', () => {
    const { container } = render(<MathText text="$x^2$" />)
    expect(container.querySelector('.katex')).not.toBeNull()
    expect(container.textContent).toContain('x')
  })

  it('块级 $$…$$ 走 display 模式', () => {
    const { container } = render(<MathText text={'$$\\sum_{i=1}^{n} i$$'} />)
    const katex = container.querySelector('.formula-block .katex')
    expect(katex).not.toBeNull()
    expect(container.querySelector('.katex-display')).not.toBeNull()
  })

  it('`f(x) \\neq 0`（裸 LaTeX）也能渲染出来，而且 != 没被吞掉', () => {
    const { container } = render(<MathText text="f(x) \\neq 0" />)
    expect(container.querySelector('.katex')).not.toBeNull()
    // KaTeX 用 MathML 承载语义 —— 断言 ≠ 真的在输出里（不是被静默丢掉的私有区字形）
    expect(container.innerHTML).toContain('≠')
  })

  it('字体闸 failed：**整段退回原文**，一个 .katex 都不许出现', () => {
    resetKatexFonts('failed')
    const { container } = render(<MathText text="f(x) \\neq 0" />)
    expect(container.querySelector('.katex')).toBeNull()
    const raw = container.querySelector('.mock-formula')
    expect(raw).not.toBeNull()
    // 宁可看到 \neq 源码，也不许看到 =0
    expect(raw?.textContent).toContain('\\neq 0')
  })

  it('字体闸 failed 时块级公式同样降级（不留半排版界面）', () => {
    resetKatexFonts('failed')
    const { container } = render(<MathText text={'$$\\begin{pmatrix} 1 & 2 \\\\ 3 & 4 \\end{pmatrix}$$'} />)
    expect(container.querySelector('.katex')).toBeNull()
    expect(container.querySelector('.mock-formula')?.textContent).toContain('pmatrix')
  })

  it('矩阵在字体正常时渲染成 KaTeX 表格（& 与 \\\\ 没被中文边界切断）', () => {
    const { container } = render(
      <MathText text={'$$\\begin{pmatrix} 1 & 2 \\\\ 3 & 4 \\end{pmatrix}$$'} />,
    )
    expect(container.querySelector('.katex')).not.toBeNull()
    expect(container.querySelector('table, .mtable, mtable')).not.toBeNull()
  })

  it('防 XSS：<script> 只会作为文本出现在页面上', () => {
    const { container } = render(<MathText text={'<script>alert(1)</script>'} />)
    expect(container.querySelector('script')).toBeNull()
    expect(container.textContent).toContain('<script>alert(1)</script>')
  })

  it('空文本走 fallback，不留一个空 div', () => {
    const { container } = render(<MathText text={null} fallback={<span>暂无题面</span>} />)
    expect(container.textContent).toBe('暂无题面')
  })

  it('previewText 从组件模块也能拿到（调用方不必绕到 autoLatex）', () => {
    expect(previewText('$f(x) \\neq 0$')).toBe('f(x) \\neq 0')
  })
})
