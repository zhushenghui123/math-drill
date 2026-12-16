/**
 * 把一轮里**所有步**的 usage/timing 折叠成一份。
 *
 * ## 这个文件解决的是一个口径错误
 *
 * 「本轮用量」面板原先挂在**每条 assistant 消息**下面，各显示自己那一步。
 * 一次 4 步工具调用的对话会出 4 个「本轮用量」，每个只含 1/4 的成本，
 * 而**最后那个**看起来像是整轮 —— 标题叫「本轮」，数字是「一步」。
 *
 * 现在面板挂在轮的末步上（`TimelineItem.turnEnd`），数据由这个函数
 * 把该轮全部步骤聚合出来。
 *
 * ## 为什么不做成 `stats.ts` 的一个特例
 *
 * `stats.ts` 的 `deriveStats` 是**整个会话**的累计，坐标是 messages 数组；
 * 这里是**一轮**的累计，坐标是投影后的 TimelineItem 数组（一段连续区间）。
 * 两者的输入形态和边界完全不同，强行复用会让"轮"这个概念在两个地方
 * 各有一半定义。共用的是**加法口径**（`accumulateUsage`），那个已经
 * 在 `stats.ts` 里导出。
 *
 * ## 耗时的聚合口径（这是最容易做错的一处）
 *
 * | 项 | 一轮的口径 | 为什么 |
 * |----|-----------|--------|
 * | `llm_ms` | **Σ 各步** | 整轮模型花的时间，是各步之和 |
 * | `tool_ms` | **Σ 各步** | 工具执行时间不在这几步的 llm_ms 里，要单独加 |
 * | `ttft_ms` | **第 1 个有值的步** | 「首 token」是这一轮**第一次**出字的时间。<br>拿最后一步的 ttft 是把"最后一步想了多久"冒充"整轮多久" |
 * | `decode_ms` | **Σ 各步** | TPS 的分母，必须和 output 成对（见 stats.ts 的注释） |
 *
 * 原先面板直接传**最后一步**的 timing，于是一个 4 步 25 秒的轮次会显示
 * 「4 步的总 token + 最后 1 步的 3 秒用时」—— 左右两个数字互相矛盾。
 */

import type { MessageTiming, MessageUsage } from './types';
import type { TimelineItem } from './projection';

type AssistantItem = Extract<TimelineItem, { kind: 'assistant' }>;

/** 一轮的聚合结果。 */
export interface TurnAggregate {
  /** 各步 usage 之和。`null` 表示这一轮**一步都没有** usage（旧数据）。 */
  usage: MessageUsage | null;
  /** 各步耗时折叠成一份。`undefined` 表示这一轮一步都没有 timing。 */
  timing: MessageTiming | undefined;
  /** 有 usage 的步数。渲染「共 N 步」用，也是"要不要画面板"的判据。 */
  stepsWithUsage: number;
  /** 这一轮一共几步（含没有 usage 的步）。 */
  steps: number;
  /** 计费来源 —— 取**最后一个报过它的**步（与 stats.ts 同口径）。 */
  billingSource: string | null;
  /** 模型名 —— 同上。 */
  model: string | null;
}

function num(v: number | null | undefined): number {
  return typeof v === 'number' && Number.isFinite(v) ? v : 0;
}

/**
 * 折叠一组（同一轮的）assistant 项。
 *
 * ⚠️ 传进来的项**不校验是否真的同一轮** —— 调用方用 `turnEnd` 找区间。
 *    这是刻意的：把"找区间"和"折叠"拆开，各自能被单独测。
 */
