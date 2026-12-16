/**
 * Runtime / Run 生命周期的集成测试。
 *
 * ## 这些测试为什么非有不可
 *
 * 我的真机验证只做了"单会话发一条消息、不刷新"这一条快乐路径，
 * 于是两个 P0 级 bug 完全没暴露：
 *
 *   ① 同一会话发**第二条**消息，流式一个字都不出
 *      （`committedTurns` 是会话级，但 turn 是 Run 级，撞号）
 *   ② 活跃 Run 期间刷新/重进会话，界面永久卡在"停止生成"
 *      （把 `Message.seq` 当 `RunEvent.seq` 传给 ?after=）
 *
 * 共性：都是**状态跨 Run 边界**没处理好。所以这里不测 UI，
 * 只测"两轮/重进之后，状态还对不对"。
 */

import { beforeEach, describe, expect, it } from 'vitest';
import { Store } from '../store';
import { createRuntime } from '../runtime';
import type { AgentEvent } from '../types';

const SID = 'sess_1';

function sseFrame(ev: AgentEvent, seq?: number): string {
  const s = seq ?? ev.seq;
  const id = s > 0 ? `id: ${String(s)}\n` : '';
  return `${id}event: ${ev.type}\ndata: ${JSON.stringify(ev)}\n\n`;
}

/** 造一个可编程的 fetch：按 URL 返回预设 body，并记录请求。 */
function mockFetch(routes: Record<string, () => Response | Promise<Response>>): {
  calls: string[];
} {
  const calls: string[] = [];
  globalThis.fetch = (input: RequestInfo | URL) => {
    const url = String(input);
    calls.push(url);
    for (const [pat, fn] of Object.entries(routes)) {
      if (url.includes(pat)) return Promise.resolve(fn());
    }
    return Promise.resolve(new Response('[]', { status: 200 }));
  };
  return { calls };
}

function sseResponse(frames: string[]): Response {
  const enc = new TextEncoder();
  const stream = new ReadableStream<Uint8Array>({
    start(controller) {
      for (const f of frames) controller.enqueue(enc.encode(f));
      controller.close();
    },
  });
  return new Response(stream, {
    status: 200,
    headers: { 'Content-Type': 'text/event-stream' },
  });
}

const jsonRes = (v: unknown): Response =>
  new Response(JSON.stringify(v), { status: 200, headers: { 'Content-Type': 'application/json' } });

beforeEach(() => {
  globalThis.fetch = () => Promise.resolve(new Response('[]', { status: 200 }));
});

