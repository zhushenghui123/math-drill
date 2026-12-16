/**
 * CoachApprovalBar —— **粘滞**审批条（贴在输入框上方，不随时间线滚走）。
 *
 * ## 为什么是"粘滞"而不是"时间线里的一张卡片"
 *
 *   · 工具调用之后模型还会继续吐字，时间线每帧都在增长；
 *   · 用户往上翻历史时，一张"等你在卡片上点一下"的卡片会被滚出屏幕，
 *     而 Run 就卡在 `waiting_approval` 谁也不动 —— 症状是"它突然不动了"。
 *
 * 所以审批条是**固定位**的：只要有待决审批就一定在视野里。时间线上那条调用
 * 记录仍然在（`CoachToolCard` 承接审批结论），两者不重复劳动。
 *
 * ## 只有两个按钮
 *
 * 后端的契约只有单次 `allow` / `deny`（一个字一个字地批）。加一个"以后都自动
 * 批准"按钮，等于在 UI 层伪造一个后端没有的语义 —— 下次重启就没了，
 * 而用户以为自己已经授权过了。
 *
 * ## 结构化预览（`describeApprovalArgs`）
 *
 * 审批卡片是**唯一**能解除 Run 卡死的东西，而用户要答的问题是"这到底要写什么"。
 * 把 `{"items":[...]}` 摆给人看，他要先在心里把 JSON 翻成人话 —— 那不是审批，那是审计。
 * 纪律：**认不出来就返回 `null`**，由调用方回退成原始 JSON；这里绝不 `throw`
 * （畸形参数会让整张卡片白屏，那样连"拒绝"都点不了）。
 */

import { ChevronRight, ShieldAlert } from 'lucide-react'
import { Button } from '../ui'
import { cn } from '../../lib/cn'
import type { PendingApproval } from '../../coach/store'
import { prettyArgs } from './CoachToolCard'

// ============================================================
// 结构化预览（纯函数，可单测）
// ============================================================

/** 三个研数写工具的**人话预览**。`null` = 不认这个工具/参数（回退原始 JSON）。 */
export type ApprovalPreview =
  | {
      kind: 'plan'
      rationale: string | null
      items: Array<{ qid: string; reason: string | null }>
    }
  | {
      kind: 'review'
      qid: string
      kindLabel: string
      summary: string
      reason: string | null
      attemptId: number | null
    }
  | {
      kind: 'difficulty'
      qid: string
      difficulty: number
      difficultyLabel: string
      reason: string | null
    }

export const DIFFICULTY_LABELS: Readonly<Record<number, string>> = {
  1: '入门',
  2: '基础',
  3: '进阶',
  4: '挑战',
}

const REVIEW_KIND_LABELS: Readonly<Record<string, string>> = {
  grade: '评分/评语',
  review: '复盘',
}

function asString(v: unknown): string | null {
  return typeof v === 'string' && v !== '' ? v : null
}

/** 把审批的 `arguments` JSON 解析成结构化预览（认不出 → `null`，**绝不抛**）。 */
export function describeApprovalArgs(
  toolName: string,
  argsRaw: string,
): ApprovalPreview | null {
  let parsed: unknown
  try {
    parsed = JSON.parse(argsRaw)
  } catch {
    return null
  }
  if (parsed === null || typeof parsed !== 'object' || Array.isArray(parsed)) return null
  const rec = parsed as Record<string, unknown>

  if (toolName === 'math_drill_write_plan') {
    const rawItems = rec.items
    if (!Array.isArray(rawItems)) return null
    const items: Array<{ qid: string; reason: string | null }> = []
    for (const it of rawItems) {
      if (typeof it === 'string') {
        items.push({ qid: it, reason: null })
        continue
      }
      if (it === null || typeof it !== 'object') return null
      const qid = asString((it as Record<string, unknown>).qid)
      if (qid === null) return null
      items.push({ qid, reason: asString((it as Record<string, unknown>).reason) })
    }
    return { kind: 'plan', rationale: asString(rec.rationale), items }
  }

  if (toolName === 'math_drill_write_review') {
    const qid = asString(rec.qid)
    const summary = asString(rec.summary)
    const kind = asString(rec.kind)
    if (qid === null || summary === null || kind === null) return null
    const kindLabel = REVIEW_KIND_LABELS[kind]
    if (kindLabel === undefined) return null
    const attempt = rec.attempt_id
    return {
      kind: 'review',
      qid,
      kindLabel,
      summary,
      reason: asString(rec.reason),
      attemptId: typeof attempt === 'number' && Number.isFinite(attempt) ? attempt : null,
    }
  }

  if (toolName === 'math_drill_set_difficulty') {
    const qid = asString(rec.qid)
    const difficulty = rec.difficulty
    if (qid === null || typeof difficulty !== 'number' || !Number.isFinite(difficulty)) return null
    const label = DIFFICULTY_LABELS[difficulty]
    if (label === undefined) return null
    return {
      kind: 'difficulty',
      qid,
      difficulty,
      difficultyLabel: label,
      reason: asString(rec.reason),
    }
  }

  return null
}

