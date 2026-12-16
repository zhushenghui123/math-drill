/**
 * scratchpad.test.tsx —— 草稿纸（ADR-038）的行为不变量。
 *
 * 两组：
 *   ① **组件层**：落笔 / 撤销（含"清空后撤销"）/ 橡皮擦整笔擦除 / 底纹 / 颜色 / 按题隔离。
 *      这些是"草稿纸到底有没有用"的判据 —— 画不上、撤不回、擦错笔，比没有这个功能更糟。
 *   ② **接线层**（`DrillPage`）：`D` 开关、**输入框聚焦时不抢键**、切题回来草稿还在。
 *      快捷键这一条最容易做错成"在输入框里打不出 d"。
 */

import { beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'

vi.mock('../api/client', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../api/client')>()
  return {
    ...actual,
    api: {
      ...actual.api,
      getState: vi.fn(),
      putState: vi.fn(),
      getDaily: vi.fn(),
      postJudge: vi.fn(),
    },
  }
})

import { api } from '../api/client'
import type { BlobData } from '../api/types'
import { Scratchpad } from '../components/drill/Scratchpad'
import DrillPage from '../pages/DrillPage'
import { renderWithProviders } from '../test/harness'
import { makeBlob, makeDaily, makeQuestion } from '../test/fixtures'
import { clearSessionAnswers } from '../state/sessionAnswers'
import {
  MAX_PADS,
  MAX_UNDO,
  addStroke,
  applyUndo,
  canUndoStrokes,
  clearStrokes,
  eraseStrokes,
  getStrokes,
  resetScratchpadForTests,
  scratchpadSizeForTests,
  undoStrokes,
  type Stroke,
} from '../state/scratchpad'

interface MockApi {
  getState: ReturnType<typeof vi.fn>
  putState: ReturnType<typeof vi.fn>
  getDaily: ReturnType<typeof vi.fn>
  postJudge: ReturnType<typeof vi.fn>
}

const mockApi = api as unknown as MockApi

/** 在画布上画一笔（jsdom 没有真指针，用 PointerEvent 走同一条代码路径）。 */
function draw(surface: Element, from = { x: 20, y: 20 }, to = { x: 90, y: 64 }): void {
  const base = { pointerId: 1, pointerType: 'mouse', button: 0, pressure: 0.5 }
  fireEvent.pointerDown(surface, { ...base, clientX: from.x, clientY: from.y })
  fireEvent.pointerMove(surface, { ...base, clientX: (from.x + to.x) / 2, clientY: (from.y + to.y) / 2 })
  fireEvent.pointerMove(surface, { ...base, clientX: to.x, clientY: to.y })
  fireEvent.pointerUp(surface, { ...base, clientX: to.x, clientY: to.y })
}

const paths = (surface: Element): number => surface.querySelectorAll('path').length

beforeEach(() => {
  resetScratchpadForTests()
  clearSessionAnswers()
  mockApi.getState.mockReset()
  mockApi.putState.mockReset()
  mockApi.getDaily.mockReset()
  mockApi.postJudge.mockReset()
  mockApi.putState.mockImplementation(async (data: BlobData, base: number) => ({
    server_version: base + 1,
    data,
  }))
})

