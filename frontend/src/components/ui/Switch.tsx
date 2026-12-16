/**
 * Switch.tsx —— macOS 拨动开关原语（Stage 3，ADR-037）。
 *
 * 来自 `@base-ui/react/switch`：`role="switch"` + `aria-checked`、Space/Enter 切换、
 * 表单隐藏 input。**本文件只管外观**。
 *
 * 几何照 macOS Sequoia：轨道 38×22、圆形滑块 18（带极轻投影）、
 * 开启态是系统绿 `#34C759`（设置里的"开关"用绿，**动作按钮**才用蓝 —— 这是系统级的分工），
 * 关闭态是 `rgba(0,0,0,0.10)`。滑块移动用 `translate-x` + 150ms，不弹跳。
 */

import { Switch as BaseSwitch } from '@base-ui/react/switch'
import { cn } from '../../lib/cn'

export interface SwitchProps {
  checked: boolean
  onCheckedChange: (checked: boolean) => void
  /** 无障碍名字（行里已有可见 label 时仍建议传，便于读屏定位）。 */
  ariaLabel?: string
  disabled?: boolean
  className?: string
}

export function Switch({ checked, onCheckedChange, ariaLabel, disabled = false, className }: SwitchProps) {
  return (
    <BaseSwitch.Root
      checked={checked}
      onCheckedChange={(next) => onCheckedChange(next)}
      disabled={disabled}
      aria-label={ariaLabel}
      className={cn(
        'relative inline-flex h-[22px] w-[38px] shrink-0 cursor-pointer items-center rounded-full p-[2px]',
        'transition-colors duration-150 ease-out',
        checked ? 'bg-[#34C759]' : 'bg-black/[0.10]',
        'disabled:pointer-events-none disabled:opacity-40',
        className,
      )}
    >
      <BaseSwitch.Thumb
        className={cn(
          'block size-[18px] rounded-full bg-white shadow-[0_1px_2px_rgb(0_0_0/0.22),0_0.5px_1px_rgb(0_0_0/0.12)]',
          'transition-transform duration-150 ease-out',
          // 轨道 38 - 2×2 padding - 18 滑块 = 16px 行程
          checked ? 'translate-x-[16px]' : 'translate-x-0',
        )}
      />
    </BaseSwitch.Root>
  )
}

export default Switch
