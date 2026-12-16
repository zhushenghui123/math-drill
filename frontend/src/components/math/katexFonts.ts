/**
 * katexFonts.ts —— KaTeX **字体闸**（ADR-033 的直接迁移，状态机一字不改）。
 *
 * 为什么需要它（这不是"加载失败就降级"的通用套路，是一个具体的、静默改数学的事故）：
 *   KaTeX 画「≠」不是画一个字，而是把**字体私有区**的斜线字形 U+E020 叠在「=」上
 *   （`.rlap` 覆盖层）。字体没到位时那个私有区字形**什么都不画** ⇒ 屏幕上只剩「=」
 *   ⇒ `f(x) ≠ 0` 变成 `f(x) = 0`。**数学含义被改掉，且一声不响。**
 *   所以判据是：字体没确认到位就不让 KaTeX 上，退回原文
 *   （宁可看到 `\neq 0`，也不许看到 `=0`）。
 *
 * ⚠️⚠️ 第一版实现的两个坑（都写在 ADR-033 里，这里再写一遍因为它们**都很容易重犯**）：
 *
 *   ① **不能只信 `document.fonts.check()`**。全新页面上"字体还没被用过"⇒ check 恒为
 *      `false` ⇒ 闸拦住第一次渲染 ⇒ 字体永远不被请求 ⇒ check 永远 false。
 *      **自我锁死**，整页退化成 LaTeX 原文。
 *      正解：主动 `fonts.load()` 把字体真正拉下来，按结果落定 ok/failed；
 *      `pending` 期间**一律放行**（不能因为"还没下完"就整页降级）。
 *
 *   ② **`fonts.load()` 各自 resolve 成数组**，`Promise.all` 会把它们**再套一层**
 *      ⇒ 必须摊平。不摊平就永远判不出 loaded（第一版写成 `faces.every(...)`，
 *      结果是"永远 failed"，整站退化成原文）。
 */

export type KatexFontState = 'pending' | 'ok' | 'failed'

/** `FontFace` 的最小可用面（只为可测；真实对象上字段远不止这些）。 */
export interface FontFaceLike {
  family?: string
  status?: string
}

/**
 * `document.fonts` 的最小可用面。
 *
 * ⚠️ 这里刻意**不**照抄 TS 的 `lib.dom.d.ts`：那里的 `FontFaceSet.load()` 声明为
 * `Promise<FontFaceSet>`，而**运行时实际 resolve 成 `Array<FontFace>`**（MDN）。
 * 按 DOM 类型写会得到"这个 Promise 没有 length"的假类型，进而把展平那一步写成死代码。
 * 所以这里按**运行时真相**声明，并在取值处做一次显式断言。
 */
export interface FontFaceSetLike {
  load(font: string): Promise<readonly FontFaceLike[]>
}

export interface ProbeOptions {
  /** 注入点（默认取 `document.fonts`）；测试与 SSR 用它。 */
  fonts?: FontFaceSetLike | null
  /** 告警回调（默认 `console.warn`）。**只在 failed 时调用一次**。 */
  warn?: (message: string) => void
  /** 探测判定为 failed 时的回调（旧实现用它触发重渲染，把原文顶上去）。 */
  onFailed?: () => void
  /** 探测哪些 family（默认 KaTeX_Main + KaTeX_Math）。 */
  families?: readonly string[]
}

/** 默认探测的两个 family：主字体与数学字体，缺任一个都会丢私有区字形。 */
export const DEFAULT_FAMILIES = ['KaTeX_Main', 'KaTeX_Math'] as const

/** 探测用的字号（`load()` 需要一个完整的 font 简写）。 */
const PROBE_SIZE = '16px'

export const WARN_MESSAGE =
  'KaTeX 字体没加载上：公式退回原文（避免 ≠ 静默退化成 =）—— 强制刷新一下（Ctrl+Shift+R）'

let state: KatexFontState = 'pending'
let warned = false
const listeners = new Set<(next: KatexFontState) => void>()

function setState(next: KatexFontState): KatexFontState {
  state = next
  for (const fn of listeners) {
    try {
      fn(next)
    } catch {
      /* 监听者自己出错不该影响字体闸 */
    }
  }
  return state
}

/** 当前状态（`pending` / `ok` / `failed`）。 */
export function getKatexFontState(): KatexFontState {
  return state
}

/** 读状态 + 订阅变化（React 组件用 `useSyncExternalStore` 接它）。 */
export function subscribeKatexFonts(fn: (next: KatexFontState) => void): () => void {
  listeners.add(fn)
  return () => {
    listeners.delete(fn)
  }
}

