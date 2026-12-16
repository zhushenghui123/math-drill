/**
 * CoachTurnUsagePanel —— 消息脚部的「本轮用量」面板。
 *
 * ## 与顶部统计浮层是**两个不同的东西**
 *
 * |            | 本面板（本轮） | 统计浮层（全会话） |
 * |------------|----------------|--------------------|
 * | 数据源     | **一轮**全部步的聚合 | 全会话累计 |
 * | 模型行     | **有** | **无** |
 *
 * 两者差几个数量级是正常的：一轮是一次提问的成本，一个是整个会话的成本。
 *
 * ## ⚠️ 口径：只挂在**轮的末步**（`turnEnd`），数据是整轮聚合
 *
 * 第一版挂在每条 assistant 消息下面、各显示自己那一步 —— 一次 4 步工具调用
 * 会出 4 个「本轮用量」，每个只含 1/4 的成本，而最后那个看起来像整轮。
 * 现在由 `CoachMessageList` 用 `aggregateTurnSteps` 算好，只在末步传进来。
 *
 * ## 展开态是组件本地 `useState`
 *
 * 与 `CoachToolCard` **故意不同**：那个必须存 store（它的 key 会从
 * `draft:N` 换成 `m:<id>`，本地 state 会被重置）；本面板**根本不会挂载在
 * draft 上**（`turnEnd` 只在流结束 + 消息落库之后才为真），key 全程不变。
 * 存 store 反而是跨会话永久泄漏（每条消息一个键，只增不减）。
 */

import { useState } from 'react'
import { ChevronDown, ChevronRight } from 'lucide-react'
import type { MessageTiming, MessageUsage } from '../../coach/types'
import { formatExact, formatShortDuration } from '../../coach/format'
import { billedInputTokens, formatHitRate, totalTokens } from '../../coach/usage'

/** 1 位精度的缓存率（完整算法在 `cachePercent.ts`，DSH 移植）。 */
function formatHit(cacheRead: number, billed: number): string {
  return formatHitRate(cacheRead, billed, 1)
}

function duration(ms: number | undefined): string {
  if (typeof ms !== 'number' || !Number.isFinite(ms) || ms < 0) return '—'
  return ms < 1000 ? `${Math.round(ms)}毫秒` : `${(ms / 1000).toFixed(1)}秒`
}

function Row({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <div className="flex items-baseline justify-between gap-3 py-[3px] text-[12px]">
      <span className="text-ink/45">{label}</span>
      <span className="tabular-nums text-right font-medium text-ink/80">{children}</span>
    </div>
  )
}

export interface CoachTurnUsagePanelProps {
  usage: MessageUsage
  timing?: MessageTiming
  /** 这一轮几步。`undefined` = 没提供（单步场景），不渲染步数。 */
  steps?: number
  /** 只用于测试稳定定位。 */
  msgId?: string
}

export function CoachTurnUsagePanel({
  usage,
  timing,
  steps,
  msgId,
}: CoachTurnUsagePanelProps): React.JSX.Element {
  const [expanded, setExpanded] = useState(false)

  const total = totalTokens(usage)
  const billed = billedInputTokens(usage)
  const Icon = expanded ? ChevronDown : ChevronRight

  return (
    <div className="mt-2" data-msg-id={msgId}>
      <button
        type="button"
        className="flex items-center gap-1 rounded-[7px] px-1.5 py-0.5 text-[11.5px] text-ink/40 transition-colors duration-150 hover:bg-black/[0.04] hover:text-ink/60"
        onClick={() => {
          setExpanded((v) => !v)
        }}
        aria-expanded={expanded}
        title="本轮用量"
      >
        <Icon size={12} strokeWidth={1.75} aria-hidden />
        <span className="tabular-nums">
          {`${formatExact(total)} tok · 缓存命中 ${
            billed > 0 ? formatHit(usage.cache_read, billed) : '—'
          }`}
        </span>
      </button>

      {expanded && (
        <div className="mt-1.5 rounded-[10px] bg-black/[0.028] px-3 py-2 ring-1 ring-black/[0.05]">
          <Row label="本轮用量">
            {formatExact(total)} tok
            {typeof steps === 'number' && steps > 1 && (
              <span className="ml-1 font-normal text-ink/40">（共 {steps} 步）</span>
            )}
          </Row>
          {usage.model !== null && <Row label="提供方 / 模型">{usage.model}</Row>}
          <Row label="缓存命中">{billed > 0 ? formatHit(usage.cache_read, billed) : '—'}</Row>

          <div className="my-1.5 h-px bg-black/[0.06]" />

          <Row label="未缓存输入">{formatExact(usage.uncached_input)} tok</Row>
          <Row label="缓存读取">{formatExact(usage.cache_read)} tok</Row>
          {usage.cache_write > 0 && <Row label="缓存写入">{formatExact(usage.cache_write)} tok</Row>}
          <Row label="输出">
            {formatExact(usage.output)} tok
            {/* ⚠️ reasoning ⊆ output：「（其中推理 N）」**不加行、不相加**；N=0 不显示。 */}
            {usage.reasoning !== null && usage.reasoning > 0 && (
              <span className="ml-1 font-normal text-ink/40">
                （其中推理 {formatExact(usage.reasoning)}）
              </span>
            )}
          </Row>

          {timing !== undefined && (
            <>
              <div className="my-1.5 h-px bg-black/[0.06]" />
              {/* 「首 token」= 这一轮**第一次**出字的时间；
                  「总用时」= 模型各步之和 + 工具执行时间之和（用户真正等过的墙钟）。 */}
              <Row label="首 token">{duration(timing.ttft_ms)}</Row>
              <Row label="总用时">
                {formatShortDuration((timing.llm_ms ?? 0) + (timing.tool_ms ?? 0))}
              </Row>
            </>
          )}
        </div>
      )}
    </div>
  )
}
