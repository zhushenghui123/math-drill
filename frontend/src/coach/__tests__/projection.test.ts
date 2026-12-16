/**
 * 投影与 Draft 去重的测试。
 *
 * ## 这个文件是前端的 A5 验收
 *
 * 后端刚修过一个 P0：`text_delta` 从来没带 `offset`，导致
 * `(turn, offset)` 去重是 100% 死代码，刷新必叠字。
 *
 * 前端必须**自己也能验证**这件事 —— 不能指望"后端修了所以前端没问题"。
 * 后端那份去重只活在单次 SSE 连接里；前端跨重连保持着上次连接的
 * 半成品文本，所以必须自己也维护一份坐标。
 */

import { describe, expect, it } from 'vitest';
import {
  applyEventToDraft,
  emptyDraft,
  extractToolCalls,
  project,
  type Draft,
} from '../projection';
import type { AgentEvent, Attempt, Message } from '../types';

// ============================================================
// 构造器（helper）
// ============================================================

/**
 * 造一个 Draft，未指定的字段走默认值。
 *
 * ⚠️ 为什么要有它：`Draft` 每加一个字段，手写的字面量就全部报错。
 *    用工厂 + `Partial` 之后，新字段只要在 `emptyDraft()` 里补默认值，
 *    测试一行都不用改。
 */
function draft(over: Partial<Draft> = {}): Draft {
  return { ...emptyDraft(), ...over };
}

let seqCounter = 0;

function msg(partial: Partial<Message> & { role: Message['role'] }): Message {
  seqCounter += 1;
  return {
    id: `m${seqCounter}`,
    seq: partial.seq ?? seqCounter,
    role: partial.role,
    run_id: partial.run_id ?? null,
    payload: partial.payload ?? { role: partial.role, content: '' },
    meta: partial.meta ?? null,
  };
}

function attempt(partial: Partial<Attempt> = {}): Attempt {
  return {
    id: partial.id ?? 'a1',
    run_id: partial.run_id ?? 'r1',
    turn: partial.turn ?? 1,
    ok: partial.ok ?? false,
    category: partial.category ?? 'upstream_timeout',
    detail: partial.detail ?? '超时',
    interrupted: partial.interrupted ?? false,
    after_message_seq: partial.after_message_seq ?? 1,
    created_at: partial.created_at ?? '2026-01-01T00:00:00Z',
  };
}

function ev<K extends AgentEvent['type']>(
  type: K,
  data: unknown,
  seq = 0,
): AgentEvent {
  return { type, seq, data } as AgentEvent;
}

const noCommitted = new Set<number>();

// ============================================================
// A5：Draft 的 (turn, offset) 去重
// ============================================================

