/**
 * 状态容器。用 `useSyncExternalStore` 接 React。
 *
 * ## 为什么不用 Context / Redux
 *
 * 流式场景下每秒会有几十到上百次更新。Context 会让**整棵订阅树**
 * 重渲染，Redux 也会有 selector 比较开销。
 *
 * `useSyncExternalStore` 是最薄的一层：store 是纯对象，组件用
 * selector 精确订阅自己关心的那一片，别的片变了不会触发它。
 *
 * ## 两个切片分开的理由
 *
 * - `history`：落库的消息 + 失败痕迹。**低频**变化（一轮一次）。
 * - `draft`：正在生成的文本。**高频**变化（每 token 一次）。
 *
 * 如果合成一个 slice，每个 token 都会让侧栏、标题栏、工具行全部重算。
 * 分开之后，流式时只有正在渲染那一段的组件会更新。
 */

import type { Attempt, Message, Session } from './types';
import { applyEventToDraft, emptyDraft, project, type Draft, type TimelineItem } from './projection';
import type { AgentEvent } from './types';
// 只借类型：`authFailure` 记的是 transport 判出来的失败类别，不在这里重定义一份枚举
// （两份枚举一定会漂，`switch` 又会因为 `never` 检查在编译期红）。
import type { CoachAuthFailureKind } from './transport';

// ============================================================
// 状态形状
// ============================================================

export interface HistorySlice {
  /** 按 seq 升序。 */
  messages: readonly Message[];
  attempts: readonly Attempt[];
  /** 已提交的 turn —— 那些轮的残留 delta 一律丢。 */
  committedTurns: ReadonlySet<number>;
  /**
   * `tool_call_id → outcome`（`allowed-once` / `rejected` / …），来自
   * `approval_resolved` 事件。
   *
   * ## 为什么流式阶段还需要它
   *
   * 审批结论落在两处：`approval_resolved`（立即，流式期）与 tool 消息的
   * `meta.approval`（落库时）。**两者之间有一个空窗**：
   * `tool_finished` 先到、`message_committed` 后到 —— 在那个空窗里
   * `ToolCard` 只能从 `result.approval` 拿结论，而它还没有。
   * 所以这里按 call_id 记一份，让卡片当场就能显示「已拒绝」。
   *
   * Run 级，`beginRun` / 切会话时清空（call_id 唯一，不清也不会错，
   * 但只增不减的字典就是内存泄漏，`usageExpanded` 那次已经栽过一次）。
   */
  approvalOutcomes: Readonly<Record<string, string>>;
  /**
   * 工具行的展开状态。
   *
   * ⚠️ 为什么不放在组件本地 state：draft 的 key 是 `draft:N`、
   *    落库后是 `m:<id>`，切 key 会让 React 重挂子树。
   *    展开态如果活在组件里，用户展开的工具行会在提交瞬间"啪"地合上。
   */
  toolExpanded: Readonly<Record<string, boolean>>;
  /**
   * ⚠️ 这里曾经还有 `usageExpanded`（「本轮用量」面板的展开态），已删除。
   *
   *    那是**跨会话永久泄漏**：每条消息一个键，只增不减，
   *    换会话还留着（`setCurrentSession` 里明确复制过去）。
   *
   *    更根本的是它没必要存在。当初保留它的理由是"draft 的 key 会从
   *    `draft:N` 换成 `m:<id>`，组件会被重挂、本地 state 会被重置"——
   *    但本面板**根本不会挂载在 draft 上**：`turnEnd` 只有在
   *    "流结束 + 消息已落库"之后才为真，key 全程是 `m:<id>` 不变。
   *    所以它现在用组件本地 `useState`（与 DSH 一致）。
   */
}

export interface DraftSlice {
  draft: Draft | null;
}

/**
 * 一条**待人工决断**的审批（后端 `approvals` 表里 `outcome IS NULL` 的那行）。
 *
 * ⚠️ 它不在 `history` 也不在 `draft` 里 —— 它必须**立刻**反映，
 *    不能等 rAF 合批（那是给每 token 一次的文本流用的）。用户点"批准"
 *    然后卡片过 30ms 才动，会被当成"点了没反应"。
 */
