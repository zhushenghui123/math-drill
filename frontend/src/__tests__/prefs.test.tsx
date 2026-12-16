/**
 * prefs 的用例：本机存储的读写容错、**服务端 `settings` 的回落**、以及考试范围匹配。
 *
 * 这一层服务的对象是"后端 `settings` 是 `server_authoritative`"这个硬事实 ——
 * 所以最该钉住的不是"能不能存"，而是**三层取值的顺序**：
 * `DEFAULT` ← `blob.settings` ← `localStorage`。搞反了就会出现
 * "用户改了设置，但下次打开又变回去"这种最难查的 bug。
 */

import { beforeEach, describe, expect, it } from 'vitest'
import { act, render, screen } from '@testing-library/react'
import {
  DAILY_NEW_MAX,
  DAILY_NEW_MIN,
  DEFAULT_PREFS,
  PREFS_KEY,
  coercePrefs,
  examMatches,
  getLocalPrefs,
  mergePrefs,
  resetPrefs,
  setPrefs,
  usePrefs,
} from '../state/prefs'

beforeEach(() => {
  window.localStorage.clear()
  resetPrefs()
})

describe('本机存储：读 / 写 / 重置', () => {
  it('写进去的键能读回来，且只存用户设过的键', () => {
    setPrefs({ examTrack: 'math2', dailyNew: 4 })

    expect(getLocalPrefs()).toEqual({ examTrack: 'math2', dailyNew: 4 })
    // 存储里**没有** examDate / showKeyboardHints —— 这样服务端 settings 才有机会回落
    const raw = JSON.parse(window.localStorage.getItem(PREFS_KEY) ?? '{}') as Record<string, unknown>
    expect(Object.keys(raw).sort()).toEqual(['dailyNew', 'examTrack'])
  })

  it('脏 JSON / 越界值都不让读崩，越界的 dailyNew 被夹进 1–6', () => {
    window.localStorage.setItem(PREFS_KEY, '{不是 JSON')
    expect(getLocalPrefs()).toEqual({})

    window.localStorage.setItem(PREFS_KEY, JSON.stringify({ dailyNew: 99, examDate: '2027/01/01', examTrack: 'math9' }))
    // 日期形状不对 ⇒ 丢掉这一键；难度越界 ⇒ 夹断；轨道认不出 ⇒ 丢掉
    expect(getLocalPrefs()).toEqual({ dailyNew: DAILY_NEW_MAX })
    expect(DAILY_NEW_MIN).toBe(1)
  })

  it('重置之后服务端 settings 重新生效', () => {
    setPrefs({ examTrack: 'math3' })
    expect(getLocalPrefs().examTrack).toBe('math3')

    resetPrefs()
    expect(getLocalPrefs()).toEqual({})
    expect(window.localStorage.getItem(PREFS_KEY)).toBeNull()
  })
})

describe('三层合并：DEFAULT ← blob.settings ← localStorage', () => {
  it('本机没设过 ⇒ 用服务端 settings 的同名初始值', () => {
    const merged = mergePrefs({}, { examTrack: 'math3', examDate: '2027-12-20', dailyNew: 5, llm: {} })
    expect(merged).toEqual({
      examTrack: 'math3',
      examDate: '2027-12-20',
      dailyNew: 5,
      // settings 里没有这个键 ⇒ 落到默认值
      showKeyboardHints: true,
    })
  })

  it('本机设过 ⇒ 本机赢（这条错了就是"改了设置又变回去"）', () => {
    const merged = mergePrefs({ examTrack: 'math2' }, { examTrack: 'math3', examDate: '2027-12-20' })
    expect(merged.examTrack).toBe('math2')
    expect(merged.examDate).toBe('2027-12-20') // 没设过的那一键仍然回落
  })

  it('两层都脏 ⇒ 全部落到默认值，且绝不抛', () => {
    expect(mergePrefs(null, null)).toEqual(DEFAULT_PREFS)
    expect(mergePrefs('nope', [1, 2, 3])).toEqual(DEFAULT_PREFS)
    expect(coercePrefs({ examDate: '' })).toEqual({ examDate: '' }) // 空日期是"清空"，是合法值
  })
})

describe('usePrefs：在 Provider 外也能用（退化成只有本机）', () => {
  it('没有 BlobSyncProvider 时不抛，且本机值生效', () => {
    setPrefs({ examTrack: 'math3' })
    function Probe() {
      const prefs = usePrefs()
      return <span data-testid="probe">{prefs.examTrack}</span>
    }
    render(<Probe />)
    expect(screen.getByTestId('probe')).toHaveTextContent('math3')
  })

  it('订阅：同一标签页内改偏好，组件立刻看到新值', () => {
    function Probe() {
      const prefs = usePrefs()
      return <span data-testid="probe">{`${prefs.examTrack}/${prefs.dailyNew}`}</span>
    }
    render(<Probe />)
    expect(screen.getByTestId('probe')).toHaveTextContent('math1/2')

    act(() => {
      setPrefs({ dailyNew: 6 })
    })
    expect(screen.getByTestId('probe')).toHaveTextContent('math1/6')
  })
})

describe('examMatches：kp.exam → 考试范围', () => {
  it('`all` / 空 / null 一律全收（历史数据没这一列时不能把考点藏起来）', () => {
    expect(examMatches('all', 'math1')).toBe(true)
    expect(examMatches('all', 'math2')).toBe(true)
    expect(examMatches(null, 'math2')).toBe(true)
    expect(examMatches('', 'math3')).toBe(true)
  })

  it('逗号串按缩写匹配：`m1,m3` 对数学二不成立', () => {
    expect(examMatches('m1,m3', 'math1')).toBe(true)
    expect(examMatches('m1,m3', 'math2')).toBe(false)
    expect(examMatches('m1,m3', 'math3')).toBe(true)
    expect(examMatches('m1', 'math2')).toBe(false)
  })
})
