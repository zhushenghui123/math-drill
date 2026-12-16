/**
 * setup.ts —— Vitest 的全局装置。
 *
 * 四件事：
 *   · `@testing-library/jest-dom/vitest` 注册 DOM 断言（`toBeInTheDocument` 那批）；
 *   · `cleanup` 由 @testing-library/react 在 `afterEach` 里自动跑（`globals: false` 时
 *     它仍需 `afterEach` 存在 —— 所以这里显式把 vitest 的钩子交出去）；
 *   · 每个用例之间清掉本机偏好（`localStorage` 在同一个 jsdom 文件里是共享的）；
 *   · **补两个 jsdom 缺失的浏览器 API**（`localStorage` / `PointerEvent`）——
 *     这两个缺失都会让测试"绿得没有意义"，见各自注释。
 */

import '@testing-library/jest-dom/vitest'
import { afterEach } from 'vitest'
import { cleanup } from '@testing-library/react'

/**
 * 内存版 `localStorage`。
 *
 * Node 22 起自带一个"实验性" `localStorage` 全局，未配 `--localstorage-file` 时它是
 * **undefined**，并且在 jsdom 环境里**盖住了 jsdom 自己提供的那个**（实测：
 * `window.sessionStorage` 是 object，而 `window.localStorage` 是 undefined）。
 * 结果是"偏好写进去了，读出来永远是默认值" —— 一类极难查的假绿。
 *
 * 只补测试环境：生产代码仍然只认 `window.localStorage`（见 `state/prefs.ts` 的注释）。
 */
function installLocalStorageShim(): void {
  if (typeof window === 'undefined') return
  if (window.localStorage) return

  const map = new Map<string, string>()
  const shim: Storage = {
    get length() {
      return map.size
    },
    clear: () => {
      map.clear()
    },
    getItem: (key: string) => map.get(String(key)) ?? null,
    key: (index: number) => [...map.keys()][index] ?? null,
    removeItem: (key: string) => {
      map.delete(String(key))
    },
    setItem: (key: string, value: string) => {
      map.set(String(key), String(value))
    },
  }

  for (const target of [window, globalThis]) {
    try {
      Object.defineProperty(target, 'localStorage', { value: shim, configurable: true, writable: true })
    } catch {
      /* 某些宿主把 globalThis.localStorage 定义成不可配置 —— 那就只补 window */
    }
  }
}

/**
 * 最小 `PointerEvent`。
 *
 * `@base-ui/react` 的 `Switch` / `Select` 在 `onClick` 里用
 * `new ownerWindow(target).PointerEvent('click', …)` 把点击**转发给内部隐藏 input**
 * （见 `@base-ui/react/utils/dispatchClickWithModifiers.js`）。jsdom 没有 `PointerEvent`，
 * 于是 `new undefined` 抛错 ⇒ 点击被静默吞掉 ⇒ 测试里"开关点不动"，而真浏览器完全正常。
 * 用 `MouseEvent` 派生一个最小实现就够覆盖这两种 PointerEvent 用法。
 */
function installPointerEventShim(): void {
  if (typeof window === 'undefined' || 'PointerEvent' in window) return

  class PointerEventShim extends MouseEvent {
    readonly pointerId: number
    readonly pointerType: string
    readonly isPrimary: boolean

    constructor(type: string, params: PointerEventInit = {}) {
      super(type, params)
      this.pointerId = params.pointerId ?? 1
      this.pointerType = params.pointerType ?? ''
      this.isPrimary = params.isPrimary ?? true
    }
  }

  for (const target of [window, globalThis]) {
    try {
      Object.defineProperty(target, 'PointerEvent', { value: PointerEventShim, configurable: true, writable: true })
    } catch {
      /* 忽略 */
    }
  }
}

installLocalStorageShim()
installPointerEventShim()

afterEach(async () => {
  cleanup()
  // 本机偏好落在 `localStorage`，jsdom 的 storage 在同一个文件内是**共享**的 ——
  // 不清就会出现"前一个用例把 examDate 设成 2027-01-01，后一个用例莫名倒计时 400 天"。
  try {
    window.localStorage.clear()
  } catch {
    /* 无关紧要 */
  }
  // ⚠️ 必须**动态** import：`prefs.ts` → `blobSync.ts` → `api/client.ts` 是一条静态依赖链。
  // 在这里写成顶层 `import` 会让 setup **先于测试文件**把**真实**的 client 模块实例化，
  // 于是 `blobSync` 抓到的是真 `api`（`GET /api/state` 真的发出去、失败、blob 永远为空），
  // 而页面里的 `api` 是 `vi.mock` 的假货 —— 症状是"今日进度 1/3、连续打卡 0 天"这种
  // 看似页面 bug 的静默数据缺失。动态 import 不会污染模块图。
  const prefs = await import('../state/prefs')
  prefs.resetPrefsForTests()
})
