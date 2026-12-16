/**
 * MatrixInput.tsx —— 矩阵填空（`answerType === 'matrix'`）。
 *
 * 判分契约（`core/judge.py::_parse_matrix`）：
 *   · 行用 `;` 分隔、行内分量用**空格**分隔（逗号会被折成空格）；
 *   · **每行宽度必须一致**，否则 `parse_failed`；
 *   · 每个分量是有理数。
 * 所以提交串是 `r1c1 r1c2; r2c1 r2c2`。
 *
 * 键盘：`Tab` 原生前后移动；方向键在格阵内上下左右走；单元格里按 `Enter` 走下一行
 * （**不提交** —— 矩阵题在填到最后一个格子之前几乎不可能填完，Enter 直接提交是误触机器）。
 *
 * 视觉（ADR-036）：格阵不再裸露成一排 HTML 输入框 ——
 * 它有一圈极淡凹槽底、格与格之间留 6px、外侧是**两道真正带弧度的括号**（SVG 路径，
 * `preserveAspectRatio="none"` 让它随行数拉伸，`non-scaling-stroke` 保证描边不被拉粗）。
 * 这三样合起来才不像 `<table>`。
 */

import { useRef, useState } from 'react'
import { SegmentedControl, Button } from '../ui'
import { cn } from '../../lib/cn'
import { SymbolBar, useCaretInsertion } from './SymbolBar'

export const MIN_SIZE = 1
export const MAX_SIZE = 5

const DEFAULT_ROWS = 2
const DEFAULT_COLS = 2

export interface MatrixInputProps {
  locked: boolean
  busy?: boolean
  onSubmit: (raw: string) => void
}

function emptyMatrix(rows: number, cols: number): string[][] {
  return Array.from({ length: rows }, () => Array.from({ length: cols }, () => ''))
}

/** 把矩阵裁/补到 `rows × cols`，**保留已有内容**（改维度不该清空已输入的数）。 */
export function resizeMatrix(cells: string[][], rows: number, cols: number): string[][] {
  return Array.from({ length: rows }, (_, r) =>
    Array.from({ length: cols }, (_, c) => cells[r]?.[c] ?? ''),
  )
}

/** 文本 → 矩阵（`1 2; 3 4`）。宽高各自夹在 1–5。 */
export function parseMatrixText(text: string): string[][] {
  const rows = text.trim().split(';')
  const parsed = rows.map((row) => row.trim().split(/\s+/).filter(Boolean))
  const height = Math.min(MAX_SIZE, Math.max(MIN_SIZE, parsed.length))
  const widest = Math.max(1, ...parsed.map((r) => r.length))
  const width = Math.min(MAX_SIZE, widest)
  return Array.from({ length: height }, (_, r) =>
    Array.from({ length: width }, (_, c) => parsed[r]?.[c] ?? ''),
  )
}

/** 矩阵 → 提交串：行内空格、行间 `; `。 */
export function serializeMatrix(cells: string[][]): string {
  return cells.map((row) => row.map((cell) => cell.trim()).join(' ')).join('; ')
}

/**
 * 圆弧括号。`preserveAspectRatio="none"` 把它纵向拉满格阵高度 ——
 * 因此 3 行和 5 行都能得到"跟内容等高"的括号，不会出现顶在第一行的小括号。
 */
function ArcBracket({ side }: { side: 'left' | 'right' }) {
  return (
    <svg
      viewBox="0 0 12 100"
      preserveAspectRatio="none"
      aria-hidden
      className={cn('w-[9px] shrink-0 self-stretch text-ink/28', side === 'right' && 'rotate-180')}
    >
      <path
        d="M11 2 Q1.5 50 11 98"
        fill="none"
        stroke="currentColor"
        strokeWidth="1.4"
        strokeLinecap="round"
        vectorEffect="non-scaling-stroke"
      />
    </svg>
  )
}

type Mode = 'cells' | 'text'

const MODES = [
  { value: 'cells', label: '格阵' },
  { value: 'text', label: '纯文本模式' },
] as const satisfies readonly { value: Mode; label: string }[]

