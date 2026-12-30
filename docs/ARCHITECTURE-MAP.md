# 架构地图（Architecture Map）

> 核对基线：agent-stack v6.87.0（2026-12-30 复核）；模块登记与当前 `src/agent_stack/` 文件由 `scripts/arch-map.py --check` 与 `tests/test-architecture.py` 校验。本轮新增 `contracts/values.py`、`ops/model_provenance.py`、`apps/config_table_checks.py`，均落在既有层内，未新增顶层模块或反向依赖。

> 这是**企业级结构说明**：哪个域负责什么、依赖往哪走、新代码放哪里。
> 运行细节看 [ARCHITECTURE_ZH.md](ARCHITECTURE_ZH.md)；操作看
> [系统运行手册](系统运行手册-当前实现与验收状态.md)。

## 1. 六个限界上下文

| 上下文 | 职责 | 代码位置 |
|---|---|---|
| 控制面（Control） | 入口、路由、调度、状态机、C1/C2/E1/C3/C4/F1、交付收口 | `src/agent_stack/flow/`、`src/agent_stack/store/` |
| 执行面（Execution） | 角色会话、项目级工作区、沙箱、提交闸 | `agents/`、`runtime/`、`flow/workspace.py` |
| 模型供给（Supply） | provider、选模、额度、冷却、计量 | `gateways/model/` |
| 外部接入（External） | 外部提交、拓扑投影、回执 | `gateways/external/`、`plugins/agent_stack/` |
| 观测面（Observability） | 控制台、事件、指标、审计、维护 | `apps/`、`ops/`、`dashboard/`、`scripts/` |
| 内容资源（Resources） | 角色提示、技能、hooks、服务模板、配置样例 | `roles/`、`skills/`、`hooks/`、`systemd/`、`config/` |

## 2. 依赖方向（硬规则）

```
contracts → ports → runtime → gateways → agents → flow → apps
                         ↘ store（横切：只被上层调用）
                         ↘ ops（横切：只读/治理，不反向依赖 flow 业务）
```

- 只能向下依赖；向上依赖由 `scripts/arch-map.py --check` 和
  `tests/test-architecture.py` 的 AST 检查拒绝。
- `contracts` 零依赖；`ports` 是唯一 IO 副作用收口；`flow` 不直接读环境/网络。
- `store` 只做持久化，不含业务判断；`ops` 只做判定/审计/治理。
- 新模块必须带一层归属；禁止在 `flow/` 根继续堆无域名的工具文件。

## 3. 模块登记（按域）

### 控制面 · 入口与调度

