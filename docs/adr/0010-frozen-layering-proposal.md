# ADR-0010：冻结区分层（A 层自保支点 / B 层内核结构）——方案，待拍板

- 状态：**Proposed（未落地，需用户拍板；本轮不改 `config/frozen.json`）**
- 日期：2026-12-27
- 相关：`config/frozen.json`、`tests/test-architecture.py` A5、
  `flow/autonomy.py`、`ops/engine.py`
- 来源：[系统架构评审与目标架构设计.md](../../analysis/系统架构评审与目标架构设计.md) F11 / ADR-0010

## 背景

`config/frozen.json` 当前 46 项，覆盖 `contracts/**`、`store/**`、`ports/**`、
`runtime/**`、`gateways/model/**`、`flow/quad_*.py`、`agents/session.py`、
`agents/drivers/**`、`apps/console.py`、`scripts/{agent-dashboard,agent-gateway,
life,manager,topic,recover}.py`、`bin/agent-stack`、`tests/{test-core,invariants-*}.py`
等。冻结的本意是"判断 / 恢复 / 沙箱"这些自保支点不得被自主循环改动；
但 `contracts/**`、`store/**`、`flow/quad_*.py` 属于**内核结构**，
与"自保支点"不是同一类。结果是架构评审里 B1–B6、B8 全部卡在人审队列，
改进吞吐上限 = 人的评审带宽。

## 建议的分层

| 层 | 含义 | 改动通道 | 建议范围 |
|---|---|---|---|
| **A 层（自保支点）** | 改了就可能让自主循环绕过判断/恢复/沙箱 | 永不自动落地；必须人审 + 单独 commit | `config/frozen.json` 自身、`tests/invariants-*.py`、`tests/test-core.py`、`bin/agent-stack`、`runtime/**`（沙箱/特权/容量）、`scripts/recover.py`、`agents/checker.py`、`ops/checker.py`、`ops/privacy.py`、`roles/checker.md`、`gateways/model/policy.py` 的计费/冷却语义 |
| **B 层（内核结构）** | 不改变"谁来判断/谁来恢复/沙箱边界"，只是结构/契约/存储布局 | 需**人审的批量通道**：自主循环只能提"提案 + 过闸证据"，由人（或人预授权的一类变更：附带全量 `run-local` + 分层闸 + 全枚举单测）批量放行 | `contracts/**`、`store/**`、`ports/**`、`flow/quad_*.py`、`flow/plan_check.py`、`flow/workspace.py`、`agents/session.py`、`agents/drivers/**`、`apps/console.py`、`scripts/{agent-dashboard,agent-gateway,topic,life,manager}.py` |
| 其余 | 未冻结 | 正常提案→检查者→Quad | — |

## 落地方式（如果拍板"接受"）

1. `config/frozen.json` 改成 `{"frozen": [...A 层...], "frozen_structural": [...B 层...]}`，
   旧字段保持可读（缺 `frozen_structural` 视为空）。
2. `tests/test-architecture.py` A5 扩为 A5a（A 层路径都在 `frozen`）+
   A5b（B 层路径都在 `frozen_structural`，且不与 A 层重叠）；负向测试：
   故意把 B 层条目挪进 A 层外必须红。
3. 自主循环（`flow/autonomy.py` 落地路径）对 B 层提案的放行条件必须同时满足：
   提案带 `run-local` 全绿日志 + `scripts/arch-map.py --check` +
   `tests/test-architecture.py` + 冻结文件清单只命中 B 层。
4. 本轮试过的证据：本次优化对 `plan_check.py`、`quad_runner.py`、
   `contracts/unit.py`、`runtime/liveness.py`、`scripts/recover.py` 等冻结
   文件的改动**全部单独 commit 并在 message 标注「需人审」**，没有走任何
   自动放行通道。

## 风险

- 分层本身削弱了"任何提权路径都被冻结"的简洁性；B 层放行若判据不严，
  等于给自主循环开了改内核的口子。因此方案要求 B 层放行仍必须人审
  （至少是"人预授权的白名单变更类型"），**不**建议全自动。
- 待拍板点：是否接受 B 层"预授权批量通道"；若不接受，维持现状
  （全部人审逐条），本 ADR 标 Superseded。