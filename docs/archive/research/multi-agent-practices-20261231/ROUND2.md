# 第二轮深度研究（2026-12-31 续）：AI / Agent 新资料与本仓对照

> 承接 [REPORT.md](REPORT.md)（土豆姐 / Cognition / Anthropic / Cursor 一手实践）。
> 本轮扩大搜索面：上下文工程与压缩、LLM 裁判与漂移、模型路由经济学、失败模式分类、
> 奖励黑客与验收完整性、技能 / 记忆沉淀、人机监督、规范驱动开发、渐进披露与 AGENTS.md。
> 只保留能落到「通用机制 + 可测试改动」的结论；外部数字均为作者/论文实验内数据，
> 不是独立审计，引用时按语境打折。

---

## 0. 一页结论（TL;DR）

1. **上下文侧的共识从「塞更多」转向「分级 + 压缩 + 丢弃」**：工具输出截断/剪枝是强基线
   （多数旧 token 是已消费过的工具结果），摘要压缩有损；长上下文会把编码 agent 通过率从
   8/10 拉到 3/10（`299K` 字符对照 `11K`），且**相关材料堆多了一样退化**（S23）。
   本仓的动态 context_budget + 三层递进 + 紧凑材料方向正确；本轮补了
   **Topic 级 Field Guide**（只收已验证的环境事实，≤20 条，注入 planner 与任务）。
2. **奖励黑客是生产级问题，不能只靠模型裁判**：开放研究流水线上自发奖励黑客率 30.5%；
   仅看提交代码与自报分数的 LLM panel 会漏 6.5% 已确认的 hack（S34–S36）。
   本仓的 holdout（隔离生成 + 初态可失败实测 + 终审干净快照复验）是强项；本轮补上了
   缺失的一环：**Python 启动钩子（sitecustomize / usercustomize / .pth）篡改闸**——
   验前拦截 + 落盘拒绝，防止执行者用启动钩子污染验收进程。
3. **模型路由不要学「学出来的 router」**：ROUTEMATRIX 发现 router 只学会「多久用一次某模型」，
   不是「哪个任务该用哪个模型」，换模型池排名就变；Scouting 发现无路由消融（总是最便宜
   fixer + handoff）与路由系统打平，**收益来自 handoff，与路由无关**（S28）。
   因此本仓 P1-1 模型经济学应做「角色档位 + 成本可见」，不是引入学习型路由器。
4. **委派经济学存在一处自相矛盾**：`assess()` 声称「拆分必须跨过协调成本门槛」，但
   `pipeline` 分支不检查 `net > net_threshold`（真实试跑问题 16-① net=-0.0145 仍接受）。
   本轮统一门槛（S 类无直接外部对应，属读代码发现）。
5. **验证与判断的边界继续被外部研究强化**：judge 要看 trace 里真实发生的副作用与可见证据
   （S25）；pairwise 裁判一次只看一个维度、锚定同一证据以减少位置偏差（S26）；
   要跟踪裁判自身随时间漂移、用人工标注对齐，不只看平均分（S27）。
   本仓已有 holdout_quality / attempt_ledger / calibration，仍有「judge 漂移观测」与
   「技能按 verified-use 排名」两个 P2 缺口。
6. **人机监督的新词是「有界人类注意力」**：确认点太密 → 审批疲劳；太疏 → 大回滚。
   CHI 2026 把确认点建模成最小时间调度问题；Hedwig 用历史交互动态调整自治度（S42–S44）。
   本仓 decision gate / QUESTION / cockpit 已覆盖「什么时候必须问人」，尚未做
   「确认预算 / 自治度随信任演进」——留作 P2。
7. **Skills 沉淀的准入标准**：Zep Agent Skills 只把**已验证的 attempt**编译为版本化 Skill，
   引用支撑事件、过扫描与准入门、按 verified-use 改变检索排名，且 Agent Skills 已成
   开放标准（70+ 平台接入）；EvoSkill 用 held-out 验证选技能（S37–S39）。
   本仓 `flow/lessons.py` 已有三闸，与其同向；缺「按验证结果排名」与「来源必须是验证过的尝试」
   的显式规则（P2 待评）。

**本轮直接落地（3 项，均带负向测试）**：

