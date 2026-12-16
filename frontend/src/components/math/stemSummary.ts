/**
 * stemSummary.ts —— 题面**安全排版摘要**的纯函数核（ADR-038 / Stage 4.5 重写）。
 *
 * **它解决什么问题**：`previewText()` 的契约是"绝不切出半个命令"，所以它只能**保留公式源码**
 * —— 题单/题库/错题本三处列表因此显示成 `\begin{vmatrix} 9 & -6 \\ …`，一行字里一半是给
 * KaTeX 看的源码。而直接把整段题面丢给 KaTeX 又不行：`\left` 那种未闭合的源码会渲染出乱码。
 *
 * ── 三层（每层都是纯函数，分开是为了可测）──────────────────────────────
 *   ① **栈式结构扫描**：一次线性扫描认出 `\begin{env}…\end{env}`（**支持嵌套**）、`$$…$$`
 *      与行内 `$…$`，直接产出结构化段：`placeholder`（占位）/ `raw`（还需切分的正文）/
 *      `math`（已经是公式）。**块级结构先于一切文本切分被摘走**。
 *   ② **只对 raw 段**跑 `autoLatex()` + `parseRichText()`（裸 LaTeX、`**加粗**`、列表都归它管）。
 *   ③ **预算裁剪**：按"等效显示长度"累加；普通文本可在字符边界裁并补 `…`；
 *      **公式段绝不从中间劈开** —— 太长（> `LONG_FORMULA_CHARS`）就整段换成 `[公式]`，
 *      放不下当前剩余预算就**提前收尾**（宁可少显示一段，也不显示半个公式）。
 *
 * ⚠️ **为什么把旧的"哨兵字符"方案整个删掉（Stage 4.5 P0-3）**：旧实现先把块级结构换成
 * `\u0001占位\u0001`、再交给 `parseRichText`、最后**把文本按哨兵字符二次切开**。这条链有三个
 * 结构性毛病：
 *   1. **哨兵会漏**：`\begin{pmatrix} 1 & 2 \\ 3 & 4 \end{pmatrix}^T` 这类"环境后面还粘着东西"
 *      的写法，只要有一个分支（比如 `parseRichText` 的 `$$` 分支）没走哨兵拆分，
 *      `\u0001` 就会**原样出现在界面上**；
 *   2. **嵌套必错**：`ENV_RE` 是非贪婪的"取第一个 `\end`"，`\begin{cases}\begin{pmatrix}…`
 *      会在内层 `\end{pmatrix}` 处收尾，外层 `cases` 的剩余部分变成裸 LaTeX；
 *   3. **先替换后切分**必然出现"占位符落在 `$…$` 内部"的情况，于是要靠哨兵把数学段再劈开
 *      —— 二次解析是这类 bug 的温床。
 * 现在**先扫描出结构、再只对正文做文本切分**，`\u0001` 这个字符彻底不存在于代码里。
 *
 * ⚠️ **本模块不产出 HTML**：它只回结构化段。唯一允许注入 HTML 的地方仍是 `MathText.tsx`
 * 里那次 KaTeX `renderToString()`（`trust:false`），`StemPreview` 只消费它的输出。
 */

import { parseRichText } from './autoLatex'

/** 摘要里的一段：正文 / 固定占位 / **行内**公式（`tex` 是 KaTeX 源码）。 */
export type StemSegment =
  | { type: 'text'; value: string }
  /** `math` 一律按**行内**渲染（列表里一个 `\sum` 撑开三倍行高会毁掉卡片节奏）。 */
  | { type: 'math'; tex: string }
  /**
   * 结构占位（行列式 / 矩阵 / 分段式 / 公式块 / 超长公式）。
   *
   * `label` 是**视觉文本**（如 `2×2 行列式`，不带方括号 —— 方括号在胶囊里很吵）；
   * `aria` 是**无障碍文本**（如 `[行列式]`），同时充当纯文本降级形态（`segmentsToPlain`）。
   */
  | { type: 'placeholder'; label: string; aria: string }

