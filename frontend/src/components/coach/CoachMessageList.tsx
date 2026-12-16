/**
 * CoachMessageList —— 消息时间线（自动吸底 + 每轮用量聚合）。
 *
 * ## 自动滚到底的条件
 *
 * 只在**用户本来就在底部**时才自动滚。用户往上翻历史、流式还在推进，
 * 把他拽回底部是最让人恼火的行为之一。容差 48px：太小会把"差一行"误判成
 * "用户滚上去了"（于是流式时不再跟着走），太大则用户明明在看上面还是被拽。
 *
 * ## 为什么在这里算「本轮用量」的聚合
 *
 * 面板挂在轮的**末步**上，而"这一轮有哪几步"只有拿到整条时间线才知道。
 * `CoachAssistantTurn` 只收到自己那一项，算不出来。
 * 聚合结果必须是**稳定引用**（`CoachAssistantTurn` 套了 `memo`），
 * 所以用 `useMemo` 缓存整张表，依赖只有 `items`。
 */

import { useEffect, useMemo, useRef } from 'react'
import type { TimelineItem } from '../../coach/projection'
import { aggregateTurnSteps, collectTurnSteps, type TurnAggregate } from '../../coach/turnUsage'
import {
  CoachAssistantTurn,
  CoachAttemptRow,
  CoachUserTurn,
} from './CoachAssistantTurn'

const BOTTOM_TOLERANCE = 48

export interface CoachMessageListProps {
  items: readonly TimelineItem[]
  /** 是否有活跃 Run（决定是否可能自动滚动）。 */
  live: boolean
  toolExpanded: Readonly<Record<string, boolean>>
  /** 流式期的审批结论（`history.approvalOutcomes`，按 tool_call_id 索引）。 */
  approvalOutcomes: Readonly<Record<string, string>>
  onToggleTool: (id: string) => void
}

export function CoachMessageList({
  items,
  live,
  toolExpanded,
  approvalOutcomes,
  onToggleTool,
}: CoachMessageListProps): React.JSX.Element {
  const scrollRef = useRef<HTMLDivElement>(null)
  const stickToBottom = useRef(true)
  /** 上一次看到的 item 数。用户在底部时，新 item 出现就恢复吸底。 */
  const lastCount = useRef(items.length)

  // 监听用户滚动，更新"是否贴底"
  useEffect(() => {
    const el = scrollRef.current
    if (el === null) return
    const onScroll = (): void => {
      const distance = el.scrollHeight - el.scrollTop - el.clientHeight
      stickToBottom.current = distance < BOTTOM_TOLERANCE
    }
    el.addEventListener('scroll', onScroll, { passive: true })
    return () => {
      el.removeEventListener('scroll', onScroll)
    }
  }, [])

  // 新消息出现（用户刚发了一句）⇒ 恢复吸底：那一刻用户的期望一定是"带我去看"
  useEffect(() => {
    if (items.length > lastCount.current) stickToBottom.current = true
    lastCount.current = items.length
  }, [items.length])

  // 内容变化 → 只在贴底时滚
  useEffect(() => {
    const el = scrollRef.current
    if (el === null) return
    if (!stickToBottom.current) return
    el.scrollTop = el.scrollHeight
  }, [items, live])

  const turnAggregates = useMemo(() => {
    const map = new Map<string, TurnAggregate>()
    for (let i = 0; i < items.length; i += 1) {
      const item = items[i]
      if (item === undefined || item.kind !== 'assistant' || !item.turnEnd) continue
      const agg = aggregateTurnSteps(collectTurnSteps(items, i))
      if (agg.stepsWithUsage > 0) map.set(item.key, agg)
    }
    return map
  }, [items])

  return (
    <div className="min-h-0 flex-1 overflow-y-auto px-4 py-4" ref={scrollRef} data-testid="coach-messages">
      <div className="mx-auto flex w-full max-w-[72ch] flex-col gap-4">
        {items.map((item) => {
          switch (item.kind) {
            case 'user': {
              const content = item.msg.payload.content
              return <CoachUserTurn key={item.key} text={typeof content === 'string' ? content : ''} />
            }
            case 'assistant':
              return (
                <CoachAssistantTurn
                  key={item.key}
                  item={item}
                  turnAggregate={turnAggregates.get(item.key)}
                  toolExpanded={toolExpanded}
                  approvalOutcomes={approvalOutcomes}
                  onToggleTool={onToggleTool}
                />
              )
            case 'attempt':
              return (
                <CoachAttemptRow
                  key={item.key}
                  ok={item.attempt.ok}
                  category={item.attempt.category}
                  detail={item.attempt.detail}
                  interrupted={item.attempt.interrupted}
                />
              )
            default:
              return null
          }
        })}
      </div>
    </div>
  )
}
