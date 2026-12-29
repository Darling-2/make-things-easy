# 角色提示词、Checker 与输出质量评测 —— 调研与落地建议

- 日期：2026-12-29（原始调研基线 `main` @ `f778345`；复核已更新到 `main` @ `7b7eeaf`，
  行号按复核时的源码校对，`changes.patch` 在该基线 `git apply --check` 通过）
- 范围：`roles/`、`src/agent_stack/agents/`、`src/agent_stack/flow/`（C1/C2/E1/C3/C4/F1 提示词与解析）、
  `src/agent_stack/ops/checker.py`、`src/agent_stack/flow/quad_verdict_rules.py`
- 交付：本目录 `REPORT.md` / `SOURCES.md` / `EVAL_CASES.md` / `VERIFY.md` / `changes.patch` / `eval/`

## 0. 一句话结论

**程序层面自洽，提示词层面漂移，评测层面空白。**
"测试阶段统一路由到 doubao、允许同模型在独立上下文检查、单家族降级并抬到 0.75 阈值"这套设置在代码层是
fail-closed 的（降级审查缺分数就判返工），逻辑没问题；但

1. **同一份 checker 输出 schema 在仓库里有四份副本**，字段集互不相同，且其中一份（终审）连 `severity`
   都没有——`severity` 缺省按 blocker（`src/agent_stack/agents/checker.py:79`），于是**终审的每一条 nit
   都会阻断交付**；
2. **判分阈值（0.5 / 0.75）从未出现在给裁判看的提示词里**，裁判不知道自己给的分数会被程序按阈值复核；
3. **缺陷位置没有任何"必须真实存在"的约束**，一条编造的 `src/x.py:123` 会被当作可执行缺陷发给生产者；
4. **C1 计划提示词没告诉 planner `outreach` 这个字段**，而确定性闸会因缺它直接打回；
5. **仓库没有任何标注集**，所以"同模型独立上下文到底查出了多少缺陷、误报多少"这个问题**目前无法回答**——
   这正是本次方向要补的洞。

本报告给出 15 条可核验外部来源、10 项带 `file:line` 的差距（G1–G10）、12 条按优先级排序的建议
（P0×5、P1×4、P2×3），以及一套**离线可回放**的 golden 案例集（20 例）与评分表。
（复核：15 条来源链接均已实际抓取核对标题与摘要，见 `SOURCES.md` §复核记录。）

## 1. 做法

- **调研**：先查官方文档 / 论文 / 开源仓库 / issue，再看二手材料；所有结论都能追到 §2 的 URL。
- **只读检查**：把 C1/C2/E1/C3/C4/F1 六道闸的**提示词来源**、**材料装配**、**输出解析**、**降级规则**
  四段链路逐段对齐，找出"提示词说的"与"代码做的"之间的差。
- **实验**：主工作区全程只读；改动在 `/tmp/mte-prompt-eval`（`git clone --shared` 的独立副本）里做，
  最后导出 unified diff。
- **区分**：下文严格区分「调研事实（外部可核验）」/「仓库现状（本地可复现）」/「建议（我的判断）」/
  「尚未验证的推测」。

## 2. 调研事实（外部来源见 SOURCES.md）

### 2.1 结构化输出 / JSON schema 约束

| 事实 | 来源 |
|---|---|
| 用形式语言约束解码可以**保证**输出符合 schema，但多数实现会带来额外开销，且**约束不当会显著降低任务准确率**；DOMINO 通过子词对齐做到几乎零开销 | S10 |
| LLM 裁判输出的"格式对不上"与"内容不合格"是两类问题，前者应该由**约束**解决，不该靠提示词祈祷 | S10；本报告推论 |
| Anthropic 的工程结论：**先用确定性工作流，复杂度按需再加**；提示词是最后一道旋钮，不是第一道 | S14 |

**对本仓库的含义**：本仓库的 `core/jsonx.find_json_object`（`src/agent_stack/core/jsonx.py:33`）已经
把"从自由文本里抠 JSON"做成了确定性兜底，这一条路线是对的。**不建议**为此引入约束解码：
网关层不统一（HTTP/mailbox/api 三种壳），收益不确定而风险面很大。

