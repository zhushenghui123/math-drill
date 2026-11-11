/**
 * 纯函数核：把 math-drill 的响应压成给模型看的短文本。
 *
 * **为什么单独一个模块**：这里没有一行 harness 依赖 ⇒ 可以在仓库内用 `node --test`
 * 直接跑（不需要先装进 DSH profile）。红线（**答案不进模型上下文**）的机械护栏就落在这里。
 *
 * @module @math-drill/dsh-plugin/summarize
 */

const TRACK_NAMES = { math1: '数学一', math2: '数学二', math3: '数学三' }

/** 学科 id → 中文名（ADR-026：agent 认科目靠它，不靠题号前缀猜）。 */
const SUBJECT_NAMES = { calculus: '高等数学', linear: '线性代数', prob: '概率论与数理统计' }

/** 难度的三条来源（ADR-018）→ 人话。题单与题库筛选共用同一套措辞。 */
const DIFF_SOURCE = { agent: 'agent 评', question: '题库原生', none: '没标' }

/**
 * 剥掉题目里的答案与解析（红线：agent 在讲解侧，不在答案侧）。
 *
 * `/api/daily` 的响应带着 `answer`/`analysis`（服务端为前端判分准备的），
 * 若原样进上下文，agent 就有能力直接报答案 —— 那不是"讲解侧"。
 *
 * @param {Record<string, unknown>} question - 题目对象。
 * @returns {Record<string, unknown>} 不含 `answer` / `analysis` 的副本。
 */
export function stripQuestionAnswers(question) {
  const { answer: _answer, analysis: _analysis, ...rest } = question ?? {}
  return rest
}

/**
 * 距目标日期还有几天（非法/空值返回 null）。
 *
 * @param {unknown} dateText - `YYYY-MM-DD`。
 * @param {Date} [now] - 注入"今天"（测试用）。
 * @returns {number | null}
 */
export function daysUntil(dateText, now = new Date()) {
  if (typeof dateText !== 'string' || dateText === '') return null
  const target = Date.parse(`${dateText}T00:00:00`)
  if (Number.isNaN(target)) return null
  const midnight = new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime()
  return Math.round((target - midnight) / 86_400_000)
}

/** 数组长度（非数组算 0）。 */
const countOf = (value) => (Array.isArray(value) ? value.length : 0)

/**
 * `/api/state` 的 blob → 短文本。
 *
 * @param {Record<string, any>} blob - `{ server_version, data }`。
 * @param {Date} [now] - 注入"今天"（测试用）。
 * @returns {string}
 */
export function summarizeProgress(blob, now = new Date()) {
  const data = blob?.data ?? {}
  const settings = data.settings ?? {}
  const daily = data.daily ?? null
  const checkins = data.checkins ?? {}
  const today = `${now.getFullYear()}-${String(now.getMonth() + 1).padStart(2, '0')}-${String(now.getDate()).padStart(2, '0')}`
  const checkin = checkins[today] ?? null

  const lines = [
    `math-drill 进度（server_version=${blob?.server_version ?? 0}）`,
    `轨道：${TRACK_NAMES[settings.examTrack] ?? settings.examTrack ?? '未设置'}`,
  ]
  if (settings.examDate) {
    const days = daysUntil(settings.examDate, now)
    lines.push(`目标考试：${settings.examDate}${days === null ? '' : `（还有 ${days} 天）`}`)
  }
  if (daily) {
    lines.push(
      `今日题单（${daily.date}）：复习 ${countOf(daily.reviewDoneIds)}/${countOf(daily.reviewIds)}，`
      + `新学 ${countOf(daily.newDoneIds)}/${countOf(daily.newIds)}，`
      + `小测 ${countOf(daily.quizDoneIds)}/${countOf(daily.quizIds)}`,
    )
  } else {
    lines.push('今日题单：还没有（网页端今天还没打开过）')
  }
  lines.push(`打卡：${checkin ? `${checkin.minutes ?? 0} 分钟${checkin.tasksDone ? '，任务已完成' : ''}` : '今天还没打卡'}`)
  lines.push(`知识卡片：${Object.keys(data.cards ?? {}).length} 张；笔记：${Object.keys(data.notes ?? {}).length} 条`)
  lines.push('（本工具只读；作答与判分在网页端，agent 不参与判定链路）')
  return lines.join('\n')
}

