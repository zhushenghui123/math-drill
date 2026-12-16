/**
 * autoLatex.ts —— 裸 LaTeX 自动定界 + 安全分段解析（迁移自 `web/js/app.js`）。
 *
 * **它解决什么问题**：题库里的公式**大多数没有定界符**。实测生产库 6120 题里只有 70 题含
 * `$`，绝大多数是「裸 LaTeX 源码与中文混排」（ADR-032 的就地更正）。所以渲染层必须自己判断
 * 「哪一段是数学」，否则 KaTeX 根本没机会上场。
 *
 * 两层设计（**分层是为了可测**）：
 *   · `autoLatex()`  —— 纯函数，把裸源码插成 `$...$`。**逐字符扫描**，不做正则替换：
 *                       正则替换在 `\begin{pmatrix}...\end{pmatrix}`（含 `&` 与 `\\`）上会截断。
 *   · `parseRichText()` —— 把（已是 `$...$` / `$$...$$` 的）文本切成**结构化节点**。
 *
 * ⚠️ **XSS 纪律**：解析器输出的每个字符都是**数据**（`{type:'text', value}`），
 * 组件侧用 React 文本节点渲染，绝不用 `dangerouslySetInnerHTML` 拼正文。
 * 唯一允许注入 HTML 的地方是 KaTeX 的 `renderToString()` 输出（KaTeX 自己负责转义），
 * 且只在字体闸放行时。**`<script>` 在这条链上没有入口。**
 */

// ---------------------------------------------------------------- autoLatex

/** `\command` 里的命令名字符（与旧实现一致：只认 ASCII 字母）。 */
const TEX_CMD = /[a-zA-Z]/

/** 片段边界：中文、中文标点、全角括号、空白、点号 —— 碰到就停。 */
const FRAG_STOP = /[\u4e00-\u9fff，。；：、！？「」【】（）《》〈〉\s·…]/

/** 空格之后"公式还在继续"的中文边界（与旧实现一样**不含** `\n`）。 */
const SPACE_STOP = /[\u4e00-\u9fff\n，。；：、！？「」【】（）《》〈〉]/

/**
 * 裸上下标碎片里「跨空格」的判据 —— 空格**两侧都是数学 token** 才跨。
 *
 * 语料实测：MinerU 会把下标前的空格一并识别出来（`D _ {4}`、`x _ {1}`），共 123 题。
 * 旧实现 `FRAG_STOP` 含 `\s`，一碰空格就断 ⇒ 产出孤立的 `$_ {4}$`，KaTeX 报
 * `Expected group after '_'`。但空格也不能无条件跨（`设 a 的 b_1` 会把正文吞进公式），
 * 所以要求空格左右都是数学字符。
 */
