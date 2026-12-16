/**
 * CoachComposer —— 教练输入框（macOS 凹槽白纸面）。
 *
 * ## 三条硬要求（继承自 `Agent project` 的 Composer）
 *
 * 1. **Enter 发送 / Shift+Enter 换行**，且输入法组字中（`isComposing`）时
 *    Enter **绝对不许发送** —— 中文输入法按 Enter 是"上屏候选词"，
 *    不判断的话用户每打一个词就发一条消息出去。Safari 的 keyCode 229 留着兜底。
 * 2. **高度随内容长，但有上限**（超过就内部滚动），不能无限撑高把消息区挤没。
 * 3. **Run 正在跑时**按钮变成"停止"，且输入框本身不锁 —— 用户应该能一边等一边打下一句。
 *
 * ⚠️ `prefill` 只在 `key` 变化时覆盖输入框并聚焦，**绝不自动发送**
 *    （题号深链是 GET 参数，自动发送 = 计费型 CSRF）。
 */

import { useCallback, useEffect, useRef, useState } from 'react'
import { ArrowUp, Square } from 'lucide-react'
import { cn } from '../../lib/cn'

export interface CoachComposerProps {
  disabled: boolean
  running: boolean
  onSend: (text: string) => void
  onCancel: () => void
  prefill?: { key: number; text: string } | null
}

const MAX_HEIGHT = 200

export function CoachComposer({
  disabled,
  running,
  onSend,
  onCancel,
  prefill = null,
}: CoachComposerProps): React.JSX.Element {
  const [text, setText] = useState('')
  const ref = useRef<HTMLTextAreaElement>(null)

  // 预填：只在 `prefill.key` 变化时生效（不跟 `text`，否则每打一个字都会重置）
  const lastPrefillKey = useRef<number | null>(null)
  useEffect(() => {
    if (prefill === null) return
    if (lastPrefillKey.current === prefill.key) return
    lastPrefillKey.current = prefill.key
    setText(prefill.text)
    const el = ref.current
    if (el !== null) {
      el.focus()
      el.setSelectionRange(prefill.text.length, prefill.text.length)
    }
  }, [prefill])

  // 高度自适应：先归零再量 scrollHeight，否则 shrink 不回去
  useEffect(() => {
    const el = ref.current
    if (el === null) return
    el.style.height = 'auto'
    el.style.height = `${String(Math.min(el.scrollHeight, MAX_HEIGHT))}px`
  }, [text])

  const submit = useCallback(() => {
    const trimmed = text.trim()
    // ⚠️ `running` 也必须在拦截条件里：输入框在 Run 期间**故意不 disable**
    //    （让用户先打下一句），但不拦 Enter 的话打完回车就会：① 输入框被清空
    //    ② 后端 409 单活冲突 ③ 辛苦打的字全丢。
    if (trimmed === '' || disabled || running) return
    onSend(trimmed)
    setText('')
  }, [text, disabled, running, onSend])

  const onKeyDown = useCallback(
    (e: React.KeyboardEvent<HTMLTextAreaElement>) => {
      if (e.key !== 'Enter') return
      // ⚠️⚠️ 输入法组字中 —— Enter 是"选词上屏"，不是发送
      if (e.nativeEvent.isComposing || e.nativeEvent.keyCode === 229) return
      if (e.shiftKey) return // Shift+Enter 换行，走浏览器默认
      e.preventDefault()
      submit()
    },
    [submit],
  )

  return (
    <div className="border-t border-black/[0.06] bg-white/70 px-3 py-2.5 backdrop-blur-xl">
      <div className="mx-auto flex w-full max-w-[72ch] items-end gap-2 rounded-[16px] bg-white px-3 py-2 ring-1 ring-black/[0.08] shadow-[var(--mac-shadow-btn)] transition-shadow duration-150 focus-within:ring-accent/45">
        <textarea
          ref={ref}
          className="m-0 max-h-[200px] min-h-[24px] flex-1 resize-none border-0 bg-transparent px-0 py-1 text-[14px] leading-relaxed text-ink outline-none placeholder:text-ink/30"
          value={text}
          rows={1}
          placeholder="输入消息，Enter 发送，Shift+Enter 换行"
          aria-label="给教练发消息"
          onChange={(e) => {
            setText(e.target.value)
          }}
          onKeyDown={onKeyDown}
          disabled={disabled}
        />
        {running ? (
          <button
            type="button"
            onClick={onCancel}
            title="停止生成"
            aria-label="停止生成"
            className={cn(
              'flex size-8 shrink-0 items-center justify-center rounded-full',
              'bg-ink/85 text-white transition-[transform,background-color] duration-150 active:scale-[0.96]',
            )}
          >
            <Square size={13} strokeWidth={2} fill="currentColor" aria-hidden />
          </button>
        ) : (
          <button
            type="button"
            onClick={submit}
            disabled={disabled || text.trim() === ''}
            title="发送"
            aria-label="发送"
            className={cn(
              'flex size-8 shrink-0 items-center justify-center rounded-full',
              'bg-accent text-white transition-[transform,background-color] duration-150 active:scale-[0.96]',
              'disabled:opacity-35',
            )}
          >
            <ArrowUp size={16} strokeWidth={2} aria-hidden />
          </button>
        )}
      </div>
    </div>
  )
}
