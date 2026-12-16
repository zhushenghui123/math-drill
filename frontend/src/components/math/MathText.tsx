/**
 * MathText.tsx —— 公式 + 轻量 Markdown 的**唯一渲染组件**。
 *
 * 它把三件事收在一个地方，因为这三件事分开就一定会漂：
 *   ① 字体闸（`katexFonts.ts`，ADR-033）：`failed` ⇒ **整段退回原文**，不让 KaTeX 上场；
 *   ② 分段（`autoLatex.ts::parseRichText`）：裸 LaTeX → `$...$` → 结构化节点；
 *   ③ 注入面：**只有 KaTeX 的输出**走 `dangerouslySetInnerHTML`，其余全是 React 文本节点。
 *
 * ⚠️ 字体闸为什么是"整段"而不是"逐个公式"：私有区字形缺失是**字体级**的，不会只坏一个。
 * 逐个判断反而会得到"一半公式排版、一半源码"的界面，比全退更难看懂。
 */

import { useEffect, useMemo, useSyncExternalStore, type ReactNode } from 'react'
import katex from 'katex'
import { parseRichText, type Block, type Inline } from './autoLatex'
import {
  ensureKatexFontsProbed,
  getKatexFontState,
  katexFontsOkay,
  subscribeKatexFonts,
  type KatexFontState,
} from './katexFonts'

// `previewText` 的实现在 autoLatex 里（它不需要 React，能被纯 node 测）；
// 这里**再导出**一次，是因为调用方几乎总是从"渲染组件"这一侧拿它。
export { previewText } from './autoLatex'

/** 订阅字体闸状态（`useSyncExternalStore` = 并发模式下也不会读到撕裂的状态）。 */
export function useKatexFontState(): KatexFontState {
  return useSyncExternalStore(subscribeKatexFonts, getKatexFontState, getKatexFontState)
}

/** KaTeX 选项。`trust: false` 是**安全底线**：`\href` / `\includegraphics` 一律不许。 */
const KATEX_OPTIONS = {
  throwOnError: false,
  strict: false,
  trust: false,
  /**
   * ⚠️ 必须保留 MathML（= KaTeX 默认的 `htmlAndMathml`，这里写死以防有人"优化"掉）。
   *
   * 理由与 ADR-033 同源：`output: 'html'` 时，**≠ 的语义只存在于一个私有区字形 + .rlap 覆盖层**
   * （实测：`output:'html'` 的产物里连 `≠` 这个字符都搜不到）—— 字体一缺，语义就没了，
   * 而且屏幕阅读器 / 复制粘贴也拿不到。MathML 里 `≠` 是**真的字符**，是这条链上唯一
   * 不依赖字体的语义载体。
   */
  output: 'htmlAndMathml' as const,
}

/** 渲染一个公式；字体闸不放行或 KaTeX 抛错 ⇒ 返回 `null`（调用方退回原文）。 */
function renderFormula(tex: string, display: boolean): string | null {
  if (!katexFontsOkay()) return null
  try {
    return katex.renderToString(tex, { ...KATEX_OPTIONS, displayMode: display })
  } catch {
    return null
  }
}

/**
 * 行内公式 → KaTeX HTML（`null` = 字体闸没放行 / KaTeX 抛错，调用方自己降级）。
 *
 * 为什么导出这一个薄壳：`KATEX_OPTIONS`（尤其 `output: 'htmlAndMathml'` 与 `trust: false`）
 * 与字体闸判定是**全站唯一**的两条纪律，摘要组件（`StemPreview`）需要的正是同一套。
 * 让它自己拼一份 `katex.renderToString()` 参数，就是在给 ADR-033 开第二个入口。
 */
export function renderInlineMath(tex: string): string | null {
  return renderFormula(tex, false)
}

/** 公式的**降级**形态：等宽字显示源码，绝不显示"看起来像对"的符号。 */
function RawFormula({ tex }: { tex: string }): ReactNode {
  return (
    <code className="mock-formula" title="公式字体还没到位，先按源码显示">
      {tex}
    </code>
  )
}

function InlineNode({ node }: { node: Inline }): ReactNode {
  if (node.type === 'text') return node.value
  if (node.type === 'strong') return <strong>{node.value}</strong>
  const html = renderFormula(node.tex, false)
  if (html === null) return <RawFormula tex={node.tex} />
  return <span dangerouslySetInnerHTML={{ __html: html }} />
}

function InlineLine({ nodes }: { nodes: Inline[] }): ReactNode {
  return (
    <>
      {nodes.map((node, i) => (
        <InlineNode key={i} node={node} />
      ))}
    </>
  )
}

function BlockNode({ block }: { block: Block }): ReactNode {
  if (block.type === 'display') {
    const html = renderFormula(block.tex, true)
    if (html === null) {
      return (
        <div className="formula-block">
          <RawFormula tex={block.tex} />
        </div>
      )
    }
    return (
      <div
        className="formula-block"
        // 唯一的 HTML 注入点：KaTeX 自己负责转义，且 `trust:false`。
        dangerouslySetInnerHTML={{ __html: html }}
      />
    )
  }

  if (block.type === 'list') {
    return (
      <ul className="my-1 list-disc pl-6">
        {block.items.map((item, i) => (
          <li key={i}>
            <InlineLine nodes={item} />
          </li>
        ))}
      </ul>
    )
  }

  return (
    <p className="whitespace-pre-wrap">
      {block.lines.map((line, i) => (
        <span key={i}>
          {i > 0 ? '\n' : null}
          <InlineLine nodes={line} />
        </span>
      ))}
    </p>
  )
}

export interface MathTextProps {
  /** 原始文本（可能含 `$…$`、`$$…$$`、裸 LaTeX、`**加粗**`、`- 列表`）。 */
  text: string | null | undefined
  className?: string
  /** 为空时的占位（默认什么都不画）。 */
  fallback?: ReactNode
  /** 挡在公式外的一层类名（正文行高/版心用 `.prose-body`；**别加 `.katex`**，见 ADR-033）。 */
  prose?: boolean
}

/**
 * 渲染一段题面/解析。
 *
 * 用法提醒：`prose` 打开后正文套 `.prose-body`（行高 1.85 + 版心 + 避孤）。
 * ADR-036 起 `.prose-body` **不声明字体**（全站统一系统无衬线），因此更不可能污染 `.katex`。
 */
export function MathText({ text, className, fallback = null, prose = false }: MathTextProps) {
  // 状态变化要触发重渲染：`failed` 确定后，已经画出来的 KaTeX 会被"原文"顶下去。
  useKatexFontState()

  const blocks = useMemo(() => parseRichText(text ?? ''), [text])

  // 挂载即确保探测过一次（`pending` 期间放行渲染 —— 见 ADR-033 坑①）。
  // ⚠️ 用 `useEffect` 而不是 `useMemo`：探测是**副作用**，React 有权丢弃 memo。
  useEffect(() => {
    void ensureKatexFontsProbed()
  }, [])

  if (!text || blocks.length === 0) return <>{fallback}</>

  return (
    <div className={[prose ? 'prose-body' : '', className ?? ''].filter(Boolean).join(' ')}>
      {blocks.map((block, i) => (
        <BlockNode key={i} block={block} />
      ))}
    </div>
  )
}

export default MathText