export function MatrixInput({ locked, busy = false, onSubmit }: MatrixInputProps) {
  const [mode, setMode] = useState<Mode>('cells')
  const [cells, setCells] = useState<string[][]>(() => emptyMatrix(DEFAULT_ROWS, DEFAULT_COLS))
  const [text, setText] = useState('')
  const gridRef = useRef<HTMLDivElement | null>(null)

  const rows = cells.length
  const cols = cells[0]?.length ?? 0
  const serialized = mode === 'cells' ? serializeMatrix(cells) : text.trim()
  const incomplete = mode === 'cells'
    ? cells.some((row) => row.some((cell) => !cell.trim()))
    : !text.trim()

  const switchTo = (next: Mode) => {
    if (next === mode) return
    if (next === 'text') {
      setText(serializeMatrix(cells))
    } else {
      setCells(parseMatrixText(text))
    }
    setMode(next)
  }

  const resize = (deltaRows: number, deltaCols: number) => {
    const nextRows = Math.min(MAX_SIZE, Math.max(MIN_SIZE, rows + deltaRows))
    const nextCols = Math.min(MAX_SIZE, Math.max(MIN_SIZE, cols + deltaCols))
    if (nextRows === rows && nextCols === cols) return
    setCells((prev) => resizeMatrix(prev, nextRows, nextCols))
  }

  const setCell = (r: number, c: number, value: string) => {
    setCells((prev) => prev.map((row, ri) => row.map((cell, ci) => (ri === r && ci === c ? value : cell))))
  }

  /**
   * 符号条插入的槽位：`cell:<r>-<c>`（格阵）或 `text`（纯文本模式）。
   *
   * 注意 `fallback` 随模式走：切到纯文本模式、又没点过任何输入框时，符号要落到 `text`
   * 而不是落到某个**已经卸载**的格子里（那样插入会"成功但看不见"）。
   */
  const caret = useCaretInsertion({
    read: (slot) => {
      if (slot === 'text') return text
      const [r, c] = slot.slice(5).split('-').map(Number)
      return cells[r ?? 0]?.[c ?? 0] ?? ''
    },
    write: (slot, next) => {
      if (slot === 'text') {
        setText(next)
        return
      }
      const [r, c] = slot.slice(5).split('-').map(Number)
      setCell(r ?? 0, c ?? 0, next)
    },
    fallback: mode === 'cells' ? 'cell:0-0' : 'text',
  })

  const focusCell = (r: number, c: number) => {
    const target = gridRef.current?.querySelector<HTMLInputElement>(`input[data-rc="${r}-${c}"]`)
    target?.focus()
    target?.select()
  }

  const onCellKeyDown = (event: React.KeyboardEvent<HTMLInputElement>, r: number, c: number) => {
    let nextR = r
    let nextC = c
    switch (event.key) {
      case 'ArrowRight':
        nextC = Math.min(cols - 1, c + 1)
        break
      case 'ArrowLeft':
        nextC = Math.max(0, c - 1)
        break
      case 'ArrowDown':
      case 'Enter':
        nextR = Math.min(rows - 1, r + 1)
        break
      case 'ArrowUp':
        nextR = Math.max(0, r - 1)
        break
      default:
        return
    }
    // 拦掉默认行为：否则 Enter 会提交表单、方向键会把光标移到文本首位
    event.preventDefault()
    focusCell(nextR, nextC)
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
      <SegmentedControl options={MODES} value={mode} onChange={switchTo} ariaLabel="输入模式">
        <span className="text-[12px] tabular-nums text-ink/40">
          {mode === 'cells' ? `${rows} × ${cols}` : '文本'}
        </span>
      </SegmentedControl>

      {mode === 'cells' ? (
        <div
          ref={gridRef}
          className="inline-flex items-stretch gap-2.5 self-start rounded-[12px] bg-black/[0.022] px-3.5 py-3"
        >
          <ArcBracket side="left" />
          <div className="grid gap-1.5">
            {cells.map((row, r) => (
              <div key={r} className="flex gap-1.5">
                {row.map((value, c) => (
                  <input
                    key={c}
                    className="cell"
                    data-rc={`${r}-${c}`}
                    aria-label={`第 ${r + 1} 行第 ${c + 1} 列`}
                    autoComplete="off"
                    autoCorrect="off"
                    autoCapitalize="off"
                    spellCheck={false}
                    inputMode="text"
                    disabled={locked || busy}
                    {...caret.focusProps(`cell:${r}-${c}`)}
                    value={value}
                    onChange={(event) => setCell(r, c, event.target.value)}
                    onKeyDown={(event) => onCellKeyDown(event, r, c)}
                  />
                ))}
              </div>
            ))}
          </div>
          <ArcBracket side="right" />
        </div>
      ) : (
        <input
          className="field"
          aria-label="矩阵（行内空格、行间分号）"
          placeholder="如 1 2; 3 4"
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

      {/* 移动端符号条：`;`（换行）与空格是矩阵输入里最难在手机上按出来的两个键 */}
      {locked ? null : <SymbolBar onInsert={caret.insert} />}

      {locked ? null : (
        <div className="flex flex-wrap items-center gap-2">
          <Button
            variant="secondary"
            size="sm"
            aria-label="增加一行"
            disabled={busy || rows >= MAX_SIZE}
            onClick={() => resize(1, 0)}
          >
            + 行
          </Button>
          <Button
            variant="secondary"
            size="sm"
            aria-label="减少一行"
            disabled={busy || rows <= MIN_SIZE}
            onClick={() => resize(-1, 0)}
          >
            − 行
          </Button>
          <Button
            variant="secondary"
            size="sm"
            aria-label="增加一列"
            disabled={busy || cols >= MAX_SIZE}
            onClick={() => resize(0, 1)}
          >
            + 列
          </Button>
          <Button
            variant="secondary"
            size="sm"
            aria-label="减少一列"
            disabled={busy || cols <= MIN_SIZE}
            onClick={() => resize(0, -1)}
          >
            − 列
          </Button>
          <span className="flex-1" />
          <Button type="submit" variant="primary" size="lg" disabled={incomplete || busy}>
            {busy ? '判定中…' : '提交答案'}
          </Button>
        </div>
      )}

      {locked ? null : (
        <p className="m-0 text-[12px] text-ink/38">
          提交时序列化为 <code className="text-ink/55">r1c1 r1c2; r2c1 r2c2</code>（行内空格、行间分号）
          —— 行宽必须一致。
          {incomplete ? ' 请把每个格子都填上。' : null}
        </p>
      )}
    </form>
  )
}

export default MatrixInput
