/**
 * LlmModelGroup.tsx —— 设置页的「AI 教练模型」分组：**每用户自己的模型凭据（BYOK）**。
 *
 * 它是**服务端**的东西（不是本机偏好）：
 *   · `GET    /coach-api/settings/llm`  —— 脱敏视图（`configured` / `provider` / `model` /
 *     `key_hint` / `providers` / `fallback_available`），**没有** `api_key`；
 *   · `PUT    /coach-api/settings/llm`  —— 写自己的 key（明文只在这一条请求体里出现一次）；
 *   · `DELETE /coach-api/settings/llm`  —— 删掉自己的 key（幂等）。
 *
 * ── 四条边界（改这个文件之前先读）────────────────────────────────────────────
 *
 * ① **明文 key 绝不落地**：不进 localStorage / sessionStorage / URL / console / blob；
 *    保存成功后**立刻把输入框清空**（React state 里也不留）。它没有"记住我"的理由。
 * ② **供应商枚举只认服务端**（`providers`）：前端不抄一份 —— 服务端加了第七家，
 *    下拉框自己就多一项；抄一份就会漂成一个过时的枚举。
 * ③ **本地先拦明显写错的**（空 / 含空白 / 非 ASCII）：这三种后端也是 400，但本地拦下
 *    可以"一次请求都不发"，用户也能立刻知道是哪一格的问题。
 * ④ **懒**：`GET` 只在**这个分组真的挂载**时发一次（设置页开着才发）。
 *    没进教练页、也没进设置页时，`/coach-api/*` 的请求数必须仍然是 0。
 */

import { useCallback, useEffect, useState } from 'react'
import { Eye, EyeOff, KeyRound, Trash2 } from 'lucide-react'
import { toast } from 'sonner'
import { Badge, Button, Select } from '../ui'
import { Group, Row, Divider } from './group'
import {
  ApiError,
  CoachAuthError,
  deleteLlmSettings,
  getLlmSettings,
  putLlmSettings,
  type LlmSettingsView,
} from '../../coach/transport'
import { cn } from '../../lib/cn'

/** 本地校验（纯函数，便于单测）。返回 null = 可以提交。 */
export function keyProblem(raw: string): string | null {
  const key = raw.trim()
  if (key === '') return '请先填入 API key'
  if (/\s/.test(key)) return 'API key 里不该有空白字符（贴整段文本了？）'
  // eslint-disable-next-line no-control-regex
  if (!/^[\x20-\x7e]+$/.test(key)) return 'API key 只能是 ASCII 字符（是不是贴进中文了？）'
  return null
}

/** 错误 → 给人看的一句话。`ApiError` 的 message 就是后端的 `detail`。 */
function errText(e: unknown): string {
  if (e instanceof ApiError) return e.message
  if (e instanceof CoachAuthError) return e.message
  return e instanceof Error ? e.message : String(e)
}

const INPUT_CLASS = cn(
  'h-8 rounded-[8px] bg-surface px-2.5 text-[12.5px] text-ink',
  'ring-1 ring-black/[0.09] shadow-[var(--mac-shadow-btn)]',
  'focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-accent',
)

