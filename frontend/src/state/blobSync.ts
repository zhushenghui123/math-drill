/**
 * blobSync.ts —— blob 的**增量同步引擎**（Stage 2 的写面，ADR-035）。
 *
 * 这个文件是"答题之后进度会不会丢"的全部答案。它要同时守住五条，任何一条破了都是**静默**的：
 *
 * ── ① 只上行**本次真正改动**的顶层段 ──────────────────────────────────────────────
 * `core/store.py::put_blob()` 把 `incoming` 逐键合进服务端已有的 `data`（`merged[key] = value`），
 * 所以"只发改动段"在服务端是成立且更安全的：没发的段原样保留。
 * 反过来"整块乱覆盖"会踩两个雷：
 *   · `settings` 是 `server_authoritative`（客户端发它=白写，服务端直接 `continue`）；
 *   · `attempts` 是 `retired`（ADR-007），客户端发它=开第二条写路径，judge 独占写入当场破。
 * 所以本阶段的写面**白名单只有三个**：`daily` / `checkins` / `cards`（`WRITABLE_SECTIONS`）。
 *
 * ── ② `updated_at` **严格单调递增** ───────────────────────────────────────────────
 * `put_blob()` 的判据是 `if a <= b: stale`（`a` = 来件，`b` = 服务端现值）⇒ **相等也会被丢**，
 * 而且只是记进 `merge_report.stale`、HTTP 仍然 200。ADR-028 记过这个坑的另一半：
 * 客户端不盖时间戳 ⇒ 段首推之后永远不再更新。这里的做法：
 *   `updated_at = Math.max(Date.now(), 上一枚时间戳 + 1)`
 * ⇒ 同一毫秒连改两次也保证 `next > prev`（`touchSection()` / `nextUpdatedAt()` 有专测）。
 *
 * ── ③ `merge_report.stale` 必须**看得见** ────────────────────────────────────────
 * 服务端没收下却回 200 是最难查的失败形态。这里把它变成 `status = 'stale'` + 一条 toast，
 * 并顺手把该段的时间戳对齐到服务端那份，让用户的下一次操作能自愈（不再原地卡住）。
 *
 * ── ④ 409 冲突**重放一次** ───────────────────────────────────────────────────────
 * 服务端 `ConflictError` 带 `latest`（当前 blob）。策略：取 `latest.server_version` 当新基准，
 * 把本次要写的段与 `latest.data` 里对应段做**语义合并**（`quizDoneIds` 取并集、`cards` 按 key
 * 合并、`checkins` 按天取并），重新盖时间戳后重放一次。二次仍 409 ⇒ 状态切 `conflict`，
 * 由界面提示"刷新"（绝不无限重试 —— 那会把限速桶踩住）。
 *
 * ── ⑤ 今日题单的真值（ADR-027）────────────────────────────────────────────────────
 * `GET /api/daily` 的 `questions` 顺序即题单顺序；`plan.active && planRevision 变了`
 * （或跨天）才改写 `daily.quizIds`。`reconcileDaily()` 是纯函数，收敛性由测试钉住
 * （同步之后第二次调用必须返回 `changed: false`，否则会自激）。
 */

import {
  createContext,
  createElement,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useState,
  useSyncExternalStore,
  type ReactNode,
} from 'react'
import type { BlobData, BlobEnvelope, BlobSection, DailyQuestion, PlanMeta } from '../api/types'
import { api } from '../api/client'

// ---------------------------------------------------------------- 时间戳原语（ADR-028 / ADR-035）

/**
 * 下一枚时间戳：**严格大于** `prev`，且不小于 `now`。
 *
 * 为什么不是简单的 `Date.now()`：同一毫秒内连改两段（答题 → 记错题卡 → 打卡）
 * 会得到**相同**的时间戳，而服务端的判据是 `a <= b` ⇒ 第二段被静默丢弃。
 */
export function nextUpdatedAt(prev: unknown, now: number): number {
  const base = typeof prev === 'number' && Number.isFinite(prev) ? prev : 0
  return Math.max(now, base + 1)
}

