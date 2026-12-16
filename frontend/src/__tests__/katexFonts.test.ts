/**
 * katexFonts —— 字体闸状态机（ADR-033）。
 *
 * 这组用例守的是**两个把自己锁死的坑**（第一版都踩过）：
 *   ① 只信 `document.fonts.check()` ⇒ 全新页面恒 false ⇒ 闸拦住首帧 ⇒ 字体永不被请求
 *      ⇒ 永远 false（自我锁死）；
 *   ② `fonts.load()` 各自 resolve 成**数组**，`Promise.all` 再套一层 ⇒ 不摊平就永远判不出 ok。
 */

import { describe, expect, it, vi } from 'vitest'
import {
  DEFAULT_FAMILIES,
  ensureKatexFontsProbed,
  flattenFaces,
  getKatexFontState,
  katexFontsOkay,
  probeKatexFonts,
  resetKatexFonts,
  subscribeKatexFonts,
  type FontFaceSetLike,
} from '../components/math/katexFonts'

/** 造一个 `document.fonts` 替身。`mode` 决定它怎么 resolve。 */
function makeFonts(mode: 'ok' | 'error' | 'empty' | 'throws'): FontFaceSetLike {
  const faces = (status: string) => DEFAULT_FAMILIES.map((family) => ({ family, status }))
  return {
    load: (font: string) => {
      if (mode === 'throws') return Promise.reject(new Error('font 拿不到'))
      if (mode === 'empty') return Promise.resolve([])
      if (mode === 'error') {
        // 一条 loaded、一条 error —— "任一 error ⇒ failed"
        return Promise.resolve(
          font.includes('KaTeX_Main')
            ? [{ family: 'KaTeX_Main', status: 'error' }]
            : [{ family: 'KaTeX_Math', status: 'loaded' }],
        )
      }
      return Promise.resolve(faces('loaded'))
    },
  }
}

describe('flattenFaces', () => {
  it('摊平 `Promise.all` 套出来的二维数组', () => {
    const flat = flattenFaces([
      [{ family: 'KaTeX_Main', status: 'loaded' }],
      [{ family: 'KaTeX_Math', status: 'loaded' }],
    ])
    expect(flat).toHaveLength(2)
    expect(flat.map((f) => f.family)).toEqual(['KaTeX_Main', 'KaTeX_Math'])
  })

  it('也吃得下"集合式"的返回（DOM 类型声明的那一路）', () => {
    const flat = flattenFaces([new Set([{ family: 'KaTeX_Main' }]), [{ family: 'KaTeX_Math' }]])
    expect(flat).toHaveLength(2)
  })

  it('空槽位被跳过，不产生 undefined 条目', () => {
    expect(flattenFaces([[], null, undefined, [{ family: 'X' }]])).toHaveLength(1)
  })
})

describe('probeKatexFonts', () => {
  it('两个 family 都拿到 ⇒ ok', async () => {
    resetKatexFonts()
    const state = await probeKatexFonts({ fonts: makeFonts('ok') })
    expect(state).toBe('ok')
    expect(getKatexFontState()).toBe('ok')
    expect(katexFontsOkay()).toBe(true)
  })

  it('任一 face 是 error ⇒ failed，并触发告警回调（只一次）', async () => {
    resetKatexFonts()
    const warn = vi.fn()
    const state = await probeKatexFonts({ fonts: makeFonts('error'), warn })
    expect(state).toBe('failed')
    expect(katexFontsOkay()).toBe(false)
    expect(warn).toHaveBeenCalledTimes(1)
    expect(String(warn.mock.calls[0]?.[0])).toContain('≠')
  })

  it('一个 face 都没拿到 ⇒ failed（空数组不能算"加载好了"）', async () => {
    resetKatexFonts()
    const state = await probeKatexFonts({ fonts: makeFonts('empty'), warn: vi.fn() })
    expect(state).toBe('failed')
  })

  it('load() reject ⇒ failed，并调用 onFailed（旧实现用它重渲染，把原文顶上去）', async () => {
    resetKatexFonts()
    const onFailed = vi.fn()
    const state = await probeKatexFonts({
      fonts: makeFonts('throws'),
      warn: vi.fn(),
      onFailed,
    })
    expect(state).toBe('failed')
    expect(onFailed).toHaveBeenCalledTimes(1)
  })

  it('没有 Font Loading API（老环境 / jsdom 默认）⇒ ok，不做"探测不了就全站降级"', async () => {
    resetKatexFonts()
    const state = await probeKatexFonts({ fonts: null })
    expect(state).toBe('ok')
  })

  it('pending 期间**放行** —— 拦住首帧就等于永远拿不到字体（坑①）', () => {
    resetKatexFonts()
    expect(getKatexFontState()).toBe('pending')
    expect(katexFontsOkay()).toBe(true)
  })

  it('状态变化会通知订阅者', async () => {
    resetKatexFonts()
    const seen: string[] = []
    const off = subscribeKatexFonts((s) => seen.push(s))
    await probeKatexFonts({ fonts: makeFonts('ok') })
    off()
    await probeKatexFonts({ fonts: makeFonts('error'), warn: vi.fn() })
    expect(seen).toEqual(['ok']) // 退订之后不再收到
  })

  it('ensureKatexFontsProbed：已落定就不再探（同一批挂载的组件共用一次探测）', async () => {
    resetKatexFonts('ok')
    const load = vi.fn()
    await ensureKatexFontsProbed({ fonts: { load } })
    expect(load).not.toHaveBeenCalled()
  })
})
