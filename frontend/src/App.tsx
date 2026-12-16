/**
 * App.tsx —— 路由表 + 全局 Provider（Stage 2 起是**产品界面**，不再是验证壳）。
 *
 * 三件事各有唯一归属，别在页面里重复做：
 *   ① `BlobSyncProvider` 在**最外层**：同步引擎要比页面活得久（切路由不该丢待写队列）；
 *   ② `AppShell` 决定 chrome（侧栏 / 底部 Tab / 专注模式）—— 页面只管自己的阅读宽；
 *   ③ `Toaster` 只此一处，且样式对齐 macOS 通知（12px 圆角 + 磨砂白 + 一层远距投影），
 *      sonner 的默认样式（小圆角 + 硬边）与 ADR-036 的材质体系冲突。
 *
 * Stage 1 的那些诊断面板（连接态 / 字体闸 / 公式自检）没有丢：
 * 它们被收进侧栏底部的「同步状态 → 诊断浮层」（`components/layout/SyncPopover.tsx`），
 * 设置页还有一份"同步与渲染状态"的只读版。
 *
 * Stage 3 起五个主页面全部到位：今日 / 刷题 / 题库 / 错题与复习 / 知识树 + 设置。
 * `PlaceholderPage` 只剩 404 一个用途（路由兜底）—— 它不再是"未完成"的占位。
 */

import { Suspense, lazy } from 'react'
import { Route, Routes } from 'react-router-dom'
import { Toaster, toast } from 'sonner'
import AppShell from './components/layout/AppShell'
import TodayPage from './pages/TodayPage'
import DrillPage from './pages/DrillPage'
import QbankPage from './pages/QbankPage'
import ReviewPage from './pages/ReviewPage'
import TreePage from './pages/TreePage'
import SettingsPage from './pages/SettingsPage'
import PlaceholderPage from './pages/PlaceholderPage'
import { BlobSyncProvider } from './state/blobSync'
import { CoachProvider } from './coach/CoachProvider'
import { isCoachEnabled } from './lib/coachLink'

/**
 * 教练页**懒加载**。
 *
 * 它拖着 `react-markdown + remark-gfm + remark-math + rehype-katex`（加上
 * KaTeX 的 CSS 与字体 ≈ 300kB）——没点开教练的用户不该为它付首屏。
 *
 * ⚠️ 但 `CoachProvider` **不是**懒加载的（它在 App 顶层一直挂着）：
 * 切路由时 stream/draft/审批卡片要保活，见 `CoachProvider` 文件头。
 */
const CoachPage = lazy(() => import('./pages/CoachPage'))

export default function App() {
  return (
    <BlobSyncProvider
      onNotice={(notice) => {
        // 目前只有一种 notice：服务端把某个段判为 stale（没收下）。它必须吵一点，
        // 否则用户会看到"进度回退了但什么都没说"。
        if (notice.tone === 'warn') toast.warning(notice.message)
        else toast.success(notice.message)
      }}
    >
      {/* ⚠️ CoachProvider 必须在 AppShell **外**层：AppShell 里的侧栏提示点
          要读它的状态，而 Provider 自己不该随路由卸载（切走再切回要保活）。 */}
      <CoachProvider>
        <AppShell>
          <Routes>
            <Route path="/" element={<TodayPage />} />
            <Route path="/drill" element={<DrillPage />} />
            <Route path="/qbank" element={<QbankPage />} />
            <Route path="/review" element={<ReviewPage />} />
            <Route path="/tree" element={<TreePage />} />
            <Route path="/settings" element={<SettingsPage />} />
            {/* 教练（agent v2）：`VITE_COACH_ENABLED=1` 才注册。关着的时候
                这个地址落进下面的 404 —— 与侧栏没有第 6 项是同一个判据。 */}
            <Route
              path="/coach"
              element={
                isCoachEnabled() ? (
                  <Suspense
                    fallback={
                      <div className="px-4 py-10 text-center text-[13px] text-ink/45">正在载入教练…</div>
                    }
                  >
                    <CoachPage />
                  </Suspense>
                ) : (
                  <PlaceholderPage
                    title="页面不存在"
                    stage="路由"
                    description="这个地址没有对应页面。侧栏五个入口之外的页面都在设置里。"
                  />
                )
              }
            />
            <Route
              path="*"
              element={
                <PlaceholderPage
                  title="页面不存在"
                  stage="路由"
                  description="这个地址没有对应页面。请从侧栏的入口进入。"
                />
              }
            />
          </Routes>
        </AppShell>
      </CoachProvider>

      <Toaster
        position="bottom-right"
        offset={16}
        toastOptions={{
          style: {
            // macOS 通知的几何：12px 圆角 + 磨砂白 + 一层远距投影（不描边 —— 描边会让它像网页 alert）
            borderRadius: '12px',
            border: 'none',
            background: 'rgba(255, 255, 255, 0.92)',
            backdropFilter: 'blur(24px) saturate(180%)',
            color: 'var(--color-ink)',
            boxShadow: 'var(--mac-shadow-popover)',
            fontFamily: 'var(--font-sans)',
            fontSize: '13px',
            lineHeight: '1.6',
            padding: '10px 14px',
          },
        }}
      />
    </BlobSyncProvider>
  )
}
