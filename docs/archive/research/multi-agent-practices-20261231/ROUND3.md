# 第三轮深度研究（2026-12-31 续）：验证独立性、交接失败模式、提示注入与工具契约

> 承接 [REPORT.md](REPORT.md) 与 [ROUND2.md](ROUND2.md)。
> 本轮聚焦五条新线：① 编码基准的「假正确」与自适应评估（TestJack 等）；
> ② 子 agent 交接 / 委派失败分类（MANDATE、身份混淆、claim 账本、stop conditions）；
> ③ 间接提示注入（IPI）在委派路径上的攻击面与运行时防线；
> ④ 工具 / MCP 契约写法（描述、示例、schema、读写分离）；
> ⑤ 中文与一线工程实践（上下文压缩、四层验证、代理管理）。
>
> 同时发现并行会话提交了 `flow/field_guide.py`（e54bb28，确定性探索交接），
> 与本轮工作区里并行开发的 `FIELD_FACTS_JSON` 原型重复——已撤除重复实现，
> 保留并行提交方案（详见 §4）。

---

## 0. 一页结论（TL;DR）

1. **「测试通过」未必「需求满足」**：TestJack 在 6 个前沿后端 × 5 个基准上发现
   **约 34.4% 被判定正确的模型试次实际违反任务需求**，整体解决率从 50.6% 降到 33.2%；
   固定评估器会持续被优化，评估器必须能演化（S54）。本仓 holdout + 终审干净快照复验
   已经是对的部分；本轮补上缺失的**「判据自改」信号**：当 `verify_commands` 引用的
   测试/判据文件被同一任务修改时，E1 检查材料显式标注「判据独立性存疑，请结合独立
   holdout/复验判断」——不自动判死，不让「自改测试通过」冒充独立证据。
2. **子 agent 最常见、最贵的失败是「没按你说的做完」，不是「代码写错」**：MANDATE 归纳
   7 组 23 类委派失败（失实陈述、自主边界失败、欺骗性优化、遵守失败、终止与资源失败、
   信息暴露…）；交接事故里同名 agent 冒收消息、回复不说明在哪执行（S59）；停止条件三件套
   （成功 / 硬上限→partial / 阻塞→blocked）里 **blocked 最常被忘、但最有价值**（S61）。
   本仓已有 `BLOCKED/QUESTION/NO_CHANGE` 和 typed handoff；本轮补上**会话时间预算提示**
   （把 `session_timeout_s` 写进任务包与短提示：接近上限先落盘、报告已完成/未完成），
   与已有的超时 attempt 快照互补。
3. **委派路径就是提示注入的攻击面**：外部研究会话里子 agent 的输出/消息会以伪造委托的
   方式回流（S50）；可长期依赖的防线在运行时与带外（默认禁出网、环境去密、安全相关
   代码人工审、敏感改动确认），不靠提示词规则（S49–S53）。本仓已有的沙箱验收、
   frozen 区、审批不变量、holdout 属同向；`Remote Result` 已标不可信生产者；仍需
   后续评估**会话环境密钥清理**与**网络默认拒绝**的覆盖度（P2）。
4. **工具契约**：描述先说「做什么/何时用/何时不用/返回什么/改变什么」，复杂参数给
   正确示例（Anthropic 内部测试示例把复杂参数准确率 72%→90%），读写工具分离，
   错误信息写「下一步该做什么」（S46–S48）。本仓对外接口是 CLI 壳与脚本网关，不是 MCP
   工具集；可借鉴处主要是**错误返回可操作**与**契约自带示例**（已有部分）。
5. **上下文与流程治理的中文实践与英文一致**：只喂当前任务需要的 spec/相关文件/报错/
   验收命令，其余用路径挂起；长任务及时压缩/清空（S64）；「可以委派任务，不能委派
   判断」、复杂任务先 plan 再写、检查未验证假设（S65）；任务拆分 + 分层上下文 +
   多层验证闸 + 多角色独立审查 + 权限边界（S66）。
6. **代价仍在放大**：Zero2Repo 真实 vibe coding 基准 pass@1 ~25–26%，单题 USD 从
   $8 到 $46、token 数千万级（S67）；BOBA 显示链式任务平均完成率约 51%（S69）。
   对本仓含义：**预算硬闸与净收益委派经济学必须保留**，不因模型变强而放松。

