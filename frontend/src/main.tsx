/**
 * main.tsx —— 挂载点。**引样式的顺序是纪律，不是随手写的两行 import。**
 *
 * ADR-033：`katex.min.css` 必须先于本仓样式表。两边给 `.katex` 的规则都是**单类选择器**
 * （KaTeX 自己的 `.katex{font:…}` 与本仓可能出现的同名选择器），同权重下**后者赢** ——
 * 顺序一变，字体栈就可能被压掉，`≠` 静默退化成 `=`。
 * （本仓当前没有、也**不允许**出现给 `.katex` 设 `font-family` 的规则；这条顺序是第二道保险。）
 */

import 'katex/dist/katex.min.css'
import './styles/index.css'

import { StrictMode } from 'react'
import { createRoot } from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { HashRouter } from 'react-router-dom'
import { ApiError } from './api/client'
import App from './App'

/**
 * 重试策略只按 `ApiError.retryable` 走：
 *   · `503`（SQLite 忙锁）与网络抖动能重试；
 *   · `401` / `409` / `429` / `400` **重试也不会好**，重试只是把用户困在 loading 里。
 * `429` 尤其不能自动重试：那会把限速窗口一直踩住。
 */
const queryClient = new QueryClient({
  defaultOptions: {
    queries: {
      retry: (failureCount, error) =>
        failureCount < 2 && error instanceof ApiError && error.retryable,
      refetchOnWindowFocus: false,
      staleTime: 30_000,
    },
  },
})

const rootEl = document.getElementById('root')
if (!rootEl) throw new Error('#root 不存在 —— index.html 被改坏了？')

createRoot(rootEl).render(
  <StrictMode>
    <QueryClientProvider client={queryClient}>
      {/* ⚠️ 必须是 HashRouter：bridge 的 static_path() 不做 SPA history fallback（ADR-034 决策 4） */}
      <HashRouter>
        <App />
      </HashRouter>
    </QueryClientProvider>
  </StrictMode>,
)