### 2.2 LLM-as-a-judge 的偏差与校准

| 事实 | 来源 |
|---|---|
| LLM 裁判存在三类系统性偏差：**位置偏差**（候选顺序改变排名）、**冗长偏差**（更长 = 更好）、**自我增强偏差**（偏爱自己家族的输出） | S1 |
| 仅改变候选答案在上下文中的出现顺序，就能把排名显著做偏（80 题里 66 题可以让 Vicuna-13B"赢"ChatGPT）；作者提出多证据校准 / 平衡位置校准 / 人在回路校准三类校准策略 | S2 |
| 自评偏差的机制是**自我识别**：模型能认出"这是我自己写的"，微调后自我识别强度与自偏好强度线性相关 | S3 |

**对本仓库的含义**：这是本次方向最关键的三条外部事实。当前"同一模型在独立上下文检查自己家族的产物"
恰好落在 S1（self-enhancement）与 S3（self-preference）的交叉点上：**独立上下文只隔离了"过程污染"，
没有隔离"家族偏好"**。仓库对此已有正确设计——`ops/checker.py` 的跨家族选裁判与
`flow/quad_runner.py:967` 的 `_check_policy` 在只有单家族时把阈值抬到 0.75 并打
`unit.checker.family_degraded` 事件。**缺的不是机制，是数字**：没有标注集，就无法回答
"同家族盲审的缺陷召回率比异家族低多少"。

### 2.3 verifier / checker 的最佳实践

| 事实 | 来源 |
|---|---|
| **过程监督显著优于结果监督**：给中间步骤的反馈比只给最终结果的反馈更有效 | S4 |
| 把"可验证性"训练成独立能力（verifier 给候选答案排序）能显著提升正确率 | S5 |
| 真实仓库任务（SWE-bench，2294 个真实 issue）之所以可复现，是因为**验收由执行决定，不靠模型自述** | S7 |

**对本仓库的含义**：仓库的"程序负责落权"（验收命令、状态转移、提交合并由控制面执行）正是 S7 的结论，
方向正确。本次方向要补的是 S4 的另一半：**checker 的缺陷必须落在"可定位的位置"上**——
过程监督的前提是"每条反馈都指向一个具体的中间产物"。本仓库当前只检查 `where` 非空
（`src/agent_stack/flow/feedback_render.py:74`），不检查它指向的地方存不存在，
这是"反馈落到不存在的地方"的制度性缺口。

### 2.4 任务分解与规划失败模式

| 事实 | 来源 |
|---|---|
| MAST 用 1600+ 标注轨迹归纳出多 agent 系统的 14 类失败模式，分三大类：**系统设计缺陷**、**agent 间错位**、**任务验证（含提前终止）**；即便做了干预，任务完成率最高也只提升约 15.6%（v3 正文） | S6 |
| 大量失败不是"模型不够强"，而是**规范本身写错/写漏**，或**验证环节名不副实** | S6 |
| 长上下文里，信息位置决定可用性：开头与结尾最好，中间显著变差 | S9 |

**对本仓库的含义**：S6 直接支持本报告的核心判断——**多 agent 系统失败的第一大类是"规范与系统设计"，
不是模型能力**。本仓库的"规范"就是角色提示词与 checker 提示词，而它们今天有四份漂移的 schema 副本。
S9 则解释了 `ops/checker.py:779` 的 `MATERIAL_BUDGET = 12000` 与 `assemble_material` 的
"合同优先 + 省略留痕"装配为什么是对的，也说明**把合同排在前面不是锦上添花，是必需**。

### 2.5 证据引用与 claim 强度控制

| 事实 | 来源 |
|---|---|
| ALCE 证明"生成带引用的文本"是可独立评测的能力，需要 citation precision/recall 这类专门指标；生成得流畅不等于引用得对 | S8 |
| 长上下文位置效应意味着：把证据放在材料的哪个位置，会改变裁判是否看见它 | S9 |

**对本仓库的含义**：本仓库已有 `evidence_coverage`（有消费者：`flow/quad_verdict_rules.py:54`）与
`evidence_strength`（`ops/checker.py` 的 none/weak/ok），方向与 S8 一致。缺的是**位置级**的可核验：
缺陷引用了哪个文件，这个文件是否在裁判看得见的材料里——目前无人检查。

