/**
 * QbankPage.tsx —— 题库（`#/qbank`）。macOS Mail / 备忘录式**双栏 Split View**（Stage 3，ADR-037）。
 *
 * ── 这一页的三条硬纪律 ────────────────────────────────────────────────────────
 * ① **浏览绝不剧透答案**（ADR-017）：`/m/qbank/list` 与 `/m/qbank/detail` 的白名单里
 *    结构上就没有 `answer` / `analysis`。所以这里的"练题入口"只有一条合法路径 ——
 *    这道题**确实在今日题单里**时给按钮跳 `#/drill?qid=`，否则诚实说明"题库浏览不剧透答案"。
 * ② **筛选参数 fail-closed**：`difficulty` 只收 `1|2|3|4`，`learned` / `practiceable` 只收
 *    严格的 `true|false`；认不出的值一律**不传这个参数**（而不是猜一个默认）。
 *    服务端对这套新参数是 fail-closed 的（越界 ⇒ 400），前端先拦一道，用户就不会看到 400。
 * ③ **顺序即知识树顺序**：章节下拉的选项**直接照 `qbankList.groups` 的返回顺序**排，
 *    绝不按中文字典序重排 —— 那会让「第十八章」排到「第八章」前面（字符串比较的经典坑）。
 *
 * ── URL 是筛选的真值 ────────────────────────────────────────────────────────
 * `#/qbank?subject=linear&chapter=第八章 行列式&kid=…&difficulty=3&qid=lin.det.xxx`
 * 全部筛选与选中题都在 URL 上，所以知识树 / 错题本跳过来能**精准定位**，刷新也不丢。
 */

