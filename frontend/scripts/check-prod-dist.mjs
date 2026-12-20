#!/usr/bin/env node
/**
 * check-prod-dist.mjs —— 生产构建产物的**自检**（ADR-070）。
 *
 * ## 它在防什么
 *
 * 2026-12-20 部署片 22 时，我自己漏了 `VITE_COACH_ENABLED=1` 就 `vite build` ——
 * 于是**教练入口与「AI 教练模型」面板整块被编译成隐藏**，而构建输出一切正常：
 * 产物带 hash、体积正常、页面能开，只是教练那半边静悄悄没了。
 * `npm run build` 裸奔一次就能复现这个坑，所以：
 *
 *   ① `package.json` 有 `build:prod`（带 `VITE_COACH_ENABLED=1`），生产线一律用它；
 *   ② 本脚本在构建之后**检查产物**，坏包直接退出码 1，谁也推不上去。
 *
 * ## 它能证明什么、不能证明什么（别把它当保证金）
 *
 * 能：`dist/assets/index-*.js` 里
 *   · 有「AI 教练模型」等**面板与设置页的可见文案** ⇒ 面板没被打包丢掉；
 *   · 有编译后的 `function X(e){return!0}` ⇒ `isCoachEnabled()` 被折叠成 **true**。
 *     实测（2026-12-20）：`VITE_COACH_ENABLED=1` 时是 `return!0`，未设时是 `return!1`。
 * 不能：只找 `return!0` 是个启发式（将来若别处也编译出一个恒真小函数，未设开关的包也可能
 *   命中这一条）。所以它只当"第二道闸"，第一道闸是 `build:prod` 里的 env。
 *   真值判据仍然只有一条：**打开 `#/settings` 看得到「AI 教练模型」分组**。
 */

import { readdirSync, readFileSync, statSync } from 'node:fs'
import { dirname, join, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'

const HERE = dirname(fileURLToPath(import.meta.url))
const DIST = resolve(HERE, '..', 'dist')
const ASSETS = join(DIST, 'assets')

/** 生产产物里必须出现的文案（面板 + 设置页，ADR-069）。 */
const REQUIRED_TEXT = ['AI 教练模型', '沿用实例默认', '去设置模型密钥']

function jsFiles(dir) {
  return readdirSync(dir)
    .filter((n) => n.endsWith('.js'))
    .map((n) => join(dir, n))
}

let assets
try {
  assets = jsFiles(ASSETS)
} catch (e) {
  console.error(`✗ 找不到 ${ASSETS} —— 先跑 npm run build:prod（${e.message}）`)
  process.exit(1)
}
if (assets.length === 0) {
  console.error(`✗ ${ASSETS} 里没有 .js 产物`)
  process.exit(1)
}

const chunks = assets.filter((f) => statSync(f).isFile()).map((f) => ({ f, s: readFileSync(f, 'utf8') }))
const bundle = chunks.map((c) => c.s).join('\n')

// ⚠️ 开关那一条**只认 entry chunk**（`assets/index-*.js`）：实测别的 chunk 里也编译出过
//    `return!0` 的恒真小函数 —— 在整包上搜那一条**拦不住坏包**（我第一版就是这么写的，
//    拿未设开关的产物一试就穿）。
const entry = chunks.filter((c) => /[\\/]index-[^\\/]*\.js$/.test(c.f))

const problems = []

for (const text of REQUIRED_TEXT) {
  if (!bundle.includes(text)) problems.push(`产物里没有文案「${text}」—— 面板被树摇掉了？`)
}

// `isCoachEnabled()` 在 VITE_COACH_ENABLED=1 时编译成 `return!0`（未设 → `return!1`）
const flagFns = entry.flatMap((c) => c.s.match(/function [A-Za-z_$][\w$]*\(\w*\)\{return![01]\}/g) ?? [])
if (entry.length === 0) {
  problems.push('找不到 entry chunk（assets/index-*.js）—— 产物形状变了？')
} else if (flagFns.length !== 1) {
  problems.push(`entry chunk 里恒真假开关函数的个数是 ${flagFns.length}（应为 1）—— 判据失效，请更新本脚本`)
} else if (!flagFns[0].includes('return!0')) {
  problems.push(
    'entry chunk 里的开关编译成了 `return!1` —— 忘了 VITE_COACH_ENABLED=1（用 npm run build:prod）',
  )
}

if (problems.length > 0) {
  console.error('✗ 生产产物自检未通过：')
  for (const p of problems) console.error(`   · ${p}`)
  process.exit(1)
}

console.log(`✓ 生产产物自检通过（${chunks.length} 个 js chunk，含教练开关与 BYOK 面板）`)
