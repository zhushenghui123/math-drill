/**
 * 后端契约的 TypeScript 表达。
 *
 * ⚠️ **这个文件的每一行都对着 `v2/server/` 的真实代码核过**，
 *    不是凭记忆写的。上一轮我就因为"以为心跳是 JSON"这类事
 *    被外审抓了 10 处。
 *
 * 改这个文件之前，先看 `v2/server/api.py` 和 `v2/server/events.py`。
 */

// ============================================================
// 基础
// ============================================================

/** 会话。 */
export interface Session {
  id: string;
  title: string;
  created_at: string;
  /** ISO 时间。**消息落库、改标题时都会推进**（后端 `append_message_full` 同事务更新）。 */
  updated_at: string;
}

/** 会话详情：比列表多一个 `active_run_id`。 */
export interface SessionDetail extends Session {
  /**
   * 当前活跃 Run。
   *
   * 前端打开会话时靠它决定"要不要订阅接上"：
   *   · 非 null → 订阅 `/api/runs/{id}/events?after=<已收最大 seq>`
   *   · null    → 只拉历史，不订阅
   */
  active_run_id: string | null;
}

/**
 * 一条已落库的消息。
 *
 * `payload` 是 OpenAI 协议形状（`{role, content, tool_calls?, tool_call_id?}`），
 * 原样存、原样取 —— 前端不要假设里面一定有 `content`。
 */
export interface Message {
  id: string;
  /** 会话内单调递增的排序键。**不要拿它当数组下标**（见 Attempt.after_message_seq）。 */
  seq: number;
  role: 'system' | 'user' | 'assistant' | 'tool';
  run_id: string | null;
  payload: Record<string, unknown>;
  /**
   * 观测元数据，**不是**协议的一部分（后端单独存 `Message.meta_json`）。
   *
   * 目前只有 tool 消息带 `{ok}`。
   *
   * ⚠️ 三个值含义完全不同：
   *   · `{ok: true}`  → 工具成功
   *   · `{ok: false}` → **确定失败**，可安全重试
   *   · `{ok: null}`  → **未确认**（超时/连接断开），重试可能造成重复副作用
   *   · `null`        → 旧数据没有这个字段，渲染成"未知"，**不要当成成功**
   */
  meta: MessageMeta | null;
}

/**
 * 一次上游调用的 token 拆桶。
 *
 * ## 口径是实测确定的，不是照文档写的
 *
 * 锚点：`uncached_input + cache_read + cache_write === prompt_total`。
 * 后端在落库前对这个等式做**降级**处理（不成立时把输入侧置空、
 * 在 `problem` 里记原因，绝不对抗主链路）—— 所以能通过校验的值可信。
 *
 * ⚠️ `reasoning ⊆ output`，**不是并列**。UI 写成「输出 64（其中推理 51）」，
 *    绝不能把两者相加（那会让输出翻倍）。
 */
export interface MessageUsage {
  /** 未缓存输入（上游已减掉缓存部分） */
  uncached_input: number | null;
  /** 缓存读取 */
  cache_read: number;
  /** 缓存写入（分 TTL 桶累加；Go 线路恒 0） */
  cache_write: number;
  /** 输出，**含** reasoning */
  output: number | null;
  /**
   * 推理 token。`null` = 上游没报这项（不是 0）。
   *
   * ⚠️ 渲染时要区分：`null` 不显示括号；`0` 也不显示（写「其中推理 0 tok」
   *    是噪音）；只有 `> 0` 才显示。
   */
  reasoning: number | null;
  /** 上游自报的 prompt 总量，仅用于自检与对账 */
  prompt_total: number | null;
  billing_source: string | null;
  model: string | null;
}

/**
 * 一次上游调用的耗时（毫秒）。
 *
 * ⚠️ 全部可能缺失：`ttft_ms` / `decode_ms` 在"一个可见增量都没有"时为
 *    `undefined`（空回复），`llm_ms` 则总是有值。
 *
 * ⚠️ `output_tokens` **不是后端字段** —— 它是 `turnUsage.ts` 聚合一轮时
 *    塞进来的 TPS 分子（"既有 decode 又有 output"的那几步的 output 之和）。
 *    单条消息的 timing 里不会有它。
 */
