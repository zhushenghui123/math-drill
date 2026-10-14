#!/usr/bin/env node
/* 合规红线：**语料不随仓分发**（R4 / ADR-008 / BOUNDARY §0）。
 *
 * 复核报告 缺陷-18：`web/js/data-questions.js` 自相矛盾 —— 头注释说"204 道上游题不再随仓分发"，
 * 正文却又把那 204 道题赋给 `window.QDATA`（101 KB 数据照旧在公开仓里）。
 * 这条测试就是那条红线的机械形态：本文件只许有一个**空数组**。
 */
'use strict';
const fs = require('fs');
const path = require('path');

const FILE = path.join(__dirname, '..', 'js', 'data-questions.js');
const src = fs.readFileSync(FILE, 'utf8');

let pass = 0, fail = 0;
function ok(label, cond, extra) {
  if (cond) { pass++; console.log('  ✓ ' + label + (extra ? '  ' + extra : '')); }
  else { fail++; console.log('  ✗ ' + label + (extra ? '  ' + extra : '')); }
}

console.log('\n合规：语料不随仓（缺陷-18）');

// ① 不许出现题面/答案字段（哪怕在注释里的"存档"也不算 —— 那正是旧版的病）
ok('data-questions.js 里没有题面字段（stem:）', !/stem\s*:/.test(src));
ok('没有答案字段（answer:）', !/answer\s*:/.test(src));
ok('没有选项字段（options:）', !/options\s*:/.test(src));

// ② 只许有一个赋值，且必须是空数组（**注释里提到它不算** —— 本文件的注释正是在讲这段历史）
const codeOnly = src.replace(/\/\*[\s\S]*?\*\//g, '');
const assigns = codeOnly.match(/window\.QDATA\s*=/g) || [];
ok('只赋值一次（旧版正是"先空后满"两次赋值）', assigns.length === 1, 'assigns=' + assigns.length);
ok('赋的是空数组', /window\.QDATA\s*=\s*\[\s*\]\s*;/.test(src));

// ③ 文件体积回到"注释级"（旧版 101 KB）
const kb = Buffer.byteLength(src, 'utf8') / 1024;
ok('文件体积回到注释级（< 5 KB）', kb < 5, kb.toFixed(1) + ' KB');

// ④ 运行时也得是空数组
{
  const win = {};
  const vm = require('vm');
  vm.runInContext(src, vm.createContext({ window: win }), { filename: FILE });
  ok('执行后 window.QDATA 是空数组', Array.isArray(win.QDATA) && win.QDATA.length === 0);
}

console.log('');
if (fail) { console.log('❌ 失败 ' + fail + ' 项 / 通过 ' + pass + ' 项'); process.exit(1); }
console.log('✅ 全部通过：' + pass + ' 项');
