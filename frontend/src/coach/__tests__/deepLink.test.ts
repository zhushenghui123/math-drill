/**
 * 题号深链解析（`/?qid=...&action=...`）。
 *
 * ## 两组断言，各守一条红线
 *
 * 1. **合法链接必须稳定**：三种 `action` 各自的标题与预填词，未知 `action`
 *    回退 `explain`（一个拼错的参数不该让整个链接失效）。
 * 2. **非法链接必须静默丢弃**：`qid` 会进提示词、也会（通过会话标题）进 DOM。
 *    `s1,s2` 会让模型以为一次能问两题（后端 `math_drill_stem` 只收一个），
 *    `<script>` 是一条注入尝试，超长值是想把提示词撑满。它们一律 `null`。
 *
 * ⚠️ 还有一条**不是这个文件能测的**红线：解析结果只预填，绝不自动发送
 *    （GET 触发模型调用 = 跨站链接就能烧用户的 API 额度）。
 *    那条由 `Composer.test.tsx` 的"prefill 不触发 onSend"守着。
 */

import { describe, expect, it } from 'vitest';
import { parseDeepLink, stripSearchFromUrl } from '../deepLink';

describe('parseDeepLink：合法链接', () => {
  it('默认 action = explain，标题与预填词带题号', () => {
    const r = parseDeepLink('?qid=s0014');
    expect(r).not.toBeNull();
    expect(r?.action).toBe('explain');
    expect(r?.qid).toBe('s0014');
    expect(r?.sessionTitle).toBe('题 s0014 · 讲题');
    expect(r?.prefill).toContain('s0014');
    expect(r?.prefill).toContain('math_drill_stem');
    // 讲题不许直接给答案 —— 这条是教练人设的核心
    expect(r?.prefill).toContain('不要直接给出最终答案');
  });

  it('action=review（复盘）', () => {
    const r = parseDeepLink('?qid=lin.det.05ea473736a6&action=review');
    expect(r?.action).toBe('review');
    expect(r?.qid).toBe('lin.det.05ea473736a6');
    expect(r?.sessionTitle).toBe('题 lin.det.05ea473736a6 · 复盘');
    expect(r?.prefill).toContain('复盘');
  });

  it('action=hint（只给第一步提示）', () => {
    const r = parseDeepLink('?qid=eval_001&action=hint');
    expect(r?.action).toBe('hint');
    expect(r?.sessionTitle).toBe('题 eval_001 · 提示');
    expect(r?.prefill).toContain('不要剧透');
  });

  it('★ 未知 action 回退 explain（不让拼错的参数废掉整条链接）', () => {
    for (const bad of ['explain_all', 'HINT ', '', 'undefined']) {
      const r = parseDeepLink(`?qid=s1&action=${encodeURIComponent(bad)}`);
      expect(r?.action, `action=${bad}`).toBe(bad.trim().toUpperCase() === 'HINT' ? 'hint' : 'explain');
    }
  });

  it('前导 ? 可有可无（URLSearchParams 自己容错）', () => {
    expect(parseDeepLink('qid=s1')?.qid).toBe('s1');
  });

  it('题号允许 . _ : -（研数真实题号长这样）', () => {
    for (const qid of ['s0014', 'eval_030', 'lin.det.05ea473736a6', 'a:b', 'A-B']) {
      expect(parseDeepLink(`?qid=${encodeURIComponent(qid)}`)?.qid, qid).toBe(qid);
    }
  });
});

describe('parseDeepLink：非法链接必须静默丢弃', () => {
  it('★ 多题号（逗号/分号）一律 null —— 后端只收一个题号', () => {
    expect(parseDeepLink('?qid=s1,s2')).toBeNull();
    expect(parseDeepLink('?qid=s1;s2')).toBeNull();
  });

  it('★ 空白 / 控制字符 / 标签 / 引号一律 null', () => {
    for (const bad of [' s1', 's1 ', 's 1', '<script>', 's1<script>', '"s1"', "s'1", 's1\n', 's1\t2']) {
      expect(parseDeepLink(`?qid=${encodeURIComponent(bad)}`), JSON.stringify(bad)).toBeNull();
    }
  });

  it('★ 超长（> 64）一律 null', () => {
    expect(parseDeepLink(`?qid=${'a'.repeat(64)}`)).not.toBeNull();
    expect(parseDeepLink(`?qid=${'a'.repeat(65)}`)).toBeNull();
  });

  it('缺 qid / 空 qid 一律 null', () => {
    expect(parseDeepLink('')).toBeNull();
    expect(parseDeepLink('?action=explain')).toBeNull();
    expect(parseDeepLink('?qid=')).toBeNull();
    expect(parseDeepLink('?qid=%20')).toBeNull();
  });

  it('★ 非法题号不许出现在任何产物里（连标题都不许带）', () => {
    const r = parseDeepLink('?qid=%3Cscript%3Ealert(1)%3C/script%3E');
    expect(r).toBeNull();
  });
});

describe('stripSearchFromUrl', () => {
  it('保留 path 与 hash，丢掉 query', () => {
    expect(stripSearchFromUrl({ pathname: '/', hash: '#turn-3' })).toBe('/#turn-3');
  });
});
