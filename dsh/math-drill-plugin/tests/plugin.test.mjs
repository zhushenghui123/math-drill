/**
 * 桥接插件（宿主半边）的零依赖测试：`node --test dsh/math-drill-plugin/tests/`。
 *
 * 为什么用 `node --test` 而不是 vitest：本插件**没有任何第三方运行时依赖**，
 * 纯函数核（`src/summarize.js`）+ 内置 `fetch` + 内置 `node:http` 就够跑完整条链路。
 * 少一个 devDependency = 少一处会腐烂的地方。
 *
 * 覆盖的三件事：
 *  ① 凭据纪律（0600 校验、环境变量优先、**错误消息不含凭据值**）
 *  ② 只读客户端的 wire 行为（Bearer 头、401/429/5xx 映射、超时）
 *  ③ **红线护栏**：`/api/daily` 的 answer/analysis 不得进工具输出
 */

import assert from 'node:assert/strict'
import { chmodSync, mkdtempSync, rmSync, writeFileSync } from 'node:fs'
import { createServer } from 'node:http'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { after, before, describe, it } from 'node:test'

import { createMathDrillClient, MathDrillError, WRITE_METHOD_NAMES } from '../src/math-drill-api.js'
import { daysUntil, stripQuestionAnswers, summarizeDaily, summarizePick, summarizeProgress, summarizeStem } from '../src/summarize.js'
import { CredentialError, readCredential } from '../src/credential.js'
import { createToolClient } from '../src/index.js'

const CREDENTIAL = 'agent-credential-value-for-tests-0123456789'
/** 专门用来触发"慢上游"的第二个凭据（假上游据此延迟响应）。 */
const SLOW_CREDENTIAL = 'slow-credential-for-timeout-test'

/**
 * 抓住同步抛出的错误（`assert.throws` 不返回错误对象，而我们要**检查消息**）。
 * @param {() => unknown} fn
 * @returns {Error}
 */
function capture(fn) {
  try {
    fn()
  } catch (error) {
    return /** @type {Error} */ (error)
  }
  throw new Error('期望抛出错误，但没有')
}

/**
 * 抓住异步拒绝的错误。
 * @param {() => Promise<unknown>} fn
 * @returns {Promise<Error>}
 */
async function captureAsync(fn) {
  try {
    await fn()
  } catch (error) {
    return /** @type {Error} */ (error)
  }
  throw new Error('期望 reject，但没有')
}

/** 真实存在的题目形状（含答案 —— 就是要被剥掉的那两个字段）。 */
const QUESTION_WITH_ANSWER = {
  id: 'linalg.det.3x3.a',
  kid: 'c1n1',
  type: 'blank',
  difficulty: 2,
  stem: '计算三阶行列式 [[1,2,3],[4,5,6],[7,8,10]] 的值。',
  options: null,
  answer: '-3',
  analysis: '按第一行展开：1*(5*10-6*8)-2*(4*10-6*7)+3*(4*8-5*7) = -3。',
  // ADR-026：题单每题带的"它在哪、练没练过"
  subject: 'linear',
  chapter: '第一章 行列式',
  kidTitle: '行列式的性质与计算',
  difficultySource: 'agent',
  done: false,
  wrong: false,
}

/** `/m/qbank/list` 的一行候选（ADR-025）。**故意带 `stem`**：用例要证明它不进模型上下文。 */
const PICK_ITEM = {
  qid: 'lin.det.05ea473736a6',
  kid: 'l1n1',
  kidTitle: '行列式的性质与计算',
  chapter: '第八章 行列式',
  subject: 'linear',
  done: false,
  wrong: false,
  attempts: 0,
  correct: 0,
  difficulty: 2,
  difficultyBase: 1,
  difficultySource: 'agent',
  hasNote: false,
  verify: 'auto_verified',
  stem: '计算行列式 [[密封题面，断言不进上下文]] 的值。',
}

// ---------------------------------------------------------------- 假上游

/**
 * 只认 Bearer 的假 math-drill。
 *
 * ⚠️ 写面白名单（ADR-018）：**只放行** `POST /m/qbank/set_difficulty`；其余任何非 GET
 * 都记进 `writes` 并回 405 —— 测试据此证明"插件没有偷偷写别的东西"。
 */