| 模块 | 职责 |
|---|---|
| `flow/intake.py` | 人类/外部/自主统一入口，打标签、优先级、复杂度闸；提交即落任务书 |
| `flow/tier.py` | 任务分级 T0/T1/T2 确定性判定（原经典 pipeline 判据，自治落地分级用） |
| `flow/task_brief.py` | 任务书生命周期：确定性构建/幂等落盘/读取（`brief.json` + `BRIEF.md`） |
| `flow/engine_router.py` | 按 `engine_version` 路由到 Quad；legacy topic 明确拒绝（已退役） |
| `flow/runner.py` | 推进器入口：恢复暂停、消费人工介入、按容量并行路由容器 Topic |
| `flow/quad_runner.py` | Quad 单步循环、C1/C2/E1/C3/C4/F1、子节点、父级整合 |
| `flow/quad_context.py` | QuadContext 注入面 + 预算硬闸（预留/结算/暂停）+ Unit 总数推导 |
| `flow/quad_schedule.py` | Topic 投影、就绪/阻塞调度刷新、前序遍历与就绪优先级 |
| `flow/promotion.py` | ADaPT 提升：失败叶子提升为新子 Unit 再拆（默认开、每父级有界） |
| `flow/quad_decomposition.py` | 拆分契约 v2：C1 task purpose/deliverable/并行理由；C4 children/aspects 覆盖矩阵 |
| `flow/quad_delegation.py` | 自适应委派经济学、动态委派协议与子契约校验（默认 solo） |
| `flow/quad_handoff.py`、`flow/attempt_ledger.py`、`flow/attempt_strategy.py` | typed handoff 解析；attempt 账本与策略阶梯 |
| `flow/feedback_render.py` | checker→生产者反馈统一渲染：defect_id 分配、必修/vague 分流、task 归属、REBUTTAL_JSON 解析校验（待 checker 复核不放行） |
| `flow/quad_verify_view.py` | F1 从 quad_runner 拆出的验收视图子域：`_cap`/`_stage_view`/`_verify_output`/`_task_diff_text`/`_phase2_verify`（原样搬出、runner 头部 re-export，`QR._*` 引用面不变） |
| `flow/quad_human_text.py` | F1 拆分第 2 刀：人工指令/治理硬约束的可见面与拼装（`_HUMAN_*`、`_human_key_scope`/`_human_scopes_for_surface`/`_human_text`/`_governance_text`；原样搬出、runner 头部 re-export） |
| `flow/quad_rebuttal.py` | 拆分第 4 刀：子 Unit 约束保留键防伪造 + REBUTTAL 持久化/材料注入/checker 裁决消费（原样搬出、runner 头部 re-export） |
| `flow/quad_checker_material.py` | 拆分第 5 刀：checker 合同材料拼装（`_compact_unit_spec`/`_checker_unit_goal`/`_context_text`/`_checker_contract_text`；原样搬出、runner 头部 re-export） |
| `flow/budget_envelope.py`、`flow/planner_evidence.py`、`flow/planner_investigation.py` | 子树预算配额/软降级；规划器确定性证据包与只读调查循环 |
| `flow/quad_contracts.py`、`flow/quad_governance.py` | 跨分支契约协商/导出；树外 Topic Manager 干预队列 |
| `flow/recovery_policy.py`、`flow/progress_ledger.py`、`flow/context_allocation.py` | 恢复策略、进展账本、上下文分配 |
| `flow/checker_panel.py`、`flow/holdout_quality.py` | 检查者面板（opt-in）、留出验收质量 |
| `flow/decision_gate.py` / `decision_gate_approval.py` / `decision_gate_store.py` / `decision_gate_orca.py` | 决策 gate 状态机、超时/裁决/工具审批；审批原语拆在 approval helper，账本段 IO 拆在 store，Orca 接入/回推拆在 orca，主文件再导出保面 |
| `flow/plan_check.py` / `plan_check_verify.py` | 计划验收命令/占位符/shell 片段质量检查；正则与 shell 解析 helper 拆在 verify 模块 |
| `contracts/unit_spec.py、contracts/port.py` | typed Unit spec 归一化（deliverable/acceptance/interface/budget/risk/ports） |
| `flow/unit_tasks.py` | Unit 内 task DAG、wave、write-set 冲突分组 |
| `flow/orca_bridge.py` | Orca 编排桥：Topic↔Run/Unit↔Task/attempt↔Dispatch 幂等映射、`prepare_dispatch`（只建 Run+Task）/`create_dispatch`/`wait_for_done`、check 收件箱事件归一化与游标、worker_done 只作证据、question/escalation 建 gate、alive/exited/unknown 存活语义与 divergence 对账；`quad_runner._maybe_orca_dispatch` 默认关闭接线 |
| `flow/skill_curator.py` | 技能生命周期：草稿→独立审查（禁自审+指纹绑定）→版本发布/旧版归档→回滚逐字节还原→pinned 保护→策展提案须独立审查；只追加事件账，绝不自动删 |
| `flow/roles.py` | 可派角色注册表（`_RUNNABLE`） |

### 控制面 · 状态与治理