/**
 * 扫描器的中间产物（`scanStructure()` 的返回值）。
 *
 * 只多出一个 `math`：行内 `$…$` 内部如果**嵌着**环境块（`$A=\begin{pmatrix}…\end{pmatrix}$`），
 * 它必须被劈成"公式 `A=`" + "占位 矩阵" 两段。这半截已经**是**公式，再喂回 `autoLatex()`
 * 只会被二次包裹成 `$A=$` —— 所以它有自己的类型，不混进 `raw`。
 */
export type ScannedPart =
  | { kind: 'placeholder'; label: string; aria: string }
  | { kind: 'raw'; text: string }
  | { kind: 'math'; tex: string }

/** 默认显示预算（"约 80 字符等效长度"，ADR-038）。 */
export const DEFAULT_MAX_CHARS = 80

/** 单条行内公式的源码上限：超过就整段换成 `[公式]`（绝不是截断它）。 */
export const LONG_FORMULA_CHARS = 60

/** 超长行内公式的替身（`aria` 形态；视觉上是 `公式` 胶囊）。 */
export const INLINE_FORMULA_TOKEN = '[公式]'

/** 超长行内公式的视觉文本。 */
export const INLINE_FORMULA_LABEL = '公式'

/** 环境名 → 占位规格（`dims` = 要不要用 `\\` / `&` 数出行列数）。 */
export interface EnvSpec {
  /** 视觉名词（`2×2 行列式` 里的「行列式」）。 */
  noun: string
  /** 无障碍 / 纯文本形态。 */
  aria: string
  /** 是否计数展示维数（分段式的 `&` 是**对齐符**，数出来会骗人 ⇒ false）。 */
  dims: boolean
}

/** 块级环境的规格表（键 = `\begin{…}` 里的环境名）。 */
export const ENVIRONMENTS: Readonly<Record<string, EnvSpec>> = {
  vmatrix: { noun: '行列式', aria: '[行列式]', dims: true },
  Vmatrix: { noun: '行列式', aria: '[行列式]', dims: true },
  pmatrix: { noun: '矩阵', aria: '[矩阵]', dims: true },
  bmatrix: { noun: '矩阵', aria: '[矩阵]', dims: true },
  Bmatrix: { noun: '矩阵', aria: '[矩阵]', dims: true },
  matrix: { noun: '矩阵', aria: '[矩阵]', dims: true },
  smallmatrix: { noun: '矩阵', aria: '[矩阵]', dims: true },
  cases: { noun: '分段式', aria: '[分段式]', dims: false },
}

/** 环境名不认识时的兜底规格。 */
export const ENV_FALLBACK: EnvSpec = { noun: '公式块', aria: '[公式块]', dims: false }

/** 定界符 → 占位规格（`\left|…\right|` 是行列式，`\left[…\right]` / `\left(…\right)` 是矩阵）。 */
const DELIM_SPECS: Readonly<Record<string, EnvSpec>> = {
  '|': { noun: '行列式', aria: '[行列式]', dims: true },
  '\\|': { noun: '行列式', aria: '[行列式]', dims: true },
  '[': { noun: '矩阵', aria: '[矩阵]', dims: true },
  '(': { noun: '矩阵', aria: '[矩阵]', dims: true },
  '\\{': { noun: '方程组', aria: '[方程组]', dims: false },
}

/** 块级公式（`$$…$$`）的替身（内部不是已知环境时）。 */
export const DISPLAY_BLOCK_TOKEN = '[公式块]'

/** 块级公式的视觉文本。 */
export const DISPLAY_BLOCK_LABEL = '公式块'

/** 向后兼容：环境名 → `aria` 占位文本（旧调用方按字符串表用）。 */
export const ENV_PLACEHOLDER: Readonly<Record<string, string>> = Object.fromEntries(
  Object.entries(ENVIRONMENTS).map(([name, spec]) => [name, spec.aria]),
)