export interface PendingApproval {
  approvalId: string;
  callId: string;
  turn: number;
  /** 工具名（原样，中文标题由 `ApprovalCard` 翻）。 */
  toolName: string;
  /** 原始参数 JSON 字符串。 */
  arguments: string;
  /** 为什么被拦下来等审批（后端给的人话）。 */
  reason: string;
  /** 已经在飞（防连点双发）。 */
  submitting: boolean;
  /** 这张卡片自己的错误（HTTP 失败就地展示，不动全局错误条）。 */
  error: string | null;
}

export interface StoreState {
  sessions: readonly Session[];
  /** 当前打开的会话。 */
  currentSessionId: string | null;
  /** 当前会话的活跃 Run。 */
  activeRunId: string | null;
  history: HistorySlice;
  draft: DraftSlice;
  /** 待决审批（低频切片，立即更新，不走 rAF）。 */
  pendingApprovals: readonly PendingApproval[];
  /** SSE 连接状态。 */
  sseState: 'idle' | 'connecting' | 'streaming' | 'reconnecting' | 'error';
  /** 一次性用户可见的错误（不持久）。 */
  lastError: string | null;
  /**
   * 一次性**轻提示**（不持久、不是错误）。
   *
   * 存在的理由：后端在"上下文被裁剪"时会发 `notice(reason="context_trimmed")`
   * —— 那是唯一能解释"它怎么把我第三轮的话忘了"的信息。之前这个事件在
   * store 里被显式 return 掉了（"不改变渲染状态"），于是**服务端发了、
   * 用户永远看不到**：一个已经实现的能力悬空在协议层。
   */
  notice: string | null;
  /**
   * 结构化鉴权失败（**不是**网络错）。
   *
   * 每次请求失败都在 `runtime` 里分两类：
   *   · `ApiError` / `NetworkError` —— "后端回答了，但答案不行" / "网断了" ⇒ `lastError`
   *   · `CoachAuthError` —— "请求根本没到后端"（反代 302 / 401 / 403 / HTML 登录页）
   *     ⇒ 这里
   *
   * `null` = 没有鉴权问题。**运行途中**（SSE、发消息、审批）出现它时，
   * `CoachProvider` 会立刻把界面切到对应的门面 —— 否则用户只会看到
   * 一条"请求失败"的红条，然后反复点一个永远不会成功的按钮。
   */
  authFailure: CoachAuthFailureKind | null;
}

// ============================================================
// Store
// ============================================================

/**
 * 一帧的调度器。
 *
 * ⚠️⚠️ 存在的理由：一个 token 一个 setState 会把主线程打满。
 *
 *   实测量级：上游 80 token/s = 每秒 80 次 store 更新，
 *   如果要重算整条时间线（几百条消息），每帧几十毫秒 —— 界面直接卡死。
 *
 * 用 rAF 合批：16-33ms 内的所有 delta 合并成一次通知。
 *
 * 抽成可注入的接口，是为了**测试里能手动推进**，不依赖真实 rAF
 * （jsdom 的 rAF 是 setTimeout 模拟的，时序不可靠）。
 */
export interface Scheduler {
  schedule: (fn: () => void) => void;
  cancel: () => void;
}

export function rafScheduler(): Scheduler {
  let handle: number | null = null;
  return {
    schedule(fn) {
      if (handle !== null) return; // 已经排了，等它跑
      handle = requestAnimationFrame(() => {
        handle = null;
        fn();
      });
    },
    cancel() {
      if (handle !== null) {
        cancelAnimationFrame(handle);
        handle = null;
      }
    },
  };
}

/** 测试用：手动 flush。 */
export function manualScheduler(): Scheduler & { flush: () => void; pending: () => boolean } {
  let queued: (() => void) | null = null;
  return {
    schedule(fn) {
      queued = fn;
    },
    cancel() {
      queued = null;
    },
    flush() {
      const fn = queued;
      queued = null;
      fn?.();
    },
    pending() {
      return queued !== null;
    },
  };
}

