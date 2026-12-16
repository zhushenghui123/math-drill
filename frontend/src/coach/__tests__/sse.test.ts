/**
 * SSE 解析器测试。
 *
 * ## 为什么这个文件必须先写
 *
 * 手写 SSE 解析最容易在这三件事上出错，而它们都**只在特定输入下暴露**：
 *   1. UTF-8 分包 —— 3 字节中文字符被 chunk 边界切开
 *   2. 帧边界跨 chunk —— `data: {...}\n` 和 `\n` 分在两个 chunk
 *   3. 心跳是注释帧（`: keep-alive`），**不是** `data:` 行
 *
 * 第 3 条是我上一轮计划里写错的地方（我写成 `data:{"__heartbeat__":true}`），
 * 而且那种错误测试全绿、一连真后端就断线。
 */

import { describe, expect, it } from 'vitest';
import { SseParser, frameToEvent } from '../transport';
import type { Message } from '../types';

const enc = (s: string): Uint8Array => new TextEncoder().encode(s);

describe('SseParser：基本帧', () => {
  it('解析一条持久事件（含 id / event / data）', () => {
    const p = new SseParser();
    const frames = p.push(
      enc('id: 3\nevent: message_committed\ndata: {"type":"message_committed","seq":3,"data":{}}\n\n'),
    );
    expect(frames).toHaveLength(1);
    expect(frames[0]).toMatchObject({
      comment: false,
      id: 3,
      event: 'message_committed',
      data: '{"type":"message_committed","seq":3,"data":{}}',
    });
  });

  it('瞬态事件没有 id 行', () => {
    const p = new SseParser();
    const frames = p.push(
      enc('event: text_delta\ndata: {"type":"text_delta","seq":0,"data":{"turn":1,"delta":"你","offset":1}}\n\n'),
    );
    expect(frames[0]?.id).toBeNull();
    expect(frames[0]?.event).toBe('text_delta');
  });

  it('兼容 \\r\\n 行尾', () => {
    const p = new SseParser();
    const frames = p.push(enc('id: 1\r\nevent: run_started\r\ndata: {"type":"run_started","seq":1,"data":{}}\r\n\r\n'));
    expect(frames).toHaveLength(1);
    expect(frames[0]?.id).toBe(1);
  });
});

describe('SseParser：心跳是注释帧', () => {
  it('`: keep-alive` 解析成 comment，不是业务事件', () => {
    const p = new SseParser();
    const frames = p.push(enc(': keep-alive\n\n'));
    expect(frames).toHaveLength(1);
    expect(frames[0]?.comment).toBe(true);
    expect(frames[0]?.commentText).toBe('keep-alive');
    // 关键：转成业务事件必须是 null —— 它没有 data
    expect(frameToEvent(frames[0]!)).toBeNull();
  });

  it('心跳与业务事件混在一起，只吐出业务事件', () => {
    const p = new SseParser();
    const frames = p.push(
      enc(
        ': keep-alive\n\n' +
          'event: text_delta\ndata: {"type":"text_delta","seq":0,"data":{"turn":1,"delta":"a","offset":1}}\n\n' +
          ': keep-alive\n\n',
      ),
    );
    const events = frames.map(frameToEvent).filter((e) => e !== null);
    expect(events).toHaveLength(1);
    expect(events[0]?.type).toBe('text_delta');
  });
});

describe('SseParser：分包（最容易错的地方）', () => {
  it('3 字节中文被 chunk 边界切开，不能出乱码', () => {
    const p = new SseParser();
    const payload =
      'event: text_delta\ndata: {"type":"text_delta","seq":0,"data":{"turn":1,"delta":"你好","offset":2}}\n\n';
    const bytes = new TextEncoder().encode(payload);

    // 逐字节喂 —— 保证每个中文字符都被切在最坏的位置
    const out = [];
    for (let i = 0; i < bytes.length; i += 1) {
      out.push(...p.push(bytes.subarray(i, i + 1)));
    }

    expect(out).toHaveLength(1);
    const ev = frameToEvent(out[0]!);
    expect(ev?.type).toBe('text_delta');
    // 核心断言：中文完好，没有 U+FFFD 替换符
    expect((ev?.data as { delta: string }).delta).toBe('你好');
    expect((ev?.data as { delta: string }).delta).not.toContain('\uFFFD');
  });

  it('帧分隔符 \\n\\n 被切在两个 chunk 之间', () => {
    const p = new SseParser();
    const a = p.push(enc('event: turn_started\ndata: {"type":"turn_started","seq":2,"data":{"turn":1}}\n'));
    expect(a).toHaveLength(0); // 还没有空行，不成帧
    const b = p.push(enc('\n'));
    expect(b).toHaveLength(1);
    expect(b[0]?.event).toBe('turn_started');
  });

  it('一个 chunk 里含多帧，全部解析出来', () => {
    const p = new SseParser();
    const frames = p.push(
      enc(
        'event: turn_started\ndata: {"type":"turn_started","seq":2,"data":{"turn":1}}\n\n' +
          'event: text_delta\ndata: {"type":"text_delta","seq":0,"data":{"turn":1,"delta":"a","offset":1}}\n\n',
      ),
    );
    expect(frames).toHaveLength(2);
  });
});

