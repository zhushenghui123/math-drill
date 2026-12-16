# 语料矫正方法论 **v2** —— OCR 入库之后：改什么、按什么顺序、拿什么当证据

> 2026-12-16。v1 是**线代一本**的九轮复盘（ADR-039…047）；v2 是**其余 8 本也跑完之后**重写的通用版
> （ADR-049…056，9 个 bank / 6072 题）。
>
> 与 `docs/DATA_PIPELINE.md` 分工：那边管**入库前**（OCR 选型 / 切题 / 二次校验 / 验证分级门），
> 本文管**入库后**的四种病 —— **乱码噪声 · 错切错标 · 错判 · 假绿闸**。
> 读者假设：你要给第 10 本书跑矫正，或者要评审别人跑得对不对。

---

## 0. 收工快照（2026-12-16 17:45）—— 本文的数字只从这里引

```text
question_provenance   6072 题 / 9 bank
  verify='agent_rated'  3661   ← 练习池（README 里那个「练习池」就是它）
  verify='unverified'   2411
```

| bank | n | 入池 | 净退率 | 主症（一句话） | ADR |
|---|---:|---:|---:|---|---|
| jmdw-xiandai | 676 | **627** | 7.2% | `\|` 两义性（条件概率 vs 绝对值）· array 列声明 | 039–049 |
| zheda-quanjie | 311 | **235** | 24.4% | 全库 KaTeX 密度最高（12.9%）· OCR 乱码 + 跨题引用 | 051 |
| jmdw-gailv | 641 | **515** | 19.7% | `P(B\|A)` 竖线 · 分布表 · 56 组重复题 | 052 |
| jmdw-gaoshu | 1338 | **1193** | 10.8% | 题干吞解答 · 尾挂下一节知识要点 · 缺图 | 053 |
| tongji-quanjie-1 | 757 | **468** | **38.2%** | **segmentation 崩了**（题解分离 / 两块并一题） | 054 |
| tongji-quanjie-2 | 526 | **403** | 23.4% | 空解答 · 选项掉进 solution | 055 |
| tongji-jiaocai-1 | 677 | **158** | 只判了 191/677 | 教材正文尾挂 · 题干只有定义式没设问 | 056 |
| tongji-jiaocai-2 | 567 | **62** | 只判了 64/567 | 同上 | 056 |
| zheda-jiaocai | 579 | **0** | 未开始 | — | 056 |

**净退率** = 1 − 入池 ÷ n。它是本书的**体检体温计**：

- **> 10% ⇒ 先查根因，别急着退**。`tongji-quanjie-1` 的 38.2% 不是题目坏 ——
  空 `analysis` **154** / 空 `stem` **32**（集中在 习题 7-10 的 83/219、4-3、4-4、4-5），
  块流显示「题干 1–25 连着排，之后才是编号解答 1–25」（**题解分离**）、「一块摆两道题」、
  `s0274`/`s0275` **共用同一 gid 3187** ⇒ 系统性缺陷，**必须重做 segmentation**，退池只是止损。
- **< 8% 的孤立坏题**才适用「宁退不改」（线代 7.2% 就是这么处理的）。

> 配套件在哪：语料本体、QA 产物（`batch-*.json` / `verdict-*.json` / 盲抽报告）、渲染探针
> （`probes/`）与 `RUBRIC2.md` 在**仓库外**的私有工作区；入仓的是流水线脚本 + 契约。
> 所以本文里的 `probes/*` 路径是「你家那台机器上的约定」，喂给新机器时要自己重建一份。

---

## 1. 一句话骨架

> **结构先于文本 · 量化先于动手 · 闸门先于宣称 · 修根因先于修数据。**

| 纪律 | 反例（真实发生过的） |
|---|---|
| **结构先于文本** | 先按字符串 `replace('中','')` 洗标题 ⇒ 把题干里的「中」也删了；正解是拿 `blocks` 的 gid + 块类型说话 |
| **量化先于动手** | 「渲染通了」= 只跑了 `stem`；`options`/`analysis` 从没测过（676 题里 7 条 analysis 是坏的） |
| **闸门先于宣称** | `throwOnError:true` 全程不报错，但 `autoLatex` 静默吃掉了全库 1364 个字段的字符 |
| **修根因先于修数据** | 数据是一次性的、管线是永久的 —— 先改 `join`/`split`，再补数据（`segment_hybrid` 忘过滤 `NON_QUESTION_TYPES` ⇒ 1099 块噪声被缝进正文；只在库上清，重跑 segmentation 会再脏一次） |