### 2.6 multi-agent debate / self-consistency 的适用边界与成本

| 事实 | 来源 |
|---|---|
| self-consistency（多路径采样 + 投票）只在"同一个问题有多条推理路径、答案唯一"的任务上显著有效 | S11 |
| 多 agent 辩论能提升数学/策略推理与事实性，但**成本随轮数线性增长**，且用的是同一批提示词 | S12 |
| 采样+投票的性能随 agent 数提升，提升幅度与任务难度相关（难度越高收益越大） | S13 |

**对本仓库的含义**：仓库已有 opt-in 的 `flow/checker_panel.py`（debate 模式）。
按 S11 的边界，**代码审查不是"多解一解"的任务**——同一份 diff 的正确结论基本唯一，
self-consistency 的收益前提不成立；按 S6，MAS 的失败大头在规范侧；按 S12/S13，辩论/采样成本上升且收益依赖难度。
**结论：先把规范与解析器修对，再考虑加辩论**——这与本报告 §4 的优先级排序一致。

## 3. 仓库现状与差距（每条都可复现）

> 行号基线：`main` @ `7b7eeaf`（2026-12-29 复核时；语义与原始 `f778345` 调研一致，行号随重构提交更新）。

### G1 四份 checker 输出 schema 副本，字段集互不相同（高）

| 字段 | `ops/checker.py:651` GATE_SCHEMA | `roles/checker.md:73` | `agents/checker.py:429`（inspect） | `flow/final_review.py:206`（F1） |
|---|---|---|---|---|
| `verdict` 词汇 | accept|revise|abandon | pass|reject | pass|reject | pass|reject |
| `severity` | ✅ | ✅ | ✅ | **❌** |
| `category` | 10 类 | 10 类 | **6 类** | **❌** |
| `repro` | ✅ | ✅ | ✅ | **❌** |
| `evidence_coverage` | ✅ | **❌** | **❌** | **❌** |
| `complete` | ✅ | **❌** | **❌** | **❌** |
| `uncertainties` | ✅ | **❌** | **❌** | **❌** |
| `route_to` | ✅ | ✅ | ✅ | **❌** |

后果（不是报错，是**静默改语义**）：

- 终审缺 `severity` → `_as_defect` 把每条缺陷默认成 **blocker**（`agents/checker.py:79`）→
  `Verdict.passed`（`src/agent_stack/contracts/review.py:130`）里"任何 actionable 缺陷"都阻断放行。
  **终审因此比设计更严**：措辞不统一这种 nit 也会打回交付。
- inspect 路径拿不到 `evidence_coverage` → 降级审查的 0.75 口径在 F1 复核上失效。
- `roles/checker.md` 自己写着"两者口径必须一致——改这里就要同步改那里"（第 6-7 行），而实际已经不一致。

### G2 `route_to` 角色表三处不同，其中一处是已退役角色（高）

- `roles/checker.md:46`：`explorer/executor/planner/scribe` ← **scribe 已并入 assembler**
- `ops/checker.py:54` `_ROUTES`：`explorer/executor/planner/assembler`
- `src/agent_stack/flow/roles.py:29` `_RUNNABLE`：无 scribe
- `agents/checker.py:49` `ROUTE_TO_RULE`：assembler ✅（唯一正确的）

后果：inspect 会话按 `roles/checker.md` 会输出 `route_to:"scribe"` →
`flow/feedback_render.py:199` 的 `route_note` 判非法并忽略留痕，
"缺调研就派探索者"的纠错回路在终审形态下等于没通电。
（`tests/unit/test_explorer_recall.py` 的 [R2] 号称守住"三处口径同步"，实际只查了**存在性**，
没查**集合相等**，所以这条漂移一直没被抓到。）

### G3 判分阈值对裁判不可见（高）

- 程序侧：`flow/quad_runner.py:985` `confidence_threshold = 0.75 if family_degraded else 0.5`；
  `flow/quad_verdict_rules.py:54` 低于阈值 → pass 降为返工（`evidence_threshold` 在 direct 模式为 `None`，
  standard/full 才设 0.5，见 `quad_runner.py:986`）。
