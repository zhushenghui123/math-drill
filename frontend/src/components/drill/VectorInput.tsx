/**
 * VectorInput.tsx —— 向量填空（`answerType === 'vector'`）。
 *
 * 判分契约（`core/judge.py::_parse_vector`）：
 *   · 分量为**空格分隔**（逗号也认，会被折成空格）；括号可有可无；
 *   · **不接受 `;`**（那是矩阵的行分隔符，混进来直接 `parse_failed`）；
 *   · 每个分量都是有理数（`1`、`-1/2`、`0.5` 都行）。
 * 所以提交串是 `c1 c2 c3`（空格分隔、无括号、无分号）。
 *
 * 两种输入模式：结构化格子（默认 3 维）与纯文本。**两者双向同步**：
 * 切到文本会把当前格子序列化进去，切回格子会把文本重新切分。
 * 纯文本不是"高级模式"，它是**粘贴现成答案**的入口（这条路最常被用）。
 *
 * 视觉（ADR-036）：模式切换用 `<SegmentedControl>`（macOS 凹槽分段器的标准件），
 * 维度增减是 `secondary` 小方钮，格子是圆润的 macOS 输入格，外层括号是**柔和的圆弧**。
 */

import { useState } from 'react'
import { SegmentedControl, Button } from '../ui'
import { SymbolBar, useCaretInsertion } from './SymbolBar'

export const MIN_COMPONENTS = 1
export const MAX_COMPONENTS = 8

/** 默认维度：三维（考研线代里空间向量最常见）。 */
const DEFAULT_COMPONENTS = 3

export interface VectorInputProps {
  locked: boolean
  busy?: boolean
  onSubmit: (raw: string) => void
}

function emptyCells(n: number): string[] {
  return Array.from({ length: n }, () => '')
}

/** 文本 → 分量（不认识的写法原样留在第一个分量里，交给判定器说"格式不对"）。 */
export function parseVectorText(text: string): string[] {
  const parts = text.trim().split(/\s+/).filter(Boolean)
  if (parts.length === 0) return emptyCells(DEFAULT_COMPONENTS)
  return parts.slice(0, MAX_COMPONENTS)
}

/** 模式取值（联合类型，拼错在编译期就报）。 */
type Mode = 'cells' | 'text'

const MODES = [
  { value: 'cells', label: '分量格' },
  { value: 'text', label: '纯文本模式' },
] as const satisfies readonly { value: Mode; label: string }[]

export function VectorInput({ locked, busy = false, onSubmit }: VectorInputProps) {
  const [mode, setMode] = useState<Mode>('cells')
  const [cells, setCells] = useState<string[]>(emptyCells(DEFAULT_COMPONENTS))
  const [text, setText] = useState('')

  /**
   * 符号条插入的槽位：`cell:<i>`（分量格）或 `text`（纯文本模式）。
   * 读写全部落在**组件自己的 state** 上，DOM 只用来读光标位置。
   */
  const caret = useCaretInsertion({
    read: (slot) => (slot === 'text' ? text : (cells[Number(slot.slice(5))] ?? '')),
    write: (slot, next) => {
      if (slot === 'text') {
        setText(next)
        return
      }
      const index = Number(slot.slice(5))
      setCells((prev) => prev.map((item, i) => (i === index ? next : item)))
    },
    fallback: mode === 'cells' ? 'cell:0' : 'text',
  })

  const serialized = mode === 'cells' ? cells.map((c) => c.trim()).join(' ') : text.trim()
  const incomplete = mode === 'cells' ? cells.some((c) => !c.trim()) : !text.trim()

  const switchTo = (next: Mode) => {
    if (next === mode) return
    if (next === 'text') {
      setText(cells.map((c) => c.trim()).filter(Boolean).join(' '))
    } else {
      setCells(parseVectorText(text))
    }
    setMode(next)
  }

  const grow = (delta: number) => {
    const next = Math.min(MAX_COMPONENTS, Math.max(MIN_COMPONENTS, cells.length + delta))
    if (next === cells.length) return
    setCells((prev) => {
      if (next > prev.length) return [...prev, ...emptyCells(next - prev.length)]
      return prev.slice(0, next)
    })
  }

  return (
    <form
      className="grid gap-3"
      onSubmit={(event) => {
        event.preventDefault()
        if (incomplete || locked || busy) return
        onSubmit(serialized)
      }}
    >
      <SegmentedControl
        options={MODES}
        value={mode}
        onChange={switchTo}
        ariaLabel="输入模式"
      >
        <span className="text-[12px] tabular-nums text-ink/40">
          维度 {mode === 'cells' ? cells.length : parseVectorText(text).length}
        </span>
      </SegmentedControl>

      {mode === 'cells' ? (
        <div className="flex flex-wrap items-center gap-1.5 rounded-[12px] bg-black/[0.022] px-3.5 py-3">
          <span className="mr-0.5 text-[19px] leading-none font-light text-ink/30" aria-hidden>
            (
          </span>
          {cells.map((value, index) => (
            <span key={index} className="flex items-center gap-1.5">
              {index > 0 ? <span className="text-[13px] text-ink/25" aria-hidden>,</span> : null}
              <input
                className="cell"
                aria-label={`第 ${index + 1} 个分量`}
                // iOS 数字键盘没有 `-` / `/`：向量分量与分数全靠它们，必须是 text
                inputMode="text"
                autoComplete="off"
                autoCorrect="off"
                autoCapitalize="off"
                spellCheck={false}
                {...caret.focusProps(`cell:${index}`)}
                disabled={locked || busy}
                value={value}
                onChange={(event) => {
                  const next = event.target.value
                  setCells((prev) => prev.map((item, i) => (i === index ? next : item)))
                }}
              />
            </span>
          ))}
          <span className="ml-0.5 text-[19px] leading-none font-light text-ink/30" aria-hidden>
            )
          </span>
        </div>
      ) : (
        <input
          className="field"
          aria-label="向量（空格分隔）"
          placeholder="如 1 -1/2 3"
          inputMode="text"
          autoComplete="off"
          autoCorrect="off"
          autoCapitalize="off"
          spellCheck={false}
          {...caret.focusProps('text')}
          disabled={locked || busy}
          value={text}
          onChange={(event) => setText(event.target.value)}
        />
      )}

      {/* 移动端符号条：点一下插到**光标所在的格子**里 */}
      {locked ? null : <SymbolBar onInsert={caret.insert} />}

      {locked ? null : (
        <div className="flex flex-wrap items-center gap-2">
          <Button
            variant="secondary"
            size="sm"
            aria-label="增加一个分量"
            disabled={busy || cells.length >= MAX_COMPONENTS}
            onClick={() => grow(1)}
          >
            + 分量
          </Button>
          <Button
            variant="secondary"
            size="sm"
            aria-label="减少一个分量"
            disabled={busy || cells.length <= MIN_COMPONENTS}
            onClick={() => grow(-1)}
          >
            − 分量
          </Button>
          <span className="flex-1" />
          <Button type="submit" variant="primary" size="lg" disabled={incomplete || busy}>
            {busy ? '判定中…' : '提交答案'}
          </Button>
        </div>
      )}

      {locked ? null : (
        <p className="m-0 text-[12px] text-ink/38">
          提交时序列化为 <code className="text-ink/55">c1 c2 c3</code>（空格分隔）—— 与判定器的向量文法一致。
          {incomplete ? ' 请把每个分量都填上。' : null}
        </p>
      )}
    </form>
  )
}

export default VectorInput
