/**
 * CoachStatsPopover —— 教练的「订阅标识 + 会话统计 + Token 用量 + 上下文占用」。
 *
 * ## 形态：**一个触发器 + 一个浮层**（不是四个并排 pill）
 *
 * `Agent project` 里是四颗 pill 各自弹一个 `StatDialog`（DSH 的布局）。在研数
 * 的顶部工具栏里横向空间很紧（左边还有会话标题、侧栏开关），所以这里收成
 * 一颗摘要胶囊：点开后在**一个**磨砂浮层里分节看完四块。
 *
 * ## 纪律：数字缺失时**不渲染那一块**，不显示 0
 *
 * 「0 tok」「0 tok/s」「NaN%」都是编造。`meta.context_window == null`（上游没报）
 * 时上下文占用整块不渲染 —— 画一个假百分比比不画坏得多。
 *
 * ## ⚠️ `z-50` 必须写在 `Popover.Positioner` 上
 *
 * `SyncPopover.tsx` 踩过：base-ui 的 Positioner 用 `transform` 定位，而 transform
 * 会创建层叠上下文 —— z-index 只写在 Popup 上会被关在那个上下文里，
 * 于是被侧栏的 `z-30` 盖住一半。
 */

import { useMemo } from 'react'
import { Popover } from '@base-ui/react/popover'
import { cn } from '../../lib/cn'
import {
  averageTtft,
  formatCacheHitFromTokens,
  formatCacheHitPreciseFromTokens,
  sessionTotalTokens,
  tokensPerSecond,
  type SessionStats,
} from '../../coach/stats'
import {
  estimateMessageTokens,
  estimateSystemTokens,
  estimateToolsTokens,
  segmentWidths,
} from '../../coach/context'
import { formatCompact, formatDuration, formatExact, formatShortDuration } from '../../coach/format'
import type { MetaResponse } from '../../coach/transport'
import type { StoreState } from '../../coach/store'

function Row({ label, value, muted = false }: { label: string; value: React.ReactNode; muted?: boolean }) {
  return (
    <div className="flex items-baseline justify-between gap-3 py-[3px] text-[12px]">
      <span className={muted ? 'text-ink/35' : 'text-ink/45'}>{label}</span>
      <span className="tabular-nums text-right font-medium text-ink/80">{value}</span>
    </div>
  )
}

function Section({ title, children }: { title: string; children: React.ReactNode }) {
  return (
    <section className="mt-3 first:mt-0">
      <h3 className="m-0 mb-1 text-[11.5px] font-medium tracking-[0.02em] text-ink/35">{title}</h3>
      {children}
    </section>
  )
}

/** SSE 连接状态 → 人话（状态点用）。 */
export function sseLabel(s: StoreState['sseState']): string {
  switch (s) {
    case 'streaming':
      return '接收中'
    case 'connecting':
      return '连接中'
    case 'reconnecting':
      return '重连中'
    case 'error':
      return '已断开'
    default:
      return '空闲'
  }
}

export interface CoachStatsPopoverProps {
  stats: SessionStats
  meta: MetaResponse | null
  contextUsedTokens: number | null
  conversationChars: number
  sseState: StoreState['sseState']
  /** 为 true 时只画 SSE 状态点（窄屏工具栏空间不够）。 */
  compact?: boolean
}

