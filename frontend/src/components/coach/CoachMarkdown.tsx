/**
 * CoachMarkdown —— 教练消息的 Markdown + KaTeX 渲染器（**单渲染器**）。
 *
 * 这个文件是 `Agent project/v2/web/src/components/Markdown.tsx` 的**移植**：
 * 两个纯函数（`normalizeMathDelimiters` / `splitStableMarkdown`）与"流式/落库
 * 共用同一个 `<MarkdownBody>`"这条铁律一个字没改 —— 它们是 Phase C 里用真机
 * 事故换来的（满屏裸 LaTeX、矩阵被 `\n\n` 劈断、`\\[2mm]` 被误判成未闭合）。
 *
 * ## 与研数控制台的对接点（只有三处）
 *
 * ① 样式：class 从 `.markdown` 换成 `.coach-markdown`（`styles/index.css` 里定义）。
 *    **严禁**在这里给 `.katex` / `.katex *` 设 `font-family` —— ADR-033 铁律：
 *    那样会压掉 KaTeX 自己的字体栈，`≠` 会静默退化成 `=`（本仓踩过这个坑）。
 * ② 公式溢出只给 `.katex-display { overflow-x: auto; overflow-y: hidden }`。
 * ③ 不引第二份 `katex/dist/katex.min.css`：`main.tsx` 已经在最顶部引了（顺序也是纪律）。
 *
 * ⚠️ **严禁**把研数的 `autoLatex()` 跑在这里：那是给**无定界符**的题库语料做的
 *    猜边界（`|A|` 是绝对值还是行列式？）。跑在日常对话上会误伤代码、正文、
 *    价格、表格里的竖线。对话侧的边界只能来自模型自己写出的定界符。
 */

import { memo, useMemo } from 'react';
import ReactMarkdown, { type Components } from 'react-markdown';
import rehypeKatex from 'rehype-katex';
import remarkGfm from 'remark-gfm';
import remarkMath from 'remark-math';

// ============================================================
// 纯函数：定界符归一化
// ============================================================

/**
 * 把 LLM 常用的 `\(...\)` / `\[...\]` 归一成 `$...$` / `$$...$$`。
 *
 * 为什么需要：DeepSeek / OpenAI 等模型高频输出 `\(...\)`（行内）与 `\[...\]`
 * （块级），而 `remark-math` 默认**只认** `$` 定界符 —— 不归一就是满屏源码。
 *
 * 三件必须做对的事：
 *   ① **代码里的不算**：围栏代码块（```）与行内代码（`...`）内的 `\[` 是字面量；
 *   ② **转义的不算**：LaTeX 的换行 `\\[2mm]` 里第一个 `\` 被第二个转义，
 *      这里数前导反斜杠奇偶，奇数的 `\[` 不转换（否则 `\\[2mm]` 会变成 `\$[2mm]`）；
 *   ③ **没闭合的不转**：找不到配对 `\]` / `\)` 时原样保留（半截公式不该被
 *      塞进一个假 `$$`，那会让后面整段正文都变成公式）。
 */
/**
 * 找 `closer`（`\\)` / `\\]`）在 `from` 之后第一个**未被转义**的出现位置。
 *
 * 判据是"它前面的连续反斜杠是偶数个"：`\\]` 里那个 `]` 前面有一个 `\`，
 * 说明它被转义了，不算闭合（与 `\\[2mm]` 的判据同源）。找不到返回 `-1`。
 */
function findUnescapedClose(text: string, closer: string, from: number): number {
  let idx = text.indexOf(closer, from);
  while (idx >= 0) {
    let before = 0;
    for (let k = idx - 1; k >= 0 && text[k] === '\\'; k -= 1) before += 1;
    if (before % 2 === 0) return idx;
    idx = text.indexOf(closer, idx + closer.length);
  }
  return -1;
}

