# 架构与运行拓扑

## 部署拓扑

```mermaid
flowchart LR
  U[用户 / 聊天渠道] --> H[Hermes Gateway]
  H -->|普通对话| M[单助手会话]
  H -->|stack_submit| G[外部任务 Gateway]
  C[CLI] --> I[Intake]
  A[自主 Manager / Explorer] --> I
  G --> I[Intake]
  I --> T[(TopicStore / QuadStore)]
  I --> W[Topic 工作区]
  F[agent-flow.service\n单一执行循环] --> R[Engine Router]
  R --> Q[Quad Runner]
  R --> L[legacy Topic\n明确拒绝已退役]
  Q <--> T
  Q --> X[角色会话适配器]
  X --> MR[模型 Router / Gateway]
  X --> S[Sandbox + 项目级工作区]
  S --> CK[C1/C2/E1/C3/C4/F1 / 提交与交付闸门]
  CK --> Q
  Q --> D[根交付 / Deliverables]
  D --> O[控制台 / CLI / Topic 记录]
  Q --> DO[Delivery Outbox\n幂等回执 / 重试 / 确认]
  DO --> H
  H --> MQ[Agent 消息队列]
  MQ --> B[Bridge path/service]
  B --> H
  SV[Supervisor] -. 监测/恢复 .-> F
  SV -. 监测/恢复 .-> H
  SV -. 监测/恢复 .-> Q
```

## 执行后端与跨平台边界

`agents/session.py` 不再直接等同 "起 Hermes"：它先问 `agents/shell.py`
这一轮由谁执行。默认壳是 `cli`，与历史命令逐字节等价；配置
`config/agents.example.json` 的本机副本后，壳内可以换成 `http`
（任意端点）、`mailbox`（系统外文件信箱），或 `api`（默认 agent 包住
模型 API）。壳的选择结果写进日志与转录，流程层与角色层不感知后端。

每轮结束（含失败）都会写 `store/transcripts`：提示词、输出、模型、用量、
rc、错误与对方声明的产物（复制到 `<topic>/captures/` 并记 sha256）。
因此控制台与 HTTP 接口在 Hermes 会话库读不到时仍有对话可看。

沙箱由 `core/sandbox_policy.py` 统一判定，三平台都用原生后端：Linux
bubblewrap、macOS Seatbelt（`sandbox-exec`）、Windows AppContainer + Job
Object（纯 ctypes）。`auto` 在三平台都要求各自原生沙箱，后端不可用/构造失败
即 `SandboxUnavailable` fail-closed（不返回 off、不静默裸跑）；`required`
任何平台都要求；`off` 才是显式关闭并留痕（日志与转录记 `sandbox=off`）。
`wrap*` 的 note 由 `runtime.sandbox.is_isolated_note()` 统一判断是否已隔离；
降级/未隔离路径必须带明确 note 与 `sandbox.*.degraded` 事件。边界：
macOS overlay 会话无原生 overlay 挂载时显式只读降级并记事件
（`AGENT_STACK_REQUIRE_OVERLAY_DISCARD=1` 改为硬失败）；`priv-exec` 特权层
仅 Linux。完整契约见 [RUNTIME-ADAPTER.md](RUNTIME-ADAPTER.md)。

## 单 Topic 的树式时序

```mermaid
flowchart TD
  U[用户任务] --> I[Intake: 校验 / 配额 / Topic / 根 Unit]
  I --> R0[根 Unit: INIT]
  R0 --> P0[微观计划 + C1]
  P0 --> E0[探索 + C2]
  E0 --> A0[聚合 + C3]
  A0 --> M0[宏观决策 + C4]
  M0 -->|需要继续拆分| C[创建子 Unit / 父级等待]
  C --> C1[子 Unit 递归探索和拆分]
  C1 -->|原子任务 / 预算边界| L[叶 Unit: EXECUTING]
  L --> V[执行 + E1 检查 + 提交]
  V --> UP[结果、证据、产物回传父级]
  UP -->|由下向上逐层| AGG[父级集成、执行、C3/C4]
  AGG -->|仍有父级| UP
  AGG --> ROOT[根级 F1 交付前终审]
  ROOT --> END[Topic 完成/失败 + 最终交付]
```

## 状态推进和同步规则

Quad 单元的状态由 `contracts/unit.py` 唯一真源定义：九态三轴（`QuadPhase` 9 值：INIT / MICRO_PLANNING / EXPLORING / EXECUTING / AGGREGATING / MACRO_PLANNING / WAITING_CHILDREN / COMPLETED / FAILED；`ScheduleState`：ready / blocked / running / done；`ControlState`：running / requested / pausing / paused / replanning / retired；`ALLOWED_TRANSITIONS` 与 74 个 `LEGAL_STATES` 由 `validate_state()` 校验）。主路径从 `INIT` 进入 `MICRO_PLANNING`，按结果走探索或直接执行，聚合后进入 `MACRO_PLANNING` 做拆分/继续执行/收尾决策。C1 出计划并决定 task 数（上限 32，每个 task 是一条独立 explorer/executor 会话）与并行度（`parallel_enabled` 默认 true、`max_parallel` 归一化到 1..8）；同阶段无依赖 task 并行跑，全部收口后每个阶段只调一次 C2/E1 闸门（不按 task 分设多个检查者，只有 F1 可能走 panel 多裁判）。正向期允许只规划 explorer（父级容器的反向整合 executor 在子节点交付后动态生成）；C2 只判**前期探索**，没有探索任务就跳过；E1 只判执行产物；C4 只判“继续拆 / 转执行 / 收尾”，不是终审。单 Unit 内 C2→C3→C4→E1 串行，跨 Unit 的 ready 波可并行推进。叶子进入 `EXECUTING`（`phase_mode=REVERSE`），执行完过 **E1** 再回到 C3/C4。`QuadUnit.execution_mode` 支持 `direct`（单会话探+写+自测，跳过 C2/E1/C3 模型审查，只留客观校验）/`standard`（并行 Worker+汇总；单任务且客观验收通过跳过冗余 C3 组装审查）/`full`（完整闸门并强制跨模型家族盲审）。拆分不再有固定树深：Macro 拆分要求 `children` 是数组且至少 2 个可独立交付的子目标（上限受剩余 Unit 预算、显式深度与经济学 `max_children` 约束），C4 一次 `subdivide` 可经 `create_children` 批量建出多个子 Unit；每 Unit 仅做一次宏观细分（`macro_subdivision_used`），之后只由执行期动态委派追加新波次；执行期动态委派允许 lead executor 剥离 1 个可隔离子问题（每波 ≤6、每 Unit ≤3 波、子契约含 deliverable/acceptance/interface/independence、`budget_share` 合计 ≤0.85），父级转 `WAITING_CHILDREN` 后恢复原任务整合。深度由资源预算和实际分解自然决定，`unit.max_depth=0` 即此模式。默认 solo，拆分必须证明并行/上下文隔离/风险隔离收益超过协调成本；`direct` 必须有可执行验收，rubric-only 升 `standard`。探索计划声明 `unknowns` 或 explorer 输出 `PLAN_CHANGE:` 时，C4 转执行前必须基于证据 confirm/revise executor 计划。`QuadUnit.spec/handoff` 保存 typed 工作契约，其中 `handoff` 字段是给父级整合用的完成摘要 `unit_handoff_v1`（决策/假设/风险/未决问题/证据引用）——它是汇总包，不是会话交接；真正的会话 handoff（同会话压缩次数达到 `flow.handoff_compress_limit` 后用新会话顶替同一会话槽）见下文“会话槽与交接边界”。全项目只有根节点在提交给用户前跑一次 **F1** 独立终审；F1 缺陷定位到子 Unit 时统一走 `quad_rework.reject_child()` 严格逐层打回直接子节点（禁止跨层穿透），连续两次相同 `error_fingerprint` 或打回超次触发软挂起并上报 Topic Manager。C1/C4 的拆分声明另由 `flow/quad_decomposition.py` 做确定性结构闸：C1 的未知项必须落到 explorer task，task 必须有 purpose/deliverable；`write_set`、`serial_reason`/`parallel_reason` 与字段长度上限已降级为软提示 warnings；验收双轨（代码/工程类 `verify_commands`，调研/设计/文档类结构化 `rubric`）；C4 细分必须同时给出 `children`（kind/deliverable/acceptance）与 `aspects` 项目解剖覆盖矩阵（现状/环境/工具/参考项目/实现/验证/交付），无孤儿分支、构建类树必须有验收责任方，依赖引用/重名/自依赖/兄弟环在规划期预检。损坏的 plan/decision 会带原因重建；已创建但未进入等待的子 Unit 重入时直接恢复等待；已进入 EXECUTING 后 Macro 层不再事后改树，但 executor 可走动态委派追加新波次；`create_children(append=True)` 保留既有子树，默认幂等语义仍供崩溃恢复。隔离 task 改动验绿才合入共享主线。结构拒绝先落 feedback 再记轮次，回合耗尽才升级。调度器对退役依赖/子节点直接结构化失败（不再无声等待）；聚合按路径去重并写 `task_runs` 审计摘要；C1 计划可声明 `verify_timeout_s`（60..1200），规划提示词附项目工作区文件清单。取消、人工介入、重试、失败和交付状态属于旁路/终态，具体状态以 `contracts/unit.py` 和 `flow/quad_runner.py` 为准。

子级的 `depends_on` 可引用同一 Topic 已存在的 Unit（跨父级/跨分支），形成全局等待 DAG；未知 ID、祖先依赖、失败/退役 Unit、自依赖与环在 `create_children` 写入前 fail-closed。父等子也是等待边，调度器会把 `children_ids` 与 `depends_on` 合并检查，能抓到「父等子、子等叔、叔等父」这类隐式死锁。调度器只将依赖已成功的节点放入 ready 集合；容量决定每个 wave 的并行数。父级在子级全部终结后恢复；单个子失败先局部隔离、健康兄弟继续，父级收到 `partial_delivery` 缺口清单后换策略重试（新子 Unit 以 `replaces_unit_id` 替代并退役旧失败分支）或显式降级；父 executor 可在输出中写 `PARTIAL_DISPOSITION_JSON:`（或经 `python -m agent_stack.flow.partial_delivery` 人工写入）提交 degraded/pruned/replaced_by 处置，非法或非本父级失败成员整批拒绝并留事件；F1 评分卡检查全树所有活跃未完成后代，仍拒绝未处置的失败成员。就绪队列按下游解锁数、阶段、深度、创建序做关键路径优先排序。树形层级描述拆分关系，DAG 描述兄弟/跨分支先后关系，两者不能互相替代。

## 任务书与交付标准（模糊目标 → 标准化交付）

用户只给一句高级指令时，系统不再让 C1/C4/F1 各自从原文里猜"要交付
什么、怎样算达标"：

- **任务书（`contracts/brief.py` + `flow/task_brief.py`）**：Intake 提交时
  确定性构建并幂等落盘 `<topics>/<topic>/brief.json` 与 `BRIEF.md`：
  任务类型、交付物清单（每项带可检查验收标准）、显式约束、非目标、
  默认假设、不阻塞的待澄清问题（附默认答案）、质量 rubric 与
  Definition of Done；外部 `delivery` 契约的 requirements 合并进交付物。
  任务书不调用模型、不随轮次重写——同一目标得到同一份合同。
- **主线对齐**：C1 微观计划、C4 宏观决策、task 执行提示词、C3 汇总与
  F1 终审都携带同一份任务书；`_canonical_report` 输出标准四节
  （结论 / 交付物 / 验证 / 限制），限制必须诚实写明未产出项。
- **能力感知提示词交付（`flow/prompt_pack.py`）**：会话型 agent
  （executor / explorer / assembler，本机 CLI 带文件工具）只拿短提示词——
  任务目标、写集、读文件清单与输出约定；任务书、契约、继承上下文、
  可见性、打回意见落 `<unit>/prompts/task-<id>/`（汇总任务落
  `phase3_aggregated/ASSEMBLY_TASK.md`），由 agent 自己按需读。planner /
  checker 等无工具单次 JSON 通道仍内联，但先做继承上下文去重、证据紧凑
  JSON（避免 `material[:12000]` 拦腰截断）与 Unit 树紧凑文本。
  `AGENT_STACK_PROMPT_FILES=0/off/1/on` 或角色配置的
  `roles.<role>.prompt_files`（显式布尔，优先于自动探测）可覆盖；
  Linux strict 沙箱经 `session.run(extra_read_only=...)` 只读挂载任务包目录与
  `BRIEF.md`（精确路径，不放开整个 topics 目录），保证 worktree 之外的任务文件
  在沙箱内可读。每次交付落 `unit.task_prompt.delivered` /
  `unit.assembly_prompt.delivered` 事件（mode / prompt_chars / pack_chars）
  便于审计与前后对比。生成式 holdout 提交前另经独立 verify 复核逐条重算
  断言期望，只剔除与任务书明确矛盾的命令并留 `review_status` 计数；本地 CLI
  瞬时失败重试一次，仍不可用则保留原命令不阻断。F1 复验失败可归因错误生成 holdout 时，
  经 `flow/holdout_arbitration.py` 独立裁判按原始 `holdout_index` 只删错误命令（最多 attempts<2）；
  超长命令显式 `command_too_long` 降级不静默截断。任务包重跑会清理过期可选材料
  （`write_text_pack(prune=True)`），避免读到上一轮残留的 FEEDBACK/VISIBILITY。系统自暂停（infra/upstream/budget 等无 Unit pause_id）
  也支持 `flow.py resume` 立即清暂停投影后重试。