export interface MessageTiming {
  llm_ms?: number;
  ttft_ms?: number;
  decode_ms?: number;
  /** 工具执行总耗时（毫秒）。**只在轮的聚合结果里出现**，单条消息没有。 */
  tool_ms?: number;
  /** 仅聚合结果携带：与 `decode_ms` 成对的 output 之和（TPS 分子）。 */
  output_tokens?: number;
}

/**
 * `meta_json` 的形状。
 *
 * 一个字段同时承载两类东西：
 *   · assistant 消息 → `usage` + `timing`
 *   · tool 消息      → `ok` + `duration_ms`
 *
 * 全部可选，因为历史数据里可能只有其中一部分（功能是逐步加的）。
 * **任何地方都不得假设某个字段一定在**。
 */
export interface MessageMeta {
  ok?: boolean | null;
  duration_ms?: number;
  usage?: MessageUsage | null;
  timing?: MessageTiming;
  /**
   * 这次工具调用**走过审批**时的结局（`loop.py` 的 `meta["approval"] = run.approval`）。
   *
   * 取值来自 `run_manager` 的 outcome：`allowed-once`（本次批准）、
   * `rejected`（用户拒绝）、`cancelled` / `unavailable`（轮次被取消 / 审批作废）。
   *
   * ⚠️ **只有走过审批的工具才有这个字段** —— 不是恒 null。所以
   *    `undefined` 表示"这个工具本来就不需要审批"，不是"审批没记录"。
   */
  approval?: string;
  /**
   * 这是**本 Run 内的第几步**（1-based）。
   *
   * ⚠️ 字段名是 `step`，**不是 `turn`**。后端循环变量叫 `turn`，
   *    但它每次 Run 从 1 重算 —— 语义是 DSH 的 `step`。
   *    轮数用 `run_id` 去重得出，步号用这个。
   *
   * ⚠️ 前端目前**不消费**它（落库只是为将来能定位到具体步）。
   *    旧数据没有这个字段。
   */
  step?: number;
}

/**
 * 一次未成功的尝试。
 *
 * 失败的那一轮**没有 message 落库**（工具调用整批丢弃），所以历史里
 * 看不到任何失败痕迹 —— 只能靠这个类型渲染。
 */
export interface Attempt {
  id: string;
  run_id: string;
  turn: number;
  /**
   * 三态：
   *   · `false` → 确定失败，可安全重试
   *   · `null`  → 未确认，重试可能重复
   */
  ok: boolean | null;
  /** 机器可读分类，如 `upstream_timeout` / `too_many_tool_calls`。 */
  category: string;
  /** 人类可读说明。 */
  detail: string;
  /** 是否被中断（用户取消 / 服务关闭）。 */
  interrupted: boolean;
  /**
   * 埋点：写这条 attempt 时，该会话的最大 `message.seq`。
   *
   * ⚠️ **它不是数组下标**，而是"锚点"—— 表示"插在 seq=该值的消息之后"。
   *    排序时应与 message 一起按 `(anchorSeq, kindOrder)` 归并，
   *    message 的 kindOrder=0，attempt 的=1。
   *
   *    为什么不能当下标：`message.seq` 是 1-based 且包含 tool 消息
   *    （一条 assistant + 两条 tool 占 3 个 seq），一旦前端把 tool
   *    合并进 assistant，或者多条 attempt 共享同一个 after_message_seq，
   *    当下标必错位。
   */
  after_message_seq: number;
  created_at: string;
}

/** 提交指令的响应。 */
export interface RunCreated {
  run_id: string;
  session_id: string;
  /**
   * 刚落库的这条 user 消息。
   *
   * 为什么给：拿到 `run_id` 就要立刻渲染这条提问。如果只给 run_id，
   * 前端只能乐观插入一个自己编的 seq —— 而这一轮如果失败，
   * `attempt_recorded` 会带回 `after_message_seq=<真实 seq>`，
   * 拿编的 seq 去比，痕迹必然插错位置。
   */
  user_message: Message;
}

