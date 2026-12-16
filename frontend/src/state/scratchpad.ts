/**
 * scratchpad.ts —— 草稿纸的**会话内**存储（ADR-038）：按题隔离的笔画 + 撤销栈。
 *
 * 三条纪律（评审照这三条看）：
 *   ① **不落盘**：不写 `localStorage`、不进服务端 blob、不发任何请求。
 *      刷新页面即清空 —— 草稿是过程物，不是学习记录（学习记录在 `attempts` / `blob`）。
 *   ② **按题隔离**：`Map<qid, Entry>`，切题回来草稿还在，不同题的草稿绝不串。
 *   ③ **一次手势一次撤销**：落笔 / 擦除 / 清空各算一步；清空也进撤销栈（误点清空可撤回）。
 *
 * ⚠️ **为什么 Map 在这里而不在 `DrillPage.tsx` 里**：
 * `Scratchpad.tsx` 是 `React.lazy` 的（`perfect-freehand` 不进首屏），而 Map 的读写方
 * 是**两边**（刷题页要在按钮上标"这题有草稿"）。若把 Map 放页面里，`Stroke` 类型与存储在
 * 页面 ↔ 懒加载组件之间来回传，而页面本身还会因为 `import type` 被牵连进 lazy chunk 的
 * 依赖图；放在一个**不依赖任何绘图库**的小模块里，是最省事且最不容易退化的分法：
 * 存储（本文件，首屏）+ 绘制（`Scratchpad.tsx`，懒加载）。
 *
 * ── Stage 4.5 的两处内存加固（审计 P1-5）──────────────────────────────
 * **① 撤销栈从"整份快照"改成"增量记录"。**
 * 旧实现在每次落笔前把**整个笔画数组**推进撤销栈。数组本身是不可变共享的（`[...prev, s]`
 * 不会深拷贝 `Stroke`），所以占用是 O(步数 × 笔画数) 而不是 O(步数 × 点数) —— 但"一张
 * 写满字的草稿纸 × 40 步"仍然是几十个数组、几百个引用。现在每一步只记**它改变了什么**：
 *   · `add`   → 什么都不用记（撤销 = 去掉最后一笔）；
 *   · `erase` → 只记被删的 `{index, stroke}`（引用共享，不复制点）；
 *   · `clear` → 记原来那一整个数组（它马上要变成垃圾，把它接过来反而省一次分配）。
 * 撤销时按**逆序**回放：每一次删除记录的 `index` 是"删除那一刻数组里的位置"，
 * 因此反向插入才能逐字复原（见 `applyUndo` 的注释）。
 *
 * **② 题目 `Map` 加 LRU 上限（`MAX_PADS = 30`）。**
 * 刷题页一晚上翻几十道题是常态，而"每道题的草稿都留着"是没有终点的增长 ——
 * 一张写满的 A4 草稿大约几百笔、上万采样点，几十道题就是几 MB 的常驻内存（内存泄漏的
 * 温和版本）。`Map` 的插入顺序天然就是 LRU 队列：写过就 `delete + set` 挪到队尾，
 * 超限就从队头淘汰（队头 = 最久没写过的题）。
 */

import { useSyncExternalStore } from 'react'

/** 一个笔迹采样点（`p` = 压感 0–1；鼠标恒为 0.5，触控笔/Apple Pencil 是真值）。 */
export interface StrokePoint {
  x: number
  y: number
  p: number
}

/**
 * 一笔。`id` 只用于 React key 与橡皮擦定位。
 *
 * `pen` = 这一笔是不是**真笔**（`pointerType === 'pen'`）。它决定 `getStroke()` 的
 * `simulatePressure`：真笔有压感就必须用真值（`false`），鼠标/手指没有压感就得让库去
 * 模拟（`true`，否则粗细恒定、写出来像铁丝）。放在笔画上而不是全局：
 * 同一张草稿纸完全可能"先用笔写、再用鼠标补"，一次手势一次判定。
 */
export interface Stroke {
  id: string
  color: string
  points: StrokePoint[]
  pen?: boolean
}

/** 画笔三色（Apple System Colors 的墨黑 / 系统蓝 / 批注红）。 */
export const PEN_COLORS = [
  { key: 'ink', value: '#1D1D1F', label: '墨黑' },
  { key: 'blue', value: '#007AFF', label: '苹果蓝' },
  { key: 'red', value: '#FF3B30', label: '批注红' },
] as const

