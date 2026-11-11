/**
 * 接线测试：**真的调用 `apply()`**，断言它注册了什么、以及工具跑起来会回什么。
 *
 * 为什么这样测而不是"启动一次看日志"：日志级别一变就看不见，属于靠不住的证据。
 * 这里用一个假 cordis ctx（`tools.register` 收单、`effect` 记 disposer）——
 * 于是"插件到底注册了几个工具、凭据没配时是什么行为、配了之后输出什么"全都能断言。
 *
 * 前置：`node tools/link-dsh-deps.mjs`（把 `@deepseek-ai/*` 链到本机 DSH；
 * 没链的话本文件会因为解析不到 `@deepseek-ai/dsh-tools` 而失败 —— 这正是它的用处之一）。
 */

import assert from 'node:assert/strict'
import { chmodSync, mkdtempSync, rmSync, writeFileSync } from 'node:fs'
import { createServer } from 'node:http'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { after, before, describe, it } from 'node:test'

import { apply, Config, inject, name } from '../src/index.js'
// 命名空间导入（**不是**具名导入）：接缝修复的红灯必须是"接缝的红"，
// 若用具名 `import { createToolClient }`，提交①（只改测试、还没补导出）会在 **ESM 链接期**抛
// `SyntaxError: does not provide an export named` —— 整个文件不执行，红灯变成模块加载错误。
import * as plugin from '../src/index.js'
import { MATH_DRILL_TOOL_NAMES } from '../src/tools.js'
// 真实契约的锚：桩（stub）不自己发明方法名，而是**照着真服务的原型**建。
// 起因（2026-09-19 实拍）：我把 `ctx.webServer.register` 写成 `registerRoute`，
// 而桩用了同一个错名字 ⇒ 测试全绿、**真实 profile 启动失败**。
import WebServer from '@deepseek-ai/dsh-host-webserver'
import ToolRuntime from '@deepseek-ai/dsh-tools'
import Commands from '@deepseek-ai/dsh-commands'

const CREDENTIAL = 'wiring-test-credential-0123456789abcdef'
const QUESTION = {
  id: 'linalg.det.3x3.a', kid: 'c1n1', type: 'blank', difficulty: 2,
  stem: '计算三阶行列式。', options: null,
  answer: '-3', analysis: '按第一行展开得 -3。',
}

/**
 * 照真实服务原型建的桩：访问一个**真服务上没有的方法**时立刻抛错。
 *
 * @param {object} real - 真实服务类（如 `WebServer`）。
 * @param {string} label - 报错里用的服务名。
 * @param {Array<[string, unknown[]]>} calls - 落账本。
 */
function serviceStub(real, label, calls) {
  return new Proxy({}, {
    get(_target, property) {
      if (typeof property !== 'string') return undefined
      const realMethod = real.prototype?.[property]
      if (typeof realMethod !== 'function') {
        throw new TypeError(
          `宿主服务 ${label} 没有 ${property}() —— 契约漂移（真源：该包导出的服务类原型）`,
        )
      }
      return (...args) => {
        calls.push([property, args])
        return () => {}
      }
    },
  })
}

/** 假 cordis ctx：服务桩都锚在真实原型上，只实现本插件真正用到的那几件事。 */
function fakeContext() {
  const effects = []
  const logs = []
  const toolCalls = []
  const serverCalls = []
  const commandCalls = []
  return {
    effects,
    logs,
    toolCalls,
    serverCalls,
    commandCalls,
    tools: serviceStub(ToolRuntime, 'tools', toolCalls),
    webServer: serviceStub(WebServer, 'webServer', serverCalls),
    // commands 是**可选**服务：按契约用 ctx.get 取（不声明 inject）
    get: (serviceName) => (serviceName === 'commands'
      ? serviceStub(Commands, 'commands', commandCalls)
      : undefined),
    effect(factory, label) {
      effects.push(label)
      const dispose = factory()
      return typeof dispose === 'function' ? dispose : () => {}
    },
    logger: { info: (message) => logs.push(message), warn: (message) => logs.push(message) },
  }
}

/** 桩上记到的 `register` 调用载荷（工具或路由）。 */
function registeredVia(stubCalls, method = 'register') {
  return stubCalls.filter(([name]) => name === method).map(([, args]) => args[0])
}

let upstream
let credDir

/** 假响应对象：只实现路由 handler 用到的那三个方法（够断言状态码与 body）。 */
function fakeResponse() {
  return {
    status: undefined,
    headers: {},
    body: '',
    setHeader(name, value) {
      this.headers[name.toLowerCase()] = value
    },
    writeHead(status) {
      this.status = status
    },
    end(chunk) {
      if (chunk !== undefined) this.body += String(chunk)
    },
  }
}