describe('A5：text_delta 的 (turn, offset) 去重', () => {
  it('正常追加：offset 递增就累加', () => {
    let d: Draft = draft({ turn: 1, text: '', tools: [], coord: [1, 0] });
    d = applyEventToDraft(d, ev('text_delta', { turn: 1, delta: '你', offset: 1 }), noCommitted);
    d = applyEventToDraft(d, ev('text_delta', { turn: 1, delta: '好', offset: 2 }), noCommitted);
    expect(d.text).toBe('你好');
    expect(d.coord).toEqual([1, 2]);
  });

  it('★ snapshot 已覆盖的 delta 必须丢掉（这就是叠字的根源）', () => {
    // 模拟：客户端刷新，snapshot 说"到 offset 2 为止是「你好」"
    let d: Draft = emptyDraft();
    d = applyEventToDraft(
      d,
      ev('stream_snapshot', { turn: 1, text: '你好', offset: 2 }),
      noCommitted,
    );
    expect(d.text).toBe('你好');

    // 队列里残留的旧 delta 到达（offset 1、2 都 <= 2，必须丢）
    d = applyEventToDraft(d, ev('text_delta', { turn: 1, delta: '你', offset: 1 }), noCommitted);
    d = applyEventToDraft(d, ev('text_delta', { turn: 1, delta: '好', offset: 2 }), noCommitted);
    expect(d.text).toBe('你好'); // ← 若去重坏了，这里会是 '你好你好'

    // 新的 delta 才追加
    d = applyEventToDraft(d, ev('text_delta', { turn: 1, delta: '世', offset: 3 }), noCommitted);
    expect(d.text).toBe('你好世');
  });

  it('★ 只比 offset 不比 turn 会误丢下一轮的文本', () => {
    // Turn 1 已经到 offset 10
    let d: Draft = draft({ turn: 1, text: '一二三四五六七八九十', tools: [], coord: [1, 10] });

    // Turn 2 的第一段：offset 从 1 重新开始
    // 如果只比 offset（1 <= 10）→ 会被误丢！
    d = applyEventToDraft(d, ev('text_delta', { turn: 2, delta: '甲', offset: 1 }), noCommitted);

    expect(d.text).toBe('甲');
    expect(d.turn).toBe(2);
  });

  it('已提交的 turn 的残留 delta 一律丢', () => {
    let d: Draft = draft({ turn: 1, text: '完成', tools: [], coord: [1, 2] });
    const committed = new Set([1]);
    d = applyEventToDraft(d, ev('text_delta', { turn: 1, delta: '残留', offset: 4 }), committed);
    expect(d.text).toBe('完成');
  });

  it('turn_started 重置 offset 为 0 并清空文本', () => {
    let d: Draft = draft({ turn: 1, text: '旧内容', tools: [], coord: [1, 3] });
    d = applyEventToDraft(d, ev('turn_started', { turn: 2 }, 5), noCommitted);
    // 只断言语义上关心的字段 —— 用 `toEqual` 比整个对象会让
    // `Draft` 每加一个字段就误报（reasoning 就是刚加的）
    expect(d.turn).toBe(2);
    expect(d.text).toBe('');
    expect(d.tools).toEqual([]);
    expect(d.coord).toEqual([2, 0]);
    // 新一轮的思考也清空，坐标归到新 turn
    expect(d.reasoning).toBe('');
    expect(d.reasoningCoord).toEqual([2, 0]);
  });
});

// ============================================================
// Draft 工具状态
// ============================================================

describe('Draft：工具事件', () => {
  it('tool_started 追加调用，tool_finished 回填结果', () => {
    let d = emptyDraft();
    d = applyEventToDraft(d, ev('turn_started', { turn: 1 }), noCommitted);
    d = applyEventToDraft(
      d,
      ev('tool_started', { turn: 1, id: 'c1', name: 'echo', arguments: '{"text":"x"}' }),
      noCommitted,
    );
    expect(d.tools).toHaveLength(1);
    expect(d.tools[0]?.call.name).toBe('echo');
    expect(d.tools[0]?.result).toBeUndefined();

    d = applyEventToDraft(
      d,
      ev('tool_finished', {
        turn: 1,
        id: 'c1',
        name: 'echo',
        ok: true,
        output_preview: 'x',
        output_len: 1,
        truncated: false,
      }),
      noCommitted,
    );
    expect(d.tools[0]?.result).toEqual({
      ok: true,
      preview: 'x',
      len: 1,
      truncated: false,
    });
  });

  it('ok=null（未确认）必须原样保留，不能变成 false 或 true', () => {
    let d = emptyDraft();
    d = applyEventToDraft(d, ev('turn_started', { turn: 1 }), noCommitted);
    d = applyEventToDraft(
      d,
      ev('tool_started', { turn: 1, id: 'c1', name: 'slow', arguments: '{}' }),
      noCommitted,
    );
    d = applyEventToDraft(
      d,
      ev('tool_finished', {
        turn: 1,
        id: 'c1',
        name: 'slow',
        ok: null,
        output_preview: '',
        output_len: 0,
        truncated: false,
      }),
      noCommitted,
    );
    // 三态语义：null = 未确认，重试可能重复。渲染层据此不给"重试"按钮。
    expect(d.tools[0]?.result?.ok).toBeNull();
  });
});