export function aggregateTurnSteps(items: readonly AssistantItem[]): TurnAggregate {
  let uncached = 0;
  let cacheRead = 0;
  let cacheWrite = 0;
  let output = 0;
  /** `null` 语义要保留：全 null → 仍是 null（"上游从没报过"，不是 0）。 */
  let reasoning: number | null = null;
  let promptTotal = 0;
  let sawPromptTotal = false;
  let stepsWithUsage = 0;
  let billingSource: string | null = null;
  let model: string | null = null;

  let llmMs = 0;
  let toolMs = 0;
  let decodeMs = 0;
  let ttftMs: number | undefined;
  let sawTiming = false;
  /** 是否至少有一对「同时有 decode 和 output」的步（TPS 分子分母的成对标记）。 */
  let sawTpsPair = false;
  /** TPS 的分子：只统计"既有 decode 又有 output"的步（成对原则）。 */
  let outputWithDecode = 0;

  for (const item of items) {
    const u = item.usage;
    if (u !== undefined) {
      // ⚠️ `usage: null` 理论上不该出现（后端 `normalize_usage` 对空返回 None，
      //    `build_step_meta` 据此写 null）。真出现时**不能当一步**，
      //    否则「共 N 步」会把没有数据的步算进去。
      uncached += num(u.uncached_input);
      cacheRead += num(u.cache_read);
      cacheWrite += num(u.cache_write);
      output += num(u.output);
      stepsWithUsage += 1;
      if (typeof u.reasoning === 'number') reasoning = (reasoning ?? 0) + u.reasoning;

      // ⚠️ `prompt_total` 各步相加**没有物理意义**（每步的 prompt 都包含
      //    全部历史）。这里保留它只是为了形状完整，下游不要拿它当"这轮的
      //    输入总量"。真要那个数字，用三桶之和。
      const pt = u.prompt_total;
      if (typeof pt === 'number' && Number.isFinite(pt)) {
        promptTotal += pt;
        sawPromptTotal = true;
      }
      if (u.billing_source !== null) billingSource = u.billing_source;
      if (u.model !== null) model = u.model;
    }

    const t = item.timing;
    if (t !== undefined) {
      sawTiming = true;
      llmMs += num(t.llm_ms);

      /*
       * ⚠️⚠️ `decode_ms` 与 `output` **必须成对累加**。
       *
       *     这是外审抓出来的第 5 条，而且它是我在 `stats.ts` 里
       *     **修过一次的同一个 bug**（见 `deriveStats` 的注释）。
       *     我在这里又犯了一遍，还把测试断言写成了迁就错误实现的形状。
       *
       *     错法：`decodeMs += t.decode_ms` 写在外层，`outputWithDecode += u.output`
       *     写在内层。后果是分子分母来自**不同的步集合**：
       *
       *       第 1 步：只有 timing（decode 1000ms），没有 usage
       *       第 2 步：有 usage（output 200）和 timing（decode 500ms）
       *       → 正确 200/0.5s = 400 tok/s，错算成 200/1.5s = 133 tok/s
       *
       *     正确做法与 `stats.ts:187` 完全一致：两个都有才同时累加。
       */
      const hasDecode = typeof t.decode_ms === 'number' && Number.isFinite(t.decode_ms);
      // ⚠️ `Number.isFinite` 不能只加在 `hasDecode` 上（外审指出不对称）。
      //    `output: NaN` 会让 `outputWithDecode += NaN` 把整轮分子污染成 NaN，
      //    下游算出的 TPS 是 `NaN tok/s`。`decode_ms` 那边查了，这边也必须查。
      const hasOutput =
        u !== undefined && typeof u.output === 'number' && Number.isFinite(u.output);
      if (hasDecode && hasOutput) {
        decodeMs += t.decode_ms as number;
        outputWithDecode += u.output as number;
        sawTpsPair = true;
      }
      // 首 token 取**第一个有值**的步
      if (ttftMs === undefined && typeof t.ttft_ms === 'number' && Number.isFinite(t.ttft_ms)) {
        ttftMs = t.ttft_ms;
      }
    }

    // 工具执行时间：一轮里每张工具卡片的 duration_ms。
    // ⚠️ 它不在 `timing.llm_ms` 里（那是模型调用时间），必须单独加，
    //    否则"总用时"看起来比实际短一大截。
    for (const b of item.blocks) {
      if (b.type !== 'tool') continue;
      const d = (b.result as { durationMs?: number } | undefined)?.durationMs;
      if (typeof d === 'number' && Number.isFinite(d) && d > 0) toolMs += d;
    }
  }

  const usage: MessageUsage | null =
    stepsWithUsage === 0
      ? null
      : {
          uncached_input: uncached,
          cache_read: cacheRead,
          cache_write: cacheWrite,
          output,
          reasoning,
          prompt_total: sawPromptTotal ? promptTotal : null,
          billing_source: billingSource,
          model,
        };

  /*
   * ⚠️ `decode_ms` 与 `output_tokens` 必须**同时出现或同时缺席**。
   *
   *     外审指出：原先 `decode_ms > 0` 才写、`outputWithDecode > 0` 才写，
   *     彼此独立。于是"某步 decode=800ms 但 output=0"时会写进 `decode_ms`
   *     却没有 `output_tokens` —— 一个只有分母没有分子的 timing，
   *     任何消费方算 TPS 都会算错（或除以 0）。
   *
   *     现在用一个显式标记控制两者：只要**至少有一对同时有值的步**，
   *     两个字段就一起写（哪怕 `output_tokens === 0`，那是真实的 0 输出）。
   */
  const hasTpsPair = decodeMs > 0 && sawTpsPair;

  /*
   * ⚠️ 外审指出：某一轮只要有工具耗时、但**所有步都没有 `item.timing`**，
   *     `toolMs` 会被 `sawTiming ? ... : undefined` 整个吞掉。
   *     那种情况现实里存在（旧数据没 timing 但有工具），
   *     结果是"总用时"少了整段工具时间。
   *     判据改成「有任何一项耗时」而不是「有 timing 对象」。
   */
  const hasAnyTiming = sawTiming || toolMs > 0;

  const timing: MessageTiming | undefined = hasAnyTiming
    ? {
        llm_ms: llmMs,
        ...(ttftMs === undefined ? {} : { ttft_ms: ttftMs }),
        ...(hasTpsPair ? { decode_ms: decodeMs, output_tokens: outputWithDecode } : {}),
        ...(toolMs > 0 ? { tool_ms: toolMs } : {}),
      }
    : undefined;

  return {
    usage,
    timing,
    stepsWithUsage,
    steps: items.length,
    billingSource,
    model,
  };
}