export function normalizeMathDelimiters(text: string): string {
  let out = '';
  let i = 0;
  let atLineStart = true;
  let inFence = false;

  while (i < text.length) {
    const ch = text[i] as string;

    if (atLineStart) {
      const fence = /^[ \t]*```/.exec(text.slice(i));
      if (fence !== null) {
        inFence = !inFence;
        out += fence[0];
        i += fence[0].length;
        atLineStart = false;
        continue;
      }
      atLineStart = false;
    }

    if (inFence) {
      out += ch;
      i += 1;
      if (ch === '\n') atLineStart = true;
      continue;
    }

    if (ch === '`') {
      // 行内代码：找到同长度的闭合反引号串，整段原样拷贝
      let run = 1;
      while (text[i + run] === '`') run += 1;
      const ticks = '`'.repeat(run);
      const close = text.indexOf(ticks, i + run);
      if (close < 0) {
        out += text.slice(i);
        i = text.length;
        continue;
      }
      out += text.slice(i, close + run);
      i = close + run;
      continue;
    }

    if (ch === '\\') {
      let before = 0;
      for (let k = i - 1; k >= 0 && text[k] === '\\'; k -= 1) before += 1;
      const next = text[i + 1];
      // 前导反斜杠偶数个 ⇒ 这个 `\` 是命令起点（奇数个 = 它被转义了）
      if (before % 2 === 0 && (next === '[' || next === '(')) {
        const closer = next === '[' ? '\\]' : '\\)';
        const close = findUnescapedClose(text, closer, i + 2);
        if (close >= 0) {
          const inner = text.slice(i + 2, close);
          if (next === '(') {
            out += `$${inner}$`;
          } else {
            // ⚠️ 块级 `\[...\]` 必须输出**独立成块**的 `$$`（前后空行 + 内部
            //    独占行）：实测 `remark-math@6` 对 `$$x$$`（不独占行）只排成
            //    行内公式 —— 没有 `.katex-display`，不居中也没有横向滚动。
            //    这里把两侧已有的换行算进来，产出恰好一个空行（不留三连空行）。
            const lead = out === '' ? '' : out.endsWith('\n\n') ? '' : out.endsWith('\n') ? '\n' : '\n\n';
            out += `${lead}$$\n${inner.trim()}\n$$\n\n`;
            i = close + 2;
            if (text[i] === '\n') i += 1; // 紧跟的一个换行已经被上面那段吃掉了
            continue;
          }
          i = close + 2;
          continue;
        }
      }
    }

    out += ch;
    i += 1;
    if (ch === '\n') atLineStart = true;
  }

  return out;
}

// ============================================================
// 纯函数：流式的安全边界
// ============================================================

/**
 * 找出可以安全整体解析的前缀长度。
 *
 * 规则：**只有以完整空行结尾，才认为前面是稳定块。**
 * 但有三件事会让"最后一个空行"落在结构内部，必须先把边界挪到结构开始处：
 *
 *   ① 未闭合的围栏代码块（奇数个 ```` ``` ````）——
 *      后面那些行还在代码块里，切了会把代码当正文解析；
 *   ② 未闭合的块级公式（**独立行**的 `$$` 出现奇数个）——
 *      多行矩阵/分段函数中间常有空行，切了就是半个 `\begin{matrix}`；
 *   ③ 未闭合的 `\[`（开比闭多）—— 同上，`\[ ... \]` 也可能跨空行。
 *
 * ⚠️ 实现必须是**单趟状态机**（跳过围栏 / 行内反引号 / 被转义的 `\\[`），
 * 不能像上一版那样用裸正则 `/\\\[/g` 数 `\[` 的个数：`\begin{cases}` 里的
 * LaTeX 换行 `\\[2mm]` 恰好含 `\[`，被误当成未闭合块级公式的起点 ⇒
 * **把已经闭合的 `$$` 块从中间劈断**，后面整段回答卡死在纯文本尾巴里。
 *
 * 不切 `**`、`*`、`|` 这些行内标记：它们在同一行内闭合，行内闪烁远不如
 * "整块消失又出现"刺眼，而且拆行内标记的实现复杂度不成比例。
 */
