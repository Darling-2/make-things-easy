# ADR-0005：自适应 Unit 委派（活树而非静态 WBS）

- 状态：Accepted
- 日期：2026-12-18
- 相关：`flow/quad_delegation.py`、`flow/quad_runner.py`、`store/quad.py`、
  `contracts/unit.py`、`contracts/unit_spec.py`、`flow/quad_handoff.py`、
  `flow/unit_tasks.py`、`runtime/capacity.py`
- 审计全文：[UNIT_TREE_REDESIGN_ZH.md](../UNIT_TREE_REDESIGN_ZH.md)

## 背景

原 Quad 树在执行前一次拆完：每个 Unit 终身只能 macro 细分一次，执行期
禁止再拆，已有子节点时不能追加新一波，macro 拆分至少两个子目标。
复杂任务的子结构常在执行中才暴露，此时 agent 没有合法委派通道，
只能硬扛或失败。同时固定流水线税使拆分在经济上不划算，
direct+rubric 还存在无验证直通漏洞。

## 决策

1. **默认 solo**。一个 lead agent 拥有目标、预算、整合与终止权；
   只有并行、上下文隔离或风险隔离收益超过协调成本时才拆。
2. **Unit 是工作契约，不是角色**。子 Unit 必须有独立 deliverable、
   acceptance、interface、independence；拒绝 explorer/planner/executor/
   checker 等角色型拆分与父目标复述。
3. **执行期动态委派**。executor 可用显式 `DELEGATION_JSON` 追加一波
   子 Unit（允许单子节点，每波 ≤6，每 Unit ≤3 波）；父级转
   `WAITING_CHILDREN`，子级完成后原任务恢复并整合。
   `create_children(append=True)` 保留既有子树；默认幂等行为不变。
4. **确定性策略先行**。`quad_delegation.assess/validate_children` 以透明
   信号决定 solo/scout/fanout/pipeline/tree/tournament，并校验重叠目标、
   重叠写集与预算份额。启发式待真实任务校准，不声称最优。
5. **验证按证据定价**。direct 必须有可执行验收；rubric-only 升 standard。
   客观验收失败不调用无权豁免的 checker，直接返工并消耗轮次。
   `NO_CHANGE` 是合法结果，不逼文件 churn。
6. **C4 确定性契约先于语义检查**；assembler 结构化综合成为正式报告，
   确定性清单降为证据附件。
7. **容量准入口径统一**。`session_budget` 与 `system_slots` 走同一
   `hardware_allowance_mb()` 入口，消除低内存下放行与执行互相矛盾。
8. **探索证据改变计划**。`unknowns` 非空或 explorer 输出 `PLAN_CHANGE:`
   时，转执行前 confirm/revise executor；否则不付 replan 固定税。
9. **typed spec/handoff**。`QuadUnit.spec/handoff` 保存工作契约与
   决策/假设/风险/未决问题/证据，父级整合读结构化交接而非计数模板。
10. **失败局部化与验绿才合入**。隔离改动验收失败不进共享主线；子失败
    不熔断健康兄弟，父级以 `replaces_unit_id` 换策略重试并退役旧分支；
    未替代失败仍被 F1 拒绝。动态预算份额合计 ≤0.85。
11. **关键路径优先调度**。就绪队列按下游解锁数、阶段、深度、创建序排序。

## 后果

- 树可以随信息到达而演化，但仍受预算、深度、波次、写集与验收约束；
  委派不能绕过 policy-rejected 任务或父级整合责任。
- 父级恢复整合保留隐含决策上下文；子级隔离探索过程，只回传产物与证据。
- 尚未解决：带工具 planner、typed ports 接口真校验、共享回退路径
  验绿才提交、完整预算下沉/降级、调度价值校准、legacy 退役与真实基准。
  在同预算单 agent 对照数据出现前，不新增闸门/治理模块。