- **确定性交付评分卡（`flow/delivery_standard.py`）**：根 F1 调用模型前，
  控制面先检查任务书完整、报告四节齐全、聚合证据可读、产物 sha256 与
  聚合快照逐字节一致、存在运行级验收信号、Unit 树无失败成员。必需项
  未达标时**不调用模型终审**，直接带结构化缺陷打回并按既有 F1 轮次/
  定向返工路径处理；评分卡写入 `delivery_scorecard.json` 并进入 F1
  材料/证据，`degraded` 为结构化布尔并披露 holdout 降级；复验执行异常时
  `final_verify.json` 覆盖为 `env_failure` 记录，不沿用旧成功结论。
  没有真实聚合证据时状态是 `not_evaluated`（判不了 ≠ 正常）。
- **交付包与结果卡**：`flow/deliverables.py` 收口时写入 `RESULT.md`
  （人读结果卡：目标理解/产物/验证/评分卡/限制/下一步）、`BRIEF.md`、
  `scorecard.json`；`manifest.json` 增加 `brief`/`scorecard`/`result`
  字段。用户用 `agent-stack brief <topic>` 看系统如何理解目标，用
  `agent-stack result <topic>` 看交付结果卡；控制台项目交付视图同步
  展示结果卡/任务书/评分卡入口。

## 隔离与交付边界

一个 Topic 有一个**项目级主工作区**（`<topics>/<topic>/workspace`），但每个微计划 task 默认在独立轻量临时 worktree/分支中构建（隔离并发写），合并阶段先跑确定性 `git merge`：无冲突直接过并记录真实变更清单，真冲突交单元内汇总 Agent（assembler）解决；无法建隔离树时才回退共享路径。`write_set` 已降级为**软性防撞分工建议**，不再是硬拦截；并行执行按 `ready_wave` 默认并行与 `runtime/capacity` 实测槽位控制并发度。聚合/证据读取仍用独占快照锁避免读到一半。不同 Topic 有独立工作区和锁目录，文件层互不影响。sandbox 限制执行进程访问宿主环境；Checker、冻结区与提交逻辑在变更进入共享历史之前做审查。对非代码任务，文件工件也应有明确的创建、验证、引用和回收策略。

## 三层递进可见性、契约协作与树外治理

- **Unit 目录三分区**：`private/`（Worker 原始草稿，永不对外）、`forward_out/`（`summary.md` 核心摘要 ≤2KB + `details/` 明细）、`reverse_out/`（`manifest.md` 交付说明 + `artifacts/` 代码与程序产出）、`contracts/`（父节点托管的兄弟接口契约）。
- **三层递进摄入（Tiered Ingestion）**：`flow/context_budget.py` 按当前模型窗口动态比例计算预算（`min(window*0.15, soft_cap)`，已删除固定 2400 字符常量）。Tier 1 常驻注入祖先链摘要/直接子节点摘要与兄弟接口契约（硬预算 `TIER1_MAX_CHARS=2048`）；Tier 2 在 Prompt 中给出链条强相关文件推荐清单（祖先 `forward_out/details/`、直接子节点 `reverse_out/artifacts/` 与自测日志）；Tier 3 保留全树物理只读可寻址，提供全局 FTS5 `search_archive` 与带审计 `inspect_artifact`（CLI `scripts/quad-archive.py`），所有调用写入 `transcripts/*.jsonl` 审计。`forward_out/details/`、`reverse_out/manifest.md`、`contracts/current.json` 落盘后自动增量进入 Topic 级 FTS5 索引。
- **LCA 契约与 Early Publish**：跨分支 `depends_on` 在创建子节点时自动上浮到最近公共祖先（LCA）的 `contracts/current.json` 注册 `lca_dependency` 契约；提供方承诺接口验绿后立即发布 `contracts/exports/<key>/export.json` READY，消费方调度器无需等待整棵提供方子树即可提前解除等待进入构建。ContractCR 支持正向兄弟协商（最多 2 轮），升版前经 `ag_contract.validate_contract_update` 确定性相容性门禁；批准升 v2 后仅精准刷新绑定旧版本的受影响分支，僵局交 Topic Manager 仲裁。
- **树外 Topic Manager 治理闭环**：失败升级、ContractCR 僵局与打回触顶写入 `governance/requests/`；`flow/quad_governance.poll_pending_requests` 在 autonomy / manager_patrol 自动轮询，交 `Manager.propose_governance()` 裁决，再经 `quad_intervention.submit_governance` 落入安全点指令队列，由 `quad_runner.step()` 的 `apply_pending_governance()` 原子消费 `inject_directive` / `prune_and_replan` / `force_split` / `force_merge` / `arbitrate_contract`。注入的治理硬约束在 `_micro_planning`、`_task_prompt`、`_macro_planning` Prompt 中以独立高亮区块呈现；仅无解或预算熔断时停机上报。

## 并发准入

多 Topic、同 Topic 多 Unit、同 Unit 多 task 三层不再各自维护并发目标，全部问
`runtime/capacity.system_slots`，并且以 **agent 会话**为最小占用单位：

- **系统设计上限**：`concurrency.system_budget_mb`（默认 4GB）÷ **实测会话
  峰值**（`admission` 从真实子进程 VmHWM 学到的 EMA，取最重角色）=
  会话槽总数；设备再大也不越过它。`concurrency.session_mb` 默认 0 =
  按实测自动，只有显式 >0 才人工覆盖。还没测到任何会话时只放 1 路取样，
  跑完拿到真实峰值后自动扩，不拿默认 MB 冒充。
- **真实硬件额度**：设备比设计上限宽裕时按设计上限；更紧时只拿
  “MemAvailable - 300MB 保留线”的 75%，给其他程序/OS 留余量
  （可用 2GB → 系统最多约 1.3GB）。
- 当前活跃会话已占满 → 不新增；`MemAvailable ≤ 300MB`、API 饱和、
  CPU ≥ 90% 且已有活跃会话 → 不新增，已有会话继续；只有零活跃时才允许起
  1 路探活。
- 其余情况放行 `min(请求数, 槽总量 - 当前活跃)`，尽量占满。
- **槽位优先级**：同 Unit 内并行 task（0）> 同 Topic 内并行 Unit（1）>
  不同 Topic（2）。`priority_scope` 在线程内声明层级，
  `acquire_session_slot` 在槽位释放时按优先级发槽；低优先级仍可在余额里
  跑满，只在抢槽时让位。
- **Linux PSI 可选压力**：`runtime/platform_resources.psi_pressure()` 只读采集
  `/proc/pressure/cpu` 与 `/proc/pressure/memory`；Windows/无 PSI 内核静默降级为
  现有内存/CPU 指标。PSI 高压时优先压低低优先级（其他 Topic/后台 RSI）会话槽，
  高优先级 task/unit 受限放行。

`session_budget()` 与 `acquire_session_slot()` 是原子执行点：即使三层同时
看到余额，真正起会话时也会在槽位上再判一次，不会超发。一个会话结束就释放
槽位；硬件未回落前不会立即回填，避免在临界点抖动。

## 一致性与恢复

持久化状态在 Topic/Quad Store 与文件工件之间流转。`store/quad.py` 保留 Unit 账本核心（原子文件/CAS/相位迁移/重开），按子域拆出 `quad_common`（记录校验/预留租约/指纹）、`quad_children`（子节点事务创建）、`quad_budget`（用量/硬预算/全局日账）、`quad_escalation`（升级/决议）、`quad_contracts`（事件/契约/导出/树视图）五个 mixin，`QuadStore` 组合后对外 API 不变。交付收集 `_DeliveryCollector` 与 `flow/delivery_manifest.py`、holdout 摘要 `flow/holdout_digest.py`、计划权重 `flow/plan_weights.py`、修订账本 `apps/amendment_ledger.py`、待人工清单 `apps/needs_human.py` 各自拆出共享低层件，消除对应模块间导入环。执行循环通过内核 `flock` lease 避免多主推进；`loop.lease` 中的 JSON 只是最后写入的记录，不能证明进程仍持锁，获取结果以 `claim()` 为准。容量账本保护预算，Supervisor 监测服务。外部交付回执走 `delivery-outbox`：Topic 终态时先收口 `~/deliverables/<topic>/`，再按请求身份与 outcome 写幂等回执行并尝试投递；旧 tag 的 `reply_to` 有独立 legacy 身份，长 `request_id` 使用稳定哈希键。发送前抢带随机 token 的租约，迟到 worker 不能覆盖接管者状态；失败指数退避，超过上限转 dead，外部用 `stack_deliveries` 取回、`stack_delivery_ack` 确认。终态同名 Topic 收到新请求时，HTTP/插件入口经 `flow.delivery_dispatch.submit_external` 受理并立即补建该请求的回执，不重开执行。Quad Topic 的交付物从各 Unit 的 `phase3_aggregated/manifest.json` 收集到 `files/units/<unit_id>/...`，根报告作为 `report.md`，根 C1/C2/E1/C3/C4/F1 checks 作为验证证据。对于掉电、进程被杀、重复调用、文件写入与数据库状态不同步等情况，仍需要按路线图补上幂等键、原子事务/Outbox、一致性巡检和恢复演练，不能只凭进程存活判断端到端任务可靠。

### 事件账本与统一信封（F3，2026-12-27 阶段 1）

- 事件账本仍是唯一的权威源：topic 级 `~/topics/<topic>/events.jsonl`、unit 级
  `~/topics/<topic>/nodes/<unit>/events.jsonl`，一行一条 legacy 行，**原样不变**。
- `store/event_envelope.py`（F3 阶段 1）在 `append_event` 写出 legacy 行之后，往同目录追加
  sidecar `events.envelope.jsonl`：统一信封字段 `schema_version(=1) / seq / ts / topic / unit /
  kind / actor / from / to / refs / outcome / reason_code / payload`（+ `partial`）。
  旧行 `event`→`kind`、`by`→`actor`，其余自由字段进 `payload`；缺 `kind`/`ts` 标 `partial: true`。
- 读侧只读：`read_events(events_path, topic=, unit=)` 有 sidecar 读 sidecar，无 sidecar 回退
  legacy 归一化（seq 按行序补 1..N、整体 `partial: true`），都没有 → `source="missing"` 空投影；
  `diagnose(events_path)` 返回 `legacy_lines / envelope_lines / envelope_exists / lag / in_sync / seq_ok`。
- 双写失败（sidecar 不可写等）被 `append_event` 的 try/except 兜住，只在 stderr 留痕，
  **不影响 legacy 行与异常语义**；现阶段消费方（控制台/外部投影）仍按 legacy 读，切换消费方属阶段 2（ADR-0007）。

### 外部 HTTP API 的 schema 版本（B8）

`scripts/agent-gateway.py` 的每个 JSON 响应（成功 / `ok:false` 错误 / POST 回执）都带
`schema_version: 1`，由 `gateways/external/api.py::SCHEMA_VERSION` 单一事实源在 `_send` 唯一出口盖章；
各路由顶层字段集合冻结在 `tests/fixtures/external_api_schema.json`，由 `tests/unit/test_agent_gateway.py`
逐路由比对（增删字段或 bump 版本不刷新快照都会红；`AGENT_STACK_UPDATE_SCHEMA_SNAPSHOT=1` 刷新）。

## 桌面端（desktop/）

`desktop/` 是面向本机的 Electron 桌面工作台（Make Things Easy）：独立窗口 + 原生菜单，
不套壳网页，也不改写控制面数据。主进程按需拉起 `scripts/agent-dashboard.py` 於回环随机
端口并生成一次性 `AGENT_DASH_TOKEN`（异常退出自动重启 ≤3 次，退出时清理）；渲染层经
preload 窄 IPC 代理调用同一组 `/api/console/*` 只读数据层与既有写动作白名单。

- 入口与分层：`desktop/main.js`（窗口/协议/菜单/托盘/通知/IPC/受限文件访问）、
  `desktop/preload.js`、`desktop/src/{backend,api,settings}.js`、
  `desktop/renderer/`（无构建步骤的 ES modules 视图 + `components/{unit-tree,topology-graph,transcript}.js`）。