- 提示词侧：`GATE_SCHEMA` 只写 `"confidence":0.0`（无范围、无阈值）；
  `_GATE_HELP`（`ops/checker.py:666`，标题行在 `:678`）只在标题里提了一次 0.75，
  **没提常态 0.5，也没说分数会被程序复核**。
- 降级审查里**缺分数 = 不合格**（`quad_verdict_rules.py:75-86` fail-closed），模型完全不知道这件事。

后果：裁判在"凭感觉给 0.6"和"承认给不出高分"之间没有信息差之外的约束，
阈值就变成了随机闸门。

### G4 缺陷位置没有"必须真实存在"的约束（高）

- `GATE_SYS`（`ops/checker.py:618`）只要求"指向材料里的具体位置"，**没有禁止编造行号**。
- `feedback_render.is_actionable`（`feedback_render.py:74`）只要求 `where` + `fix` 非空。
- 没有任何环节校验 `where` 指向的文件是否真在材料里。

后果：一条编造的 `src/x.py:123` 会被当成可执行缺陷发给生产者（`feedback_render.py:218`），
生产者去改一个不存在的地方——这轮返工白烧，缺陷账本被污染，而且**看起来像在正常工作**。
本报告的评测装置把这条量成了 `path_anchor_rate`：golden 案例里当前是 **0.33**。

### G5 C1 计划提示词漏讲确定性闸会查的字段（中高）

- 提示词 `_MICRO_PLAN_SPEC`（`quad_runner.py:1880`）列了 20 个 task 字段，**没有 `outreach`**。
- 确定性闸 `plan_check._plan_outreach_problems`（`flow/plan_check.py:972`）要求
  `approval=external_contact` 时必须给 `outreach{recipients,channel,body,min_records}`
  且 `write_set` 含 `outreach/evidence.jsonl`，否则 C1 硬拒。

后果：planner 永远学不会怎么通过这条闸，只能反复被打回。这是"提示词 ↔ 实际字段不一致"的教科书案例。

### G6 discovery 闸问的四个维度，三个在 schema 里没有落点（中）

- `_GATE_ASK["discovery"]`（`ops/checker.py:699`）让裁判判四件事：重复 / 价值 / 是否值得推荐 / 完整。
- 但 2026-11-13 的死字段清理（`ops/checker.py:640-649` 的注释写得很清楚）已经删掉了
  `duplicate` / `valuable` / `recommend` 三个字段，因为 Verdict 契约里没有它们。

后果：C2 的判断没有结构化落点，"方向重复"的召回率**无数据来源**——而"方向重复"恰恰是
`GATE_SYS` 第一条纪律。这不是 bug，是**指标断链**：想要一个数，落点被删了。

### G7 `unresolved` 未归一化，字符串会被拆成字符（中）

- `ops/checker.normalize` 的列表归一化集合是 `("reasons","defects","fact_conflicts","suggestions","questions")`
  （`ops/checker.py:569`），**没有 `unresolved`（也没有 `uncertainties`）**。
- `agents/checker.py:114` 对 `unresolved` 做 `[str(x) for x in (... or [])]` → 字符串被逐字符拆开。

后果：inspect 形态的"需要生产者补充的点"变成 `["上","游","接","口",…]`，直接进反馈。

### G8 材料截断的合同优先靠标题关键词启发（中）

- `assemble_material`（`ops/checker.py:806`）做的是**正确的事**：
  按 `_section_rank`（`ops/checker.py:789` 附近的 `_CONTRACT_HINTS`，`:781`）把合同排前面、
  超预算按章节截断、显式列省略清单、绝不头部硬截断。
- 但排序依据是**关键词启发**（"contract/合同/task specs/任务书…"）。

后果：材料里的章节标题不含这些词时，合同会被排到后面并被截掉，
C1/C2 的裁判就只看到结论、看不到 Task Specs。这与 S9（位置效应）指向同一个风险。

### G9 降级机制本身是对的，但没有数字（中）

- `flow/quad_runner.py:967` `_check_policy`：单家族时 `family_degraded=True`，
  两个分数阈值一起抬到 0.75，打 `unit.checker.family_degraded` 事件，留痕完整 ✅。
- 缺的是：**同家族盲审的缺陷召回率/误报率与异家族的差值**，没有任何标注集可算。

