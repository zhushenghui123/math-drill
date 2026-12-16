/**
 * SegmentedControl.tsx —— macOS 凹槽分段切换器（ADR-036）。
 *
 * 这就是那种"一眼分出原生与网页"的控件：外轨是一道**极淡内凹槽**（`bg-black/[0.055]`），
 * 选中项是一枚**纯白小胶囊**，靠 1px 级投影从槽里"浮起来"；不靠颜色填充。
 *
 * 语义选择：用 `<button aria-pressed>` 而不是 `role="radiogroup"`。
 *   理由是真的没有"表单被选中值"这件事 —— 它切换的是编辑模式，不是提交数据。
 *   顺手的好处：键盘 Tab 能进、Space/Enter 原生可用，不需要自造键盘逻辑。
 *
 * 泛型 `T` 只是为了让调用方拿到**字面量联合**（`'cells' | 'text'`），
 * 拼错值时在编译期就报，而不是运行时静默落到第一个分支。
 */

import type { ReactNode } from 'react'
import { cn } from '../../lib/cn'

export interface SegmentedOption<T extends string> {
  value: T
  label: string
}

export interface SegmentedControlProps<T extends string> {
  options: readonly SegmentedOption<T>[]
  value: T
  onChange: (value: T) => void
  /** 外轨的无障碍名字（这个控件切换的是什么）。 */
  ariaLabel?: string
  className?: string
  /** 尾部附加信息（如「维度 3」），不参与选择。 */
  children?: ReactNode
}

export function SegmentedControl<T extends string>({
  options,
  value,
  onChange,
  ariaLabel,
  className,
  children,
}: SegmentedControlProps<T>) {
  return (
    // ⚠️ 外层也要 `min-w-0`：它自己也是上层 flex 行的一项，`min-width: auto` 同样会把
    //    整条栏顶出容器（只在 min-content 里"缩不下来"时才发作，所以窄屏才看得见）。
    <div className={cn('flex min-w-0 flex-wrap items-center gap-2', className)}>
      {/* `max-w-full overflow-x-auto`：窄屏（390px）上三四个中文选项会挤爆轨道，
          不给滚动就会把「全部」拆成两行（实测）。宁可横向滚，也不拆字。
          ⚠️ **`min-w-0` 不能少**（ADR-038 真机复核抓到的）：它作为 flex 项时
          `min-width: auto` = 内容最小宽度（选项 `whitespace-nowrap` ⇒ 极宽），
          而 **min-width 会压过 max-width** —— 于是 `max-w-full` 形同虚设，
          整条筛选栏把 390px 的文档顶宽 22px（`scrollWidth 412 > innerWidth 390`）。
          加上 `min-w-0` 之后轨道才真正能在 100% 内横向滚动。 */}
      <div
        role="group"
        aria-label={ariaLabel}
        className="inline-flex min-w-0 max-w-full items-center overflow-x-auto rounded-[9px] bg-black/[0.055] p-[3px]"
      >
        {options.map((option) => {
          const active = option.value === value
          return (
            <button
              key={option.value}
              type="button"
              aria-pressed={active}
              className={cn(
                'rounded-[6.5px] px-2.5 py-[3px] text-[12.5px] leading-[1.5] whitespace-nowrap transition-all duration-150 ease-out',
                active
                  ? 'bg-surface font-medium text-ink shadow-[0_1px_2px_rgb(0_0_0/0.10),0_0.5px_1px_rgb(0_0_0/0.06)]'
                  : 'text-ink/55 hover:text-ink/80',
              )}
              onClick={() => onChange(option.value)}
            >
              {option.label}
            </button>
          )
        })}
      </div>
      {children}
    </div>
  )
}

export default SegmentedControl
