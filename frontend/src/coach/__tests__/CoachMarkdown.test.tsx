// @vitest-environment jsdom
/**
 * Markdown + KaTeX 渲染。
 *
 * ## 三组断言，各自守一类真实故障
 *
 * 1. **定界符归一化**（纯函数）：模型写 `\(x^2\)` / `\[...\]`，`remark-math`
 *    只认 `$`/`$$`。不归一 ⇒ 满屏裸 LaTeX。归一化又**绝不能**碰代码块里的
 *    反斜杠（`\[` 在代码里是字面量）、也不能碰 `\\[2mm]`（LaTeX 换行，前导
 *    `\` 被转义），更不能把**没闭合**的 `\[` 塞进假 `$$`（会把后面整段正文
 *    都变成公式）。
 * 2. **流式边界**：未闭合的块级公式必须整段留给尾巴 —— 否则多行矩阵在流式
 *    中间被 `\n\n` 劈成两半，排出一堆红色报错。
 * 3. **安全**：`[点我](javascript:alert(1))` 不许生成可执行 `href`；
 *    原始 HTML（`<img onerror>`）不许变成真元素。
 */

import { afterEach, describe, expect, it } from 'vitest';
import { createRoot, type Root } from 'react-dom/client';
import { act } from 'react';
import {
  CoachMarkdown as Markdown,
  SettledCoachMarkdown as SettledMarkdown,
  normalizeMathDelimiters,
  splitStableMarkdown,
} from '../../components/coach/CoachMarkdown';

let root: Root | null = null;
let host: HTMLDivElement | null = null;

afterEach(() => {
  if (root) {
    act(() => root!.unmount());
    root = null;
  }
  if (host) {
    host.remove();
    host = null;
  }
  document.body.innerHTML = '';
});

function mount(node: React.ReactNode): HTMLDivElement {
  host = document.createElement('div');
  document.body.appendChild(host);
  root = createRoot(host);
  act(() => {
    root!.render(node);
  });
  return host;
}

// ============================================================
// 1. 定界符归一化
// ============================================================

describe('normalizeMathDelimiters', () => {
  it('行内 \\(...\\) → $...$；块级 \\[...\\] → $$...$$', () => {
    expect(normalizeMathDelimiters('行内 \\(x^2\\) 结束')).toBe('行内 $x^2$ 结束');
    // ⚠️ 块级 `\[...\]` 必须归一成**独立成块**的 `$$`（前后空行 + 独占行）：
    //    给 `$$a+b=c$$` 的话 remark-math@6 只当行内公式排（无 .katex-display）。
    expect(normalizeMathDelimiters('前文\n\\[a+b=c\\]\n后文')).toBe(
      '前文\n\n$$\na+b=c\n$$\n\n后文',
    );
  });

  it('已有 $...$ / $$...$$ 的不动（幂等）', () => {
    const src = '已知 $a=1$，且\n$$\\int_0^1 x dx = \\frac12$$\n';
    expect(normalizeMathDelimiters(src)).toBe(src);
  });

  it('★ 围栏代码块里的 \\[ 不转换（那是文本，不是数学）', () => {
    const src = '```latex\n\\[x^2\\]\n\\(y\\)\n```\n';
    expect(normalizeMathDelimiters(src)).toBe(src);
  });

  it('★ 行内代码里的 \\[ 不转换', () => {
    expect(normalizeMathDelimiters('写法是 `\\[x\\]` 这样')).toBe('写法是 `\\[x\\]` 这样');
  });

  it('★ 转义过的 \\\\[ 不转换（那是 LaTeX 换行，不是公式起点）', () => {
    const src = '$$\\begin{matrix}1\\\\[2mm]2\\end{matrix}$$';
    expect(normalizeMathDelimiters(src)).toBe(src);
  });

  it('★ 没闭合的 \\[ 原样保留（不许塞一个假 $$ 让后文变公式）', () => {
    const src = '正在写：\\[a+b';
    expect(normalizeMathDelimiters(src)).toBe(src);
  });

  it('一个代码块之后还能正常转换（围栏状态要复位）', () => {
    const src = '```\ncode\n```\n之后 \\(z\\)';
    expect(normalizeMathDelimiters(src)).toBe('```\ncode\n```\n之后 $z$');
  });
});

