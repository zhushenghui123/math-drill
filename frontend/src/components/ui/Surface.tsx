/**
 * Surface.tsx —— macOS Inset Grouped 容器（ADR-036）。
 *
 * 整站的"浮起表面"只有两种高度，多一种就会有人猜"什么时候用哪个"：
 *   `group` —— 分组列表（今日题单、设置分组）。14px 圆角 + 一层微投影。
 *              列表行之间靠**内缩发丝线**分隔（分隔线不画到容器边缘，那是 iOS/macOS 的标志性细节）。
 *   `sheet` —— 整块内容纸面（答题卡、结算页）。18px 圆角 + 更大的柔和投影，
 *              因为它承载的是一屏里唯一的主体内容，需要明显比画布"高"。
 *
 * 禁止：容器**里面**再套一层 `Surface`。卡片套娃是"AI 模板感"最强的来源之一 ——
 * 需要分组的时候，用内缩分隔线或极淡凹槽（`bg-black/[0.03]`），不要用第二层白卡。
 */

import type { HTMLAttributes, ReactNode } from 'react'
import { cn } from '../../lib/cn'

export type SurfaceVariant = 'group' | 'sheet'

const VARIANTS: Record<SurfaceVariant, string> = {
  group: 'rounded-[14px] bg-surface ring-1 ring-black/[0.06] shadow-[var(--mac-shadow-card)]',
  sheet: 'rounded-[18px] bg-surface ring-1 ring-black/[0.06] shadow-[var(--mac-shadow-sheet)]',
}

export interface SurfaceProps extends HTMLAttributes<HTMLDivElement> {
  variant?: SurfaceVariant
  children?: ReactNode
}

export function Surface({ variant = 'group', className, children, ...rest }: SurfaceProps) {
  return (
    <div className={cn(VARIANTS[variant], className)} {...rest}>
      {children}
    </div>
  )
}

export default Surface
