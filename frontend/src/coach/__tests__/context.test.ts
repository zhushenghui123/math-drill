/**
 * 上下文三段估算。
 *
 * ## 这个文件的核心：**三段之和允许 ≠ 头部总量**
 *
 * 截图实证（`屏幕截图_20261204_112104.png`）：
 *
 *     上下文已用 30%   ~304K / 1M
 *     系统提示词        ~14.8K
 *     工具定义          ~8.7K
 *     对话消息          ~193K
 *                       ─────
 *                       216.5K   ≠ 304K
 *
 * 差额 87.5K。我最初写的「对话消息 = 总量 − 前两者」是为了凑这个差额
 * 编出来的，那会让对话消息虚增 87.5K（193K → 280.5K），
 * 而且**看起来完全正常**。
 *
 * ## 算法照抄 DSH，不自己发明
 *
 *     CHARS_PER_TOKEN = 4
 *     BLOCK_OVERHEAD  = 4
 *     estimate(chars) = chars === 0 ? 0 : ceil(chars / 4) + 4
 */

import { describe, expect, it } from 'vitest';
import {
  BLOCK_OVERHEAD,
  CHARS_PER_TOKEN,
  breakdownTotal,
  conversationChars,
  estimateMessageTokens,
  estimateSystemTokens,
  estimateToolsTokens,
  segmentWidths,
} from '../context';

describe('常量与真实实现一致', () => {
  it('4 字符/token，4 块开销 —— 与 DSH 的 CHARS_PER_TOKEN / BLOCK_OVERHEAD 同值', () => {
    expect(CHARS_PER_TOKEN).toBe(4);
    expect(BLOCK_OVERHEAD).toBe(4);
  });
});

describe('字符数 → token 估算', () => {
  it('0 字符返回 0（不是凭空 4）', () => {
    // "没有系统提示词"就是 0。返回 4 会让没配提示词的会话
    // 显示「~4 tok 系统提示词」——一个不存在的块。
    expect(estimateSystemTokens(0)).toBe(0);
    expect(estimateToolsTokens(0)).toBe(0);
    expect(estimateMessageTokens(0)).toBe(0);
    // 负数同理（防御）
    expect(estimateSystemTokens(-5)).toBe(0);
  });

  it('有内容时 ceil(chars/4) + 4', () => {
    // 26 字符（我们的系统提示词实际长度）→ ceil(26/4) + 4 = 7 + 4 = 11
    expect(estimateSystemTokens(26)).toBe(11);
    // 658 字符（工具 schema 实际长度）→ ceil(658/4) + 4 = 165 + 4 = 169
    expect(estimateToolsTokens(658)).toBe(169);
  });

  it('向上取整，不是四舍五入', () => {
    // 1 字符 → ceil(0.25) = 1，不是 round(0.25) = 0
    expect(estimateMessageTokens(1)).toBe(1 + 4);
    // 5 字符 → ceil(1.25) = 2
    expect(estimateMessageTokens(5)).toBe(2 + 4);
  });

  it('用真实 meta 算出的三段量级合理', () => {
    // 真机 /api/meta: system_prompt_chars=26, tool_schema_chars=658
    const system = estimateSystemTokens(26);
    const tools = estimateToolsTokens(658);
    expect(system).toBe(11);
    expect(tools).toBe(169);
    // 两者都是几百 token 量级 —— 与 1M 窗口比微不足道，符合直觉
    expect(system + tools).toBeLessThan(500);
  });
});

describe('三段之和与归一化', () => {
  const breakdown = { system: 14_800, tools: 8_700, messages: 193_000 };

  it('breakdownTotal 是三段之和', () => {
    expect(breakdownTotal(breakdown)).toBe(216_500);
  });

  it('★ 三段之和 ≠ 头部总量是允许的（截图实证）', () => {
    // 头部 ~304K，三段合计 216.5K
    expect(breakdownTotal(breakdown)).toBeLessThan(304_000);
    // 这个不等式本身就是规格：不该有人在代码里"修正"它
    expect(breakdownTotal(breakdown)).not.toBe(304_000);
  });

  it('进度条宽度按比例归一化，三者之和恰为 percent', () => {
    const widths = segmentWidths(breakdown, 30);
    const sum = widths.reduce((a, s) => a + s.width, 0);
    // 浮点误差容忍
    expect(sum).toBeCloseTo(30, 9);
  });

  it('宽度比例与三段比例一致', () => {
    const widths = segmentWidths(breakdown, 30);
    const byKey = Object.fromEntries(widths.map((w) => [w.key, w.width]));
    // messages 占 193000/216500 = 89.1%
    expect(byKey.messages! / 30).toBeCloseTo(193_000 / 216_500, 5);
    expect(byKey.system! / 30).toBeCloseTo(14_800 / 216_500, 5);
    expect(byKey.tools! / 30).toBeCloseTo(8_700 / 216_500, 5);
  });

  it('某一段为 0 时不产出宽度为 0 的段（DOM 里不该有空 div）', () => {
    const widths = segmentWidths({ system: 100, tools: 0, messages: 200 }, 10);
    expect(widths.map((w) => w.key)).toEqual(['system', 'messages']);
  });

  it('三段全 0 时返回空数组（不除零）', () => {
    expect(segmentWidths({ system: 0, tools: 0, messages: 0 }, 30)).toEqual([]);
  });

  it('percent 为 0 时各段宽度都是 0 → 全部被过滤', () => {
    expect(segmentWidths(breakdown, 0)).toEqual([]);
  });
});

describe('对话消息字符数', () => {
  it('user + assistant + tool 的 content 之和', () => {
    const msgs = [
      { role: 'user', payload: { content: '12345' } }, // 5
      { role: 'assistant', payload: { content: '678' } }, // 3
      { role: 'tool', payload: { content: '90' } }, // 2
    ];
    expect(conversationChars(msgs)).toBe(10);
  });

  it('★ 跳过 system（系统提示词单独算，不重复计）', () => {
    const msgs = [
      { role: 'system', payload: { content: '很长的系统提示词' } },
      { role: 'user', payload: { content: '123' } },
    ];
    expect(conversationChars(msgs)).toBe(3);
  });

  it('content 不是字符串时跳过（多模态/异常数据）', () => {
    const msgs = [
      { role: 'user', payload: { content: null } },
      { role: 'user', payload: {} },
      { role: 'user', payload: { content: '12' } },
    ];
    expect(conversationChars(msgs)).toBe(2);
  });

  it('空数组返回 0', () => {
    expect(conversationChars([])).toBe(0);
  });

  it('★ 不计 reasoning —— 它不进下一轮请求', () => {
    // assistant 的 payload 里只有 content（reasoning 在后端就没进 payload，
    // 见 loop.py 的 to_message()）。这条测试锁的是"不要哪天把 reasoning
    // 塞进 payload 然后被算进上下文"。
    const msgs = [{ role: 'assistant', payload: { content: 'answer' } }];
    expect(conversationChars(msgs)).toBe(6);
    // 即便 payload 里真有个 reasoning 字段，也不该被算
    const withReasoning = [
      { role: 'assistant', payload: { content: 'answer', reasoning: '很长很长的思考过程' } },
    ];
    expect(conversationChars(withReasoning)).toBe(6);
  });
});
