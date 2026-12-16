/**
 * 运行时编排：把 HTTP、SSE 和 store 串起来。
 *
 * ## 为什么单独一层，不塞进 store
 *
 * `store` 是**纯状态**（可被测试、无网络、无定时器）。这一层是**副作用**
 * （fetch、EventSource、AbortController）。混在一起会让 store 的测试
 * 必须 mock 网络，而那些测试本来一秒能跑完。
 *
 * ## 这里要守的三条硬规矩
 *
 * 1. **同一时刻只订阅一个 Run。** 切会话/重连时先 `stop()` 旧的再开新的，
 *    否则两个流会同时往一个 store 里写，draft 会串。
 * 2. **打开会话的顺序是"拉历史 → 拿 active_run → 接订阅"。**
 *    反过来的话，事件可能先到，而 `history.messages` 还没到，
 *    `message_committed` 的 upsert 会把事件里的消息插在空数组里，
 *    然后历史回来又覆盖一遍 —— 表现为"消息闪一下再变"。
 * 3. **401/404 不重连。** 那些是终态错误，重连只会变成请求风暴。
 */

// ⚠️ 两条 import 都指向同一个 `transport.ts`（迁入研数控制台时 `api.ts` 与 `sse.ts`
//    合并为单一 HTTP 出口）。业务语义没变。
import * as api from './transport';
import { subscribeRunEvents, type CoachAuthFailureKind, type SseHandle } from './transport';
import type { Store } from './store';
import type { AgentEvent } from './types';

export interface Runtime {
  /** 拉会话列表。 */
  loadSessions: () => Promise<void>;
  /**
   * 新建一个会话，返回新 id（失败返回 `null` —— 错误已经处理过）。
   *
   * ⚠️ 为什么收进 runtime 而不是让页面直接调 `api.createSession`：
   *    页面里 `catch (e) { if (e instanceof CoachAuthError) return }` 那种写法
   *    会把**鉴权失效静默吞掉** —— 用户点"新建对话"什么也不发生，
   *    既不切门面也不提示。这里的 `noteAuthFailure` 是唯一那处收敛逻辑。
   */
  createSession: (title: string) => Promise<string | null>;
  /** 改标题。返回 `null` = 成功，否则是给用户看的错误文案。 */
  renameSession: (sid: string, title: string) => Promise<string | null>;
  /** 删会话。返回 `null` = 成功，否则是给用户看的错误文案（409 活跃会话等）。 */
  deleteSession: (sid: string) => Promise<string | null>;
  /** 打开一个会话：拉历史 + 按需接上活跃 Run。 */
  openSession: (sid: string) => Promise<void>;
  /** 提交一轮。 */
  send: (text: string) => Promise<void>;
  /** 取消当前 Run（协作式）。 */
  cancel: () => Promise<void>;
  /** 兑现一次审批（`allow` = 本次批准，`deny` = 拒绝）。 */
  decideApproval: (approvalId: string, decision: 'allow' | 'deny') => Promise<void>;
  /** 关掉一切（页面卸载 / 切会话前）。 */
  dispose: () => void;
}

