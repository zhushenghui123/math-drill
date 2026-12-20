/**
 * prefs.ts —— **本机偏好层**（Stage 3，ADR-037）。
 *
 * 为什么需要它：后端的 `settings` 段是 `server_authoritative`（`core/store.py` 的
 * `RULES["settings"]`，`PUT /api/state` **整段跳过**它）。所以"我只想改自己这台机器的
 * 考试范围 / 每日新学量 / 是否显示快捷键提示"这类界面偏好，写不进服务端 blob ——
 * 硬要写就是越权，且会被下一次合并静默丢掉。
 *
 * 于是分成两层，边界写死在这里：
 *   · **本机偏好**（本文件，`localStorage['math_drill_prefs_v1']`）：随浏览器走，即时生效，
 *     离线可用。它**只影响界面与默认值**，绝不参与做题记录。
 *   · **服务端真值**（`blob.settings`，SQLite）：`examTrack` / `examDate` / `dailyNew` 的
 *     初始值从那里**读**（旧控制台写过的话就沿用），前端**永远不写**。
 *
 * 三层取值顺序（`mergePrefs()` 是唯一的合并点）：
 *   `DEFAULT_PREFS`  ←  `blob.settings`（同名键）  ←  `localStorage`（只含用户显式设过的键）
 * 中间那层"回落"能成立的关键：存储里**只存用户写过的那几个键**（部分对象），
 * 而不是存一份全量快照 —— 存全量就等于"用户一改设置就把服务端初始值永久盖成默认值"。
 */

import { useMemo, useSyncExternalStore } from 'react'
import { useOptionalSyncEngine, useOptionalSyncSnapshot } from '../state/blobSync'

/** localStorage 的键。**改名等于丢用户的偏好**，别动。 */
export const PREFS_KEY = 'math_drill_prefs_v1'

/** 考试轨道（与 `kp.exam` 的 `m1` / `m2` / `m3` 一一对应）。 */
export type ExamTrack = 'math1' | 'math2' | 'math3'

export const EXAM_TRACK_IDS = ['math1', 'math2', 'math3'] as const

export const EXAM_TRACK_LABEL: Record<ExamTrack, string> = {
  math1: '数学一',
  math2: '数学二',
  math3: '数学三',
}

/** `math1 → m1`（`kp.exam` 里用的是缩写）。 */
const TRACK_SHORT: Record<ExamTrack, string> = {
  math1: 'm1',
  math2: 'm2',
  math3: 'm3',
}

export interface Prefs {
  examTrack: ExamTrack
  /** `YYYY-MM-DD`；`''` = 没设（今日页就不显示倒计时）。 */
  examDate: string
  /** 每日新学考点数，1–6。 */
  dailyNew: number
  /** 是否显示快捷键提示条（刷题页底部 / 各输入控件旁的那几句）。 */
  showKeyboardHints: boolean
}

/** 合并的兜底层。**任何一层缺字段都落到这里**。 */
export const DEFAULT_PREFS: Prefs = {
  examTrack: 'math1',
  examDate: '',
  dailyNew: 2,
  showKeyboardHints: true,
}

/** `dailyNew` 的合法区间（与旧控制台的步进器一致）。 */
export const DAILY_NEW_MIN = 1
export const DAILY_NEW_MAX = 6

/** 用户可以显式设的键（`Partial` 的白名单，越界的键一律忽略）。 */
const PREF_KEYS = ['examTrack', 'examDate', 'dailyNew', 'showKeyboardHints'] as const

// ---------------------------------------------------------------- 纯函数

function clampInt(value: unknown, min: number, max: number, fallback: number): number {
  const n = typeof value === 'number' ? value : typeof value === 'string' ? Number(value) : NaN
  if (!Number.isFinite(n)) return fallback
  return Math.min(max, Math.max(min, Math.round(n)))
}

/** `YYYY-MM-DD` 才收；其它形状当成"没设"。 */
function coerceDate(value: unknown): string | null {
  if (typeof value !== 'string') return null
  const trimmed = value.trim()
  if (!trimmed) return ''
  return /^\d{4}-\d{2}-\d{2}$/.test(trimmed) ? trimmed : null
}

function coerceTrack(value: unknown): ExamTrack | null {
  return typeof value === 'string' && (EXAM_TRACK_IDS as readonly string[]).includes(value)
    ? (value as ExamTrack)
    : null
}