describe('★ P0-1：同一会话连续两轮，第二轮流式不能被吞', () => {
  it('第二个 Run 的 turn=1 delta 必须能进 draft', async () => {
    const store = new Store();
    const rt = createRuntime(store);

    // ---- 第一轮：一个完整的 Run（turn=1 提交）----
    mockFetch({
      [`/coach-api/sessions/${SID}/runs`]: () => jsonRes({
        run_id: 'run_1',
        session_id: SID,
        user_message: {
          id: 'msg_u1', seq: 1, role: 'user', run_id: 'run_1',
          payload: { role: 'user', content: '第一问' }, meta: null,
        },
      }),
      '/events': () => sseResponse([
        sseFrame({ type: 'run_started', seq: 1, data: { session_id: SID } }),
        sseFrame({ type: 'turn_started', seq: 2, data: { turn: 1 } }),
        sseFrame({ type: 'text_delta', seq: 0, data: { turn: 1, delta: '第一答', offset: 3 } }),
        sseFrame({ type: 'message_committed', seq: 3, data: {
          role: 'assistant', turn: 1,
          messages: [{ id: 'msg_a1', seq: 2, role: 'assistant', run_id: 'run_1',
            payload: { role: 'assistant', content: '第一答' }, meta: null }],
        } }),
        sseFrame({ type: 'run_finished', seq: 4, data: { status: 'completed', reason: 'ok' } }),
      ]),
      '/coach-api/sessions': () => jsonRes([]),
    });

    store.setCurrentSession(SID, null);
    await rt.send('第一问');
    await new Promise((r) => setTimeout(r, 60));

    // 第一轮结束后 committedTurns 必须已清空（否则第二轮 turn=1 会被吞）
    expect(store.getState().history.messages.some((m) => m.id === 'msg_a1')).toBe(true);

    // ---- 第二轮：新 Run 同样从 turn=1 开始 ----
    mockFetch({
      [`/coach-api/sessions/${SID}/runs`]: () => jsonRes({
        run_id: 'run_2',
        session_id: SID,
        user_message: {
          id: 'msg_u2', seq: 3, role: 'user', run_id: 'run_2',
          payload: { role: 'user', content: '第二问' }, meta: null,
        },
      }),
      '/events': () => sseResponse([
        sseFrame({ type: 'run_started', seq: 1, data: { session_id: SID } }),
        sseFrame({ type: 'turn_started', seq: 2, data: { turn: 1 } }),
        sseFrame({ type: 'text_delta', seq: 0, data: { turn: 1, delta: '第二答', offset: 3 } }),
      ]),
      '/coach-api/sessions': () => jsonRes([]),
    });

    await rt.send('第二问');
    // 给 rAF 一帧的时间（测试环境没有 rAF，用 setTimeout 代替）
    await new Promise((r) => setTimeout(r, 60));
    store.flushDraft();

    const draft = store.getState().draft.draft;
    // ⚠️ 核心断言：第二轮的流式文本必须出现在 draft 里，而不是被 committedTurns 吞掉
    expect(draft).not.toBeNull();
    expect(draft?.turn).toBe(1);
    expect(draft?.text).toBe('第二答');

    rt.dispose();
  });
});

describe('★ P0-2：接活跃 Run 时必须用 after=0（不是 Message.seq）', () => {
  it('已有历史消息时重进会话，事件流请求必须带 after=0', async () => {
    const store = new Store();
    const rt = createRuntime(store);

    const { calls } = mockFetch({
      [`/coach-api/sessions/${SID}/messages`]: () => jsonRes([
        // 会话级 seq 已经到 6 —— 如果拿它当 RunEvent.seq 传给 after，
        // 后端会把该 Run 的所有持久事件（seq 1..N）全部丢弃
        { id: 'm1', seq: 5, role: 'user', run_id: 'old', payload: { role: 'user', content: '旧问' }, meta: null },
        { id: 'm2', seq: 6, role: 'assistant', run_id: 'old', payload: { role: 'assistant', content: '旧答' }, meta: null },
      ]),
      [`/coach-api/sessions/${SID}/attempts`]: () => jsonRes([]),
      [`/coach-api/sessions/${SID}`]: () => jsonRes({
        id: SID, title: '会话', created_at: 'x', updated_at: 'y',
        active_run_id: 'run_live',
      }),
      '/events': () => sseResponse([]),
    });

    await rt.openSession(SID);
    await new Promise((r) => setTimeout(r, 30));

    const evCall = calls.find((c) => c.includes('/events'));
    expect(evCall).toBeDefined();
    // 关键：必须是 after=0
    expect(evCall).toContain('after=0');
    expect(evCall).not.toContain('after=6');

    rt.dispose();
  });

  it('历史消息确实进了 store（顺序契约：先切会话再灌历史）', async () => {
    const store = new Store();
    const rt = createRuntime(store);

    mockFetch({
      [`/coach-api/sessions/${SID}/messages`]: () => jsonRes([
        { id: 'm1', seq: 1, role: 'user', run_id: 'r', payload: { role: 'user', content: '问' }, meta: null },
      ]),
      [`/coach-api/sessions/${SID}/attempts`]: () => jsonRes([]),
      [`/coach-api/sessions/${SID}`]: () => jsonRes({
        id: SID, title: '会话', created_at: 'x', updated_at: 'y', active_run_id: null,
      }),
    });

    await rt.openSession(SID);
    expect(store.getState().currentSessionId).toBe(SID);
    expect(store.getState().history.messages).toHaveLength(1);
    rt.dispose();
  });
});

