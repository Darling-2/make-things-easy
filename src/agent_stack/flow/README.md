# flow — 编排层域地图

`flow/` 是系统最大的层。按**域**读，不要逐个文件翻。

## 域划分

### 1. Quad 递归单元引擎（新任务默认）

| 文件 | 职责 |
|---|---|
| `quad_runner.py` | 单步循环、C1/C2/E1/C3/C4/F1、子节点、父级整合、根收口 |
| `quad_decomposition.py` | 拆分契约 v2：C1 purpose/deliverable/并行理由；C4 children/aspects 覆盖矩阵 |
| `quad_escalation.py` | 失败升级、重开、证据死端 |
| `quad_intervention.py` | 人工暂停/打回/拒绝 |
| `quad_artifacts.py` | 工件登记、SQLite FTS 检索 |
| `context_budget.py` | 子交付进入父级 prompt 的硬预算 |
| `unit_tasks.py` | Unit 内 task DAG、wave、write-set 分组 |

### 2. 旧容器链（兼容，不接新任务）

| 文件 | 职责 |
|---|---|
| `unit_runner.py` | 旧容器 topic 执行器 |
| `unit_aggregation.py` | 旧链聚合 |
| `unit_acceptance.py` | 旧链验收剧本 |
| `workstream.py` / `runner.py` | 旧 Workstream 状态机与路由 |

### 3. 交付

| 文件 | 职责 |
|---|---|
| `deliverables.py` | 交付包收集（含 Quad 按 Unit 分区；RESULT/BRIEF/scorecard 入包） |
| `delivery_standard.py` | 确定性交付评分卡 + 统一结果卡（F1 前置闸、`RESULT.md`） |
| `delivery_dispatch.py` | 终态收口、回执入箱、投递 |
| `delivery_gate.py` | 交付闸 |

### 4. 计划与质量

| 文件 | 职责 |
|---|---|
| `plan_check.py` | 五道确定性计划闸 |
| `review_loop.py` | 生产⇄检查⇄返工环 |
| `merged_verify.py` | 合并后复验 |
| `microfix.py` / `promotion.py` | 微修闸、叶子提升 |
| `final_review.py` / `assembly.py` | 终审与汇总 |
| `decompose.py` / `discovery.py` | 目标拆解与探索 |
| `features.py` / `lessons.py` / `proposal_lineage.py` | 功能账本、经验、提案血统 |

### 5. 入口与控制

| 文件 | 职责 |
|---|---|
| `intake.py` | 统一入口、打标签、复杂度闸；提交即落任务书 |
| `task_brief.py` | 任务书生命周期（`brief.json` / `BRIEF.md`）：确定性构建、幂等落盘、读取 |
| `engine_router.py` | Quad / legacy 路由 |
| `roles.py` | 可派角色注册表 |
| `slots.py` / `budget.py` | 槽位、预算账本 |
| `blackboard.py` / `workspace.py` | 黑板/WAL、项目级工作区/写锁/提交 |
| `cancel_queue.py` | 取消子树持久队列 |
| `quad_intervention.py` / `intervention.py` | 人工介入 |
| `autonomy.py` / `strategy.py` / `turnaround.py` | 自主、策略、交接 |

## 放置规则

- 新功能先判断属于哪个域；不要在 `flow/` 根新增无域名的杂项。
- `quad_*` 只给递归 Unit 引擎；`unit_*` 只给容器/单元执行；`*_gate` 只做闸门。
- 与流程无关的纯工具放 `ports/` 或 `store/`；不要放 `flow/`。
- 任何新阶段都要有：contracts 字段 → 状态转移 → 负向测试 → 事件账。
- 旧链文件只修兼容问题，不扩散新功能。

完整依赖图与"新代码放哪"见 [docs/ARCHITECTURE-MAP.md](../../../docs/ARCHITECTURE-MAP.md)。
