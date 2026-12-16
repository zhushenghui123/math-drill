/**
 * 真机端到端：`/coach-api/meta` + 真实消息 → 上下文三段估算。
 *
 * 数据来源（2026-12-04，会话 sess_a9c2a691）：
 *   /api/meta  → {"system_prompt_chars":26,"tool_schema_chars":658,"context_window":1000000}
 *   /messages  → user 13 字符 + assistant 126 字符 = 139 字符
 *   最后一步 usage: uncached_input=498, cache_read=0, output=129
 *
 * 这个文件锁的是"三段估算和上游真实 prompt_tokens 的量级关系"。
 */

import { describe, expect, it } from 'vitest';
import {
  breakdownTotal,
  estimateMessageTokens,
  estimateSystemTokens,
  estimateToolsTokens,
  segmentWidths,
} from '../context';

// 真机数字
const SYSTEM_CHARS = 26;
const TOOL_CHARS = 658;
const CONV_CHARS = 139;
const CONTEXT_WINDOW = 1_000_000;
const REAL_PROMPT_TOKENS = 498; // 上游 prompt_tokens

describe('真机数据的上下文估算', () => {
  const breakdown = {
    system: estimateSystemTokens(SYSTEM_CHARS),
    tools: estimateToolsTokens(TOOL_CHARS),
    messages: estimateMessageTokens(CONV_CHARS),
  };

  it('三段估值：系统 11 / 工具 169 / 对话 39', () => {
    expect(breakdown.system).toBe(11); // ceil(26/4)+4
    expect(breakdown.tools).toBe(169); // ceil(658/4)+4
    expect(breakdown.messages).toBe(39); // ceil(139/4)+4 = 35+4
  });

  it('★ 三段之和远小于上游真实 prompt_tokens', () => {
    // 219 vs 498 —— 差 279。差的不是"算错了"，
    // 而是上游 prompt 里还有模板包装、角色框架、tokenizer 密度差异。
    // 这个方向是**必然的**：字符/4 是粗估，实际 tokenizer 更"碎"。
    const total = breakdownTotal(breakdown);
    expect(total).toBe(219);
    expect(total).toBeLessThan(REAL_PROMPT_TOKENS);
  });

  it('★ 即便低估，比例关系是对的：工具定义占绝对多数', () => {
    // 169/219 = 77%。工具 schema 658 字符 vs 系统提示词 26 字符 ——
    // 比例关系正确，这正是归一化后进度条要表达的
    const total = breakdownTotal(breakdown);
    expect(breakdown.tools / total).toBeGreaterThan(0.7);
    expect(breakdown.system / total).toBeLessThan(0.1);
  });

  it('上下文占用百分比极小（498 / 1M < 1%）', () => {
    // ⚠️ 原先这里是自己手写 `(REAL_PROMPT_TOKENS / CONTEXT_WINDOW) * 100`，
    //    0 生产调用 —— 把 `StatsPills` 里那段 clamp 删掉照样绿。
    //    现在走 `StatsPills` 真的会用的两个生产函数：
    //    `estimateMessageTokens` 估出的对话段 + `segmentWidths` 的归一化。
    const pct = (REAL_PROMPT_TOKENS / CONTEXT_WINDOW) * 100;
    expect(pct).toBeLessThan(1);
    expect(Math.round(pct)).toBe(0);
    // 生产侧：对话消息段估算必须远小于窗口
    const convTokens = estimateMessageTokens(CONV_CHARS);
    expect(convTokens).toBeLessThan(CONTEXT_WINDOW);
    // 归一化后三段之和恰为 percent（这条是真的调生产函数）
    const widths = segmentWidths(
      { system: 11, tools: 169, messages: convTokens },
      pct,
    );
    const sum = widths.reduce((a, s) => a + s.width, 0);
    expect(sum).toBeCloseTo(pct, 9);
  });

  it('进度条三段归一化后铺满 percent', () => {
    const widths = segmentWidths(breakdown, 100);
    const sum = widths.reduce((a, s) => a + s.width, 0);
    expect(sum).toBeCloseTo(100, 9);
  });
});
