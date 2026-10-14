#!/usr/bin/env node
/* 内置引擎（对话式学习/验收）的判定必须**真的用服务端结果**（复核报告 缺陷-17 的回归）。
 *
 * 旧行为：`var ok = Judge.check(q, msg)` —— `Judge.check` 返回 Promise ⇒ 恒真
 * ⇒ 答错也显示「答对啦」，`attempt.correct` 永远是 true（服务端判定被丢掉）。
 *
 * 这个用例**真跑** engine.js（vm + 最小桩），喂一个"服务端说错"的判定，断言引擎判错。
 */
'use strict';
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const ENGINE = path.join(__dirname, '..', 'js', 'engine.js');
const src = fs.readFileSync(ENGINE, 'utf8');

let pass = 0, fail = 0;
function ok(label, cond, extra) {
  if (cond) { pass++; console.log('  ✓ ' + label + (extra ? '  ' + extra : '')); }
  else { fail++; console.log('  ✗ ' + label + (extra ? '  ' + extra : '')); }
}

const QUESTION = {
  id: 'q1', kid: 'k1', type: 'blank', answer: '2', analysis: '等价无穷小',
  difficulty: 1, stem: '求极限',
};

function makeEngine(verdict) {
  const win = {
    KDATA: { categories: [{ id: 'c', name: '高数', chapters: [{ name: '章', nodes: [{ id: 'k1', title: '考点' }] }] }] },
    QDATA: [QUESTION],
    MDStore: { judge: () => Promise.resolve({ correct: verdict, verdict: verdict ? 'server_true' : 'server_false' }) },
  };
  // engine.js 把 KDATA / QDATA 当日志全局用（浏览器里它们就是全局）⇒ 桩里也要挂到 context 上
  const ctx = vm.createContext({ window: win, KDATA: win.KDATA, QDATA: win.QDATA, MDStore: win.MDStore,
    console, Promise, JSON, Math, String, Array, Object, Date });
  vm.runInContext(src, ctx, { filename: ENGINE });
  return win.AIEngine;
}

(async function run() {
  console.log('\n内置引擎的判定（缺陷-17）');

  // ① 验收分支：服务端说"错" ⇒ 引擎必须判错（旧代码会判对）
  {
    const engine = makeEngine(false);
    const sess = { kid: 'k1', stage: 'quiz', acceptQueue: ['q1'], acceptIndex: 0,
                   acceptTotal: 1, acceptCorrect: 0, history: [] };
    const r = await engine.builtinRespond(sess, '3');
    ok('服务端说错 ⇒ 引擎判错（不许把 Promise 当布尔）',
       r.attempt && r.attempt.correct === false, JSON.stringify(r.attempt));
    ok('文案也不是「答对啦」', r.text.indexOf('答对') < 0);
    ok('验收统计 = 0 对', r.acceptResult && r.acceptResult.correct === 0);
  }

  // ② 验收分支：服务端说"对" ⇒ 判对（别矫枉过正）
  {
    const engine = makeEngine(true);
    const sess = { kid: 'k1', stage: 'quiz', acceptQueue: ['q1'], acceptIndex: 0,
                   acceptTotal: 1, acceptCorrect: 0, history: [] };
    const r = await engine.builtinRespond(sess, '2');
    ok('服务端说对 ⇒ 引擎判对', r.attempt && r.attempt.correct === true);
    ok('验收统计 = 1 对', r.acceptResult && r.acceptResult.correct === 1);
  }

  // ③ 练习分支（非验收）：同样以服务端为准
  {
    const engine = makeEngine(false);
    const sess = { kid: 'k1', stage: 'idle', practiceQ: QUESTION, history: [] };
    const r = await engine.builtinRespond(sess, '3');
    ok('练习分支：服务端说错 ⇒ attempt.correct=false 且提示看解析',
       r.attempt && r.attempt.correct === false && r.text.indexOf('解析') >= 0);
  }

  console.log('');
  if (fail) { console.log('❌ 失败 ' + fail + ' 项 / 通过 ' + pass + ' 项'); process.exit(1); }
  console.log('✅ 全部通过：' + pass + ' 项');
})();