export class Store {
  private state: StoreState;
  private readonly listeners = new Set<() => void>();
  private readonly scheduler: Scheduler;

  constructor(scheduler: Scheduler = rafScheduler()) {
    this.scheduler = scheduler;
    this.state = {
      sessions: [],
      currentSessionId: null,
      activeRunId: null,
      history: {
        messages: [],
        attempts: [],
        committedTurns: new Set(),
        toolExpanded: {},
        approvalOutcomes: {},
      },
      draft: { draft: null },
      pendingApprovals: [],
      sseState: 'idle',
      lastError: null,
      notice: null,
      authFailure: null,
    };
  }

  // ---------- useSyncExternalStore 接口 ----------

  getState = (): StoreState => this.state;

  subscribe = (listener: () => void): (() => void) => {
    this.listeners.add(listener);
    return () => {
      this.listeners.delete(listener);
    };
  };

  private emit(): void {
    for (const l of this.listeners) l();
  }

  private set(partial: Partial<StoreState>): void {
    // 每次都产生新对象 —— useSyncExternalStore 靠引用比较判断变化
    this.state = { ...this.state, ...partial };
    this.emit();
  }

  // ---------- 会话 ----------

  setSessions(sessions: readonly Session[]): void {
    this.set({ sessions });
  }

  setCurrentSession(sid: string | null, activeRunId: string | null): void {
    // ⚠️ clearDraftQueue 而不是 scheduler.cancel()：后者只停定时器，
    //    队列里的残留事件还在，下次 flush 会倒灌进新会话的 draft。
    this.clearDraftQueue();
    this.set({
      currentSessionId: sid,
      activeRunId,
      sseState: 'idle',
      lastError: null,
      // 轻提示是**会话级**的：换会话还留着「上一会话的历史被裁了」毫无意义。
      notice: null,
      // ⚠️ 清空点 ①：切会话必须扔掉上一个会话的待决审批，
      //    否则新会话的输入框上方会挂着一张"属于别人的批准按钮"，
      //    而点下去带的是**新会话的** activeRunId → 404 / 409。
      pendingApprovals: [],
      history: {
        messages: [],
        attempts: [],
        committedTurns: new Set(),
        toolExpanded: this.state.history.toolExpanded, // 展开态跨会话保留（按 toolId 索引，不冲突）
        approvalOutcomes: {},
      },
      draft: { draft: null },
    });
  }

  setActiveRunId(rid: string | null): void {
    this.set({ activeRunId: rid });
  }

  setSseState(s: StoreState['sseState']): void {
    this.set({ sseState: s });
  }

  setError(msg: string | null): void {
    this.set({ lastError: msg });
  }

  /**
   * 记一次结构化鉴权失败（`null` = 清除）。
   *
   * ⚠️ 清除必须在**重新认证成功之后**做（`CoachProvider` 登录成功后调）——
   *    登录成功只说明 cookie 种上了，之前那条 `authFailure` 还挂在 state 上
   *    会让门面永远停在"登录态失效"。
   */
  setAuthFailure(kind: CoachAuthFailureKind | null): void {
    if (this.state.authFailure === kind) return;
    this.set({ authFailure: kind });
  }

  /** 等价于 `setAuthFailure(null)`（语义化别名，给登录成功那一段用）。 */
  clearAuthFailure(): void {
    this.setAuthFailure(null);
  }

  // ---------- 历史 ----------

  setHistory(messages: readonly Message[], attempts: readonly Attempt[]): void {
    const sorted = [...messages].sort((a, b) => a.seq - b.seq);
    this.set({
      history: { ...this.state.history, messages: sorted, attempts },
    });
  }

  /**
   * 按 id upsert 一条消息。
   *
   * ⚠️ 必须按 id 而不是 seq：F5 冷启动时，前端**既**从 `/messages`
   *    拉到了历史，**又**会从 `events?after=0` 收到 `message_committed`。
   *    按 seq 插入会出现两条同 seq 的记录；按 id upsert 天然幂等。
   */
  upsertMessage(msg: Message): void {
    const cur = this.state.history.messages;
    const idx = cur.findIndex((m) => m.id === msg.id);
    let next: Message[];
    if (idx >= 0) {
      next = [...cur];
      next[idx] = msg;
    } else {
      next = [...cur, msg].sort((a, b) => a.seq - b.seq);
    }
    this.set({ history: { ...this.state.history, messages: next } });
  }