/**
 * 给**一个**段盖新时间戳（返回新对象，不改入参）。
 *
 * 与 `client.ts::stampSections()` 的分工：那个是"整块兜底、只在缺失时补"（逐字节兼容旧实现），
 * 这个是"只盖我这一段、而且必须盖成更新的"——同步引擎走这条。
 */
export function touchSection<S extends BlobSection>(
  section: S,
  prevUpdatedAt?: number | null,
  now: number = Date.now(),
): S & { updated_at: number } {
  const prev = prevUpdatedAt === undefined || prevUpdatedAt === null
    ? (section as BlobSection).updated_at
    : prevUpdatedAt
  return { ...section, updated_at: nextUpdatedAt(prev, now) }
}

// ---------------------------------------------------------------- 状态机

/** 本阶段允许上行的顶层段。**加段必须改这里 + 补 ADR**（白名单是纪律，不是提示）。 */
export const WRITABLE_SECTIONS = ['daily', 'checkins', 'cards'] as const

export type WritableSection = (typeof WRITABLE_SECTIONS)[number]

/** 同步状态机（7 态，见 ADR-035）。 */
export type SyncStatus =
  | 'idle' // 还没有一次成功同步 / 未知错误（"待同步"）
  | 'syncing' // 正在上行
  | 'synced' // 与服务端一致
  | 'offline' // 连不上（网络 / bridge 没起）
  | 'unauth' // 401 —— 没有会话 cookie
  | 'conflict' // 连续两次 409
  | 'stale' // 服务端判定某段过旧、没有收下

/** 状态 → 一行文案（侧栏同步触发器与诊断浮层共用，**只此一份**）。 */
export function syncStatusLabel(status: SyncStatus, serverVersion: number): string {
  switch (status) {
    case 'synced':
      return `已同步 v${serverVersion}`
    case 'syncing':
      return '同步中'
    case 'offline':
      return '离线'
    case 'unauth':
      return '未登录'
    case 'conflict':
      return '版本冲突'
    case 'stale':
      return '未收下'
    default:
      return '待同步'
  }
}

/** 状态 → 小圆点的语义色调（绿=好 / 琥珀=进行中或缺信息 / 朱砂=需要人管）。 */
export function syncStatusTone(status: SyncStatus): 'ok' | 'warn' | 'bad' | 'mute' {
  switch (status) {
    case 'synced':
      return 'ok'
    case 'syncing':
    case 'idle':
      return 'warn'
    case 'stale':
      return 'warn'
    case 'offline':
    case 'unauth':
    case 'conflict':
      return 'bad'
    default:
      return 'mute'
  }
}

/** 引擎对外暴露的只读快照（`useSyncExternalStore` 的读面）。 */
export interface SyncSnapshot {
  /** 客户端视角的 blob `data`（= 服务端真值 ⊕ 尚未上行的本地改动）。 */
  data: BlobData
  serverVersion: number
  status: SyncStatus
  lastSyncAt: number | null
  /** 还在等待上行的段（去抖窗口内的改动）。 */
  pending: readonly WritableSection[]
  /** 最近一次上行里服务端明确没收下的段。 */
  staleSections: readonly string[]
  error: string | null
}

/** 服务端 `merge_report`（`core/store.py::put_blob` 只在真发生事时下发）。 */
export interface BlobMergeReport {
  stale?: string[]
  unstamped?: string[]
}

export interface SyncNotice {
  tone: 'warn' | 'ok'
  message: string
}

export interface SyncEngineOptions {
  getState: () => Promise<BlobEnvelope>
  putState: (data: BlobData, baseVersion: number) => Promise<BlobEnvelope>
  /** `PUT /api/settings`（ADR-063）。不传 = 这个引擎不写设置段（测试夹具的默认）。 */
  putSettings?: (settings: Record<string, unknown>, baseVersion: number) => Promise<BlobEnvelope>
  /** 时钟注入（测试用）。 */
  now?: () => number
  /** 去抖窗口，默认 600ms（ADR-035：答题连点时把三次改动并成一次 PUT）。 */
  debounceMs?: number
  onNotice?: (notice: SyncNotice) => void
}

