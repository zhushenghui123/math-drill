/**
 * 会话统计：把消息列表折叠成状态栏要的数字。
 *
 * ## 为什么单独一个文件
 *
 * 全部是**纯函数** —— 输入消息数组，输出统计对象。这样：
 *   · 不需要 store、不需要 React，可以独立测
 *   · 组件层用 `useMemo` 包一层缓存即可，不破坏 `useSyncExternalStore`
 *     的引用稳定性（那个坑踩过：在 selector 里 new 对象会触发
 *     `Maximum update depth exceeded`，白屏）
 *
 * ## ⚠️ 轮数用 `run_id` 去重，不是 `turn`
 *
 * 后端 `loop.py` 里 `for turn in range(1, max_turns + 1)` —— **每次 Run
 * 都从 1 重新计数**。所以 v2 的 `turn` 语义是 DSH 的 `step`，不是 DSH 的 `turn`。
 *
 * 如果按 `new Set(msgs.map(m => m.meta.turn)).size` 算轮数，
 * 连发 3 条普通对话会得到 `Set([1,1,1]).size === 1` —— 显示「1 轮」，
 * 实际是 3 轮。不崩、不报错、数字全错。
 *
 * 正确坐标是 `run_id`：一个 Run = 用户的一次提问及其全部后续步骤。
 */

import type { Message, MessageUsage } from './types';
import { cacheHitRateOf, formatHitRate } from './usage';

/** 累计 token。全部是会话级累加值。 */
export interface SessionUsage {
  uncached_input: number;
  cache_read: number;
  cache_write: number;
  output: number;
  /** 各步 reasoning 之和。`null` 表示**所有步都没报这项**（不是 0）。 */
  reasoning: number | null;
  /**
   * 有 usage 的步数。
   *
   * ⚠️ 它不等于总步数 —— 用户消息没有 usage，旧数据也没有。
   *    当它为 0 时，整个用量区都不该渲染（显示「0 tok」是在编造）。
   */
  steps_with_usage: number;
  /**
   * 计费来源（`opencode.billing_source`，如 `go`）。
   *
   * 取**最后一步**报的值 —— 会话中途切线路时以最新为准。
   * `null` 表示上游从来没报过（不是"未知的 go"）。
   */
  billing_source: string | null;
}

/** 累计耗时（毫秒）。 */
export interface SessionTiming {
  /** 模型总用时 = Σ llm_ms */
  llm_ms: number;
  /** 工具总用时 = Σ 每个 tool 消息的 duration_ms */
  tool_ms: number;
  /** 有 ttft 的步数（TTFT 平均的分母） */
  ttft_steps: number;
  /** Σ ttft_ms —— 平均要自己除，不在投影里除，因为精度会丢 */
  ttft_ms_sum: number;
  /** Σ decode_ms —— TPS 的分母 */
  decode_ms: number;
  /** Σ output —— TPS 的分子 */
  output_tokens: number;
}

export interface SessionStats {
  /** 轮数 = 不同 run_id 的个数 */
  turns: number;
  /** 步数 = assistant 消息条数 */
  steps: number;
  usage: SessionUsage;
  timing: SessionTiming;
}

/** 空统计。用于"没有任何消息"和"正在加载"。 */
export function emptyStats(): SessionStats {
  return {
    turns: 0,
    steps: 0,
    usage: {
      uncached_input: 0,
      cache_read: 0,
      cache_write: 0,
      output: 0,
      reasoning: null,
      steps_with_usage: 0,
      billing_source: null,
    },
    timing: {
      llm_ms: 0,
      tool_ms: 0,
      ttft_steps: 0,
      ttft_ms_sum: 0,
      decode_ms: 0,
      output_tokens: 0,
    },
  };
}

function num(v: number | null | undefined): number {
  return typeof v === 'number' && Number.isFinite(v) ? v : 0;
}

/**
 * 把消息列表折叠成统计。
 *
 * 只统计**已落库**的消息。中断/失败的那一步按设计不进 `messages`
 * （它们是 `attempt`），所以不计入 —— 这是口径选择，不是遗漏。
 */
