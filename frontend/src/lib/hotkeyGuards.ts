/**
 * hotkeyGuards.ts —— 快捷键"**该不该抢这个键**"的判据集合（Stage 4.5 审计 P1-5）。
 *
 * 为什么值得单独一个模块：`react-hotkeys-hook` 只保证"输入框里的字母不触发"
 * （`enableOnFormTags` 默认 false，且它只管 input/textarea/select）。真实页面里还有三类
 * 更隐蔽的抢占：
 *   ① **组合键**：用户的 `⌘D`（收藏）`Ctrl+D`（书签）被我们的 `d` 吃掉 —— 这是丢功能，不是丢按键；
 *   ② **输入法组字中**：中文输入法里按 `d` 是在选字，此时抢键会把一次正常的选字变成"打开草稿纸"；
 *   ③ **长按重复**：按住不放会连发（草稿纸开关会疯狂抖动），而用户只是手重；
 *   ④ **已打开的浮层**：下拉选择器 / 弹出菜单 / 对话框开着时，键盘属于那一层（`role="menu"`
 *      里方向键与字母是**列表导航**）。
 * 这些判据分散写在各个 `useHotkeys` 回调里必然漂移，所以收在一条路上。
 */

/** 打开态的浮层选择器（base-ui 的弹层都带这三个 role 之一）。 */
export const OPEN_LAYER_SELECTOR =
  '[role="dialog"],[role="alertdialog"],[role="menu"],[role="listbox"]'

/** 事件形状（KeyboardEvent 与 React 的合成事件都满足它 —— 不引 React 类型）。 */
export interface KeyEventLike {
  metaKey?: boolean
  ctrlKey?: boolean
  altKey?: boolean
  shiftKey?: boolean
  repeat?: boolean
  isComposing?: boolean
  /** 229 = 输入法组字中（部分浏览器只在 `keyCode` 上表现出来）。 */
  keyCode?: number
  key?: string
}

/**
 * 是不是"**单纯按了那个字母键**"（没有任何修饰键、不是长按重复、不在输入法组字中）。
 *
 * ⚠️ 判据里刻意**不含 shiftKey**：`Shift+D` 打出的是大写 `D`，而快捷键按字母匹配，
 * 用户的意图仍然是"按了 d"。需要额外排除 Shift 的调用方（如 `⌘+Z` vs `⌘+Shift+Z`）自己判。
 */
export function isBareKey(event: KeyEventLike): boolean {
  if (event.metaKey || event.ctrlKey || event.altKey) return false
  if (event.repeat) return false
  if (event.isComposing) return false
  if (event.keyCode === 229) return false
  if (event.key === 'Process') return false // Windows IME 组字中的 key 名
  return true
}

/**
 * 焦点是否在**可编辑**元素里（`input` / `textarea` / `select` / `contenteditable`）。
 *
 * `react-hotkeys-hook` 的 `enableOnFormTags` 覆盖前三者，**不覆盖 `contenteditable`** ——
 * 而 `contenteditable` 恰恰是「富文本备注 / 未来公式编辑器」会用的东西。
 */
export function isEditableTarget(target: unknown): boolean {
  if (!target || typeof target !== 'object') return false
  const el = target as { tagName?: unknown; isContentEditable?: unknown }
  const tag = typeof el.tagName === 'string' ? el.tagName.toUpperCase() : ''
  if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT') return true
  return el.isContentEditable === true
}

/** 页面上是否已经有打开的浮层（有 ⇒ 键盘归它，快捷键让路）。 */
export function hasOpenLayer(doc: Document | undefined = globalThis.document): boolean {
  if (!doc || typeof doc.querySelector !== 'function') return false
  return doc.querySelector(OPEN_LAYER_SELECTOR) !== null
}
