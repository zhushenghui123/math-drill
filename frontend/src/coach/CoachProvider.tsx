/**
 * CoachProvider —— 教练（agent v2）在研数控制台里的**唯一顶层接线**。
 *
 * ## 为什么 Provider 在顶层、页面却懒加载
 *
 * 1. **切路由保活**：用户在 `/coach` 与 `/qbank` / `/drill` 之间来回切时，
 *    `CoachProvider` 一直挂着 ⇒ `store` 与 `runtime` 不重建 ⇒
 *    SSE 流不中断、草稿不丢、待审批卡片不丢。（如果 Provider 放在路由元素里，
 *    切一次路由就会 `dispose()` 掉流，正在生成的那一轮直接断。）
 * 2. **首屏不付费**：Provider 只依赖 `store` / `runtime` / `transport`（纯 TS），
 *    不 import `react-markdown` / `rehype-katex`。跟着 `React.lazy` 的页面走，
 *    没点开教练的用户不会下载 Markdown 渲染链。
 *
 * ## ⚠️ 懒启动：挂载时**一个请求都不发**
 *
 * 这是硬约束，不是优化。线上 `math.zhu2006.xyz` 是多用户 Authelia：
 * 不是站主的用户逛今日/题库时，如果 `CoachProvider` 一挂载就去问
 * `getAuthStatus()` / `listSessions()`，他们会在控制台里看到一串 403，
 * 而他们压根没点过"教练"。同时既有页面单测（Today/Drill/Qbank）也会
 * 被这些意外请求打断。
 *
 * 所以：**只有进到 `/coach`、由 `CoachPage` 调 `ensureInitialized()`**
 * 才首次发请求。
 */

import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
  useSyncExternalStore,
  type ReactNode,
} from 'react'
import { Store } from './store'
import { createRuntime, type Runtime } from './runtime'
import * as api from './transport'
import type { CoachAuthFailureKind, MetaResponse } from './transport'

/**
 * 鉴权/可用性门面。
 *
 * | gate | 含义 | 界面 |
 * |---|---|---|
 * | `idle` | 还没初始化（用户没进教练页） | 什么都不画 |
 * | `checking` | 正在问 `/coach-api/auth/status` | 骨架 |
 * | `ready` | 可用 | 正常聊天界面 |
 * | `login` | 口令模式且未登录 | 口令表单 |
 * | `forbidden` | **反代身份闸不认识你** | "当前账号无权使用教练"（**没有口令框**） |
 * | `session-expired` | 反代重定向 / HTML 登录页 | "登录态已失效，请刷新" |
 * | `error` | 其它失败（5xx / 网络） | 错误文案 + 重试 |
 */
export type CoachGate =
  | 'idle'
  | 'checking'
  | 'ready'
  | 'login'
  | 'forbidden'
  | 'session-expired'
  | 'error'

export interface CoachContextValue {
  store: Store
  runtime: Runtime
  gate: CoachGate
  meta: MetaResponse | null
  /** `gate === 'error'` 时的文案。 */
  gateError: string | null
  /**
   * 能不能"退出登录"：**只有口令模式**（`auth_required === true`）才是 `true`。
   *
   * 本机零配置 / 反代身份模式下压根没有"登录"这回事 —— 渲染一个点了只会 400
   * 的退出按钮是噪音（而且会让人以为自己在别的鉴权模式里）。
   */
  canLogout: boolean
  /** 进入教练页时调；幂等（只真正初始化一次）。 */
  ensureInitialized: () => void
  /** 口令模式下提交口令；成功后拉 meta + sessions。 */
  loginWithToken: (token: string) => Promise<void>
  /** 从 `error` / `session-expired` 重来一次。 */
  retry: () => void
  /** 退出（口令模式）：清本地状态回到登录门。 */
  logout: () => Promise<void>
}

const CoachContext = createContext<CoachContextValue | null>(null)

/** 把 `CoachAuthError.kind` 映射到门面。 */
function gateOf(kind: CoachAuthFailureKind): CoachGate {
  switch (kind) {
    case 'forbidden':
      return 'forbidden'
    case 'unauthorized':
      return 'login'
    case 'redirect':
    case 'login-page':
      return 'session-expired'
  }
}

