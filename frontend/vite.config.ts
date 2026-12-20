/// <reference types="vitest" />
import { defineConfig } from 'vitest/config'
import react from '@vitejs/plugin-react'
import tailwindcss from '@tailwindcss/vite'

/**
 * vite.config.ts —— 并行前端（ADR-034）的构建与开发配置。
 *
 * 三条硬约束，改之前先看 ADR-034：
 *   ① `base: './'` —— 产物必须能在静态托管的**任意挂载前缀**下工作。
 *      `bridge/api.py` 的 `_send_file` 只做「路径 → 文件」，不重写 index.html 里的绝对路径；
 *      写成 `'/'` 的那天，从子路径托管就整站 404。
 *   ② `build.outDir: 'dist'` —— 与 `.gitignore` 的 `frontend/dist/` 成对；
 *      产物不入仓（可再生产）。
 *   ③ `server.proxy` 只代理**四个后端前缀**（`/api`、`/m`、`/setup` + `/coach-api`）。
 *      四个前缀**同一个后端端口 `127.0.0.1:8081`**（ADR-061 单进程；`/coach-api/*` 由
 *      `bridge/api.py` 自己挂到教练的 `/api/*`）。
 *      ⚠️ 2026-12-20：`/coach-api` 的代理此前指向已删除的独立进程 `:8770` 且做了
 *      `rewrite → /api`（那是「两个进程两个 app」的时代）。单进程下照旧写会
 *      `ECONNREFUSED`（本地 `npm run dev` 调教练直接死）—— **不要**再加 `rewrite`：
 *      Caddy 那边同样不改写，两条路必须同一语义。
 *      这是开发态让 Vite dev server 与后端同源的手段，**不是**第二个 HTTP 出口：
 *      生产态没有 Node 运行时，浏览器直连 bridge / 反代。
 */
/**
 * 手动分包：把**四个稳定的 vendor 桶**拆出来（Stage 2 新增，ADR-035）。
 *
 * 为什么必须拆而不是"让它自己 hash 分块"：
 *   · Stage 1 时全部打成一个 605 kB 的 chunk（KaTeX 占大头），Vite 每次都报体积警告；
 *   · 这些库的更新频率**远低于**业务代码 —— 拆出来之后，改一个页面只让业务 chunk 变名，
 *     `vendor-*` 仍命中浏览器缓存（这是分包唯一真正的收益，省的那点首屏并行不是重点）。
 *
 * 纪律：**不碰 KaTeX 的字体打包行为**。字体是 CSS 里的 `url(./KaTeX_*.woff2)` 相对引用，
 * 由 CSS 资产图管；`manualChunks` 只影响 JS。把 katex 的 JS 单独成桶也不会改变
 * `main.tsx` 里「先引 katex.min.css」的顺序（ADR-033：顺序错了 `≠` 会退化成 `=`）。
 */
function manualChunks(id: string): string | undefined {
  if (!id.includes('node_modules')) return undefined

  // react 家族（含 scheduler：react-dom 的运行期依赖）
  if (/node_modules[\\/](react|react-dom|react-router|react-router-dom|scheduler)[\\/]/.test(id)) {
    return 'vendor-react'
  }
  if (/node_modules[\\/]@tanstack[\\/]react-query[\\/]/.test(id)) return 'vendor-query'
  if (/node_modules[\\/]katex[\\/]/.test(id)) return 'vendor-katex'
  if (/node_modules[\\/](@base-ui[\\/]react|lucide-react|sonner)[\\/]/.test(id)) return 'vendor-ui'
  return undefined
}

export default defineConfig({
  base: './',
  plugins: [react(), tailwindcss()],
  build: {
    outDir: 'dist',
    sourcemap: false,
    rollupOptions: {
      output: { manualChunks },
    },
  },
  server: {
    port: 5173,
    proxy: {
      '/api': { target: 'http://127.0.0.1:8081', changeOrigin: true },
      '/m': { target: 'http://127.0.0.1:8081', changeOrigin: true },
      '/setup': { target: 'http://127.0.0.1:8081', changeOrigin: true },
      // 教练（同一进程的 `CoachApiMount`，**同一个 8081**，ADR-061）。
      // ⚠️ 不改写路径：`/coach-api/<x>` 由 bridge 自己映射到教练的 `/api/<x>`；
      //    这里再 `rewrite` 会得到 `/api/api/...`（生产 Caddy 同样不做 rewrite，两边必须一致）。
      '/coach-api': {
        target: 'http://127.0.0.1:8081',
        changeOrigin: true,
        configure: (proxy) => {
          // SSE 必须关掉代理缓冲，否则"流式"会变成"一次性吐完"（观感是卡住十几秒后整段出来）
          proxy.on('proxyRes', (proxyRes) => {
            if (proxyRes.headers['content-type']?.includes('text/event-stream')) {
              proxyRes.headers['x-accel-buffering'] = 'no'
            }
          })
        },
      },
    },
  },
  test: {
    environment: 'jsdom',
    setupFiles: ['./src/test/setup.ts'],
    include: ['src/**/*.test.{ts,tsx}'],
    css: false,
    restoreMocks: true,
  },
})