### G10 仓库缺少"角色提示词 ↔ 输出解析"的一致性闸（中）

四份 schema 副本（见 §3 G1）能长期漂移而没有任何测试变红，说明**缺的不是文档，是闸**。
现有 `tests/unit/test_explorer_recall.py` [R4] 只钉了 `GATE_SCHEMA` 一份的死字段白名单。

## 4. 建议（按优先级）

> 每条都写明：问题 → 证据 → 做法 → 怎么验收 → 代价。
> P0 = 本 patch 已实现；P1 = 下一批；P2 = 需要真机/数据才能做。

### P0-1 四份 schema 对齐 + 一致性闸（对应 G1/G10）

- **做法**：把四份副本统一到 `GATE_SCHEMA` 的字段集（inspect 允许额外一个 `unresolved` 别名）；
  新增 `docs/research/prompt-eval-20261229/eval/schema_sync.py`（落地时对应 `eval/prompt_eval/schema_sync.py`）
  作为**可评审的一致性闸**，带 `--self-test` 负向自测（用合成基线副本注入缺 `severity/repro`，
  不依赖当前仓库是否已经漂移），随后仍照常检查仓库现状。
- **验收**：在打补丁后的仓库上
  `conda run -n make-things-easy python docs/research/prompt-eval-20261229/eval/schema_sync.py --self-test`
  → 自测通过 + 现状绿（exit 0）；在未打补丁的现状仓库上正常检查会列出 5 项漂移（exit 1），
  这正是 G1/G2 的可复现证据。
- **代价**：改了 4 处提示词文本，**不改任何判定逻辑**；唯一的行为变化是
  终审不再把 nit 默认成 blocker（这是修复，方向与"minor 不阻塞"的设计一致）。
- **落地注意**：若把这套闸放进 `tests/unit/`，需同步 `docs/ARCHITECTURE_ZH.md` §14.1 的单测清单
  （A14 会核对"文档列出的 == 磁盘上的"）与 `docs/PUBLICATION_MANIFEST.md` 的跟踪文件计数。

### P0-2 阈值口径写进裁判看得见的提示词（对应 G3）

- **做法**：`GATE_SYS` 加第 5 条、`GATE_SCHEMA` 追加"口径"段、`_GATE_HELP` 加一条：
  分数取 0.0-1.0，常态阈值 0.5、单家族降级 0.75，低于阈值 pass 会被降级返工，**降级审查缺分数等于不合格**。
- **验收**：单家族降级下，裁判给出的 `confidence` 均 ≥0.75 或明确写入 `uncertainties`；
  用 `eval/scorer.py --degraded` 输出的逐行 `scores_below_threshold_ok`
  （以及 flags 里的 `SCORES_ABOVE_THRESHOLD`）观察。
- **代价**：提示词变长约 6 行；不改变阈值数值（0.5/0.75 保持不变）。

### P0-3 缺陷位置必须可定位（对应 G4）

- **做法**：提示词禁止编造行号；新增纯函数 `ops/checker.defect_anchors(material, verdict)`
  做**路径级**校验（能判的判，不能判的不判：行号是否属实离线不可判，不写成事实）。
- **验收**：打补丁后在 golden 案例上 `defect_anchors` 能标出不可定位缺陷（复核时为 4 条，
  含 `src/rate_limit.py:999` 与 `src/limiter.py:31` 两处伪造引用）；**live 重跑并改写提示词后**
  `path_anchor_rate` 目标从 0.33 上升到 ≥0.90；`line_unverifiable_rate` 只作可疑信号。
- **代价**：新函数是纯函数、无副作用、不改判定；**第一版只做观测，不自动改判**——
  自动改判需要先在真机上看误报率（见 P2-2）。

### P0-4 C1 提示词补齐 `outreach` 与对外审批规则（对应 G5）

- **做法**：`_MICRO_PLAN_SPEC` 的 task 字段加 `outreach`，并在"硬字段"段写明
  `approval=external_contact` 的四个子字段与 `write_set` 要求。
- **验收**：造一个对外联系型计划走 C1，确定性闸不再因缺 outreach 硬拒。
- **代价**：提示词加约 3 行。

