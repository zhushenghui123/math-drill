/**
 * ReviewPage.tsx —— 错题与复习（`#/review`）。两个视图共用一条排头（Stage 3，ADR-037）。
 *
 * ── 视图 A：错题本 ───────────────────────────────────────────────────────────
 * 数据 = `/m/qbank/list?wrong=true`（"错过且从没做对过"）+ `/api/attempts?days=30`
 * （30 天口径的统计）+ `/api/kp`（kid → 人话）。三个来源各管一段，**不互相推算**：
 * 错题清单只信 list 的 `wrong`，正确率只信 attempts 的 `totals`。
 * 点一行弹出 macOS Sheet 复用 `QuestionDetail`（与题库右栏同一个组件，见那边的注释）。
 *
 * ── 视图 B：SM-2 复习队列 ───────────────────────────────────────────────────
 * 到期判定与排序在 `lib/reviewQueue.ts`（纯函数，单测直接钉）。这一页只管三件事：
 * 翻面、评分、写回。写回走 Stage 2 的 `blobSync`：局部段 `cards`，`updated_at` 严格单调
 * 由引擎负责（ADR-035），**绝不碰 `attempts` 与 `settings`**。
 *
 * ⚠️ 三态纪律：`correct === null` 是**待自评**，任何地方都不许显示成"做错"（ADR-030）。
 */