export function summarizeDaily(payload) {
  const questions = Array.isArray(payload?.questions) ? payload.questions : []
  if (questions.length === 0) return '今天服务端没有出题（题库为空，或还没灌库）。'
  // ⚠️ 方向校正（2026-09-20 决策人）：**DSH 不是题目的第二展示面** —— 题目/做题/解析都在研数控制台。
  // 所以这里**只回数据**（数量 / 考点 / 难度分布 / 题号 / 题型），**不回题面**：
  // agent 拿这些数据就够用来"陪你复盘、点出薄弱考点"，要看题请回控制台。
  const kids = new Map()
  const difficulties = new Map()
  const types = new Map()
  for (const raw of questions) {
    const q = stripQuestionAnswers(raw)
    const kid = String(q.kid ?? '（未标注考点）')
    kids.set(kid, (kids.get(kid) ?? 0) + 1)
    const difficulty = String(q.difficulty ?? '?')
    difficulties.set(difficulty, (difficulties.get(difficulty) ?? 0) + 1)
    const type = String(q.type ?? '?')
    types.set(type, (types.get(type) ?? 0) + 1)
  }
  const fmt = (map) => [...map.entries()].map(([key, count]) => `${key}×${count}`).join('、')
  const lines = [
    `今日题单（server_version=${payload?.server_version ?? 0}）：**${questions.length} 题**`,
    `· 考点：${fmt(kids)}`,
    `· 难度：${fmt(difficulties)}`,
    `· 题型：${fmt(types)}`,
    `· 题号：${questions.map((q) => String(q?.id ?? '?')).join('、')}`,
  ]
  // ADR-026：**逐题**带上"在哪 + 练没练过"。以前只有 kid 码与题号 ⇒ agent 分不出科目/章，
  // 实测它按题号前缀猜科目还猜错了（`imp.jmdw-gailv.*` 是来源书的 slug，不是科目）。
  lines.push('· 逐题（科目 · 章 ｜ 考点 ｜ 难度 ｜ 作答状态）：')
  for (const raw of questions) {
    const q = stripQuestionAnswers(raw)
    const place = [SUBJECT_NAMES[q.subject] ?? q.subject, q.chapter].filter(Boolean).join(' · ')
    const kid = q.kidTitle ? String(q.kidTitle) : String(q.kid ?? '（未标注考点）')
    const difficulty = q.difficulty === null || q.difficulty === undefined
      ? '难度没标'
      : `难度 ${q.difficulty}${DIFF_SOURCE[q.difficultySource] ? `（${DIFF_SOURCE[q.difficultySource]}）` : ''}`
    const state = q.done === undefined ? '' : (q.done ? (q.wrong ? '；做过、从没做对过' : '；做过') : '；未做')
    lines.push(`  - ${q.id} ｜ ${place || '（未归类）'} ｜ ${kid} ｜ ${difficulty}${state}`)
  }
  lines.push('（**题面与答案都不在本输出内**：看题、做题、判分都在研数控制台；这里只提供"该练什么"的数据。）')
  return lines.join('\n')
}

/**
 * `/api/attempts` + `/api/kp` → 复盘文本（agent 用；**不含题面与答案**）。
 *
 * 为什么要 kp：`attempts` 里只有 `kid`（`l1n1` 这种）——没有目录，agent 只能说
 * "你在 l1n1 上错得多"，说不出人话（评审第四轮：kp 是 attempts 的**依赖**，不是偏好）。
 *
 * @param {Record<string, any>} attempts - `/api/attempts` 的响应。
 * @param {Record<string, any>} kp - `/api/kp` 的响应。
 * @returns {string} 给模型看的短文本。
 */
export function summarizeReview(attempts, kp) {
  const titles = new Map((kp?.items ?? []).map((item) => [String(item.id), String(item.title ?? item.id)]))
  const totals = attempts?.totals ?? {}
  const days = attempts?.window?.days ?? '?'
  if (!totals.n) return `近 ${days} 天没有做题记录（或者还没点开学控制台）。`
  const lines = [
    `近 ${days} 天：做 ${totals.n} 题，对 ${totals.correct}、错 ${totals.wrong}`
    + `（正确率 ${totals.accuracy === null || totals.accuracy === undefined ? '—' : Math.round(totals.accuracy * 100) + '%'}）`,
  ]
  const weak = (attempts.byKid ?? []).filter((row) => row.wrong > 0).slice(0, 3)
  if (weak.length > 0) {
    lines.push('最该复习的考点：' + weak.map((row) =>
      `${titles.get(String(row.kid)) ?? row.kid}（错 ${row.wrong}/${row.n}）`).join('、'))
  }
  const recentWrong = (attempts.recent ?? []).filter((row) => row.correct === false).slice(-5)
  if (recentWrong.length > 0) {
    lines.push('最近的错题：' + recentWrong.map((row) =>
      `${row.day} ${titles.get(String(row.kid)) ?? row.kid} [${row.qid}]`).join('；'))
  }
  lines.push('（题面与答案不在本输出内：看题、改错、判分都在研数控制台；这里只给"该补哪儿"的线索。）')
  return lines.join('\n')
}

/**
 * `/m/qbank/list` 的返回 → **给模型看的候选清单**（ADR-025：agent 排题的"眼睛"）。
 *
 * ⚠️ **题面（`stem`）不进上下文**：本函数只取元数据字段。服务端本来就不回 answer/analysis
 * （`core/store.py` 的列白名单），这里是第二道 —— **连题干都不给**：agent 在讲解侧，
 * 要看某道题就让用户把题面贴过来，或让他在控制台打开 `#/q/<题号>`。
 *
 * @param {Record<string, any>} payload - `/m/qbank/list` 的响应。
 * @param {Record<string, unknown>} [filters] - 本次实际用的筛选（只为在输出里写清条件）。
 * @returns {string}
 */
