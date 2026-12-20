/**
 * CoachPage —— 研数控制台里的「教练」页（`#/coach`）。
 *
 * ## 这个文件只做三件事
 *
 * 1. **门面分发**（`forbidden` / `session-expired` / `login` / `error` / 正常界面）；
 * 2. **布局**（顶栏 = 会话下拉 + 当前标题 + ＋新建会话；下面是全宽的对话时间线。
 *    **没有常驻会话侧栏**，也没有窄屏抽屉 —— 见 `CoachSessionMenu` 的文件头，
 *    那层高度 240px 的"白玻璃"在强制暗色下会变成一整条中灰孤岛）；
 * 3. **把 store 的选择器接到组件上**。
 *
 * 业务判断一条都不在这里 —— 它们在 `coach/store.ts`（纯状态）、
 * `coach/runtime.ts`（副作用）、`coach/transport.ts`（HTTP/SSE）。
 *
 * ## ⚠️ 三条不可退让的纪律
 *
 * · **深链绝不自动发送**：`?qid=&action=` 只建会话 + 预填输入框，人按 Enter 才发
 *   （GET 参数触发的模型调用 = 计费型 CSRF）。
 * · **HashRouter 下不能用 `window.location.search`**：那是 hash 之前那一段，
 *   永远为空。必须用 `useSearchParams()`（它读的是 hash 里的 query）。
 * · **`forbidden` 门面不许渲染口令输入框**：反代身份闸不认识你时，口令模式
 *   根本没开 —— 输什么都是 401，用户会被困在一个永远进不去的表单里。
 */

import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { useSearchParams } from 'react-router-dom'
import { Lock, Plus, RefreshCw, ShieldAlert, TriangleAlert } from 'lucide-react'

import { useCoach } from '../coach/CoachProvider'
import { useCoachTimeline, useStoreSelector } from '../coach/useCoachStore'
import { parseDeepLink, type DeepLinkIntent } from '../coach/deepLink'
import { deriveStats } from '../coach/stats'
import { conversationChars } from '../coach/context'
import { Button, Surface } from '../components/ui'
import { CoachSessionMenu } from '../components/coach/CoachSessionMenu'
import { CoachMessageList } from '../components/coach/CoachMessageList'
import { CoachApprovalBar } from '../components/coach/CoachApprovalBar'
import { CoachComposer } from '../components/coach/CoachComposer'
import { CoachContextMeter, CoachStatsPopover } from '../components/coach/CoachStatsPopover'

/**
 * 这条报错是"你还没配自己的模型 key"吗（ADR-069）。
 *
 * 判据是**后端的那句 detail**（`coach/api.py::_upstream_for_actor` 的 400）——
 * 因为 400 是这个场景在 HTTP 上唯一的信令（没有专门的 error code）。
 * 匹配不到就退回普通错误条，绝不误报一个"去设置"的按钮。
 */
export function isMissingKeyError(message: string | null): boolean {
  return message !== null && message.includes('模型 API key')
}

// ============================================================
// 门面（三种鉴权失败 + 其它错误）
// ============================================================

function CenteredCard({
  title,
  icon,
  children,
}: {
  title: string
  icon?: React.ReactNode
  children: React.ReactNode
}): React.JSX.Element {
  return (
    <div className="flex min-h-0 flex-1 items-center justify-center p-6">
      <Surface variant="sheet" className="w-[min(26rem,100%)] px-6 py-6">
        <h2 className="m-0 flex items-center gap-2 text-[15px] font-semibold tracking-[-0.01em] text-ink">
          {icon}
          {title}
        </h2>
        <div className="mt-2 text-[13px] leading-relaxed text-ink/60">{children}</div>
      </Surface>
    </div>
  )
}

function ForbiddenGate(): React.JSX.Element {
  return (
    <CenteredCard title="当前账号无权使用教练" icon={<ShieldAlert size={15} strokeWidth={1.75} className="text-warn" />}>
      {/*
        ⚠️ 这里**绝对没有**口令输入框：反代身份闸不认识你时（`proxy_user_required && !authenticated`），
        口令模式根本没开 —— 输什么都是 401。让用户去输一个永远不对的口令
        是最糟的那种"看起来能试"的死路。
      */}
      <p className="m-0">教练只对站主本人开放（它持有站主的研数凭据）。</p>
      <p className="m-0 mt-2">
        这<strong className="font-medium text-ink/75">不影响</strong>你使用研数的题库、刷题与复习 —— 从侧栏切回其它页面即可。
      </p>
    </CenteredCard>
  )
}