| 模块 | 职责 |
|---|---|
| `store/topic.py` | Topic 元数据、事件、相位、租约 |
| `store/quad.py`（+ `quad_common.py` / `quad_children.py` / `quad_budget.py` / `quad_escalation.py` / `quad_contracts.py`） | Quad Unit 持久化核心（原子写/CAS/相位迁移/重开）与子域 mixin：公共校验与预留租约、子节点创建/append 波次、用量与全局日账、失败升级与决议、事件/契约导出/树视图；`QuadStore` 组合全部 mixin 并保持旧导入路径兼容 |
| `store/event_envelope.py` | F3 统一事件信封：`events.jsonl` 双写 sidecar `events.envelope.jsonl`（schema_version/seq/ts/topic/unit/kind/actor/from/to/refs/outcome/reason_code/payload；失败不连累 legacy）+ 只读投影 `read_events`/`diagnose`（legacy 回退 partial/seq 补号）；唯一内部依赖 ports.filelock |
| `contracts/unit.py` / `contracts/topic.py` | Unit/Topic 数据形状 |
| `contracts/brief.py` | 任务书契约：模糊目标 → 交付物/验收标准/约束/默认假设/rubric/DoD（零依赖纯函数） |
| `flow/blackboard.py` | 根 Topic 黑板、WAL、取消队列 |
| `flow/quad_escalation.py` | 失败升级、重开、缺陷路由 |
| `flow/quad_intervention.py` / `flow/intervention.py` / `flow/human_actions.py` | 人工暂停/打回/急停/待办动作 |
| `flow/human_decision.py` | needs-human 结构化决策形状单一事实源（question/options[{id,label,effect}]/default/deadline；flow 写者与 apps/decision 共用，choice 落 resolved.choice） |
| `flow/quad_rework.py` | 严格逐层打回直接子节点与定向返工 |
| `flow/quad_artifacts.py` | 工件登记、SQLite FTS 检索、带审计的 inspect 逃生舱 |
| `flow/context_budget.py` | 三层递进上下文预算（按模型窗口动态比例，Tier1 常驻 2048 字符） |
| `flow/tree_surgery.py` | 树手术/重挂/回收（受审计） |

### 执行面

| 模块 | 职责 |
|---|---|
| `agents/*.py` | 角色适配，不知道流程 |
| `agents/session.py` | 会话入口：经壳执行、模型、超时、故障转移、转录落账 |
| `agents/session_compress.py` | api 壳自有会话压缩（默认关）：双阈值（50%/85%）、先免费修剪旧工具结果再摘要、摘要预算 clamp、失败不丢消息+冷却阶梯持久化、角色合法/尾部保护 |
| `agents/shell.py` | 统一执行壳：默认 CLI，壳内可换 agent / API |
| `agents/drivers/` | 壳内后端：`cli`（Hermes/argv）· `http` · `mailbox` · `api`（默认 agent，支持 `openai`/`anthropic`/`envelope`，`computer_use: true` 注入桌面工具；示例预设 `minimax-agent`/`doubao-agent`/`minimax-api`/`doubao-api`）· `desktop`（项目自带固定流程桌面 GUI 驱动：macOS AX/CGEvent + 快照 diff；`command` 桥；预设 `minimax-gui`/`doubao-gui`/`trae-gui`）· `orca`（真机 1.4.321 命令面：pretty JSON/runtime.reachable/`--run`/`--agent`或`--terminal`/`ORCA_TERMINAL_HANDLE`）· `transport` |
| `core/execution.py` | CLI 引擎模板、bin 解析、`session_id_regex` |
| `core/sandbox_policy.py` | 沙箱策略：Linux fail-closed，其他平台显式降级 |
| `flow/workspace.py` | 项目级工作区、写锁、提交/合并、write-set 校验 |
| `runtime/sandbox.py` / `sandbox_env.py` | bwrap 沙箱，fail-closed；命令词表拦截 + 不可绕过硬黑名单（`hard_deny_reason`：清盘/fork bomb/写块设备/关机，approval=off 也拒绝）；环境白名单、PATH 清洗与 pydeps bootstrap 在 `sandbox_env.py` |
| `runtime/ast_executor.py` / `ast_executor_code.py` / `ast_executor_support.py` | 受限 AST 执行器；代码解析/超时入口在 `ast_executor_code.py`，授权导入、异常、安全求值原语在 `ast_executor_support.py` |
| `ports/httpguard.py` | 出站 HTTP 守卫：禁重定向（Authorization 不随 302 外发）+ 禁环境代理，模型网关/MCP HTTP/A2A 共用 |
| `ports/masking.py` | 出站脱敏：敏感值（密钥/私钥/token/DSN/JWT/邮箱/卡号）→ 稳定 keyed-hash 占位符（同值同号保 prompt prefix cache），回包/工具参数/流式分片还原；默认关（`AGENT_STACK_OUTBOUND_MASK`） |
| `runtime/capacity.py` / `admission.py` | 并发/内存准入 |
| `runtime/capability_host.py` | 外部能力绑定宿主（Magpie/Orca 等）：三模式解析、探活与缓存、降级原因、不可信任务拒绝；只负责“谁提供能力”，不替业务执行 |
| `flow/unit_aggregation.py` / `unit_acceptance.py` | 单元聚合、验收剧本 |
| `flow/final_verify.py` | 最终验收（合并后复验在 quad_runner 家族内） |