describe('① 画布：落笔、撤销、橡皮擦', () => {
  it('按住拖动 ⇒ 落下一笔（一个 path），并且进了会话存储', () => {
    render(<Scratchpad qid="q1" onClose={() => {}} variant="docked" />)
    const surface = screen.getByTestId('scratchpad-surface')
    expect(paths(surface)).toBe(0)

    draw(surface)

    expect(paths(surface)).toBe(1)
    expect(getStrokes('q1')).toHaveLength(1)
    expect(getStrokes('q1')[0]?.points.length).toBeGreaterThan(1)
  })

  it('移动距离过近的采样点被丢弃（高频 pointermove 不堆点）', () => {
    render(<Scratchpad qid="q1" onClose={() => {}} variant="docked" />)
    const surface = screen.getByTestId('scratchpad-surface')
    const base = { pointerId: 1, pointerType: 'mouse', button: 0, pressure: 0.5 }
    fireEvent.pointerDown(surface, { ...base, clientX: 10, clientY: 10 })
    // 反复在同一点抖动：除首点外都不该入栈
    for (let i = 0; i < 5; i++) fireEvent.pointerMove(surface, { ...base, clientX: 10.1, clientY: 10 })
    fireEvent.pointerUp(surface, { ...base, clientX: 10.1, clientY: 10 })
    expect(getStrokes('q1')[0]?.points).toHaveLength(1)
  })

  it('撤销按钮：一笔画完才有得撤，撤完画布清空', async () => {
    const user = userEvent.setup()
    render(<Scratchpad qid="q1" onClose={() => {}} variant="docked" />)
    const surface = screen.getByTestId('scratchpad-surface')
    const undo = screen.getByRole('button', { name: '撤销' })
    expect(undo).toBeDisabled()

    draw(surface)
    expect(undo).toBeEnabled()

    await user.click(undo)
    expect(paths(surface)).toBe(0)
    expect(getStrokes('q1')).toHaveLength(0)
  })

  it('清空**也进撤销栈**：误点清空可以一键撤回', async () => {
    const user = userEvent.setup()
    render(<Scratchpad qid="q1" onClose={() => {}} variant="docked" />)
    const surface = screen.getByTestId('scratchpad-surface')
    draw(surface)
    draw(surface, { x: 30, y: 80 }, { x: 120, y: 20 })
    expect(paths(surface)).toBe(2)

    await user.click(screen.getByRole('button', { name: '清空草稿' }))
    expect(paths(surface)).toBe(0)

    await user.click(screen.getByRole('button', { name: '撤销' }))
    expect(paths(surface)).toBe(2)
    expect(getStrokes('q1')).toHaveLength(2)
  })

  it('橡皮擦按**整笔**擦除（不是切掉一段），且一次拖擦只占一步撤销', async () => {
    const user = userEvent.setup()
    render(<Scratchpad qid="q1" onClose={() => {}} variant="docked" />)
    const surface = screen.getByTestId('scratchpad-surface')
    draw(surface, { x: 20, y: 20 }, { x: 100, y: 20 })
    draw(surface, { x: 20, y: 120 }, { x: 100, y: 120 })
    expect(paths(surface)).toBe(2)

    await user.click(screen.getByRole('button', { name: '橡皮擦（整笔擦除）' }))
    const base = { pointerId: 2, pointerType: 'mouse', button: 0, pressure: 0.5 }
    // 划过第一笔的路径点
    fireEvent.pointerDown(surface, { ...base, clientX: 22, clientY: 21 })
    fireEvent.pointerMove(surface, { ...base, clientX: 40, clientY: 20 })
    fireEvent.pointerUp(surface, { ...base, clientX: 40, clientY: 20 })

    expect(paths(surface)).toBe(1)
    expect(getStrokes('q1')).toHaveLength(1)

    // 一次手势 = 一步撤销（不是"每划过一点撤一步"）
    await user.click(screen.getByRole('button', { name: '撤销' }))
    expect(getStrokes('q1')).toHaveLength(2)
  })

  it('橡皮擦模型下画布不再落笔', async () => {
    const user = userEvent.setup()
    render(<Scratchpad qid="q1" onClose={() => {}} variant="docked" />)
    const surface = screen.getByTestId('scratchpad-surface')
    await user.click(screen.getByRole('button', { name: '橡皮擦（整笔擦除）' }))
    draw(surface, { x: 200, y: 200 }, { x: 260, y: 240 })
    expect(getStrokes('q1')).toHaveLength(0)
  })
})

