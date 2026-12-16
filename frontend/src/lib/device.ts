/**
 * device.ts —— 提交判定时自报的设备档（`web/js/api.js::device()` 同口径）。
 *
 * 服务端把 `device` 原样记进 `attempts.device`（只作统计，不参与判定）。
 * 口径与旧实现一致：**按视口宽度**分档，不看 UA（UA 会被伪装、也会被浏览器裁剪）。
 */

import type { Device } from '../api/types'

/** 视口宽 → 设备档（`< 640` 手机 / `< 1024` 平板 / 其余桌面）。 */
export function deviceOf(width?: number): Device {
  const w = width ?? (typeof window === 'undefined' ? 1280 : window.innerWidth)
  if (w < 640) return 'phone'
  if (w < 1024) return 'tablet'
  return 'desktop'
}