// ============================================================
// 投影
// ============================================================

describe('project：折叠与排序', () => {
  it('assistant + tool 合并成一个节点里的 blocks', () => {
    const user = msg({ role: 'user', payload: { role: 'user', content: '问' } });
    const asst = msg({
      role: 'assistant',
      payload: {
        role: 'assistant',
        content: '我查一下',
        tool_calls: [{ id: 'c1', function: { name: 'echo', arguments: '{"text":"x"}' } }],
      },
    });
    const toolMsg = msg({
      role: 'tool',
      payload: { role: 'tool', tool_call_id: 'c1', content: 'x' },
      meta: { ok: true },
    });

    const items = project({ messages: [user, asst, toolMsg], attempts: [], draft: null, activeRunId: null });

    // ⚠️ 关键：tool 消息**不单独成项** —— 三层折叠成两个节点
    expect(items).toHaveLength(2);
    expect(items[0]?.kind).toBe('user');
    expect(items[1]?.kind).toBe('assistant');

    const a = items[1];
    if (a?.kind !== 'assistant') throw new Error('类型不对');
    expect(a.status).toBe('settled');
    expect(a.blocks).toHaveLength(2);
    expect(a.blocks[0]).toEqual({ type: 'text', text: '我查一下' });
    expect(a.blocks[1]).toMatchObject({ type: 'tool', call: { id: 'c1', name: 'echo' } });
    // 工具结果挂上了，且 ok 来自 meta
    expect(a.blocks[1]?.type === 'tool' ? a.blocks[1].result?.ok : undefined).toBe(true);
  });

  it('★ meta=null 的工具结果渲染成未知，不能当成功', () => {
    const asst = msg({
      role: 'assistant',
      payload: {
        role: 'assistant',
        content: '',
        tool_calls: [{ id: 'c1', function: { name: 'echo', arguments: '{}' } }],
      },
    });
    // 旧数据：meta 是 null
    const toolMsg = msg({
      role: 'tool',
      payload: { role: 'tool', tool_call_id: 'c1', content: 'x' },
      meta: null,
    });

    const items = project({ messages: [asst, toolMsg], attempts: [], draft: null, activeRunId: null });
    const a = items[0];
    if (a?.kind !== 'assistant') throw new Error('类型不对');
    // content 为空时不生成 text block，所以 tool 是唯一的 block
    expect(a.blocks).toHaveLength(1);
    const blk = a.blocks[0];
    if (blk?.type !== 'tool') throw new Error('类型不对');
    expect(blk.result?.ok).toBeNull();
    // 明确断言：不能是 true
    expect(blk.result?.ok).not.toBe(true);
  });

  it('★ attempt 的 after_message_seq 是锚点，不是数组下标', () => {
    // 消息 seq = 1,2,3（assistant 折叠成 1 个节点，但占用 3 个 seq）
    const user = msg({ role: 'user', seq: 1, payload: { role: 'user', content: '问' } });
    const asst = msg({
      role: 'assistant',
      seq: 2,
      payload: {
        role: 'assistant',
        content: '',
        tool_calls: [{ id: 'c1', function: { name: 'echo', arguments: '{}' } }],
      },
    });
    const toolMsg = msg({ role: 'tool', seq: 3, payload: { role: 'tool', tool_call_id: 'c1', content: 'x' } });
    const user2 = msg({ role: 'user', seq: 4, payload: { role: 'user', content: '第二问' } });

    // 痕迹锚定在 seq=4 之后
    const a = attempt({ after_message_seq: 4 });

    const items = project({ messages: [user, asst, toolMsg, user2], attempts: [a], draft: null, activeRunId: null });

    // 期望：user(1) → assistant(2) → user(4) → attempt(锚 4)
    expect(items.map((i) => i.kind)).toEqual(['user', 'assistant', 'user', 'attempt']);

    // 如果拿 after_message_seq 当数组下标（4），会越界或插错位置
    expect(items[2]?.kind).toBe('user');
    expect(items[3]?.kind).toBe('attempt');
  });

  it('同一锚点时消息在前、痕迹在后', () => {
    const user = msg({ role: 'user', seq: 1, payload: { role: 'user', content: '问' } });
    const a = attempt({ after_message_seq: 1 });
    const items = project({ messages: [user], attempts: [a], draft: null, activeRunId: null });
    expect(items.map((i) => i.kind)).toEqual(['user', 'attempt']);
  });

  it('悬空的 tool 消息（找不到对应调用）被丢掉', () => {
    const user = msg({ role: 'user', seq: 1, payload: { role: 'user', content: '问' } });
    const orphan = msg({ role: 'tool', seq: 2, payload: { role: 'tool', content: 'x' } });
    const items = project({ messages: [user, orphan], attempts: [], draft: null, activeRunId: null });
    // 只渲染 user，不渲染孤立的工具结果
    expect(items).toHaveLength(1);
    expect(items[0]?.kind).toBe('user');
  });

  it('★ 一轮两个工具调用：结果必须按 tool_call_id 各自归位', () => {
    // 这是真实会踩的坑：如果按 `blocks[last]` 匹配，两条结果都会写到 c2 上，
    // c1 永久悬空、c2 被覆盖 —— 而且不会抛错，界面只是安静地显示错。
    const asst = msg({
      role: 'assistant',
      seq: 1,
      payload: {
        role: 'assistant',
        content: '',
        tool_calls: [
          { id: 'c1', function: { name: 'echo', arguments: '{"text":"a"}' } },
          { id: 'c2', function: { name: 'slow', arguments: '{"ms":1}' } },
        ],
      },
    });
    // ⚠️ 故意让结果**乱序到达**（c2 先、c1 后）—— 后端顺序执行不保证，
    //    这里锁死"顺序不影响归位"。
    const r2 = msg({
      role: 'tool',
      seq: 2,
      payload: { role: 'tool', tool_call_id: 'c2', content: 'slow-result' },
      meta: { ok: true },
    });
    const r1 = msg({
      role: 'tool',
      seq: 3,
      payload: { role: 'tool', tool_call_id: 'c1', content: 'echo-result' },
      meta: { ok: false },
    });

    const items = project({ messages: [asst, r2, r1], attempts: [], draft: null, activeRunId: null });
    expect(items).toHaveLength(1);
    const a = items[0];
    if (a?.kind !== 'assistant') throw new Error('类型不对');
    expect(a.blocks).toHaveLength(2);

    const [b0, b1] = a.blocks;
    if (b0?.type !== 'tool' || b1?.type !== 'tool') throw new Error('类型不对');

    // 各自拿到自己的结果，没有被覆盖
    expect(b0.call.id).toBe('c1');
    expect(b0.result).toEqual({ ok: false, preview: 'echo-result', len: 11, truncated: false });
    expect(b1.call.id).toBe('c2');
    expect(b1.result).toEqual({ ok: true, preview: 'slow-result', len: 11, truncated: false });
  });

  it('★ 结果消息的 tool_call_id 对不上任何调用时，不许回退写最后一个 block', () => {
    // 回退到 blocks[last] 会让"未知来源的结果"污染无辜的工具卡片。
    const asst = msg({
      role: 'assistant',
      seq: 1,
      payload: {
        role: 'assistant',
        content: '',
        tool_calls: [{ id: 'c1', function: { name: 'echo', arguments: '{}' } }],
      },
    });
    const stray = msg({
      role: 'tool',
      seq: 2,
      payload: { role: 'tool', tool_call_id: 'c999', content: '别人的结果' },
      meta: { ok: true },
    });

    const items = project({ messages: [asst, stray], attempts: [], draft: null, activeRunId: null });
    const a = items[0];
    if (a?.kind !== 'assistant') throw new Error('类型不对');
    const blk = a.blocks[0];
    if (blk?.type !== 'tool') throw new Error('类型不对');
    // c1 依然没有结果 —— 而不是错拿了 c999 的结果
    expect(blk.result).toBeUndefined();
  });
});

