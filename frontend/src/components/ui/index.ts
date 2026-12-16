/**
 * components/ui/index.ts —— macOS 原语桶（ADR-036）。
 *
 * 六个：Button / Surface / SegmentedControl / Badge（Stage 2.5）+
 * Select / Switch（Stage 3，都基于 `@base-ui/react`，页面里**不许手搓**无障碍交互控件）。
 * 页面全部复用这几个 —— 抽原语的唯一目的就是让"新页面长得像同一个应用"成为默认结果。
 */

export { Button, buttonClasses, type ButtonProps, type ButtonSize, type ButtonVariant } from './Button'
export { Surface, type SurfaceProps, type SurfaceVariant } from './Surface'
export { SegmentedControl, type SegmentedControlProps, type SegmentedOption } from './SegmentedControl'
export { Badge, type BadgeProps, type BadgeTone } from './Badge'
export { Select, type SelectOption, type SelectProps } from './Select'
export { Switch, type SwitchProps } from './Switch'
