/**
 * cn.ts —— 类名合并的唯一入口（`clsx` 管条件，`tailwind-merge` 管冲突覆盖）。
 *
 * 为什么单独一个文件：Stage 1 的 `App.tsx` 里手写了一份 `cn`，而 Stage 2 起有十几个组件要用它。
 * 复制粘贴的下一步就是"两个 `cn` 行为不一样"（其中一份忘了 `twMerge`）——那种 bug 只在
 * 某个条件组合下出现，评审看不出来。**只有这里一份**。
 */

import { clsx, type ClassValue } from 'clsx'
import { twMerge } from 'tailwind-merge'

/** 合并类名：`cn('px-2', cond && 'px-4')` ⇒ `'px-4'`（后者赢）。 */
export function cn(...inputs: ClassValue[]): string {
  return twMerge(clsx(inputs))
}

export default cn
