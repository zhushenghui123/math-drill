/**
 * TodayPage.tsx —— 今日工作台（`#/`）。视觉语汇：Things 3 / Apple 备忘录（ADR-036）。
 *
 * 目标（照这个验收）：**像一张干净的原生待办清单**，5 秒内看清今天做什么，一键开刷。
 * 因此：
 *   · **单栏居中阅读宽**（740px），没有左右双栏 dashboard、没有 4 宫格 KPI 方块；
 *   · 排头**没有底部分割线**，靠留白呼吸；元数据是**一行纯文字**，不做指标卡；
 *   · 题单是 **Inset Grouped 圆角分组列表**：行与行之间是**内缩发丝线**（不画到容器边缘），
 *     行内悬停极淡、右侧一个几乎看不见的 chevron —— 这三样是 macOS/iOS 分组的标志；
 *   · 题单来源是**柔润提示条**（Agent 排的题给极浅系统蓝底），不是彩色横幅、也不是左竖线引言。
 *
 * 数据真值（三处，各有出处，不要混）：
 *   ① `GET /api/daily` 的 `questions` —— 今天该做哪些题（**顺序即题单顺序**，ADR-027）；
 *   ② `GET /api/daily` 的 `plan` —— 这份题单是谁排的、第几版；
 *   ③ `blob.daily.quizDoneIds` —— 今天做了哪几题（客户端账本，`reconcileDaily()` 对齐）。
 * 进度 = ①的 `done` ∪ ③ ∪ 本次会话已判过的题（`sessionAnswers`）的并集。
 */

import { useEffect, useMemo } from 'react'
import { useQuery } from '@tanstack/react-query'
import { Link, useNavigate } from 'react-router-dom'
import { ArrowRight, ChevronRight, ListChecks, RotateCcw, TriangleAlert } from 'lucide-react'
import { api, ApiError, queryKeys } from '../api/client'
import type { BlobSection, DailyQuestion } from '../api/types'
import { previewText } from '../components/math/MathText'
import { StemPreview } from '../components/math/StemPreview'
import { Button, Surface } from '../components/ui'
import {
  reconcileDaily,
  questionIds,
  useBlobSync,
  useSyncSnapshot,
  type DailySection,
} from '../state/blobSync'
import { useSessionAnswers } from '../state/sessionAnswers'
import { usePrefs } from '../state/prefs'
import { daysUntil, formatCnDate, todayStr } from '../lib/dates'
import { calcStreak, type CheckinMap } from '../lib/checkins'
import { ANSWER_TYPE_LABEL, difficultyLabel, questionTypeLabel, subjectLabel } from '../lib/labels'

type RowStatus = 'none' | 'ok' | 'bad'

/**
 * 状态标记。三档的**分量刻意不同**：
 *   `ok`   —— 实心绿底白勾（完成值得一个实心圆，这是唯一"庆祝"的地方）；
 *   `bad`  —— 淡红底红叉（错题是**待办**，不是警报，不该比已完成更响）；
 *   `none` —— 空心灰环。
 */
function StatusMark({ status }: { status: RowStatus }) {
  if (status === 'ok') {
    return (
      <span
        className="mt-[2px] inline-flex size-[15px] shrink-0 items-center justify-center rounded-full bg-ok text-white"
        aria-label="已做对"
        title="已做对"
      >
        <svg viewBox="0 0 10 10" width="8" height="8" aria-hidden>
          <path d="M1.2 5.3 L3.9 8 L8.8 1.7" fill="none" stroke="currentColor" strokeWidth="1.9" />
        </svg>
      </span>
    )
  }
  if (status === 'bad') {
    return (
      <span
        className="mt-[2px] inline-flex size-[15px] shrink-0 items-center justify-center rounded-full bg-bad/[0.12] text-bad ring-1 ring-bad/25"
        aria-label="做错"
        title="做错"
      >
        <svg viewBox="0 0 10 10" width="7" height="7" aria-hidden>
          <path d="M1.6 1.6 L8.4 8.4 M8.4 1.6 L1.6 8.4" fill="none" stroke="currentColor" strokeWidth="1.8" />
        </svg>
      </span>
    )
  }
  return (
    <span
      className="mt-[2px] inline-block size-[15px] shrink-0 rounded-full ring-1 ring-black/15"
      aria-label="未做"
      title="未做"
    />
  )
}

