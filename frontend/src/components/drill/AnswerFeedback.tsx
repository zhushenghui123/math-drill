/**
 * AnswerFeedback.tsx —— 判分结果的反馈卡（就地展开，**不是弹窗**）。
 *
 * 硬红线：**绝不显示 `detail.accepted_forms`**。
 * 那个字段在 `verdict === 'undecidable'` 时也照样带着标准答案（`core/judge.py` 的
 * `_accepted_forms(parsed_can)`）—— 而 `undecidable` 恰恰意味着"你的输入没被判"，
 * 此时把标准答案摆出来等于**当场泄题**。所以本组件只吃
 * `verdict / correct / userMs / raw / canonical / analysis` 这六个已经脱敏的入参，
 * 连 `detail` 都不接收（结构上就拿不到）。
 *
 * 视觉（ADR-036）：一张 `.verdict-card` —— 13px 圆角、极淡语义底色、极淡同色环。
 * 不再用"左 3px 竖线 + 浅底"那种论文批注式排版：竖线是文档语汇，
 * 而这里需要的是"这块结论属于这次作答"的**块级归属感**。
 */

import { Check, CircleHelp, X } from 'lucide-react'
import type { AttemptCorrect, Verdict } from '../../api/types'
import { MathText } from '../math/MathText'
import { cn } from '../../lib/cn'

export interface AnswerFeedbackProps {
  verdict: Verdict
  /** 三态：`true` 对 / `false` 错 / `null` 待自评。 */
  correct: AttemptCorrect
  /** 前端计时得到的耗时（毫秒），展示成秒。 */
  userMs: number
  /** 本次提交的原始字符串。 */
  raw: string
  /** 标准答案（`q.answer`）；答辩时并列展示。 */
  canonical?: string | null
  /** 解析（`q.analysis`）。 */
  analysis?: string | null
  /** 是不是自评通道（决定"你的答案"这一块要不要画）。 */
  selfAssessed?: boolean
}

/** 结论行文案（四种组合，逐一写明 —— 不要让用户猜 `correct: null` 是什么意思）。 */
export function verdictHeadline(verdict: Verdict, correct: AttemptCorrect): string {
  if (verdict === 'self_reported') {
    if (correct === true) return '已自评：做对了'
    if (correct === false) return '已自评：做错了'
    return '已记录，等待自评'
  }
  if (verdict === 'server_true') return '回答正确'
  if (verdict === 'server_false') return '回答错误'
  return '本题未能判定'
}

function toneOf(correct: AttemptCorrect): 'ok' | 'bad' | 'warn' {
  if (correct === true) return 'ok'
  if (correct === false) return 'bad'
  return 'warn'
}

/** 结论色只在**文字**上（图标 + 标题），不铺满整块 —— 底色已经表达了语气。 */
const TONE_TEXT: Record<'ok' | 'bad' | 'warn', string> = {
  ok: 'text-ok',
  bad: 'text-bad',
  warn: 'text-warn',
}

function HeadIcon({ correct }: { correct: AttemptCorrect }) {
  if (correct === true) return <Check size={15} strokeWidth={2.4} aria-hidden />
  if (correct === false) return <X size={15} strokeWidth={2.4} aria-hidden />
  return <CircleHelp size={15} strokeWidth={2} aria-hidden />
}

/** 毫秒 → `12.4 秒`（一位小数足够，别给毫秒精度）。 */
export function formatMs(ms: number): string {
  if (!Number.isFinite(ms) || ms < 0) return '—'
  return `${(ms / 1000).toFixed(1)} 秒`
}

export function AnswerFeedback({
  verdict,
  correct,
  userMs,
  raw,
  canonical = null,
  analysis = null,
  selfAssessed = false,
}: AnswerFeedbackProps) {
  const tone = toneOf(correct)
  const showCanonical = !selfAssessed && canonical

  return (
    <section className="verdict-card mt-4" data-tone={tone} aria-live="polite">
      <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
        <span className={cn('flex items-center gap-1.5 text-[14px] font-semibold', TONE_TEXT[tone])}>
          <HeadIcon correct={correct} />
          {verdictHeadline(verdict, correct)}
        </span>
        <span className="tabular-nums text-[12px] text-ink/40">用时 {formatMs(userMs)}</span>
      </div>

      {tone === 'bad' && !selfAssessed ? (
        <div className="mt-3 grid gap-2.5 border-t border-black/[0.07] pt-3">
          <div>
            <p className="m-0 text-[11.5px] font-medium text-ink/40">你的答案</p>
            <code className="mt-0.5 block text-[13px] break-all text-ink/85">{raw}</code>
          </div>
          {showCanonical ? (
            <div>
              <p className="m-0 text-[11.5px] font-medium text-ink/40">标准答案</p>
              <div className="mt-0.5 text-ink">
                <MathText text={canonical} prose />
              </div>
            </div>
          ) : null}
        </div>
      ) : null}

      <div className="mt-3 border-t border-black/[0.07] pt-3">
        <p className="m-0 text-[11.5px] font-medium tracking-[0.04em] text-ink/40">解析</p>
        <div className="mt-1.5 text-ink/85" data-testid="answer-analysis">
          {analysis ? (
            <MathText text={analysis} prose />
          ) : (
            <p className="m-0 text-[13px] text-ink/40">本题暂无解析。</p>
          )}
        </div>
      </div>
    </section>
  )
}

export default AnswerFeedback
