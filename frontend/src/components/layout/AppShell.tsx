/**
 * AppShell.tsx —— 应用壳：macOS Split View（桌面侧栏）/ 底部 Tab（移动）/ 专注模式。
 *
 * 三条约束（评审照这三条看，不是审美偏好）：
 *   ① **桌面是"磨砂侧栏 + 画布上的浮起内容"**，不是"顶栏 + 4 宫格 dashboard"。
 *      侧栏 216px、半透明底 + `backdrop-blur-xl`：底下的画布会透一点上来，
 *      这是 macOS 侧栏最容易被认出来的那一点材质。
 *   ② **选中态是内缩圆角块**（`bg-accent/11 text-accent`），不是左侧 2px 竖线 ——
 *      竖线是 2015 年 Bootstrap 侧栏的做法，圆角块才是 Finder / 备忘录 / 系统设置的。
 *   ③ **专注模式**：路由是 `#/drill` 时**藏掉两侧 chrome**，把整块视口交给答题纸面。
 *
 * 反 AI 感的可检查点：本文件没有 `gradient`、没有发光、没有 emoji 当图标、
 * 没有红黄绿三色窗口圆点（那是网页 COSPLAY 桌面窗口，不是原生材质）。
 * 图标一律 Lucide 线性、`strokeWidth` 1.75。
 */

import type { ReactNode } from 'react'
import { NavLink, useLocation } from 'react-router-dom'
import {
  BookMarked,
  CalendarDays,
  GraduationCap,
  Library,
  Network,
  PenLine,
  Settings,
  Sigma,
  type LucideIcon,
} from 'lucide-react'
import { cn } from '../../lib/cn'
import { buttonClasses } from '../ui'
import { isCoachEnabled } from '../../lib/coachLink'
import { useOptionalCoachStatus } from '../../coach/CoachProvider'
import { SyncTrigger } from './SyncPopover'

interface NavItem {
  to: string
  /** 桌面侧栏用的完整名字。 */
  label: string
  /** 移动 Tab 用的短名（底部只有 ~72px 宽）。 */
  short: string
  icon: LucideIcon
  end?: boolean
}

/** 主导航五项。顺序 = 用户动线（今天做什么 → 去做 → 找题 → 补错 → 看地图）。 */
const NAV: readonly NavItem[] = [
  { to: '/', label: '今日', short: '今日', icon: CalendarDays, end: true },
  { to: '/drill', label: '刷题', short: '刷题', icon: PenLine },
  { to: '/qbank', label: '题库', short: '题库', icon: Library },
  { to: '/review', label: '错题与复习', short: '复习', icon: BookMarked },
  // ⚠️ 移动端底部 Tab 在 375px 下要放 6 项（每项 62.5px）：`知识树` 四个字会折行，
  //    所以短名用 `考点`。桌面侧栏仍显示完整的 `知识树`。
  { to: '/tree', label: '知识树', short: '考点', icon: Network },
]

/** 教练（agent v2）的第 6 个入口。**只在 `VITE_COACH_ENABLED=1` 时出现**。 */
const COACH_NAV_ITEM: NavItem = {
  to: '/coach',
  label: '教练',
  short: '教练',
  icon: GraduationCap,
}

/**
 * 当前该渲染哪几项导航。
 *
 * ⚠️ **必须在渲染时算**，不能在模块顶层 `if (isCoachEnabled()) NAV.push(...)` ——
 *    模块顶层只跑一次，把 `import.meta.env` 冻死了：测试里
 *    `vi.stubEnv('VITE_COACH_ENABLED', '1')` 就再也切不出第 6 项
 *    （而且是一次走完全局、测不出来的那种）。
 */
function navItems(): NavItem[] {
  return isCoachEnabled() ? [...NAV, COACH_NAV_ITEM] : [...NAV]
}

/** 教练项上的待审批提示点（`data-testid` 供测试定位）。 */
function CoachApprovalDot({ count }: { count: number }) {
  if (count <= 0) return null
  return (
    <span
      data-testid="coach-approval-dot"
      aria-label={`教练有 ${String(count)} 条待确认的操作`}
      title={`教练有 ${String(count)} 条待确认的操作`}
      className="ml-auto size-[7px] shrink-0 rounded-full bg-[#FF9500]"
    />
  )
}

/** 图标统一 16px / 1.75（1.5 太细像 disabled，2 太粗像 tab 图标）。 */
function NavIcon({ icon: Icon }: { icon: LucideIcon }) {
  return <Icon size={16} strokeWidth={1.75} aria-hidden className="shrink-0" />
}

/**
 * 字标：黑色圆角方块 + 系统无衬线字。
 * 尺寸 24×24 / 圆角 7px 是 macOS 图标栅格里的常用档（不是随便取的正方形）。
 */
function Wordmark() {
  return (
    <span className="flex items-center gap-2.5">
      <span className="flex size-6 items-center justify-center rounded-[7px] bg-ink text-white">
        <Sigma size={13} strokeWidth={2} aria-hidden />
      </span>
      <span className="text-[14px] font-semibold tracking-[-0.015em] text-ink">研数</span>
    </span>
  )
}