before(async () => {
  upstream = await new Promise((resolve) => {
    const requests = []
    const server = createServer((req, res) => {
      // 端点断言要用的**请求账本**（照 plugin.test.mjs 的 writes 惯例；这是接缝层的真实 HTTP 面）
      requests.push({ method: req.method, url: req.url })
      if ((req.headers.authorization ?? '') !== `Bearer ${CREDENTIAL}`) {
        res.writeHead(401, { 'content-type': 'application/json' }); res.end('{"error":"unauthorized"}'); return
      }
      if (req.method === 'POST') {
        let raw = ''
        req.on('data', (chunk) => { raw += chunk })
        req.on('end', () => {
          res.writeHead(200, { 'content-type': 'application/json' })
          res.end(JSON.stringify(req.url === '/m/coach/note'
            ? { ok: true, id: 7, qid: 'imp.x.s0001', kind: 'grade', user: 'owner' }
            : req.url === '/m/picker/plan_write'
              ? { ok: true, day: '2026-10-13', revision: 1, count: 1, cleared: false }
            : { ok: true, id: 1, difficulty: 4, difficultySource: 'agent', difficultyBase: 3 }))
        })
        return
      }
      res.writeHead(200, { 'content-type': 'application/json' })
      res.end(JSON.stringify(req.url === '/api/daily'
        ? { server_version: 3, daily: { date: '2026-09-19' }, questions: [QUESTION] }
        : req.url.startsWith('/api/attempts')
          ? { server_version: 3, attempts: [], days: 30 }
          : req.url === '/api/kp'
            ? { server_version: 3, kp: { c1n1: { subject: 'math1', chapter: '第一章 行列式' } } }
            : req.url.startsWith('/m/qbank/list')
              ? { schemaVersion: 1, subjects: [], groups: [], items: [], counts: { matched: 0, returned: 0 } }
              : { server_version: 3, data: { settings: { examTrack: 'math1' }, daily: null, checkins: {}, cards: {}, notes: {} } }))
    })
    server.listen(0, '127.0.0.1', () => resolve({
      server, requests, baseUrl: `http://127.0.0.1:${server.address().port}`,
    }))
  })
  credDir = mkdtempSync(join(tmpdir(), 'math-drill-wiring-'))
})
after(() => {
  upstream?.server.close()
  if (credDir) rmSync(credDir, { recursive: true, force: true })
})

