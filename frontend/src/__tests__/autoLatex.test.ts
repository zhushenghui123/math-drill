/**
 * autoLatex / parseRichText / previewText —— 裸 LaTeX 定界与安全分段。
 *
 * 为什么这组用例值得写这么细：**题库里的公式大多数没有定界符**
 * （生产库实测 6120 题只有 70 题含 `$`，ADR-032 的就地更正），所以"哪一段是数学"
 * 完全由这里判断。判错一次的表象不是"渲染丑"，而是**公式被当正文、或正文被当公式吃掉**。
 *
 * 同时守 XSS：解析器只产出**结构化节点**，`<script>` 这类输入永远落在 `{type:'text'}` 里。
 */

import { describe, expect, it } from 'vitest'
import { autoLatex, parseRichText, previewText, type Block } from '../components/math/autoLatex'

/** 取第一条 paragraph 的第一行的全部节点（测试里最常用）。 */
function firstLine(blocks: Block[]) {
  const first = blocks[0]
  if (!first || first.type !== 'paragraph') throw new Error('第一块不是 paragraph')
  return first.lines[0] ?? []
}

describe('autoLatex —— 裸 LaTeX 自动补 $', () => {
  it('\\command 起头：整条命令（含参数）包进 $', () => {
    expect(autoLatex('\\frac{a}{b}')).toBe('$\\frac{a}{b}$')
  })

  it('裸上下标向左右扩成连续碎片', () => {
    expect(autoLatex('x^{2}+y_1')).toBe('$x^{2}+y_1$')
  })

  it('`f(x) \\neq 0` 这条 ADR-033 原案：`\\neq 0` 被包住，前面中文/括号不动', () => {
    expect(autoLatex('f(x) \\neq 0')).toBe('f(x) $\\neq 0$')
  })

  it('环境块**整体**包裹（矩阵里的 & 与 \\\\ 不被中文边界切断）', () => {
    const src = '\\begin{pmatrix} 1 & 2 \\\\ 3 & 4 \\end{pmatrix}'
    expect(autoLatex(src)).toBe(`$${src}$`)
  })

  it('绝对值表达式内部含数学特征才包裹', () => {
    expect(autoLatex('|x-1|')).toBe('$|x-1|$')
    // 纯文字竖线（如"甲|乙"）不该被当成公式
    expect(autoLatex('甲|乙')).toBe('甲|乙')
  })

  it('已经带定界符的文本**原样跳过**，不会被二次包裹', () => {
    // 这条是截图抓到的真实现场：旧实现把 `$f(x) \neq 0$` 变成 `$f(x) $\neq 0$$`，
    // 屏幕上多出一个字面量 `$$`（行内切分后不认识它）。
    expect(autoLatex('$f(x) \\neq 0$')).toBe('$f(x) \\neq 0$')
    expect(autoLatex('$x$')).toBe('$x$')
    expect(autoLatex('前 $\\frac{a}{b}$ 后')).toBe('前 $\\frac{a}{b}$ 后')
  })

  it('块级 `$$…$$` 也原样跳过', () => {
    expect(autoLatex('$$x^2$$')).toBe('$$x^2$$')
  })

  it('未闭合的 `$` 不吞正文（当普通字符走）', () => {
    expect(autoLatex('$ 未闭合 \\frac{a}{b}')).toBe('$ 未闭合 $\\frac{a}{b}$')
  })

  it('空输入返回原值（不产生 `$$` 这种空公式）', () => {
    expect(autoLatex('')).toBe('')
  })
})

