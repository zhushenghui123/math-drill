// @vitest-environment node
/**
 * 「本轮用量」的聚合逻辑。
 *
 * ## 这组测试守的是一个口径错误
 *
 * 面板原先挂在每条 assistant 消息上，一次 4 步工具调用出 4 个「本轮用量」，
 * 每个只含一步的成本。现在只挂在轮的末步，数据由这里聚合。
 *
 * ## 每个断言都对应一个"改坏了也不会报错"的路径
 *
 * | 改坏什么 | 症状 |
 * |---------|------|
 * | 末步判定漏了 run_id 为 null 的情况 | 两条无关旧消息粘成一轮，token 相加 |
 * | 首 token 取最后一步 | 4 步 25 秒的轮显示「首 token 3 秒」 |
 * | tool_ms 不加进总用时 | 工具跑 8 秒，总用时只显示模型那 2 秒 |
 * | reasoning 的 null 语义丢失 | "上游从没报过推理"显示成「其中推理 0」 |
 * | 区间往前走到"上一个 user" | attempt 插在中间时段的步被漏掉 |
 */

import { describe, expect, it } from 'vitest';
import { aggregateTurnSteps, collectTurnSteps } from '../turnUsage';
import { project, type TimelineItem } from '../projection';
import type { Message, MessageMeta, MessageUsage } from '../types';

type AssistantItem = Extract<TimelineItem, { kind: 'assistant' }>;

function usage(over: Partial<MessageUsage> = {}): MessageUsage {
  return {
    uncached_input: 0,
    cache_read: 0,
    cache_write: 0,
    output: 0,
    reasoning: null,
    prompt_total: null,
    billing_source: 'go',
    model: 'm',
    ...over,
  };
}

function assistantItem(
  over: Partial<AssistantItem> & { key: string },
): AssistantItem {
  return {
    kind: 'assistant',
    status: 'settled',
    turn: 0,
    blocks: [],
    msgId: over.key,
    runId: 'run-1',
    turnEnd: true,
    ...over,
  } as AssistantItem;
}

function msg(
  id: string,
  seq: number,
  role: Message['role'],
  payload: Record<string, unknown>,
  meta: MessageMeta | null = null,
  runId: string | null = 'run-1',
): Message {
  return { id, seq, role, run_id: runId, payload, meta };
}

// ============================================================
// 聚合
// ============================================================