import { useMemo, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { useNavigate, useSearchParams } from 'react-router-dom'
import { useHotkeys } from 'react-hotkeys-hook'
import { toast } from 'sonner'
import { Dialog } from '@base-ui/react/dialog'
import { ArrowRight, BookOpen, RotateCw, Sparkles } from 'lucide-react'
import { api, queryKeys } from '../api/client'
import type { KpItem, QbankItem } from '../api/types'
import { MathText, previewText } from '../components/math/MathText'
import { StemPreview } from '../components/math/StemPreview'
import { QuestionDetail } from '../components/qbank/QuestionDetail'
import { Badge, Button, SegmentedControl, Surface, buttonClasses } from '../components/ui'
import {
  markReviewDone,
  useBlobSync,
  useSyncSnapshot,
  type DailySection,
} from '../state/blobSync'
import { usePrefs } from '../state/prefs'
import { grade, type Sm2Rating } from '../lib/sm2'
import { buildReviewQueue, intervalHint, type ReviewQueueItem } from '../lib/reviewQueue'
import { cn } from '../lib/cn'
import { todayStr } from '../lib/dates'
import {
  fractionPct,
  subjectLabel,
  noteKindLabel,
  noteKindTone,
  attemptResultLabel,
  attemptResultTone,
  cardTypeLabel,
} from '../lib/labels'

/** 评分四档（`sm2.grade()` 的 rating；文案沿用旧控制台的 1–4 语义）。 */
const RATINGS: readonly { rating: Sm2Rating; label: string; tone: 'bad' | 'warn' | 'accent' | 'ok' }[] = [
  { rating: 1, label: '忘了', tone: 'bad' },
  { rating: 2, label: '困难', tone: 'warn' },
  { rating: 3, label: '记得', tone: 'accent' },
  { rating: 4, label: '轻松', tone: 'ok' },
]

type View = 'wrong' | 'sm2'

// ---------------------------------------------------------------- 视图 A 的零件

/** 薄弱考点胶囊：点一下按考点过滤，再点取消。 */
function WeakKidChips({
  buckets,
  titles,
  active,
  onToggle,
}: {
  buckets: readonly { kid: string; wrong: number }[]
  titles: Map<string, string>
  active: string | null
  onToggle: (kid: string | null) => void
}) {
  if (buckets.length === 0) return null
  return (
    <div className="mt-2 flex flex-wrap items-center gap-1.5">
      <span className="text-[11.5px] text-ink/40">薄弱考点</span>
      {buckets.map((bucket) => {
        const on = active === bucket.kid
        return (
          <button
            key={bucket.kid}
            type="button"
            aria-pressed={on}
            onClick={() => onToggle(on ? null : bucket.kid)}
            className={cn(
              'inline-flex items-center gap-1 rounded-full px-2.5 py-1 text-[11.5px] font-medium transition-colors duration-150',
              on ? 'bg-accent/[0.11] text-accent' : 'bg-black/[0.05] text-ink/60 hover:bg-black/[0.08]',
            )}
          >
            {titles.get(bucket.kid) ?? bucket.kid}
            <span className="tabular-nums opacity-60">{bucket.wrong}</span>
          </button>
        )
      })}
    </div>
  )
}

/** 错题本的一行。 */
function WrongRow({ item, onOpen }: { item: QbankItem; onOpen: () => void }) {
  return (
    <button
      type="button"
      onClick={onOpen}
      data-qid={item.qid}
      title={previewText(item.stem, 160) || undefined}
      className="flex w-full items-start gap-2.5 px-3.5 py-3 text-left transition-colors duration-150 ease-out hover:bg-black/[0.024]"
    >
      <span className="mt-[5px] size-2 shrink-0 rounded-full bg-bad" aria-hidden />
      <span className="min-w-0 flex-1">
        {/* ADR-038：错题本摘要同样走安全排版预览（裸 `\begin{vmatrix}` 不再露出来）；
            完整纯文本摘要作为原生 tooltip（`previewText` 保留为降级/无障碍工具）。 */}
        <StemPreview
          text={item.stem}
          maxChars={78}
          className="text-[13.5px] leading-snug font-medium text-ink"
        />
        <span className="mt-0.5 flex flex-wrap items-center gap-x-1.5 text-[11.5px] text-ink/40">
          <span>{subjectLabel(item.subject) ?? item.subject}</span>
          <span aria-hidden className="text-ink/20">·</span>
          <span className="truncate">{item.kidTitle ?? item.kid ?? '未归类'}</span>
          <span aria-hidden className="text-ink/20">·</span>
          <span className="tabular-nums">D{item.difficulty ?? '—'}</span>
          <span aria-hidden className="text-ink/20">·</span>
          <span className="tabular-nums">{item.attempts} 次</span>
          {item.lastDay ? <span className="tabular-nums">{item.lastDay}</span> : null}
          {item.hasNote ? <Badge tone="accent">有复盘</Badge> : null}
        </span>
      </span>
      <ArrowRight size={13} strokeWidth={2.2} aria-hidden className="mt-1 shrink-0 self-center text-ink/20" />
    </button>
  )
}

// ---------------------------------------------------------------- 视图 B 的零件

/** 错题卡的正面/背面（正面只有题面；背面是复盘、作答史与标准答案/解析）。
 *
 * ⚠️ 答案从 `/api/question` 取（ADR-063）—— 以前是从**今日题单**里翻，翻不到就只能写一句
 * "标准答案未在复习通道下发"（复核回件 2026-12-20 点名的第二道缝：复习卡大多是历史错题，
 * 本来就不在今天的题单里）。而且**只在翻面后才请求**（`enabled: flipped`）：
 * 正面不该有任何答案数据在页面上，连请求都不发。
 */
function MistakeCardBody({ qid, flipped }: { qid: string; flipped: boolean }) {
  const answerQuery = useQuery({
    queryKey: queryKeys.question(qid),
    queryFn: () => api.getQuestion(qid),
    enabled: flipped,
    staleTime: 30_000,
  })
  const detail = useQuery({
    queryKey: queryKeys.qbankDetail(qid),
    queryFn: () => api.qbankDetail(qid),
    staleTime: 30_000,
  })

  if (detail.isPending) return <p className="m-0 text-[13px] text-ink/40">正在读取题面…</p>
  if (!detail.data) {
    return (
      <p className="m-0 text-[13px] text-ink/55">
        题面没拿到{qid ? `（${qid}）` : ''} —— 可以直接跳过这张卡，它不影响其他复习。
      </p>
    )
  }

  const { question, attempts, notes } = detail.data

  if (!flipped) {
    return (
      <div className="grid gap-3">
        <div className="text-[16px] leading-[1.8] text-ink" data-testid="review-stem">
          <MathText text={question.stem} prose />
        </div>
        <p className="m-0 text-[12.5px] text-ink/40">先在草稿纸回忆思路，再翻面核对。</p>
      </div>
    )
  }

  return (
    <div className="grid gap-3.5">
      <div className="text-[15px] leading-[1.8] text-ink" data-testid="review-stem">
        <MathText text={question.stem} prose />
      </div>

      {attempts.length > 0 ? (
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
              >
                <span className="tabular-nums opacity-70">{attempt.day ?? '—'}</span>
                {attemptResultLabel(attempt.correct)}
              </span>
            )
          })}
        </div>
      ) : null}

      {notes.length > 0 ? (
        <ul className="m-0 grid list-none gap-2 p-0">
          {notes.map((note) => (
            <li key={note.id} className="grid gap-1.5 rounded-[12px] bg-black/[0.028] px-4 py-3">
              <div className="flex flex-wrap items-center gap-2">
                <Badge tone={noteKindTone(note.kind)}>{noteKindLabel(note.kind)}</Badge>
                <span className="text-[11.5px] text-ink/40">
                  {note.author} · {note.src} · {note.day ?? '—'}
                </span>
              </div>
              <div className="text-[14px] leading-relaxed text-ink">
                <MathText text={note.summary} />
              </div>
              {note.reason ? (
                <div className="rounded-[9px] bg-black/[0.03] px-3 py-2 text-[13px] leading-relaxed text-ink/70">
                  <span className="mr-1 text-[12px] text-ink/40">依据：</span>
                  <MathText text={note.reason} />
                </div>
              ) : null}
            </li>
          ))}
        </ul>
      ) : (
        <p className="m-0 text-[12.5px] leading-relaxed text-ink/45">
          这道题还没有 Agent 复盘。
        </p>
      )}

      {(() => {
        const answer = answerQuery.data?.question.answer ?? null
        const analysis = answerQuery.data?.question.analysis ?? ''
        if (answer || analysis) {
          return (
            <div className="grid gap-2 rounded-[13px] bg-black/[0.028] px-4 py-3.5" data-testid="review-answer">
              {answer ? (
                <div>
                  <p className="m-0 text-[11.5px] font-medium text-ink/40">标准答案</p>
                  <div className="mt-0.5 text-ink">
                    <MathText text={answer} prose />
                  </div>
                </div>
              ) : null}
              {analysis ? (
                <div>
                  <p className="m-0 text-[11.5px] font-medium text-ink/40">解析</p>
                  <div className="mt-0.5 text-ink/85">
                    <MathText text={analysis} prose />
                  </div>
                </div>
              ) : null}
            </div>
          )
        }
        if (answerQuery.isPending) {
          return <p className="m-0 text-[12.5px] text-ink/40">正在读取标准答案…</p>
        }
        return (
          <p className="m-0 text-[12.5px] leading-relaxed text-ink/45">
            {answerQuery.error
              ? '标准答案没拿到（网络或后端）—— 可以先对照上方 Agent 复盘自检。'
              : '这道题在题库里没有登记答案与解析，可对照上方 Agent 复盘自检。'}
          </p>
        )
      })()}
    </div>
  )
}

