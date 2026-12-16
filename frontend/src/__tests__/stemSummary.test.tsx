/**
 * stemSummary.test.tsx —— 题干摘要的三层（结构扫描 / 公式边界 / 预算裁剪）+ 字体闸降级。
 *
 * 这一组用例守的是**列表里那半行字**：它以前显示 `\begin{vmatrix} 9 & -6 \\ …`，
 * 用户看到的是一段给 KaTeX 看的源码。裁决（ADR-038）要求"安全排版预览"，
 * 于是"绝不劈开公式""绝不残留半个命令""字体闸失败不打 KaTeX"就成了可测的硬约束。
 *
 * Stage 4.5 起（审计 P0-3）另有五条**回归钉**，钉的是旧"哨兵字符 + 二次解析"方案的三处
 * 结构性缺陷：哨兵漏到界面上、嵌套环境必错、占位符落在 `$…$` 内部。
 */

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act, render } from '@testing-library/react'
import {
  DEFAULT_MAX_CHARS,
  INLINE_FORMULA_TOKEN,
  LONG_FORMULA_CHARS,
  envDimensions,
  findEnvBlock,
  scanStructure,
  segmentsToPlain,
  summarizeStem,
  type StemSegment,
} from '../components/math/stemSummary'
import { StemPreview } from '../components/math/StemPreview'
import { probeKatexFonts, resetKatexFonts } from '../components/math/katexFonts'

const mathOf = (segments: StemSegment[]): string[] =>
  segments.filter((s): s is { type: 'math'; tex: string } => s.type === 'math').map((s) => s.tex)

const placeholdersOf = (segments: StemSegment[]): { label: string; aria: string }[] =>
  segments
    .filter((s): s is { type: 'placeholder'; label: string; aria: string } => s.type === 'placeholder')
    .map((s) => ({ label: s.label, aria: s.aria }))

beforeEach(() => {
  resetKatexFonts('ok')
})

afterEach(() => {
  resetKatexFonts('ok')
})

describe('① 结构扫描：环境块 / 块级公式 / 行内公式（不再用哨兵字符）', () => {
  it('vmatrix → 段落里只有一个占位，且**不带方括号的视觉文本 + 带方括号的无障碍文本**', () => {
    const segs = summarizeStem('$\\begin{vmatrix} 1 & 2 \\\\ 3 & 4 \\end{vmatrix}$ 的值是？')
    expect(segmentsToPlain(segs)).toBe('[行列式] 的值是？')
    // 关键：占位符**不是**数学段（KaTeX 数学模式里塞中日韩字符会乱排）
    expect(mathOf(segs)).toEqual([])
    expect(placeholdersOf(segs)).toEqual([{ label: '2×2 行列式', aria: '[行列式]' }])
  })

  it('裸写的 vmatrix（无定界符）同样只出一条占位', () => {
    const segs = summarizeStem('计算 \\begin{vmatrix} 9 & -6 \\\\ -6 & 9 \\end{vmatrix} 的特征值')
    expect(mathOf(segs)).toEqual([])
    expect(segmentsToPlain(segs)).toBe('计算 [行列式] 的特征值')
  })

  it.each([
    ['\\begin{pmatrix} 1 & 0 \\\\ 0 & 1 \\end{pmatrix}', '2×2 矩阵', '[矩阵]'],
    ['\\begin{bmatrix} 1 \\\\ 2 \\end{bmatrix}', '矩阵', '[矩阵]'], // 1 列 ⇒ 数不出维数
    ['\\begin{Bmatrix} 1 & 2 & 3 \\\\ 4 & 5 & 6 \\end{Bmatrix}', '2×3 矩阵', '[矩阵]'],
    ['\\begin{matrix} 1 & 2 \\end{matrix}', '矩阵', '[矩阵]'], // 1 行 ⇒ 数不出维数
    ['\\begin{smallmatrix} 1 & 2 \\\\ 3 & 4 \\end{smallmatrix}', '2×2 矩阵', '[矩阵]'],
    ['\\begin{cases} x+y=1 \\\\ x-y=0 \\end{cases}', '分段式', '[分段式]'], // `&` 是对齐符，不数
    ['\\begin{array}{l} a \\\\ b \\end{array}', '公式块', '[公式块]'], // 不认识的环境 ⇒ 兜底
  ])('%s → %s / %s', (source, label, aria) => {
    expect(placeholdersOf(summarizeStem(source))).toEqual([{ label, aria }])
  })

  it('$$…$$ 块级公式 → 公式块（未闭合的按正文处理，不吞掉后文）', () => {
    expect(summarizeStem('$$ \\int_0^1 x^2 \\,\\mathrm{d}x $$')).toEqual([
      { type: 'placeholder', label: '公式块', aria: '[公式块]' },
    ])
    const unclosed = summarizeStem('$$ 1+1 之后还有正文')
    expect(segmentsToPlain(unclosed)).toContain('之后还有正文')
  })

  it('嵌套环境由**深度配平**收口，不是"取第一个 \\end"', () => {
    const source = '\\begin{cases}\\begin{pmatrix}1&0\\\\0&1\\end{pmatrix}, & x>0 \\\\ 0, & x\\le 0\\end{cases}'
    const env = findEnvBlock(source, 0)
    expect(env?.name).toBe('cases')
    expect(env?.end).toBe(source.length) // 整块吃完：没有半个 \\end 漏在外面
    expect(placeholdersOf(summarizeStem(source))).toEqual([{ label: '分段式', aria: '[分段式]' }])
  })
})

