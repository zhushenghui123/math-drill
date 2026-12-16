/**
 * 投影：把 (messages, attempts, draft) 拍平成渲染用的数组。
 *
 * ## 这个文件存在的唯一理由
 *
 * **渲染层永远不该知道"这一条是不是正在流"。**
 *
 * 如果渲染层拿到 `isLive` 这类 prop，就一定会写出两套 UI ——
 * 流式一套、落库后一套。然后它们会慢慢不一致：流式时工具行能展开，
 * 落库后不能；流式时代码块不高亮，落库后突然高亮并跳一行。
 *
 * DSH 自己也这么做（`dsh-client-ui-chat/lib/client.js` 的
 * `projectAssistant()`：流式和落库产出**同一种节点**，只有 `status`
 * 不同，`key` 稳定，React 只做增量更新）。
 *
 * ## 硬约束
 *
 * `TimelineItem` 只有三种一级节点：`user` / `assistant` / `attempt`。
 * **没有 `streaming` 这一种。** 流式只是 `assistant` 的
 * `status: 'streaming'`，DOM 结构完全不变。
 */

import type { Attempt, AgentEvent, Message, MessageTiming, MessageUsage } from './types';

// ============================================================
// 类型
// ============================================================

export interface ToolCall {
  /** 工具调用 id，与服务端的 `tool_started.id` 对应。 */
  id: string;
  name: string;
  /** 原始 JSON 字符串，**不解析** —— 与持久化 messages 里的形状一致。 */
  arguments: string;
}

export interface ToolResult {
  ok: boolean | null;
  preview: string;
  len: number;
  truncated: boolean;
  /**
   * 工具执行耗时（毫秒），来自 tool 消息的 `meta.duration_ms`。
   *
   * ⚠️ 它**不在** assistant 的 `timing.llm_ms` 里 —— 那是模型调用时间。
   *    「本轮用量」的「总用时」要把两者加起来才是真实墙钟时间，
   *    所以这里必须一路带上来（原先这个字段完全没被投影过）。
   *
   * `undefined` = 这条 tool 消息没有 duration_ms（旧数据）。
   */
  durationMs?: number;
  /**
   * 走过审批时的结局（`MessageMeta.approval`），取值 `allowed-once` / `rejected` /
   * `cancelled` / `unavailable`。
   *
   * ⚠️ `result.approval === 'rejected'` **不是执行失败** —— 工具压根没跑。
   *    渲染层必须把它和"跑了但失败了"分开（`ToolCard` 的「已拒绝」标签）。
   *
   * `undefined` = 这个工具本来不需要审批。
   */
  approval?: string;
  /**
   * 喂回模型那一份**有没有被头尾截断**（`tool_finished.model_output_truncated`）。
   *
   * ⚠️ 与 `truncated` 是**两把尺子**：`truncated` 管给人看的预览（4096 字符），
   *    这个管进 `messages` 表与下一轮上下文的正文（`max_tool_output_chars`）。
   *    用户该知道"模型看到的那一份比我看的还短" —— 否则他会奇怪模型为什么
   *    说"你的输出我只看得到开头和结尾"。
   *
   * 只有**流式**（draft）阶段有值：落库的 tool 消息 meta 里没有这一列。
   */
  modelOutputTruncated?: boolean;
  /**
   * 这次调用**有没有真的进过执行**（`tool_finished.started`）。
   *
   * ⚠️ 只在**流式**（draft）阶段有值：落库的 tool 消息 meta 里没有这一列。
   *    `false` = 参数校验失败 / 硬护栏拦截 / 用户拒绝 —— 一条从未开始的调用。
   */
  started?: boolean;
}

/** assistant 消息里的一个块，按到达顺序排列。 */
export type Block =
  | { type: 'text'; text: string }
  | { type: 'tool'; call: ToolCall; result?: ToolResult };

export type AssistantStatus = 'streaming' | 'settled';