/** 所有 `aria` 占位文本（测试与组件侧据此判断"这是不是占位"）。 */
export const PLACEHOLDER_TOKENS: readonly string[] = [
  ...new Set([
    ...Object.values(ENV_PLACEHOLDER),
    ENV_FALLBACK.aria,
    DISPLAY_BLOCK_TOKEN,
    INLINE_FORMULA_TOKEN,
    ...Object.values(DELIM_SPECS).map((spec) => spec.aria),
  ]),
]

/** 维数展示的上限：超过就不猜了（19×19 的行列式在列表里也只是"一个大东西"）。 */
const MAX_DIM = 9

/** 空白归一（摘要永远单段：两行截断由 CSS 负责，不由换行负责）。 */
function flatten(source: string): string {
  return source.replace(/\s+/g, ' ').trim()
}

/**
 * 从 `beginAt`（必须正好指着 `\begin{`）找到**配平**的 `\end{…}`。
 *
 * 这是"嵌套"这条要求的落点：用一个深度计数器走一遍，`cases` 里套 `pmatrix` 时
 * 内层的 `\end{pmatrix}` 只把深度减到 1，不会提前收尾。找不到配平的 `\end` ⇒ `null`
 * （未闭合的环境按普通字符处理，绝不吞掉后文）。
 */
export function findEnvBlock(
  source: string,
  beginAt: number,
): { name: string; body: string; end: number } | null {
  const head = /^\\begin\{([a-zA-Z*]+)\}/.exec(source.slice(beginAt))
  if (!head) return null
  const name = head[1] ?? ''
  const bodyStart = beginAt + head[0].length
  let depth = 1
  let i = bodyStart
  while (i < source.length) {
    const nextBegin = source.indexOf('\\begin{', i)
    const nextEnd = source.indexOf('\\end{', i)
    if (nextEnd < 0) return null
    if (nextBegin >= 0 && nextBegin < nextEnd) {
      depth += 1
      i = nextBegin + '\\begin{'.length
      continue
    }
    const close = source.indexOf('}', nextEnd)
    if (close < 0) return null
    depth -= 1
    if (depth === 0) return { name, body: source.slice(bodyStart, nextEnd), end: close + 1 }
    i = close + 1
  }
  return null
}

/* ──────────────────────────────────────────────────────────────────────────
 * `\left<delim> … \begin{env} … \end{env} … \right<delim>` —— **定界符包裹的环境**。
 *
 * 语料里 421 个环境块有 **208 个**是这么写的（`\left| \begin{array}{cccc} … \end{array} \right|`），
 * 而 `array` 不在 ENVIRONMENTS 里 ⇒ 旧实现把它当「公式块」，把 `\left|` / `\right|` 留在外面
 * 当正文 ⇒ 列表摘要显示成 `\left| 公式块 \right|`。两截 `\left|` 单独喂 KaTeX 是
 * `ParseError: Expected delimiter` ⇒ **界面上是一行红字**（截图里那一屏全是这个）。
 *
 * 语义在**定界符**上，不在环境名上：`|…|` 是行列式、`[…]/\(…\)` 是矩阵、`\{…\right.` 是方程组。
 * 环境名只是兜底（`\left( \begin{array}{c} v \end{array} \right)` 也还是矩阵）。
 * ────────────────────────────────────────────────────────────────────────── */

/** `\left` / `\right` 之后的定界符（两字符的命令先匹配）。 */
function readDelim(source: string, at: number): { token: string; end: number } | null {
  let i = at
  while (i < source.length && /\s/.test(source.charAt(i))) i++
  for (const cmd of ['\\langle', '\\rangle', '\\{', '\\}', '\\|']) {
    if (source.startsWith(cmd, i)) return { token: cmd, end: i + cmd.length }
  }
  const ch = source.charAt(i)
  if (ch && '|[]().<>/'.includes(ch)) return { token: ch, end: i + 1 }
  return null
}

