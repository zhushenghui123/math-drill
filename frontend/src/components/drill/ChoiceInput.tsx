/**
 * ChoiceInput.tsx —— 选择题输入（键 = 选项标识 `A`/`B`/`C`/`D`…）。
 *
 * 判分契约：`core/judge.py` 的 `q_type === 'choice'` 分支只做"键的规范化精确相等"
 * （去空白 + 大写），所以发给 `/api/judge` 的 `raw_answer` 必须是**选项键本身**，不是选项文本。
 *
 * ⚠️ **选项的真实形状是 `{k, t}` 对象**，不是字符串数组：
 * `questions.options` 列里就存着 `[{"k":"A","t":"24"}, …]`，而 `bridge/api.py::_question_json()`
 * 只做 `json.loads`、不重排。实测语料 6 道选择题全是这个形状。
 * 生成器自产的题偶尔给纯字符串数组，所以两种都要认 —— `normalizeOptions()` 是唯一的归一化点。
 * （这个坑是拿真语料开页面才发现的：拿自造样本永远看不见。）
 *
 * 交互纪律（防手滑）：**点击只高亮预选，`提交答案` / `Enter` 才真正提交**。
 * 一步点击就提交在选择题上是最常见的误触来源（尤其移动端滚动时手指落点会漂）。
 *
 * 视觉（ADR-036）：每个选项是一条**独立的柔润圆角行**（不是表格行），
 * 左侧 A/B/C/D 是 `24px` 圆形小徽标，预选时整枚徽标变实心系统蓝 ——
 * 这样"选中"由**徽标 + 行底 + 1.5px 环**三重表达，不靠一种高饱和色块硬顶。
 */

import { useEffect, useMemo, useState } from 'react'
import { useHotkeys } from 'react-hotkeys-hook'
import type { ChoiceOption } from '../../api/types'
import { MathText } from '../math/MathText'
import { Button } from '../ui'
import { cn } from '../../lib/cn'
import { usePrefs } from '../../state/prefs'

/** 默认键：`0 → 'A'`。超过 26 个选项的题不存在，但也不做数组越界假设。 */
export function optionKey(index: number): string {
  return String.fromCharCode(65 + index)
}

export interface NormalizedOption {
  /** 提交给 `/api/judge` 的键（`{k}` 优先，缺省按位置回退 A/B/C/D）。 */
  key: string
  /** 展示文本（可能是裸 LaTeX）。 */
  text: string
}

/**
 * 把选项的**三种真实形状**归一成 `{key, text}`（**唯一归一化点**）。
 *
 *   ① `string[]`            —— 生成器自产的题；
 *   ② `{k, t}[]`            —— 语料库的标准形状（`questions.options` 列存的就是这段 JSON）；
 *   ③ **JSON 字符串**        —— ⚠️ `/m/qbank/detail` 实测就回这个（`"[{\"k\": \"A\", …}]"`）：
 *      该端点不像 `/api/daily` 那样先 `json.loads`。前端必须自己容错 ——
 *      不管它就直接 `options.map` ⇒ 运行时 `e.map is not a function` 白屏（真机截屏抓到的）。
 */
export function normalizeOptions(
  options: readonly ChoiceOption[] | string | null | undefined,
): NormalizedOption[] {
  const list = parseOptions(options)
  if (list.length === 0) return []
  return list.map((option, index) => {
    if (typeof option === 'string') return { key: optionKey(index), text: option }
    const key = typeof option?.k === 'string' && option.k.trim() ? option.k.trim() : optionKey(index)
    const text = typeof option?.t === 'string' ? option.t : ''
    return { key, text }
  })
}

/** 把三种形状收成一个数组（解析失败就当"没有选项"，绝不抛）。 */
function parseOptions(options: readonly ChoiceOption[] | string | null | undefined): ChoiceOption[] {
  if (!options) return []
  if (typeof options === 'string') {
    const trimmed = options.trim()
    if (!trimmed) return []
    try {
      const parsed: unknown = JSON.parse(trimmed)
      return Array.isArray(parsed) ? (parsed as ChoiceOption[]) : []
    } catch {
      return []
    }
  }
  return Array.isArray(options) ? [...options] : []
}

export interface ChoiceInputProps {
  options: readonly ChoiceOption[] | string
  /** 已提交（锁定选项）。 */
  locked: boolean
  /** 已提交的键 + 是否正确（`null` = 待自评/未判）。 */
  submitted?: { key: string; correct: boolean | null } | null
  /** 标准答案键（`q.answer`；答错时用来标出正确项）。 */
  correctKey?: string | null
  busy?: boolean
  onSubmit: (key: string) => void
}

