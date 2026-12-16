/**
 * coachLink.ts —— **研数控制台 → 教练（agent v2）的站内入口**（ADR-048 改写）。
 *
 * ## 从"外链"改成"站内路由"（段 3）
 *
 * 教练不再是独立站：它现在是研数侧栏里的第 6 个入口 `#/coach`。所以这里
 * 不再造绝对 URL（`https://coach.xxx/?qid=...`），只造**路由 path**
 * （`/coach?qid=...&action=...`，不含 `#`），交给 React Router 的
 * `<Link to={...}>` 去生成 HashRouter 路径。
 *
 * ## 三条纪律（改之前先对一遍）
 *
 * ① **未开启就不给入口**（fail-closed）。构建期开关 `VITE_COACH_ENABLED=1`
 *    没设（或设成任何其它值）⇒ `isCoachEnabled()` 为 false ⇒ 详情页**不渲染**
 *    那个按钮、侧栏也没有第 6 项。理由和原来一样：一个点进去是 404 的入口
 *    比没有入口坏得多。
 * ② **配置是构建期常量**。换开关要重新构建前端 —— 换来的是零后端改动：
 *    不用给 bridge 加 `/api/config` 端点、不用把运行期配置塞进 `settings`
 *    （那是 server_authoritative 的用户 blob，写它会破 ADR-034）。
 * ③ **题号不做任何清洗**。白名单只有一处来源：`src/coach/deepLink.ts` 的
 *    `COACH_QID_RE`（`/^[A-Za-z0-9._:-]{1,64}$/`）。**不 trim**、不截断、不转义 ——
 *    一个"看起来更像题号"的题号只会把 400 拒收变成一个静默的错链接。
 *
 * ## 为什么用 `URLSearchParams` 而不是拼字符串
 *
 * 手拼 `?qid=` 时，任何一次"后面又追加了一段"都会让参数被吃掉或出现两个 `?`。
 * `URLSearchParams` 会替我们做百分号编码（`:` → `%3A` 之类），教练侧的
 * `URLSearchParams` 再解回来 —— 两端各用各的标准库，中间不需要约定自定义转义。
 */

/**
 * 题号白名单。**唯一来源**在教练侧 `src/coach/deepLink.ts` —— 教练核迁入研数
 * 控制台之后，两处各写一份正则在同一个仓库里已经没有理由了（改一处漏一处
 * 就是"入口放行、教练侧拒收"的静默错链接）。这里只做转出。
 */
import { COACH_QID_RE } from '../coach/deepLink'

export { COACH_QID_RE }

/** 深链动作。未知值一律回退 `explain`（教练侧同样是这个回退）。 */
export type CoachAction = 'explain' | 'review' | 'hint'

const ACTIONS: readonly CoachAction[] = ['explain', 'review', 'hint']

/** 把任意字符串滤成合法动作；认不出就 `explain`。 */
export function coachAction(value: unknown): CoachAction {
  return typeof value === 'string' && (ACTIONS as readonly string[]).includes(value)
    ? (value as CoachAction)
    : 'explain'
}

/**
 * 教练功能是否开启。**fail-closed**：只有字面量 `'1'` 算开。
 *
 * ⚠️ 为什么不接受 `'true'` / `'yes'` / 非空字符串：构建期开关被写错时
 *    （`VITE_COACH_ENABLED=true`、`VITE_COACH_ENABLED=0`）必须有一个确定的
 *    答案，而不是"看着像开就算开"。`'0'` 写成 `'false'` 却仍然开着的开关，
 *    是线上最容易被误判的那种。
 *
 * @param rawOverride 测试用：直接给值，不走 `import.meta.env`。
 */
export function isCoachEnabled(rawOverride?: string): boolean {
  const raw = rawOverride ?? (import.meta.env.VITE_COACH_ENABLED as string | undefined)
  return raw === '1'
}

/**
 * 造一个**站内**教练深链；任何一处不满足就返回 `null`（调用方据此不渲染入口）。
 *
 * 返回值形如 `/coach?qid=lin.det.05ea&action=explain`（**不含 `#`** —— HashRouter
 * 下 `<Link to="/coach?...">` 会渲染成 `#/coach?...`，自己再拼 `#` 就变成两段 hash）。
 *
 * @param qid            题号（`question.qid`），**原样**过白名单，不 trim。
 * @param action         动作，默认 `explain`（讲题）。
 * @param enabledOverride 测试用：覆盖构建期开关。
 */
export function coachRoute(
  qid: string,
  action: string = 'explain',
  enabledOverride?: boolean,
): string | null {
  const enabled = enabledOverride ?? isCoachEnabled()
  if (!enabled) return null
  if (typeof qid !== 'string' || !COACH_QID_RE.test(qid)) return null

  const params = new URLSearchParams()
  params.set('qid', qid)
  params.set('action', coachAction(action))
  return `/coach?${params.toString()}`
}

/**
 * ⚠️ 外链版本（`coachUrl`）已删除。
 *
 * 站内页与外链**并存**会让同一个功能有两条入口，而它们的鉴权、UI 材质、
 * 深链参数语义都不一样（外链那套走教练自己的 `v2_session` 口令门，
 * 站内这层走研数的 Authelia）。留一个"暂时还能用"的旧入口，等于把
 * 分叉留在那儿等人踩。要外部链接的场景（分享/书签）请直接复制地址栏。
 */
