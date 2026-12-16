/**
 * PlaceholderPage.tsx —— Stage 3 页面的占位。
 *
 * 占位的价值在于**说清楚"这里将来是什么、现在为什么没有"**，
 * 而不是给一个空白壳假装已经做完了（那会让评审与用户都无从判断进度）。
 *
 * 视觉（ADR-036）：与今日工作台同一套几何 —— 居中的阅读宽 + 一张 `Surface variant="group"`。
 * 占位页也必须长得像"同一个应用"，否则切过去像掉了另一个站里。
 */

import { Link } from 'react-router-dom'
import { ChevronRight } from 'lucide-react'
import { Surface } from '../components/ui'

export interface PlaceholderPageProps {
  title: string
  /** 这个页面归属的阶段。 */
  stage: string
  /** 一句话说明它将来放什么。 */
  description: string
}

export function PlaceholderPage({ title, stage, description }: PlaceholderPageProps) {
  return (
    <div className="mx-auto max-w-[740px] px-5 py-9">
      <p className="m-0 text-[12.5px] font-medium text-ink/40">研数 · {stage}</p>
      <h1 className="mt-1 mb-0 text-[26px] leading-[1.2] font-semibold tracking-[-0.025em] text-ink">{title}</h1>

      <Surface variant="group" className="mt-6 px-5 py-5">
        <p className="m-0 text-[14px] leading-relaxed text-ink/70">{description}</p>
        <p className="mt-2.5 mb-0 text-[12.5px] leading-relaxed text-ink/45">
          这一页在 <strong className="font-medium text-ink/70">{stage}</strong> 落地。Stage 2 只交
          「应用壳 + 今日工作台 + 专注刷题页」，其余页面保留占位 —— 先让每天最高频的那条闭环能用。
        </p>
      </Surface>

      <p className="mt-6 mb-0">
        <Link to="/" className="inline-flex items-center gap-1 text-[13px] font-medium text-accent">
          <ChevronRight size={13} strokeWidth={2.2} aria-hidden className="rotate-180" />
          回到今日
        </Link>
      </p>
    </div>
  )
}

export default PlaceholderPage
