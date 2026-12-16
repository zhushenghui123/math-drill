/**
 * CoachToolCard —— 一次工具调用的卡片（研数 macOS 材质版）。
 *
 * ## 五态必须视觉可分（继承自 `Agent project` 的 ToolCard，一个没砍）
 *
 * 后端的工具结局是**三态**（`ok: true | false | null`）+ "还没有结果" +
 * "已被人工拒绝"。它们的语义差别极大：
 *
 *   · 运行中（result 不存在） —— 转圈
 *   · `true`  —— 成功
 *   · `false` —— **确定失败**，可安全重试
 *   · `null`  —— **未确认**（超时/连接断），重试可能造成重复副作用
 *   · `已拒绝` —— 用户亲手拒掉的（`ok=false` + `approval='rejected'`）
 *
 * ⚠️ **"已拒绝"优先级高于 `ok=false`**：只按 ok 渲染的话它会显示成「失败」，
 *    用户会以为**工具跑了并且失败了**，甚至去重试一个自己刚刚拒掉的动作。
 *
 * ## 展开态由外部传入（不在这里订阅 store）
 *
 * `Agent project` 里它是自己订阅 store 的（因为 key 会在流式结束那一刻从
 * `draft:N` 换成 `m:<id>`，本地 state 会被重置）。这里把 `expanded` / `onToggle`
 * 当 props 传进来：**状态仍然存在 store（`history.toolExpanded`）**，
 * 只是订阅点上移到了 `CoachAssistantTurn` —— 同一个理由，不同的分层。
 */

import { Ban, Check, ChevronDown, ChevronRight, CircleDashed, HelpCircle, X } from 'lucide-react'
import { cn } from '../../lib/cn'
import type { ToolResult } from '../../coach/projection'

/** 把原始参数 JSON 格式化成可读文本；解析不了就原样显示（**绝不抛**）。 */
export function prettyArgs(raw: string): string {
  if (raw.trim() === '') return ''
  try {
    return JSON.stringify(JSON.parse(raw), null, 2)
  } catch {
    return raw
  }
}

export type ToolStatusKind = 'running' | 'ok' | 'failed' | 'unconfirmed' | 'rejected'

export interface ToolStatus {
  kind: ToolStatusKind
  label: string
  icon: typeof Check
  tone: string
}

/**
 * 状态判定（纯函数，导出给单测）。
 *
 * `approval` 是"这次调用的审批结论"（`rejected` / `allowed-once` / undefined）——
 * 它有两个来源，落库前后各一个（见 `CoachAssistantTurn` 的注释），值必然一致。
 */
export function toolStatus(
  result: ToolResult | undefined,
  approval: string | undefined,
): ToolStatus {
  if (approval === 'rejected') {
    return { kind: 'rejected', label: '已拒绝', icon: Ban, tone: 'text-ink/45' }
  }
  if (result === undefined) {
    return { kind: 'running', label: '运行中', icon: CircleDashed, tone: 'text-accent' }
  }
  if (result.ok === true) {
    return { kind: 'ok', label: '成功', icon: Check, tone: 'text-ok' }
  }
  if (result.ok === false) {
    return { kind: 'failed', label: '失败', icon: X, tone: 'text-bad' }
  }
  // ⚠️ ok === null：未确认。**不是失败** —— 重试可能重复副作用。
  return { kind: 'unconfirmed', label: '未确认', icon: HelpCircle, tone: 'text-warn' }
}

export interface CoachToolCardProps {
  /** 稳定 id（tool_call id）。 */
  id: string
  name: string
  arguments: string
  result?: ToolResult
  /** 审批结论（`rejected` / `allowed-once` / undefined）。 */
  approval?: string
  expanded: boolean
  onToggle: (id: string) => void
}

export function CoachToolCard({
  id,
  name,
  arguments: args,
  result,
  approval,
  expanded,
  onToggle,
}: CoachToolCardProps): React.JSX.Element {
  const status = toolStatus(result, approval)
  const Icon = status.icon

  return (
    <div
      className="rounded-[10px] bg-black/[0.028] ring-1 ring-black/[0.05]"
      data-status={status.kind}
    >
      <button
        type="button"
        className="flex w-full items-center gap-1.5 rounded-[10px] px-2.5 py-1.5 text-left text-[12.5px] text-ink/70 transition-colors duration-150 hover:bg-black/[0.03]"
        onClick={() => {
          onToggle(id)
        }}
        aria-expanded={expanded}
      >
        {expanded ? (
          <ChevronDown size={13} strokeWidth={1.75} aria-hidden className="shrink-0 text-ink/35" />
        ) : (
          <ChevronRight size={13} strokeWidth={1.75} aria-hidden className="shrink-0 text-ink/35" />
        )}
        <Icon size={13} strokeWidth={1.75} aria-hidden className={cn('shrink-0', status.tone)} />
        <span className="truncate font-medium text-ink/80">{name}</span>
        {approval === 'allowed-once' && (
          <span
            className="shrink-0 rounded-full bg-accent/[0.09] px-1.5 text-[10.5px] text-accent"
            title="这次调用经过了人工批准（仅本次有效）"
          >
            已批准
          </span>
        )}
        <span className={cn('ml-auto shrink-0 text-[11.5px]', status.tone)}>{status.label}</span>
      </button>

      {expanded && (
        <div className="px-2.5 pb-2.5">
          {args !== '' && (
            <>
              <div className="mt-1 mb-1 text-[11px] font-medium text-ink/40">参数</div>
              <pre className="m-0 overflow-x-auto rounded-[8px] bg-white/70 p-2 font-mono text-[11.5px] leading-relaxed text-ink/70">
                {prettyArgs(args)}
              </pre>
            </>
          )}
          {result !== undefined && (
            <>
              <div className="mt-2 mb-1 flex flex-wrap items-baseline gap-1.5 text-[11px] font-medium text-ink/40">
                <span>输出</span>
                {result.len > 0 && (
                  <span className="tabular-nums text-ink/35">
                    {result.truncated
                      ? `前 ${String(result.preview.length)} / 共 ${String(result.len)} 字符`
                      : `${String(result.len)} 字符`}
                  </span>
                )}
                {/* ⚠️ 两把尺子都要能看见：
                    · 上面那个 `len` 是**给人看的预览**有没有被截；
                    · 这个标记说的是**喂回模型的那一份**被头尾截断了。
                    少了它，用户会奇怪"模型为什么只看得到开头和结尾"。 */}
                {result.modelOutputTruncated === true && (
                  <span
                    className="rounded-full bg-[#FF9500]/[0.13] px-1.5 text-[10.5px] text-warn"
                    title="喂回模型的输出被头尾截断（中间已省略）"
                  >
                    喂回模型已截断
                  </span>
                )}
              </div>
              <pre className="m-0 overflow-x-auto rounded-[8px] bg-white/70 p-2 font-mono text-[11.5px] leading-relaxed text-ink/70">
                {result.preview === '' ? '（空）' : result.preview}
              </pre>
            </>
          )}
          {result === undefined && (
            <div className="mt-2 text-[12px] text-ink/40">等待工具返回…</div>
          )}
        </div>
      )}
    </div>
  )
}
