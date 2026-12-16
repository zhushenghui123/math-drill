/**
 * labels —— 题目形态的人话映射。
 *
 * 为什么要单测：题库里 `type` 的取值是**数据侧**决定的（`split_question_types.py` 会写
 * `proof`），`switch` 少一档时界面静默回落到「题目」—— 看起来没错，但用户分不清
 * 这是证明题还是题型没标注（2026-12-16 外审第 2 轮实测：162 道证明题全显示「题目」）。
 */

import { describe, expect, it } from 'vitest'
import { questionTypeLabel } from '../lib/labels'

describe('questionTypeLabel', () => {
  it('四种形态都有人话', () => {
    expect(questionTypeLabel('choice')).toBe('选择题')
    expect(questionTypeLabel('blank')).toBe('填空题')
    expect(questionTypeLabel('solution')).toBe('解答题')
    expect(questionTypeLabel('proof')).toBe('证明题')
  })

  it('未知/空 ⇒ 兜底「题目」（不抛，不显示 null）', () => {
    expect(questionTypeLabel(null)).toBe('题目')
    expect(questionTypeLabel(undefined)).toBe('题目')
    expect(questionTypeLabel('whatever')).toBe('题目')
  })
})