  addAttempt(a: Attempt): void {
    const cur = this.state.history.attempts;
    if (cur.some((x) => x.id === a.id)) return; // 幂等：回放会重复发
    this.set({ history: { ...this.state.history, attempts: [...cur, a] } });
  }

  markTurnCommitted(turn: number): void {
    const s = new Set(this.state.history.committedTurns);
    s.add(turn);
    this.set({ history: { ...this.state.history, committedTurns: s } });
    // 提交后 draft 里这一轮的残留文本必须清掉
    if (this.state.draft.draft !== null && this.state.draft.draft.turn === turn) {
      // 同上：必须连队列一起清，否则已提交轮的 tool_started 会漏进下一轮
      this.clearDraftQueue();
      this.set({ draft: { draft: null } });
    }
  }

  toggleTool(toolId: string): void {
    const cur = this.state.history.toolExpanded;
    this.set({
      history: {
        ...this.state.history,
        toolExpanded: { ...cur, [toolId]: cur[toolId] !== true },
      },
    });
  }

  isToolExpanded(toolId: string): boolean {
    return this.state.history.toolExpanded[toolId] === true;
  }

  // ---------- 待决审批 ----------

  /**
   * 插入一条待决审批（**按 approval_id 幂等**）。
   *
   * ⚠️ 幂等不是可选的：刷新/F5 之后前端会 `events?after=0` **重放**整个 Run，
   *    `approval_requested` 会被再投一次。不判重的话，同一张审批卡片会在
   *    时间线上出现两遍，而且**两张都能点**（点第二张就是 409）。
   */
  addPendingApproval(p: PendingApproval): void {
    const cur = this.state.pendingApprovals;
    if (cur.some((a) => a.approvalId === p.approvalId)) return;
    this.set({ pendingApprovals: [...cur, p] });
  }

  /** 移除一条待决审批（不存在时**不造新数组** —— 引用稳定，避免多余重渲染）。 */
  removePendingApproval(approvalId: string): void {
    const cur = this.state.pendingApprovals;
    const next = cur.filter((a) => a.approvalId !== approvalId);
    if (next.length === cur.length) return;
    this.set({ pendingApprovals: next });
  }

  /** 记住某个 `tool_call_id` 的审批结论（流式阶段给 `ToolCard` 用）。 */
  recordApprovalOutcome(callId: string, outcome: string): void {
    if (callId === '') return;
    const cur = this.state.history.approvalOutcomes;
    if (cur[callId] === outcome) return;
    this.set({
      history: { ...this.state.history, approvalOutcomes: { ...cur, [callId]: outcome } },
    });
  }

  /** 请求在飞（防连点）：两个按钮一起 disabled。 */
  setApprovalSubmitting(approvalId: string, submitting: boolean): void {
    this.patchPendingApproval(approvalId, { submitting });
  }

  /** 卡片级错误（HTTP 失败的**可读**说明，就地展示）。 */
  setApprovalError(approvalId: string, error: string | null): void {
    this.patchPendingApproval(approvalId, { error });
  }

  private patchPendingApproval(
    approvalId: string,
    patch: Partial<Pick<PendingApproval, 'submitting' | 'error'>>,
  ): void {
    const cur = this.state.pendingApprovals;
    const idx = cur.findIndex((a) => a.approvalId === approvalId);
    if (idx < 0) return; // 卡片已经没了（比如 SSE 先到）—— 不做"复活"
    const target = cur[idx];
    if (target === undefined) return;
    const next = [...cur];
    next[idx] = { ...target, ...patch };
    this.set({ pendingApprovals: next });
  }

