/* 题库来源已**替换**（BOUNDARY §0 的裁定 + ADR-008 合规线）：本文件**只留一个空数组**。
 *
 * 为什么（2026-10-14 更正，缺陷-18）：上游 `data-questions.js` 的 204 道题**授权链未声明**
 *（MIT 只覆盖代码、不覆盖题目数据），而本仓是**公开仓库** ⇒ 语料不得随仓分发（R4）。
 * ⚠️ 这个文件**此前自相矛盾**：第 12 行写 `window.QDATA = []`（号称已替换），
 *    第 16 行又把它赋回那 204 道题 —— 于是"替换"只发生在注释里，数据照旧随仓走。
 *    现在**内容已真删**（原件移出到 `/media/user/1234/backups/math-drill-upstream-questions-20261014/`，
 *    不入仓、不随服务分发）。
 *
 * 现在题目一律来自服务端（启动时 `web/js/app.js` 调 `MDStore.loadQuestions()` → `/api/daily`
 * → 覆盖 `window.QDATA` 并 `rebuildIndex()`）：
 *   · 我方生成器产出（`generators/` → bundle → `questions` 表）
 *   · 用户自备的自定义题（`customQ` 通道）
 *
 * 保留这个同名文件是为了不打断 `index.html` 的按名引用（也顺带保证"离线打开也不会看到别人的题"）。
 * **机械护栏**：`web/tests/test-no-corpus-in-repo.js` 会盯着本文件不许再出现题面数据。
 */
window.QDATA = [];