/** 知识点卡的正面/背面。 */
function KnowledgeCardBody({
  kp,
  flipped,
  stats,
  related,
  onPractice,
}: {
  kp: KpItem | null
  flipped: boolean
  stats: { n: number; wrong: number; pending: number; accuracy: number | null } | null
  related: { id: string; title: string }[]
  onPractice: () => void
}) {
  const title = kp?.title ?? kp?.id ?? '未知考点'
  if (!flipped) {
    return (
      <div className="grid gap-3">
        <div>
          <p className="m-0 text-[19px] font-semibold tracking-[-0.02em] text-ink" data-testid="review-kp-title">
            {title}
          </p>
          <p className="mt-1 mb-0 text-[12.5px] text-ink/45">
            {[kp?.subject ? subjectLabel(kp.subject) : null, kp?.chapter ?? null].filter(Boolean).join(' · ') || '—'}
          </p>
        </div>
        <p className="m-0 text-[12.5px] text-ink/40">默想该考点的核心定义、定理与常见题型，再翻面核对。</p>
      </div>
    )
  }

  return (
    <div className="grid gap-3">
      <p className="m-0 text-[19px] font-semibold tracking-[-0.02em] text-ink">{title}</p>
      <p className="m-0 text-[12.5px] text-ink/45">
        {[kp?.subject ? subjectLabel(kp.subject) : null, kp?.chapter ?? null].filter(Boolean).join(' · ') || '—'}
      </p>
      <div className="rounded-[13px] bg-black/[0.028] px-4 py-3.5 text-[13px] text-ink/70">
        {stats && stats.n > 0 ? (
          <p className="m-0 tabular-nums">
            近 30 天作答 {stats.n} 次 · 正确率 {fractionPct(stats.accuracy)} · 做错 {stats.wrong} 次 · 待自评{' '}
            {stats.pending} 次
          </p>
        ) : (
          <p className="m-0">这个考点近 30 天还没有作答记录。</p>
        )}
        {related.length > 0 ? (
          <p className="mt-1.5 mb-0">
            关联考点：{related.map((item) => item.title).join(' / ')}
          </p>
        ) : null}
      </div>
      <div>
        <Button variant="secondary" size="sm" onClick={onPractice}>
          去题库练本考点
          <ArrowRight size={13} strokeWidth={2.2} aria-hidden />
        </Button>
      </div>
    </div>
  )
}

