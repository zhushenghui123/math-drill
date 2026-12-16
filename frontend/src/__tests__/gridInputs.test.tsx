/**
 * 结构化输入控件：**序列化结果必须与 `core/judge.py` 的文法逐字对齐**。
 * 这三个组件是"用户答案进判定器"的最后一道关口，写错一个空格就等于把对的答案判成
 * `undecidable`（用户看到的是"格式无法解析"，而他明明按提示写的）。
 */

import { describe, expect, it, vi } from 'vitest'
import { render, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MatrixInput, parseMatrixText, resizeMatrix, serializeMatrix } from '../components/drill/MatrixInput'
import { VectorInput, parseVectorText } from '../components/drill/VectorInput'
import { RationalInput, rationalPreviewTex } from '../components/drill/RationalInput'
import { ChoiceInput, normalizeOptions } from '../components/drill/ChoiceInput'

describe('MatrixInput：`r1c1 r1c2; r2c1 r2c2`', () => {
  it('填满 2×2 后提交 `1 2; 3 4`', async () => {
    const user = userEvent.setup()
    const onSubmit = vi.fn()
    render(<MatrixInput locked={false} onSubmit={onSubmit} />)

    await user.type(screen.getByLabelText('第 1 行第 1 列'), '1')
    await user.type(screen.getByLabelText('第 1 行第 2 列'), '2')
    await user.type(screen.getByLabelText('第 2 行第 1 列'), '3')
    await user.type(screen.getByLabelText('第 2 行第 2 列'), '4')
    await user.click(screen.getByRole('button', { name: '提交答案' }))

    expect(onSubmit).toHaveBeenCalledWith('1 2; 3 4')
  })

  it('改维度保留内容，并夹在 1–5', async () => {
    const user = userEvent.setup()
    render(<MatrixInput locked={false} onSubmit={vi.fn()} />)

    await user.type(screen.getByLabelText('第 1 行第 1 列'), '7')
    await user.click(screen.getByRole('button', { name: '增加一列' }))
    expect(screen.getByLabelText('第 1 行第 3 列')).toBeInTheDocument()
    expect(screen.getByLabelText('第 1 行第 1 列')).toHaveValue('7') // 不因改维度丢数据

    await user.click(screen.getByRole('button', { name: '减少一行' }))
    expect(screen.queryByLabelText('第 2 行第 1 列')).not.toBeInTheDocument()

    // 上限：再点 4 次列，停在 5 列
    for (let i = 0; i < 4; i += 1) await user.click(screen.getByRole('button', { name: '增加一列' }))
    expect(screen.getByLabelText('第 1 行第 5 列')).toBeInTheDocument()
    expect(screen.queryByLabelText('第 1 行第 6 列')).not.toBeInTheDocument()
    expect(screen.getByRole('button', { name: '增加一列' })).toBeDisabled()

    // 下限：一路减到 1 行 1 列
    for (let i = 0; i < 4; i += 1) await user.click(screen.getByRole('button', { name: '减少一列' }))
    expect(screen.queryByLabelText('第 1 行第 2 列')).not.toBeInTheDocument()
    expect(screen.getByRole('button', { name: '减少一列' })).toBeDisabled()
  })

  it('纯文本模式双向同步', async () => {
    const user = userEvent.setup()
    const onSubmit = vi.fn()
    render(<MatrixInput locked={false} onSubmit={onSubmit} />)

    await user.type(screen.getByLabelText('第 1 行第 1 列'), '1')
    await user.type(screen.getByLabelText('第 1 行第 2 列'), '2')
    await user.type(screen.getByLabelText('第 2 行第 1 列'), '3')
    await user.type(screen.getByLabelText('第 2 行第 2 列'), '4')

    // 格阵 → 文本
    await user.click(screen.getByRole('button', { name: '纯文本模式' }))
    const textInput = screen.getByLabelText('矩阵（行内空格、行间分号）')
    expect(textInput).toHaveValue('1 2; 3 4')

    // 文本 → 格阵
    await user.clear(textInput)
    await user.type(textInput, '5 6; 7 8')
    await user.click(screen.getByRole('button', { name: '格阵' }))
    expect(screen.getByLabelText('第 1 行第 1 列')).toHaveValue('5')
    expect(screen.getByLabelText('第 2 行第 2 列')).toHaveValue('8')

    await user.click(screen.getByRole('button', { name: '提交答案' }))
    expect(onSubmit).toHaveBeenCalledWith('5 6; 7 8')
  })

  it('有空格子时不许提交（避免把半截矩阵发出去）', async () => {
    const user = userEvent.setup()
    const onSubmit = vi.fn()
    render(<MatrixInput locked={false} onSubmit={onSubmit} />)
    await user.type(screen.getByLabelText('第 1 行第 1 列'), '1')
    expect(screen.getByRole('button', { name: '提交答案' })).toBeDisabled()
    expect(onSubmit).not.toHaveBeenCalled()
  })

  it('纯函数：序列化与解析', () => {
    expect(serializeMatrix([['1', '2'], ['3', '4']])).toBe('1 2; 3 4')
    expect(parseMatrixText('1 2; 3 4')).toEqual([['1', '2'], ['3', '4']])
    expect(parseMatrixText('  1   -1/2  ')).toEqual([['1', '-1/2']])
    expect(resizeMatrix([['1']], 2, 2)).toEqual([['1', ''], ['', '']])
  })
})

