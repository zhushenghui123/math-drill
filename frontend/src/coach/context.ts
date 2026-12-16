/**
 * 上下文占用的三段估算。
 *
 * ## 算法照抄 DSH（`dsh-token-meter/lib/estimate`），不自己发明
 *
 *     CHARS_PER_TOKEN = 4          // 固定密度，直到需要精确分词
 *     BLOCK_OVERHEAD  = 4          // 每块的结构开销（JSON 框架 + 类型标签）
 *
 *     estimateSystemMessage(msg) = chars === 0 ? 0 : ceil(chars / 4) + 4
 *     estimateToolsTokens(tools) = ceil(len(JSON.stringify(tools)) / 4) + 4
 *
 * 这不是精确 tokenizer，是**估算**。所以界面上所有数字都带 `~`。
 *
 * ## ⚠️ 三段**各自独立估算**，不互相减
 *
 * 我最初的规划写的是「对话消息 = 总量 − 系统提示词 − 工具定义」——
 * 那是我为了凑数字编的。截图实证否定了它：
 *
 *     系统提示词 ~14.8K
 *     工具定义   ~8.7K
 *     对话消息   ~193K
 *     ─────────────────
 *     合计       216.5K   ≠  头部显示的 ~304K
 *
 * 差额 87.5K。DSH 就是允许不等的 —— 三段是三次独立估算，
 * 头部总量是另一条来源（上游真实 `prompt_tokens` 或逐节点累加）。
 *
 * ## ⚠️ `CHARS_PER_TOKEN = 4` 是**英文口径**
 *
 * 实测（鸡兔同笼那条）：中文正文 10 字符 → 10 token（1:1），
 * 思考段 264 字符 → 76 token（3.47:1）。
 *
 * 套 4 会把中文**低估约 4 倍**。但这里仍然用 4 ——
 * 因为要跟 DSH 的数字可比。真要修正得先有更大的中文样本，
 * 现在改成一个"更准的系数"只是从一种错换成另一种错。
 */

/** 固定文本密度：每 4 个字符算 1 个 token。 */
export const CHARS_PER_TOKEN = 4;

/** 每块的结构开销（JSON 框架、类型标签、角色包装）。 */
export const BLOCK_OVERHEAD = 4;

/** 三段估算结果。 */
export interface ContextBreakdown {
  /** 系统提示词 */
  system: number;
  /** 工具定义（schema JSON） */
  tools: number;
  /** 对话消息（用户 + 助手 + 工具结果） */
  messages: number;
}

/**
 * 按字符数估算 token。
 *
 * `0` 字符返回 `0`（不是 `ceil(0/4) + 4 = 4`）——
 * "没有系统提示词"就是 0，不该因为结构开销凭空多出 4。
 */
function estimateChars(chars: number): number {
  if (chars <= 0) return 0;
  return Math.ceil(chars / CHARS_PER_TOKEN) + BLOCK_OVERHEAD;
}

/**
 * 系统提示词的 token 估算。
 *
 * 输入是**字符数**（后端 `/api/meta` 报的是 `system_prompt_chars`）——
 * 后端不报内容，只报长度：内容不必外泄，长度够我们估了。
 */
export function estimateSystemTokens(chars: number): number {
  return estimateChars(chars);
}

/**
 * 工具定义的 token 估算。
 *
 * 输入是 schema JSON 的**字符数**（`/api/meta` 的 `tool_schema_chars`）。
 */
export function estimateToolsTokens(schemaChars: number): number {
  return estimateChars(schemaChars);
}

/**
 * 对话消息的 token 估算。
 *
 * ## 用「上游真实总量 − 前两段」**不行**
 *
 * 那是错的：上游的 `prompt_tokens` 里除了系统提示词、工具定义、对话消息，
 * 还有各家的模板包装、BOS/EOS、函数调用格式等我们看不见的东西。
 * 减出来的"对话消息"会把这些全算进去，看起来偏大。
 *
 * ## 正确做法：按消息内容独立估
 *
 * 用**同一个** `estimateChars(chars) = ceil(chars/4) + 4`（别处叫
 * `estimate()`），和系统提示词、工具定义两段一个口径。
 *
 * ⚠️ 原注释写的是"对每条消息 `Σ ceil(块长度/4) + 4`，再加一次角色包装 4"，
 *    暗示每条消息各自加 4 的包装开销。**实现从来没有那么做** ——
 *    传进来的是一坨总字符数，函数只知道总长度，无从知道有几条消息。
 *    所以真实行为是：**整段只加一次 4**。注释已按实现改正。
 *
 *    这不是"补上就是改进"：要按条加包装就得把 messages 数组传进来，
 *    那会把 O(n) 的遍历从 `App.tsx` 挪进这个纯函数，而收益只是
 *    在 500 条消息上多加 2000 个估算 token —— 估算本身误差比这大得多。
 *
 * @param contentChars 所有对话消息内容的字符数之和（不含系统提示词）
 */