function startFakeUpstream({ onWrite } = {}) {
  const writes = []
  const server = createServer((req, res) => {
    const auth = req.headers.authorization ?? ''
    if (auth === `Bearer ${SLOW_CREDENTIAL}`) {
      setTimeout(() => { res.writeHead(200, { 'content-type': 'application/json' }); res.end('{"server_version":1,"data":{}}') }, 400)
      return
    }
    if (auth !== `Bearer ${CREDENTIAL}`) {
      res.writeHead(401, { 'content-type': 'application/json' })
      res.end(JSON.stringify({ error: 'unauthorized' }))
      return
    }
    if (req.method !== 'GET') {
      if (req.method === 'POST' && req.url === '/m/coach/note') {
        let raw = ''
        req.on('data', (chunk) => { raw += chunk })
        req.on('end', () => {
          writes.push({ url: req.url, body: JSON.parse(raw || '{}') })
          res.writeHead(200, { 'content-type': 'application/json' })
          res.end(JSON.stringify({ ok: true, id: 7, qid: 'imp.x.s0001', kind: 'grade', user: 'owner' }))
        })
        return
      }
      if (req.method === 'POST' && req.url === '/m/qbank/set_difficulty') {
        let raw = ''
        req.on('data', (chunk) => { raw += chunk })
        req.on('end', () => {
          writes.push({ url: req.url, body: JSON.parse(raw || '{}') })
          res.writeHead(200, { 'content-type': 'application/json' })
          res.end(JSON.stringify({
            ok: true, id: 1, qid: 'lin.det.05ea473736a6', difficulty: 4,
            difficultySource: 'agent', difficultyBase: 3, day: '2026-09-21',
          }))
        })
        return
      }
      if (req.method === 'POST' && req.url === '/m/picker/plan_write') {
        let raw = ''
        req.on('data', (chunk) => { raw += chunk })
        req.on('end', () => {
          writes.push({ url: req.url, body: JSON.parse(raw || '{}') })
          res.writeHead(200, { 'content-type': 'application/json' })
          res.end(JSON.stringify({ ok: true, day: '2026-10-13', revision: 2, count: 2, cleared: false }))
        })
        return
      }
      onWrite?.(req.method, req.url)
      writes.push({ url: req.url, method: req.method })
      res.writeHead(405, { 'content-type': 'application/json' })
      res.end(JSON.stringify({ error: 'method_not_allowed' }))
      return
    }
    if (req.url === '/api/state') {
      res.writeHead(200, { 'content-type': 'application/json' })
      res.end(JSON.stringify({
        server_version: 7,
        data: { settings: { examTrack: 'math1', examDate: '2026-12-19' }, daily: null, checkins: {}, cards: {}, notes: {} },
      }))
      return
    }
    if (req.url === '/api/daily') {
      res.writeHead(200, { 'content-type': 'application/json' })
      res.end(JSON.stringify({
        server_version: 7,
        daily: { date: '2026-09-19' },
        questions: [QUESTION_WITH_ANSWER],
      }))
      return
    }
    if (req.url.startsWith('/m/qbank/list')) {
      res.writeHead(200, { 'content-type': 'application/json' })
      res.end(JSON.stringify({
        schemaVersion: 1,
        query: req.url.split('?')[1] ?? '',       // 回显查询串：让用例能断言"参数真的传出去了"
        subjects: [],
        groups: [],
        items: [PICK_ITEM],
        counts: { matched: 1, returned: 1 },
      }))
      return
    }
    if (req.url.startsWith('/m/qbank/stem')) {
      res.writeHead(200, { 'content-type': 'application/json' })
      res.end(JSON.stringify({
        schemaVersion: 1,
        query: req.url.split('?')[1] ?? '',
        qid: 'lin.det.a',
        subject: 'linear',
        chapter: '第一章 行列式',
        kid: 'l1n1',
        kidTitle: '行列式的性质与计算',
        type: 'blank',
        answerType: 'rational',
        difficulty: 3,
        difficultyBase: 2,
        difficultySource: 'agent',
        stem: String.raw`计算 $\begin{vmatrix}1&2\\3&4\end{vmatrix}$`,
        options: null,
        done: false,
        wrong: false,
        // ⚠️ 服务端结构上不会给这两个字段；这里**故意塞**，验插件不把它们带进模型上下文
        answer: '82',
        analysis: '这行解析绝不该出现在工具输出里',
      }))
      return
    }
    if (req.url === '/boom') {
      res.writeHead(500, { 'content-type': 'application/json' })
      res.end(JSON.stringify({ error: 'boom' }))
      return
    }
    if (req.url === '/slow') {
      setTimeout(() => { res.writeHead(200); res.end('{}') }, 500)
      return
    }
    res.writeHead(404, { 'content-type': 'application/json' })
    res.end(JSON.stringify({ error: 'not_found' }))
  })
  return new Promise((resolve) => {
    server.listen(0, '127.0.0.1', () => {
      resolve({ server, writes, baseUrl: `http://127.0.0.1:${server.address().port}` })
    })
  })
}

