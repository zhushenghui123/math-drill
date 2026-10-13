#!/usr/bin/env node
/* 当天题单以谁为准（ADR-027）—— 静态交叉验证。
 *
 * 这条链路上最容易出错的是**两个进程各记一份**：
 *   · 服务端（/api/daily）说"今天有 agent 排的题单"；
 *   · 控制台把当天清单**缓存在 blob 里**（`state.daily`），早上打开页面、agent 中午才排题。
 * 所以这里钉两件事：api.js 必须把 plan 与**题号顺序**接住；app.js 必须在**同一个日期里**
 * 比对 revision 并用服务端给的顺序，而不是一直用缓存那份。
 */
'use strict';
const fs = require('fs');
const path = require('path');

const REPO = path.join(__dirname, '..');
const api = fs.readFileSync(path.join(REPO, 'js', 'api.js'), 'utf8');
const app = fs.readFileSync(path.join(REPO, 'js', 'app.js'), 'utf8');

let pass = 0, fail = 0;
function ok(label, cond, extra) {
  if (cond) { pass++; console.log('  ✓ ' + label + (extra ? '  ' + extra : '')); }
  else { fail++; console.log('  ✗ ' + label + (extra ? '  ' + extra : '')); }
}

console.log('\n当天题单来源（ADR-027）');

ok('api.js 接住 /api/daily 的 plan', api.indexOf('r.data.plan') >= 0 && api.indexOf('dailyPlan:') >= 0);
ok('api.js 接住服务端给的题号顺序（顺序即题单顺序）',
   api.indexOf('dailyIds:') >= 0 && api.indexOf('ids: r.data.questions.map') >= 0);
ok('app.js：plan 活跃且 revision 变了 ⇒ 用服务端给的题号（不自己再抽）',
   app.indexOf('d.planRevision !== rev') >= 0 && app.indexOf('if (ids.length) d.quizIds = ids;') >= 0);
ok('app.js：plan 被撤 ⇒ 回到本机兜底题单',
   app.indexOf('d.quizIds = pickDailyQuiz(5);') >= 0 && app.indexOf('d.planActive = false;') >= 0);
ok('app.js：plan 生效时不再声称"抽题策略"（那句话只属于兜底）',
   app.indexOf("(plan && plan.active) ? 'agent 排的题单'") >= 0);
ok('app.js：界面上把来源说清楚（agent 排定 / 临时题单）',
   app.indexOf('agent 排定') >= 0 && app.indexOf('临时题单') >= 0);
ok('兜底路径没被破坏：没有 plan 时依旧 pickDailyQuiz + 当天缓存',
   app.indexOf('quizIds: pickDailyQuiz(5)') >= 0 && app.indexOf("state.daily.date === t") >= 0);

console.log('');
if (fail) { console.log('❌ 失败 ' + fail + ' 项 / 通过 ' + pass + ' 项'); process.exit(1); }
console.log('✅ 全部通过：' + pass + ' 项');
