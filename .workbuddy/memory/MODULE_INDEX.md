# agent-stack 模块明细索引

> 主文档：`PROJECT_ARCHITECTURE.md`（第 3 章给出分层与模块总览）。本文件补文件级接口清单，按域组织。

## contracts（零依赖数据形状）

| 文件 | 职责 | 关键符号 |
| --- | --- | --- |
| `contracts/unit.py` | Quad Unit 九态/调度态/控制态/合法转移 | `QuadPhase`、`ScheduleState`、`ControlState`、`ALLOWED_TRANSITIONS`、`QuadUnit` |
| `contracts/topic.py` | Topic 形状与状态 | `Topic`、状态常量 |
| `contracts/brief.py` | 模糊目标→交付合同（纯函数） | `validate_brief`、`brief_summary` |
| `contracts/unit_spec.py` | typed Unit spec 归一化（deliverable/acceptance/interface/budget/risk/ports） | 归一化函数 |
| `contracts/port.py` | 端口契约（JSON schema 子集/符号/参数/文件/CLI/HTTP 声明） | 端口校验 |
| `contracts/ag_contract.py` | agent 契约 | 合约校验 |
| `contracts/serde.py` | 记录 stamping/版本化序列化 | `stamp_record`、`UNIT_RECORD` |
| `contracts/{task,review,handoff,delivery,escalation,intervention,proposal,workstream,records,enums,base}.py` | 其余数据形状 | dataclass/枚举 |

## ports（唯一 IO 收口）

| 文件 | 职责 | 关键符号 |
| --- | --- | --- |
| `ports/state.py` | 状态读写（原子写/容错读/锁内读改写） | `StatePort`、`JsonState`、`fsync_dir`、`set_default` |
| `ports/exec.py` | 子进程执行（超时/捕获/默认端口） | `ExecPort`、`SubprocessExec` |
| `ports/event.py` | 事件落盘 | `EventPort`、`FileEvent` |
| `ports/clock.py` | 时钟（系统/测试 Fake） | `ClockPort`、`SystemClock`、`FakeClock` |
| `ports/filelock.py` | 跨平台文件锁 | `lock/unlock` |
| `ports/process.py` | 进程判活/终止 | 跨平台原语 |
| `ports/session.py` | 会话 IO 抽象 | 会话端口 |
| `ports/obslog.py` | 结构化日志/敏感键脱敏 | 日志写入、`is_sensitive_key` |
| `ports/audit.py` | 审计记录 | 审计端口 |
| `ports/gitcmd.py` | git 命令封装 | `run/…` |

## runtime（沙箱/容量/路径/执行/判活）

| 文件 | 职责 | 关键符号 |
| --- | --- | --- |
| `runtime/sandbox.py` | bwrap 沙箱（只读根/仅工作区写/默认无网/密钥遮罩） | 沙箱执行入口 |
| `runtime/capacity.py` | 统一并发准入/租约/优先级等待/API 压力 | `system_slots`、`session_budget`、`acquire_session_slot`、`renew_session_slot`、`SessionSlot` |
| `runtime/admission.py` | 会话峰值实测（VmHWM EMA） | `observe`、`ema_for`、`typical_mb`、`peak_of` |
| `runtime/paths.py` | 仓库/家目录/主题/配置目录唯一推导 | `stack_root`、`home`、`topics_dir`、`config_dir` |
| `runtime/ast_executor.py` / `ast_fallback.py` | AST 安全求值/回退 | 执行器 |
| `runtime/liveness.py` | 会话/进程判活 | 判活函数 |
| `runtime/platform_resources.py` | 跨平台内存/CPU 读数 | 读数函数 |
| `runtime/priv.py` / `shutdown.py` | 特权辅助/优雅停止 | — |

## gateways（模型供给/外部接入/消息/MCP）