let upstream
before(async () => { upstream = await startFakeUpstream() })
after(() => { upstream?.server.close() })

// ---------------------------------------------------------------- ① 凭据纪律

describe('凭据纪律（ADR-015 决策 3 / 规格 §3.3）', () => {
  const dir = mkdtempSync(join(tmpdir(), 'math-drill-cred-'))
  after(() => { rmSync(dir, { recursive: true, force: true }) })

  it('0600 文件可读；环境变量优先于文件', () => {
    const path = join(dir, 'ok')
    writeFileSync(path, `${CREDENTIAL}\n`, { mode: 0o600 })
    chmodSync(path, 0o600)
    assert.equal(readCredential({ path }), CREDENTIAL, '文件里的凭据应原样读出（去尾部空白）')
    assert.equal(
      readCredential({ path, env: 'MATH_DRILL_AGENT_CREDENTIAL', environ: { MATH_DRILL_AGENT_CREDENTIAL: ' from-env ' } }),
      'from-env',
      '环境变量应优先于文件',
    )
  })

  it('0644 文件被拒，且错误消息里不含凭据值', () => {
    const path = join(dir, 'too-open')
    writeFileSync(path, `${CREDENTIAL}\n`, { mode: 0o644 })
    chmodSync(path, 0o644)
    const error = capture(() => readCredential({ path }))
    assert.ok(error instanceof CredentialError, '应为 CredentialError')
    assert.match(error.message, /权限过宽/)
    assert.equal(error.message.includes(CREDENTIAL), false, '凭据值绝不能出现在错误消息里')
  })

  it('空文件 / 不存在的文件 / 完全未配置 —— 都要报可操作的错', () => {
    const empty = join(dir, 'empty')
    writeFileSync(empty, '   \n', { mode: 0o600 })
    chmodSync(empty, 0o600)
    assert.match(capture(() => readCredential({ path: empty })).message, /为空/)
    assert.match(capture(() => readCredential({ path: join(dir, 'nope') })).message, /不存在/)
    assert.match(capture(() => readCredential({})).message, /未配置/)
  })
})

// ---------------------------------------------------------------- ② 只读客户端

