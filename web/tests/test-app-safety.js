#!/usr/bin/env node
/* app.js 的安全与作答通路（ADR-029 + 缺陷-07 的回归）。
 *
 * ⚠️ 这个文件刻意**不只做源码文本断言**：`head()` 的转义是"行为"，所以从 app.js 里
 * **抽出真函数**（花括号配平切出来）在 vm 里跑，用真 payload 断言输出。
 * 文本断言只留给"分支是否存在"这类结构事实。
 */
'use strict';
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const APP = path.join(__dirname, '..', 'js', 'app.js');
const src = fs.readFileSync(APP, 'utf8');

let pass = 0, fail = 0;
function ok(label, cond, extra) {
  if (cond) { pass++; console.log('  ✓ ' + label + (extra ? '  ' + extra : '')); }
  else { fail++; console.log('  ✗ ' + label + (extra ? '  ' + extra : '')); }
}

/** 从 app.js 里切出一个顶层 function 声明（花括号配平）。 */
function grab(name) {
  const i = src.indexOf('function ' + name + '(');
  if (i < 0) throw new Error('app.js 里找不到 function ' + name);
  let depth = 0;
  for (let k = src.indexOf('{', i); k < src.length; k++) {
    if (src[k] === '{') depth++;
    else if (src[k] === '}') { depth--; if (depth === 0) return src.slice(i, k + 1); }
  }
  throw new Error('花括号不配平：' + name);
}

console.log('\napp.js：渲染转义（缺陷-07）');
{
  const ctx = vm.createContext({ console, String, RegExp });
  vm.runInContext(grab('esc') + '\n' + grab('head') +
    '\n;this.__head = head;', ctx);

  const payload = '<img src=x onerror=alert(document.cookie)>';
  const out = ctx.__head(payload, payload, '<button class="btn">真按钮</button>');
  ok('head() 的 title 被转义（hash 里的尖括号进不来）', out.indexOf('<img') < 0, out.slice(0, 90));
  ok('head() 的 sub 也被转义', (out.match(/&lt;img/g) || []).length === 2);
  ok('head() 的 actions 仍是原样 HTML（按钮要能点）', out.indexOf('<button class="btn">真按钮</button>') >= 0);
}

console.log('\napp.js：语料题的自评入口（ADR-029，占练习池 98%）');
ok('renderQBody 里四种「机器判不了」的类型都走自评分支（含 symbolic/interval/set）',
   src.indexOf('SELF_ASSESSED = { self_report: 1, symbolic: 1, interval: 1, set: 1 }') >= 0 &&
   src.indexOf('if (SELF_ASSESSED[q.answerType])') >= 0);
ok('自评提交传的是「对 / 错」（判定器只认这几个词）',
   src.indexOf("App.selfReport(\\'' + q.id + '\\',\\'对\\')") >= 0 ||
   src.indexOf("App.selfReport('\\'' + q.id + '\\',\\'对\\')") >= 0 ||
   /App\.selfReport\([^)]*'对'/.test(src));
ok('「看答案」按钮走 revealSelfAnswer（答案在 browser 身份下本来就有）',
   src.indexOf('App.revealSelfAnswer = function') >= 0 &&
   src.indexOf("App.revealSelfAnswer(\\'' + q.id") >= 0);
ok('自评提交与选择/填空同一条判定链（submitAnswer）',
   /App\.selfReport = function[\s\S]{0,220}submitAnswer\(q, verdict\)/.test(src));

console.log('\napp.js：答案文本一律经 md() 渲染（转义 + LaTeX）');
{
  const wrapped = (src.match(/md\(AIEngine\.Judge\.answerText\(q\)\)/g) || []).length;
  const bare = (src.match(/(?<!md\()AIEngine\.Judge\.answerText\(q\)/g) || []).length;
  ok('每个调用点都包了 md()（原三处 + 自评的「看答案」）', wrapped >= 3, 'wrapped=' + wrapped);
  ok('没有裸拼的 answerText', bare === 0, 'bare=' + bare);
  ok('错题本的「我的答案」已转义（用户自由文本）',
     src.indexOf("esc(a.answer || '（未作答）')") >= 0);
}

console.log('');
if (fail) { console.log('❌ 失败 ' + fail + ' 项 / 通过 ' + pass + ' 项'); process.exit(1); }
console.log('✅ 全部通过：' + pass + ' 项');
