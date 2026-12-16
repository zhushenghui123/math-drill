/**
 * SymbolBar.tsx —— 移动端数学输入符号条（ADR-038，Stage 4.5 改为**纯受控**）。
 *
 * **它解决什么问题**：iOS 的键盘上没有分数线、没有负号（`inputMode="numeric"` 更是连 `-`
 * 和 `/` 都没有，所以那三个输入控件的 `inputMode` **必须是 `text`**），而矩阵/向量/分式
 * 的输入里这三样是高频字符。于是在窄屏补一条**点一下就插入光标处**的符号条。
 *
 * ── Stage 4.5 为什么把写回路径整个换掉（审计 P0-4）────────────────────────
 * 旧实现是"**绕过 React 直接改 DOM**"：拿 `HTMLInputElement.prototype` 的原生 `value` setter
 * 写值，再 `dispatchEvent(new Event('input'))` 骗 React 的 `onChange` 接住。这条 hack 的问题
 * 不是"不优雅"，而是**它把插入变成了一个只有浏览器才知道的黑盒事件**：
 *   · 值确实变了，但**光标位置**要靠 `setSelectionRange` 事后硬塞 —— iOS 上这一步时常落空，
 *     用户看到"插进去了、光标却跳回开头"；
 *   · 合成 `input` 事件不携带 `inputType` / `data`，将来任何基于它们的行为（撤销、IME 状态）
 *     都拿不到正确语义；
 *   · 最要命的是**它和 React 的受控状态是两个真值** —— 一旦渲染时机错开，就会出现
 *     "屏幕上显示了、提交出去没有"这类无法调试的错位。
 * 现在：`SymbolBar` 只会调 `onInsert(symbol)`（纯回调，不碰 DOM），由**输入框组件**用
 * `selectionStart/selectionEnd` 算出新值、更新自己的 state，再在 `useLayoutEffect` 里把光标
 * 放回去（`useCaretInsertion()`）。React 始终是唯一真值。
 *
 * ── 另外两个"真机才知道"的细节 ──────────────────────────────────────────
 *   ① **点按钮不能抢焦点**：只用 `onMouseDown={e => e.preventDefault()}`，**不**在
 *      `onPointerDown` 上 `preventDefault()` —— iOS Safari 里 pointerdown 被取消会让后续
 *      `click` 也一起不派发，按钮就变成"点不动"（而桌面完全正常，最难查）。
 *   ② **插入位置是光标处**，不是末尾：用户在 `1 /2` 里回头补一个 `-` 是最常见的动作。
 */

import { useLayoutEffect, useRef, type FocusEvent, type ReactNode } from 'react'
import { cn } from '../../lib/cn'

/** 五个常用符号（判分器的文法里都能用上：负号 / 分数线 / 分量分隔 / 矩阵换行 / 空格）。 */
export const MATH_SYMBOLS = [
  { insert: '-', label: '负号' },
  { insert: '/', label: '分数线' },
  { insert: ',', label: '逗号' },
  { insert: ';', label: '分号（矩阵换行）' },
  { insert: ' ', label: '空格' },
] as const

export type MathSymbol = (typeof MATH_SYMBOLS)[number]

/** 光标所在的"槽位"（单输入框是固定值；向量/矩阵是 `cell:r-c` / `text`）。 */
export type SymbolSlot = string

export interface CaretInsertion {
  /** 挂到每个输入框上（`{...caret.focusProps('cell:0-1')}`），记住"上一次在写哪个槽位"。 */
  focusProps: (slot: SymbolSlot) => { onFocus: (event: FocusEvent<HTMLInputElement>) => void }
  /** 把符号插到**当前槽位的光标处**（由 `<SymbolBar onInsert={…}>` 调用）。 */
  insert: (symbol: string) => void
  /** 当前槽位（测试与调试用；不会返回 null —— 没聚焦过就是 `fallback`）。 */
  currentSlot: () => SymbolSlot
}

export interface CaretInsertionOptions {
  /** 读某个槽位的当前字符串（必须来自**state**，不是 DOM）。 */
  read: (slot: SymbolSlot) => string
  /** 写回某个槽位（组件自己去 `setState`）。 */
  write: (slot: SymbolSlot, next: string) => void
  /** 还没有任何输入框被聚焦过时的默认槽位（模式切换后也回落到它）。 */
  fallback?: SymbolSlot
}