export default function LlmModelGroup(): React.JSX.Element {
  const [view, setView] = useState<LlmSettingsView | null>(null)
  const [loadError, setLoadError] = useState<string | null>(null)
  const [provider, setProvider] = useState('')
  const [model, setModel] = useState('')
  const [apiKey, setApiKey] = useState('')
  const [showKey, setShowKey] = useState(false)
  const [busy, setBusy] = useState(false)
  const [formError, setFormError] = useState<string | null>(null)

  useEffect(() => {
    const ac = new AbortController()
    void (async () => {
      try {
        const next = await getLlmSettings(ac.signal)
        setView(next)
        setProvider(next.provider ?? '')
        setModel(next.model ?? '')
      } catch (e) {
        if (ac.signal.aborted) return
        setLoadError(errText(e))
      }
    })()
    return () => {
      ac.abort()
    }
  }, [])

  const save = useCallback(() => {
    const problem = keyProblem(apiKey)
    if (problem !== null) {
      setFormError(problem)
      return
    }
    if (busy) return
    setBusy(true)
    setFormError(null)
    void (async () => {
      try {
        const next = await putLlmSettings({
          provider: provider === '' ? undefined : provider,
          model: model.trim() === '' ? undefined : model.trim(),
          api_key: apiKey.trim(),
        })
        setView(next)
        // ⚠️ 明文 key 到此为止：输入框立刻清空，不留"取消显示"能再翻出来
        setApiKey('')
        setShowKey(false)
        toast.success('已保存 —— 之后的对话会用你这份 key')
      } catch (e) {
        setFormError(errText(e))
      } finally {
        setBusy(false)
      }
    })()
  }, [apiKey, busy, model, provider])

  const clear = useCallback(() => {
    if (busy) return
    setBusy(true)
    setFormError(null)
    void (async () => {
      try {
        const next = await deleteLlmSettings()
        setView(next)
        setApiKey('')
        setShowKey(false)
        toast.success('已清除你自己的模型 key')
      } catch (e) {
        setFormError(errText(e))
      } finally {
        setBusy(false)
      }
    })()
  }, [busy])

  const configured = view?.configured === true
  const fallback = view?.fallback_available === true
  const statusText =
    view === null
      ? loadError !== null
        ? `读不到当前配置（${loadError}）`
        : '读取中…'
      : configured
        ? `已配置 · ${view.provider ?? '实例默认上游'}${view.model ? ` · ${view.model}` : ''} · 密钥末位 ${view.key_hint ?? '…'}`
        : fallback
          ? '管理员默认凭据可用（也可以单独覆盖）'
          : '尚未配置，填写后即可使用 AI 教练'

  const providerOptions = [
    { value: '', label: '沿用实例默认' },
    ...(view?.providers ?? []).map((id) => ({ value: id, label: id })),
  ]

  return (
    <Group title="AI 教练模型">
      <Row
        label="当前状态"
        hint="你自己的模型 key 只存在服务端（0600 文件），页面上只显示末 4 位"
        testId="row-llm-status"
      >
        <Badge tone={configured ? 'success' : fallback ? 'warning' : 'danger'} data-testid="llm-status-badge">
          {configured ? '已配置' : fallback ? '默认凭据' : '未配置'}
        </Badge>
        <span className="max-w-[300px] truncate text-[12.5px] text-ink/60" data-testid="llm-status-text">
          {statusText}
        </span>
      </Row>
      <Divider />
      <Row label="供应商" hint="留空沿用实例默认上游；加了新服务商这里会自己出现" testId="row-llm-provider">
        <Select
          options={providerOptions}
          value={provider}
          onChange={(next) => {
            setProvider(String(next))
          }}
          ariaLabel="模型供应商"
          disabled={busy || view === null}
        />
      </Row>
      <Divider />
      <Row label="模型名" hint="选填，留空沿用默认（如 deepseek-chat）" testId="row-llm-model">
        <input
          type="text"
          aria-label="模型名"
          placeholder="deepseek-chat"
          value={model}
          spellCheck={false}
          autoComplete="off"
          disabled={busy || view === null}
          onChange={(e) => {
            setModel(e.target.value)
          }}
          className={cn(INPUT_CLASS, 'w-[180px]')}
        />
      </Row>
      <Divider />
      <Row label="API Key" hint="只写你自己的这份；保存后输入框会立刻清空" testId="row-llm-key">
        <input
          type={showKey ? 'text' : 'password'}
          aria-label="API Key"
          placeholder="sk-…"
          value={apiKey}
          spellCheck={false}
          autoComplete="off"
          disabled={busy || view === null}
          onChange={(e) => {
            setApiKey(e.target.value)
          }}
          className={cn(INPUT_CLASS, 'w-[200px] font-mono')}
        />
        <Button
          variant="ghost"
          size="sm"
          aria-label={showKey ? '隐藏 API Key' : '显示 API Key'}
          onClick={() => {
            setShowKey((v) => !v)
          }}
        >
          {showKey ? (
            <EyeOff size={13} strokeWidth={2.2} aria-hidden />
          ) : (
            <Eye size={13} strokeWidth={2.2} aria-hidden />
          )}
        </Button>
      </Row>
      {formError !== null ? (
        <p className="mx-4 mb-2 mt-0 text-[12px] text-bad" role="alert" data-testid="llm-form-error">
          {formError}
        </p>
      ) : null}
      <Divider />
      <Row label="保存 / 清除" hint="保存后立即生效（下一轮对话用新 key）" testId="row-llm-actions">
        <Button variant="primary" size="sm" disabled={busy || view === null} onClick={save}>
          <KeyRound size={12} strokeWidth={2.2} aria-hidden />
          {busy ? '保存中…' : '保存'}
        </Button>
        <Button variant="danger" size="sm" disabled={busy || !configured} onClick={clear}>
          <Trash2 size={12} strokeWidth={2.2} aria-hidden />
          清除
        </Button>
      </Row>
    </Group>
  )
}