describe('② 外观：底纹与画笔颜色', () => {
  it('底纹默认点阵，可切方格 / 纯白', async () => {
    const user = userEvent.setup()
    render(<Scratchpad qid="q1" onClose={() => {}} variant="docked" />)
    const paper = screen.getByTestId('scratchpad-paper')
    expect(paper.getAttribute('data-pattern')).toBe('dot')

    await user.click(screen.getByRole('button', { name: '底纹：方格' }))
    expect(paper.getAttribute('data-pattern')).toBe('grid')

    await user.click(screen.getByRole('button', { name: '底纹：纯白' }))
    expect(paper.getAttribute('data-pattern')).toBe('plain')
    expect(screen.getByRole('button', { name: '底纹：纯白' })).toHaveAttribute('aria-pressed', 'true')
  })

  it('三色画笔：切到苹果蓝之后画的笔迹颜色跟着变', async () => {
    const user = userEvent.setup()
    render(<Scratchpad qid="q1" onClose={() => {}} variant="docked" />)
    const surface = screen.getByTestId('scratchpad-surface')

    expect(screen.getByRole('button', { name: '画笔：墨黑' })).toHaveAttribute('aria-pressed', 'true')

    await user.click(screen.getByRole('button', { name: '画笔：苹果蓝' }))
    expect(screen.getByRole('button', { name: '画笔：苹果蓝' })).toHaveAttribute('aria-pressed', 'true')
    expect(screen.getByRole('button', { name: '画笔：墨黑' })).toHaveAttribute('aria-pressed', 'false')

    draw(surface)
    expect(getStrokes('q1')[0]?.color).toBe('#007AFF')
  })
})

describe('③ 按题隔离：草稿跟着题号走', () => {
  it('不同题的草稿互不可见，切回来还在', () => {
    addStroke('q-other', { id: 'x1', color: '#1D1D1F', points: [{ x: 1, y: 1, p: 0.5 }] })

    const { rerender } = render(<Scratchpad qid="q1" onClose={() => {}} variant="docked" />)
    const surface = screen.getByTestId('scratchpad-surface')
    draw(surface)
    expect(paths(surface)).toBe(1)

    // 切到另一题：画布清空（但 q1 的草稿仍在）
    rerender(<Scratchpad qid="q2" onClose={() => {}} variant="docked" />)
    expect(paths(screen.getByTestId('scratchpad-surface'))).toBe(0)
    expect(getStrokes('q1')).toHaveLength(1)

    // 切回 q1：笔画回来了
    rerender(<Scratchpad qid="q1" onClose={() => {}} variant="docked" />)
    expect(paths(screen.getByTestId('scratchpad-surface'))).toBe(1)
  })

  it('移动端形态保留一行可折叠的题干速览', async () => {
    const user = userEvent.setup()
    render(<Scratchpad qid="q1" stem="求 $\\det A$ 的值" onClose={() => {}} variant="overlay" />)
    const peek = screen.getByTestId('scratchpad-peek')
    expect(peek).toBeInTheDocument()
    expect(peek.textContent).toContain('det A')

    await user.click(screen.getByRole('button', { name: /题干速览/ }))
    await waitFor(() => expect(screen.queryByTestId('scratchpad-peek')).toBeNull())
  })
})

