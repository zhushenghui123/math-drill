# 开源发布记录（2026-10-09）

> 目的：把「研数」公开发布到 GitHub 之前，先把**能公开 / 不能公开**审计清楚，并把发布口径记下来，
> 免得以后有人（包括我自己）凭印象重来一遍。

## 一、发布前审计结论（实测，2026-10-09）

| 项 | 结论 | 依据 |
|---|---|---|
| **凭据** | ✅ **历史与工作树都没有真凭据** | 全部 94 个提交 / 190 个历史文件扫过：可疑文件名只有 `dsh/math-drill-plugin/src/credential.js`（那是**读**凭据的模块）；高熵赋值扫描（`api_key/token/password/secret = <20+ 字符>`）**零命中** |
| **版权语料** | ✅ 未入库 | `.gitignore` 明确排除 `data/`、`references/`、`*.db`；跟踪文件里没有任何题目/教材/OCR 产物（最大文件 148K 是 `web/js/app.js`） |
| **个人信息** | ✅ 工作树里没有真名/邮箱/口令 | 对「真实姓名 / 邮箱 / QQ 号 / 口令串」四类串扫描：**0 命中**；「决策人」实测 **166 行 / 170 次 / 30 个文件**（`grep -c` 求和是行数、`grep -o | wc -l` 才是次数；初稿写"29 次"是单位错），它是角色称呼不是 PII。⚠️ **本行故意不写出这些串本身**——写了就等于把它们带进仓库（我第一版真写了，2026-10-09 自检时发现并已改掉；**实际带进去的是"真名 + IP"两串，QQ 号数字串从未进过仓**——`git log -S` 全历史 0 命中） |
| **凭据文件** | ✅ 从未入库 | `.env`、`agent-credential`、`*.token`、`/etc/math-drill/token` 都不在版本库里（部署件只写**路径**不写值） |
| **许可与归属** | ✅ 齐备 | `LICENSE`（MIT）· `ATTRIBUTION`（fork 自 `111wukong/kaoyan-math-tutor`，上游 commit 已钉定）· `THIRD_PARTY_NOTICES.md` |
| **基础设施标识** | ⚠️ 会公开 | 服务器 IP：工作树 **2 个文件 4 处**（`deploy/dsh-math/README.md` · `docs/ARCHITECTURE.md`）· 域名：15 个文件。⚠️ **具体 IP 值不在本文件重复写**（同上理由） |
| **提交作者身份** | ⚠️ 会公开 | git author = 真名 + QQ 邮箱（**仅存在于提交元数据**，工作树里没有） |
| **README** | ⚠️ 陈旧 | 现 README 自述"骨架阶段（T0）"，与现状（6000+ 题、多用户上线、DSH 插件+人格+Skill）严重不符，**必须重写**才适合公开 |

**一句话**：内容面干净，可以直接开源；需要人工决策的只有「基础设施标识怎么处理」和「提交作者身份要不要改」。

## 一·二、2026-12-17 变更（ADR-061）：依赖与代码面随之变化，公开前要重新看一遍

| 项 | 变化 | 对开源的影响 |
|---|---|---|
| **服务端依赖** | 领域层仍零第三方；`bridge/` + `coach/` 新增 12 个运行期依赖（MIT/BSD/Apache-2.0，**无 GPL/AGPL**） | 已按 ADR-061 写进 `THIRD_PARTY_NOTICES.md`（含版本与许可）；`uv.lock` 随仓提交（63 包解析，生产 `--no-dev` 39 分发） |
| **新仓内容** | `coach/`（教练域，原 `Agent project/v2/server/` 快照）+ `tests/coach/`（24 文件 676 项）+ `pyproject.toml` / `uv.lock` | 教练代码**原本就在私有仓**，现在同一份代码进本仓 —— 公开前需确认 `coach/` 里没有个人/部署标识（2026-12-17 复核：`V2_*` 只有**键名**，无值；`coach/evals/cases.json` 全是**合成**题号 `eval_001..eval_030`） |
| **语料红线不变** | 教练的评测报告目录（`reports/`，`live` 模式生成）**不入仓**（已进 .gitignore） | 与 H8 一致：运行产物不进版本库 |
| **徽章/自述** | README 的「backend: stdlib only」改成「core: stdlib only + FastAPI single process」 | 已在 2026-12-17 同批改；**别再对外说"服务端零第三方依赖"**（那句现在是假的） |