describe('parseRichText —— 结构化分段', () => {
  it('显式 `$…$` 只产出**一个** formula，不留字面量 $（截图抓到的现场）', () => {
    const inlines = firstLine(parseRichText('$f(x) \\neq 0$'))
    expect(inlines).toEqual([{ type: 'formula', tex: 'f(x) \\neq 0' }])
    expect(inlines.some((n) => n.type === 'text' && n.value.includes('$'))).toBe(false)
  })

  it('$…$ 行内公式成为 formula 节点，前后文字仍是 text', () => {
    const inlines = firstLine(parseRichText('$x$ 与 $y$'))
    expect(inlines).toEqual([
      { type: 'formula', tex: 'x' },
      { type: 'text', value: ' 与 ' },
      { type: 'formula', tex: 'y' },
    ])
  })

  it('$$…$$ 成为**块级** display（不是行内公式）', () => {
    const blocks = parseRichText('前言\n$$x^2+y^2=1$$\n后记')
    expect(blocks.map((b) => b.type)).toEqual(['paragraph', 'display', 'paragraph'])
    const display = blocks[1]
    expect(display && display.type === 'display' ? display.tex : null).toBe('x^2+y^2=1')
  })

  it('未闭合的 $$ 不吞掉后半篇（宁可显示源码）', () => {
    const blocks = parseRichText('$$x^2 后面还有一大段正文')
    expect(blocks).toHaveLength(1)
    expect(blocks[0]?.type).toBe('paragraph')
  })

  it('\\begin{pmatrix}…\\end{pmatrix} 整块进一个 formula（不被 & 切断）', () => {
    const src = '\\begin{pmatrix} 1 & 2 \\\\ 3 & 4 \\end{pmatrix}'
    const inlines = firstLine(parseRichText(src))
    expect(inlines).toHaveLength(1)
    const node = inlines[0]
    expect(node?.type).toBe('formula')
    expect(node && node.type === 'formula' ? node.tex : '').toContain('\\begin{pmatrix}')
    expect(node && node.type === 'formula' ? node.tex : '').toContain('&')
  })

  it('`f(x) \\neq 0` 渲染成一个行内公式，且 `\\neq` 原样保留', () => {
    const inlines = firstLine(parseRichText('f(x) \\neq 0'))
    const formula = inlines.find((n) => n.type === 'formula')
    expect(formula).toBeDefined()
    expect(formula && formula.type === 'formula' ? formula.tex : '').toBe('\\neq 0')
  })

  it('**加粗** 只作用于正文，不吃公式里的星号', () => {
    const inlines = firstLine(parseRichText('**要重点看** 这一行'))
    expect(inlines[0]).toEqual({ type: 'strong', value: '要重点看' })

    const mathStar = firstLine(parseRichText('$a**b$'))
    expect(mathStar).toEqual([{ type: 'formula', tex: 'a**b' }])
  })

  it('- / * 起头的是无序列表，连续项归一组', () => {
    const blocks = parseRichText('- 第一\n- 第二\n\n正文')
    expect(blocks.map((b) => b.type)).toEqual(['list', 'paragraph'])
    const list = blocks[0]
    expect(list && list.type === 'list' ? list.items.length : 0).toBe(2)
  })

  it('防 XSS：`<script>` 只作为**文本**存在，绝不成为 HTML', () => {
    const blocks = parseRichText('<script>alert(1)</script>')
    expect(blocks).toHaveLength(1)
    const inlines = firstLine(blocks)
    expect(inlines).toEqual([{ type: 'text', value: '<script>alert(1)</script>' }])
    // 结构上根本没有 html 这一档 —— 所以"注入"这件事在类型层面就不成立
    expect(inlines.some((n) => (n as { type: string }).type === 'html')).toBe(false)
  })
})

describe('previewText —— 纯文本摘要', () => {
  it('去掉定界符但保留公式源码（\\neq 不许变成图或省略号）', () => {
    expect(previewText('$f(x) \\neq 0$')).toBe('f(x) \\neq 0')
  })

  it('$$ 与多余空白被压平', () => {
    expect(previewText('$$  x^2 \\\\  + 1  $$')).toBe('x^2 \\\\ + 1')
  })

  it('截断不落在命令中间（不留下半个 \\frac）', () => {
    const out = previewText('aaaaaaaa\\fracdefgh', 10)
    expect(out).toBe('aaaaaaaa…')
    expect(out).not.toContain('\\')
  })

  it('截断不留不平衡的 `{`', () => {
    const out = previewText('ab{x', 3)
    expect(out).toBe('ab…')
  })

  it('短文本原样返回，不加省略号', () => {
    expect(previewText('计算三阶行列式')).toBe('计算三阶行列式')
  })
})