describe('VectorInput：`c1 c2 c3`', () => {
  it('填 3 个分量后提交 `1 -1/2 3`', async () => {
    const user = userEvent.setup()
    const onSubmit = vi.fn()
    render(<VectorInput locked={false} onSubmit={onSubmit} />)

    await user.type(screen.getByLabelText('第 1 个分量'), '1')
    await user.type(screen.getByLabelText('第 2 个分量'), '-1/2')
    await user.type(screen.getByLabelText('第 3 个分量'), '3')
    await user.click(screen.getByRole('button', { name: '提交答案' }))

    expect(onSubmit).toHaveBeenCalledWith('1 -1/2 3')
  })

  it('增减分量夹在 1–8，且填过的值不丢', async () => {
    const user = userEvent.setup()
    render(<VectorInput locked={false} onSubmit={vi.fn()} />)

    expect(screen.getByLabelText('第 3 个分量')).toBeInTheDocument() // 默认 3 维
    await user.type(screen.getByLabelText('第 1 个分量'), '9')

    await user.click(screen.getByRole('button', { name: '增加一个分量' }))
    expect(screen.getByLabelText('第 4 个分量')).toBeInTheDocument()
    expect(screen.getByLabelText('第 1 个分量')).toHaveValue('9')

    for (let i = 0; i < 6; i += 1) await user.click(screen.getByRole('button', { name: '增加一个分量' }))
    expect(screen.queryByLabelText('第 9 个分量')).not.toBeInTheDocument()
    expect(screen.getByRole('button', { name: '增加一个分量' })).toBeDisabled()

    for (let i = 0; i < 8; i += 1) await user.click(screen.getByRole('button', { name: '减少一个分量' }))
    expect(screen.queryByLabelText('第 2 个分量')).not.toBeInTheDocument()
    expect(screen.getByRole('button', { name: '减少一个分量' })).toBeDisabled()
  })

  it('纯文本模式：`1 -1/2 3` 切回格阵后仍是三个分量', async () => {
    const user = userEvent.setup()
    const onSubmit = vi.fn()
    render(<VectorInput locked={false} onSubmit={onSubmit} />)

    await user.click(screen.getByRole('button', { name: '纯文本模式' }))
    await user.type(screen.getByLabelText('向量（空格分隔）'), '1 -1/2 3')
    await user.click(screen.getByRole('button', { name: '提交答案' }))
    expect(onSubmit).toHaveBeenCalledWith('1 -1/2 3')

    await user.click(screen.getByRole('button', { name: '分量格' }))
    expect(screen.getByLabelText('第 2 个分量')).toHaveValue('-1/2')
    expect(screen.queryByLabelText('第 4 个分量')).not.toBeInTheDocument()
  })

  it('纯函数：文本切分', () => {
    expect(parseVectorText('1 -1/2 3')).toEqual(['1', '-1/2', '3'])
    expect(parseVectorText('   ')).toEqual(['', '', '']) // 空文本回默认 3 维空格
  })
})

