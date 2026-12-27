# ADR-0009：状态三轴收敛为一张合法性矩阵

- 状态：Accepted（矩阵与 `validate_state()` 已落地；`from_dict` 兼容口径不变）
- 日期：2026-12-27
- 相关：`contracts/unit.py`（`validate_state` / `LEGAL_STATES` / `audit_unit_states`）、
  `tests/unit/test_quad_unit.py::StateMatrixTests`
- 来源：[系统架构评审与目标架构设计.md](../../analysis/系统架构评审与目标架构设计.md) F2 / B5

## 背景

`QuadUnit` 的状态有三根轴：`phase`（9 值）、`schedule_state`（4 值）、
`control_state`（6 值）。改动前只有 `phase` 有合法转移表
（`ALLOWED_TRANSITIONS`）；另两轴只做枚举域校验，外加一条跨轴不变量
（终态不得 `ready`，由 `from_dict` 归一成 `done`）。判断散落在 12 个模块：
`phase=EXECUTING` + `control_state=paused` + `schedule_state=ready` 这种组合
在数据层"合法"，只能靠调用方自觉。

## 决策

1. **判断只有一处**：`contracts.unit.validate_state(phase, schedule_state,
   control_state)` 返回违规说明列表（空 = 合法）。规则编号即文档：
   - R1 枚举域；R2 终态 ⇒ `done`；R3 非终态且未退役不得 `done`（幽灵 Unit）；
   - R4 干预态（`requested/pausing/paused`）⇒ `blocked`；
   - R5 `retired` ⇒ `done`；R6 `running` ⇒ 非终态且 `control ∈ {running, replanning}`；
   - R7 `replanning` 不能在终态。
2. **对外仍是三个字段**（兼容旧记录与投影）；`LEGAL_STATES` 由同一规则
   全枚举展开（9×4×6=216 组合里 74 合法），单测逐组合做正负向对照。
3. **旧记录只报告不自动改**：`from_dict` 不因新规则拒收历史数据（旧版暂停
   闭包扫进终态后代的 `paused+done` 仍能读出来）；`audit_unit_states()`
   巡检返回违规清单。本机 `~/topics` 9 条真实 `unit.json` 巡检 0 违规。
4. `QuadUnit.state_violations()` 是实例便捷入口，内部仍只调 `validate_state`。

## 未做 / 后续

- 调度/干预/返工/诊断**尚未**全部改为调用 `validate_state`（本轮只落"唯一
  判断函数 + 矩阵 + 单测 + 巡检"）；把它们逐个收编前不改语义，避免一次大改。
- 规则 R3/R6 之外若发现新的合法组合（真机数据），先改规则表和本 ADR，再改
  调用方；不允许在某模块里私加 `if`。