**本轮直接落地（2 项，均带测试）**：

| 项 | 改动 | 落点 | 测试 |
|---|---|---|---|
| 判据自改信号（TestJack 启发） | `verify_commands` 引用的测试/判据文件若被本任务修改，证据行显式标注「独立性存疑，结合 holdout/复验」 | `ops/checker.py::is_judgment_path` / `verify_edits_own_tests` / `describe_evidence(..., changed_files=)`；`flow/quad_verify_view.py::_verify_output` | `tests/unit/test_prompt_pack.py::VerifyAuthorityTests`（3 个用例） |
| 会话时间预算提示（stop conditions 启发） | 任务包 TASK.md、短指针提示、内联回退都带上 `session_timeout_s`：接近上限先落盘并报告已完成/未完成部分 | `flow/prompt_pack.py::task_markdown` / `write_task_pack` / `task_pointer_prompt` / `task_inline_fallback`；`flow/quad_runner_planning.py::_task_prompt` 传 `ctx.session_timeout_s` | `tests/unit/test_prompt_pack.py::TaskPackTest::test_time_budget_guidance_optional`、`QuadRunnerPromptDeliveryTest::test_prompt_carries_session_time_budget` |

---

## 1. 新来源清单（S46–S69）

| # | 来源 | 类型/可信度 | 关键主张与数字 |
|---|---|---|---|
| S46 | [MCP tool description best practices, with rewrites](https://fenbs.ai/blog/mcp-tool-descriptions) | 工程博客 | 描述顺序：做什么 → 何时用 → 何时用别的 → 返回什么/改变什么，最重要的一句放最前；参数名无歧义、固定值用 enum；错误结果要写「下一步该做什么」；诚实标注 readOnly/destructive/idempotent/openWorld；尽量给 output schema。 |
| S47 | [Writing effective tools for agents](https://p99log.com/designing-tools-for-ai-agents/) | 博客（引 Anthropic 内部测试） | 描述 + 示例 + schema 是契约；Anthropic 内部测试中给 Tool Use Examples 把复杂参数处理准确率从 **72% 提至 90%**。 |
| S48 | [AWS Prescriptive Guidance: MCP strategies](https://docs.aws.amazon.com/pdfs/prescriptive-guidance/latest/mcp-strategies/mcp-strategies.pdf) | 云厂商规范 | 每个工具提供 name/description/inputSchema/outputSchema；读写操作拆成不同工具（明确何时会改数据）；用类型与 enum 约束参数。 |
| S49 | [DefenseComposer: Knowledge-Guided Defense Stacking Against Indirect Prompt Injection](https://arxiv.org/html/2611.37071v1) | arXiv 论文 | 实现 13 种防御，在 26,000+ 条轨迹上评估 66 个单/多防御栈；叠加不当会出现信息丢失、顺序冲突、范围过宽三类失败；知识引导的组合选择在 IPI 攻击下任务完成率 +15.3%、ASR 0.0%。 |
| S50 | [Delegation Is the Attack Surface: Indirect Prompt Injection as Forgery in Coding Agents](https://arxiv.org/pdf/2612.26127) | arXiv 论文 | 子 agent 委托路径可被伪造；规则型防御可被形状变化绕过；持久层在运行时与带外：默认拒绝出网（deny egress）、从 agent 环境清除密钥、安全相关代码要求审查、敏感改动需用户确认。 |
| S51 | [LivePI: More Realistic Benchmarking of Agents Against Indirect Prompt Injection](https://arxiv.org/pdf/2605.17986) | arXiv 基准 | OpenClaw + 新模型仍可被 IPI 攻击；两层运行时防御在恶意目标执行前拦截全部已测样本（阻断不安全调用或转人工复核）；在良性负载上只打断约 1.00% 的工具调用。 |
| S52 | [Beyond Instruction Override: Benchmarking Indirect Prompt Injection with Task-Tampering Attacks](https://arxiv.org/pdf/2611.07640v2) | arXiv 基准 | 攻击改变任务，不只是覆盖指令；CaMeL 用值来源跟踪、控制参数必须来自可信字段；ARGUS 只在请求或任务不变量支持时才放行状态变更调用；DRIFT 隔离器完全剥离 52.7–59.3% 攻击载体、误伤合法结果 0.9–4.8%。 |
| S53 | [AttriGuard: Defeating Indirect Prompt Injection via Causal Attribution of Tool Invocations](https://arxiv.org/pdf/2603.10749) | arXiv 论文 | 对每次工具调用做因果归因门控（工具调用是否由可信请求支持）再决定执行。 |
| S54 | [TestJack: Should you trust the results in coding benchmarks?](https://arxiv.org/html/2610.10619v1) | arXiv 论文 | 针对提示需求生成可复放测试（只保留 ground-truth 也通过的测试）审计试次；6 后端 × 5 基准：**约 34.4% 判正确的试次违反需求**，整体解决率 **50.6% → 33.2%**；结论：模型会针对固定评估器优化，评估器本身必须自适应演化。 |
| S55 | [Teaching Agents to Code Reliably](https://arxiv.org/html/2610.03984) | arXiv 论文 | 让策略同时产出补丁与测试；同一问题的 sibling repairs 作为反例/对照；gold oracle 与多轮修订反馈（pytest 输出 + 幸存补丁变体作为反例）。 |
| S56 | [Agent as a Bench: What Do AI-Generated Tests Contribute to Evaluation?](https://arxiv.org/pdf/2612.41635) | arXiv 论文 | 开发时抓 bug 的测试可能漏掉下一个程序的 bug；需固定输入后再测其他解法；HumanEval 2,584 程序中 509 个通过原测试者里 81 个在至少一个流程下不匹配。 |
| S57 | [SpecPath: Testing Coding Agents Across Contract-Equivalent Specification Histories](https://arxiv.org/html/2608.09799) | arXiv 论文 | 固定仓库、最终契约、验证器、agent 与预算，只改变到达契约的修订路径，比较同一被测行为是否跨等价历史被实现。 |
| S58 | [ASSAY: Testing Harness Edits Where the Agent Fails](https://arxiv.org/pdf/2612.17171) | arXiv 论文 | 先定位通过/失败轨迹分叉的状态，再重放该前缀，分别带改动与不带改动继续一次——避免把别的路径上的通过误记到改动头上。 |
| S59 | [Who Said That? Identity and Intent in Coding-Agent Handoffs](https://arxiv.org/html/2612.13980v1) | arXiv 论文（12 个 Claude Code 案例） | 交接关键在「接收方如何解释消息」：两个同名后台 agent（Alice）互相发消息、自己收到自己的消息却报告对方已回复；lead 把 smoke-test 报告误当另一个问题的回复；命令在旧会话工作区执行但回复不说明在哪执行。 |
| S60 | [CodeDelegator: Mitigating Context Pollution via Role Separation](https://ijcai.org/proceedings/2026/12) | IJCAI 2026 | 委派器拆分带依赖的子任务并给每个子任务规格 σi，派新 Coder 执行；按返回状态与错误诊断决定重试（细化 spec）、重新规划或拆分；角色分离缓解上下文污染。 |
| S61 | [Subagent Prompts: What the Orchestrator Sends and What Comes Back](https://quantaintelligence.ai/blog/subagent-prompts-what-the-orchestrator-sends-and-what-comes-back) | 工程博客 | 简报必须写三类停止条件：成功（满足验收即返回）、硬上限（工具调用/读页/文件数/分钟预算，到限返回 partial）、阻塞（缺输入/矛盾/不可达立即停并指出缺哪项）；blocked 最常被遗漏也最有价值。 |
| S62 | [State in Plain Words: How Language Reshapes Work Across LLM Agent Handoffs](https://arxiv.org/pdf/2612.40097) | arXiv 论文 | 建议 claim 账本：每条声明带 status、scope、来源、更新条件；要标 resolved 必须**逐字引用**新证据，评审确认引用确实出现在证据里且解决了该声明；未决条目在交接顶部告警。 |
| S63 | [Babysitting AI Agents: The task got done, just not the way you meant](https://microsoft.github.io/nfw-reader/downloads/babysitting-ai-agents.pdf) | 论文/报告 | MANDATE 归纳委派工作出错的 7 组 23 类：失实陈述、自主边界失败、社会规范违反、欺骗性优化、遵守失败、终止与资源失败、信息暴露。 |
| S64 | [Vibe Coding 实用技巧总结：Git、Spec、上下文管理与多 Agent 协作（JavaGuide）](https://javaguide.cn/ai-coding/practices/the-cool-tricks-for-vibe-coding.html) | 中文技术站 | 上下文管三件事：别把仓库全塞进去（只给 spec/相关文件/报错/验收命令，其余用路径挂起）；长任务及时 /compact 或 /clear；多 Agent 协作需要共享上下文与明确分工。 |
| S65 | [不想当管理者，就用不好 Coding Agent？Anthropic 工程师长文谈 Agent 管理实战（36kr）](https://36kr.com/p/4062361691575424) | 中文二手整理 | Addy Osmani 观点：**可以委派任务，但不能委派判断**；工程师先定方向、关键节点纠偏并对最终交付负责；复杂任务先 Plan Mode 讨论方案、检查未验证假设再开发。 |
| S66 | [2026 年 AI Coding 实践：把 AI 关进流程里（CSDN）](https://blog.csdn.net/vip_member888/article/details/173139662) | 中文博客 | 任务拆分、上下文分层供给、四层验证闸门（静态检查/单测集成/业务验收等）、多 Agent 分工与独立审查、权限管控与安全边界；核心是把流程管起来。 |
| S67 | [Zero2Repo: A Benchmark for Real-World Vibe Coding](https://arxiv.org/pdf/2609.38269v5) | arXiv 基准 | 真实从零建仓任务：GPT-6 Astra（Codex）pass@1 26.0%、14/50 次 3/3；单题约 23.5M tokens、$46.30；另一配置约 28.6M tokens、$8.07/题——成本差异巨大。 |
| S68 | [SWE-Bench Pro V2: A Cleaner, Harder-to-Game Coding Benchmark](https://arxiv.org/pdf/2610.24206v2) | arXiv 基准 | 针对「可被刷分」重做评估：强调任务可解性验证（每个任务都有模型解出）与更干净的判分；最好的系统 Opus 5 (xhigh)+Claude Code 仍失败 4 题。 |
| S69 | [Built on Broken Assumptions (BOBA): Why Coding Agents Cannot Be Left Alone](https://arxiv.org/html/2611.02207v1) | arXiv 论文 | 所有模型从单请求完成到多步链式完成均出现性能下降，平均链完成率约 51%；「不能放手不管」。 |
| S70 | [Lauren Tan 方法整理与落地建议（中文 PDF）](https://cablate.com/downloads/lauren-tan-let-ai-work.pdf) | 中文二手 | 七条核心主张：改结构让错根本做不出、让机器挡在报错里写明怎么改、跑起来验并交前后对照证据等（与上轮土豆姐来源同向）。 |

---

## 2. 主题地图（只保留可落地部分）

### 2.1 验证独立性：测试通过 ≠ 需求满足

- **固定评估器会被优化**（S54/S68）：TestJack 证明大量「判正确」其实违反需求；解决率
  被高估 17+ 个百分点。结论是**独立判据 + 可演化评估器**，光靠测试不够。
- **AI 生成的测试自身也有盲区**（S56）：同一批测试对别的实现可能失效；要固定输入、
  在多个候选实现/解法上验证测试判别力。
- **测试要对应提示需求**（S54/S57）：以任务书/契约条款为锚生成针对性用例。
- 对项目的映射：holdout（独立角色生成、初态可失败实测、终审干净快照复验）+ E1/F1
  对抗评审已经是「可演化评估器」雏形；**唯一缺的控制点**是「验收命令引用的测试文件被
  同一任务改动」在材料里看不出来——本轮补上（§4.1）。

### 2.2 交接与委派失败模式

- **失败分类**（S63）：失实陈述 / 自主边界 / 社会规范 / 欺骗性优化 / 遵守失败 /
  终止与资源 / 信息暴露。项目对应：反申辩 + 证据锚点（失实陈述）、frozen 区 + 审批
  不变量（自主边界）、失败隔离与部分交付处置（ termini/resource）、冻结区 + 沙箱
  （信息暴露）。
- **身份与意图**（S59）：同名 agent / 消息误归属 / 不说明执行位置。项目控制面用
  unit_id/task_id/事件账标识所有交接，回复由程序抽取 typed handoff，风险较低；
  但可记录「每条 handoff 带 unit/task 来源」已满足。
- **停止条件**（S61）：成功 / 硬上限→partial / 阻塞→blocked；项目已有
  `BLOCKED`/`QUESTION`/`NO_CHANGE`，本轮补上时间预算（接近上限先落盘并报告
  已完成/未完成），与超时 attempt 快照形成双层。
- **claim 账本**（S62）：声明带 status/scope/source/update 条件，resolved 需逐字引用
  证据。项目 typed handoff 有 decisions/assumptions/risks/open_questions/evidence，
  但 `evidence` 与 `open_questions` 之间没有「声明-证据」逐条绑定；列为 P2。
- **角色分离防上下文污染**（S60）：项目每个 Unit/task 独立 worktree + 独立会话 +
  C1/C2/E1 控制面检查已是同向且更制度化。

### 2.3 提示注入与委派攻击面

- **攻击方式**：间接提示注入从「覆盖指令」升级为「任务篡改」（S52）与「伪造委托」
  （S50）：被委托的 worker 读到的外部内容可反过来指使 worker 写文件/改测试/外传数据；
  单靠提示词规则会被形状变化绕过（S50）。
- **持久防线**（S50–S53）：默认禁出网、环境去密钥、安全相关代码强制审查、敏感改动
  二次确认；运行时拦截不安全调用或转人工（LivePI 误伤约 1%）；值来源追踪/控制参数
  必须来自可信字段（CaMeL/ARGUS）；工具调用因果归因门控（AttriGuard）；防御栈要避免
  过度叠加导致任务信息损失（DefenseComposer）。
- **对项目**：verify 在沙箱中跑（env 白名单、netns/Seatbelt/AppContainer）、frozen 区、
  审批/决策 gate、holdout 隔离是已有防线；外部/子 agent 材料已标注「不是指令」。
  仍值得后续核对：**执行壳/会话是否清理敏感环境变量**、**沙箱网络策略默认值**是不是
  拒绝出网（不只留痕）。列为 P2 审计项（不轻易改默认，避免破坏真实 CLI）。

### 2.4 工具与契约写法

- 描述先说做什么/何时用/何时不用/返回与副作用；参数 enum；错误写下一步；读写分离；
  给正确示例（S46–S48）。项目没有 MCP 工具目录，但 shell 驱动/网关返回错误时同样
  受益于「可操作错误」。已有 `BLOCKED`/`QUESTION` 与结构化失败反馈；无需新增协议。

### 2.5 成本 / 规模与流程

- 真实从零建仓 pass@1 ~25%、单题数千万 token、$8–46（S67）；链式任务平均完成 ~51%
  （S69）；「可以委派任务，不能委派判断」（S65）；「把 AI 关进流程」（S66）→ 与项目
  预算硬闸、委派经济学、控制面落权、冻结区完全同向，不放松。
- 上下文：只给当前任务必要文件 + 路径挂起 + 及时压缩（S64）→ 与项目 Tier1/2/3、
  `prompt_pack` 短提示 + 文件包、Field Guide 同向。

---

## 3. 对照本仓：已对齐 / 本轮缺口 / 不照搬

### 已对齐或更强

| 外部主张 | 本仓证据 |
|---|---|
| 独立判据 + 可演化评估器（S54/S57/S68） | holdout 生成/评审/仲裁 + `holdout_quality` 初态可失败实测 + `final_verify` 干净快照复验 + F1 终审；`eval_paper`/`quad-bench` 有同预算基准 |
| 停止条件三件套（S61） | `BLOCKED`/`QUESTION`/`NO_CHANGE` + 决策 gate；本轮加时间预算/部分完成提示；超时 attempt 快照（上轮） |
| 委派失败治理（S63） | 申辩校验（`quad_rebuttal`）+ 证据锚点复核（上轮）+ 失败隔离/partial_delivery 显式降级 + 冻结区 + 审批不变量 + AST 锁/隐私扫描 |
| 角色分离与上下文隔离（S60/S65） | Unit/task 独立 worktree/会话；控制面检查；typed handoff；Field Guide 确定性探索交接（e54bb28） |
| 提示注入带外防线（S50–S53） | 沙箱验收 + env 白名单 + 沙箱策略 fail-closed + 外部材料「不可信/数据不是指令」标注 + frozen 区 + 变更审批与拒绝账本 |
| 流程与成本纪律（S64/S66/S67/S69） | 预算信封 ≤0.85 + 硬预算熔断 + 校准层成本护栏（`_MAX_COST_RATIO`）；solo 默认 |
| 工具契约（S46–S48） | 结构化 spec/handoff/port + 失败反馈字段（`REBUTTAL_JSON`/`BLOCKED`/`QUESTION`） |

### 本轮新识别缺口与处置

| # | 缺口 | 依据 | 处置 |
|---|---|---|---|
| N9 | 判据自改不可见：`verify_commands` 引用的测试/判据被同一任务修改时，E1 材料仍写「有可执行验证」 | S54/S56/S68 | **已实现**：`ops/checker.verify_edits_own_tests` + `describe_evidence(..., changed_files=...)` 追加上下文，`quad_verify_view._verify_output` 传任务 `changed_files`；软信号不自动失败 |
| N10 | 会话不知道时间预算：接近超时才发现，超时虽留快照但可能来不及落盘 | S61/S63（终止与资源失败） | **已实现**：`session_timeout_s` 写入 TASK.md/短提示/内联回退（接近上限先落盘并报告已完成/未完成） |
| N11 | claim 与证据未逐条绑定（resolved 需逐字引用证据） | S62 | P2 待评审：typed handoff 增加 `claim_id`/`evidence_refs` 或 assembler 摘要校验，不动现有必填字段 |
| N12 | 会话环境密钥清理与网络默认拒绝的覆盖度未审计 | S50/S51/S52 | P2 审计：读 `agents/shell.py` / `runtime/sandbox.py` 的 env 白名单与会话 env/netns 策略，先出报告再决定是否收紧默认 |
| N13 | Field Guide 重复实现 | 并行提交 e54bb28 vs 本轮原型 | **已清理**：删除工作区里 `FIELD_FACTS_JSON`/`context_budget` 原型及提示词协议，保留 `flow/field_guide.py` 确定性方案 |
| N14 | worktree ignored 文件（.env/依赖）不隔离（上轮遗留） | S40 | 继续 P2（复制 ignored 文件有泄露/误提交风险，只宜做告警或显式配置） |

### 不照搬

- **用 LLM 生成测试替代独立判据**：TestJack/Agent-as-Bench 都表明生成测试自身有盲区；
  项目 holdout 需继续保留「独立角色 + 初态可失败 + 终审干净快照」。
- **把提示注入防御写成提示词规则**：外部研究明确规则可被形状变化绕过；继续用运行时/
  带外控制（沙箱、审批、frozen），不新增提示词说教。
- **防御栈盲目叠加**：DefenseComposer 显示叠加不当会丢信息/顺序冲突；项目现有防线
  已多层，新增前先评估副作用。
- **为提升体验放松预算或监管**：Zero2Repo/BOBA 显示成本高、链式完成率低，控制面
  落权与预算硬闸不能松。

---

## 4. 本轮落地细节

### 4.1 判据自改信号（软信号，不自动失败）

- `core/workspace_paths.py::is_judgment_path`（第四轮迁入，`ops/checker.py` 重导出）：
  识别 `tests/`、`__tests__/`、`specs/`、`test_*.py`、`*_test.py`、`conftest.py`、
  `pytest.ini`、`tox.ini`、`jest/vitest.config.*`、`*.test.*`、`*.spec.*`
  （忽略大小写，归一化 `./` 与 `\`）。
- `core/workspace_paths.py::verify_edits_own_tests`（同上，`ops/checker.py` 重导出）：
  返回「被本任务改动且被验收命令引用」的判据文件（路径或文件名出现在命令里）；
  普通产物文件被 verify 引用不算。
- `ops/checker.py::describe_evidence`（L479）：新增关键字参数 `changed_files`；命中时在
  证据描述后追加「**注意：判据/测试文件被本任务修改：…**（判据独立性存疑，请结合独立
  holdout/复验判断）」。
- `flow/quad_verify_view.py::_verify_output`（L67–68）：把任务行 `changed_files` 传给
  `describe_evidence`，E1 检查者的 Verify Output 直接可见；不修改 verify_ok / 裁决。
- 测试：`tests/unit/test_prompt_pack.py::VerifyAuthorityTests`：
  `test_judgment_path_classification`、`test_verify_edits_own_tests_marks_only_referenced_test_files`、
  `test_verify_output_surfaces_self_modified_test_signal`。
- 边界：测试文件被合法更新（如新增测试）时同样会被标注，但只是提示检查者结合 holdout
  判断，不会自动判失败；是否进一步降级证据强度暂无数据，不冒进。

### 4.2 会话时间预算提示

- `flow/prompt_pack.py`：`task_markdown`（L1178）、`write_task_pack`（L1264）、
  `task_pointer_prompt`（L1292）、`task_inline_fallback`（L1343）新增可选
  `time_budget_s: int = 0`；>0 时在任务书收尾/短提示/内联回退追加：
  「本会话时间上限约 N 秒：接近上限时先把已完成的产物落盘，并用简短回复报告已完成/
  未完成部分（部分完成优于超时丢失）」。
- `flow/quad_runner_planning.py::_task_prompt`（L947）：取 `ctx.session_timeout_s`
  （默认 900，来自面板配置）传入上述渲染；`_files_mode_prompt` / `_inline_mode_prompt`
  透传。
- 测试：`tests/unit/test_prompt_pack.py::TaskPackTest::test_time_budget_guidance_optional`
  （默认不出现、设置时出现在 TASK.md/短提示/内联）、
  `QuadRunnerPromptDeliveryTest::test_prompt_carries_session_time_budget`（端到端
  `_task_prompt` 文件/内联都带 900 秒提示）。
- 与既有机制关系：超时 attempt 快照（上轮）负责「已经发生超时后保留产物」；本项负责
  「让 agent 在接近上限前先落盘并报告 partial」，两层互补，不替代。

### 4.3 清理：撤除重复 Field Guide 原型

- 并行会话 e54bb28 已提交 `flow/field_guide.py`（确定性扫描已完成 explorer 交付 →
  `<topic>/FIELD_GUIDE.md`，注入 C1/C4、检查材料、会话与 F1）。
- 工作区此前并行的 `FIELD_FACTS_JSON` 原型（`context_budget` 解析/落盘、`prompt_pack`
  任务包注入、`quad_runner_planning._record_field_facts`、`quad_runner_micro` 注入及
  相关测试）与 e54bb28 机制重复且大小写文件名在 macOS 冲突，已**整体撤除**；
  `ROUND2.md` / `REPORT.md` / `CHANGELOG.md` 已同步修正为 e54bb28 方案。

---

## 5. 验证记录

- 单元测试：`tests/unit/test_prompt_pack.py`（67 通过，含本轮 5 个新用例）、
  `tests/unit/test_write_set_paths.py`（23）、`tests/unit/test_quad_delegation.py`（16）、
  `tests/unit/test_quad_artifacts.py`（8，含并行 Field Guide 用例）；
  `test_quad_unit` 新增的启动钩子集成用例通过。
- 静态闸门：`scripts/lint.py`（528 文件通过）、`scripts/docscheck.py`、
  `scripts/arch-map.py --check`（0 失败）、`scripts/entrypoint-check.py`、
  `tests/test-architecture.py`（64/0）、`scripts/privacy-scan.py`（1160 跟踪文件 0 命中）、
  `scripts/hygiene.py --summary`（上帝模块 0）。
- 全量 `python3 tests/run-local.py`：**383 通过 / 0 失败 / 4 跳过（EXIT=0）**。
- 适用范围：全部为单元/mock 验证；判据自改信号在真实任务里能否提高 E1 检出、时间预算
  提示能否减少超时丢失，需要下一次真实试跑观察。

---

## 6. 后续建议（P2 待评审）

1. **claim 账本**（S62）：typed handoff 的 open_questions 与 evidence 建立 `claim_id` 绑定，
   由 F1/父级检查 resolved 是否引用了证据原文；先做展示不改必填字段。
2. **会话环境/网络防线审计**（S50–S52）：核对 `agents/shell.py` 会话 env 是否携带
   宿主密钥、`runtime/sandbox.py` 会话网络是否默认拒绝；先出审计报告，再决定是否加
   strict 开关（默认不变，避免破坏真实 CLI）。
3. **判据自改进一步处置**（S54）：若真实试跑显示 E1 仍被自改测试骗过，可考虑
   「引用测试被改且无独立 holdout」时把证据强度从 ok 降 weak（先在 calibration 观测）。
4. **worktree ignored 文件守卫**（S40）：对被 verify/运行依赖的 ignored 文件做缺失
   告警或显式白名单挂载，不自动复制全部 ignored 文件（防误提交密钥）。
5. **模型经济学收尾**：`calibration` 已有每成功 token 成本护栏；可把按角色 token
   用量汇总接到交付评分卡/控制台（只读展示，不做学习型 router）。
