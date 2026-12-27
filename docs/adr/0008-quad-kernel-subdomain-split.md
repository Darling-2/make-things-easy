# ADR-0008：Quad 内核按子域拆分（阶段 1 已落两刀；阶段改为注册式 handler 未做）

- 状态：**Proposed（全量目标态未落地）**；**子域拆分已启动（2026-12-27）**：
  第 1 刀 `flow/quad_verify_view.py`（commit `9f5d7d7`）、
  第 2 刀 `flow/quad_human_text.py`（commit `6dc59d1`）
- 日期：2026-12-27
- 相关：`flow/quad_runner.py`（5747→5537 行）、`flow/quad_verify_view.py`、
  `flow/quad_human_text.py`、`tests/unit/test_write_set_paths.py`、
  `tests/unit/test_quad_intervention.py`、
  [系统架构评审与目标架构设计.md](../../analysis/系统架构评审与目标架构设计.md) §6 F1

## 上下文

`flow/quad_runner.py` 单文件 5747 行、耦合 C1/C2/E1/C3/C4/F1、调度、撤销、父子整合、
人审注入、holdout 等；`flow/quad_*.py` 整体在冻结区。一次性重写会撞上冻结区与
数百条单测的回归面（含大量 `QR._*` 名字的 patch/引用）。

## 决策

**目标态**（Proposed）：按子域拆成 `flow/quad_verify_view` / `quad_human_text` /
`quad_execution` / `quad_review` / `quad_prompting`（对应评审的
`flow/quad/{loop,stages,execution,prompting}`），`step()` 只做「结算旁路 → 取 ready →
派 handler」；旧 import 路径 re-export 一个版本周期。每次拆分**逐字搬出、行为等价**，
搬完用脚本比对函数正文 `verbatim equal`。

**本版已落地的阶段 1（两刀，均为冻结区，单独 commit 标「需人审」）**：

1. `flow/quad_verify_view.py`：`_cap` / `_stage_view` / `_verify_output` /
   `_task_diff_text` / `_phase2_verify`——把 task 执行结果压成给检查者/汇总者的材料
   （纯函数；`_task_diff_text` 跑一次 `git show`）。
2. `flow/quad_human_text.py`：`_HUMAN_SCOPE_SURFACES` / `_HUMAN_BLOCKS_MAX` /
   `_HUMAN_BLOCK_CHARS` / `_HUMAN_TEXT_CHARS` / `_human_key_scope` /
   `_human_scopes_for_surface` / `_human_text` / `_governance_text`——人工意见/治理约束
   的可见面与截断拼装（依赖 `quad_verify_view._cap`）。

两刀后 `quad_runner.py` 在文件头 re-export 全部名字，`QR._*` 引用面与 patch 面不变。

## 备选（未采用）

- **维持单文件**：拒绝——F1，拆分收益（可读性、独立测试、子域变更互不干扰）。
- **一次性重写**：拒绝——冻结区 + 大量单测回归面。

## 后果

- 正面：每次拆分都可 verbatim 比对 + `re-export` 兜住引用面；`lint` / `arch-map --check` /
  `test-architecture` / `run-local` 全绿作为等价证据。
- 负面：拆分期必须保持行为等价（不能顺带改逻辑）；`step()` 阶段 handler 注册化尚未做，
  仍需后续批次与人审；`_task_diff_text` 等测试引用路径仍经 `QR` 走 re-export，
  真正切到新模块直接 import 的迁移属于阶段 2。