describe('② 完整公式边界（只对 raw 段跑 autoLatex / parseRichText）', () => {
  it('已定界的 $…$ 变成**一段**数学段，定界符不外露', () => {
    const segs = summarizeStem('$f(x) \\neq 0$ 时单调')
    expect(mathOf(segs)).toEqual(['f(x) \\neq 0'])
    expect(segmentsToPlain(segs)).toBe('f(x) \\neq 0 时单调')
  })

  it('裸 LaTeX 也能认出公式边界（\\frac 不被当成正文）', () => {
    const segs = summarizeStem('若 \\frac{1}{2} 大于 0')
    expect(mathOf(segs)).toEqual(['\\frac{1}{2}'])
    expect(segmentsToPlain(segs)).toBe('若 \\frac{1}{2} 大于 0')
  })

  it('摘要是单段：换行与连续空白被归一（两行截断交给 CSS）', () => {
    const segs = summarizeStem('第一行\n\n第二行    第三行')
    expect(segmentsToPlain(segs)).toBe('第一行 第二行 第三行')
  })

  it('scanStructure 的三种 kind：placeholder / raw / math 各归各位', () => {
    const parts = scanStructure('设 $A=x$ 且 \\begin{pmatrix}1&0\\\\0&1\\end{pmatrix}')
    expect(parts.map((p) => p.kind)).toEqual(['raw', 'math', 'raw', 'placeholder'])
  })
})

describe('③ 预算裁剪：文本可裁、公式不可劈', () => {
  it('超长行内公式整段换成 [公式]（不截断源码）', () => {
    const long = `\\alpha_{1}+\\beta_{2}+\\gamma_{3}+\\delta_{4}+\\epsilon_{5}+\\zeta_{6}+\\eta_{7}+\\theta_{8}`
    expect(long.length).toBeGreaterThan(LONG_FORMULA_CHARS)
    const segs = summarizeStem(`设 $${long}$ 成立`)
    expect(mathOf(segs)).toEqual([])
    expect(segs).toContainEqual({ type: 'placeholder', label: '公式', aria: INLINE_FORMULA_TOKEN })
    expect(segmentsToPlain(segs)).not.toContain('\\alpha_{1}+\\beta')
  })

  it('放不下剩余预算的公式**整段不进**，并以 … 收尾', () => {
    const head = '甲'.repeat(70)
    const segs = summarizeStem(`${head}$x$`, 72)
    expect(mathOf(segs)).toEqual([])
    expect(segmentsToPlain(segs).endsWith('…')).toBe(true)
  })

  it('普通文本在字符边界裁剪并补 …，总长不超过预算', () => {
    const segs = summarizeStem('乙'.repeat(200), 40)
    const plain = segmentsToPlain(segs)
    expect(plain.endsWith('…')).toBe(true)
    expect(plain.length).toBeLessThanOrEqual(40)
  })

  it('绝不残留半个命令：裁断点落在反斜杠之后也不许留下孤立的 \\', () => {
    // `\;` 不是字母命令，autoLatex 不会包成公式 ⇒ 它就是文本里的一个反斜杠
    const segs = summarizeStem(`${'甲'.repeat(11)}\\${'乙'.repeat(40)}`, 13)
    const plain = segmentsToPlain(segs)
    expect(plain.endsWith('…')).toBe(true)
    expect(/\\[A-Za-z]*$/.test(plain.replace(/…$/, ''))).toBe(false)
    expect(plain).toBe(`${'甲'.repeat(11)}…`)
  })

  it('默认预算是 80（任务书的"约 80 字符等效长度"）', () => {
    expect(DEFAULT_MAX_CHARS).toBe(80)
    const segs = summarizeStem('丙'.repeat(200))
    expect(segmentsToPlain(segs).length).toBeLessThanOrEqual(DEFAULT_MAX_CHARS)
  })
})

