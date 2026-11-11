#!/usr/bin/env node
/* 公式字体闸（ADR-033）—— 2026-11-11 实测事故的回归。
 *
 * 事故现象：屏幕上「f(x) ≠ 0」显示成「f(x) = 0」。
 * 成因不是数据（库里是 `\neq`），而是 KaTeX 画「≠」的方式：它把字体私有区的
 * 斜线字形 U+E020 叠在「=」上（`.rlap` 覆盖层）。**字体没加载时那个私有区字形
 * 什么都不画** ⇒ 屏幕只剩「=」，数学含义被静默改掉。
 * 本地复现：拦掉 *.woff2 后渲染 `\neq 0`，像素级结果与被测截图一致。
 *
 * 所以 `katexOK()` 多了一道字体闸。**第一版写错了一次**：只信 `document.fonts.check()`，
 * 而全新页面上「字体还没被用过」⇒ check 恒为 false ⇒ 闸拦住第一次渲染 ⇒ 字体永远不被
 * 请求 ⇒ 永远 false（自我锁死，整页退化成 LaTeX 原文，实测复现）。
 * 现在改成主动 `fonts.load()` 探测 + pending 放行，这个文件守的就是这套状态机。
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

const tick = () => new Promise((r) => setTimeout(r, 0));

/**
 * 造沙箱。`load` 决定 fonts.load() 的行为：
 *   'ok'       → 两个字体都 loaded
 *   'failed'   → 返回的 FontFace 状态是 error
 *   'throws'   → fonts.load 抛异常
 *   'missing'  → 环境没有 Font Loading API
 */
function sandbox({ load = 'ok', hasKatex = true } = {}) {
  const warnings = [], toasts = [], rerenders = [];
  const faces = (st) => [{ family: 'KaTeX_Main', status: st }, { family: 'KaTeX_Math', status: st }];
  let fonts = null;
  if (load !== 'missing') {
    fonts = {
      status: 'loaded',
      check: () => false,                     // 全新页面上真实浏览器的表现：check 恒 false
      load: () => {
        if (load === 'throws') throw new Error('boom');
        if (load === 'failed') return Promise.resolve(faces('error'));
        return Promise.resolve(faces('loaded'));
      },
    };
  }
  const ctx = vm.createContext({
    Promise, console: { warn: (m) => warnings.push(String(m)) }, String,
    document: { fonts, getElementById: () => ({}) },
    window: hasKatex ? { katex: { renderToString: () => '<span class="katex"></span>' } } : {},
    toast: (m, t) => toasts.push([String(m), t]),
    route: () => rerenders.push(1),
  });
  vm.runInContext(
    'var katexFontState = "pending";\nvar katexFontWarned = false;\n' +
    grab('warnKatexFonts') + '\n' + grab('probeKatexFonts') + '\n' + grab('katexOK') +
    '\n;this.__ok = katexOK; this.__probe = probeKatexFonts; this.__state = () => katexFontState;',
    ctx);
  // 与 app.js 初始化时一致：模块体里就把探测挂上（afterFail = 重渲染一次）
  ctx.__probe(() => rerenders.push(1));
  return { ctx, warnings, toasts, rerenders };
}

(async () => {
  console.log('\nKaTeX 字体闸（ADR-033：≠ 不许静默退化成 =）');

  /* ① 探测未落定（pending）⇒ 必须放行，否则字体永远不被请求 = 自我锁死 */
  {
    const s = sandbox({ load: 'ok' });
    ok('pending 期间放行（不许因"还没下完"整页降级）', s.ctx.__ok() === true);
    ok('pending 期间不告警', s.warnings.length === 0);
    await tick();
    ok('探测成功 ⇒ 状态 ok', s.ctx.__state() === 'ok');
    ok('探测成功 ⇒ 之后仍放行', s.ctx.__ok() === true);
    ok('探测成功 ⇒ 不告警、不重渲染', s.warnings.length === 0 && s.rerenders.length === 0);
  }

  /* ② 探测失败 ⇒ 退回原文 + 只告警一次 + 重渲染一次（把错的画替换掉） */
  {
    const s = sandbox({ load: 'failed' });
    await tick();
    ok('探测失败 ⇒ 状态 failed', s.ctx.__state() === 'failed');
    ok('探测失败 ⇒ katexOK() 为假（退回原文，而不是画出一个假的 =）', s.ctx.__ok() === false);
    ok('探测失败 ⇒ 有 console.warn', s.warnings.length === 1 && /字体/.test(s.warnings[0]));
    ok('探测失败 ⇒ 有 toast 让用户强制刷新', s.toasts.length === 1 && s.toasts[0][1] === 'no');
    ok('探测失败 ⇒ 触发一次重渲染（让原文顶掉可能画错的公式）', s.rerenders.length === 1);
    s.ctx.__ok(); s.ctx.__ok();
    ok('反复渲染也只告警一次（不刷屏）', s.warnings.length === 1 && s.toasts.length === 1);
    ok('反复渲染不再重渲染（状态已定）', s.rerenders.length === 1);
  }

  /* ③ fonts.load 直接抛异常（环境怪）⇒ 乐观放行、不许把页面搞崩。
     口径：只有"确认字体没拿到"才降级；抛错是含糊状态，按可用处理。 */
  {
    const s = sandbox({ load: 'throws' });
    await tick();
    ok('fonts.load 抛错 ⇒ 不炸，按可用处理', s.ctx.__state() === 'ok' && s.ctx.__ok() === true);
    ok('fonts.load 抛错 ⇒ 不告警', s.warnings.length === 0);
  }

  /* ④ 没有 Font Loading API（老浏览器 / jsdom）⇒ 保持原行为 */
  {
    const s = sandbox({ load: 'missing' });
    await tick();
    ok('无 Font Loading API ⇒ 状态 ok', s.ctx.__state() === 'ok');
    ok('无 Font Loading API ⇒ 放行且不告警', s.ctx.__ok() === true && s.warnings.length === 0);
  }

  /* ⑤ KaTeX 本身没加载 ⇒ 一律假（原有行为不能丢） */
  {
    const s = sandbox({ load: 'ok', hasKatex: false });
    await tick();
    ok('window.katex 缺失 ⇒ katexOK() 为假', s.ctx.__ok() === false);
  }

  console.log('');
  if (fail === 0) console.log('✅ KaTeX 字体闸：' + pass + ' 项');
  else console.log('❌ 有失败：' + pass + ' 项，失败 ' + fail);
  process.exit(fail === 0 ? 0 : 1);
})();