## 一·三、2026-12-17 回写：三件已决 / 已公开的事实（ADR-060）

> 这一节是**明账**：把「已经决定了的」和「已经公开了的」写下来，免得以后有人凭印象重来一遍。
> 制度依据见 `docs/GIT_WORKFLOW.md` 与 `docs/DECISIONS.md` ADR-060。

| # | 事项 | 结论 | 依据（实测） |
|---|---|---|---|
| **D1** | 提交作者身份（真名 + QQ 邮箱） | **已决：保留，不重写历史**。作者信息只存在于提交元数据，工作树里 0 命中 | owner 书面确认；重写会改掉全部 commit hash（外部克隆与仓内 SHA 索引都要跟着断） |
| **D9** | 历史里的 101 KB 语料（`fb8af77` 里的 `data-questions.js` 历史 blob = **101404 B**） | **已决：接受 + 留痕**（不改写历史）。理由：docs 侧已按「语料不入仓」执行，该文件现在已是**空数组**；`git log -S` 能查到它在早期提交里 | 备选 A（`git filter-repo` 会重写 126 条提交）、备选 C（转私有重建）都被放弃，成本 > 收益 |
| **基础设施标识** | **仓库是公有仓**（`private:false`，匿名可读）⇒ `math.zhu2006.xyz` 与 `deploy/` 的部署拓扑**已经是公开的** | HEAD 树内：该域名 **20 文件 / 64 行**（基线 `ee36299` 为 17 文件 / 61 行）；**公网 IP 在工作树里 0 命中**（只在 `origin` 的 remote URL 里，以及基线**之前** 5 个旧提交的历史里，已在 `bf3bcf0` 脱敏） |
| **推论（写给下一个人）** | 因为仓库早已公开，**任何新增的部署细节都等于公开**。要改公开面（新域名 / IP / 拓扑 / 作者身份）⇒ 先问 owner | 这一条已写进 `docs/GIT_WORKFLOW.md` §8 第 7 条 |
| **仍欠** | `README_EN.md`（英文入口未建） | 2026-10-09 就挂着，至今未做 |

## 二、待决策项（发布前必须定）