### P0-5 `unresolved` 归一化 + `uncertainties` 合并（对应 G7）

- **做法**：`normalize` 的列表归一化集合加 `unresolved` 与 `uncertainties`；
  `to_verdict` 对 `questions` / `unresolved` / `uncertainties` 取**并集**（保留顺序去重），
  不再用 `or` 链丢掉其中一份。
- **验收**：在打补丁后的仓库跑 `eval`，案例 `CHK-neg-unresolved-string` 的 `unresolved_ok` 转绿
  （已实测；未打补丁时为 false）。
- **代价**：小；不改变任何判定。

### P1-1 把"角色提示词 ↔ 合同字段"的差异做成确定性检查（对应 G5 的 generality）

现在 `_MICRO_PLAN_SPEC` 与 `plan_check` 的字段集是**两处手写**。建议做一张
"提示词必须点名的字段"清单，由脚本比对 `plan_check` 里真正会硬拒的字段；
新增字段时改一处即可，避免下一次漂移。

### P1-2 给 discovery 闸补结构化落点（对应 G6）

要么把 `duplicate`/`valuable`/`recommend` 以**有消费者**的方式加回来
（例如 `duplicate_of` 指向既有工作条目、`recommend` 落到 `route_to`），
要么把 `_GATE_ASK["discovery"]` 改成只问 schema 能承载的两个维度。
**不能维持现状**：现在这条闸问了三个没有落点的维度，裁判只能塞进 `reasons`，无法统计。

### P1-3 把合同优先从关键词启发升级为结构化标记（对应 G8）

`assemble_material` 已有正确的骨架（预算、留痕、不腰斩）；下一步是把
"哪些是合同节"从标题关键词改成**装配期显式标记**（例如由 `_checker_contract_text`
产出的节统一加一个稳定标题），让排序不依赖模型/调用方怎么写标题。

### P1-4 评测装置落地进仓库并接进闸门

把 `docs/research/prompt-eval-20261229/eval/` 落到仓库产品测试区
（本次作为研究交付物放在本目录下，落地时移入 `eval/prompt_eval/`），
并按 AGENTS.md §7.4 配负向测试；在 `tests/run-local.py` 的清单里登记。

### P2-1 真机测"同家族盲审 vs 异家族盲审"（对应 G9）

用同一批真实材料（同一 topic 的 C1/E1 材料）分别用同家族与异家族裁判跑，
比较缺陷召回率、误报率与分歧率。**这是本次方向最该做、但本次没做的一件事**——
它需要真实运行态与凭据，本次只把装置准备好（`replay.py --live`）。

### P2-2 自动降级 vs 只观测（对应 P0-3 的下一步）

`defect_anchors` 目前只观测。等 P2-1 拿到误报率之后，再决定要不要把
"缺陷位置不可定位"升级成自动降级（类似 `complete=false` 的处理）。
**现在就自动降级是危险的**：材料截断、证据单独成节都会造成误判。

### P2-3 成本口径补齐（对应任务要求的"成本"指标）

当前装置的指标全部是质量口径，**不含成本**。成本要从运行态 usage 账本取
（`gateways/model/usage.py`、`flow/attempt_ledger.py`），把"每条缺陷召回花了多少 calls/tokens"
算出来，才能回答"加一个第二家族裁判值不值"。本次未做（需要真实运行数据）。

## 5. 明确不采纳的项

| 不采纳 | 理由 |
|---|---|
| 改模型路由（现在统一路由到 doubao） | 本方向的任务是"在给定路由下验证与改进提示词/评测"；改路由属于另一个方向，且会动 frozen 口径 |
| 改单家族降级阈值 0.75 | 0.75 是 fail-closed 的保守选择，本次建议是**让裁判知道这个阈值**，而不是改它 |
| 默认开启 multi-agent debate / self-consistency | 按 S11，代码审查不是"多解一解"的任务，收益前提不成立；按 S6，MAS 失败大头在规范侧；按 S12/S13，成本上升且收益依赖难度。仓库现有面板保持 opt-in |
| 引入 constrained decoding / 结构化输出 SDK | 网关层不统一（HTTP/mailbox/api），收益不确定；现有 `core/jsonx` 已是确定性兜底 |
| 把"缺陷位置不可定位"直接做成自动降级 | 会与材料截断/证据分节产生误判；先观测（见 P2-2） |
| 新增生产闸门 | 本次只交付**可评审的评测装置**；把它接进 `tests/` 需要同步 A14 单测清单与文档计数，属于另一批次 |
| 修改仓库既有测试来"过关" | 没有改动任何既有测试；本次新增的自测全部是新文件里的 `--self-test` |