export type TimelineItem =
  | { kind: 'user'; key: string; msg: Message }
  | {
      kind: 'assistant';
      key: string;
      status: AssistantStatus;
      turn: number;
      blocks: Block[];
      /** 该条消息落库后的 id；流式为 null。 */
      msgId: string | null;
      /**
       * 这一项是不是 `role: 'system'` 的消息。
       *
       * ⚠️ `system` 在投影里走和 assistant 相同的分支（它没有工具、
       *    只有文本）。但**它不是一轮的成员** —— 后端目前不把 system
       *    写进 messages 表，所以这是防御性的；一旦有持久化系统提示，
       *    不区分它会把同一个 Run 的两条 assistant 切成两轮。
       */
      systemRole: boolean;
      /**
       * 这一步属于哪个 Run（= DSH 的 turn）。
       *
       * 落库消息取自 `msg.run_id`；流式 draft 拿不到（draft 里没有 run_id），
       * 所以流式项永远是 `null`。
       *
       * ⚠️ 可以是 `null`：类型上 `Message.run_id` 允许为空，
       *    旧数据里也可能真有空值。**合并同一轮时必须排除 null** ——
       *    否则两条无关的旧消息会因为 `null === null` 被粘成一轮。
       */
      runId: string | null;
      /**
       * 这一项是不是**一轮的最后一步**（该轮不会再有数据追加到它后面）。
       *
       * 「本轮用量」面板挂在这个标记上 —— 只有这样它才名副其实：
       * 一轮里若有 4 步，前 3 步不挂面板，第 4 步挂一个聚合了 4 步的面板。
       *
       * 判定见 `markTurnEnds()`：默认每一项都是末步，只有当**下一个**
       * 同类节点确定属于同一轮时才把它撤销。
       *
       * 流式项则看 `draft.turnEnded`（见 `Draft.turnEnded`）。
       */
      turnEnd: boolean;
      /**
       * 模型思考过程的累积文本（只在流式且上游确实给了 reasoning 时存在）。
       *
       * ⚠️ 只有 `status === 'streaming'` 才有意义 —— 落库消息**不带**它，
       *    因为 reasoning 不进对话历史（不回传给模型），也不该被持久化。
       */
      reasoning?: string;
      /**
       * 这一步的 token 用量与耗时（来自落库消息的 `meta`）。
       *
       * ⚠️ 只有 `status === 'settled'` 才可能有值 —— 流式期间后端还没
       *    发 usage（它在末帧才到），编一个出来会让用户看到"边写边跳"的数字。
       *
       * ⚠️ 用 `undefined` 而不是 `null`：`undefined` 表示"这条消息没有
       *    usage"（旧数据/上游没给），和"有 usage 但都是 0"是两回事。
       */
      usage?: MessageUsage;
      timing?: MessageTiming;
    }
  | { kind: 'attempt'; key: string; attempt: Attempt };

/**
 * 正在生成的那一轮（来自 `text_delta` / `stream_snapshot`）。
 *
 * ⚠️ 它**不是** `TimelineItem` 的一种。它是喂给投影的输入，
 *    投影会把它变成一个 `kind: 'assistant'` + `status: 'streaming'`。
 */
export interface Draft {
  turn: number;
  /** 已生成的文本（snapshot 覆盖 / delta 追加）。 */
  text: string;
  /** 已经声明的工具调用（来自 `tool_started`）。 */
  tools: Array<{ call: ToolCall; result?: ToolResult }>;
  /**
   * 去重坐标 `(turn, offset)`。
   *
   * ⚠️ 后端也有一份，但那份只活在**单次 SSE 连接**里。前端跨重连
   *    保持着上次连接的半成品文本，所以必须自己也维护一份。
   */
  coord: [number, number];
  /**
   * 模型的思考过程（`reasoning_delta` 累积）。
   *
   * ⚠️ 与 `text` **完全独立**：
   *   · 坐标另算（`reasoningCoord`），不能和 `coord` 混比
   *   · 不参与 `tool` 循环、不进历史
   *   · 有它且 `text` 还空 → 界面显示「正在思考」的流动光效
   *
   * 一旦正文开始（`text` 非空），思考过程就该收起 ——
   * 用户关心的是回答，不是推理草稿。
   */
  reasoning: string;
  /** reasoning 自己的去重坐标。与 `coord` 无关。 */
  reasoningCoord: [number, number];
  /**
   * 这一轮是否**已经结束**（不会再往它后面追加步骤）。
   *
   * ## 这个字段存在的唯一理由：防止面板"闪现再跳走"
   *
   * 「本轮用量」面板挂在一轮的末步上。判断"是不是末步"要看向后看
   * 有没有同一轮的后续消息 —— 但**流式期间后续消息还没落库**：
   *
   *   ① 第 1 步（tool_calls）已落库 → 此时它是数组最后一条 → 判成末步
   *   ② 面板出现，用户看到「本轮用量 800 tok」
   *   ③ 第 2 步开始流式（draft 出现，run_id 未知）
   *   ④ 2 秒后第 2 步落库 → 第 1 步不再是末步 → 面板**消失**，
   *      跳两步到第 2 步下面
   *
   * 用户看到的是一个数字闪现又跳走。所以只要 draft 存在，
   * 就说明"这一轮还没完"，前一条 settled 的 assistant **不能**算末步。
   *
   * 流式项自己什么时候算末步：默认**不算**（因为它后面肯定还有
   * `message_committed`），只有收到明确信号才置真：
   *   · `run_finished`（流结束，final 消息已落库）
   *   · `message_committed` 后的那一帧（正文已提交，本轮收尾）
   *
   * 见 `applyEventToDraft` 的 `turnEnded` 赋值与 `store` 的清除时机。
   */
  turnEnded: boolean;
}

