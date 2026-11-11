#!/usr/bin/env node
/* KaTeX 字体栈不许被自家 CSS 压掉（ADR-033 的**真因**回归）。
 *
 * 事故现象：屏幕上「f(x) ≠ 0」显示成「f(x) = 0」。
 * 真因不是数据、不是字体没下载，而是 `assets/style.css` 里这一行：
 *
 *     .math, .q-stem, .rc-q, .pk-front, .kh-title, .katex { font-family: var(--serif); }
 *
 * KaTeX 的字体栈写在它自己的 `.katex{font:...KaTeX_Main...}`，两边都是**单类选择器**，
 * 而 style.css 在 katex.min.css **之后**加载 ⇒ 这里赢。于是所有 KaTeX 私有区字形
 * 全部换成 Georgia/宋体去渲染 —— 那些码位在那两个字体里没有字形，浏览器就**什么都不画**：
 *   · 「≠」= U+E020 斜线（私有区）叠在「=」上 ⇒ 只剩「=」
 *   · \left( 的可变括号、根号/大型运算符的拼接件同理
 * 也就是说：这一行会让页面上**静默少画笔画**，把数学改掉。测试守的就是它。
 */
'use strict';
const fs = require('fs');
const path = require('path');

const WEB = path.join(__dirname, '..');
let pass = 0, fail = 0;
function ok(label, cond, extra) {
  if (cond) { pass++; console.log('  ✓ ' + label + (extra ? '  ' + extra : '')); }
  else { fail++; console.log('  ✗ ' + label + (extra ? '  ' + extra : '')); }
}

/** 抽出 CSS 里的所有规则块（跳过注释），返回 [{selectors, body, line}]。 */
function rules(css) {
  const noComment = css.replace(/\/\*[\s\S]*?\*\//g, (m) => m.replace(/[^\n]/g, ' '));
  const out = [];
  const re = /([^{}]+)\{([^{}]*)\}/g;
  let m;
  while ((m = re.exec(noComment))) {
    const line = noComment.slice(0, m.index).split('\n').length;
    out.push({ selectors: m[1].trim(), body: m[2], line });
  }
  return out;
}

console.log('\nKaTeX 字体栈：自家 CSS 不许压掉 .katex（ADR-033）');

/* ① style.css 里任何设置 font-family 的规则，都不许点名 .katex */
{
  const css = fs.readFileSync(path.join(WEB, 'assets', 'style.css'), 'utf8');
  const bad = rules(css).filter((r) => /font(-family)?\s*:/.test(r.body))
    .filter((r) => /(^|[\s,>+~])\.katex([\s,{.:>+~]|$)/.test(r.selectors));
  ok('assets/style.css 没有任何规则给 .katex 设 font-family',
    bad.length === 0, bad.length ? '（行 ' + bad.map((b) => b.line).join(', ') + '）' : '');
}

/* ② 移动端 CSS 也一样（别处补一刀同样会复发） */
{
  const f = path.join(WEB, 'assets', 'mobile.css');
  if (fs.existsSync(f)) {
    const bad = rules(fs.readFileSync(f, 'utf8')).filter((r) => /font(-family)?\s*:/.test(r.body))
      .filter((r) => /(^|[\s,>+~])\.katex([\s,{.:>+~]|$)/.test(r.selectors));
    ok('assets/mobile.css 同样没有', bad.length === 0);
  } else { ok('assets/mobile.css 不存在（跳过）', true); }
}

/* ③ 引入顺序：katex.min.css 必须在自家 CSS 之前，否则同类选择器由后者赢 */
{
  const html = fs.readFileSync(path.join(WEB, 'index.html'), 'utf8');
  const iKatex = html.indexOf('katex.min.css');
  const iStyle = html.indexOf('assets/style.css');
  ok('index.html 里 katex.min.css 先于 style.css 引入',
    iKatex >= 0 && iStyle >= 0 && iKatex < iStyle, iKatex < 0 ? '（没找到 katex.min.css）' : '');
}

/* ④ 反面自证：检测器真的能抓到那一行（防止测试本身写空） */
{
  const probe = '.math, .katex { font-family: var(--serif); }';
  const hit = rules(probe).filter((r) => /font(-family)?\s*:/.test(r.body))
    .filter((r) => /(^|[\s,>+~])\.katex([\s,{.:>+~]|$)/.test(r.selectors));
  ok('检测器对"事故原样"确实会红（自证不是空测试）', hit.length === 1);
}

console.log('');
if (fail === 0) console.log('✅ KaTeX 字体栈：' + pass + ' 项');
else console.log('❌ 有失败：' + pass + ' 项，失败 ' + fail);
process.exit(fail === 0 ? 0 : 1);
