/**
 * harness.tsx —— 组件测试的**统一装置**（Stage 2 起页面都要 Provider 齐全才能渲染）。
 *
 * 三件套的顺序与生产一致（`main.tsx` + `App.tsx`）：
 *   `QueryClientProvider` → `MemoryRouter` → `BlobSyncProvider`。
 * 同步引擎的 `debounceMs` 传 0：让 `waitFor` 能在几毫秒内看到 PUT，
 * 而不是让每个用例都去 `advanceTimersByTime(600)`（假时钟与 Testing Library 的
 * `waitFor` 很容易互相卡死）。
 */

import type { ReactNode } from 'react'
import { render } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter } from 'react-router-dom'
import { BlobSyncProvider } from '../state/blobSync'

export interface HarnessOptions {
  /** 初始路由（`MemoryRouter` 的 `initialEntries`），默认 `/`。 */
  route?: string
}

export function makeQueryClient(): QueryClient {
  return new QueryClient({
    defaultOptions: {
      queries: { retry: false, gcTime: 0, staleTime: 0 },
      mutations: { retry: false },
    },
  })
}

export function renderWithProviders(ui: ReactNode, options: HarnessOptions = {}) {
  const queryClient = makeQueryClient()
  const view = render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={[options.route ?? '/']}>
        <BlobSyncProvider debounceMs={0}>{ui}</BlobSyncProvider>
      </MemoryRouter>
    </QueryClientProvider>,
  )
  return { ...view, queryClient }
}
