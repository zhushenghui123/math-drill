/**
 * agent 面向的**只读**工具（ADR-015 决策 1/5）—— 接线层。
 *
 * 两条红线在代码里落地，不靠自觉：
 *  ① **答案不进上下文**：见 `summarize.js` 的 `stripQuestionAnswers`
 *     （agent 在讲解侧，不在答案侧：ADR-013 的定位 + ADR-015 决策 5）；
 *  ② **凭据不进输出**：见 `credential.js`（不落日志、不回显）。
 *
 * 纯函数在 `summarize.js`（无 harness 依赖 ⇒ 仓库内可直接跑测试）；
 * 本模块只做 `defineTool` 包装。
 *
 * @module @math-drill/dsh-plugin/tools
 */

import { defineTool } from '@deepseek-ai/dsh-tools'
import { summarizeDaily, summarizePick, summarizeProgress, summarizeReview, summarizeStem } from './summarize.js'

/** 本插件注册的工具名（顺序即呈现顺序）。 */
export const MATH_DRILL_TOOL_NAMES = [
  'math_drill_progress', 'math_drill_today', 'math_drill_review', 'math_drill_pick',
  // ADR-032：讲题的眼睛 —— 单题题面（只读、一次一题、结构上没有答案）
  'math_drill_stem',
  'math_drill_set_difficulty', 'math_drill_write_review', 'math_drill_write_plan',
]

/**
 * 其中**会改变服务端状态**的工具名 —— 白名单真值（ADR-018 代价 2）。
 *
 * ⚠️ 这两个常量是配套的：写面从「结构性没有」降级成「可枚举」以后，**这个数组就是新的护栏**。
 * 2026-10-08 加了第二个：`math_drill_write_review`（ADR-023 —— agent 复盘/评分写回）；
 * 2026-10-13 加了第三个：`math_drill_write_plan`（ADR-027 —— **今天这份题单**，幂等替换）。
 * 想加第四个 = 先立 ADR。
 */
export const MATH_DRILL_WRITE_TOOL_NAMES = [
  'math_drill_set_difficulty', 'math_drill_write_review', 'math_drill_write_plan',
]

/** 统一文本输出契约（沿用 bridge-browser 同款：一个 `{ text }` 对象 = 一个文本块）。 */
const TEXT_OUTPUT = {
  schema: {
    type: 'object',
    additionalProperties: false,
    properties: { text: { type: 'string', required: true } },
  },
  render: (_args, value) => [{ type: 'text', text: String(/** @type {{text?: unknown}} */ (value)?.text ?? '') }],
}

/**
 * 造两个只读工具定义（调用方用 `ctx.tools.register` 注册）。
 *
 * @param {object} options
 * @param {object} options.client - 服务客户端（读方法 + 白名单里的写方法）。
 * @returns {import('@deepseek-ai/dsh-tools').ToolDefinition[]}
 */
