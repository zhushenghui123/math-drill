/**
 * CoachSessionMenu —— 顶栏的「会话」下拉（选中 / 重命名 / 删除都在这一层）。
 *
 * ## 为什么这里不再是一条 240px 的常驻侧栏
 *
 * 那条栏原来是 `bg-white/60 + backdrop-blur-xl` 的一层"白玻璃"。整站是**浅色**
 * token 体系（`--color-canvas: #f7f7f9`），一旦浏览器开了强制暗色（auto dark），
 * 导航栏那种 token 玻璃被整体反成深色，而这层硬写的半透明白被单独反色 ⇒
 * 落成一整条 `#494d4e` 的中灰孤岛（截图取色取证）。
 * **换色号治不了**：暗色号在正常浅色模式下又变成一条黑条。所以这一层常驻的
 * "面"被撤掉，会话选择收进顶栏的一个 popover —— 不弹出来时，页面上根本
 * 没有第二块面；弹出来时 `.popup-surface` 自带完整的不透明磨砂表面。
 *
 * ## 选中态与 AppShell 同源
 *
 * 内缩圆角块（`bg-accent/[0.11] text-accent`）+ `aria-current="true"` ——
 * 与研数侧栏 NavLink 一致，不是左侧 2px 竖线（那是 2015 年 Bootstrap 侧栏的做法）。
 *
 * ## 行内重命名
 *
 * 回车保存、Esc 取消、失焦保存。**不强删活跃会话**：后端会 409，提示在列表
 * 上方就地显示（不是 toast —— 用户此刻的注意力就在这一行）。
 *
 * ## 键盘
 *
 * `Enter` / `↓` 打开（`Enter` 是按钮原生行为，`↓` 由 Trigger 自己接）⇒ 焦点落在
 * **当前会话那一行**（没有就第一行）⇒ `↑↓` 行间移动 ⇒ `Enter` 选中并关闭 ⇒
 * `Esc` 关闭、焦点回 Trigger（base-ui 的 dismiss + focus-return 负责）。
 */

import { useEffect, useRef, useState } from 'react'
import { Popover } from '@base-ui/react/popover'
import { ChevronDown, MessageSquare, MessagesSquare, Pencil, Trash2 } from 'lucide-react'
import { cn } from '../../lib/cn'
import type { Session } from '../../coach/types'

export interface CoachSessionMenuProps {
  sessions: readonly Session[]
  currentSessionId: string | null
  onSelect: (sid: string) => void
  onRename: (sid: string, title: string) => void
  onDelete: (sid: string) => void
  /** 列表级错误（删除 409 之类）。 */
  error?: string | null
}

/** 弹层内所有"会话行"按钮（键盘上下移动用；行内编辑的输入框不是行）。 */
function sessionRows(root: HTMLElement | null): HTMLButtonElement[] {
  if (root === null) return []
  return Array.from(root.querySelectorAll<HTMLButtonElement>('button[data-session-row]'))
}

