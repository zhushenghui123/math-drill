/**
 * RationalInput.tsx —— 有理数填空（`answerType === 'rational'`，也是其余非自评/非选择的兜底）。
 *
 * ⚠️ **预览不参与判定**：`raw_answer` 原样发用户输入；
 * KaTeX 预览只是"让你确认自己写的是什么"，绝不参与归一化，也绝不改写输入框里的字符。
 * 这一条是硬纪律 —— 一旦预览顺手把 `-3/2` 变成 `-\frac{3}{2}` 发出去，
 * `core/judge.py::_parse_rational` 的白名单 `^[0-9./+\-]+$` 会直接拒收（含反斜杠）。
 *
 * 视觉（ADR-036）：输入框是 macOS 原生文本域（凹槽静止态 → 聚焦转白 + 系统蓝光圈）；
 * 预览放在一条**柔润浅灰小条**里，它安静到不会跟题面抢注意力，但眼睛扫一下就能确认；
 * 三个快捷符号是 `secondary` 小方钮 —— 它们不是"功能按钮"，是键盘的替身。
 */

import { useState } from 'react'
import { MathText } from '../math/MathText'
import { Button } from '../ui'
import { SymbolBar, useCaretInsertion } from './SymbolBar'
import { usePrefs } from '../../state/prefs'

/**
 * 输入 → 预览用的 TeX（**纯展示**，返回 `null` 表示"这段不适合排版，按原文显示"）。
 *
 * 只做三件保守的事：整数/小数原样、`a/b` 变成 `\frac`、`pi`/`sqrt` 变命令。
 * 任何更"聪明"的解析（比如把 `1+sqrt2` 自动补括号）都会让预览与实际提交值产生
 * 用户无法解释的差异 —— 宁可显示原文。
 */
export function rationalPreviewTex(raw: string): string | null {
  const s = raw.trim()
  if (!s) return null

  const frac = /^([+-]?)(\d+)\s*\/\s*(\d+)$/.exec(s)
  if (frac) {
    const sign = frac[1] ?? ''
    return `${sign === '-' ? '-' : ''}\\frac{${frac[2]}}{${frac[3]}}`
  }

  if (/^[+-]?\d+(\.\d+)?$/.test(s)) return s

  const tex = s.replace(/\bpi\b/gi, '\\pi ').replace(/\bsqrt\b/gi, '\\sqrt ').trim()
  if (tex !== s && /^[\\a-zA-Z0-9^_{}\s+-]*$/.test(tex)) return tex
  return null
}

/** 一组快捷符号：`−`（真减号，`norm()` 会折成 `-`）/ `/` / `π`（`norm()` 折成 `pi`）。 */
const QUICK = [
  { label: '−', insert: '−', title: '负号（等价于 -）' },
  { label: '/', insert: '/', title: '分数线' },
  { label: 'π', insert: 'π', title: '圆周率（服务端会认成 pi）' },
] as const

export interface RationalInputProps {
  locked: boolean
  busy?: boolean
  onSubmit: (raw: string) => void
  /** 占位提示（默认取任务书给的那个例子）。 */
  placeholder?: string
}

export function RationalInput({
  locked,
  busy = false,
  onSubmit,
  placeholder = '如 -3/2、0.5、pi',
}: RationalInputProps) {
  const [value, setValue] = useState('')
  const prefs = usePrefs()

  // 符号条插入：**唯一**的写路径是 `setValue`（受控），光标由 hook 在 layout effect 里放回。
  // 不再有"原生 setter + 合成 input 事件"那条影子通道（Stage 4.5 审计 P0-4）。
  const caret = useCaretInsertion({
    read: () => value,
    write: (_slot, next) => setValue(next),
    fallback: 'answer',
  })

  const preview = rationalPreviewTex(value)

  return (
    <form
      className="grid gap-3"
      onSubmit={(event) => {
        event.preventDefault()
        const raw = value.trim()
        if (!raw || locked || busy) return
        onSubmit(raw)
      }}
    >
      <input
        className="field"
        // 中文输入法与浏览器自动补全都会在数学输入上捣乱
        autoComplete="off"
        autoCorrect="off"
        autoCapitalize="off"
        spellCheck={false}
        // iOS 的数字键盘没有 `-` 和 `/`，所以这里**只能**是 text（ADR-038 复核项）
        inputMode="text"
        aria-label="你的答案"
        {...caret.focusProps('answer')}
        placeholder={placeholder}
        disabled={locked || busy}
        value={value}
        onChange={(event) => setValue(event.target.value)}
      />

      {/* 移动端：点一下插到**光标处**（`-` `/` `,` `;` 空格） */}
      {locked ? null : <SymbolBar onInsert={caret.insert} />}

      {locked ? null : (
        <div className="flex items-center gap-2.5">
          <span className="shrink-0 text-[12px] text-ink/38">预览</span>
          <div
            className="flex min-h-[2.25rem] flex-1 items-center rounded-[10px] bg-[#F5F5F7]/70 px-3.5 py-2 text-ink/80"
            data-testid="rational-preview"
            // `data-tex` 让测试能断言"变换只发生在预览里"（不必解析 KaTeX 的 HTML）
            data-tex={preview ?? ''}
          >
            {preview ? (
              <MathText text={`$$${preview}$$`} />
            ) : (
              <span className="text-[12px] text-ink/35">
                {value.trim() ? '这段不排版，按原文提交' : '输入后这里会实时显示'}
              </span>
            )}
          </div>
        </div>
      )}

      {locked ? null : (
        <div className="flex flex-wrap items-center gap-2">
          {/* 桌面的键盘替身（追加到末尾）；移动端换成了上面的光标处符号条 */}
          <span className="hidden flex-wrap items-center gap-2 md:flex">
            {QUICK.map((item) => (
              <Button
                key={item.label}
                variant="secondary"
                size="sm"
                className="w-8 px-0 text-[13px]"
                title={item.title}
                aria-label={item.title}
                disabled={busy}
                onClick={() => setValue((prev) => prev + item.insert)}
              >
                {item.label}
              </Button>
            ))}
          </span>
          <span className="flex-1" />
          <Button type="submit" variant="primary" size="lg" disabled={!value.trim() || busy}>
            {busy ? '判定中…' : '提交答案'}
          </Button>
        </div>
      )}

      {locked ? null : (
        <p className="m-0 text-[12px] text-ink/38">
          接受写法：整数、小数、分式（<code className="text-ink/55">-3/2</code>）。
          {prefs.showKeyboardHints ? ' Enter 提交。' : null}
        </p>
      )}
    </form>
  )
}

export default RationalInput