---

## 2. 五层模型（每层一个 owner、一个闸门）

| 层 | owner | 负责 | 闸门 |
|---|---|---|---|
| **L0 书契约** | `backfill_structure.py` 的 `BOOK_PROFILES` · `fuse_textbook.py` · `dedupe_duplicates.py` | 这本书的**章节文法**、有没有内联解析、与哪本全解成对、跨书重复 | 章/节填充率 · 匹配数 · Union-Find 连通分量 |
| **L1 渲染** | `frontend/src/components/math/{autoLatex,stemSummary}.ts` | 题面「**显示对**」 | 三栏探针 + 字符守恒 + KaTeX `throwOnError` + 数学段括号配平 |
| **L2 数据** | `migrate_book.py` 串起 `backfill_structure` / `strip_nonquestion_blocks` / `clean_ocr_junk` / `strip_title_fragments` / `dedupe_duplicates` / `split_question_types` / `normalize_array_specs` / `recheck_practiceable` | 题「**切对、洗对、标对**」 | 结构硬不变量 + 干跑数字 + `refcheck.py` |
| **L3 语义** | `rate_practiceable.py` / `apply_practiceable_ratings.py` + `RUBRIC2.md` | 题「**判对**」（能不能练 / 难度） | 覆盖 100% · `bool` 类型 · 双源或盲抽 |
| **L4 审计** | `corpus_audit.py` · 全库渲染扫描 | 抓「**闸写了却没跑**」 | `FAIL 0`（当前 24 条断言） |

**两条铁律**：

- **判分路径（`core/judge.py`）永不接模型** —— 模型只出现在 L3 的**准入判定**里。
  「判分路径不用模型」要按**权力**读：`verify` 是**准入否决权**（它不决定作答对错）；
  `choice` 双源对拍也是**否决权**（绝不拿模型答案覆写 canonical）。
  **模型一旦写 canonical 或改题干数值，就是越界。**
- 落库永远走窄路：**只写 `verify` + `agent_difficulty`**（`apply_practiceable_ratings.py`）。
  绝不跑 `import_candidates.py` —— 那会把清洗后的题干冲回清洗前。

---

## 3. L0 书契约（v1 漏掉的那层，最容易踩）

**三件事，每样都要「按书」写死**：

1. **标题文法**：`第X章` / `第X节` / `§` / `习题N-M` / `总习题` … 各书不同，不能一套正则打天下。
   `backfill_structure.py` 的 `BOOK_PROFILES` 就是这张表；**`习题N-M` 可以反推章号 N**。
2. **有没有内联解析**：全解类书（习题解答集）的「解」在题面下面；教材只有题、解析在别本。
3. **与哪本全解成对**：教材的空解析要靠**跨书匹配**补（`fuse_textbook.py`：6-gram 召回 →
   SequenceMatcher ≥ 0.9 → 抄 `analysis`，打 `answer_source='cross_book'` + `verify='unverified'`，
   因为那条是另一本的重复、不进池）。

**判据（防呆）**：

- 章填充率 = 0 或节填充率 = 0 ⇒ **先怀疑文法没对上**，别写「这本书没有节」。
  （旧实现只认吉米多维奇文法 ⇒ 同济 4 本 `section` 命中 0、`tongji-quanjie-2` 章 0。）
- `--pages` 的**默认值必须是什么都不截**。旧默认 `--pages 364` 把高数 501 页 / 同济 441 页 /
  浙大 426 页的书**截掉 616 题** —— 这种「默认值沉默失血」比任何 bug 都贵。
- 去重靠 `question_provenance.blocks` 的 **gid 连通分量（Union-Find）**，不靠相似度贪心
  （贪心两两配对会漏 3 条以上的重复簇）。相似度召回也要换倒排，别 O(N²)（全库 1840 万对）。

```bash
python3 scripts/backfill_structure.py --book BOOK            # 干跑
python3 scripts/backfill_structure.py --book BOOK --apply
python3 scripts/fuse_textbook.py --textbook BOOK --solution SOL --apply
```

---

## 4. L1 渲染层：四条闸 + 每个 bug 一条回归钉

**手法流程（一个 bug 从报错到钉子）**：

