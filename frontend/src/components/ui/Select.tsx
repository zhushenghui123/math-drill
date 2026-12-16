/**
 * Select.tsx —— macOS 弹出式菜单（Pop-up Button）原语（Stage 3，ADR-037）。
 *
 * 交互件来自 `@base-ui/react/select`：键盘（↑↓ / Home / End / 输入首字母跳转）、
 * `role="listbox"` + `aria-activedescendant`、滚动到选中项、点击外部关闭、Esc 关闭 ——
 * 这些手搓必漏其一。**本文件的职责只有"外观"**，一行交互逻辑都不写。
 *
 * 外观对齐 macOS：触发器是白底 + 1px 半透明环 + 一层微投影的小按钮；
 * 菜单是磨砂白 + 10px 圆角 + 远距投影，选中项**整行高亮成系统蓝**（不是打勾了事），
 * 这是 macOS 弹出菜单与网页 `<select>` 最明显的体感差异。
 */

import { Select as BaseSelect } from '@base-ui/react/select'
import { Check, ChevronsUpDown } from 'lucide-react'
import { cn } from '../../lib/cn'

export interface SelectOption<T extends string | number> {
  value: T
  label: string
  /** 附加说明（如题数），显示在菜单项右侧、弱字色。 */
  hint?: string
}

export interface SelectProps<T extends string | number> {
  options: readonly SelectOption<T>[]
  /** 当前值；`null` 表示"未选"（显示 `placeholder`）。 */
  value: T | null
  onChange: (value: T) => void
  /** 无障碍名字（这个下拉在选什么）。必填 —— 触发器上没有可见 label。 */
  ariaLabel: string
  placeholder?: string
  disabled?: boolean
  className?: string
}

export function Select<T extends string | number>({
  options,
  value,
  onChange,
  ariaLabel,
  placeholder = '全部',
  disabled = false,
  className,
}: SelectProps<T>) {
  const labelOf = (current: T | null): string => {
    if (current === null) return placeholder
    const hit = options.find((option) => option.value === current)
    return hit ? hit.label : placeholder
  }

  return (
    <BaseSelect.Root
      value={value}
      onValueChange={(next) => {
        if (next === null) return
        onChange(next as T)
      }}
      disabled={disabled}
    >
      <BaseSelect.Trigger
        aria-label={ariaLabel}
        className={cn(
          'inline-flex h-8 max-w-[15rem] items-center gap-1.5 rounded-[8px] px-2.5',
          'bg-surface text-[12.5px] text-ink ring-1 ring-black/[0.09]',
          'shadow-[var(--mac-shadow-btn)] transition-colors duration-150 ease-out',
          'hover:bg-[#FAFAFC] disabled:pointer-events-none disabled:opacity-40',
          'data-[popup-open]:bg-[#F2F4F8]',
          className,
        )}
      >
        <BaseSelect.Value className="truncate">
          {(current) => <span className="truncate">{labelOf(current as T | null)}</span>}
        </BaseSelect.Value>
        <BaseSelect.Icon className="shrink-0 text-ink/35">
          <ChevronsUpDown size={12} strokeWidth={2.2} aria-hidden />
        </BaseSelect.Icon>
      </BaseSelect.Trigger>

      <BaseSelect.Portal>
        <BaseSelect.Positioner sideOffset={6} align="start" className="z-50">
          <BaseSelect.Popup
            className={cn(
              'min-w-[var(--anchor-width)] max-w-[22rem] rounded-[10px] p-1',
              'bg-white/95 backdrop-blur-xl ring-1 ring-black/[0.08]',
              'shadow-[var(--mac-shadow-popover)]',
              'origin-[var(--transform-origin,top)] transition-[opacity,transform] duration-150 ease-out',
              'data-[starting-style]:scale-95 data-[starting-style]:opacity-0',
              'data-[ending-style]:scale-95 data-[ending-style]:opacity-0',
            )}
          >
            {options.map((option) => (
              <BaseSelect.Item
                key={String(option.value)}
                value={option.value}
                className={cn(
                  'flex cursor-default items-center gap-2 rounded-[6px] px-2.5 py-1.5 text-[13px] text-ink/85',
                  'data-[highlighted]:bg-accent data-[highlighted]:text-white',
                )}
              >
                <BaseSelect.ItemIndicator className="shrink-0">
                  <Check size={12} strokeWidth={2.6} aria-hidden />
                </BaseSelect.ItemIndicator>
                <BaseSelect.ItemText className="min-w-0 flex-1 truncate">
                  {option.label}
                </BaseSelect.ItemText>
                {option.hint ? (
                  <span className="shrink-0 text-[11.5px] tabular-nums text-ink/35">{option.hint}</span>
                ) : null}
              </BaseSelect.Item>
            ))}
          </BaseSelect.Popup>
        </BaseSelect.Positioner>
      </BaseSelect.Portal>
    </BaseSelect.Root>
  )
}

export default Select
