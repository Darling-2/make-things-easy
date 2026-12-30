# flow — 编排层域地图

`flow/` 是系统最大的层。按**域**读，不要逐个文件翻。

## 域划分

### 1. Quad 递归单元引擎（唯一引擎）

| 文件 | 职责 |
|---|---|
| `quad_runner.py` | 单步循环、C1/C2/E1/C3/C4/F1、子节点、父级整合、根收口 |
| `quad_context.py` | QuadContext 注入面 + 预算硬闸（预留/结算/暂停） |
| `quad_schedule.py` | Topic 投影、就绪/阻塞调度刷新、就绪优先级 |
| `quad_decomposition.py` | 拆分契约 v2：C1 purpose/deliverable/并行理由；C4 children/aspects 覆盖矩阵 |
| `quad_delegation.py` | 自适应委派经济学、`DELEGATION_JSON` 协议、子契约校验（默认 solo） |
| `quad_contracts.py` | 跨分支契约协商 / LCA `contracts/exports` 发布 |
| `quad_governance.py` | 树外 Topic Manager 干预队列（注入/剪枝/强拆/强合/契约仲裁） |
| `quad_escalation.py` | 失败升级、重开、证据死端 |
| `quad_intervention.py` | 人工暂停/打回/拒绝；`human_actions.py` 待办动作 |
| `quad_rework.py` | 严格逐层打回直接子节点与定向返工 |
| `quad_artifacts.py` | 工件登记、SQLite FTS 检索、带审计的 inspect 逃生舱 |
| `quad_handoff.py` | typed handoff 解析与归一 |
| `context_budget.py` | 三层递进上下文预算（按模型窗口动态比例，Tier1 2048 字符） |
| `unit_tasks.py` | Unit 内 task DAG、wave、write-set 分组 |
| `promotion.py` | ADaPT 提升：失败叶子提升为新子 Unit 再拆（有界） |
| `tree_surgery.py` | 树手术/重挂/回收（受审计） |
| `recovery_policy.py` / `progress_ledger.py` | 恢复策略、进展账本 |
| `context_allocation.py` | 子树上下文/预算分配 |

### 2. 计划、预算与质量

| 文件 | 职责 |
|---|---|
| `planner_evidence.py` / `planner_investigation.py` | 确定性证据包（索引/测试/兄弟/失败史）与只读调查循环（≤2 轮） |
| `budget_envelope.py` | 子树预算配额与软降级（子合计 ≤0.85） |
| `attempt_ledger.py` / `attempt_strategy.py` | attempt 校准账本与策略阶梯（同指纹不重复同路） |
| `plan_check.py` / `plan_scoring.py` | 确定性计划闸与评分 |
| `decision_gate.py` / `decision_gate_store.py` / `decision_gate_orca.py` | 决策闸（无主 gate 拒绝、hold 不放行、安全点挡派发）；账本段 IO 与 Orca 接入/回推拆在 store/orca helper，主文件再导出保面 |
| `review_loop.py` / `final_review.py` / `final_verify.py` | 生产⇄检查⇄返工环、终审、最终验收 |
| `checker_panel.py` / `checker_panel_wiring.py` / `holdout_quality.py` | 检查者面板（opt-in）与留出验收质量 |
| `calibration.py` / `capability_report.py` / `quad_bench.py` | 校准、能力报告、同预算基准 |
| `features.py` / `lessons.py` / `proposal_lineage.py` / `evidence_ledger.py` | 汇总、功能账本、经验、提案血统、证据账 |

### 3. 交付

| 文件 | 职责 |
|---|---|
| `deliverables.py` | 交付包收集（含 Quad 按 Unit 分区；RESULT/BRIEF/scorecard 入包） |
| `delivery_standard.py` | 确定性交付评分卡 + 统一结果卡（F1 前置闸、`RESULT.md`） |
| `delivery_dispatch.py` | 终态收口、回执入箱、投递 |

### 4. 入口、控制与自主

| 文件 | 职责 |
|---|---|
| `intake.py` | 统一入口、打标签、复杂度闸；提交即落任务书 |
| `task_brief.py` | 任务书生命周期（`brief.json` / `BRIEF.md`）：确定性构建、幂等落盘、读取 |
| `tier.py` | 任务分级 T0/T1/T2 确定性判定 |
| `engine_router.py` | 路由到 Quad；legacy topic 明确拒绝（已退役） |
| `runner.py` | 推进器入口（恢复暂停、消费人工介入、按容量路由） |
| `roles.py` | 可派角色注册表（`_RUNNABLE`） |
| `autonomy.py` / `autonomy_roles.py` / `autonomy_knowledge.py` / `autonomy_seed.py` / `evolution.py` / `evolution_experiment.py` | 自主双角色（探索者向外 / 管理者向内）与自进化（实验契约/兑现验证） |
| `blackboard.py` / `workspace.py` | 黑板/WAL、项目级工作区/写锁/提交/验绿合并/冻结区 |
| `cancel_queue.py` | 取消子树持久队列 |
| `discovery.py` | 资源/技能发现 |
| `topology_projection.py` / `a2a_delegate.py` | 拓扑投影、A2A 委派 |

### 5. 旧链兼容（只修不扩）

| 文件 | 职责 |
|---|---|
| `unit_aggregation.py` / `unit_acceptance.py` | 旧链聚合与验收剧本（保留给历史记录/兼容调用） |
| `intervention.py` | 人工介入（旧 Workstream 状态机/升级模块已删除） |

## 放置规则

- 新功能先判断属于哪个域；不要在 `flow/` 根新增无域名的杂项。
- `quad_*` 只给递归 Unit 引擎；`unit_*` 只给容器/单元执行；`*_gate` 只做闸门。
- 与流程无关的纯工具放 `ports/` 或 `store/`；不要放 `flow/`。
- 任何新阶段都要有：contracts 字段 → 状态转移 → 负向测试 → 事件账。
- 旧链文件只修兼容问题，不扩散新功能。

完整依赖图与"新代码放哪"见 [docs/ARCHITECTURE-MAP.md](../../../docs/ARCHITECTURE-MAP.md)。