describe('客户端：读方法若干 + **一个**写方法（ADR-015 决策 5 被 ADR-018 收窄）', () => {
  const client = (overrides = {}) => createMathDrillClient({
    baseUrl: upstream.baseUrl, credential: CREDENTIAL, timeoutMs: 200, ...overrides,
  })

  it('两个方法都是 GET，且都带 Bearer 头', async () => {
    const state = await client().state()
    assert.equal(state.server_version, 7)
    const daily = await client().daily()
    assert.equal(daily.questions.length, 1)
  })

  it('写方法集合 = 白名单（想加写方法必须先立 ADR，这里会当场红）', () => {
    const methods = Object.keys(client()).sort()
    assert.deepEqual(methods, ['attempts', 'daily', 'kp', 'qbankList', 'qbankStem', 'setDifficulty',
                               'state', 'writeNote', 'writePlan'])
    assert.deepEqual(WRITE_METHOD_NAMES, ['setDifficulty', 'writeNote', 'writePlan'],
                     'ADR-018/023/027：写面从"结构性没有"降级为"可枚举"，这个常量就是新护栏')
  })

  it('qbankStem 逐题取：一次一个 qid，只走 GET /m/qbank/stem（ADR-032）', async () => {
    const out = await client().qbankStem('lin.det.a')
    assert.equal(out.query, 'qid=lin.det.a', '题号必须原样进查询串（且只有它）')
    assert.equal(out.qid, 'lin.det.a')
  })

  it('summarizeStem 把题面原样给出，但**上游硬塞的 answer/analysis 一个字都不带**', () => {
    const payload = {
      qid: 'lin.det.a', subject: 'linear', chapter: '第一章 行列式',
      kidTitle: '行列式的性质与计算', type: 'blank', answerType: 'rational',
      difficulty: 3, difficultySource: 'agent',
      stem: String.raw`计算 $\begin{vmatrix}1&2\\3&4\end{vmatrix}$`,
      done: false, wrong: false,
      answer: '82', analysis: '这行解析绝不该出现在工具输出里',
    }
    const text = summarizeStem(payload)
    assert.match(text, /\\begin\{vmatrix\}/, '题面必须原样（LaTeX 源码，不转义不截断）')
    assert.doesNotMatch(text, /82/, '答案不能出现')
    assert.doesNotMatch(text, /这行解析绝不该出现/, '解析不能出现')
    assert.match(text, /没有答案、没有解析/)
    assert.equal(summarizeStem({}), '没拿到题面（响应里没有 qid）—— 先用 math_drill_pick / math_drill_today 确认题号再取。')
  })

  it('qbankList 走 GET + Bearer，筛选项拼进查询串（空值不传，ADR-025）', async () => {
    const out = await client().qbankList({
      subject: 'linear', done: false, difficulty: 2, exclude_qids: 'a,b',
      learned: undefined, limit: 5,
    })
    assert.equal(out.counts.matched, 1)
    assert.match(out.query, /subject=linear/)
    assert.match(out.query, /done=false/, 'false 必须真的传出去（不能因为假值被过滤掉）')
    assert.match(out.query, /difficulty=2/)
    assert.match(out.query, /exclude_qids=a%2Cb/)
    assert.match(out.query, /limit=5/)
    assert.doesNotMatch(out.query, /learned/, '空值键不传：服务端把空串当"不过滤"，传了等于没传')
  })

  it('setDifficulty 走 POST + Bearer + JSON，且带上 src=dsh', async () => {
    const before = upstream.writes.length
    const out = await client().setDifficulty('lin.det.05ea473736a6', 4, '要先配方')
    assert.equal(out.difficulty, 4)
    const sent = upstream.writes.slice(before)
    assert.equal(sent.length, 1, '只发一次请求')
    assert.equal(sent[0].url, '/m/qbank/set_difficulty')
    assert.deepEqual(sent[0].body, {
      qid: 'lin.det.05ea473736a6', difficulty: 4, reason: '要先配方', src: 'dsh',
    })
  })

  it('writeNote 走 POST /m/coach/note，且带上 src=dsh（ADR-023 的第二个写方法）', async () => {
    const before = upstream.writes.length
    const out = await client().writeNote('imp.x.s0001', 'grade', '思路对，漏判别式', '第 3 步', 12)
    assert.equal(out.id, 7)
    const sent = upstream.writes.slice(before)
    assert.equal(sent.length, 1, '只发一次请求')
    assert.equal(sent[0].url, '/m/coach/note')
    assert.deepEqual(sent[0].body, {
      qid: 'imp.x.s0001', kind: 'grade', summary: '思路对，漏判别式',
      reason: '第 3 步', attempt_id: 12, src: 'dsh',
    })
  })

  it('writePlan 走 POST /m/picker/plan_write，带上 items/rationale/src（ADR-027 的第三个写方法）', async () => {
    const before = upstream.writes.length
    const out = await client().writePlan([{ qid: 'lin.det.a', reason: '先补底' }, 'lin.det.b'], '今天补行列式')
    assert.equal(out.revision, 2)
    const sent = upstream.writes.slice(before)
    assert.equal(sent.length, 1, '只发一次请求')
    assert.equal(sent[0].url, '/m/picker/plan_write')
    assert.deepEqual(sent[0].body, {
      items: [{ qid: 'lin.det.a', reason: '先补底' }, 'lin.det.b'],
      rationale: '今天补行列式', src: 'dsh',
    })
  })

  it('401/非 200 都映射成 MathDrillError，且消息里没有凭据', async () => {
    const bad = client({ credential: 'wrong-credential' })
    const unauthorized = await captureAsync(() => bad.state())
    assert.ok(unauthorized instanceof MathDrillError, '应为 MathDrillError')
    assert.match(unauthorized.message, /401/)
    assert.equal(unauthorized.message.includes('wrong-credential'), false)
    const notOk = await captureAsync(() => createMathDrillClient({
      baseUrl: `${upstream.baseUrl}/boom`, credential: CREDENTIAL, timeoutMs: 200,
    }).state())
    assert.ok(notOk instanceof MathDrillError, '非 200 应为 MathDrillError')
    assert.match(notOk.message, /500|404/)
  })

  it('超时是错误而不是挂死', async () => {
    const slow = createMathDrillClient({ baseUrl: upstream.baseUrl, credential: SLOW_CREDENTIAL, timeoutMs: 50 })
    const error = await captureAsync(() => slow.state())
    assert.ok(error instanceof MathDrillError, '超时也应是 MathDrillError')
    assert.match(error.message, /超时/)
  })
})