export function ChoiceInput({
  options,
  locked,
  submitted = null,
  correctKey = null,
  busy = false,
  onSubmit,
}: ChoiceInputProps) {
  const normalized = useMemo(() => normalizeOptions(options), [options])
  const [picked, setPicked] = useState<string | null>(null)
  const prefs = usePrefs()
  const active = !locked && !busy

  // 换题（选项变）时清掉预选 —— 否则会带着上一题的选中项进下一题
  useEffect(() => {
    setPicked(null)
  }, [options])

  const submit = () => {
    if (!active || !picked) return
    onSubmit(picked)
  }

  const answerKey = (correctKey ?? '').trim().toUpperCase()
  const submittedKey = (submitted?.key ?? '').trim().toUpperCase()

  // 1–4 / A–D 直接选中（`enableOnFormTags` 默认 false ⇒ 输入框里打字不会误触）
  useHotkeys(
    '1,2,3,4',
    (event) => {
      const target = normalized[Number(event.key) - 1]
      if (target) setPicked(target.key)
    },
    { enabled: active },
  )
  useHotkeys(
    'a,b,c,d',
    (event) => {
      const target = normalized[event.key.toUpperCase().charCodeAt(0) - 65]
      if (target) setPicked(target.key)
    },
    { enabled: active },
  )
  useHotkeys(
    'enter',
    () => {
      submit()
    },
    { enabled: active && picked !== null },
  )

  return (
    <div className="grid gap-3">
      <div className="grid gap-2" role="radiogroup" aria-label="选项">
        {normalized.map((option) => {
          const isPicked = (submitted ? submittedKey : picked) === option.key
          const markedCorrect = Boolean(answerKey) && answerKey === option.key
          const state = submitted
            ? submitted.correct === true && submittedKey === option.key
              ? 'correct'
              : submitted.correct === false && submittedKey === option.key
                ? 'wrong'
                : markedCorrect
                  ? 'correct'
                  : undefined
            : undefined
          const badgeTone = isPicked
            ? state === 'wrong'
              ? 'bg-bad text-white'
              : state === 'correct'
                ? 'bg-ok text-white'
                : 'bg-accent text-white'
            : submitted && markedCorrect
              ? // ⚠️ 必须带 `submitted &&`：答题前就把正确项的徽标染绿，等于**当场泄题**
                'bg-ok/[0.12] text-ok'
              : 'bg-black/[0.055] text-ink/55'
          return (
            <button
              key={option.key}
              type="button"
              role="radio"
              aria-checked={isPicked}
              aria-label={`选项 ${option.key}`}
              className={cn(
                'flex min-h-[44px] w-full items-center gap-3 rounded-[12px] px-4 py-3.5 text-left',
                'bg-[#FAFAFC] ring-1 ring-black/[0.065]',
                'transition-[background-color,box-shadow] duration-150 ease-out',
                active && 'hover:bg-[#F2F4F8]',
                isPicked &&
                  !submitted &&
                  'bg-accent/[0.06] ring-[1.5px] ring-accent hover:bg-accent/[0.06]',
                'data-[state=correct]:bg-ok/[0.07] data-[state=correct]:ring-[1.5px] data-[state=correct]:ring-ok/45',
                'data-[state=wrong]:bg-bad/[0.055] data-[state=wrong]:ring-[1.5px] data-[state=wrong]:ring-bad/45',
              )}
              data-selected={isPicked && !submitted ? 'true' : undefined}
              data-state={state}
              data-key={option.key}
              disabled={locked || busy}
              onClick={() => setPicked(option.key)}
            >
              <span
                className={cn(
                  'flex size-6 shrink-0 items-center justify-center rounded-full text-[12px] leading-none font-medium',
                  'transition-colors duration-150 ease-out',
                  badgeTone,
                )}
                aria-hidden
              >
                {option.key}
              </span>
              <span className="min-w-0 flex-1 text-[14.5px] leading-relaxed text-ink">
                <MathText text={option.text} />
              </span>
            </button>
          )
        })}
      </div>

      {locked ? null : (
        <div className="mt-1 flex flex-wrap items-center gap-3">
          <Button variant="primary" size="lg" disabled={!picked || busy} onClick={submit}>
            {busy ? '判定中…' : '提交答案'}
          </Button>
          {prefs.showKeyboardHints ? (
            <span className="text-[12px] text-ink/38">键盘：1–4 / A–D 选中，Enter 提交</span>
          ) : null}
        </div>
      )}
    </div>
  )
}

export default ChoiceInput
