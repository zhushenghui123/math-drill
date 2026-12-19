# Git 工作流（研数 · ADR-060）

> 这份文件是**制度**，不是建议。它**修订**了本仓此前的口头红线
> 「我不做 git 写操作」（`docs/DECISIONS.md` ADR-045 / ADR-046 两处原文，见 ADR-060「被修订的旧红线」）。
> 决策与代价记在 `docs/DECISIONS.md` 的 **ADR-060**；这里只写「怎么做」。

---

## 1. 一句话

**先有更新单，再分四档走；推之前跑 `scripts/prepush_check.sh`，红了不推。**

## 2. 四档（谁能做什么）

| 档 | 含义 | 谁批 | 允许的动作 | 不允许 |
|---|---|---|---|---|
| **A** | 只读 | 不需要 | 读代码、读文档、跑测试、量数字 | 任何写仓动作 |
| **B** | 本地提交 | 一份更新单（§3） | `git add` · `git commit` | **推送**；改已推内容 |
| **C** | 推送 | **评审回件判「可推」+ owner 一句「推」** | `git push backup master` · `git push origin master` | 任何形式的 `--force` |
| **D** | 改写历史 | **默认禁**；要专门拍板 + 通知 fork | `git filter-repo` 等（只在「已公开且真泄密」时考虑） | 顺手做、为了好看做 |

**C 档的两个前置（缺一不可）**：
① 评审回件里的判定是「可推」（不是「改完再推」）；
② owner 明确说「推」—— **agent 不许自己判断"绿了就能推"**。

## 3. 更新单（每次 B 档之前必须有，七段）

```markdown
### 仓库更新单 · <主题>（<日期>）

1. 目标：<一句话>
2. 入库清单（逐组一句话理由 + 属于哪批工作）
3. 不入库清单（工作区里有但本次不进的，逐条给理由）
4. 提交切分：第 1 条 <标题>（含哪些文件）；…
5. 门禁实录：`scripts/prepush_check.sh` 的**完整输出尾部**
6. 风险 / 回滚 / 已知未做
7. 历史影响：本次是否新增/改动 `deploy/`、`docs/OPEN_SOURCE*`、公开面敏感文件？
   —— 有 ⇒ 必须写明「评审已过」的那一条判定
```

**第 7 段是 2026-12-17 之后新加的**：它管的是「这一单会不会改变仓库的公开面」。
（教训：一次没有更新单的直推把真实域名多写了 3 行，而**仓库是公有仓**这件事是推之前才现查的。）

## 4. 推送前门禁

```bash
scripts/prepush_check.sh          # 全量：四类扫描 + 全部门禁组（约 8–10 分钟）
scripts/prepush_check.sh --quick  # 只跑 refcheck + 研数 unittest + 插件测试 + 四类扫描
```

跑什么、为什么这么跑：

| 段 | 内容 | 依据 |
|---|---|---|
| **1 快照** | HEAD、暂存数、未暂存数、领先/落后 origin、backup 落后条数 | 落后 origin ≠ 0 ⇒ 停（可能有别人推过） |
| **2 四类扫描**（在 `--cached` 上） | ① 凭据形状 ② 大文件（**A 判总大小 / M 判净增**，阈值 204800 B）③ 语料/运行时数据/产物 ④ 敏感文件名 + 公网 IP | 只查「进得了这次提交」的东西 |
| **3 门禁组**（在**暂存区快照**上） | refcheck · 研数 unittest（discover）· 插件 `node --test` · 教练 pytest · 黑盒契约对拍（`--strict-new`）· 离线评测 · 前端 typecheck/vitest/build 两态 | **K3**：`git checkout-index -a --prefix=<tmp>` 导出 index 再跑，**不跑工作树** |

**K3 为什么必须**（事故依据）：`bridge/api.py` 曾只暂存了半个 hunk —— 工作区 252 项全绿，
而**暂存区快照缺 `MAX_BODY_BYTES`** ⇒ 所有 POST `NameError → 500`。
**「工作树绿」不等于「要推的东西绿」。**

**fail-closed**：脚本里读不到 blob、缺 `.venv`、缺插件 `node_modules` ⇒ 直接算红。
扫描命令一律 `|| true` 包住（`grep` 零命中会返回 1），但**失败必须打印出来**，不许静默跳过。

