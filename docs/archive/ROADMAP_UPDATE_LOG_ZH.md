# 路线图历史更新记录（6.54.0–6.71.0）

> 归档说明（2026-12-29 文档收敛）：本文件由原 `docs/ROADMAP_ZH.md` 顶部的历史更新记录迁出，仅供追溯；**当前路线以 [ROADMAP_ZH.md](../ROADMAP_ZH.md) 为准**，完整版本历史见 [CHANGELOG.md](../../CHANGELOG.md)。

---

> 更新（6.71.0，2026-12-18）：规划调查回路、调度价值+老化、预算降级动作。
>
> 更新（6.70.0，2026-12-18）：CI 修复（守卫收窄、bench 分层与跨平台）。
>
> 更新（6.69.0，2026-12-18）：outbox/终态守卫、legacy drain 观测、入口清单与模型 provenance。下一步真实 pilot 校准与 planner 只读会话。
>
> 更新（6.68.0，2026-12-18）：attempt 策略阶梯、capture/dashboard 安全、bench command adapter 与 pilot manifest。下一步用真实 adapter 跑 pilot 校准，再决定 planner 只读会话与 legacy drain。
>
> 更新（6.67.0，2026-12-18）：子树预算配额与软降级、规划证据包、合并后复验与共享回退回滚落地。下一步：真实同预算 pilot 校准、只读 planner 会话、attempt 策略阶梯。
>
> 更新（6.66.0，2026-12-18）：全仓硬化与测量面——沙箱/冻结/Gateway 边界闭合、typed port v2、attempt ledger、checker confidence 记录、Quad/single 同预算基准骨架、CI hermetic 化。下一步仍是真实 adapter 跑 12–20 个 pilot 任务校准拆分/调度，legacy drain 与入口/模型供给拆分按阶段迁移，不再先加闸门。
>
> 更新（6.65.0，2026-12-18）：Unit 树自适应化——默认 solo/收益拆分、
> 执行期动态委派、探索后 replan、typed spec/handoff、失败局部化与
> 验绿才合入已落地；下一步不是新增闸门，而是带工具 planner、typed
> ports 真校验、legacy 退役与同预算单 agent 对照基准。
>
> 更新（6.64.0，2026-12-17）：模糊目标 → 标准化交付——确定性任务书
> （`contracts/brief.py` / `flow/task_brief.py`）贯穿 C1/C4/执行/C3/F1；
> 确定性交付标准评分卡（`flow/delivery_standard.py`）在 F1 前拦截缺件/缺节/
> 哈希不符/无验收信号并直接打回（不烧模型终审）；交付包新增 `RESULT.md`
> 结果卡、`BRIEF.md`、`scorecard.json`；新增 `agent-stack brief/result` 入口。
>
> 更新（6.61.0，2026-12-11）：Unit 内外生命周期优化——C1 规划附工作区清单、
> 验收超时可声明、聚合 manifest 去重 + task_runs 审计、退役依赖/子节点
> fail-closed、F1 排除退役单元、深树遍历改显式栈。
>
> 更新（6.58.0，2026-12-11）：C1/C4 拆分契约加固——输入归一化与上限、
> 每个 task 的 write_set/deliverable 必须落盘、C4 依赖引用/重名/环/字段长度
> 预检、损坏计划与决策自动重建、已创建子树恢复等待、执行后禁止再拆。
>
> 更新（6.57.0，2026-12-11）：C1/C4 拆分契约落地（`flow/quad_decomposition.py`）：
> C1 未知项必须映射到 explorer task、executor 必须有 purpose/deliverable、
> 并行/串行必须给理由；C4 细分必须给 children（kind/deliverable/acceptance）
> 与 aspects 项目解剖覆盖矩阵，构建类树必须交代环境/工具/参考项目与验收责任。
>
> 更新（6.56.0，2026-12-11）：项目级单工作区、C2/E1 分关、C4/F1、动态 Unit
> 预算/深度已落地；下文“阶段 1/2/3”保留原始路线口径，阶段 4/5/6 与跨 Unit
> 定向返工仍是主要后续工作。
>
> 更新（6.54.0，2026-12-11）：阶段 1 的外部回传、阶段 2 的跨父级依赖
> 与阶段 3 的子交付摘要化已落地基础件（delivery-outbox + 全局等待 DAG +
> `child_deliverables.json` 硬预算）。下文保留原始路线口径；阶段 4/5/6
> 任意 gate/多目标/直接指定容器目标的自由跨 Unit 定向返工仍是后续工作；6.61 已补 F1→单个已完成叶子的安全自动重开（祖先/下游容器随闭包重新整合）。
