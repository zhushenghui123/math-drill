/**
 * Store 测试。
 *
 * 重点验三件事：
 *   1. rAF 合批真的在合（不是每个 token 都通知）
 *   2. `message_committed` 按 **id** upsert（F5 幂等）
 *   3. 切会话时 draft 清空、旧 session 的异步结果不会串写
 */

import { beforeEach, describe, expect, it, vi } from 'vitest';
import { Store, manualScheduler, rafScheduler, selectTimeline } from '../store';
import type { AgentEvent, Message } from '../types';

function msg(id: string, seq: number, content: string, role: Message['role'] = 'assistant'): Message {
  return {
    id,
    seq,
    role,
    run_id: 'r1',
    payload: { role, content },
    meta: null,
  };
}

function ev<K extends AgentEvent['type']>(type: K, data: unknown, seq = 0): AgentEvent {
  return { type, seq, data } as AgentEvent;
}

describe('Store：rAF 合批', () => {
  it('★ 同一帧内的多个 delta 只触发一次通知', () => {
    const sched = manualScheduler();
    const store = new Store(sched);
    const listener = vi.fn();
    store.subscribe(listener);

    store.applyEvent(ev('turn_started', { turn: 1 }, 1));
    store.applyEvent(ev('text_delta', { turn: 1, delta: '你', offset: 1 }));
    store.applyEvent(ev('text_delta', { turn: 1, delta: '好', offset: 2 }));
    store.applyEvent(ev('text_delta', { turn: 1, delta: '世', offset: 3 }));

    // 还没 flush —— 一次通知都不该有
    expect(listener).not.toHaveBeenCalled();
    expect(store.getState().draft.draft).toBeNull();

    sched.flush();

    // flush 后：一次通知，文本是完整的
    expect(listener).toHaveBeenCalledTimes(1);
    expect(store.getState().draft.draft?.text).toBe('你好世');
  });

  it('★ 去重必须在合批**之前**逐个应用（不能只留最后一个）', () => {
    const sched = manualScheduler();
    const store = new Store(sched);

    // snapshot 到 offset 2
    store.applyEvent(ev('stream_snapshot', { turn: 1, text: '你好', offset: 2 }));
    sched.flush();
    expect(store.getState().draft.draft?.text).toBe('你好');

    // 队列里残留 offset 1、2（该丢）+ 新的 offset 3（该留）
    store.applyEvent(ev('text_delta', { turn: 1, delta: '你', offset: 1 }));
    store.applyEvent(ev('text_delta', { turn: 1, delta: '好', offset: 2 }));
    store.applyEvent(ev('text_delta', { turn: 1, delta: '世', offset: 3 }));
    sched.flush();

    // 若只保留最后一个事件，文本会变成 '你' 或 '世' 之类的错误值
    expect(store.getState().draft.draft?.text).toBe('你好世');
  });

  it('不同帧的更新分别通知', () => {
    const sched = manualScheduler();
    const store = new Store(sched);
    const listener = vi.fn();
    store.subscribe(listener);

    store.applyEvent(ev('text_delta', { turn: 1, delta: 'a', offset: 1 }));
    sched.flush();
    store.applyEvent(ev('text_delta', { turn: 1, delta: 'b', offset: 2 }));
    sched.flush();

    expect(listener).toHaveBeenCalledTimes(2);
    expect(store.getState().draft.draft?.text).toBe('ab');
  });

  it('rafScheduler 用 requestAnimationFrame', () => {
    const spy = vi.spyOn(globalThis, 'requestAnimationFrame');
    const s = rafScheduler();
    s.schedule(() => {});
    s.schedule(() => {}); // 第二次应该被合并掉
    expect(spy).toHaveBeenCalledTimes(1);
    spy.mockRestore();
  });
});

