/**
 * QuestionDetail.tsx —— 「一道题的学术详情纸面」（Stage 3，ADR-037）。
 *
 * 这个组件被**两个页面共用**，所以它必须自己把"谁能看到什么"讲清楚：
 *   · 题库页右栏（`#/qbank`）用它做常驻详情；
 *   · 错题页的详情 Sheet（`#/review`）用它做弹层内容，只多一个「在题库中打开」。
 * 两处各写一份的下场是"同一道题在题库页有复盘、在错题页没有"这类静默不一致。
 *
 * ── 三条业务契约（照抄一遍，改的时候对一遍） ────────────────────────────────
 * ① **绝不剧透答案**（ADR-017）：`QbankDetailQuestion` 结构上就没有 `answer` / `analysis`，
 *    `attempts` 里也没有原始作答串。这里只画题面、选项、以及**日粒度的历史结果**。
 * ② `correct` 是**三态**：`null` 一律显示「待自评」，绝不归进「做错」（ADR-030）。
 * ③ 练题入口只在**这道题确实在今日题单里**时才给按钮。否则诚实说明"题库浏览不剧透答案"，
 *    把"要练这道题"的路径指向 agent 排题 —— 而不是偷偷跳到一个空白的刷题页。
 */

import { useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { Link, useNavigate } from 'react-router-dom'
import { toast } from 'sonner'
import { ClipboardCopy, Flag, GraduationCap, Info, TriangleAlert } from 'lucide-react'
import { api, queryKeys } from '../../api/client'
import type { AgentNote, QbankAttempt, QbankDetailQuestion } from '../../api/types'
import { MathText } from '../math/MathText'
import { normalizeOptions } from '../drill/ChoiceInput'
import { FeedbackDialog } from '../drill/FeedbackDialog'
import { Badge, Button, Surface, buttonClasses } from '../ui'
import { cn } from '../../lib/cn'
import { coachRoute } from '../../lib/coachLink'
import {
  ANSWER_TYPE_LABEL,
  attemptResultLabel,
  attemptResultTone,
  difficultyFilterLabel,
  difficultySourceLabel,
  noteKindLabel,
  noteKindTone,
  questionTypeLabel,
  subjectLabel,
  verifyLabel,
} from '../../lib/labels'

/** 复制到剪贴板（jsdom / 非安全上下文下 `clipboard` 可能不存在）。 */
async function copyText(text: string): Promise<boolean> {
  try {
    if (typeof navigator !== 'undefined' && navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(text)
      return true
    }
  } catch {
    /* 落到下面的兜底 */
  }
  return false
}

/** 元数据徽标组（题型 / 答案类型 / 难度 / 验证状态）。 */
function MetaBadges({ question }: { question: QbankDetailQuestion }) {
  const unverified = verifyLabel(question.verify)
  return (
    <div className="flex flex-wrap items-center gap-1.5">
      <Badge tone="neutral">{questionTypeLabel(question.type)}</Badge>
      {question.answerType ? (
        <Badge tone="neutral">{ANSWER_TYPE_LABEL[question.answerType] ?? question.answerType}</Badge>
      ) : null}
      <Badge tone="neutral">{difficultyFilterLabel(question.difficulty)}</Badge>
      {unverified ? <Badge tone="warning">{unverified}</Badge> : null}
    </div>
  )
}

/**
 * 只读选项列表：**不标答案**，只把 A/B/C/D 与文本摆出来。
 *
 * ⚠️ 闸门必须用**归一化之后**的长度：`/m/qbank/detail` 的 `options` 是 JSON 字符串，
 * 字符串也有 `.length` —— 拿它当闸门会放行一段原始 JSON 再渲染出 4 个空条目。
 */
function ReadonlyOptions({ question }: { question: QbankDetailQuestion }) {
  const options = normalizeOptions(question.options)
  if (question.type !== 'choice' || options.length === 0) return null
  return (
    <ol className="mt-3 m-0 grid list-none gap-1.5 p-0">
      {options.map((option) => (
        <li
          key={option.key}
          className="flex items-start gap-2.5 rounded-[10px] bg-black/[0.028] px-3 py-2 text-[14px] text-ink/80"
        >
          <span className="mt-px flex size-5 shrink-0 items-center justify-center rounded-full bg-black/[0.055] text-[11.5px] font-medium text-ink/55">
            {option.key}
          </span>
          <span className="min-w-0 flex-1">
            <MathText text={option.text} />
          </span>
        </li>
      ))}
    </ol>
  )
}

/** 作答史胶囊条（日粒度 + 三态结果）。 */
function AttemptStrip({ attempts }: { attempts: QbankAttempt[] }) {
  if (attempts.length === 0) return null
  return (
    <div className="flex flex-wrap items-center gap-1.5">
      {attempts.map((attempt) => {
        const tone = attemptResultTone(attempt.correct)
        return (
          <span
            key={attempt.id}
            className={cn(
              'inline-flex items-center gap-1.5 rounded-full px-2.5 py-1 text-[11.5px] font-medium',
              tone === 'success' && 'bg-ok/[0.09] text-ok',
              tone === 'danger' && 'bg-bad/[0.08] text-bad',
              tone === 'warning' && 'bg-[#FF9500]/[0.13] text-warn',
            )}
            data-tone={tone}
            data-testid="attempt-chip"
          >
            <span className="tabular-nums opacity-70">{attempt.day ?? '—'}</span>
            {attemptResultLabel(attempt.correct)}
          </span>
        )
      })}
    </div>
  )
}

/** 一条 agent 复盘批注。 */
function NoteCard({ note }: { note: AgentNote }) {
  return (
    <li className="grid gap-1.5 rounded-[12px] bg-black/[0.028] px-4 py-3">
      <div className="flex flex-wrap items-center gap-2">
        <Badge tone={noteKindTone(note.kind)}>{noteKindLabel(note.kind)}</Badge>
        <span className="text-[12px] text-ink/40">
          {note.author} · {note.src} · {note.day ?? '—'}
        </span>
      </div>
      <div className="text-[14px] leading-relaxed text-ink">
        <MathText text={note.summary} />
      </div>
      {note.reason ? (
        <div className="mt-0.5 rounded-[9px] bg-black/[0.03] px-3 py-2 text-[13px] leading-relaxed text-ink/70">
          <span className="mr-1 text-[12px] text-ink/40">依据：</span>
          <MathText text={note.reason} />
        </div>
      ) : null}
    </li>
  )
}

export interface QuestionDetailProps {
  qid: string
  /** 「在题库中打开 →」（错题页的 Sheet 里用；题库页自己不需要）。 */
  onOpenInQbank?: () => void
  className?: string
}

export function QuestionDetail({ qid, onOpenInQbank, className }: QuestionDetailProps) {
  const [feedbackOpen, setFeedbackOpen] = useState(false)
  const navigate = useNavigate()

  const detailQuery = useQuery({
    queryKey: queryKeys.qbankDetail(qid),
    queryFn: () => api.qbankDetail(qid),
    staleTime: 30_000,
  })

  // 今日题单：决定"去练这道题"这个入口给不给（ADR-017 / ADR-027）
  const dailyQuery = useQuery({
    queryKey: queryKeys.daily(),
    queryFn: () => api.getDaily(),
    staleTime: 60_000,
  })
  const inDaily = (dailyQuery.data?.questions ?? []).some((question) => question.id === qid)

  if (detailQuery.isPending) {
    return (
      <Surface variant="sheet" className={cn('px-6 py-7', className)} aria-busy="true">
        <p className="m-0 text-[13px] text-ink/40">正在读取题面…</p>
      </Surface>
    )
  }

  if (detailQuery.error || !detailQuery.data) {
    return (
      <Surface variant="sheet" className={cn('px-6 py-7', className)}>
        <p className="m-0 flex items-center gap-2 text-[14px] font-medium text-bad">
          <TriangleAlert size={15} strokeWidth={1.9} aria-hidden />
          这道题的详情没拿到
        </p>
        <p className="mt-2 mb-0 text-[13px] text-ink/55">
          {detailQuery.error instanceof Error ? detailQuery.error.message : String(detailQuery.error)}
        </p>
        <div className="mt-3">
          <Button size="sm" onClick={() => void detailQuery.refetch()}>
            重试
          </Button>
        </div>
      </Surface>
    )
  }

  const { question, attempts, done, notes } = detailQuery.data
  const agentRated = question.difficultySource === 'agent'

  /**
   * 「请教练讲这题」的**站内**入口（ADR-048 段 3 改写：教练已并入 `#/coach`）。
   *
   * `null` = 功能没开（`VITE_COACH_ENABLED !== '1'`）或题号不合白名单
   * ⇒ **这个入口不渲染**。一个点进去是 404 的入口比没有入口坏得多。
   *
   * ⚠️ 这里只渲染一个 `<Link to>` —— **不** fetch、**不** prefetch、**不**带凭据。
   *    教练页收到的是 `?qid=&action=`：它只新建会话 + 预填输入框，
   *    绝不会自动发消息（GET 参数触发模型调用 = 计费型 CSRF，两边都钉着这条）。
   */
  const coachTo = coachRoute(question.qid)

  const onCopy = async () => {
    const ok = await copyText(question.qid)
    if (ok) toast.success('已复制题号，可直接发给 Agent')
    else toast.warning('这个浏览器不允许写剪贴板，题号是：' + question.qid)
  }

  return (
    <div className={cn('grid gap-3.5', className)}>
      {/* ---- 主纸面：元数据 + 题面 + 选项 + 练题入口 ---- */}
      <Surface variant="sheet" className="px-6 py-6 md:px-7 md:py-7">
        <div className="flex flex-wrap items-start justify-between gap-3">
          <div className="min-w-0">
            <p className="m-0 flex flex-wrap items-baseline gap-x-1.5 text-[12.5px] text-ink/45">
              <span>{question.chapter ?? '未归类'}</span>
              <span aria-hidden className="text-ink/20">·</span>
              <span className="text-ink/70">{question.kidTitle ?? question.kid ?? '—'}</span>
              {question.subject ? (
                <>
                  <span aria-hidden className="text-ink/20">·</span>
                  <span>{subjectLabel(question.subject)}</span>
                </>
              ) : null}
            </p>
            <div className="mt-2">
              <MetaBadges question={question} />
            </div>
          </div>

          {/* ⚠️ 原来这里是 `shrink-0` —— 三颗按钮排下去在 390px（移动端 / 错题 Sheet）
              会横向溢出。`shrink-0` 让容器**不肯缩**，`flex-wrap` 也就永远没机会生效，
              所以这里连它一起换成 `min-w-0`：能缩 + 允许换行。 */}
          <div className="flex min-w-0 items-center gap-1.5 flex-wrap">
            <Button variant="secondary" size="sm" onClick={() => void onCopy()}>
              <ClipboardCopy size={13} strokeWidth={1.9} aria-hidden />
              复制题号
            </Button>
            {coachTo !== null ? (
              <Link
                to={coachTo}
                className={buttonClasses({ variant: 'secondary', size: 'sm' })}
                data-testid="coach-link"
              >
                <GraduationCap size={13} strokeWidth={1.9} aria-hidden />
                请教练讲这题
              </Link>
            ) : null}
            <Button variant="ghost" size="sm" onClick={() => setFeedbackOpen(true)}>
              <Flag size={13} strokeWidth={1.9} aria-hidden />
              报错
            </Button>
          </div>
        </div>

        {/* ---- agent 定级说明条（只在难度是 agent 评的时候出现） ---- */}
        {agentRated ? (
          <div className="mt-4 flex items-start gap-2.5 rounded-[12px] bg-accent/[0.06] px-4 py-3 text-[12.5px] leading-relaxed text-ink/70">
            <Info size={15} strokeWidth={1.9} aria-hidden className="mt-[2px] shrink-0 text-accent" />
            <div className="min-w-0">
              <p className="m-0">
                <span className="font-medium text-ink">Agent 评定 {difficultyFilterLabel(question.difficulty)}</span>
                <span className="ml-1.5 text-ink/45">
                  （题库原生 {question.difficultyBase ?? '—'} · {difficultySourceLabel(question.difficultySource)}
                  {question.difficultyDay ? ` · ${question.difficultyDay}` : ''}）
                </span>
              </p>
              {question.difficultyReason ? (
                <p className="mt-1 mb-0 text-ink/55">“{question.difficultyReason}”</p>
              ) : null}
            </div>
          </div>
        ) : null}

        <div className="mt-4 text-[16px] leading-[1.8] text-ink" data-testid="qbank-stem">
          <MathText text={question.stem} prose />
        </div>

        <ReadonlyOptions question={question} />

        {/* ---- 练题入口：严格遵循 ADR-017（浏览不剧透、练题走题单） ---- */}
        <div className="mt-5 border-t border-black/[0.06] pt-4">
          {inDaily ? (
            <div className="flex flex-wrap items-center gap-2.5">
              <Button
                variant="primary"
                onClick={() => navigate(`/drill?qid=${encodeURIComponent(question.qid)}`)}
              >
                去今日练题作答 →
              </Button>
              <span className="text-[12px] text-ink/40">这道题在今天的题单里</span>
            </div>
          ) : (
            <p className="m-0 max-w-[46ch] text-[12.5px] leading-relaxed text-ink/45">
              题库浏览不剧透答案；若需专项练习本题，可复制题号让 Agent 排入今日题单，或直接让 Agent 讲这道题。
            </p>
          )}
          {onOpenInQbank ? (
            <p className="mt-3 mb-0">
              <button
                type="button"
                className="text-[13px] font-medium text-accent hover:underline"
                onClick={onOpenInQbank}
              >
                在题库中打开 →
              </button>
            </p>
          ) : null}
        </div>
      </Surface>

      {/* ---- 作答史与 Agent 复盘 ---- */}
      <Surface variant="group" className="px-5 py-5">
        <div className="flex flex-wrap items-baseline justify-between gap-2">
          <p className="m-0 text-[13px] font-semibold text-ink">我的作答与 Agent 复盘</p>
          <p className="m-0 text-[12px] tabular-nums text-ink/45">
            {attempts.length > 0 ? `做过 ${attempts.length} 次${done ? ' · 已做对过' : ''}` : '尚未作答'}
          </p>
        </div>

        {attempts.length > 0 ? (
          <div className="mt-3">
            <AttemptStrip attempts={attempts} />
          </div>
        ) : null}

        {notes.length > 0 ? (
          <ol className="mt-3 m-0 grid list-none gap-2 p-0" data-testid="agent-notes">
            {notes.map((note) => (
              <NoteCard key={note.id} note={note} />
            ))}
          </ol>
        ) : (
          <p className="mt-3 mb-0 text-[12.5px] leading-relaxed text-ink/45">
            还没有 Agent 复盘。在 DSH 里让 Agent 讲这道题或点评你的作答，写回会落在这里
            （通道见 ADR-023）。
          </p>
        )}

        {!inDaily ? (
          <p className="mt-3 mb-0">
            <Link to="/drill" className="text-[13px] font-medium text-accent hover:underline">
              去今日练题 →
            </Link>
          </p>
        ) : null}
      </Surface>

      <FeedbackDialog qid={question.qid} open={feedbackOpen} onOpenChange={setFeedbackOpen} />
    </div>
  )
}

export default QuestionDetail