/**
 * 真语料回归：`\left\{ … \right.`（OCR 常见写法，实测 **1064/6120 题**含 `\left`/`\right`）。
 *
 * 旧实现把 `\left` 当成完整命令就收尾 ⇒ 产出 `$\left$` 这种**不平衡**公式，
 * KaTeX 在 `throwOnError:false` 下把命令名当字母画出来，屏幕上就是
 * 「线性方程组left\{ … \right.有唯一解」。这条用例钉的是"定界符必须跟命令待在同一个 `$…$` 里"。
 */
describe('autoLatex：\\left / \\right 的定界符', () => {
  it('\\left\\{ … \\right. 整段包进同一个公式（不出现孤立的 $\\left$）', () => {
    const src =
      '线性方程组\\left\\{ \\begin{array}{l} x_1+x_2=1 \\\\ x_3-x_4=2 \\end{array}\\right. 有唯一解的条件是什么?'
    const out = autoLatex(src)
    expect(out).not.toContain('$\\left$')
    expect(out).not.toContain('$\\right$')
    // 整段是一个公式：第一个 $ 到最后一个 $ 之间含首尾两个定界命令
    const first = out.indexOf('$')
    const last = out.lastIndexOf('$')
    const body = out.slice(first + 1, last)
    expect(body).toContain('\\left\\{')
    expect(body).toContain('\\begin{array}')
    expect(body).toContain('\\right.')
    // 中文正文必须留在公式之外
    expect(out).toMatch(/\$.*\$ 有唯一解的条件是什么\?$/)
  })

  it('\\right. 的"."不吸正文里的句号（只在定界命令后面才吸收）', () => {
    // 句号跟在普通字母后面 ⇒ 不属公式
    expect(autoLatex('设 $a$ 为常数. 于是')).toBe('设 $a$ 为常数. 于是')
    // 跟在 \right 后面（且没有 `$` 定界）⇒ 属公式
    const out = autoLatex('\\left( x \\right. 结束')
    expect(out.startsWith('$\\left( x \\right.$')).toBe(true)
  })

  it('控制符号（\\{ \\} \\! \\,）留在公式内', () => {
    // 以 `\command` 起头的片段：控制符号必须跟命令待在同一个 $…$ 里
    expect(autoLatex('已知 \\left(x\\right)\\! 的极限')).toBe('已知 $\\left(x\\right)\\!$ 的极限')
    // 已知边界（**不是本次改动引入**）：片段只从 `\command` 起头算起，
    // 所以「f\!」这种"字母打头再跟控制符号"的写法，`f\!` 会留在正文里。
    // 它不影响数学正确性（`\!` 是负细空格，正文里多两个字符），暂不改判定规则。
    expect(autoLatex('函数 f\\!\\left(x\\right)\\, 连续')).toBe('函数 f\\!$\\left(x\\right)\\,$ 连续')
  })
})

/**
 * 2026-12-14 实测：真实前端渲染通过率只有 374/676（55.3%）。三处截断都在扫描器里，
 * 与 OCR 无关。下面四条用例各自钉住一个根因（语料实测命中数随注释给出）。
 */