/** ADR-035 定的去抖窗口。改它等于改"连点三题会产生几次 PUT"，属契约。 */
export const DEFAULT_DEBOUNCE_MS = 600

// ---------------------------------------------------------------- 段类型

/** `blob.daily` 段（与 `web/js/app.js::getOrCreateDaily` 的形状一致）。 */
export interface DailySection extends BlobSection {
  date?: string
  reviewIds?: string[]
  newIds?: string[]
  quizIds?: string[]
  reviewDoneIds?: string[]
  newDoneIds?: string[]
  quizDoneIds?: string[]
  planRevision?: number
  planActive?: boolean
}

// ---------------------------------------------------------------- 小工具

function toNum(v: unknown): number {
  return typeof v === 'number' && Number.isFinite(v) ? v : 0
}

function asSection(v: unknown): BlobSection | null {
  return v && typeof v === 'object' && !Array.isArray(v) ? (v as BlobSection) : null
}

function errorKind(err: unknown): string | null {
  if (err && typeof err === 'object' && 'kind' in err) {
    const k = (err as { kind?: unknown }).kind
    return typeof k === 'string' ? k : null
  }
  return null
}

function errorMessage(err: unknown): string {
  if (err instanceof Error && err.message) return err.message
  return String(err)
}

function conflictLatest(err: unknown): BlobEnvelope | null {
  if (err && typeof err === 'object' && 'latest' in err) {
    const latest = (err as { latest?: unknown }).latest
    if (latest && typeof latest === 'object' && 'server_version' in latest) {
      return latest as BlobEnvelope
    }
  }
  return null
}

/** 字符串数组求并（保持先出现者在前：服务端顺序在前，本地新增续在后面）。 */
export function unionIds(a: unknown, b: unknown): string[] {
  const out: string[] = []
  for (const src of [a, b]) {
    if (!Array.isArray(src)) continue
    for (const item of src) {
      if (typeof item === 'string' && !out.includes(item)) out.push(item)
    }
  }
  return out
}

// ---------------------------------------------------------------- 409 的语义合并

/**
 * 把一个段的"我方版本"与"服务端版本"合并（**只用于 409 重放**）。
 *
 * 三条规则都对应具体的真实损失场景：
 *   · `daily`：`quizDoneIds` 取并集 —— 另一台设备刚做完两道题、我方这次写的是第三道，
 *     谁赢都丢进度，并集才对。标量（`date` / `quizIds` / `planRevision`）取 `updated_at` 更新的一方。
 *   · `cards`：按 key 合并 —— 卡的 key 是卡 id，天然无冲突；同一 key 两边都有时取时间戳新的（同刻我方优先）。
 *   · `checkins`：按天合并 —— `tasksDone` 取"或"（打过的卡不会被抹掉）、`minutes` 取大。
 */
export function mergeSection(name: string, mine: BlobSection, theirs: BlobSection): BlobSection {
  const stamp = Math.max(toNum(mine.updated_at), toNum(theirs.updated_at))

  if (name === 'daily') {
    const mineNewer = toNum(mine.updated_at) > toNum(theirs.updated_at)
    const scalar = mineNewer ? mine : theirs
    return {
      ...scalar,
      quizDoneIds: unionIds(theirs.quizDoneIds, mine.quizDoneIds),
      reviewDoneIds: unionIds(theirs.reviewDoneIds, mine.reviewDoneIds),
      newDoneIds: unionIds(theirs.newDoneIds, mine.newDoneIds),
      updated_at: stamp,
    }
  }

  if (name === 'checkins') {
    const out: Record<string, unknown> = { ...theirs }
    delete out.updated_at
    for (const [day, value] of Object.entries(mine)) {
      if (day === 'updated_at') continue
      const prevObj = asSection(out[day])
      const mineObj = asSection(value)
      if (prevObj && mineObj) {
        out[day] = {
          ...prevObj,
          ...mineObj,
          tasksDone: Boolean(prevObj.tasksDone || mineObj.tasksDone),
          minutes: Math.max(toNum(prevObj.minutes), toNum(mineObj.minutes)),
        }
      } else {
        out[day] = value
      }
    }
    return { ...out, updated_at: stamp }
  }

  if (name === 'cards') {
    const out: Record<string, unknown> = { ...theirs }
    delete out.updated_at
    for (const [key, value] of Object.entries(mine)) {
      if (key === 'updated_at') continue
      const prevObj = asSection(out[key])
      const mineObj = asSection(value)
      out[key] = prevObj && mineObj && toNum(prevObj.updated_at) > toNum(mineObj.updated_at) ? prevObj : value
    }
    return { ...out, updated_at: stamp }
  }

  // 其余段（将来扩白名单时）：本次写入优先，但仍带一个不倒退的时间戳
  return { ...theirs, ...mine, updated_at: stamp }
}