| 文件 | 职责 | 关键符号 |
| --- | --- | --- |
| `gateways/model/policy.py` | 按 kind 排行、家族排除、策略 | 选模函数 |
| `gateways/model/rateplan.py` | 额度/限速/冷却 | 额度账本 |
| `gateways/model/supply.py` | 免费池探活、供给自优化 | — |
| `gateways/model/usage.py` | 调用账本/计量 | — |
| `gateways/model/providers.py` | provider 注册表 | — |
| `gateways/external/intake.py` | 外部提交/幂等/`request_id`/`reply_to` | 提交入口 |
| `gateways/external/api.py` | 状态/Topic/Quad 树/回执/提交 | 9 个外部工具 |
| `gateways/external/triggers.py` / `a2a_client.py` | 触发器/A2A 委派 | — |
| `gateways/message/queue.py` | agent 间消息队列 | 入队/出队 |
| `gateways/mcp.py` | MCP 客户端/工具 | — |

## agents（角色适配 + 执行壳 + 驱动）

| 文件 | 职责 | 关键符号 |
| --- | --- | --- |
| `agents/session.py` | 会话入口：经壳执行/模型/超时/故障转移/转录 | `run` 等 |
| `agents/shell.py` | 统一执行壳：`cli`/`driver` 决策 | `resolve`、`load_agents_config`、`ShellDecision` |
| `agents/registry.py` | 驱动注册与按 Unit 路由/降级 | `build_registry`、`route` |
| `agents/drivers/{__init__,cli,http,mailbox,api_agent,transport,orca}.py` | 壳内后端 | `Driver.run(RunRequest)->RunResult` |
| `agents/{explorer,planner,executor,assembler,checker,manager,handoff,context,guardrails,guardrail_adjudication,manifests,tool_approval,base}.py` | 角色与工具适配 | 各角色入口 |

## flow（编排核心）

| 文件 | 职责 |
| --- | --- |
| `flow/quad_runner.py` | 单步循环、C1/C2/E1/C3/C4/F1、子节点、父级整合、根收口 |
| `flow/quad_context.py` | QuadContext 注入面 + 预算硬闸 |
| `flow/quad_schedule.py` | 就绪/阻塞调度刷新、就绪优先级 |
| `flow/quad_decomposition.py` | 拆分契约 v2（C1 task / C4 children+aspects） |
| `flow/quad_delegation.py` | 委派经济学、`DELEGATION_JSON` 协议、子契约校验 |
| `flow/quad_contracts.py` | 契约 CR 协商/导出发布 |
| `flow/quad_governance.py` | 树外 Topic Manager 干预队列 |
| `flow/quad_escalation.py` / `escalation.py` | 升级、重开、缺陷路由 |
| `flow/quad_intervention.py` / `intervention.py` / `human_actions.py` | 人工暂停/打回/急停/待办 |
| `flow/quad_rework.py` | 逐层打回/定向返工 |
| `flow/quad_artifacts.py` | 工件登记、FTS 检索、审计逃生舱 |
| `flow/quad_handoff.py` / `contracts/handoff.py` | typed handoff 解析 |
| `flow/context_budget.py` | 三层递进上下文预算（动态窗口比例） |
| `flow/planner_evidence.py` / `planner_investigation.py` | 规划证据包/只读调查循环 |
| `flow/budget_envelope.py` / `budget.py` | 子树预算配额/预算账本 |
| `flow/unit_tasks.py` / `unit_aggregation.py` / `unit_acceptance.py` | Unit 内 task DAG/聚合/验收 |
| `flow/workspace.py` | 项目级工作区/写锁/提交/隔离分支验绿合并/冻结区 |
| `flow/deliverables.py` / `delivery_standard.py` / `delivery_dispatch.py` / `delivery_gate.py` | 交付收集/评分卡/回执投递/交付闸 |
| `flow/intake.py` / `task_brief.py` / `tier.py` / `engine_router.py` / `runner.py` | 入口/任务书/分级/路由/推进器 |
| `flow/autonomy.py` / `autonomy_roles.py` / `evolution.py` | 自主探索者/管理者与自进化 |
| `flow/attempt_ledger.py` / `attempt_strategy.py` / `calibration.py` / `progress_ledger.py` | 尝试账本/策略阶梯/校准/进展 |
| `flow/quad_bench.py` / `capability_report.py` / `checker_panel*.py` | 同预算基准/能力报告/检查者面板 |
| `flow/blackboard.py` / `cancel_queue.py` / `slots.py` | 黑板 WAL/取消队列/槽位 |
| `flow/final_review.py` / `final_verify.py` / `merged_verify.py` / `review_loop.py` / `plan_check.py` / `plan_scoring.py` / `decision_gate.py` | 终审/复验/复核/计划闸 |
| `flow/roles.py` | 可派角色注册表（`_RUNNABLE`） |
| `flow/{workstream,legacy 兼容}.py` | 旧链兼容（不接新任务） |