describe('project：流式与落库的结构一致性', () => {
  it('★ 流式节点和落库节点是**同一种** kind，只有 status 不同', () => {
    const user = msg({ role: 'user', seq: 1, payload: { role: 'user', content: '问' } });

    // 流式中
    const streaming = project({
      messages: [user],
      attempts: [],
      draft: draft({ turn: 1, text: '回答中', tools: [], coord: [1, 3] }),
      activeRunId: null,
    });
    expect(streaming[1]?.kind).toBe('assistant');
    if (streaming[1]?.kind !== 'assistant') throw new Error('类型不对');
    expect(streaming[1].status).toBe('streaming');

    // 落库后
    const asst = msg({ role: 'assistant', seq: 2, payload: { role: 'assistant', content: '回答中' } });
    const settled = project({ messages: [user, asst], attempts: [], draft: null, activeRunId: null });
    expect(settled[1]?.kind).toBe('assistant');
    if (settled[1]?.kind !== 'assistant') throw new Error('类型不对');
    expect(settled[1].status).toBe('settled');

    // ⚠️ 这是核心：两者的 kind 和 blocks 形状完全一致，
    //    **不存在 kind:'streaming' 这种特例** —— 否则必然会写出两套 UI。
    expect(settled[1].blocks[0]).toEqual(streaming[1].blocks[0]);
  });
});

