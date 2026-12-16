/**
 * TreePage.tsx —— 知识树（`#/tree`）。68 个考点的地图（Stage 3，ADR-037）。
 *
 * ── 三条纪律 ────────────────────────────────────────────────────────────────
 * ① **章节顺序 = `/api/kp` 的返回顺序**（服务端 `list_kp()` 是 `ORDER BY id`，
 *    所以「第八章」天然排在「第十八章」前面）。这里**只按出现顺序分组，绝不 sort** ——
 *    按中文字典序排会把第八章排到第十八章后面，是这类页面最经典的自伤。
 * ② **考试范围过滤在客户端做**（`kp.exam` → `examMatches`），因为它只影响"显示哪些考点"，
 *    不影响任何服务端数据。范围本身来自本机偏好 `usePrefs()`（ADR-037）。
 * ③ 题量 / 掌握度来自 `qbankList({limit: 1})`：`groups` 与 `subjects` 恒为**全量聚合**
 *    （`limit` 只切 `items`），所以拉 1 条题就够拿到 19 个章、68 个考点的真实覆盖率 ——
 *    这是本页"零多余流量"的关键。
 */

import { useMemo, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { useNavigate } from 'react-router-dom'
import { toast } from 'sonner'
import { ChevronRight, GraduationCap, Plus, Search } from 'lucide-react'
import { api, queryKeys } from '../api/client'
import type { KpItem } from '../api/types'
import { Badge, Button, SegmentedControl, Surface } from '../components/ui'
import { useBlobSync, useSyncSnapshot } from '../state/blobSync'
import { EXAM_TRACK_LABEL, examMatches, usePrefs } from '../state/prefs'
import { newCard, type CardMap } from '../lib/sm2'
import { cn } from '../lib/cn'
import { SUBJECT_LABEL, fractionPct, subjectLabel } from '../lib/labels'

/** 学科顺序固定（`kp.subject` 的三个取值，与旧控制台一致）。 */
const SUBJECTS = ['calculus', 'linear', 'prob'] as const
type Subject = (typeof SUBJECTS)[number]

/** 默认展开前几章（其余折叠，避免一屏 19 章全铺开）。 */
const DEFAULT_EXPANDED = 2

export interface ChapterGroup {
  chapter: string
  subject: string
  items: KpItem[]
}

/**
 * 按**出现顺序**把考点分组到章（不排序）。
 *
 * 用 `Map` 而不是"先 unique 再排序"：`Map` 的插入顺序就是 `/api/kp` 的顺序，
 * 这一条是本页最容易被后来的维护者"顺手优化成 sort"的地方，所以单独抽出来并有单测钉住。
 */
export function groupChapters(items: readonly KpItem[]): ChapterGroup[] {
  const groups: ChapterGroup[] = []
  const index = new Map<string, ChapterGroup>()
  for (const item of items) {
    const chapter = item.chapter ?? '未归类'
    let group = index.get(chapter)
    if (!group) {
      group = { chapter, subject: item.subject ?? 'unknown', items: [] }
      index.set(chapter, group)
      groups.push(group)
    }
    group.items.push(item)
  }
  return groups
}

/** 某个考点是否已经在 SM-2 队列里（有 `knowledge` 类型的卡）。 */
export function hasKnowledgeCard(cards: unknown, kid: string): boolean {
  if (!cards || typeof cards !== 'object' || Array.isArray(cards)) return false
  return Object.values(cards as CardMap).some(
    (card) => card && card.type === 'knowledge' && card.knowledgeId === kid,
  )
}

/** 考点状态：已入复习（绿）/ 练习中（蓝）/ 未开始（空心）。 */
function KidDot({ state }: { state: 'review' | 'practising' | 'none' }) {
  if (state === 'review') return <span className="mt-[6px] size-2 shrink-0 rounded-full bg-ok" aria-label="已入复习" />
  if (state === 'practising')
    return <span className="mt-[6px] size-2 shrink-0 rounded-full bg-accent/70" aria-label="练习中" />
  return <span className="mt-[6px] size-2 shrink-0 rounded-full ring-1 ring-black/20" aria-label="未开始" />
}

export default function TreePage() {
  const navigate = useNavigate()
  const prefs = usePrefs()
  const engine = useBlobSync()
  const snapshot = useSyncSnapshot()

  const [subject, setSubject] = useState<Subject>('calculus')
  const [query, setQuery] = useState('')
  /** 每章的展开状态**显式覆盖**（不传 = 按默认：前两章展开，搜索时全展开）。 */
  const [overrides, setOverrides] = useState<Record<string, boolean>>({})

  const kpQuery = useQuery({ queryKey: queryKeys.kp(), queryFn: () => api.getKp(), staleTime: 300_000 })
  const qbankQuery = useQuery({
    queryKey: queryKeys.qbankList({ limit: 1 }),
    queryFn: () => api.qbankList({ limit: 1 }),
    staleTime: 120_000,
  })
  const attemptsQuery = useQuery({
    queryKey: queryKeys.attempts({ days: 365, limit: 200 }),
    queryFn: () => api.getAttempts({ days: 365, limit: 200 }),
    staleTime: 120_000,
  })

  // ---- 考试范围过滤（math2 / math3 会整片滤掉只属于数一数三的考点）
  const scoped = useMemo(() => {
    const items = kpQuery.data?.items ?? []
    return items.filter((item) => examMatches(item.exam, prefs.examTrack))
  }, [kpQuery.data, prefs.examTrack])

  const bySubject = useMemo(() => scoped.filter((item) => item.subject === subject), [scoped, subject])

  const searching = query.trim().length > 0
  const matched = useMemo(() => {
    if (!searching) return bySubject
    const needle = query.trim().toLowerCase()
    return bySubject.filter(
      (item) =>
        (item.title ?? '').toLowerCase().includes(needle) ||
        (item.chapter ?? '').toLowerCase().includes(needle) ||
        item.id.toLowerCase().includes(needle),
    )
  }, [bySubject, query, searching])

  const chapters = useMemo(() => groupChapters(matched), [matched])

  // ---- 聚合：章节覆盖率来自 qbankList.groups（全量），考点题量来自 group.kids
  const groupsByChapter = useMemo(() => {
    const map = new Map<string, { total: number; done: number; score: number; kids: Map<string, number> }>()
    for (const group of qbankQuery.data?.groups ?? []) {
      const kids = new Map<string, number>()
      for (const kid of group.kids) kids.set(kid.kid, kid.total)
      map.set(group.chapter, {
        total: group.total,
        done: group.done,
        score: group.score,
        kids,
      })
    }
    return map
  }, [qbankQuery.data])

  const statsByKid = useMemo(() => {
    const map = new Map<string, { n: number; accuracy: number | null }>()
    for (const bucket of attemptsQuery.data?.byKid ?? []) {
      map.set(bucket.kid, { n: bucket.n, accuracy: bucket.accuracy })
    }
    return map
  }, [attemptsQuery.data])

  const cards = snapshot.data.cards

  const toggleChapter = (chapter: string, expanded: boolean) => {
    setOverrides((prev) => ({ ...prev, [chapter]: !expanded }))
  }

  const addToReview = (item: KpItem) => {
    if (hasKnowledgeCard(cards, item.id)) return
    const card = newCard(item.id, null, 'knowledge')
    engine.mutate('cards', (current) => ({ ...current, [card.id]: card }))
    toast.success('已加入 SM-2 复习队列')
  }

  const emptyForTrack = bySubject.length === 0 && scoped.length > 0

  return (
    <div className="mx-auto max-w-[820px] px-5 py-8">
      <header className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <p className="m-0 text-[12.5px] font-medium text-ink/40">研数 · 地图</p>
          <h1 className="mt-1 mb-0 text-[26px] leading-[1.2] font-semibold tracking-[-0.025em] text-ink">
            知识树
          </h1>
        </div>
        <div className="flex items-center gap-2 pt-1">
          <span className="text-[11.5px] text-ink/40">考试范围</span>
          <button
            type="button"
            onClick={() => navigate('/settings')}
            className="rounded-full bg-accent/[0.09] px-2.5 py-1 text-[11.5px] font-medium text-accent transition-colors hover:bg-accent/[0.14]"
            title="去设置页切换考试范围"
          >
            {EXAM_TRACK_LABEL[prefs.examTrack]}
          </button>
        </div>
      </header>

      <div className="mt-4 flex flex-wrap items-center gap-2">
        <SegmentedControl
          options={SUBJECTS.map((id) => ({ value: id, label: SUBJECT_LABEL[id] ?? id }))}
          value={subject}
          onChange={(next) => setSubject(next as Subject)}
          ariaLabel="学科"
        />
        <div className="flex h-8 min-w-[12rem] flex-1 items-center gap-1.5 rounded-[8px] bg-black/[0.045] px-2.5">
          <Search size={13} strokeWidth={2} aria-hidden className="shrink-0 text-ink/35" />
          <input
            className="min-w-0 flex-1 bg-transparent text-[12.5px] text-ink outline-none placeholder:text-ink/35"
            placeholder="搜考点或章名"
            aria-label="搜考点"
            value={query}
            onChange={(event) => setQuery(event.target.value)}
          />
        </div>
      </div>

      {kpQuery.isPending ? (
        <p className="mt-6 mb-0 text-[13px] text-ink/40">正在读取考点…</p>
      ) : emptyForTrack ? (
        <Surface variant="group" className="mt-5 px-5 py-6">
          <p className="m-0 flex items-center gap-2 text-[14px] text-ink/70">
            <GraduationCap size={15} strokeWidth={1.9} aria-hidden className="text-ink/40" />
            {EXAM_TRACK_LABEL[prefs.examTrack]}不含{subjectLabel(subject)}考点
          </p>
          <p className="mt-1.5 mb-0 text-[12.5px] text-ink/45">
            换一个学科，或到设置页把考试范围改成数学一 / 数学三。
          </p>
          <div className="mt-3">
            <Button size="sm" onClick={() => navigate('/settings')}>
              去设置页
            </Button>
          </div>
        </Surface>
      ) : chapters.length === 0 ? (
        <Surface variant="group" className="mt-5 px-5 py-6">
          <p className="m-0 text-[13.5px] text-ink/55">没有匹配的考点。</p>
        </Surface>
      ) : (
        <div className="mt-5 grid gap-2.5">
          {chapters.map((chapter, chapterIndex) => {
            const aggregate = groupsByChapter.get(chapter.chapter)
            const total = aggregate?.total ?? 0
            const done = aggregate?.done ?? 0
            const score = aggregate?.score ?? 0
            // 搜索时全展开（否则命中的章藏在折叠里，等于搜不到）
            const expanded = searching || (overrides[chapter.chapter] ?? chapterIndex < DEFAULT_EXPANDED)

            return (
              <Surface key={chapter.chapter} variant="group" className="overflow-hidden">
                <button
                  type="button"
                  onClick={() => toggleChapter(chapter.chapter, expanded)}
                  aria-expanded={expanded}
                  className="flex w-full items-center gap-2.5 px-4 py-3 text-left transition-colors duration-150 hover:bg-black/[0.022]"
                >
                  <ChevronRight
                    size={14}
                    strokeWidth={2.2}
                    aria-hidden
                    className={cn('shrink-0 text-ink/35 transition-transform duration-150', expanded && 'rotate-90')}
                  />
                  <span className="min-w-0 flex-1 truncate text-[15px] font-semibold tracking-[-0.01em] text-ink">
                    {chapter.chapter}
                  </span>
                  <span className="hidden items-center gap-2 sm:flex">
                    <span className="h-1 w-[72px] overflow-hidden rounded-full bg-black/[0.07]">
                      <span
                        className="block h-full rounded-full bg-accent"
                        style={{ width: `${total ? Math.round((done / total) * 100) : 0}%` }}
                      />
                    </span>
                    <span className="text-[12.5px] tabular-nums text-ink/52">
                      做过 {done}/{total} · 掌握 {score}%
                    </span>
                  </span>
                </button>

                {expanded ? (
                  <ul className="m-0 list-none p-0">
                    {chapter.items.map((item, index) => {
                      const inReview = hasKnowledgeCard(cards, item.id)
                      const stats = statsByKid.get(item.id)
                      const state: 'review' | 'practising' | 'none' = inReview
                        ? 'review'
                        : stats && stats.n > 0
                          ? 'practising'
                          : 'none'
                      const questionCount = aggregate?.kids.get(item.id) ?? 0
                      const restricted = item.exam && item.exam !== 'all' ? item.exam : null
                      return (
                        <li key={item.id} className="m-0 p-0">
                          <div className="flex items-start gap-2.5 px-4 py-2.5">
                            <KidDot state={state} />
                            <div className="min-w-0 flex-1">
                              <p className="m-0 flex flex-wrap items-center gap-1.5 text-[13.5px] font-medium text-ink">
                                {item.title ?? item.id}
                                {restricted ? (
                                  <Badge tone="neutral">
                                    {restricted
                                      .split(',')
                                      .map((code) => (code.trim() === 'm1' ? '仅数一' : code.trim() === 'm3' ? '仅数三' : code.trim()))
                                      .join(' / ')}
                                  </Badge>
                                ) : null}
                              </p>
                              <p className="mt-0.5 mb-0 flex flex-wrap items-center gap-x-1.5 text-[11.5px] tabular-nums text-ink/40">
                                <span>{questionCount} 题</span>
                                {stats && stats.n > 0 ? (
                                  <>
                                    <span aria-hidden className="text-ink/20">·</span>
                                    <span>近一年 {stats.n} 次 · 正确率 {fractionPct(stats.accuracy)}</span>
                                  </>
                                ) : (
                                  <>
                                    <span aria-hidden className="text-ink/20">·</span>
                                    <span>近一年未作答</span>
                                  </>
                                )}
                              </p>
                            </div>
                            <div className="flex shrink-0 items-center gap-1.5">
                              {inReview ? (
                                <Badge tone="success">复习中</Badge>
                              ) : (
                                <Button variant="secondary" size="sm" onClick={() => addToReview(item)}>
                                  <Plus size={12} strokeWidth={2.4} aria-hidden />
                                  加入复习
                                </Button>
                              )}
                              <Button
                                variant="ghost"
                                size="sm"
                                onClick={() =>
                                  navigate(
                                    `/qbank?subject=${encodeURIComponent(chapter.subject)}` +
                                      `&chapter=${encodeURIComponent(chapter.chapter)}` +
                                      `&kid=${encodeURIComponent(item.id)}`,
                                  )
                                }
                              >
                                看题 →
                              </Button>
                            </div>
                          </div>
                          {index === chapter.items.length - 1 ? null : (
                            <div className="ml-[38px] h-px bg-black/[0.05]" aria-hidden />
                          )}
                        </li>
                      )
                    })}
                  </ul>
                ) : null}
              </Surface>
            )
          })}
        </div>
      )}
    </div>
  )
}