// ============================================================
// send() 的顺序：attachRun 必须早于 upsertMessage
// ============================================================

describe('★ send() 的顺序契约', () => {
  it('★★ `upsertMessage` 被调用时，`activeRunId` 必须已经设好', async () => {
    /*
     * ⚠️⚠️ 这条守的是我自己在第四轮自审时抓到的漏洞。
     *
     * `attachRun` 的第一件事是 `store.setActiveRunId(runId)`。
     * 我原先把它排在 `upsertMessage(created.user_message)` **之后**，
     * 于是有一个中间态：新 Run 的 user 消息已进 history，而 `activeRunId`
     * 还是 null（或上一个 Run 的 id）。
     *
     * 那个中间态会让「本轮用量」的抑制失效 —— `isLiveMember` 第一句就是
     * `if (activeRunId === null) return false`，于是上一轮的**未完成步**
     * 被判成末步，面板闪现一帧再消失。这正是 `markTurnEnds` 想根治的症状，
     * 从另一条路径漏了回来。
     *
     * ## 断言方式（我第一版写错了，记下来）
     *
     * 第一版我等到 `await rt.send()` 返回之后才给 `store.upsertMessage` 挂探针，
     * 而那时 upsert 早就执行完了 —— 探针记录的是第二轮，测的是别的东西。
     * **必须在 send 之前挂探针。**
     *
     * 变异验证：把 `runtime.ts` 里 attachRun 和 upsertMessage 换回旧顺序，
     * 这条会红（探针会记录到 activeRunId === null）。
     */
    const store = new Store();

    // ★ 探针必须在 send 之前挂
    const seen: Array<{ activeRunId: string | null }> = [];
    const origUpsert = store.upsertMessage.bind(store);
    store.upsertMessage = (m) => {
      seen.push({ activeRunId: store.getState().activeRunId });
      origUpsert(m);
    };

    const sse = sseResponse([
      sseFrame({ seq: 1, type: 'run_started', data: { session_id: SID } } as AgentEvent, 1),
      sseFrame({
        seq: 2,
        type: 'run_finished',
        data: { status: 'completed', reason: 'completed' },
      } as AgentEvent, 2),
    ]);

    mockFetch({
      '/coach-api/sessions/sess_1/runs': () =>
        jsonRes({
          run_id: 'run_1',
          user_message: {
            id: 'm_user',
            seq: 1,
            role: 'user',
            run_id: 'run_1',
            payload: { role: 'user', content: '你好' },
            meta: null,
          },
        }),
      '/coach-api/runs/run_1/events': () => sse,
    });

    const rt = createRuntime(store);
    store.setCurrentSession(SID, null);
    await rt.send('你好');

    // 首次插入 user 消息时（重放产生的重复 upsert 不算），activeRunId 必须已就绪
    expect(seen.length).toBeGreaterThan(0);
    const firstUpsert = seen[0]!;
    expect(firstUpsert.activeRunId).toBe('run_1');
  });
});

// ============================================================
// S3：审批决断的 HTTP 分流
// ============================================================

function approvalRequestedEvent(aid = 'a1', callId = 'c1'): AgentEvent {
  return {
    type: 'approval_requested',
    seq: 5,
    data: {
      approval_id: aid,
      call_id: callId,
      turn: 1,
      tool_name: 'math_drill_write_plan',
      arguments: '{"items":[]}',
      reason: '写操作',
    },
  } as AgentEvent;
}

/** 起一个带一条待决审批的 store，并把 activeRunId 设成 run_1。 */
function storeWithPendingApproval(): Store {
  const store = new Store();
  store.setActiveRunId('run_1');
  store.applyEvent(approvalRequestedEvent());
  expect(store.getState().pendingApprovals).toHaveLength(1);
  return store;
}

const conflictRes = (code: string, detail: string): Response =>
  new Response(JSON.stringify({ detail, active_run_id: '', code }), {
    status: 409,
    headers: { 'Content-Type': 'application/json' },
  });

