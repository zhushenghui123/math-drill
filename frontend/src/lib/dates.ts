/**
 * dates.ts —— 日期字符串原语（`YYYY-MM-DD`，**本地时区**，与旧控制台同口径）。
 *
 * ⚠️ 三条不能改的行为，全部来自 `web/js/app.js` 的既有实现（Stage 4 切流后两个前端
 * 会读写**同一份** blob：`daily.date` / `cards.due` / `checkins` 的键必须逐字可比）：
 *   ① **不用 `toISOString()`**。那是 UTC —— 东八区晚上 8 点之后会算成"明天"，
 *      于是 20:00 之后做的题记进次日的打卡。旧实现用 `getFullYear/getMonth/getDate`。
 *   ② `addDaysStr` 走 `new Date(y, m-1, d)` + `setDate(+n)`，**不是** `±86400000`：
 *      夏令时切换日加一天可能不是 86400 秒（虽然国内没有 DST，但这条对"以后会不会换时区"是保险）。
 *   ③ 日期字符串可直接按字典序比较（`'2026-12-09' < '2026-12-14'`）—— 补零是这条的前提。
 */

/** 两位补零（`7` → `'07'`）。 */
export function pad2(n: number): string {
  return (n < 10 ? '0' : '') + String(n)
}

export interface IsoParts {
  y: number
  m: number
  d: number
}

/** 解析 `YYYY-MM-DD`；形状不对返回 `null`（**不抛** —— 脏数据不该打穿渲染）。 */
export function parseIso(iso: string | null | undefined): IsoParts | null {
  if (typeof iso !== 'string') return null
  const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(iso.trim())
  if (!m) return null
  const y = Number(m[1])
  const mo = Number(m[2])
  const d = Number(m[3])
  if (!Number.isFinite(y) || mo < 1 || mo > 12 || d < 1 || d > 31) return null
  return { y, m: mo, d }
}

/** 今天（本地时区）的 `YYYY-MM-DD`。 */
export function todayStr(now: Date = new Date()): string {
  return `${now.getFullYear()}-${pad2(now.getMonth() + 1)}-${pad2(now.getDate())}`
}

/** `base` 加减 `n` 天（跨月/跨年交给 `Date`）。形状不对时原样返回。 */
export function addDaysStr(base: string, n: number): string {
  const p = parseIso(base)
  if (!p) return base
  const dt = new Date(p.y, p.m - 1, p.d)
  dt.setDate(dt.getDate() + n)
  return todayStr(dt)
}

const WEEKDAYS = ['周日', '周一', '周二', '周三', '周四', '周五', '周六'] as const

/** `2026-12-14` → `2026 年 12 月 14 日 · 周一`（排头那一行）。 */
export function formatCnDate(iso: string): string {
  const p = parseIso(iso)
  if (!p) return iso
  const w = WEEKDAYS[new Date(p.y, p.m - 1, p.d).getDay()] ?? ''
  return `${p.y} 年 ${p.m} 月 ${p.d} 日 · ${w}`
}

/**
 * `target` 距 `from` 还有多少天（负数 = 已过）。
 *
 * 用 `Date.UTC` 求差：差值只关心"两个日历日之间隔了几天"，
 * 用本地时间戳相减会在夏令时切换日差一小时、再被 `ceil` 放大成 1 天。
 */
export function daysUntil(targetIso: string, fromIso: string = todayStr()): number | null {
  const a = parseIso(targetIso)
  const b = parseIso(fromIso)
  if (!a || !b) return null
  const t = Date.UTC(a.y, a.m - 1, a.d)
  const f = Date.UTC(b.y, b.m - 1, b.d)
  return Math.round((t - f) / 86_400_000)
}
