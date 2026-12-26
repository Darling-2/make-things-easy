# Unit 树主体设计审计与自适应委派改造

> 状态：2026-12-18 审计与第一阶段落地说明。本文区分「已实现并有测试」、
> 「已审计但未实现」与「目标形态」，不把路线图写成现状。
> 2026-12-26 复核：本文所述自适应委派已按 v6.65+ 落地，后续演进（双相流转/逐层打回/契约协商/树外治理）见 [ARCHITECTURE_ZH.md](ARCHITECTURE_ZH.md) 与 [STATUS_ZH.md](STATUS_ZH.md)。

## 结论先行

这套系统不是玩具。CAS/journal/epoch、fail-closed、崩溃恢复、确定性契约、
生产/判断分离、定向返工闭包，都是真资产，应保留。

但改造前的主体更接近 **静态 WBS + 固定流水线 + 二元检查闸**，而不是面向
复杂任务的自适应多 agent 系统。它最伤能力的地方不是某个闸门太严，而是：

1. 树在信息最少时一次拆完，执行中发现新子问题却没有合法委派通道；
2. 每个 Unit 无条件支付近似固定的规划/探索/汇总/检查税，拆分在经济上不划算；
3. 最聪明的拆分决策由无工具、单次 JSON、看不到预算的 planner 通道完成；
4. 向上汇总时把决策、假设、风险、未决问题模板化销毁，只剩文件清单；
5. 验证强度与风险无关，同时存在 direct+rubric 无验证直通的漏洞；
6. 失败全局级联、预算只是熔断器、调度不看关键路径；
7. 仓库实际是五个系统共用一个账本，unit 树每次改动都要付兼容税；
8. 现役 Quad 没有真实复杂任务的同预算对照数据，无法证明分解何时赢、何时输。

第一性原理判据：

> 分解价值 = 并行收益 + 上下文隔离收益 + 风险隔离收益
> − 协调成本 − 交接/汇总成本 − 检查成本 − 额外 token 与延迟。

只有预期收益为正时才拆。默认应是一个有完整工具和上下文的 lead agent；
子 Unit 是为独立产物、独立上下文或独立验证而生的工作契约，不是拟人角色。

## 目标形态

```text
Lead / Parent（拥有目标、预算、集成、终止权）
├─ 决策账本：已确认接口、否决方案、假设、风险、文件所有权
├─ 动态任务 DAG（树只是分解视图，依赖边才是真实执行结构）
├─ Scheduler：依赖、预算信封、关键路径、超时、降级
├─ Context Router：私有探索 / 共享决策 / 产物引用
├─ Verifier Gates：确定性检查优先，语义审查按风险启用
└─ Workers
   ├─ 只读探索：可高度并行，隔离上下文
   ├─ 独立实现：接口冻结、写域互斥后并行
   ├─ 共同构建：单写者或顺序执行，共享决策
   └─ 独立审查：干净上下文 + 明确验收标准
```

Unit 的本质应是：

> 可调度、可验证、可恢复的工作契约 + 上下文边界 + 预算信封 + 证据。

Agent 只是执行该契约的一种 runtime。确定性脚本、单次 LLM 调用、人类闸门、
验证器和集成者都应是合法节点类型，而不是每个节点都套完整 agent 流水线。

## 审计发现（按伤害排序）

### P0-1 静态树：一拆定终身

改造前 `macro_subdivision_used` 使每个 Unit 终身只能细分一次；执行阶段明确
禁止再拆；`create_children` 在已有子节点时返回既有子树，无法追加新一波；
macro 拆分至少要 2 个子目标，禁止「剥离一个硬子问题、父级保留其余」。

复杂任务的子结构往往在执行中才暴露。把这一刻的正确动作定为非法，agent
只能在当前上下文硬扛，或失败后走人工 replan。树因此是计划的化石。

### P0-2 探索不改变计划

