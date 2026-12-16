/**
 * `useSyncExternalStore` 的绑定层。
 *
 * ## 为什么 selector 必须自己实现
 *
 * React 18 的 `useSyncExternalStore` **没有**内置 selector —— 官方的
 * `useSyncExternalStoreWithSelector` 在 `use-sync-external-store/shim/with-selector`
 * 子包里，为一个简单功能多引一个包不值得。
 *
 * ## ⚠️ 这里踩过一次真实的坑，记下来
 *
 * 第一版把 `getSnapshot` 写成"每次算 selector → 比 cache → 变了就换引用"。
 * 表面上对，实际上**必然无限重渲染**（React 报
 * `Maximum update depth exceeded`，来自 `forceStoreRerender`）。原因有三层：
 *
 * 1. `useSyncExternalStore` 会在**每次提交后**再调一次 `getSnapshot` 做
 *    一致性校验（检查渲染期间 store 有没有又变）。如果 `getSnapshot`
 *    两次返回不同引用，它就判定"store 在渲染中途变了"，立刻再渲染。
 * 2. 我的 cache 判断是 `cache.value !== undefined` —— 当 selector 返回
 *    `null` 时这条**不成立**（null !== undefined 为 true，但我的写法是
 *    "值不是 undefined 才比"，遇到 null 会走"直接写新值"分支）。
 * 3. `isEqual = Object.is` 写成默认参数 → 每次渲染都是新函数 →
 *    `useCallback([isEqual])` 依赖变化 → `getSnapshot` 换引用 → 重订阅。
 *
 * 所以关键约束是：**`getSnapshot` 的返回引用必须稳定，直到 store 真的变了。**
 * 现在用 `useRef` 存上一次的结果，比较通过就**原样返回上一次那个引用**。
 */

import { useCallback, useRef, useSyncExternalStore } from 'react';
import { Store, selectTimeline } from './store';
import type { StoreState } from './store';
import type { TimelineItem } from './projection';

/**
 * 默认的 store 单例。
 *
 * ⚠️ 为什么用模块级单例而不是 Context：
 *    整个应用只有一个会话是"活的"，多开标签页各自有独立 runtime，
 *    不需要跨组件树共享可变状态。Context 只会让每棵子树都 subscribe。
 *    真需要注入（测试）时用 `StoreProvider` 换掉。
 */
export const store = new Store();

/**
 * 订阅整个 state。
 *
 * ⚠️ 用它拿到的 state 任何一片变了都会重渲染 —— 只在确实需要多片
 *    （比如同时要 `sseState` 和 `lastError`）时用。单片的场景用
 *    `useStoreSelector` 避免无谓渲染。
 *
 * ⚠️ Store 的 `getState` / `subscribe` 是箭头函数属性，**引用天然稳定**，
 *    不要 `.bind()` —— 那会每次渲染都造一个新函数，导致重复订阅。
 */
export function useStoreState(): StoreState {
  return useSyncExternalStore(store.subscribe, store.getState);
}

/**
 * 按 selector 订阅。
 *
 * `isEqual` 默认 `Object.is`。传了就按键比较 —— 但**别对大数组用深比较**，
 * 那比重新渲染还贵。更好的做法是让 selector 直接返回原始值（string/number/bool）。
 */
export function useStoreSelector<T>(
  selector: (s: StoreState) => T,
  isEqual: (a: T, b: T) => boolean = Object.is,
): T {
  // selector / isEqual 通常是内联函数，每次渲染都是新引用。
  // 放进 ref，让下面 getSnapshot 的**闭包不依赖它们**，
  // 从而 getSnapshot 的引用在整个组件生命周期内保持稳定。
  const latest = useRef({ selector, isEqual });
  latest.current = { selector, isEqual };

  // 上一次算出来的值。用 `has` 标记是否已初始化 ——
  // **不能用 `value !== undefined` 判断**（selector 可能真的返回 undefined）。
  const memo = useRef<{ has: boolean; value: T }>({ has: false, value: undefined as T });

  const getSnapshot = useCallback((): T => {
    const { selector: sel, isEqual: eq } = latest.current;
    const next = sel(store.getState());
    const m = memo.current;
    if (m.has && eq(m.value, next)) {
      // ⚠️ 关键：返回**上一次那个引用**，不是 next。
      //    否则 React 每次校验都看到新引用 → 无限重渲染。
      return m.value;
    }
    m.has = true;
    m.value = next;
    return next;
  }, []);

  return useSyncExternalStore(store.subscribe, getSnapshot);
}

/**
 * 时间线。
 *
 * ⚠️ `selectTimeline` 的缓存是**整条时间线一个槽**，不是"两段"。
 *
 *    我原先在这里写的是「内部已经做了两段缓存（历史段按引用、draft 段按引用）」——
 *    第四轮外审指出那是**假的**，代码里没有分段缓存：
 *    `draft` 一变，`project()` 就整个重跑，为**每条历史消息新建对象**。
 *
 *    它返回的引用仍然稳定（同一份输入 → 同一个数组），所以
 *    `useSyncExternalStore` 的正确性没问题，也不需要在这里再包比较。
 *    但**不要**指望"历史对象引用不变"这件事 —— 见 `AssistantTurn` 的注释。
 */
const selectTimelineFromStore = (): TimelineItem[] => selectTimeline(store.getState());

export function useTimeline(): TimelineItem[] {
  return useSyncExternalStore(store.subscribe, selectTimelineFromStore);
}