describe('Store：message_committed 幂等', () => {
  let store: Store;

  beforeEach(() => {
    store = new Store(manualScheduler());
  });

  it('★ 按 id upsert —— F5 时同一消息被拉两次不会重复', () => {
    const m = msg('m1', 1, '回答');

    // 模拟：先从 /messages 拉到
    store.setHistory([m], []);
    expect(store.getState().history.messages).toHaveLength(1);

    // 再从 events?after=0 的 message_committed 收到同一条
    store.applyEvent(
      ev('message_committed', { role: 'assistant', turn: 1, messages: [m] }, 2),
    );

    // 必须还是一条，不是两条
    expect(store.getState().history.messages).toHaveLength(1);
  });

  it('同 id 但内容更新时覆盖，不新增', () => {
    const m1 = msg('m1', 1, '旧');
    const m1new = msg('m1', 1, '新');
    store.setHistory([m1], []);
    store.applyEvent(
      ev('message_committed', { role: 'assistant', turn: 1, messages: [m1new] }, 2),
    );
    const list = store.getState().history.messages;
    expect(list).toHaveLength(1);
    expect(list[0]?.payload.content).toBe('新');
  });

  it('message_committed 清空该轮 draft', () => {
    store.applyEvent(ev('turn_started', { turn: 1 }, 1));
    store.flushDraft();
    store.applyEvent(ev('text_delta', { turn: 1, delta: 'x', offset: 1 }));
    store.flushDraft();
    expect(store.getState().draft.draft?.text).toBe('x');

    store.applyEvent(
      ev('message_committed', { role: 'assistant', turn: 1, messages: [msg('m1', 1, 'x')] }, 2),
    );
    expect(store.getState().draft.draft).toBeNull();
    expect(store.getState().history.committedTurns.has(1)).toBe(true);
  });
});

describe('Store：attempt 与 run_finished', () => {
  it('attempt_recorded 幂等（回放会重复发）', () => {
    const store = new Store(manualScheduler());
    const a = {
      id: 'a1',
      run_id: 'r1',
      turn: 1,
      ok: null,
      category: 'x',
      detail: 'd',
      interrupted: true,
      after_message_seq: 1,
      created_at: 't',
    };
    store.applyEvent(ev('attempt_recorded', a, 3));
    store.applyEvent(ev('attempt_recorded', a, 3));
    expect(store.getState().history.attempts).toHaveLength(1);
  });

  it('run_finished 清 draft 和 activeRunId', () => {
    const store = new Store(manualScheduler());
    store.setActiveRunId('r1');
    store.applyEvent(ev('turn_started', { turn: 1 }, 1));
    store.flushDraft();

    store.applyEvent(ev('run_finished', { status: 'completed', reason: 'ok' }, 9));
    expect(store.getState().activeRunId).toBeNull();
    expect(store.getState().draft.draft).toBeNull();
    expect(store.getState().sseState).toBe('idle');
  });
});

describe('Store：会话切换', () => {
  it('切会话清空 draft 与历史', () => {
    const store = new Store(manualScheduler());
    store.setCurrentSession('s1', 'r1');
    store.setHistory([msg('m1', 1, 'x')], []);
    store.applyEvent(ev('turn_started', { turn: 1 }, 1));
    store.flushDraft();

    store.setCurrentSession('s2', null);

    expect(store.getState().currentSessionId).toBe('s2');
    expect(store.getState().history.messages).toHaveLength(0);
    expect(store.getState().draft.draft).toBeNull();
    expect(store.getState().activeRunId).toBeNull();
  });

  it('待 flush 的事件在切会话时被丢弃', () => {
    const sched = manualScheduler();
    const store = new Store(sched);
    store.setCurrentSession('s1', 'r1');
    store.applyEvent(ev('turn_started', { turn: 1 }, 1));
    // 还没 flush 就切走
    store.setCurrentSession('s2', null);
    sched.flush();

    // 旧会话的 delta 不该出现在新会话里
    expect(store.getState().draft.draft).toBeNull();
  });
});