C1 在探索前同时写死 explorer 与 executor 任务；探索后没有基于证据
replan/confirm executor 的一般决策点。探索的唯一价值是改变后续决策，
否则要么计划本来就对（探索浪费），要么带着错误计划执行（靠返工兜底）。

### P0-3 规划者信息最少、工具为零

Micro/Macro Planner 是无工具单次 JSON 调用，看不到工作区深处、剩余预算、
剩余 Unit 数、深度成本和兄弟子树状态，却决定整棵树形状。预算闸只在拆完后
拒绝。C4 还先付 checker 模型调用，再跑确定性结构契约，裁决顺序与 C1 相反。

### P0-4 固定流水线税

标准叶子约需 11 次控制面模型调用加任务会话，开销与风险/规模无关。
`execution_mode` 由 planner 自报，提示词示例还锚定 `standard`。
固定税系统性地把 agent 推向「少拆、硬扛」，与解耦目标相悖。

### P0-5 验证漏洞与错序

- direct + rubric-only 可零客观验证、零模型审查通过；
- 客观验收已失败仍先调用 checker，而 checker 本来无权豁免；
- direct 客观失败不明确消耗检查轮次，存在无限返工风险；
- 「已确认无需改动」因没有 commit 被判失败，逼 agent 制造文件 churn；
- 验收失败的改动可能先进入共享工作区，兄弟 Unit 随后依赖坏代码。
  隔离路径已改为验绿才合入；共享工作区回退路径仍是已知风险。

### P1 信息流、依赖、失败、预算、调度

- assembler 综合报告只进 draft，正式报告是「完成 N 个任务，产出 M 个文件」
  的确定性模板；父级只读模板，语义信息逐层丢失。
- Tier1 上下文硬顶与模型窗口无关；截断是无结构 head-clip；
  `inherit_context` 是无类型 dict 整包复制。两头都没管住结构化交接。
- 提示词曾许诺 `search_archive` / `inspect_artifact` 工具，但仓库内只有库函数，
  未见 agent 会话工具注册。
- `depends_on` 等整棵子树完成；export 早发布只看任务验绿和文件存在，
  不校验接口形状，READY 可以是假的。
- 子 Unit 失败逐层上传到根，健康兄弟分支也停摆；没有局部隔离、
  部分交付和父级降级决策。
- 预算是全局熔断器：无子树配额、无集成/终审/返工预留、无成本估计。
- 调度按前序遍历取就绪 Unit，不看关键路径、价值密度和等待老化。

### P1 仓库边界：五个系统共用一个仓库

审计时约 557 文件、21 万行。Quad 交付引擎、legacy unit/pipeline、
life/autonomy 自进化、免费模型供给/路由、Hermes 运维/dashboard/论文评测
互相引用。真资产约 2 万行量级，其余对 unit 树主体要么是可选平面，
要么是待退役旧引擎。`scripts/` 也是第二套实现层，不是薄入口。

测试证明的是「给定剧本 LLM，控制面不乱」，不是复杂任务能力。
真实评测框架设计严肃，但递归臂固定在 legacy `unit_runner`，题型以
MBPP/HumanEval/SWE-bench Lite 为主，测不出分解价值。**在拿到同预算
单 agent 对照数据前，不应再新增闸门和治理模块。**

## 本阶段已实现

### 1. 执行期动态委派（活树）

- 新增 `flow/quad_delegation.py`：纯确定性策略，无模型调用、无状态写入。
- executor 在执行中发现可分离子问题时，可在输出末尾发出显式
  `DELEGATION_JSON: {...}`；普通文本提到拆分不会触发调度。
- 允许单子节点委派；每波最多 6 个子 Unit；每 Unit 最多 3 波。
- 子 Unit 必须给出 `deliverable / acceptance / interface / independence`，
  并说明拆分收益为何超过协调成本、父级保留什么整合责任。
- 拒绝角色型拆分（explorer/planner/executor/checker 等）、父目标复述、
  高重叠子目标、重叠写集、预算份额总和超限。