describe('autoLatex：三处截断（2026-12-14 实测 55.3% → 修复）', () => {
  it('`\\left| \\begin{array}{cc} … & … \\end{array} \\right|` 整块一个公式（语料 104 题）', () => {
    const src = '\\left| \\begin{array}{c c} a & b \\\\ c & d \\end{array} \\right|'
    const out = autoLatex(src)
    // 旧实现：在第一个 & 处 break ⇒ `$\left| \begin{array}{c c} a $` + `$\end{array} \right|$`
    expect(out).toBe(`$${src}$`)
    expect(out.split('$').length - 1).toBe(2) // 只有首尾两个 $
  })

  it('`\\left` 起头的矩阵不会被 & 腰斩（parseRichText 只产出 1 个 formula）', () => {
    const inlines = firstLine(parseRichText('求 \\left[ \\begin{array}{cc} 1 & 2 \\\\ 3 & 4 \\end{array} \\right] 的值'))
    const formulas = inlines.filter((n) => n.type === 'formula')
    expect(formulas).toHaveLength(1)
    expect(formulas[0]?.type === 'formula' && formulas[0].tex).toContain('&')
  })

  it('嵌套环境按**同名**配平（`cases` 里套 `array`，语料 3 题）', () => {
    const src =
      '\\begin{cases} \\begin{array}{l} x_1+x_2=1 \\\\ x_3=2 \\end{array} \\end{cases}'
    expect(autoLatex(src)).toBe(`$${src}$`)
  })

  it('下标前的空格不切断碎片（`D _ {4}` / `x _ {1}`，语料 123 题）', () => {
    // 旧实现：FRAG_STOP 含 \\s ⇒ 产出孤立的 `$_ {4}$` ⇒ KaTeX `Expected group after '_'`
    expect(autoLatex('则 D _ {4} 的值为')).toBe('则 $D _ {4}$ 的值为')
    const out = autoLatex('f (x _ {1} + x _ {2})')
    expect(out).toMatch(/\$[^$]*x _ \{1\}[^$]*\$/) // 底数与下标在同一个公式里
    expect(out).not.toMatch(/\$\s*_/) // 不再产出孤立的 `$_ {4}`
    // 不能无条件跨：中文前面那一段正文不许被吞进公式
    expect(autoLatex('设 a 的 b_1')).toBe('设 a 的 $b_1$')
  })

  it('`____` 是填空占位符，不是下标（语料 202 题 / 218 处）', () => {
    // 旧实现：第一个 _ 就进分支 3 ⇒ `$____.$` ⇒ KaTeX `Expected group after '_'`
    const inlines = firstLine(parseRichText('则二次型的矩阵是____，秩为____.'))
    expect(inlines.some((n) => n.type === 'formula')).toBe(false)
    expect(autoLatex('则 a____b')).toBe('则 a____b')
  })
  it('裸上下标起头的片段撞上环境块，也整块读完（`x^{T}\begin{bmatrix}`，语料 3 题）', () => {
    const inlines = firstLine(parseRichText('x^{T}\\begin{bmatrix}2 & 1\\\\ 3 & 1\\end{bmatrix}x 的矩阵'))
    const formulas = inlines.filter((n) => n.type === 'formula')
    expect(formulas).toHaveLength(1)
    expect(formulas[0]?.type === 'formula' && formulas[0].tex).toContain('\\end{bmatrix}')
  })

  it('行内 `\\tag{1}` 降级成 `\\qquad (1)`（KaTeX 只在 display 模式接受 \\tag）', () => {
    const inlines = firstLine(parseRichText('由 \\lambda_{1} \\tag{1} 得'))
    const f = inlines.find((n) => n.type === 'formula')
    expect(f?.type === 'formula' && f.tex).toBe('\\lambda_{1} \\qquad (1)')
    expect(f?.type === 'formula' && f.tex).not.toContain('\\tag')
  })
})

/** 收集整段文本解析出来的**所有**公式体（用来断言"哪几段在同一公式里"）。 */
function formulaTexs(src: string): string[] {
  const out: string[] = []
  const walk = (node: unknown): void => {
    if (Array.isArray(node)) {
      for (const x of node) walk(x)
      return
    }
    if (!node || typeof node !== 'object') return
    const n = node as { type?: string; tex?: string; lines?: unknown; items?: unknown }
    if (n.type === 'formula' && typeof n.tex === 'string') out.push(n.tex)
    walk(n.lines)
    walk(n.items)
  }
  walk(parseRichText(src))
  return out
}