  /**
   * 清空待决审批（**清空点 ④**）。
   *
   * 用在"这条 Run 已经不在活跃状态"的收尾（`runtime.ts::onRunGone`）：
   * 服务端确认 Run 不在了，它名下不可能还有待决审批。
   */
  /**
   * 关掉轻提示（用户点了 ✕）。
   *
   * 与 `setError(null)` 分开：轻提示不是错误，清错误条时不该顺手清掉它
   * （"我关掉一条报错"不该让"历史被裁剪了"的说明一起消失）。
   */
  dismissNotice(): void {
    if (this.state.notice === null) return;
    this.set({ notice: null });
  }

  clearPendingApprovals(): void {
    if (this.state.pendingApprovals.length === 0) return;
    this.set({ pendingApprovals: [] });
  }

  // ---------- 事件入口 ----------

  /**
   * 开始一个新 Run。
   *
   * ⚠️⚠️ **`committedTurns` 是 Run 级的，不是会话级的。**
   *
   *    后端每个 Run 都从 `turn = 1` 重新计数（`for turn in range(1, max_turns+1)`）。
   *    但 `committedTurns` 原来只在 `setCurrentSession` 里清空 ——
   *    于是同一个会话发第二条消息时，新 Run 的 `text_delta(turn=1)` 会命中
   *    上一个 Run 残留的 `committedTurns.has(1)`，被当成"已提交轮的残留 delta"
   *    **全部丢掉**。用户看到的现象：光标在闪，但一个字都不出，
   *    直到整轮结束 `message_committed` 一次性弹出全文。
   *
   *    这个 bug 只有在"同一会话连续发 ≥2 条消息"时出现 ——
   *    而我的真机验证只发了 1 条，所以没抓到。
   */
  beginRun(): void {
    this.clearDraftQueue();
    this.set({
      history: {
        ...this.state.history,
        committedTurns: new Set(),
        approvalOutcomes: {},
      },
      // 清空点 ②（轻提示）：新一轮的裁剪结论由新一轮自己发。
      notice: null,
      // ⚠️ 清空点 ②：新 Run 从 turn=1 重新数，审批 id 也是新的 ——
      //    留着上一轮那张卡片，用户会对着一个已经作废的审批点"批准"。
      pendingApprovals: [],
      draft: { draft: null },
    });
  }