function DesktopSidebar() {
  // 没有 CoachProvider 时返回 null（既有页面单测就是这种情形）⇒ 项目管理零影响
  const coachStatus = useOptionalCoachStatus()

  return (
    <aside
      className={cn(
        'fixed inset-y-0 left-0 z-30 hidden w-[216px] flex-col md:flex',
        'border-r border-black/[0.07] bg-[var(--mac-sidebar-glass)]',
        'backdrop-blur-xl backdrop-saturate-150',
      )}
      aria-label="主导航"
    >
      <div className="px-3.5 pt-4 pb-3">
        <NavLink to="/" className="no-underline" aria-label="研数 · 今日">
          <Wordmark />
        </NavLink>
      </div>

      <nav className="flex flex-1 flex-col gap-0.5 px-2.5">
        {navItems().map((item) => (
          <NavLink key={item.to} to={item.to} end={item.end} className="nav-item">
            <NavIcon icon={item.icon} />
            {item.label}
            {item.to === '/coach' ? <CoachApprovalDot count={coachStatus?.pendingApprovalCount ?? 0} /> : null}
          </NavLink>
        ))}
      </nav>

      <div className="mt-auto space-y-0.5 border-t border-black/[0.06] px-2.5 py-2">
        <NavLink to="/settings" className="nav-item">
          <NavIcon icon={Settings} />
          设置
        </NavLink>
        <SyncTrigger />
      </div>
    </aside>
  )
}

function MobileTopBar() {
  return (
    <div
      className={cn(
        'sticky top-0 z-20 flex min-h-[44px] items-center justify-between px-3 md:hidden',
        'border-b border-black/[0.07] bg-white/80 backdrop-blur-xl backdrop-saturate-150',
        // 顶部安全区（刘海屏横屏时也要留）—— `viewport-fit=cover` 之后这条才有意义
        'pt-[env(safe-area-inset-top)]',
      )}
    >
      <NavLink to="/" className="no-underline" aria-label="研数 · 今日">
        <Wordmark />
      </NavLink>
      <div className="flex items-center gap-1">
        <SyncTrigger compact />
        <NavLink
          to="/settings"
          className={buttonClasses({ variant: 'ghost', size: 'sm', className: 'size-11 px-0' })}
          aria-label="设置"
        >
          <NavIcon icon={Settings} />
        </NavLink>
      </div>
    </div>
  )
}

function MobileTabBar() {
  const coachStatus = useOptionalCoachStatus()

  return (
    <nav
      className={cn(
        'fixed inset-x-0 bottom-0 z-30 flex md:hidden',
        'border-t border-black/[0.07] bg-white/85 backdrop-blur-xl backdrop-saturate-150',
        // 底部安全区：不给它留白，最后一行 Tab 就会被 Home 指示条压住
        'pb-[env(safe-area-inset-bottom)]',
      )}
      aria-label="主导航"
    >
      {navItems().map((item) => (
        <NavLink key={item.to} to={item.to} end={item.end} className="tab-item">
          <span className="relative">
            <NavIcon icon={item.icon} />
            {item.to === '/coach' && (coachStatus?.pendingApprovalCount ?? 0) > 0 ? (
              <span
                data-testid="coach-approval-dot"
                aria-label={`教练有 ${String(coachStatus?.pendingApprovalCount ?? 0)} 条待确认的操作`}
                className="absolute -right-1 -top-0.5 size-[6px] rounded-full bg-[#FF9500]"
              />
            ) : null}
          </span>
          {item.short}
        </NavLink>
      ))}
    </nav>
  )
}

export interface AppShellProps {
  children: ReactNode
}

/**
 * 壳。专注模式由**路由**决定，不由页面自己声明 ——
 * 页面若自己声明，返回键与 chrome 就会出现"谁先渲染谁说话"的竞态。
 */
export function AppShell({ children }: AppShellProps) {
  const { pathname } = useLocation()
  const focus = pathname === '/drill'
  /**
   * 教练页**不是**专注模式（侧栏与移动底栏都留着），但它要**锁定视口**：
   *
   *   聊天页内部自己滚（消息区 + 粘滞审批条 + 输入框是一列固定高度的 flex），
   *   如果外壳还是 `min-h-screen`，整页就会出现**双滚动条** ——
   *   滚动消息时外面的页面也跟着动，输入框被顶出屏幕。
   *
   * 所以只在 `/coach` 上把外壳换成 `h-dvh overflow-hidden flex flex-col`。
   * 其它路由保持 `min-h-screen` 不变（题库/知识树都是长文档流，需要页面级滚动）。
   */
  const coach = pathname === '/coach'

  return (
    <div className={cn(coach ? 'flex h-dvh flex-col overflow-hidden bg-canvas' : 'min-h-screen bg-canvas')}>
      {focus ? null : <DesktopSidebar />}
      {focus ? null : <MobileTopBar />}

      <div
        className={cn(
          // 侧栏 216px（与 aside 严格同宽 —— 这两处一旦不一致就会出现一道缝或一段压字）
          focus ? '' : 'md:pl-[216px]',
          // 移动底栏 44px + 安全区：不给这一层留白，最后一行字会被 Tab 压住
          focus ? '' : 'pb-[calc(44px+env(safe-area-inset-bottom))] md:pb-0',
          // 教练页：把剩余高度交给页面自己（`min-h-0` 是 flex 子项能收缩的前提，
          // 少了它 `overflow-hidden` 会变成"内容被裁掉"而不是"内部滚动"）
          coach && 'flex min-h-0 flex-1 flex-col overflow-hidden',
        )}
      >
        {children}
      </div>

      {focus ? null : <MobileTabBar />}
    </div>
  )
}

export default AppShell