// ---------------------------------------------------------------- 今日题单（ADR-027）

export interface DailyReconcileResult {
  daily: DailySection
  /** 需要上行吗（`false` ⇒ 一个字节都不要发）。 */
  changed: boolean
  /** 今天是新建的 `daily` 段吗。 */
  created: boolean
}

/**
 * 把服务端题单对齐进 `blob.daily`（纯函数）。
 *
 * 收敛性要求：`reconcileDaily(它的输出)` 必须返回 `changed: false`
 * —— 否则界面里的 `useEffect` 会自激（每次同步完再改一次、永远同步不完）。
 */
export function reconcileDaily(
  existing: BlobSection | null | undefined,
  plan: PlanMeta | null | undefined,
  ids: readonly string[],
  today: string,
): DailyReconcileResult {
  const base = asSection(existing) as DailySection | null
  const active = Boolean(plan?.active)
  const revision = active ? Number(plan?.revision ?? 0) : 0

  if (!base || base.date !== today) {
    // 跨天（或首日）：整段新建。`reviewIds` / `newIds` 留空 ——
    // 复习与"新学"两条线由 Stage 3 的复习页接管，这一阶段不假装知道今天该复习哪些卡。
    return {
      daily: {
        date: today,
        reviewIds: [],
        newIds: [],
        quizIds: [...ids],
        reviewDoneIds: [],
        newDoneIds: [],
        quizDoneIds: [],
        planRevision: revision,
        planActive: active,
      },
      changed: true,
      created: true,
    }
  }

  if (active && base.planRevision !== revision) {
    // agent 早上没排题、中午排了 ⇒ 必须换（ADR-027：不换就等于一直用早上缓存的那份）
    return {
      daily: {
        ...base,
        quizIds: ids.length ? [...ids] : (base.quizIds ?? []),
        planRevision: revision,
        planActive: true,
      },
      changed: true,
      created: false,
    }
  }

  if (!active && base.planActive) {
    // plan 被撤 ⇒ 回到服务端兜底题单（题号也换成服务端现在给的那份）
    return {
      daily: {
        ...base,
        quizIds: ids.length ? [...ids] : (base.quizIds ?? []),
        planRevision: 0,
        planActive: false,
      },
      changed: true,
      created: false,
    }
  }

  return { daily: base, changed: false, created: false }
}

/** 把一道题记进 `daily.quizDoneIds`（去重）。已在里面则原样返回同一个对象。 */
export function markQuizDone(daily: DailySection, qid: string): DailySection {
  const done = daily.quizDoneIds ?? []
  if (done.includes(qid)) return daily
  return { ...daily, quizDoneIds: [...done, qid] }
}

/**
 * 把一道题记进 `daily.reviewDoneIds`（去重）。已在里面则原样返回同一个对象。
 *
 * Stage 3 的复习队列用得到：一张卡对应今天 `reviewIds` 里的题，评分后要留痕
 * （与旧控制台 `web/js/app.js` 的"复习线进度"同口径）。
 */
export function markReviewDone(daily: DailySection, qid: string): DailySection {
  const done = daily.reviewDoneIds ?? []
  if (done.includes(qid)) return daily
  return { ...daily, reviewDoneIds: [...done, qid] }
}