describe('aggregateTurnSteps', () => {
  it('★ 多步 token 相加（3 步各 100 output → 300）', () => {
    const agg = aggregateTurnSteps([
      assistantItem({ key: 'a', usage: usage({ output: 100 }), timing: { llm_ms: 10 } }),
      assistantItem({ key: 'b', usage: usage({ output: 100 }), timing: { llm_ms: 10 } }),
      assistantItem({ key: 'c', usage: usage({ output: 100 }), timing: { llm_ms: 10 } }),
    ]);
    expect(agg.usage?.output).toBe(300);
    expect(agg.stepsWithUsage).toBe(3);
    expect(agg.steps).toBe(3);
  });

  it('★ 首 token 取第 1 个有值的步，不是最后一步', () => {
    // 变异验证：把取值改成"最后一步的 ttft"会得到 3000，断言变红。
    const agg = aggregateTurnSteps([
      assistantItem({ key: 'a', usage: usage(), timing: { llm_ms: 900, ttft_ms: 400 } }),
      assistantItem({ key: 'b', usage: usage(), timing: { llm_ms: 900, ttft_ms: 3_000 } }),
    ]);
    expect(agg.timing?.ttft_ms).toBe(400);
  });

  it('★ 第 1 步没有 ttft 时，往后找第一个有值的', () => {
    // 空回复的步没有 ttft（上游一个增量都没发）—— 不能因此整个面板不显示首 token。
    const agg = aggregateTurnSteps([
      assistantItem({ key: 'a', usage: usage(), timing: { llm_ms: 100 } }),
      assistantItem({ key: 'b', usage: usage(), timing: { llm_ms: 900, ttft_ms: 700 } }),
    ]);
    expect(agg.timing?.ttft_ms).toBe(700);
  });

  it('★ llm_ms 是各步之和', () => {
    const agg = aggregateTurnSteps([
      assistantItem({ key: 'a', usage: usage(), timing: { llm_ms: 1_000 } }),
      assistantItem({ key: 'b', usage: usage(), timing: { llm_ms: 2_000 } }),
      assistantItem({ key: 'c', usage: usage(), timing: { llm_ms: 3_000 } }),
    ]);
    expect(agg.timing?.llm_ms).toBe(6_000);
  });

  it('★ 工具耗时被聚合进来（它不在 llm_ms 里）', () => {
    const agg = aggregateTurnSteps([
      assistantItem({
        key: 'a',
        usage: usage(),
        timing: { llm_ms: 1_000 },
        blocks: [
          { type: 'tool', call: { id: 't1', name: 'bash', arguments: '{}' }, result: { ok: true, preview: '', len: 0, truncated: false, durationMs: 4_000 } },
          { type: 'tool', call: { id: 't2', name: 'bash', arguments: '{}' }, result: { ok: true, preview: '', len: 0, truncated: false, durationMs: 5_000 } },
        ],
      }),
    ]);
    expect(agg.timing?.tool_ms).toBe(9_000);
    // ⚠️ llm_ms 不受影响 —— 那是模型时间
    expect(agg.timing?.llm_ms).toBe(1_000);
  });

  it('★ 工具没跑完（result 缺失）时不加并不存在的耗时', () => {
    const agg = aggregateTurnSteps([
      assistantItem({
        key: 'a',
        usage: usage(),
        timing: { llm_ms: 1_000 },
        blocks: [{ type: 'tool', call: { id: 't1', name: 'bash', arguments: '{}' } }],
      }),
    ]);
    expect(agg.timing?.tool_ms).toBeUndefined();
  });

  it('★ reasoning 的 null 语义：全都没报 → 仍是 null（不是 0）', () => {
    const agg = aggregateTurnSteps([
      assistantItem({ key: 'a', usage: usage({ reasoning: null }) }),
      assistantItem({ key: 'b', usage: usage({ reasoning: null }) }),
    ]);
    expect(agg.usage?.reasoning).toBeNull();
  });

  it('★ reasoning：有一步报了数字就累加', () => {
    const agg = aggregateTurnSteps([
      assistantItem({ key: 'a', usage: usage({ reasoning: null }) }),
      assistantItem({ key: 'b', usage: usage({ reasoning: 50 }) }),
      assistantItem({ key: 'c', usage: usage({ reasoning: 30 }) }),
    ]);
    expect(agg.usage?.reasoning).toBe(80);
  });

  it('★★ TPS 分子分母成对：只有 decode 没 output 的步，它的 decode 也不能计入分母', () => {
    // ⚠️⚠️ 这条断言方向被我写反过一次，外审抓出来的。
    //
    //     我原先断言 `decode_ms === 1500`（把第 1 步的 1000ms 也算进去），
    //     并在注释里替错误结果辩护："200 / 1.5s = 133 tok/s"。
    //     那个 133 是**凭空造出来的速度**：第 1 步根本没有 output 可言，
    //     拿它的解码时长去除第 2 步的 token，两个数来自不同的步。
    //
    //     正确的是 200 / 0.5s = 400 tok/s —— 只有第 2 步的 decode 计入分母。
    //     这和 `stats.ts` 的 `deriveStats` 是同一条纪律（我在那里修过一遍）。
    const agg = aggregateTurnSteps([
      // 只有 timing（decode 1000ms），没有 usage
      assistantItem({ key: 'a', timing: { llm_ms: 1_200, decode_ms: 1_000 } }),
      // 两者都有
      assistantItem({
        key: 'b',
        usage: usage({ output: 200 }),
        timing: { llm_ms: 1_000, decode_ms: 500 },
      }),
    ]);
    expect(agg.timing?.decode_ms).toBe(500);
    expect(agg.timing?.output_tokens).toBe(200);
    // 由聚合结果直接算出的速度，必须是 400 而不是 133
    expect((agg.timing!.output_tokens! / agg.timing!.decode_ms!) * 1000).toBe(400);
  });

  it('★★ 有 output 但没 decode 的步，它的 output 也不能计入分子', () => {
    // 反面同样要守：分子不能比配得上分母的那部分大。
    const agg = aggregateTurnSteps([
      assistantItem({ key: 'a', usage: usage({ output: 999 }) }), // 没有 timing
      assistantItem({ key: 'b', usage: usage({ output: 100 }), timing: { llm_ms: 1_000, decode_ms: 250 } }),
    ]);
    expect(agg.timing?.output_tokens).toBe(100);
    expect(agg.timing?.decode_ms).toBe(250);
  });

  it('★ 一步都没有 usage → usage 为 null（面板不渲染）', () => {
    const agg = aggregateTurnSteps([
      assistantItem({ key: 'a', timing: { llm_ms: 100 } }),
      assistantItem({ key: 'b', timing: { llm_ms: 100 } }),
    ]);
    expect(agg.usage).toBeNull();
    expect(agg.stepsWithUsage).toBe(0);
    expect(agg.steps).toBe(2);
  });

  it('★ 一步都没有 timing → timing 为 undefined（不凭空画 0秒）', () => {
    const agg = aggregateTurnSteps([assistantItem({ key: 'a', usage: usage({ output: 5 }) })]);
    expect(agg.timing).toBeUndefined();
    expect(agg.usage?.output).toBe(5);
  });

  it('★ 计费来源取最后报过的（中途切线路以最新为准）', () => {
    const agg = aggregateTurnSteps([
      assistantItem({ key: 'a', usage: usage({ billing_source: 'go' }) }),
      assistantItem({ key: 'b', usage: usage({ billing_source: 'payg' }) }),
      // `null` 不覆盖已看到的值
      assistantItem({ key: 'c', usage: usage({ billing_source: null }) }),
    ]);
    expect(agg.billingSource).toBe('payg');
  });

  it('空数组不炸，返回"没有数据"', () => {
    const agg = aggregateTurnSteps([]);
    expect(agg.usage).toBeNull();
    expect(agg.timing).toBeUndefined();
    expect(agg.steps).toBe(0);
  });

  it('★ uncached/cache_read/cache_write 三桶都累加（漏一桶不报错只偏小）', () => {
    const agg = aggregateTurnSteps([
      assistantItem({ key: 'a', usage: usage({ uncached_input: 10, cache_read: 100, cache_write: 1_000, output: 5 }) }),
      assistantItem({ key: 'b', usage: usage({ uncached_input: 20, cache_read: 200, cache_write: 2_000, output: 6 }) }),
    ]);
    expect(agg.usage?.uncached_input).toBe(30);
    expect(agg.usage?.cache_read).toBe(300);
    expect(agg.usage?.cache_write).toBe(3_000);
    expect(agg.usage?.output).toBe(11);
  });
});

