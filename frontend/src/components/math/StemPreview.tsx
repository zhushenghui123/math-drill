/**
 * StemPreview.tsx —— 列表里的**题面摘要**渲染组件（ADR-038 / Stage 4.5 改版）。
 *
 * 它只做两件事，其余全交给纯函数核（`stemSummary.ts`）：
 *   ① 把摘要段画出来：正文是 React 文本节点，**行内公式**走 KaTeX（`renderInlineMath`，
 *      与正文共用同一份选项 + 字体闸），结构占位是**淡灰微胶囊**（视觉不带方括号，
 *      `aria-label` 保留 `[行列式]` 一类无语义形态）；
 *   ② **字体闸失败时整段降级成纯文本**（公式回源码），绝不让 KaTeX 上场。
 *      这条与 `MathText` 同源（ADR-033）：私有区字形缺失时，「≠」会静默退化成「=」。
 *
 * ⚠️ 关于占位胶囊的两个细节（Stage 4.5 审计 P0-3）：
 *   · **视觉去掉方括号**：`[行列式]` 里的方括号在行内像 Markdown 链接，读起来断气；
 *     真正的语义交给 `aria-label`（屏幕阅读器读"行列式"，不是读"左方括号行列式右方括号"）；
 *   · **维数由纯 LaTeX 数出来**（`2×2 行列式`）：列表里最需要一眼知道的是"这题有个 2×2",
 *     而不是"这里有个矩阵"。数不出来就退化成名词（见 `envDimensions()`）。
 *
 * ⚠️ 它是**摘要**，不是题面：不要在这里加"点开看全文"——那属于列表项的职责。
 * ⚠️ 两行截断靠 CSS 的 `-webkit-line-clamp`（`.stem-preview`，index.css），
 *    所以"每张卡片高度稳定整齐"与"绝不出现半个命令"是两件互不干扰的事：
 *    字符层面已经裁剪过（纯函数），视觉层面再兜一层。
 */

import { useEffect, useMemo, type ReactNode } from 'react'
import { cn } from '../../lib/cn'
import { ensureKatexFontsProbed, katexFontsOkay } from './katexFonts'
import { renderInlineMath, useKatexFontState } from './MathText'
import {
  DEFAULT_MAX_CHARS,
  DISPLAY_BLOCK_LABEL,
  INLINE_FORMULA_LABEL,
  segmentsToPlain,
  summarizeStem,
} from './stemSummary'

export interface StemPreviewProps {
  /** 原始题面（可能含 `$…$`、`$$…$$`、裸 LaTeX、`\begin{matrix}…`）。 */
  text: string | null | undefined
  /** 显示预算（等效长度，默认 80）。 */
  maxChars?: number
  /** 类名（字号/字重/颜色由调用方给 —— 组件不预设正文样式）。 */
  className?: string
  /** 空文本时的占位（默认「（题干缺失）」）。 */
  fallback?: ReactNode
  /** 最多几行（默认 2）。 */
  lines?: number
}

export function StemPreview({
  text,
  maxChars = DEFAULT_MAX_CHARS,
  className,
  fallback = '（题干缺失）',
  lines = 2,
}: StemPreviewProps) {
  // 订阅字体闸（`useSyncExternalStore`）：它落定 `failed` 之后，已经画出来的 KaTeX
  // 要被纯文本顶下去。⚠️ 这一行是 ADR-033 的**入口**，删了不会报错、只会静默失效。
  useKatexFontState()

  // 挂载即确保探测过一次（`pending` 期间放行 —— ADR-033 坑①：拦住它等于阻止字体被请求）
  useEffect(() => {
    void ensureKatexFontsProbed()
  }, [])

  const segments = useMemo(() => summarizeStem(text, maxChars), [text, maxChars])

  if (!text || segments.length === 0) return <>{fallback}</>

  const plain = segmentsToPlain(segments)
  const style = { WebkitLineClamp: lines } as const

  if (!katexFontsOkay()) {
    return (
      <span className={cn('stem-preview', className)} style={style} data-stem-preview="plain">
        {plain}
      </span>
    )
  }

  return (
    <span className={cn('stem-preview', className)} style={style} data-stem-preview="rich">
      {segments.map((segment, index) => {
        if (segment.type === 'math') {
          const html = renderInlineMath(segment.tex)
          // KaTeX 拒收（未闭合 / 未知命令）⇒ 用占位胶囊收口：摘要里露出半段渲染错误最糟
          if (html === null) {
            return (
              <span key={index} className="stem-preview__token" aria-label="[公式]">
                {INLINE_FORMULA_LABEL}
              </span>
            )
          }
          // 唯一注入点：KaTeX 自己负责转义，且 `trust: false`（见 MathText 的 KATEX_OPTIONS）
          return <span key={index} dangerouslySetInnerHTML={{ __html: html }} />
        }
        if (segment.type === 'placeholder') {
          return (
            <span
              key={index}
              className="stem-preview__token"
              // 视觉是淡灰微胶囊（`2×2 行列式`），无障碍与复制走带方括号的形态
              aria-label={segment.aria}
              title={segment.aria}
              data-placeholder={segment.aria}
            >
              {segment.label}
            </span>
          )
        }
        return <span key={index}>{segment.value}</span>
      })}
    </span>
  )
}

export default StemPreview
export { DISPLAY_BLOCK_LABEL }