### 交付面

| 模块 | 职责 |
|---|---|
| `flow/deliverables.py` | 交付包收集（`_DeliveryCollector` 分步收集含 Quad `files/units/<uid>/...`）；写入交付清单、RESULT/BRIEF/scorecard |
| `flow/delivery_manifest.py` | 交付目录与 manifest 读取原语（`root`/`delivery_dir`/`load_manifest`），供 deliverables 与 delivery_standard 共用以打破循环依赖 |
| `flow/holdout_digest.py` | holdout 验收命令集确定性 sha256（final_verify 与 task_brief 共用，打破循环依赖） |
| `flow/plan_weights.py` | 多候选计划评分共享权重（plan_scoring 与 calibration 共用，打破循环依赖） |
| `flow/delivery_standard.py` | 确定性交付标准评分卡 + 统一结果卡（`RESULT.md` / `result_card`）；必需项未过直接打回 F1 |
| `flow/delivery_dispatch.py` | 终态收口、回执入箱、投递 |
| `store/delivery_outbox.py` | 回执行、幂等、退避、确认 |
| `store/transcripts.py` | 与运行时无关的对话/产物转录与捕获 |
| `store/jsonio.py` | 原子读写原语（JSON/文本；临时文件 → fsync → replace → 目录刷盘），回执箱/外部信箱/流程状态共用 |
| `store/global_index.py` | 跨 Topic 只读 FTS5 检索旁路：只索引定型产物（RESULT/BRIEF/report/evidence），增量重建、只读查询、库缺失写 unknown |
| `store/user_memory.py` | 有界用户画像/长期记忆（USER.md ≤1375 / MEMORY.md ≤2200 字符）：超限报错不截断不淘汰、缺失 unknown、冻结快照注入默认关 |

### 模型供给

| 模块 | 职责 |
|---|---|
| `gateways/model/providers.py` | provider 注册表 |
| `gateways/model/policy.py` / `policy_scoring/tuning.py` | 按 kind 排行、家族排除、策略（429 计 `rate_fails` 不增 `fails`，真无响应连败升级冷却）；租约、亲和等待与冷却台阶等可调常量/解释函数在 `policy_scoring/tuning.py` |
| `gateways/model/failure.py` | 统一失败证据分类（429/额度/鉴权/下线/无响应/过载/传输/垃圾/UNKNOWN）与 Retry-After 解析，纯函数零依赖 |
| `gateways/model/magpie.py` | Magpie 供给适配：能力绑定解析、base_url/密钥、稳定 `X-Magpie-Session`、`/api/providers` Rest（支持 `admin_url` + `MAGPIE_WEB_KEY` Cookie，真机 0.1.7433 核实）与 `/v1/magpie/route` 真实证据、忙/下线判定 |
| `gateways/model/rateplan.py` | 额度/限速/冷却 |
| `gateways/model/supply.py` | 免费池探活、供给自优化 |
| `gateways/model/usage.py` | 调用账本/计量 |

### 外部接入