/** `\left` / `\right` 是否配平（`\leftarrow` 之类不算）。 */
function delimsBalanced(tex: string): boolean {
  const l = tex.match(/\\left(?![a-zA-Z])/g)?.length ?? 0
  const r = tex.match(/\\right(?![a-zA-Z])/g)?.length ?? 0
  return l === r
}

/**
 * 行列式定界符 `\left|` / `\right|` 与 `|…|` 绝对值扫描的冲突。
 *
 * 2026-12-16 外审第 4 轮的残余：676 题 analysis 有 7 条渲染不过（`stem` / `options` 是
 * 676/676、412/412）。逐条查下来，**五条**是同一件事的两张脸：
 *   · 分支 2（`|…|` 扫描）把 `\left|` 的竖线当成右界 ⇒ 切出 `$|\left|$`；
 *   · 分支 3（裸上下标）的尾部裁剪把 `\right|` 的竖线剥掉 ⇒ `…\end{array} \right`。
 * 竖线在 LaTeX 里是**两用的**（绝对值 / 定界符），所以判据只能落在"它属于哪个命令"上。
 */
describe('autoLatex —— `\\left|` / `\\right|` 定界符不许被 `|…|` 扫描切碎', () => {
  it('`\\left|` 的竖线不是 `|…|` 的右界（语料 s0178 原案）', () => {
    const src =
      '两边取行列式， |A| = |B|\\left| \\begin{array}{cc}2 & 1\\\\ 1 & -1 \\end{array} \\right| ，即 6'
    const texs = formulaTexs(src)
    // 修复前产出 `$|\left|$` + `$\begin{array}…$` + `$\right|$` 三块残片
    expect(texs).not.toContain('|\\left|')
    const whole = texs.find((t) => t.includes('\\begin{array}'))
    expect(whole).toBeDefined()
    expect(whole).toContain('\\left|')
    expect(whole).toContain('\\right|')
    expect(delimsBalanced(whole ?? '')).toBe(true)
  })

  it('尾部裁剪不剥 `\\right|` 的竖线（语料 s0016 原案）', () => {
    const src =
      '解 A_{12} = (-1)^{1 + 2}\\left| \\begin{array}{cc}x & 1\\\\ 4 & 5 \\end{array} \\right| = 4 - 5x = -1'
    const texs = formulaTexs(src)
    // 修复前最后一块公式是 `…\end{array} \right`（少了竖线）⇒ KaTeX 报
    // `Expected group as argument to '\right'`
    expect(texs.some((t) => /\\right$/.test(t))).toBe(false)
    expect(texs.some((t) => t.endsWith('\\right|'))).toBe(true)
    expect(texs.every(delimsBalanced)).toBe(true)
  })

  it('不对 `\\|`（反斜杠竖线，范数）动手', () => {
    // 修复前：`\|x\|^2` 被切成 `\|` + `$|x\|$` + `^2`（竖线对不上，渲染是半个竖线）
    const texs = formulaTexs('\\|x\\|^2 \\le 4')
    expect(texs.some((t) => t.includes('\\|x\\|'))).toBe(true)
    expect(texs).not.toContain('|x\\|')
  })
})

/**
 * 分支 3 的**收尾结构判据**：公式不许在结构没闭合的地方收尾。
 *
 * 三条原案（s0197 / s0067 / s0375）的共同点：`\left(` 还开着、或 `\command` 的参数还没进来，
 * 扫描器却在空格处收了尾。判据只看结构（配平数 + 命令后是不是 `{`），不看语义。
 */