describe('RationalInput：预览只影响显示，绝不篡改 raw_answer', () => {
  it('`-3/2` 预览成 `-\\frac{3}{2}`，提交仍是 `-3/2`', async () => {
    const user = userEvent.setup()
    const onSubmit = vi.fn()
    render(<RationalInput locked={false} onSubmit={onSubmit} />)

    await user.type(screen.getByLabelText('你的答案'), '-3/2')
    expect(screen.getByTestId('rational-preview')).toHaveAttribute('data-tex', '-\\frac{3}{2}')

    await user.click(screen.getByRole('button', { name: '提交答案' }))
    expect(onSubmit).toHaveBeenCalledWith('-3/2')
  })

  it('小数原样预览；pi 转成 \\pi；认不出的写法退回原文（不排版）', () => {
    expect(rationalPreviewTex('0.5')).toBe('0.5')
    expect(rationalPreviewTex('pi')).toBe('\\pi')
    expect(rationalPreviewTex('-7')).toBe('-7')
    expect(rationalPreviewTex('x^2+1')).toBeNull()
    expect(rationalPreviewTex('abc')).toBeNull()
    expect(rationalPreviewTex('   ')).toBeNull()
  })

  it('快捷符号插到末尾；`π` 只进输入框（提交值里保留原字符）', async () => {
    const user = userEvent.setup()
    const onSubmit = vi.fn()
    render(<RationalInput locked={false} onSubmit={onSubmit} />)

    await user.click(screen.getByRole('button', { name: '负号（等价于 -）' }))
    await user.click(screen.getByRole('button', { name: '分数线' }))
    await user.click(screen.getByRole('button', { name: '圆周率（服务端会认成 pi）' }))
    expect(screen.getByLabelText('你的答案')).toHaveValue('−/π')

    await user.click(screen.getByRole('button', { name: '提交答案' }))
    expect(onSubmit).toHaveBeenCalledWith('−/π')
  })

  it('空输入不许提交', async () => {
    const user = userEvent.setup()
    const onSubmit = vi.fn()
    render(<RationalInput locked={false} onSubmit={onSubmit} />)
    expect(screen.getByRole('button', { name: '提交答案' })).toBeDisabled()
    await user.type(screen.getByLabelText('你的答案'), '   ')
    expect(screen.getByRole('button', { name: '提交答案' })).toBeDisabled()
  })

  it('Enter 提交（表单语义，不需要点按钮）', async () => {
    const user = userEvent.setup()
    const onSubmit = vi.fn()
    render(<RationalInput locked={false} onSubmit={onSubmit} />)
    await user.type(screen.getByLabelText('你的答案'), '1/2{Enter}')
    expect(onSubmit).toHaveBeenCalledWith('1/2')
  })
})

/**
 * ChoiceInput 的**两种历史选项形状**。
 *
 * 这条是拿真语料开页面才发现的：`questions.options` 列里存的是 `[{"k":"A","t":"24"}, …]`，
 * 而 `bridge/api.py::_question_json()` 只 `json.loads` 不重排 ⇒ 前端拿到的就是对象数组。
 * 自造样本（纯字符串数组）永远照不出这个坑 —— 所以两种形状都必须钉在测试里。
 */