1. 探针吐**报错原文**（`Expected group as argument to '\right'` / `Expected '\right', got 'EOF'`）
2. 拿报错去对源码分支（`autoLatex` 的 `|…|` 扫描 / 裸上下标的尾部裁剪 / 定界符包裹的环境块）
3. 认根因：**`|` 两义性**（绝对值 `|A|` vs 定界符 `\left|` vs **条件概率** `P(B|A)`）
   + **结构不完整时不允许收尾**
4. 改完**全库 diff**：输出变化**仅 N 个字段**（正是那 N 条）⇒ 证明「零附带」

**四条闸，缺一不可**：

- **三栏探针**：`stem` + **逐项** `options` + `analysis` → `katex.renderToString({throwOnError:true})`；
  传 `displayMode`；**含 `$` 的字段单独计数**（守恒闸按设计跳过它们，但 **KaTeX 错不跳** ——
  曾经 192 个含 `$` 字段里有 34 个 KaTeX 错，全被「跳过」藏了）
- **字符守恒（独立闸）**：`autoLatex(text).replace(/\$/g,'') === text`
  —— 它才抓得到「静默吃字」：KaTeX 不报错、屏幕上只是公式变短
- **数学段括号配平**（v1 之后补的第 4 道闸）：`|` 静默错包就是它抓的
- **回归钉**：每条 bug 的**原始字符串**进单测，**并证明旧实现上会红**（见下面「假守卫」）

**踩过的坑**：

| 坑 | 说明 |
|---|---|
| KaTeX 不报错 = 坏了 | 尾部裁剪吃掉 7 根 `\|A\|^{3}` 的左竖线 → 变成 `A\|^{3}`，**渲染成功**、语义错 |
| 静默错包 | `P(B\|A) = P(B\|\overline{A})` 的两根竖线被当 `\|…\|` 绝对值（概率 17 / 全库 30 字段），检验闸全绿 → 修法：`\|` 落在**未闭合括号**里就是条件概率竖线（`bracketDepthAt()`） |
| 假守卫 | 测试输入走不到被改的分支（`delimBalance()` 零执行）⇒ 「守卫」永远绿。**改完要拿旧实现回放证明它会红** |
| 正则退回 | 改用「按下标扫描 + 奇偶计数」替代正则裁剪；`\left`/`\right`/`\middle`/`\big` 家族要一起认 |
| 列表摘要走的是另一套实现 | 只修 `parseRichText`（刷题页）不够，**列表摘要** `summarizeStem` 走 `scanStructure`（ADR-047） |
| 摘要占位胶囊要由定界符给语义 | `\|`→行列式 · `[]`/`()`→矩阵 · `\{…\right.`→方程组；不能由环境名给（`array` 不在 `ENVIRONMENTS` ⇒ 兜底「公式块」⇒ 单独喂 KaTeX 直接 `ParseError`） |
| 环境与 `\right` 之间有夹缝 | `findDelimitedEnv` 要允许 `\end{env}` → `\right` 之间 ≤200 字符（`, \quad \alpha>0`）；没有 `\right` 也要吃 |

**L1 的通用性**：这一层的修法**跨书直接生效**（`autoLatex` 是全书共用的），所以 8 本书的
渲染硬错从 **161 题 / 167 字段**一路降到 **80 题**，且**池内 0**。修这 80 条与线代同法（报错 → 分支 → 钉子）。

---

## 5. L2 数据层：修「产生脏数据的源头」，不只是清数据

**顺序（错了要重来）**：

1. **源头**：`segment_hybrid.py` 拼 `stem`/`solution` 时跳 `NON_QUESTION_TYPES`
   （header / footer / page_number / doc_title / page_footnote / index）+ **撞到下一节标题就 `break`**
2. **已入库清洗**（零模型、只读打开）：
   `strip_nonquestion_blocks.py` → `clean_ocr_junk.py` → `strip_title_fragments.py`
3. **结构闸**：`recheck_practiceable.py` 的 `balanced()`（转义感知）· `env_balanced()`（**按名**配平
   `\begin/\end`）· `structurally_complete()` · `array_overflow()`（深度感知、`|` 不算列、
   `*{k}{c}` 展开、`\&` 不算分隔）
4. **题型分轨**：`split_question_types.py`（选项起点**从右往左**找、答案字母取**结论句**、
   前 4 字有否定词就跳过、`(\mathrm{A})`/`（A）`/`\tag{A}`/`(Å)` 都要认；
   `is_proof()` 要看 **analysis 是否以「证」开头**）
5. **列声明归一**：`normalize_array_specs.py`（`\begin{array}{cc}` 补到实际列数，**只改 spec 不动内容**）