/**
 * 认得 `` \left<delim> … \begin{env}…\end{env} … \right<delim> `` 这一整块吗？
 *
 * 要**三件都对上**才吃：左定界符、配平的环境块、`\right<delim>`。
 *
 * ⚠️ `\end{env}` 与 `\right` 之间**允许夹一点东西**（2026-12-16 外审第 7 轮：
 * 8 本书摘要里 56 处 `\left\{` 单独喂 KaTeX 报 `Expected '\right', got 'EOF'`）：
 * 语料里写的是 `\left\{ \begin{array}…\end{array} , \quad \alpha > 0 \right.` ——
 * 滞后条件 `, \alpha>0` 夹在中间。旧实现要求紧跟 ⇒ 匹配失败 ⇒ 只剩环境块被摘走、
 * `\left\{` 留在正文变成一条 KaTeX 红字。现在允许**≤200 字符**的夹缝
 * （夹缝里撞到另一个 `\left` / `\begin{` 就放弃 —— 那不是同一对定界符）。
 *
 * 找不到 `\right` 也**不再返回 null**：仍把 `\left<delim>` + 环境块吃成占位
 * （`end = env.end`），否则那句 `\left|` 照样会把 KaTeX 炸红。
 */
export function findDelimitedEnv(
  source: string,
  at: number,
): { left: string; name: string; body: string; end: number } | null {
  if (!source.startsWith('\\left', at)) return null
  const l = readDelim(source, at + 5)
  if (!l) return null
  let i = l.end
  while (i < source.length && /\s/.test(source.charAt(i))) i++
  if (!source.startsWith('\\begin{', i)) return null
  const env = findEnvBlock(source, i)
  if (!env) return null
  let j = env.end
  const limit = Math.min(source.length, j + 200)
  while (j < limit && !source.startsWith('\\right', j)) {
    if (source.startsWith('\\left', j) || source.startsWith('\\begin{', j)) break
    j++
  }
  if (j < limit && source.startsWith('\\right', j)) {
    const r = readDelim(source, j + 6)
    if (r) return { left: l.token, name: env.name, body: env.body, end: r.end }
  }
  return { left: l.token, name: env.name, body: env.body, end: env.end }
}

/** 定界符包裹的环境块 → 占位文本对（定界符优先，环境名兜底）。 */
export function delimitedPlaceholder(
  left: string,
  name: string,
  body: string,
): { label: string; aria: string } {
  const spec = DELIM_SPECS[left]
  if (!spec) return envPlaceholder(name, body)
  if (!spec.dims) return { label: spec.noun, aria: spec.aria }
  const dims = envDimensions(body)
  return {
    label: dims ? `${dims.rows}×${dims.cols} ${spec.noun}` : spec.noun,
    aria: spec.aria,
  }
}

/**
 * 用**纯 LaTeX 的 `\\` 与 `&`** 数出矩阵/行列式的维数。
 *
 * 为什么不看渲染结果：摘要要在**排版之前**就有文本（字体闸 failed 时也要能显示），
 * 而 `\\` 是行分隔、`&` 是列分隔 —— 这是矩阵源码的语法事实，数它比测量 DOM 可靠得多。
 * 数不出（1 行 / 1 列 / 超过 `MAX_DIM`）就返回 `null`，由调用方退化成不带维数的名词。
 */
export function envDimensions(body: string): { rows: number; cols: number } | null {
  const rows = body.split(/\\\\/)
  const cols = Math.max(...rows.map((row) => row.split('&').length))
  if (rows.length < 2 || cols < 2) return null
  if (rows.length > MAX_DIM || cols > MAX_DIM) return null
  return { rows: rows.length, cols }
}

/** 一个环境块 → 占位文本对（视觉 `label` + 无障碍 `aria`）。 */
export function envPlaceholder(name: string, body: string): { label: string; aria: string } {
  const spec = ENVIRONMENTS[name] ?? ENV_FALLBACK
  if (!spec.dims) return { label: spec.noun, aria: spec.aria }
  const dims = envDimensions(body)
  return {
    label: dims ? `${dims.rows}×${dims.cols} ${spec.noun}` : spec.noun,
    aria: spec.aria,
  }
}

