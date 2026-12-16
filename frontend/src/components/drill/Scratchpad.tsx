/**
 * Scratchpad.tsx —— macOS 原生风数学草稿纸（ADR-038）。**懒加载模块**。
 *
 * ⚠️ 这个文件被 `DrillPage` 通过 `React.lazy(() => import('./Scratchpad'))` 引入：
 * 不打开草稿纸时，`perfect-freehand`（以及本文件全部代码）**不进首屏 chunk**。
 * 所以这里不许 import 任何"首屏也需要"的东西（存储与类型在 `state/scratchpad.ts`，
 * 那个模块才是页面与草稿纸的共用面）。
 *
 * ── 为什么是 SVG 而不是 Canvas ──────────────────────────────────────────────
 * `perfect-freehand` 的 `getStroke()` 给的是**多边形轮廓**，天然适合写成 `<path>`。
 * Canvas 在 Retina 上要自己管 `devicePixelRatio`（漏一次就糊一辈子），而且要处理
 * "窗口尺寸变了要重绘全部历史笔画"；SVG 的路径是矢量的，缩放与换屏都不需要重画。
 * 代价是笔画特别多时 DOM 节点会涨 —— 草稿纸是"一道题的推演"，不是画板，这个代价可接受。
 *
 * ── 手感从哪来 ─────────────────────────────────────────────────────────────
 *   ① `e.pressure` 一路传进 `getStroke`（Apple Pencil / 触控板有真值，鼠标恒 0.5）；
 *   ② `touch-action: none` + `setPointerCapture`：手指/笔拖动不触发页面滚动，也不会
 *      在指针移出画布时丢点；
 *   ③ 采样按距离阈值去重（< 0.8px 不记）—— 高频 pointermove 下这是唯一必要的优化。
 */

import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { useHotkeys } from 'react-hotkeys-hook'
import { ChevronDown, Eraser, Grid2x2, Grip, Square, Trash2, Undo2, X } from 'lucide-react'
import { getStroke } from 'perfect-freehand'
import { cn } from '../../lib/cn'
import { isEditableTarget } from '../../lib/hotkeyGuards'
import { StemPreview } from '../math/StemPreview'
import {
  PATTERNS,
  PEN_COLORS,
  strokesNear,
  useScratchpad,
  type ScratchPattern,
  type Stroke,
  type StrokePoint,
} from '../../state/scratchpad'

/**
 * `getStroke()` 的**共用**参数：笔锋直径 / 压感影响 / 平滑度（对着 3.5px 的书写感调的）。
 *
 * ⚠️ `simulatePressure` **不在这里**（Stage 4.5 审计 P1-5）：它必须**按每笔**决定 ——
 *   · 真笔（`pointerType === 'pen'`，Apple Pencil / 电磁笔）：`false`，用 `e.pressure` 真值；
 *   · 鼠标 / 手指：`true`，它们的 `pressure` 恒 0.5，不模拟就写出一根粗细不变的铁丝。
 * 写死在常量里时，笔和鼠标只能二选一（这是"换个设备手感就变差"的经典来源）。
 */
const STROKE_OPTIONS = {
  size: 3.6,
  thinning: 0.55,
  smoothing: 0.52,
  streamline: 0.42,
} as const

/** 两个采样点之间的最小距离（px）：更近的点不记，省下大量轮廓重算。 */
const MIN_STEP = 0.8

/** 底纹按钮的图标（点阵 / 方格 / 纯白）。 */
const PATTERN_ICON = { dot: Grip, grid: Grid2x2, plain: Square } as const

/**
 * 轮廓多边形 → SVG `path` 的 `d`。
 *
 * 用**相邻点中点 + 二次曲线**连（这是 perfect-freehand README 的写法）：
 * 直接用折线连会出现可见的多边形棱角，中点曲线是"看起来像笔"的最短路径。
 */