**防误删的三件套**：

- **白名单**：`strip_title_fragments` 要排除「也出现在正文块里」的串
  （`齐次线性方程组` / `矩阵的秩` 是常用词，见字就删必翻车）
- **锚点**：只删**接缝上**那一次；短文本只在**接缝**删（全局 `replace('中','')` 干跑就炸）
- **合并**：`merge_spans()` 去重 + 合并重叠（`s0577` 两块同义页眉连切两刀吃掉 11 字合法解析）

**每本书要重做的事**（都要 `--book`，别继承上一本的状态）：

- `BOOK_PROFILES` 没有这本书 ⇒ 先补文法，再跑结构
- `--snapshot` 必须 **per-book**（`data/candidates/<book>.post-junkclean.json`）——
  旧默认硬编码 `xiandai`，跑别的书会把线代那份覆盖成空（真发生了，损失一份 QA 快照）
- **干跑一律 `?mode=ro`**，`--apply` 前先备份：`sqlite3.backup()` → `data/backups/`
- 每次改完报「**改了几题几处**」全库数字（没数就没法评审）

**一条命令**（v2 新增）：`scripts/migrate_book.py --book BOOK [--apply]` =
backup → backfill → strip → clean → title → dedupe → split，一本书的 L2 流水线。

---

## 6. L3 语义层：可练性判定（rubric 写死，不给自由裁量）

### 6.1 四条硬判据（RUBRIC2，逐条照抄）

1. **题干 / 选项语义一票否决** —— 存在**改变题意或答案**的 OCR 错（`A^{-}` 本应 `A^{*}`、
   `a_{ij} = -a_{ij}` 本应 `-a_{ji}`、`Q^{-1}AQ = A` 本应 `= \Lambda`）、选项缺失 / 标号粘连 /
   四个选项挤成一坨、缺图（题干写「如右图」）、**解答被抄进题干** ⇒ `practiceable=false`。
2. **只缺「证明」二字的完整命题 ⇒ `true`**（它归 `proof`，不该因为少两个动词被踢）。
3. **版面噪声按位置切分**（块级清洗已做完，残留的才算）：
   落在 `stem`/`options` 且破坏公式或选项结构 ⇒ `false`；
   落在 `analysis` 造成**数值答案粘连**或**尾挂大段下一节知识要点** ⇒ `false`；
   只落在 `analysis` 正文、不动推导与最终答案 ⇒ `true`。
4. **重复题不归你判**（确定性脚本按 gid 去重）。因此**禁止**出现
   `stem_ok=true && solution_ok=true && practiceable=false` —— 两栏都 OK 就必须 `true`。

### 6.2 追加口径（跑完这 8 本才定下来的，v2 新增）

| 情形 | 判 |
|---|---|
| 编号前缀残字（`例N` / `图N.` / `*` / 题号） | `true`（版面残字） |
| 解侧图注插图、水印替换符号、`\,` 空距噪声（**邻行可复原**） | `true` |
| 解侧中间量符号残、终式正确 | `true` |
| 题干单处残字**不改数学** | `true` |
| 解侧**终式**单处 OCR，紧邻一行有**正确版本** | `true`（盲抽口径是 `minor`，**不是** `fatal`） |
| 「利用例14 / 上例 / 第一章第九节例7 的结果」，**结论在解内已写全** | `true` |
| 同上，但**数据只在别题**（题干不自足） | `false`（跨题引用，各书 false 的主因之一） |
| 尾挂 **523 字且含新标题**（下一知识块正文） | `false` |
| 尾挂 209 字**同节正文延续** / 104 字同节总结 / 「习题3-4」式下节标题末尾残留 | `true` |
| 题干只有定义式、**没有设问** | `false` |

判「选项缺失」之前**回查库里的 `options` 字段**（可能是展示层的问题，不是数据的问题）。

### 6.3 批次纪律