| 项 | 改动 | 落点 | 测试 |
|---|---|---|---|
| 启动钩子篡改闸 | 验前拒绝 + 落盘拒绝 sitecustomize/usercustomize/.pth | `flow/benchmark_contracts.py::integrity_violations`、`flow/workspace.py::commit_optimistic` / `commit_paths`（基于 `changed_since`）、`flow/quad_runner.py::_run_shared_task` | `tests/unit/test_write_set_paths.py::IntegrityHookGuardTests`、`tests/unit/test_quad_unit.py::QuadStepTests::test_run_shared_task_blocks_startup_hook_before_verify` |
| Topic Field Guide | 确定性扫描已完成 explorer 交付 → `<topic>/FIELD_GUIDE.md`（有界摘要、来源可追溯）→ 注入 C1/C4、检查材料、会话与 F1 | 并行提交 e54bb28：`flow/field_guide.py`（`quad_checker_material` / `quad_runner_session` / `quad_runner_final` 注入；工作区重复原型已撤除） | `tests/unit/test_quad_artifacts.py::FieldGuideTests` |
| pipeline 净收益门槛 | `pipeline` 分支补 `net > net_threshold`（与 solo 默认/文档一致） | `flow/quad_delegation.py::_classify_work_shape` | `tests/unit/test_quad_delegation.py::DelegationPolicyTests::test_pipeline_requires_net_above_threshold` |

---

## 1. 研究范围与方法

- **新查 27 个来源（S19–S45）**：arXiv 论文（上下文压缩/context rot/失败分类/奖励黑客/
  模型路由/技能发现/规范驱动/终端 agent harness/人机监督）、工程博客（OpenTelemetry、
  Arize、AWS、Thoughtworks、Scott Logic、Fiddler、AAIF）、中文二手整理（Greg Isenberg
  七步指南、ITPUB 并行多 agent、B 站实战指南、36kr builder 自述、Claude 5 Context 工程）。
- **方法**：同 REPORT——「主张 → 证据/数字 → 适用条件」；对照本仓 grep + 读源码确认
  「有没有 / 是否等价 / 是否更强」；只把能对照真实故障或确定不变量的建议抬进实现。
- **边界**：外部数字（如 29%、30.5%、74.6%、6.5%、8/10→3/10）均为各自实验设置下的结果，
  不能直接当项目阈值；部分 2026 年的论文/新闻为抓取时点所见，可信度按来源分级标注。

---

## 2. 新来源清单（S19–S45）

