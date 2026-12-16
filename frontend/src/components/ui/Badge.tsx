/**
 * Badge.tsx —— 柔润小胶囊（ADR-036）。
 *
 * 五档语义色，全部是**极淡透明底 + 同色系文字**，永不出现实心刺眼彩条。
 * 实心彩条（红底白字 / 绿底白字）是"仪表盘模板"的标志：它把标签当成告警灯，
 * 而这里的标签只是"这题是什么类型"的注脚，不是警报。
 *
 * 用在哪：题型 / 难度 / 知识点这类**分类信息**。
 * 不用在哪：判分结论（那是 `.verdict-card` 的活，它需要整块的面积来表达结论）。
 */

import type { HTMLAttributes, ReactNode } from 'react'
import { cn } from '../../lib/cn'

export type BadgeTone = 'neutral' | 'accent' | 'success' | 'danger' | 'warning'

const TONES: Record<BadgeTone, string> = {
  neutral: 'bg-black/[0.055] text-ink/60',
  accent: 'bg-accent/[0.09] text-accent',
  success: 'bg-ok/[0.09] text-ok',
  danger: 'bg-bad/[0.08] text-bad',
  warning: 'bg-[#FF9500]/[0.13] text-warn',
}

export interface BadgeProps extends HTMLAttributes<HTMLSpanElement> {
  tone?: BadgeTone
  children?: ReactNode
}

export function Badge({ tone = 'neutral', className, children, ...rest }: BadgeProps) {
  return (
    <span
      className={cn(
        'inline-flex items-center rounded-full px-2 py-0.5 text-[11.5px] leading-[1.6] font-medium',
        TONES[tone],
        className,
      )}
      {...rest}
    >
      {children}
    </span>
  )
}

export default Badge