/**
 * ④ Stage 4.5 的**五条回归钉**（审计 P0-3 逐条点名）。
 *
 * 它们钉的都是旧方案会漏的那一类：哨兵字符原样上屏、嵌套环境只吃掉内层、
 * 占位符落进数学段导致 KaTeX 在数学模式里排中文。
 */
describe('④ 审计回归：哨兵字符绝不外泄 / 嵌套 / 定界符内外 / 跨行', () => {
  /** 五条用例共用的一条不变量：摘要里**绝不能**出现控制字符或半个环境。 */
  const assertClean = (segs: StemSegment[]): void => {
    const dumped = JSON.stringify(segs)
    expect(dumped).not.toContain('\u0001')          // 旧哨兵
    expect(dumped).not.toContain('\\begin')          // 半个环境源码
    expect(dumped).not.toContain('\\end')
    const plain = segmentsToPlain(segs)
    expect(plain).not.toContain('\u0001')
    expect(plain).not.toMatch(/[「『]/)
  }

  it('① `\\begin{pmatrix}…\\end{pmatrix}^T`：环境后面粘着上标也不漏哨兵', () => {
    const segs = summarizeStem('\\begin{pmatrix} 1 & 2 \\\\ 3 & 4 \\end{pmatrix}^T')
    assertClean(segs)
    expect(placeholdersOf(segs)).toEqual([{ label: '2×2 矩阵', aria: '[矩阵]' }])
    // `^T` 是环境**外面**的正文 ⇒ 它必须还在（不是被占位符吞掉）
    expect(segmentsToPlain(segs)).toBe('[矩阵]^T')
  })

  it('② `设 $A=\\begin{pmatrix}…\\end{pmatrix}$`：占位符从行内公式里被摘出来', () => {
    const segs = summarizeStem('设 $A=\\begin{pmatrix}1&2\\\\3&4\\end{pmatrix}$')
    assertClean(segs)
    expect(placeholdersOf(segs)).toEqual([{ label: '2×2 矩阵', aria: '[矩阵]' }])
    // `A=` 是公式（不是正文），且**没有被二次包裹**成 `$A=$`
    expect(mathOf(segs)).toEqual(['A='])
    // 源码里 `A=` 与矩阵之间本来就没有空格 ⇒ 纯文本也不该凭空加一个
    // （视觉上的间隙由胶囊的 `padding: 0 0.3em` 提供，不靠空格）
    expect(segmentsToPlain(segs)).toBe('设 A=[矩阵]')
  })

  it('③ 分段式里套矩阵：外层 `cases` 收口，内层矩阵不抢镜', () => {
    const segs = summarizeStem('\\begin{cases}\\begin{pmatrix}1&0\\\\0&1\\end{pmatrix}, & x>0 \\\\ 0, & x\\le 0\\end{cases}')
    assertClean(segs)
    expect(placeholdersOf(segs)).toEqual([{ label: '分段式', aria: '[分段式]' }])
    expect(segmentsToPlain(segs)).toBe('[分段式]')
  })

  it('④ `$$\\begin{vmatrix}…\\end{vmatrix}$$`：保留**行列式**标签，不降级成公式块', () => {
    const segs = summarizeStem('$$\\begin{vmatrix}1&2\\\\3&4\\end{vmatrix}$$')
    assertClean(segs)
    expect(placeholdersOf(segs)).toEqual([{ label: '2×2 行列式', aria: '[行列式]' }])
  })

  it('⑤ 跨行的 `$x_1 +\\n x_2$`：先归一空白再扫描，行内公式不因换行断掉', () => {
    const segs = summarizeStem('应满足 $x_1 +\n x_2$ 成立')
    assertClean(segs)
    expect(mathOf(segs)).toEqual(['x_1 + x_2'])
    expect(segmentsToPlain(segs)).toBe('应满足 x_1 + x_2 成立')
  })
})

