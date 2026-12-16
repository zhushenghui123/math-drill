/**
 * 用**真机落库的真实 meta** 验证投影。
 *
 * 数据来源：2026-12 对本项目后端跑一次带工具的对话，
 * 从 `GET /api/sessions/{id}/messages` 拿到的 meta_json 原文。
 *
 * 这个文件的价值和手写 fixture 不同：它证明"后端真写出来的形状"
 * 能被前端正确消费。光有手写 fixture，两边可能一起错。
 */

import { describe, expect, it } from 'vitest';
import { cacheHitRate, deriveStats, formatCacheHitPreciseFromTokens, tokensPerSecond } from '../stats';
import { billedInputTokens } from '../usage';
import type { Message } from '../types';

// 逐字抄自真实 /messages 响应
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
        uncached_input: 119,
        cache_read: 384,
        cache_write: 0,
        output: 39,
        reasoning: 0,
        prompt_total: 503,
        billing_source: 'go',
        model: 'deepseek-v4.1-flash',
      },
      timing: { llm_ms: 1604, ttft_ms: 1470, decode_ms: 133 },
    },
  },
  { id: 't1', seq: 3, role: 'tool', run_id: 'run_a', payload: {}, meta: { ok: true, duration_ms: 0 } },
  {
    id: 'm2',
    seq: 4,
    role: 'assistant',
    run_id: 'run_a',
    payload: {},
    meta: {
      usage: {
        uncached_input: 171,
        cache_read: 384,
        cache_write: 0,
        output: 20,
        reasoning: 0,
        prompt_total: 555,
        billing_source: 'go',
        model: 'deepseek-v4.1-flash',
      },
      timing: { llm_ms: 1246, ttft_ms: 1116, decode_ms: 129 },
    },
  },
];

describe('真实落库数据的投影', () => {
  it('1 轮 2 步（一个 Run，两个 assistant 步）', () => {
    const s = deriveStats(REAL);
    expect(s.turns).toBe(1);
    expect(s.steps).toBe(2);
  });

  it('token 四桶相加与后端 prompt_total 自洽', () => {
    const s = deriveStats(REAL);
    expect(s.usage.uncached_input).toBe(290);
    expect(s.usage.cache_read).toBe(768);
    expect(s.usage.output).toBe(59);
    // 后端两步的 prompt_total 分别是 503 和 555
    // ⚠️ 原先这里是 `expect(119 + 384).toBe(503)` —— 纯算术，0 生产调用。
    //    现在用 `billedInputTokens` 把三桶和与上游自报的 prompt_total 对账。
    const assistants = REAL.filter((m) => m.role === 'assistant');
    expect(assistants).toHaveLength(2);
    expect(billedInputTokens(assistants[0]!.meta!.usage!)).toBe(503);
    expect(billedInputTokens(assistants[1]!.meta!.usage!)).toBe(555);
    expect(billedInputTokens(assistants[0]!.meta!.usage!)).toBe(
      assistants[0]!.meta!.usage!.prompt_total,
    );
    expect(billedInputTokens(assistants[1]!.meta!.usage!)).toBe(
      assistants[1]!.meta!.usage!.prompt_total,
    );
  });

  it('缓存率 768/(290+768) = 72.6%', () => {
    const s = deriveStats(REAL);
    const rate = cacheHitRate(s.usage);
    expect(rate).not.toBeNull();
    expect(formatCacheHitPreciseFromTokens(768, 1058)).toBe('72.6%');
  });

  it('模型用时 2850ms、工具 0ms、TTFT 平均 1293ms', () => {
    const s = deriveStats(REAL);
    expect(s.timing.llm_ms).toBe(2850);
    expect(s.timing.tool_ms).toBe(0);
    expect(s.timing.ttft_steps).toBe(2);
    expect(s.timing.ttft_ms_sum).toBe(2586);
  });

  it('TPS 用 decode 之和：59 tok / 262ms ≈ 225', () => {
    const s = deriveStats(REAL);
    const tps = tokensPerSecond(s.timing);
    expect(tps).not.toBeNull();
    // 59 / 0.262 = 225.19
    expect(Math.round(tps!)).toBe(225);
  });

  it('reasoning 都是 0（不是 null）→ 累加成 0，UI 不显示括号', () => {
    const s = deriveStats(REAL);
    // 0 是"上游报了，确实是 0"，与 null（没报）不同
    expect(s.usage.reasoning).toBe(0);
  });
});