export function CoachProvider({ children }: { children: ReactNode }): React.JSX.Element {
  // ⚠️ 只造一次。`useRef` 而不是 `useMemo`：StrictMode 的双调用不该造出两个
  //    runtime（会双订阅 SSE，draft 串写）。
  const storeRef = useRef<Store | null>(null)
  if (storeRef.current === null) storeRef.current = new Store()
  const store = storeRef.current

  const runtimeRef = useRef<Runtime | null>(null)
  if (runtimeRef.current === null) runtimeRef.current = createRuntime(store)
  const runtime = runtimeRef.current

  const [gate, setGate] = useState<CoachGate>('idle')
  const [gateError, setGateError] = useState<string | null>(null)
  const [meta, setMeta] = useState<MetaResponse | null>(null)
  /** `/auth/status` 说"要口令"吗。决定退出按钮是否存在。 */
  const [authRequired, setAuthRequired] = useState(false)

  /** 真正跑过一次初始化没有（`ensureInitialized` 幂等）。 */
  const initedRef = useRef(false)
  /** 在飞的初始化（并发调用合并）。 */
  const inflightRef = useRef<Promise<void> | null>(null)

  const pullData = useCallback(async (): Promise<void> => {
    // meta 拿不到不影响对话（状态栏少一块而已）—— 所以单独 try。
    try {
      setMeta(await api.getMeta())
    } catch {
      // 静默：`getMeta` 是 `request()`，鉴权失败会抛 `CoachAuthError`，
      // 那种情况下面的 loadSessions 会再触发一次（并且 store.authFailure 会接管门面）。
      // 这里**不**吞掉"鉴权失败"的语义：见下面的 catch 分支。
    }
    await runtime.loadSessions()
  }, [runtime])

  const init = useCallback(async (): Promise<void> => {
    setGate('checking')
    setGateError(null)
    try {
      const st = await api.getAuthStatus()
      setAuthRequired(st.auth_required === true)
      // ⚠️ 顺序：先判"无权"，再判"要口令"。
      //
      //    `proxy_user_required && !authenticated` = 反代身份闸不认识你。
      //    此时**绝不能**渲染口令登录框 —— 口令模式根本没开，输什么都是 401，
      //    用户会被困在一个永远进不去的表单里（而且他其实是登录着的，
      //    只是不是站主本人）。
      if (st.proxy_user_required === true && !st.authenticated) {
        setGate('forbidden')
        return
      }
      if (st.auth_required && !st.authenticated) {
        setGate('login')
        return
      }
      setGate('ready')
      await pullData()
    } catch (e) {
      if (e instanceof api.CoachAuthError) {
        setGate(gateOf(e.kind))
        return
      }
      setGateError(e instanceof Error ? e.message : String(e))
      setGate('error')
    }
  }, [pullData])

  const ensureInitialized = useCallback((): void => {
    if (initedRef.current) return
    initedRef.current = true
    const p = init()
    inflightRef.current = p
    void p.finally(() => {
      inflightRef.current = null
    })
  }, [init])

  const retry = useCallback((): void => {
    // 重试要**真的**重来：清掉 store 里那条鉴权失败，否则门面会被它拽回
    // `forbidden`/`session-expired`（下面的订阅 effect 立刻生效）。
    store.clearAuthFailure()
    initedRef.current = true
    const p = init()
    inflightRef.current = p
    void p.finally(() => {
      inflightRef.current = null
    })
  }, [init, store])

  /**
   * 运行途中的鉴权失败 → 立刻切门面。
   *
   * ⚠️ 只在 `gate === 'ready'` 之后才有意义（初始化阶段自己会判一次）。
   *    订阅用 `store.subscribe` 而不是 selector：这里要的是"变了就切"，
   *    没有渲染输出。
   */
  useEffect(() => {
    return store.subscribe(() => {
      const kind = store.getState().authFailure
      if (kind === null) return
      setGate((prev) => (prev === 'ready' ? gateOf(kind) : prev))
    })
  }, [store])

  const loginWithToken = useCallback(
    async (token: string): Promise<void> => {
      await api.login(token)
      // 登录成功 ⇒ 清掉之前那条 authFailure（否则门面被它拽回 login/forbidden）。
      store.clearAuthFailure()
      setGate('ready')
      await pullData()
    },
    [pullData, store],
  )

  const logout = useCallback(async (): Promise<void> => {
    try {
      await api.logout()
    } catch {
      // 服务端删 Cookie 失败也要把本地清干净（否则"退不出去"）
    }
    runtime.dispose()
    store.setSessions([])
    store.setCurrentSession(null, null)
    store.setHistory([], [])
    store.clearPendingApprovals()
    store.setError(null)
    store.dismissNotice()
    store.clearAuthFailure()
    setMeta(null)
    setGate('login')
  }, [runtime, store])

  /**
   * ⚠️ **只在真正卸载时** dispose。
   *
   * 依赖数组故意留空：`runtime` / `store` 引用恒定（上面用 ref 固定），
   * 所以这条 effect 只在 Provider 卸载时跑 cleanup。切路由不会卸载 Provider
   * （它在 App 的顶层），因此切到题库再切回来流还活着。
   */
  useEffect(() => {
    const rt = runtime
    return () => {
      rt.dispose()
    }
  }, [runtime])

  /**
   * ⚠️ `useMemo` 稳定引用：这个 context 的消费者是**整页**（CoachPage）+
   *    `AppShell`（读状态点）。每次渲染新建一个 value 对象会让它们全部重渲染，
   *    而流式期 CoachProvider 自己也会因为 `gate` 之外的状态变化而重渲染。
   */
  const value: CoachContextValue = useMemo(
    () => ({
      store,
      runtime,
      gate,
      meta,
      gateError,
      canLogout: authRequired,
      ensureInitialized,
      loginWithToken,
      retry,
      logout,
    }),
    [
      store,
      runtime,
      gate,
      meta,
      gateError,
      authRequired,
      ensureInitialized,
      loginWithToken,
      retry,
      logout,
    ],
  )

  return <CoachContext.Provider value={value}>{children}</CoachContext.Provider>
}

