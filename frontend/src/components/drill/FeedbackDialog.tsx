/**
 * FeedbackDialog.tsx —— 「报错」弹窗（`POST /m/feedback/file`，ADR-022）。
 *
 * 原因白名单必须与 `modules/feedback/module.py::KINDS` **逐字一致**（键相同，人话可润色）：
 *   `stem` / `answer` / `ocr` / `other`。多一个键 ⇒ 服务端 400；少一个 ⇒ 某类坏题没法报。
 *
 * 备注上限 500（`MAX_NOTE`）：服务端**超长直接 400、不静默截断**。
 * 所以这里的 `onChange` 先夹到 500 —— 让用户看到"打不进去了"，
 * 而不是打完 800 字、点提交、被服务端回一句 400。`maxLength` 只是第二道保险
 * （jsdom / 某些输入法下不生效，夹断必须自己做）。
 *
 * 弹窗本身用 `@base-ui/react/dialog`：焦点陷阱、Esc 关闭、`aria-modal`、
 * 打开时的滚动锁、关闭后焦点归还 —— 这些手搓必漏其一。
 *
 * 视觉（ADR-036）：macOS Sheet —— 磨砂白面板、16px 圆角、深投影；
 * 遮罩是 `black/22` + 2px 模糊（不是纯黑半透明：模糊让底下的页面"退后"而不是"变暗"）。
 * 出场动效零依赖：base-ui 给的 `data-starting-style` / `data-ending-style` +
 * Tailwind 的 `data-[]` 变体，95% → 100% 缩放 + 淡入，150ms `ease-out`。
 */

import { useEffect, useState } from 'react'
import { Dialog } from '@base-ui/react/dialog'
import { toast } from 'sonner'
import { api } from '../../api/client'
import { FEEDBACK_MAX_NOTE, type FeedbackKind } from '../../api/types'
import { cn } from '../../lib/cn'
import { Button, buttonClasses } from '../ui'

/** 四种原因（键与 `KINDS` 一致；文案取自后端那四句人话）。 */
export const FEEDBACK_KINDS: readonly { kind: FeedbackKind; label: string }[] = [
  { kind: 'stem', label: '题干有误（缺字 / 多字 / 串题）' },
  { kind: 'answer', label: '答案或解析有误' },
  { kind: 'ocr', label: '排版 / 公式识别错误' },
  { kind: 'other', label: '其他问题（见备注）' },
]

export interface FeedbackDialogProps {
  qid: string | null
  open: boolean
  onOpenChange: (open: boolean) => void
}

export function FeedbackDialog({ qid, open, onOpenChange }: FeedbackDialogProps) {
  const [kind, setKind] = useState<FeedbackKind>('stem')
  const [note, setNote] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)

  // 每次打开都从干净状态开始（不要带着上一题的备注和错误）
  useEffect(() => {
    if (!open) return
    setKind('stem')
    setNote('')
    setError(null)
    setBusy(false)
  }, [open])

  const submit = async () => {
    if (!qid || busy) return
    setBusy(true)
    setError(null)
    try {
      const trimmed = note.trim()
      // 空备注**不发这个键**（服务端 `note is not None` 才校验类型与长度）
      await api.feedbackFile(trimmed ? { qid, kind, note: trimmed } : { qid, kind })
      toast.success('已记录反馈')
      onOpenChange(false)
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err))
    } finally {
      setBusy(false)
    }
  }

  return (
    <Dialog.Root open={open} onOpenChange={onOpenChange}>
      <Dialog.Portal>
        <Dialog.Backdrop
          className={cn(
            'popup-backdrop',
            'transition-opacity duration-150 ease-out',
            'data-[starting-style]:opacity-0 data-[ending-style]:opacity-0',
          )}
        />
        <Dialog.Popup
          className={cn(
            'fixed top-1/2 left-1/2 z-50 w-[min(28rem,calc(100vw-2rem))] -translate-x-1/2 -translate-y-1/2',
            'rounded-[16px] bg-white/95 p-6 backdrop-blur-xl',
            'ring-1 ring-black/[0.08] shadow-[var(--mac-shadow-dialog)]',
            'transition-[opacity,scale] duration-150 ease-out',
            'data-[starting-style]:scale-95 data-[starting-style]:opacity-0',
            'data-[ending-style]:scale-95 data-[ending-style]:opacity-0',
          )}
        >
          <Dialog.Title className="m-0 text-[15px] font-semibold tracking-[-0.01em] text-ink">
            报告这道题的问题
          </Dialog.Title>
          <Dialog.Description className="mt-1 mb-0 text-[12px] text-ink/45">
            只记录问题，不会改动题库。题号 <code className="text-ink/60">{qid ?? '—'}</code>
          </Dialog.Description>

          <div className="mt-4 grid gap-4">
            <fieldset className="m-0 grid grid-cols-2 gap-2 border-0 p-0">
              <legend className="mb-2 p-0 text-[11.5px] font-medium text-ink/40">问题类型</legend>
              {FEEDBACK_KINDS.map((item) => {
                const active = kind === item.kind
                return (
                  <label
                    key={item.kind}
                    className={cn(
                      'flex cursor-pointer items-start gap-2 rounded-[10px] px-3 py-2.5',
                      'bg-[#FAFAFC] text-[12.5px] leading-snug text-ink/75 ring-1 ring-black/[0.065]',
                      'transition-[background-color,box-shadow] duration-150 ease-out hover:bg-[#F2F4F8]',
                      active && 'bg-accent/[0.07] text-ink ring-[1.5px] ring-accent/55 hover:bg-accent/[0.07]',
                    )}
                  >
                    <input
                      type="radio"
                      name="feedback-kind"
                      value={item.kind}
                      checked={active}
                      onChange={() => setKind(item.kind)}
                      className="sr-only"
                    />
                    <span
                      aria-hidden
                      className={cn(
                        'mt-[3px] flex size-[15px] shrink-0 items-center justify-center rounded-full',
                        'ring-1 transition-colors duration-150',
                        active ? 'bg-accent ring-accent' : 'bg-white ring-black/20',
                      )}
                    >
                      {active ? <span className="size-[5px] rounded-full bg-white" /> : null}
                    </span>
                    <span className="min-w-0">{item.label}</span>
                  </label>
                )
              })}
            </fieldset>

            <div className="grid gap-1.5">
              <label className="text-[11.5px] font-medium text-ink/40" htmlFor="feedback-note">
                补充说明（可选）
              </label>
              <textarea
                id="feedback-note"
                className="field min-h-[5.5rem] resize-y"
                style={{ fontFamily: 'var(--font-sans)' }}
                placeholder="例如：题干第 2 行的积分上限被截断"
                maxLength={FEEDBACK_MAX_NOTE}
                value={note}
                onChange={(event) => setNote(event.target.value.slice(0, FEEDBACK_MAX_NOTE))}
              />
              <p className="m-0 text-right text-[11px] tabular-nums text-ink/35">
                {note.length} / {FEEDBACK_MAX_NOTE}
              </p>
            </div>

            {error ? (
              <p className="m-0 text-[12px] leading-relaxed text-bad" role="alert">
                {error}
              </p>
            ) : null}
          </div>

          <div className="mt-5 flex items-center justify-end gap-2">
            <Dialog.Close className={buttonClasses({ variant: 'secondary', size: 'md' })}>取消</Dialog.Close>
            <Button variant="primary" disabled={busy || !qid} onClick={() => void submit()}>
              {busy ? '提交中…' : '提交反馈'}
            </Button>
          </div>
        </Dialog.Popup>
      </Dialog.Portal>
    </Dialog.Root>
  )
}

export default FeedbackDialog