export function outlineToPath(outline: readonly (readonly number[])[]): string {
  if (outline.length < 2) return ''
  const first = outline[0]
  if (!first) return ''
  const parts: string[] = [`M ${(first[0] ?? 0).toFixed(2)} ${(first[1] ?? 0).toFixed(2)}`]
  for (let i = 1; i < outline.length; i++) {
    const cur = outline[i]
    const next = outline[i + 1]
    if (!cur) continue
    const cx = cur[0] ?? 0
    const cy = cur[1] ?? 0
    if (!next) {
      parts.push(`L ${cx.toFixed(2)} ${cy.toFixed(2)}`)
      break
    }
    const mx = (cx + (next[0] ?? 0)) / 2
    const my = (cy + (next[1] ?? 0)) / 2
    parts.push(`Q ${cx.toFixed(2)} ${cy.toFixed(2)} ${mx.toFixed(2)} ${my.toFixed(2)}`)
  }
  parts.push('Z')
  return parts.join(' ')
}

/** 一笔 → 轮廓 `d`（`outlineToPath` 的入参就是 `getStroke()` 的返回值）。 */
export function strokeToPath(stroke: Stroke): string {
  if (stroke.points.length === 0) return ''
  const outline = getStroke(
    stroke.points.map((point) => ({ x: point.x, y: point.y, pressure: point.p })),
    // 真笔用真压感，鼠标/手指让库按速度模拟（见 STROKE_OPTIONS 的注释）
    { ...STROKE_OPTIONS, last: true, simulatePressure: !stroke.pen },
  )
  return outlineToPath(outline)
}

/** 视口是否够宽（≥1024px 用"主区下方展开"，否则全屏弹层）。 */
function matchWide(query = '(min-width: 1024px)'): boolean {
  if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') return true
  return window.matchMedia(query).matches
}

export function useWideViewport(query = '(min-width: 1024px)'): boolean {
  const [wide, setWide] = useState(() => matchWide(query))
  useEffect(() => {
    if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') return
    const list = window.matchMedia(query)
    setWide(list.matches)
    const onChange = (event: MediaQueryListEvent) => setWide(event.matches)
    list.addEventListener('change', onChange)
    return () => list.removeEventListener('change', onChange)
  }, [query])
  return wide
}

export interface ScratchpadProps {
  /** 当前题号（草稿按题隔离的键）。 */
  qid: string
  /** 题面（移动端速览条用；可空）。 */
  stem?: string | null
  /** 关闭（桌面是收起面板，移动端是退出全屏）。 */
  onClose: () => void
  /** 强制形态（测试用）；默认按视口宽度自选。 */
  variant?: 'docked' | 'overlay'
}

let strokeSeq = 0