export function deriveStats(messages: readonly Message[]): SessionStats {
  const stats = emptyStats();

  // 轮数：run_id 去重。
  //
  // `run_id` 在 Message 上是可选的（`string | null`）——
  // 理论上不会为空，但类型允许，所以过滤掉。
  const runIds = new Set<string>();

  for (const msg of messages) {
    // ⚠️⚠️ `run_id` 必须**在 assistant 分支里**收集，不能对所有角色收集。
    //
    //    原先写成"任何消息有 run_id 就加进集合"，于是：
    //    一次中断/失败的 Run（`create_run` 已经落库了 user 消息，
    //    但 assistant 变成 attempt 不进 messages）会算出
    //    `turns: 1, steps: 0` —— 一个永远不会有回答的"轮"。
    //
    //    DSH 的口径是 `if (node.kind !== "assistant") continue;`
    //    然后才 `turns.add(node.turn)` —— **只有产出过助手回答的才算一轮**。

    // ⚠️⚠️ 步数必须在 `meta` 判定**之前**累加。
    //
    //    最初写成 `if (!meta) continue;` 再数 assistant ——
    //    结果是 `meta === null` 的 assistant 被整条跳过，步数偏少。
    //    而 `meta` 为 null 恰恰是**最常见**的历史形状：
    //    usage/timing 是后加的功能，之前落库的消息全都没有 meta。
    //    也就是说这个 bug 会让"老会话"的步数永远少一截，
    //    而新会话看起来正常 —— 最难发现的那种。
    if (msg.role === 'assistant') {
      stats.steps += 1;
      // 只有产出过回答的 Run 才算一轮（见上面注释）
      if (msg.run_id) runIds.add(msg.run_id);
    }

    const meta = msg.meta;
    if (!meta) continue;

    // ---- 工具消息：只贡献工具用时 ----
    if (msg.role === 'tool') {
      stats.timing.tool_ms += num(meta.duration_ms);
      continue;
    }

    // ---- assistant：usage + 模型用时（步数已在上面数过） ----
    if (msg.role !== 'assistant') continue;

    const timing = meta.timing;
    if (timing) {
      stats.timing.llm_ms += num(timing.llm_ms);
      if (typeof timing.ttft_ms === 'number') {
        stats.timing.ttft_steps += 1;
        stats.timing.ttft_ms_sum += timing.ttft_ms;
      }
    }

    /**
     * ⚠️⚠️ TPS 的分子（output_tokens）与分母（decode_ms）**必须成对累加**。
     *
     * 原先两者各自独立判断：`decode_ms` 只要有 `timing` 就加，
     * `output_tokens` 只要有 `usage` 就加。后果是某个字段缺失时
     * 分子分母来自**不同的步集合**，算出一个不存在的速度：
     *
     *   第 1 步：只有 timing（decode 5000ms）
     *   第 2 步：只有 usage（output 100, 但它也有 decode 1000ms）
     *   → 真实 100 tok/s，被算成 100/6 = 16.7 tok/s
     *
     * DSH 的 `deriveStats` 明确要求成对：
     *   `if (reading.decodeMs !== null && reading.outputTokens !== null)`
     * 两个都有才同时累加。
     *
     * 所以这里移进同一个判断：本步既有 decode_ms 又有 output，才计入 TPS。
     * 其它耗时（llm_ms / ttft）不依赖 output，照常单独累加。
     */
    const usage = meta.usage;
    if (usage) accumulateUsage(stats.usage, usage);

    if (timing && typeof timing.decode_ms === 'number' && usage && typeof usage.output === 'number') {
      stats.timing.decode_ms += timing.decode_ms;
      stats.timing.output_tokens += usage.output;
    }
  }

  stats.turns = runIds.size;
  return stats;
}

