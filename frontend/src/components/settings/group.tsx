/**
 * components/settings/group.tsx —— 设置页的三件骨架：`Group` / `Row` / `Divider`。
 *
 * 为什么从 `pages/SettingsPage.tsx` 里抽出来：设置页现在有两个来源的分组
 * （本机偏好 + **服务端的 AI 教练模型凭据**，ADR-069）。两个来源必须长得一模一样 ——
 * 抽出来的唯一目的就是"新分组长得像同一个应用"成为默认结果，而不是各抄一份。
 *
 * 视觉（ADR-037）：macOS「系统设置」的 Inset Grouped —— 组上方 12px 弱字标题 +
 * 圆角容器，行间是**左缩进 16px 的极淡分隔线**，控件一律右对齐。
 */

import type { ReactNode } from 'react'
import { Surface } from '../ui'

/** 设置页的一行：左说明 + 右控件（macOS 行式布局）。 */
export function Row({
  label,
  hint,
  children,
  testId,
}: {
  label: string
  hint?: string
  children: ReactNode
  testId?: string
}) {
  return (
    <div className="flex items-center gap-3 px-4 py-2.5" data-testid={testId}>
      <div className="min-w-0 flex-1">
        <p className="m-0 text-[13.5px] text-ink">{label}</p>
        {hint ? <p className="mt-0.5 mb-0 text-[11.5px] leading-snug text-ink/40">{hint}</p> : null}
      </div>
      <div className="flex shrink-0 items-center gap-2">{children}</div>
    </div>
  )
}

/** 组内分隔线（左缩进 16px，macOS Inset Grouped 的标志）。 */
export function Divider() {
  return <div className="ml-4 h-px bg-black/[0.06]" aria-hidden />
}

/** 一组：弱字标题 + 圆角容器。 */
export function Group({ title, children }: { title: string; children: ReactNode }) {
  return (
    <section className="mt-5">
      <h2 className="mx-1 mb-1.5 text-[12px] font-medium text-ink/40">{title}</h2>
      <Surface variant="group" className="overflow-hidden">
        {children}
      </Surface>
    </section>
  )
}