export function Scratchpad({ qid, stem, onClose, variant }: ScratchpadProps) {
  const api = useScratchpad()
  const strokes = api.strokes(qid)
  const wide = useWideViewport()
  const layout = variant ?? (wide ? 'docked' : 'overlay')

  const [color, setColor] = useState<string>(PEN_COLORS[0].value)
  const [eraser, setEraser] = useState(false)
  const [pattern, setPattern] = useState<ScratchPattern>('dot')
  const [draft, setDraft] = useState<StrokePoint[] | null>(null)
  const [peekOpen, setPeekOpen] = useState(true)

  const svgRef = useRef<SVGSVGElement | null>(null)
  const drawing = useRef(false)
  const erasing = useRef(false)
  const eraseSnapshotted = useRef(false)
  /**
   * 正在画的那根**指针**的 id（`null` = 没有活动手势）。
   *
   * 为什么必须记 id（Stage 4.5 审计 P1-5）：多指同时按下时，第二根手指的 `pointermove`
   * 会拼进第一笔里（"飞笔"）；而抬起任意一根手指又会把整笔提前结束（"卡笔"）。
   * 判据只有一条：**只有发起手势的那根指针**能推进 / 结束这一笔。
   */
  const pointerId = useRef<number | null>(null)
  /** 这一笔是不是真笔（决定 `simulatePressure`，见 `STROKE_OPTIONS`）。 */
  const penPointer = useRef(false)
  /**
   * 手势期间的采样点**以 ref 为准**（`draft` 只是渲染镜像）。
   *
   * 为什么必须拆开：`setDraft(prev => { api.addStroke(...); return null })` 这种写法把
   * **副作用塞进了 state 更新函数** —— React 有权重放它（StrictMode 开发态会重放），
   * 结果就是"画一笔变两笔"。落笔只在 `finish()` 里发生，且只读 ref。
   */
  const draftRef = useRef<StrokePoint[] | null>(null)

  /** 已提交笔画的路径（只在笔画集合变化时重算，不随当前笔的 pointermove 抖动）。 */
  const committed = useMemo(
    () => strokes.map((stroke) => ({ id: stroke.id, color: stroke.color, d: strokeToPath(stroke) })),
    [strokes],
  )

  /** 正在画的那一笔（单独算，避免每帧重算全部历史笔画）。 */
  const draftPath = useMemo(() => {
    if (!draft || draft.length === 0) return ''
    return strokeToPath({ id: 'draft', color, points: draft, pen: penPointer.current })
  }, [draft, color])

  const pointOf = useCallback((event: React.PointerEvent<SVGSVGElement>): StrokePoint => {
    const rect = event.currentTarget.getBoundingClientRect()
    const pressure = typeof event.pressure === 'number' && event.pressure > 0 ? event.pressure : 0.5
    return { x: event.clientX - rect.left, y: event.clientY - rect.top, p: pressure }
  }, [])

  const eraseAt = useCallback(
    (point: StrokePoint) => {
      const hits = strokesNear(api.strokes(qid), point.x, point.y)
      if (hits.length === 0) return
      // 一次拖擦 = 一步撤销：只有手势里的**第一次**删除拍快照
      api.erase(qid, hits, !eraseSnapshotted.current)
      eraseSnapshotted.current = true
    },
    [api, qid],
  )

  const onPointerDown = useCallback(
    (event: React.PointerEvent<SVGSVGElement>) => {
      if (event.pointerType === 'mouse' && event.button !== 0) return
      // 已经有一根指针在画 ⇒ 后续手指一律忽略（多指"飞笔"就是从这里进来的）
      if (pointerId.current !== null) return
      pointerId.current = event.pointerId
      penPointer.current = event.pointerType === 'pen'
      try {
        event.currentTarget.setPointerCapture(event.pointerId)
      } catch {
        /* jsdom / 老浏览器没有指针捕获：退回"不捕获"也能画 */
      }
      const point = pointOf(event)
      if (eraser) {
        erasing.current = true
        eraseSnapshotted.current = false
        eraseAt(point)
        return
      }
      drawing.current = true
      draftRef.current = [point]
      setDraft([point])
    },
    [eraser, eraseAt, pointOf],
  )

  const onPointerMove = useCallback(
    (event: React.PointerEvent<SVGSVGElement>) => {
      if (pointerId.current !== event.pointerId) return   // 不是发起手势的那根指针
      if (!drawing.current && !erasing.current) return
      const point = pointOf(event)
      if (erasing.current) {
        eraseAt(point)
        return
      }
      const points = draftRef.current
      if (!points) return
      const last = points[points.length - 1]
      if (last) {
        const dx = point.x - last.x
        const dy = point.y - last.y
        if (dx * dx + dy * dy < MIN_STEP * MIN_STEP) return
      }
      const next = [...points, point]
      draftRef.current = next
      setDraft(next)
    },
    [eraseAt, pointOf],
  )

  /**
   * 结束这一笔（`pointerup` / `pointercancel` / 丢失捕获 三个入口共用）。
   *
   * · 只接受**发起手势的那根指针**：否则第二根手指抬起时会把第一笔提前截断；
   * · `pointercancel` 也走这里：它表示"浏览器把这次手势收走了"（滚动/系统手势），
   *   此时**已经画出来的东西要留下**，但不能让它继续跟着移动（那才是"卡笔"）。
   */
  const finish = useCallback((event?: React.PointerEvent<SVGSVGElement>) => {
    if (event && pointerId.current !== event.pointerId) return
    if (event) {
      try {
        event.currentTarget.releasePointerCapture(event.pointerId)
      } catch {
        /* 没捕获过 / jsdom：无所谓 */
      }
    }
    pointerId.current = null
    if (erasing.current) {
      erasing.current = false
      eraseSnapshotted.current = false
      return
    }
    if (!drawing.current) return
    drawing.current = false
    const points = draftRef.current
    draftRef.current = null
    setDraft(null)
    if (points && points.length > 0) {
      strokeSeq += 1
      api.addStroke(qid, { id: `${qid}:${strokeSeq}`, color, points, pen: penPointer.current })
    }
  }, [api, color, qid])

  /**
   * 撤销：⌘/Ctrl+Z（草稿纸内的界面局部行为，不进全局快捷键表）。
   *
   * 严格守卫（Stage 4.5 审计 P1-5）—— 少一条就是"抢了别人的键"：
   *   · `Shift`：`⇧⌘Z` 在 macOS 上是**重做**，撤销栈只有一条路，接了就变成"按重做得到撤销"；
   *   · 可编辑焦点：光标在输入框里时 `⌘Z` 属于**那个输入框**的编辑历史（浏览器原生行为）；
   *   · `repeat`：按住不放连发会让撤销一泻千里；
   *   · 输入法组字中（`isComposing` / 229）：此时任何键都属于 IME。
   */
  useHotkeys(
    'mod+z',
    (event) => {
      if (event.shiftKey || event.repeat || event.isComposing || isEditableTarget(event.target)) return
      event.preventDefault()
      api.undo(qid)
    },
    { enabled: api.canUndo(qid) },
  )

  const toolbar = (
    <div
      className={cn(
        'absolute inset-x-0 bottom-2.5 mx-auto flex w-fit max-w-[calc(100%-1.25rem)] items-center gap-0.5',
        'rounded-full bg-white/85 px-1.5 py-1 shadow-sm ring-1 ring-black/[0.08] backdrop-blur-xl',
      )}
      role="toolbar"
      aria-label="草稿纸工具"
    >
      {PEN_COLORS.map((pen) => {
        const active = !eraser && pen.value === color
        return (
          <button
            key={pen.key}
            type="button"
            aria-label={`画笔：${pen.label}`}
            aria-pressed={active}
            title={pen.label}
            onClick={() => {
              setColor(pen.value)
              setEraser(false)
            }}
            className="flex size-8 items-center justify-center rounded-full transition-colors duration-150 hover:bg-black/[0.05]"
          >
            <span
              aria-hidden
              className={cn('size-[18px] rounded-full', active && 'ring-2 ring-black/25 ring-offset-2 ring-offset-white')}
              style={{ backgroundColor: pen.value }}
            />
          </button>
        )
      })}

      <span className="mx-0.5 h-5 w-px bg-black/10" aria-hidden />

      <button
        type="button"
        aria-label="橡皮擦（整笔擦除）"
        aria-pressed={eraser}
        title="橡皮擦"
        onClick={() => setEraser((prev) => !prev)}
        className={cn(
          'flex size-8 items-center justify-center rounded-full transition-colors duration-150',
          eraser ? 'bg-accent/[0.14] text-accent' : 'text-ink/60 hover:bg-black/[0.05]',
        )}
      >
        <Eraser size={15} strokeWidth={1.9} aria-hidden />
      </button>

      <span className="mx-0.5 h-5 w-px bg-black/10" aria-hidden />

      {PATTERNS.map((item) => {
        const Icon = PATTERN_ICON[item.key]
        const active = pattern === item.key
        return (
          <button
            key={item.key}
            type="button"
            aria-label={`底纹：${item.label}`}
            aria-pressed={active}
            title={item.label}
            onClick={() => setPattern(item.key)}
            className={cn(
              'flex size-8 items-center justify-center rounded-full transition-colors duration-150',
              active ? 'bg-black/[0.07] text-ink' : 'text-ink/45 hover:bg-black/[0.05]',
            )}
          >
            <Icon size={15} strokeWidth={1.8} aria-hidden />
          </button>
        )
      })}

      <span className="mx-0.5 h-5 w-px bg-black/10" aria-hidden />

      <button
        type="button"
        aria-label="撤销"
        title="撤销（⌘/Ctrl+Z）"
        disabled={!api.canUndo(qid)}
        onClick={() => api.undo(qid)}
        className="flex size-8 items-center justify-center rounded-full text-ink/60 transition-colors duration-150 hover:bg-black/[0.05] disabled:opacity-30"
      >
        <Undo2 size={15} strokeWidth={1.9} aria-hidden />
      </button>

      <button
        type="button"
        aria-label="清空草稿"
        title="清空（可撤销）"
        disabled={!api.hasStrokes(qid)}
        onClick={() => api.clear(qid)}
        className="flex size-8 items-center justify-center rounded-full text-ink/60 transition-colors duration-150 hover:bg-black/[0.05] disabled:opacity-30"
      >
        <Trash2 size={15} strokeWidth={1.9} aria-hidden />
      </button>

      <button
        type="button"
        aria-label="收起草稿纸"
        title="收起"
        onClick={onClose}
        className="flex size-8 items-center justify-center rounded-full text-ink/60 transition-colors duration-150 hover:bg-black/[0.05]"
      >
        <X size={15} strokeWidth={1.9} aria-hidden />
      </button>
    </div>
  )

  const surface = (
    <div className="relative h-full w-full">
      <div
        className="scratchpad-paper absolute inset-0 rounded-[inherit]"
        data-pattern={pattern}
        data-testid="scratchpad-paper"
      />
      <svg
        ref={svgRef}
        className={cn(
          'absolute inset-0 h-full w-full touch-none select-none',
          eraser ? 'cursor-cell' : 'cursor-crosshair',
        )}
        role="img"
        aria-label="数学草稿纸：按住拖动即可书写"
        data-testid="scratchpad-surface"
        data-eraser={eraser ? 'true' : undefined}
        onPointerDown={onPointerDown}
        onPointerMove={onPointerMove}
        onPointerUp={finish}
        onPointerCancel={finish}
        onLostPointerCapture={finish}
      >
        {committed.map((path) =>
          path.d ? <path key={path.id} d={path.d} fill={path.color} fillOpacity={0.95} /> : null,
        )}
        {draftPath ? <path d={draftPath} fill={color} fillOpacity={0.95} /> : null}
      </svg>
      {toolbar}
    </div>
  )

  if (layout === 'overlay') {
    return (
      <div
        className="fixed inset-0 z-40 flex flex-col bg-canvas/96 backdrop-blur-xl"
        data-testid="scratchpad-overlay"
        role="dialog"
        aria-label="草稿纸"
      >
        <header className="flex items-center gap-1 border-b border-black/[0.07] bg-white/80 px-2 pt-[env(safe-area-inset-top)] backdrop-blur-xl">
          <button
            type="button"
            onClick={() => setPeekOpen((prev) => !prev)}
            aria-expanded={peekOpen}
            className="flex min-h-[44px] items-center gap-1.5 rounded-[10px] px-2 text-[13px] font-medium text-ink/70"
          >
            <ChevronDown
              size={15}
              strokeWidth={2}
              aria-hidden
              className={cn('transition-transform duration-150', !peekOpen && '-rotate-90')}
            />
            题干速览
          </button>
          <span className="flex-1" />
          <button
            type="button"
            onClick={onClose}
            aria-label="关闭草稿纸"
            className="flex size-11 items-center justify-center rounded-[10px] text-ink/60"
          >
            <X size={17} strokeWidth={1.9} aria-hidden />
          </button>
        </header>

        {peekOpen ? (
          <div className="border-b border-black/[0.06] bg-white/60 px-3.5 py-2" data-testid="scratchpad-peek">
            <StemPreview text={stem} maxChars={120} lines={2} className="text-[12.5px] text-ink/70" />
          </div>
        ) : null}

        <div className="min-h-0 flex-1 p-2">
          <div className="h-full w-full overflow-hidden rounded-[16px] bg-white shadow-[var(--mac-shadow-card)] ring-1 ring-black/[0.08]">
            {surface}
          </div>
        </div>
        <div className="pb-[env(safe-area-inset-bottom)]" aria-hidden />
      </div>
    )
  }

  return (
    <section
      className="mt-4 overflow-hidden rounded-[16px] bg-white shadow-[var(--mac-shadow-card)] ring-1 ring-black/[0.08]"
      data-testid="scratchpad-docked"
      aria-label="草稿纸"
    >
      <div className="flex items-center justify-between px-3.5 pt-2.5">
        <p className="m-0 text-[12px] font-medium text-ink/40">草稿纸 · 本题专属（不落盘）</p>
        <button
          type="button"
          onClick={onClose}
          aria-label="收起草稿纸"
          className="flex min-h-[32px] items-center gap-1 rounded-[8px] px-1.5 text-[12px] text-ink/45 transition-colors duration-150 hover:bg-black/[0.05]"
        >
          <X size={13} strokeWidth={2} aria-hidden />
          收起
        </button>
      </div>
      <div className="mt-1.5 h-[300px] w-full">{surface}</div>
    </section>
  )
}

export default Scratchpad