describe('extractToolCalls', () => {
  it('抽出 id / name / arguments，arguments 保持原始字符串', () => {
    const calls = extractToolCalls({
      tool_calls: [
        { id: 'c1', function: { name: 'echo', arguments: '{"text":"你好"}' } },
        { id: 'c2', function: { name: 'slow', arguments: '{"seconds":1}' } },
      ],
    });
    expect(calls).toEqual([
      { id: 'c1', name: 'echo', arguments: '{"text":"你好"}' },
      { id: 'c2', name: 'slow', arguments: '{"seconds":1}' },
    ]);
  });

  it('畸形输入返回空数组，不抛', () => {
    expect(extractToolCalls({})).toEqual([]);
    expect(extractToolCalls({ tool_calls: 'nope' })).toEqual([]);
    expect(extractToolCalls({ tool_calls: [null, 42, {}] })).toEqual([]);
  });
});

// ============================================================
// 思考过程（reasoning）
// ============================================================

describe('Draft：思考过程', () => {
  it('reasoning_delta 追加，与 text 各走各的', () => {
    let d = draft({ turn: 1 });
    d = applyEventToDraft(d, ev('reasoning_delta', { turn: 1, delta: '先算', offset: 2 }, 0), noCommitted);
    d = applyEventToDraft(d, ev('reasoning_delta', { turn: 1, delta: '乘法', offset: 4 }, 0), noCommitted);
    d = applyEventToDraft(d, ev('text_delta', { turn: 1, delta: '答案是', offset: 3 }, 0), noCommitted);

    expect(d.reasoning).toBe('先算乘法');
    expect(d.text).toBe('答案是');
    // 两套坐标互不干扰
    expect(d.reasoningCoord).toEqual([1, 4]);
    expect(d.coord).toEqual([1, 3]);
  });

  it('★ reasoning 的 offset 与 text 的 offset 不能混比', () => {
    // 这是最容易错的地方：两套计数完全独立。
    // reasoning 已经到 offset=10，此时来一条 text_delta(offset=3) ——
    // 如果用同一个 coord 比较，(1,3) <= (1,10) 会把正常文本误丢。
    let d = draft({ turn: 1 });
    d = applyEventToDraft(
      d,
      ev('reasoning_delta', { turn: 1, delta: '0123456789', offset: 10 }, 0),
      noCommitted,
    );
    d = applyEventToDraft(d, ev('text_delta', { turn: 1, delta: '正文', offset: 2 }, 0), noCommitted);

    expect(d.text).toBe('正文');
    expect(d.reasoning).toBe('0123456789');
  });

  it('reasoning 重复坐标被丢弃（重连重放幂等）', () => {
    let d = draft({ turn: 1 });
    d = applyEventToDraft(d, ev('reasoning_delta', { turn: 1, delta: 'abc', offset: 3 }, 0), noCommitted);
    // 同一条重放
    d = applyEventToDraft(d, ev('reasoning_delta', { turn: 1, delta: 'abc', offset: 3 }, 0), noCommitted);
    expect(d.reasoning).toBe('abc');
  });

  it('正文开始后思考过程仍然保留（不清空）', () => {
    let d = draft({ turn: 1 });
    d = applyEventToDraft(d, ev('reasoning_delta', { turn: 1, delta: '想', offset: 1 }, 0), noCommitted);
    d = applyEventToDraft(d, ev('text_delta', { turn: 1, delta: '答', offset: 1 }, 0), noCommitted);
    expect(d.reasoning).toBe('想');
    expect(d.text).toBe('答');
  });

  it('投影把 reasoning 带到 TimelineItem 上', () => {
    const items = project({
      messages: [],
      attempts: [],
      draft: draft({ turn: 1, reasoning: '思考中', reasoningCoord: [1, 3] }),
      activeRunId: null,
    });
    const a = items[0];
    if (a?.kind !== 'assistant') throw new Error('类型不对');
    expect(a.status).toBe('streaming');
    expect(a.reasoning).toBe('思考中');
  });

  it('没有 reasoning 时不挂这个字段（避免下游空字符串分支）', () => {
    const items = project({ messages: [], attempts: [], draft: draft({ turn: 1 }), activeRunId: null });
    const a = items[0];
    if (a?.kind !== 'assistant') throw new Error('类型不对');
    expect(a.reasoning).toBeUndefined();
  });
});