/**
 * 今日题单是否全部做完。
 *
 * ⚠️ 与旧实现有一处**有意的差异**：旧 `dailyProgress()` 把空数组当"全都做完"
 * （`!d.quizIds.length || ...`），那是给"三条任务线都没东西"兜底的。
 * Stage 2 只有练题一条线，照抄的话**题库为空的那天打开页面就会自动打卡**。
 * 故这里要求 `quizIds 非空`（ADR-035 偏差 3）。
 */
export function allQuizDone(daily: DailySection | null | undefined): boolean {
  const ids = daily?.quizIds ?? []
  if (ids.length === 0) return false
  const done = daily?.quizDoneIds ?? []
  return ids.every((id) => done.includes(id))
}

/** 服务端题单的 id 列表（`questions` 的顺序就是题单顺序）。 */
export function questionIds(questions: readonly DailyQuestion[] | null | undefined): string[] {
  return (questions ?? []).map((q) => q.id)
}

// ---------------------------------------------------------------- 引擎

/**
 * 同步引擎。**不依赖 React** —— 单测直接 `new SyncEngine({...})` 驱动；
 * 组件侧通过 `useSyncSnapshot()` 读、通过 `mutate()` 写。
 */
export class SyncEngine {
  private data: BlobData = {}
  private serverVersion = 0
  private status: SyncStatus = 'idle'
  private lastSyncAt: number | null = null
  private error: string | null = null
  private staleSections: string[] = []
  private readonly pending = new Map<WritableSection, BlobSection>()
  private stamps: Record<string, number> = {}
  private readonly listeners = new Set<() => void>()
  private timer: ReturnType<typeof setTimeout> | null = null
  private inflight: Promise<void> | null = null
  private snapshot: SyncSnapshot

  private readonly options: SyncEngineOptions

  constructor(options: SyncEngineOptions) {
    this.options = options
    this.snapshot = this.buildSnapshot()
  }

  // ---- 读

  private now(): number {
    return this.options.now ? this.options.now() : Date.now()
  }

  private buildSnapshot(): SyncSnapshot {
    return {
      data: this.data,
      serverVersion: this.serverVersion,
      status: this.status,
      lastSyncAt: this.lastSyncAt,
      pending: [...this.pending.keys()],
      staleSections: this.staleSections,
      error: this.error,
    }
  }

  private emit(): void {
    this.snapshot = this.buildSnapshot()
    for (const fn of this.listeners) fn()
  }

  /** 订阅（`useSyncExternalStore` 用）；返回退订函数。 */
  readonly subscribe = (fn: () => void): (() => void) => {
    this.listeners.add(fn)
    return () => {
      this.listeners.delete(fn)
    }
  }

  /** 稳定引用：状态没变时必须返回**同一个**对象，否则 React 会无限重渲染。 */
  readonly getSnapshot = (): SyncSnapshot => this.snapshot

  getData(): BlobData {
    return this.data
  }

  readDaily(): DailySection {
    return (asSection(this.data.daily) as DailySection | null) ?? {}
  }

  // ---- 生命周期

  /** 首次拉取（幂等：重复调用只是再拉一次服务端真值）。 */
  async start(): Promise<void> {
    try {
      const envelope = await this.options.getState()
      this.adopt(envelope, 'synced')
    } catch (err) {
      this.status = errorKind(err) === 'unauthorized' ? 'unauth' : 'offline'
      this.error = errorMessage(err)
      this.emit()
    }
  }

  /** 手动重新同步（诊断浮层里的按钮）：丢掉待写队列，重新以服务端为准。 */
  async resync(): Promise<void> {
    this.pending.clear()
    this.staleSections = []
    this.emit()
    await this.start()
  }

  private adopt(envelope: BlobEnvelope, status: SyncStatus): void {
    this.data = { ...(envelope.data ?? {}) }
    this.serverVersion = Number(envelope.server_version) || 0
    this.stamps = {}
    for (const [key, value] of Object.entries(this.data)) {
      this.stamps[key] = toNum(asSection(value)?.updated_at)
    }
    this.overlayPending()
    this.status = status
    this.error = null
    this.lastSyncAt = this.now()
    this.emit()
  }

