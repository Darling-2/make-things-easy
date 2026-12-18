# 外部项目对照：缺点、优点与复用决策

> 2026-12-18 对照 ROMA/ReDel/Nautil、Magentic-One、MetaGPT/ChatDev/CAMEL、
> LangGraph/CrewAI/OpenAI Agents SDK、OpenHands/Aider/SWE-agent、
> Voyager、AI Scientist、LiteLLM、Temporal、E2B、Phoenix/Langfuse 后的结论。
> 原则：零件借力、组合自研；不引入运行时依赖，借力走可选外部进程/协议层。

## 本系统主要缺点（按杀伤排序）

1. **协调税未证明值得**：同预算单 agent 对照未跑。Google scaling 实验显示顺序任务多 agent −39~70%；拆分收益是假设不是数据。
2. **checker 独立性不足**：C1–F1 共用接口、跨家族盲审默认关；无外部反馈的自我修正会变差，LLM 自评闸门可能失效。
3. **五系统一仓**：Quad + legacy + life + 模型供给 + 运维面，兼容税、维护面大；scripts 是第二实现层。
4. **标准库全栈自研**：模型路由、tracing、dashboard、队列都有成熟替代，自研成本持续。
5. **上下文与工件**：子报告内嵌父上下文有膨胀风险；artifact URI 化未完成。
6. **原子性/恢复**：Store 多文件崩溃窗、task_runs fencing、outbox epoch 守卫未全闭合。
7. **沙箱边界**：文件系统非 default-deny，API/classic/外部路径隔离弱于 Quad。
8. **提议质量**：manager/explorer 提议只按 problem 精确去重，近重复与低新颖性提议会进库（v6.75 已修）。

## 他人优点与复用决策

| 来源 | 优点 | 决策 |
|---|---|---|
| ROMA / WriteHERE | 分解标注认知类型（think/write/search）供选模路由 | **已复用** v6.75：spec.cognitive_type（+code 类） |
| Magentic-One | Task/Progress 双账本，停滞触发重规划 | **已复用** v6.75：flow/progress_ledger 确定性停滞评估 |
| AI Scientist | 提议先查新颖性再立项 | **已复用** v6.75：提议 token-Jaccard 新颖性去重 |
| Voyager | 自动课程 + 技能库复利 | 部分已有（lessons/skills）；技能检索质量待校准，不新造 |
| ReDel | set_result 显式回传、委派图可视化 | 已有 typed handoff；可视化借 dashboard，不引入 |
| LiteLLM | 模型路由/额度成熟实现 | 可选外部进程接入，不进运行时依赖 |
| Phoenix / OTel | tracing 语义标准 | 对齐 OTel 语义字段，可选导出；不自研 tracing 平台 |
| Temporal / LangGraph | 持久化工作流 | **不替换控制面**：差异化语义会被拆散 |
| E2B | 强隔离沙箱 | 仅强隔离场景可选；默认 bwrap 原语足够 |
| OpenHands / Aider | 成熟执行后端 | 执行壳继续适配，不自研编码 agent |
| MetaGPT / ChatDev | SOP 角色流水线 | **不学**：固定流水线正是本系统要避免的 |

## 保留自研（护城河）

确定性控制面落权、验绿合并+合并复验、正反向交付契约、子树预算配额、
委派经济学门控、typed port 指纹、失败局部化、attempt 账本+同预算基准。

## 下一步（按证据价值）

1. 真实 adapter 跑同预算 pilot（single vs quad），用数据决定拆分策略。
2. checker 独立性：默认开跨家族或至少不同模型档，记录分歧率。
3. artifact URI 化父级上下文；Store 崩溃窗与 fencing 硬化。
4. legacy drain 数据达标后删除；模型供给/运维面拆分评估。
