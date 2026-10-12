#!/usr/bin/env node
/**
 * deploy/dsh-math/smoke-tools.mjs —— 部署后冒烟：**走工具同一条路**。
 *
 * 为什么不是 curl：缺陷「插件 baseUrl 占位域名」（2026-10-11）的教训 —— 直连 curl 打本机端口
 * 拿到 200，**和 agent 的实际入口无关**，绿灯是假的（同型缺陷已第二次出现）。
 * 本脚本用**插件自己的客户端 + 实例真实凭据 + 部署副本里那份配置**，把三个读工具的面各打一次。
 *
 * 在服务器上以实例属主跑（凭据是 0600，root 跑反而读不到值）：
 *
 *   su -s /bin/bash mathdsh -c "node /opt/math-drill/deploy/dsh-math/smoke-tools.mjs"
 *
 * 可选覆盖：PLUGIN_DIR / CREDENTIAL / BASE_URL。
 * 退出码：0 = 四个只读面全通；1 = 有面不通；2 = 配置读不出来（连域名都是假的）。
 * 纪律：**只读**（不碰写工具）；凭据只从 600 文件读、**从不打印**；只打形状不打内容。
 */
import fs from 'node:fs'
import path from 'node:path'

const PLUGIN_DIR = process.env.PLUGIN_DIR ?? '/home/mathdsh/math-drill-plugin'
const CREDENTIAL = process.env.CREDENTIAL ?? '/home/mathdsh/.dsh/math-drill/agent-credential'
const PATCH = path.join(PLUGIN_DIR, 'cordis.patch.yml')

// baseUrl 从**部署副本的补丁**里读，不写死在脚本里 —— 这样它顺带验了"实例加载的是哪份配置"。
const patchText = fs.readFileSync(PATCH, 'utf8')
const matched = /baseUrl:\s*'([^']+)'/.exec(patchText)
if (!matched) {
  console.error(`✗ ${PATCH} 里没有 baseUrl —— 补丁被换成了别的形状？`)
  process.exit(2)
}
const baseUrl = process.env.BASE_URL ?? matched[1]

// 占位域名是这个缺陷类的指纹：它 DNS 都不解析，一定会让三个读工具全瞎。
if (/(^|\.)example\.(com|org|net)$/.test(new URL(baseUrl).hostname)) {
  console.error(`✗ baseUrl 是占位域名（${baseUrl}）—— 补丁里的站点没被写成本次部署的真实站点`)
  process.exit(2)
}

const { readCredential } = await import(path.join(PLUGIN_DIR, 'src/credential.js'))
const { createMathDrillClient } = await import(path.join(PLUGIN_DIR, 'src/math-drill-api.js'))

const credential = readCredential({ path: CREDENTIAL }) // 值不外显
const client = createMathDrillClient({ baseUrl, credential, timeoutMs: 10_000 })

/** 工具面 → 客户端方法（前三个对应用户看得见的三个读工具）。 */
const FACES = [
  ['state（math_drill_progress 的面）', () => client.state()],
  ['kp（考点目录，progress/review 共用）', () => client.kp()],
  ['attempts（math_drill_review 的面）', () => client.attempts(7)],
  ['daily（math_drill_today 的面）', () => client.daily()],
  ['qbank（math_drill_pick 的面，ADR-025）', () => client.qbankList({ limit: 3 })],
]

function shapeOf(value) {
  if (Array.isArray(value)) return `array(${value.length})`
  if (value && typeof value === 'object') return `object(${Object.keys(value).slice(0, 6).join(',')}…)`
  return typeof value
}

console.log(`baseUrl = ${baseUrl}`)
let failed = 0
for (const [label, call] of FACES) {
  try {
    const result = await call()
    console.log(`✓ ${label} → ${shapeOf(result)}`)
  } catch (error) {
    failed += 1
    console.log(`✗ ${label} → ${error instanceof Error ? error.message : String(error)}`)
  }
}

console.log(failed === 0 ? `SMOKE OK（${FACES.length}/${FACES.length}）` : `SMOKE FAIL（${failed} 个面不通）`)
process.exit(failed === 0 ? 0 : 1)