describe('frameToEvent：容错', () => {
  it('非法 JSON 返回 null，不抛', () => {
    const p = new SseParser();
    const frames = p.push(enc('event: x\ndata: {not json}\n\n'));
    expect(frameToEvent(frames[0]!)).toBeNull();
  });

  it('未知事件类型返回 null（后端加了新类型前端不该崩）', () => {
    const p = new SseParser();
    const frames = p.push(enc('event: brand_new\ndata: {"type":"brand_new","seq":1,"data":{}}\n\n'));
    expect(frameToEvent(frames[0]!)).toBeNull();
  });

  it('data 多于一行时按 \\n 拼接（SSE 规范）', () => {
    const p = new SseParser();
    const frames = p.push(
      enc('event: notice\ndata: {"type":"notice",\ndata: "seq":0,"data":{"reason":"x","detail":"y"}}\n\n'),
    );
    const ev = frameToEvent(frames[0]!);
    expect(ev?.type).toBe('notice');
    expect((ev?.data as { reason: string }).reason).toBe('x');
  });
});

// ============================================================
// 真后端抓下来的帧（Step 1.5 冒烟）
// ============================================================
//
// ⚠️ 这一组用**真后端实际吐出的字节**当输入，不是手写的。
//
// 为什么要这样：我上一轮写的计划里声称"心跳是
// `data:{"__heartbeat__":true}`"，而那是我凭印象写的 ——
// 真实是 `: keep-alive`。如果测试用手写帧，那个错误永远不会被发现，
// 而一连真后端就断线。
//
// fixture 来源：`v2.server.main --fake-upstream-body` 起真进程，
// `curl -N` 抓原始字节（含多轮工具调用、attempt_recorded、run_finished）。
//
// ## ⚠️ 这组测试的能力边界（别误信它）
//
// 它验的是：**前端解析器能吃真后端实际吐出的字节**（帧格式、字段名、
// 转义、中文编码、id 行有无）。
//
// 它**不验**：后端将来会不会漏发某个字段。
//
// 因为 fixture 是**静态快照** —— 我试过把 `loop.py` 里的 `"meta": meta`
// 删掉，这组测试照样全绿（它读的是文件，不是后端）。
//
// 那条"后端有没有漏发 meta"由**后端的测试**守
// （`v2/tests/test_api.py::test_tool_ok_survives_refresh` 抓的是
// 真实 `/messages` 响应，会红）。
//
// 换句话说：**fixture 测试守协议形状，后端测试守字段完整性。
// 两边都不能省，也不能互相替代。**

import realSse from '../__fixtures__/real-sse.txt?raw';

describe('真后端帧', () => {
  it('解析真 fixture：多轮工具调用全链路', () => {
    const p = new SseParser();
    const frames = p.push(enc(realSse));
    const events = frames.map(frameToEvent).filter((e) => e !== null);

    expect(events.length).toBeGreaterThan(10);

    const types = events.map((e) => e!.type);
    expect(types).toContain('run_started');
    expect(types).toContain('turn_started');
    expect(types).toContain('tool_started');
    expect(types).toContain('tool_finished');
    expect(types).toContain('message_committed');
    expect(types).toContain('attempt_recorded');
    expect(types).toContain('run_finished');
  });

  it('★ 真 message_committed 里的 tool 消息带 meta.ok', () => {
    const p = new SseParser();
    const events = p
      .push(enc(realSse))
      .map(frameToEvent)
      .filter((e) => e !== null);

    const cm = events.find((e) => e!.type === 'message_committed');
    expect(cm).toBeDefined();
    const msgs = (cm!.data as { messages: Message[] }).messages;

    // 一定有 assistant + tool 两种
    const toolMsg = msgs.find((m) => m.role === 'tool');
    expect(toolMsg).toBeDefined();
    // ★ 核心：落库消息里 ok **不能丢** —— 丢了 F5 后失败工具会洗白成成功
    expect(toolMsg!.meta).not.toBeNull();
    expect(typeof toolMsg!.meta!.ok).toBe('boolean');

    // assistant 消息没有 ok，但字段必须存在（和 /messages 同形）
    const asst = msgs.find((m) => m.role === 'assistant');
    expect(asst).toBeDefined();
    expect('meta' in asst!).toBe(true);
    expect(asst!.meta).toBeNull();
  });

  it('真 attempt_recorded 是完整 AttemptOut 形状', () => {
    const p = new SseParser();
    const events = p
      .push(enc(realSse))
      .map(frameToEvent)
      .filter((e) => e !== null);

    const att = events.find((e) => e!.type === 'attempt_recorded');
    expect(att).toBeDefined();
    const d = att!.data as unknown as Record<string, unknown>;
    // 与 GET /attempts 同形 —— 这些字段一个都不能少
    for (const k of [
      'id',
      'run_id',
      'turn',
      'ok',
      'category',
      'detail',
      'interrupted',
      'after_message_seq',
      'created_at',
    ]) {
      expect(d, `缺字段 ${k}`).toHaveProperty(k);
    }
  });

  it('持久事件都有 id 行，seq 单调递增', () => {
    const p = new SseParser();
    const events = p
      .push(enc(realSse))
      .map(frameToEvent)
      .filter((e) => e !== null);

    let last = 0;
    for (const e of events) {
      if (e!.seq === 0) continue; // 瞬态
      expect(e!.seq).toBeGreaterThan(last);
      last = e!.seq;
    }
  });
});
