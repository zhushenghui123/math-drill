/**
 * 用量计算的**共用地基**。
 *
 * ## 为什么单独一个文件
 *
 * 缓存命中率公式出现在两个地方：
 *   · 底栏 `UsagePill`（全会话累计）
 *   · 消息脚部 `TurnUsagePanel`（单条消息）
 *
 * 两处各写一遍的后果不是"代码重复"这么轻 —— 它们会**各自漂移**：
 * 某天有人改了一处的分母（比如"顺手把 output 也算进去"），
 * 另一个地方还是旧公式，于是底栏和消息脚部对同一条消息给出
 * 两个不同的缓存率。而这种不一致**没有任何报错**，只能靠人发现。
 *
 * ## 口径（有实证，不是照文档写的）
 *
 *     billedInput = uncached_input + cache_read + cache_write
 *     cacheHitRate = cache_read / billedInput        ← 分母**不含** output
 *
 * 实证 1（真实帧）：`uncached 87 + cache_read 1280 == prompt_tokens 1367`。
 * 实证 2（截图 112051）：三桶和精确等于标题总量，且
 *        `1571002624 / 1606075820 = 97.82%` 与显示的 `98%` 吻合。
 */

import type { MessageUsage } from './types';
import { formatCacheHitPercent } from './cachePercent';

/** 计费口径的输入总量（三桶之和，**不含** output）。 */
export function billedInputTokens(u: MessageUsage): number {
  return (u.uncached_input ?? 0) + u.cache_read + u.cache_write;
}

/** 总量（含 output）。用于「本轮用量 / Token 用量」的大数字。 */
export function totalTokens(u: MessageUsage): number {
  return billedInputTokens(u) + (u.output ?? 0);
}

/**
 * 缓存命中率。
 *
 * 返回 `null` 表示**算不出来**（没有 prompt 侧 token）——
 * 调用方据此显示「—」或不渲染，而不是 0% 或 NaN%。
 */
export function cacheHitRateOf(u: MessageUsage): number | null {
  const billed = billedInputTokens(u);
  if (billed <= 0) return null;
  return u.cache_read / billed;
}

/**
 * 缓存命中率文本。
 *
 * ## 委托给 `formatCacheHitPercent`（DSH 的完整移植）
 *
 * 我最初在这里自己写了"封顶 99.9%"，被外审推翻：
 *   · `pct > ceiling` 漏了 `=`，精确中点 99.5% 进位成 100%
 *   · 截断成 99.9% 让 99.97% 与 99.90% 显示成同一个数（失效率差 3.3 倍）
 *
 * 那段"太复杂不值得抄"的判断是错的。见 `cachePercent.ts` 的详细说明。
 *
 * @param digits 0 位（底栏）或 1 位（消息脚部）
 */
export function formatHitRate(
  cacheReadTokens: number,
  billedInput: number,
  digits: 0 | 1,
): string {
  return formatCacheHitPercent(cacheReadTokens, billedInput, digits);
}