export function estimateMessageTokens(contentChars: number): number {
  return estimateChars(contentChars);
}

/** 三段之和。**允许它 ≠ 头部总量**（见文件头）。 */
export function breakdownTotal(b: ContextBreakdown): number {
  return b.system + b.tools + b.messages;
}

/**
 * 进度条各段宽度（百分比，三者之和恰为 `percent`）。
 *
 * 照 DSH 的归一化：
 *
 *     width = percent * segment / breakdownTotal
 *
 * ## 为什么必须归一化
 *
 * 三段之和常常 ≠ 头部 percent（比如 216.5K vs 304K）。
 * 如果直接用 `segment / contextWindow` 当宽度，三条加起来会比进度条本身短，
 * 留下一段空白 —— 用户会以为"还有 28% 不知道去哪了"。
 *
 * 归一化后三段铺满 100% 的已用区间，**比例关系保持正确**，
 * 只是绝对刻度按头部总量缩放了。这是诚实的：三段本就是估算，
 * 它们之间的**比例**比它们的绝对值可信。
 */
export function segmentWidths(
  b: ContextBreakdown,
  percent: number,
): Array<{ key: keyof ContextBreakdown; width: number }> {
  const total = breakdownTotal(b);
  if (total <= 0) return [];
  return [
    { key: 'system' as const, width: (percent * b.system) / total },
    { key: 'tools' as const, width: (percent * b.tools) / total },
    { key: 'messages' as const, width: (percent * b.messages) / total },
  ].filter((s) => s.width > 0);
}

/**
 * 对话消息的字符数估算。
 *
 * ## ⚠️ 这个函数曾经漏掉 `tool_calls`（外审抓出，实测漏 4000 字符）
 *
 * agent 场景里工具参数常常是**占用最大的部分**：
 * 一次 `read_file` 的 arguments 可能几千字符，而正文只有一句话。
 * 只算 `content` 会让「对话消息」这段严重偏小 ——
 * 而它偏偏是进度条里最长的那一段。
 *
 * DSH 的 `estimateContent` 明确把 tool-call 计为
 * `ceil(name.length / 4) + ceil(arguments.length / 4) + BLOCK_OVERHEAD`，
 * 这里对齐它：把 `name` 与 `arguments` 的字符数都算进去。
 *
 * ## 只算**会发给上游**的部分
 *
 *   · user 的 content
 *   · assistant 的 content + tool_calls 的 name/arguments
 *   · tool 的 content
 *
 * **不算 reasoning** —— 它不回传给模型（`loop.py` 的 `to_message()`
 * 只带 `content`），算进去会让"当前窗口占用"虚高。
 */
export function conversationChars(
  messages: ReadonlyArray<{ role: string; payload: Record<string, unknown> }>,
): number {
  let chars = 0;
  for (const m of messages) {
    if (m.role === 'system') continue; // 系统提示词单独算

    const c = m.payload.content;
    if (typeof c === 'string') chars += c.length;

    // assistant 的工具调用：name + arguments 都会进下一轮请求
    const calls = m.payload.tool_calls;
    if (Array.isArray(calls)) {
      for (const call of calls) {
        if (typeof call !== 'object' || call === null) continue;
        const fn = (call as { function?: unknown }).function;
        if (typeof fn !== 'object' || fn === null) continue;
        const { name, arguments: args } = fn as { name?: unknown; arguments?: unknown };
        if (typeof name === 'string') chars += name.length;
        if (typeof args === 'string') chars += args.length;
      }
    }
  }
  return chars;
}