/** 409 的 body（**平铺**，`create_run` 和 `delete` 两处一致）。 */
export interface ConflictBody {
  detail: string;
  /** 空串表示这条 409 不是单活冲突导致的。 */
  active_run_id: string;
  /**
   * 机器可读的**原因码**（后端 `api.py::_conflict` 的第三个参数）。
   *
   * ⚠️ 审批端点的三种 409 结论完全不同，只看 `detail` 分不出来：
   *   · `already_resolved` → 这次审批已经处理过了（别重试）
   *   · `approval_voided`  → 这轮已结束，待决审批已作废
   *   · `run_not_waiting`  → 这轮已经不在等待审批
   *
   * 审批的 409 里 `active_run_id` 是**空串**（`_conflict(detail, None, code)`），
   * 所以不能靠它判断"是不是单活冲突"。
   *
   * 单活冲突那种 409 没有这个字段（后端默认 `null`）。
   */
  code?: 'already_resolved' | 'approval_voided' | 'run_not_waiting' | null;
}

// ============================================================
// 事件
// ============================================================

/** Run 的终态。`null` 只在 `reason="run_not_found"` 时出现。 */
export type RunStatus =
  | 'completed'
  | 'cancelled'
  | 'failed'
  | 'interrupted'
  | null;

/** 工具执行结局的三态。 */
export type ToolOk = boolean | null;

/**
 * 持久事件（有 `seq`，可回放）。
 *
 * 后端 `PERSISTED_EVENT_TYPES` 的白名单，一一对应。
 */
export interface PersistedEventMap {
  run_started: { session_id: string };
  turn_started: { turn: number };
  message_committed: {
    role: string;
    turn: number;
    tool_results?: number;
    /** 与 `GET /messages` 的 `Message` **同形** —— 可直接 upsert 进历史。 */
    messages: Message[];
  };
  /** payload 就是 `Attempt`，与 `GET /attempts` 同形。 */
  attempt_recorded: Attempt;
  tool_started: {
    turn: number;
    id: string;
    name: string;
    /** **原始 JSON 字符串**，不解析 —— 与持久化 messages 里的形状一致。 */
    arguments: string;
  };
  tool_finished: {
    turn: number;
    id: string;
    name: string;
    ok: ToolOk;
    /** 最多 4096 字符的预览。 */
    output_preview: string;
    /** 真实完整长度（可能远大于 preview）。 */
    output_len: number;
    truncated: boolean;
    /**
     * 原始参数 JSON 字符串，**恒带**（与 `tool_started.arguments` 同名同形）。
     *
     * ⚠️ 参数校验失败 / 硬护栏拦截 / 用户拒绝这三条路径**没有前置
     *    `tool_started`**，前端没有任何别的来源能拿到参数 ——
     *    所以 `projection.ts` 在 draft 里找不到该 tool id 时要靠它补一条记录。
     */
    arguments?: string;
    /** 有没有真的进过执行。`false` = 从未开始（被拒 / 被拦 / 校验失败）。 */
    started?: boolean;
    /** 工具执行耗时（毫秒）。 */
    duration_ms?: number;
    /**
     * 喂回模型那一份有没有被头尾截断（`loop.py::truncate_tool_output`）。
     *
     * ⚠️ 与 `truncated` 是**两把尺子**：`truncated` 管给人看的预览，
     *    这个管进 `messages` 与下一轮上下文的正文。`output_len` 两者都是真全长。
     */
    model_output_truncated?: boolean;
  };
  run_finished: { status: RunStatus; reason: string };
  /** 高危工具调用等人工决断。`run_manager._request_approval_txn` 落库，字段与 events 一致。 */
  approval_requested: {
    approval_id: string;
    call_id: string;
    turn: number;
    tool_name: string;
    /** 原始 JSON 字符串（与 `tool_started.arguments` 同名同形）。 */
    arguments: string;
    /** 为什么这个调用被拦下来等审批（给人看的一句话）。 */
    reason: string;
  };
  /** 决断兑现。`outcome` 是 `allowed-once` / `rejected` / `cancelled` / `unavailable`。 */
  approval_resolved: {
    approval_id: string;
    call_id: string;
    outcome: string;
  };
}

/**
 * 瞬态事件（`seq=0`，不落库，不发 `id:` 行）。
 */