import { useMemo, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { useSearchParams } from 'react-router-dom'
import { ArrowLeft, ChevronRight, Filter, Library, RotateCcw, Search } from 'lucide-react'
import { api, queryKeys } from '../api/client'
import type { QbankItem, QbankListParams } from '../api/types'
import { previewText } from '../components/math/MathText'
import { StemPreview } from '../components/math/StemPreview'
import { QuestionDetail } from '../components/qbank/QuestionDetail'
import { Badge, Button, SegmentedControl, Select, Surface } from '../components/ui'
import { cn } from '../lib/cn'
import { DIFFICULTY_FILTERS, SUBJECT_LABEL, subjectLabel, verifyLabel } from '../lib/labels'

/** 首屏拉多少题；「加载更多」一次到服务端硬顶 `MAX_LIMIT = 200`。 */
const FIRST_PAGE = 60
const MAX_LIMIT = 200

export interface QbankFilters {
  subject?: string
  chapter?: string
  kid?: string
  done?: boolean
  wrong?: boolean
  difficulty?: number
  learned?: boolean
  practiceable?: boolean
}

/** `'true'` / `'false'` 之外的任何值都当"没设"（**不猜**）。 */
function parseBool(value: string | null): boolean | undefined {
  if (value === 'true') return true
  if (value === 'false') return false
  return undefined
}

/** 难度只认 1–4（服务端越界回 400，这里先挡）。 */
function parseDifficulty(value: string | null): number | undefined {
  if (!value) return undefined
  const n = Number(value)
  return Number.isInteger(n) && n >= 1 && n <= 4 ? n : undefined
}

/** URL 查询串 → 结构化筛选（**唯一读入口**）。 */
export function readFilters(params: URLSearchParams): QbankFilters {
  const filters: QbankFilters = {}
  const subject = params.get('subject')
  const chapter = params.get('chapter')
  const kid = params.get('kid')
  if (subject) filters.subject = subject
  if (chapter) filters.chapter = chapter
  if (kid) filters.kid = kid
  const done = parseBool(params.get('done'))
  if (done !== undefined) filters.done = done
  const wrong = parseBool(params.get('wrong'))
  if (wrong !== undefined) filters.wrong = wrong
  const difficulty = parseDifficulty(params.get('difficulty'))
  if (difficulty !== undefined) filters.difficulty = difficulty
  const learned = parseBool(params.get('learned'))
  if (learned !== undefined) filters.learned = learned
  const practiceable = parseBool(params.get('practiceable'))
  if (practiceable !== undefined) filters.practiceable = practiceable
  return filters
}

/** 结构化筛选 → 请求参数（**唯一写出口**；`undefined` 的键不会进查询串）。 */
export function toListParams(filters: QbankFilters, limit: number = FIRST_PAGE): QbankListParams {
  const params: QbankListParams = { limit: Math.min(MAX_LIMIT, Math.max(1, limit)) }
  if (filters.subject) params.subject = filters.subject
  if (filters.chapter) params.chapter = filters.chapter
  if (filters.kid) params.kid = filters.kid
  if (filters.done !== undefined) params.done = filters.done
  if (filters.wrong !== undefined) params.wrong = filters.wrong
  if (filters.difficulty !== undefined) params.difficulty = filters.difficulty
  if (filters.learned !== undefined) params.learned = filters.learned
  if (filters.practiceable !== undefined) params.practiceable = filters.practiceable
  return params
}

/** 有没有任何"会缩小结果集"的筛选在生效（「重置筛选」按钮的可见性）。 */
export function hasActiveFilters(filters: QbankFilters): boolean {
  return Object.keys(filters).length > 0
}

/** 题卡左侧的状态点：对过（苔绿）/ 错过且没对过（朱砂）/ 未做（空心）。 */
function StatusDot({ item }: { item: QbankItem }) {
  if (item.correct > 0) {
    return <span className="mt-[5px] size-2 shrink-0 rounded-full bg-ok" aria-label="做对过" title="做对过" />
  }
  if (item.wrong) {
    return <span className="mt-[5px] size-2 shrink-0 rounded-full bg-bad" aria-label="错过未对" title="错过未对" />
  }
  if (item.done) {
    return <span className="mt-[5px] size-2 shrink-0 rounded-full bg-accent/60" aria-label="做过" title="做过" />
  }
  return <span className="mt-[5px] size-2 shrink-0 rounded-full ring-1 ring-black/20" aria-label="未做" title="未做" />
}

export default function QbankPage() {
  const [params, setParams] = useSearchParams()
  const [limit, setLimit] = useState(FIRST_PAGE)

  const filters = useMemo(() => readFilters(params), [params])
  const qid = params.get('qid')

  const listParams = useMemo(() => toListParams(filters, limit), [filters, limit])
  const listQuery = useQuery({
    queryKey: queryKeys.qbankList(listParams),
    queryFn: () => api.qbankList(listParams),
    staleTime: 30_000,
  })

  const data = listQuery.data
  const items = data?.items ?? []
  const subjects = data?.subjects ?? []
  const groups = data?.groups ?? []
  const counts = data?.counts

  /** 改 URL（`null` = 删掉这个参数）。`replace` 避免每次点筛选都攒一条历史。 */
  const update = (patch: Record<string, string | null>) => {
    const next = new URLSearchParams(params)
    for (const [key, value] of Object.entries(patch)) {
      if (value === null || value === '') next.delete(key)
      else next.set(key, value)
    }
    setParams(next, { replace: true })
  }

  /**
   * 学科分段器：**只列三个真学科**（+ 全部）。
   *
   * 服务端会把 `kid` 在 kp 里查不到的题归进 `subject: "unknown"`（实测 6120 题里有 808 道
   * 是 OCR 语料、`kid` 为空）。把它做成第四个"学科"会让人以为它是学科 —— 但它其实是
   * **数据缺口**。所以：分段器不列它（按任务书的四项），改用一行小字如实报出条数；
   * 这些题仍然可以通过「全部」或章节/考点筛到。
   */
  const knownSubjects = useMemo(
    () => subjects.filter((subject) => SUBJECT_LABEL[subject.id] !== undefined),
    [subjects],
  )
  const unclassified = useMemo(
    () => subjects.filter((subject) => SUBJECT_LABEL[subject.id] === undefined).reduce((sum, item) => sum + item.total, 0),
    [subjects],
  )
  const subjectOptions = useMemo(
    () => [
      { value: 'all', label: '全部' },
      ...knownSubjects.map((subject) => ({
        value: subject.id,
        label: `${subjectLabel(subject.id) ?? subject.id} ${subject.total}`,
      })),
    ],
    [knownSubjects],
  )

  // ---- 章节：**照 groups 的返回顺序**（= 知识树顺序），只按学科过滤，绝不排序
  const chapterOptions = useMemo(() => {
    const scoped = filters.subject ? groups.filter((group) => group.subject === filters.subject) : groups
    return scoped.map((group) => ({
      value: group.chapter,
      label: group.chapter,
      hint: `${group.total} 题`,
    }))
  }, [groups, filters.subject])

  const kidOptions = useMemo(() => {
    const group = filters.chapter ? groups.find((item) => item.chapter === filters.chapter) : undefined
    if (!group) return []
    return group.kids.map((kid) => ({ value: kid.kid, label: kid.title ?? kid.kid, hint: `${kid.total} 题` }))
  }, [groups, filters.chapter])

  const statusValue = filters.wrong ? 'wrong' : filters.done === false ? 'undone' : filters.done === true ? 'done' : 'all'
  const difficultyValue = filters.difficulty ? String(filters.difficulty) : 'all'

  const onSubject = (value: string) => {
    update({ subject: value === 'all' ? null : value, chapter: null, kid: null })
  }

  const onStatus = (value: string) => {
    if (value === 'done') update({ done: 'true', wrong: null })
    else if (value === 'undone') update({ done: 'false', wrong: null })
    else if (value === 'wrong') update({ wrong: 'true', done: null })
    else update({ done: null, wrong: null })
  }

  const resetFilters = () => {
    update({ subject: null, chapter: null, kid: null, done: null, wrong: null, difficulty: null, learned: null, practiceable: null })
  }

  /**
   * 打开详情 = **push 一条历史**（不是 `replace`）。
   *
   * 为什么这条重要（Stage 4.5 审计 P0-4）：手机上除「返回题库」按钮外，用户的第一反应是
   * **系统返回键 / 侧滑返回**。若打开详情走 `replace`，列表那条历史被就地替换 ——
   * 按系统返回会直接退出题库页，用户再也回不到列表（而桌面用户永远不会发现这件事）。
   */
  const openDetail = (id: string) => {
    const next = new URLSearchParams(params)
    next.set('qid', id)
    setParams(next)
  }

  /** 显式「返回题库」= `replace`（不在历史里堆一串详情页，免得连按返回退不出去）。 */
  const closeDetail = () => {
    const next = new URLSearchParams(params)
    next.delete('qid')
    setParams(next, { replace: true })
  }

  const detailOpen = Boolean(qid)

  return (
    <div className="flex flex-col lg:h-[100dvh] lg:overflow-hidden">
      {/* ---- 顶部磨砂筛选栏（一个区收完全部筛选，没有两排按钮墙） ---- */}
      <header
        className={cn(
          'z-20 shrink-0 border-b border-black/[0.06]',
          'bg-[#F7F7F9]/85 backdrop-blur-xl backdrop-saturate-150',
        )}
      >
        <div className="mx-auto w-full max-w-[1400px] px-3 py-3 md:px-6">
          <div className="flex flex-wrap items-center gap-x-3 gap-y-2">
            <div className="flex items-center gap-2">
              <Library size={15} strokeWidth={1.9} aria-hidden className="text-ink/40" />
              <h1 className="m-0 text-[16px] font-semibold tracking-[-0.015em] text-ink">题库</h1>
            </div>
            <SegmentedControl
              options={subjectOptions}
              value={filters.subject ?? 'all'}
              onChange={onSubject}
              ariaLabel="学科"
            />
          </div>

          <div className="mt-2 flex flex-wrap items-center gap-x-2 gap-y-2">
            <Select
              ariaLabel="章节"
              value={filters.chapter ?? null}
              options={chapterOptions}
              onChange={(value) => update({ chapter: value, kid: null })}
              placeholder="全部章节"
            />
            <Select
              ariaLabel="考点"
              value={filters.kid ?? null}
              options={kidOptions}
              onChange={(value) => update({ kid: value })}
              placeholder={filters.chapter ? '全部考点' : '先选章节'}
              disabled={kidOptions.length === 0}
            />

            <span className="mx-0.5 h-4 w-px bg-black/[0.08]" aria-hidden />

            <SegmentedControl
              options={[
                { value: 'all', label: '全部' },
                { value: 'undone', label: '未做' },
                { value: 'done', label: '已做' },
                { value: 'wrong', label: '做错' },
              ]}
              value={statusValue}
              onChange={onStatus}
              ariaLabel="作答状态"
            />
            <SegmentedControl
              options={[
                { value: 'all', label: '全部难度' },
                ...DIFFICULTY_FILTERS.map((item) => ({ value: String(item.value), label: item.label })),
              ]}
              value={difficultyValue}
              onChange={(value) => update({ difficulty: value === 'all' ? null : value })}
              ariaLabel="难度"
            />

            <Button
              size="sm"
              variant={filters.learned ? 'secondary' : 'ghost'}
              aria-pressed={Boolean(filters.learned)}
              onClick={() => update({ learned: filters.learned ? null : 'true' })}
            >
              <Filter size={12} strokeWidth={2.2} aria-hidden />
              仅已学章节
            </Button>
            <Button
              size="sm"
              variant={filters.practiceable ? 'secondary' : 'ghost'}
              aria-pressed={Boolean(filters.practiceable)}
              onClick={() => update({ practiceable: filters.practiceable ? null : 'true' })}
            >
              <Search size={12} strokeWidth={2.2} aria-hidden />
              仅可练
            </Button>

            {hasActiveFilters(filters) ? (
              <Button variant="ghost" size="sm" onClick={resetFilters}>
                <RotateCcw size={12} strokeWidth={2.2} aria-hidden />
                重置筛选
              </Button>
            ) : null}

            <span className="ml-auto text-[12px] tabular-nums text-ink/45">
              {counts ? `共匹配 ${counts.matched} 题（显示 ${counts.returned} 题）` : '正在读取…'}
              {unclassified > 0 ? (
                <span className="ml-1.5 text-ink/32">· 另有 {unclassified} 题未归类学科</span>
              ) : null}
            </span>
          </div>

          {counts?.difficultyUnrated ? (
            <p className="mt-1.5 mb-0 text-[11.5px] text-ink/40">
              另有 {counts.difficultyUnrated} 题未评难度（难度筛选必然跳过它们）
            </p>
          ) : null}
        </div>
      </header>

      {/* ---- 双栏主体 ---- */}
      <div className="flex min-h-0 flex-1">
        {/* 左栏：Master 题单 */}
        <aside
          className={cn(
            'w-full shrink-0 border-black/[0.06] lg:w-[380px] lg:border-r lg:overflow-y-auto',
            // <1024px 是**主从两态视图**：选中题目后整块换成详情（列表藏起来），由顶部返回栏回来。
            // ⚠️ 阈值必须是 `lg`（Stage 4.5 审计 P0-4）：`AppShell` 的侧栏在 `md`(768px) 就展开 216px，
            // 若这里也在 md 展开双栏，768px 上就是「侧栏 216 + 列表 380 + 详情」**三栏挤压**。
            detailOpen && 'hidden lg:block',
          )}
          aria-label="题目列表"
        >
          <div className="px-3 py-3">
            {listQuery.isPending ? (
              <p className="m-0 px-2 py-6 text-[13px] text-ink/40">正在读取题目…</p>
            ) : listQuery.error ? (
              <Surface variant="group" className="px-4 py-4">
                <p className="m-0 text-[13px] text-bad">
                  {listQuery.error instanceof Error ? listQuery.error.message : String(listQuery.error)}
                </p>
                <div className="mt-3">
                  <Button size="sm" onClick={() => void listQuery.refetch()}>
                    重试
                  </Button>
                </div>
              </Surface>
            ) : items.length === 0 ? (
              <Surface variant="group" className="px-4 py-6">
                <p className="m-0 text-[13px] leading-relaxed text-ink/55">
                  这个筛选组合下没有题。放宽一个条件试试，或者重置筛选。
                </p>
                {hasActiveFilters(filters) ? (
                  <div className="mt-3">
                    <Button size="sm" onClick={resetFilters}>
                      重置筛选
                    </Button>
                  </div>
                ) : null}
              </Surface>
            ) : (
              <>
                <Surface variant="group" className="overflow-hidden">
                  <ul className="m-0 list-none p-0">
                    {items.map((item, index) => {
                      const selected = item.qid === qid
                      const unverified = verifyLabel(item.verify)
                      return (
                        <li key={item.qid} className="m-0 p-0">
                          <button
                            type="button"
                            aria-current={selected ? 'true' : undefined}
                            data-qid={item.qid}
                            onClick={() => openDetail(item.qid)}
                            className={cn(
                              'flex w-full items-start gap-2.5 px-3.5 py-3 text-left',
                              'transition-colors duration-150 ease-out hover:bg-black/[0.024]',
                              selected && 'bg-accent/[0.09] hover:bg-accent/[0.09]',
                            )}
                          >
                            <StatusDot item={item} />
                            <span
                              className="min-w-0 flex-1"
                              title={previewText(item.stem, 160) || undefined}
                            >
                              {/* ADR-038：安全排版预览（块级源码 → `[行列式]`/[矩阵]，行内公式真排版） */}
                              <StemPreview
                                text={item.stem}
                                maxChars={68}
                                className="text-[13.5px] leading-snug font-medium text-ink"
                              />
                              <span className="mt-0.5 flex flex-wrap items-center gap-x-1.5 text-[11.5px] text-ink/40">
                                <span className="truncate">{item.kidTitle || item.kid || '未归类'}</span>
                                <span aria-hidden className="text-ink/20">·</span>
                                <span className="tabular-nums">D{item.difficulty ?? '—'}</span>
                                <span aria-hidden className="text-ink/20">·</span>
                                <span className="tabular-nums">{item.attempts} 次</span>
                                {item.hasNote ? <Badge tone="accent">有复盘</Badge> : null}
                                {unverified ? <Badge tone="neutral">仅浏览</Badge> : null}
                              </span>
                            </span>
                            <ChevronRight size={14} strokeWidth={2.2} aria-hidden className="mt-0.5 shrink-0 self-center text-ink/20" />
                          </button>
                          {index === items.length - 1 ? null : <div className="ml-[26px] h-px bg-black/[0.06]" aria-hidden />}
                        </li>
                      )
                    })}
                  </ul>
                </Surface>

                {counts && counts.matched > counts.returned && limit < MAX_LIMIT ? (
                  <div className="mt-2.5 flex justify-center">
                    <Button variant="secondary" size="sm" onClick={() => setLimit(MAX_LIMIT)}>
                      加载至 {MAX_LIMIT} 题（还有 {counts.matched - counts.returned} 题）
                    </Button>
                  </div>
                ) : null}
              </>
            )}
          </div>
        </aside>

        {/* 右栏：Detail */}
        <main className={cn('min-w-0 flex-1 lg:overflow-y-auto', !detailOpen && 'hidden lg:block')}>
          <div className="mx-auto w-full max-w-[760px] px-3 py-3 md:px-6 md:py-6">
            {qid ? (
              <>
                {/* 移动端返回栏（macOS 风格：磨砂 + 发丝线 + ≥44px 触控靶面）。
                    它同时是"详情视图的唯一出口" —— 返回 = 把 URL 里的 `qid` 去掉，
                    刷新/分享链接时详情视图仍能从 `?qid=` 还原。 */}
                <div className="sticky top-0 z-10 -mx-3 -mt-3 mb-3 border-b border-black/[0.06] bg-[#F7F7F9]/85 px-1.5 py-1 backdrop-blur-xl backdrop-saturate-150 lg:hidden">
                  <Button
                    variant="ghost"
                    size="sm"
                    className="min-h-[44px]"
                    onClick={closeDetail}
                  >
                    <ArrowLeft size={14} strokeWidth={2.1} aria-hidden />
                    返回题库
                  </Button>
                </div>
                <QuestionDetail key={qid} qid={qid} />
              </>
            ) : (
              <Surface variant="sheet" className="px-6 py-14 text-center" data-testid="qbank-empty-detail">
                <Library size={26} strokeWidth={1.4} aria-hidden className="mx-auto text-ink/20" />
                <p className="mt-3 mb-0 text-[13.5px] text-ink/45">从左侧选择一道题，查看题面与复盘</p>
              </Surface>
            )}
          </div>
        </main>
      </div>
    </div>
  )
}
