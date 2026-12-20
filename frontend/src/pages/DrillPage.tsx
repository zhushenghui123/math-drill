/**
 * DrillPage.tsx —— 专注单题刷题页（`#/drill`）。视觉语汇：Apple Craft / 一屏一张纸。
 *
 * ── 三条硬约束（视觉改造不许碰） ────────────────────────────────────────────────
 * ① **自评四类绝不出现自由文本输入框**（见 `SelfReportInput` 的注释：服务端只认「对/错」）。
 * ② **`undecidable` 不落账、不标记、不显示 `detail.accepted_forms`**（那字段含标准答案）。
 *    用户改输入可以重交。
 * ③ **答题后不重排、不删除当前题**（ADR-027）：`queryKeys.daily` / `queryKeys.attempts`
 *    的失效刷新推迟到**离开本页时**，否则题面会在眼前跳一下。
 *
 * ── 视觉（ADR-036） ──────────────────────────────────────────────────────────
 *   · 顶部是**磨砂工具栏**（`bg-canvas/82 + backdrop-blur-xl`），下沿一条 2px 苹果蓝进度线；
 *     中间那排题号是"走到哪了"的唯一指示器，所以它的状态色要能一眼读：
 *     当前 = 苹果蓝实心、已对 = 绿、已错 = 红、未做 = 空心灰。
 *   · 题面与答题区装进**一张 18px 圆角的纸**（`Surface variant="sheet"`），
 *     它在画布上明显"浮"着 —— 这一轮去"方正感"主要靠这一张纸。
 *   · 判分结果、格式提示、提交失败全部是 `.verdict-card`（柔润圆角 + 极淡语义底 + 极淡环），
 *     **没有一处左竖线批注** —— 那是论文批注的语汇，不是 app 的。
 *
 * ── blob 写入（逻辑零改动） ───────────────────────────────────────────────────
 * 判定成功后按三条规则改 blob，**全部走同步引擎的去抖合并**（600ms 内的改动并成一次 PUT）：
 *   · `daily.quizDoneIds` 加入本题；
 *   · 答错 ⇒ `cards` 里建/重置这道题的错题卡（与 `web/js/sm2.js` 逐字段兼容）；
 *   · 今日题单全部做完 ⇒ `checkins[today].tasksDone = true`。
 */