describe('④ DrillPage 接线：D 开关 / 不抢输入框 / 切题不丢草稿', () => {
  function renderDrill(qids = ['q1']) {
    mockApi.getState.mockResolvedValue(makeBlob(qids))
    mockApi.getDaily.mockResolvedValue(
      makeDaily(qids.map((id) => makeQuestion({ id, answerType: 'rational', stem: `题干 ${id}` }))),
    )
    return renderWithProviders(<DrillPage />, { route: '/drill' })
  }

  it('按 D 打开草稿纸（懒加载 chunk 落地），再按 D 收起', async () => {
    const user = userEvent.setup()
    renderDrill()
    await screen.findByText('题干 q1')
    expect(screen.queryByRole('toolbar', { name: '草稿纸工具' })).toBeNull()

    await user.keyboard('d')
    expect(await screen.findByRole('toolbar', { name: '草稿纸工具' })).toBeInTheDocument()

    await user.keyboard('d')
    await waitFor(() => expect(screen.queryByRole('toolbar', { name: '草稿纸工具' })).toBeNull())
  })

  it('输入框聚焦时 D 只是普通字符（不抢键）', async () => {
    const user = userEvent.setup()
    renderDrill()
    await screen.findByText('题干 q1')

    const input = screen.getByLabelText('你的答案')
    await user.click(input)
    await user.keyboard('d')

    expect(input).toHaveValue('d')
    expect(screen.queryByRole('toolbar', { name: '草稿纸工具' })).toBeNull()
  })

  it('`⌘/Ctrl+D`（收藏 / 书签）、长按重复、浮层打开时**都不**抢键', async () => {
    // Stage 4.5 审计 P1-5：少这几条判据不会报错，只会悄悄吃掉用户的 ⌘D 与"手重的 d"
    const user = userEvent.setup()
    const MOD = /mac/i.test(navigator.userAgent) ? 'Meta' : 'Control'
    renderDrill()
    await screen.findByText('题干 q1')
    const pad = () => screen.queryByRole('toolbar', { name: '草稿纸工具' })

    await user.keyboard(`{${MOD}>}d{/${MOD}}`)                    // 收藏 / 书签
    await waitFor(() => expect(pad()).toBeNull())

    fireEvent.keyDown(document.body, { key: 'd', repeat: true })  // 长按重复
    await waitFor(() => expect(pad()).toBeNull())

    const menu = document.createElement('div')
    menu.setAttribute('role', 'menu')                             // 打开的浮层在场
    document.body.append(menu)
    fireEvent.keyDown(document.body, { key: 'd' })
    await waitFor(() => expect(pad()).toBeNull())
    menu.remove()

    await user.keyboard('d')                                      // 干净状态才真的打开
    expect(await screen.findByRole('toolbar', { name: '草稿纸工具' })).toBeInTheDocument()
  })

  it('工具栏按钮也能开关；切到下一题草稿消失，切回来还在', async () => {
    const user = userEvent.setup()
    mockApi.getState.mockResolvedValue(makeBlob(['q1', 'q2']))
    mockApi.getDaily.mockResolvedValue(
      makeDaily([
        makeQuestion({ id: 'q1', answerType: 'rational', stem: '题干 q1' }),
        makeQuestion({ id: 'q2', answerType: 'rational', stem: '题干 q2' }),
      ]),
    )
    renderWithProviders(<DrillPage />, { route: '/drill?qid=q1' })
    await screen.findByText('题干 q1')

    await user.click(screen.getByRole('button', { name: /草稿纸/ }))
    const surface = await screen.findByTestId('scratchpad-surface')
    draw(surface)
    expect(paths(surface)).toBe(1)
    expect(getStrokes('q1')).toHaveLength(1)

    await user.click(screen.getByRole('button', { name: /第 2 题/ }))
    expect(await screen.findByText('题干 q2')).toBeInTheDocument()
    await waitFor(() => expect(paths(screen.getByTestId('scratchpad-surface'))).toBe(0))
    expect(getStrokes('q2')).toHaveLength(0)

    await user.click(screen.getByRole('button', { name: /第 1 题/ }))
    expect(await screen.findByText('题干 q1')).toBeInTheDocument()
    await waitFor(() => expect(paths(screen.getByTestId('scratchpad-surface'))).toBe(1))
  })
})


/**
 * ⑤ Stage 4.5 的内存与手势加固（审计 P1-5）。
 *
 * 这一组钉的是**看不见的失败模式**：撤销栈无上限、题目 Map 无上限、
 * 多指飞笔/卡笔、以及"抢了别人的快捷键"。它们都不会报错，只会在用了一晚上之后
 * 变成"页面变卡"或"按 ⌘Z 撤销了别的东西"。
 */