- 视图（深色优先专业桌面主题，底部状态栏 + 面板工具栏 + 标签页 + 右侧抽屉）：
  驾驶舱；**项目**（合并自网页控制台「项目/拓扑」：项目栏、阶段轨、
  Quad Unit 树图表（横向布局 + SVG 连线 + 折叠/缩放/平移）、真实 agent 拓扑 SVG
  （流水线分列 + 检查者折叠 + 边标签）、阶段分布流水线、右侧抽屉查看单元契约/检查/
  会话转录/事件并可暂停/恢复/下达重规划指令、概览含任务书/评分卡/交付/黑板/报告）；
  任务（概览 / 单元树图表 + 检查器 / 会话转录 / 时间线 / 交付与文件内联预览 / 事件）；
  交付物（交付包 + 外部回执 outbox）；执行者；实时（消息拓扑图 + 活动/消息/事件流）；
  诊断；设置（桌面偏好 + limits 旋钮）；⌘K 命令面板、⌘N 新建任务、⌘R 刷新、
  ⌘1–8 切视图、⌥⌘S 切侧栏。
- 合并口径：项目/拓扑页、flow 实时拓扑、交付回执来自 `dashboard/` 既有只读投影，
  复用同一组 `/api/console/*` 与 `/api/flow`，不新增第二套数据逻辑；网页端独有的
  Swarm 面、`/obs` 观测台与运行逻辑/运行时架构/代码分层页暂未搬入。
- 原生能力：macOS 隐藏式标题栏与侧栏毛玻璃、Dock 角标、菜单栏托盘数字与待决定列表、
  待决定系统通知（点击聚焦并跳任务）、Finder 揭示/打开交付目录、明暗/跟随系统主题
  （默认深色）。
- 安全边界：`contextIsolation` + `sandbox` 开、无 `nodeIntegration`；页面经
  `mte://app/` 安全协议加载，CSP `connect-src 'none'`；渲染层不能直接联网或读文件；
  文件读取只放行 `~/topics/<topic>/workspace/` 与 `~/deliverables/<topic>/` 并对路径越界
  与大小设限；外部链接只允许 http/https。
- 验证：`desktop/scripts/smoke.mjs` 经 CDP 逐视图截图并断言无渲染错误（开发态与打包
  `.app` 均跑过）；`npm run pack` 产出 `desktop/dist/`。详见 `desktop/README.md`。

## 可观测性：诊断页与深度追踪

控制台第 06 页「诊断」回答的是**「账本、转录、依赖树、交付包与准入是否还自洽，凭什么是这个结论」**；「现在在跑什么」由总览与运行逻辑回答。

- 数据层：`src/agent_stack/apps/diagnostics.py`（只读）；控制台入口
  `apps/console.diagnostics()`；HTTP `GET /api/console/diagnostics`。
- 每项检查固定返回 `{id, area, title, level, summary, evidence[], paths[],
  topics[], remedy, source}`。`level` 只有四态：`ok / warn / error / unknown`。
  **unknown = 判不了**，与 ok/warn/error 并列；`warn/error` 必须带 `remedy`（数据层自查）。
- 九组检查：推进器（判定/租约/心跳/部署新鲜度）、服务、账本（meta/events/
  workstreams/sessions/孤儿目录/`.tmp` 残留/长时间无更新/本地备份）、依赖树（未知依赖、
  显式环、`depends_on + 父等子`合并图的隐式死锁、缺失父子、不可达 Unit）、
  转录（坏行/结构漂移/覆盖关系）、交付与回执（manifest、文件存在性/字节数/
  sha256、死信与积压）、待处理状态（介入/升级/`needs-human` 待人工）、资源与
  准入（内存/CPU/磁盘/会话槽/等待者/API 压力/今日模型调用失败率）、配置
  （limits.json 可解析性）。
  推进器租约诊断只能读取 `loop.lease` 文件记录，匹配记录也会显示 `unknown`；
  该文件不是内核锁状态，不能据此判断当前持锁进程。
- 扫描预算：最多深扫 80 个最相关主题（在跑优先，其次按更新时间），每主题最多
  600 个 Unit、事件尾部窗口 2MB/2000 行、转录 800 行；超出时明确标 `partial`
  或 `truncated`，**不把抽样说成全量**。
- 每主题审计行（`topics[]`）带事件/转录坏行、Unit 相位分布、介入/升级计数、
  外部回执计数与**锁探测**（POSIX `flock` / Windows `LockFileEx` 非阻塞试锁：
  拿到=没有写者，拿不到=有活着的写入者；文件打不开或后端异常写 `null`）。
- 深度追踪：`GET /api/console/trace?name=<topic>`，把主题事件、`nodes/*/events.jsonl`
  （以前只在 Unit 详情里可见）、会话槽、经典/Quad 人工介入、每个转录槽最后一行、
  外部回执与交付收口按时间合并；没有时间戳的行不输出。
- 外部监控：`/api/metrics` 增加 `agent_stack_diagnostic_checks{level}`、
  `agent_stack_diagnostic_verdict{verdict}`、`agent_stack_data_bad_lines{kind}`、
  `agent_stack_capacity_sessions{kind}`（30 秒缓存）。
- 只读约束：不建目录、不改账本、不启停进程；锁探测只用 `r+` 句柄，不创建文件。
  单测 `test_diagnostics.py` 用"诊断前后目录集合相等"钉住这一条。

## 模型供给稳定性与外部能力绑定（2026-12-26）

**默认仍是内置直连**：能力绑定文件默认不存在 → 所有能力域按内置保底，
行为与之前一致。按 `config/capabilities.example.json` 在 `config/` 下新建
`capabilities.json` 才启用外部绑定（默认不提交激活态）。

- **失败证据分类**（`gateways/model/failure.py`，纯函数）：把一次失败归成
  `rate_limited / quota / auth / gone / unresponsive / overloaded / transport /
  garbage / context_overflow / unknown`，并解析 `cool=N`、`Retry-After`、
  `resets in ~6 min`、`try again in 30 seconds`（封顶 3600s）。`unknown` 不算到
  模型头上。四动作恢复提示（Hermes ClassifiedError 语义）：
  `retryable / should_compress / should_rotate_credential / should_fallback`；
  `context_overflow`（上下文/请求体超长）不算供给失败、`policy.fail` 不冷却
  （该压缩/裁剪输入）；`should_rotate_credential` 只是分类提示——多 key 凭证池
  归 Magpie，本地直连保底路径不另造池。
- **本地策略修复**（`gateways/model/policy.py`）：
  - 429 **不再累加 `fails`**（连续失败只留给真故障，亲和排除条件 `fails≥3`
    不会被几次限流触发）；限流次数单独记 `rate_fails`，RPD 升级按
    `rate_fails≥3` 判断。
  - 上游明确给的等待时间精确生效（`cool=N` / Retry-After / resets in），
    不被自适应间距或抖动覆盖；无精确值才用供给层间距（45s 兜底，15–120s，±20%）。
  - 连续 3 次真无响应（`UNRESPONSIVE`）从 5 分钟起翻倍冷却（封顶 1h），
    单次超时仍只走普通短冷却。
  - `ok()` 同时清零 `fails` / `rate_fails` / `cooldown_until`。
  - `probe.state_of`：`busy` 默认 TTL=300s（暂态），`ok/no_key/gone` 仍 1800s；
    显式传 `ttl` 不被覆盖。
- **会话层**（`agents/session.py`）：临时 429 先等一等用**同一模型**重试
  （不换供应商、不重放上下文），重试用尽才进入"每次会话最多换一次家族"预算；
  普通任务失败不再冷却模型；续会话失败重跑后若再遇 429 同样走限流重试
  （新会话，不沿用失效 `resume_id`）。
- **会话槽与交接边界**（`flow/quad_runner.py::_session_key`、`agents/context.py`）：
  Quad 的会话槽键是 `<root>:<unit>:<role>[:task:<id>]`，**不含 epoch**——
  打回/定向重开使 epoch 前进时仍续同一条会话（旧 `:eN:` 槽首次访问自动
  迁入并记 `adopted-legacy`），不再用新会话重灌 prompt 假装连续；
  只有 handoff 才替换 agent：触发条件是同一会话压缩次数达到
  `flow.handoff_compress_limit`（压缩遥测不可用时才退回"超窗口"兜底），
  `attempt_strategy` 的显式 fresh 策略与 assembler 的阶段重置各自在会话历史
  里留独立记录。控制台按槽位历史选中的 `session_id` 精确取该会话的
  转录/消息，不把同槽多次换人的记录混成一段对话。
  非 Hermes 会话（OpenAI/Anthropic 无状态 API、CodeBuddy 等 CLI）同样成立：
  对不返回 `session_id` 的外部驱动，`SessionStore.incarnation` 按“槽位 +
  化身”铸 `local-...` 句柄记进 `sessions.json`（handoff/`fresh` 换化身时铸新
  句柄），`SessionHistoryDriver` 按化身桶键回放干净的增量历史（不把回放块
  嵌回存储，对端已有原生 `resume` 时不重复回放；`opts.session_items: false`
  或 `AGENT_STACK_SESSION_HISTORY=0` 可关）；压缩/上下文遥测写入
  `<topic>/session_meter.json`（API `SessionCompressor` 压缩次数累加 + 上下文
  估算，CodeBuddy 读运行时 `context-usage` 的 `contextTokens` 与严格大幅收缩），
  `ContextTracker` 在 Hermes 库查不到时读该账本。
- **行为旋钮**（默认值即上述行为）：`AGENT_STACK_MODEL_RATE_RETRIES`（默认 2，
  0–5）、`AGENT_STACK_MODEL_RATE_WAIT_S`（默认取上游给的秒数或 15s，上限 180s）、
  `AGENT_STACK_MODEL_SOFT_AFFINITY`（`1`=外部供给在线时不占模型锁，默认随
  能力绑定解析结果）。
- **能力宿主**（`runtime/capability_host.py`）：`builtin_only / prefer_external /
  external_only` 三模式；HTTP/CLI 真实探活（缓存 10s）、版本 pin drift 只警告、
  不可信任务默认拒绝外部；配置写坏抛 `CapabilityConfigError` 不猜。
  `scripts/capabilities-status.py` 只读查看当前解析结果。
- **Magpie 供给适配**（`gateways/model/magpie.py` + `gateway.py` 接线）：
  - 仅当 `model.supply` 解析为 `external` 才走 Magpie（`prefer_external` 探活
    失败回退直连并带 `fallback/reason`，不静默；`external_only` 不可用即
    fail-closed）。真机 0.1.7433 核实：gateway 默认 `:3425`、OpenAI 兼容前缀
    `/v1`、`/v1/magpie/route?session=` 在 gateway 上；`/api/providers` **只在
    `magpie serve --web` / `magpie web` 的页面端口上**（要 `MAGPIE_WEB_KEY`
    换 Cookie），因此 `rests()` 支持绑定 `admin_url` / `admin_key_env`
    （`AGENT_STACK_MAGPIE_ADMIN_URL` 兜底），未配置时如实报 HTTP 404 并回退
    route(session) 证据/本地保底，不冒充读到。真机验证：429 一次在 Magpie 内
    退避重试后对客户端 200；持续 429 后 KeyRest 经 Cookie 认证被 `rests()` 读到，
    `failure_verdict` 判 busy。
  - **上层选模**：请求体 `model` 永远是我方选定的明确 id；`auto:*` /
    `role_routed` 伪模型在出口直接拒绝（`ROLE_ROUTED_BLOCKED`），默认选模路径
    也不选中它们（已从 `providers.json` / `model-rank.json` 移除）。
  - 请求带 `X-Magpie-Session`（由 agent+kind 或显式会话标识稳定派生，跨轮不变、
    子会话不同）；响应 `model` 与请求不一致时账本记 `model_mismatch=1` 与
    `supply=magpie`（串模型不算满足跨家族独立审查）。
  - **判活归 Magpie**：外部供给模式下本地 `policy.fail` 不写冷却、
    `_dead` 不看本地 probe 快照与原 provider 凭据、本地 rateplan 闸不重复限流；
    会话层读到"全员忙/等超时"（`/v1/magpie/route` 证据）时不换家族、不记本地
    失败。Magpie 探活失败即回退本地直连 + 本地保底策略。
  - **CLI（Hermes）壳限制**：Hermes 子进程的模型请求由 Hermes 自身配置发出，
    我方无法注入自定义头；请把 Hermes provider 指向 Magpie（`/v1`），会话
    亲和依赖 Magpie 按开场用户消息哈希识别。`gateways.model` 路径（审查/规划/
    门面补全）已注入 `X-Magpie-Session`。
  - **Magpie 组配置建议**（不改用户真实配置）：组内只放**同一逻辑模型**的
    不同供应商/账号；`Stays: auto`（软亲和）；显式设置 `FirstToken`（先实测
    TTFT，候选 30–60s，流式）与 `Patience`（60–240s）；我方调用 deadline 看门狗
    保留（超时只判本次失败，不伪造 Magpie 健康状态）。