describe('ChoiceInput：string[] 与 {k,t}[] 两种形状', () => {
  it('对象形状（真实语料）：按 o.k 提交，按 o.t 渲染', async () => {
    const user = userEvent.setup()
    const onSubmit = vi.fn()
    render(
      <ChoiceInput
        options={[
          { k: 'A', t: '24' },
          { k: 'B', t: '-21' },
          { k: 'C', t: '-24' },
          { k: 'D', t: '-20' },
        ]}
        locked={false}
        onSubmit={onSubmit}
      />,
    )
    expect(screen.getByRole('radio', { name: '选项 C' })).toBeInTheDocument()
    await user.click(screen.getByRole('radio', { name: '选项 C' }))
    await user.click(screen.getByRole('button', { name: '提交答案' }))
    expect(onSubmit).toHaveBeenCalledWith('C')
  })

  it('字符串形状（生成器自产）：按位置回退 A/B/C/D', async () => {
    const user = userEvent.setup()
    const onSubmit = vi.fn()
    render(<ChoiceInput options={['$-1$', '$-2$', '$2$', '$1$']} locked={false} onSubmit={onSubmit} />)
    await user.click(screen.getByRole('radio', { name: '选项 B' }))
    await user.click(screen.getByRole('button', { name: '提交答案' }))
    expect(onSubmit).toHaveBeenCalledWith('B')
  })

  it('已提交：选错的标红、标准答案标绿，且选项被锁定', () => {
    render(
      <ChoiceInput
        options={[{ k: 'A', t: '24' }, { k: 'B', t: '-21' }, { k: 'C', t: '-24' }, { k: 'D', t: '-20' }]}
        locked
        submitted={{ key: 'A', correct: false }}
        correctKey="C"
        onSubmit={vi.fn()}
      />,
    )
    expect(screen.getByRole('radio', { name: '选项 A' })).toHaveAttribute('data-state', 'wrong')
    expect(screen.getByRole('radio', { name: '选项 C' })).toHaveAttribute('data-state', 'correct')
    expect(screen.getByRole('radio', { name: '选项 B' })).not.toHaveAttribute('data-state')
    expect(screen.queryByRole('button', { name: '提交答案' })).not.toBeInTheDocument()
  })

  /**
   * 泄题回归（ADR-036 视觉改造时**截屏抓到**的真 bug）：
   * 选项徽标曾按 `markedCorrect` 无条件染绿 ⇒ 还没提交，正确答案那一项就已经是绿色徽标。
   * `data-state` 当时是对的（有 `submitted ?` 守卫），漏的是 className 这一路。
   * 这条测试钉的是行为不变量：**答题前，正确项与错误项的徽标必须长得一模一样。**
   */
  it('答题前不泄露正确项（徽标不得提前染色）', async () => {
    const user = userEvent.setup()
    render(
      <ChoiceInput
        options={[{ k: 'A', t: '24' }, { k: 'B', t: '-21' }, { k: 'C', t: '-24' }, { k: 'D', t: '-20' }]}
        locked={false}
        correctKey="C"
        onSubmit={vi.fn()}
      />,
    )
    const badgeOf = (key: string) =>
      within(screen.getByRole('radio', { name: `选项 ${key}` })).getByText(key, { selector: 'span' })
    expect(badgeOf('C').className).toBe(badgeOf('A').className)

    await user.click(screen.getByRole('radio', { name: '选项 C' }))
    // 预选之后只有被选中的那一枚变实心 —— 正确项依然不该"提前知道自己是答案"
    expect(badgeOf('C').className).not.toBe(badgeOf('A').className)
    expect(badgeOf('A').className).toBe(badgeOf('B').className)
  })

  /**
   * 真实数据回归（Stage 3 截屏抓到）：`/m/qbank/detail` 回的是 **JSON 字符串**，
   * 不是数组。直接 `options.map(...)` ⇒ `e.map is not a function` ⇒ 整页白屏。
   */
  it('选项是 JSON 字符串（/m/qbank/detail 的真实形状）也能归一，且不抛', () => {
    const raw = '[{"k": "A", "t": "28"}, {"k": "B", "t": "-33"}]'
    expect(normalizeOptions(raw)).toEqual([
      { key: 'A', text: '28' },
      { key: 'B', text: '-33' },
    ])
    expect(normalizeOptions('')).toEqual([])
    expect(normalizeOptions('不是 JSON')).toEqual([])
    expect(normalizeOptions('{"k":"A"}')).toEqual([]) // 不是数组 ⇒ 没有选项，不猜
  })

  it('normalizeOptions 是唯一归一化点', () => {
    expect(normalizeOptions(['x', { t: 'y' }, { k: 'Z', t: 'z' }])).toEqual([
      { key: 'A', text: 'x' },
      { key: 'B', text: 'y' },
      { key: 'Z', text: 'z' },
    ])
    expect(normalizeOptions(null)).toEqual([])
  })
})

/**
 * 移动端符号条（ADR-038）：手机上最难按出来的就是 `-` `/` `;` 空格，
 * 而这三个控件的行为契约恰恰全靠这几个字符。
 */