| 模块 | 职责 |
|---|---|
| `gateways/external/intake.py` | 外部提交、幂等、`request_id`/`reply_to` |
| `gateways/external/api.py` | 状态、Topic、Quad 树、回执、提交 |
| `gateways/message/queue.py` | agent 间消息队列 |
| `plugins/agent_stack/__init__.py` | 9 个 `stack_*` 工具 |
| `scripts/agent-gateway.py` | 面向任意系统/agent 的 HTTP 接口（:9300） |
| `scripts/agent-inbox.py` | 系统外 agent 的信箱命令行（取任务/写结果） |
| `gateways/external/triggers.py`、`trigger_ledger.py`、`a2a_push.py`、`a2a_client.py`、`a2a_card.py`、`a2a_oauth.py`、`a2a_wire.py`、`a2a_guard.py`、`a2a_server.py` | 多触发源 intake、触发账本、A2A 双向推送/客户端、线形状与方言辅助、服务端 JSON-RPC 协议翻译与 URL/SSRF 守卫 |
| `apps/a2a_endpoint.py` | A2A 服务端回调接线（外部提交/任务视图/取消/ListTasks、Agent Card 接口地址派生） |
| `gateways/mcp.py` | MCP 客户端/工具注入（声明式沙箱字段） |

### 观测面

| 模块 | 职责 |
|---|---|
| `apps/console.py` | 控制台只读数据层（`_needs_human` 等只读账本原语拆分到 `apps/needs_human.py`，由 console/diagnostics 共用） |
| `apps/console_outbox.py` | 控制台外部投递回执箱只读投影：pending/sent/failed/dead 归并桶、原始计数与 unknown 容错、字段裁剪/过滤/分页及 GET 路由；与待人工审批的 `store/outbox.py` 区分 |
| `apps/amendment_ledger.py` | 任务书修订账本只读层，供 amendment 与 cockpit 共用（打破循环依赖） |
| `apps/activity.py` | 活动流水 |
| `ops/engine.py` | 唯一 driver 租约 |
| `ops/checker.py` / `checker_gate_prompts.py` / `reviewlog.py` | 检查者调用、裁决归一与评审账；各闸门系统提示、schema、问题模板在 `checker_gate_prompts.py`（`GATE_SCHEMA` 保留在 `checker.py` 供静态副本检查） |
| `ops/docscheck.py` / `hygiene.py` | 文档/卫生闸 |
| `ops/privacy.py` | 发布前密钥/个人信息扫描（`scripts/privacy-scan.py` 的核心） |
| `ops/loopd.py` / `manager.py` | 常驻壳与管理巡检 |
| `ops/dispatch.py` / `verdicts.py` / `ledger_rotate.py` | 派发、结论校验、账本轮转 |
| `apps/console.py`、`apps/cockpit.py`、`apps/diagnostics.py`（共享原语 `diagnostics_common.py`、检查组 `diagnostics_checks.py`）、`apps/config_cli.py`、`apps/bootstrap.py`、`apps/onboarding.py`、`apps/swarm_doctor.py`、`apps/swarm_views.py` | 控制台数据层、驾驶舱、体检、配置 CLI、引导、Swarm 诊断/视图 |
| `scripts/agent-dashboard.py` / `agent_dashboard_http.py` | 本地控制台 HTTP 服务；CSP/安全响应头与 ETag 条件请求协商在 `agent_dashboard_http.py` |

## 4. 一次任务的拓扑

```
入口（人/外部/自主）
  → flow/intake.py（打标签、优先级、复杂度闸；flow/task_brief.py 落任务书）
  → flow/engine_router.py（quad_step_v1；legacy 明确拒绝）
  → flow/quad_runner.py
       C1 计划（正向允许只规划 explorer；父级反向整合 executor 在子交付后生成）
         → Explorer + C2（只判前期探索，无探索任务跳过）
         → 聚合 + C3 → C4 宏观决策（继续拆 / 转执行 / 收尾）
         ├─ 拆分子 Unit（≥2 个独立子目标、动态 Unit 预算、全局等待 DAG）
         └─ 执行（task DAG、项目级工作区、写集并行、沙箱、E1 独立检查）
  → 父级执行：读取子交付，产出父级自己的集成/交付文件（不是只转发）
  → 根节点 F1 交付前终审（全项目唯一一次；flow/delivery_standard.py 确定性评分卡先过）
  → flow/deliverables.py（收口：RESULT.md / BRIEF.md / scorecard.json / manifest.json）
  → flow/delivery_dispatch.py + store/delivery_outbox.py（外部回执）
```