// ============================================================
// P1-7a：stream_snapshot 必须带 reasoning（刷新不丢推理内容）
// ============================================================

describe('P1-7a：stream_snapshot 里的 reasoning', () => {
  it('★ 纯思考阶段刷新：reasoning 从快照里回来（以前会整段丢）', () => {
    let d: Draft = emptyDraft();
    d = applyEventToDraft(
      d,
      ev('stream_snapshot', {
        turn: 1,
        text: '',
        offset: 0,
        reasoning: '我在想这道题的思路',
        reasoning_offset: 10,
      }),
      noCommitted,
    );
    expect(d.reasoning).toBe('我在想这道题的思路');
    expect(d.reasoningCoord).toEqual([1, 10]);
    expect(d.text).toBe('');
  });

  it('★ 快照覆盖 reasoning（不是追加）', () => {
    let d: Draft = draft({ turn: 1, text: '', tools: [], coord: [1, 0] });
    d = { ...d, reasoning: '旧的推理', reasoningCoord: [1, 4] };
    d = applyEventToDraft(
      d,
      ev('stream_snapshot', {
        turn: 1,
        text: '正文',
        offset: 2,
        reasoning: '新的推理',
        reasoning_offset: 4,
      }),
      noCommitted,
    );
    expect(d.reasoning).toBe('新的推理');
    // 快照之后的旧 reasoning_delta 必须被丢掉（坐标 <= 快照给的坐标）
    d = applyEventToDraft(
      d,
      ev('reasoning_delta', { turn: 1, delta: '残', offset: 3 }),
      noCommitted,
    );
    expect(d.reasoning).toBe('新的推理');
  });

  it('缺 reasoning 两个键时退化成空串（兼容旧服务端事件）', () => {
    let d: Draft = emptyDraft();
    d = applyEventToDraft(
      d,
      ev('stream_snapshot', { turn: 1, text: '你好', offset: 2 }),
      noCommitted,
    );
    expect(d.text).toBe('你好');
    expect(d.reasoning).toBe('');
  });
});

