/**
 * CoachAssistantTurn —— 一轮 assistant 的渲染（含用户消息、失败痕迹的行分派）。
 *
 * ## 硬约束：组件内部**不许有本地 UI 状态**
 *
 * draft 的 key 是 `draft:<turn>`，落库后是 `m:<id>`。这个 key 切换无法避免，
 * React 会重挂整棵子树。所以任何用户可见的交互状态（工具行展开）如果活在
 * 这里的 `useState`，就会在"流式完成那一瞬间"被重置 —— 用户展开了工具行，
 * 答案一落库就自己合上了。展开态必须存在 store（`history.toolExpanded`），
 * 按 toolId 索引，从上层以 props 传下来。
 *
 * 这个组件因此是**纯的**：props 进、DOM 出、零本地状态。
 */

import { memo } from 'react'
import type { TimelineItem } from '../../coach/projection'
import type { TurnAggregate } from '../../coach/turnUsage'
import { CoachMarkdown, SettledCoachMarkdown } from './CoachMarkdown'
import { CoachToolCard } from './CoachToolCard'
import { CoachTurnUsagePanel } from './CoachTurnUsagePanel'

type AssistantItem = Extract<TimelineItem, { kind: 'assistant' }>

export interface CoachAssistantTurnProps {
  item: AssistantItem
  /** 这一轮全部步的聚合用量（由 `CoachMessageList` 算好）。 */
  turnAggregate?: TurnAggregate
  /** 工具行展开态（`store.history.toolExpanded`）。 */
  toolExpanded: Readonly<Record<string, boolean>>
  /**
   * 流式期的审批结论（`store.history.approvalOutcomes[callId]`）。
   *
   * ⚠️ 审批结论有**两个来源**，落库前后各一个：
   *   · 落库后：`b.result.approval`（tool 消息的 `meta.approval`）—— 刷新页面也在；
   *   · 流式期：`approvalOutcomes[callId]`（来自 `approval_resolved` 事件）——
   *     此刻 `tool_finished` 到了但 `message_committed` 还没到，`result.approval`
   *     是空的；没有这一路的话「已拒绝」要等落库才出现（用户点完拒绝什么都看不见，
   *     还以为没点上，于是再点一次 → 404/409）。
   * 两者是同一个后端字段（`run.approval`）的两条投影路径，值必然一致。
   */
  approvalOutcomes: Readonly<Record<string, string>>
  /** 工具行折叠（`store.toggleTool`）。 */
  onToggleTool: (id: string) => void
}

function CoachAssistantTurnImpl({
  item,
  turnAggregate,
  toolExpanded,
  approvalOutcomes,
  onToggleTool,
}: CoachAssistantTurnProps): React.JSX.Element {
  const streaming = item.status === 'streaming'
  const reasoning = item.reasoning
  const hasReasoning = reasoning !== undefined && reasoning !== ''
  /**
   * 正文是否**真的**开始了。
   *
   * ⚠️ 两个判定细节都不能省：
   *   · `trim() !== ''` —— 思考结束后首个 content 帧常常是纯空白（`"\n"`）。
   *     用 `!== ''` 会判成"正文已开始"，于是「正在思考」消失、用户只看到空白 + 光标。
   *   · `blocks.length === 0` 一起看 —— 模型可以思考完直接发 tool_calls 而**不输出
   *     任何 content**，那时工具卡片已经在转圈了，下面不该还挂着「正在思考」。
   */
  const hasText = item.blocks.some((b) => b.type === 'text' && b.text.trim() !== '')

  return (
    <div className="grid gap-1.5" data-status={item.status}>
      {/* 思考过程：轻量折叠块。流式期默认展开（此刻它是唯一在动的东西），
          结束后默认收起可展开 —— 收起的理由：它不是答案，占版面。 */}
      {hasReasoning && (
        <details
          className="group rounded-[10px] bg-black/[0.022] px-2.5 py-1.5 text-[12.5px] text-ink/55"
          open={streaming && !hasText}
        >
          <summary className="flex cursor-pointer items-center gap-1 list-none text-[11.5px] text-ink/40">
            思考过程
          </summary>
          <div className="mt-1 whitespace-pre-wrap leading-relaxed">{reasoning}</div>
        </details>
      )}

      <div className="grid gap-2">
        {item.blocks.map((b, i) => {
          if (b.type === 'text') {
            return streaming ? (
              <CoachMarkdown key={i} text={b.text} streaming />
            ) : (
              <SettledCoachMarkdown key={i} text={b.text} />
            )
          }
          return (
            <CoachToolCard
              key={b.call.id !== '' ? b.call.id : i}
              id={b.call.id}
              name={b.call.name}
              arguments={b.call.arguments}
              result={b.result}
              approval={b.result?.approval ?? approvalOutcomes[b.call.id]}
              expanded={toolExpanded[b.call.id] === true}
              onToggle={onToggleTool}
            />
          )
        })}

        {/* 「正在思考」与「正在写」是两个不同状态，视觉也必须不同 */}
        {streaming && hasReasoning && !hasText && item.blocks.length === 0 && (
          <div className="flex items-center gap-1.5 text-[12.5px] text-ink/40">
            <span className="size-1.5 animate-pulse rounded-full bg-ink/30" aria-hidden />
            正在思考
          </div>
        )}
        {streaming && hasText && (
          <span className="inline-block h-4 w-[2px] animate-pulse bg-accent align-middle" aria-hidden />
        )}
      </div>

      {/* 「本轮用量」只挂末步（`turnEnd`）且整轮聚合出了 usage 才渲染 */}
      {item.turnEnd &&
        turnAggregate !== undefined &&
        turnAggregate.usage !== null &&
        turnAggregate.stepsWithUsage > 0 && (
          <CoachTurnUsagePanel
            msgId={item.msgId ?? item.key}
            usage={turnAggregate.usage}
            timing={turnAggregate.timing}
            steps={turnAggregate.steps}
          />
        )}
    </div>
  )
}

export const CoachAssistantTurn = memo(CoachAssistantTurnImpl)

/** 用户消息。 */
export function CoachUserTurn({ text }: { text: string }): React.JSX.Element {
  return (
    <div className="flex justify-end">
      <p className="m-0 max-w-[85%] whitespace-pre-wrap rounded-[16px] rounded-br-[6px] bg-accent/[0.10] px-3.5 py-2 text-[14px] leading-relaxed text-ink">
        {text}
      </p>
    </div>
  )
}

/**
 * 失败痕迹（`Attempt`）。
 *
 * ⚠️ 失败的那一轮**没有 message 落库**（工具调用整批丢弃），所以历史里完全
 * 看不到痕迹 —— 只能靠 attempt 渲染。没有它，用户看到的是"我问了一句，
 * 然后什么都没发生"。
 */
export function CoachAttemptRow({
  ok,
  category,
  detail,
  interrupted,
}: {
  ok: boolean | null
  category: string
  detail: string
  interrupted: boolean
}): React.JSX.Element {
  const text = interrupted
    ? '已中断'
    : ok === false
      ? '失败（可安全重试）'
      : '未确认（重试可能重复）'
  const tone = interrupted
    ? 'bg-black/[0.055] text-ink/55'
    : ok === false
      ? 'bg-bad/[0.08] text-bad'
      : 'bg-[#FF9500]/[0.13] text-warn'

  return (
    <div className="flex flex-wrap items-center gap-2 text-[12px] text-ink/50">
      <span className={`rounded-full px-2 py-0.5 font-medium ${tone}`}>{text}</span>
      <span className="text-ink/45">{category}</span>
      {detail !== '' && <span className="text-ink/40">{detail}</span>}
    </div>
  )
}