export function emptyDraft(): Draft {
  return {
    turn: 0,
    text: '',
    tools: [],
    coord: [0, 0],
    reasoning: '',
    reasoningCoord: [0, 0],
    turnEnded: false,
  };
}

// ============================================================
// 投影
// ============================================================

export interface ProjectionInput {
  messages: readonly Message[];
  attempts: readonly Attempt[];
  /** 正在生成的那一轮；没有就传 null。 */
  draft: Draft | null;
  /**
   * 当前活跃 Run 的 id（`store.activeRunId`）。
   *
   * ## ⚠️ 这个字段是为修一个真 bug 而加的
   *
   * 我原先用 `draft !== null` 当"这一轮还没完"的信号。外审把它打断了，
   * 理由我自己复现确认了：
   *
   *   · **每一轮新提问流式时，上一轮的面板都会消失。**
   *     因为 `draft !== null` 在用户发第 2 轮消息时也为真，
   *     而我的实现从数组末尾倒找**第一条 settled assistant** 就把它的
   *     `turnEnd` 置 false —— 那条恰好是**上一轮的末步**。
   *     用户看到的：发了新问题 → 上一轮的「本轮用量」凭空消失 →
   *     新轮结束后又弹回来。而且如果刚才展开了上一轮面板看明细，
   *     它会卸载重挂，本地 `useState` 归零自动收起。
   *
   *   · **多步工具调用在两步之间仍会闪。**
   *     `message_committed` 是同步清 draft 的，而 `turn_started` 要等
   *     下一帧 rAF 才 flush —— 那段空窗里 `draft === null`，
   *     抑制规则根本不生效。
   *
   * 所以判据换成 **「这一项属于当前活跃 Run，且它发过工具调用」**：
   * 只有这样的项才可能还有后续步骤，才需要抑制。
   * 上一轮的项 `runId !== activeRunId`，一律不碰。
   */
  activeRunId: string | null;
}

/**
 * 按 `tool_call_id` 找对应的 tool block。
 *
 * 找不到返回 `null`（而不是回退到最后一个 block）—— 回退是错的：
 * 悬空结果挂错位置会静默污染别的工具卡片。
 *
 * 用 `findLast` 语义（同一 id 重复出现时取最后一个）是为了容忍历史里
 * 偶发的重复 tool call id；正常数据里 id 唯一，取哪个都一样。
 */
function findToolBlock(blocks: Block[], callId: unknown): Extract<Block, { type: 'tool' }> | null {
  if (typeof callId !== 'string' || callId === '') return null;
  for (let i = blocks.length - 1; i >= 0; i -= 1) {
    const b = blocks[i];
    if (b !== undefined && b.type === 'tool' && b.call.id === callId) return b;
  }
  return null;
}

/**
 * 把三份数据拍平成一条有序的渲染时间线。
 *
 * ## 排序规则（这是最容易出错的地方）
 *
 * message 用 `seq` 排；attempt 用 `after_message_seq` **锚定**，
 * 插在 `seq === after_message_seq` 的那条消息**之后**。
 *
 * ⚠️ `after_message_seq` **不是数组下标**，是"锚点"。
 *    `message.seq` 是 1-based 且包含 tool 消息（一条 assistant +
 *    两条 tool 占 3 个 seq），一旦把 tool 合并进 assistant，
 *    拿它当下标必错位。
 *
 * 同锚点时，message 在前、attempt 在后（kindOrder：msg=0, attempt=1）。
 */