/**
 * `$$…$$` 的内部 → 段。
 *
 * 三条分支（对应任务书"若内部是已知环境保留对应标签"）：
 *   · 内部**恰好**是一个环境块 ⇒ 用它自己的标签（`$$\begin{vmatrix}…\end{vmatrix}$$` → 行列式）；
 *   · 内部含环境块但还夹着别的东西 ⇒ 继续扫描，把残余正文当**公式**（它在 `$$` 里）；
 *   · 其它 ⇒ 一个 `[公式块]` 占位。
 */
function displayParts(inner: string): ScannedPart[] {
  const trimmed = inner.trim()
  if (!trimmed) return []
  if (trimmed.startsWith('\\begin{')) {
    const env = findEnvBlock(trimmed, 0)
    if (env && env.end === trimmed.length) return [{ kind: 'placeholder', ...envPlaceholder(env.name, env.body) }]
  }
  if (trimmed.includes('\\begin{')) {
    return scanStructure(trimmed).map((part) =>
      part.kind === 'raw' ? { kind: 'math', tex: part.text } : part,
    )
  }
  return [{ kind: 'placeholder', label: DISPLAY_BLOCK_LABEL, aria: DISPLAY_BLOCK_TOKEN }]
}

/** 行内 `$…$` 的内部 → 段（含环境块时劈成公式 + 占位）。 */
function inlineParts(inner: string): ScannedPart[] {
  const trimmed = inner.trim()
  if (!trimmed) return []
  if (!trimmed.includes('\\begin{')) return [{ kind: 'math', tex: trimmed }]
  return scanStructure(trimmed).map((part) =>
    part.kind === 'raw' ? { kind: 'math', tex: part.text } : part,
  )
}

/**
 * ① 结构扫描（唯一入口，线性一趟）。
 *
 * 判定顺序**不能改**：
 *   1. `\begin{`（环境块，含嵌套）—— 先于 `$`，这样 `$…$` 里的矩阵同样被摘成占位；
 *   2. `$$…$$`（块级公式）—— 先于单 `$`，否则 `$$` 会被当成"空的行内公式"；
 *   3. `$…$`（行内公式）；
 *   4. 其余字符进 `raw`（后面才跑 `autoLatex`）。
 *
 * ⚠️ 未闭合的 `$$` / `$` **按普通字符处理**：一个手滑的定界符不该把后文整段吞掉。
 */
export function scanStructure(source: string): ScannedPart[] {
  const s = source
  const out: ScannedPart[] = []
  let buf = ''
  const flush = (): void => {
    if (buf) {
      out.push({ kind: 'raw', text: buf })
      buf = ''
    }
  }

  let i = 0
  while (i < s.length) {
    if (s.startsWith('\\left', i)) {
      // `\left<delim> … \begin{env}…\end{env} … \right<delim>` 整块吃掉：只吃环境块
      // 会把两个定界符留在外面，`\left|` 单独进 KaTeX 是 ParseError（截图里那行红字）。
      const wrapped = findDelimitedEnv(s, i)
      if (wrapped) {
        flush()
        out.push({
          kind: 'placeholder',
          ...delimitedPlaceholder(wrapped.left, wrapped.name, wrapped.body),
        })
        i = wrapped.end
        continue
      }
    }
    if (s.startsWith('\\begin{', i)) {
      const env = findEnvBlock(s, i)
      if (env) {
        flush()
        out.push({ kind: 'placeholder', ...envPlaceholder(env.name, env.body) })
        i = env.end
        continue
      }
    }
    if (s.startsWith('$$', i)) {
      const close = s.indexOf('$$', i + 2)
      if (close > i + 1) {
        flush()
        out.push(...displayParts(s.slice(i + 2, close)))
        i = close + 2
        continue
      }
      buf += '$'
      i += 1
      continue
    }
    if (s.charAt(i) === '$') {
      const close = s.indexOf('$', i + 1)
      if (close > i + 1) {
        flush()
        out.push(...inlineParts(s.slice(i + 1, close)))
        i = close + 1
        continue
      }
      buf += '$'
      i += 1
      continue
    }
    buf += s.charAt(i)
    i += 1
  }
  flush()
  return out
}

