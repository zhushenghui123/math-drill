/**
 * SettingsPage.tsx —— 设置（`#/settings`）。纯 macOS「系统设置」风格（Stage 3，ADR-037）。
 *
 * ── 这一页最要紧的一条边界 ──────────────────────────────────────────────────
 * **这里的开关全部只写本机**（`localStorage['math_drill_prefs_v1']`，见 `state/prefs.ts`）。
 * 后端 `core/store.py` 的 `RULES["settings"] = "server_authoritative"`：`PUT /api/state`
 * 会**整段跳过** `settings`，所以前端根本没有合法的写路径 —— 这一页一次 PUT 都不发。
 * 旧控制台那套「填 LLM API Key / 导入自定义 JSON / RPG 天赋」全部与本产品无关，已清空。
 *
 * ── 视觉 ────────────────────────────────────────────────────────────────────
 * Inset Grouped 分组列表：每组上方 12px 弱字标题 + `<Surface variant="group">`，
 * 行间是**左缩进 16px 的极淡分隔线**，控件一律右对齐。这就是 macOS 设置页的骨架。
 */

import { useQuery } from '@tanstack/react-query'
import { toast } from 'sonner'
import { Download, Minus, Plus, RotateCw } from 'lucide-react'
import { api, queryKeys, ApiError } from '../api/client'
import { Badge, Button, SegmentedControl, Surface, Switch } from '../components/ui'
import { useKatexFontState } from '../components/math/MathText'
import { useSyncActions, useSyncSnapshot, syncStatusLabel } from '../state/blobSync'
import {
  DAILY_NEW_MAX,
  DAILY_NEW_MIN,
  EXAM_TRACK_LABEL,
  usePrefs,
  usePrefsActions,
  type ExamTrack,
} from '../state/prefs'
import { todayStr } from '../lib/dates'
import { cn } from '../lib/cn'

/** 导出的文件名（纯函数，便于单测）。 */
export function snapshotFilename(today: string): string {
  return `math-drill-state-${today || todayStr()}.json`
}

/** 导出的内容：**只读快照**，原样给 `blob.data`（不裁剪 —— 它是备份，不是视图）。 */
export function serializeSnapshot(data: unknown): string {
  try {
    return JSON.stringify(data ?? {}, null, 2)
  } catch {
    return '{}'
  }
}

/** 设置页的一行：左说明 + 右控件（macOS 行式布局）。 */
function Row({
  label,
  hint,
  children,
  testId,
}: {
  label: string
  hint?: string
  children: React.ReactNode
  testId?: string
}) {
  return (
    <div className="flex items-center gap-3 px-4 py-2.5" data-testid={testId}>
      <div className="min-w-0 flex-1">
        <p className="m-0 text-[13.5px] text-ink">{label}</p>
        {hint ? <p className="mt-0.5 mb-0 text-[11.5px] leading-snug text-ink/40">{hint}</p> : null}
      </div>
      <div className="flex shrink-0 items-center gap-2">{children}</div>
    </div>
  )
}

/** 组内分隔线（左缩进 16px，macOS Inset Grouped 的标志）。 */
function Divider() {
  return <div className="ml-4 h-px bg-black/[0.06]" aria-hidden />
}

/** 一组：弱字标题 + 圆角容器。 */
function Group({ title, children }: { title: string; children: React.ReactNode }) {
  return (
    <section className="mt-5">
      <h2 className="mx-1 mb-1.5 text-[12px] font-medium text-ink/40">{title}</h2>
      <Surface variant="group" className="overflow-hidden">
        {children}
      </Surface>
    </section>
  )
}