- **rubric 落文件**，子代理**逐条读完整题干+解答**（**绝不截断** —— 上一轮 `stem[:220]` 截断误杀 190 题）
- 批次按**字符预算**切（≤48k 字符），并发 **≤8**，`random.Random(20261216)` **打散**（跨章混洗）
- 落库前 `merge.py` 校验：**覆盖 100%** · `qid` 无重无漏 · `practiceable` 是 **bool**
- 冲突集二次重判（更硬规则：符号一票否决 / 残渣按位置 / 禁「两栏皆 true 却 false」）
- **双源对拍**（凡是要「猜」的）：`choice` 只喂 `stem+options` 让模型独立作答 ⇒ 不一致的退出判分链
- **盲抽 50**：另一个子代理、逐条读完整 stem+solution、把关键数值**重算一遍** ⇒ 报 `clean / minor / fatal`
  —— **五批盲抽 fatal 全 0**（zheda 25/25/0 · gailv 36/14/0 · gaoshu 33/17/0 · quanjie-1 28/22/0 · quanjie-2 26/24/0）

### 6.4 false 的五大成因（9 bank 汇总，按频次）

1. **跨题引用**（题干写「在第 N 题中」/「试用上题结果」，数据留在前题）
2. **题干吞解答**（`stem` 里混进「解 / 证 / 由题意」）
3. **尾挂下一节知识要点**（教材 60–83% 长度的正文尾挂）
4. **缺图**（题干引「如右图」，图没进 `blocks`）
5. **OCR 数值 / 符号错改题意**（`91.0` 应 `11.0` · `0.944` 应 `0.994` · `2960` 应 `1960` —— 结论会反转的那类）

> 这五类**都不是 L1/L2 能修的**：前四类要回原书（图 / 前题 / 正文块），第五类要靠页级重扫
> —— 所以「宁退不改」在 L3 这里**是对的**。

---

## 7. L4 审计：抓「闸写了却没跑」

**这一层是 v2 新增的，因为真的栽过**：收完 gailv/zheda 的判定之后，
`allbanks_scan` 与 `verify` 交叉发现 **23 道 `agent_rated` 有 KaTeX `ParseError`**（gailv 9 + zheda 14）,
以及 **6 道** `agent_rated` 不过结构硬不变量 ⇒ 全退。

**口径落地（写成规矩）**：

> `verify='agent_rated'` ⇔ **三栏渲染 0 KaTeX 错** 且 **结构硬不变量（brace / env / array）全过**。

- `scripts/corpus_audit.py` —— **只读、零依赖、24 条断言**（A 孤儿 · B 硬不变量 · C blocks/analysis ·
  D choice 契约 · E type 合法 · F 块级重复 · G chapter 填充 · H 难度 · I kid）。**当前 `FAIL 0`**
- 全库渲染扫描（三栏 + 守恒 + 摘要）—— **`agent_rated` 里必须 0**
- 三道老护栏照旧：`scripts/refcheck.py`（文档自洽）· `unittest` **276** · `vitest` **615**（38 文件；
  语料收口那几个小时里是 297 —— 教练页并入前端后才涨上去的，**别拿 297 当现基线**）
- **WARN 不等于通过**：B2「填空题尾 `=`」（当前 50 条）与 I1「`kid` 缺失」是启发式/待补，
  它们**不进硬不变量**（填空尾 `=` 合法：`则 |aE-A^n| = `）—— 别把启发式当契约去砍题

---

## 8. 一本书的 SOP（命令级，六步 + 每步一个闸）

| 步 | 命令 | 闸（不过不许进下一步） |
|---|---|---|
| 0 形态扫描 | 全库渲染/摘要扫描 + `SELECT bank, verify, count(*) FROM question_provenance GROUP BY bank, verify` | 出**直方图**（KaTeX 硬错 / `□` / fox / 裸选择题 / 结构空列 / 重复），数字与上一版对得上 |
| 1 结构 + 清洗 | `migrate_book.py --book BOOK`（干跑） | 「只动了 N 题」；常用词白名单**零误删**；章填充率 ≠ 0 |
| 2 结构 + 渲染闸 | `migrate_book.py --book BOOK --apply` → `recheck_practiceable.py --book BOOK --apply` | 硬不变量全过；渲染三栏 100% |
| 3 题型 | `split_question_types.py --book BOOK --apply` | `choice` 有 `options`、答案字母有 `answer_source`；无字母**不分轨** |
| 4 可练性 | 切批 → 子代理逐条读（RUBRIC2）→ `merge.py` → `apply_practiceable_ratings.py --ratings r.json --book BOOK --apply` | 覆盖 100% · 无重无漏 · bool |
| 5 收官 | `corpus_audit.py` + 渲染回扫 + `refcheck.py` + 单测/vitest + **盲抽 50** | `FAIL 0` · 回扫 0 退 · 盲抽 **fatal 0** |

**停手条件（写在事前，别事后找理由）**：