/**
 * 把任意来源（localStorage 的 JSON / blob 的 `settings`）收成一个**只含合法键**的部分对象。
 *
 * ⚠️ 认不出的值一律**丢掉这一键**（不是填默认值）—— 丢掉才能让上一层回落生效；
 * 填默认值等于"脏数据把用户的真实设置覆盖成默认"。
 */
export function coercePrefs(raw: unknown): Partial<Prefs> {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return {}
  const src = raw as Record<string, unknown>
  const out: Partial<Prefs> = {}

  const track = coerceTrack(src.examTrack)
  if (track) out.examTrack = track

  const date = coerceDate(src.examDate)
  if (date !== null) out.examDate = date

  if (src.dailyNew !== undefined && src.dailyNew !== null) out.dailyNew = clampInt(src.dailyNew, DAILY_NEW_MIN, DAILY_NEW_MAX, DEFAULT_PREFS.dailyNew)
  if (typeof src.showKeyboardHints === 'boolean') out.showKeyboardHints = src.showKeyboardHints

  return out
}

/**
 * 三层的唯一合并点。
 *
 * @param local    用户在本机显式设过的键（部分对象）
 * @param settings 服务端 `blob.settings`（可能为 `null`，也可能带一堆无关键如 `llm`）
 */
export function mergePrefs(local: unknown, settings: unknown): Prefs {
  return { ...DEFAULT_PREFS, ...coercePrefs(settings), ...coercePrefs(local) }
}

/**
 * `kp.exam` 是否落在某个考试范围内。
 *
 * 真实取值只有三种（实测 6120 题库的 68 个考点）：`'all'`（43 个）、`'m1'`（5 个）、
 * `'m1,m3'`（20 个）—— 概率与统计那 18 个全是 `m1` 或 `m1,m3`，所以"数学二"必然把它们全部滤掉。
 * `null` / `''` 当作 `all`（历史数据没有这一列时不该把考点藏起来）。
 */
export function examMatches(exam: string | null | undefined, track: ExamTrack): boolean {
  if (!exam) return true
  const raw = exam.trim().toLowerCase()
  if (!raw || raw === 'all') return true
  return raw.split(',').map((part) => part.trim()).includes(TRACK_SHORT[track])
}

// ---------------------------------------------------------------- 本机存储

/**
 * 取 `window.localStorage`（拿不到就 `null`）。
 *
 * ⚠️ 必须写 `window.localStorage` 而不是裸 `localStorage`：
 * Node 22 起自带一个"实验性" `localStorage` 全局，未配 `--localstorage-file` 时它是
 * **undefined**，会盖住 jsdom / 浏览器提供的那个 ⇒ 裸引用在测试环境里恒为 undefined，
 * 于是"写进去了但读不到"。显式走 `window` 就与运行环境无关。
 * 另外三个 try/catch 覆盖：SSR（没有 window）、隐私模式、配额写满。
 */
function storage(): Storage | null {
  try {
    if (typeof window === 'undefined') return null
    return window.localStorage ?? null
  } catch {
    return null
  }
}

function storageGet(): string | null {
  try {
    return storage()?.getItem(PREFS_KEY) ?? null
  } catch {
    return null
  }
}

function storageSet(value: string): void {
  try {
    storage()?.setItem(PREFS_KEY, value)
  } catch {
    /* 写不进去（配额 / 隐私模式）就当没设：偏好丢了不影响做题 */
  }
}

function storageClear(): void {
  try {
    storage()?.removeItem(PREFS_KEY)
  } catch {
    /* 同上 */
  }
}

// ---- 模块级缓存：`useSyncExternalStore` 要求 `getSnapshot()` 在没变时返回**同一个对象**，
//      每次现解析会让 React 判定"每次都变了" ⇒ 无限重渲染。缓存按**原始字符串**失效。
let cachedRaw: string | null | undefined
let cachedLocal: Partial<Prefs> = {}
const listeners = new Set<() => void>()

/** 本机显式设过的键（部分对象）。**引用稳定**。 */
export function getLocalPrefs(): Partial<Prefs> {
  const raw = storageGet()
  if (raw === cachedRaw) return cachedLocal
  cachedRaw = raw
  if (!raw) {
    cachedLocal = {}
    return cachedLocal
  }
  let parsed: unknown = null
  try {
    parsed = JSON.parse(raw) as unknown
  } catch {
    parsed = null
  }
  cachedLocal = coercePrefs(parsed)
  return cachedLocal
}