/** 工具名 → 人话动作标题。表里没有的原样显示（别硬译，模型可能调了新工具）。 */
const ACTION_TITLES: Readonly<Record<string, string>> = {
  math_drill_set_difficulty: '标注题目难度',
  math_drill_write_review: '写回复盘评语',
  math_drill_write_plan: '写入今日题单',
}

export function approvalTitle(toolName: string): string {
  return ACTION_TITLES[toolName] ?? toolName
}

/** 摘要里的 `键 值` 行（统一排版：键浅色固定宽）。 */
function Line({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <div className="text-[12.5px] leading-relaxed text-ink/70">
      <span className="mr-1.5 text-ink/40">{label}</span>
      {children}
    </div>
  )
}

/**
 * 审批参数展示：**人话摘要默认展开 + 原始 JSON 折叠**。
 *
 * 顺序不能反 —— 人话摘要藏在 `<details>` 里等于还是让人读 JSON。
 * 原始 JSON 仍然保留（审计兜底：摘要可能省略了字段，而"到底写了什么"必须可查）。
 */
function ApprovalArgsView({ toolName, args }: { toolName: string; args: string }) {
  const preview = describeApprovalArgs(toolName, args)

  return (
    <>
      {preview !== null && (
        <div className="mt-2 grid gap-1.5">
          {preview.kind === 'plan' && (
            <>
              {preview.rationale !== null && <Line label="理由">{preview.rationale}</Line>}
              <Line label="题单">
                {preview.items.length === 0
                  ? '清空今日题单，恢复控制台兜底'
                  : `共 ${String(preview.items.length)} 题`}
              </Line>
              {preview.items.length > 0 && (
                <ol className="m-0 grid gap-0.5 pl-4 text-[12.5px] text-ink/70">
                  {preview.items.map((it, i) => (
                    <li key={`${it.qid}-${String(i)}`}>
                      <span className="font-mono text-[11.5px] text-ink/60">{it.qid}</span>
                      {it.reason !== null && <span className="text-ink/45"> — {it.reason}</span>}
                    </li>
                  ))}
                </ol>
              )}
            </>
          )}

          {preview.kind === 'review' && (
            <>
              <div className="flex flex-wrap items-center gap-1.5 text-[12.5px]">
                <span className="font-mono text-[11.5px] text-ink/60">{preview.qid}</span>
                <span className="rounded-full bg-black/[0.055] px-1.5 text-[11px] text-ink/60">
                  {preview.kindLabel}
                </span>
                {preview.attemptId !== null && (
                  <span className="text-ink/40">作答 #{preview.attemptId}</span>
                )}
              </div>
              <blockquote className="m-0 border-l-2 border-black/[0.12] pl-2.5 text-[12.5px] leading-relaxed text-ink/70">
                {preview.summary}
              </blockquote>
              {preview.reason !== null && <Line label="依据">{preview.reason}</Line>}
            </>
          )}

          {preview.kind === 'difficulty' && (
            <>
              <div className="flex flex-wrap items-center gap-1.5 text-[12.5px]">
                <span className="font-mono text-[11.5px] text-ink/60">{preview.qid}</span>
                <span className="rounded-full bg-black/[0.055] px-1.5 text-[11px] text-ink/60">
                  {preview.difficulty} {preview.difficultyLabel}
                </span>
              </div>
              {preview.reason !== null && <Line label="理由">{preview.reason}</Line>}
            </>
          )}
        </div>
      )}

      {/* ⚠️ `open={preview === null}`：认不出这个工具 / 参数是畸形 JSON 时
          **默认展开**原始参数 —— 那种情况下上面的预览是空的，这段就是
          用户唯一的判断依据。让他再点一次才看见"到底要写什么"，等于把审批变成盖章。 */}
      <details className="mt-2 text-[12px] text-ink/50" open={preview === null}>
        <summary className="flex cursor-pointer items-center gap-1 list-none">
          <ChevronRight size={12} strokeWidth={1.75} aria-hidden />
          {preview === null ? '参数' : '原始参数 JSON'}
        </summary>
        <pre className="mt-1.5 mb-0 overflow-x-auto rounded-[8px] bg-black/[0.03] p-2 font-mono text-[11.5px] leading-relaxed text-ink/65">
          {prettyArgs(args)}
        </pre>
      </details>
    </>
  )
}