describe('Store：工具展开态跨 key 切换保留', () => {
  it('★ 展开态按 toolId 索引 —— draft→settled 的关键切换不会折叠用户展开的工具行', () => {
    const store = new Store(manualScheduler());

    // 用户展开了 c1（此时是 draft 状态）
    store.toggleTool('c1');
    expect(store.isToolExpanded('c1')).toBe(true);

    // 一轮提交后 draft 被清、落库消息出现 —— 但 c1 的展开态还在
    store.applyEvent(ev('turn_started', { turn: 1 }, 1));
    store.flushDraft();
    store.applyEvent(
      ev('message_committed', { role: 'assistant', turn: 1, messages: [msg('m1', 1, 'x')] }, 2),
    );

    expect(store.isToolExpanded('c1')).toBe(true);
  });
});

describe('selectTimeline：引用稳定性（这是正确性，不是性能）', () => {
  it('★ 输入没变时必须返回**同一个数组引用**', () => {
    // 这不是锦上添花的缓存优化 —— useSyncExternalStore 会在每次提交后
    // 再调一次 getSnapshot 校验；返回新引用 = 判定"store 在渲染中途变了"
    // = 无限重渲染（Maximum update depth exceeded，整页白屏）。
    // 我实际踩过这个坑，所以这条测试守的是**正确性**。
    const store = new Store(manualScheduler());
    store.applyEvent(ev('message_committed', { role: 'user', messages: [msg('m1', 1, '问', 'user')] }, 1));

    const a = selectTimeline(store.getState());
    const b = selectTimeline(store.getState());
    expect(a).toBe(b);
  });

  it('history 变了必须换引用（不能吃到旧数据）', () => {
    const store = new Store(manualScheduler());
    store.applyEvent(ev('message_committed', { role: 'user', messages: [msg('m1', 1, '问', 'user')] }, 1));
    const a = selectTimeline(store.getState());

    store.applyEvent(ev('message_committed', { role: 'assistant', messages: [msg('m2', 2, '答')] }, 2));
    const b = selectTimeline(store.getState());

    expect(b).not.toBe(a);
    expect(b).toHaveLength(2);
  });

  it('draft 变化必须换引用并带上流式节点', () => {
    const store = new Store(manualScheduler());
    store.applyEvent(ev('message_committed', { role: 'user', messages: [msg('m1', 1, '问', 'user')] }, 1));
    const a = selectTimeline(store.getState());

    store.applyEvent(ev('turn_started', { turn: 1 }, 2));
    store.applyEvent(ev('text_delta', { turn: 1, delta: '流', offset: 1 }, 3));
    store.flushDraft();
    const b = selectTimeline(store.getState());

    expect(b).not.toBe(a);
    const tail = b[b.length - 1];
    expect(tail?.kind).toBe('assistant');
    if (tail?.kind !== 'assistant') throw new Error('类型不对');
    expect(tail.status).toBe('streaming');
  });

  it('★★ activeRunId 变化必须换引用并重算末步（否则面板永不出现）', () => {
    /*
     * ⚠️⚠️ 外审第四轮抓出的假验证：
     *
     *   计划书 §11.10 写着「`activeRunId` 未进缓存键：删掉 `lastActiveRunId`
     *   → 面板永不出现」，但那条断言调的其实是 `project()` **不是**
     *   `selectTimeline()`。外审把 `store.ts` 里的
     *   `lastActiveRunId === activeRunId` 删掉、甚至直接把
     *   `selectTimeline` 改成传 `activeRunId: null`，**253 条全绿**。
     *
     * 这条补的就是那个洞：必须从 `selectTimeline` 进，
     * 而不是绕过它直接调 `project`。
     *
     * 场景：一步发过 tool_calls 的 assistant 已落库，Run 还活着。
     *   · activeRunId='run_1' → 它是"未完成步"，turnEnd=false（面板不出现）
     *   · activeRunId=null    → Run 结束，它就是末步，turnEnd=true（面板出现）
     * 两者之间 **messages / attempts / draft 全都没变**，只有 activeRunId 变。
     * 缓存键漏了它 → 返回上一份缓存 → 面板永不出现。
     */
    const store = new Store(manualScheduler());
    store.applyEvent(
      ev(
        'message_committed',
        {
          role: 'assistant',
          messages: [
            {
              ...msg('m1', 1, ''),
              run_id: 'run_1',
              payload: {
                role: 'assistant',
                content: '',
                tool_calls: [{ id: 'c1', function: { name: 'bash', arguments: '{}' } }],
              },
            },
          ],
        },
        1,
      ),
    );
    store.setActiveRunId('run_1');

    const live = selectTimeline(store.getState());
    const liveA = live.find((i) => i.kind === 'assistant');
    expect(liveA?.kind).toBe('assistant');
    if (liveA?.kind !== 'assistant') throw new Error('类型不对');
    expect(liveA.turnEnd).toBe(false);

    // ★ 只改 activeRunId —— messages/attempts/draft 一个都没动
    store.setActiveRunId(null);
    const done = selectTimeline(store.getState());
    const doneA = done.find((i) => i.kind === 'assistant');
    expect(doneA?.kind).toBe('assistant');
    if (doneA?.kind !== 'assistant') throw new Error('类型不对');

    // 引用必须换（缓存键含 activeRunId），且末步判定必须翻过来
    expect(done).not.toBe(live);
    expect(doneA.turnEnd).toBe(true);
  });

  it('draft 清空后时间线里不能再残留流式节点', () => {
    const store = new Store(manualScheduler());
    store.applyEvent(ev('turn_started', { turn: 1 }, 1));
    store.applyEvent(ev('text_delta', { turn: 1, delta: '半截', offset: 1 }, 2));
    store.flushDraft();
    expect(selectTimeline(store.getState())).toHaveLength(1);

    store.applyEvent(
      ev('message_committed', { role: 'assistant', turn: 1, messages: [msg('m1', 1, '半截')] }, 3),
    );
    const items = selectTimeline(store.getState());
    expect(items).toHaveLength(1);
    const only = items[0];
    if (only?.kind !== 'assistant') throw new Error('类型不对');
    expect(only.status).toBe('settled');
  });
});