- 工作形状由透明启发式信号决定：`solo / scout_solo / fanout / pipeline /
  tree / tournament`。强耦合默认 solo；独立切片 + 清晰接口才 fanout；
  高风险 + 低可验证 + 接口不清才 tournament。启发式尚未用真实任务校准，
  不应被当作已证明的最优策略。
- `store.QuadStore.create_children(..., append=True)` 保留既有子树并追加
  新一波；默认行为不变，仍服务崩溃恢复幂等。
- 父 Unit 从 `EXECUTING → WAITING_CHILDREN`；子 Unit 完成后父级回到
  `EXECUTING`，原 executor 任务带着 `child_deliverables` 恢复并整合，
  而不是把整合责任丢给另一个 assembler。
- 无效委派不创建子节点，记录拒绝并消耗检查轮次，避免无限循环。
- policy-rejected 任务不能借委派绕过冻结区/策略拒绝。

### 2. 默认 solo 与预算感知

- Micro-Planner 默认 `direct`；只有独立切片的并行/上下文隔离收益明确
  超过协调成本时才用 `standard`，高风险且难验证才用 `full`。
- planner 提示词注入预算信封：Unit 总预算、剩余可创建数、当前深度、
  已用 calls/tokens，并要求为整合、验证、返工预留。
- task 提示词从「只做本 task」改为 lead-agent 自主：在目标、接口、验收
  边界内可调查、改路线、跑工具、自测；不得无故改并行任务产物。

### 3. 验证按证据定价

- direct 必须有可执行 `verify_commands`；rubric-only 自动升为 standard，
  保留 E1 语义审查，堵住无验证直通。
- 客观验收失败不再先买 checker 调用；直接记录拒绝、写反馈、消耗轮次返工。
- `NO_CHANGE: <理由/证据>` 成为合法结果：客观验收通过时无需制造 commit。

### 4. C4 确定性契约先行

macro 拆分先跑 `_split_children_problem`，结构非法不调用 checker；
checker 只判语义覆盖，不重复表格完整性检查。

### 5. assembler 综合报告转正

assembler 收到有界 task output，并被要求综合决策、假设、风险、未决问题。
输出具备四段结构时成为正式 `report.md`，确定性清单降为证据附件；
结构不合格时仍回退确定性模板。

### 6. 探索后 replan、typed 交接与失败局部化

- 计划声明 `unknowns` 或 explorer 输出 `PLAN_CHANGE:` 时，C4 转执行前
  planner 必须基于探索证据 confirm/revise executor 任务集；无未知且
  探索未推翻计划时不额外调用，避免把 replan 变成新固定税。
- `QuadUnit.spec`（`unit_spec_v1`）与 `QuadUnit.handoff`
  （`unit_handoff_v1`）成为一等字段：spec 保存 kind/deliverable/
  acceptance/interface/independence/budget_share/risk/uncertainty/
  write_set/ports；handoff 保存 decisions/assumptions/risks/
  open_questions/evidence/deliverables/verification，并落
  `phase3_aggregated/handoff.json`。assembler 写文件只回 DONE 时也读取
  其结构化报告，不再被确定性模板覆盖。
- 继承上下文注入改为字段优先级 + 每键/总预算有界装配，
  `partial_delivery` 优先于大块子交付摘要。
- 隔离 task 验收失败不合入共享主线；子 Unit 失败先隔离、健康兄弟继续，
  父级收到部分交付缺口后可用 `replaces_unit_id` 换策略重试，旧失败
  分支被替代退役。未替代的失败仍被 F1 评分卡拒绝，不能降级藏失败。
- 动态委派 `budget_share` 合计上限 0.85，父级保留 ≥15% 整合/验证/返工。
- 就绪 Unit 按下游解锁数、阶段、深度、创建序排序（关键路径启发式）。

### 7. 容量准入口径修复

低内存环境下 `wave_target` 放行 1 路，但 `session_budget()` 因显式传入
内存读数绕过测试确定性夹具而返回 0，执行阶段永久等待。现统一走
`hardware_allowance_mb()` 入口，与 `system_slots` 口径一致。
基线在该环境下 `test_quad_unit.py` 大面积停摆，修复后恢复。