describe('⑤ 存储加固：增量撤销 + LRU 上限', () => {
  const stroke = (id: string, x = 0): Stroke => ({ id, color: '#000', points: [{ x, y: 0, p: 0.5 }] })

  it('撤销栈上限 30：画 35 笔记 30 步，撤到底就停（不会无限记账）', () => {
    expect(MAX_UNDO).toBe(30)
    for (let i = 0; i < 35; i += 1) addStroke('q-undo', stroke(`s${i}`, i))
    let undos = 0
    while (canUndoStrokes('q-undo')) {
      undoStrokes('q-undo')
      undos += 1
      if (undos > 100) throw new Error('撤销栈没有上限（死循环）')
    }
    expect(undos).toBe(MAX_UNDO)
    expect(getStrokes('q-undo')).toHaveLength(5) // 35 - 30：最老的 5 笔永远留在纸上
  })

  it('一次拖擦删两笔 ⇒ **一次**撤销把两笔都放回原位置', () => {
    addStroke('q-erase', stroke('a', 1))
    addStroke('q-erase', stroke('b', 2))
    addStroke('q-erase', stroke('c', 3))
    addStroke('q-erase', stroke('d', 4))

    // 同一手势里删两笔：第二次传 snapshotBefore=false（并进同一步）
    eraseStrokes('q-erase', ['b'], true)
    eraseStrokes('q-erase', ['d'], false)
    expect(getStrokes('q-erase').map((s) => s.id)).toEqual(['a', 'c'])

    undoStrokes('q-erase')
    // 原位复原：不是"补到末尾"，顺序必须还是 a b c d
    expect(getStrokes('q-erase').map((s) => s.id)).toEqual(['a', 'b', 'c', 'd'])
  })

  it('撤销**共享 Stroke 引用**（增量记录，不深拷贝点集）', () => {
    const one = stroke('one', 7)
    addStroke('q-ref', one)
    addStroke('q-ref', stroke('two', 8))
    clearStrokes('q-ref')
    expect(getStrokes('q-ref')).toHaveLength(0)
    undoStrokes('q-ref')
    // 同一个对象（`toBe` 而不是 `toEqual`）：若实现改成"拷贝一份再恢复"，这条会红
    expect(getStrokes('q-ref')[0]).toBe(one)
  })

  it('applyUndo 是纯函数：三种步型各按语义回放', () => {
    const a = stroke('a')
    const b = stroke('b')
    expect(applyUndo({ kind: 'add' }, [a, b])).toEqual([a])
    expect(applyUndo({ kind: 'clear', items: [a, b] }, [])).toEqual([a, b])
    // 逆序插入：先复原**最后删掉**的那一笔（两次都记在 index 0 ⇒ 结果回到原序 [a, b]）
    expect(
      applyUndo({ kind: 'erase', items: [{ index: 0, stroke: a }, { index: 0, stroke: b }] }, []),
    ).toEqual([a, b])
    // 入参不被就地修改（纯函数，React 那边才敢拿它当不可变值）
    const source = [a, b]
    applyUndo({ kind: 'clear', items: [] }, source)
    expect(source).toEqual([a, b])
  })

  it('题目 Map 有 LRU 上限：写满 30 题后最久没写的被淘汰，当前题一定还在', () => {
    expect(MAX_PADS).toBe(30)
    for (let i = 0; i < MAX_PADS; i += 1) addStroke(`q${i}`, stroke(`s${i}`))
    expect(scratchpadSizeForTests()).toBe(MAX_PADS)

    addStroke('q-oldest-again', stroke('x'))          // 第 31 题 ⇒ 淘汰 `q0`
    expect(scratchpadSizeForTests()).toBe(MAX_PADS)
    expect(getStrokes('q0')).toHaveLength(0)          // 被淘汰
    expect(getStrokes('q1')).toHaveLength(1)          // 次老的还在
    expect(getStrokes('q-oldest-again')).toHaveLength(1)

    // 再写一次 `q1` 会把它挪到队尾 —— 于是下一道新题淘汰的是 `q2` 而不是 `q1`
    addStroke('q1', stroke('s1b'))
    addStroke('q-newest', stroke('y'))
    expect(getStrokes('q1')).toHaveLength(2)
    expect(getStrokes('q2')).toHaveLength(0)
  })
})

