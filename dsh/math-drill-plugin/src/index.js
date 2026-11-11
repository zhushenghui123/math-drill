/**
 * 考研数学 × DSH 桥接插件（宿主半边）—— cordis 插件入口。
 *
 * 职责边界（ADR-015 决策 1/5）：
 *  · 只做**接线**：读凭据 → 开只读客户端 → 注册两个只读工具。agent 引擎（循环、工具调度、
 *    上下文压缩、会话存储）**一律用 DSH 现成的**，这里不写。
 *  · **只读**：写面（作答、判分、改 blob）不在本插件内；判定链路无 LLM。
 *  · **失败要软**：没配凭据时插件照常加载，工具回一句可操作的提示 —— 否则 DSH 起不来，
 *    "插件把宿主搞挂"比"功能没开"糟得多。
 *
 * @module @math-drill/dsh-plugin
 */

import { dshHomePath } from '@deepseek-ai/dsh-home-paths'
import z from '@deepseek-ai/schemastery'
import { createMathDrillClient, MathDrillError } from './math-drill-api.js'
import { CredentialError, DEFAULT_CREDENTIAL_RELATIVE_PATH, readCredential } from './credential.js'
import { summarizeDaily, summarizeProgress } from './summarize.js'
import { createMathDrillTools, MATH_DRILL_TOOL_NAMES, MATH_DRILL_WRITE_TOOL_NAMES } from './tools.js'

export { stripQuestionAnswers, summarizeDaily, summarizeProgress, summarizeReview } from './summarize.js'

/**
 * 造「交给工具的那个客户端门面」——必须是**与 API 工厂同形**的一层（6 读 3 写）。
 *
 * 为什么要单独具名导出（2026-10-11，接缝修复）：这个 wrapper 以前只活在 `apply()` 内部，
 * 测试拿不到它的键 ⇒ 「工厂有、wrapper 没有」这类**接缝缺陷**从两侧都被绕过：
 * `math_drill_review` 用了 `attempts`/`kp`、`math_drill_write_review` 用了 `writeNote`，
 * 而 wrapper 只有 `state`/`daily`/`setDifficulty` ⇒ 两个工具**出生即坏**（前者 2026-09-20 起、
 * 后者 2026-10-08 起，直到 10-11 复核用逐工具端点断言才抓到）。导出后测试可断言
 * `Object.keys(createToolClient(...)) ⊇ Object.keys(createMathDrillClient(...))`。
 *
 * ⚠️ **不许改成生成式 wrapper**（`for (const key of keys)`）：会丢掉 ADR-018 / ADR-023 那类注释，
 *    与本仓库的审计文化不符；新增方法请**手写**并注明出处 ADR。
 *
 * @param {{baseUrl: string, credentialPath: string, credentialEnv: string, timeoutMs: number}} resolved
 * @returns {object} 与 `createMathDrillClient` 同形的门面（读 6 + 写 3）
 */
export function createToolClient(resolved) {
  /** 每次调用现取凭据（轮换后无需重启；文件权限每次校验）。 */
  function client() {
    const credential = readCredential({ path: resolved.credentialPath, env: resolved.credentialEnv })
    return createMathDrillClient({ baseUrl: resolved.baseUrl, credential, timeoutMs: resolved.timeoutMs })
  }

  return {
    // ── 读方法（6）────────────────────────────────────────────
    state: async () => {
      try {
        return await client().state()
      } catch (error) {
        throw explain(error, resolved)
      }
    },
    kp: async () => {
      try {
        return await client().kp()
      } catch (error) {
        throw explain(error, resolved)
      }
    },
    attempts: async (days) => {
      try {
        return await client().attempts(days)
      } catch (error) {
        throw explain(error, resolved)
      }
    },
    daily: async () => {
      try {
        return await client().daily()
      } catch (error) {
        throw explain(error, resolved)
      }
    },
    // ADR-025：题库**只读筛选**（agent 排题的"眼睛"）。不是新端点：模块路由 `/m/qbank/list`。
    qbankList: async (params) => {
      try {
        return await client().qbankList(params)
      } catch (error) {
        throw explain(error, resolved)
      }
    },
    // ADR-032：**单题题面**（"眼睛"的第二格）。不是新端点：模块路由 `/m/qbank/stem`。
    // 2026-11-11 首测事故：工厂加了 qbankStem，这个手写门面漏了 ⇒ 工具注册成功、调用就
    //   "client.qbankStem is not a function"。护栏见 tests 的「门面接缝」用例。
    // 形状即纪律：服务端只收一个 qid，批量会被 400 ⇒ 这里也不给批量入口。
    qbankStem: async (qid) => {
      try {
        return await client().qbankStem(qid)
      } catch (error) {
        throw explain(error, resolved)
      }
    },
    // ── 写方法（3，白名单；想加第四个必须先立 ADR）──────────────
    // ADR-018：agent 判定的**难度**写回题库（append-only，取最新）。
    setDifficulty: async (qid, difficulty, reason) => {
      try {
        return await client().setDifficulty(qid, difficulty, reason)
      } catch (error) {
        throw explain(error, resolved)
      }
    },
    // ADR-023：agent 的**复盘/评语**写回控制台（kind=grade|review）。
    writeNote: async (qid, kind, summary, reason, attemptId) => {
      try {
        return await client().writeNote(qid, kind, summary, reason, attemptId)
      } catch (error) {
        throw explain(error, resolved)
      }
    },
    // ADR-027：**今天这份题单**（"手"）—— 幂等替换；`items: []` = 清空。
    writePlan: async (items, rationale) => {
      try {
        return await client().writePlan(items, rationale)
      } catch (error) {
        throw explain(error, resolved)
      }
    },
  }
}