/**
 * 从投影结果里取出「这一轮的全部 assistant 步」。
 *
 * ## 区间怎么定
 *
 * 从末步（`turnEnd === true`）往前走到**上一个末步之后**，
 * 外加一道硬边界：遇到 `user` 消息**也停**。
 *
 * ## ⚠️ 我原来给的两条否决理由都是错的（外审逐条证伪）
 *
 * 我原先在注释里写"不能走到上一个 user 消息"，理由是：
 *
 *   1. "一轮可能被 `attempt` 节点插在中间" —— **逻辑错误**。
 *      `attempt` 的 `kind` 是 `'attempt'` 不是 `'user'`，
 *      遇到 `attempt` 根本不会停，这个理由文不对题。
 *   2. "`runId` 可能为 null，会在第一个 null 处截断" —— **自相矛盾**。
 *      `markTurnEnds` 规则 2 对 `runId === null` 已经判了 `turnEnd = true`，
 *      按 `turnEnd` 走同样在每个 null 处截断。我这个理由描述的"缺陷"
 *      在我选的方案里一模一样存在。
 *
 * 所以现在**两道边界都加**：先找上一个 `turnEnd`，再往前截到最近的 `user`。
 *
 * 为什么需要 `user` 这道保险：`turnEnd` 是单一信息源，一旦它的判定有缺陷
 * （本轮就出过：抑制规则写错，把上一轮的末步误判成非末步），
 * `collectTurnSteps` 就会**跨过 user 把两轮吞成一轮**，面板显示一个
 * 荒谬的合计。有 `user` 边界时，最坏情况只是面板少几步 ——
 * 少几步是遗憾，吞并两轮是错误。
 *
 * @param items 整个时间线（`project()` 的输出）
 * @param endIndex 末步的下标（调用方从 `turnEnd` 找到）
 */
export function collectTurnSteps(
  items: readonly TimelineItem[],
  endIndex: number,
): AssistantItem[] {
  // 往前找边界：上一个 `turnEnd === true` 的 assistant，或最近的 user 消息
  let start = 0;
  for (let i = endIndex - 1; i >= 0; i -= 1) {
    const it = items[i];
    if (it === undefined) continue;
    if (it.kind === 'user') {
      // 一轮从 user 之后开始。这条优先级高于 `turnEnd` ——
      // 就算 `turnEnd` 判定错了，也绝不跨过用户提问去吞并上一轮。
      start = i + 1;
      break;
    }
    if (it.kind === 'assistant' && it.turnEnd) {
      start = i + 1;
      break;
    }
  }

  const out: AssistantItem[] = [];
  for (let i = start; i <= endIndex; i += 1) {
    const it = items[i];
    if (it !== undefined && it.kind === 'assistant') out.push(it);
  }
  return out;
}
