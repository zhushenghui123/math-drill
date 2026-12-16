/**
 * format.ts —— 教练侧的数字/时长格式化（纯函数，可单测）。
 *
 * 这些函数原本散在 `Agent project` 的 `StatsPills.tsx` / `TurnUsagePanel.tsx` 里
 * （两个组件各一份）。迁入研数控制台后抽出来一处：**统计浮层与「本轮用量」面板
 * 必须给出同一个数字的同一个写法**，两份实现一定会漂（第一处改动时没人记得第二处）。
 *
 * 纪律（都是被真实误会过才写下来的）：
 *   · 缺失值一律 `—`，**不显示 0**（「0 tok」/「NaN%」都是编造）。
 *   · token 是**十进制**量：`1000` → `1K`，不是 1024。
 *   · 时长**不折算成小时**（与 DSH 一致：`1437分29秒`，不是 `23小时57分`）——
 *     跨会话比较时"这次比上次多花了 300 分"比"5 小时"直观。
 */

/** 千分位。`8782145` → `8,782,145`。 */
export function formatExact(n: number | null | undefined): string {
  if (typeof n !== 'number' || !Number.isFinite(n)) return '—'
  return n.toLocaleString('en-US')
}

/** 紧凑格式。`1610261292` → `1.6B`，`1610261` → `1.6M`。 */
export function formatCompact(n: number | null | undefined): string {
  if (typeof n !== 'number' || !Number.isFinite(n)) return '—'
  if (n < 1000) return String(n)
  if (n < 1_000_000) return `${Math.round(n / 1000)}K`
  if (n < 1_000_000_000) {
    const m = n / 1_000_000
    return m < 10 ? `${m.toFixed(1).replace(/\.0$/, '')}M` : `${Math.round(m)}M`
  }
  return `${(n / 1_000_000_000).toFixed(1).replace(/\.0$/, '')}B`
}

/** 毫秒 → `1437分29秒` / `42秒`（**不折算小时**）。 */
export function formatDuration(ms: number | null | undefined): string {
  if (typeof ms !== 'number' || !Number.isFinite(ms) || ms < 0) return '—'
  const totalSec = Math.round(ms / 1000)
  if (totalSec < 60) return `${totalSec}秒`
  const totalMin = Math.floor(totalSec / 60)
  const sec = totalSec % 60
  return `${totalMin}分${sec}秒`
}

/** 毫秒 → `6.5秒` / `850毫秒`。 */
export function formatShortDuration(ms: number | null | undefined): string {
  if (typeof ms !== 'number' || !Number.isFinite(ms) || ms < 0) return '—'
  if (ms < 1000) return `${Math.round(ms)}毫秒`
  const s = ms / 1000
  return s < 10 ? `${s.toFixed(1)}秒` : `${Math.round(s)}秒`
}