describe('S3：decideApproval 的状态码分流', () => {
  it('202 → 保持 submitting（不乐观移除，等 SSE approval_resolved）', async () => {
    const store = storeWithPendingApproval();
    const rt = createRuntime(store);
    const calls: string[] = [];
    globalThis.fetch = (input: RequestInfo | URL) => {
      calls.push(String(input));
      return Promise.resolve(
        new Response(JSON.stringify({ approval_id: 'a1', outcome: 'allowed-once' }), {
          status: 202,
          headers: { 'Content-Type': 'application/json' },
        }),
      );
    };

    await rt.decideApproval('a1', 'allow');

    expect(calls[0]).toContain('/coach-api/runs/run_1/approvals/a1');
    const list = store.getState().pendingApprovals;
    // ★ 卡片还在、按钮还 disabled —— 202 不是终态
    expect(list).toHaveLength(1);
    expect(list[0]?.submitting).toBe(true);
    rt.dispose();
  });

  it('409 already_resolved → 移除卡片 + 明确提示', async () => {
    const store = storeWithPendingApproval();
    const rt = createRuntime(store);
    globalThis.fetch = () => Promise.resolve(conflictRes('already_resolved', '这次审批已经处理过了'));

    await rt.decideApproval('a1', 'allow');

    expect(store.getState().pendingApprovals).toHaveLength(0);
    expect(store.getState().lastError).toBe('这次审批已经处理过了');
    rt.dispose();
  });

  it('409 approval_voided → 移除卡片 + 作废提示', async () => {
    const store = storeWithPendingApproval();
    const rt = createRuntime(store);
    globalThis.fetch = () => Promise.resolve(conflictRes('approval_voided', '这轮已结束'));

    await rt.decideApproval('a1', 'deny');

    expect(store.getState().pendingApprovals).toHaveLength(0);
    expect(store.getState().lastError).toBe('这轮已结束，待决审批已作废');
    rt.dispose();
  });

  it('409 run_not_waiting → 移除卡片 + 不在等待提示', async () => {
    const store = storeWithPendingApproval();
    const rt = createRuntime(store);
    globalThis.fetch = () => Promise.resolve(conflictRes('run_not_waiting', '不在等待审批'));

    await rt.decideApproval('a1', 'allow');

    expect(store.getState().pendingApprovals).toHaveLength(0);
    expect(store.getState().lastError).toBe('这轮已经不在等待审批');
    rt.dispose();
  });

  it('404 → 移除卡片 + 「审批不存在或已过期」', async () => {
    const store = storeWithPendingApproval();
    const rt = createRuntime(store);
    globalThis.fetch = () =>
      Promise.resolve(
        new Response(JSON.stringify({ detail: '审批不存在' }), {
          status: 404,
          headers: { 'Content-Type': 'application/json' },
        }),
      );

    await rt.decideApproval('a1', 'allow');

    expect(store.getState().pendingApprovals).toHaveLength(0);
    expect(store.getState().lastError).toBe('审批不存在或已过期');
    rt.dispose();
  });

  it('500 → 卡片留着、submitting 复位、错误就地展示（可重试）', async () => {
    const store = storeWithPendingApproval();
    const rt = createRuntime(store);
    globalThis.fetch = () =>
      Promise.resolve(new Response('Internal Server Error', { status: 500 }));

    await rt.decideApproval('a1', 'allow');

    const list = store.getState().pendingApprovals;
    expect(list).toHaveLength(1);
    expect(list[0]?.submitting).toBe(false);
    expect(list[0]?.error).not.toBeNull();
    expect(store.getState().lastError).toBeNull(); // 不占用全局错误条
    rt.dispose();
  });

  it('没有活跃 Run 时不发请求（不拼出 /api/runs/null/...）', async () => {
    const store = new Store();
    const rt = createRuntime(store);
    let called = false;
    globalThis.fetch = () => {
      called = true;
      return Promise.resolve(new Response('{}', { status: 202 }));
    };

    await rt.decideApproval('a1', 'allow');

    expect(called).toBe(false);
    rt.dispose();
  });
});