/** 页面内使用。没有 Provider ⇒ 抛（那是接线错误，不该静默降级）。 */
export function useCoach(): CoachContextValue {
  const ctx = useContext(CoachContext)
  if (ctx === null) {
    throw new Error('useCoach 必须在 <CoachProvider> 内使用（App.tsx 顶层已包）')
  }
  return ctx
}

export interface CoachStatus {
  /** 待人工决断的审批数（侧栏提示点用它）。 */
  pendingApprovalCount: number
  /** 是否有活跃 Run（正在流式生成）。 */
  hasActiveRun: boolean
}

const EMPTY_STATUS: CoachStatus = { pendingApprovalCount: 0, hasActiveRun: false }

/**
 * 给 `AppShell` 用的**可选**状态读取：**没有 Provider 时返回 `null`**。
 *
 * 为什么不直接 `useCoach()`：`AppShell` 在既有页面单测里是**裸渲染**的
 * （没有 CoachProvider，也不该为了侧栏一个提示点去要求它们包一层）。
 *
 * ⚠️ 这里两个 `useSyncExternalStore` 都在**无条件**调用（hook 不能条件调用），
 *    Provider 缺失时退化成 `noopSubscribe` + 常量快照 —— 于是"没装教练"的
 *    那些测试里这个组件零开销、零订阅。
 */
export function useOptionalCoachStatus(): CoachStatus | null {
  const ctx = useContext(CoachContext)
  const store: Store | null = ctx?.store ?? null

  const subscribe = useCallback(
    (cb: () => void) => (store === null ? () => {} : store.subscribe(cb)),
    [store],
  )
  const getCount = useCallback(
    () => (store === null ? 0 : store.getState().pendingApprovals.length),
    [store],
  )
  const getActive = useCallback(
    () => (store === null ? false : store.getState().activeRunId !== null),
    [store],
  )

  const pendingApprovalCount = useSyncExternalStore(subscribe, getCount, getCount)
  const hasActiveRun = useSyncExternalStore(subscribe, getActive, getActive)

  if (store === null) return null
  // 引用稳定：两个布尔/数字都没变时返回同一个对象（`AppShell` 每帧都读它）
  if (pendingApprovalCount === 0 && hasActiveRun === false) return EMPTY_STATUS
  return { pendingApprovalCount, hasActiveRun }
}