export function project(input: ProjectionInput): TimelineItem[] {
  const { messages, attempts, draft, activeRunId } = input;

  // 每条 message 折叠成**一个** TimelineItem（可能含多个 block），
  // 用它的 seq 当锚点。attempt 也挂到锚点上，靠 order 决定同锚点的先后。
  const keyed: Array<{ item: TimelineItem; anchor: number; order: number }> = [];

  let pending: Extract<TimelineItem, { kind: 'assistant' }> | null = null;
  let pendingAnchor = 0;

  const flushPending = (): void => {
    if (pending === null) return;
    keyed.push({ item: pending, anchor: pendingAnchor, order: 0 });
    pending = null;
  };

  for (const msg of messages) {
    if (msg.role === 'user') {
      flushPending();
      keyed.push({
        item: { kind: 'user', key: `m:${msg.id}`, msg },
        anchor: msg.seq,
        order: 0,
      });
      continue;
    }

    if (msg.role === 'tool') {
      // ⚠️ tool 消息**不单独成项** —— 挂到最近 assistant 节点里**对应的**
      //    tool block 上。否则界面上会变成「一段文字 → 孤立工具卡片」。
      //
      //    ⚠️ 必须按 `tool_call_id` 精确匹配，**不能用 blocks[last]**：
      //    一轮 assistant 可以同时发多个 tool call（`[c1, c2]`），
      //    结果消息的到达顺序不保证与调用顺序一致。用 last 会让两条结果
      //    都写到 `c2` 上 —— `c1` 永久悬空、`c2` 被覆盖，而且**不报错**。
      //
      //    找不到就丢：悬空 tool（畸形历史/中断残留）强行渲染只会误导用户。
      if (pending === null) continue;
      const target = findToolBlock(pending.blocks, msg.payload.tool_call_id);
      if (target === null) continue;
      target.result = {
        // `meta === null` 是旧数据 —— 渲染成"未知"，**不要当成成功**。
        //
        // ⚠️ 用 `?? null` 而不是 `msg.meta.ok`：`meta` 的类型是
        //    `MessageMeta | null`，而 `ok` 本身也是可选的
        //    （同一条 tool 消息将来可能只带 `duration_ms`）。
        //    `undefined` 和 `null` 在这里必须归一成同一个值 ——
        //    否则 `ToolCard` 里 `ok === null` 的判断会把 undefined 漏掉，
        //    把它当成功（绿勾）渲染，那是在给一条失败记录伪造成功标记。
        ok: msg.meta?.ok ?? null,
        preview: typeof msg.payload.content === 'string' ? msg.payload.content : '',
        len: typeof msg.payload.content === 'string' ? msg.payload.content.length : 0,
        truncated: false,
        // 只在真的有值时带上 —— 用 `undefined` 表示"没有数据"，
        // 和"耗时 0 毫秒"区分开（后者不可能，工具至少要花点时间）。
        ...(typeof msg.meta?.duration_ms === 'number' ? { durationMs: msg.meta.duration_ms } : {}),
        // ⚠️ 只有**走过审批**的工具才有 `meta.approval`（loop.py 里是 `if ... is not None`）。
        //    带上它，刷新页面之后仍能看出这一条曾被「已批准」或「已拒绝」——
        //    否则审批结论只活在流式那张卡片里，一刷新就没了。
        ...(typeof msg.meta?.approval === 'string' ? { approval: msg.meta.approval } : {}),
      };
      continue;
    }

    // assistant（含 system，它们没有工具，当普通文本节点处理）
    flushPending();

    const text = typeof msg.payload.content === 'string' ? msg.payload.content : '';
    const blocks: Block[] = [];
    if (text !== '') blocks.push({ type: 'text', text });
    for (const call of extractToolCalls(msg.payload)) {
      blocks.push({ type: 'tool', call });
    }

    pending = {
      kind: 'assistant',
      key: `m:${msg.id}`,
      status: 'settled',
      turn: 0, // 落库消息不带 turn —— 排序用 seq，见 pendingAnchor
      blocks,
      msgId: msg.id,
      runId: msg.run_id,
      systemRole: msg.role === 'system',
      // 先按"我就是末步"写，`markTurnEnds` 会撤销不该是的那些
      turnEnd: true,
      // 有 usage 才挂上。用 `undefined` 而不是 `null`：
      // 下游统一写 `item.usage !== undefined`，两个"空"值混用会漏判。
      ...(msg.meta?.usage ? { usage: msg.meta.usage } : {}),
      ...(msg.meta?.timing ? { timing: msg.meta.timing } : {}),
    };
    pendingAnchor = msg.seq;
  }
  flushPending();

  // ---- attempts：锚定在 after_message_seq 之后 ----
  for (const a of attempts) {
    keyed.push({
      item: { kind: 'attempt', key: `a:${a.id}`, attempt: a },
      anchor: a.after_message_seq,
      // 同锚点时 attempt 排在消息**后面**（痕迹属于"这轮之后发生的事"）
      order: 1,
    });
  }

  keyed.sort((x, y) => (x.anchor !== y.anchor ? x.anchor - y.anchor : x.order - y.order));

  const out: TimelineItem[] = keyed.map((x) => x.item);

  // ---- 正在生成的那一轮 ----
  if (draft !== null) {
    const blocks: Block[] = [];
    if (draft.text !== '') blocks.push({ type: 'text', text: draft.text });
    for (const t of draft.tools) {
      blocks.push(
        t.result === undefined
          ? { type: 'tool', call: t.call }
          : { type: 'tool', call: t.call, result: t.result },
      );
    }
    out.push({
      kind: 'assistant',
      // ⚠️ key 与落库后不同（`draft:N` vs `m:<id>`），这是唯一不可避免的
      //    一处切换 —— 我们不可能预知数据库会给什么 id。
      //
      //    关键约束：切换时 DOM 结构**不变**（都是 assistant + blocks），
      //    但 React 会重挂这棵子树。所以 `AssistantTurn` 内部
      //    **不许持有本地 UI 状态**（比如工具行展开态）——
      //    展开态必须存在 store 里，按 toolId 索引。
      key: `draft:${draft.turn}`,
      status: 'streaming',
      turn: draft.turn,
      blocks,
      msgId: null,
      // draft 里没有 run_id（它来自 SSE 事件，事件不带 run_id）
      runId: null,
      systemRole: false,
      // 流式项默认**不是**末步 —— 后面还有 `message_committed`
      turnEnd: draft.turnEnded,
      // 只在真有内容时挂上 —— 空字符串会让下游's 有思考''判断变成无意义的分支
      ...(draft.reasoning === '' ? {} : { reasoning: draft.reasoning }),
    });
  }

  markTurnEnds(out, activeRunId);
  return out;
}