/** 仅供测试：把闸复位到初始态。 */
export function resetKatexFonts(initial: KatexFontState = 'pending'): void {
  state = initial
  warned = false
}

/**
 * **字体闸**：`pending` 与 `ok` 都放行，只有 `failed` 拦。
 *
 * 为什么 pending 放行：见文件头坑①。第一次渲染时字体通常还在下载，
 * 拦住它等于阻止字体被请求 —— 那才是真的永远 failed。
 */
export function katexFontsOkay(): boolean {
  return state !== 'failed'
}

function warnOnce(message: string, warn?: (m: string) => void): void {
  if (warned) return
  warned = true
  try {
    if (warn) warn(message)
    else if (typeof console !== 'undefined' && typeof console.warn === 'function') {
      console.warn(`[math-drill] ${message}`)
    }
  } catch {
    /* 告警本身失败不该再抛 */
  }
}

/**
 * 把 `Promise.all` 的**二维**结果摊平成一维。
 *
 * 输入可能是：`[Array<FontFace>, Array<FontFace>]`（浏览器真相）
 * 也可能是：`[FontFaceSetLike, FontFaceSetLike]`（若实现按 DOM 类型返回集合对象）。
 * 两种都摊平 —— 这一处容错比"再猜一次运行时"便宜得多。
 */
export function flattenFaces(lists: readonly unknown[]): FontFaceLike[] {
  const out: FontFaceLike[] = []
  for (const item of lists) {
    if (!item) continue
    if (Array.isArray(item)) {
      out.push(...(item as FontFaceLike[]))
      continue
    }
    if (typeof item === 'object' && Symbol.iterator in (item as object)) {
      out.push(...(item as Iterable<FontFaceLike>))
      continue
    }
    out.push(item as FontFaceLike)
  }
  return out
}

/** 判据与旧实现一致：至少拿到一个 face，且没有任何一个是 `error`。 */
function facesLookOkay(faces: readonly FontFaceLike[]): boolean {
  if (faces.length === 0) return false
  return !faces.some((f) => f && f.status === 'error')
}

function resolveFonts(opts: ProbeOptions): FontFaceSetLike | null {
  if ('fonts' in opts) return opts.fonts ?? null
  if (typeof document === 'undefined') return null
  const set = document.fonts as unknown as FontFaceSetLike | undefined
  if (!set || typeof set.load !== 'function') return null
  return set
}

/**
 * 主动探测一次字体，按结果落定 `ok` / `failed`。
 *
 * 返回最终状态（也写进模块状态）。**幂等**：重复调用只是再探一次。
 */
export async function probeKatexFonts(opts: ProbeOptions = {}): Promise<KatexFontState> {  const families = opts.families ?? DEFAULT_FAMILIES
  const fail = (): KatexFontState => {
    warnOnce(WARN_MESSAGE, opts.warn)
    const settled = setState('failed')
    if (opts.onFailed) {
      try {
        opts.onFailed()
      } catch {
        /* 回调失败不该影响闸 */
      }
    }
    return settled
  }

  try {
    const fonts = resolveFonts(opts)
    if (!fonts || typeof fonts.load !== 'function') {
      // 没有 Font Loading API（老环境 / jsdom 默认）：无从判断 ⇒ 当作 ok，
      // 不做"因为探测不了所以全站降级"这种更糟的选择。
      return setState('ok')
    }

    const lists = await Promise.all(families.map((family) => fonts.load(`${PROBE_SIZE} ${family}`)))
    const faces = flattenFaces(lists)
    if (!facesLookOkay(faces)) return fail()
    return setState('ok')
  } catch {
    // `load()` 抛异常 / reject：字体确实拿不到，这是真实的失败模式（受限网络、构建漏打包字体）。
    return fail()
  }
}

/** 进行中的那一次探测（同一批挂载的组件共用它，不重复请求字体）。 */
let inflight: Promise<KatexFontState> | null = null

/**
 * "**确保探过一次**"：已经落定（ok/failed）就直接返回，否则复用同一次探测。
 *
 * 为什么需要：字体闸是**页面级**的事，不该每个 `<MathText>` 都发一轮 `fonts.load()`。
 * 而 `pending` 期间首次挂载的那一批组件会同时醒来 —— 用模块级 promise 收口即可。
 */
export function ensureKatexFontsProbed(opts: ProbeOptions = {}): Promise<KatexFontState> {
  if (state !== 'pending') return Promise.resolve(state)
  if (inflight) return inflight
  inflight = probeKatexFonts(opts).finally(() => {
    inflight = null
  })
  return inflight
}