## store（持久化）

| 文件 | 职责 | 关键符号 |
| --- | --- | --- |
| `store/quad.py` | Unit 持久化/CAS/子节点/依赖校验/调度就绪 | `QuadStore`、`transition`、`_cas_many`、`create_children` |
| `store/topic.py` | Topic 元数据/事件/相位/租约 | `TopicStore` |
| `store/delivery_outbox.py` | 回执行/幂等/租约/退避/确认 | `enqueue`、`claim`、`release_claim`、`ack` |
| `store/transcripts.py` | 与运行时无关的转录/产物捕获/脱敏 | `redact`、捕获函数 |
| `store/jsonio.py` | 原子 JSON/文本读写 | `atomic_json`、`atomic_text`、`read_json` |
| `store/handoff.py` / `external_requests.py` / `outbox.py` / `session_items.py` | 交接/外部请求/出站/会话条目 | — |

## ops（判定/审计/治理）

| 文件 | 职责 | 关键符号 |
| --- | --- | --- |
| `ops/checker.py` | 检查者调用/家族判定/独立审查 | `model_family`、评审入口 |
| `ops/engine.py` | 唯一 driver 租约/引擎判定 | 租约函数 |
| `ops/hygiene.py` | 工作区卫生（重复/死代码/硬编码/文档健康） | `scan_workspace` |
| `ops/docscheck.py` | 文档↔CLI/路径/过期扫描 | `docs_mismatches`、`stale_doc_paths`、`stale_source_docs`、`orphan_docs` |
| `ops/privacy.py` | 发布前密钥/个人信息扫描 | 扫描函数 |
| `ops/{dispatch,ledger_rotate,loopd,manager,reviewlog,verdicts}.py` | 派发/账本轮转/常驻壳/管理/评审账/结论 | — |

## apps（控制台/引导/诊断）

| 文件 | 职责 |
| --- | --- |
| `apps/console.py` | 控制台只读数据层（含 `_call_series` 每桶 tokens） |
| `apps/swarm_doctor.py` / `swarm_views.py` | 诊断与视图（巨型文件，结构债已登记） |
| `apps/bootstrap.py` / `discovery.py` / `onboarding.py` | 引导/资源定位/首启体检（`setup`/`doctor --quick`） |
| `apps/config_cli.py` | 配置 `show/explain/profile/validate --strict` |
| `apps/diagnostics.py` / `cockpit.py` / `activity.py` / `acceptance.py` / `user_error.py` | 诊断/驾驶舱/活动/验收/用户错误 |
| `apps/otel_pipeline.py` / `otel_export.py` / `otel_metrics.py` | OTel 可选管线（缺失降级） |
| `apps/amendment.py` / `decision.py` | 修订/决策辅助 |

## 入口与脚本分组（scripts/）

- 任务：`flow.py`、`intake.py`、`topic.py`、`handoff.py`、`collect_deliverables.py`
- 运维：`life.py`、`manager.py`、`supervisor.py`、`agent-bridge.py`、`scheduler.py`、`recover.py`、`backup.py`、`queue-gc.py`、`tidy.py`
- 服务/接口：`agent-gateway.py`、`agent-dashboard.py`、`agent-inbox.py`、`tell.py`、`messaging-platform.py`
- 模型供给：`model-allocator.py`、`model-rateplan.py`、`model-stats.py`、`model-learn.py`、`providers-status.py`、`refresh-models.py`
- 质量/评测：`eval_paper.py`、`quad-bench.py`、`quad-archive.py`、`guardrail-*.py`、`capability-report.py`、`decomposition-review.py`
- 闸门/卫生：`lint.py`、`arch-map.py`、`docscheck.py`、`hygiene.py`、`privacy-scan.py`、`entrypoint-check.py`、`security-audit.py`、`swarm-doctor.py`
- 其他按需手动工具见 `scripts/README.md` §4.2。