export function splitStableMarkdown(text: string): { stable: string; tail: string } {
  const n = text.length;
  let i = 0;
  let atLineStart = true;
  let inFence = false;
  let fenceStart = -1;
  let blockMathStart = -1;
  let openBracketStart = -1;

  while (i < n) {
    const ch = text[i] as string;

    if (atLineStart) {
      const fence = /^[ \t]*```/.exec(text.slice(i));
      if (fence !== null) {
        if (inFence) {
          inFence = false;
          fenceStart = -1;
        } else {
          inFence = true;
          fenceStart = i;
        }
        i += fence[0].length;
        atLineStart = false;
        continue;
      }
      if (!inFence) {
        // 独立行的 `$$`（整行只有 `$$` 和空白）—— 块级公式的开/闭
        const dollars = /^[ \t]*\$\$[ \t]*(?:\n|$)/.exec(text.slice(i));
        if (dollars !== null) {
          blockMathStart = blockMathStart < 0 ? i : -1;
          i += dollars[0].length;
          atLineStart = true;
          continue;
        }
      }
      atLineStart = false;
    }

    if (inFence || blockMathStart >= 0) {
      // 围栏代码块 / 块级公式内部：内容一个字都不判断（`\\[2mm]`、`\[`
      // 在这里都是字面量），只看换行以便下一行重新识别独立 `$$` 与围栏。
      if (ch === '\n') atLineStart = true;
      i += 1;
      continue;
    }

    if (ch === '`') {
      let run = 1;
      while (text[i + run] === '`') run += 1;
      const ticks = '`'.repeat(run);
      const close = text.indexOf(ticks, i + run);
      if (close < 0) {
        // 行内代码没闭合：后面的内容不值得再判断，按"最后一个空行"处理
        i = n;
        break;
      }
      i = close + run;
      continue;
    }

    if (ch === '\\') {
      let before = 0;
      for (let k = i - 1; k >= 0 && text[k] === '\\'; k -= 1) before += 1;
      if (before % 2 === 0 && text[i + 1] === '[') {
        const close = findUnescapedClose(text, '\\]', i + 2);
        if (close < 0) {
          openBracketStart = i;
          break;
        }
        i = close + 2;
        continue;
      }
    }

    if (ch === '\n') atLineStart = true;
    i += 1;
  }

  // 未闭合的结构：整块留给尾巴（切点在结构**开始处**）
  const unclosed = inFence
    ? fenceStart
    : blockMathStart >= 0
      ? blockMathStart
      : openBracketStart;
  if (unclosed >= 0) {
    return { stable: text.slice(0, unclosed), tail: text.slice(unclosed) };
  }

  const idx = text.lastIndexOf('\n\n');
  if (idx <= 0) return { stable: '', tail: text };
  return { stable: text.slice(0, idx + 2), tail: text.slice(idx + 2) };
}

// ============================================================
// 渲染
// ============================================================

/**
 * 共用的渲染组件（流式 stable 段与落库全文都走它）。
 *
 * ⚠️ **插件数组必须是模块级常量**：写成内联字面量的话每次渲染都是新引用，
 *    `ReactMarkdown` 会把插件链整条重建 —— 流式每 token 一次，白付。
 */
const REMARK_PLUGINS = [remarkGfm, remarkMath];
const REHYPE_PLUGINS = [
  [rehypeKatex, { throwOnError: false, strict: false, output: 'htmlAndMathml' }],
] as const;

/**
 * `throwOnError: false` —— 模型写错公式时**不许炸掉整条消息**。
 * 渲染成红色错误节点即可（KaTeX 自带），用户仍能看到前后的正文。
 *
 * `output: 'htmlAndMathml'` —— 同时给 HTML（视觉）与 MathML（可访问性/复制）。
 */
function MarkdownBody({ text }: { text: string }): React.JSX.Element {
  return (
    <ReactMarkdown
      remarkPlugins={REMARK_PLUGINS as never}
      rehypePlugins={REHYPE_PLUGINS as never}
      components={MARKDOWN_COMPONENTS}
    >
      {normalizeMathDelimiters(text)}
    </ReactMarkdown>
  );
}

/**
 * 覆盖的组件。
 *
 * ⚠️ `a` 必须显式加 `target="_blank" rel="noreferrer noopener"` ——
 *    `react-markdown` 默认给 `target`/`rel`（v9+ 给了 rel），但这条
 *    不能靠"默认值还在"（它改过一次）。协议白名单是 react-markdown
 *    内置的 `urlTransform` 做的（拒 `javascript:` / `data:` / `vbscript:`），
 *    由 `Markdown.test.tsx` 的 XSS 用例守着。
 */
const MARKDOWN_COMPONENTS: Components = {
  a: ({ node: _node, ...props }) => (
    <a {...props} href={props.href as string | undefined} target="_blank" rel="noreferrer noopener" />
  ),
};

export interface CoachMarkdownProps {
  text: string;
  /** 是否正在流式。流式只解析稳定前缀。 */
  streaming?: boolean;
}

export function CoachMarkdown({ text, streaming = false }: CoachMarkdownProps): React.JSX.Element {
  const { stable, tail } = useMemo(
    () => (streaming ? splitStableMarkdown(text) : { stable: text, tail: '' }),
    [text, streaming],
  );

  return (
    <div className="coach-markdown">
      {stable !== '' && <MarkdownBody text={stable} />}
      {/* ⚠️ 尾巴按纯文本渲染，保留换行 —— 不参与 markdown 解析，
          所以未闭合的 `**` 不会变成"闪现的粗体"，
          未闭合的 `$$` 也不会让公式排版闪一下 */}
      {tail !== '' && <p style={{ whiteSpace: 'pre-wrap' }}>{tail}</p>}
    </div>
  );
}

function SettledMarkdownImpl({ text }: { text: string }): React.JSX.Element {
  return (
    <div className="coach-markdown">
      <MarkdownBody text={text} />
    </div>
  );
}

/**
 * 落库后的完整渲染。
 *
 * ⚠️ **必须和流式走同一套渲染器**（这里是 `<MarkdownBody>` = ReactMarkdown
 *    + remark-gfm + remark-math + rehype-katex）。
 *
 *    我上一版是"落库用 react-markdown、流式用 marked"—— 两套引擎必然漂移，
 *    而且已经漂了：行内代码的灰底只在流式有、URL 协议过滤只在落库有。
 *    统一回一套之后 `marked` 已卸载（少一个依赖）。
 */
export const SettledCoachMarkdown = memo(SettledMarkdownImpl);