export default function SettingsPage() {
  const prefs = usePrefs()
  const { set, reset } = usePrefsActions()
  const snapshot = useSyncSnapshot()
  const { resync } = useSyncActions()
  const fontState = useKatexFontState()

  const stateQuery = useQuery({ queryKey: queryKeys.state(), queryFn: () => api.getState(), staleTime: 30_000 })
  const unauthorized = stateQuery.error instanceof ApiError && stateQuery.error.kind === 'unauthorized'

  const onExport = () => {
    const text = serializeSnapshot(snapshot.data)
    const name = snapshotFilename(todayStr())
    try {
      const blob = new Blob([text], { type: 'application/json' })
      const url = URL.createObjectURL(blob)
      const anchor = document.createElement('a')
      anchor.href = url
      anchor.download = name
      document.body.appendChild(anchor)
      anchor.click()
      anchor.remove()
      URL.revokeObjectURL(url)
      toast.success(`已导出 ${name}`)
    } catch {
      // 浏览器不允许下载（例如 iframe 沙箱）时，至少把内容复制到剪贴板，别让用户白点
      void navigator.clipboard?.writeText(text).catch(() => undefined)
      toast.warning('这个环境不允许下载，已尝试复制到剪贴板')
    }
  }

  const stepDailyNew = (delta: number) => {
    const next = Math.min(DAILY_NEW_MAX, Math.max(DAILY_NEW_MIN, prefs.dailyNew + delta))
    if (next !== prefs.dailyNew) set({ dailyNew: next })
  }

  return (
    <div className="mx-auto max-w-[680px] px-5 py-9">
      <header>
        <p className="m-0 text-[12.5px] font-medium text-ink/40">研数 · 设置</p>
        <h1 className="mt-1 mb-0 text-[26px] leading-[1.2] font-semibold tracking-[-0.025em] text-ink">
          设置
        </h1>
      </header>

      {/* ---- 1. 学习计划（本机偏好，即时生效） ---- */}
      <Group title="学习计划">
        <Row label="考试范围" hint="只影响界面显示与默认筛选，不改服务端数据" testId="row-exam-track">
          <SegmentedControl
            options={(Object.keys(EXAM_TRACK_LABEL) as ExamTrack[]).map((id) => ({
              value: id,
              label: EXAM_TRACK_LABEL[id],
            }))}
            value={prefs.examTrack}
            onChange={(next) => set({ examTrack: next as ExamTrack })}
            ariaLabel="考试范围"
          />
        </Row>
        <Divider />
        <Row label="目标考试日期" hint="联动今日页的倒计时" testId="row-exam-date">
          <input
            type="date"
            aria-label="目标考试日期"
            value={prefs.examDate}
            onChange={(event) => set({ examDate: event.target.value })}
            className={cn(
              'h-8 rounded-[8px] bg-surface px-2.5 text-[12.5px] text-ink tabular-nums',
              'ring-1 ring-black/[0.09] shadow-[var(--mac-shadow-btn)]',
              '[color-scheme:light] focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-accent',
            )}
          />
          {prefs.examDate ? (
            <Button variant="ghost" size="sm" onClick={() => set({ examDate: '' })}>
              清空
            </Button>
          ) : null}
        </Row>
        <Divider />
        <Row label="每日新学考点数" hint={`${DAILY_NEW_MIN}–${DAILY_NEW_MAX} 个`} testId="row-daily-new">
          <Button
            variant="secondary"
            size="sm"
            className="w-7 px-0"
            aria-label="减少每日新学考点数"
            disabled={prefs.dailyNew <= DAILY_NEW_MIN}
            onClick={() => stepDailyNew(-1)}
          >
            <Minus size={13} strokeWidth={2.4} aria-hidden />
          </Button>
          <span className="w-6 text-center text-[13px] font-medium tabular-nums text-ink" data-testid="daily-new-value">
            {prefs.dailyNew}
          </span>
          <Button
            variant="secondary"
            size="sm"
            className="w-7 px-0"
            aria-label="增加每日新学考点数"
            disabled={prefs.dailyNew >= DAILY_NEW_MAX}
            onClick={() => stepDailyNew(1)}
          >
            <Plus size={13} strokeWidth={2.4} aria-hidden />
          </Button>
        </Row>
      </Group>

      {/* ---- 2. 刷题体验 ---- */}
      <Group title="刷题体验">
        <Row label="显示快捷键提示条" hint="刷题页与复习页的 Space / 1–4 提示" testId="row-hints">
          <Switch
            checked={prefs.showKeyboardHints}
            onCheckedChange={(next) => set({ showKeyboardHints: next })}
            ariaLabel="显示快捷键提示条"
          />
        </Row>
      </Group>

      {/* ---- 3. 同步与渲染状态（只读诊断） ---- */}
      <Group title="同步与渲染状态">
        <Row label="云端同步" hint={`服务端版本 v${snapshot.serverVersion}`} testId="row-sync">
          <span className="text-[12.5px] tabular-nums text-ink/60" data-testid="settings-sync-status">
            {syncStatusLabel(snapshot.status, snapshot.serverVersion)}
          </span>
          <Button variant="secondary" size="sm" onClick={() => void resync()}>
            <RotateCw size={12} strokeWidth={2.2} aria-hidden />
            立即刷新状态
          </Button>
        </Row>
        <Divider />
        <Row label="KaTeX 字体闸" hint="failed 时公式退回源码显示" testId="row-katex">
          <Badge tone={fontState === 'failed' ? 'danger' : fontState === 'ok' ? 'success' : 'warning'}>
            {fontState}
          </Badge>
        </Row>
        <Divider />
        <Row label="浏览器会话" hint="控制台用一张 HttpOnly 会话 cookie 认人" testId="row-session">
          {unauthorized ? (
            <span className="text-[12.5px] text-warn">
              未鉴权 —— 访问 <code>/setup?t=&lt;token&gt;</code> 换会话
            </span>
          ) : (
            <span className="text-[12.5px] text-ink/60">已鉴权</span>
          )}
        </Row>
      </Group>

      {/* ---- 4. 数据管理 ---- */}
      <Group title="数据管理">
        <Row label="导出状态快照" hint="只读备份（当前 blob 的 JSON）" testId="row-export">
          <Button variant="secondary" size="sm" onClick={onExport}>
            <Download size={12} strokeWidth={2.2} aria-hidden />
            导出 JSON
          </Button>
        </Row>
        <Divider />
        <Row
          label="恢复默认偏好"
          hint="仅重置本机界面偏好，不影响服务端做题记录"
          testId="row-reset-prefs"
        >
          <Button
            variant="danger"
            size="sm"
            onClick={() => {
              reset()
              toast.success('已恢复默认偏好')
            }}
          >
            恢复默认
          </Button>
        </Row>
      </Group>

      {/* ---- 5. 说明与关于 ---- */}
      <p className="mt-5 mb-0 px-1 text-[11.5px] leading-relaxed text-ink/40">
        学习与界面偏好保存在<strong className="font-medium text-ink/60">本机浏览器</strong>（后端{' '}
        <code>settings</code> 段为{' '}
        <code>server_authoritative</code>，前端不越权覆盖）；核心做题记录由 SQLite 服务端独占写入。
        换一台机器或换浏览器，这里的选择不会跟过去，但做题记录会。
      </p>
    </div>
  )
}