- 净退率 > 10% ⇒ **停，回第 0 步找根因**（本轮 `tongji-quanjie-1` 就是这么停下的）
- 盲抽 fatal > 0 ⇒ 判定口径有问题，**重判那批**，不是补一补就过
- 闸退题 > 判 false 的 10% ⇒ 说明批次 rubric 与 L1/L2 口径不一致，**对齐 rubric 再跑**

---

## 9. 反模式 / 事故（一个字都别再犯）

| 事故 | 根因 | 修法 |
|---|---|---|
| `strip_title_fragments` 把 VLM 英文 footer 当**标题池** ⇒ 删 `(x) ` / `text` ⇒ 高数 q170/q493 公式被切（`F^{\prime= \pi`） | `find_hits()` 把**任何**非题目块都当标题池 | 标题块**必须含 ≥3 个汉字** + `MAX_TITLE=200`（上万字 VLM 复读会把 O(L²) 卡死） |
| **恢复没生效**：从备份恢复后跑 `split_question_types --source snapshot`，坏的 stem 又回来了 | `data/candidates/*.pre-split.json` 是**坏状态那次**写的 | **快照与库状态绑定**：重跑前先确认快照是好的那一份，必要时删掉重生成 |
| `snapshot` 默认路径硬编码 `xiandai` | 一跑别的书就覆盖线代快照 | per-book 默认 `data/candidates/<book>.json` |
| 文档写「`{}` 与 `\begin/\end` 配平」，代码只检了 `{}` | docstring 与实现背离 | 补齐 `env_balanced()`，并把一次性修补加 `legacy` 闸（只对某一本生效） |
| 干跑 60s 不出结果 | `_longest_in` 在万字块上 O(L²) | `MAX_TITLE` 上限 |
| 全库 1840 万对相似度比对 | `SequenceMatcher` O(N²) | 6-gram **倒排召回** → 再精算 |
| 判「选项缺失」误判 | 盲抽只导了 `stem/solution`，没导 `options` | 判之前回查库字段 |

---

## 10. 挂账（已知未修，谁接手谁认领）

1. **`tongji-quanjie-1` 重做 segmentation** —— 38.2% 净退率的根因（题解分离 / 两块并一题 / 同 gid 重复）
2. **教材 9 批判定没跑**（`jiaocai-2` 的 02–04 · `zheda-jiaocai` 6 批，batch 文件已切好）
3. **`kid` 缺失**（`corpus_audit` I1 WARN：gaoshu 130/1193 · quanjie-2 90/403 · quanjie-1 78/468 ·
   zheda-quanjie 38/235 · jiaocai-2 18/62 · gailv 13/515 · jiaocai-1 11/158；另 G 章**已填充**
   gaoshu 1182/1193（缺 11））
4. **`clean_stems.py` 拍平的分布表** ⇒ `\X`/`\Y` 16 处硬错 —— 该在 **L2 离线**归一，不该让 L1 兜
5. **双源对拍只覆盖 `choice` 答案**；可练性/难度的第二来源（Cohen's κ）还没有
6. **`math-verify` PoC** 缺 `sympy`/`math_verify`（本仓不许装包）
7. **L3 方差治理只做了一半**：已上 RUBRIC2 + 跨章混洗打散；**金标锚点 + 10% 双盲复判（Cohen's κ）**
   还没做 —— 批次间口径是不是一致，目前只能靠盲抽 50 事后验证（各批 false 率 0%–25%）

---

## 附：v1 → v2 改了什么

| | v1（ADR-039…047） | v2（ADR-049…056） |
|---|---|---|
| 层 | 三层（L1/L2/L3） | **五层**（+ **L0 书契约**、+ **L4 审计**） |
| 适用范围 | 「L1/L2 100% 通用」 | **修正：脚本本是一本书的特化**；通用化 7 处改造（BOOK_PROFILES / `--pages` 无默认 / per-book snapshot / options 不当文本切 / Union-Find + 倒排 / `env_balanced` / `\(` 不吞） |
| 数字 | 线代 676 | **9 bank / 6072 题**，池 **3661**（见 §0） |
| 判据 | 软性「宁可严一点」 | **RUBRIC2 四条硬判据 + 追加口径表**（§6） |
| 闸门 | 三条探针闸 | **四条**（+ 数学段括号配平）+ **回扫纪律**（§7） |
| 结论 | 修数据 | **系统性坏形态必修根因；净退率 >10% 触发根因排查** |