// ---------------------------------------------------------------- 页面

export default function ReviewPage() {
  const navigate = useNavigate()
  const today = todayStr()
  const prefs = usePrefs()

  // 视图放 URL 上（`?view=sm2`）：刷新/分享/从今日页跳过来都能停在同一个视图
  const [params, setParams] = useSearchParams()
  const view: View = params.get('view') === 'sm2' ? 'sm2' : 'wrong'
  const setView = (next: View) => {
    const nextParams = new URLSearchParams(params)
    if (next === 'wrong') nextParams.delete('view')
    else nextParams.set('view', next)
    setParams(nextParams, { replace: true })
    setFlipped(false)
  }
  const [kidFilter, setKidFilter] = useState<string | null>(null)
  const [openQid, setOpenQid] = useState<string | null>(null)
  const [flipped, setFlipped] = useState(false)
  const [graded, setGraded] = useState<ReadonlySet<string>>(() => new Set<string>())

  const engine = useBlobSync()
  const snapshot = useSyncSnapshot()

  // ---- 三份查询（两个视图共用 kp / attempts）
  const kpQuery = useQuery({ queryKey: queryKeys.kp(), queryFn: () => api.getKp(), staleTime: 300_000 })
  const attemptsQuery = useQuery({
    queryKey: queryKeys.attempts({ days: 30, limit: 200 }),
    queryFn: () => api.getAttempts({ days: 30, limit: 200 }),
    staleTime: 60_000,
  })
  const wrongQuery = useQuery({
    queryKey: queryKeys.qbankList({ wrong: true, limit: 200 }),
    queryFn: () => api.qbankList({ wrong: true, limit: 200 }),
    staleTime: 60_000,
  })

  const kpById = useMemo(() => {
    const map = new Map<string, KpItem>()
    for (const item of kpQuery.data?.items ?? []) map.set(item.id, item)
    return map
  }, [kpQuery.data])

  /**
   * `kid` → 人话。
   * ⚠️ `/api/attempts` 的 `byKid` 会把 `kid` 为空的作答归进 `kid: "?"` 这一桶
   * （实测语料里 807 道 OCR 题没有 kid）。直接显示 `?` 会让人以为是渲染故障。
   */
  const kpTitleOf = (kid: string | null | undefined): string => {
    if (!kid || kid === '?') return '未归类考点'
    return kpById.get(kid)?.title ?? kid
  }

  // ---- 视图 A 的数据
  const wrongItems = wrongQuery.data?.items ?? []
  // `kidFilter === '?'` = 只看"没有 kid"的错题（与 byKid 的兜底桶同口径）
  const filteredWrong = kidFilter
    ? wrongItems.filter((item) => (kidFilter === '?' ? !item.kid : item.kid === kidFilter))
    : wrongItems
  const totals = attemptsQuery.data?.totals
  const weakKids = useMemo(() => {
    const buckets = (attemptsQuery.data?.byKid ?? []).filter((bucket) => bucket.wrong > 0)
    return [...buckets].sort((a, b) => b.wrong - a.wrong).slice(0, 8)
  }, [attemptsQuery.data])

  // ---- 视图 B 的队列
  const liveQueue = useMemo(
    () => buildReviewQueue(snapshot.data.cards, snapshot.data.cardDeck, today),
    [snapshot.data.cards, snapshot.data.cardDeck, today],
  )

  /**
   * 本轮进度**不冻结队列**，而是"实时队列 + 本轮已评集合"两个来源合并。
   *
   * 为什么不冻结（这是被截屏抓到过的假象）：评完一张卡，SM-2 就把它的 `due` 推到明天，
   * 它立刻从实时队列里消失 —— 于是"评完最后一张"时实时队列会变成空的。
   * 早先的写法是进入本轮时用 `useEffect` 冻结一份快照，但那个 effect 是**下一次提交**才跑的：
   * 如果用户在数据刚到、effect 还没跑的那一帧就评了分，快照会把"已经评过之后"的队列冻下来，
   * 界面显示成 `已评 1 / 2`（总数为 2 而不是 3）。真人几乎点不了那么快，但它确实是竞态。
   *
   * 现在的口径与时序无关：
   *   `pending`  = 实时队列里还没评过的
   *   `doneCount`= 本轮已评张数（`graded` 只增）
   *   队列空了且评过分 ⇒ 「这一轮复习做完了 已评 N / N」
   *   队列空了且没评过 ⇒ 「今天没有到期的复习卡」
   */
  const pending = useMemo(() => liveQueue.filter((item) => !graded.has(item.card.id)), [liveQueue, graded])
  const current: ReviewQueueItem | null = pending[0] ?? null
  const doneCount = graded.size
  const roundTotal = doneCount + pending.length

  const dailyReviewIds = useMemo(() => {
    const daily = snapshot.data.daily as DailySection | undefined
    return new Set<string>(Array.isArray(daily?.reviewIds) ? daily.reviewIds : [])
  }, [snapshot.data.daily])

  // ---- 评分写回（唯一的一处 cards 写入）
  const rate = (rating: Sm2Rating) => {
    if (!current) return
    const card = current.card
    const patch = grade(card, rating, today)
    engine.mutate('cards', (cards) => ({ ...cards, [card.id]: { ...card, ...patch } }))
    if (card.questionId && dailyReviewIds.has(card.questionId)) {
      engine.mutate('daily', (daily) => markReviewDone(daily as DailySection, card.questionId as string))
    }
    setGraded((prev) => new Set(prev).add(card.id))
    setFlipped(false)
    toast.success(intervalHint(patch.interval, patch.due))
  }

  // 键盘：Space 翻面；1–4 评分（翻面后才启用 —— 没看背面就评分等于瞎打分）
  useHotkeys('space', (event) => {
    event.preventDefault()
    if (current) setFlipped(true)
  }, { enabled: view === 'sm2' && Boolean(current) && !flipped })
  useHotkeys('1,2,3,4', (event) => {
    const hit = RATINGS.find((item) => String(item.rating) === event.key)
    if (hit) rate(hit.rating)
  }, { enabled: view === 'sm2' && Boolean(current) && flipped })

  const queueLabel = pending.length > 0 ? `复习队列 · ${pending.length}` : '复习队列'

  return (
    <div className="mx-auto max-w-[820px] px-5 py-8">
      {/* ---- 排头 ---- */}
      <header className="flex flex-wrap items-end justify-between gap-3">
        <div>
          <p className="m-0 text-[12.5px] font-medium text-ink/40">研数 · 复习</p>
          <h1 className="mt-1 mb-0 text-[26px] leading-[1.2] font-semibold tracking-[-0.025em] text-ink">
            错题与复习
          </h1>
        </div>
        <SegmentedControl
          options={[
            { value: 'wrong', label: '错题本' },
            { value: 'sm2', label: queueLabel },
          ]}
          value={view}
          onChange={(next) => setView(next as View)}
          ariaLabel="复习视图"
        />
      </header>

      {view === 'wrong' ? (
        <section className="mt-5" data-testid="wrong-view">
          {/* ---- 30 天概况：一行文字，不是 4 列 KPI 卡 ---- */}
          <Surface variant="group" className="px-4 py-3">
            <p className="m-0 text-[13px] tabular-nums text-ink/65">
              {totals ? (
                <>
                  近 30 天作答 <span className="font-medium text-ink">{totals.n}</span> 次
                  <span aria-hidden className="mx-1.5 text-ink/20">·</span>
                  正确率 <span className="font-medium text-ink">{fractionPct(totals.accuracy)}</span>
                  <span aria-hidden className="mx-1.5 text-ink/20">·</span>
                  待自评 <span className="font-medium text-ink">{totals.pending}</span> 次
                  <span aria-hidden className="mx-1.5 text-ink/20">·</span>
                  待攻克错题 <span className="font-medium text-ink">{wrongItems.length}</span> 题
                </>
              ) : (
                '正在汇总近 30 天作答…'
              )}
            </p>
            <WeakKidChips
              buckets={weakKids}
              titles={new Map([...kpById].map(([id, item]) => [id, item.title ?? id]))}
              active={kidFilter}
              onToggle={setKidFilter}
            />
          </Surface>

          {wrongQuery.isPending ? (
            <p className="mt-4 mb-0 text-[13px] text-ink/40">正在读取错题…</p>
          ) : filteredWrong.length === 0 ? (
            <Surface variant="group" className="mt-3 px-5 py-7 text-center">
              <Sparkles size={22} strokeWidth={1.4} aria-hidden className="mx-auto text-ok/50" />
              <p className="mt-2.5 mb-0 text-[14px] text-ink/60">
                {kidFilter ? '这个考点下没有未攻克的错题' : '当前没有未攻克的错题'}
              </p>
              <div className="mt-3.5 flex flex-wrap justify-center gap-2">
                {kidFilter ? (
                  <Button size="sm" onClick={() => setKidFilter(null)}>
                    看清全部错题
                  </Button>
                ) : null}
                <Button variant="primary" size="sm" onClick={() => navigate('/drill')}>
                  去今日练题
                </Button>
              </div>
            </Surface>
          ) : (
            <Surface variant="group" className="mt-3 overflow-hidden">
              <ul className="m-0 list-none p-0">
                {filteredWrong.map((item, index) => (
                  <li key={item.qid} className="m-0 p-0">
                    <WrongRow item={item} onOpen={() => setOpenQid(item.qid)} />
                    {index === filteredWrong.length - 1 ? null : (
                      <div className="ml-[26px] h-px bg-black/[0.06]" aria-hidden />
                    )}
                  </li>
                ))}
              </ul>
            </Surface>
          )}
        </section>
      ) : (
        <section className="mt-5" data-testid="sm2-view">
          {liveQueue.length === 0 && doneCount === 0 ? (
            <Surface variant="sheet" className="px-6 py-12 text-center">
              <Sparkles size={26} strokeWidth={1.4} aria-hidden className="mx-auto text-ok/50" />
              <p className="mt-3 mb-0 text-[15px] font-medium text-ink">今天没有到期的复习卡</p>
              <p className="mt-1.5 mb-0 text-[13px] text-ink/50">
                到期由 SM-2 调度（答错的题当天进队列）。错题与知识点卡都会在这里出现。
              </p>
              <div className="mt-4 flex flex-wrap justify-center gap-2">
                <Button size="sm" onClick={() => navigate('/')}>
                  返回今日
                </Button>
                <Button size="sm" variant="ghost" onClick={() => navigate('/tree')}>
                  去知识树
                </Button>
              </div>
            </Surface>
          ) : !current ? (
            <Surface variant="sheet" className="px-6 py-12 text-center">
              <Sparkles size={26} strokeWidth={1.4} aria-hidden className="mx-auto text-ok/50" />
              <p className="mt-3 mb-0 text-[15px] font-medium text-ink">这一轮复习做完了</p>
              <p className="mt-1.5 mb-0 text-[13px] tabular-nums text-ink/50">
                已评 {doneCount} / {roundTotal} 张
              </p>
              <div className="mt-4 flex flex-wrap justify-center gap-2">
                <Button variant="primary" size="sm" onClick={() => navigate('/')}>
                  返回今日
                </Button>
                <Button size="sm" onClick={() => navigate('/tree')}>
                  去知识树
                </Button>
              </div>
            </Surface>
          ) : (
            <div className="mx-auto max-w-[720px]">
              <div className="mb-2 flex items-center justify-between gap-3">
                <div className="flex items-center gap-2">
                  <Badge tone="neutral">{cardTypeLabel(current.card.type)}</Badge>
                  <span className="text-[12px] tabular-nums text-ink/45">
                    已评 {doneCount} / {roundTotal}
                  </span>
                </div>
                <span className="text-[12px] tabular-nums text-ink/40">
                  到期 {current.card.due}
                  {current.card.lastReview ? ` · 上次 ${current.card.lastReview}` : ''}
                </span>
              </div>
              <div className="progress-rule mb-3 rounded-full">
                <span style={{ width: `${roundTotal ? Math.round((doneCount / roundTotal) * 100) : 0}%` }} />
              </div>

              <Surface variant="sheet" className="px-6 py-6 md:px-8 md:py-7">
                {current.kind === 'mistake' && current.card.questionId ? (
                  <MistakeCardBody qid={current.card.questionId} flipped={flipped} />
                ) : current.kind === 'deck' ? (
                  <div className="grid gap-3" data-testid="review-deck">
                    <div className="text-[16px] leading-[1.8] text-ink">
                      <MathText text={current.deckCard?.front ?? ''} prose />
                    </div>
                    {flipped ? (
                      <div className="rounded-[13px] bg-black/[0.028] px-4 py-3.5 text-[14px] leading-relaxed text-ink/85">
                        <MathText text={current.deckCard?.back ?? '（这张卡没有背面）'} prose />
                      </div>
                    ) : null}
                  </div>
                ) : (
                  <KnowledgeCardBody
                    kp={current.card.knowledgeId ? (kpById.get(current.card.knowledgeId) ?? null) : null}
                    flipped={flipped}
                    stats={
                      (attemptsQuery.data?.byKid ?? []).find((bucket) => bucket.kid === current.card.knowledgeId) ?? null
                    }
                    related={(kpById.get(current.card.knowledgeId ?? '')?.related ?? '')
                      .split(',')
                      .map((id) => id.trim())
                      .filter(Boolean)
                      .map((id) => ({ id, title: kpTitleOf(id) }))}
                    onPractice={() =>
                      navigate(`/qbank?kid=${encodeURIComponent(current.card.knowledgeId ?? '')}`)
                    }
                  />
                )}

                <div className="mt-5 border-t border-black/[0.06] pt-4">
                  {flipped ? (
                    <div className="grid gap-2">
                      <div className="flex flex-wrap items-center gap-1.5">
                        {RATINGS.map((item) => (
                          <button
                            key={item.rating}
                            type="button"
                            aria-label={`评分 ${item.rating} ${item.label}`}
                            onClick={() => rate(item.rating)}
                            className={cn(
                              // 44px 触控靶面（SM-2 四档评分是手机上最常点的一组按钮）
                              'inline-flex min-h-[44px] items-center gap-1.5 rounded-[10px] px-3.5 py-2 text-[13px] font-medium',
                              'ring-1 transition-[background-color,box-shadow,transform] duration-150 ease-out active:scale-[0.98]',
                              item.tone === 'bad' && 'bg-bad/[0.07] text-bad ring-bad/20 hover:bg-bad/[0.11]',
                              item.tone === 'warn' && 'bg-[#FF9500]/[0.12] text-warn ring-[#FF9500]/25 hover:bg-[#FF9500]/[0.18]',
                              item.tone === 'accent' && 'bg-accent/[0.08] text-accent ring-accent/25 hover:bg-accent/[0.13]',
                              item.tone === 'ok' && 'bg-ok/[0.08] text-ok ring-ok/25 hover:bg-ok/[0.13]',
                            )}
                          >
                            <span className="tabular-nums opacity-60">{item.rating}</span>
                            {item.label}
                          </button>
                        ))}
                      </div>
                      {prefs.showKeyboardHints ? (
                        <p className="m-0 text-[11.5px] text-ink/38">快捷键：1 忘了 · 2 困难 · 3 记得 · 4 轻松</p>
                      ) : null}
                    </div>
                  ) : (
                    <div className="flex flex-wrap items-center gap-2.5">
                      <Button variant="primary" onClick={() => setFlipped(true)}>
                        翻面查看
                      </Button>
                      {prefs.showKeyboardHints ? (
                        <span className="text-[11.5px] text-ink/38">快捷键：Space</span>
                      ) : null}
                    </div>
                  )}
                </div>
              </Surface>
            </div>
          )}
        </section>
      )}

      {/* ---- 错题详情 Sheet（复用题库的 QuestionDetail） ---- */}
      <Dialog.Root open={Boolean(openQid)} onOpenChange={(open) => (open ? null : setOpenQid(null))}>
        <Dialog.Portal>
          <Dialog.Backdrop
            className={cn(
              'popup-backdrop',
              'transition-opacity duration-150 ease-out',
              'data-[starting-style]:opacity-0 data-[ending-style]:opacity-0',
            )}
          />
          <Dialog.Popup
            className={cn(
              'fixed top-1/2 left-1/2 z-50 -translate-x-1/2 -translate-y-1/2',
              'max-h-[86dvh] w-[min(48rem,calc(100vw-2rem))] overflow-y-auto rounded-[16px]',
              'bg-white/95 p-4 backdrop-blur-xl ring-1 ring-black/[0.08] shadow-[var(--mac-shadow-dialog)]',
              'transition-[opacity,scale] duration-150 ease-out',
              'data-[starting-style]:scale-95 data-[starting-style]:opacity-0',
              'data-[ending-style]:scale-95 data-[ending-style]:opacity-0',
            )}
          >
            <div className="mb-2 flex items-start justify-between gap-3 px-1">
              <div>
                <Dialog.Title className="m-0 text-[15px] font-semibold tracking-[-0.01em] text-ink">
                  错题详情
                </Dialog.Title>
                <Dialog.Description className="mt-0.5 mb-0 text-[12px] text-ink/45">
                  题面、历史作答与 Agent 复盘（不剧透答案）
                </Dialog.Description>
              </div>
              <Dialog.Close className={buttonClasses({ variant: 'ghost', size: 'sm' })}>关闭</Dialog.Close>
            </div>
            {openQid ? (
              <QuestionDetail
                key={openQid}
                qid={openQid}
                onOpenInQbank={() => {
                  const target = openQid
                  setOpenQid(null)
                  navigate(`/qbank?qid=${encodeURIComponent(target)}`)
                }}
              />
            ) : null}
          </Dialog.Popup>
        </Dialog.Portal>
      </Dialog.Root>

      {pending.length > 0 && view === 'wrong' ? (
        <p className="mt-4 mb-0 flex items-center gap-2 text-[12.5px] text-ink/45">
          <BookOpen size={13} strokeWidth={1.9} aria-hidden />
          今天有 {pending.length} 张到期卡片 —
          <button type="button" className="font-medium text-accent hover:underline" onClick={() => setView('sm2')}>
            去复习
          </button>
        </p>
      ) : null}

      {snapshot.pending.length > 0 ? (
        <p className="mt-3 mb-0 flex items-center gap-1.5 text-[11.5px] text-ink/35">
          <RotateCw size={11} strokeWidth={2} aria-hidden className="animate-none" />
          正在同步（{snapshot.pending.join(' / ')}）…
        </p>
      ) : null}
    </div>
  )
}