describe('★ Store 事件分发：每一种瞬态事件都必须被路由', () => {
  // ⚠️ 这一组测试为什么非有不可：
  //
  // 我实现「思考过程」时，类型、draft 逻辑、渲染组件三层全写好了，
  // **唯独漏了 store.ts 里那个 switch 的 case** —— 于是事件落到
  // `default` 分支被当成"不改变渲染状态"直接丢弃，界面什么都不显示。
  //
  // 而当时的测试全都只测 `applyEventToDraft`（draft 层的纯函数），
  // **没有任何一条从 store 入口走**，所以 60 条测试全绿也照样漏。
  //
  // 教训：纯函数测试覆盖不了"分发"这一层。每一种事件类型都要有一条
  // 从这里进、断言它真的到达了 draft。
  it('reasoning_delta 必须到达 draft', () => {
    const store = new Store(manualScheduler());
    store.applyEvent(ev('turn_started', { turn: 1 }, 1));
    store.applyEvent(ev('reasoning_delta', { turn: 1, delta: '思考中', offset: 3 }, 0));
    store.flushDraft();

    const d = store.getState().draft.draft;
    expect(d).not.toBeNull();
    expect(d?.reasoning).toBe('思考中');
  });

  it('text_delta 必须到达 draft', () => {
    const store = new Store(manualScheduler());
    store.applyEvent(ev('turn_started', { turn: 1 }, 1));
    store.applyEvent(ev('text_delta', { turn: 1, delta: '回答', offset: 2 }, 0));
    store.flushDraft();
    expect(store.getState().draft.draft?.text).toBe('回答');
  });

  it('stream_snapshot 必须到达 draft', () => {
    const store = new Store(manualScheduler());
    store.applyEvent(ev('stream_snapshot', { turn: 1, text: '已有', offset: 2 }, 0));
    store.flushDraft();
    expect(store.getState().draft.draft?.text).toBe('已有');
  });

  it('tool_started / tool_finished 必须到达 draft', () => {
    const store = new Store(manualScheduler());
    store.applyEvent(ev('turn_started', { turn: 1 }, 1));
    store.applyEvent(
      ev('tool_started', { turn: 1, id: 'c1', name: 'echo', arguments: '{}' }, 2),
    );
    store.applyEvent(
      ev(
        'tool_finished',
        { turn: 1, id: 'c1', name: 'echo', ok: true, output_preview: 'x', output_len: 1, truncated: false },
        3,
      ),
    );
    store.flushDraft();

    const tools = store.getState().draft.draft?.tools ?? [];
    expect(tools).toHaveLength(1);
    expect(tools[0]?.result?.ok).toBe(true);
  });
});