// ---------------------------------------------------------------- ③ 红线护栏

describe('红线：答案不进模型上下文（ADR-013 定位 / ADR-015 决策 5）', () => {
  it('stripQuestionAnswers 去掉 answer 与 analysis，其余原样', () => {
    const stripped = stripQuestionAnswers(QUESTION_WITH_ANSWER)
    assert.equal('answer' in stripped, false)
    assert.equal('analysis' in stripped, false)
    assert.equal(stripped.id, QUESTION_WITH_ANSWER.id)
    assert.equal(stripped.stem, QUESTION_WITH_ANSWER.stem)
  })

  it('summarizeDaily 只回**数据**（数量/考点/难度/题型/题号），连题面都不回', () => {
    const text = summarizeDaily({ server_version: 7, daily: {}, questions: [QUESTION_WITH_ANSWER] })
    assert.match(text, /1 题/)
    assert.match(text, /考点：c1n1×1/)
    assert.match(text, /难度：2×1/)
    assert.match(text, /题型：blank×1/)
    assert.match(text, /linalg\.det\.3x3\.a/, '题号要给出（agent 据此指路）')
    assert.match(text, /线性代数 · 第一章 行列式/, '科目+章要给（ADR-026：agent 靠它分堆）')
    assert.match(text, /行列式的性质与计算/, '考点要给人话，不给 kid 码')
    assert.match(text, /难度 2（agent 评）；未做/, '每题都要有难度（含来源）与作答状态')
    assert.equal(text.includes('三阶行列式'), false, '题面不进 DSH（决策人 2026-09-20 校正方向）')
    assert.equal(text.includes(QUESTION_WITH_ANSWER.answer), false, '答案不得进上下文')
    assert.equal(text.includes('按第一行展开'), false, '解析不得进上下文')
  })

  it('summarizeDaily：老服务端（没有新字段）也不崩，退化成 kid 码与"难度没标"', () => {
    const legacy = { ...QUESTION_WITH_ANSWER }
    delete legacy.subject
    delete legacy.chapter
    delete legacy.kidTitle
    delete legacy.done
    delete legacy.wrong
    const text = summarizeDaily({ server_version: 7, daily: {}, questions: [legacy] })
    assert.match(text, /c1n1/, '没了 chapter/kidTitle 就退回 kid 码')
    assert.match(text, /难度 2/)
    assert.equal(text.includes('未做'), false, '没有 done 字段时不编造作答状态')
  })

  it('summarizeDaily 空题库时给一句可读的说明', () => {
    assert.match(summarizeDaily({ questions: [] }), /没有出题/)
  })

  it('summarizePick 只回元数据：题面（stem）不进上下文，难度没标的题要说清（ADR-025）', () => {
    const text = summarizePick({
      items: [PICK_ITEM],
      counts: { matched: 1, returned: 1, difficultyUnrated: 3 },
    }, { subject: 'linear', difficulty: 2 })
    assert.match(text, /lin\.det\.05ea473736a6/, '题号要给（它是控制台的身份证）')
    assert.match(text, /难度 2（agent 评）/)
    assert.match(text, /第八章 行列式/)
    assert.match(text, /另有 3 题\*\*没标难度\*\*/, '无难度的题要单独报数，否则"筛出 0 题"无法解释')
    assert.doesNotMatch(text, /密封题面/, '红线：题面不进模型上下文')
    assert.doesNotMatch(text, /\[\[/, '连题面里的矩阵写法都不该出现')
  })

  it('summarizePick 空结果时给的是"怎么放宽"而不是留白', () => {
    const text = summarizePick({ items: [], counts: { matched: 0, returned: 0 } }, { learned: true })
    assert.match(text, /一道都没有/)
    assert.match(text, /learned/)
  })

  it('summarizeProgress 汇总轨道/天数/今日完成度/打卡', () => {
    const now = new Date('2026-09-19T10:00:00')
    const text = summarizeProgress({
      server_version: 7,
      data: {
        settings: { examTrack: 'math1', examDate: '2026-12-19' },
        daily: { date: '2026-09-19', reviewIds: ['a', 'b'], reviewDoneIds: ['a'], newIds: ['c'], newDoneIds: [], quizIds: [], quizDoneIds: [] },
        checkins: { '2026-09-19': { minutes: 32, tasksDone: false } },
        cards: { c1: {}, c2: {} },
        notes: { n1: {} },
      },
    }, now)
    assert.match(text, /数学一/)
    assert.match(text, /还有 91 天/)
    assert.match(text, /复习 1\/2/)
    assert.match(text, /32 分钟/)
    assert.match(text, /知识卡片：2 张/)
    assert.equal(text.includes('answer'), false)
  })

  it('daysUntil 对空值/坏值返回 null', () => {
    assert.equal(daysUntil('', new Date()), null)
    assert.equal(daysUntil('not-a-date', new Date()), null)
    assert.equal(daysUntil('2026-09-20', new Date('2026-09-19T23:59:00')), 1)
  })
})

// ---------------------------------------------------------------- ⑥ 门面接缝（护栏）

/**
 * 「工厂有、门面没有」是本仓库**复发过两次**的缺陷（2026-10-11 的
 * `attempts`/`writeNote` 出生即坏 20 天；2026-11-11 的 `qbankStem` 又是一次，
 * 表现是运行期 `client.qbankStem is not a function`）。
 *
 * 成因是结构性的：`createToolClient()` 是**手写**门面（明文禁止改成生成式，
 * 为的是保住 ADR 注释），所以每加一个工厂方法就得记得手抄一行。
 * 这个用例把「记得手抄」变成机器守着的条件 —— 少一个方法，这里当场红。
 */
describe('门面接缝：createToolClient 必须与 createMathDrillClient 同形', () => {
  it('工厂的每个方法，门面都得有（少一个 = 那个工具出生即坏）', () => {
    const factory = Object.keys(createMathDrillClient({
      baseUrl: 'http://127.0.0.1:1', credential: CREDENTIAL, timeoutMs: 1,
    })).sort()
    const facade = Object.keys(createToolClient({
      baseUrl: 'http://127.0.0.1:1',
      credentialPath: '/nonexistent/agent-credential',
      credentialEnv: '',
      timeoutMs: 1,
    })).sort()
    const missing = factory.filter((name) => !facade.includes(name))
    assert.deepEqual(missing, [],
                     '门面缺方法：工具会注册成功、一调用就 "is not a function"（ADR-032 事故原样）')
    assert.deepEqual(facade.filter((name) => !factory.includes(name)), [],
                     '门面多出工厂没有的方法 = 另一半的同型缺陷')
  })
})