describe('SymbolBar：插到光标处、不抢焦点、五个常用符号', () => {
  it('五个常用符号都在（`-` `/` `,` `;` 空格）', () => {
    render(<RationalInput locked={false} onSubmit={vi.fn()} />)
    const bar = screen.getByTestId('symbol-bar')
    for (const label of ['负号', '分数线', '逗号', '分号（矩阵换行）', '空格']) {
      expect(within(bar).getByRole('button', { name: `插入${label}` })).toBeInTheDocument()
    }
  })

  it('有理数：负号插到**光标处**（不是末尾），且焦点留在输入框', async () => {
    const user = userEvent.setup()
    const onSubmit = vi.fn()
    render(<RationalInput locked={false} onSubmit={onSubmit} />)
    const input = screen.getByLabelText<HTMLInputElement>('你的答案')

    await user.type(input, '2/3')
    input.setSelectionRange(0, 0)
    await user.click(screen.getByRole('button', { name: '插入负号' }))

    expect(input).toHaveValue('-2/3')
    // 点按钮不许把焦点抢走（否则光标位置丢失，插入点会退回末尾）
    expect(document.activeElement).toBe(input)

    await user.click(screen.getByRole('button', { name: '提交答案' }))
    expect(onSubmit).toHaveBeenCalledWith('-2/3')
  })

  it('矩阵：`;` 插进当前聚焦的格子（行分隔符）', async () => {
    const user = userEvent.setup()
    render(<MatrixInput locked={false} onSubmit={vi.fn()} />)
    const cell = screen.getByLabelText('第 1 行第 1 列')

    await user.type(cell, '1')
    await user.click(screen.getByRole('button', { name: '插入分号（矩阵换行）' }))
    expect(cell).toHaveValue('1;')
  })

  it('向量：空格插进分量格（`c1 c2 c3` 的分隔符）', async () => {
    const user = userEvent.setup()
    render(<VectorInput locked={false} onSubmit={vi.fn()} />)
    const cell = screen.getByLabelText('第 1 个分量')

    await user.type(cell, '1')
    await user.click(screen.getByRole('button', { name: '插入空格' }))
    expect(cell).toHaveValue('1 ')
  })

  it('插入后**光标停在插入内容之后**（受控 state + layout effect 恢复，不是塞 DOM）', async () => {
    const user = userEvent.setup()
    render(<RationalInput locked={false} onSubmit={vi.fn()} />)
    const input = screen.getByLabelText<HTMLInputElement>('你的答案')

    await user.type(input, '12')
    input.setSelectionRange(1, 1) // 光标放在 1 与 2 之间
    await user.click(screen.getByRole('button', { name: '插入分数线' }))

    expect(input).toHaveValue('1/2')
    // 光标跟着插入内容走：这条是旧实现（原生 value setter + 合成 input 事件）最容易丢的语义
    expect(input.selectionStart).toBe(2)
    expect(input.selectionEnd).toBe(2)
  })

  it('未聚焦任何输入框时插入落到**默认槽位**（不抛、不静默丢）', async () => {
    const user = userEvent.setup()
    render(<MatrixInput locked={false} onSubmit={vi.fn()} />)
    // 不点任何格子，直接点符号条
    await user.click(screen.getByRole('button', { name: '插入分号（矩阵换行）' }))
    expect(screen.getByLabelText('第 1 行第 1 列')).toHaveValue(';')
  })

  it('三个控件的输入都不是数字键盘（iOS 数字键盘没有 `-` 和 `/`）', () => {
    const { unmount } = render(<RationalInput locked={false} onSubmit={vi.fn()} />)
    expect(screen.getByLabelText('你的答案')).toHaveAttribute('inputMode', 'text')
    unmount()

    const matrix = render(<MatrixInput locked={false} onSubmit={vi.fn()} />)
    expect(screen.getByLabelText('第 1 行第 1 列')).toHaveAttribute('inputMode', 'text')
    matrix.unmount()

    render(<VectorInput locked={false} onSubmit={vi.fn()} />)
    expect(screen.getByLabelText('第 1 个分量')).toHaveAttribute('inputMode', 'text')
  })
})