function SessionExpiredGate({ onRefresh }: { onRefresh: () => void }): React.JSX.Element {
  return (
    <CenteredCard title="登录态已失效" icon={<Lock size={15} strokeWidth={1.75} className="text-ink/45" />}>
      <p className="m-0">前置反代把这次请求重定向了（或回了一份登录页）。请刷新页面重新完成身份验证。</p>
      <Button variant="primary" size="md" className="mt-4" onClick={onRefresh}>
        <RefreshCw size={13} strokeWidth={1.75} aria-hidden />
        刷新页面
      </Button>
    </CenteredCard>
  )
}

function ErrorGate({ message, onRetry }: { message: string | null; onRetry: () => void }): React.JSX.Element {
  return (
    <CenteredCard title="教练暂时不可用" icon={<TriangleAlert size={15} strokeWidth={1.75} className="text-warn" />}>
      <p className="m-0 break-words">{message ?? '请求失败，请稍后重试。'}</p>
      <Button variant="secondary" size="md" className="mt-4" onClick={onRetry}>
        <RefreshCw size={13} strokeWidth={1.75} aria-hidden />
        重试
      </Button>
    </CenteredCard>
  )
}

/** 口令登录门（只有 `V2_ACCESS_TOKEN` 模式才会出现）。 */
function LoginGate({
  onSubmit,
}: {
  onSubmit: (token: string) => Promise<void>
}): React.JSX.Element {
  const [value, setValue] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)

  const submit = useCallback(() => {
    const token = value.trim()
    if (token === '' || busy) return
    setBusy(true)
    setError(null)
    void (async () => {
      try {
        await onSubmit(token)
        // 成功之后立刻擦掉输入框里的口令 —— 它没有留在 React state 里的理由
        setValue('')
      } catch (e) {
        setError(e instanceof Error ? e.message : String(e))
      } finally {
        setBusy(false)
      }
    })()
  }, [busy, onSubmit, value])

  return (
    <CenteredCard title="需要访问口令" icon={<Lock size={15} strokeWidth={1.75} className="text-ink/45" />}>
      <form
        className="grid gap-2.5"
        onSubmit={(e) => {
          e.preventDefault()
          submit()
        }}
      >
        <input
          className="m-0 w-full rounded-[10px] border-0 bg-[#F5F5F7] px-3 py-2 text-[13.5px] text-ink outline-none ring-1 ring-black/[0.06] focus:bg-white focus:ring-accent/40"
          type="password"
          autoFocus
          value={value}
          placeholder="输入访问口令"
          aria-label="访问口令"
          onChange={(e) => {
            setValue(e.target.value)
          }}
        />
        {error !== null && (
          <div className="text-[12.5px] text-bad" role="alert">
            {error}
          </div>
        )}
        <Button variant="primary" size="md" type="submit" disabled={busy || value.trim() === ''}>
          {busy ? '验证中…' : '进入'}
        </Button>
      </form>
    </CenteredCard>
  )
}

// ============================================================
// 页面
// ============================================================