const MATHY_BEFORE = /[A-Za-z0-9}\)\]+\-=<>]/
const MATHY_AFTER = /[A-Za-z0-9({\\[\^_+\-=<>]/

/**
 * 环境块：`\begin{env} … \end{env}`，**按同名环境配平**。
 *
 * 为什么不能用「非贪婪取第一个 `\end`」（旧的 `ENV_RE`）：环境会嵌套 ——
 * `\begin{cases} … \begin{array}{l} … \end{array} … \end{cases}` 里，非贪婪会在内层的
 * `\end{array}` 处收尾，剩下的 `\end{cases}` 被放到正文里渲染成孤立公式（KaTeX 报错）。
 *
 * 找不到配对的 `\end{env}` 返回 -1（调用方退回普通字符处理，绝不吞掉后面的正文）。
 */
function findEnvEnd(s: string, start: number): number {
  const m = /^\\begin\{([a-zA-Z*]+)\}/.exec(s.slice(start))
  if (!m) return -1
  const name = m[1]
  const open = `\\begin{${name}}`
  const close = `\\end{${name}}`
  let depth = 0
  let pos = start
  while (pos < s.length) {
    const nextOpen = s.indexOf(open, pos)
    const nextClose = s.indexOf(close, pos)
    if (nextClose < 0) return -1
    if (nextOpen >= 0 && nextOpen < nextClose) {
      depth++
      pos = nextOpen + open.length
    } else {
      depth--
      pos = nextClose + close.length
      if (depth === 0) return pos
    }
  }
  return -1
}

/** 公式里允许直接吸收的 ASCII 字符（含希腊字母区与常见运算符）。 */
const MATH_CH = /[A-Za-z0-9\xc0-\xff\u0391-\u03c9().+\-*/=|<>·]/

/** 上下标后面的"裸标识符"字符。 */
const SUB_IDENT = /[A-Za-z0-9\\]/

/**
 * `\left` / `\right` / `\middle` 家族：它们的**定界符可能是非字母**（`\{`、`\|`、`.`）。
 *
 * 为什么必须单列这一组：真语料实测 **1064/6120 题**含 `\left`/`\right`（OCR 惯用
 * `\left\{ \begin{array}{l} … \end{array}\right.`）。旧实现把 `\left` 当成一个完整命令
 * 就收尾了，于是产出 `$\left$` 这种**不平衡**公式 —— KaTeX 在 `throwOnError:false` 下
 * 把命令名当普通字母画出来，屏幕上就是「线性方程组left\{ … \right.有」。
 */
const DELIM_CMDS = new Set([
  'left', 'right', 'middle',
  'bigl', 'bigr', 'Bigl', 'Bigr', 'biggl', 'biggr', 'Biggl', 'Biggr',
])

/**
 * 这根竖线是不是**定界符命令的一部分**（`\left|` / `\right|` / `\middle|` / `\Big|` / `\|`）。
 *
 * 为什么单列：语料里 `\left| \begin{array}{cc}…\end{array} \right|` 是**行列式**的标准写法，
 * 而 `|…|` 绝对值扫描（分支 2）天生把竖线当分隔符。两件事撞在一起就出两种残废公式：
 *   · 分支 2 把 `\left|` 的竖线当成右界 ⇒ `$|\left|$`（KaTeX `Expected '\right', got 'EOF'`）；
 *   · 分支 3 的尾部裁剪把 `\right|` 的竖线剥掉 ⇒ `…\end{array} \right`（`Expected group
 *     as argument to '\right'`）。
 * 实测（2026-12-16）676 题 analysis 的 7 条渲染失败里 5 条是这两件事。
 *
 * 三条边界（2026-12-16 外审第 5 轮补）：
 *   · `\big|` / `\Big|` / `\bigl|` / `\Biggl|` 同属定界符家族 —— 全库 357 题（高数为主）；
 *   · 命令与竖线之间可以有空格（`\left |` / `\middle |`，全库 5 题）；
 *   · `\|` 要数**连续反斜杠的奇偶**：奇数才是 `\|`，偶数的是 `\\` + 竖线（换行后的真竖线）。
 */
function isDelimPipe(s: string, at: number): boolean {
  if (s.charAt(at) !== '|') return false
  let bs = 0
  while (at - 1 - bs >= 0 && s.charAt(at - 1 - bs) === '\\') bs++
  if (bs % 2 === 1) return true // `\|`（范数）
  return /(?:\\left|\\right|\\middle|\\[bB]igg?[lr]?)\s*$/.test(s.slice(0, at))
}

/**
 * 区间 `[from, to)` 里**裸竖线**（不属于定界符命令）的根数。
 *
 * 为什么数根数：`|A|^{3}` 的两根 `|` 是**一对**绝对值（剥掉一根就把上标挂到竖线上）；
 * `x_1 | next` 的孤零零一根才是「边界符号」。判据：**奇数 ⇒ 单根是边界，奇数根剥一根**。
 */
function barePipeCount(s: string, from: number, to: number): number {
  let count = 0
  for (let k = from; k < to; k++) {
    if (s.charAt(k) === '|' && !isDelimPipe(s, k)) count++
  }
  return count
}

/**
 * `\left` / `\right` 的净开数（`\middle` 不配平，`\leftarrow` 不算）。
 *
 * 给分支 3 判「这里能不能收尾」用：净开数 > 0 说明 `\left(` 还没闭合，
 * 此刻在空格处收尾一定产出不平衡公式（`… = 4^3\left(1 - ` 这种）。
 */
function delimBalance(text: string): number {
  const left = text.match(/\\left(?![a-zA-Z])/g)?.length ?? 0
  const right = text.match(/\\right(?![a-zA-Z])/g)?.length ?? 0
  return left - right
}

/**
 * `at` 处的**括号深度**（`( { [` 未闭合数）—— 给分支 2 判「这根 `|` 是不是绝对值」用。
 *
 * 为什么必须看深度：`P(B|A) = P(B|\overline{A})` 里 `|` 是**事件条件竖线**，
 * 但分支 2 会把这根 `|` 和后面那根配成 `|…|` 绝对值 ⇒
 *   `P(B|$\overline{A})$`（实测：概率 17 个字段、全库 30 个字段，
 *   **KaTeX 不报错、字符守恒也通过** ——「两个闸都是绿的」的静默错包，2026-12-16 外审第 7 轮抓到）。
 * 判据：`|` 落在未闭合的 `(` / `{` / `[` 里面 ⇒ 一定是「括号内」的竖线（条件概率 / 集合），
 * 不是绝对值边界。`\left|` 这种定界符竖线另有 `isDelimPipe` 兜住。
 *
 * 递增跳过 `\\` 之后的一个字符，避免 `\(` / `\{` 这种转义把深度算歪
 * （`\overline{A}` 的 `{` 照常算，它是真的括号）。
 */
function bracketDepthAt(s: string, at: number): number {
  let d = 0
  for (let i = 0; i < at; i++) {
    const c = s.charAt(i)
    if (c === '\\') {
      i++
      continue
    }
    if (c === '(' || c === '{' || c === '[') d++
    else if (c === ')' || c === '}' || c === ']') d = Math.max(0, d - 1)
  }
  return d
}

/**
 * 给裸 LaTeX 源码自动补 `$`。
 *
 * 分支顺序**不能改**（环境块必须先于 `\command`，否则 `\begin` 会被当成普通命令吃掉，
 * 矩阵里的 `&` 与 `\\` 会被中文边界切断）：
 *   0. `\begin{env}…\end{env}` 整块包裹
 *   1. `\command` 起头 → 吸收命令 + 参数 + 后续命令
 *   2. `|expr|` 绝对值（内部要有数学特征才包）
 *   3. 裸 `^` / `_` → 向左右扩成连续碎片
 */
export function autoLatex(source: string): string {
  if (!source) return source
  const s = source
  const n = s.length
  let out = ''
  let i = 0
  /** 上一个已发出公式的结束位置（源码下标）。左扫不许越过它 —— 否则回退会把 ${'$'}…${'$'} 割裂。 */
  let mathEnd = 0

  while (i < n) {
    const c = s.charAt(i)

    // ---- 分支 -1：**已经带定界符**的片段原样跳过（不许二次包裹）
    //
    // 为什么必须有这一条：`autoLatex` 只该管"裸"源码，但渲染层拿到的是**任意文本** ——
    // 用户 / agent 写的 markdown 里本来就带 `$…$`。旧实现在这种输入上会往里再插一个 `$`：
    //   `$f(x) \neq 0$` → `$f(x) $\neq 0$$`  ⇒ 行内切分后多出一个字面量 `$$`，
    //   屏幕上就是 `f(x)≠0$$`（截图抓到的真实现场）。
    // 题库里 98% 是裸源码（所以旧实现没暴露），但 Stage 2/3 的题面会混着两种写法。
    if (c === '$') {
      if (s.startsWith('$$', i)) {
        const closeBlock = s.indexOf('$$', i + 2)
        if (closeBlock > i + 1) {
          out += s.slice(i, closeBlock + 2)
          i = closeBlock + 2
          mathEnd = i
          continue
        }
        // 未闭合的 `$$`：当普通字符走，绝不吞掉后面的正文
      } else {
        const nl = s.indexOf('\n', i + 1)
        const lineEnd = nl < 0 ? n : nl
        const closeInline = s.indexOf('$', i + 1)
        if (closeInline > i + 1 && closeInline < lineEnd) {
          out += s.slice(i, closeInline + 1)
          i = closeInline + 1
          mathEnd = i
          continue
        }
      }
    }

    // ---- 分支 0：环境块整体包裹
    if (c === '\\' && s.slice(i, i + 7) === '\\begin{') {
      const end = findEnvEnd(s, i)
      if (end > i) {
        out += `$${s.slice(i, end)}$`
        i = end
        mathEnd = i
        continue
      }
    }

    // ---- 分支 1：\command 起头 → 吸收命令 + 参数 + 后接命令
    if (c === '\\' && i + 1 < n && TEX_CMD.test(s.charAt(i + 1))) {
      let j = i + 1
      while (j < n && TEX_CMD.test(s.charAt(j))) j++
      /** 刚吸收的命令名（`\left` 之后要允许 `\{` / `.` 这类非字母定界符）。 */
      let lastCmd = s.slice(i + 1, j)
      while (j < n) {
        const ch = s.charAt(j)
        // ---- 环境块整块吸收（`\left| \begin{array}{cc} … \end{array} \right|` 的形态）
        //
        // 这是「矩阵/行列式被腰斩」的根因：`\left` 起头时分支 0 不适用（它只认 `\begin{` 打头），
        // 而 `MATH_CH` 里没有 `&`，于是扫描到第一个 `&` 就 break ⇒
        //   `$\left| \begin{array}{cc} a $` + `$\end{array} \right|$` 两个残块。
        // 正确做法不是把 `&` 塞进 `MATH_CH`（那会让正文里的 `&` 也被吸进公式），
        // 而是：**一旦碰到 `\begin{env}`，就把整块 env 按同名配平读完**。
        if (s.startsWith('\\begin{', j) || (ch === ' ' && s.startsWith('\\begin{', j + 1))) {
          const at = ch === ' ' ? j + 1 : j
          const end = findEnvEnd(s, at)
          if (end > 0) {
            j = end
            lastCmd = ''
            continue
          }
        }
        if (ch === '{' || ch === '[') {
          const close = ch === '{' ? '}' : ']'
          let depth = 1
          for (j++; j < n && depth > 0; j++) {
            if (s.charAt(j) === ch) depth++
            else if (s.charAt(j) === close) depth--
          }
        } else if (ch === '_' || ch === '^') {
          if (ch === '_' && s.charAt(j + 1) === '_') break // `____` 是填空占位符，不是下标
          j++
          if (j < n && s.charAt(j) === '{') {
            let depth = 1
            for (j++; j < n && depth > 0; j++) {
              if (s.charAt(j) === '{') depth++
              else if (s.charAt(j) === '}') depth--
            }
          } else {
            while (j < n && SUB_IDENT.test(s.charAt(j))) {
              if (s.charAt(j) === '\\') {
                j++
                while (j < n && TEX_CMD.test(s.charAt(j))) j++
              } else {
                j++
              }
            }
          }
        } else if (
          ch === ' ' &&
          j + 1 < n &&
          (s.charAt(j + 1) === '\\' ||
            s.charAt(j + 1) === '^' ||
            s.charAt(j + 1) === '_' ||
            (j + 2 < n && s.charAt(j + 1) === '{'))
        ) {
          // 公式内空格：空格后紧跟 \command / ^ / _ / { ⇒ 视为同一公式继续
          const after = s.charAt(j + 1)
          if (after === '\\' && j + 2 < n && TEX_CMD.test(s.charAt(j + 2))) {
            j += 2
            const nameStart = j
            while (j < n && TEX_CMD.test(s.charAt(j))) j++
            lastCmd = s.slice(nameStart, j)
          } else if (after === '{') {
            j++
          } else {
            j++
          }
        } else if (ch === ' ' && j + 1 < n && !SPACE_STOP.test(s.charAt(j + 1))) {
          // 公式内空格：空格后不是中文/中文标点/换行 ⇒ 继续
          j++
        } else if (ch === '\\' && j + 1 < n && TEX_CMD.test(s.charAt(j + 1))) {
          j++
          const nameStart = j
          while (j < n && TEX_CMD.test(s.charAt(j))) j++
          lastCmd = s.slice(nameStart, j)
        } else if (ch === '\\' && j + 1 < n && '()[]'.includes(s.charAt(j + 1))) {
          // `\( \[ \) \]` 是**数学定界符**（不是可以吸进公式里的控制符号）——
          // 把它们吞进公式会让 KaTeX 报 `Can't use function '\(' in math mode`
          // （2026-12-16 外审第 7 轮：8 本 16 个字段）。这里停，交给主循环处理。
          break
        } else if (ch === '\\' && j + 1 < n) {
          // 控制符号（`\{` `\}` `\|` `\!` `\,` `\\` …）：**两个字符**一起吸收。
          // 少了这一条，`\left\{` 会在 `left` 之后就收尾，留下一段缺右定界符的公式。
          j += 2
          lastCmd = ''
        } else if (ch === '.' && DELIM_CMDS.has(lastCmd)) {
          // `\right.` —— 未配对的右定界符就是一个点，它属于公式，不属于正文
          j += 1
          lastCmd = ''
        } else if (ch === "'" || ch === '′' || ch === ',' || ch === '!' || ch === '%') {
          // 撇号（导数）、英文逗号可吸收，避免 e^{x}'' 被切断
          j++
        } else if (ch === ')' || ch === ']' || ch === '}') {
          // 闭括号只有**本段里有配对的開括号**才吸收 —— 否则它是属于正文的括号
          // （`P(B|\overline{A})` 里 `\overline{A}` 的数学段不该把 `)` 吞进来）。
          let depth = 0
          for (let k = i; k < j; k++) {
            const ck = s.charAt(k)
            if (ck === '(' || ck === '{' || ck === '[') depth++
            // 片段可能是从半截开始的（`… = P \{X \leqslant 3\} = …` 的 `\}` 没有配对的开括弧），
            // 所以深度不能为负 —— 否则后面真正的 `(` 会被抵消掉（实测 14 个字段因此变差）
            else if (ck === ')' || ck === '}' || ck === ']') depth = Math.max(0, depth - 1)
          }
          if (depth > 0) j++
          else break
        } else if (MATH_CH.test(ch)) {
          j++
        } else {
          break
        }
      }
      out += `$${s.slice(i, j)}$`
      i = j
      mathEnd = i
      continue
    }

    // ---- 分支 2：|expr| 绝对值（内部含数学特征才包裹）
    //
    // ⚠️ 括号里的 `|` 不是绝对值边界：`P(B|A)` / `P(Y=y|X=x)` 的竖线是**条件概率**。
    // 旧实现把 `P(B|A) = P(B|\overline{A})` 的两根竖线配成一对绝对值 ⇒ 数学段被劈成
    // `$|\overline{A})$` 这种残块（KaTeX 不报错、守恒闸也过 —— 静默错包，全库 30 字段）。
    if (c === '|' && bracketDepthAt(s, i) === 0) {
      let j = i + 1
      // 右界只认**裸竖线**：`\left|` / `\right|` 的竖线不算（见 isDelimPipe）
      while (j < n && (s.charAt(j) !== '|' || isDelimPipe(s, j))) j++
      if (j < n && j > i + 1) {
        const inside = s.slice(i + 1, j)
        if (/[\u4e00-\u9fff]/.test(inside)) {
          // 含中文 ⇒ 不是绝对值公式（OCR 丢一个竖线就会把整段正文配对进来）
        } else if (
          /[\\^_{}0-9]/.test(inside) ||
          /[a-zA-Z]\s*[+\-*/]/.test(inside) ||
          /\\[a-zA-Z]+/.test(inside)
        ) {
          out += `$${s.slice(i, j + 1)}$`
          i = j + 1
          mathEnd = i
          continue
        }
      }
    }

    // ---- 分支 3：独立 ^ / _（裸上下标）→ 向左右扩展成连续碎片
    if (c === '^' || c === '_') {
      // `____`（≥2 个连写下划线）是**填空占位符**，不是下标。
      // 旧实现在第一个 `_` 就进本分支，把 `____` 包成 `$____.$` ⇒ KaTeX
      // `Expected group after '_'`（实测占 302 条渲染失败里的 205 条）。
      if (c === '_' && s.charAt(i + 1) === '_') {
        let k = i
        while (k < n && s.charAt(k) === '_') k++
        out += s.slice(i, k)
        i = k
        continue
      }
      let st = i
      let crossedLeft = false
      let depthLeft = 0
      while (st > mathEnd) {
        const prev = s.charAt(st - 1)
        // `\(` / `\[` 是数学定界符 —— 左扩不许把它吞进公式（否则 KaTeX 报
        // `Can't use function '\(' in math mode`，2026-12-16 实测 gailv.s0072）
        if ((prev === '(' || prev === '[') && s.charAt(st - 2) === '\\') break
        if (prev === '_' && s.charAt(st - 2) === '_') break // 填空占位符不属公式
        if (prev === '}' && depthLeft >= 0) depthLeft++
        else if (prev === '{' && depthLeft > 0) depthLeft--
        if (!FRAG_STOP.test(prev)) {
          st--
          continue
        }
        // 空格两侧都是数学 token ⇒ 跨过去（`D _ {4}` / `x _ {1}` 这类 OCR 空格）。
        // 只跨一次、且只跨空格/制表符（跨换行会把两行并成一条公式）。
        // 不能无条件跨：`设 a 的 b_1` 一跨就把中文前的正文吞进公式。
        if (depthLeft > 0) {
          st--
          continue
        }
        if (!crossedLeft && /[ \t]/.test(prev) && st >= 2 && MATHY_BEFORE.test(s.charAt(st - 2))) {
          st--
          crossedLeft = true
          continue
        }
        break
      }
      // 若前面是 |，说明在绝对值内部，交给分支 2（这里直接放行当前字符）
      if (st > 0 && s.charAt(st - 1) === '|') {
        out += c
        i++
        continue
      }
      // 回退 out 中已输出的 [st, i) 前缀字符，避免重复
      out = out.slice(0, out.length - (i - st))
      let en = i + 1
      let crossedRight = false
      let depthRight = 0
      while (en < n) {
        const cur = s.charAt(en)
        if (cur === '_' && s.charAt(en + 1) === '_') break // 填空占位符不属公式
        // `x^{T}\begin{bmatrix}…\end{bmatrix}`：裸上下标起头的片段也会撞上环境块，
        // 必须整块读完，否则在第一个 `&` 处断（语料 3 题）
        if (cur === '\\' && s.startsWith('\\begin{', en)) {
          const envEnd = findEnvEnd(s, en)
          if (envEnd > 0) {
            en = envEnd
            crossedRight = false   // 环境块是完整单元，重置"只跨一次"
            continue
          }
        }
        if (cur === '{') depthRight++
        else if (cur === '}' && depthRight > 0) depthRight--
        if (!FRAG_STOP.test(cur)) {
          en++
          continue
        }
        if (depthRight > 0) {
          en++
          continue
        }
        if (!crossedRight && /[ \t]/.test(cur) && en + 1 < n && MATHY_AFTER.test(s.charAt(en + 1))) {
          en++
          crossedRight = true
          continue
        }
        // 收尾前先看**结构是不是完整的**——结构不完整就不许停：
        //   `… = 4^3\left(1 - ` / `… a_{1}a_{2}\dots a_{k}\left(1`（`\left(` 还开着）
        //   `… A^T A\pmb`（`\pmb {` 中间有个 OCR 空格，参数还没进来）
        // 只跨空格/制表符（绝不跨中文，那是正文）。
        if (/[ \t]/.test(cur)) {
          if (delimBalance(s.slice(st, en)) > 0) {
            en++
            continue
          }
          if (/\\[a-zA-Z]+$/.test(s.slice(st, en)) && (s.charAt(en + 1) === '{' || s.charAt(en + 1) === '[')) {
            en++
            continue
          }
        }
        break
      }
      // 去掉头尾孤立的 | / 逗号 / 空白，避免把边界符号包进公式。
      // ⚠️ ① 定界符命令的竖线（`\left|` / `\right|` / `\|`）**不是**边界符号（见 isDelimPipe）；
      //    ② **成对**的 `|A|` 是绝对值，一根都不许剥 —— `|A|^{3}` 剥掉左竖线就把上标挂到
      //       竖线上（KaTeX 仍不报错，是**静默**的错渲染）；只有**奇数根**时首/尾那根才是边界；
      //    ③ 被裁掉的字符**必须原样还给正文**（`out += s.slice(st, a)`）——
      //       2026-12-16 外审第 5 轮抓到的 P1：只裁不回写，全库 1364 字段静默丢字符
      //       （线代 13 处非空白：7 根左竖线 `|A|^{3}` + 6 个逗号）。
      let a = st
      let b = en
      for (;;) {
        const pa = a
        const pb = b
        while (a < b && /[\s，,]/.test(s.charAt(a))) a++
        while (b > a && /[\s，,]/.test(s.charAt(b - 1))) b--
        if (barePipeCount(s, a, b) % 2 === 1) {
          if (s.charAt(a) === '|' && !isDelimPipe(s, a)) {
            a++
            continue
          }
          if (s.charAt(b - 1) === '|' && !isDelimPipe(s, b - 1)) {
            b--
            continue
          }
        }
        if (a === pa && b === pb) break
      }
      const frag = s.slice(a, b)
      if (frag) {
        out += s.slice(st, a) + `$${frag}$`
        i = b
        mathEnd = i
        continue
      }
    }

    out += c
    i++
  }

  return out
}

// ---------------------------------------------------------------- 结构化分段

/** 行内节点：**每个字符都是数据**，不是 HTML。 */
export type Inline =
  | { type: 'text'; value: string }
  | { type: 'strong'; value: string }
  | { type: 'formula'; tex: string }

export type Block =
  | { type: 'paragraph'; lines: Inline[][] }
  | { type: 'display'; tex: string }
  | { type: 'list'; items: Inline[][] }

/** 无序列表项（`- ` / `* ` 起头）。 */
const LIST_RE = /^\s*[-*]\s+(.+)$/

/** 行内公式（**不跨行**：`[^$\n]` 与旧实现一致）。 */
const INLINE_SPLIT_RE = /\$([^$\n]+?)\$/g

/** 加粗（`**x**`）。 */
const BOLD_RE = /\*\*([^*]+)\*\*/g

/** 把一行文本切成 text / strong / formula。 */
function parseInlineLine(line: string): Inline[] {
  if (!line) return []
  const withMath = autoLatex(line)
  const out: Inline[] = []
  const parts = withMath.split(INLINE_SPLIT_RE)
  for (let idx = 0; idx < parts.length; idx++) {
    const part = parts[idx] ?? ''
    // split 带捕获组 ⇒ 奇数下标就是公式体
    if (idx % 2 === 1) {
      if (part) {
        // `\tag{…}` 只在 display 模式合法；行内公式里 K aTeX 直接报
        // errored。「题号标签」是内容，不能丢 ⇒ 降级成 `\qquad (…)`。
        // ⚠️ `\tag{…}` 的内容里可能带 `\(…\)`（OCR 的标签写法，如 `\tag{\(\left(1-1\right)\)}`）——
        // 换成 `\qquad (…)` 后 `\(` 就在数学模式里了 ⇒ KaTeX 报 `Can't use function '\('`
        // （2026-12-16 实测 12 个字段）。这里把定界符一起剥掉。
        const tex = part.replace(/\\tag\*?\s*\{([^{}]*)\}/g, (_m, inner: string) =>
          // `inner` 末尾可能挂着半个 `\}`（OCR 把 `)` 写成 `\}`）⇒ 尾部的 `\` 也剥掉
          `\\qquad (${inner.replace(/\\[()[\]]/g, '').replace(/\\+$/, '')})`)
        out.push({ type: 'formula', tex })
      }
      continue
    }
    if (!part) continue
    // 只在**文本**里认加粗：公式体内出现 `**` 是数学（比如 `a**b`），不能吃掉
    let last = 0
    for (const m of part.matchAll(BOLD_RE)) {
      const at = m.index ?? 0
      if (at > last) out.push({ type: 'text', value: part.slice(last, at) })
      out.push({ type: 'strong', value: m[1] ?? '' })
      last = at + m[0].length
    }
    if (last < part.length) out.push({ type: 'text', value: part.slice(last) })
  }
  return mergeText(out)
}

/** 合并相邻 text 节点（少一层 span，也少一次 diff）。 */
function mergeText(nodes: Inline[]): Inline[] {
  const out: Inline[] = []
  for (const node of nodes) {
    const prev = out[out.length - 1]
    if (node.type === 'text' && prev && prev.type === 'text') {
      out[out.length - 1] = { type: 'text', value: prev.value + node.value }
      continue
    }
    if (node.type === 'text' && node.value === '') continue
    out.push(node)
  }
  return out
}

/** 把一段（不含 `$$` 块）纯文本切成 block 序列。 */
function parseTextChunk(text: string): Block[] {
  const blocks: Block[] = []
  const lines = text.split('\n')
  let para: Inline[][] = []
  let list: Inline[][] = []

  const flushPara = (): void => {
    if (para.length) blocks.push({ type: 'paragraph', lines: para })
    para = []
  }
  const flushList = (): void => {
    if (list.length) blocks.push({ type: 'list', items: list })
    list = []
  }

  for (const raw of lines) {
    const listHit = LIST_RE.exec(raw)
    if (listHit) {
      flushPara()
      list.push(parseInlineLine(listHit[1] ?? ''))
      continue
    }
    if (raw.trim() === '') {
      flushPara()
      flushList()
      continue
    }
    flushList()
    para.push(parseInlineLine(raw))
  }
  flushPara()
  flushList()
  return blocks
}

/**
 * 安全的分段解析器（`$$…$$` 块级 + `$…$` 行内 + 列表 + 加粗）。
 *
 * 顶层 `$$` 用**扫描**而不是 `split`：`split` 在 `$$` 个数为奇数时会把尾巴吞掉，
 * 而题库里未闭合的定界符是真实存在的（清洗器只报不改）。
 */
export function parseRichText(source: string): Block[] {
  const s = String(source ?? '')
  if (!s) return []
  const blocks: Block[] = []
  let cursor = 0
  while (cursor < s.length) {
    const open = s.indexOf('$$', cursor)
    if (open < 0) {
      blocks.push(...parseTextChunk(s.slice(cursor)))
      break
    }
    const close = s.indexOf('$$', open + 2)
    if (close < 0) {
      // 未闭合：整段按正文处理（宁可显示源码，也不要吞掉半篇文章）
      blocks.push(...parseTextChunk(s.slice(cursor)))
      break
    }
    if (open > cursor) blocks.push(...parseTextChunk(s.slice(cursor, open)))
    blocks.push({ type: 'display', tex: s.slice(open + 2, close) })
    cursor = close + 2
  }
  return blocks
}

// ---------------------------------------------------------------- 纯文本摘要

/**
 * 往回找"切在这里不会破坏语义"的位置。
 *
 * 两个必须守住的：
 *   · **不许把 `\command` 切两半**（`\frac` 切成 `\fr` 就变成另一个命令/直接报错）；
 *   · **不许留下不平衡的 `{`**（截断在 `^{` 之后，KaTeX 会吃掉后面的正文）。
 */
function safeBoundary(s: string, limit: number): number {
  let depth = 0
  let i = 0
  let lastSafe = 0
  while (i < limit && i < s.length) {
    const ch = s.charAt(i)
    if (ch === '\\') {
      // 命令是**原子**：整条读完再决定
      let j = i + 1
      while (j < s.length && TEX_CMD.test(s.charAt(j))) j++
      i = j
      // ⚠️ 命令整体读完 i 可能**已经越过 limit** —— 那种情况不能算"安全边界"，
      // 否则截断点会落在 limit 之后（整段命令被带出来，长度反而超了）。
      if (depth === 0 && i <= limit) lastSafe = i
      continue
    }
    if (ch === '{') {
      depth++
      i++
      continue
    }
    if (ch === '}') {
      if (depth > 0) depth--
      i++
      if (depth === 0) lastSafe = i
      continue
    }
    i++
    if (depth === 0) lastSafe = i
  }
  return lastSafe
}

/**
 * 题面的纯文本摘要（列表 / 卡片用）。
 *
 * 三条纪律：
 *   ① 去掉定界符但**保留公式源码**（`\neq` 不能被换成 `≠` 的图片或省略号）；
 *   ② 截断只落在一个**安全边界**上（见 `safeBoundary`），绝不切出半个命令；
 *   ③ 不返回 HTML —— 返回值只用于文本节点或 `title=` 属性。
 */
export function previewText(source: string | null | undefined, maxLength = 72): string {
  const flat = String(source ?? '')
    .replace(/\$\$/g, ' ')
    .replace(/\$/g, '')
    .replace(/\s+/g, ' ')
    .trim()
  if (!flat) return ''
  if (flat.length <= maxLength) return flat

  const cut = safeBoundary(flat, maxLength)
  if (cut > 0) {
    return `${flat.slice(0, cut).replace(/[\s，、,。；;：:]+$/, '')}…`
  }
  // 兜底：整个前缀都在一条命令里（罕见）。硬切，但至少不留下悬空的反斜杠。
  return `${flat.slice(0, maxLength).replace(/\\[A-Za-z]*$/, '')}…`
}