export interface TransientEventMap {
  text_delta: {
    turn: number;
    delta: string;
    /**
     * 该 turn 内的**累计字符数**（这段 delta 结束后的值）。
     *
     * ⚠️⚠️ 它是不透明的单调整数坐标，**只许做大小比较**。
     *
     *     Python 的 `len(str)` 数 Unicode code point，JS 的 `str.length`
     *     数 UTF-16 code unit —— 一个 emoji 在 Python 是 1、在 JS 是 2。
     *     拿它去 `slice()` 或和 `text.length` 比，一定会错位。
     *
     * ⚠️ 它和 `turn` 必须**成对使用**：`start_turn` 会把 offset 重置为 0，
     *    只记 offset 会把下一轮的前 N 个字符全部误丢。
     */
    offset: number;
  };
  /**
   * 思考过程增量（模型的内部推理，**不是回答**）。
   *
   * ⚠️ 与 `text_delta` 完全独立：
   *   · 不进对话历史（不回传给模型）
   *   · `offset` 是 reasoning 自己的计数，**不能**和 `text_delta.offset` 混比
   *   · 只在"模型确实输出了 reasoning"时出现（DeepSeek / o 系列）
   */
  reasoning_delta: {
    turn: number;
    delta: string;
    /** 该 turn 内 **reasoning** 的累计字符数，与正文坐标无关。 */
    offset: number;
  };
  stream_snapshot: {
    turn: number;
    /** 客户端刷新时，这一轮已经生成的全部文本。**覆盖式**赋值。 */
    text: string;
    /** 同 `text_delta.offset`。 */
    offset: number;
    /**
     * 这一轮到目前为止的**思考过程**（覆盖式）。
     *
     * ⚠️ 少了它，模型思考十几秒期间刷新页面会整段丢推理内容 ——
     *    那时 `text` 还是空的，而 reasoning 已经攒了一大段。
     *    与 `reasoning_delta` 同一个含义，坐标用 `reasoning_offset`。
     */
    reasoning: string;
    /** 同 `reasoning_delta.offset`。与正文的 `offset` 无关。 */
    reasoning_offset: number;
  };
  /** 服务端主动提示。目前只用于"慢订阅者被踢"。 */
  notice: { reason: string; detail: string };
}

export type PersistedEventType = keyof PersistedEventMap;
export type TransientEventType = keyof TransientEventMap;
export type EventType = PersistedEventType | TransientEventType;

/** 一条事件（SSE 里的 `data:` 行解析出来的对象）。 */
export type AgentEvent = {
  [K in EventType]: {
    type: K;
    /** 持久事件是 run 内单调递增的序号；**瞬态事件恒为 0**。 */
    seq: number;
    data: K extends PersistedEventType
      ? PersistedEventMap[K]
      : K extends TransientEventType
        ? TransientEventMap[K]
        : never;
  };
}[EventType];

// ============================================================
// SSE 帧
// ============================================================

/**
 * 心跳。
 *
 * ⚠️⚠️ **它是 SSE 注释帧，不是 JSON。**原始字节是：
 *
 *     : keep-alive\n\n
 *
 * 后端 `api.py` 直接 `yield b": keep-alive\n\n"`。
 * 它**没有** `data:` 前缀、没有 `event:`、没有 `id:`。
 *
 * 客户端只该拿它重置超时计时，**绝不推进 `lastSeq`**。
 * （我上一轮的计划里把它写成 `data:{"__heartbeat__":true}`，是错的。）
 */
export const HEARTBEAT_LINE_PREFIX = ':';

/** 判断一行是不是心跳/注释帧。 */
export function isCommentLine(line: string): boolean {
  return line.startsWith(HEARTBEAT_LINE_PREFIX);
}

// ============================================================
// 类型守卫
// ============================================================

const PERSISTED_TYPES = new Set<string>([
  'run_started',
  'turn_started',
  'message_committed',
  'attempt_recorded',
  'tool_started',
  'tool_finished',
  'run_finished',
  'approval_requested',
  'approval_resolved',
]);

const TRANSIENT_TYPES = new Set<string>([
  'text_delta',
  'reasoning_delta',
  'stream_snapshot',
  'notice',
]);

export function isPersistedEventType(t: string): t is PersistedEventType {
  return PERSISTED_TYPES.has(t);
}

export function isTransientEventType(t: string): t is TransientEventType {
  return TRANSIENT_TYPES.has(t);
}

export function isEventType(t: string): t is EventType {
  return PERSISTED_TYPES.has(t) || TRANSIENT_TYPES.has(t);
}