/**
 * 给每一项算出「是不是本轮末步」。
 *
 * ## 规则
 *
 * 1. **没进过工具循环的 assistant 一定是末步。**
 *    后端 `loop.py` 只在 `reply.has_tool_calls` 时继续下一轮；
 *    一条落库的 assistant 消息若**没有** tool_calls，它这一轮就结束了。
 *    这条规则不看邻居，所以对"切会话/刷新导致部分消息缺失"的历史也成立。
 *
 * 2. **有 tool_calls 的 assistant**，向后找下一条 assistant：
 *    · 同一 `run_id`（且两个 runId 都非 null）→ **不是**末步
 *    · 找不到 / 不同 run → 是末步（中断的轮次就停在这里）
 *
 * 3. **draft 存在时，最后一条 settled 的 assistant 一律不算末步。**
 *    因为 draft 意味着"还有一步没落库"，它必然属于同一个 Run。
 *    （后端一个会话同时只有一个活跃 Run，见单活索引）
 *
 *    ⚠️ 少了这一条，多步工具调用会出一个难看的闪跳：第 1 步先挂上面板，
 *       第 2 步落库后面板消失、跳到下面去（细节见 `Draft.turnEnded` 的注释）。
 *
 * ## 为什么不像 DSH 那样完全靠 turn 坐标
 *
 * DSH 的每个节点自带 `turn`，`node.turn !== next.turn` 就判定轮结束。
 * 我们的落库消息**只有 `seq` 和 `run_id`**（`turn` 落库时被刻意丢弃，
 * 因为它每次 Run 从 1 重算，见 `stats.ts` 文件头）。
 * 所以这里用 `run_id` + tool_calls 形态来重建同一个判断。
 */
function markTurnEnds(items: TimelineItem[], activeRunId: string | null): void {
  // 先按规则 1/2 逐个判
  for (let i = 0; i < items.length; i += 1) {
    const item = items[i];
    if (item === undefined || item.kind !== 'assistant') continue;
    // ⚠️ `system` 不算一轮的成员。
    //
    //    后端目前不把 system 写进 messages 表，所以这段现在是防御性的。
    //    但一旦有持久化的系统提示/导入历史，它会走下面同样的分支：
    //    一条 system 会被规则 1 判成"没有 tool_calls 的末步"，
    //    从而**切碎它前后同一个 Run 的两条 assistant**，
    //    并把「本轮用量」挂到系统消息上。
    //    → 直接把 system 标成末步但不参与"下一条 assistant"的搜索是错误的，
    //      最干净的做法是让它根本不进入这套判定：不改变 turnEnd，也不被当作 next。
    if (item.msgId !== null && isSystemItem(item)) {
      item.turnEnd = false;
      continue;
    }
    if (item.status === 'streaming') continue; // draft 自己说了算（见下）

    const hasToolCalls = item.blocks.some((b) => b.type === 'tool');
    if (!hasToolCalls) {
      // 规则 1：没进工具循环 = 这一轮到此为止
      item.turnEnd = true;
      continue;
    }

    /*
     * ⚠️⚠️ 抑制判定必须**先于**"向后找下一条 assistant"。
     *
     *     我第一版把抑制放在 `nextAssistant === null` 分支里，结果是：
     *     流式 draft 就在后面（`runId` 为 null），规则 2 算出 `sameRun = false`
     *     → `turnEnd = true` → **抑制完全没生效**。
     *
     *     实测症状（我自己的调试脚本抓到的）：
     *       ITEM m:a1 runId=run-1 turnEnd=true blocks=[tool]
     *       ITEM draft:2 runId=null turnEnd=false
     *
     *     ⚠️ 第四轮外审进一步指出：`isLiveMember` 之后的"向后扫描"
     *        对**被抑制的项是白扫的**。所以顺序调成：
     *        抑制先判 → 命中就 continue（省掉扫描）→ 只有没被抑制的才扫。
     *        语义完全不变，但不再做无用功。
     */
    if (isLiveMember(item, activeRunId)) {
      item.turnEnd = false;
      continue;
    }

    // 规则 2：向后找下一条 assistant（跳过 system）
    let nextAssistant: Extract<TimelineItem, { kind: 'assistant' }> | null = null;
    for (let j = i + 1; j < items.length; j += 1) {
      const n = items[j];
      if (n === undefined || n.kind !== 'assistant') continue;
      if (n.msgId !== null && isSystemItem(n)) continue;
      nextAssistant = n;
      break;
    }

    if (nextAssistant === null) {
      item.turnEnd = true;
      continue;
    }
    // ⚠️ 必须要求两边 runId 都非 null。`null === null` 为真，
    //    会把两条无关的旧消息粘成一轮 —— 那是静默的数据错位。
    const sameRun =
      item.runId !== null && nextAssistant.runId !== null && item.runId === nextAssistant.runId;
    item.turnEnd = !sameRun;
  }
}