export function summarizePick(payload, filters = {}) {
  const items = Array.isArray(payload?.items) ? payload.items : []
  const counts = payload?.counts ?? {}
  const shown = Object.entries(filters)
    .filter(([, value]) => value !== undefined && value !== null && value !== '')
    .map(([key, value]) => `${key}=${Array.isArray(value) ? value.join(',') : value}`)
  const lines = ['研数题库筛选（只读；题面与答案按设计不出控制台）']
  if (shown.length > 0) lines.push(`条件：${shown.join(' · ')}`)
  lines.push(`命中 ${counts.matched ?? items.length} 题，本页 ${counts.returned ?? items.length} 题`
    + (counts.difficultyUnrated === undefined
      ? ''
      : `（另有 ${counts.difficultyUnrated} 题**没标难度**，它们永远进不了难度筛选）`))
  if (items.length === 0) {
    lines.push('一道都没有 —— 先放宽条件（去掉 learned / done / difficulty）再试；'
      + '若始终为空，可能是这个章还没提炼出题。')
  }
  for (const item of items) {
    const flags = [
      item.done ? '做过' : '未做',
      item.wrong ? '从没做对过' : null,
      item.hasNote ? '有复盘' : null,
      item.verify === 'unverified' ? '未审核（不能练）' : null,
    ].filter(Boolean)
    const difficulty = item.difficulty === null || item.difficulty === undefined
      ? '难度没标'
      : `难度 ${item.difficulty}（${DIFF_SOURCE[item.difficultySource] ?? item.difficultySource}）`
    lines.push(`- ${item.qid} ｜ ${item.chapter ?? '未归类'} ｜ ${item.kidTitle ?? item.kid} ｜ `
      + `${difficulty} ｜ ${flags.join('、')}`
      + (item.attempts ? ` ｜ 做过 ${item.attempts} 次（对 ${item.correct ?? 0}）` : ''))
  }
  lines.push('题号（qid）是控制台的身份证：排完让用户在控制台按章找；写复盘/难度也用它。'
    + '控制台当天的题单仍由控制台自己排（写题单接口尚未立项）。')
  return lines.join('\n')
}

/**
 * ADR-032：**单题题面**。agent 讲题的眼睛 —— 只有题干，没有答案。
 *
 * 三条不变式（与 `modules/qbank/module.py` 的 `_stem` 一一对应，改一边就要想另一边）：
 *   ① 一次一题：接口形状只收一个 qid（批量在服务端就 400），这里也不拼循环；
 *   ② 不含答案：`answer`/`analysis` 在服务端的列白名单里**根本不存在**；本函数也**逐字段取**、
 *      不做 `{...payload}` 展开 —— 万一上游哪天塞进来，这里也不会把它带进模型上下文；
 *   ③ 原样输出 `stem`：不转义、不截断、不包代码围栏 —— 模型要读的是条件原文。
 *      ⚠️ **但别假设带定界符**（2026-11-12 实测更正）：语料 6120 题里只有 70 题（1.1%）含 `$`，
 *      907 题（15%）含 LaTeX 反斜杠命令，绝大多数是**裸源码与中文混排**（`F_{1}(x)`、`\begin{vmatrix}`）。
 *      源头解析器（ADR-021 前的 OCR/解析产物）没做定界，本接口也不替它猜 —— 边界判断留给读者。
 *
 * @param {object} payload - `GET /m/qbank/stem` 的响应。
 * @returns {string} 给模型看的短文本（题面全文 + 一行元数据）。
 */
export function summarizeStem(payload) {
  const q = payload ?? {}
  if (!q.qid) {
    return '没拿到题面（响应里没有 qid）—— 先用 math_drill_pick / math_drill_today 确认题号再取。'
  }
  const difficulty = q.difficulty === null || q.difficulty === undefined
    ? '难度没标'
    : `难度 ${q.difficulty}（${DIFF_SOURCE[q.difficultySource] ?? q.difficultySource}）`
  const state = [q.done ? '做过' : '未做', q.wrong ? '从没做对过' : null].filter(Boolean).join('、')
  const lines = [
    `题面｜${SUBJECT_NAMES[q.subject] ?? q.subject ?? '未知科目'} · ${q.chapter ?? '未归类'} ｜ `
      + `${q.kidTitle ?? q.kid ?? '考点未知'} ｜ ${difficulty} ｜ ${state}`,
    `题号 ${q.qid} ｜ 题型 ${q.type ?? '未知'}${q.answerType ? `（${q.answerType}）` : ''}`,
    '',
    '— 题干（LaTeX 源码原样；**多数不带定界符**，公式与中文混排，边界要自己判断）—',
    String(q.stem ?? ''),
  ]
  const options = q.options
  const hasOptions = options !== undefined && options !== null && options !== ''
    && !(Array.isArray(options) && options.length === 0)
  if (hasOptions) {
    lines.push('', '— 选项 —', typeof options === 'string' ? options : JSON.stringify(options))
  }
  lines.push('', '只给了题面：**没有答案、没有解析**（设计如此）。讲题按用户的步骤走，别猜结果。')
  return lines.join('\n')
}