export function CoachSessionMenu({
  sessions,
  currentSessionId,
  onSelect,
  onRename,
  onDelete,
  error = null,
}: CoachSessionMenuProps): React.JSX.Element {
  const [open, setOpen] = useState(false)
  /** 正在重命名的那一行（id）与草稿标题。 */
  const [editing, setEditing] = useState<string | null>(null)
  const [draftTitle, setDraftTitle] = useState('')
  const inputRef = useRef<HTMLInputElement>(null)
  const popupRef = useRef<HTMLDivElement>(null)

  useEffect(() => {
    if (editing === null) return
    inputRef.current?.focus()
    inputRef.current?.select()
  }, [editing])

  /**
   * 打开后把焦点放到**当前会话那一行**（没有就第一行）。
   *
   * ⚠️ 用 `setTimeout(0)` 而不是同步调：base-ui 自己会在弹层挂载后做一次
   *    初始聚焦（它挂在 effect 里），同步聚焦会被它盖掉。
   */
  useEffect(() => {
    if (!open) return
    const id = setTimeout(() => {
      const rows = sessionRows(popupRef.current)
      const active = rows.find((r) => r.dataset.sessionRow === currentSessionId) ?? rows[0]
      active?.focus()
    }, 0)
    return () => {
      clearTimeout(id)
    }
  }, [open, currentSessionId])

  const commit = (sid: string): void => {
    const next = draftTitle.trim()
    setEditing(null)
    if (next === '') return
    const cur = sessions.find((s) => s.id === sid)
    if (cur !== undefined && cur.title === next) return
    onRename(sid, next)
  }

  /** 列表容器上的 `↑↓`：只动焦点，不选中（选中要用户按 Enter / 点击）。 */
  const onPopupKeyDown = (e: React.KeyboardEvent<HTMLDivElement>): void => {
    if (e.key !== 'ArrowDown' && e.key !== 'ArrowUp') return
    if (editing !== null) return
    const rows = sessionRows(popupRef.current)
    if (rows.length === 0) return
    e.preventDefault()
    const at = rows.indexOf(document.activeElement as HTMLButtonElement)
    const delta = e.key === 'ArrowDown' ? 1 : -1
    const nextIndex =
      at < 0 ? (e.key === 'ArrowDown' ? 0 : rows.length - 1) : (at + delta + rows.length) % rows.length
    rows[nextIndex]?.focus()
  }

  return (
    <Popover.Root
      open={open}
      onOpenChange={(next) => {
        setOpen(next)
        // 关掉时把行内编辑状态一起清掉：否则下次打开还停在"某个标题的输入框"里
        if (!next) setEditing(null)
      }}
    >
      <Popover.Trigger
        data-testid="coach-session-trigger"
        aria-label={`会话列表，共 ${String(sessions.length)} 个`}
        className={cn(
          'flex shrink-0 items-center gap-1.5 rounded-[8px] border-0 bg-transparent px-2 py-1',
          'text-[13px] text-ink/70 transition-colors duration-150',
          'hover:bg-black/[0.05] hover:text-ink/85',
          'data-[popup-open]:bg-black/[0.06] data-[popup-open]:text-ink/85',
        )}
        onKeyDown={(e) => {
          // `Enter` / `Space` 是按钮原生行为；`↓` 额外支持（菜单类控件的惯例）
          if (e.key === 'ArrowDown' && !open) {
            e.preventDefault()
            setOpen(true)
          }
        }}
      >
        <MessagesSquare size={15} strokeWidth={1.75} aria-hidden className="shrink-0" />
        {/* 窄屏只留图标 + 数量：390px 的顶栏要留位置给「新建对话」 */}
        <span className="hidden sm:inline">会话</span>
        <span className="tabular-nums text-[11.5px] text-ink/40">{sessions.length}</span>
        <ChevronDown size={12} strokeWidth={1.75} aria-hidden className="shrink-0 opacity-60" />
      </Popover.Trigger>

      <Popover.Portal>
        {/* ⚠️ z-50 在 Positioner 上（浮层靠它压住顶栏与时间线） */}
        <Popover.Positioner side="bottom" align="start" sideOffset={6} className="z-50">
          <Popover.Popup
            ref={popupRef}
            className={cn(
              'popup-surface origin-[var(--transform-origin,center)] w-[min(20rem,calc(100vw-1.5rem))] p-2',
              'transition-[opacity,transform] duration-150 ease-out',
              'data-[starting-style]:scale-95 data-[starting-style]:opacity-0',
              'data-[ending-style]:scale-95 data-[ending-style]:opacity-0',
            )}
            onKeyDown={onPopupKeyDown}
          >
            <Popover.Title className="m-0 px-1 pb-1.5 text-[11.5px] font-medium tracking-[0.02em] text-ink/40">
              会话
            </Popover.Title>

            {error !== null && (
              <div className="mb-1.5 rounded-[8px] bg-bad/[0.07] px-2.5 py-1.5 text-[12px] text-bad" role="alert">
                {error}
              </div>
            )}

            <nav
              className="grid max-h-[min(56vh,420px)] gap-0.5 overflow-y-auto"
              aria-label="教练会话列表"
            >
              {sessions.length === 0 && (
                <p className="m-0 px-2 py-3 text-[12.5px] text-ink/35">还没有会话</p>
              )}
              {sessions.map((s) => {
                const active = s.id === currentSessionId
                const isEditing = editing === s.id
                return (
                  <div
                    key={s.id}
                    className={cn(
                      'group flex items-center gap-1 rounded-[8px] px-2 py-1.5',
                      'transition-colors duration-150',
                      active ? 'bg-accent/[0.11] text-accent' : 'text-ink/70 hover:bg-black/[0.045]',
                    )}
                  >
                    {isEditing ? (
                      <input
                        ref={inputRef}
                        className="m-0 min-w-0 flex-1 rounded-[6px] border-0 bg-white px-1.5 py-0.5 text-[13px] text-ink outline-none ring-1 ring-accent/50"
                        value={draftTitle}
                        aria-label="会话标题"
                        onChange={(e) => {
                          setDraftTitle(e.target.value)
                        }}
                        onBlur={() => {
                          commit(s.id)
                        }}
                        onKeyDown={(e) => {
                          if (e.key === 'Enter') {
                            e.preventDefault()
                            commit(s.id)
                          } else if (e.key === 'Escape') {
                            e.preventDefault()
                            setEditing(null)
                          }
                        }}
                      />
                    ) : (
                      <button
                        type="button"
                        data-session-row={s.id}
                        aria-current={active ? 'true' : undefined}
                        className="flex min-w-0 flex-1 items-center gap-1.5 border-0 bg-transparent p-0 text-left text-[13px] text-inherit"
                        onClick={() => {
                          onSelect(s.id)
                          setOpen(false)
                        }}
                      >
                        <MessageSquare size={13} strokeWidth={1.75} aria-hidden className="shrink-0 opacity-60" />
                        <span className="truncate">{s.title}</span>
                      </button>
                    )}

                    {!isEditing && (
                      /* ⚠️ 窄屏（`< lg`）没有 hover，图标必须常显 —— 否则触屏用户
                         永远拿不到重命名/删除这两个动作（原来在抽屉里就是这样丢的）。 */
                      <span className="flex shrink-0 items-center gap-0.5 opacity-100 transition-opacity duration-150 lg:opacity-0 lg:group-hover:opacity-100 lg:focus-within:opacity-100">
                        <button
                          type="button"
                          className="flex size-5 items-center justify-center rounded-[6px] border-0 bg-transparent p-0 text-ink/40 hover:bg-black/[0.06] hover:text-ink/70"
                          title="重命名"
                          aria-label={`重命名会话 ${s.title}`}
                          onClick={() => {
                            setEditing(s.id)
                            setDraftTitle(s.title)
                          }}
                        >
                          <Pencil size={12} strokeWidth={1.75} aria-hidden />
                        </button>
                        <button
                          type="button"
                          className="flex size-5 items-center justify-center rounded-[6px] border-0 bg-transparent p-0 text-ink/40 hover:bg-bad/[0.08] hover:text-bad"
                          title="删除会话"
                          aria-label={`删除会话 ${s.title}`}
                          onClick={() => {
                            onDelete(s.id)
                          }}
                        >
                          <Trash2 size={12} strokeWidth={1.75} aria-hidden />
                        </button>
                      </span>
                    )}
                  </div>
                )
              })}
            </nav>
          </Popover.Popup>
        </Popover.Positioner>
      </Popover.Portal>
    </Popover.Root>
  )
}