export function createRuntime(store: Store): Runtime {
  /** 当前订阅句柄。**全局唯一** —— 见文件头规矩 1。 */
  let handle: SseHandle | null = null;

  /** 每次 openSession 自增，用来丢弃过期的异步结果（快速连点会话列表）。 */
  let epoch = 0;

  /** 当前打开的会话 id，send/cancel 用。 */
  let currentSid: string | null = null;

  const stopStream = (): void => {
    handle?.stop();
    handle = null;
  };

  /**
   * 鉴权失效的**完整收敛**。
   *
   * ⚠️ 只 `setAuthFailure` 是不够的：`activeRunId` 不清，界面就永久停在
   *    "停止生成"（按钮还在，但下一次 `cancel` 会 403）；`draft` 不清，
   *    半截答案永久定格；`pendingApprovals` 不清，切回来还能看到一张
   *    早就作废的批准卡片。这三件与 `onRunGone` 里那三件是同一批收尾，
   *    只是触发原因不同（那边是"Run 没了"，这边是"我们没资格了"）。
   */
  const convergeAuthFailure = (kind: CoachAuthFailureKind): void => {
    store.setAuthFailure(kind);
    store.setActiveRunId(null);
    store.clearDraft();
    store.clearPendingApprovals();
    stopStream();
  };

  /**
   * 终态失败（404 / 非事件流）的收敛：与上面同样的三件清零，但**不写 authFailure**
   * —— 那不是身份问题，界面上不该出现"请重新登录"。
   */
  const convergeFatal = (message: string): void => {
    store.setActiveRunId(null);
    store.clearDraft();
    store.clearPendingApprovals();
    store.setError(message);
    stopStream();
  };

  /**
   * JSON 请求失败的统一分流。
   *
   * 返回 `true` = 已经当作鉴权失败处理（调用方不要再 `setError` 一遍）。
   *
   * ⚠️ 为什么 `CoachAuthError` 不能走 `lastError`：401/403/302/HTML 登录页
   *    在界面上要显示的是**整屏门面**（重新登录 / 无权使用），不是一条
   *    底下可以点 ✕ 的红条。两者混起来，用户会看到"失败"然后继续点。
   */
  const noteAuthFailure = (e: unknown): boolean => {
    if (e instanceof api.CoachAuthError) {
      convergeAuthFailure(e.kind);
      return true;
    }
    return false;
  };

  /** 把事件喂给 store。这是 SSE → store 的唯一通路。 */
  const onEvent = (ev: AgentEvent): void => {
    store.applyEvent(ev);

    // 终态：Run 结束后不再需要这条流。
    // ⚠️ 这里**必须** stop，否则服务端关流后客户端会按退避重连，
    //    而重连的 `after=lastSeq` 已经越过末尾 —— 变成"连上就立刻 EOF"的循环。
    if (ev.type === 'run_finished') {
      store.setActiveRunId(null);
      stopStream();
    }
  };

  /** 重新拉一次当前会话的历史（断线/被踢后的自愈）。 */
  const rehydrate = async (): Promise<void> => {
    const sid = currentSid;
    if (sid === null) return;
    try {
      const [messages, attempts] = await Promise.all([
        api.listMessages(sid),
        api.listAttempts(sid),
      ]);
      if (currentSid !== sid) return; // 期间切走了
      store.setHistory(messages, attempts);
    } catch (e) {
      if (noteAuthFailure(e)) return;
      store.setError(e instanceof Error ? e.message : String(e));
    }
  };

  /**
   * 接上某个 Run 的事件流。
   *
   * `after` 是该 Run 内**已收到的最大 `run_events.seq`**，从 0 开始。
   * ⚠️ 不要传 `Message.seq` —— 那是会话级序号，语义完全不同（见 openSession）。
   */
  const attachRun = (runId: string, after = 0): void => {
    stopStream();
    // 接新 Run 前重置本 Run 的轮次闭合集合。
    // ⚠️ 这一步不能省：后端每个 Run 的 turn 都从 1 重新计数，
    //    不清会让新 Run 的 turn=1 被上一个 Run 的 committedTurns 挡掉，
    //    表现是流式一个字都不出（见 store.beginRun 的注释）。
    store.beginRun();
    store.setActiveRunId(runId);
    handle = subscribeRunEvents(
      {
        runId,
        after,
        // ⚠️ 防死循环的闸门：Run 结束后服务端按 `after` 已经越过末尾，
        //    会立刻关流。没有这个检查，客户端会"连上 → 0 事件 EOF →
        //    退避 → 再连"无限循环。
        checkActive: async () => {
          const sid = currentSid;
          if (sid === null) return null;
          try {
            const d = await api.getSession(sid);
            return d.active_run_id;
          } catch {
            return null;
          }
        },
      },
      {
        onEvent,
        onStateChange: (s) => {
          store.setSseState(s);
        },
        onDropped: (detail) => {
          // 被服务端踢掉（慢订阅者）。**Run 可能还在跑** —— 不能当成结束。
          store.setError(`连接被服务端关闭：${detail}`);
        },
        onError: (err) => {
          // 连接层错误交给 store 展示，但**不清 activeRunId** ——
          // sse.ts 自己会退避重连，界面应保持"正在重连"而不是"已结束"。
          store.setError(err.message);
        },
        onAuthExpired: (kind) => {
          // 鉴权/反代层拦下：**不重连**（sse 已经停了），这里负责把状态收敛干净。
          convergeAuthFailure(kind);
        },
        onFatalError: (err) => {
          // 404 / 200 但不是事件流：不是身份问题，但同样是终态 —— 不清 activeRunId
          // 就会永久卡在"停止生成"（与 onRunGone 同一个理由）。
          convergeFatal(err.message);
        },
        onRunGone: () => {
          // 服务端确认这个 Run 已不在活跃状态。
          // ⚠️ 必须做完整收尾，不能只停流：
          //    ① 清 activeRunId —— 否则按钮永远停在"停止生成"
          //    ② 清 draft —— 否则半截草稿永久定格在屏幕上
          //    ③ 回拉一次历史 —— 断线期间落库的最终消息和 attempt
          //       不会再有事件推过来，只能主动取
          store.setActiveRunId(null);
          // ⚠️ 必须真的清 —— 这段注释原来写着"② 清 draft"但一行没写，
          //    结果断线期间 Run 结束时，屏幕上永久定格半截草稿。
          store.clearDraft();
          // 清空点 ④：Run 已经不在活跃状态 ⇒ 它名下不可能还有待决审批。
          // 不清就是幽灵卡片，点下去只有 404/409。
          store.clearPendingApprovals();
          stopStream();
          void rehydrate();
        },
      },
    );
  };

  /** 拉列表（内部用；`loadSessions` / `rename` / `delete` 都走它）。 */
  const loadSessionsInner = async (): Promise<void> => {
    try {
      const sessions = await api.listSessions();
      store.setSessions(sessions);
    } catch (e) {
      if (noteAuthFailure(e)) return;
      store.setError(e instanceof Error ? e.message : String(e));
    }
  };

  return {
    async createSession(title: string): Promise<string | null> {
      try {
        const s = await api.createSession(title);
        // ⚠️ 建完**必须**重拉列表：`sessions` 是标题栏与侧栏的唯一来源。
        //    漏了这一步的表现（段 4 联调截图里抓到的）：会话建出来了、消息也能发，
        //    但**标题栏一直显示"未选择会话"**、侧栏里也没有那一条
        //    （`sessions.find(...)` 找不到刚建的 id）。
        await loadSessionsInner();
        return s.id;
      } catch (e) {
        if (noteAuthFailure(e)) return null;
        store.setError(e instanceof Error ? e.message : String(e));
        return null;
      }
    },

    async renameSession(sid: string, title: string): Promise<string | null> {
      try {
        await api.patchSession(sid, title);
        await loadSessionsInner();
        return null;
      } catch (e) {
        if (noteAuthFailure(e)) return null;
        return e instanceof Error ? e.message : String(e);
      }
    },

    async deleteSession(sid: string): Promise<string | null> {
      try {
        await api.deleteSession(sid);
        // 删的是当前会话 ⇒ 本地也要清干净（否则界面上还挂着一个不存在的会话）
        if (sid === store.getState().currentSessionId) {
          stopStream();
          currentSid = null;
          store.setCurrentSession(null, null);
          store.setHistory([], []);
          store.setActiveRunId(null);
        }
        await loadSessionsInner();
        return null;
      } catch (e) {
        if (noteAuthFailure(e)) return null;
        // ⚠️ 活跃会话删不掉（后端 409）：把文案**交回页面**就地提示，不强删
        return e instanceof Error ? e.message : String(e);
      }
    },

    async loadSessions(): Promise<void> {
      await loadSessionsInner();
    },

    async openSession(sid: string): Promise<void> {
      const myEpoch = ++epoch;
      stopStream();
      currentSid = sid;
      store.setCurrentSession(sid, null);
      store.clearDraftQueue();
      store.setError(null);

      try {
        // 顺序：详情（含 active_run_id）→ 历史 → 订阅。见文件头规矩 2。
        //
        // ⚠️ 其实可以并发拉 messages/attempts/detail，但 detail 决定
        //    "要不要订阅"，而订阅必须在历史之后。所以 detail 和历史并发，
        //    订阅等两者都回来。
        const [detail, messages, attempts] = await Promise.all([
          api.getSession(sid),
          api.listMessages(sid),
          api.listAttempts(sid),
        ]);

        // 过期结果（用户已经点了别的会话）直接丢
        if (myEpoch !== epoch) return;

        // ⚠️ 顺序不能颠倒：`setCurrentSession` 会**清空 history**（切换会话
        //    的语义就是"把上一个会话的东西全扔掉"）。所以必须先切会话、
        //    再灌历史。反过来写会让刚拉到的消息立刻被清空 —— 表现是
        //    "标题出来了但消息区空的"，非常像"后端没返回数据"。
        store.setCurrentSession(sid, detail.active_run_id);
        store.setHistory(messages, attempts);

        if (detail.active_run_id !== null) {
          // ⚠️⚠️ 这里**必须传 0**，不能用 `messages` 的最大 seq 当续传点。
          //
          //    `message.seq` 是**会话级**单调序号（跨多个 Run 累加，可能是 6、20…）
          //    而 `/api/runs/{rid}/events?after=` 要的是**单个 Run 内**从 1 开始的
          //    `run_events.seq`（后端 `read_after(run_id, after)`）。
          //
          //    两者混用的后果不是"多收一点"而是"**全部丢光**"：
          //    传 after=6 时，该 Run 的所有 `message_committed` / `run_finished`
          //    都满足 `ev.seq <= 6` 被跳过 —— 客户端只收到瞬态 text_delta，
          //    永远等不到 `run_finished`，于是 `activeRunId` 卡住、按钮永远显示
          //    "停止生成"、草稿光标永久定格、最终答案不落历史。
          //
          //    重放是**幂等**的，所以从 0 开始是安全的：
          //      · `upsertMessage`  按 message.id
          //      · `addAttempt`     按 attempt.id
          //      · draft 的 delta   按 (turn, offset) 元组去重
          //      · `committedTurns` 由 `run_started` 重置
          attachRun(detail.active_run_id, 0);
        }
      } catch (e) {
        // ⚠️ 顺序：先判 epoch 再判鉴权 —— 迟到的 401 属于旧会话，而鉴权失败是
        //    **全局**状态（换会话不会让它变得无关）。两处都保留了各自的理由。
        if (myEpoch !== epoch) return;
        if (noteAuthFailure(e)) return;
        store.setError(e instanceof Error ? e.message : String(e));
      }
    },

    async send(text: string): Promise<void> {
      const sid = currentSid ?? store.getState().currentSessionId;
      if (sid === null) {
        store.setError('没有打开的会话');
        return;
      }
      const trimmed = text.trim();
      if (trimmed === '') return;

      store.setError(null);
      try {
        const created = await api.submitRun(sid, trimmed);

        // ⚠️⚠️ `attachRun` 必须在 `upsertMessage` **之前**。
        //
        //    `attachRun` 里第一件事是 `store.setActiveRunId(runId)`。
        //    如果先 upsert 用户消息，就有一个**中间态**：新 Run 的 user 消息
        //    已经在 history 里，而 `activeRunId` 还是 null（或上一个 Run 的 id）。
        //
        //    那个中间态会让「本轮用量」的抑制失效 —— 实测：
        //      上一轮的未完成步（有 tool_calls、后面还有步骤）在
        //      `activeRunId === null` 时被判成末步 → 面板**闪现一帧**再消失。
        //    这正是我在 `markTurnEnds` 里想根治的那个症状，从另一条路径漏了回来。
        //
        //    为什么换序是安全的：
        //      · `attachRun(after=0)` 会把整个 Run 重放一遍，**幂等**
        //        （message_committed 按 id upsert，text_delta 按 (turn,offset) 去重）
        //      · 重放会带来 `run_started` → `store.beginRun()` → 清 draft，
        //        而此刻 draft 本来就是空的，清空是空操作
        //      · 后端在 `submitRun` 返回前已经把 user 消息落库了，
        //        所以重放里一定包含它 —— 不会因为换序而漏掉
        //
        //    原来这里写"先接流再设 activeRunId"是**说反了**：
        //    `attachRun` 本身就是设 activeRunId 的那个调用。
        attachRun(created.run_id, 0);

        // ⚠️ 后端给了真实 user_message（含真实 seq）—— **必须用它**，
        //    不要乐观造一个。原因：这一轮若失败，attempt.after_message_seq
        //    会带回真实 seq 来锚定痕迹，自造的 seq 会让痕迹插错位置。
        store.upsertMessage(created.user_message);
      } catch (e) {
        if (noteAuthFailure(e)) return;
        store.setError(e instanceof Error ? e.message : String(e));
        // 409 单活冲突：把后端告知的活跃 Run 接上，让界面显示"正在跑"。
        //
        // ⚠️ 字段在 `ApiError.conflict.active_run_id`（snake_case，嵌套一层）。
        //    原来这里查的是 `'activeRunId' in e` —— 永远为 false，
        //    整个自动接管分支是**死代码**。蛇形/驼峰不一致这类错，
        //    类型检查抓不到（`in` 运算符对未知键不做类型约束）。
        if (e instanceof api.ApiError && e.conflict !== null && e.conflict.active_run_id !== '') {
          attachRun(e.conflict.active_run_id, 0);
        }
      }
    },

    async cancel(): Promise<void> {
      const rid = store.getState().activeRunId;
      if (rid === null) return;
      try {
        const r = await api.cancelRun(rid);
        // ⚠️ `signalled: false` 不是错误 —— Run 可能刚好自然结束了。
        //    那种情况下流自己会收到 run_finished 并停止。
        if (!r.signalled) {
          // 什么都不做，等 run_finished
        }
      } catch (e) {
        if (noteAuthFailure(e)) return;
        store.setError(e instanceof Error ? e.message : String(e));
      }
    },

    async decideApproval(approvalId: string, decision: 'allow' | 'deny'): Promise<void> {
      const rid = store.getState().activeRunId;
      // 没有活跃 Run ⇒ 没有审批可兑现（卡片本该已被清掉；这里再兜一层，
      // 免得拿 null 拼出 `/api/runs/null/approvals/...` 打到后端去）。
      if (rid === null) return;

      // ⚠️⚠️ 捕获 epoch：点完审批**立刻切会话**是最常见的操作，而这次请求
      //    的失败（409/404/网络错）属于**上一个会话**。不判 epoch 的话
      //    `catch` 会把旧会话的错误弹到新会话的界面上（`store.setError`），
      //    而新会话根本没有过任何审批动作 —— 用户看到一条无从解释的红条。
      //    同一文件里 `openSession` / `rehydrate` 早就这么做了，这里漏了。
      const myEpoch = epoch;

      // ⚠️ 先置 submitting 再发请求：两个按钮都是 `disabled={submitting}`，
      //    连点两下只会发一次（第二次点击落在 disabled 上）。
      store.setApprovalSubmitting(approvalId, true);
      store.setApprovalError(approvalId, null);

      try {
        await api.decideApproval(rid, approvalId, decision);
        // ★ 202 **不是终态**：只表示决断已记录。保持 submitting（按钮继续
        //   disabled），等 SSE 的 `approval_resolved` 把这张卡片移除 ——
        //   那才是"工具真的可以跑了"的时刻。在这里乐观移除会让用户以为
        //   已经执行完了，而实际可能还在等 loop 醒来。
      } catch (e) {
        // ⚠️ 鉴权失败**先**判（在 epoch 判断之前也不行 —— 见下）：
        //    身份没了是全局事实，与"用户切了会话"无关；而对当前这张卡，
        //    必须把 `submitting` 复位，否则两个按钮永久 disabled、
        //    用户只能刷新页面，却看不出为什么。
        if (e instanceof api.CoachAuthError) {
          store.setApprovalSubmitting(approvalId, false);
          convergeAuthFailure(e.kind);
          return;
        }
        // 期间切过会话（epoch 变了）⇒ 这次失败与当前会话无关，整条丢掉。
        if (myEpoch !== epoch) return;
        if (e instanceof api.ApiError && e.status === 409) {
          // 三种 409 的下一步动作完全不同，所以按 `code` 分流而不是看文案。
          const code = e.conflict?.code ?? null;
          store.removePendingApproval(approvalId);
          store.setError(
            code === 'already_resolved'
              ? '这次审批已经处理过了'
              : code === 'approval_voided'
                ? '这轮已结束，待决审批已作废'
                : code === 'run_not_waiting'
                  ? '这轮已经不在等待审批'
                  : e.message,
          );
          return;
        }
        if (e instanceof api.ApiError && e.status === 404) {
          store.removePendingApproval(approvalId);
          store.setError('审批不存在或已过期');
          return;
        }
        // 500 / NetworkError / 其他：卡片**留着**，复位 submitting 让用户重试
        // （或者直接取消这个 Run）。错误就地展示在卡片里，不占用全局错误条 ——
        // 用户此刻的注意力就在这张卡片上。
        store.setApprovalSubmitting(approvalId, false);
        store.setApprovalError(
          approvalId,
          e instanceof Error ? e.message : String(e),
        );
      }
    },

    dispose(): void {
      stopStream();
      currentSid = null;
      // epoch 自增让所有在途的 openSession 结果作废
      epoch += 1;
    },
  };
}