/**
 * 符号插入的**光标管理**（纯受控，唯一写入口是组件的 `setState`）。
 *
 * 三个 ref 各司其职：
 *   · `slotRef` —— 最后一次聚焦的槽位；
 *   · `elRef` —— 那个槽位对应的 DOM 节点（**只用来读 `selectionStart/End`**，绝不写值）；
 *   · `pendingRef` —— 待恢复的光标位置（写入 state 之后由 layout effect 消费）。
 *
 * ⚠️ `useLayoutEffect` **故意没有依赖数组**：它要在**每一次提交后**检查 `pendingRef`，
 * 而"这一次提交是不是插入引起的"只有 pending 知道。空着依赖数组也安全 —— pending 为
 * `null` 时函数体第一行就返回了。若写成 `[value]`，就得让每个调用方把 value 也传进来，
 * 反而把"什么时候该恢复光标"这件事漏到组件外面。
 */
export function useCaretInsertion({ read, write, fallback = 'default' }: CaretInsertionOptions): CaretInsertion {
  const slotRef = useRef<SymbolSlot | null>(null)
  const elRef = useRef<HTMLInputElement | null>(null)
  const pendingRef = useRef<number | null>(null)
  const fallbackRef = useRef<SymbolSlot>(fallback)
  fallbackRef.current = fallback

  const insert = (symbol: string): void => {
    const recorded = elRef.current
    // 模式切换会把旧输入框卸载 —— 一个**已脱离文档**的节点仍有 selectionStart，
    // 拿它算光标会插到看不见的地方，所以那种情况直接回落到 fallback 槽位。
    const live = recorded && recorded.isConnected ? recorded : null
    const slot = live ? (slotRef.current ?? fallbackRef.current) : fallbackRef.current
    const value = read(slot)
    const start = live?.selectionStart ?? value.length
    const end = live?.selectionEnd ?? start
    pendingRef.current = start + symbol.length
    write(slot, `${value.slice(0, start)}${symbol}${value.slice(end)}`)
  }

  useLayoutEffect(() => {
    const caret = pendingRef.current
    if (caret === null) return
    pendingRef.current = null
    const el = elRef.current
    if (!el || !el.isConnected) return
    el.focus({ preventScroll: true })
    try {
      el.setSelectionRange(caret, caret)
    } catch {
      /* 某些 input 类型不支持 setSelectionRange —— 插进去了就够 */
    }
  })

  return {
    focusProps: (slot: SymbolSlot) => ({
      onFocus: (event: FocusEvent<HTMLInputElement>) => {
        slotRef.current = slot
        elRef.current = event.currentTarget
      },
    }),
    insert,
    currentSlot: () => slotRef.current ?? fallbackRef.current,
  }
}

export interface SymbolBarProps {
  /** **唯一**的插入出口（纯回调；本组件不碰任何 DOM）。 */
  onInsert: (symbol: string) => void
  /** 只在这一档宽度以下显示（默认 `md:hidden`：手机与平板竖屏）。 */
  className?: string
  /** 覆盖符号表。 */
  symbols?: readonly { insert: string; label: string }[]
}

export function SymbolBar({ onInsert, className, symbols = MATH_SYMBOLS }: SymbolBarProps): ReactNode {
  return (
    <div
      className={cn('flex flex-wrap items-center gap-1.5 md:hidden', className)}
      role="group"
      aria-label="常用符号"
      data-testid="symbol-bar"
    >
      {symbols.map((symbol) => (
        <button
          key={symbol.insert}
          type="button"
          // ① 只挡 mousedown（不让输入框失焦 ⇒ 光标位置保住）。
          // ⚠️ 这里**不许**变成 onPointerDown：iOS Safari 取消 pointerdown 会连带吞掉 click。
          onMouseDown={(event) => event.preventDefault()}
          // ② 真正干活的是 click（触摸、键盘 Enter/Space、辅助技术都走它）
          onClick={() => onInsert(symbol.insert)}
          aria-label={`插入${symbol.label}`}
          title={symbol.label}
          className={cn(
            // 44px 触控靶面（ADR-038 移动端纪律）；`min-w` 保证"空格"三字也方正
            'flex h-11 min-w-[2.75rem] items-center justify-center rounded-[9px] px-2',
            'bg-black/[0.045] font-mono text-[13px] text-ink/70',
            'transition-colors duration-150 active:bg-black/[0.09]',
          )}
        >
          {symbol.insert === ' ' ? '空格' : symbol.insert}
        </button>
      ))}
    </div>
  )
}

export default SymbolBar
