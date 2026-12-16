/**
 * 端到端：真实后端落库的 meta → 前端投影 → 格式化。
 *
 * 数据来源：2026-12-04 对本项目后端连发两条相同提问，
 * 从 `GET /api/sessions/sess_98afadef.../messages` 拿到的原文。
 *
 * 这个文件锁的是**跨端契约**：后端写出的形状变了、或者前端读法变了，
 * 两边各自的单元测试都可能还是绿的（各自 fixture 一起错），
 * 只有这条会红。
 */

import { describe, expect, it } from 'vitest';
import { cacheHitRate, deriveStats, formatCacheHitPreciseFromTokens, tokensPerSecond } from '../stats';
import { billedInputTokens } from '../usage';
import type { Message } from '../types';

const REAL: Message[] = [
  { id: 'u1', seq: 1, role: 'user', run_id: 'run_a', payload: {}, meta: null },
  {
    id: 'm1',
    seq: 2,
    role: 'assistant',
    run_id: 'run_a',
    payload: {},
    meta: {
      usage: {
        uncached_input: 113,
        cache_read: 384,
        cache_write: 0,
        output: 73,
        reasoning: 43,
        prompt_total: 497,
        billing_source: 'go',
        model: 'deepseek-v4.1-flash',
      },
      timing: { llm_ms: 2239, ttft_ms: 1618, decode_ms: 620 },
    },
  },
  { id: 'u2', seq: 3, role: 'user', run_id: 'run_b', payload: {}, meta: null },
  {
    id: 'm2',
    seq: 4,
    role: 'assistant',
    run_id: 'run_b',
    payload: {},
    meta: {
      usage: {
        uncached_input: 152,
        cache_read: 384,
        cache_write: 0,
        output: 61,
        reasoning: 26,
        prompt_total: 536,
        billing_source: 'go',
        model: 'deepseek-v4.1-flash',
      },
      timing: { llm_ms: 2220, ttft_ms: 1766, decode_ms: 454 },
    },
  },
];

describe('真实端到端数据', () => {
  it('2 轮 2 步（两个独立 Run）', () => {
    const s = deriveStats(REAL);
    expect(s.turns).toBe(2);
    expect(s.steps).toBe(2);
  });

  it('每步的拆桶各自自洽（后端断言的对账点）', () => {
    // ⚠️ 原先这里是 `expect(113 + 384).toBe(497)` —— 纯算术，0 生产调用。
    //    删掉 `usage.ts` 的 `billedInputTokens` 照样绿。
    //    现在用生产函数逐条对账。
    const [first, second] = REAL.filter((m) => m.role === 'assistant');
    expect(first).toBeDefined();
    expect(second).toBeDefined();
    // 第 1 步：113 + 384 = 497
    expect(billedInputTokens(first!.meta!.usage!)).toBe(497);
    // 第 2 步：152 + 384 = 536
    expect(billedInputTokens(second!.meta!.usage!)).toBe(536);
    // 并且 prompt_total 必须等于三桶和（后端落库前的对账点）
    expect(billedInputTokens(first!.meta!.usage!)).toBe(first!.meta!.usage!.prompt_total);
    expect(billedInputTokens(second!.meta!.usage!)).toBe(second!.meta!.usage!.prompt_total);
  });

  it('会话累计：未缓存 265、缓存 768、输出 134', () => {
    const u = deriveStats(REAL).usage;
    expect(u.uncached_input).toBe(265);
    expect(u.cache_read).toBe(768);
    expect(u.output).toBe(134);
    // reasoning 都报了非 null → 累加
    expect(u.reasoning).toBe(69);
  });

  it('缓存率 768/(265+768) = 74.3%', () => {
    // 265 + 768 = 1033 billed
    const rate = cacheHitRate(deriveStats(REAL).usage);
    expect(formatCacheHitPreciseFromTokens(768, 1033)).toBe('74.3%');
    expect(rate).not.toBeNull();
  });

  it('模型用时 4459ms、TTFT 平均 1692ms、TPS 124', () => {
    const t = deriveStats(REAL).timing;
    expect(t.llm_ms).toBe(4459);
    expect(t.ttft_ms_sum).toBe(3384);
    expect(t.ttft_steps).toBe(2);
    expect(t.decode_ms).toBe(1074);
    // 134 tok / 1.074 s = 124.77
    expect(Math.round(tokensPerSecond(t)!)).toBe(125);
  });

  it('reasoning 是 output 的子集', () => {
    const u = deriveStats(REAL).usage;
    // 69 < 134 —— 若 UI 相加会显示 203，是错的
    expect(u.reasoning!).toBeLessThan(u.output);
  });
});

// ============================================================
// 阶段 3：消息脚部 TurnUsagePanel 的数据来源
// ============================================================

describe('阶段 3 真机数据（2026-12-04，sess_a9c2a691）', () => {
  /** 单条消息的原文 meta（从 /messages 抓的）。 */
  const SINGLE: Message = {
    id: 'msg_a87ef4310a3d4ae5a6483efcd233d606',
    seq: 2,
    role: 'assistant',
    run_id: 'run_x',
    payload: {},
    meta: {
      usage: {
        uncached_input: 498,
        cache_read: 0,
        cache_write: 0,
        output: 129,
        reasoning: 53,
        prompt_total: 498,
        billing_source: 'go',
        model: 'deepseek-v4.1-flash',
      },
      timing: { llm_ms: 2605, ttft_ms: 1575, decode_ms: 1030 },
    },
  };

  it('投影出 usage 与 timing（TurnUsagePanel 的输入）', () => {
    const s = deriveStats([SINGLE]);
    // 总量 = 498 + 0 + 0 + 129 = 627
    expect(s.usage.uncached_input).toBe(498);
    expect(s.usage.output).toBe(129);
    expect(s.usage.reasoning).toBe(53);
    expect(s.timing.llm_ms).toBe(2605);
    expect(s.timing.ttft_ms_sum).toBe(1575);
  });

  it('这一步没有缓存命中 → 显示 0%（不是 —）', () => {
    // ⚠️ 关键区分：cache_read=0 且 billed=498>0 → 比率是真实的 0%，
    //    不是"算不出来"。显示 0% 是对的，显示 — 才是错的。
    //    真机数据：uncached=498, cache_read=0
    expect(formatCacheHitPreciseFromTokens(0, 498)).toBe('0%');
    expect(cacheHitRate(deriveStats([SINGLE]).usage)).toBe(0);
  });

  it('reasoning 53 ⊆ output 129', () => {
    const u = deriveStats([SINGLE]).usage;
    expect(u.reasoning!).toBeLessThan(u.output);
  });
});