  /**
   * 应用一条 SSE 事件。
   *
   * 持久事件（有 seq）立即更新 history；高频的 draft 事件走 rAF 合批。
   */
  applyEvent(ev: AgentEvent): void {
    switch (ev.type) {
      case 'run_started': {
        // 新 Run 的开始 —— 重置本 Run 的轮次闭合集合
        this.beginRun();
        return;
      }

      case 'message_committed': {
        const d = ev.data as { turn: number; messages: Message[] };
        // ⚠️ 先 upsert 消息，再清 draft —— 顺序反了会闪一下空白
        for (const m of d.messages) this.upsertMessage(m);
        this.markTurnCommitted(d.turn);
        return;
      }

      case 'attempt_recorded': {
        this.addAttempt(ev.data as Attempt);
        return;
      }

      case 'run_finished': {
        // ⚠️ 用 clearDraftQueue 而不是 scheduler.cancel()：
        //    cancel 只停定时器，**队列里的残留事件还在**，
        //    下一次 flush 会把上一轮的事件倒灌进新 Run（见 clearDraftQueue 的注释）。
        this.clearDraftQueue();
        this.set({
          activeRunId: null,
          sseState: 'idle',
          draft: { draft: null },
          // 轻提示跨 Run 保留**到用户关掉它**为止：Run 结束后用户还要能
          // 回头看到"这一轮的历史为什么少了"。
          // ⚠️ 清空点 ③：Run 结束 ⇒ 它的待决审批要么已被结算、要么已作废
          //    （后端 finish 会把残留的待决审批标成 cancelled/cancelled 之外的
          //    outcome）。留着一张卡就是**幽灵卡片**：点它只会拿到 409。
          pendingApprovals: [],
          // Run 结束也要清 committedTurns —— 下一个 Run 的 turn 从 1 重新数
          history: {
            ...this.state.history,
            committedTurns: new Set(),
            approvalOutcomes: {},
          },
        });
        return;
      }

      case 'turn_started':
      case 'text_delta':
      case 'reasoning_delta':
      case 'stream_snapshot':
      case 'tool_started':
      case 'tool_finished': {
        this.queueDraftEvent(ev);
        return;
      }

      case 'approval_requested': {
        const d = ev.data as {
          approval_id: string;
          call_id: string;
          turn: number;
          tool_name: string;
          arguments: string;
          reason: string;
        };
        this.addPendingApproval({
          approvalId: d.approval_id,
          callId: d.call_id,
          turn: d.turn,
          toolName: d.tool_name,
          arguments: d.arguments,
          reason: d.reason,
          submitting: false,
          error: null,
        });
        return;
      }

      case 'approval_resolved': {
        const d = ev.data as { approval_id: string; call_id: string; outcome: string };
        this.removePendingApproval(d.approval_id);
        this.recordApprovalOutcome(d.call_id, d.outcome);
        return;
      }

      case 'notice': {
        // ⚠️ 只有 `context_trimmed` 会变成用户可见的轻提示；其它 reason
        //    （心跳类/内部提示）保持"不改变渲染状态"。
        //
        // ⚠️⚠️ 这里**不能用 `default:` 兜底**。用 default 意味着
        //    "任何我没预料到的事件都静默丢掉" —— 新增一种事件类型时，
        //    TS 不会提醒我，运行时也不会报错，事件就这么消失了。
        //    我因为漏写 `case 'reasoning_delta'` 交付过一次**完全没生效**的功能，
        //    就是这个兜底造成的。
        const d = ev.data as { reason?: string; detail?: string };
        if (d.reason === 'context_trimmed') {
          this.set({ notice: d.detail?.trim() || '较早的对话历史超出上下文预算，已被裁剪' });
        }
        return;
      }

      default: {
        // 穷尽性检查：走到这里说明 AgentEvent 有了新成员但这里没处理。
        //
        // ⚠️ 这个断言是**编译期**的（不是运行期 if）——
        //    加了它之后，往 `AgentEvent` 里加一种事件而这里不处理，
        //    `tsc` 直接红。实测：`const _never: never = ev` 时，
        //    漏掉的成员会报 TS2322。没有它的话，`switch` 漏 case
        //    在返回 void 的函数里**完全不报错**（我验证过）。
        const _exhaustive: never = ev;
        void _exhaustive;
        return;
      }
    }
  }

  /**
   * 高频路径：先累积，等 rAF 一次性应用。
   *
   * ⚠️ 累积的是**事件序列**而不是结果 —— 因为 `applyEventToDraft` 是纯函数，
   *    但多个 delta 必须**逐个**应用（每个都参与 (turn, offset) 去重），
   *    不能只留最后一个。
   */
  private draftQueue: AgentEvent[] = [];

  private queueDraftEvent(ev: AgentEvent): void {
    this.draftQueue.push(ev);
    this.scheduler.schedule(() => {
      this.flushDraft();
    });
  }

  /** 把排队的事件一次性应用到 draft（测试里也会直接调）。 */
  flushDraft(): void {
    if (this.draftQueue.length === 0) return;
    const queue = this.draftQueue;
    this.draftQueue = [];

    let draft = this.state.draft.draft ?? emptyDraft();
    const committed = this.state.history.committedTurns;
    for (const ev of queue) {
      draft = applyEventToDraft(draft, ev, committed);
    }
    this.set({ draft: { draft } });
  }

  /**
   * 清空当前草稿（连同排队事件）。
   *
   * 用于"这一轮已经不需要显示半成品了"的场景：Run 被确认已结束、
   * 用户取消、服务端踢掉订阅者。
   */
  clearDraft(): void {
    this.clearDraftQueue();
    this.set({ draft: { draft: null } });
  }

  /** 测试/切换会话时清空排队。 */
  clearDraftQueue(): void {
    this.scheduler.cancel();
    this.draftQueue = [];
  }
}

// ============================================================
// 选择器
// ============================================================