export interface CoachApprovalCardProps {
  approval: PendingApproval
  onDecide: (approvalId: string, decision: 'allow' | 'deny') => void
}

export function CoachApprovalCard({
  approval,
  onDecide,
}: CoachApprovalCardProps): React.JSX.Element {
  const { approvalId, toolName, arguments: args, reason, submitting, error } = approval

  return (
    <div
      className={cn(
        'rounded-[14px] bg-surface px-4 py-3 ring-1 ring-black/[0.07]',
        'shadow-[var(--mac-shadow-card)]',
      )}
      data-submitting={submitting}
    >
      <div className="flex flex-wrap items-center gap-1.5">
        <ShieldAlert size={14} strokeWidth={1.75} aria-hidden className="shrink-0 text-warn" />
        <span className="text-[13px] font-medium text-ink">
          需要你批准：{approvalTitle(toolName)}
        </span>
        <span className="font-mono text-[11px] text-ink/35">{toolName}</span>
      </div>

      {reason !== '' && <div className="mt-1 text-[12.5px] text-ink/55">{reason}</div>}

      {args !== '' && <ApprovalArgsView toolName={toolName} args={args} />}

      {error !== null && (
        <div className="mt-2 rounded-[8px] bg-bad/[0.07] px-2.5 py-1.5 text-[12px] text-bad" role="alert">
          {error}
        </div>
      )}

      <div className="mt-3 flex items-center gap-2">
        <Button
          variant="danger"
          size="sm"
          disabled={submitting}
          data-testid="coach-approval-deny"
          onClick={() => {
            onDecide(approvalId, 'deny')
          }}
        >
          拒绝
        </Button>
        <Button
          variant="primary"
          size="sm"
          disabled={submitting}
          data-testid="coach-approval-allow"
          onClick={() => {
            onDecide(approvalId, 'allow')
          }}
        >
          {submitting ? '已提交…' : '批准本次'}
        </Button>
      </div>
    </div>
  )
}

export interface CoachApprovalBarProps {
  approvals: readonly PendingApproval[]
  onDecide: (approvalId: string, decision: 'allow' | 'deny') => void
}

/** 审批条容器：没有待决审批时**什么都不渲染**（不占 1px 空白）。 */
export function CoachApprovalBar({
  approvals,
  onDecide,
}: CoachApprovalBarProps): React.JSX.Element | null {
  if (approvals.length === 0) return null
  return (
    <div className="grid gap-2 border-t border-black/[0.06] bg-[var(--mac-sidebar-glass)] px-3 py-2.5 backdrop-blur-xl">
      {approvals.map((a) => (
        <CoachApprovalCard key={a.approvalId} approval={a} onDecide={onDecide} />
      ))}
    </div>
  )
}