// ============================================================
// 2. 流式安全边界
// ============================================================

describe('splitStableMarkdown', () => {
  it('普通文本：切在最后一个空行', () => {
    const { stable, tail } = splitStableMarkdown('第一段\n\n第二段还在写');
    expect(stable).toBe('第一段\n\n');
    expect(tail).toBe('第二段还在写');
  });

  it('★ 未闭合的围栏代码块：整块留尾巴', () => {
    const { stable, tail } = splitStableMarkdown('前言\n\n```js\nlet a = 1;\n\nlet b = 2;');
    // 切点就在围栏行之前（`\n` 归尾巴那侧）—— 关键是**围栏之后的内容一个字都不进 stable**
    expect(stable.trim()).toBe('前言');
    expect(tail).toContain('```js');
    expect(tail).toContain('let b = 2;');
  });

  it('★ 未闭合的块级公式（独立 $$ 行奇数个）：整块留尾巴', () => {
    const text = '收敛半径：\n\n$$\n\\begin{matrix} a & b \\\\\n\n c & d \\end{matrix}\n$$';
    const { tail } = splitStableMarkdown(text);
    // 最后一个独立 `$$` 是闭合行，说明它其实闭合了 → 这里应走"最后一个空行"
    // 下面另有一条真正的未闭合用例
    expect(tail.length).toBeGreaterThan(0);

    const unclosed = '先看定义\n\n$$\n\\begin{matrix} a & b \\\\\n\n c & d';
    const r = splitStableMarkdown(unclosed);
    expect(r.stable).toBe('先看定义\n\n');
    expect(r.tail).toContain('$$');
    expect(r.tail).toContain('\\begin{matrix}');
  });

  it('★ 未闭合的 \\[ ：整段留尾巴', () => {
    const r = splitStableMarkdown('前一段\n\n\\[ a+b\n\n继续写');
    expect(r.stable).toBe('前一段\n\n');
    expect(r.tail.startsWith('\\[ a+b')).toBe(true);
  });

  it('已闭合的 $$ 块不影响切分（闭合成对就不该被当成未闭合）', () => {
    const text = '前段\n\n$$\nx=1\n$$\n\n后段在写';
    const { stable, tail } = splitStableMarkdown(text);
    expect(stable).toBe('前段\n\n$$\nx=1\n$$\n\n');
    expect(tail).toBe('后段在写');
  });
});

// ============================================================
// 3. 渲染：公式、代码、链接与 XSS
// ============================================================

