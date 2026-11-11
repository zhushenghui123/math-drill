#!/usr/bin/env node
/* 公式字体闸（ADR-033）—— 2026-11-11 实测事故的回归。
 *
 * 事故现象：屏幕上「f(x) ≠ 0」显示成「f(x) = 0」。
 * 成因不是数据（库里是 `\neq`），而是 KaTeX 画「≠」的方式：它把字体私有区的
 * 斜线字形 U+E020 叠在「=」上（`.rlap` 覆盖层）。**字体没加载时那个私有区字形
 * 什么都不画** ⇒ 屏幕只剩「=」，数学含义被静默改掉。
 * 本地复现：拦掉 *.woff2 后渲染 `\neq 0`，输出的像素级结果与被测截图一致。
 *
 * 所以 `katexOK()` 多了一道字体闸：字体没到位就不让 KaTeX 上（退回原文），
 * 并且只告警一次。这个文件守的就是那道闸的四条分支 —— 它一旦被改坏，
 * 「≠ 变 =」会再次静默发生，而没有人会收到任何提示。
 *
 * ⚠️ 与 test-app-safety.js 同款做法：从 app.js 里**抽出真函数**（花括号配平）在 vm 里跑，
 * 不做源码文本断言。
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
    if (src[k] === '{') { depth++; continue; }
    if (src[k] === '}') { depth--; if (depth === 0) return src.slice(i, k + 1); }
  }
  throw new Error('花括号不配平：' + name);
}

/** 造一个只含渲染所需东西的沙箱；fonts 传 null = 环境没有 Font Loading API。 */
function sandbox({ fonts = null, hasKatex = true } = {}) {
  const warnings = [];
  const toasts = [];
  const ctx = vm.createContext({
    console: { warn: (m) => warnings.push(String(m)) },
    String,
    document: fonts === null ? {} : { fonts },
    window: hasKatex ? { katex: { renderToString: () => '<span class="katex"></span>' } } : {},
    toast: (m, t) => toasts.push([String(m), t]),
  });
  vm.runInContext('var katexFontWarned = false;\n' + grab('katexFontsReady') + '\n' +
    grab('katexOK') + '\n;this.__ready = katexFontsReady; this.__ok = katexOK;', ctx);
  return { ctx, warnings, toasts };
}

console.log('\nKaTeX 字体闸（ADR-033：≠ 不许静默退化成 =）');

/* ① 字体已加载 → KaTeX 正常上 */
{
  const s = sandbox({ fonts: { status: 'loaded', check: () => true } });
  ok('字体已加载 ⇒ katexOK() 为真', s.ctx.__ok() === true);
  ok('字体已加载 ⇒ 不告警', s.warnings.length === 0);
}

/* ② 字体缺失（已落定但 check 为假）⇒ 不许上，且只告警一次 */
{
  const s = sandbox({ fonts: { status: 'loaded', check: () => false } });
  ok('字体缺失 ⇒ katexOK() 为假（退回原文，而不是画出一个假的 =）', s.ctx.__ok() === false);
  ok('字体缺失 ⇒ 有 console.warn 提示', s.warnings.length === 1 && /字体/.test(s.warnings[0]));
  ok('字体缺失 ⇒ 有 toast 让用户刷新', s.toasts.length === 1 && s.toasts[0][1] === 'no');
  s.ctx.__ok(); s.ctx.__ok();
  ok('反复渲染也只告警一次（不刷屏）', s.warnings.length === 1 && s.toasts.length === 1);
}

/* ③ 首屏还在下载（status=loading）⇒ 按可用处理，免得闪一片原文 */
{
  const s = sandbox({ fonts: { status: 'loading', check: () => false } });
  ok('字体仍在下载 ⇒ katexOK() 为真（首屏不闪原文）', s.ctx.__ok() === true);
  ok('字体仍在下载 ⇒ 不告警', s.warnings.length === 0);
}

/* ④ 没有 Font Loading API（老浏览器 / jsdom）⇒ 保持原行为 */
{
  const s = sandbox({ fonts: null });
  ok('无 Font Loading API ⇒ katexOK() 为真', s.ctx.__ok() === true);
}

/* ⑤ KaTeX 本身没加载 ⇒ 一律假（原有行为不能丢） */
{
  const s = sandbox({ fonts: { status: 'loaded', check: () => true }, hasKatex: false });
  ok('window.katex 缺失 ⇒ katexOK() 为假', s.ctx.__ok() === false);
}

/* ⑥ check() 抛异常（某些浏览器态）⇒ 当可用，不许把整页渲染搞挂 */
{
  const s = sandbox({ fonts: { status: 'loaded', check: () => { throw new Error('boom'); } } });
  ok('check() 抛错 ⇒ 不炸，按可用处理', s.ctx.__ok() === true);
}

console.log('');
if (fail === 0) console.log('✅ KaTeX 字体闸：' + pass + ' 项');
else console.log('❌ 有失败：' + pass + ' 项，失败 ' + fail);
process.exit(fail === 0 ? 0 : 1);