describe('⑤ envDimensions：纯 LaTeX 数维数', () => {
  it('按 `\\\\` 数行、按 `&` 数列', () => {
    expect(envDimensions('1 & 2 \\\\ 3 & 4')).toEqual({ rows: 2, cols: 2 })
    expect(envDimensions('1 & 2 & 3 \\\\ 4 & 5 & 6 \\\\ 7 & 8 & 9')).toEqual({ rows: 3, cols: 3 })
    expect(envDimensions('1 \\\\ 2')).toBeNull()      // 1 列 ⇒ 不猜
    expect(envDimensions('1 & 2')).toBeNull()          // 1 行 ⇒ 不猜
  })
})

describe('⑥ 渲染：字体闸放行时走 KaTeX，failed 时整段降级纯文本（ADR-033）', () => {
  const text = '$\\begin{vmatrix} 1 & 2 \\\\ 3 & 4 \\end{vmatrix}$ 的值是？$f(x) \\neq 0$'

  it('字体闸 ok ⇒ 行内公式真排版，占位符是**淡灰胶囊**（视觉无方括号、aria 有）', () => {
    resetKatexFonts('ok')
    const { container } = render(<StemPreview text={text} />)
    const root = container.querySelector('[data-stem-preview]')
    expect(root?.getAttribute('data-stem-preview')).toBe('rich')
    expect(container.querySelector('.katex')).not.toBeNull()
    const token = container.querySelector('[data-placeholder]')
    expect(token?.textContent).toBe('2×2 行列式')            // 视觉：无方括号
    expect(token?.getAttribute('aria-label')).toBe('[行列式]') // 语义：有方括号
    // 数学语义靠 MathML 保住（`≠` 不依赖字体私有区字形）
    expect(container.querySelector('.katex-mathml')).not.toBeNull()
  })

  it('字体闸 failed ⇒ KaTeX 不上场，公式回源码（宁可看源码，也不许把 ≠ 显示成 =）', () => {
    resetKatexFonts('failed')
    const { container } = render(<StemPreview text={text} />)
    expect(container.querySelector('.katex')).toBeNull()
    const root = container.querySelector('[data-stem-preview]')
    expect(root?.getAttribute('data-stem-preview')).toBe('plain')
    expect(container.textContent).toContain('[行列式]')
    expect(container.textContent).toContain('\\neq 0')
    expect(container.textContent).not.toMatch(/f\(x\) = 0/)
  })

  it('**订阅了字体闸**：挂载后再落定 failed，已画出的 KaTeX 会被纯文本顶下去', async () => {
    resetKatexFonts('ok')
    const { container } = render(<StemPreview text={text} />)
    expect(container.querySelector('.katex')).not.toBeNull()

    // 走**真实**的状态迁移路径（`probeKatexFonts` → `setState` → 通知订阅者），
    // 而不是直接改模块变量 —— 后者能证明的只有"渲染函数读了状态"，
    // 证明不了"状态变化会触发重渲染"（这两件事失效方式完全不同）。
    await act(async () => {
      await probeKatexFonts({
        fonts: { load: () => Promise.resolve([{ family: 'KaTeX_Main', status: 'error' }]) },
        warn: vi.fn(),
      })
    })

    expect(container.querySelector('.katex')).toBeNull()
    expect(container.querySelector('[data-stem-preview]')?.getAttribute('data-stem-preview')).toBe('plain')
  })

  it('空题面给出占位文案（列表里不出现空白行）', () => {
    const { container } = render(<StemPreview text={null} />)
    expect(container.textContent).toBe('（题干缺失）')
  })
})