  /** 把尚未上行的本地改动叠回 `data`（上行期间用户又改了东西时用）。 */
  private overlayPending(): void {
    if (this.pending.size === 0) return
    const next: BlobData = { ...this.data }
    for (const [key, value] of this.pending) next[key] = value
    this.data = next
  }

  // ---- 写

  /**
   * 改一个段的本地值并排队上行。
   *
   * 白名单在**运行时**也守一遍：`attempts` / `settings` 传进来会被静默忽略
   * （类型层已经挡住，这层是给"有人用 `as any` 绕过"准备的）。
   */
  mutate(section: WritableSection, updater: (current: BlobSection) => BlobSection): void {
    if (!(WRITABLE_SECTIONS as readonly string[]).includes(section)) return
    const current = asSection(this.data[section]) ?? {}
    const next = updater(current)
    this.data = { ...this.data, [section]: next }
    this.pending.set(section, next)
    this.schedule()
    this.emit()
  }

  private schedule(): void {
    if (this.timer !== null) return
    const ms = this.options.debounceMs ?? DEFAULT_DEBOUNCE_MS
    this.timer = setTimeout(() => {
      this.timer = null
      void this.flush()
    }, ms)
  }

  /** 立刻把待写队列推上去（页面卸载 / 切后台时调用）。并发调用会排队。 */
  async flush(): Promise<void> {
    if (this.timer !== null) {
      clearTimeout(this.timer)
      this.timer = null
    }
    if (this.inflight) await this.inflight.catch(() => undefined)
    if (this.pending.size === 0) return
    const run = this.runOnce()
    this.inflight = run
    try {
      await run
    } finally {
      if (this.inflight === run) this.inflight = null
    }
  }

  private async runOnce(): Promise<void> {
    const sections = new Map(this.pending)
    this.pending.clear()
    this.staleSections = []
    this.status = 'syncing'
    this.error = null
    this.emit()

    const now = this.now()
    const delta: BlobData = {}
    const stamps: Record<string, number> = {}
    for (const [name, value] of sections) {
      // 关键：`prev` 用**本段上一次用过的时间戳**（不是自己的 `updated_at`），
      // 保证"同一毫秒连改两次"仍然严格递增（服务端 `a <= b` 即丢）。
      const stamped = touchSection(value, this.stamps[name], now)
      delta[name] = stamped
      stamps[name] = toNum(stamped.updated_at)
    }

    try {
      const envelope = await this.options.putState(delta, this.serverVersion)
      this.finishSuccess(envelope, stamps)
    } catch (err) {
      if (errorKind(err) === 'conflict') {
        const latest = conflictLatest(err)
        if (latest) {
          const replayed = await this.replay(delta, latest)
          if (replayed) return
          this.requeue(sections)
          this.status = 'conflict'
          this.error = '服务端版本连续冲突，请刷新页面重新载入'
          this.emit()
          return
        }
      }
      this.requeue(sections)
      this.fail(err)
    }
  }

  /** 409 重放：基准换成 `latest.server_version`，内容与 `latest.data` 语义合并。 */
  private async replay(delta: BlobData, latest: BlobEnvelope): Promise<boolean> {
    const now = this.now()
    const latestData = (latest.data ?? {}) as Record<string, BlobSection>
    const merged: BlobData = {}
    const stamps: Record<string, number> = {}
    for (const key of Object.keys(delta)) {
      const mine = asSection(delta[key])
      if (!mine) continue
      const theirs = asSection(latestData[key])
      const body = theirs ? mergeSection(key, mine, theirs) : mine
      const prev = Math.max(this.stamps[key] ?? 0, toNum(theirs?.updated_at))
      const stamped = touchSection(body, prev, now)
      merged[key] = stamped
      stamps[key] = toNum(stamped.updated_at)
    }
    try {
      const envelope = await this.options.putState(merged, Number(latest.server_version) || 0)
      this.finishSuccess(envelope, stamps)
      return true
    } catch {
      return false
    }
  }