/** 一行题目的元数据（`12px` 第三档字色、`·` 分隔）。 */
function MetaLine({ question }: { question: DailyQuestion }) {
  const parts = [
    subjectLabel(question.subject),
    question.kidTitle ?? null,
    questionTypeLabel(question.type),
    ANSWER_TYPE_LABEL[question.answerType] ?? null,
    difficultyLabel(question.difficulty),
  ].filter((part): part is string => Boolean(part))
  return <span className="mt-0.5 block truncate text-[12px] text-ink/42">{parts.join(' · ')}</span>
}

export default function TodayPage() {
  const navigate = useNavigate()
  const engine = useBlobSync()
  const snapshot = useSyncSnapshot()
  const session = useSessionAnswers()
  const prefs = usePrefs()
  const today = todayStr()

  // ADR-071：`exam` 进 queryKey 与请求 —— 换了考试范围就立刻重新排一份（否则缓存里
  // 还是上一个轨道的题单，症状是"我在设置里改成数二了，今日题单还是概率论"）。
  const dailyQuery = useQuery({
    queryKey: queryKeys.daily(prefs.examTrack),
    queryFn: () => api.getDaily(prefs.examTrack),
    staleTime: 60_000,
  })

  const questions = dailyQuery.data?.questions ?? []
  const plan = dailyQuery.data?.plan ?? null

  // ---- 今日账本对齐（ADR-027）：只有"跨天"或"题单版本变了"才需要上行
  const reconciled = useMemo(
    () => reconcileDaily(snapshot.data.daily as BlobSection | undefined, plan, questionIds(questions), today),
    [snapshot.data.daily, plan, questions, today],
  )

  useEffect(() => {
    if (!dailyQuery.data) return
    if (!reconciled.changed) return
    engine.mutate('daily', () => reconciled.daily)
  }, [dailyQuery.data, reconciled, engine])

  const daily = reconciled.daily
  const doneIds = useMemo(() => {
    const set = new Set<string>(daily.quizDoneIds ?? [])
    for (const question of questions) if (question.done) set.add(question.id)
    for (const qid of Object.keys(session)) set.add(qid)
    return set
  }, [daily.quizDoneIds, questions, session])

  const statusOf = (question: DailyQuestion): RowStatus => {
    const answered = session[question.id]
    if (answered) {
      if (answered.correct === false) return 'bad'
      if (answered.correct === true) return 'ok'
      return 'none' // 待自评：既不算对也不算错
    }
    if (question.wrong) return 'bad'
    if (question.done || doneIds.has(question.id)) return 'ok'
    return 'none'
  }

  const doneCount = questions.filter((question) => doneIds.has(question.id)).length
  const wrongIds = questions.filter((question) => statusOf(question) === 'bad').map((question) => question.id)
  const firstUndoneIndex = questions.findIndex((question) => !doneIds.has(question.id))
  const allDone = questions.length > 0 && firstUndoneIndex < 0

  const streak = calcStreak(snapshot.data.checkins as CheckinMap | undefined, today)
  // ⚠️ 考试日期优先读**本机偏好**（ADR-037）：`settings` 段是 `server_authoritative`，
  //    用户在设置页改的日期只能存本机，所以这里必须读 prefs。`usePrefs()` 内部已经做了
  //    "本机未设过 ⇒ 回落 `blob.settings`"的合并，所以不需要再读一次 settings。
  const examDate = prefs.examDate || null
  const left = examDate ? daysUntil(examDate, today) : null

  // ---- 异常态
  const unauthorized = dailyQuery.error instanceof ApiError && dailyQuery.error.kind === 'unauthorized'
  const fatalError = dailyQuery.error && !unauthorized ? dailyQuery.error : null

  const meta = [
    left !== null && left >= 0 ? `距考研 ${left} 天` : null,
    left !== null && left < 0 ? '考试日期已过' : null,
    `连续打卡 ${streak} 天`,
    `今日进度 ${doneCount} / ${questions.length} 题`,
  ].filter((part): part is string => Boolean(part))

  return (
    <div className="mx-auto max-w-[740px] px-5 py-9">
      {/* ---- 排头：左标题 / 右主操作，**没有底部分割线** ---- */}
      <header className="flex items-start justify-between gap-4">
        <div className="min-w-0">
          <p className="m-0 text-[12.5px] font-medium tabular-nums text-ink/40">{formatCnDate(today)}</p>
          <h1 className="mt-1 mb-0 text-[26px] leading-[1.2] font-semibold tracking-[-0.025em] text-ink">
            今日练题
          </h1>
          <p className="mt-2 mb-0 flex flex-wrap items-baseline gap-x-2 text-[13px] tabular-nums text-ink/52">
            {meta.map((part, index) => (
              <span key={part} className="flex items-baseline gap-2">
                {index > 0 ? <span aria-hidden className="text-ink/20">·</span> : null}
                {part}
              </span>
            ))}
          </p>
        </div>

        {questions.length === 0 ? null : (
          <div className="flex shrink-0 flex-col items-end gap-1.5 pt-1">
            {allDone ? (
              <div className="flex flex-wrap items-center justify-end gap-2">
                {wrongIds.length > 0 ? (
                  <Button
                    size="sm"
                    onClick={() => navigate(`/drill?qid=${encodeURIComponent(wrongIds[0] ?? '')}`)}
                  >
                    重练错题 {wrongIds.length}
                  </Button>
                ) : null}
                <Button size="md" onClick={() => navigate('/drill')}>
                  回顾今日题单
                </Button>
              </div>
            ) : (
              <>
                <Button variant="primary" onClick={() => navigate('/drill')}>
                  {doneCount > 0 ? `继续第 ${firstUndoneIndex + 1} 题` : '开始今日练题'}
                  <ArrowRight size={14} strokeWidth={2} aria-hidden />
                </Button>
                <span className="text-[11.5px] tabular-nums text-ink/38">
                  还剩 {questions.length - doneCount} 题
                </span>
              </>
            )}
          </div>
        )}
      </header>

      {/* ---- 未登录：柔润琥珀提示卡（不是红色报错块） ---- */}
      {unauthorized ? (
        <section className="verdict-card mt-6" data-tone="warn">
          <p className="m-0 flex items-center gap-2 text-[14px] font-semibold text-warn">
            <TriangleAlert size={15} strokeWidth={1.9} aria-hidden />
            还没有登录会话
          </p>
          <p className="mt-2 mb-0 text-[13px] leading-relaxed text-ink/60">
            控制台用一张 <code>HttpOnly</code> 会话 cookie 认人。在本机浏览器里访问一次
            <code> /setup?t=&lt;token&gt;</code> 换到这张 cookie（token 在服务器上的
            <code> MATH_DRILL_TOKEN_FILE</code> 里），回来点下面的按钮重新检测即可。
          </p>
          <div className="mt-3">
            <Button size="sm" onClick={() => void dailyQuery.refetch()}>
              <RotateCcw size={13} strokeWidth={1.9} aria-hidden />
              重新检测
            </Button>
          </div>
        </section>
      ) : null}

      {fatalError ? (
        <section className="verdict-card mt-6" data-tone="bad">
          <p className="m-0 text-[14px] font-semibold text-bad">题单没拿到</p>
          <p className="mt-2 mb-0 text-[13px] leading-relaxed text-ink/60">
            {fatalError instanceof Error ? fatalError.message : String(fatalError)}
          </p>
          <div className="mt-3">
            <Button size="sm" onClick={() => void dailyQuery.refetch()}>
              重试
            </Button>
          </div>
        </section>
      ) : null}

      {/* ---- 加载态：安静的灰条（不放闪烁骨骼屏 —— 闪烁是另一种廉价感） ---- */}
      {dailyQuery.isPending ? (
        <Surface variant="group" className="mt-7 overflow-hidden" aria-busy="true">
          {[0, 1, 2].map((row) => (
            <div key={row} className="flex items-center gap-3.5 px-4 py-3.5">
              <span className="size-[15px] shrink-0 rounded-full bg-black/[0.06]" />
              <span className="h-3.5 w-[58%] rounded-[4px] bg-black/[0.05]" />
            </div>
          ))}
          <p className="m-0 px-4 pt-1 pb-3 text-[12px] text-ink/38">正在读取今日题单…</p>
        </Surface>
      ) : null}

      {!dailyQuery.isPending && !unauthorized && !fatalError ? (
        <>
          {/* ---- 题单来源：柔润提示条（Agent 排定 = 极浅系统蓝） ---- */}
          <div className="plan-note mt-6" data-source={plan?.active ? 'agent' : 'default'}>
            {plan?.active ? (
              <ListChecks size={15} strokeWidth={1.9} aria-hidden className="mt-[3px] shrink-0 text-accent" />
            ) : null}
            <div className="min-w-0">
              {plan?.active ? (
                <>
                  <p className="m-0 flex flex-wrap items-baseline gap-x-1.5 text-[13px] font-medium text-ink">
                    Agent 今日题单
                    <span className="tabular-nums text-[12px] font-normal text-ink/45">
                      v{plan.revision} · {plan.count} 题
                    </span>
                  </p>
                  {plan.rationale ? (
                    <p className="mt-1 mb-0 text-[12.5px] leading-relaxed text-ink/55">“{plan.rationale}”</p>
                  ) : null}
                </>
              ) : (
                <p className="m-0 text-[13px]">
                  系统默认题单
                  <span className="ml-1.5 text-ink/45">（Agent 今日未排题）</span>
                </p>
              )}
            </div>
          </div>

          {/* ---- 题单：Inset Grouped 分组列表 ---- */}
          {questions.length === 0 ? (
            <Surface variant="group" className="mt-5 px-5 py-6">
              <p className="m-0 text-[14px] leading-relaxed text-ink/60">
                今天没有可练的题。可能是题库还没导入，或者练习池被"未审核"过滤空了。
              </p>
              <p className="mt-3 mb-0">
                <Link to="/qbank" className="inline-flex items-center gap-1 text-[13px] font-medium text-accent">
                  去题库看看
                  <ChevronRight size={13} strokeWidth={2.2} aria-hidden />
                </Link>
              </p>
            </Surface>
          ) : (
            <section className="mt-6">
              <p className="mx-1 mb-2 flex items-baseline justify-between text-[12px] font-medium text-ink/40">
                <span>今日题单</span>
                <span className="tabular-nums">{questions.length} 题</span>
              </p>
              <Surface variant="group" className="overflow-hidden">
                <ol className="m-0 list-none p-0">
                  {questions.map((question, index) => (
                    <li key={question.id} className="m-0 p-0">
                      <Link
                        to={`/drill?qid=${encodeURIComponent(question.id)}`}
                        className="flex items-start gap-3.5 px-4 py-3.5 text-ink no-underline transition-colors duration-150 ease-out hover:bg-black/[0.024]"
                        aria-label={`第 ${index + 1} 题：${previewText(question.stem, 40)}`}
                      >
                        <StatusMark status={statusOf(question)} />
                        <span className="min-w-0 flex-1">
                          {/* 摘要由 `<StemPreview>` 输出**安全排版预览**（ADR-038）：
                              `\begin{vmatrix}…` 这类块级源码换成 `[行列式]`、行内公式真排版、
                              公式段绝不从中间劈开；两行截断由 CSS 兜底。
                              纯文本摘要仍由 `previewText` 提供给 aria-label（见上面的 Link）。 */}
                          <span className="flex items-start gap-2 text-[14.5px] leading-snug font-medium text-ink">
                            <span className="shrink-0 text-[12px] leading-[1.7] font-normal tabular-nums text-ink/30">
                              {String(index + 1).padStart(2, '0')}
                            </span>
                            <StemPreview text={question.stem} maxChars={76} className="min-w-0 flex-1" />
                          </span>
                          <MetaLine question={question} />
                          {question.planReason ? (
                            <span className="mt-1 block truncate text-[12px] text-ink/38">
                              选入理由：{question.planReason}
                            </span>
                          ) : null}
                        </span>
                        <ChevronRight size={15} strokeWidth={2.2} aria-hidden className="shrink-0 self-center text-ink/20" />
                      </Link>
                      {/* 内缩发丝线：`px-4`(16) + 状态标记(15) + `gap-3.5`(14) = 44px 对齐文字左缘 */}
                      {index === questions.length - 1 ? null : (
                        <div className="ml-[44px] h-px bg-black/[0.06]" aria-hidden />
                      )}
                    </li>
                  ))}
                </ol>
              </Surface>
            </section>
          )}
        </>
      ) : null}
    </div>
  )
}

export type { DailySection }