- **多路并发供应池（2026-12-27，`supply_pool.enabled` 开启）**：
  所有可用供应（`config/agents.json` 驱动 + 本机发现 CLI + 在线 Magpie）
  进入同一 `ConcurrentPool` 按权重并发抽样，没有主备；并发与启动节奏按
  供应商（分组上限 / RPM / 最小间隔 / 全局错峰）与设备
  （`capacity.session_budget`）治理，自适应并发初始 1 路、连续成功 +1、
  429/忙减半，池满时新会话 `deferred` 不超发；429/忙/挂死只短软降权
  自愈，硬失败才指数暂停，全暂停 panic 兜底；池状态落盘温启动；
  会话当轮失败自动改派（≤3 路）；`rateplan.json`/`model-limits.json` 的厂商
  限速规则只当参考先验（`gateways/model/prior.py`），真实 429/成功当事实双向
  调制节奏（成功放宽、429 收紧，持久化）；CLI 子进程与直连/Magpie SSE 均按事件级
  活跃度判活（思考/心跳续命、静默早断）；`policy._fast_429()` 把临时 429
  降为 3–8s 软冷却。**完整机制、配置、行为对照与边界见
  [docs/SUPPLY_STABILITY_ZH.md](SUPPLY_STABILITY_ZH.md)**；观测用
  `scripts/supply-status.py`；测试 `tests/unit/test_concurrent_supply.py`。
- **Orca 执行桥**（`flow/orca_bridge.py` + `quad_runner._maybe_orca_dispatch`）：
  只有 `agent.execution` 解析为 external（Orca CLI 探活通过）才允许派发；不可信
  任务拒绝（`trust_refused`）并回退内置 shell；`external_only` 失败即
  fail-closed（`QuadInfra`）。默认未创建生效配置（只有示例
  `config/capabilities.example.json`）→ 内置，行为不变。幂等键 `(topic_id, unit_id, attempt_no, wave)` 映射 Topic↔Run /
  Unit↔Task / attempt↔Dispatch，冲突保留首次登记不静默覆盖；`prepare_dispatch`
  只建 Run+Task（带 `--run` 归属），`create_dispatch` 派 worker，
  `wait_for_done` 轮询到匹配 worker_done / 超时 / 停机；`check --peek` 收件箱
  事件归一化为 `output/question/escalation/blocked/worker_done`，游标持久化
  （重复投递只计 duplicate）；`worker_done` 只是证据（`counts_as_delivery=False`），
  仍须我方 `verify_commands` / C/E 检查 / 验绿合并；question/escalation 建
  阻塞 decision gate（**不自动 approve**）；存活语义只有 proven exit
  （Orca 明确终态或 worker_done）才释放槽位，长静默/读不到 = `unknown` 不释放；
  Orca 观测与我方状态不一致只记 divergence，不改写 Quad 状态。桥是可选执行
  路径（默认不启用），Orca 自身模型 coordinator 不参与拆分/规则决策。
  真机 1.4.321（隔离 headless `orca serve`）核实：`--json` 是多行 pretty JSON；
  `status` 需看 `result.runtime.reachable`；编排写命令需要调用方终端身份
  （`ORCA_TERMINAL_HANDLE` 或 `--from`，驱动用 `opts.terminal_handle` 注入每个
  子进程）；`worker-start` 必须 `--agent` 或 `--terminal` 二选一；`task-create`
  传 `--run`；未派发 task 的 `dispatch-show` 返回 `dispatch=null`（明确报未派发）；
  `worker-list` 已在 1.4.321 提供但保留派生视图兼容旧版。`worker-start` 真派
  真实 agent 未做真机联调（避免真模型调用）。
- **回执箱发送中间态**（`store/delivery_outbox.py`）：状态 `queued → sending
  → delivered/acked/dead`；claim 进入 `sending`，失败回 `queued` 并退避，
  成功转 `delivered`。进程在发送中崩溃（租约过期）留下的 `sending` 行由
  `due()`/`claim()` 重新接管，行上打 `duplicate_risk=True` /
  `recovered_claims` / `duplicate_notice`（随 sent 副本给外部，按 id 幂等
  去重），并写 `delivery.recovered` 事件；`sending` 坏行墓碑拒绝复活重投。
- **工具审批绑定内容指纹**（`agents/tool_approval.py` + `flow/decision_gate.py`）：
  审批请求带 `content_fingerprint`（工具名+规范化参数 sha256），gate 的
  `external` 记录它；批准只对这一份内容有效——复用旧 gate 但指纹变了、
  或 sink 回传指纹不一致、或执行前复核（`verify_approved_call`）发现参数
  被改，一律拒绝并要求重新审批（`fingerprint-mismatch`）。
- **出站脱敏**（`ports/masking.py`，默认关，`AGENT_STACK_OUTBOUND_MASK` 开）：
  发模型请求前把高置信敏感值（私钥块/Bearer/键值密钥/URL query/DSN 口令/
  JWT/厂商 token/邮箱/Luhn 卡号）换成稳定占位符
  `{{SECRET_<KIND>_<hash>}}`（同值同号保护 prompt prefix cache），回包与
  tool call 参数按内存映射还原（`StreamUnmasker` 支持分片跨 chunk 还原）；
  映射不落盘/不进转录；脱敏失败 fail-closed 不发请求。`Gateway.chat` 与
  `ApiAgent._post` 已接线；CLI/Hermes 壳由外部运行时发请求，不在拦截范围。
- **硬命令黑名单**（`runtime/sandbox.py::hard_deny_reason`，`agents/tool_approval.py`
  与 `gateways/mcp_tools.py` 共用）：极端破坏命令（递归删根/家目录、
  `--no-preserve-root`、fork bomb、`mkfs`、dd/覆写块设备、改分区表、
  关机重启、根目录 777）**在 `AGENT_STACK_TOOL_APPROVAL=off` 或配置 allow
  规则时依然拒绝**，命中写 `tool.hard_deny` 事件账（off 只关审批，不关硬黑名单）。

- **api 壳会话内压缩**（`agents/session_compress.py` + `agents/drivers/api_agent.py`
  接线，默认关 `AGENT_STACK_SESSION_COMPRESS=off`）：只作用于 api 壳（CLI/Hermes
  仍由外部会话自己压缩）。双阈值：主压缩 50% 先免费修剪旧工具结果（保留最近
  若干条，消息一条不删），回不到阈值内才调摘要器；85% 卫生线即使冷却中也必须
  修剪。摘要保留头部系统提示 + 结构化摘要 + 受保护尾部（默认 20 条，工具调用
  与结果成对；尾部超窗口 40% 时收缩）；摘要预算 `clamp(window×5%, 2000, 10000)`；
  摘要模型窗口小于主模型 / 窗口 < 4000 跳过。摘要失败/超时/空回复都**保留原消息**
  （返回修剪后的消息）并按 (endpoint, model) 持久化冷却阶梯 60→300→900s；成功后
  清零。压缩后相邻同角色非 tool 消息合并，摘要不制造连续 user。主调用
  `input_tokens/output_tokens` 口径不变，摘要用量单列在 `meta.session_compress`。
  上游报上下文超长（413/具体措辞）→ 强制卫生压缩后同一步重试一次。
- **技能生命周期**（`flow/skill_curator.py` + `scripts/skills.py`）：草稿
  （`draft`，必须带 provenance 与合法 frontmatter）→ 独立检查（`review`，程序
  拒绝 `checker == author`，结论绑定草稿指纹）→ 版本发布（`publish`，要求审查
  通过且指纹未变；旧版先存入 `.archive/<name>/` 并写 `PROVENANCE.json`）→ 回滚
  （`rollback`，逐字节还原归档版本，当前版本也先归档所以回滚可撤销）→ 归档
  （移入 `.archive/`，不自动删除）。`pin`（账本或 frontmatter `pinned: true`）
  拒绝发布/回滚/归档。策展 `curate` 只对 stale 技能生成归档提案，执行
  `apply_archive` 必须经非提议者独立审查且指纹未变。事件账只追加
  （`<root>/.curator/ledger.jsonl`）；坏技能文件在 `scan` 里隔离进 `errors`；
  发布只写技能根内（名称白名单 + 拒绝符号链接），不触碰 Topic 账本/交付状态。
  内置 `skills/*/SKILL.md` 改为**混合发现存根**（只留 name/description/触发），
  权威正文在同目录 `guide.md`，由 `agent-stack skills get <name>` 按运行版本取
  （`--version` 取归档）；`docscheck.skill_stub_mismatches` 校验存根必有非空
  `guide.md` 且 `bin/agent-stack skills` 入口存在。
- **跨 Topic 只读 FTS5 检索**（`store/global_index.py` + `scripts/search.py`）：
  只索引每个 Topic 的定型产物（`RESULT.md`、`BRIEF.md`、
  `phase3_aggregated/report.md`、`phase3_aggregated/evidence.json`），**不索引**
  会话转录/提示词/`private/`/密钥/二进制；跳过符号链接、硬链接与超大文件。
  增量重建（`agent-stack search --index`）；检索只读打开（`mode=ro`），返回
  `topic/rel/kind/uri/sha256/snippet`；库不存在写 `unknown`/`index_missing`，
  不写 0、不抛异常。
- **有界用户记忆**（`store/user_memory.py` + `scripts/memory.py`）：人可读文件
  `<home>/.agent-stack/profile/USER.md`（≤1375 字符）与 `MEMORY.md`（≤2200 字符）。
  超限写入抛 `MemoryLimitError`（不截断、不静默淘汰）；缺失/不可读返回
  `status=unknown`；`snapshot()` 在会话开始时冻结；`AGENT_STACK_PROFILE_INJECT=on`
  才在 `agents/base.py::act` 追加冻结块（默认关，关时提示词不变）。
- **api 壳厂商直连**（`agents/drivers/api_agent.py` + `config/agents.example.json`）：
  新增 `mode: "anthropic"`（Messages 协议）：`x-api-key` + `anthropic-version`、
  endpoint 自动改写 `/messages`、system 提顶层、工具调用 `tool_calls`↔
  `tool_use`/`tool_result` 双向转换、usage 入账、`TRUNCATED`/`EMPTY` 如实报错；
  示例驱动 `minimax-api`（Anthropic 协议，最便宜 `MiniMax-M3.1-Flash`）与
  `doubao-api`（Ark OpenAI 兼容，模型按账号填），密钥 `MINIMAX_API_KEY` /
  `ARK_API_KEY`。默认都不启用；不代理：直连各自厂商端点。真机核实：本机
  MiniMax Code 的 `~/.minimax/config.yaml` apiKey 是 host-managed 占位
  （`sk-xxx`），Trae CN `trae-cn chat` 只送桌面端窗口无 stdout，Doubao 无
  CLI/本地 key——真模型冒烟需提供真实 `MINIMAX_API_KEY`/`ARK_API_KEY` 或在
  App 内跑（对应 env 门控测试默认跳过）。
- **桌面 GUI 能力（给 agent 用，不是固定脚本）**：`agents/computer_use.py`
  提供 9 个桌面工具（`desktop_apps/open/ui/click/type/key/texts/snapshot/diff`），
  `ApiAgent` 配 `computer_use: true` 时注入工具循环——由**项目的 agent（模型）**
  自己决定列 App、看 UI 树带 `[ref]`、点哪个元素、写什么、按键、读文本、
  拍工作区快照/diff，从而去使用 Trae CN / 豆包 / MiniMax Code 等桌面 agent；
  工具失败以 `ERROR: ...` 回给模型。底层是项目自己的 macOS `MacBackend`
  （纯标准库 ctypes 调 ApplicationServices AXUIElement + CoreGraphics，
  不依赖 Trae/厂商 computer-use）；未授予 macOS「辅助功能」权限时 fail-closed
  明确报错。`agents/drivers/desktop.py` 另保留 `type: "desktop"` 一轮固定流程
  驱动（`backend: command` 可接外部 GUI 桥，运行前后项目自己算工作区 sha256
  快照 diff 写 `meta.desktop.files_changed`）。示例预设：`minimax-agent` /
  `doubao-agent`（带 `computer_use: true`）与 `minimax-gui`/`doubao-gui`/
  `trae-gui`（默认不启用）。
- **CLI parity（skills / search / memory）**：三个子命令都经 `bin/agent-stack`
  分发，`--json` 输出与 Python API 同名字段，失败非零退出并在 stderr 写
  `error: <code>: <message>`（如 `self_review`/`pinned`/`memory_limit`/
  `index_missing`/`not_found`）。