describe('插件接线（ADR-015 决策 1/5）', () => {
  it('契约桩**自检**：真服务原型上没有的方法名会立刻抛（防"桩跟着错误一起错"）', () => {
    const stub = serviceStub(WebServer, 'webServer', [])
    // 2026-09-19 的实拍错误：这个拼写不存在的名字曾让测试全绿、真机启动失败
    assert.throws(() => stub.registerRoute, /契约漂移/)
    assert.equal(typeof stub.register, 'function', '真名是 register')
    const tools = serviceStub(ToolRuntime, 'tools', [])
    assert.equal(typeof tools.register, 'function')
    assert.throws(() => tools.define, /契约漂移/)
  })

  it('导出 cordis 需要的 name / inject / Config / apply', () => {
    assert.equal(name, 'math-drill-dsh')
    assert.deepEqual(inject, ['tools'])   // 2026-10-08 收敛：不再注入 webServer（ADR-024）
    assert.ok(Config !== undefined, '要有 Config schema（补丁层靠它校验 config）')
    assert.equal(typeof apply, 'function')
  })

  it('apply() 注册工具（数据面），各挂一个 disposer', async () => {
    const ctx = fakeContext()
    await apply(ctx, { baseUrl: upstream.baseUrl, credentialPath: join(credDir, 'missing') })
    assert.deepEqual(registeredVia(ctx.toolCalls).map((tool) => tool.name), MATH_DRILL_TOOL_NAMES)
    // 工具数 + 命令，各一个 effect（卸载即注销）。数字跟着常量走，别写死。
    assert.equal(ctx.effects.length, MATH_DRILL_TOOL_NAMES.length + 1)
    assert.deepEqual(registeredVia(ctx.commandCalls).map((command) => command.name), ['math'])
    for (const tool of registeredVia(ctx.toolCalls)) {
      assert.ok(tool.description.length > 20, '工具描述要够长，模型才知道何时用')
      assert.equal(typeof tool.execute, 'function')
      assert.ok(tool.parameters !== undefined && tool.output?.schema !== undefined)
    }
  })

  it('没配凭据：插件照常加载，工具报可操作的错（而不是崩宿主）', async () => {
    const ctx = fakeContext()
    await apply(ctx, { baseUrl: upstream.baseUrl, credentialPath: join(credDir, 'missing') })
    const progress = registeredVia(ctx.toolCalls).find((tool) => tool.name === 'math_drill_progress')
    const error = await progress.execute({}, {}).then(() => null, (thrown) => thrown)
    assert.ok(error instanceof Error, '应抛出错误')
    assert.match(error.message, /凭据/)
    assert.equal(error.message.includes(CREDENTIAL), false)
  })

  it('配好凭据后：两个工具都端到端跑通，且答案不进输出', async () => {
    const path = join(credDir, 'credential')
    writeFileSync(path, `${CREDENTIAL}\n`, { mode: 0o600 })
    chmodSync(path, 0o600)
    const ctx = fakeContext()
    await apply(ctx, { baseUrl: upstream.baseUrl, credentialPath: path })

    const progress = await registeredVia(ctx.toolCalls)[0].execute({}, {})
    assert.match(progress.text, /数学一/)
    assert.match(progress.text, /server_version=3/)
    assert.equal(progress.text.includes(CREDENTIAL), false, '凭据绝不能进输出')

    const today = await registeredVia(ctx.toolCalls)[1].execute({}, {})
    assert.match(today.text, /考点：c1n1×1/)
    assert.equal(today.text.includes('三阶行列式'), false, '题面不进 DSH')
    assert.equal(today.text.includes(QUESTION.answer), false, '答案不得进上下文（红线）')
    assert.equal(today.text.includes('按第一行展开'), false, '解析不得进上下文（红线）')
  })

  it('权限 0644 的凭据文件：拒绝读取（凭据纪律）', async () => {
    const path = join(credDir, 'wide-open')
    writeFileSync(path, `${CREDENTIAL}\n`, { mode: 0o644 })
    chmodSync(path, 0o644)
    const ctx = fakeContext()
    await apply(ctx, { baseUrl: upstream.baseUrl, credentialPath: path })
    const error = await registeredVia(ctx.toolCalls)[0].execute({}, {}).then(() => null, (thrown) => thrown)
    assert.match(error.message, /权限过宽/)
    assert.equal(error.message.includes(CREDENTIAL), false)
  })

  // 2026-10-11 补：**端点断言**。为什么必须落在本文件（复核 ⚡）：
  // 本文件走**接缝**（apply → wrapper → 工厂），而 plugin.test 直连工厂、整个跳过 wrapper；
  // 两边各自全绿、中间那道缝从两侧都被绕过 —— 于是 math_drill_review / math_drill_write_review
  // 出生即坏 20 天无人发现（全仓库对 /api/kp 与 /api/attempts 的请求次数 = 0）。
  it('接缝与工厂同形 + 每个工具都打到它该打的端点（端点断言）', async () => {
    // 同形断言放在**端点断言之后**：端点差集是承重证据（接缝缺方法的直接后果），
    // 先断言 typeof 会让测试停在这里、看不到端点的实际 vs 期望。
    const hasFactoryShapedExport = typeof plugin.createToolClient === 'function'

    const path = join(credDir, 'credential-seam')
    writeFileSync(path, `${CREDENTIAL}\n`, { mode: 0o600 })
    chmodSync(path, 0o600)
    const ctx = fakeContext()
    await apply(ctx, { baseUrl: upstream.baseUrl, credentialPath: path })

    const tools = registeredVia(ctx.toolCalls)
    // 每个工具的**合法实参**（朴素 execute({}) 会在参数校验处就抛，测不到接缝）
    const argsOf = {
      math_drill_progress: {},
      math_drill_today: {},
      math_drill_review: { days: 30 },
      math_drill_pick: { subject: 'linear', limit: 3 },
      math_drill_stem: { qid: 'lin.det.05ea473736a6' },
      math_drill_set_difficulty: { qid: 'lin.det.05ea473736a6', difficulty: 4, reason: '接缝测试' },
      math_drill_write_review: { qid: 'imp.x.s0001', kind: 'grade', summary: '接缝测试用小结' },
      math_drill_write_plan: { items: ['lin.det.05ea473736a6'], rationale: '接缝测试' },
    }
    const before = upstream.requests.length     // ← 快照切片：假上游是**文件级共享**的
    const failures = []
    for (const tool of tools) {
      const args = argsOf[tool.name]
      assert.ok(args !== undefined, `工具 ${tool.name} 没有实参表 —— 加工具时同步补这里`)
      try {
        await tool.execute(args, {})
      } catch (error) {
        failures.push(`${tool.name}: ${error.message}`)
      }
    }
    const hit = new Set(upstream.requests.slice(before).map((r) => r.url.split('?')[0]))
    const expected = ['/api/state', '/api/kp', '/api/attempts', '/api/daily', '/m/qbank/list',
      '/m/qbank/set_difficulty', '/m/coach/note', '/m/picker/plan_write']
    const missing = expected.filter((endpoint) => !hit.has(endpoint))
    assert.deepEqual(missing, [],
      `端点没打全（接缝缺方法的直接证据）。缺：${missing.join(' ')}｜实际：${[...hit].join(' ')}｜工具报错：${failures.join(' | ')}`)

    // ② 同形断言（防回归：工厂有、wrapper 没有）。用 typeof 而不是具名导入 ——
    //    提交①还没补导出，具名导入会在 **ESM 链接期**整文件不执行（红灯变成模块加载错误）。
    assert.equal(hasFactoryShapedExport, true,
      'wrapper 必须具名导出 createToolClient（防回归：工厂有、wrapper 没有）')
  })

  it('math_drill_pick 默认只回「能练的」（practiceable=true），显式 false 才放开（ADR-025 补）', async () => {
    const path = join(credDir, 'credential-pick')
    writeFileSync(path, `${CREDENTIAL}\n`, { mode: 0o600 })
    chmodSync(path, 0o600)
    const ctx = fakeContext()
    await apply(ctx, { baseUrl: upstream.baseUrl, credentialPath: path })
    const pick = registeredVia(ctx.toolCalls).find((tool) => tool.name === 'math_drill_pick')
    assert.ok(pick, 'math_drill_pick 必须注册')

    let before = upstream.requests.length
    await pick.execute({ subject: 'linear', limit: 3 }, {})
    let urls = upstream.requests.slice(before).map((r) => r.url)
    assert.equal(urls.length, 1)
    assert.match(urls[0], /practiceable=true/,
      '默认必须只要能练的 —— 否则 agent 的候选里大半是"未审核、练不了"的题')

    before = upstream.requests.length
    await pick.execute({ subject: 'linear', limit: 3, practiceable: false }, {})
    urls = upstream.requests.slice(before).map((r) => r.url)
    assert.equal(urls.length, 1)
    assert.match(urls[0], /practiceable=false/, '显式 false = 不过滤（要连未审核的一起看）')
  })
})