/**
 * 这一项是不是"当前活跃 Run 里还没走完的一步"。
 *
 * 判据：`runId` 与 `activeRunId` 相等（两边都非 null）**且**它发过工具调用。
 *
 * ## 为什么不用 `draft !== null`
 *
 * 外审用两个可复现的反例把它否掉了（我自己也复现确认）：
 *
 *   1. **每轮新提问都会误伤上一轮。** `draft !== null` 在用户发第 2 轮时也为真，
 *      而"倒找第一条 settled assistant"找到的正是**上一轮的末步** ——
 *      于是上一轮的面板在流式期间消失，新轮结束后又弹回来。
 *      用户刚展开的明细还会因为重挂而收起。
 *
 *      实测反例（外审给的）：`[u1, a1(settled, 无 tool_calls), u2, draft]`
 *      → 旧实现在流式期间把 `a1.turnEnd` 置 false，面板数为 0。
 *
 *      注意 `a1` **没有 tool_calls** —— 一轮已经答完，它绝对是末步。
 *      所以判据里必须有 `hasToolCalls`。
 *
 *   2. **多步之间的空窗期 `draft === null`。** `message_committed` 是同步
 *      清 draft 的，`turn_started` 要等下一帧 rAF 才 flush ——
 *      那段空窗里抑制规则不生效，面板照样闪。
 *
 * `activeRunId` 在整轮期间保持不变（`run_finished` 才清空），
 * 所以它能同时覆盖这两个场景。
 */
function isLiveMember(item: Extract<TimelineItem, { kind: 'assistant' }>, activeRunId: string | null): boolean {
  if (activeRunId === null || item.runId === null) return false;
  if (item.runId !== activeRunId) return false;
  return item.blocks.some((b) => b.type === 'tool');
}

/** 系统消息混进 assistant 分支时的判据（见 `TimelineItem.assistant.systemRole`）。 */
function isSystemItem(item: Extract<TimelineItem, { kind: 'assistant' }>): boolean {
  return item.systemRole;
}

/** 从 OpenAI assistant payload 里抽出 tool_calls。 */
export function extractToolCalls(payload: Record<string, unknown>): ToolCall[] {
  const raw = payload.tool_calls;
  if (!Array.isArray(raw)) return [];
  const out: ToolCall[] = [];
  for (const c of raw) {
    if (c === null || typeof c !== 'object') continue;
    const rec = c as { id?: unknown; function?: unknown };
    if (typeof rec.id !== 'string') continue;
    const fn = rec.function;
    if (fn === null || typeof fn !== 'object') continue;
    const f = fn as { name?: unknown; arguments?: unknown };
    out.push({
      id: rec.id,
      name: typeof f.name === 'string' ? f.name : '',
      arguments: typeof f.arguments === 'string' ? f.arguments : '',
    });
  }
  return out;
}

// ============================================================
// Draft 更新（事件 → draft 的唯一入口）
// ============================================================

/**
 * 把一条事件应用到 draft 上。返回新的 draft（不可变）。
 *
 * ⚠️ 这个函数是**纯的** —— 不碰 store、不碰 React。这样能被单独测，
 *    包括那个最讨厌的 `(turn, offset)` 去重。
 */