// ============================================================
// S3：待决审批切片
// ============================================================

function approvalReq(aid: string, callId = 'c1', toolName = 'math_drill_write_plan'): AgentEvent {
  return ev(
    'approval_requested',
    {
      approval_id: aid,
      call_id: callId,
      turn: 1,
      tool_name: toolName,
      arguments: '{"items":[]}',
      reason: '写操作需要你确认',
    },
    5,
  );
}

describe('S3：pendingApprovals 切片', () => {
  it('approval_requested 插入一条；approval_resolved 移除它', () => {
    const store = new Store(manualScheduler());
    store.applyEvent(approvalReq('a1'));
    let list = store.getState().pendingApprovals;
    expect(list).toHaveLength(1);
    expect(list[0]).toMatchObject({
      approvalId: 'a1',
      callId: 'c1',
      toolName: 'math_drill_write_plan',
      submitting: false,
      error: null,
    });

    store.applyEvent(ev('approval_resolved', { approval_id: 'a1', call_id: 'c1', outcome: 'allowed-once' }, 6));
    list = store.getState().pendingApprovals;
    expect(list).toHaveLength(0);
    // 结论按 call_id 记下来（流式阶段 ToolCard 靠它显示「已批准/已拒绝」）
    expect(store.getState().history.approvalOutcomes['c1']).toBe('allowed-once');
  });

  it('★ 重放 after=0 时 approval_requested 幂等（不出现两张卡）', () => {
    const store = new Store(manualScheduler());
    store.applyEvent(approvalReq('a1'));
    store.applyEvent(approvalReq('a1'));
    store.applyEvent(approvalReq('a1'));
    expect(store.getState().pendingApprovals).toHaveLength(1);
  });

  it('两次不同的审批并存（同一 Run 只有一个待决，但重放期间可能短暂两条）', () => {
    const store = new Store(manualScheduler());
    store.applyEvent(approvalReq('a1', 'c1'));
    store.applyEvent(approvalReq('a2', 'c2'));
    expect(store.getState().pendingApprovals.map((a) => a.approvalId)).toEqual(['a1', 'a2']);
  });

  it('移除不存在的审批不造新数组（引用稳定）', () => {
    const store = new Store(manualScheduler());
    store.applyEvent(approvalReq('a1'));
    const before = store.getState().pendingApprovals;
    store.removePendingApproval('nope');
    expect(store.getState().pendingApprovals).toBe(before);
  });

  it('submitting / error 就地改动这一条，其余条目不动', () => {
    const store = new Store(manualScheduler());
    store.applyEvent(approvalReq('a1', 'c1'));
    store.applyEvent(approvalReq('a2', 'c2'));
    store.setApprovalSubmitting('a1', true);
    store.setApprovalError('a2', '网络断了');
    const [a1, a2] = store.getState().pendingApprovals;
    expect(a1?.submitting).toBe(true);
    expect(a1?.error).toBeNull();
    expect(a2?.submitting).toBe(false);
    expect(a2?.error).toBe('网络断了');
  });

  it('卡片已消失后再改 submitting 不会把它复活', () => {
    const store = new Store(manualScheduler());
    store.applyEvent(approvalReq('a1'));
    store.removePendingApproval('a1');
    store.setApprovalSubmitting('a1', true);
    expect(store.getState().pendingApprovals).toHaveLength(0);
  });
});

