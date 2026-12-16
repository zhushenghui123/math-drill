/**
 * SelfReportInput.tsx —— 自评通道（`self_report` / `symbolic` / `interval` / `set`）。
 *
 * ⚠️⚠️ **本组件绝不渲染"自由文本提交框"**。这不是审美选择，是判分链路的护栏：
 * 这四类题里，`core/judge.py` 只认 `'对' / '错'`（`_SELF_TRUE` / `_SELF_FALSE` 两张词表）。
 * 一旦有人在这里放一个输入框，用户就会把真实答案 `1/2` 填进去，服务端：
 *   · `self_report` → `JudgeError(MALFORMED_REQUEST)` ⇒ **400**；
 *   · `symbolic` → `correct: null`（待自评），作答记了但没人判；
 *   · `interval` / `set` → `undecidable`。
 * 三条路都通不了"我做对了没有"。所以唯一的输入是**两个按钮**。
 *
 * 两步式是为了"诚实"：先让你在草稿纸上做完，再揭答案，最后才自评。
 * 一上来就给答案，自评就变成"照抄"。
 *
 * 视觉（ADR-036）：第一步是一张**安静的浅灰卡**（一句话说明 + 一枚苹果蓝主按钮），
 * 不做成警告条 —— 自评不是异常流程，它是这类题的正常路径。
 * 第二步的答案与解析各占一条柔润灰条，「做对了 / 做错了」是两枚 `lg` 按钮：
 * 实心蓝 vs 白底描边，一眼分得清主次。
 */

import { useState } from 'react'
import { useHotkeys } from 'react-hotkeys-hook'
import { Check, X } from 'lucide-react'
import { MathText } from '../math/MathText'
import { Button } from '../ui'
import { usePrefs } from '../../state/prefs'

export type SelfReportValue = '对' | '错'

export interface SelfReportInputProps {
  /** 标准答案（**只在浏览器会话下发**；agent 身份下不存在，ADR-016 决策 4）。 */
  answer?: string | null
  analysis?: string | null
  /** 已经自评过（父级已收到判定）。 */
  answered: boolean
  busy?: boolean
  onReport: (raw: SelfReportValue) => void
}

export function SelfReportInput({
  answer = null,
  analysis = null,
  answered,
  busy = false,
  onReport,
}: SelfReportInputProps) {
  const [revealedState, setRevealed] = useState(false)
  const prefs = usePrefs()
  const shown = revealedState || answered
  const choosing = shown && !answered && !busy

  const reveal = () => setRevealed(true)

  // 空格揭晓（题目在纸面之外做完之后，这是最顺的一步）
  useHotkeys('space', (event) => {
    event.preventDefault()
    reveal()
  }, { enabled: !shown })

  // 1/Y = 做对了，2/N = 做错了（与旧控制台的词汇一致：只发「对」/「错」）
  useHotkeys('1,y', () => {
    if (choosing) onReport('对')
  }, { enabled: choosing })
  useHotkeys('2,n', () => {
    if (choosing) onReport('错')
  }, { enabled: choosing })

  if (!shown) {
    return (
      <div className="grid gap-4">
        <div className="rounded-[13px] bg-black/[0.028] px-5 py-6 text-center">
          <p className="mx-auto m-0 max-w-[26rem] text-[13.5px] leading-relaxed text-ink/65">
            这类题由<strong className="font-medium text-ink">你</strong>对照解析判定（服务端不自动判分）。
            请在草稿纸上完整演算，再揭晓答案 —— 先看答案再算，自评就没有意义了。
          </p>
        </div>
        <div className="flex flex-wrap items-center justify-center gap-3">
          <Button variant="primary" size="lg" className="min-h-[44px]" onClick={reveal}>
            查看答案与解析
          </Button>
          {prefs.showKeyboardHints ? <span className="text-[12px] text-ink/38">快捷键：Space</span> : null}
        </div>
      </div>
    )
  }

  return (
    <div className="grid gap-3">
      <section className="rounded-[13px] bg-black/[0.028] px-4 py-3.5">
        <h3 className="m-0 text-[11.5px] font-medium tracking-[0.04em] text-ink/40">标准答案</h3>
        <div className="mt-1.5 text-ink" data-testid="self-report-answer">
          {answer ? (
            <MathText text={answer} prose />
          ) : (
            <p className="m-0 text-[13px] text-ink/40">本题未下发标准答案（只有浏览器会话能拿到）。</p>
          )}
        </div>
      </section>

      {/* 解答之后**不再**重复画解析：下面的 `AnswerFeedback` 已经画过一遍了。
          标准答案则一直留着 —— 自评通道的反馈块刻意不画"你的答案 / 标准答案"对比
          （那里的"你的答案"只会是「对」/「错」两个字），所以答案的出处只有这里。 */}
      {answered ? null : (
        <section className="rounded-[13px] bg-black/[0.028] px-4 py-3.5">
          <h3 className="m-0 text-[11.5px] font-medium tracking-[0.04em] text-ink/40">解析</h3>
          <div className="mt-1.5 text-ink/85" data-testid="self-report-analysis">
            {analysis ? (
              <MathText text={analysis} prose />
            ) : (
              <p className="m-0 text-[13px] text-ink/40">本题暂无解析。</p>
            )}
          </div>
        </section>
      )}

      {answered ? null : (
        <div className="mt-1 flex flex-wrap items-center gap-2.5">
          <Button variant="primary" size="lg" className="min-h-[44px]" disabled={busy} onClick={() => onReport('对')}>
            <Check size={15} strokeWidth={2.2} aria-hidden />
            做对了
          </Button>
          <Button variant="secondary" size="lg" className="min-h-[44px]" disabled={busy} onClick={() => onReport('错')}>
            <X size={15} strokeWidth={2.2} aria-hidden />
            做错了
          </Button>
          {prefs.showKeyboardHints ? (
            <span className="text-[12px] text-ink/38">快捷键：1 / Y 与 2 / N</span>
          ) : null}
        </div>
      )}
    </div>
  )
}

export default SelfReportInput