export function createMathDrillTools({ client }) {
  const progress = defineTool({
    name: 'math_drill_progress',
    description:
      '读取考研数学练题系统的进度：考试轨道、目标考试日期与剩余天数、今日题单完成情况、'
      + '打卡与知识卡片数。只读；不参与判分。用于回答"我学到哪了/今天还差什么"这类问题。',
    parameters: {},
    output: TEXT_OUTPUT,
    async execute() {
      return { text: summarizeProgress(await client.state()) }
    },
    presentCall: () => ({ title: '读取考研数学进度', kind: 'read' }),
  })

  const today = defineTool({
    name: 'math_drill_today',
    description:
      '读取考研数学**今天该练什么**的清单数据：题数、考点分布、难度分布、题型分布、题号。'
      + '**不回题面、不回答案** —— 看题/做题/判分都在研数控制台，本工具只提供"该练什么"的数据，'
      + '用于陪用户复盘、点出薄弱考点。',
    parameters: {},
    output: TEXT_OUTPUT,
    async execute() {
      return { text: summarizeDaily(await client.daily()) }
    },
    presentCall: () => ({ title: '读取今日题单', kind: 'read' }),
  })

  const review = defineTool({
    name: 'math_drill_review',
    description:
      '复盘考研数学最近一段时间的做题表现：题数/对错/正确率、**最该复习的考点**（用知识点目录把 kid 翻成人话）、'
      + '最近的错题清单（日期 + 考点 + 题号）。**不回题面与答案** —— 看题/改错/判分都在研数控制台。',
    parameters: {
      days: { type: 'number', description: '回看天数（默认 30，1–365）。' },
    },
    output: TEXT_OUTPUT,
    async execute(args) {
      const days = Math.max(1, Math.min(365, Number(args?.days ?? 30) || 30))
      const [attempts, kp] = await Promise.all([client.attempts(days), client.kp()])
      return { text: summarizeReview(attempts, kp) }
    },
    presentCall: () => ({ title: '复盘考研数学', kind: 'read' }),
  })

  // ADR-025：agent 排题的"眼睛" —— 只读筛题库。**只给元数据，题面/答案仍不出控制台。**
  const pick = defineTool({
    name: 'math_drill_pick',
    description:
      '按条件**筛研数题库**（只读）：科目 / 章（题目类型）/ 考点 / 作答状态（未做、做错）/ 难度 / '
      + '排重名单 / 只看"我学过的章"。用于"按你现在的进度从题库里挑几道"这类**排题**场景。'
      + '**只回元数据（题号、章、考点、难度、作答状态），不回题面、不回答案** —— 看题/做题/判分都在控制台。'
      + '**默认只要"能练的"**（`practiceable`，默认 true）—— 题库里大半语料题是"未审核、不能练"，'
      + '它们看得见但练不了，默认不给你，免得候选里一堆废的；想连它们一起看就显式传 false。'
      + '⚠️ 这里筛出来的只是**候选**：控制台当天的题单仍由控制台自己排（写题单接口尚未立项），'
      + '所以排完请把结果讲给用户、让他在控制台按章找，不要声称"我已经把今天的题排好了"。',
    parameters: {
      subject: { type: 'string', description: '学科 id：calculus / linear / prob（不传 = 全部）。' },
      chapter: { type: 'string', description: '章名（= 题目类型，如「第八章 行列式」）。' },
      kid: { type: 'string', description: '考点 id（如 l1n1）：章内再细筛。' },
      done: { type: 'boolean', description: 'true 只看做过的；false 只看没做过的。' },
      wrong: { type: 'boolean', description: 'true 只看"做过但从没做对过"的。' },
      difficulty: { type: 'number', description: '按**生效难度** 1-4 筛（agent 判定优先）。⚠️ 没标难度的题天然进不来。' },
      exclude_qids: { type: 'string', description: '排重名单，逗号分隔（上限 500）—— 把最近推过的题号填进来。' },
      learned: { type: 'boolean', description: 'true = 只看"我做过题的**章**"里的题（按章，不是按考点）。' },
      practiceable: { type: 'boolean', description: '默认 true = 只回**能练的**题（与每日一练同判据）；传 false 才会带上"未审核、不能练"的题。' },
      limit: { type: 'number', description: '一次最多几题（默认 20，上限 200）。' },
    },
    output: TEXT_OUTPUT,
    async execute(args) {
      const limit = Math.max(1, Math.min(200, Number(args?.limit ?? 20) || 20))
      const params = {
        subject: args?.subject,
        chapter: args?.chapter,
        kid: args?.kid,
        done: args?.done,
        wrong: args?.wrong,
        difficulty: args?.difficulty,
        exclude_qids: args?.exclude_qids,
        learned: args?.learned,
        practiceable: args?.practiceable === undefined ? true : args.practiceable,
        limit,
      }
      const payload = await client.qbankList(params)
      return { text: summarizePick(payload, params) }
    },
    presentCall: () => ({ title: '筛选研数题库', kind: 'read' }),
  })

  // ADR-032：agent 讲题真正的"眼睛" —— **单题题面**（只读、一次一题、结构上没有答案）。
  const stem = defineTool({
    name: 'math_drill_stem',
    description:
      '取**一道题**的题面（`stem` 是 LaTeX 源码，选择题另带 `options`）。'
      + '⚠️ **多数题面不带数学定界符**（实测 6120 题只有 70 题含 `$`）——别指望 `$...$`，'
      + '公式是裸源码与中文混排（`F_{1}(x)`、`\\begin{vmatrix}`），哪段是公式要你自己判断。'
      + '**没有答案、没有解析** —— 服务端的列白名单里根本没有这两个字段，设计上就不给，不要试图绕过或让我猜结果。'
      + '**一次只能取一道**：接口形状如此（传一串题号会被服务端 400 拒掉），'
      + '要讲多道就一道一道取、讲完一道再取下一道。'
      + '**什么时候用**：用户让你讲某道题、或者你在复盘里点出某题要重点看的时候。'
      + '取到的题面**不要写进长期记忆、不要整段复述**给用户 —— 只引用这次要讲的那一行条件。',
    parameters: {
      qid: { type: 'string', required: true, description: '题号（如 lin.det.05ea473736a6）；只接受一个。' },
    },
    output: TEXT_OUTPUT,
    async execute(args) {
      const qid = String(args?.qid ?? '').trim()
      if (!qid) throw new Error('math_drill_stem 需要 qid（题号）')
      return { text: summarizeStem(await client.qbankStem(qid)) }
    },
    presentCall: () => ({ title: '取题目题面', kind: 'read' }),
  })

  // ⚠️ 会改服务端状态的工具之一（另两个见 `MATH_DRILL_WRITE_TOOL_NAMES`；加一个必须先立 ADR）。
  const setDifficulty = defineTool({
    name: 'math_drill_set_difficulty',
    description:
      '把**你（agent）判定的题目难度**写进研数题库，之后控制台上这道题就按你写的难度显示。'
      + '难度取值 1=入门 2=基础 3=进阶 4=挑战。'
      + '**什么时候用**：和用户实际讨论过这道题之后 —— 你或用户觉得题库标的难度不对，再改；'
      + '不要仅凭题面扫一眼就批量刷。**题库原生难度不会被覆盖**（服务端 append-only 留痕，'
      + '以最后一次写入为准），所以改错了可以再改回去。'
      + '`reason` 请写成人话（一句话说清为什么是这个难度），它会显示在题目详情里给用户看。',
    parameters: {
      qid: { type: 'string', description: '题号（如 lin.det.05ea473736a6）。' },
      difficulty: { type: 'number', description: '难度：1=入门 2=基础 3=进阶 4=挑战。' },
      reason: { type: 'string', description: '一句话理由（会显示在题目详情里）。' },
    },
    output: TEXT_OUTPUT,
    async execute(args) {
      const qid = String(args?.qid ?? '').trim()
      const raw = Number(args?.difficulty)
      if (!qid) throw new Error('需要 qid（题号）')
      if (!Number.isInteger(raw) || raw < 1 || raw > 4) throw new Error('difficulty 必须是 1-4 的整数')
      const out = await client.setDifficulty(qid, raw, args?.reason ? String(args.reason) : undefined)
      const label = ['', '入门', '基础', '进阶', '挑战'][raw]
      const base = out?.difficultyBase == null ? '题库原本没标难度' : `题库原生标注 ${out.difficultyBase}/4`
      return { text: `已记下：${qid} 的难度 = ${label}（${raw}/4）—— ${base}，现在以你的判定为准。` }
    },
    presentCall: () => ({ title: '标注题目难度', kind: 'edit' }),
  })

  const writeReview = defineTool({
    name: 'math_drill_write_review',
    description:
      '把**你（agent）对用户这次作答的评语/复盘**写回研数控制台 —— 写完之后，用户在题目详情页'
      + '就能看到它（否则你在对话里说完，话就散了）。'
      + '**kind 只能是** `grade`（对他的作答评分/评语）或 `review`（讲解、提醒、下一步建议）；'
      + '**这不是标准答案**：控制台把它显示为「agent 评」，判分依据（题面/答案/题库难度）一个字都不会动。'
      + '**什么时候用**：你确实读过他的作答/讲过这道题之后 —— 不要为了刷存在感批量写。'
      + '`summary` 是给用户看的结论（≤500 字），`reason` 是依据（≤500 字，可选）。',
    parameters: {
      qid: { type: 'string', description: '题号（如 imp.jmdw-xiandai.s0123）。' },
      kind: { type: 'string', description: 'grade = 对本人这次作答的评分/评语；review = 复盘/提醒。' },
      summary: { type: 'string', description: '给用户看的结论（≤500 字）。' },
      reason: { type: 'string', description: '依据/理由（≤500 字，可选）。' },
      attempt_id: { type: 'number', description: '可选：指定某次作答（必须是**这位用户自己的**）。' },
    },
    output: TEXT_OUTPUT,
    async execute(args) {
      const qid = String(args?.qid ?? '').trim()
      const kind = String(args?.kind ?? '').trim()
      const summary = String(args?.summary ?? '').trim()
      const reason = args?.reason == null ? undefined : String(args.reason).trim()
      if (!qid) throw new Error('需要 qid（题号）')
      if (kind !== 'grade' && kind !== 'review') throw new Error('kind 只能是 grade 或 review')
      if (!summary) throw new Error('需要 summary（给用户看的结论）')
      if (summary.length > 500) throw new Error('summary 最多 500 字')
      if (reason && reason.length > 500) throw new Error('reason 最多 500 字')
      const attemptId = args?.attempt_id == null ? undefined : Number(args.attempt_id)
      const out = await client.writeNote(qid, kind, summary, reason, attemptId)
      return {
        text: `已写回控制台：${qid} 的${kind === 'grade' ? '评分/评语' : '复盘'}（条目 #${out?.id}）`
          + ' —— 用户在该题详情页能看到它（显示为「agent 评」，不冒充标准答案）。',
      }
    },
    presentCall: () => ({ title: '写回 agent 复盘', kind: 'edit' }),
  })

  // ADR-027：**今天这份题单**（"手"）—— 幂等替换；写完之后控制台当天的「每日一练」就是它。
  const writePlan = defineTool({
    name: 'math_drill_write_plan',
    description:
      '把**你排好的今天这份题单**写进研数控制台。写完之后，用户当天打开「每日一练」看到的就是你排的题'
      + '（**按你给的顺序**，界面上标「agent 排定」）；不写的话控制台用它自己的兜底题单（界面标「临时题单」）。'
      + '**同一天再写 = 覆盖**（幂等，不是追加）；`items: []` = 清空、让控制台回到兜底。'
      + '纪律：题号必须真实存在且**能练**（先用 math_drill_pick 拿，它默认只回能练的）；'
      + '一次最多 30 道；**只能排今天**；每题可带一句 reason（≤200 字），另可给整份题单一句 rationale。'
      + '写的是**结论** —— 别一天刷好几版。',
    parameters: {
      items: { type: 'array', description: '题单，按顺序：`[{qid, reason?}]` 或 `["qid", …]`；上限 30；传 `[]` = 清空。' },
      rationale: { type: 'string', description: '今天这份题单的一句话理由（显示在控制台题单上方，≤200 字）。' },
    },
    output: TEXT_OUTPUT,
    async execute(args) {
      const items = Array.isArray(args?.items) ? args.items : []
      const rationale = args?.rationale == null ? undefined : String(args.rationale)
      const out = await client.writePlan(items, rationale)
      return {
        text: out?.cleared
          ? '已清空今天的题单 —— 控制台回到它自己的兜底题单。'
          : `已写下今天的题单：**${out?.count ?? 0} 题**（第 ${out?.revision ?? '?'} 版）。`
            + '用户今天打开「每日一练」看到的就是这些题，按你给的顺序。',
      }
    },
    presentCall: () => ({ title: '写入今日题单', kind: 'edit' }),
  })

  return [progress, today, review, pick, stem, setDifficulty, writeReview, writePlan]
}