import { Suspense, lazy, useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { Link, useNavigate, useSearchParams } from 'react-router-dom'
import { useHotkeys } from 'react-hotkeys-hook'
import { ArrowLeft, Flag, NotebookPen } from 'lucide-react'
import { api, queryKeys } from '../api/client'
import type { BlobSection, DailyQuestion } from '../api/types'
import { isSelfAssessedType } from '../api/types'
import { MathText, previewText } from '../components/math/MathText'
import { StemPreview } from '../components/math/StemPreview'
import { hasOpenLayer, isBareKey } from '../lib/hotkeyGuards'
import { ChoiceInput } from '../components/drill/ChoiceInput'
import { MatrixInput } from '../components/drill/MatrixInput'
import { RationalInput } from '../components/drill/RationalInput'
import { SelfReportInput, type SelfReportValue } from '../components/drill/SelfReportInput'
import { VectorInput } from '../components/drill/VectorInput'
import { AnswerFeedback } from '../components/drill/AnswerFeedback'
import { FeedbackDialog } from '../components/drill/FeedbackDialog'
import { Badge, Button, Surface, buttonClasses } from '../components/ui'
import {
  allQuizDone,
  markQuizDone,
  questionIds,
  reconcileDaily,
  useBlobSync,
  useSyncSnapshot,
  type DailySection,
} from '../state/blobSync'
import { recordSessionAnswer, useSessionAnswers, type SessionAnswer } from '../state/sessionAnswers'
import { useScratchpad } from '../state/scratchpad'
import { usePrefs } from '../state/prefs'
import { deviceOf } from '../lib/device'
import { todayStr } from '../lib/dates'
import type { CheckinMap } from '../lib/checkins'
import type { CardMap } from '../lib/sm2'
import { upsertMistakeCard } from '../lib/sm2'
import { ANSWER_TYPE_LABEL, questionTypeLabel } from '../lib/labels'
import { cn } from '../lib/cn'

/**
 * 草稿纸**必须懒加载**（ADR-038）：`perfect-freehand` 与绘制逻辑只在用户真的打开时下载。
 * 这样"不打开草稿纸"的同学，首屏 JS 里连这个 chunk 的 URL 都不会请求（Vite 自动拆包）。
 */
const Scratchpad = lazy(() => import('../components/drill/Scratchpad'))

/** 一轮答题：题号队列 + 本轮已判记录（「重练本轮错题」会开一轮新的）。 */
interface Round {
  ids: string[]
  answers: Record<string, SessionAnswer>
  label: string
}

/** `undecidable` 的格式问题（**只存 reason/note，绝不存 accepted_forms**）。 */
interface FormatIssue {
  reason: string
  note?: string
}

/** 格式问题的中文说明（`detail.reason` → 人话）。 */
export function formatIssueText(issue: FormatIssue): string {
  switch (issue.reason) {
    case 'parse_failed':
      return '输入格式无法解析，请检查是否含非法字符或分母为 0'
    case 'type_mismatch':
      return '维度或形状与题目要求不符，请检查向量分量数或矩阵行列数'
    case 'canonical_not_in_type':
      return '答案与题目声明类型不符，已记录本次作答'
    default:
      return issue.note || '格式未能识别，请调整后重试'
  }
}

/**
 * 题号切换点（紧凑）：当前 = 实心苹果蓝；对 = 绿；错 = 红；其余 = 细环空心。
 * 点击目标是 20×20（视觉 7px 圆点），比视觉尺寸大一圈 —— 不然一行小点根本点不准。
 */
function JumpDot({
  state,
  label,
  onClick,
}: {
  state: 'current' | 'ok' | 'bad' | 'none'
  label: string
  onClick: () => void
}) {
  return (
    <button
      type="button"
      className="flex size-5 items-center justify-center rounded-[5px] transition-colors duration-150 hover:bg-black/[0.055]"
      aria-label={label}
      title={label}
      aria-current={state === 'current' ? 'true' : undefined}
      onClick={onClick}
    >
      <span
        className="dot"
        data-tone={state === 'current' ? 'accent' : state === 'ok' ? 'ok' : state === 'bad' ? 'bad' : undefined}
      />
    </button>
  )
}

/** 按 `(type, answerType)` 分流的答题区。**这个函数是所有"提交什么字符串"的唯一决定处**。 */
function AnswerArea({
  question,
  locked,
  submitted,
  busy,
  onSubmit,
}: {
  question: DailyQuestion
  locked: boolean
  submitted: SessionAnswer | null
  busy: boolean
  onSubmit: (raw: string) => void
}) {
  const selfAssessed = isSelfAssessedType(question.answerType)

  if (selfAssessed) {
    return (
      <SelfReportInput
        key={question.id}
        answer={question.answer ?? null}
        analysis={question.analysis ?? null}
        answered={locked}
        busy={busy}
        onReport={(value: SelfReportValue) => onSubmit(value)}
      />
    )
  }

  if (question.type === 'choice' && question.options && question.options.length > 0) {
    return (
      <ChoiceInput
        key={question.id}
        options={question.options}
        locked={locked}
        submitted={submitted ? { key: submitted.raw, correct: submitted.correct } : null}
        correctKey={question.answer ?? null}
        busy={busy}
        onSubmit={onSubmit}
      />
    )
  }

  if (question.answerType === 'vector') {
    return <VectorInput key={question.id} locked={locked} busy={busy} onSubmit={onSubmit} />
  }

  if (question.answerType === 'matrix') {
    return <MatrixInput key={question.id} locked={locked} busy={busy} onSubmit={onSubmit} />
  }

  // 兜底：`rational` 以及任何"声明了自动判定但没专门控件"的类型
  return <RationalInput key={question.id} locked={locked} busy={busy} onSubmit={onSubmit} />
}

export default function DrillPage() {
  const navigate = useNavigate()
  const queryClient = useQueryClient()
  const [params] = useSearchParams()
  const deepQid = params.get('qid')
  const today = todayStr()

  const engine = useBlobSync()
  const snapshot = useSyncSnapshot()
  const session = useSessionAnswers()
  const prefs = usePrefs()

  // ADR-071：同 TodayPage —— 考纲范围跟着 prefs 走，且进 queryKey（换轨道要重排）。
  const dailyQuery = useQuery({
    queryKey: queryKeys.daily(prefs.examTrack),
    queryFn: () => api.getDaily(prefs.examTrack),
    staleTime: 60_000,
  })

  /**
   * **单题模式**（ADR-063）：`/drill?qid=<题号>&any=1`。
   *
   * 题库里点「练这道题」进来的就是这条路 —— 题目本体从 `/api/question` 取（浏览器会话专属，
   * 带 answer/analysis），**不依赖今日题单**。这一模式下：
   *   · 不读也不写 blob 的 `daily` 段（这题不在今天的题单里，标它"今日已完成"就是撒谎）；
   *   · 其余全部照旧 —— 判分仍走 `/api/judge`（照常落 attempts）、答错照常建错题卡。
   */
  const anyMode = params.get('any') === '1' && Boolean(deepQid)
  const anyQuery = useQuery({
    queryKey: queryKeys.question(deepQid ?? ''),
    queryFn: () => api.getQuestion(deepQid ?? ''),
    enabled: anyMode,
    staleTime: 30_000,
  })

  const questions = useMemo(
    () => (anyMode ? (anyQuery.data ? [anyQuery.data.question] : []) : (dailyQuery.data?.questions ?? [])),
    [anyMode, anyQuery.data, dailyQuery.data],
  )
  const plan = dailyQuery.data?.plan ?? null
  const byId = useMemo(() => new Map(questions.map((q) => [q.id, q])), [questions])

  const reconciled = useMemo(
    () => reconcileDaily(snapshot.data.daily as BlobSection | undefined, plan, questionIds(questions), today),
    [snapshot.data.daily, plan, questions, today],
  )

  useEffect(() => {
    if (anyMode) return                      // 单题模式不碰 blob 的 daily 段（ADR-063）
    if (!dailyQuery.data || !reconciled.changed) return
    engine.mutate('daily', () => reconciled.daily)
  }, [anyMode, dailyQuery.data, reconciled, engine])

  const doneIds = useMemo(() => {
    const set = new Set<string>(reconciled.daily.quizDoneIds ?? [])
    for (const question of questions) if (question.done) set.add(question.id)
    return set
  }, [reconciled.daily.quizDoneIds, questions])

  // ---- 轮次与当前下标
  const [round, setRound] = useState<Round | null>(null)
  const [index, setIndex] = useState(0)
  const [settled, setSettled] = useState(false)
  const [busy, setBusy] = useState(false)
  const [formatIssue, setFormatIssue] = useState<FormatIssue | null>(null)
  const [submitError, setSubmitError] = useState<string | null>(null)
  const [feedbackOpen, setFeedbackOpen] = useState(false)
  const [padOpen, setPadOpen] = useState(false)
  const scratch = useScratchpad()
  const startedAt = useRef(Date.now())
  const initialised = useRef(false)

  useEffect(() => {
    if (round || questions.length === 0) return
    setRound({
      ids: questions.map((q) => q.id),
      answers: {},
      label: anyMode ? '单题练习' : '今日练题',
    })
  }, [round, questions, anyMode])

  // 首次定位：深链 `?qid=` 优先；否则停在**第一道未做题**
  useEffect(() => {
    if (!round || initialised.current) return
    initialised.current = true
    let target = -1
    if (deepQid) target = round.ids.indexOf(deepQid)
    if (target < 0) target = round.ids.findIndex((id) => !doneIds.has(id) && !session[id])
    setIndex(target >= 0 ? target : 0)
  }, [round, deepQid, doneIds, session])

  const ids = round?.ids ?? []
  const answers = round?.answers ?? {}
  const currentId = ids[index]
  const current = currentId ? byId.get(currentId) : undefined
  const answered = currentId ? (answers[currentId] ?? null) : null

  // 换题：重置计时与错误提示（`formatIssue` 必须清 —— 上一题的格式错误不该跟到下一题）
  useEffect(() => {
    startedAt.current = Date.now()
    setFormatIssue(null)
    setSubmitError(null)
  }, [currentId])

  const completedCount = ids.filter((id) => answers[id] || doneIds.has(id)).length
  const total = ids.length

  const submit = useCallback(
    async (raw: string) => {
      if (!current || !round || busy) return
      const question = current
      const userMs = Math.max(0, Date.now() - startedAt.current)
      setBusy(true)
      setSubmitError(null)
      try {
        const result = await api.postJudge({
          qid: question.id,
          raw_answer: raw,
          user_ms: userMs,
          device: deviceOf(),
        })

        if (result.verdict === 'undecidable') {
          // ① 不落账 ② 不标记已做/做错 ③ **只保留 reason/note**（accepted_forms 含标准答案）
          setFormatIssue({ reason: result.detail.reason, ...(result.detail.note ? { note: result.detail.note } : {}) })
          return
        }

        setFormatIssue(null)
        const record: SessionAnswer = {
          correct: result.correct,
          verdict: result.verdict,
          userMs,
          raw,
        }
        setRound((prev) => (prev ? { ...prev, answers: { ...prev.answers, [question.id]: record } } : prev))
        recordSessionAnswer(question.id, record)

        // ---- blob 增量（三条规则，去抖合并成一次 PUT）
        // 单题模式下**不写 daily**（这题不在今日题单里，标"今日已完成"就是撒谎），
        // 但仍带出 `nextDaily` 的形状给下面的打卡判断用 —— 所以单题模式干脆整段跳过。
        const nextDaily = anyMode ? engine.readDaily() : markQuizDone(engine.readDaily(), question.id)
        if (!anyMode) engine.mutate('daily', () => nextDaily)

        if (result.correct === false) {
          engine.mutate('cards', (currentCards) => {
            const result2 = upsertMistakeCard(currentCards as CardMap, {
              knowledgeId: question.kid,
              questionId: question.id,
              today,
            })
            return result2.cards as BlobSection
          })
        }

        if (!anyMode && allQuizDone(nextDaily)) {
          engine.mutate('checkins', (currentCheckins) => {
            const map = currentCheckins as CheckinMap
            const existing = map[today] ?? { minutes: 0, tasksDone: false }
            return {
              ...currentCheckins,
              [today]: { ...existing, minutes: existing.minutes ?? 0, tasksDone: true },
            }
          })
        }
      } catch (err) {
        setSubmitError(err instanceof Error ? err.message : String(err))
      } finally {
        setBusy(false)
      }
    },
    [current, round, busy, engine, today, anyMode],
  )

  const goNext = useCallback(() => {
    setIndex((prev) => {
      if (prev < ids.length - 1) return prev + 1
      setSettled(true)
      return prev
    })
  }, [ids.length])

  // 键盘流：Enter / → 下一题；F 报错（都不在输入焦点时触发 —— `enableOnFormTags` 默认 false）
  useHotkeys('enter,arrowright', (event) => {
    event.preventDefault()
    goNext()
  }, { enabled: Boolean(answered) && !settled })
  useHotkeys('f', (event) => {
    event.preventDefault()
    setFeedbackOpen(true)
  }, { enabled: Boolean(current) && !settled })

  // 草稿纸开关：`D`。四条"不抢键"的判据 ——
  //   ① 输入框 / 文本域 / 下拉聚焦时不触发（`react-hotkeys-hook` 默认 `enableOnFormTags: false`）；
  //   ② 报错弹窗开着时不触发（那是模态层，键盘该归它）；
  //   ③ 结算页不触发（那时没有"当前题"）；
  //   ④ **组合键 / 长按重复 / 输入法组字中不触发**（`isBareKey`），**已打开的浮层也不触发**
  //      （`hasOpenLayer`：`⌘D` 是收藏、`Ctrl+D` 是书签；输入法里 `d` 是在选字）。
  //      Stage 4.5 审计 P1-5 补的就是这一条 —— 少它不会报错，只会悄悄吃掉用户的功能键。
  useHotkeys('d', (event) => {
    if (!isBareKey(event) || hasOpenLayer()) return
    event.preventDefault()
    setPadOpen((prev) => !prev)
  }, { enabled: Boolean(current) && !settled && !feedbackOpen })

  // ---- 离开本页才刷新题单/作答聚合（ADR-027：答题中不许重排）
  useEffect(
    () => () => {
      void queryClient.invalidateQueries({ queryKey: queryKeys.dailyAll() })
      void queryClient.invalidateQueries({ queryKey: queryKeys.attemptsAll() })
    },
    [queryClient],
  )

  const restartRound = (nextIds: string[], label: string) => {
    setRound({ ids: nextIds, answers: {}, label })
    setIndex(0)
    setSettled(false)
    setFormatIssue(null)
    setSubmitError(null)
  }

  // ---- 结算
  if (settled && round) {
    const judged = round.ids.filter((id) => round.answers[id]?.correct != null)
    const correctIds = round.ids.filter((id) => round.answers[id]?.correct === true)
    const wrongIds = round.ids.filter((id) => round.answers[id]?.correct === false)
    const accuracy = judged.length ? correctIds.length / judged.length : null

    return (
      <div className="mx-auto max-w-[720px] px-4 py-8 md:py-12">
        <Surface variant="sheet" className="px-6 py-7 md:px-9 md:py-9">
          <p className="m-0 text-[12.5px] font-medium text-ink/40">本轮结算 · {formatCnDateSafe(today)}</p>
          <h1 className="mt-2 mb-0 text-[38px] leading-none font-semibold tracking-[-0.03em] tabular-nums text-ink">
            {round.ids.length ? `${correctIds.length} / ${round.ids.length}` : '—'}
          </h1>
          <p className="mt-2.5 mb-0 flex flex-wrap items-baseline gap-x-2 text-[13px] tabular-nums text-ink/55">
            <span>正确率 {accuracy === null ? '—' : `${Math.round(accuracy * 100)}%`}</span>
            <span aria-hidden className="text-ink/20">·</span>
            <span>已判 {judged.length} 题</span>
          </p>

          {wrongIds.length > 0 ? (
            <section className="mt-7">
              <p className="m-0 flex items-baseline justify-between text-[12px] font-medium text-ink/40">
                <span>本轮错题</span>
                <span className="tabular-nums">{wrongIds.length} 题</span>
              </p>
              <div className="mt-2 overflow-hidden rounded-[12px] bg-black/[0.028]">
                <ol className="m-0 list-none p-0">
                  {wrongIds.map((id, i) => (
                    <li
                      key={id}
                      className={cn(
                        'flex items-baseline gap-2.5 px-3.5 py-2.5 text-[13px] text-ink/75',
                        i > 0 && 'border-t border-black/[0.05]',
                      )}
                    >
                      <span className="text-[11.5px] tabular-nums text-ink/35">
                        {String(i + 1).padStart(2, '0')}
                      </span>
                      {/* 结算页与本轮错题列表**同口径**：摘要一律走 `<StemPreview>`
                          （Stage 4.5 审计 P0-3：这里是最后一处还在显示裸 LaTeX 的列表）。
                          `maxChars=60` 与旧的 `previewText(…, 60)` 对齐，视觉长度不变。 */}
                      <span
                        className="min-w-0 flex-1"
                        title={previewText(byId.get(id)?.stem, 160) || undefined}
                      >
                        <StemPreview text={byId.get(id)?.stem} maxChars={60} lines={1} />
                      </span>
                    </li>
                  ))}
                </ol>
              </div>
            </section>
          ) : null}

          <div className="mt-8 flex flex-wrap items-center gap-2.5">
            {wrongIds.length > 0 ? (
              <Button
                variant="primary"
                size="lg"
                onClick={() => restartRound(wrongIds, '重练错题')}
              >
                重练本轮错题
              </Button>
            ) : null}
            <Button variant="secondary" size="lg" onClick={() => restartRound(round.ids, '今日练题')}>
              重新开始本轮
            </Button>
            <Button variant="ghost" size="lg" onClick={() => navigate('/')}>
              返回今日工作台
            </Button>
          </div>
        </Surface>
      </div>
    )
  }

  // ---- 加载 / 空态
  if (anyMode && anyQuery.error) {
    return (
      <div className="mx-auto max-w-[720px] px-4 py-10">
        <p className="m-0 text-[13.5px] text-bad">
          这道题没拿到：{anyQuery.error instanceof Error ? anyQuery.error.message : String(anyQuery.error)}
        </p>
        <Link to="/qbank" className={cn(buttonClasses({ variant: 'ghost', size: 'sm' }), 'mt-4')}>
          ← 返回题库
        </Link>
      </div>
    )
  }

  if ((anyMode ? anyQuery.isPending : dailyQuery.isPending) || !round) {
    return (
      <div className="mx-auto max-w-[720px] px-4 py-10">
        <p className="m-0 text-[13px] text-ink/45">正在读取今日题单…</p>
        <Link to="/" className={cn(buttonClasses({ variant: 'ghost', size: 'sm' }), 'mt-4')}>
          ← 返回今日
        </Link>
      </div>
    )
  }

  if (!current) {
    return (
      <div className="mx-auto max-w-[720px] px-4 py-10">
        <p className="m-0 text-[14px] text-ink/60">这一轮没有题。</p>
        <Link to="/" className={cn(buttonClasses({ variant: 'ghost', size: 'sm' }), 'mt-4')}>
          ← 返回今日
        </Link>
      </div>
    )
  }

  const progress = total ? Math.round((completedCount / total) * 100) : 0
  const isLast = index >= total - 1
  const selfAssessed = isSelfAssessedType(current.answerType)
  const alreadyDoneToday = !answered && doneIds.has(current.id)

  return (
    <div className="min-h-screen bg-canvas">
      {/* ---- 磨砂工具栏 + 2px 苹果蓝进度线 ---- */}
      <div
        className={cn(
          'sticky top-0 z-20 border-b border-black/[0.06]',
          'bg-[#F7F7F9]/82 backdrop-blur-xl backdrop-saturate-150',
        )}
      >
        <div className="relative mx-auto flex h-[52px] max-w-[720px] items-center gap-2.5 px-3 md:px-4">
          <Link to="/" className={cn(buttonClasses({ variant: 'ghost', size: 'sm' }), '-ml-1')}>
            <ArrowLeft size={14} strokeWidth={1.9} aria-hidden />
            今日
          </Link>

          <span className="mx-0.5 h-4 w-px bg-black/[0.08]" aria-hidden />

          <span className="text-[12.5px] tabular-nums text-ink/50">
            {index + 1} / {total}
          </span>
          <div className="flex min-w-0 items-center gap-0.5 overflow-x-auto" role="group" aria-label="题号切换">
            {ids.map((id, i) => {
              const answer = answers[id]
              const state = i === index
                ? 'current'
                : answer?.correct === false
                  ? 'bad'
                  : answer?.correct === true || doneIds.has(id)
                    ? 'ok'
                    : 'none'
              return (
                <JumpDot
                  key={id}
                  state={state}
                  label={`第 ${i + 1} 题${doneIds.has(id) ? '（已完成）' : ''}`}
                  onClick={() => setIndex(i)}
                />
              )
            })}
          </div>

          <div className="ml-auto flex shrink-0 items-center gap-1.5">
            {/* 只放知识点：难度已经是题面徽标里的一枚 D 标签，工具栏再写一遍就是重复信息 */}
            <span className="hidden max-w-[16rem] truncate text-[12px] text-ink/40 sm:inline">
              {current.kidTitle ?? '—'}
            </span>
            <Button
              variant={padOpen ? 'secondary' : 'ghost'}
              size="sm"
              aria-pressed={padOpen}
              title="草稿纸（D）"
              onClick={() => setPadOpen((prev) => !prev)}
            >
              <NotebookPen size={13} strokeWidth={1.9} aria-hidden />
              草稿纸
              {/* 这题已经有草稿 ⇒ 一个小圆点（关掉面板也还在，切题回来也还在） */}
              {current && scratch.hasStrokes(current.id) ? (
                <span className="ml-0.5 size-1.5 rounded-full bg-accent" aria-label="本题已有草稿" />
              ) : null}
            </Button>
            <Button variant="ghost" size="sm" onClick={() => setFeedbackOpen(true)}>
              <Flag size={13} strokeWidth={1.9} aria-hidden />
              报错
            </Button>
          </div>
        </div>
        <div className="progress-rule">
          <span style={{ width: `${progress}%` }} />
        </div>
      </div>

      {/* ---- 纸面 ---- */}
      <main className="mx-auto max-w-[720px] px-4 py-6 md:py-10">
        <Surface variant="sheet" className="px-6 py-7 md:px-9 md:py-8">
          <div className="flex flex-wrap items-center gap-2">
            <Badge tone="neutral">{questionTypeLabel(current.type)}</Badge>
            <Badge tone="neutral">{ANSWER_TYPE_LABEL[current.answerType]}</Badge>
            {current.difficulty != null ? <Badge tone="neutral">D{current.difficulty}</Badge> : null}
            {current.planReason ? (
              <span className="min-w-0 truncate text-[12px] text-ink/40">选入理由：{current.planReason}</span>
            ) : null}
          </div>

          <div className="mt-4 text-[16px] text-ink">
            <MathText text={current.stem} prose />
          </div>

          <div className="mt-6 border-t border-black/[0.06] pt-6">
            {alreadyDoneToday ? (
              <p className="mb-3 text-[12px] text-ink/40">本题今天已完成过（重做会再记一条作答）。</p>
            ) : null}

            <AnswerArea
              question={current}
              locked={Boolean(answered)}
              submitted={answered}
              busy={busy}
              onSubmit={(raw) => void submit(raw)}
            />

            {formatIssue ? (
              <p
                className="verdict-card mt-4 text-[13px] leading-relaxed text-ink/70"
                data-tone="warn"
                role="status"
                data-testid="format-issue"
              >
                {formatIssueText(formatIssue)}
              </p>
            ) : null}

            {submitError ? (
              <p className="verdict-card mt-4 text-[13px] leading-relaxed text-ink/70" data-tone="bad" role="alert">
                判定失败：{submitError}
              </p>
            ) : null}
          </div>

          {answered ? (
            <>
              <AnswerFeedback
                verdict={answered.verdict}
                correct={answered.correct}
                userMs={answered.userMs}
                raw={answered.raw}
                canonical={current.answer ?? null}
                analysis={current.analysis ?? null}
                selfAssessed={selfAssessed}
              />
              <div className="mt-5 flex flex-wrap items-center gap-3">
                <Button variant="primary" size="lg" onClick={goNext}>
                  {isLast ? '完成本轮' : '下一题'}
                </Button>
                {prefs.showKeyboardHints ? (
                  <span className="text-[12px] text-ink/38">Enter / → 继续</span>
                ) : null}
              </div>
            </>
          ) : null}
        </Surface>

        {/* 草稿纸：`Scratchpad` 自己按视口决定"桌面下方展开 / 移动端全屏弹层"。
            移动端时它用 fixed 定位盖住视口 —— 所以放在 `Surface` 之后（DOM 顺序不影响视觉）。 */}
        {padOpen ? (
          <Suspense
            fallback={
              <p className="mt-4 px-1 text-[12px] text-ink/40" data-testid="scratchpad-loading">
                草稿纸加载中…
              </p>
            }
          >
            <Scratchpad qid={current.id} stem={current.stem} onClose={() => setPadOpen(false)} />
          </Suspense>
        ) : null}
      </main>

      <FeedbackDialog qid={current.id} open={feedbackOpen} onOpenChange={setFeedbackOpen} />
    </div>
  )
}

/** 结算页的日期行（`formatCnDate` 的轻量包装：解析失败时原样显示）。 */
function formatCnDateSafe(iso: string): string {
  const parts = iso.split('-')
  if (parts.length !== 3) return iso
  return `${parts[0]} 年 ${Number(parts[1])} 月 ${Number(parts[2])} 日`
}

/** 导出给测试：一轮答对/答错/待自评的统计口径。 */
export function summarizeRound(round: Round): { total: number; judged: number; correct: number; wrong: number } {
  const all = round.ids.map((id) => round.answers[id]).filter((x): x is SessionAnswer => Boolean(x))
  return {
    total: round.ids.length,
    judged: all.filter((a) => a.correct != null).length,
    correct: all.filter((a) => a.correct === true).length,
    wrong: all.filter((a) => a.correct === false).length,
  }
}

export type { DailySection }