export type PenColor = (typeof PEN_COLORS)[number]['value']

/** 底纹三档（纯 CSS background，零重绘开销）。 */
export const PATTERNS = [
  { key: 'dot', label: '点阵' },
  { key: 'grid', label: '方格' },
  { key: 'plain', label: '纯白' },
] as const

export type ScratchPattern = (typeof PATTERNS)[number]['key']

/** 撤销栈深度上限（草稿是过程物，没必要无限记账；30 步够撤回一次推演）。 */
export const MAX_UNDO = 30

/** 最多同时记住几道题的草稿（LRU；超了淘汰最久没写过的那道）。 */
export const MAX_PADS = 30

/** 橡皮擦命中半径（px，画布坐标系）。 */
export const ERASE_RADIUS = 12

/** 一步撤销要做的事（**增量**记录，不是整份快照）。 */
export type UndoStep =
  | { kind: 'add' }
  | { kind: 'erase'; items: { index: number; stroke: Stroke }[] }
  | { kind: 'clear'; items: Stroke[] }

interface Entry {
  strokes: Stroke[]
  undo: UndoStep[]
}

const pad = new Map<string, Entry>()
const listeners = new Set<() => void>()
let version = 0

function bump(): void {
  version += 1
  for (const fn of listeners) {
    try {
      fn()
    } catch {
      /* 订阅者自己出错不该影响草稿纸 */
    }
  }
}

/** 供 `useSyncExternalStore` 用（快照是**非可变值**，不会陷入无限重渲染）。 */
export function getScratchVersion(): number {
  return version
}

export function subscribeScratch(fn: () => void): () => void {
  listeners.add(fn)
  return () => {
    listeners.delete(fn)
  }
}

/** LRU：超限就淘汰队头（最久没写过的那道题；当前这道刚被挪到队尾，不会被淘汰）。 */
function evict(): void {
  while (pad.size > MAX_PADS) {
    const oldest = pad.keys().next()
    if (oldest.done) return
    pad.delete(oldest.value)
  }
}

/**
 * 取某题的条目（`create=false` 时不存在就返回 `null`，**不为读操作创建空条目**）。
 *
 * 命中即"写过"：`delete + set` 把它挪到 Map 队尾（= LRU 里最近使用）。
 * ⚠️ 只在**写路径**上调用 —— 渲染期（`getStrokes` / `hasStrokes`）不碰 Map 顺序，
 * 否则就是"渲染里改状态"，StrictMode 会把这件事放大成难以复现的顺序抖动。
 */
function entryOf(qid: string, create = true): Entry | null {
  const found = pad.get(qid)
  if (found) {
    pad.delete(qid)
    pad.set(qid, found)
    evict()
    return found
  }
  if (!create) return null
  const fresh: Entry = { strokes: [], undo: [] }
  pad.set(qid, fresh)
  evict()
  return fresh
}

/** 记一步撤销（超 `MAX_UNDO` 丢最老的一步）。 */
function pushUndo(entry: Entry, step: UndoStep): void {
  entry.undo.push(step)
  if (entry.undo.length > MAX_UNDO) entry.undo.shift()
}

/**
 * 一步撤销 → 新的笔画数组（**纯函数**，好测）。
 *
 * ⚠️ `erase` 必须**逆序**回放：每一步删除记录的 `index` 是"删除那一刻数组里的位置"，
 * 而数组在后续删除中已经变短了。逆序插入才与删除顺序逐字对称（先复原最后删的那笔）。
 */
export function applyUndo(step: UndoStep, strokes: readonly Stroke[]): Stroke[] {
  if (step.kind === 'add') return strokes.slice(0, -1)
  if (step.kind === 'clear') return [...step.items]
  const out = [...strokes]
  for (let i = step.items.length - 1; i >= 0; i -= 1) {
    const item = step.items[i]
    if (item) out.splice(item.index, 0, item.stroke)
  }
  return out
}

/** 这一题的全部笔画（只读视图 —— 调用方不许就地改）。 */
export function getStrokes(qid: string): Stroke[] {
  return pad.get(qid)?.strokes ?? []
}

export function hasStrokes(qid: string): boolean {
  return getStrokes(qid).length > 0
}

export function canUndoStrokes(qid: string): boolean {
  return (pad.get(qid)?.undo.length ?? 0) > 0
}