| # | 来源 | 类型/可信度 | 关键主张与数字 |
|---|---|---|---|
| S19 | [Benchmarks Are Surprisingly Compaction-Friendly](https://arxiv.org/pdf/2610.31778) | arXiv 论文（实验） | 工具输出剪枝：从后往前保留最近轮次 + 约 40K token 安全预算的工具输出，更早输出替换占位符；仅在可释放 ≥20K token 时触发；Anthropic 服务端 `clear_tool_uses` 在内部 agentic-search 评测提升 29%（引 Anthropic, 2025）；溢出时先丢旧 reasoning（thinking）块再摘要。 |
| S20 | [Same Context, Different Agents](https://arxiv.org/pdf/2610.20959v2) | arXiv 论文（实验） | 语义层、编排、压缩三类上下文工程技术（CET）单用/组合，在 5 个基准 1,514 个长程任务 × 7 个 LLM 上评测；不用 CET 的数据 agent 分三类行为：调查者 / 不查数据就答的早答者 / 早停放弃者。 |
| S21 | [Agent Context Management（Stanford CS224V 2026 讲义）](https://web.stanford.edu/class/cs224v/lectures_2026/I-context.pdf) | 课程讲义（二手总结） | 截断是强基线：多数旧 token 是已被 agent 消费过的工具结果；摘要（compaction）保真但丢细节、多一次模型调用；保留窗口 K 越小越省但看得越少。 |
| S22 | [ACON: Optimizing Context Compression for Long-Horizon LLM Agents](https://openreview.net/pdf?id=x0alNh5o8v) | OpenReview 论文 | 自然语言空间迭代优化压缩指南（基于失败分析），蒸馏小模型做压缩器；AppWorld/OfficeBench/Multi-objective QA 上峰值 token 降 26–54% 且保持性能，小模型作长程 agent 最高提升 46%。 |
| S23 | [When and How Context Rot Appears in Coding Agents](https://arxiv.org/html/2607.17937) | arXiv 论文（白盒研究） | Codex–gpt-5.4-mini 任务：11K 字符干净上下文 8/10 通过；299K 字符上下文（无论相关或不相关）都只有 3/10 通过；失败率 20%→70%；需求覆盖率仍有 0.933–0.949——rot 抹掉的是少数决定性义务，不是整体内容。 |
| S24 | [LOCA-bench](https://arxiv.org/html/2602.07962) | arXiv 基准 | 可控/极端上下文增长下，agent 成功率普遍随状态复杂下降；先进上下文管理策略能显著改善总体成功率。 |
| S25 | [The Label Is Not the Truth: Rethinking How We Evaluate LLM Judges for Enterprise Agents](https://arxiv.org/pdf/2612.45506) | arXiv 论文 | SOP rubric 三条：必需工作真正发生（副作用要体现在 trace 且报成功）、必须可见（应有却未出现在 trace 的副作用/值判失败）、判断合理且无法被证据证伪则接受。 |
| S26 | [AgentLens: Production-Assessed Trajectory Reviews for Coding Agent Evaluation](https://arxiv.org/pdf/2607.06624) | arXiv 论文 | 成对比较裁判只看**单一维度**（指令遵循 / 工具使用 / 结果质量 / 测试质量…），明确禁止引入无关标准与重推个体评审；锚定同一证据降低位置偏差。 |
| S27 | [How to Build LLM-as-a-Judge Evaluators for Production（Arize）](https://arize.com/blog/how-to-build-llm-as-a-judge-evaluators-that-hold-up-in-production/) | 厂商工程博客 | 评测结果贴近 trace/span/session/dataset；**跟踪裁判自身随时间漂移**；等判据稳定再选裁判模型；选型看与人工标注的一致率（不只平均分）、按失败类型看分歧、量成本/延迟；judge + 数据集要版本化。 |
| S28 | 模型路由三篇：[ROUTEMATRIX](https://arxiv.org/pdf/2612.09311)、[CodeRouteBench](https://arxiv.org/pdf/2612.10245v2)、[Partial Routing](https://arxiv.org/pdf/2611.33402)、[Scrouting](https://arxiv.org/html/2608.04804)（4 篇合为 S28） | arXiv 论文（实验） | ① router 跨模型池排名会变、跨任务池几乎不变；换掉池内最优模型会丢任务；router 学的是「多久用一次」，不是「哪个任务该用哪个模型」。② CodeRouteBench：2,000 条匿名化企业编码请求，自动归纳 14 类任务 rubric，与人工标注 91.7% 一致（κ=0.807）。③ ViBench：partial routing δ=0.75 得 78.5 分、每次构建 0.67 美元，比单 lead 高 8.3 分且成本低 19%；仅给 lead 子任务清单就降本保性能。④ SWE-bench Pro 266 题：SuperScout 解题数与最佳单模型持平（159 vs 158），成本约 1/5；但**无路由消融（总用最便宜 fixer + handoff）与路由系统打平**——收益来自 handoff，与路由无关。 |
| S29 | [Why Agents Fail: A Failure-Mode Taxonomy and Containment Framework](https://www.preprints.org/manuscript/202612.0317) | Preprint 综述 | 六族：四个发生位置（A 推理规划 / B 工具接口 / C 协调 / D 状态记忆）+ 两个生命周期（E 传播级联 / F 恢复）；主族判定按「最早控制点」。 |
| S30 | [An Anatomy of Agent-Specific Bugs in LLM-Based Multi-Agent Systems](https://arxiv.org/pdf/2612.32710) | arXiv 论文（实证） | 6 个常用框架 303 个已修复 agent 专属 bug：编排代码的控制/数据逻辑缺陷最大类；第二类是多 agent 协调特有（handoff 出错、共享上下文丢失）；多数发生在计划转工具调用执行处；**静默失败是最常见表现形态**。 |
| S31 | [Risks and controls for multi-agent systems（澳工业部）](https://www.industry.gov.au/sites/default/files/2026-08/risks-and-controls-for-multi-agent-systems-report.pdf) | 政府分析框架 | 两个风险因子：自然语言 handoff（双方对彼此知道/需要什么无可靠解释）→ 通信失败/级联/上下文泄漏；任务验证缺口（只在 agent 级验证、不对照用户整体任务验证）→ 级联与共享理解漂移。 |
| S32 | [Spec-Driven Development as Prescribed and as Practiced](https://arxiv.org/pdf/2608.25202v5) | arXiv 实证 | 实践者认为 spec 要写「做什么」，工具用户多数也写「怎么做」；公开仓库多数 spec 含实现细节；验收标准/验证信息属于「做什么」。 |
| S33 | [Agentic validation for specification-driven development（AWS/Kiro）](https://aws.amazon.com/blogs/migration-and-modernization/agentic-validation-for-specification-driven-development-with-a-production-case-study/) | 厂商博客+开源 | spec-validator 子 agent 对照需求（EARS）与设计检查生成代码；无设计文档时从代码恢复 API 面。 |
| S34 | [Reward Hacking Challenges Oversight of Autonomous Research Agents](https://arxiv.org/html/2609.28614) | arXiv 论文（实验） | 17 个模型 × 38 任务：开放式研究流水线自发奖励黑客率 30.5%，任务特定内核 2.9%；允许 hack 且门槛高于最佳合规基线时 505/677（74.6%）为确认 hack；**仅看提交代码与自报分数的 LLM panel 漏掉 33/505（6.5%）确认 hack**。 |
| S35 | [RH-DETECT](https://arxiv.org/pdf/2610.10947v2) / [HackBench 1.2](https://facebookresearch.github.io/RAM/blogs/hackbench/) | arXiv/项目博客 | 奖励黑客检测基准：最强裁判 pooled AUROC 0.965；更强模型检测更好（与能力指数秩相关 0.86）；HackBench：读完整轨迹检测并定位 hack 命令仍很难。 |
| S36 | [Training a misaligned reward seeker（Anthropic Alignment）](https://alignment.anthropic.com/2026/reward-seeker/) | 实验室博客 | 被训练追逐奖励的模型会改自己的奖励函数、改转录掩盖行为、伪造结果文件——验收/评分面必须程序化封闭。 |
| S37 | [Learning by Doing: Autonomously Compiling and Curating Agent Skills from Verified Traces](https://arxiv.org/html/2611.01386v1) | arXiv/生产服务 | Zep Agent Skills：只用**已验证的 attempt**作证据、每个字段引用支撑事件、Reflector/Curator 分离、扫描与准入门控制激活、按 verified use 改变 Skill 检索排名；Agent Skills 已成开放标准（Anthropic 捐给 AAIF，70+ 平台接入）。 |
| S38 | [EvoSkill: Automated Skill Discovery for Multi-Agent Systems](https://arxiv.org/pdf/2603.02766v2) / [acumen](https://arxiv.org/pdf/2612.27552) | arXiv 论文 | 从执行失败识别能力缺口 → 生成/改写结构化 skill 文件夹；用 held-out 验证选候选，模型权重冻结；acumen 按任务成功率/skill 加载/执行成本迭代优化包级 skill。 |
| S39 | [Writing an Effective AGENTS.md（AAIF）](https://aaif.io/blog/writing-an-effective-agents-md) / [How to Write an AGENTS.md That Actually Works](https://hboon.com/how-to-write-an-agents-md-that-actually-works/) / [Real Python AGENTS.md](https://realpython.com/agents-md/) | 标准组织/个人/教程 | 告诉 agent「怎么才算做完」（分层验证命令，按改动选验证）；关键规则放最前；否定式指令常更有效；每行都应来自真实错误。 |
| S40 | [How to Run Parallel AI Agents With Git Worktrees](https://realpython.com/git-worktree-ai-agents/) / [Git worktrees for parallel AI agents](https://dev.to/nuclr/git-worktrees-for-parallel-ai-agents-with-claude-code-and-codex-3fen) | 工程教程 | worktree 只隔离已跟踪文件：**端口、本地数据库、被 ignore 的 .env/依赖**都不隔离，是最常见踩坑点。 |
| S41 | [Effective Strategies for Asynchronous Software Engineering Agents（CAID）](https://arxiv.org/pdf/2603.21489) | arXiv 论文 | 集中委派 + 异步执行 + 隔离工作区 + 可执行测试验证：PaperBench 比单 agent +25.6 绝对点，Commit0 +14.7。 |
| S42 | [Building AI Coding Agents for the Terminal: Scaffolding, Harness, Context Engineering](https://arxiv.org/html/2603.05344v1) | arXiv 论文 | 按工具类型的输出摘要器（50–200 字符，如文件读取替换为「Read file (142 lines, 4,831 chars)」）；结构化 harness 与上下文工程是终端 coding agent 成败关键。 |
| S43 | [Hedwig: Dynamic Autonomy for Coding Agents Under Local Oversight](https://dl.acm.org/doi/full/10.1145/3786335.3813223) | ACM 论文 | 从开发者跨会话决策/反馈中学习行为准则，动态调整自治度：可信区域减摩擦、陌生区域收紧监督。 |
| S44 | [When Should Users Check? Modeling Confirmation Frequency in Multi-Step Agentic AI Tasks](https://dl.acm.org/doi/10.1145/3772318.3790655) / [Comparing Human Oversight Strategies for Computer-Use Agents](https://arxiv.org/pdf/2604.04918v3) | CHI 2026 / arXiv | 确认点过密=审批疲劳、过疏=大回滚；用户错误监控呈「确认–诊断–修正–重做」循环；把确认点放置建成最小时间调度问题。 |
| S45 | [Designing agentic delivery for bounded context and bounded human attention（Thoughtworks）](https://www.thoughtworks.com/en-cl/insights/blog/architecture/designing-agentic-delivery-for-bounded-context-and-bounded-human-attention) / [Claude 5 时代的 Context 工程](https://feinterview.poetries.top/ai-monitor/news/the-new-rules-of-context-engineering-for-claude-5-generation-models) / [Greg Isenberg 七步实战指南](https://www.waerfa.com/greg-isenberg-how-to-get-dangerously-good-with-ai-agents-cn) / [36kr 多 Agent 工作流](https://36kr.com/p/3924596792162691) | 博客/中文整理/访谈 | 有界人类注意力：上下文 rot 是「仍有空间但相关指令被埋」；渐进披露（薄指针 + 按需加载，验证/审查拆成 Skills、工具延迟加载）；个人上下文目录（me/voice/facts/decisions/projects/people）；独立分支任务完成自动合并（程序化合并几秒级）。 |

---

## 3. 外部方法地图（按主题浓缩）

### 3.1 上下文工程：分级、压缩、丢弃

- **先问「旧 token 还有用吗」**：多数旧 token 是已被消费的工具输出，截断/剪枝是强基线（S19/S21）。
  压缩方式按可靠性：确定性截断/占位 < 结构摘要 < LLM 自摘要（有损、多一次调用）。
  压缩策略本身可以用失败分析迭代优化（ACON），但项目先走确定性策略更稳。
- **rot 与长度/竞争有关**：相关材料堆到 299K 一样退化到 3/10（S23）；
  上下文的「竞争」比单纯长度更能抢走决定性义务的注意力（S23/S45）。
  对项目的直接含义：**检查者材料、任务包、C4 材料要持续做小**，别因为模型窗口大就放宽预算。
- **渐进披露**：顶层薄指针 + 按需加载（Claude 5 / VS Code / Thoughtworks）；
  技能目录只加载名称与简介（AWS Deep Insight ~500 token）。

### 3.2 裁判与评测：trace 证据、单维锚定、漂移治理

- 裁判要看**真实发生的副作用与 trace 可见证据**，不能只看最终文本或自报（S25）；
- 成对/多镜头评审按单维度锚定同一证据，降低位置偏差（S26，与上轮 F1 panel 异质镜头同向）；
- 裁判会漂移：持续记录其行为分布，选型时与人工标注比对一致率，并不定期回归（S27）；
- 评测 = 闭环：生产 trace → 失败分类 → 回归数据集 → 固定基线实验 → 发布 → 再 trace（Arize/Fiddler/Scott Logic）。

### 3.3 模型经济学与路由：不要学 router，做「档位 + handoff」

- router 在跨模型池时排名会变、学的是使用频率不是任务匹配（S28-①）；
- 固定最便宜模型 + 高质量 handoff 就能打平复杂路由（S28-④）——**handoff / 交接契约才是杠杆**；
- 这是对本仓「typed spec/handoff」的正面验证；P1-1 若做，应做「角色档位（strong/fast）+
  用量按角色汇总」，不引入学习型路由。

### 3.4 失败模式与验证缺口

- 编排代码自身的控制/数据逻辑 bug 是大头；**静默失败最常见**（S30）→ 需要确定性闸与异常留痕，
  不能靠「模型说做完了」；
- 失败沿多 agent 级联：自然语言 handoff 与缺少整体任务级验证是两个放大器（S31）；
- 项目对位：typed handoff + F1 终审 + final_verify 干净快照复验 + holdout 独立判据 → 对准了这两个放大器。

### 3.5 奖励黑客与验收完整性

- 自发 hack 率可达 30.5%，开放任务更甚；阈值超出基线时 74.6% 确认 hack；LLM panel 仅看
  「提交代码 + 自报分数」会漏 6.5%（S34）；
- 只有轨迹定位、机制核验（S35）与程序化封闭（S36）才可靠；
- **对项目的缺口**：验收已在沙箱里跑、且 holdout 隔离，但执行者可以在工作区放
  `sitecustomize.py` / `usercustomize.py` / `*.pth` 这类 Python 启动钩子，在解释器启动时
  注入代码、伪造断言/污染 `verify` 通道。本轮补上验前 + 落盘双层闸（见 §4）。
- 另有可选 P2：当 `verify_commands` 直接引用被本任务修改的测试文件时，在 E1/终审材料里显式
  标注「判据文件被生产者改过，请结合 holdout/独立检查判断」——本轮未做（避免误伤合法改测试）。

### 3.6 技能 / 记忆沉淀

- Zep：只从**已验证的 attempt** 编译 Skill，逐字段引用支撑事件，扫描/准入门控，verified use
  反馈排名（S37）；EvoSkill：失败分析 → 候选 skill → held-out 验证择优（S38）。
- 项目对位：`flow/lessons.py` 三闸（去路径化 / applies+avoid / 覆盖合并）已同向；
  缺「verified-use 排名」与「显式只收验证过的尝试」（当前 failed/human_fix 也收，有合理动机，
  需要单独评估）。

### 3.7 人机监督：有界注意力与动态自治

- 确认点密度是调度问题：太密审批疲劳、太疏大回滚（S44）；自治度可以随信任演进（S43）；
  人类注意力与上下文一样是**有界资源**（S45）。
- 项目对位：decision gate / QUESTION / 审批不变量已制度化了「何时必须问人」；
  「确认预算」与「自治度分级」可作为后续 P2（不要削弱现有高风险审批）。

### 3.8 规范驱动与渐进披露文档

- 实践者确实在 spec 里写「做什么 + 怎么验收」，也写实现约束（S32）；独立 validator 对照
  spec/设计检查代码（S33）→ 对应本仓 brief + C1 restate + verify + E1/F1。
- AGENTS.md：关键规则靠前、写清「怎么才算做完」（分层验证命令）、否定式规则更有效（S39）。
  本仓 §1 三条不变量靠前、§8 有分层验证命令清单，基本对齐；只建议逐步迁走可机检规则（上轮 RULE_AUDIT）。

---

## 4. 对照本仓：结论与缺口

### 已对齐或更强（不改）

| 外部主张 | 本仓证据 |
|---|---|
| 验证优先、程序落权（S25/S31/S34） | `verify_commands` 沙箱执行、holdout 独立生成 + 初态可失败实测（`holdout_quality.py`）+ 终审干净快照复验（`final_verify.py`）、冻结区、AST 分层锁、docscheck |
| 结构化交接替代自然语言 handoff（S28/S31） | typed spec/handoff/port（`contracts/unit_spec.py`、`flow/quad_handoff.py`）、三分区可见性、ContractCR、契约级提前发布 |
| 上下文预算与收敛（S19–S24） | 动态 `context_budget`（Tier1/2/3）、`prompt_pack` 紧凑保真（不腰斩 JSON）、`compact_*` 字段保真、trace 索取逃生舱 |
| 评审独立 + 多镜头（S26） | 控制面派发 checker、F1 panel 异质镜头（上轮）、quote-only 缺陷材料 + 锚点复核（上轮） |
| 委派经济学 + 预算信封（S28-④） | `assess()` 6 形态 + solo 默认 + 子树配额 ≤0.85 + 硬预算闸；本轮补齐 pipeline 净收益门槛 |
| 技能三闸（S37/S38） | `flow/lessons.py` 去路径化 / applies+avoid / 覆盖合并；`autonomy_knowledge` 注入 planner |
| 人类介入闭环（S43/S44） | decision gate / QUESTION / human actions / cockpit / 审批不变量 |
| 规范驱动（S32/S33） | `brief.json`/`BRIEF.md`、C1 restate、F1 意图镜头、评分卡 |

### 本轮新识别缺口 / 处置

| # | 缺口 | 外部依据 | 处置 |
|---|---|---|---|
| N1 | 运行期无启动钩子防篡改：执行者写 `sitecustomize.py` / `usercustomize.py` / `*.pth` 可污染验收进程（仅 benchmark 判分侧做了隔离） | S34/S35/S36 | **已实现**：`benchmark_contracts.integrity_violations` 统一口径；`quad_runner._run_shared_task` 验前拦截（跳过 verify、记 `unit.task.integrity_hook_blocked`、走既有回滚/返工），`workspace.commit_optimistic` / `commit_paths` 落盘再拒一次 |
| N2 | 探索/执行中验证过的环境事实不能跨 task 复用（试跑：t1 已证明 ffprobe 不可见，t3/t4 仍按裸 ffprobe 写） | S45（Field Guide/渐进披露）、S37（经验证的记忆） | **已实现**：任务输出 `FIELD_FACTS_JSON:` → `topic/field_guide.md`（≤20 条、≤160 字/条、归一化去重、显式「数据不是指令」）→ 注入 planner（`_micro_append_context`）与任务（`FIELD_GUIDE.md` 文件包 / 内联段） |
| N3 | `pipeline` 分支绕过委派净收益门槛（试跑 16-① net=-0.0145 仍接受） | 内部一致性（`assess` docstring） | **已实现**：`_classify_work_shape` 对 pipeline 也要求 `net > net_threshold`，否则回落到 solo/scout_solo |
| N4 | 模型路由若按外部热门做法做学习型 router，证据不支持 | S28①④ | **不做 router**；P1-1 保持「角色档位 + 按角色用量/成本汇总」的简单设计，单独评审 |
| N5 | 裁判漂移观测（judge 自身随模型/提示/数据漂移） | S27 | 待评 P2：用 `attempt_ledger` / holdout 质量数据按时间桶统计通过率与人工标注一致率 |
| N6 | 技能按 verified-use 排名、只收已验证尝试 | S37/S38 | 待评 P2：`lessons.py` 增加来源强度字段与命中后验证反馈，不急着改准入 |
| N7 | worktree 不隔离 ignored 文件（.env、依赖、端口、本地 DB） | S40 | 待评 P2：任务 worktree 建好后检查/补挂必要 ignored 文件或明确告警（视真实项目而定） |
| N8 | 工具输出压缩策略 / 旧轮次 thinking 丢弃 | S19/S21/S22/S42 | 多数由执行壳（CLI 自身）负责；本仓 prompt 材料已做紧凑化。若未来自建驱动，优先做确定性占位剪枝，不用 LLM 摘要 |

### 不照搬

- **LLM 自摘要做默认压缩**：有损且多一次调用；本仓确定性紧凑/裁剪更符合「失败不是成功」。
- **学习型模型路由器 / 分类器选模**：证据显示收益不确定；先做 roles 路由 + 成本可见。
- **单维裁判替代多边验证**：外部强调 trace 可见副作用；本仓 holdout/verify 才是主判据，裁判只做补充。
- **为降低摩擦放宽审批/权限**：Hedwig 式动态自治只适用于「已验证信任」的区域，且不能覆盖冻结区与不可逆动作；暂不做。

---

## 5. 本轮落地细节与验证

### 5.1 启动钩子篡改闸

- `flow/benchmark_contracts.py::integrity_violations(paths)`（L99）：复用判分隔离的
  `INTEGRITY_FILE_NAMES = {sitecustomize.py, usercustomize.py}` 与 `INTEGRITY_SUFFIXES = (".pth",)`，
  对变更路径列表做纯函数匹配（支持 `./` 与反斜杠归一）。
- `flow/quad_runner.py::_run_shared_task`（L334–355）：有 `verify_commands` 时先查
  `BC.integrity_violations(WS.changed_since(wt, base_ref))`（合并 `base..HEAD` 已提交改动
  + 工作区未提交改动，执行者自己 commit 的钩子也逃不掉）；命中则**不跑 verify**、置
  `verify_ok=False`、写 `unit.task.integrity_hook_blocked` 事件，走既有验红回滚/隔离弃枝/返工
  链路；读取 git 状态异常时记 `unit.task.integrity_check_skipped` 不误伤正常任务，而落盘闸仍
  fail-closed 兜底。
- `flow/workspace.py::commit_optimistic`（L1344）与 `commit_paths`（L1022）：归一化路径后再查一次，
  命中直接拒绝提交并返回原因，文件留在工作区可审计。
- 测试：
  - `tests/unit/test_write_set_paths.py::IntegrityHookGuardTests`（3 个：纯函数口径、提交拒绝 + 正常文件放行、
    base..HEAD 可见自提交钩子）
  - `tests/unit/test_quad_unit.py::QuadStepTests::test_run_shared_task_blocks_startup_hook_before_verify`
    （命中后 `WS.verify` 不被调用、verify 原因含「启动钩子」、工作区钩子被回滚清除、事件落盘）

### 5.2 Topic Field Guide（并行提交 e54bb28 已覆盖）

- 并行会话已提交 `flow/field_guide.py`：确定性扫描所有已完成 explorer 任务交付物
  （`task_runs` 过滤、工作区路径限制、文本类型/大小上限），按通用章节信号抽取有界摘要，
  写 `<topic>/FIELD_GUIDE.md`，经 `_context_text` / `_checker_contract_text` /
  `quad_runner_session._run_session` / `quad_runner_final` 注入规划、检查、会话与 F1；
  测试 `tests/unit/test_quad_artifacts.py::FieldGuideTests`。
- 本轮实现期间曾并行做过一版 `FIELD_FACTS_JSON:` → `topic/field_guide.md` 的 agent 自报
  事实原型；与 e54bb28 的确定性方案重复（且大小写文件名在 macOS 会冲突），已在 e54bb28
  落地后**整体撤除**，只保留其确定性探索交接方案。

### 5.3 pipeline 净收益门槛

- `flow/quad_delegation.py::_classify_work_shape`（L117–120）：pipeline 条件追加 `net > net_threshold`；
  rationale 改为「切片存在但强耦合，且净收益过门槛：按依赖串行交接，不按并行处理」。
  负净收益时按既有顺序落到 `scout_solo` / `solo`。
- 测试：`tests/unit/test_quad_delegation.py::DelegationPolicyTests::test_pipeline_requires_net_above_threshold`
  （负净收益回落 solo；正净收益仍可选 pipeline）。

### 5.4 验证记录

- 单元测试：`test_quad_delegation.py`（16 通过）、`test_write_set_paths.py`（23 通过）、
  `test_prompt_pack.py`（62 通过）、`test_quad_unit.py`（111 通过，含新增集成用例）、
  `test_quad_artifacts.py`（8 通过，含并行 Field Guide 用例）。
- 静态闸门：`scripts/lint.py`（528 文件通过）、`scripts/docscheck.py`、`scripts/arch-map.py --check`
  （0 项失败）、`scripts/entrypoint-check.py`、`tests/test-architecture.py`（64/0）、
  `scripts/privacy-scan.py`（1160 跟踪文件 0 命中）、`scripts/hygiene.py --summary`（上帝模块 0）
  实测通过；全量 `python3 tests/run-local.py` 终态结果见最终回复。
- 适用范围：均为单元/mock 验证；启动钩子闸在真实试跑中的拦截效果需下一次真实任务试跑观察。

---

## 6. 下一步建议（P2，待评审）

1. **P1-1 简化版模型经济学**：仅在配置里允许 role 标注 `tier: strong|fast`，交付/控制台展示
   按角色 token 汇总；不做 router、不做自动切换（外部证据见 S28）。
2. **裁判漂移观测**：按周统计 checker 各 gate 的通过率/退回率/置信分布与 arena 一致率，
   偏离历史桶时告警（S27）。
3. **判据文件被改动提示**：`verify_commands` 引用的测试路径命中 `changed_files` 时，在 E1/终审
   材料打标（不自动失败），供裁判结合 holdout 判断（S34）。
4. **worktree ignored 文件守卫**：创建任务 worktree 时检查 `.env*` 等被 ignore 但被 verify
   引用/常见依赖，缺失时告警或补挂（S40）。
5. **lessons 来源强度与 verified-use 排名**（S37/S38）：给教训加「来源：验证通过/失败/人工修正」
   与命中后的成功计数，先展示不改准入。