  private finishSuccess(envelope: BlobEnvelope, stamps: Record<string, number>): void {
    const report = (envelope as BlobEnvelope & { merge_report?: BlobMergeReport }).merge_report
    const stale = Array.isArray(report?.stale) ? report.stale : []
    this.data = { ...(envelope.data ?? {}) }
    this.serverVersion = Number(envelope.server_version) || 0
    for (const [key, value] of Object.entries(stamps)) {
      this.stamps[key] = Math.max(this.stamps[key] ?? 0, value)
    }
    for (const name of stale) {
      // 服务端没收下 ⇒ 时间戳对齐到它那份，用户下一次操作就能盖过（自愈，不原地卡住）
      const serverStamp = toNum(asSection((this.data as Record<string, unknown>)[name])?.updated_at)
      this.stamps[name] = Math.max(this.stamps[name] ?? 0, serverStamp)
    }
    this.overlayPending()
    this.lastSyncAt = this.now()
    this.error = null
    this.staleSections = stale

    if (stale.length > 0) {
      this.status = 'stale'
      this.options.onNotice?.({
        tone: 'warn',
        message: `服务端判定 ${stale.join(' / ')} 这一段过旧、没有收下（已按服务端版本对齐，请再操作一次）`,
      })
    } else {
      this.status = 'synced'
    }
    this.emit()
  }

  /**
   * **设置段**（`blob.settings`）的显式写（ADR-063）。
   *
   * 为什么不走 `mutate()`：`settings` 的合并规则是 `server_authoritative`，它**不在**
   * `WRITABLE_SECTIONS` 里 —— `PUT /api/state` 会整段跳过它（那是"两台设备不互踩"的保证）。
   * 所以它有自己的端点 `/api/settings`，也有自己的这条入口：一次操作 = 一次 PUT，
   * 不进 600ms 去抖队列（设置不是连点场景，语义清楚比省一次请求重要）。
   *
   * 冲突（409，另一台设备刚写过）与 `mutate()` 同款策略：取 `latest.server_version`
   * 当新基准重放一次；再失败就把错误摆到快照上（不谎报成功）。
   */
  async pushSettings(settings: Record<string, unknown>): Promise<boolean> {
    const put = this.options.putSettings
    if (!put) return false
    try {
      const envelope = await put(settings, this.serverVersion)
      this.finishSuccess(envelope, {})
      return true
    } catch (err) {
      const latest = conflictLatest(err)
      if (!latest) {
        this.fail(err)
        return false
      }
      try {
        const envelope = await put(settings, Number(latest.server_version) || 0)
        this.finishSuccess(envelope, {})
        return true
      } catch (err2) {
        this.fail(err2)
        return false
      }
    }
  }

  private requeue(sections: Map<WritableSection, BlobSection>): void {
    for (const [name, value] of sections) {
      // 上行期间用户可能又改了同一段 —— 那份更新，别用旧的盖回去
      if (!this.pending.has(name)) this.pending.set(name, value)
    }
    this.overlayPending()
  }

  private fail(err: unknown): void {
    const kind = errorKind(err)
    // 未知错误落到 `idle`（"待同步"）+ `error` 文案：不谎报成功，也不谎称离线
    this.status = kind === 'unauthorized' ? 'unauth' : kind === 'network' ? 'offline' : 'idle'
    this.error = errorMessage(err)
    this.emit()
  }
}

/** 用真实 `api` 造一个引擎（生产路径）。 */
export function createSyncEngine(overrides: Partial<SyncEngineOptions> = {}): SyncEngine {
  return new SyncEngine({
    getState: overrides.getState ?? (() => api.getState()),
    putState: overrides.putState ?? ((data, baseVersion) => api.putState(data, baseVersion)),
    putSettings: overrides.putSettings ?? ((settings, baseVersion) => api.putSettings({ base_version: baseVersion, settings })),
    ...(overrides.now === undefined ? {} : { now: overrides.now }),
    ...(overrides.debounceMs === undefined ? {} : { debounceMs: overrides.debounceMs }),
    ...(overrides.onNotice === undefined ? {} : { onNotice: overrides.onNotice }),
  })
}

// ---------------------------------------------------------------- React 侧

const SyncContext = createContext<SyncEngine | null>(null)