// ============================================================
// S3：tool_finished 的三种"没有前置 tool_started"路径
// ============================================================
//
// 参数校验失败 / 硬护栏拦截 / **用户点拒绝** —— 这三条路径后端的
// `loop.py` 是直接发 `tool_finished(started=false, arguments=…)`，
// 从来没有 `tool_started`。旧实现只 `map` draft.tools 里的条目，
// 找不到就**什么都不做** ⇒ 这次调用在时间线上彻底消失。

describe('S3：tool_finished 找不到前置 tool_started 时必须追加一条', () => {
  it('★ 用户拒绝（无 tool_started）→ 时间线上必须留下这条调用', () => {
    let d = emptyDraft();
    d = applyEventToDraft(d, ev('turn_started', { turn: 1 }), noCommitted);
    // 注意：没有 tool_started
    d = applyEventToDraft(
      d,
      ev('tool_finished', {
        turn: 1,
        id: 'c_refused',
        name: 'math_drill_write_plan',
        arguments: '{"items":[{"qid":"s0014"}]}',
        started: false,
        ok: false,
        output_preview: '用户拒绝了这次调用',
        output_len: 9,
        truncated: false,
      }),
      noCommitted,
    );

    expect(d.tools).toHaveLength(1);
    expect(d.tools[0]?.call.id).toBe('c_refused');
    expect(d.tools[0]?.call.name).toBe('math_drill_write_plan');
    // 参数从 tool_finished 的 `arguments` 来（前端没有别的来源）
    expect(d.tools[0]?.call.arguments).toBe('{"items":[{"qid":"s0014"}]}');
    expect(d.tools[0]?.result?.ok).toBe(false);
    expect(d.tools[0]?.result?.started).toBe(false);
  });

  it('缺 arguments 时给一个空对象串（不把 "undefined" 摆给用户看）', () => {
    let d = emptyDraft();
    d = applyEventToDraft(
      d,
      ev('tool_finished', {
        turn: 1,
        id: 'c1',
        name: 'x',
        ok: false,
        output_preview: '',
        output_len: 0,
        truncated: false,
      }),
      noCommitted,
    );
    expect(d.tools[0]?.call.arguments).toBe('{}');
  });

  it('已有前置 tool_started 时不重复追加（map 回填，不是再 push 一条）', () => {
    let d = emptyDraft();
    d = applyEventToDraft(
      d,
      ev('tool_started', { turn: 1, id: 'c1', name: 'echo', arguments: '{"a":1}' }),
      noCommitted,
    );
    const argsFromStart = d.tools[0]?.call.arguments;
    d = applyEventToDraft(
      d,
      ev('tool_finished', {
        turn: 1,
        id: 'c1',
        name: 'echo',
        arguments: '{"a":2}',
        started: true,
        ok: true,
        output_preview: 'y',
        output_len: 1,
        truncated: false,
      }),
      noCommitted,
    );
    expect(d.tools).toHaveLength(1);
    // tool_started 的 arguments 是那一刻的真相，不被 finished 覆盖
    expect(d.tools[0]?.call.arguments).toBe(argsFromStart);
  });

  it('model_output_truncated / duration_ms 被兼容（不炸、不丢其余字段）', () => {
    let d = emptyDraft();
    d = applyEventToDraft(
      d,
      ev('tool_started', { turn: 1, id: 'c1', name: 'read', arguments: '{}' }),
      noCommitted,
    );
    d = applyEventToDraft(
      d,
      ev('tool_finished', {
        turn: 1,
        id: 'c1',
        name: 'read',
        ok: true,
        output_preview: '头部…',
        output_len: 999999,
        truncated: true,
        model_output_truncated: true,
        duration_ms: 1234,
        started: true,
      }),
      noCommitted,
    );
    const r = d.tools[0]?.result;
    expect(r?.ok).toBe(true);
    expect(r?.preview).toBe('头部…');
    expect(r?.len).toBe(999999);
    expect(r?.truncated).toBe(true);
    expect(r?.durationMs).toBe(1234);
  });
});

