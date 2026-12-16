/// <reference types="vite/client" />

/**
 * 本仓显式声明的构建期变量（`import.meta.env`）。
 *
 * ⚠️ `vite/client` 的 `ImportMetaEnv` 带一条 `[key: string]: any` 兜底，
 * 所以不声明也能编过 —— 但那样 `VITE_COACH_ENABLED` 是 `any`，漏掉空值判断
 * 也不会红。这里把它收紧成 `string | undefined`。
 */
interface ImportMetaEnv {
  /**
   * 教练（agent v2）功能开关（**ADR-057**，取代了 ADR-048 的外链配置）。
   *
   * **严格 `'1'` 才算开**（fail-closed）：未设、空串、`'true'`、`'0'` 一律关闭。
   * 一个"看着像开就算开"的开关，线上最容易在 `VITE_COACH_ENABLED=true`
   * 这种写法上被误判成开着。
   *
   * 同一个判据同时决定三处（`isCoachEnabled()` 是唯一实现）：
   *   · 侧栏第 6 项「教练」是否出现（`components/layout/AppShell.tsx`）；
   *   · `#/coach` 路由是否注册（`App.tsx`，关着时落进 404）；
   *   · 题目详情页「请教练讲这题」的站内深链（`lib/coachLink.ts::coachRoute()`）。
   *
   * ⚠️ 必须在**渲染时**读（`isCoachEnabled()`），不能在模块顶层把它冻死 ——
   * 否则测试里 `vi.stubEnv('VITE_COACH_ENABLED', '1')` 切不出来。
   */
  readonly VITE_COACH_ENABLED?: string
}

interface ImportMeta {
  readonly env: ImportMetaEnv
}