> **2026-10-09 更新（决策人给了参照物）**：以他自己的开源项目
> [`zhushenghui123/whale-moe`](https://github.com/zhushenghui123/whale-moe) 为**风格基准**：
> 中文 `README.md` + `README_EN.md` 双语 · MIT · `THIRD_PARTY_NOTICES.md` ·
> **不使用** `.github/`、`CONTRIBUTING`、`CHANGELOG`（保持极简）；
> README 结构 = 顶部图 + `# emoji 标题 · 中文副标题` + 一行 pitch（含英文关键词行）+ 徽章行
> + 目录 + ✨特性/🖼️形态/🚀快速开始/🏗️架构/🧩开发/🔒安全/❓FAQ/🗺️路线图/📜致谢与许可。
> **账号**：`zhushenghui123`（他公开项目用的身份就是这个 handle，不露真名）。
> ✅ 已按此风格重写 `README.md`（本轮提交）；✅ 2026-12-16 补三张 **fixture 实例**截图（`docs/screenshots/01-today.png` · `02-qbank.png` · `03-detail.png`：`generators/` 固定 seed 产物 + 独立 data 目录，画面无真题原文 / 凭据 / IP / 真名）；⏳ 仍待补 `README_EN.md`。

1. **GitHub 账号与仓库名**：发布到哪个账号（个人 / 组织）？仓库名 `math-drill` 还是别的（如 `yanshu`）？
2. **基础设施标识**：
   - 方案 A（推荐）：**域名保留**（那是项目自己的品牌），**服务器 IP 换成占位符**（`<your-server>`）——IP 会变、且暴露机房位置；
   - 方案 B：两个都保留（deploy 文档"照抄即用"的价值最高）；
   - 方案 C：两个都脱敏（最保守，但 deploy 文档要读者自己替换）。
   ⚠️ 注意：**改内容只影响新提交**；历史里的字符串仍在（要彻底清得重写全部提交，本次不建议）。
3. **提交作者身份**：保留真名 + QQ 邮箱，还是统一改成昵称 + GitHub noreply 邮箱（**需重写历史，所有 commit hash 会变**）？
4. **发布范围**：整个仓库（含 `docs/` 里全部设计与复盘）还是只发代码 + 架构文档？本仓 `docs/` 里含大量"决策人 / 质检"协作痕迹，是本项目的特色，也可能偏"内部日记"。

## 三、发布步骤（决策定了一小时内能做完）

```bash
# 1) 一次性：登录（交互式，token 不经过任何人的会话）
gh auth login

# 2) 重写 README（面向公众）+ 按 §二 的口径做脱敏提交
# 3) 建仓并推
gh repo create <账号>/<仓库名> --public --source=. --remote=origin --push
#    或：用户在网页建空仓 → git remote add origin … && git push -u origin master
#    ✅ 本仓分支已 `git branch -m main master`（2026-10-09，对齐 whale-moe 的默认分支；回滚 = `git branch -m master main`），
#       并已 `git branch --set-upstream-to=backup/master master` ⇒ 裸 `git push` 可用。

# 4) 发布后立刻做三件事
#    · 开 Issues + 在 README 写清"这是个人项目、不承诺维护/答疑"
#    · 把 `docs/OPEN_SOURCE.md`（本文件）里的审计结论留在仓里，作为"我们查过凭据"的凭据
#    · 服务器侧的备份远端（root@…:/root/git-backup/math-drill.git）继续保留，和 GitHub 双备份
```

## 四、发布后维护约定（草案）

- **凭据红线不变**：任何 key/token/口令继续只落 600 文件，**永不入仓**（本文件的审计就是这条的执行记录）。
- **语料不入仓**：题目/教材/OCR 产物继续 gitignore；对外只放**生成器**与**格式契约**。
- **上游礼貌**：fork 自 `111wukong/kaoyan-math-tutor`，README 顶部保留归属，不删 `ATTRIBUTION`。

## 五、发布结果（2026-10-09 晚）

| 项 | 值 |
|---|---|
| 仓库 | **https://github.com/zhushenghui123/math-drill**（public） |
| 推送的 HEAD | `bf3bcf07293384a9b770444fd6413c18f473030d`（180 个跟踪文件） |
| 推送方式 | SSH（`~/.ssh/config` 把 github.com 映射到 ssh.github.com；443 被掐，**显式 `-p 22` 才通**），第 3 次尝试成功（`* [new branch] master -> master`） |
| ⚠️ 复核待办 | 推送成功后 GitHub 立刻变得不可达（`github.com` TLS EOF / `api.github.com` EOF / `ssh 22` connection closed），所以**"远端 HEAD == 本地 HEAD"这一步我只拿到 git 的成功回执，没有独立复核**。网络恢复后要补：`GIT_SSH_COMMAND='ssh -p 22' git ls-remote origin refs/heads/master` |
| ⚠️ 默认分支待改 | 建仓时 GitHub 给了默认分支 `main`（并不存在），本仓实际分支是 `master` ⇒ 网络恢复后执行：`gh api -X PATCH /repos/zhushenghui123/math-drill -f default_branch=master` |
| 发布后第一批提交（计划） | `README_EN.md` + 三张 fixture 实例截图（画面无真题原文 / token·QR / IP / 真名），并把 README 顶部的徽章与图重新打开 |

**发布时的口径**（都已落在此前提交里）：工作树 **IP 0 残留** · README **断链 0** · 暂存区 **无 `data/`+`references/`** · `refcheck` 全绿。