describe('S3 尾项：decideApproval 的跨会话隔离', () => {
  it('★ 发起审批后立刻切会话：旧请求的 409 不许弹到新会话界面上', async () => {
    const store = storeWithPendingApproval();
    const rt = createRuntime(store);
    const SID2 = 'sess_2';

    // 挂起 approvals 请求：等我们手动回一个 409 响应
    //
    // ⚠️ 必须回**响应**而不是 reject —— reject 会被 `request()` 包成
    //    `NetworkError`，走的是另一条分支（卡片级 error），测不到这里要守的
    //    那条"409 弹全局错误条"。第一版我就是 reject 的，于是这条测试
    //    在**没有 epoch 守卫**的实现上也绿（假绿）。
    let answer: ((r: Response) => void) | null = null;
    globalThis.fetch = (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes('/approvals/')) {
        return new Promise<Response>((res) => {
          answer = res;
        });
      }
      if (url.includes('/messages') || url.includes('/attempts')) {
        return Promise.resolve(jsonRes([]));
      }
      return Promise.resolve(
        jsonRes({
          id: SID2,
          title: '另一个会话',
          created_at: '',
          updated_at: '',
          active_run_id: null,
        }),
      );
    };

    const pending = rt.decideApproval('a1', 'allow');
    // 等请求真的发出去（approvals 已经挂起）
    await Promise.resolve();
    await Promise.resolve();

    // 用户等不及，切到另一个会话
    await rt.openSession(SID2);
    expect(store.getState().currentSessionId).toBe(SID2);

    // 旧会话的审批请求现在返回 409 approval_voided
    answer!(conflictRes('approval_voided', '这轮已结束'));
    await pending;

    // ★ 新会话不该看到任何一条错误（也不该被塞回旧会话的待决卡片）
    expect(store.getState().lastError).toBeNull();
    expect(store.getState().pendingApprovals).toHaveLength(0);
    rt.dispose();
  });
});


// ============================================================
// 段 3 补：鉴权 / 终态失败必须**收敛干净**（不能让 activeRunId 悬死）
//
// 背景：迁入研数控制台后，教练后端跑在 Authelia 反代后面。会话过期时
// SSE 会拿到 302 / 401 / 403 / HTML 登录页 —— 老实现把那些当"网络抖动"
// 退避重连 6 次，同时 `activeRunId` 永远不为 null：界面永久停在
// 「停止生成」，草稿定格，审批卡片还挂着。
// ============================================================

const SSE_APPROVAL_STUB = (): Store => {
  const store = storeWithPendingApproval();
  // 让它同时带一份 draft（模拟"流到一半被 401"）
  store.applyEvent({
    type: 'text_delta',
    seq: 0,
    data: { turn: 1, delta: '半截答案', offset: 4 },
  } as AgentEvent);
  store.flushDraft();
  return store;
};