/** 落一笔（一次指针手势 = 一步撤销）。 */
export function addStroke(qid: string, stroke: Stroke): void {
  if (stroke.points.length === 0) return
  const entry = entryOf(qid)
  if (!entry) return
  pushUndo(entry, { kind: 'add' })
  entry.strokes = [...entry.strokes, stroke]
  bump()
}

/**
 * 橡皮擦：按**整笔**删除（不切开笔迹）。
 *
 * `snapshotBefore=true` 由**手势的第一笔删除**传 —— 一次拖擦是一步撤销，不是几十步；
 * 后续删除把条目并进同一步（`kind: 'erase'` 的 `items` 追加，回放时逆序插入）。
 */
export function eraseStrokes(qid: string, ids: readonly string[], snapshotBefore = true): void {
  const entry = entryOf(qid, false)
  if (!entry || ids.length === 0) return
  const doomed = new Set(ids)
  const removed: { index: number; stroke: Stroke }[] = []
  const kept: Stroke[] = []
  entry.strokes.forEach((stroke, index) => {
    if (doomed.has(stroke.id)) removed.push({ index, stroke })
    else kept.push(stroke)
  })
  if (removed.length === 0) return

  const top = entry.undo[entry.undo.length - 1]
  if (!snapshotBefore && top && top.kind === 'erase') top.items.push(...removed)
  else pushUndo(entry, { kind: 'erase', items: removed })

  entry.strokes = kept
  bump()
}

/** 撤销一步（落笔 / 擦除 / 清空都可能是一步）。 */
export function undoStrokes(qid: string): void {
  const entry = entryOf(qid, false)
  if (!entry) return
  const step = entry.undo.pop()
  if (!step) return
  entry.strokes = applyUndo(step, entry.strokes)
  bump()
}

/** 清空（**进撤销栈**：误点清空可以一键撤回）。 */
export function clearStrokes(qid: string): void {
  const entry = entryOf(qid, false)
  if (!entry || entry.strokes.length === 0) return
  pushUndo(entry, { kind: 'clear', items: entry.strokes })
  entry.strokes = []
  bump()
}

/** 仅测试用：把会话草稿全部清掉（模块级状态在同一个测试文件里是共享的）。 */
export function resetScratchpadForTests(): void {
  pad.clear()
  version = 0
}

/** 仅测试用：当前记住了几道题（LRU 上限的断言点）。 */
export function scratchpadSizeForTests(): number {
  return pad.size
}

/** 命中判定：某个点附近有没有笔迹（返回被命中的笔 `id` 列表）。 */
export function strokesNear(strokes: readonly Stroke[], x: number, y: number, radius = ERASE_RADIUS): string[] {
  const r2 = radius * radius
  const hit: string[] = []
  for (const stroke of strokes) {
    for (const point of stroke.points) {
      const dx = point.x - x
      const dy = point.y - y
      if (dx * dx + dy * dy <= r2) {
        hit.push(stroke.id)
        break
      }
    }
  }
  return hit
}

/** 草稿纸的命令面（组件与刷题页共用同一份 —— 别各写一套读写逻辑）。 */
export interface ScratchpadApi {
  strokes: (qid: string) => Stroke[]
  hasStrokes: (qid: string) => boolean
  canUndo: (qid: string) => boolean
  addStroke: (qid: string, stroke: Stroke) => void
  erase: (qid: string, ids: readonly string[], snapshotBefore?: boolean) => void
  undo: (qid: string) => void
  clear: (qid: string) => void
}

const API: ScratchpadApi = {
  strokes: getStrokes,
  hasStrokes,
  canUndo: canUndoStrokes,
  addStroke,
  erase: eraseStrokes,
  undo: undoStrokes,
  clear: clearStrokes,
}

/**
 * 订阅会话草稿（版本号即快照）。
 *
 * ⚠️ 快照是**数字**而不是 Map 本身：`useSyncExternalStore` 要求快照在两次变更之间稳定，
 * 而 `getStrokes()` 每次都会返回新数组 —— 直接当快照会无限重渲染。版本号 + 读取函数
 * 是这里唯一正确的接法。
 */
export function useScratchpad(): ScratchpadApi {
  useSyncExternalStore(subscribeScratch, getScratchVersion, getScratchVersion)
  return API
}