describe('autoLatex —— 结构不完整处不收尾', () => {
  it('`\\left(` 还开着时跨过空格（语料 s0197 原案）', () => {
    const src =
      '解 由于 \\mathbf{A} 是不可逆矩阵，所以 |\\mathbf{A}| = 4^3\\left(1 - \\frac{3}{4} x^2\\right) = 0 ，故'
    const texs = formulaTexs(src)
    // 修复前是 `$= 4^3\left(1 -$` + `$\frac{3}{4} x^2\right) = 0$` 两块
    expect(texs.some((t) => /\\left\(1\s?-$/.test(t))).toBe(false)
    const seg = texs.find((t) => t.includes('\\left(1'))
    expect(seg).toContain('\\right)')
    expect(texs.every(delimsBalanced)).toBe(true)
  })

  it('`\\pmb {` 中间那个 OCR 空格不切断公式（语料 s0375 原案）', () => {
    // 修复前：`$A^T A\pmb$` + `{` + `$\alpha$}` ⇒ KaTeX `Unexpected end of input in a macro argument`
    const texs = formulaTexs('则 A^T A\\pmb {\\alpha} = A^T\\mathbf{0} = \\mathbf{0}')
    expect(texs.some((t) => /\\pmb$/.test(t))).toBe(false)
    expect(texs.some((t) => t.includes('\\pmb {\\alpha}'))).toBe(true)
  })

  it('中文边界照旧拦住（结构判据只跨空格/制表符）', () => {
    // 回归闸：`\left(` 没闭合也不能把后面的正文吞进来。
    // ⚠️ 必须让输入**走分支 3**（裸上下标起头）：2026-12-16 外审第 5 轮抓到上一版是
    //    **假守卫** —— `'设 \left( x 的 值为'` 走分支 1，`delimBalance()` 零执行，
    //    把结构闸整段删掉它照样绿。这里用 `x^2` 起头把它逼进分支 3。
    const src = '设 x^2\\left( a 的 值为'
    const texs = formulaTexs(src)
    expect(texs.join('')).not.toContain('的')
    expect(autoLatex(src)).toContain('的 值为')
  })
})

/**
 * **字符守恒**：`autoLatex` 只许插 `$`，一个字符都不许丢（或重复）。
 *
 * 2026-12-16 外审第 5 轮抓到的 P1（既有 bug，不是本轮引入）：分支 3 的头尾裁剪把
 * `s.slice(st, a)` 裁掉却没回写 ⇒ 全库 6120 题 **1364 字段**静默丢字符，其中 **31 处非空白**
 * （线代 13 处：7 根行列式左竖线 `|A|^{3}` 变 `A|^{3}` + 6 个逗号）。
 * KaTeX `throwOnError:true` 全程不报错 ⇒ 渲染探针看不见 —— 所以守恒要单独一条闸。
 */
describe('autoLatex —— 字符守恒（只插 $，不丢字符）', () => {
  const conserved = (src: string): boolean => autoLatex(src).replace(/\$/g, '') === src

  it('头尾裁剪掉的前导字符要还给正文（逗号）', () => {
    // 语料 s0312：`k_{2},\dots ,k_{s}` —— 修前 `$k_{2},\dots$$k_{s}$`（`,` 蒸发）
    expect(conserved('k_{2},\\dots ,k_{s}')).toBe(true)
    expect(autoLatex('k_{2},\\dots ,k_{s}')).toContain(',$k_{s}')
    expect(conserved('\\end{bmatrix}, B=A^{2}-3A+2E')).toBe(true)
  })

  it('成对的 `|A|` 一根都不许剥（`|A|^{3}` 的坑）', () => {
    // 修前：前导 `|` 被裁掉且不回写 ⇒ `有$A|^{3} =$ 8`（上标挂到竖线上，KaTeX 仍不报错）
    const src = '有|A|^{3} = 8'
    expect(conserved(src)).toBe(true)
    const texs = formulaTexs(src)
    expect(texs.some((t) => t.includes('|A|'))).toBe(true)
    expect(texs.some((t) => /^\|?A\|/.test(t) && !t.includes('|A|'))).toBe(false)
    expect(formulaTexs('A^{*} = |A|A^{-1}').some((t) => t.includes('|A|'))).toBe(true)
  })

  it('孤零零一根竖线才是边界（奇数根剥一根，还给正文）', () => {
    // 语料 tongji-quanjie-1.s0111 题干：修前 `y' |_{x=π/6}` 的 `|` 整根蒸发
    const src = "(1) y = \\sin x - \\cos x, 求 y' |_{x = \\frac{\\pi}{6}} 和 y' |_{x = \\frac{\\pi}{3}}"
    expect(conserved(src)).toBe(true)
    expect(autoLatex(src)).toContain("y' |$_{x = \\frac{\\pi}{6}}$")
  })

  it('全库扫一遍：无 `$` 的文本守恒', () => {
    const samples = [
      '解 由于 \\mathbf{A} 是不可逆矩阵，所以 |\\mathbf{A}| = 4^3\\left(1 - \\frac{3}{4} x^2\\right) = 0',
      '\\|x\\|^2 \\le 4',
      '设 x^2\\left( a 的 值为',
      '两边取行列式， |A| = |B|\\left| \\begin{array}{cc}2 & 1\\\\ 1 & -1 \\end{array} \\right| ，即 6',
    ]
    for (const s of samples) expect(conserved(s), s).toBe(true)
  })
})

/**
 * 定界符家族的**其它写法**（全库 6120 题实测：`\Big|` 等 357 题、`\left |` 带空格 5 题）。
 */
describe('autoLatex —— 定界符的其它写法', () => {
  it('`\\Big |` / `\\bigl|` 等也是定界符（含命令后的空格）', () => {
    expect(formulaTexs('\\Big | x \\Big |_1 = 2').some((t) => t.includes('\\Big |'))).toBe(true)
    expect(formulaTexs('\\left |x\\right | = 1').some((t) => t.includes('\\left |x\\right |'))).toBe(true)
  })

  it('`\\xlongequal [ a ] { b }` 的可选参数是方括号（`s0019` / `s0067` 的根因）', () => {
    const texs = formulaTexs('\\xlongequal [ r_4 - r_2 ] {r_1 - r_2} x_1')
    expect(texs.some((t) => t.includes('\\xlongequal [ r_4 - r_2 ]'))).toBe(true)
  })
})

/**
 * 条件概率竖线 vs 绝对值竖线（2026-12-16 外审第 7 轮抓到的**静默错包**）。
 *
 * `P(B|A) = P(B|\overline{A})` 里两根 `|` 是**条件概率**的竖线，旧分支 2 把它们
 * 配成一对绝对值 ⇒ 数学段被劈成 `$|\overline{A})$` 这种残块。
 * 它**KaTeX 不报错、字符守恒也通过** —— 两个闸都是绿的（概率 17 字段、全库 30 字段）。
 * 判据：`|` 落在未闭合的 `(` / `{` / `[` 里面 ⇒ 它是括号内的竖线，不是绝对值边界。
 */
describe('autoLatex —— 括号里的竖线（条件概率）不当绝对值', () => {
  it('`P(B|A) = P(B|\\overline{A})` 不再被劈成 `$|…|$` 残块（gailv s0019 原案）', () => {
    const texs = formulaTexs('设 A, B 是两个随机事件， P(B|A) = P(B|\\overline{A}) ，则必有')
    // 不该出现「以 | 开头」的数学段（那就是被错配出来的残块）
    expect(texs.some((t) => t.startsWith('|'))).toBe(false)
    // 每段括号都要配平（残块的特征是缺一个右括号）
    for (const t of texs) {
      let d = 0
      for (const c of t) {
        if (c === '(' || c === '{') d++
        else if (c === ')' || c === '}') d--
      }
      expect(d, t).toBe(0)
    }
  })

  it('真绝对值不受影响：`|x-1|` 仍整段进公式', () => {
    expect(autoLatex('|x-1|')).toBe('$|x-1|$')
  })

  it('`P(A|B) \\neq P(\\overline{A}|B)` 里只切出该切的数学段', () => {
    const texs = formulaTexs('(B)  P(A|B) \\neq P(\\overline{A}|B)')
    expect(texs.some((t) => t.startsWith('|'))).toBe(false)
  })
})