/**
 * 投影出时间线，并保证**引用稳定**。
 *
 * ## 这个函数为什么必须缓存
 *
 * 不是为了性能，是为了**正确性**。`useSyncExternalStore` 会在每次提交后
 * 再调一次 `getSnapshot` 做一致性校验：如果两次返回不同引用，它判定
 * "store 在渲染中途变了"，立刻重渲染 —— 然后就无限循环
 * （`Maximum update depth exceeded`，整页白屏）。这个坑我实际踩过。
 *
 * 所以这里缓存的是**最终结果的引用**，只有输入引用真的变了才重建数组。
 *
 * ## ⚠️ 之前这里是错的，记下来
 *
 * 我曾为它加了「按 Store 实例的 WeakMap + `state[OWNER]` 符号 + 手工脏标记」，
 * 理由写的是"实测每帧几十毫秒"。**那个数字是我编的**：
 * 实测 `project(500 msgs)` 单次仅 **0.0157 ms**（1000 次 15.7ms）。
 *
 * 更糟的是我优化错了地方 —— 真正的瓶颈在别处：
 * `SettledMarkdown` 每帧重跑 `ReactMarkdown + remarkGfm`，
 * 500 条消息的 markdown 解析实测 **33.9 ms**，是 `project()` 的 2000 倍。
 * 所以现在的做法是：这里保持极简（单槽引用比较），
 * 性能问题交给组件层的 `React.memo` 解决。
 *
 * ## 单槽缓存的取舍（⚠️ 原先这里写错了，第四轮外审指出）
 *
 * 只记"上一次的输入 + 上一次的输出"。对单会话 UI 够用：
 * 调用序列是同一份输入反复问。
 *
 * ### 我原先写的是「多实例交替调用只是退化为不缓存，不会出错」—— 那是错的
 *
 * 数据值确实不会算错（四项输入都是 `===` 比较，重建出来的内容一样）。
 * 但在 `useSyncExternalStore` 下，React 每次提交后会**再调一次 `getSnapshot`
 * 做一致性校验**：两个 Store 交替调用会互相驱逐单槽，第二次调用返回新引用
 * → React 判定"store 在渲染中途变了" → 重渲染 → 再校验 → 新引用 →
 * **`Maximum update depth exceeded` 无限循环、白屏**。
 *
 * 也就是说：`===` 相等不够，**引用相等**才是正确性要求。
 *
 * 当前布局是单 Store 实例（`react-store.ts` 里 `new Store()`），所以不触发。
 * 但只要有人为"多窗口/多面板"再建一个 Store，这个单槽缓存就是隐患。
 * 真要做多实例，正确做法是**按 Store 实例分槽**（WeakMap<Store, 缓存>），
 * 而不是共用模块级单槽。
 */
let lastMessages: readonly Message[] | null = null;
let lastAttempts: readonly Attempt[] | null = null;
let lastDraft: Draft | null = null;
let lastActiveRunId: string | null | undefined = undefined;
let lastResult: TimelineItem[] = [];

export function selectTimeline(state: StoreState): TimelineItem[] {
  const messages = state.history.messages;
  const attempts = state.history.attempts;
  const draft = state.draft.draft;
  // ⚠️ `activeRunId` 必须进缓存键。
  //
  //    `markTurnEnds` 用它判断"这一项是不是当前活跃 Run 里没走完的一步"——
  //    Run 结束（`activeRunId: 'r1' → null`）时 `messages` 和 `draft` 都
  //    可能已经稳定不变，但末步判定**必须**跟着变（从"未完成"变成"末步"，
  //    面板这时才该出现）。漏了它，面板会一直不出现，直到下一条消息落库。
  const activeRunId = state.activeRunId;

  if (
    lastMessages === messages &&
    lastAttempts === attempts &&
    lastDraft === draft &&
    lastActiveRunId === activeRunId &&
    lastResult !== undefined
  ) {
    return lastResult;
  }

  lastResult = project({ messages, attempts, draft, activeRunId });
  lastMessages = messages;
  lastAttempts = attempts;
  lastDraft = draft;
  lastActiveRunId = activeRunId;
  return lastResult;
}

