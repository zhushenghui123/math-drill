/**
 * 会话统计投影测试。
 *
 * ## 这个文件防什么
 *
 * 统计是**最容易静默错**的一类代码：界面照常渲染，数字全是错的，
 * 而且没有人会去核对「479 轮」是不是真的是 479。
 *
 * 所以这里的重点不是"函数返回了对象"，而是几条具体会算错的地方：
 *
 *   1. 轮数用 `turn` 去重 → 100 轮单步对话显示成「1 轮」
 *   2. 缓存率分母含 output → 命中率偏低
 *   3. 缓存率四舍五入到 100% → 用户以为缓存全命中
 *   4. `reasoning` 的 null 被当 0 累加 → 显示一个上游从没报过的数字
 *   5. TPS 分母含 TTFT → 想得久的模型被算成"输出慢"
 */

import { describe, expect, it } from 'vitest';
import {
  averageTtft,
  cacheHitRate,
  deriveStats,
  emptyStats,
  formatCacheHitFromTokens,
  formatCacheHitPreciseFromTokens,
  tokensPerSecond,
} from '../stats';
import type { Message, MessageMeta } from '../types';

/** 造一条 assistant 消息。`id` 和 `seq` 自动补，不参与统计。 */
function assistant(runId: string, seq: number, meta: MessageMeta | null): Message {
  return {
    id: `m${seq}`,
    seq,
    role: 'assistant',
    run_id: runId,
    payload: { role: 'assistant', content: 'x' },
    meta,
  };
}

function toolCall(runId: string, seq: number, meta: MessageMeta | null): Message {
  return {
    id: `t${seq}`,
    seq,
    role: 'tool',
    run_id: runId,
    payload: { role: 'tool', tool_call_id: 'c1', content: 'ok' },
    meta,
  };
}

function user(runId: string, seq: number): Message {
  return {
    id: `u${seq}`,
    seq,
    role: 'user',
    run_id: runId,
    payload: { role: 'user', content: 'hi' },
    meta: null,
  };
}

function usage(over: Partial<NonNullable<MessageMeta['usage']>> = {}) {
  return {
    uncached_input: 100,
    cache_read: 0,
    cache_write: 0,
    output: 50,
    reasoning: null,
    prompt_total: 100,
    billing_source: 'go',
    model: 'm',
    ...over,
  };
}

describe('轮数与步数', () => {
  it('★ 轮数按 run_id 去重，不是按 turn', () => {
    // 3 次独立提问，各自只有一个 assistant 步。
    // 后端的 turn 每次都从 1 开始，所以三条消息的 turn 都是 1 ——
    // 如果按 turn 去重会得到 1 轮，实际是 3 轮。
    const messages = [
      user('run_a', 1),
      assistant('run_a', 2, { usage: usage() }),
      user('run_b', 3),
      assistant('run_b', 4, { usage: usage() }),
      user('run_c', 5),
      assistant('run_c', 6, { usage: usage() }),
    ];
    const s = deriveStats(messages);
    expect(s.turns).toBe(3);
    expect(s.steps).toBe(3);
  });

  it('一个 Run 内的多个 assistant 步算一步一轮', () => {
    // 一次提问，模型调了两次工具 → 3 个 assistant 步，仍是 1 轮
    const messages = [
      user('run_a', 1),
      assistant('run_a', 2, { usage: usage() }),
      toolCall('run_a', 3, { ok: true, duration_ms: 10 }),
      assistant('run_a', 4, { usage: usage() }),
      toolCall('run_a', 5, { ok: true, duration_ms: 20 }),
      assistant('run_a', 6, { usage: usage() }),
    ];
    const s = deriveStats(messages);
    expect(s.turns).toBe(1);
    expect(s.steps).toBe(3);
  });

  it('空消息列表得到全零', () => {
    expect(deriveStats([])).toEqual(emptyStats());
  });

  it('run_id 为 null 的消息不计入轮数', () => {
    // 类型允许 null（历史数据/防御），不能因为一条残缺数据造出一轮
    const messages: Message[] = [
      { id: 'x', seq: 1, role: 'assistant', run_id: null, payload: {}, meta: null },
    ];
    expect(deriveStats(messages).turns).toBe(0);
  });
});

describe('token 累加', () => {
  it('四桶分别累加', () => {
    const messages = [
      assistant('r1', 1, {
        usage: usage({ uncached_input: 10, cache_read: 90, cache_write: 5, output: 7 }),
      }),
      assistant('r2', 2, {
        usage: usage({ uncached_input: 20, cache_read: 80, cache_write: 0, output: 3 }),
      }),
    ];
    const u = deriveStats(messages).usage;
    expect(u.uncached_input).toBe(30);
    expect(u.cache_read).toBe(170);
    expect(u.cache_write).toBe(5);
    expect(u.output).toBe(10);
    expect(u.steps_with_usage).toBe(2);
  });

  it('★ reasoning 全为 null 时保持 null，不变 0', () => {
    // 上游从没报过推理 token。如果累加成 0，前端会渲染
    // 「其中推理 0 tok」—— 一个我们其实不知道的数字。
    const messages = [
      assistant('r1', 1, { usage: usage({ reasoning: null }) }),
      assistant('r2', 2, { usage: usage({ reasoning: null }) }),
    ];
    expect(deriveStats(messages).usage.reasoning).toBeNull();
  });

  it('只要有一步报了 reasoning 就开始累加', () => {
    const messages = [
      assistant('r1', 1, { usage: usage({ reasoning: null }) }),
      assistant('r2', 2, { usage: usage({ reasoning: 30 }) }),
      assistant('r3', 3, { usage: usage({ reasoning: 12 }) }),
    ];
    expect(deriveStats(messages).usage.reasoning).toBe(42);
  });

  it('没有 usage 的步不计入 steps_with_usage', () => {
    const messages = [
      assistant('r1', 1, null),
      assistant('r2', 2, { timing: { llm_ms: 100 } }),
    ];
    const s = deriveStats(messages);
    expect(s.steps).toBe(2);
    expect(s.usage.steps_with_usage).toBe(0);
  });
});