/** 订阅本机偏好的变化（同标签页内即时；跨标签页另见下面对 `storage` 事件的桥接）。 */
export function subscribePrefs(fn: () => void): () => void {
  listeners.add(fn)
  return () => {
    listeners.delete(fn)
  }
}

function emit(): void {
  for (const fn of listeners) fn()
}

/**
 * 写一组偏好（**只写传进来的键**，其余键保持原样）。
 *
 * @returns 写完之后的本机部分对象
 */
export function setPrefs(patch: Partial<Prefs>): Partial<Prefs> {
  const current = getLocalPrefs()
  const next: Record<string, unknown> = { ...current }
  for (const key of PREF_KEYS) {
    if (!(key in patch)) continue
    const value = patch[key]
    if (value === undefined) continue
    next[key] = value
  }
  const cleaned = coercePrefs(next)
  storageSet(JSON.stringify(cleaned))
  cachedRaw = undefined // 强制下一次 getLocalPrefs() 重新解析
  emit()
  return getLocalPrefs()
}

/** 清空本机偏好（服务端 `settings` 的初始值会重新生效）。 */
export function resetPrefs(): void {
  storageClear()
  cachedRaw = undefined
  emit()
}

/** 测试用：把模块级缓存与订阅者都清掉（localStorage 由用例自己清）。 */
export function resetPrefsForTests(): void {
  cachedRaw = undefined
  cachedLocal = {}
  listeners.clear()
}

// 跨标签页同步：另一个标签页改了偏好，这个标签页也该跟着变（否则两个窗口的开关会打架）。
if (typeof window !== 'undefined' && typeof window.addEventListener === 'function') {
  window.addEventListener('storage', (event) => {
    if (event.key !== PREFS_KEY) return
    cachedRaw = undefined
    emit()
  })
}

// ---------------------------------------------------------------- React 层

/** 只读本机部分对象（不合并服务端）。没有 Provider 也能用。 */
export function useLocalPrefs(): Prefs {
  const local = useSyncExternalStore(subscribePrefs, getLocalPrefs, getLocalPrefs)
  return useMemo(() => mergePrefs(local, null), [local])
}

/**
 * 全站读偏好的**唯一入口**：本机偏好 ⊕ 服务端 `settings` 的初始值。
 *
 * 必须在 `<BlobSyncProvider>` 内使用才能拿到兜底层；不在 Provider 里时自动退化成"只有本机"，
 * 不抛错（设置页/知识树在单测里可以脱离 Provider 渲染）。
 */
export function usePrefs(): Prefs {
  const local = useSyncExternalStore(subscribePrefs, getLocalPrefs, getLocalPrefs)
  const snapshot = useOptionalSyncSnapshot()
  const settings = snapshot?.data.settings ?? null
  return useMemo(() => mergePrefs(local, settings), [local, settings])
}

/**
 * 写偏好的稳定引用集合（组件里少写几层）。
 *
 * ⚠️ **ADR-063 起这里会同时推到服务端**（`PUT /api/settings`）：设置不再只是本机的事。
 * 推的是**生效值**（`mergePrefs(本机, 服务端)` 后的四键全量），不是"本机那几个显式键"——
 * 否则"我改了一下每日新学量"会把服务端那份考试轨道**清掉**（层叠兜底会退回默认）。
 * 本机那一份仍然写（离线可用、即时生效），服务端那一份是给别的设备兜底的。
 *
 * 没有 `BlobSyncProvider`（单测叶子组件）时 `engine` 为 null ⇒ 退化成纯本机，不抛错。
 */
export function usePrefsActions(): {
  set: (patch: Partial<Prefs>) => Partial<Prefs>
  reset: () => void
} {
  const engine = useOptionalSyncEngine()
  return useMemo(
    () => ({
      set: (patch: Partial<Prefs>) => {
        const local = setPrefs(patch)
        if (engine) {
          const settings = engine.getData().settings ?? null
          void engine.pushSettings({ ...mergePrefs(local, settings) })
        }
        return local
      },
      reset: () => {
        resetPrefs()
        // 服务端也清空 ⇒ 生效值回到 DEFAULT_PREFS（只清本机的话，另一台设备的设置还会兜回来）
        if (engine) void engine.pushSettings({})
      },
    }),
    [engine],
  )
}