/**
 * ② 段化：`placeholder` / `math` 直接落段，**只有 `raw`** 去跑 `autoLatex` + `parseRichText`。
 *
 * `raw` 是"被结构切开之后剩下的正文"，所以它身上不会再出现 `\begin`/`$$`（那些已经被摘走），
 * 也就不会出现"公式被占位符劈成两半"的情况。
 */
export function toSegments(parts: readonly ScannedPart[]): StemSegment[] {
  const out: StemSegment[] = []
  for (const part of parts) {
    if (part.kind === 'placeholder') {
      out.push({ type: 'placeholder', label: part.label, aria: part.aria })
      continue
    }
    if (part.kind === 'math') {
      if (part.tex.trim()) out.push({ type: 'math', tex: part.tex.trim() })
      continue
    }
    for (const block of parseRichText(part.text)) {
      const lines = block.type === 'display' ? null : block.type === 'list' ? block.items : block.lines
      if (block.type === 'display') {
        if (block.tex.trim()) out.push({ type: 'math', tex: block.tex.trim() })
        continue
      }
      lines?.forEach((line, lineIndex) => {
        if (lineIndex > 0) out.push({ type: 'text', value: ' ' })
        for (const node of line) {
          if (node.type === 'formula') out.push({ type: 'math', tex: node.tex })
          else out.push({ type: 'text', value: node.value })
        }
      })
    }
  }
  return mergeAdjacent(out)
}

/** 合并相邻同类文本段（少一层 span、也少一次 diff）。 */
function mergeAdjacent(segments: readonly StemSegment[]): StemSegment[] {
  const out: StemSegment[] = []
  for (const seg of segments) {
    const prev = out[out.length - 1]
    if (prev && seg.type === 'text' && prev.type === 'text') {
      out[out.length - 1] = { type: 'text', value: prev.value + seg.value }
      continue
    }
    if (seg.type === 'text' && seg.value === '') continue
    if (seg.type === 'math' && !seg.tex.trim()) continue
    out.push(seg)
  }
  return out
}

/**
 * 一段的**等效显示长度**。
 *
 * 行内公式按"源码长度 + 2"计（`$…$` 两个定界符不显示，但渲染后大概率比源码短，
 * 用偏大的估计是为了**宁可早点收尾**，不让摘要挤成三行）。
 * 占位符按"视觉文本 vs 无障碍文本取长"计（胶囊有内边距，`2×2 行列式` 比 `[行列式]` 更占地方）。
 */
export function displayLength(segment: StemSegment): number {
  if (segment.type === 'math') return segment.tex.length + 2
  if (segment.type === 'placeholder') return Math.max(segment.label.length, segment.aria.length)
  return segment.value.length
}

/**
 * 在字符边界裁一段普通文本。
 *
 * `room` 已含 `…` 的位置（调用方扣掉 1）。裁完再清掉尾巴上**悬空的反斜杠命令**
 * （`\fra`）—— 文本段里出现反斜杠只可能是 `autoLatex` 没认出来的写法，
 * 留着半个命令比少显示几个字更糟。
 */
export function cutPlainText(value: string, room: number): string {
  const budget = Math.max(0, room - 1) // 给 `…` 留一格
  if (budget <= 0) return ''
  return value
    .slice(0, budget)
    .replace(/\\[A-Za-z]*$/, '')
    .replace(/\s+$/, '')
}

/** 给最后一段补 `…`（已经以省略号结尾就不补）。 */
function appendEllipsis(segments: StemSegment[]): StemSegment[] {
  const last = segments[segments.length - 1]
  if (!last) return segments
  if (last.type !== 'text') {
    segments.push({ type: 'text', value: '…' })
    return segments
  }
  if (/[…]$/.test(last.value)) return segments
  segments[segments.length - 1] = { type: 'text', value: `${last.value.replace(/\s+$/, '')}…` }
  return segments
}