describe('/math 斜杠命令（C4）', () => {
  it('三个分支都对：空参看进度、today 看题单、别的参数报用法', async () => {
    const path = join(credDir, 'credential-cmd')
    writeFileSync(path, `${CREDENTIAL}\n`, { mode: 0o600 })
    chmodSync(path, 0o600)
    const ctx = fakeContext()
    await apply(ctx, { baseUrl: upstream.baseUrl, credentialPath: path })
    const command = registeredVia(ctx.commandCalls)[0]
    assert.equal(command.name, 'math')
    assert.ok(command.description.length > 8)

    const progress = await command.handler({ rawInput: '' })
    assert.equal(progress.kind, 'success')
    assert.match(progress.text, /数学一|轨道/)
    assert.equal(progress.text.includes(QUESTION.answer), false, '答案不得进命令输出')

    const today = await command.handler({ rawInput: ' today ' })
    assert.equal(today.kind, 'success')
    assert.match(today.text, /考点：c1n1×1/)
    assert.equal(today.text.includes(QUESTION.answer), false)
    assert.equal(today.text.includes('按第一行展开'), false)

    const wrong = await command.handler({ rawInput: 'nonsense' })
    assert.equal(wrong.kind, 'error')
    assert.match(wrong.text, /用法/)
  })

  it('缺凭据时报错而不是抛（命令面板里要看得懂）', async () => {
    const ctx = fakeContext()
    await apply(ctx, { baseUrl: upstream.baseUrl, credentialPath: join(credDir, 'missing-cmd') })
    const result = await registeredVia(ctx.commandCalls)[0].handler({ rawInput: '' })
    assert.equal(result.kind, 'error')
    assert.match(result.text, /凭据/)
    assert.equal(result.text.includes(CREDENTIAL), false)
  })

  it('宿主没有 commands 服务 ⇒ 工具照常注册，只是少一条命令', async () => {
    const ctx = fakeContext()
    ctx.get = () => undefined                       // 模拟没有 commands 的宿主
    await apply(ctx, { baseUrl: upstream.baseUrl, credentialPath: join(credDir, 'x') })
    assert.equal(registeredVia(ctx.toolCalls).length, MATH_DRILL_TOOL_NAMES.length,
                 '工具必须照常注册（数量以常量真值为准，别在测试里写死数字）')
    assert.equal(registeredVia(ctx.serverCalls).length, 0, '不再注册摘要路由（ADR-024 收敛）')
    assert.equal(registeredVia(ctx.commandCalls).length, 0, '没有服务就不注册命令')
  })
})