describe('S3：待决审批的四个清空点（缺一留幽灵卡片）', () => {
  function withPending(): Store {
    const store = new Store(manualScheduler());
    store.applyEvent(approvalReq('a1'));
    expect(store.getState().pendingApprovals).toHaveLength(1);
    return store;
  }

  it('① setCurrentSession', () => {
    const store = withPending();
    store.setCurrentSession('sess_other', null);
    expect(store.getState().pendingApprovals).toHaveLength(0);
    // 顺带：审批结论也清了（Run 级状态）
    expect(store.getState().history.approvalOutcomes).toEqual({});
  });

  it('② beginRun', () => {
    const store = withPending();
    store.beginRun();
    expect(store.getState().pendingApprovals).toHaveLength(0);
  });

  it('③ run_finished', () => {
    const store = withPending();
    store.applyEvent(ev('run_finished', { status: 'completed', reason: 'ok' }, 9));
    expect(store.getState().pendingApprovals).toHaveLength(0);
  });

  it('④ clearPendingApprovals（onRunGone 收尾用）', () => {
    const store = withPending();
    store.clearPendingApprovals();
    expect(store.getState().pendingApprovals).toHaveLength(0);
  });
});

// ============================================================
// 0.5 轻提示切片（`notice(reason="context_trimmed")` 真正可见）
// ============================================================
//
// 历史缺陷：`case 'notice'` 是显式 return（"当前不改变渲染状态"），
// 于是 `loop.py` 发的裁剪说明**服务端发了、用户永远看不到**。

describe('0.5 notice 切片', () => {
  it('★ context_trimmed 的 notice 变成可见轻提示', () => {
    const store = new Store(manualScheduler());
    expect(store.getState().notice).toBeNull();

    store.applyEvent(
      ev('notice', { reason: 'context_trimmed', detail: '较早的对话历史超出上下文预算，已裁剪 4 组' }, 9),
    );

    expect(store.getState().notice).toBe('较早的对话历史超出上下文预算，已裁剪 4 组');
  });

  it('其它 reason 保持不改变渲染状态（不误报到界面上）', () => {
    const store = new Store(manualScheduler());
    store.applyEvent(ev('notice', { reason: 'heartbeat_hint', detail: 'x' }, 9));
    expect(store.getState().notice).toBeNull();
  });

  it('缺 detail 时给一句兜底人话（不是空条）', () => {
    const store = new Store(manualScheduler());
    store.applyEvent(ev('notice', { reason: 'context_trimmed' }, 9));
    expect(store.getState().notice).toContain('上下文预算');
  });

  it('dismissNotice 关掉它；重复关不造新对象', () => {
    const store = new Store(manualScheduler());
    store.applyEvent(ev('notice', { reason: 'context_trimmed', detail: 'a' }, 9));
    store.dismissNotice();
    expect(store.getState().notice).toBeNull();

    const snap = store.getState();
    let notified = 0;
    store.subscribe(() => {
      notified += 1;
    });
    store.dismissNotice();
    expect(store.getState()).toBe(snap);
    expect(notified).toBe(0);
  });

  it('切会话清空轻提示（上一会话的裁剪说明留着毫无意义）', () => {
    const store = new Store(manualScheduler());
    store.applyEvent(ev('notice', { reason: 'context_trimmed', detail: 'a' }, 9));
    store.setCurrentSession('s2', null);
    expect(store.getState().notice).toBeNull();
  });

  it('新 Run 开始时清空（新一轮自己会发自己的结论）', () => {
    const store = new Store(manualScheduler());
    store.applyEvent(ev('notice', { reason: 'context_trimmed', detail: 'a' }, 9));
    store.beginRun();
    expect(store.getState().notice).toBeNull();
  });

  it('清错误条**不**顺手清轻提示（两件事分开）', () => {
    const store = new Store(manualScheduler());
    store.setError('boom');
    store.applyEvent(ev('notice', { reason: 'context_trimmed', detail: 'a' }, 9));
    store.setError(null);
    expect(store.getState().notice).toBe('a');
  });
});