**三条人工检查（脚本做不到，仍是你的活）**：
① 逐文件三问：谁的？哪批？能不能晚点？
② 计数同步：测试数 / 真值树 / ADR 号；
③ ADR 缺位：现在时陈述里不许留「计划做但没做」。

## 5. 推送

顺序**固定**：先 `backup`（VPS 上的裸仓、非公开 ⇒ 先钉回滚锚点），后 `origin`（GitHub，唯一"推出去就收不回"的一步）。

```bash
git push backup master:master   # 回滚锚点，先做
git push origin master:master   # 再推 GitHub
git ls-remote --heads origin    # 验收：master 的 sha 必须 == git rev-parse HEAD
git ls-remote --heads backup    # 同上
```

- **behind ≠ 0 ⇒ 停**：先看是谁推的（不自行 merge / reset）。
- **非 fast-forward ⇒ 停**：把完整报错贴出来，**绝不加 `--force`**。
- 推完必做验收：`git ls-remote origin master == git rev-parse HEAD`。
  依据：本机曾出现「push 报 `closed by remote host` 但其实成功了」与「报成功其实没有」两种。
- ⚠️ **本机直连 `ssh.github.com:443` 会间歇被重置**（`Connection to ssh.github.com closed by remote host`）。
  可靠通道 = 本机 mihomo 的 SOCKS5：
  `git -c core.sshCommand='ssh -o ProxyCommand="socat - SOCKS5:127.0.0.1:7891:%h:%p" -o BatchMode=yes' push origin master:master`
  （只加 `ProxyCommand`，仍用既有 SSH key；**不要**为此改成 HTTPS + token 写进命令行。）

## 6. 防攒批红线

**未推提交从不超过 3 个主题 / 5 条提交 / 7 天。** 超了就先推（或先评审），不许继续摞。
理由：攒批会让评审看清楚的成本指数上升，于是评审变走形式——那就等于没有评审。

## 7. 回滚与事故处置

| 情形 | 做法 |
|---|---|
| 本地提交有问题（**未推**） | `git reset --soft HEAD~1` / 单文件撤 —— 无条件允许 |
| 已推的**内容错误** | `git revert <sha>` 再推；**不** reset + force |
| 已推的**泄密**（凭据 / 语料） | **先换凭据**（力度 > 清历史），再考虑 D 档重写 + 事故单 |
| 已推的只是**切分/描述不好** | **不处置**（重写已公开历史会破坏外部克隆与仓内 SHA 索引） |
| 误提交了他人并行改动 | 立刻 `git revert` 那条，并查是否连带推了别的 |
| 推送到一半断了（backup 成功、origin 失败） | 报告状态即可（两个 remote 独立），重试**不加 `--force`** |

## 8. 红线（不做的事）

1. 不 `--force` / `--force-with-lease` / `--mirror` / `--all` / `--tags`（要推标必须先问）。
2. 不 rebase / amend / reset **已推**的提交；不 `reflog expire` / `filter-branch`。
3. 不把凭据写进命令行参数、文件、日志或回复；发现明文只报**位置**，不回显值。
4. 不 `git add -f` 绕过 `.gitignore`（语料 / `data/` / `references/` / 产物 / `*.db` 永不入库）。
5. 不改 GitHub 仓库可见性 / 分支保护 / 协作者（那是 owner 的事）。
6. 不在「评审回件 + owner 一句『推』」之前做 C 档。
7. 不代 owner 决定「公开面要不要露」（域名 / IP / 作者身份）——**现状：本仓是公有仓**，
   任何新增的部署拓扑细节都等于公开，要先问。

## 9. 一条已登记的历史例外

2026-12-17 那次 **19 条提交的无规划直推**（含 `0d99a3c`，并连带 23 条尚未放行的提交一起公开）
违反了当时的口头红线。它不是「没被发现的违规」，而是**有记录的例外**：
事实与原因写在 `docs/DECISIONS.md` **ADR-060**「例外登记」一节，并据此把红线改写成上面这四档制度。
—— 制度的价值在于「下一次不用靠记性」，不在于「永远没有人越线」。