export interface BlobSyncProviderProps {
  children: ReactNode
  /** 注入引擎（测试用）。不传则用真实 `api` 建一个。 */
  engine?: SyncEngine
  debounceMs?: number
  onNotice?: (notice: SyncNotice) => void
}

/**
 * 同步的 Provider。
 *
 * 它负责两件事，都不该散到页面里：
 *   ① 首屏 `GET /api/state` 一次（之后由引擎自己维护）；
 *   ② **离开页面 / 切后台时立刻 flush** —— 去抖窗口 600ms 内关掉标签页是本阶段最容易
 *      丢数据的缝（`pagehide` 在移动端也会触发，比 `beforeunload` 可靠）。
 */
export function BlobSyncProvider({ children, engine, debounceMs, onNotice }: BlobSyncProviderProps) {
  const [instance] = useState(() => engine ?? createSyncEngine({
    ...(debounceMs === undefined ? {} : { debounceMs }),
    ...(onNotice === undefined ? {} : { onNotice }),
  }))

  useEffect(() => {
    void instance.start()
    const flush = () => {
      void instance.flush()
    }
    const onVisibility = () => {
      if (typeof document !== 'undefined' && document.visibilityState === 'hidden') flush()
    }
    window.addEventListener('pagehide', flush)
    document.addEventListener('visibilitychange', onVisibility)
    return () => {
      window.removeEventListener('pagehide', flush)
      document.removeEventListener('visibilitychange', onVisibility)
      flush()
    }
  }, [instance])

  return createElement(SyncContext.Provider, { value: instance }, children)
}

/** 拿到引擎本体（要调 `mutate` / `resync` 时用）。 */
export function useBlobSync(): SyncEngine {
  const engine = useContext(SyncContext)
  if (!engine) throw new Error('useBlobSync 必须在 <BlobSyncProvider> 内使用')
  return engine
}

/** 只读快照（组件里读数据 / 状态用这个）。 */
export function useSyncSnapshot(): SyncSnapshot {
  const engine = useBlobSync()
  return useSyncExternalStore(engine.subscribe, engine.getSnapshot, engine.getSnapshot)
}

/**
 * 同 `useSyncSnapshot()`，但**不在 Provider 里时返回 `null` 而不是抛错**。
 *
 * 用途（Stage 3）：`state/prefs.ts` 的 `usePrefs()` 需要读 `blob.settings` 作为兜底，
 * 而单测里经常要脱离 `BlobSyncProvider` 单独渲染一个叶子组件（例如只看设置页的步进器）。
 * 让"没有 Provider"变成一个合法的空值，比在每个调用点 try/catch 干净。
 *
 * ⚠️ 不要用它替代 `useSyncSnapshot()`：页面里缺 Provider 是**配置错误**，该炸就炸。
 */
/** 同 `useOptionalSyncSnapshot()`，但要**引擎本体**（写设置段用）。不在 Provider 里返回 null。 */
export function useOptionalSyncEngine(): SyncEngine | null {
  return useContext(SyncContext)
}

export function useOptionalSyncSnapshot(): SyncSnapshot | null {
  const engine = useContext(SyncContext)
  const subscribe = useCallback(
    (fn: () => void) => (engine ? engine.subscribe(fn) : () => {}),
    [engine],
  )
  const read = useCallback(() => (engine ? engine.getSnapshot() : null), [engine])
  return useSyncExternalStore(subscribe, read, read)
}

/** 便捷：拿 `mutate` 的稳定引用（组件里少写一行）。 */
export function useMutate(): (
  section: WritableSection,
  updater: (current: BlobSection) => BlobSection,
) => void {
  const engine = useBlobSync()
  return useCallback((section, updater) => engine.mutate(section, updater), [engine])
}

/** 只读 + 重同步（`SyncPopover` 用）。 */
export function useSyncActions(): { resync: () => Promise<void>; flush: () => Promise<void> } {
  const engine = useBlobSync()
  return useMemo(() => ({ resync: () => engine.resync(), flush: () => engine.flush() }), [engine])
}

/** 这一段是不是还在待写队列里（界面角标用）。 */
export function isPending(snapshot: SyncSnapshot, section: WritableSection): boolean {
  return snapshot.pending.includes(section)
}