// ============================================================
// 区间划定（靠投影的 turnEnd）
// ============================================================

describe('collectTurnSteps + turnEnd', () => {
  it('★ 4 步工具调用 → 只有最后一步 turnEnd，前面都不算', () => {
    const messages: Message[] = [
      msg('u1', 1, 'user', { content: '你好' }),
      msg('a1', 2, 'assistant', { content: '', tool_calls: [{ id: 't1', function: { name: 'x', arguments: '{}' } }] }),
      msg('t1', 3, 'tool', { content: 'ok', tool_call_id: 't1' }),
      msg('a2', 4, 'assistant', { content: '', tool_calls: [{ id: 't2', function: { name: 'x', arguments: '{}' } }] }),
      msg('t2', 5, 'tool', { content: 'ok', tool_call_id: 't2' }),
      msg('a3', 6, 'assistant', { content: '答案' }),
    ];
    const items = project({ messages, attempts: [], draft: null, activeRunId: null });
    const assistants = items.filter((i): i is AssistantItem => i.kind === 'assistant');
    expect(assistants.length).toBe(3);
    // 变异验证：把 markTurnEnds 的规则 2 删掉会让 a1/a2 也变成 true。
    expect(assistants.map((a) => a.turnEnd)).toEqual([false, false, true]);

    // 末步的聚合必须含全部 3 步
    const last = items.indexOf(assistants[2]!);
    const steps = collectTurnSteps(items, last);
    expect(steps.length).toBe(3);
  });

  it('★ 两条独立轮（不同 run_id）都是各自的末步', () => {
    const messages: Message[] = [
      msg('a1', 1, 'assistant', { content: 'x' }, null, 'run-1'),
      msg('a2', 2, 'assistant', { content: 'y' }, null, 'run-2'),
    ];
    const items = project({ messages, attempts: [], draft: null, activeRunId: null });
    const assistants = items.filter((i): i is AssistantItem => i.kind === 'assistant');
    expect(assistants.map((a) => a.turnEnd)).toEqual([true, true]);
  });

  it('★ run_id 为 null 的两条**不能**粘成一轮（null === null 陷阱）', () => {
    // 变异验证：把 `item.runId !== null &&` 删掉，这两条会被判成同一轮，
    // turnEnd 变成 [false, true]，第 1 条的面板消失、第 2 条显示两者之和。
    const messages: Message[] = [
      msg('a1', 1, 'assistant', { content: '', tool_calls: [{ id: 't1', function: { name: 'x', arguments: '{}' } }] }, null, null),
      msg('a2', 2, 'assistant', { content: 'z' }, null, null),
    ];
    const items = project({ messages, attempts: [], draft: null, activeRunId: null });
    const assistants = items.filter((i): i is AssistantItem => i.kind === 'assistant');
    expect(assistants.map((a) => a.turnEnd)).toEqual([true, true]);

    // 顺着看：末步的聚合只含自己一步
    const last = items.indexOf(assistants[1]!);
    expect(collectTurnSteps(items, last).length).toBe(1);
  });

  /*
   * ══════════════════════════════════════════════════════════════
   * 抑制规则：外审把 `hasDraft` 判据整个否掉了，这里是修正后的行为
   * ══════════════════════════════════════════════════════════════
   *
   * 我原先写的是"`draft !== null` 时，倒找第一条 settled assistant 置 false"。
   * 外审给了两个可复现的反例，我自己复现确认都成立：
   *
   *   · 每轮新提问都会误伤**上一轮**（上一轮的面板消失再弹回，
   *     而且展开态因为重挂被清掉）
   *   · 多步之间 `message_committed` 同步清 draft、`turn_started` 等下一帧
   *     rAF 才 flush，那个空窗里 `draft === null`，抑制不生效，照样闪
   *
   * 现在判据是 `activeRunId` + `hasToolCalls`。下面四条各自锁住一个方向。
   */

  it('★ 当前 Run 的末步发过工具调用 → 不算末步（第 2 步还没落库）', () => {
    const messages: Message[] = [
      msg('a1', 1, 'assistant', { content: '', tool_calls: [{ id: 't1', function: { name: 'x', arguments: '{}' } }] }),
    ];
    // 注意 `msg()` 默认 runId='run-1'，下面 activeRunId 必须与它一致 ——
    // 否则 `isLiveMember` 判 false，这条会退化成"普通末步"。

    const items = project({
      messages,
      attempts: [],
      draft: {
        turn: 2,
        text: '正在写',
        tools: [],
        coord: [2, 3],
        reasoning: '',
        reasoningCoord: [2, 0],
        turnEnded: false,
      },
      activeRunId: 'run-1',
    });
    const assistants = items.filter((i): i is AssistantItem => i.kind === 'assistant');
    expect(assistants.length).toBe(2);
    expect(assistants[0]!.status).toBe('settled');
    expect(assistants[0]!.turnEnd).toBe(false);
    expect(assistants[1]!.status).toBe('streaming');
    expect(assistants[1]!.turnEnd).toBe(false);
  });

  it('★★ 外审反例 1：新起一轮流式，**上一轮的面板必须还在**', () => {
    // 这是外审抓出的最严重的那条：`[u1, a1(settled, 无 tool_calls), u2, draft]`
    // 旧实现（hasDraft）会把 a1.turnEnd 置 false → 面板数变 0 →
    // 用户每发一句新话，上一轮的「本轮用量」就消失，答完再弹回来。
    const messages: Message[] = [
      msg('u1', 1, 'user', { content: '第一问' }, null, null),
      msg('a1', 2, 'assistant', { content: '第一答' }, { usage: usage({ output: 11 }), timing: { llm_ms: 100 } }, 'run-1'),
      msg('u2', 3, 'user', { content: '第二问' }, null, null),
    ];
    const items = project({
      messages,
      attempts: [],
      draft: {
        turn: 1,
        text: '第二答正在写',
        tools: [],
        coord: [1, 5],
        reasoning: '',
        reasoningCoord: [1, 0],
        turnEnded: false,
      },
      // 新一轮 = 新 Run
      activeRunId: 'run-2',
    });
    const assistants = items.filter((i): i is AssistantItem => i.kind === 'assistant');
    const a1 = assistants.find((a) => a.key === 'm:a1');
    expect(a1).toBeDefined();
    // a1 属于 run-1，run-1 早已结束 → 它必须是末步，面板必须挂着
    expect(a1!.turnEnd).toBe(true);
    expect(aggregateTurnSteps(collectTurnSteps(items, items.indexOf(a1!))).usage?.output).toBe(11);
  });

  it('★★ 外审反例 2：`message_committed → turn_started` 空窗期（draft 为 null）仍然要抑制', () => {
    // 后端 `message_committed` 同步清 draft，`turn_started` 等下一帧 rAF。
    // 那段空窗里 draft === null，旧实现不抑制 → 面板先闪出来再跳走。
    const messages: Message[] = [
      msg(
        'a1',
        1,
        'assistant',
        { content: '', tool_calls: [{ id: 't1', function: { name: 'x', arguments: '{}' } }] },
        { usage: usage({ output: 40 }), timing: { llm_ms: 500 } },
        'run-1',
      ),
      msg('t1', 2, 'tool', { content: 'ok', tool_call_id: 't1' }, { ok: true }, 'run-1'),
    ];
    const items = project({
      messages,
      attempts: [],
      // ★ 关键：draft 是 null（空窗期）
      draft: null,
      // ★ 关键：Run 还活着
      activeRunId: 'run-1',
    });
    const assistants = items.filter((i): i is AssistantItem => i.kind === 'assistant');
    expect(assistants.length).toBe(1);
    // a1 发过 tool_calls 且属于活跃 Run → 第 2 步还会来 → 不能是末步
    expect(assistants[0]!.turnEnd).toBe(false);
  });

  it('★ Run 结束后同一条变成末步（activeRunId 变化必须重算）', () => {
    // 上一条的反面：Run 一结束，面板就该出现。
    // 变异验证：把 `selectTimeline` 缓存键里的 `lastActiveRunId` 去掉，
    // 面板会一直不出现（messages 和 draft 都没变，缓存直接命中）。
    const messages: Message[] = [
      msg(
        'a1',
        1,
        'assistant',
        { content: '', tool_calls: [{ id: 't1', function: { name: 'x', arguments: '{}' } }] },
        { usage: usage({ output: 40 }), timing: { llm_ms: 500 } },
        'run-1',
      ),
      msg('t1', 2, 'tool', { content: 'ok', tool_call_id: 't1' }, { ok: true }, 'run-1'),
    ];
    const live = project({ messages, attempts: [], draft: null, activeRunId: 'run-1' });
    const done = project({ messages, attempts: [], draft: null, activeRunId: null });
    const pick = (xs: TimelineItem[]) =>
      xs.find((i): i is AssistantItem => i.kind === 'assistant' && i.key === 'm:a1')!;
    expect(pick(live).turnEnd).toBe(false);
    expect(pick(done).turnEnd).toBe(true);
  });

  it('★ 活跃 Run 里**没发过**工具调用的末步 → 仍是末步（它已经答完了）', () => {
    // 外审反例 1 的另一面：a1 没有 tool_calls 就绝不会再有下一步。
    // 判据里的 `hasToolCalls` 就是为了这条 —— 只看 activeRunId 会误伤。
    const messages: Message[] = [
      msg('u1', 1, 'user', { content: 'q' }, null, null),
      msg('a1', 2, 'assistant', { content: '答完了' }, { usage: usage({ output: 7 }) }, 'run-1'),
    ];
    const items = project({ messages, attempts: [], draft: null, activeRunId: 'run-1' });
    const a1 = items.find((i): i is AssistantItem => i.kind === 'assistant');
    expect(a1!.turnEnd).toBe(true);
  });

  it('★★ 同一 Run 内**后面没有 draft** 的空窗期也必须抑制（不靠 hasToolCalls）', () => {
    // 场景：`message_committed(step1)` 之后、`turn_started(step2)` 之前，
    // draft 是 null、activeRunId 还是 run-1。此时 a1 **必须**被抑制，
    // 否则面板会先闪出来再跳走（这正是我修的那个"多步空窗期仍闪"）。
    //
    // ⚠️ 这条守的是**抑制在 draft 为 null 时也生效**，不是 `hasToolCalls`。
    //    我上一版的名字和注释都写成了"证明 hasToolCalls 不可省"，那是错的
    //    （见下面那段诚实记录）。
    const messages: Message[] = [
      msg('u1', 1, 'user', { content: 'q' }, null, null),
      msg(
        'a1',
        2,
        'assistant',
        { content: '', tool_calls: [{ id: 't1', function: { name: 'bash', arguments: '{}' } }] },
        { usage: usage({ output: 40 }), timing: { llm_ms: 500 } },
        'run-1',
      ),
      msg('t1', 3, 'tool', { content: 'ok', tool_call_id: 't1' }, { ok: true, duration_ms: 10 }, 'run-1'),
    ];
    // draft = null（空窗期），Run 仍活跃
    const items = project({ messages, attempts: [], draft: null, activeRunId: 'run-1' });
    const a1 = items.find((i): i is AssistantItem => i.kind === 'assistant' && i.key === 'm:a1');
    expect(a1).toBeDefined();
    // ⚠️ 关于 `hasToolCalls` 判据的一条**诚实记录**：
    //
    //    它在本实现里其实是**冗余的**。实测确认：
    //    没有 tool_calls 的 assistant 在规则 1 就已经 `turnEnd = true` 并
    //    `continue`，根本走不到抑制分支。所以把 `isLiveMember` 里的
    //    `blocks.some(tool)` 删掉，全量 250 条测试**依然全绿**。
    //
    //    我一度想把它当成"未覆盖的缺口"去补测试，但那是在骗自己：
    //    冗余的防御判据不存在"被测到"这回事。保留它的理由是**可读性** ——
    //    `isLiveMember` 这个名字表达的是"这一项还有后续步骤"，
    //    而"还有后续步骤"的语义前提就是它发过工具调用。
    //    哪天规则 1 被改掉（比如不再按 tool_calls 判轮），这个判据就是兜底。
    expect(a1!.turnEnd).toBe(false);

    const done = project({ messages, attempts: [], draft: null, activeRunId: null });
    const a1done = done.find((i): i is AssistantItem => i.kind === 'assistant' && i.key === 'm:a1');
    expect(a1done!.turnEnd).toBe(true);
  });

  it('★ 流式项 turnEnded 为真时才挂面板', () => {
    const items = project({
      messages: [],
      attempts: [],
      draft: {
        turn: 1,
        text: '完',
        tools: [],
        coord: [1, 1],
        reasoning: '',
        reasoningCoord: [1, 0],
        turnEnded: true,
      },
      activeRunId: null,
    });
    const a = items.find((i): i is AssistantItem => i.kind === 'assistant');
    expect(a?.turnEnd).toBe(true);
  });

  it('★ attempt 插在轮中间时，区间仍然完整（不能"走到上一个 user"）', () => {
    // 失败痕迹锚在 after_message_seq —— 它可能落在两步之间。
    // 若按"往前找到 user 为止"划区间，中间的 attempt 会让计数错乱。
    const messages: Message[] = [
      msg('u1', 1, 'user', { content: 'q' }),
      msg('a1', 2, 'assistant', { content: '', tool_calls: [{ id: 't1', function: { name: 'x', arguments: '{}' } }] }),
      msg('t1', 3, 'tool', { content: 'ok', tool_call_id: 't1' }),
      msg('a2', 4, 'assistant', { content: '答案' }),
    ];
    const items = project({
      messages,
      attempts: [
        {
          id: 'att1',
          run_id: 'run-1',
          turn: 1,
          after_message_seq: 3,
          ok: false,
          category: 'ReadTimeout',
          detail: '',
          interrupted: false,
          created_at: '2026-12-04T00:00:00.000Z',
        },
      ],
      draft: null,
      activeRunId: null,
    });
    const assistants = items.filter((i): i is AssistantItem => i.kind === 'assistant');
    expect(assistants.map((a) => a.runId)).toEqual(['run-1', 'run-1']);
    expect(assistants.map((a) => a.turnEnd)).toEqual([false, true]);

    const lastIdx = items.findIndex((i) => i.kind === 'assistant' && i.turnEnd);
    expect(collectTurnSteps(items, lastIdx).length).toBe(2);
  });

  it('★★ `collectTurnSteps` 有 user 硬边界：turnEnd 判错时也不吞并上一轮', () => {
    // 这道边界是**双保险**：`turnEnd` 是单一信息源，它一旦判错
    // （本轮就出过 —— 抑制规则把上一轮的末步误判成非末步），
    // 区间就会跨过 user 把两轮吞成一轮，面板显示一个荒谬的合计。
    //
    // 构造：手工把两轮之间的 `turnEnd` 全部破坏（模拟判定出错），
    // 然后看 `collectTurnSteps` 是否仍然只取本轮。
    const messages: Message[] = [
      msg('u1', 1, 'user', { content: '第一问' }, null, null),
      msg('a1', 2, 'assistant', { content: '第一答' }, { usage: usage({ output: 11 }) }, 'run-1'),
      msg('u2', 3, 'user', { content: '第二问' }, null, null),
      msg('a2', 4, 'assistant', { content: '第二答' }, { usage: usage({ output: 22 }) }, 'run-2'),
    ];
    const items = project({ messages, attempts: [], draft: null, activeRunId: null });

    // ★ 人为破坏：把两条 assistant 的 turnEnd 全置 false（模拟判定 bug）
    for (const it of items) {
      if (it.kind === 'assistant') it.turnEnd = false;
    }

    const a2Idx = items.findIndex((i) => i.kind === 'assistant' && i.key === 'm:a2');
    expect(a2Idx).toBeGreaterThan(0);
    const steps = collectTurnSteps(items, a2Idx);

    // 没有 user 边界的话，这里会从数组头一直取到 a2 → 2 步、output=33
    // 有 user 边界 → 只取第二轮的 a2 → 1 步、output=22
    expect(steps.length).toBe(1);
    expect(steps[0]!.key).toBe('m:a2');
    expect(aggregateTurnSteps(steps).usage?.output).toBe(22);
  });

  it('★ 单步轮（没进工具循环）一定是末步', () => {
    const messages: Message[] = [
      msg('u1', 1, 'user', { content: 'q' }),
      msg('a1', 2, 'assistant', { content: '答案' }, { usage: usage({ output: 7 }), timing: { llm_ms: 100 } }),
    ];
    const items = project({ messages, attempts: [], draft: null, activeRunId: null });
    const a = items.find((i): i is AssistantItem => i.kind === 'assistant');
    expect(a?.turnEnd).toBe(true);
    const idx = items.indexOf(a!);
    const agg = aggregateTurnSteps(collectTurnSteps(items, idx));
    expect(agg.usage?.output).toBe(7);
    expect(agg.steps).toBe(1);
  });

  it('★ 中断的轮（有 tool_calls 但没有后续 assistant）→ 末步，面板照常显示', () => {
    const messages: Message[] = [
      msg('a1', 1, 'assistant', { content: '', tool_calls: [{ id: 't1', function: { name: 'x', arguments: '{}' } }] }),
      msg('t1', 2, 'tool', { content: 'ok', tool_call_id: 't1' }),
    ];
    const items = project({ messages, attempts: [], draft: null, activeRunId: null });
    const a = items.find((i): i is AssistantItem => i.kind === 'assistant');
    expect(a?.turnEnd).toBe(true);
  });

  it('★ 工具结果里的 duration_ms 被投影出来（否则总用时会漏掉工具时间）', () => {
    const messages: Message[] = [
      msg('a1', 1, 'assistant', { content: '', tool_calls: [{ id: 't1', function: { name: 'x', arguments: '{}' } }] }),
      msg('t1', 2, 'tool', { content: 'ok', tool_call_id: 't1' }, { ok: true, duration_ms: 4_321 }),
      msg('a2', 3, 'assistant', { content: '答' }),
    ];
    const items = project({ messages, attempts: [], draft: null, activeRunId: null });
    const first = items.find((i): i is AssistantItem => i.kind === 'assistant');
    const toolBlock = first?.blocks.find((b) => b.type === 'tool');
    expect(toolBlock?.type).toBe('tool');
    if (toolBlock?.type === 'tool') {
      expect(toolBlock.result?.durationMs).toBe(4_321);
    }
  });

  it('★ 旧数据没有 duration_ms 时不塞 0', () => {
    const messages: Message[] = [
      msg('a1', 1, 'assistant', { content: '', tool_calls: [{ id: 't1', function: { name: 'x', arguments: '{}' } }] }),
      msg('t1', 2, 'tool', { content: 'ok', tool_call_id: 't1' }, { ok: true }),
      msg('a2', 3, 'assistant', { content: '答' }),
    ];
    const items = project({ messages, attempts: [], draft: null, activeRunId: null });
    const first = items.find((i): i is AssistantItem => i.kind === 'assistant');
    const toolBlock = first?.blocks.find((b) => b.type === 'tool');
    if (toolBlock?.type === 'tool') {
      expect(toolBlock.result?.durationMs).toBeUndefined();
    }
  });
});