function accumulateUsage(into: SessionUsage, u: MessageUsage): void {
  into.uncached_input += num(u.uncached_input);
  into.cache_read += num(u.cache_read);
  into.cache_write += num(u.cache_write);
  into.output += num(u.output);
  into.steps_with_usage += 1;
  // 以最后一步为准（会话中途切线路时该反映最新状态）
  if (u.billing_source !== null) into.billing_source = u.billing_source;

  // ⚠️ reasoning 的 null 语义要保留：
  //    只有当**某一步真的报了非 null** 时，累计值才从 null 变成数字。
  //    把所有步的 null 当 0 累加，会让"上游从没报过这项"变成"推理 0 token"，
  //    前端就会渲染出一个它其实不知道的数字。
  if (typeof u.reasoning === 'number') {
    into.reasoning = (into.reasoning ?? 0) + u.reasoning;
  }
}

/**
 * 会话累计总量（含 output）。
 *
 * ⚠️ 独立成函数，**不**让调用方自己写
 *    `uncached + cache_read + cache_write + output` ——
 *    这个加法在本文件里被写过三遍，任何一处漏一桶都不会报错，
 *    只会让某个位置的数字偏小。
 */
export function sessionTotalTokens(u: SessionUsage): number {
  return u.uncached_input + u.cache_read + u.cache_write + u.output;
}

/**
 * 缓存命中率。
 *
 * 分母 = prompt 侧三桶之和，**不含 output**。
 *
 * 这套口径有实证（截图 112051 的三桶和精确等于标题总量，
 * 且 缓存读取/三桶和 = 97.82% 与显示的 98% 吻合）。
 *
 * 返回 `null` 表示"算不出来"（没有 prompt 侧 token）——
 * 前端据此不渲染百分比，而不是显示 0% 或 NaN%。
 */
export function cacheHitRate(u: SessionUsage): number | null {
  // ⚠️ 公式在 `usage.ts` 里（与消息脚部共用）。这里**不重写** ——
  //    两处各写一遍会让底栏和消息脚部对同一个数字给出不同答案，
  //    而且没有任何报错。
  return cacheHitRateOf({
    uncached_input: u.uncached_input,
    cache_read: u.cache_read,
    cache_write: u.cache_write,
    output: u.output,
    reasoning: u.reasoning,
    prompt_total: null,
    billing_source: null,
    model: null,
  });
}

/**
 * 格式化缓存命中率。
 *
 * ## 「非满命中不进位到 100%」
 *
 * 99.6% 四舍五入到 0 位是 100%，但**它并没有全部命中**。
 * 显示 100% 会让用户以为缓存完全生效，从而无法察觉命中率在退化。
 * 所以只要不是精确的 1.0，就封顶在"比 100 小一档"。
 *
 * 这条规则抄自 DSH 的 `formatCacheHitPercent`（源码里明确为此写了分支）。
 */
/**
 * 0 位精度（底栏 pill）。
 *
 * ⚠️ 改成传**精确整数**而不是浮点比率 —— DSH 的 `formatCacheHitPercent`
 *    要的是 `(cacheRead, promptTokens)` 两个整数，它自己算下界。
 *    传浮点比率会引入 `0.29 * 100 = 28.999...` 这类误差。
 */
export function formatCacheHitFromTokens(
  cacheReadTokens: number,
  billedInput: number,
): string {
  return formatHitRate(cacheReadTokens, billedInput, 0);
}

/** 1 位精度（弹窗 / 消息脚部）。 */
export function formatCacheHitPreciseFromTokens(
  cacheReadTokens: number,
  billedInput: number,
): string {
  return formatHitRate(cacheReadTokens, billedInput, 1);
}

/** 带 1 位小数的缓存命中率（弹窗用）。规则同上。 */


/** 平均首 token 时间（毫秒）。没数据返回 null。 */
export function averageTtft(t: SessionTiming): number | null {
  if (t.ttft_steps <= 0) return null;
  return t.ttft_ms_sum / t.ttft_steps;
}

/**
 * 输出速度（tok/s）。
 *
 * 分母是**解码时长**（首 token 之后到流结束），不含 TTFT ——
 * 含进去的话，思考时间长的模型会被算成"输出很慢"，
 * 而实际上它只是"想得久、写得快"。
 */
export function tokensPerSecond(t: SessionTiming): number | null {
  if (t.decode_ms <= 0 || t.output_tokens <= 0) return null;
  return t.output_tokens / (t.decode_ms / 1000);
}