describe('S3：落库消息把 meta.approval 透传到 ToolResult', () => {
  function assistantWithCall(): Message {
    return msg({
      role: 'assistant',
      payload: {
        role: 'assistant',
        content: '',
        tool_calls: [{ id: 'c1', function: { name: 'math_drill_write_plan', arguments: '{}' } }],
      },
    });
  }

  it('meta.approval = rejected → result.approval = rejected（刷新页面也在）', () => {
    const toolMsg = msg({
      role: 'tool',
      payload: { role: 'tool', tool_call_id: 'c1', content: '用户拒绝了这次调用' },
      meta: { ok: false, duration_ms: 0, approval: 'rejected' },
    });
    const items = project({
      messages: [assistantWithCall(), toolMsg],
      attempts: [],
      draft: null,
      activeRunId: null,
    });
    const a = items[0];
    if (a?.kind !== 'assistant') throw new Error('类型不对');
    const blk = a.blocks[0];
    if (blk?.type !== 'tool') throw new Error('类型不对');
    expect(blk.result?.approval).toBe('rejected');
  });

  it('meta.approval = allowed-once → result.approval = allowed-once', () => {
    const toolMsg = msg({
      role: 'tool',
      payload: { role: 'tool', tool_call_id: 'c1', content: 'ok' },
      meta: { ok: true, duration_ms: 5, approval: 'allowed-once' },
    });
    const items = project({
      messages: [assistantWithCall(), toolMsg],
      attempts: [],
      draft: null,
      activeRunId: null,
    });
    const a = items[0];
    if (a?.kind !== 'assistant') throw new Error('类型不对');
    const blk = a.blocks[0];
    if (blk?.type !== 'tool') throw new Error('类型不对');
    expect(blk.result?.approval).toBe('allowed-once');
  });

  it('没走过审批的工具**不带**这个字段（undefined，不是 null）', () => {
    const toolMsg = msg({
      role: 'tool',
      payload: { role: 'tool', tool_call_id: 'c1', content: 'ok' },
      meta: { ok: true, duration_ms: 5 },
    });
    const items = project({
      messages: [assistantWithCall(), toolMsg],
      attempts: [],
      draft: null,
      activeRunId: null,
    });
    const a = items[0];
    if (a?.kind !== 'assistant') throw new Error('类型不对');
    const blk = a.blocks[0];
    if (blk?.type !== 'tool') throw new Error('类型不对');
    expect(blk.result?.approval).toBeUndefined();
    expect('approval' in (blk.result ?? {})).toBe(false);
  });
});

describe('S3 尾项：model_output_truncated 透传', () => {
  it('★ tool_finished 带 model_output_truncated=true → ToolResult.modelOutputTruncated', () => {
    let d = emptyDraft();
    d = applyEventToDraft(d, ev('tool_started', { turn: 1, id: 'c1', name: 'read', arguments: '{}' }), noCommitted);
    d = applyEventToDraft(
      d,
      ev('tool_finished', {
        turn: 1,
        id: 'c1',
        name: 'read',
        ok: true,
        output_preview: 'x',
        output_len: 99999,
        truncated: true,
        model_output_truncated: true,
      }),
      noCommitted,
    );
    expect(d.tools[0]?.result?.modelOutputTruncated).toBe(true);
  });

  it('没给这个字段时是 undefined（不是 false）', () => {
    let d = emptyDraft();
    d = applyEventToDraft(
      d,
      ev('tool_finished', {
        turn: 1,
        id: 'c1',
        name: 'echo',
        ok: true,
        output_preview: 'x',
        output_len: 1,
        truncated: false,
      }),
      noCommitted,
    );
    expect(d.tools[0]?.result?.modelOutputTruncated).toBeUndefined();
  });
});