## 项目文件夹布局与持续改进循环（RSI）

- **一个项目一个文件夹**：`<topics>/<project>/` 是项目根；项目级交付可读视图由
  `flow/project_layout.py` 在每次交付收口后同步（失败只留痕不阻断交付）：
  - `units/<unit_id>/`：每个 Unit 自己的文件夹（`README.md` + `manifest.json` +
    `files/` 硬链接快照）——**并行兄弟布局，不嵌套在父 Unit 下**。理由：Unit id
    稳定、父级可退役/替换/重挂、并行同级路径深度固定避免 Windows 长路径，控制面
    与交付包本就按 unit_id 平铺；父子层级由 `parent_id/children` 与 `PROJECT.md`
    / `units/tree.json` 表达。
  - `PROJECT.md`：项目目标/标签/版本表/Unit 树（缩进展示层级 + 文件夹路径）；
  - `versions/vN/`：每版交付摘要（README/RESULT/report/scorecard/BRIEF）；
  - `nodes/<unit_id>/` 仍是控制面内部状态/审计（保留既有格式）；`workspace/` 为
    项目共享工作区；`~/deliverables/<topic>/` 为外部交付镜像。
- **持续改进 / 自主 RSI（`flow/improvement.py`）**：给项目设置标签（`rsi` /
  `improve` / `continuous` / `持续优化` / `持续提升`）并给提升目标/版本上限后，
  一版成功 `closed` 并完成交付收口会自动派下一版 Topic（`<project>-vN`），
  把上一版 workspace 复制为新版基线（提交 baseline commit）、把上一版交付包与
  report 摘要放进新版 `previous_delivery/` 供参考；每版保留独立 Topic/交付包不覆盖，
  项目 `PROJECT.md` 记录全部版本；收口 hook 由 `scripts/flow.py` 主入口注册到
  `delivery_dispatch.register_topic_closed_hook`（避免 gateway 闭包膨胀），
  `autonomy.tick()` 每轮兜底补派（幂等键 `rsi:<project>:vN`），同项目同一时刻
  只允许一个在飞版本；FAILED 不自动续版。
  - 用法：`python3 scripts/flow.py submit "<目标>" --tag rsi --target "从可玩 demo 逐渐提升到 AAA 成熟项目" --max-iterations 5`
    或对已有项目 `python3 scripts/flow.py improve <topic> --tag rsi --target ... --max-iterations 5`
    （`--status` 查看，`--advance` 手动推进/补派，`--off` 停止）。
  - 停机：关闭标签/`--off`、达到 `max_iterations`（可调高继续）；「是否达到 AAA」
    不由程序伪判，靠标签/目标与上限控制。新版由 `agent-flow` 引擎正常调度执行。

## Topic Field Guide（探索发现 → 下游共享上下文）

- 探索者产出（`research.md` / `INVESTIGATION.md` 等自由文本）里常有后续必须复用的
  实测事实：verify 沙箱可见路径、可用工具、许可/分发约束、推荐路线与对标基准。
  没有确定性交接时，这些结论只能靠 FTS 碰运气，真实试跑出现过“探索已实测
  `/opt/homebrew` 不可见、后续 verify 仍按裸命令规划”的断点。
- `flow/field_guide.py` 确定性扫描所有 `nodes/*/phase1_plan.json` 中
  `kind=explorer` 且 `task_runs.json` 已完成的交付（失败/未验产出不进入），从共享
  工作区读取文本交付（限制在工作区内、限制类型与大小），按通用章节信号抽取有界摘要，
  写 `<topic>/FIELD_GUIDE.md`（来源可见、内容稳定、无探索产出时为空，不预置领域事实）。
- 注入面：`_context_text`（C1/C4 规划、汇总与 handoff 上下文）、
  `_checker_contract_text`（C1/C2/E1/C3 检查材料）、`_run_session`（executor /
  explorer / assembler 会话提示词）与 F1 终审材料。下游可据此采用已验证工具路径、
  避开已知限制，并把探索建立的约束带进验收。

## 终审材料保真：质量合同不丢 + 主交付物正文直读

- **任务书提示词节不再整节省略**：`contracts.brief._fit_prompt_sections` 从固定比例
  分配改为「每节保底可见 + 短节结余按权重迭代补给长节」，超长只在本节内截断；
  质量评分标准权重提高。修复真实 F1 材料里「质量评分标准 / 完成定义 DoD / 约束」
  被预算挤进省略清单、终审看不到质量 rubric 的问题（C1/C4/E1 材料同样受益）。
- **主交付物正文摘录**（`flow/deliverable_samples.py` → F1 材料）：终审此前只看到
  报告摘要与文件哈希，看不到真实交付物正文。现在按「浅层路径优先、文档优先」在
  项目工作区内选最多 4 个文本产物摘录前部（路径限制在工作区内、拒绝符号链接、
  文本大小上限、跳过 vendor/缓存/内部报告），非文本产物列路径+大小；结果注入
  `quad_runner_final._final_material` 的「主交付物正文摘录」章节，让 F1 直接核对
  真实产物是否偏题、空泛或与合同矛盾，不依赖生产者自述。

## 附：独立测试与拼接

### 14.1 单测清单（327 个，[A14] 会核对这张表）

