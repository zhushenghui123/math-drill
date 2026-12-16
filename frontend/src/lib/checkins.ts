/**
 * checkins.ts —— 打卡判定与连续天数（`web/js/app.js::checkinOK / calcStreak` 的移植）。
 *
 * ⚠️ 口径必须与旧控制台一致：连续天数要在**两个前端之间**看起来是同一个数。
 * 旧实现（逐字）：
 * ```js
 * function checkinOK(date) { var c = state.checkins[date]; return !!c && (c.tasksDone || (c.minutes || 0) >= 30); }
 * function calcStreak() {
 *   var t = todayStr(), s = 0;
 *   if (!checkinOK(t)) t = addDaysStr(t, -1);   // 今天还没打卡不算断签
 *   while (checkinOK(t)) { s++; t = addDaysStr(t, -1); if (s > 9999) break; }
 *   return s;
 * }
 * ```
 * 注意那个 `if`：**今天没打卡不算断**（否则每天早上打开页面都会看到"连续 0 天"）。
 */

import { addDaysStr, todayStr } from './dates'

/** `blob.checkins` 里一天的形状。`minutes` 由专注计时器累加（Stage 2 不写它）。 */
export interface CheckinEntry {
  minutes?: number
  tasksDone?: boolean
  updated_at?: number
  [key: string]: unknown
}

/** `blob.checkins`：日期 → 当天记录。 */
export type CheckinMap = Record<string, CheckinEntry>

/** 这一天算不算打了卡（完成任务 **或** 专注满 30 分钟）。 */
export function checkinOk(checkins: CheckinMap | null | undefined, date: string): boolean {
  const entry = checkins?.[date]
  if (!entry || typeof entry !== 'object') return false
  if (entry.tasksDone) return true
  return typeof entry.minutes === 'number' && entry.minutes >= 30
}

/** 连续打卡天数（今天没打卡时从昨天往前数）。 */
export function calcStreak(checkins: CheckinMap | null | undefined, today: string = todayStr()): number {
  let cursor = today
  let streak = 0
  if (!checkinOk(checkins, cursor)) cursor = addDaysStr(cursor, -1)
  while (checkinOk(checkins, cursor)) {
    streak += 1
    cursor = addDaysStr(cursor, -1)
    if (streak > 9999) break // 与旧实现同一条上限，防脏数据把页面挂死
  }
  return streak
}