describe('⑦ 定界符包裹的环境块：`\\left| \\begin{array}…\\end{array} \\right|`', () => {
  // 语料里 421 个环境块有 208 个是这么写的（`array` 不在 ENVIRONMENTS 里）。
  // 旧实现只摘环境块，把 `\left|` / `\right|` 留在正文 —— 列表摘要成了
  // `\left| 公式块 \right|`，而 `\left|` 单独喂 KaTeX 是 ParseError（屏幕上是一行红字）。
  it.each([
    [
      '\\left| \\begin{array}{cc} 1 & 2 \\\\ 3 & 4 \\end{array} \\right|',
      '2×2 行列式',
      '[行列式]',
    ],
    [
      '\\left[ \\begin{array}{ccc} 1 & 2 & 3 \\\\ 4 & 5 & 6 \\end{array} \\right]',
      '2×3 矩阵',
      '[矩阵]',
    ],
    ['\\left( \\begin{array}{c} 1 \\\\ 2 \\end{array} \\right)', '矩阵', '[矩阵]'],
    ['\\left\\{ \\begin{array}{l} x+y=1 \\\\ x-y=0 \\end{array} \\right.', '方程组', '[方程组]'],
  ])('%s → %s / %s，且不留半个定界符', (source, label, aria) => {
    const segs = summarizeStem(source)
    expect(placeholdersOf(segs)).toEqual([{ label, aria }])
    expect(mathOf(segs)).toEqual([]) // `\left|` 不再单独成段
  })

  it('真实题干：字面 `\\left| 公式块 \\right|` 从摘要里消失', () => {
    const stem =
      '【1.6】求 f(x) = \\left| \\begin{array}{cccc} 2x & x & 1 & 2 \\\\ 1 & x & 1 & -1 \\\\ 3 & 2 & x & 1 \\\\ 1 & 1 & 1 & x \\end{array} \\right| 中 x^{4} 与 x^{3} 的系数.'
    const segs = summarizeStem(stem)
    expect(segmentsToPlain(segs)).toBe('【1.6】求 f(x) = [行列式] 中 x^{4} 与 x^{3} 的系数.')
    expect(mathOf(segs)).not.toContain('\\left|')
    expect(mathOf(segs)).not.toContain('\\right|')
    expect(placeholdersOf(segs)).toEqual([{ label: '4×4 行列式', aria: '[行列式]' }])
  })

  it('`\\right` 缺席 ⇒ 仍吃 `\\left<d>`+环境块（不留 `\\left|` 红字），但绝不吞后文', () => {
    const segs = summarizeStem('设 D = \\left| \\begin{array}{cc} 1 & 2 \\\\ 3 & 4 \\end{array} 的值？')
    // 定界符在 ⇒ 名词按定界符判（行列式），不是兜底「公式块」
    expect(placeholdersOf(segs)).toEqual([{ label: '2×2 行列式', aria: '[行列式]' }])
    expect(mathOf(segs)).not.toContain('\\left|')
    expect(segmentsToPlain(segs)).toContain('的值？')
  })

  it('`\\end{env}` 与 `\\right` 之间夹着内容（`\u0000\\left\\{ … \\end{array} , \\alpha>0 \\right.`）也吃得住', () => {
    // 2026-12-16 外审第 7 轮：8 本书摘要 56 处 `\left\{` 单独进 KaTeX 报错，就是这个夹缝
    const stem =
      '设 F(x,y) = \\left\\{ \\begin{array}{l l} x y, & x \\geqslant 0 \\\\ 0, & x < 0 \\end{array} , \\quad \\alpha > 0 \\right. 求 F'
    const segs = summarizeStem(stem)
    expect(mathOf(segs)).not.toContain('\\left\\{')
    expect(placeholdersOf(segs)).toEqual([{ label: '方程组', aria: '[方程组]' }])
    expect(segmentsToPlain(segs)).toContain('求 F')
  })

  it('`\\left` 后面不是环境块 ⇒ 路径不变（普通 `\\left( … \\right)` 仍走 autoLatex）', () => {
    const segs = summarizeStem('若 \\left( 1 - \\frac{1}{2} \\right) 成立')
    expect(placeholdersOf(segs)).toEqual([])
    expect(mathOf(segs).join('')).toContain('\\left(')
  })
})