describe('缓存命中率', () => {
  it('分母是三桶之和，不含 output', () => {
    const u = deriveStats([
      assistant('r1', 1, {
        usage: usage({ uncached_input: 87, cache_read: 1280, cache_write: 0, output: 3 }),
      }),
    ]).usage;
    const rate = cacheHitRate(u);
    expect(rate).not.toBeNull();
    // 1280 / (87 + 1280) = 0.9363...
    expect(rate!).toBeCloseTo(0.9364, 4);
  });

  it('分母为 0 时返回 null 而不是 NaN', () => {
    // 三桶全零（旧数据/空会话）。如果直接除，会得到 NaN，
    // 前端渲染成「NaN%」。
    const u = deriveStats([
      assistant('r1', 1, {
        usage: usage({ uncached_input: 0, cache_read: 0, cache_write: 0 }),
      }),
    ]).usage;
    expect(cacheHitRate(u)).toBeNull();
  });

  it('★ 非满命中不四舍五入成 100%', () => {
    // 这条测试经历过一次设计变更：
    // 旧实现自己写了"封顶 99.9%"，被外审抓出两处错误
    // （`>` 漏 `=` 让 99.5% 进位成 100%；截断让 99.97% 与 99.90% 同显）。
    // 现在改用 DSH 的完整算法（`cachePercent.ts`），传**精确整数**。
    //
    // 996/1000 = 99.6% → 0 位下会撞到 100%，动态位数给出 99.6%
    expect(formatCacheHitFromTokens(996, 1000)).toBe('99.6%');
    // 9999/10000 = 99.99%
    expect(formatCacheHitFromTokens(9999, 10000)).toBe('99.99%');
    // 真的 100% 才显示 100%
    expect(formatCacheHitFromTokens(1000, 1000)).toBe('100%');
    // 精确中点 99.5% 绝不能进位成 100%（外审抓出的边界 bug）
    expect(formatCacheHitFromTokens(199, 200)).toBe('99.5%');
  });

  it('1 位精度：撞到 100 时自动加位数', () => {
    expect(formatCacheHitPreciseFromTokens(9999, 10000)).toBe('99.99%');
    expect(formatCacheHitPreciseFromTokens(1000, 1000)).toBe('100%');
    expect(formatCacheHitPreciseFromTokens(978, 1000)).toBe('97.8%');
    // 1 位下 99.96% 会撞到 100.0%，必须加位数
    expect(formatCacheHitPreciseFromTokens(19992, 20000)).toBe('99.96%');
  });

  it('没有 prompt 输入时返回 —（不是 0% 或 NaN%）', () => {
    expect(formatCacheHitFromTokens(0, 0)).toBe('—');
    expect(formatCacheHitPreciseFromTokens(0, 0)).toBe('—');
  });
});

describe('耗时与速度', () => {
  it('模型用时与工具用时分别累加', () => {
    const messages = [
      assistant('r1', 1, { timing: { llm_ms: 1200, ttft_ms: 300, decode_ms: 900 } }),
      toolCall('r1', 2, { ok: true, duration_ms: 450 }),
      assistant('r1', 3, { timing: { llm_ms: 800, ttft_ms: 200, decode_ms: 600 } }),
    ];
    const t = deriveStats(messages).timing;
    expect(t.llm_ms).toBe(2000);
    expect(t.tool_ms).toBe(450);
    expect(t.ttft_steps).toBe(2);
    expect(t.ttft_ms_sum).toBe(500);
  });

  it('平均 TTFT 用 Σ/步数，没数据返回 null', () => {
    expect(averageTtft({ ...emptyStats().timing, ttft_steps: 2, ttft_ms_sum: 500 })).toBe(250);
    expect(averageTtft(emptyStats().timing)).toBeNull();
  });

  it('★ TPS 分母是 decode_ms，不含 TTFT', () => {
    // 一个"想得久、写得快"的模型：
    //   首 token 花 10 秒，之后 2 秒写完 200 token
    // 正确 TPS = 200 / 2 = 100
    // 若分母误用 llm_ms（12 秒）= 16.7，看起来像模型很慢
    const lt = emptyStats().timing;
    const t = {
      ...lt,
      llm_ms: 12000,
      ttft_ms_sum: 10000,
      decode_ms: 2000,
      output_tokens: 200,
      ttft_steps: 1,
    };
    expect(tokensPerSecond(t)).toBeCloseTo(100, 5);
  });

  it('decode_ms 为 0 时返回 null', () => {
    expect(tokensPerSecond(emptyStats().timing)).toBeNull();
  });

  it('output 为 0 时返回 null（不是 0 tok/s）', () => {
    // 0 tok/s 会被渲染成一个真实测量值，但实际上是"没输出"。
    const t = { ...emptyStats().timing, decode_ms: 1000, output_tokens: 0 };
    expect(tokensPerSecond(t)).toBeNull();
  });
});
