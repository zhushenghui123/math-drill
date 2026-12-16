/**
 * SyncPopover.tsx —— 侧栏底部那一行「同步状态」+ 磨砂诊断浮层。
 *
 * 为什么要有它：Stage 1 的验证壳把"连接状态 / server_version / KaTeX 字体闸"摆在首页正中，
 * 那是**评审用的**。Stage 2 起首页是学习工作台，那些信息不能占版面 —— 但它们也不能丢：
 * "为什么我的进度没上去"必须能当场查出来。所以收进一个**一行 + 一浮层**的触发器里。
 *
 * 交互件来自 `@base-ui/react/popover`（ADR-035 决策 4：不手搓浮层 —— 焦点管理、Esc 关闭、
 * 点击外部关闭、`aria-expanded`/`aria-controls` 这些自己写必漏）。
 *
 * 出场动效是 ADR-036 的示范写法：**不加动画库**，只用 base-ui 给的
 * `data-starting-style` / `data-ending-style` 两个属性 + Tailwind 的 `data-[]` 变体。
 * 从 `--transform-origin` 缩放 95% 再淡入，150ms `ease-out` —— 这就是 macOS 弹出层的节奏。
 */

import { Popover } from '@base-ui/react/popover'
import { RotateCw } from 'lucide-react'
import { useKatexFontState } from '../math/MathText'
import {
  WRITABLE_SECTIONS,
  syncStatusLabel,
  syncStatusTone,
  useSyncActions,
  useSyncSnapshot,
} from '../../state/blobSync'
import { cn } from '../../lib/cn'
import { Button } from '../ui'

/** 时刻 → `14:32:07`（诊断浮层里的"最近同步"）。 */
function clockOf(ts: number | null): string {
  if (!ts) return '—'
  const d = new Date(ts)
  const p = (n: number) => String(n).padStart(2, '0')
  return `${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`
}

/** 一行「标签 … 值」——诊断信息一律这个形状，不要表格、不要卡片。 */
function Row({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <div className="flex items-baseline justify-between gap-3 border-b border-black/[0.06] py-1.5 last:border-b-0">
      <span className="text-[12px] text-ink/45">{label}</span>
      <span className="tabular-nums text-right text-[12px] font-medium text-ink/85">{children}</span>
    </div>
  )
}

export interface SyncTriggerProps {
  /** 移动端顶部栏里用紧凑形态（只留圆点）。 */
  compact?: boolean
}

/**
 * 同步触发器（侧栏底部 / 移动端顶栏共用）。
 *
 * 文案只有四种用户能理解的状态：`已同步 vN` / `同步中` / `离线` / `未登录`；
 * `conflict` 与 `stale` 各自有专门的词（版本冲突 / 未收下），因为它们需要人动手。
 */
export function SyncTrigger({ compact = false }: SyncTriggerProps) {
  const snapshot = useSyncSnapshot()
  const { resync } = useSyncActions()
  const fontState = useKatexFontState()

  const tone = syncStatusTone(snapshot.status)
  const label = syncStatusLabel(snapshot.status, snapshot.serverVersion)
  const pendingText = snapshot.pending.length
    ? `${snapshot.pending.join(' / ')}（等待上行）`
    : '无'

  return (
    <Popover.Root>
      <Popover.Trigger
        className={cn(
          'flex items-center rounded-[8px] text-[12px] text-ink/45',
          'transition-colors duration-150 ease-out hover:bg-black/[0.045] hover:text-ink/70',
          // 移动端顶栏上的图标按钮要 ≥44px（Apple HIG），否则拇指点不中
          compact ? 'size-11 justify-center' : 'w-full gap-2 px-2.5 py-[5px]',
        )}
        aria-label={`同步状态：${label}（点击查看诊断）`}
      >
        <span className="dot" data-tone={tone} aria-hidden />
        {compact ? null : <span className="tabular-nums">{label}</span>}
      </Popover.Trigger>
      <Popover.Portal>
        {/* ⚠️ `z-50` 必须加在 **Positioner** 上，不能只加在 Popup 上：
            base-ui 的 Positioner 用 `transform: translate(...)` 定位，而 transform 会
            **创建层叠上下文**（z-index: auto）—— Popup 自己的 z-index 就被关在这个上下文里，
            于是在根层叠里输给侧栏的 `z-30`，弹层会被侧栏盖住一半（截屏实测）。
            把 z-index 写在创建上下文的那一层，才是它该待的位置。 */}
        <Popover.Positioner side="top" align="start" sideOffset={8} className="z-50">
          <Popover.Popup
            className={cn(
              'popup-surface origin-[var(--transform-origin,center)]',
              'transition-[opacity,transform] duration-150 ease-out',
              'data-[starting-style]:scale-95 data-[starting-style]:opacity-0',
              'data-[ending-style]:scale-95 data-[ending-style]:opacity-0',
            )}
          >
            <Popover.Title className="m-0 text-[13px] font-semibold tracking-[-0.01em]">
              同步诊断
            </Popover.Title>
            <div className="mt-2">
              <Row label="状态">
                <span data-testid="sync-status">{label}</span>
              </Row>
              <Row label="服务端版本">
                <span data-testid="sync-version">v{snapshot.serverVersion}</span>
              </Row>
              <Row label="待上行段">{pendingText}</Row>
              <Row label="最近同步">{clockOf(snapshot.lastSyncAt)}</Row>
              <Row label="KaTeX 字体闸">
                {/* ADR-033：failed 时公式会退回原文 —— 这必须能被用户看见，否则"公式显示成源码"像 bug */}
                <span className={fontState === 'failed' ? 'text-bad' : undefined}>{fontState}</span>
              </Row>
              {snapshot.staleSections.length > 0 ? (
                <Row label="服务端未收下">{snapshot.staleSections.join(' / ')}</Row>
              ) : null}
              {snapshot.error ? <Row label="最近错误">{snapshot.error}</Row> : null}
            </div>
            <p className="mt-2.5 mb-0 text-[11px] leading-relaxed text-ink/40">
              只有 {WRITABLE_SECTIONS.join(' / ')} 三个段会被本页上行；
              <code>attempts</code> 由判分接口独占写入，<code>settings</code> 以服务端为准。
            </p>
            <Button
              variant="secondary"
              size="sm"
              className="mt-3 w-full"
              onClick={() => {
                void resync()
              }}
            >
              <RotateCw size={13} strokeWidth={1.75} aria-hidden />
              重新同步
            </Button>
          </Popover.Popup>
        </Popover.Positioner>
      </Popover.Portal>
    </Popover.Root>
  )
}

export default SyncTrigger