// ============================================================
// 端到端：整轮的"总用时"必须能对上
// ============================================================

describe('端到端口径自洽', () => {
  it('★ 3 步（模型 1s+2s+1.5s，工具 4s）→ 总用时 8.5s，token 是三段之和', () => {
    const messages: Message[] = [
      msg('u1', 1, 'user', { content: 'q' }),
      msg(
        'a1',
        2,
        'assistant',
        { content: '', tool_calls: [{ id: 't1', function: { name: 'x', arguments: '{}' } }] },
        { usage: usage({ uncached_input: 100, output: 10 }), timing: { llm_ms: 1_000, ttft_ms: 300, decode_ms: 700 } },
      ),
      msg('t1', 3, 'tool', { content: 'ok', tool_call_id: 't1' }, { ok: true, duration_ms: 4_000 }),
      msg(
        'a2',
        4,
        'assistant',
        { content: '', tool_calls: [{ id: 't2', function: { name: 'x', arguments: '{}' } }] },
        { usage: usage({ uncached_input: 200, output: 20 }), timing: { llm_ms: 2_000, ttft_ms: 500, decode_ms: 1_500 } },
      ),
      msg('t2', 5, 'tool', { content: 'ok', tool_call_id: 't2' }, { ok: true, duration_ms: 0 }),
      msg(
        'a3',
        6,
        'assistant',
        { content: '答案' },
        { usage: usage({ uncached_input: 300, output: 30 }), timing: { llm_ms: 1_500, ttft_ms: 400, decode_ms: 1_100 } },
      ),
    ];
    const items = project({ messages, attempts: [], draft: null, activeRunId: null });
    const idx = items.findIndex((i) => i.kind === 'assistant' && i.turnEnd);
    expect(idx).toBeGreaterThan(0);
    const agg = aggregateTurnSteps(collectTurnSteps(items, idx));

    expect(agg.stepsWithUsage).toBe(3);
    expect(agg.usage?.uncached_input).toBe(600);
    expect(agg.usage?.output).toBe(60);
    expect(agg.timing?.llm_ms).toBe(4_500);
    expect(agg.timing?.tool_ms).toBe(4_000);
    // 总用时 = 4500 + 4000 = 8500ms
    expect((agg.timing?.llm_ms ?? 0) + (agg.timing?.tool_ms ?? 0)).toBe(8_500);
    // 首 token 是第 1 步的 300，不是最后一步的 400
    expect(agg.timing?.ttft_ms).toBe(300);
  });
});

