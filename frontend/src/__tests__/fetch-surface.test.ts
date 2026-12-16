// @vitest-environment node
// 这条护栏只读文件系统、不碰 DOM —— 而且 jsdom 环境里 `import.meta.url` 是 http 形态，
// `fileURLToPath` 会直接抛「The URL must be of scheme file」。
/**
 * fetch 纪律：**全前端只有 `src/api/client.ts` 允许调用 `fetch`**（ADR-034 决策 5）。
 *
 * 这条护栏在旧仓是 `web/tests/test-qbank.js` 那条"qbank.js 里出现 fetch( 就是违规"。
 * 搬到新前端后它是**机器可查的**，而不是评审时靠人记得。
 *
 * 实现说明：扫描前先去掉注释 —— 否则 `client.ts` 自己那句
 * "这个函数之外不许出现 `fetch(`" 会把护栏自己判红（护栏的第一职责是别自伤）。
 */

import { describe, expect, it } from 'vitest'
import { readdirSync, readFileSync, statSync } from 'node:fs'
import { join, relative, sep } from 'node:path'
import { fileURLToPath } from 'node:url'

const SRC = fileURLToPath(new URL('..', import.meta.url))

/**
 * 允许出现 `fetch(` 的文件（相对 `src/`）。
 *
 * · `api/client.ts`  —— 研数控制台自己的 HTTP 出口；
 * · `coach/transport.ts` —— **教练核**的 HTTP 出口（agent v2 的前端逻辑核迁入后，
 *   它自带一份 fetch：SSE 要 `ReadableStream`、要 `redirect: 'manual'`、
 *   要 `/coach-api` 前缀，和研数那套 JSON 客户端不是一条路）。
 *
 * 两个出口而不是一个，是**同源两个后端的必然结果**：它们连的是不同进程
 * （bridge :8081 / coach :8770）。但**不允许出现第三个** —— 新页面不要自己
 * 去 fetch，走 `api/client.ts` 或 `coach/transport.ts`。
 */
const ALLOWED = ['api/client.ts', 'coach/transport.ts']

/**
 * 测试整体豁免：它们要断言"别人没有 fetch"，必须能写出那个词。
 *
 * ⚠️ 判据不能用"以 `__tests__/` 开头" —— 那个前缀只匹配顶层
 *    `src/__tests__/`。`src/coach/__tests__/` 里的测试是**嵌套**的，
 *    用前缀匹配会把它们误报成违规（这条规则就是这么漏的）。
 */
function isTestFile(rel: string): boolean {
  return (
    rel.startsWith('__tests__/') ||
    rel.includes('/__tests__/') ||
    /\.test\.tsx?$/.test(rel)
  )
}

function walk(dir: string): string[] {
  const out: string[] = []
  for (const name of readdirSync(dir)) {
    const full = join(dir, name)
    if (statSync(full).isDirectory()) {
      out.push(...walk(full))
      continue
    }
    if (/\.(ts|tsx)$/.test(name)) out.push(full)
  }
  return out
}

/** 去掉行注释与块注释（够用即可：我们的源码里没有字符串里藏 `/*` 的写法）。 */
function stripComments(code: string): string {
  return code.replace(/\/\*[\s\S]*?\*\//g, '').replace(/(^|[^:])\/\/[^\n]*/g, '$1')
}

describe('单 HTTP 出口纪律', () => {
  it(`只有 ${ALLOWED.join(' / ')} 里出现 fetch(`, () => {
    const offenders: string[] = []
    for (const file of walk(SRC)) {
      const rel = relative(SRC, file).split(sep).join('/')
      if (isTestFile(rel)) continue
      if (ALLOWED.includes(rel)) continue
      const code = stripComments(readFileSync(file, 'utf8'))
      if (/\bfetch\s*\(/.test(code)) offenders.push(rel)
    }
    expect(offenders).toEqual([])
  })

  it('两个白名单文件都确实在用 fetch（否则这条护栏是在守空壳）', () => {
    for (const rel of ALLOWED) {
      const code = stripComments(readFileSync(join(SRC, ...rel.split('/')), 'utf8'))
      expect(/\bfetch\s*\(/.test(code), `${rel} 里没有 fetch(`).toBe(true)
    }
  })
})