describe('⑥ 手势加固：多指不飞笔、取消不卡笔', () => {
  it('第二根手指的 move 不拼进第一笔（只认发起手势的 pointerId）', () => {
    render(<Scratchpad qid="q1" onClose={() => {}} variant="docked" />)
    const surface = screen.getByTestId('scratchpad-surface')

    fireEvent.pointerDown(surface, { pointerId: 1, pointerType: 'touch', button: 0, clientX: 10, clientY: 10 })
    fireEvent.pointerMove(surface, { pointerId: 1, pointerType: 'touch', clientX: 40, clientY: 10 })
    // 第二根手指按下 + 乱动：既不能另起一笔，也不能污染第一笔
    fireEvent.pointerDown(surface, { pointerId: 2, pointerType: 'touch', button: 0, clientX: 300, clientY: 300 })
    fireEvent.pointerMove(surface, { pointerId: 2, pointerType: 'touch', clientX: 320, clientY: 320 })
    fireEvent.pointerUp(surface, { pointerId: 1, pointerType: 'touch', clientX: 40, clientY: 10 })

    expect(paths(surface)).toBe(1)                     // 只有一笔
    expect(getStrokes('q1')).toHaveLength(1)
    const points = getStrokes('q1')[0]?.points ?? []
    expect(points.every((point) => point.x < 100 && point.y < 100)).toBe(true) // 没有 300+ 的飞点
  })

  it('`pointercancel` 结束这一笔并留下已画内容（不卡笔、不丢笔画）', () => {
    render(<Scratchpad qid="q2" onClose={() => {}} variant="docked" />)
    const surface = screen.getByTestId('scratchpad-surface')

    fireEvent.pointerDown(surface, { pointerId: 7, pointerType: 'touch', button: 0, clientX: 12, clientY: 12 })
    fireEvent.pointerMove(surface, { pointerId: 7, pointerType: 'touch', clientX: 60, clientY: 30 })
    fireEvent.pointerCancel(surface, { pointerId: 7, pointerType: 'touch', clientX: 60, clientY: 30 })

    expect(getStrokes('q2')).toHaveLength(1)
    // 手势真的结束了：再画一笔是**新的一笔**，不是接在上一笔后面
    fireEvent.pointerDown(surface, { pointerId: 8, pointerType: 'touch', button: 0, clientX: 100, clientY: 100 })
    fireEvent.pointerMove(surface, { pointerId: 8, pointerType: 'touch', clientX: 140, clientY: 140 })
    fireEvent.pointerUp(surface, { pointerId: 8, pointerType: 'touch', clientX: 140, clientY: 140 })
    expect(getStrokes('q2')).toHaveLength(2)
  })

  it('真笔标记随笔画落库（`pen` 决定 getStroke 的 simulatePressure）', () => {
    render(<Scratchpad qid="q3" onClose={() => {}} variant="docked" />)
    const surface = screen.getByTestId('scratchpad-surface')
    fireEvent.pointerDown(surface, { pointerId: 3, pointerType: 'pen', button: 0, clientX: 10, clientY: 10, pressure: 0.7 })
    fireEvent.pointerMove(surface, { pointerId: 3, pointerType: 'pen', clientX: 50, clientY: 20, pressure: 0.8 })
    fireEvent.pointerUp(surface, { pointerId: 3, pointerType: 'pen', clientX: 50, clientY: 20 })

    const [pen, ...rest] = getStrokes('q3')
    expect(rest).toHaveLength(0)
    expect(pen?.pen).toBe(true)                        // 真笔：用真压感
    draw(surface)                                      // 鼠标：交给库模拟
    expect(getStrokes('q3')[1]?.pen).toBe(false)
  })

  it('`⇧⌘Z`（重做）与可编辑焦点里的 `⌘Z` 都不动草稿', async () => {
    const user = userEvent.setup()
    // `mod` 到底是 ⌘ 还是 Ctrl，由 react-hotkeys-hook 按 `navigator.userAgent` 判
    // （jsdom 的 UA 是 linux ⇒ 这里解析成 Control）。用**同一个判据**取修饰键，
    // 否则这条用例会在"平台不对"的情况下变成假绿。
    const MOD = /mac/i.test(navigator.userAgent) ? 'Meta' : 'Control'
    render(<Scratchpad qid="q4" onClose={() => {}} variant="docked" />)
    draw(screen.getByTestId('scratchpad-surface'))
    expect(getStrokes('q4')).toHaveLength(1)

    // ⇧⌘Z 在 macOS 上是重做：撤销栈只有一条路，接了就变成"按重做得到撤销"
    await user.keyboard(`{${MOD}>}{Shift>}z{/Shift}{/${MOD}}`)
    expect(getStrokes('q4')).toHaveLength(1)

    // 可编辑焦点：`⌘Z` 属于那个输入框的编辑历史
    const input = document.createElement('input')
    document.body.append(input)
    input.focus()
    fireEvent.keyDown(input, { key: 'z', [MOD === 'Meta' ? 'metaKey' : 'ctrlKey']: true })
    expect(getStrokes('q4')).toHaveLength(1)
    input.remove()

    // 干净焦点下 ⌘/Ctrl+Z 才真的撤销
    await user.keyboard(`{${MOD}>}z{/${MOD}}`)
    expect(getStrokes('q4')).toHaveLength(0)
  })
})