## 5. 新代码放哪里

| 你要加 | 放哪 | 规则 |
|---|---|---|
| 新角色 | `agents/<role>.py` + `roles/<role>.md` + `flow/roles.py::_RUNNABLE` | 角色不知道流程；流程里不出现 `if role ==` |
| 新执行后端 | `agents/drivers/<name>.py` + `agents/drivers/__init__.py` 注册 + `config/agents.example.json` | 实现 `Driver.run(RunRequest) -> RunResult`；失败如实、停止不伪装 |
| 新壳规则 | `agents/shell.py` | 壳只回答“这一轮谁执行”；未知/空配置 fail-closed，不静默换人 |
| 新阶段/检查 | `flow/` 对应域 + `contracts/` 数据形状 | 先定合约，再写状态机；配负向测试 |
| 新模型策略 | `gateways/model/policy.py` 或 `supply.py` | 只通过 ports 发请求；不绕过额度账本 |
| 新存储 | `store/` + `contracts/` | 原子写、幂等键、失败可见 |
| 新外部工具 | `gateways/external/api.py` + `plugins/agent_stack/` 或 `scripts/agent-gateway.py` | 先只读，写入口必须显式、可审计 |
| 新控制台页 | `apps/console.py` + `dashboard/` | 只读数据层；动作走受限 API |
| 新运维脚本 | `scripts/` 对应类别 + `bin/agent-stack` 或 systemd | 不把一次性脚本塞进运行时 |
| 新测试 | `tests/unit/` 或 `tests/` | 登记到 `ARCHITECTURE_ZH.md §14.1`；不测替身 |

## 6. 命名与放置约定

- `quad_*`：递归 Unit 引擎专属；`unit_*`：容器/单元执行；`*_gate`：闸门；`*_dispatch`：出站投递。
- `legacy`：旧链兼容，不用于新功能（flow/budget/assembly/delivery_gate/escalation/slots/workstream 已于 2026-12-29 物理删除，arch-map 退役闸防复活）；`runner.py` 是推进器入口，
  不是旧状态机（经典十相位机已于 2026-11-19 移出）。
- 一个文件一个职责；模块顶部必须有 docstring，说明"为什么存在"。
- 禁止在 `flow/`、`store/` 根新增无域名的杂项文件；先归域，再落文件。
- 资源目录（`roles/`、`skills/`、`hooks/`、`plugins/`）按 Hermes 约定保留在根；
  它们的路径被运行时读取，不要随意搬动。

## 7. 治理闸

| 闸 | 检查什么 |
|---|---|
| `scripts/arch-map.py --check` | 分层方向、组件与角色覆盖、入口存在 |
| `tests/test-architecture.py` | AST 分层锁、A13 不测替身、A14 单测清单、A15 文档链接 |
| `scripts/lint.py` | 语法、未定义名、吞异常注解 |
| `scripts/docscheck.py` | 文档 ↔ CLI 一致、路径存在、版本单一事实源 |
| `scripts/privacy-scan.py` | 发布前密钥/个人信息/敏感文件名扫描（Git 跟踪文件） |
| `tests/run-local.py` | 离线回归；Linux/Pi 上跑全量 |

## 8. 后续结构演进（未执行）

当前 `flow/` 仍是一个较大的编排层；下一步可按 Quad / Delivery / Legacy / Quality
四个子域拆成 `flow/quad/`、`flow/delivery/`、`flow/legacy/`、`flow/quality/`，
并在旧路径保留一层短期 re-export 兼容。该拆分涉及大量 import 与测试路径，
必须在 Linux 全量回归可跑时进行，不能只凭静态检查落地。
