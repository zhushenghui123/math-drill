/**
 * Button.tsx —— macOS 按钮原语（ADR-036）。
 *
 * 四个变体就够，因为 macOS 自己的按钮层级也只有这几档：
 *   `primary`   —— 系统蓝实底 + 内高光 + 蓝色近投影。**一屏只允许一枚**。
 *   `secondary` —— 经典 Push Button：白底 + 1px 半透明环 + 一层微投影。取消/次要动作用它。
 *   `ghost`     —— 无底无边，工具栏与「返回」用。悬停才出现极淡底。
 *   `danger`    —— 白底但文字系统红（不是红色实底：实心红是"删除整个账号"那一档的分量，
 *                  报错/清空这类动作不配）。
 *
 * 为什么导出 `buttonClasses()`：`@base-ui/react` 的 `Dialog.Close` / `Popover.Trigger`
 * 会用 `render` 接管标签，那种位置拿不到 `<Button>` 组件。让它们复用同一个类名生成器，
 * 好过在别处再抄一份按钮样式 —— 抄一份就一定会漂一次。
 *
 * 触感三件套（这是"原生感"里最便宜也最有效的部分）：
 *   `active:scale-[0.98]` 按下时微缩、`duration-150` 快速收、`ease-out` 不拖尾。
 */

import type { ButtonHTMLAttributes, ReactNode } from 'react'
import { cn } from '../../lib/cn'

export type ButtonVariant = 'primary' | 'secondary' | 'ghost' | 'danger'
export type ButtonSize = 'sm' | 'md' | 'lg'

export interface ButtonStyleOptions {
  variant?: ButtonVariant
  size?: ButtonSize
  className?: string
}

/** 变体样式表。改这里等于改全站按钮 —— 不要在任何页面里覆写单项（除宽度/对齐）。 */
const VARIANTS: Record<ButtonVariant, string> = {
  primary: cn(
    'bg-accent text-white',
    'shadow-[inset_0_1px_0_rgb(255_255_255/0.22),0_1px_2px_rgb(0_122_255/0.28)]',
    'hover:bg-accent-press',
  ),
  secondary: cn(
    'bg-surface text-ink ring-1 ring-black/[0.09]',
    'shadow-[var(--mac-shadow-btn)]',
    'hover:bg-[#FAFAFC]',
  ),
  ghost: cn('bg-transparent text-ink/75', 'hover:bg-black/[0.05] hover:text-ink'),
  danger: cn(
    'bg-surface text-bad ring-1 ring-black/[0.09]',
    'shadow-[var(--mac-shadow-btn)]',
    'hover:bg-[#D70015]/[0.06]',
  ),
}

/** 尺寸：`sm` 工具栏 / `md` 主操作 / `lg` 关键 CTA。高度差一档就是"层级"。 */
const SIZES: Record<ButtonSize, string> = {
  sm: 'h-7 rounded-[7px] px-2.5 text-[12.5px] gap-1.5',
  md: 'h-8 rounded-[8px] px-3.5 text-[13px] gap-1.5',
  lg: 'h-10 rounded-[10px] px-4 text-[14px] gap-2',
}

const BASE = cn(
  'inline-flex shrink-0 items-center justify-center whitespace-nowrap font-medium select-none',
  'transition-[background-color,box-shadow,color,transform] duration-150 ease-out',
  'active:scale-[0.98]',
  'disabled:pointer-events-none disabled:opacity-40',
  // 焦点环用系统蓝（base 层已给 :focus-visible 一条，这里收窄到按钮的形状上）
  'focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-accent',
)

/** 类名生成器（给不能直接用 `<Button>` 的 `render` 位置复用）。 */
export function buttonClasses({ variant = 'secondary', size = 'md', className }: ButtonStyleOptions = {}): string {
  return cn(BASE, VARIANTS[variant], SIZES[size], className)
}

export interface ButtonProps extends ButtonHTMLAttributes<HTMLButtonElement>, ButtonStyleOptions {
  /** 图标 + 文字的常见组合，直接传 children 即可；这里只是给个类型提示。 */
  children?: ReactNode
}

export function Button({ variant = 'secondary', size = 'md', className, type = 'button', ...rest }: ButtonProps) {
  return <button type={type} className={buttonClasses({ variant, size, className })} {...rest} />
}

export default Button