// ============================================================
// 第四轮外审指出的三处边界细缝
// ============================================================

describe('★ 边界细缝（外审第四轮）', () => {
  it('★★ output 为 NaN 时不能污染整轮 TPS 分子', () => {
    // ⚠️ 外审指出 `Number.isFinite` 只加在 `hasDecode` 上、没加在 `hasOutput` 上。
    //    一步 `output: NaN` 会让 `outputWithDecode += NaN` 把整轮分子变成 NaN，
    //    下游算出 `NaN tok/s`。
    const agg = aggregateTurnSteps([
      assistantItem({
        key: 'a',
        usage: usage({ output: Number.NaN }),
        timing: { llm_ms: 1_000, decode_ms: 500 },
      }),
      assistantItem({
        key: 'b',
        usage: usage({ output: 100 }),
        timing: { llm_ms: 1_000, decode_ms: 400 },
      }),
    ]);
    // 只有第 2 步计入（NaN 那步被排除）
    expect(agg.timing?.output_tokens).toBe(100);
    expect(agg.timing?.decode_ms).toBe(400);
    expect(Number.isNaN(agg.timing?.output_tokens ?? 0)).toBe(false);
  });

  it('★★ decode 与 output_tokens 必须同时出现或同时缺席', () => {
    // 变异验证：把 `hasTpsPair` 拆回两个独立判断，这条会红。
    const agg = aggregateTurnSteps([
      // 有 decode、有 output，但 output 是 0 —— 分子分母都必须写出来
      assistantItem({
        key: 'a',
        usage: usage({ output: 0 }),
        timing: { llm_ms: 500, decode_ms: 300 },
      }),
    ]);
    expect(agg.timing?.decode_ms).toBe(300);
    expect(agg.timing?.output_tokens).toBe(0);
    // 要么两个都在，要么两个都不在 —— 不能只有一个
    const hasDecode = agg.timing?.decode_ms !== undefined;
    const hasOut = agg.timing?.output_tokens !== undefined;
    expect(hasDecode).toBe(hasOut);
  });

  it('★ 全无 timing 但有工具耗时时，tool_ms 不能被吞掉', () => {
    // ⚠️ 外审指出 `sawTiming ? {...} : undefined` 会把 toolMs 整个吞掉。
    const agg = aggregateTurnSteps([
      assistantItem({
        key: 'a',
        usage: usage({ output: 10 }),
        // ★ 没有 timing
        blocks: [
          {
            type: 'tool',
            call: { id: 't1', name: 'bash', arguments: '{}' },
            result: { ok: true, preview: '', len: 0, truncated: false, durationMs: 7_000 },
          },
        ],
      }),
    ]);
    expect(agg.timing).toBeDefined();
    expect(agg.timing?.tool_ms).toBe(7_000);
  });
});