/** 去掉首尾空白段、压掉连续空格。 */
function tidy(segments: StemSegment[]): StemSegment[] {
  const out: StemSegment[] = []
  for (const seg of segments) {
    if (seg.type === 'text') {
      let value = seg.value.replace(/\s{2,}/g, ' ')
      if (out.length === 0) value = value.replace(/^\s+/, '')
      if (!value) continue
      out.push({ type: 'text', value })
      continue
    }
    out.push(seg)
  }
  const last = out[out.length - 1]
  if (last && last.type === 'text') {
    const trimmed = last.value.replace(/\s+$/, '')
    if (!trimmed) out.pop()
    else out[out.length - 1] = { type: 'text', value: trimmed }
  }
  return out
}

/**
 * ③ 预算裁剪。
 *
 * 三条纪律（对应任务书的三个"绝不"）：
 *   · 普通文本可以在**字符边界**裁并补 `…`；
 *   · 公式段与占位段**要么整段进、要么整段不进**，绝不从中间劈开；
 *   · 单个公式源码超过 `LONG_FORMULA_CHARS` ⇒ 换成 `[公式]`（它本身就是"这里有个公式"的信息）。
 */
export function fitBudget(segments: readonly StemSegment[], maxChars = DEFAULT_MAX_CHARS): StemSegment[] {
  const budget = Math.max(8, Math.floor(maxChars))
  const kept: StemSegment[] = []
  let used = 0
  let truncated = false

  for (const seg of segments) {
    const remaining = budget - used
    if (remaining <= 0) {
      truncated = true
      break
    }

    if (seg.type === 'math' && seg.tex.length > LONG_FORMULA_CHARS) {
      const token: StemSegment = {
        type: 'placeholder',
        label: INLINE_FORMULA_LABEL,
        aria: INLINE_FORMULA_TOKEN,
      }
      if (displayLength(token) > remaining) {
        truncated = true
        break
      }
      kept.push(token)
      used += displayLength(token)
      continue
    }

    if (seg.type !== 'text') {
      const cost = displayLength(seg)
      if (cost > remaining) {
        // 放不下 ⇒ 提前收尾（**不**截断公式/占位）
        truncated = true
        break
      }
      kept.push(seg)
      used += cost
      continue
    }

    if (seg.value.length <= remaining) {
      kept.push(seg)
      used += seg.value.length
      continue
    }

    const head = cutPlainText(seg.value, remaining)
    if (head) kept.push({ type: 'text', value: head })
    truncated = true
    break
  }

  return tidy(truncated ? appendEllipsis(kept) : kept)
}

/**
 * 题面 → 摘要段（唯一入口）。
 *
 * 顺序固定：**先归一空白**（跨行的 `$x_1 +\n x_2$` 要先并成一行，否则行内公式的定界符
 * 分处两行、`autoLatex` 的"不跨行"规则会把它当正文）→ 再结构扫描 → 再段化 → 最后裁预算。
 *
 * `maxChars` 是**显示预算**，不是"结果字符串长度"：公式段按源码长度折算，
 * 所以视觉上永远比 `maxChars` 短一点 —— 这正是我们想要的（列表卡片高度稳定）。
 */
export function summarizeStem(
  source: string | null | undefined,
  maxChars = DEFAULT_MAX_CHARS,
): StemSegment[] {
  const raw = String(source ?? '')
  if (!raw.trim()) return []
  const prepared = flatten(raw)
  if (!prepared) return []
  return fitBudget(toSegments(scanStructure(prepared)), maxChars)
}

/**
 * 摘要段 → **纯文本**（字体闸失败时的降级形态，也用于 `title=` 这类属性）。
 *
 * 占位符在这里回**无症状形态**（`[行列式]`）：属性/降级文本里，方括号是唯一能说明
 * "这里原本有一个结构"的记号，而胶囊在纯文本里不存在。
 * 公式回源码（`\neq` 而不是"看起来像对"的符号）—— 与 `MathText` 的降级口径一致：
 * 宁可看到源码，也不许看到被字体静默改掉的数学。
 */
export function segmentsToPlain(segments: readonly StemSegment[]): string {
  return segments
    .map((seg) => (seg.type === 'math' ? seg.tex : seg.type === 'placeholder' ? seg.aria : seg.value))
    .join('')
    .replace(/\s+/g, ' ')
    .trim()
}