/** cordis 诊断用的插件名（与 cordis.patch.yml 的 id 对应）。 */
export const name = 'math-drill-dsh'

/** 本插件需要的服务：工具面（agent 用）+ 宿主 web 服务器（客户端半边用）。其余数据面走 HTTP。 */
// 只注入 `tools` —— **不再注入 webServer**：2026-10-08 起本插件收敛为「只做数据面」，
// 浏览器那半边（状态条 / 小组件面板）整体移除（控制台本来就有全部展示，见 ADR-024）。
export const inject = ['tools']

/**
 * `/math` 斜杠命令的用法提示（也用于参数不认识时的报错文本）。
 */
export const MATH_COMMAND_USAGE = '用法：/math（看进度）· /math today（看今日题单）'

/**
 * 插件配置（部署间可变量；wire contract 固定）。
 * @typedef {object} Config
 * @property {string} baseUrl - math-drill 服务根。
 * @property {string} credentialPath - 服务间凭据文件（0600）。
 * @property {string} credentialEnv - 凭据环境变量名（优先）。
 * @property {number} timeoutMs - 单次请求预算。
 */

export const Config = z.object({
  baseUrl: z.string().default('https://math.zhu2006.xyz'),
  // 默认落点：$DSH_HOME/math-drill/agent-credential（见 cordis.patch.yml 的同名字段）
  credentialPath: z.string().default(dshHomePath(DEFAULT_CREDENTIAL_RELATIVE_PATH)),
  credentialEnv: z.string().default('MATH_DRILL_AGENT_CREDENTIAL'),
  timeoutMs: z.number().step(1).min(1).default(10_000),
})

/**
 * 挂载插件：解析凭据（**只在需要时**读文件）、注册只读工具。
 *
 * 设计取舍：凭据不在 `apply` 时就强制读 —— 没配凭据的用户照样能启动 DSH，
 * 每次工具调用时再读（文件轮换后无需重启）。
 *
 * @param {import('@deepseek-ai/cordis').Context} ctx - cordis 上下文。
 * @param {Config} config - 已过 schema 的插件配置。
 * @returns {Promise<void>}
 */
export async function apply(ctx, config) {
  const resolved = {
    baseUrl: config?.baseUrl ?? 'https://math.zhu2006.xyz',
    credentialPath: config?.credentialPath ?? dshHomePath(DEFAULT_CREDENTIAL_RELATIVE_PATH),
    credentialEnv: config?.credentialEnv ?? 'MATH_DRILL_AGENT_CREDENTIAL',
    timeoutMs: Number(config?.timeoutMs ?? 10_000),
  }

  // 工具与 `/math` 命令**共用同一个门面**（同形、同错误包装）。
  const toolClient = createToolClient(resolved)
  const tools = createMathDrillTools({ client: toolClient })

  for (const tool of tools) {
    ctx.effect(() => ctx.tools.register(tool), `${name}: tool ${tool.name}`)
  }


  // ---- `/math` 斜杠命令（C4）
  // 契约（本机 0.1.1-rc.1 逐字核过）：`ctx.commands.register({ name, description, input:{hint}, handler })`，
  // handler 收 `CommandInvocation{ commandId, agent, rawInput, attachments, signal }`，
  // 返回 `{ kind:'success', text? }` 或 `{ kind:'error', text }`
  // （`packages/interaction/commands/src/index.ts:34-48`、`…/types.ts:27-34`；名称须匹配 `^[a-z][a-z0-9_-]*$`，`:28`）。
  // ⚠️ `commands` **不写成 inject**：与 locale 同一条教训 —— 硬 inject 会在缺该服务的宿主上把
  //    **工具与路由一起拖住**（静默不激活）；这里用 `ctx.get('commands')`，没有就只少一条命令。
  const commands = typeof ctx.get === 'function' ? ctx.get('commands') : undefined
  if (commands !== undefined) {
    const definition = {
      name: 'math',
      description: '考研数学：看进度，或看今天该做哪些题（只读）',
      input: { hint: '[today]' },
      handler: async (invocation) => {
        const argument = String(invocation?.rawInput ?? '').trim().toLowerCase()
        try {
          const mathDrill = toolClient
          if (argument === '' || argument === 'progress') {
            return { kind: 'success', text: summarizeProgress(await mathDrill.state()) }
          }
          if (argument === 'today') {
            return { kind: 'success', text: summarizeDaily(await mathDrill.daily()) }
          }
          return { kind: 'error', text: MATH_COMMAND_USAGE }
        } catch (error) {
          return { kind: 'error', text: explain(error, resolved).message }
        }
      },
    }
    ctx.effect(() => commands.register(definition), `${name}: /math`)
  }

  ctx.logger?.info?.(`${name}: 已注册 ${MATH_DRILL_TOOL_NAMES.join(' / ')}`
    + `（读工具 + 写白名单 ${MATH_DRILL_WRITE_TOOL_NAMES.join('/')}，ADR-018/023；baseUrl=${resolved.baseUrl}）`)
}

/**
 * 把内部错误换成人能照着做的提示（**不回显凭据**）。
 *
 * @param {unknown} error - 抛出的错误。
 * @param {{ baseUrl: string, credentialPath: string, credentialEnv: string }} resolved - 已解析配置。
 * @returns {Error}
 */
function explain(error, resolved) {
  if (error instanceof CredentialError) {
    return new Error(
      `${error.message}\n（起点：在服务器上跑规格 §3.3 的派生命令，把结果写到 ${resolved.credentialPath} 并 chmod 600）`,
    )
  }
  if (error instanceof MathDrillError) return error
  return new Error(`math-drill 调用失败（${resolved.baseUrl}）：${error instanceof Error ? error.message : String(error)}`)
}