describe('★ 段 3：SSE 鉴权/终态失败必须收敛（activeRunId / draft / pendingApprovals 全清）', () => {
  const authCases: Array<[string, () => Response, 'unauthorized' | 'forbidden' | 'redirect' | 'login-page']> = [
    ['401', () => new Response('{}', { status: 401 }), 'unauthorized'],
    ['403', () => new Response('{}', { status: 403 }), 'forbidden'],
    [
      'opaqueredirect',
      () =>
        ({
          type: 'opaqueredirect',
          status: 0,
          ok: false,
          headers: new Headers(),
          body: null,
        }) as unknown as Response,
      'redirect',
    ],
    [
      '200 text/html',
      () =>
        new Response('<!doctype html><title>Authelia</title>', {
          status: 200,
          headers: { 'Content-Type': 'text/html' },
        }),
      'login-page',
    ],
  ];

  for (const [name, make, kind] of authCases) {
    it(`${name} → 三件清零 + authFailure === '${kind}'`, async () => {
      const store = SSE_APPROVAL_STUB();
      const rt = createRuntime(store);
      mockFetch({
        // ⚠️ 顺序：mockFetch 按 `includes` 逐条匹配，`/messages` 必须先声明，
        //    否则它会被 `/sessions/sess_1` 那条吃走（数组档拿到对象 ⇒ 投影炸）。
        '/messages': () => jsonRes([]),
        '/attempts': () => jsonRes([]),
        '/sessions/sess_1': () =>
          jsonRes({
            id: SID,
            title: '会话',
            created_at: '',
            updated_at: '',
            active_run_id: 'run_1',
          }),
        '/events': make,
      });

      // 直接打开会话（带 active_run_id）→ attachRun → SSE 立即被拦
      await rt.openSession(SID);
      await new Promise((r) => setTimeout(r, 60));

      const st = store.getState();
      expect(st.activeRunId, `${name}：activeRunId 还挂着`).toBeNull();
      expect(st.draft.draft, `${name}：draft 还留着`).toBeNull();
      expect(st.pendingApprovals, `${name}：审批卡片没清`).toEqual([]);
      expect(st.authFailure).toBe(kind);
      rt.dispose();
    });
  }

  it('404 → 三件清零 + onError 文案，但 **不写 authFailure**（不是身份问题）', async () => {
    const store = SSE_APPROVAL_STUB();
    const rt = createRuntime(store);
    mockFetch({
      '/messages': () => jsonRes([]),
      '/attempts': () => jsonRes([]),
      '/sessions/sess_1': () =>
        jsonRes({ id: SID, title: '会话', created_at: '', updated_at: '', active_run_id: 'run_1' }),
      '/events': () => new Response('{}', { status: 404 }),
    });

    await rt.openSession(SID);
    await new Promise((r) => setTimeout(r, 60));

    const st = store.getState();
    expect(st.activeRunId).toBeNull();
    expect(st.draft.draft).toBeNull();
    expect(st.pendingApprovals).toEqual([]);
    expect(st.authFailure).toBeNull();
    expect(st.lastError).toContain('404');
    rt.dispose();
  });
});

describe('★ 段 3：JSON 请求遇鉴权失败 → authFailure（不是 lastError）', () => {
  it('decideApproval 遇 403 → authFailure=forbidden + submitting 复位 + 卡片清掉', async () => {
    const store = storeWithPendingApproval();
    const rt = createRuntime(store);
    mockFetch({
      '/approvals/': () =>
        new Response(JSON.stringify({ detail: '代理身份不符' }), {
          status: 403,
          headers: { 'Content-Type': 'application/json' },
        }),
    });

    await rt.decideApproval('a1', 'allow');

    const st = store.getState();
    expect(st.authFailure).toBe('forbidden');
    // 卡片被整批清掉（身份没了 ⇒ 这张卡再也点不动）
    expect(st.pendingApprovals).toEqual([]);
    // 不允许走成"普通错误留给人反复点批准"
    expect(st.lastError).toBeNull();
    rt.dispose();
  });

  it('loadSessions 遇 302（反代重定向）→ authFailure=redirect，不写 lastError', async () => {
    const store = new Store();
    const rt = createRuntime(store);
    mockFetch({
      '/sessions': () =>
        new Response('', { status: 302, headers: { Location: '/authelia' } }),
    });

    await rt.loadSessions();

    expect(store.getState().authFailure).toBe('redirect');
    expect(store.getState().lastError).toBeNull();
    rt.dispose();
  });

  it('普通 500 仍然走 lastError（没把"服务端挂了"误判成鉴权失效）', async () => {
    const store = new Store();
    const rt = createRuntime(store);
    mockFetch({
      '/sessions': () =>
        new Response(JSON.stringify({ detail: 'boom' }), {
          status: 500,
          headers: { 'Content-Type': 'application/json' },
        }),
    });

    await rt.loadSessions();

    expect(store.getState().authFailure).toBeNull();
    expect(store.getState().lastError).not.toBeNull();
    rt.dispose();
  });
});