| 文件 | 钉住什么 |
|---|---|
| `test_acceptance_strength.py` | 验收强度分级：分类器四态 + 检查者材料弱验收提示 + manifest/README |
| `test_acp_driver.py` | ACP 结构化会话契约：initialize/session/load/prompt 事件回收、permission 审批（默认 ask/硬黑名单/永不 allow_always）、fs 反向能力拒绝、续跑失败不静默新开、超时 cancel 收尸 |
| `test_agent_drivers.py` | 驱动选择默认 cli、mailbox 派发/超时、http 两协议、可移植执行、沙箱策略、会话分发落转录 |
| `test_session_continuity.py` | 无状态驱动化身句柄与跨轮上下文回放（不重复入账）、非 Hermes 压缩 2 次后真实 handoff 换人与按 session 隔离转录、CodeBuddy context-usage 遥测 |
| `test_agent_gateway.py` | Agent HTTP 接口：鉴权、提交、拓扑、转录、未知路由 JSON |
| `test_v682_closure.py` | v6.82 闭环：scripts 预算单一源、console 身份不可冒充、冻结路径第二梯队、digest 旋钮删除、dashboard op 全入口、token 用量接缝结算 |
| `test_v683_batch.py` | v6.83 批次：promotion 接线默认开有界、计数器持久化重启不清零、quad_runner 拆分同一性 |
| `test_config_paths.py` | 配置路径唯一推导：ROOT/HOME 优先级、drivers/execution/limits/supply/session/frozen 同树、重绑优先、~ 展开 |
| `test_config_cli_upgrade.py` | 配置解释器/场景预设只读契约：生效域说明、未知旋钮拒绝、JSON 契约、首启 setup 接线 |
| `test_console_series_tokens.py` | 控制台生命带 tokens 口径：已知 usage 累加、探活/本地拦截排除、未知 usage 标 partial 不冒充完整 |
| `test_agent_shell.py` | Agent 壳：agent/API 可换、默认 agent 工具循环、路径越界、会话经壳落转录 |
| `test_api_pressure.py` | 观测到的 API 饱和必须压住并发 |
| `test_autonomy.py` | 自主探索驱动器：该跑时真跑、不该跑时真停 |
| `test_autonomy_roles.py` | 自主双角色：探索者向外研究管线、管理者向内指标提议、去重与降级 |
| `test_calibration_evolution.py` | 校准真学习：显著性/成本闸/指纹全历史去重/调后评估自动回滚 |
| `test_evolution.py` | 进化账本：提案生命周期/评分选择/reject 负知识/冻结需人批/对账幂等 |
| `test_evolution_experiment.py` | 实验契约/兑现验证/变体谱系/backlog 调度 |
| `test_explorer_evolution.py` | 探索者深挖与研究记忆、确定性判定信号、管理者趋势提案 |
| `test_b1_negative.py` | B1 独立负向：攻击契约与黑板 |
| `test_backup_snapshot.py` | state.db 在线快照可打开 |
| `test_blackboard.py` | 黑板：零模型、真 kill-9 崩溃矩阵 |
| `test_cancel_queue.py` | cancel-subtree 持久队列 |
| `test_checker_readonly.py` | 检查者复核会话只读且换人仍只读 |
| `test_child_context_budget.py` | 子交付上下文硬预算 |
| `test_cockpit.py` | 任务驾驶舱投影/决策卡/人话控制/错误契约/上手体检 |
| `test_console_api.py` | 控制台数据层每个数字来自账本 |
| `test_console_agents.py` | 控制台执行者视图：空配置不伪造可用、驱动/角色/回退/沙箱/MCP 声明、probe 只证二进制与版本、坏配置点名不抛、quad_budget 面板值 |
| `test_console_outbox_view.py` | 外部投递回执箱只读视图：pending/sent/failed/dead 归并口径、failed 与 dead 重叠、目录缺失真零与统计失败 unknown、过滤截断和 GET 路由 |
| `test_console_session_cards.py` | 会话/agent 卡片投影：标题去套话与收口、轮次状态（已完成/失败/已开始/待开始）、摘要与 token 累加、旧键兜底、unit 详情与 session_messages 集成、running 主题「正在进行」派生 |
| `test_agent_brief.py` | 子智能体式简报：任务短名（显式 title/单模块目录/源码文件/purpose/动宾短语）、去前置与清单截首项、契约/继承上下文/兄弟契约/子工件检索的人话渲染、裁剪保身份与摘要、TASK.md 与提示词集成、unit_tasks 保留 title |
| `test_dashboard_bind.py` | 控制台默认回环、非回环必须配置令牌、`--once` 不启动端口 |
| `test_dashboard_drain.py` | 超限/跨域/login 拒绝的请求体 drain 总时限、413/403 与连接复用或关闭 |
| `test_delivery_completeness.py` | 缺件/哈希失败/无 sha/空包/链接逃逸/父目录 TOCTOU/旧清单 unknown 与 partial 回执降级 |
| `test_diagnostics.py` | 体检四态/证据/remedy、坏账本与依赖环、交付哈希、追踪合并、只读 |
| `test_daily_digest.py` | 每日摘要 dead-man switch |
| `test_delivery_dispatch.py` | 回执收口/投递/退避/重投 |
| `test_outbound_webhook.py` | 出站 webhook：loopback 真投递与 HMAC 验签/防重放、稳定幂等键、指数退避与 429 Retry-After、超时、禁重定向、SSRF 默认拒绝与 allowlist/别名例外、默认关与紧急开关、配置 fail-closed、日志脱敏、outbox 成功/可重试/死信端到端 |
| `test_delivery_outbox.py` | 回执箱幂等/租约更新/退避/确认/清理 |
| `test_demo.py` | 零密钥 demo：真控制面 closed/COMPLETED、真跑 unittest verify、scorecard 100、两次运行确定、mode=fake 诚实标注 |
| `test_depgraph.py` | 依赖图三种形状 |
| `test_due_dispatch.py` | 到期维护派发形状 |
| `test_engine.py` | 引擎判定与跨引擎租约 |
| `test_eval_paper.py` | paper 评测器零真额度 |
| `test_burn_rate_rebalance.py` | burn-rate 投影超支事前调剂/无数据不编造/守恒冻结 |
| `test_context_allocation.py` | 上下文预算权重分配/保底/截断标注 |
| `test_recovery_policy.py` | 失败恢复策略分级建议/推翻记录/未知不编造 |
| `test_rsi_pstack_closure.py` | pstack/RSI 收口：restate 照抄硬闸、discovery 分片缺口记 BLOCKED、lint 评测集泄漏铁幕、L0 稀疏锁、calibration 调前预演拒止、70/30 悬赏配额、闸门候选正例必拦+零误报验真 |
| `test_rsi_delta_final.py` | Batch 4 差集补齐：两阶段断网 Spike 成败分流与 global_index 收录、Lite/atomic_impl direct 免税路由与 <=5% 提权配额封顶、Explorer 触碰 src/agent_stack 被 DOM 轨硬拒、运行时 leakage_critic 拦截、历史 Unit 树 World Pool 离线重放拒止劣化参数 |
| `test_mainline_wiring_audit.py` | Batch 5 主线真接线审计：god-file 零豁免与 hygiene 0 上帝模块、C4/F1 真实触发 claim_escalation 配额记账、World Pool 树级重放拒止误砍成功分支的调参、collect_internal_metrics 真实 cop_tokens 与 L2 锁定/evaluate 核查、build_tool brief 外部来源分流、Explorer 可执行候选离线 spike 门、零命中技能归档提案、bin/agent-stack rsi status 退出 0 无死链 |
| `test_verify_tier.py` | 验证强度分级定级/阈值只抬不降/账本落级 |
| `test_critical_path.py` | 关键路径链长权重/环截断/终态排除/调度优先 |
| `test_convergence_mode.py` | 预算收敛五级状态机/迟滞恢复/动作表 |
| `test_decomposition_review.py` | 分解事后评分分桶/建议门槛/建议账本幂等 |
| `test_evidence_ledger.py` | 证据账本引用校验/推断/unbacked 与评分维度 |
| `test_reparent_merge.py` | 树手术 reparent/merge 计划纪律与治理执行接线 |
| `test_holdout_quality.py` | 生成式 holdout 判据质量：初始实测剔除/弱标注/冗余 |
| `test_candidate_regret.py` | 第二候选证据对称评分与落选 regret 对账 |
| `test_capability_report.py` | 能力账本聚合报告六节/无数据标注/采纳率/成本趋势 |
| `test_capability_host.py` | 能力宿主（builtin/prefer/external 三模式、探活缓存、降级原因、不可信拒绝） |
| `test_pilot_taskset.py` | pilot 任务集 20 题十 family/难度分层帽/初始隐藏验收全失败 |
| `test_pilot_package.py` | pilot 落地包：preflight 拒绝假跑/判读门槛/报告渲染、私有 holdout 仓库外校验与 SHA-256 预检 |
| `test_packaging_smoke.py` | 打包资产一致性：discovery REQUIRED_RESOURCES、pyproject data-files、MANIFEST.in 与磁盘资产对齐，本机运行态/密钥不进 sdist，入口与 console 可导入 |
| `test_benchmark_contracts.py` | benchmark 契约：控制面 usage 来源判定（非控制面禁 capability_claim）、判分隔离与 integrity 扫描（sitecustomize 等）、task_set_sha256/git_head  provenance、canary 泄漏判定 |
| `test_trajectory_annotation.py` | 统一轨迹导出 trajectory_row_v1（Q1 attempt/session 同构）与离线 MAST 标注候选、judge 校准 kappa/confusion |
| `test_execution_adapter.py` | 执行引擎适配缝 |
| `test_explorer_recall.py` | 探索者召回闸 |
| `test_external_intake.py` | 外部接入打标签/抢占/幂等 |
| `test_external_projection.py` | Quad 树投影、回执 API、提交关联 |
| `test_external_tools.py` | 外部 Hermes 工具面 |
| `test_features_budget.py` | features 事件去噪 |
| `test_flow_logic.py` | 计划校验/调度/优先级/topic 存储 |
| `test_fresh_attempt.py` | 重建 worktree 同时换会话记忆 |
| `test_intake_cutover.py` | 入口路由 |
| `test_live_gates.py` | 经典机拆除后仍活着的闸 |
| `test_lint_left_shift.py` | lint 左移闸自证：违规 msg 统一带修复指引、patch_excuse 借口注释拦截、src 层裸 time.sleep 白名单外零容忍（外链/noqa 免检、from time import sleep 同判、棘轮下沿放行超基线红） |
| `test_llm_shim.py` | 兼容壳 |
| `test_loopd.py` | 常驻推进器外壳 |
| `test_manager_patrol.py` | 管理者巡检 |
| `test_mast_annotate.py` | MAST 十四模式标注 |
| `test_message_queue.py` | agent 间通信网关数据层 |
| `test_metrics.py` | Prometheus 指标导出 |
| `test_migration_b0b.py` | 契约字段迁移 |
| `test_outbound_mask.py` | 出站脱敏与硬黑名单：默认关/env 启用、密钥/私钥/Bearer/JWT/DSN/邮箱/卡号占位符与往返还原、同值同号、不误伤代码引用、对象与流式分片还原、Gateway/ApiAgent 接线、approval=off 硬黑名单拒绝（api_agent/MCP/配置 allow 不绕过） |
| `test_session_compress.py` | api 壳会话压缩：默认关、双阈值先修剪后摘要、摘要预算 clamp、失败不丢消息+冷却阶梯持久化、角色合法/尾部与工具配对保留、token 账本不变、上下文超长强制压缩重试 |
| `test_skill_curator.py` | 技能生命周期：草稿校验/provenance、独立审查与指纹绑定、发布归档/回滚逐字节还原、pinned 保护、归档不删、坏文件隔离、策展提案须独立审查、发布不越界不碰 Topic |
| `test_global_index.py` | 跨 Topic FTS5 只读检索（仅定型产物/增量/删除同步/unknown 不写 0）与有界用户记忆（超限报错不淘汰、冻结注入默认关、Agent.act 接线） |
| `test_cli_parity.py` | CLI parity：skills/search/memory 的 `--json` 契约与 `error: <code>: <message>`、混合存根 `skills get` 按版本取、bin 分发/帮助/bash 语法、docscheck 存根闸正负向 |
| `test_stack_cli_parity.py` | Python CLI 收敛第一批：`version/tasks/keys/unit/tools/inbox/agents/task` 的 bash/Python 双路径输出、stderr 与退出码一致；隔离 `AGENT_STACK_HOME`/`AGENT_STACK_ROOT`、密钥不泄漏、空格路径、Windows 安全拼接与不一致负向检测 |
| `test_magpie_real.py` | 真 Magpie 联调（默认跳过，`AGENT_STACK_TEST_REAL_MAGPIE=1`）：隔离 serve + fake 上游，显式模型/route 证据/429 内部消化/持续 429 KeyRest 经 web Cookie 被 rests() 读到 |
| `test_mcp_real.py` | 真 MCP 联调（默认跳过，`AGENT_STACK_TEST_REAL_MCP=1`）：官方 server-filesystem 真包 stdio+bwrap 沙箱，协商/tools/list/allowed 外拒读/write 默认拒绝/审计账 |
| `test_otel_real.py` | 真 OTel 联调（默认跳过，`AGENT_STACK_TEST_REAL_OTEL=1`）：真 SDK+otelcol-contrib，traces/metrics 到达与 id/时间/父子保真、collector 宕机不假报 sent、恢复重发；logs 经 OTLP/HTTP 到 file exporter 落盘并校验字段/时间/可证明 trace 关联，非 2xx/宕机关闭失败不写 marker |
| `test_a2a_official_real.py` | 真官方 A2A SDK 联调（默认跳过，`AGENT_STACK_TEST_REAL_A2A_SDK=1`）：官方 echo 服务纯 v1 card 端点选择/SendMessage/GetTask 到 completed |
| `test_a2a_structured_parts.py` | A2A v1/v0.2 三元 Part 编解码（TextPart/DataPart/FilePart 原生结构化、零字符串二次转义）、客户端 DataPart 发送与解析/SSE 结构化事件、服务端入站 DataPart 与 artifacts 同时输出 TextPart 报告 + DataPart 元数据、a2a_delegate 契约 DataPart 与纯人话提示词 |
| `test_live_proof_a2a_v1.py` | A2A v1 断裂修复回归：delegate TASK_STATE_* 轮询/流式方言/纯 v1 card 端点/extensions 容忍/push 显式拒绝/双 gateway loopback |
| `test_live_proof_webhook_proxy.py` | webhook 反代形态真 HTTP：Host 改写+operate token 注入后四签名变体正签受理/错签与过期窗拒绝、直连公网 Host 仍拒、nginx/caddy 样例占位符纪律 |
| `test_live_proof_script.py` | live-proof 一键脚本：四子命令缺条件 fail-closed 逐项报缺退出 2、用法错误 64、overlay 按本机 bwrap 版本分支断言 |
| `test_orca_real.py` | 真 Orca 联调（默认跳过，`AGENT_STACK_TEST_REAL_ORCA=1`）：隔离 headless serve + 项目/worktree/coordinator 终端，多行 pretty JSON/runtime.reachable/run+task 建单与查询/未派发 null/缺 agent fail-fast |
| `test_api_anthropic.py` | api 壳 Anthropic Messages 协议（x-api-key/端点改写/system 提顶层/工具 tool_use↔tool_result/usage/TRUNCATED/EMPTY/HTTP 错误）+ 厂商壳预设可选真机冒烟（MiniMax Flash / Doubao Ark，env 门控默认跳过） |
| `test_desktop_driver.py` | desktop 桌面 GUI 能力：固定流程驱动（假后端回复/文件 diff/失败/空回复/command 桥/权限 fail-closed/注册表）+ `computer_use` 工具面（apps/ui/ref 点击/输入/按键/读文本/快照 diff/权限错误回传）+ ApiAgent 模型循环真正调用 desktop 工具（tool_calls→role=tool 回填→最终 DONE） |
| `test_desktop_release_privacy.py` | 桌面发布白名单与隐私：运行期源码/资源无硬个人信息与密钥、开发仓库路径不得进入路径探测代码、packager 使用显式 staging/`ditto` DMG 拷贝与 electronVersion、精简 package.json 不含 devDependencies/scripts；解析 ASAR/Info.plist/bundle/符号链接/zip 清单，有 macOS DMG 时真实挂载并执行 strict codesign，无产物时 skip |
| `test_orca_bridge.py` | Orca 编排桥：能力绑定/不可信拒绝、幂等派发与映射冲突、事件归一化与游标幂等、worker_done 只作证据、question/escalation 建 gate 不自动批准、alive/exited/unknown 存活语义、divergence 对账、查询失败如实返回 |
| `test_magpie_supply.py` | Magpie 供给适配：绑定解析/探活回退、明确模型与会话头、串模型检测、伪模型拒绝、429 不写本地冷却、rests/route 证据、外部模式 _dead、会话层全员忙不换家族 |
| `test_model_failure.py` | 模型失败证据分类（429/超时/鉴权/额度/无响应措辞与 Retry-After 解析） |
| `test_model_stability.py` | 模型供给稳定性：429 不增 fails 只增 rate_fails、精确冷却优先、无响应连败升级、ok 清零、shared/model 连坐范围、probe BUSY 短 TTL |
| `test_concurrent_supply.py` | 多路并发稳定供应：事件级判活（思考/心跳/TTFT/挂死）、执行器与 SSE 空闲早停、ConcurrentPool 加权并发/429 软惩罚/持久化、agents.supply_pool 与壳层接线、会话当轮改派、单一失败→动作矩阵与退避、能力探活冷却、API 端点池 |
| `test_needs_human_actions.py` | 待人工动作契约 |
| `test_paper_datasets.py` | paper 数据集适配器 |
| `test_patch_selfheal.py` | 供应链自愈契约 |
| `test_privacy_scan.py` | 发布卫生扫描：密钥/个人信息/敏感文件命中、占位符放行、证据脱敏、真实仓库干净 |
| `test_process_port.py` | ports.process 跨平台原语：判活、终止子进程、负载形态、磁盘余量 |
| `test_proposal_lineage.py` | 提案血统账幂等 |
| `test_proposal_fidelity.py` | 提案/Finding 字段贯通、治理全局上报、申辩复核、保留键 denylist |
| `test_quad_artifacts.py` | SQLite FTS 工件检索与带审计的 inspect_artifact 逃生舱 |
| `test_quad_cross_deps.py` | Quad 跨父级依赖：已有 Unit 可依赖，祖先/未知/失败/退役拒绝 |
| `test_quad_decomposition.py` | C1 族内 task 分解 / C4 族间树覆盖契约：双轨验收、软提示 warnings、孤儿分支、验收责任、兄弟契约与早发布声明 |
| `test_v678_reuse.py` | v6.78 OTel gen_ai 导出/registry+probe 接线 |
| `test_v679_closure.py` | 探索者模型 analyzer 降级防伪造、MCP 工具注入审计、校准有界调阈回滚、install opt-in/config validate |
| `test_v680_human.py` | needs-human 编号动作 resolve/snooze/retry、隔离一键恢复幂等、人工审计账 |
| `test_v680_obslog.py` | 结构化 JSON 日志脱敏/级别、进程内计数器与 Prometheus 导出、接线事件 |
| `test_v683_portability.py` | per-Unit CLI 混用真接线（manifest/零配置发现/fallback 降级）、网关带鉴权 probe、bootstrap 不覆盖、MCP env 隔离、ApiAgent 参数协商 |
| `test_mcp_client.py` | MCP stdio JSON-RPC client（initialize/list/call/超时/结构化错误） |
| `test_checker_independence.py` | checker 独立家族默认要求/单家族降级阈值/evidence 降级 |
| `test_v677_enterprise.py` | v6.77 终态结构锁/坏Unit隔离/状态校验 |
| `test_v676_portable.py` | v6.76 agent 注册表/每Unit路由/外部网关 |
| `test_v675_reuse.py` | v6.75 进展账本停滞/提议新颖性/认知类型 |
| `test_v273_calibration.py` | v6.73 转录脱敏/attempt 校准 |
| `test_v272_system.py` | v6.72 沙箱网络策略/端口指纹失效 |
| `test_v271_investigation.py` | v6.71 规划调查回路 |
| `test_v269_reliability.py` | v6.69 outbox 守卫、legacy drain、入口清单、模型 provenance |
| `test_v268_strategy.py` | v6.68 attempt 策略阶梯、capture 敏感路径拒绝、bench command adapter |
| `test_event_envelope.py` | F3 统一事件信封（`store/event_envelope.py`）：topic/unit append_event 双写 sidecar（legacy 原样不改、字段齐/seq 连续/失败不连累 legacy）、投影读（envelope→legacy 回退 partial/seq 补号）、diagnose lag/seq 核对 |
| `test_v267_envelope.py` | v6.67 子树预算配额/软降级、macro budget_share、规划证据包边界 |
| `test_hardening_v266.py` | v6.66 安全/能力硬化：verify 沙箱 env/.git、冻结 fail-closed、委派 signals/写集前缀、typed port、checker confidence、attempt ledger、Quad/single 基准骨架 |
| `test_holdout_panel.py` | 生成式 holdout 隔离/降级与双裁判 panel 按需触发 |
| `test_reconciliation_partial.py` | 预测 vs 实际对账（去重/不双计/n<20 不调权重）与 partial_delivery 结构化降级（无处置硬拦、degraded 标注） |
| `test_surgery_wiring.py` | 树手术 store 执行（rebalance/prune journal+CAS+幂等、自动调剂防重复）与第二候选生成（透镜/评分/成本封顶/防重烧） |
| `test_tree_surgery_scoring.py` | 树手术纯函数（rebalance 守恒/终态冻结、真 prune 不伤兄弟、份额失衡）与多候选计划评分（硬问题淘汰、接地防刷分） |
| `test_capability_ceiling.py` | 能力上限线：计量缝未知不免费、接地信号压自报、份额真分配、校准词表/成本护栏、bench 预算执法与 claim 门槛、S1 基线臂与 passed 主指标 |
| `test_quad_delegation.py` | 自适应委派经济学、动态单子节点委派与父级恢复、探索后 replan、typed spec/handoff、预算预留、失败子隔离/替代重试、验绿才合入 |
| `test_security_interaction_closure.py` | 交互安全闭环：原生 tool_calls 过审批、A2A origin/https/元数据绑定、委派总 deadline 与 input-required 转 gate、迟批 allow 原子消费、deny 负缓存、needs-human 直达 gate |
| `test_prompt_pack.py` | 能力感知提示词文件包：角色能力探测与环境覆盖、短提示词 + TASK.md/反馈/可见性/召回文件、内联回退、继承上下文去重截断、evidence 紧凑 JSON 与 Unit 树紧凑文本、角色模板收敛 |
| `test_prompt_eval.py` | prompt-eval 装置回归：四份 checker schema 副本一致性闸与负向自测、阈值口径写进裁判提示词、unresolved/uncertainties 归一合并、defect_anchors 路径级位置校验、golden 案例基线 |
| `test_quad_escalation.py` | Quad 升级/重开负向闸 |
| `test_quad_kernel_v2.py` | Quad 拆桥收口：quad_* 模块独立进程导入、QuadHooks monkeypatch 兼容、C4 写集严格收缩（前置调研+单一构建收口放行）、跨 build 契约消费需 u0_contracts 或 READY exports、纯 depends_on 顺序链放行、三区写集边界、重试裂变追加建子 |
| `test_quad_targeted_rework.py` | 任意层严格逐层 reject_child（禁止跨层穿透）、影响闭包、原子/幂等重开、崩溃恢复、旧证据失效与调度 |
| `test_quad_intervention.py` | Quad 干预安全点/归档/级联、树外 Topic Manager 治理指令、ContractCR 协商与契约级早发布 |
| `test_quad_sandbox.py` | Quad OS 隔离 fail-closed、strict 最小可见真实文件系统边界 |
| `test_quad_unit.py` | Quad 九态/CAS/依赖/C1/C2/E1/C3/C4/F1/共享工作区/动态预算/direct 快车道/反向整合动态生成/乐观并发/损坏计划与决策恢复/已建子树恢复/Macro 执行后不改树 |
| `test_quad_drafts.py` | Quad 控制台真实 JS 函数：草稿/选区/焦点/滚动、Unit 隔离与发送清理 |
| `test_react_baseline.py` | 单 agent 外部基线 |
| `test_review_effort.py` | 评审投入测量 |
| `test_review_loop.py` | 生产⇄审查⇄返工环 |
| `test_request_delivery_concurrency.py` | 配额原子性、请求身份、旧 marker/reply_to、终态新请求、并发回执租约 fencing 与坏行恢复 |
| `test_role_dispatch.py` | 角色派活闭合性 |
| `test_route_parallel.py` | 利用率闸驱动并行路由 |
| `test_sandbox_claim.py` | 沙箱声明内核核验、默认拒绝最小可见（verify/strict）、工具链闭包与降级事件 |
| `test_sandbox_interp.py` | 沙箱解释器兼容 |
| `test_secrets_partition.py` | 敏感文件分区：config.secret 优先级、权限体检、沙箱遮罩参数 |
| `test_session_failover.py` | 会话级模型故障转移 |
| `test_skills_audit.py` | skill 资产盘点 |
| `test_store_handoff.py` | 交接包存储层 |
| `test_supply.py` | 模型供给自优化 |
| `test_swarm_drivers.py` | Orca 可选 driver 契约（假 CLI）+ scripted 脚本驱动 |
| `test_swarm_guardrails_flows.py` | guardrails tripwire/fail-closed + 通信权限矩阵/群地址 |
| `test_swarm_panel_json.py` | JSON 抽取收敛回归 + checker 面板三拓扑 + Agents SDK driver 映射 |
| `test_swarm_ast_executor.py` | AST 白名单执行器 vendoring（非安全边界、opt-in 闸） |
| `test_swarm_session_card.py` | Session 四方法协议+完整性 + A2A agent card 投影 |
| `test_swarm_wiring.py` | flows 接 queue / guardrails 接 session 的开关与负向 |
| `test_swarm_handoff_filter.py` | handoff 类型化载荷/双 ID 恰好一次/上下文裁剪留痕 |
| `test_swarm_panel_wiring.py` | checker 面板开关/预算/家族排除/账本留痕 |
| `test_swarm_serde_schema.py` | serde 类型白名单 + schema 子集扩展 + 配置 schema 路径 |
| `test_swarm_handoff_wiring.py` | handoff payload 投影/父级裁剪开关/Orca 去重 |
| `test_swarm_session_card_wiring.py` | agent-card well-known 路由 + session_items 驱动包装 |
| `test_swarm_decision_gate.py` | decision gate 阻塞-裁决/escalation 分级/超时策略 |
| `test_swarm_otel_pipeline.py` | OTel 可选真管线/span 五类映射/降级 |
| `test_swarm_triggers.py` | 多触发源归一化/幂等/签名 fail-closed |
| `test_swarm_decision_gate_wiring.py` | gate 接 quad_runner 安全点/Orca escalation 建 gate |
| `test_swarm_otel_topology.py` | OTel 关闭导出 hook + 拓扑投影往返 |
| `test_swarm_triggers_wiring.py` | webhook 路由/巡检泵/定时文件派发 |
| `test_swarm_console_views.py` | 控制台 swarm 只读投影（拓扑/gate/分歧/触发源） |
| `test_swarm_cron.py` | 五字段 cron 求值器 + pump cron 派发 |
| `test_swarm_panel_f1.py` | F1 面板双路径 + 预算信封记账 |
| `test_swarm_input_guardrail.py` | CLI input 预筛 + report_failure 脱敏 |
| `test_swarm_serde_store.py` | store 三面 typed 迁移/坏账 fail-closed |
| `test_swarm_session_replay.py` | session 回放 opt-in/额度裁剪/预筛留痕 |
| `test_swarm_ast_fallback.py` | AST 降级层双键 opt-in/required 永不降级 |
| `test_swarm_policy_redact.py` | policy.fail 落账脱敏全覆盖 |
| `test_swarm_serde_store2.py` | store 剩余五面 typed 迁移 |
| `test_swarm_orca_approve.py` | Orca approve/deny/reply 回推（默认关） |
| `test_swarm_serde_outbox.py` | 审批包队列 typed 迁移/坏包隔离 |
| `test_swarm_otel_console.py` | OTel hook 注册 dashboard 关闭路径 |
| `test_swarm_token_count.py` | tokenizer 可选适配/字符当量口径 |
| `test_swarm_legacy_ledger.py` | 历史账本旧形状兼容/坏账隔离 |
| `test_swarm_a2a_client.py` | A2A client 拉卡/发任务/归一化 |
| `test_swarm_guardrail_calibration.py` | 预筛校准语料口径/召回误报门槛 |
| `test_trust_boundary.py` | 信任边界负向语料（脱敏/env/MCP 分级/gate/webhook/push 主体/SSRF） |
| `test_swarm_tool_approval.py` | 工具执行前审批分类/gate 裁决 |
| `test_swarm_a2a_delegate.py` | A2A 远端委派/checker 不直信 |
| `test_swarm_tool_approval_cli.py` | 工具审批扩 MCP CLI 路径 |
| `test_swarm_console_views2.py` | 控制台投影扩面 tool-approval/A2A/guardrail |
| `test_swarm_flows_subjects.py` | 通信矩阵新主体 a2a/trigger/tool-approval |
| `test_swarm_a2a_stream.py` | A2A SSE 流式客户端 |
| `test_swarm_subject_adoption.py` | 主体构造器统一标注 |
| `test_swarm_a2a_delegate_stream.py` | A2A 委派流式选项/回退 |
| `test_swarm_tool_policy.py` | 工具审批声明式策略配置 |
| `test_swarm_a2a_push.py` | A2A push 双向/回调账本 |
| `test_swarm_doctor.py` | swarm 面自检开关/配置/依赖 |
| `test_swarm_a2a_push_views.py` | push 回调投影/轮询互斥提示 |
| `test_swarm_doctor_cli.py` | swarm-doctor 薄入口 |
| `test_swarm_a2a_oauth.py` | A2A OAuth2 client-credentials：basic/post、RFC 8414 metadata 发现、显式方法、同源/allowlist 与 fail-closed |
| `test_swarm_agent_card_security.py` | card securitySchemes 声明一致性 |
| `test_swarm_doctor_a2a.py` | doctor A2A/OAuth 面 |
| `test_swarm_agents_sdk2.py` | Agents SDK handoff/guardrail/session/base_url 适配 |
| `test_agents_sdk_real.py` | 真 openai-agents + 本地假上游 opt-in 真跑（五面/base_url/handoff/session） |
| `test_swarm_orca_query.py` | Orca driver 只读查询面 |
| `test_swarm_orca_views.py` | Orca 控制台投影面 |
| `test_swarm_sdk_session_guard.py` | SDK session 双开拦截 |
| `test_swarm_dashboard_views.py` | dashboard swarm 九面渲染 |
| `test_swarm_trigger_signatures.py` | triggers 平台签名变体 |
| `test_swarm_otel_metrics.py` | OTel metrics 面 |
| `test_otel_logs.py` | OTel logs OTLP JSON/账本派生/trace 关联/认证重试/失败不谎报/关闭 marker |
| `test_swarm_trigger_payloads.py` | 平台 payload 归一化 |
| `test_swarm_metrics_production.py` | metrics span 生产面 |
| `test_swarm_slack_config.py` | Slack 受理配置开关 |
| `test_swarm_doctor_triggers.py` | doctor triggers 面 |
| `test_swarm_trigger_events2.py` | Linear/GitHub 事件扩展 |
| `test_swarm_slack_blocks.py` | Slack blocks 富文本提取 |
| `test_swarm_slack_slash.py` | Slack slash command |
| `test_swarm_linear_events2.py` | Linear Cycle/Document 事件 |
| `test_swarm_slack_attachments.py` | Slack attachments 提取 |
| `test_swarm_doctor_triggers2.py` | doctor 事件开关面 |
| `test_swarm_github_events2.py` | GitHub release/discussion 事件 |
| `test_swarm_console_triggers.py` | 控制台 triggers 开关面 |
| `test_swarm_trigger_ledger.py` | triggers 受理账本 |
| `test_swarm_dashboard_ledger.py` | dashboard 账本子面渲染 |
| `test_swarm_trigger_ledger_entry.py` | gateway 入口层账本 |
| `test_swarm_doctor_ledgers.py` | doctor 账本文件面 |
| `test_swarm_ledger_rotation.py` | 账本轮转策略 |
| `test_swarm_dashboard_rotation.py` | dashboard 轮转渲染 |
| `test_swarm_decision_ledger_rotation.py` | decision 账本轮转 |
| `test_swarm_audit_ledger_rotation.py` | 审计账本轮转 |
| `test_swarm_doctor_decision_ledger.py` | doctor decision 账本面 |
| `test_swarm_console_decision.py` | 控制台 decision expired 面 |
| `test_swarm_doctor_audit_ledger.py` | doctor 审计账本面 |
| `test_swarm_doctor_audit_dist.py` | 审计分布计数 |
| `test_swarm_session_ledger.py` | session 上限保护 |
| `test_swarm_console_audit.py` | 控制台审计投影 |
| `test_swarm_doctor_session.py` | doctor session 库面 |
| `test_swarm_audit_who_target.py` | 审计 who/target 分布 |
| `test_swarm_session_eviction_stats.py` | session 淘汰计数持久化 |
| `test_swarm_console_session.py` | 控制台 session 投影 |
| `test_swarm_session_vacuum.py` | session auto_vacuum 迁移 |
| `test_swarm_orca_version.py` | Orca 版本 pin 漂移检测 |
| `test_swarm_sdk_version.py` | Agents SDK 版本兼容矩阵 |
| `test_swarm_console_deps.py` | 控制台依赖投影 |
| `test_swarm_doctor_deps.py` | doctor OTel/tiktoken 依赖面 |
| `test_swarm_doctor_gateway.py` | doctor gateway/magpie 面 |
| `test_swarm_doctor_hermes.py` | doctor Hermes 依赖面 |
| `test_swarm_console_gateway.py` | 控制台 gateway 投影 |
| `test_swarm_console_perf.py` | 控制台逐面耗时隔离 |
| `test_swarm_doctor_perf.py` | doctor 耗时剖面 |
| `test_swarm_console_parallel.py` | 控制台并行投影 |
| `test_swarm_doctor_schema.py` | doctor JSON 契约 |
| `test_swarm_console_schema.py` | overview JSON 契约 |
| `test_swarm_doctor_diff.py` | doctor snapshot diff |
| `test_swarm_console_diff.py` | overview diff |
| `test_swarm_doctor_history.py` | doctor 历史存档 |
| `test_swarm_console_history.py` | 控制台 doctor 历史面 |
| `test_swarm_doctor_trend.py` | doctor 历史趋势 |
| `test_swarm_console_history2.py` | 历史面收敛单一事实源 |
| `test_swarm_doctor_trend_alert.py` | 趋势告警口径 |
| `test_swarm_console_alerts.py` | 控制台告警摘要 |
| `test_swarm_doctor_export.py` | doctor 趋势导出 |
| `test_swarm_console_alert_env.py` | 告警阈值 env |
| `test_swarm_doctor_export_file.py` | 导出原子落文件 |
| `test_swarm_console_export.py` | 控制台导出状态 |
| `test_swarm_doctor_export_rotate.py` | 导出周期轮转 |
| `test_swarm_console_export_bound.py` | 导出扫描有界化 |
| `test_swarm_doctor_export_stdout.py` | 导出 stdout 开关 |
| `test_swarm_console_export_env.py` | 扫描上限 env |
| `test_swarm_doctor_cli_audit.py` | doctor CLI 参数审计 |
| `test_swarm_panel_ledger.py` | 面板账本投影 |
| `test_swarm_topology_check.py` | 拓扑校验扩面 |
| `test_swarm_guardrail_ledger.py` | guardrail 账本汇总 |
| `test_swarm_handoff_ledger.py` | handoff 账本投影 |
| `test_swarm_comm_denial_ledger.py` | 通信拒绝真账本 |
| `test_swarm_guardrail_adjudicate.py` | guardrail 裁决回写 |
| `test_swarm_denial_trend.py` | 拒绝趋势告警 |
| `test_swarm_guardrail_adjudicate_batch.py` | 裁决批量面 |
| `test_system_manager.py` | 系统 Manager 有界策略 |
| `test_time_budget.py` | 时间预算进提示词 |
| `test_token_budget.py` | token 预算单一事实源、EMPTY/TRUNCATED 区分、有界升/降档重试、驱动空响应如实上报 |
| `test_platform_resources.py` | Windows/Linux/macOS 资源遥测、unknown 保守降级与统一槽位 |
| `test_topic_tag_callback.py` | TopicTag 回执字段往返 |
| `test_task_brief_delivery.py` | 任务书确定性构建/落盘幂等、交付标准评分卡（sha 篡改/缺节/未评估）、F1 确定性打回不烧模型、结果卡与交付包、CLI brief/result |
| `test_transcripts.py` | 转录只追加/截断/产物哈希/槽位名安全 |
| `test_unit_aggregation.py` | 真实 store/git/files 聚合 |
| `test_unit_ledger.py` | 交付包契约/派工信封/黑板面 |
| `test_unit_state.py` | transition CAS + roster |
| `test_unit_tasks.py` | task DAG 与可选并行 |
| `test_write_set_paths.py` | 文件/目录写集包含、嵌套互斥、提交与聚合路径一致性 |
| `test_version_single_source.py` | 版本单一事实源 |
| `test_entrypoint_cross_platform.py` | Windows 原生入口与 POSIX 入口一致性（路径引号、参数透传、Python 选择；S4b） |
| `test_filelock.py` | `ports.filelock` 跨平台真实多进程锁行为（Windows 进程级强制锁与 POSIX flock 差异） |
| `test_liveness_cross_platform.py` | `runtime.liveness` 跨平台判活/进程树终止/超时收口/RSS 容错（POSIX 真机，Windows 由 CI 覆盖） |
| `test_priv_cross_platform.py` | 特权动作层三平台能力边界（S4b） |
| `test_quad_common_pid.py` | `quad_common` pid 判活/启动令牌/预留过期保守策略，含非 POSIX 一律返回 True 的误判回归（S4a） |
| `test_sandbox_macos.py` | macOS Seatbelt 真机负向：越界读/写拒绝、`allow_network=False` 禁外连与回环、env 白名单不泄漏、wd 读写与 read_only 不可写、HOME 兄弟目录不可枚举、overlay 只读降级与 hide 拒绝（S1） |
| `test_sandbox_policy.py` | `sandbox_policy` 三平台 `auto/required/off` 与未知平台 fail-closed；`is_isolated_note` 统一识别 bwrap/Seatbelt/AppContainer 隔离注记（S1） |
| `test_sandbox_windows.py` | Windows AppContainer 沙箱纯函数/规格测试；Win32 真机负向由 Windows CI 覆盖（S2） |
| `test_services.py` | 跨平台服务抽象：生成 plist/XML、CSV 与 launchctl/systemd 输出解析 |
| `test_services_migration.py` | S3b 服务调用面迁移回归 |

