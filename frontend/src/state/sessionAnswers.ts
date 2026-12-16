/**
 * sessionAnswers.ts —— **本次浏览器会话内**已经判过的题（内存态，不入 blob、不入库）。
 *
 * 为什么需要它：
 *   · 刷题页要在"回到今日工作台再回来"时还记得刚才对错（否则进度条会倒退）；
 *   · 今日页要把"刚才答错的那道题"画成朱砂叉，而服务端的 `q.wrong` 要等
 *     `queryKeys.daily` 重新拉一次才更新（ADR-027 明确要求**答题后不许立刻重排题单**）。
 *
 * 为什么**不能**放进 blob：`attempts` 已由 `/api/judge` 独占写 SQLite（ADR-007）；
 * 对错是判定的产物，不是客户端的账本。往 `daily` 里塞 `wrongIds` 会造出第二个真值源。
 * 所以它是内存态，刷新即失 —— 这正是它的定位：**只服务于"这几分钟内的界面一致性"**。
 */

import { useSyncExternalStore } from 'react'
import type { AttemptCorrect, Verdict } from '../api/types'

export interface SessionAnswer {
  /** 三态：`true` 对 / `false` 错 / `null` 待自评（ADR-030）。 */
  correct: AttemptCorrect
  verdict: Verdict
  /** 交给服务端 `user_ms` 的耗时（毫秒）。 */
  userMs: number
  /** 本次提交的原始字符串（`'对'` / `'B'` / `'1 -1/2 3'`…）。 */
  raw: string
}

type Store = Record<string, SessionAnswer>

let store: Store = {}
const listeners = new Set<() => void>()

function emit(): void {
  for (const fn of listeners) fn()
}

/** 记一条（同一题重复作答时以最后一次为准 —— 与 `record_attempt` 的追加语义一致）。 */
export function recordSessionAnswer(qid: string, answer: SessionAnswer): void {
  store = { ...store, [qid]: answer }
  emit()
}

/** 清空（结算页「重新开始本轮」时用）。 */
export function clearSessionAnswers(): void {
  store = {}
  emit()
}

/** 读一条。 */
export function getSessionAnswer(qid: string): SessionAnswer | undefined {
  return store[qid]
}

/** 读全部（非 React 侧，例如纯函数里判断"今天做过哪几题"）。 */
export function getSessionAnswers(): Store {
  return store
}

function subscribe(fn: () => void): () => void {
  listeners.add(fn)
  return () => {
    listeners.delete(fn)
  }
}

function getSnapshot(): Store {
  return store
}

/** 订阅（`useSyncExternalStore`：并发渲染下也不会读到撕裂的对象引用）。 */
export function useSessionAnswers(): Store {
  return useSyncExternalStore(subscribe, getSnapshot, getSnapshot)
}

/** 测试用：把内存态复位（`vi` 的 `beforeEach` 里调）。 */
export function resetSessionAnswersForTests(): void {
  store = {}
  listeners.clear()
}