## 已验证

- `tests/unit/test_quad_delegation.py`：12 项通过，覆盖策略、单子节点
  动态委派/父级恢复、append、direct rubric 升档、预算预留、typed
  spec/handoff、探索后 replan、失败子隔离/替代重试与验绿才合入。
- `tests/unit/test_unit_tasks.py`、`test_quad_decomposition.py`、
  `test_quad_cross_deps.py`、`test_budget.py` 通过。
- `tests/unit/test_quad_unit.py` 71 项全量通过；v6.66 新增
  `test_hardening_v266.py` 6 项。

其余仓库闸门结果以提交 PR 描述为准；本文不预先声称全量通过。

## 未实现（不要误读为现状）

按优先级：

1. **带工具的 planner**：只读文件/搜索/探查命令的会话，而非单次 JSON；
   同时注入兄弟状态、深度成本和历史成本估计。当前 replan 已让探索证据
   改变计划，但 planner 本身仍无工具。
2. **typed ports 扩面**：v6.66 已落地 port_v2 的 JSON schema 子集、
   Python symbol/参数、producer_task、指纹与期望版本校验；CLI/HTTP
   contract command 的控制面执行与更完整 schema 仍待补。
3. **共享回退路径验绿才提交**：隔离 worktree 已验绿才合入；无法建隔离树
   时的共享工作区路径仍可能先提交后返工。
4. **预算信封完整下沉**：动态委派已有份额与 15% 预留；Macro 子树配额、
   任务类型成本估计、触顶自动降级（小模型/砍可选分支）未完成。
5. **调度价值密度**：当前是下游解锁/阶段/深度启发式；价值、预估成本、
   等待老化与事件驱动补位未校准。
6. **上下文工具会话级验证**：v6.66 已把 Tier3 提示改为绝对脚本路径，
   审计不可写显式降级；仍需在真实 Hermes/沙箱会话里证明 agent 能调用。
7. **legacy 冻结与平面拆分**：unit_runner/pipeline/life 只修崩溃，
   给旧在飞 Topic 设排空期限后整链删除；内核与 model-supply、ops-life、
   paper-eval、dashboard 分包或分仓；入口收口为一个 Python CLI；
   生成数据移出 git；配置面收口。
8. **真实基准**：v6.66 已有 `scripts/quad-bench.py` manifest/fake
   harness/配对统计与 attempt ledger；仍需真实 adapter 跑 12–20 个
   pilot 任务，同预算对强单 agent 基线后才能声称分解收益。

## 外部依据

- Anthropic 多 agent 研究系统：orchestrator-worker、上下文隔离、成本与
  不适合强依赖任务的边界。
  <https://www.anthropic.com/research/multi-agent-research-system>
- Anthropic 有效 agent：先用最简单方案，只在收益明确时增加复杂度。
  <https://www.anthropic.com/engineering/building-effective-agents>
- Anthropic 上下文工程：隔离探索过程，回传蒸馏结论。
  <https://www.anthropic.com/research/effective-context-engineering-for-ai-agents>
- OpenAI Agents SDK：agents-as-tools 与 handoff 的控制权区别。
  <https://openai.github.io/openai-agents-python/multi_agent/>
- Cognition 反方经验：行动携带隐含决策，共同构建时隔离上下文是风险。
  <https://cognition.ai/blog/dont-build-multi-agents>
- LangChain subagents：中央 agent 调用子 agent 工具，优先扁平化。
  <https://docs.langchain.com/oss/python/langchain/multi-agent/subagents>
- MetaGPT：可迁移的是 SOP、结构化中间产物和共享消息池，不是模拟公司。
  <https://arxiv.org/abs/2308.00352>
- Magentic-One：Task Ledger / Progress Ledger 与停滞重规划。
  <https://arxiv.org/abs/2411.04468>