| `test_session_live.py` | 会话实时状态层：账本折叠/token 隔离/终态防复活/心跳判活、语义状态优先与截断耗时反推、流式活跃度上报与停滞看门狗、整组杀进程树、标准 hook 上报器、hook 安装保留他人条目、会话级看门狗与重试换 token 隔离、外部驱动账本/异常收口、控制台 live_agents 实时/心跳超时状态覆盖 |
| `test_coverage_gate.py` | 覆盖率棘轮闸门 `scripts/coverage-gate.py`：coverage JSON 只汇总 `src/agent_stack` / 路径归一 / 坏输入 fail-closed；棘轮低于基线必红（含临界边界）、基线 null 仅报告、`--update-baseline` 向下取整且默认拒绝下调（`--allow-decrease` 才允许）；coveragerc/sitecustomize 生成、缺 coverage 退出 2、`--from-json` CLI 契约；迷你仓库 + coverage 协议替身端到端验证 run-local 仅在显式采样时透传 `COVERAGE_PROCESS_START`/引导目录、combine 失败 fail-closed |
| `test_method_pack.py` | 方法包：同错成闸候选队列（去重/折叠/审批/跨 Topic 缺陷扫描）、lessons action=check/rule/drop、决策账本白名单派生与幂等写盘、验证技能脚手架与结构校验、技能引用完整性闸 |
| `test_property_invariants.py` | 核心不变量属性测试（纯 stdlib + 固定种子）：三轴合法状态与迁移闭包/可达终态、预算份额≤0.85 随机分布、随机 DAG 无环 + 反向边必成环 |
| `test_arena.py` | Arena 实验（非生产主路；生产默认 k=1 硬锁）：显式实验开关 + K 门槛（角色/验证命令/非空洞/上限）、盲测匿名视图与随机顺序、执行过滤+最小改动选择、Quad task 级 K 候选接线（隔离树清理、全失败不硬选、事件与 arena 账本） |
| `test_aci_tools.py` | 现代 ACI 工具引擎：edit_file 唯一命中/行号定位/原子写与 py/json 语法预检拒写、read_file 分页带行号（原生 Schema 含 start_line/end_line）与 outline_file 签名起止行（Python AST + 7 语言 RepoMap 符号大纲）、search_code 跳过噪声目录与上下文/越界敏感过滤、depth_tier 动态步数预算（请求级 difficulty 动态启用）与连续 3 次相同失败调用纠偏注入 |
| `test_checkpoint_and_profile.py` | 长任务检查点与沙箱足迹：超时脏工作区快照到 refs/quad/checkpoints 与过滤垃圾/悬空软链（无软链权限平台优雅降级断言）、重试挂载恢复与第 3 次方向性放弃拒挂、latest 软链失败降级文本指针与 Windows 盘符路径还原、DriverSandboxProfile 校验 read_only_libexec/动态库闭包/scoped_cache_dirs 可写缓存挂载与 driver profile 只读预检并拒绝敏感凭据目录 |
| `test_multilang_repomap.py` | 多语言 RepoMap：Python ast 与 TS/JS/Go/Rust/C/C++ 词法剥离后导入边与符号骨架、按入度 Top-K、planner_evidence 混合栈接线（多语言 links/hubs 接入 grounded_signals 耦合/shared_state）与纯 Python 输出逐字向后兼容、共享工作区写集受限断点恢复与 [CHECKPOINT_RESUMED] 续做摘要/超时收敛提醒 |
| `test_learned_gates.py` | 声明式学习闸门：四算子 forbid_ast_call/forbid_import_prefix/forbid_token_regex/require_ast_call_with 无 eval/exec、规则校验、候选双盲验真与批准幂等挂载、入队自动双盲验真（故障正例推导 + 现役源码 0 误报，误报硬拒）、rule_spec 模式提炼与 lessons 透传、lint 加载与修复指引输出 |
| `test_two_phase_brief.py` | 两阶段根级合同：needs_root_recon 重型模糊判据、build_brief 默认 committed 向后兼容、commit_recon_brief 保真与强校验、freeze_provisional_brief 唯一一次单向升格与 topic.brief.committed 审计、根级 holdout 暂缓与 direct→standard 升级 |
| `test_verify_rebind.py` | 探索后验证命令确定性重绑：env 前缀跳过与首可执行 token 替换、workspace/tool_hints/shutil.which 可达性、参数与管道断言 100% 保真、幂等与 unit.verify.rebound 事件、根级合同固化与 holdout 补调接线 |
| `test_ring1_policy_rsi.py` | Ring 0 / Ring 1 权限圈与 Dream-RSI 0-Token 重放晋升门：冻结区与外拓轨物理拒止、旋钮合法域与 L0 ≤3 键稀疏槽位及归一化守恒、replay_world_pool 拒止/放行与 ring1_guarded 风险等级、缺省权重逐位一致 |
| `test_foundation_pack.py` | `.foundation/` 递归厚地基协议：四件套布局（INDEX/ARCHITECTURE/refs/benchmarks/manifest）、源/许可证兼容与 SHA256 登记、INDEX 路径导航有界不倾倒源码、子地基无冲突归集与冲突不静默覆盖、基准锁定与写集门禁物理拦截修改删除并回滚、认知饱和动态判据（架构/可运行基准/连续低边际增益收敛） |
| `test_velocity_control.py` | 进展斜率控制器与高杠杆动态路由：符号级/错误面/产物客观进展斜率、正斜率弹性续供突破固定步数、连续零增益（指纹重复/无效工具调用）熔断 halt_and_escalate、杠杆×不确定性连续路由（根级熔炼/核心契约 vs 叶子经济档）、动态升级决策保留白名单与 Topic 级 ≤5% 硬帽、aci_tools 接线向后兼容；真链路接线覆盖 task 返工重复指纹与 `_reject` 升级持久化 velocity 上下文（含指纹校验）、`api_agent` 工具步正斜率弹性续步 |
| `test_context_progressive.py` | 窗口自适应渐进披露：adaptive_tier_caps 随 64k/128k/200k/1M 窗口单调伸缩与显式 caps 原样保留、assemble_visibility 生产默认按窗口自适应而显式 max_chars 保持旧上限、`.foundation/INDEX.md` 轻量导航自动挂载（文件包与指针/内联第一层，不内联 refs 正文）、`_visibility` 渲染上限默认按窗口伸缩且显式 limit 兼容、`quad_runner_planning` 文件/内联模式显式收到真实 `<topic>/workspace`、explorer/executor 角色元原则升级 |