export function applyEventToDraft(
  draft: Draft,
  ev: AgentEvent,
  committedTurns: ReadonlySet<number>,
): Draft {
  switch (ev.type) {
    case 'turn_started': {
      const turn = (ev.data as { turn: number }).turn;
      // 新一轮：offset 从 0 重新计数（后端 `start_turn` 是赋值不是追加）
      return {
        turn,
        text: '',
        tools: [],
        coord: [turn, 0],
        reasoning: '',
        reasoningCoord: [turn, 0],
        // 新一轮开始 = 上一轮的 draft 作废，这一轮还在进行中
        turnEnded: false,
      };
    }

    case 'reasoning_delta': {
      const d = ev.data as { turn: number; delta: string; offset: number };

      // ① 该轮已经提交 —— 残留的 reasoning 一律丢。
      //    ⚠️ 少了这一条会复活"幽灵正在思考"：那一轮的正文早已落库，
      //    界面却在后面又冒出一次思考动画。
      if (committedTurns.has(d.turn)) return draft;

      // ② 坐标是 `(turn, offset)` 元组，和 text_delta 用同一个判据，
      //    但比较对象是 `reasoningCoord` —— 两套计数完全独立。
      if (d.turn < draft.reasoningCoord[0]) return draft;
      if (d.turn === draft.reasoningCoord[0] && d.offset <= draft.reasoningCoord[1]) {
        return draft;
      }
      if (d.turn > draft.reasoningCoord[0]) {
        // ③ 新的一轮：覆盖而不是追加，**并且把 `turn` 一起更新**。
        //    ⚠️ 原来只改了 `reasoning`/`reasoningCoord` 却没改 `turn`。
        //    后果：若这一轮没收到 `turn_started`（draft.turn 还是 0），
        //    后面 `message_committed(turn=1)` 到来时
        //    `draft.turn === turn`（0 === 1）为假，**draft 清不掉**。
        return {
          ...draft,
          turn: d.turn,
          reasoning: d.delta,
          reasoningCoord: [d.turn, d.offset],
        };
      }
      return {
        ...draft,
        reasoning: draft.reasoning + d.delta,
        reasoningCoord: [d.turn, d.offset],
      };
    }

    case 'stream_snapshot': {
      const d = ev.data as {
        turn: number;
        text: string;
        offset: number;
        reasoning?: string;
        reasoning_offset?: number;
      };
      // 覆盖式赋值 —— snapshot 是"这一轮到目前为止的全部文本"。
      //
      // ⚠️ reasoning 也必须是覆盖式：刷新页面时这一轮可能**才刚想了 10 秒**，
      //    text 还是空的，reasoning 却是全部内容 —— 以前这里只写 text，
      //    于是推理内容在刷新后凭空消失（后端那时也没把它放进 snapshot）。
      //    `?? ''` 是为了兼容没有这两个键的旧服务端 / 旧事件样本。
      return {
        ...draft,
        turn: d.turn,
        text: d.text,
        coord: [d.turn, d.offset],
        reasoning: d.reasoning ?? '',
        reasoningCoord: [d.turn, d.reasoning_offset ?? 0],
      };
    }

    case 'text_delta': {
      const d = ev.data as { turn: number; delta: string; offset: number };

      // ① 这一轮已经提交过 → 这个 delta 是残留，丢
      if (committedTurns.has(d.turn)) return draft;

      // ② 坐标已经被覆盖 → 丢（snapshot 里已经有了）
      //
      //    ⚠️ 必须是 `(turn, offset)` 元组比较，**不能用 offset 单独比**：
      //    `start_turn` 把 offset 重置为 0，只比 offset 会把下一轮的
      //    前 N 个字符全部误丢。
      if (d.turn < draft.coord[0]) return draft;
      if (d.turn === draft.coord[0] && d.offset <= draft.coord[1]) return draft;

      // ③ 跨轮跳变（没收到 turn_started 就来了新一轮的正文）
      //
      // ⚠️ 思考过程**只有在同一轮**时才保留。原来无条件保留是错的：
      //    真跨轮时会把上一轮的思考泄漏进新一轮，界面显示的是旧推理。
      if (d.turn > draft.coord[0]) {
        const sameTurn = draft.reasoningCoord[0] === d.turn;
        return {
          turn: d.turn,
          text: d.delta,
          tools: [],
          coord: [d.turn, d.offset],
          reasoning: sameTurn ? draft.reasoning : '',
          reasoningCoord: sameTurn ? draft.reasoningCoord : [d.turn, 0],
          // 跨轮跳变：新的一轮刚开始，肯定没结束
          turnEnded: false,
        };
      }

      // ④ 同一轮，追加
      return {
        ...draft,
        text: draft.text + d.delta,
        coord: [d.turn, d.offset],
      };
    }

    case 'tool_started': {
      const d = ev.data as { turn: number; id: string; name: string; arguments: string };
      return {
        ...draft,
        // 声明了工具调用 = 这一轮**必定还有下一步**（工具结果要回传给模型）。
        // 所以这里顺手把 turnEnded 复位 —— 否则若有别的路径先把它置真，
        // 面板会挂在一个明显没结束的轮上。
        turnEnded: false,
        tools: [
          ...draft.tools,
          { call: { id: d.id, name: d.name, arguments: d.arguments } },
        ],
      };
    }

    case 'tool_finished': {
      const d = ev.data as {
        turn: number;
        id: string;
        name: string;
        ok: boolean | null;
        output_preview: string;
        output_len: number;
        truncated: boolean;
        arguments?: string;
        started?: boolean;
        duration_ms?: number;
        model_output_truncated?: boolean;
      };
      const result: ToolResult = {
        ok: d.ok,
        preview: d.output_preview,
        len: d.output_len,
        truncated: d.truncated,
        // `started` 只在后端说了才算有 —— 它是一个**断言**（"从没进过执行"），
        // 而"没有这个字段"不等于 false（旧服务端 / 旧事件样本）。
        ...(typeof d.started === 'boolean' ? { started: d.started } : {}),
        ...(typeof d.duration_ms === 'number' ? { durationMs: d.duration_ms } : {}),
        ...(d.model_output_truncated === true ? { modelOutputTruncated: true } : {}),
      };
      return {
        ...draft,
        tools: draft.tools.some((t) => t.call.id === d.id)
          ? draft.tools.map((t) => (t.call.id === d.id ? { ...t, result } : t))
          : [
              // ⚠️⚠️ 找不到前置 `tool_started` 时**必须追加一条记录**。
              //
              //    有三条真实路径压根没有 `tool_started`：
              //      · 参数校验失败（模型给错类型）
              //      · 硬护栏拦截（`ToolSpec.guard` 返回了拒绝原因）
              //      · **用户点了拒绝**（工具从未开始执行）
              //    这三条后端都是直接发 `tool_finished(started=false, arguments=…)`
              //    而且**永远不会有 result 之外的来源**：只 `map` 不追加，
              //    这次调用就被**静默吞掉**，用户在时间线上看到的是
              //    "模型说要调工具，然后什么也没发生" —— 最费解的那种。
              ...
              draft.tools,
              {
                call: {
                  id: d.id,
                  name: d.name,
                  // 后端恒带；缺了给一个空对象串，保证 `prettyArgs` 显示为 `{}`
                  // 而不是把一个 "undefined" 摆给用户看。
                  arguments: d.arguments ?? '{}',
                },
                result,
              },
            ],
      };
    }

    /**
     * Run 已经结束 —— 流结束了，属于"不会再追加步骤"的明确信号。
     *
     * ⚠️ 实际上 `store.applyEvent` 收到 `run_finished` 时会**直接清掉 draft**，
     *    所以这个分支在真实链路里很少被执行。保留它是因为
     *    `applyEventToDraft` 是纯函数，谁都可以拿一串事件喂它
     *    （测试、将来的重放工具）—— 状态机本身就该是自洽的，
     *    不能依赖"调用方会在某个时机清空我"。
     */
    case 'run_finished':
      return { ...draft, turnEnded: true };

    // 持久事件不进 draft —— 它们由 `store.applyEvent` 直接写 history。
    // ⚠️ 必须**显式列出**而不是靠 default 兜底：新增一种会进 draft 的事件时，
    //    编译器才能逼我在这里做决定。
    //
    // ⚠️⚠️ `tool_started` / `tool_finished` 上面已经在自己的 case 里处理过了，
    //    **不能在这里再列一遍** —— 重复的 case 在 JS 里能跑（后面的永远
    //    不可达），但 esbuild 每次打包都会报 "Duplicate case label" 警告，
    //    把真正的警告淹掉。
    //
    //    `message_committed` **必须**列在这里：它是持久事件，
    //    由 `store.applyEvent` 直接写 history，不进 draft；
    //    但 `store.flushDraft` 是同一批队列的统一出口，
    //    漏了它会让穷尽性检查变 `never`（tsc 直接红）。
    case 'run_started':
    case 'message_committed':
    case 'attempt_recorded':
    case 'approval_requested':
    case 'approval_resolved':
    case 'notice':
      return draft;

    default: {
      // 穷尽性检查 —— 见 store.applyEvent 里同一段注释。
      // 往 AgentEvent 加新事件而这里不处理，`tsc` 直接红。
      const _exhaustive: never = ev;
      void _exhaustive;
      return draft;
    }
  }
}
