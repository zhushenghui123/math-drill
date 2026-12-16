/**
 * fixtures.ts —— 页面测试的**真实形状**数据（不是随手编的对象）。
 *
 * 形状一律对齐 `_question_json()` + `_daily_question_json()`（`bridge/api.py`）：
 * 少一个字段，页面就会渲染出 `undefined`，而测试却绿着 —— 那是最坏的假绿。
 */

import type { AnswerType, DailyQuestion, DailyResponse, PlanMeta } from '../api/types'
import { todayStr } from '../lib/dates'

/** 造一道题（`questions` 表行 + 该用户的作答状态）。 */
export function makeQuestion(
  over: Partial<DailyQuestion> & { id: string; answerType: AnswerType },
): DailyQuestion {
  return {
    kid: 'l1n1',
    type: 'blank',
    stem: '$\\begin{vmatrix} 1 & 2 \\\\ 3 & 4 \\end{vmatrix}$ 的值是？',
    options: null,
    source: 'smoke',
    difficulty: 2,
    difficultyBase: 2,
    difficultySource: 'agent',
    chapter: '第八章 行列式',
    subject: 'linear',
    kidTitle: '行列式的定义',
    done: false,
    wrong: false,
    planReason: null,
    answer: null,
    analysis: '按对角线法则展开即可。',
    ...over,
  }
}

/** 造 `GET /api/daily` 的响应。 */
export function makeDaily(
  questions: DailyQuestion[],
  plan: Partial<PlanMeta> = {},
): DailyResponse {
  const today = todayStr()
  return {
    server_version: 3,
    daily: null,
    plan: {
      active: false,
      day: today,
      revision: 0,
      count: questions.length,
      rationale: null,
      ...plan,
    },
    questions,
  }
}

/** 造 `GET /api/state` 的响应（`daily` 的日期是**今天**，避免触发跨天重建）。 */
export function makeBlob(
  quizIds: string[] = [],
  over: {
    daily?: Record<string, unknown>
    checkins?: Record<string, unknown>
    cards?: Record<string, unknown>
    cardDeck?: Record<string, unknown>
    settings?: Record<string, unknown>
  } = {},
) {
  return {
    server_version: 3,
    data: {
      daily: {
        date: todayStr(),
        reviewIds: [],
        newIds: [],
        quizIds,
        reviewDoneIds: [],
        newDoneIds: [],
        quizDoneIds: [],
        planRevision: 0,
        planActive: false,
        updated_at: 100,
        ...over.daily,
      },
      checkins: { updated_at: 100, ...over.checkins },
      cards: { updated_at: 100, ...over.cards },
      cardDeck: { updated_at: 100, ...over.cardDeck },
      settings: { updated_at: 100, examDate: '2027-12-20', ...over.settings },
    },
  }
}

// ---------------------------------------------------------------- Stage 3：题库 / 复习 / 知识树

import type {
  AgentNote,
  AttemptsResponse,
  KpItem,
  KpResponse,
  QbankAttempt,
  QbankDetailQuestion,
  QbankDetailResponse,
  QbankGroup,
  QbankItem,
  QbankListResponse,
  QbankSubject,
} from '../api/types'

/** 造一张题卡（`/m/qbank/list` 的 `items[]`，形状对齐 `modules/qbank/module.py::_list`）。 */
export function makeQbankItem(over: Partial<QbankItem> & { qid: string }): QbankItem {
  return {
    kid: 'l1n1',
    kidTitle: '行列式的定义',
    chapter: '第八章 行列式',
    subject: 'linear',
    done: false,
    wrong: false,
    type: 'blank',
    answerType: 'rational',
    difficulty: 2,
    difficultyBase: 2,
    difficultySource: 'question',
    difficultyReason: null,
    difficultyDay: null,
    stem: '第一题题干',
    attempts: 0,
    correct: 0,
    lastDay: null,
    hasNote: false,
    verify: 'auto_verified',
    source: 'smoke',
    ...over,
  }
}

function subjectOf(id: string): QbankSubject {
  return { id, total: 1, done: 0, mastered: 0, attempts: 0, coverage: 0, score: 0, accuracy: 0 }
}

/** 造 `/m/qbank/list` 的响应。`subjects`/`groups` 恒为全量（服务端契约）。 */
export function makeQbankList(
  items: QbankItem[],
  over: {
    subjects?: QbankSubject[]
    groups?: QbankGroup[]
    counts?: Partial<QbankListResponse['counts']>
  } = {},
): QbankListResponse {
  return {
    schemaVersion: 4,
    subjects: over.subjects ?? [subjectOf('calculus'), subjectOf('linear'), subjectOf('prob')],
    groups: over.groups ?? [
      {
        chapter: '第八章 行列式',
        subject: 'linear',
        total: items.length,
        done: 0,
        mastered: 0,
        coverage: 0,
        score: 0,
        accuracy: 0,
        attempts: 0,
        kids: [{ kid: 'l1n1', title: '行列式的定义', total: items.length }],
      },
    ],
    items,
    counts: { matched: items.length, returned: items.length, ...over.counts },
  }
}

/** 造一道详情题（`/m/qbank/detail` 的 `question`）。 */
export function makeQbankDetailQuestion(
  over: Partial<QbankDetailQuestion> & { qid: string },
): QbankDetailQuestion {
  return {
    kid: 'l1n1',
    kidTitle: '行列式的定义',
    chapter: '第八章 行列式',
    subject: 'linear',
    type: 'blank',
    answerType: 'rational',
    difficulty: 3,
    difficultyBase: 2,
    difficultySource: 'agent',
    difficultyReason: '需要先展开再比较，跳过了一步恒等变形',
    difficultyDay: '2026-12-01',
    stem: '题干：求 $\\begin{vmatrix} 1 & 2 \\\\ 3 & 4 \\end{vmatrix}$',
    options: null,
    source: 'smoke',
    verify: 'auto_verified',
    ...over,
  }
}

export function makeQbankDetail(
  question: QbankDetailQuestion,
  over: { attempts?: QbankAttempt[]; notes?: AgentNote[]; done?: boolean; correct?: boolean | null } = {},
): QbankDetailResponse {
  const attempts = over.attempts ?? []
  return {
    schemaVersion: 4,
    question,
    attempts,
    done: over.done ?? attempts.length > 0,
    correct: over.correct ?? null,
    notes: over.notes ?? [],
  }
}

/** 造 `/api/kp` 的响应（`items` 的顺序就是知识树顺序 —— 单测别再排序）。 */
export function makeKp(items: KpItem[]): KpResponse {
  return { schemaVersion: 2, items }
}

export function makeKpItem(over: Partial<KpItem> & { id: string }): KpItem {
  return { title: over.id, chapter: '第一章 函数、极限与连续', subject: 'calculus', exam: 'all', related: null, ...over }
}

/** 造 `/api/attempts` 的响应。 */
export function makeAttempts(over: Partial<AttemptsResponse> = {}): AttemptsResponse {
  return {
    schemaVersion: 3,
    window: { days: 30, since: 0 },
    totals: { n: 0, correct: 0, wrong: 0, pending: 0, accuracy: null },
    byKid: [],
    byDifficulty: [],
    recent: [],
    ...over,
  }
}
