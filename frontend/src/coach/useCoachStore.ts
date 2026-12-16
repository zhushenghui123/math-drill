/**
 * useCoachStore —— `useSyncExternalStore` 的绑定层（store 来自 CoachProvider）。
 *
 * 与 `Agent project` 的 `react-store.ts` 是同一条纪律，只是把"模块级单例 store"
 * 换成了"Provider 注入的 store"（研数控制台里可能同时只有一棵树，
 * 但**测试要能各建一个** —— 模块级单例会让两条用例共用状态）。
 *
 * ## ⚠️ 这里踩过的坑（必须保留两条）
 *
 * 1. **`getSnapshot` 的返回引用必须稳定**，直到 store 真的变了。
 *    `useSyncExternalStore` 会在每次提交后再调一次 `getSnapshot` 做一致性校验；
 *    两次返回不同引用 ⇒ React 判定"store 在渲染中途变了" ⇒ 立刻重渲染 ⇒
 *    **`Maximum update depth exceeded`、整页白屏**。
 *    所以这里用 `useRef` 存上一次的结果，比较通过就**原样返回上一次那个引用**。
 * 2. **`selector` / `isEqual` 通常每次渲染都是新函数** ⇒ 放进 ref，
 *    让 `getSnapshot` 的闭包不依赖它们，从而它的引用在整个生命周期内稳定。
 */

import { useCallback, useRef, useSyncExternalStore } from 'react'
import type { TimelineItem } from './projection'
import { selectTimeline, type StoreState } from './store'
import type { Store } from './store'
import { useCoach } from './CoachProvider'

export function useStoreSelector<T>(
  selector: (s: StoreState) => T,
  isEqual: (a: T, b: T) => boolean = Object.is,
): T {
  const { store } = useCoach()
  return useStoreSelectorOf(store, selector, isEqual)
}

/** 同上，但 store 由调用方给（`useOptionalCoachStatus` 那种拿不到 context 的位置用）。 */
export function useStoreSelectorOf<T>(
  store: Store,
  selector: (s: StoreState) => T,
  isEqual: (a: T, b: T) => boolean = Object.is,
): T {
  const latest = useRef({ selector, isEqual })
  latest.current = { selector, isEqual }

  const memo = useRef<{ has: boolean; value: T }>({ has: false, value: undefined as T })

  const getSnapshot = useCallback((): T => {
    const { selector: sel, isEqual: eq } = latest.current
    const next = sel(store.getState())
    const m = memo.current
    if (m.has && eq(m.value, next)) return m.value
    m.has = true
    m.value = next
    return next
  }, [store])

  return useSyncExternalStore(store.subscribe, getSnapshot)
}

/** 时间线（投影 + 引用稳定，见 `store.selectTimeline` 的说明）。 */
export function useCoachTimeline(): TimelineItem[] {
  const { store } = useCoach()
  const getSnapshot = useCallback(() => selectTimeline(store.getState()), [store])
  return useSyncExternalStore(store.subscribe, getSnapshot)
}