export default function CoachPage(): React.JSX.Element {
  const {
    store,
    runtime,
    gate,
    meta,
    gateError,
    canLogout,
    ensureInitialized,
    loginWithToken,
    retry,
    logout,
  } = useCoach()

  /**
   * 懒启动：**进到这一页才第一次发请求**（Provider 挂载时一个请求都不发）。
   * `ensureInitialized` 自己幂等。
   */
  useEffect(() => {
    ensureInitialized()
  }, [ensureInitialized])

  const sessions = useStoreSelector((s) => s.sessions)
  const currentSessionId = useStoreSelector((s) => s.currentSessionId)
  const activeRunId = useStoreSelector((s) => s.activeRunId)
  const sseState = useStoreSelector((s) => s.sseState)
  const lastError = useStoreSelector((s) => s.lastError)
  const notice = useStoreSelector((s) => s.notice)
  const pendingApprovals = useStoreSelector((s) => s.pendingApprovals)
  const toolExpanded = useStoreSelector((s) => s.history.toolExpanded)
  /**
   * 审批结论的**流式期**来源（`approval_resolved` 事件）。
   *
   * ⚠️ 落库前 `tool` 消息还没到，`b.result.approval` 是空的 —— 没有这一路的话
   *    「已拒绝」要等到 `message_committed` 才出现（用户点完拒绝什么都看不见）。
   *    与 `result.approval` 是同一个后端字段（`run.approval`）的两条投影路径。
   */
  const approvalOutcomes = useStoreSelector((s) => s.history.approvalOutcomes)
  const messages = useStoreSelector((s) => s.history.messages)
  const items = useCoachTimeline()

  const stats = useMemo(() => deriveStats(messages), [messages])
  const convChars = useMemo(() => conversationChars(messages), [messages])

  /**
   * 「上下文已用」的分子：**最近一步**的 prompt 侧 token（不是全会话累加 ——
   * 上下文是当前窗口的占用，累加会把 100 轮算成 100 倍）。没有就是 `null`（不是 0）。
   */
  const contextUsedTokens = useMemo(() => {
    for (let i = messages.length - 1; i >= 0; i -= 1) {
      const m = messages[i]
      if (!m || m.role !== 'assistant') continue
      const u = m.meta?.usage
      if (!u) continue
      const total = (u.uncached_input ?? 0) + u.cache_read + u.cache_write
      return total > 0 ? total : null
    }
    return null
  }, [messages])

  // ---- 顶栏标题重命名 ----
  const [titleDraft, setTitleDraft] = useState<string | null>(null)

  // ---- 列表级错误（删除 409 之类）----
  const [listError, setListError] = useState<string | null>(null)

  // 切换会话时收起标题编辑框：否则输入框里还留着**上一个会话**的标题，
  // 一回车就把旧标题写到新会话上（实打实的数据串味）。
  useEffect(() => {
    setTitleDraft(null)
  }, [currentSessionId])

  // ---- 深链 ----
  const [searchParams, setSearchParams] = useSearchParams()
  const pendingIntentRef = useRef<DeepLinkIntent | null>(null)
  const [prefill, setPrefill] = useState<{ key: number; text: string } | null>(null)
  const [deepLinkNote, setDeepLinkNote] = useState<string | null>(null)

  /**
   * 消费深链：**只建会话 + 预填，绝不调 `runtime.send()`**。
   *
   * 时序：
   *   · `gate !== 'ready'`（正在检查鉴权 / 停在登录门）⇒ 先把意图存进 ref，**不丢弃**；
   *   · `gate === 'ready'` ⇒ 消费它、清 URL query、写 prefill。
   */
  /**
   * ⚠️ **StrictMode 去重护栏**（实测会建出两个会话）。
   *
   * React 的 StrictMode 在开发态把 effect **跑两次**（挂载 → 清理 → 再挂载），
   * 而 `setSearchParams({}, {replace:true})` 是异步生效的 —— 第二次跑时
   * `searchParams` 还是原来那份带 `?qid=` 的值，`pendingIntentRef` 又刚被清空，
   * 于是同一个深链被消费**两次**，库里多出一个空会话。
   *
   * 护栏：记住**刚刚消费掉的那份 query 串**。同一份只放一次；
   * query 被清空（`''`）时把记录复位 —— 这样"同一题目再点一次"仍然能生效
   * （那次消费发生在复位之后，`consumedKeyRef` 是 `null`）。
   */
  const consumedKeyRef = useRef<string | null>(null)
  useEffect(() => {
    const query = searchParams.toString()
    if (query === '') {
      // query 清空 ⇒ 允许下一次消费（用户可能又点了一遍同一个题号）
      consumedKeyRef.current = null
      return
    }
    const parsed = parseDeepLink(query)
    if (gate !== 'ready') {
      if (parsed !== null) pendingIntentRef.current = parsed
      return
    }
    const intent = pendingIntentRef.current ?? parsed
    if (intent === null) {
      // 非法 qid：**不要**记进 consumedKeyRef —— 让 URL 留在那儿等用户看清
      return
    }
    // ★ 同一份 query 只消费一次（StrictMode 的第二次 effect 在这里被挡掉）
    if (consumedKeyRef.current === query) return
    consumedKeyRef.current = query
    pendingIntentRef.current = null
    // ① 先清 URL：刷新页面不该再建一个空会话（replaceState 不留历史）
    setSearchParams({}, { replace: true })
    void (async () => {
      const sid = await runtime.createSession(intent.sessionTitle)
      if (sid === null) return // 失败（含鉴权失败）已在 runtime 里处理
      await runtime.openSession(sid)
      setPrefill({ key: Date.now(), text: intent.prefill })
      setDeepLinkNote(`已载入题号 ${intent.qid}（按 Enter 发送）`)
    })()
  }, [gate, runtime, searchParams, setSearchParams])

  // ---- 会话操作 ----
  const onSelect = useCallback(
    (sid: string) => {
      setListError(null)
      void runtime.openSession(sid)
    },
    [runtime],
  )

  /**
   * ⚠️ 三个会话操作都走 `runtime`（不再直接 `coachApi.*`）。
   *
   * 之前它们是 `try { await api.x() } catch (e) { if (e instanceof CoachAuthError) return }`
   * —— 那行 `return` 把**鉴权失效静默吞掉**：Authelia 会话过期后，用户点
   * "新建对话"什么也不发生（既不切门面、也没有提示），只能靠刷新页面才发现。
   * 收敛逻辑（`noteAuthFailure` → `convergeAuthFailure`）只有 runtime 那一处有，
   * 所以这些操作必须搬进去。
   */
  const onNew = useCallback(() => {
    setListError(null)
    void (async () => {
      const sid = await runtime.createSession('新会话')
      if (sid === null) return
      await runtime.openSession(sid)
    })()
  }, [runtime])

  const onRename = useCallback(
    (sid: string, title: string) => {
      void (async () => {
        const err = await runtime.renameSession(sid, title)
        setListError(err)
      })()
    },
    [runtime],
  )

  const onDelete = useCallback(
    (sid: string) => {
      void (async () => {
        // ⚠️ 活跃会话删不掉（后端 409）：runtime 把文案交回来，**就地提示，不强删**
        const err = await runtime.deleteSession(sid)
        setListError(err)
      })()
    },
    [runtime],
  )

  const onSend = useCallback(
    (text: string) => {
      setDeepLinkNote(null)
      void runtime.send(text)
    },
    [runtime],
  )

  const onCancel = useCallback(() => {
    void runtime.cancel()
  }, [runtime])

  const onDecideApproval = useCallback(
    (approvalId: string, decision: 'allow' | 'deny') => {
      void runtime.decideApproval(approvalId, decision)
    },
    [runtime],
  )

  const currentTitle = sessions.find((s) => s.id === currentSessionId)?.title ?? '未选择会话'
  const running = activeRunId !== null

  // ---- 门面分发（**在布局之前**：检查中/无权/登录态失效/失败都不该看到聊天壳）----
  if (gate === 'idle' || gate === 'checking') {
    return (
      <div className="flex min-h-0 flex-1 items-center justify-center text-[13px] text-ink/40">
        正在检查教练的可用性…
      </div>
    )
  }
  if (gate === 'forbidden') return <ForbiddenGate />
  if (gate === 'session-expired') {
    return (
      <SessionExpiredGate
        onRefresh={() => {
          window.location.reload()
        }}
      />
    )
  }
  if (gate === 'login') return <LoginGate onSubmit={loginWithToken} />
  if (gate === 'error') return <ErrorGate message={gateError} onRetry={retry} />

  return (
    <div className="flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden">
      {/* 顶部紧凑工具栏 —— 会话选择 / 新建 / 标题 / 状态全在这一条里 */}
      <header className="flex min-h-[48px] items-center gap-2 border-b border-black/[0.06] bg-white/75 px-3 backdrop-blur-xl">
        {/* 会话选择器（点开才有列表；窄屏只留图标 + 数量） */}
        <CoachSessionMenu
          sessions={sessions}
          currentSessionId={currentSessionId}
          onSelect={onSelect}
          onRename={onRename}
          onDelete={onDelete}
          error={listError}
        />

        {/* 当前会话标题（点击可改） */}
        {titleDraft !== null && currentSessionId !== null ? (
          <input
            className="m-0 min-w-0 flex-1 rounded-[6px] border-0 bg-white px-2 py-1 text-[13px] text-ink outline-none ring-1 ring-accent/45"
            value={titleDraft}
            autoFocus
            aria-label="会话标题"
            onChange={(e) => {
              setTitleDraft(e.target.value)
            }}
            onBlur={() => {
              const next = titleDraft.trim()
              setTitleDraft(null)
              if (next !== '' && currentSessionId !== null) onRename(currentSessionId, next)
            }}
            onKeyDown={(e) => {
              if (e.key === 'Enter') {
                e.preventDefault()
                const next = titleDraft.trim()
                setTitleDraft(null)
                if (next !== '' && currentSessionId !== null) onRename(currentSessionId, next)
              } else if (e.key === 'Escape') {
                setTitleDraft(null)
              }
            }}
          />
        ) : (
          <button
            type="button"
            className="min-w-0 flex-1 truncate rounded-[7px] border-0 bg-transparent px-1 py-1 text-left text-[13px] font-medium text-ink/80 hover:bg-black/[0.04]"
            title="点击重命名当前会话"
            onClick={() => {
              if (currentSessionId !== null) setTitleDraft(currentTitle)
            }}
          >
            {currentTitle}
          </button>
        )}

        {/* 右：新建会话 + 上下文小条 + 统计浮层触发器 + 退出（口令模式） */}
        <Button
          variant="secondary"
          size="sm"
          className="shrink-0"
          aria-label="新建对话"
          data-testid="coach-new-session"
          onClick={onNew}
        >
          <Plus size={13} strokeWidth={1.75} aria-hidden />
          {/* 窄屏只留图标：390px 的顶栏放不下四个字 */}
          <span className="hidden sm:inline">新建对话</span>
        </Button>
        <CoachContextMeter
          contextUsedTokens={contextUsedTokens}
          contextWindow={meta?.context_window ?? null}
        />
        {/* ⚠️ 窄屏把状态糖丸也让位给「新建」：它点开才有信息，不是常驻信息 */}
        <span className="hidden sm:flex">
          <CoachStatsPopover
            stats={stats}
            meta={meta}
            contextUsedTokens={contextUsedTokens}
            conversationChars={convChars}
            sseState={sseState}
          />
        </span>
        {/* ⚠️ 只在**口令模式**（`auth_required === true`）才出现：
            本机零配置 / 反代身份模式下压根没有"登录"这回事，
            一个点了只会 400 的退出按钮是噪音。 */}
        {canLogout ? (
          <Button
            variant="ghost"
            size="sm"
            aria-label="退出登录"
            title="退出登录"
            data-testid="coach-logout"
            onClick={() => {
              void logout()
            }}
          >
            退出
          </Button>
        ) : null}
      </header>

      {/* 提示条（notice / lastError）—— ⚠️ 不放进任何 useMemo：
          漏依赖会让"点 ✕ 之后它还在"（Phase C.5 踩过的坑） */}
      {lastError !== null && (
        <div
          className="flex items-start gap-2 border-b border-black/[0.06] bg-bad/[0.06] px-3 py-2 text-[12.5px] text-bad"
          role="alert"
        >
          <span className="min-w-0 flex-1 break-words">
            {lastError}
            {isMissingKeyError(lastError) ? (
              <>
                {' '}
                <a
                  href="#/settings"
                  className="font-medium text-bad underline underline-offset-2"
                  data-testid="coach-goto-model-settings"
                  onClick={() => {
                    store.setError(null)
                  }}
                >
                  去设置模型密钥 →
                </a>
              </>
            ) : null}
          </span>
          <button
            type="button"
            className="shrink-0 rounded-[6px] border-0 bg-transparent px-1 text-[12px] text-bad/70 hover:bg-bad/[0.08]"
            aria-label="关闭错误"
            onClick={() => {
              store.setError(null)
            }}
          >
            ✕
          </button>
        </div>
      )}
      {notice !== null && (
        <div
          className="flex items-start gap-2 border-b border-black/[0.06] bg-accent/[0.06] px-3 py-2 text-[12.5px] text-ink/70"
          role="status"
        >
          <span className="min-w-0 flex-1 break-words">{notice}</span>
          <button
            type="button"
            className="shrink-0 rounded-[6px] border-0 bg-transparent px-1 text-[12px] text-ink/50 hover:bg-black/[0.05]"
            aria-label="关闭提示"
            onClick={() => {
              store.dismissNotice()
            }}
          >
            ✕
          </button>
        </div>
      )}
      {deepLinkNote !== null && (
        <div
          className="flex items-start gap-2 border-b border-black/[0.06] bg-accent/[0.06] px-3 py-2 text-[12.5px] text-ink/70"
          role="status"
        >
          <span className="min-w-0 flex-1 break-words">{deepLinkNote}</span>
          <button
            type="button"
            className="shrink-0 rounded-[6px] border-0 bg-transparent px-1 text-[12px] text-ink/50 hover:bg-black/[0.05]"
            aria-label="关闭提示"
            onClick={() => {
              setDeepLinkNote(null)
            }}
          >
            ✕
          </button>
        </div>
      )}

      {/* 时间线 */}
      {currentSessionId === null ? (
        <div className="flex min-h-0 flex-1 items-center justify-center px-6 text-center text-[13px] text-ink/40">
          从上方选择会话，或新建一个
        </div>
      ) : (
        <CoachMessageList
          items={items}
          live={running}
          toolExpanded={toolExpanded}
          approvalOutcomes={approvalOutcomes}
          onToggleTool={(id) => {
            store.toggleTool(id)
          }}
        />
      )}

      {/* 粘滞审批条（在时间线外，贴输入框上方） */}
      <CoachApprovalBar approvals={pendingApprovals} onDecide={onDecideApproval} />

      <CoachComposer
        disabled={currentSessionId === null}
        running={running}
        onSend={onSend}
        onCancel={onCancel}
        prefill={prefill}
      />
    </div>
  )
}