describe('Markdown 渲染', () => {
  it('★ $...$ 真的被 KaTeX 排出来（有 .katex 节点）', () => {
    const c = mount(<Markdown text={'设 $x^2+1=0$，求根。'} streaming={false} />);
    expect(c.querySelector('.katex')).not.toBeNull();
    // KaTeX 渲染后原始 `$x^2+1=0$` 源码不该再原样出现在文本里
    expect(c.textContent).not.toContain('$x^2+1=0$');
  });

  it('★ \\(...\\) 也能排（先归一化再排版）', () => {
    const c = mount(<Markdown text={'设 \\(\\frac{1}{2}\\) 为常数。'} streaming={false} />);
    expect(c.querySelector('.katex')).not.toBeNull();
  });

  it('★ 块级 $$...$$ 渲染成 .katex-display', () => {
    const c = mount(<Markdown text={'$$\n\\int_0^1 x dx = \\frac12\n$$'} streaming={false} />);
    expect(c.querySelector('.katex-display')).not.toBeNull();
  });

  it('流式：stable 前缀已排版，尾巴按纯文本（零闪烁）', () => {
    const c = mount(<Markdown text={'第一段 $a=1$\n\n第二段还在写'} streaming />);
    expect(c.querySelector('.katex')).not.toBeNull();
    const tail = c.querySelector('p[style*="pre-wrap"]');
    expect(tail?.textContent).toBe('第二段还在写');
  });

  it('落库（SettledMarkdown）与流式走同一套渲染器：都出 .katex', () => {
    const c = mount(<SettledMarkdown text={'设 $x^2$ 为平方。'} />);
    expect(c.querySelector('.katex')).not.toBeNull();
  });

  it('表格（remark-gfm）仍然能排', () => {
    const md = '| a | b |\n|---|---|\n| 1 | 2 |';
    const c = mount(<Markdown text={md} streaming={false} />);
    expect(c.querySelector('table')).not.toBeNull();
    expect(c.querySelectorAll('td').length).toBe(2);
  });

  it('公式写错不炸掉整条消息（throwOnError=false）', () => {
    const c = mount(<Markdown text={'$\\frac{1}{$ 后面还有正文'} streaming={false} />);
    // 不抛异常就够；正文仍在
    expect(c.textContent).toContain('后面还有正文');
  });

  it('外链带 target=_blank 与 rel=noreferrer noopener', () => {
    const c = mount(<Markdown text={'[文档](https://example.com/a)'} streaming={false} />);
    const a = c.querySelector('a');
    expect(a?.getAttribute('href')).toBe('https://example.com/a');
    expect(a?.getAttribute('target')).toBe('_blank');
    expect(a?.getAttribute('rel')).toContain('noreferrer');
    expect(a?.getAttribute('rel')).toContain('noopener');
  });

  it('★ XSS：javascript: 链接不生成可执行 href', () => {
    const c = mount(<Markdown text={'[点我](javascript:alert(1))'} streaming={false} />);
    const a = c.querySelector('a');
    // react-markdown 的 urlTransform 会把它变成空/去掉协议；关键是**没有**
    // 可执行的 javascript: href
    expect(a?.getAttribute('href') ?? '').not.toContain('javascript:');
  });

  it('★ XSS：原始 HTML 不变成真元素（没有 onerror 属性）', () => {
    const c = mount(<Markdown text={'<img src=x onerror="window.__pwned=1">'} streaming={false} />);
    expect(c.querySelector('img')).toBeNull();
  });
});

// ============================================================
// 4. 0.3 两处实证 BUG 的回归（流式劈断 + 块级公式降级成行内）
// ============================================================

describe('0.3 流式与块级公式的真 BUG', () => {
  it('★ `\\begin{cases}` 里的 `\\\\[2mm]` 不是未闭合 `\\[`（不许把已闭合的 $$ 劈断）', () => {
    const text =
      '前段\n\n$$\n\\begin{cases}\nx=1 \\\\[2mm]\ny=2\n\\end{cases}\n$$\n\n后段已写完\n\n尾巴';
    const { stable, tail } = splitStableMarkdown(text);

    // 已闭合的 $$ 块必须整段留在 stable 里
    expect(stable).toContain('$$');
    expect(stable).toContain('\\begin{cases}');
    expect(stable).toContain('\\end{cases}');
    expect(stable).toContain('后段已写完');
    // 剖面检查：切点绝不能落在 `\\[2mm]` 处
    expect(stable.indexOf('\\\\[2mm]')).toBeGreaterThan(-1);
    expect(tail).toBe('尾巴');
  });

  it('★ 已闭合围栏代码块里的 `\\[` 不参与判定', () => {
    const text = '前言\n\n```latex\n\\[x^2\\]\n```\n\n后文\n\n还在写';
    const { stable, tail } = splitStableMarkdown(text);
    expect(stable).toContain('\\[x^2\\]');
    expect(stable).toContain('后文');
    expect(tail).toBe('还在写');
  });

  it('★ 真正未闭合的 `\\[` 仍然整段留尾巴（修正不能把这条丢了）', () => {
    const { stable, tail } = splitStableMarkdown('前一段\n\n\\[ a+b\n\n继续写');
    expect(stable).toBe('前一段\n\n');
    expect(tail.startsWith('\\[ a+b')).toBe(true);
  });

  it('★ `\\[a+b=c\\]` 渲染成块级公式（有 .katex-display，不是行内降级）', () => {
    const c = mount(<Markdown text={'前文\n\\[a+b=c\\]\n后文'} streaming={false} />);
    expect(c.querySelector('.katex-display')).not.toBeNull();
  });

  it('流式时中途出现的未闭合 $$ 依然整块留尾巴（行为不回退）', () => {
    const { tail } = splitStableMarkdown('前段\n\n$$\n\\begin{matrix} a & b \\\\\n\n c & d');
    expect(tail).toContain('$$');
  });
});