## 6. 尚未验证的推测（明确标注）

1. **"终审因为缺 `severity` 而把 nit 当 blocker 打回"** —— 代码路径确定（`agents/checker.py:79` →
   `contracts/review.py:130`），但**没有真实终审记录佐证**它实际发生过几次。
2. **"roles/checker.md 教出 `route_to:"scribe"`"** —— 提示词文本确定，但该文件是 inspect 会话的系统提示词原文，
   实际被用到的次数与是否真产出过 `scribe` 未查（需要跑态日志）。
3. **同家族盲审的缺陷召回率显著低于异家族** —— 外部证据（S1/S3）支持方向，但**本仓库没有标注集，
   数字未测**（见 P2-1）。
4. **提示词改动会提升召回率** —— 本次**没有跑 live 对比**（无凭据/不烧预算），
   改动只验证了"口径对齐、不改判定逻辑"，**效果未测**。
5. **`line_unverifiable_rate = 1.0` 有多少是真的伪造** —— 行号级离线不可判，
   这个数只能当可疑信号，不能当伪造率。

## 7. 产物与用法

```
docs/research/prompt-eval-20261229/
├── REPORT.md      ← 本文
├── SOURCES.md     ← 15 条外部来源（URL + 访问日期 + 关键结论）
├── EVAL_CASES.md  ← 20 条 golden 案例、评分表与阈值
├── VERIFY.md      ← 跑过的命令、结果、未验证项
├── changes.patch  ← 源码补丁（5 个文件，+141/-17，不含评测装置；基线 7b7eeaf）
└── eval/          ← 评测装置（cases.json / scorer.py / replay.py / schema_sync.py / README.md）
```

最小验证闭环：

```bash
# 1) 回放（离线，不调模型）
conda run -n make-things-easy python docs/research/prompt-eval-20261229/eval/replay.py
# 2) schema 一致性闸（负向自测；未打补丁现状仓库会同时列出 5 项漂移并以 1 退出）
conda run -n make-things-easy python docs/research/prompt-eval-20261229/eval/schema_sync.py --self-test
# 3) 应用补丁（建议先看 diff）
git apply --stat docs/research/prompt-eval-20261229/changes.patch
git apply --check docs/research/prompt-eval-20261229/changes.patch
```

`changes.patch` **未提交、未 push**，由人审后决定是否落地。

## 8. 复核记录（2026-12-29）

- **外部来源**：S1–S15 全部 URL 实际抓取，标题/摘要/关键结论与 `SOURCES.md` 一致；修正了
  MAST 干预提升幅度（v3 正文最高 15.6%）与 S2 校准策略名称。
- **报告一致性**：修正了 §2/§5 的 S 编号错位、G1–G10 与 12 条建议的数量表述、`$3 G1` 笔误、
  `eval/prompt_eval/` 与当前 `eval/` 的路径口径；行号全部按 `main` @ `7b7eeaf` 复核更新。
- **补丁**：`changes.patch` 在原补丁基础上刷新到 `7b7eeaf` 并修正 3 处逻辑：
  `normalize` 同时归一 `uncertainties`；`to_verdict` 对 `questions/unresolved/uncertainties`
  做并集而非 `or` 回退；`defect_anchors` 提取路径支持反引号/引号/括号/正文中文件名，
  避免把段落句误当路径。`git apply --check` 通过（详见 VERIFY.md）。
- **评测装置**：`scorer.py` 拆出低复杂度 helper（消除 Archify warning，行为与基线逐字节一致）；
  `schema_sync.py --self-test` 改为合成基线负向自测；`replay.py --live` 修正 `GATE_SYS` 重复发送，
  live 记录补存 `material/expected/role/system` 以便事后重算。
- **闸门复验**：见 `VERIFY.md` §复核。