export function CoachStatsPopover({
  stats,
  meta,
  contextUsedTokens,
  conversationChars: convChars,
  sseState,
  compact = false,
}: CoachStatsPopoverProps): React.JSX.Element | null {
  const tps = tokensPerSecond(stats.timing)
  const ttft = averageTtft(stats.timing)

  const contextPercent = useMemo(() => {
    if (meta?.context_window == null || contextUsedTokens === null) return null
    // ⚠️ 必须 clamp 到 100 —— 超窗时（上游允许 prompt 略超或估算偏差）
    //    不 clamp 会让进度条撑出容器，甚至算出 120% 这种数字。
    return Math.min(100, (contextUsedTokens / meta.context_window) * 100)
  }, [meta, contextUsedTokens])

  const breakdown = useMemo(
    () => ({
      system: estimateSystemTokens(meta?.system_prompt_chars ?? 0),
      tools: estimateToolsTokens(meta?.tool_schema_chars ?? 0),
      messages: estimateMessageTokens(convChars),
    }),
    [meta?.system_prompt_chars, meta?.tool_schema_chars, convChars],
  )

  const segments = useMemo(
    () => (contextPercent === null ? [] : segmentWidths(breakdown, contextPercent)),
    [breakdown, contextPercent],
  )

  const usageSummary = useMemo(() => {
    if (stats.usage.steps_with_usage === 0) return null
    const total = sessionTotalTokens(stats.usage)
    const billed = stats.usage.uncached_input + stats.usage.cache_read + stats.usage.cache_write
    if (billed <= 0) return `${formatCompact(total)} tok`
    return `${formatCompact(total)} tok · 命中 ${formatCacheHitFromTokens(stats.usage.cache_read, billed)}`
  }, [stats.usage])

  const summaryParts = useMemo(() => {
    const parts: string[] = []
    if (stats.turns > 0) parts.push(`${String(stats.turns)} 轮`)
    if (usageSummary !== null) parts.push(usageSummary)
    if (contextPercent !== null) parts.push(`${String(Math.round(contextPercent))}%`)
    return parts
  }, [stats.turns, usageSummary, contextPercent])

  // 一点数据都没有 ⇒ 整块不渲染（不是画一排 0）
  const nothing =
    meta?.model === undefined && summaryParts.length === 0 && stats.steps === 0 && sseState === 'idle'
  if (nothing) return null

  const sseText = sseLabel(sseState)
  const sseDot =
    sseState === 'streaming'
      ? 'bg-ok'
      : sseState === 'reconnecting' || sseState === 'connecting'
        ? 'bg-[#FF9500]'
        : sseState === 'error'
          ? 'bg-bad'
          : 'bg-ink/25'

  return (
    <Popover.Root>
      <Popover.Trigger
        className={cn(
          'flex items-center gap-1.5 rounded-full px-2 py-1 text-[11.5px] text-ink/55',
          'transition-colors duration-150 hover:bg-black/[0.05] hover:text-ink/75',
        )}
        aria-label={`教练状态：${sseText}${summaryParts.length > 0 ? `，${summaryParts.join('，')}` : ''}`}
        data-testid="coach-stats-trigger"
      >
        <span className={cn('size-[6px] shrink-0 rounded-full', sseDot)} aria-hidden />
        {compact ? null : (
          <span className="tabular-nums">{summaryParts.length > 0 ? summaryParts.join(' · ') : sseText}</span>
        )}
      </Popover.Trigger>
      <Popover.Portal>
        {/* ⚠️ z-50 在 Positioner 上（见文件头） */}
        <Popover.Positioner side="bottom" align="end" sideOffset={8} className="z-50">
          <Popover.Popup
            className={cn(
              'popup-surface origin-[var(--transform-origin,center)] w-[268px]',
              'transition-[opacity,transform] duration-150 ease-out',
              'data-[starting-style]:scale-95 data-[starting-style]:opacity-0',
              'data-[ending-style]:scale-95 data-[ending-style]:opacity-0',
            )}
          >
            <Popover.Title className="m-0 text-[13px] font-semibold tracking-[-0.01em]">
              教练状态
            </Popover.Title>

            <Section title="连接">
              <Row label="事件流" value={sseText} />
              {meta?.model !== undefined && <Row label="模型" value={meta.model} />}
              {meta?.context_window != null && (
                <Row label="上下文窗口" value={formatCompact(meta.context_window)} />
              )}
            </Section>

            <Section title="会话统计">
              <Row label="轮数" value={String(stats.turns)} />
              <Row label="步数" value={String(stats.steps)} />
              {/* ⚠️ 只渲染**真的有数据**的项：老会话没有 timing，显示 0秒 是编造 */}
              {stats.timing.llm_ms > 0 && <Row label="模型用时" value={formatDuration(stats.timing.llm_ms)} />}
              {stats.timing.tool_ms > 0 && (
                <Row label="工具调用用时" value={formatDuration(stats.timing.tool_ms)} />
              )}
              {ttft !== null && <Row label="首 token 平均" value={formatShortDuration(ttft)} />}
              <Row label="输出速度" value={tps === null ? '—' : `${String(Math.round(tps))} tok/s`} />
            </Section>

            {stats.usage.steps_with_usage > 0 && (
              <Section title="Token 用量">
                <Row label="合计" value={`${formatExact(sessionTotalTokens(stats.usage))} tok`} />
                <Row
                  label="缓存命中"
                  value={formatCacheHitPreciseFromTokens(
                    stats.usage.cache_read,
                    stats.usage.uncached_input + stats.usage.cache_read + stats.usage.cache_write,
                  )}
                />
                <Row label="未缓存输入" value={`${formatExact(stats.usage.uncached_input)} tok`} />
                <Row label="缓存读取" value={`${formatExact(stats.usage.cache_read)} tok`} />
                {stats.usage.cache_write > 0 && (
                  <Row label="缓存写入" value={`${formatExact(stats.usage.cache_write)} tok`} />
                )}
                <Row
                  label="输出"
                  value={
                    <>
                      {formatExact(stats.usage.output)} tok
                      {stats.usage.reasoning !== null && stats.usage.reasoning > 0 && (
                        <span className="ml-1 font-normal text-ink/40">
                          （其中推理 {formatExact(stats.usage.reasoning)}）
                        </span>
                      )}
                    </>
                  }
                />
              </Section>
            )}

            {/* ⚠️ `context_window == null` ⇒ 整块不渲染（绝不画假百分比） */}
            {contextPercent !== null && contextUsedTokens !== null && (
              <Section title="上下文占用">
                <Row
                  label="已用"
                  value={`${formatCompact(contextUsedTokens)} / ${formatCompact(meta?.context_window)}`}
                />
                <div className="mt-1.5 flex h-[6px] w-full overflow-hidden rounded-full bg-black/[0.06]" role="img" aria-label="上下文构成">
                  {segments.map((s) => (
                    <span
                      key={s.key}
                      className={cn(
                        'block h-full',
                        s.key === 'system'
                          ? 'bg-accent/60'
                          : s.key === 'tools'
                            ? 'bg-accent/40'
                            : 'bg-accent/25',
                      )}
                      style={{ width: `${String(s.width)}%` }}
                    />
                  ))}
                </div>
                <div className="mt-1.5">
                  <Row label="系统提示词" value={`~${formatCompact(breakdown.system)}`} muted />
                  <Row label="工具定义" value={`~${formatCompact(breakdown.tools)}`} muted />
                  <Row label="对话消息" value={`~${formatCompact(breakdown.messages)}`} muted />
                </div>
              </Section>
            )}
          </Popover.Popup>
        </Popover.Positioner>
      </Popover.Portal>
    </Popover.Root>
  )
}

export interface CoachContextMeterProps {
  contextUsedTokens: number | null
  contextWindow: number | null | undefined
}

/**
 * 顶栏的上下文占用小条。
 *
 * ⚠️ `contextWindow == null`（上游没报）⇒ **整块不渲染**。画一个假百分比
 *    比不画坏得多：用户会以为自己快撑爆窗口了。
 */
export function CoachContextMeter({
  contextUsedTokens,
  contextWindow,
}: CoachContextMeterProps): React.JSX.Element | null {
  if (contextWindow == null || contextUsedTokens === null) return null
  const percent = Math.min(100, (contextUsedTokens / contextWindow) * 100)
  return (
    <span className="hidden items-center gap-1.5 sm:flex" data-testid="coach-context-meter">
      <span className="h-[5px] w-16 overflow-hidden rounded-full bg-black/[0.07]">
        <span className="block h-full rounded-full bg-accent/60" style={{ width: `${String(percent)}%` }} />
      </span>
      <span className="tabular-nums text-[11.5px] text-ink/45">{Math.round(percent)}%</span>
    </span>
  )
}
