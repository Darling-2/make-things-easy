# AGENTS.md — 给冷启动 AI agent 的单一入口

> 你是来理解或修改这个仓库的 agent。**先读完本页，再决定要不要打开别的文件。**
> 本页是地图不是副本：细节一律指向权威文件，两处不一致时以代码和闸门输出为准。
> 人类用户入口是 [README.md](README.md)；文档总索引是 [docs/README.md](docs/README.md)。

## 1. 这是什么（30 秒）

面向 Linux / macOS / Windows（三平台原生 OS 沙箱、原生用户服务、原生进程/判活/文件锁/资源指标；
Linux 另含 Raspberry Pi 模板）的**递归单元式多智能体交付系统**
（agent-stack v6.87.0）。`sandbox: auto` 在三平台都要求各自原生沙箱，缺后端即 fail-closed，
不静默降级为无沙箱执行。
一条目标进入系统后成为 Topic，由根 Unit 先探索、再决定拆分；子 Unit 递归执行，
所有 Unit 共用**一个项目级隔离工作区**，逐层过 C1/C2/E1/C3/C4 检查并向上汇总，
根节点在提交给用户前做一次 F1 终审后关闭。
Quad 是唯一引擎（`unit.intake_cutover=true`）；legacy topic 明确拒绝不假装执行。legacy unit 引擎/经典 pipeline 退役模块已物理删除（清单见 `scripts/arch-map.py::RETIRED_LEGACY_MODULES`，历史见 `git log --diff-filter=D`），不属于活跃链路。

**系统经由“壳”使用 agent**（`agents/shell.py`）：默认壳是 CLI（Hermes /
argv 模板，行为与旧版一致）；壳里可以换成 `http`（任意 HTTP agent）、
`mailbox`（系统外文件信箱）或 `api`（默认 agent 包住模型 API）。
壳的选择结果写进日志与转录，换 agent/API 不改流程。每轮提示词、输出、
用量与产物都会写进 `store/transcripts`，不依赖某一运行时的会话数据库。

三条不变量（违反即 bug，不是"风格问题"）：

1. **生产与判断分离**：检查者由控制面调用，生产者不能给自己派审查；standard/full 默认要求跨模型家族盲审，单家族明确降级并提高阈值。
2. **程序负责落权**：验收命令、状态转移、提交/合并、交付收口由控制面执行；模型自报"完成"不算证据。
3. **失败不是成功**：有界救援/重试/重规划后仍无进展 → 隔离归档，不伪造交付；读不到的数写 `null` 不写 `0`。

## 2. 心智模型（1 分钟）

```
src/agent_stack/           ← 主体。依赖只能向下，AST 锁死（scripts/arch-map.py --check）
  contracts/   数据形状（Topic/QuadUnit/Verdict/Defect…），零依赖
  ports/       IO 边界：exec/state/clock/session/filelock，唯一副作用收口
  runtime/     沙箱(bwrap/Seatbelt/AppContainer+Job Object)、特权、容量、平台资源指标、会话判活、优雅停止
  gateways/    model(选模/额度/计量) · message(agent 间队列) · external(外部提交与投影)
  agents/      一角色一文件，不知道流程；shell.py 是执行壳，drivers/ 是壳内后端
  flow/        编排：quad_runner（唯一引擎）、C1/C2/E1/C3/C4/F1、升级/干预、交付、自主、兼容
  apps/        控制台数据层（只读）
  ops/         引擎判定、租约、节律、审计、文档/卫生检查
  store/       topic / quad unit / handoff / delivery-outbox / transcripts 持久化
  limits.py    面板旋钮的合法域（config/limits.json 是值）
```

- **角色**：`AgentRole` 枚举是历史词表；当前可派工作流角色只有
  `explorer / planner / executor / assembler`（`flow/roles.py::_RUNNABLE`）。
  `checker` 由控制面调用，`manager` 做巡检/提议，`handoff` 是程序化交接机制，
  `scribe` 已并入 assembler。流程里不出现 `if role == ...`——"谁来做"是数据字段。
- **Topic**：`received → tagged → running → closed / failed`（+ paused / quarantined）。
  Quad Topic 带 `engine_version=quad_step_v1`、`unit_id=根 Unit`、`root_topic_id`、
  `unit_kind=container`、`total_units`、`terminal_outcome`。
- **Unit 九态**：`INIT → MICRO_PLANNING → EXPLORING → AGGREGATING →
  MACRO_PLANNING → EXECUTING → WAITING_CHILDREN → COMPLETED / FAILED`。
  C1 微观计划（正向允许只规划 explorer；父级反向整合 executor 在子 Unit 交付后按
  真实产出动态生成）；C2 只判**前期探索**；E1 判执行产物；C3 聚合；C4 只判
  “继续拆/转执行/收尾”；F1 是**根节点交付前唯一一次独立终审**。`QuadUnit.execution_mode`
  支持 `direct`（单会话探+写+自测，跳过 C2/C3 冗余审查，但必须有可执行
  `verify_commands`；rubric-only 自动升 `standard`）/`standard`/`full`。默认 solo：
  只有并行、上下文隔离或风险隔离收益超过协调成本才拆。执行期 lead executor 可用
  `DELEGATION_JSON` 动态追加子 Unit（允许单子节点、每波 ≤6、每 Unit ≤3 波），
  父级等待后恢复原任务整合；探索声明 `unknowns` 或输出 `PLAN_CHANGE:` 时，
  executor 计划必须先经证据 confirm/revise。`QuadUnit.spec/handoff` 是一等
  工作契约与交接（deliverable/acceptance/interface/budget/risk/ports；
  decisions/assumptions/risks/open_questions/evidence），不再只藏在自由文本里；
  C1/C4 的字段长度与 `serial_reason`/`parallel_reason` 为软提示 warnings，不打回重写；
  代码/工程类走 `verify_commands`，调研/设计/文档类走结构化 `rubric`。失败/返工有
  结构化缺陷与轮次上限；任意层父级通过 `quad_rework.reject_child` 严格逐层打回
  **直接子节点**（禁止跨层穿透，深层目标逐层传导），同指纹/超次触顶时安全点暂停并
  唤醒树外 Topic Manager（连续两次相同 `error_fingerprint` 即软挂起分支），不直接判整棵树死刑。
- **隔离与并行**：一个 Topic 一个项目级工作区（`<topics>/<topic>/workspace`）。
  同阶段无依赖 task **默认并行**（真实并发度由 capacity 准入控制）；写集 `write_set`
  降级为**软分工建议**，并行波内每个 task 使用轻量临时 worktree/分支乐观并发；
  隔离改动**验绿才合入**共享主线，验收失败不污染兄弟分支。合并阶段先确定性
  git merge，无冲突直接过并记录真实变更清单，真撞车由单元内汇总 Agent 解决。
  子 Unit 失败先局部隔离：健康兄弟继续，父级拿到 `partial_delivery` 后必须
  换策略重试（`replaces_unit_id` 替代退役旧分支）或显式降级（输出写
  `PARTIAL_DISPOSITION_JSON:` 或 `python -m agent_stack.flow.partial_delivery`
  落 degraded/pruned/replaced_by），不能藏失败。
  不同 Topic 有独立工作区和锁目录，互不影响。规划/审查等 read-only 阶段始终可并行。
- **可见性与契约**：Unit 目录三分区 `private/`（永不对外）、`forward_out/`（summary +
  details）、`reverse_out/`（manifest + artifacts），父节点持有 `contracts/` 兄弟接口契约；
  `context_budget` 按当前模型窗口动态比例装配三层递进摄入（Tier 1 常驻摘要/契约、Tier 2
  强相关文件推荐清单、Tier 3 全树只读可寻址 + 全局 FTS5 `search_archive` 与带审计的
  `inspect_artifact` 逃生舱），硬编码 2400 已废弃。ContractCR 正向协商上限 2 轮，
  升级到 v2 只精准刷新绑定旧版本的受影响分支；跨深度依赖支持 LCA 的
  `contracts/exports/<key>` 契约级提前发布（READY 即可提前消费）。
- **动态预算**：`unit.dynamic_budget=true` 时 `max_total_units=0` 由 Topic 的真实
  calls/tokens/时长推导；`max_depth=0` 不设固定树深。Macro 拆分要求至少 2 个
  可独立交付的子目标；执行期动态委派允许剥离 1 个可隔离子问题。Planner 可见
  预算信封与确定性证据包（工作区索引/测试/兄弟 spec/失败史），子 Unit `budget_share`
  合计 ≤0.85 并下沉为子树 calls/tokens/时长配额，达软上限禁止新委派，父级保留 ≥15%。
  就绪队列按下游解锁数、阶段、深度与创建序排序，不再纯前序。父等子、子等叔、
  叔等父都是等待边，创建时检查隐式环。
- **并发统一准入**：多 Topic / 同 Topic 多 Unit / 同 Unit 多 task 三层都问
  `runtime/capacity.system_slots`，最小占用单位是 agent 会话。设计上限 =
  `concurrency.system_budget_mb`（默认 4GB）÷ **实测会话峰值**（`admission`
  的 VmHWM EMA，取最重角色；`concurrency.session_mb` 0=自动，>0 才人工覆盖）；
  没有实测样本时先放 1 路取样。设备更紧时按“可用内存 - 300MB 保留线”的 75%
  收紧（可用 2GB → 最多约 1.3GB，不是硬塞 4GB）。MemAvailable ≤300MB、
  API 饱和、CPU ≥90% 时**不再新增**，已有会话继续；槽位释放按优先级发：
  同 Unit task > 同 Topic Unit > 其他 Topic。
  `session_budget` / `acquire_session_slot` 是原子执行点。
- **依赖**：`depends_on` 可引用本 Topic 已存在的 Unit（跨父级）；未知 ID、祖先、
  失败/退役 Unit、自依赖与环全部 fail-closed。跨深度依赖可配合 `contracts/exports`
  做契约级提前发布：承诺接口验绿即 READY，消费分支不必死等整棵子树。
- **树外治理**：Quad 失败升级/契约僵局/打回触顶路由给树外 Topic Manager
  （`flow/quad_governance.py` + `agents/manager.py`），经 `quad_intervention` 安全点
  指令队列自动执行 `inject_directive` / `prune_and_replan` / `force_split` / `force_merge` /
  `arbitrate_contract`；仅无解或全局预算熔断时停机上报。
- **交付**：根 Unit 终态时 `deliverables.collect` 收口到 `~/deliverables/<topic>/`，
  从各 Unit 的 `phase3_aggregated/manifest.json` 收产物到 `files/units/<unit_id>/...`；
  外部来源同时写 `delivery-outbox`，按 `reply_to` 供原会话取回。

## 3. 冷启动阅读路径（按需，不要全读）

| 顺序 | 读什么 | 为什么 |
|---|---|---|
| 1 | 本页 | 地图 + 规矩 |
| 2 | [docs/ARCHITECTURE_ZH.md](docs/ARCHITECTURE_ZH.md) | 现状架构、执行时序、依赖/并行、数据位置、已知限制 |
| 3 | [docs/ARCHITECTURE-MAP.md](docs/ARCHITECTURE-MAP.md) | 域、模块归属、依赖方向、新代码放哪里 |
| 4 | [docs/BEGINNER_GUIDE_ZH.md](docs/BEGINNER_GUIDE_ZH.md) | 一条消息从进入系统到结果返回的完整流程 |
| 5 | [docs/EXTERNAL-HERMES-GUIDE.md](docs/EXTERNAL-HERMES-GUIDE.md) | 外部 Hermes 如何提交、取拓扑、取回执 |
| 6 | [docs/AGENT-ADAPTER.md](docs/AGENT-ADAPTER.md) | 任何 CLI/HTTP/系统外 agent 如何接入；转录与产物落哪 |
| 7 | [docs/STATUS_ZH.md](docs/STATUS_ZH.md)、[docs/ROADMAP_ZH.md](docs/ROADMAP_ZH.md)（历史审计快照见 `docs/AUDIT_FINDINGS_ZH.md`，不作为现状依据） | 当前验证状态、已知限制与后续优先级 |

## 4. 找什么去哪（问题 → 权威位置）

| 你要找 | 去哪 |
|---|---|
| 入口路由（Quad / 旧引擎） | `flow/intake.py`、`flow/engine_router.py` |
| 任务书（模糊目标 → 可验收交付合同） | `contracts/brief.py`、`flow/task_brief.py`（`brief.json` / `BRIEF.md`） |
| 交付标准评分卡 / 结果卡（F1 确定性闸） | `flow/delivery_standard.py`（`delivery_scorecard.json` / `RESULT.md`） |
| 用户结果入口 | `scripts/flow.py`（`result` / `brief`）、`bin/agent-stack`（`result` / `brief`）、`apps/console.py` |
| Quad 主循环 / C1/C2/E1/C3/C4/F1 | `flow/quad_runner.py` |
| 拆分契约（purpose/deliverable/aspects/并行理由） | `flow/quad_decomposition.py` |
| 自适应委派经济学 / 动态委派协议 | `flow/quad_delegation.py` |
| typed Unit spec / handoff / port | `contracts/unit_spec.py`、`contracts/port.py`、`flow/quad_handoff.py` |
| attempt 校准账本 / 同预算基准 | `flow/attempt_ledger.py`、`scripts/quad-bench.py` |
| 子树预算配额 / 规划证据包 / 策略阶梯 | `flow/budget_envelope.py`、`flow/planner_evidence.py`、`flow/planner_investigation.py`、`flow/attempt_strategy.py`、`flow/progress_ledger.py` |
| Unit 树深度审计与改造边界 | `docs/UNIT_TREE_REDESIGN_ZH.md`、`docs/adr/0005-adaptive-unit-delegation.md` |
| 项目级工作区 / 写集锁 | `flow/workspace.py` |
| 统一并发准入（CPU/内存/API/系统上限） | `runtime/capacity.py` |
| Unit 状态机 / 子节点创建 / 依赖校验 | `store/quad.py`、`contracts/unit.py` |
| 升级、失败重开、缺陷路由 | `flow/quad_escalation.py` |
| 人工介入 / 暂停 / 急停 | `flow/quad_intervention.py`、`flow/intervention.py` |
| 递归上下文 / 工件检索 | `flow/quad_artifacts.py`、`flow/context_budget.py` |
| 交付包收集 / 回执投递 | `flow/deliverables.py`、`flow/delivery_dispatch.py`、`store/delivery_outbox.py` |
| 执行壳 / 壳内 agent 与 API | `agents/shell.py`、`agents/drivers/`、`config/agents.example.json` |
| 对话与产物转录 | `store/transcripts.py`（`<topic>/transcripts`、`<topic>/captures`） |
| HTTP 接口 / 系统外信箱 | `scripts/agent-gateway.py`（:9300）、`scripts/agent-inbox.py` |
| 外部提交 / 拓扑投影 | `gateways/external/`、`plugins/agent_stack/` |
| CLI 引擎模板 / 沙箱策略 | `core/execution.py`、`core/sandbox_policy.py`、`config/runtime.json` |
| 控制台 | `apps/console.py` + `dashboard/console.html`（HTTP 服务 `scripts/agent-dashboard.py`，端口 9200） |
| 桌面工作台（Electron 渲染层 / smoke） | `desktop/`（`renderer/views/`、`components/session-card.js`、`scripts/smoke.mjs`） |
| Agent 简报人话渲染 / 会话卡片投影 | `flow/agent_brief.py`、`apps/console_sessions.py`、`flow/prompt_pack.py` |
| 模型选模 / 额度 / 计量 | `gateways/model/policy.py`、`rateplan.py`、`usage.py`；账本 `~/.hermes/state/llm/calls*.jsonl` |
| 自主探索 / 管理者 | `flow/autonomy.py`、`scripts/autonomy.py`、`scripts/manager.py` |
| 面板旋钮合法域 | `limits.py`（范围）+ `config/limits.json`（当前值） |
| 数据写在哪个文件 | `docs/ARCHITECTURE_ZH.md`；仓库里不存运行状态 |
| 当前测试清单 | `docs/TESTING-INVENTORY.md`、`docs/ARCHITECTURE_ZH.md §14.1` |

## 5. 现役 vs 历史（最容易误判的地方）

- **`scripts/` 不是废弃目录**。现役入口包括 `flow.py`、`autonomy.py`、
  `agent-dashboard.py`、`agent-bridge.py`、`supervisor.py`、`bin/agent-stack` 等。
  `sandbox.py`/`priv.py` 等是兼容薄壳，实现在 `src/`；删前必须 grep 全仓引用。
- **历史快照**：仓库外的旧发布副本、运行快照、设计草稿和 patch/staging 工作区
  只用于对照，不是当前源码；不要用其中的旧副本覆盖本仓库。当前源码与版本以
  本仓库的 `pyproject.toml` 和 `docs/ARCHITECTURE_ZH.md` 为准。
- **`config/model-*.json` 的 git dirty 是运行时数据**：`scripts/model-supply-sync.py`
  定期重建学习结果，不是谁的未提交工作。
- **发布包是脱敏包**：不包含模型密钥、Pi 运行数据、个人 Hermes profile。
  真实配置必须按 `config/README.md` 在目标机器重建。

## 6. 运行时事实

- 用户服务由 `ops/services.py` 统一管理：Linux `systemd --user`
  （`agent-flow` 唯一推进器、`agent-autonomy`、`agent-supervisor`、
  `agent-dashboard` :9200、`agent-bridge.path/service` 等），macOS launchd
  LaunchAgent（自动生成 plist + `launchctl bootstrap/bootout/kickstart`），
  Windows Task Scheduler 用户任务（生成 XML + `schtasks` + `service_runner`）。
  服务状态/MainPID/失败单元都读各平台真实结果，查询失败是 unknown 不伪 0；
  "谁是司机"的唯一判定在 `ops/engine.py`，CLI 只问不决定。
- 数据根：`~/topics/`（项目，内含 `transcripts/` 与 `captures/`）、
  `~/life/`（子系统状态）、`~/builder/worktrees/`（工作树）、
  `~/deliverables/`（交付）、`~/delivery-outbox/`（外部回执）、
  `~/agent-stack-mailbox/`（外部 agent 信箱）、`~/epics/`。
  **仓库里不存运行状态。**
- 外部接口：`python3 scripts/agent-gateway.py --port 9300 --token <T>`；
  默认只绑回环。沙箱策略 `config/runtime.json::sandbox`（auto/required/off）：
  `auto` 在三平台都要求各自原生沙箱（Linux bubblewrap、macOS Seatbelt、
  Windows AppContainer + Job Object），后端不可用/构造失败即 fail-closed；
  `off` 才是显式关闭并留痕。 macOS overlay 会话在无原生 overlay 挂载时显式
  只读降级并记事件（`AGENT_STACK_REQUIRE_OVERLAY_DISCARD=1` 可改为硬失败）；
  `priv-exec` 特权 helper 仅 Linux 可用，macOS/Windows 显式 fail-closed。
- **部署 ≠ 生效**：服务 active 不证明新代码在跑；核对 `agent-stack doctor` 的
  `running_stale` 与重启后的源码哈希。

## 7. 改代码的规矩

1. 优先使用精确编辑；批量脚本化修改必须保证 0 次或 1 次命中，禁止静默改错。
2. 吞异常白名单写在代码行上：`# noqa: swallow（理由）`，不集中放文件。
3. **冻结区**（`config/frozen.json`）是自证与自保支点：评判标准、恢复路径、
   模型层、runtime、invariants 测试等。自主循环永远不许自动落地它们。
4. 测试不测替身（`tests/test-architecture.py` A13）；单测清单 == 磁盘（A14）；
   新闸门要配**负向测试**（故意破坏证明它真的红）。
5. 交付纪律：一批次一个增量提交、**不 push**（人审后放行）；报告区分
   "已实现/已验证"，用 file:line 或命令输出作证；claim 强度不得超过证据。
6. 仓库卫生：实体一个文件夹、周边不留垃圾；废弃文件进归档不原地腐烂。
7. 发布卫生：提交前清理 `__pycache__`/`.pyc`/`.localtest`，不要把运行数据、
   个人配置、聊天记录、密钥带进版本库。

## 8. 验证闸门（改完必跑，全绿才算完）

```bash
python3 tests/run-local.py            # 全量本地回归（汇总行给出 通过/失败/跳过）
python3 scripts/lint.py               # 语法/未定义名/吞异常（标准库实现，无外网依赖）
python3 scripts/docscheck.py          # 文档↔CLI 一致 + 路径存在 + 版本单一事实源
python3 scripts/privacy-scan.py       # 发布卫生：密钥/个人信息/敏感文件名（Git 跟踪文件，0 命中=过）
python3 scripts/arch-map.py --check   # 分层方向/角色覆盖/入口存在（0 项失败=过）
python3 tests/test-architecture.py    # AST 分层锁 + 测试纪律
python3 scripts/entrypoint-check.py   # 入口清单一致
python3 scripts/hygiene.py --summary  # 长期卫生周检（报告型，不拦门）
./bin/agent-stack doctor              # 部署体检（含 running_stale）
cd desktop && node scripts/smoke.mjs  # 桌面 Electron 冒烟（真实主题，写 desktop/.smoke/ 截图）
```

`run-local.py` 在 `config/agents.json` 存在或缺失时均可运行；三平台平台能力都用原生
实现（bwrap/Seatbelt/AppContainer+Job Object、systemd/launchd/Task Scheduler、
flock/LockFileEx、libproc/GetProcessTimes、host_statistics/GMSE），不再按平台关键词
整文件跳过；仅依赖仓库外 Hermes 运行时的测试带明确缺失路径跳过。CI
（`.github/workflows/ci.yml`）在 Linux/macOS/Windows 跑同一套回归与跨平台冒烟。
全绿 ≠ 功能正确：闸门查的是它声明查的东西，先看清检查内容再引用结论。

## 9. 当前主要缺口（最新口径见 docs/STATUS_ZH.md，本节不复制易漂移数字）

- 多目标自由定向返工仍走现有升级（任意层父级 `reject_child` 逐层打回已实现，见 §2）。
- C1/C2/E1/C3/C4/F1 仍共用 checker 接口；测试阶段按用户约定统一路由 doubao，允许同模型在独立上下文检查；
  单家族降级事件与更高阈值（0.75）保留，跨家族盲审能力保留配置等待未来恢复。
- `write_set` 是提交/合并闸，不是运行期文件系统 ACL。
- 动态 Unit 预算已按真实 calls/tokens/时长推导，仍缺任务类型驱动的更细估算与大型任务基准。
- 项目级单工作区的写集锁按路径粒度工作；真正冲突的写仍会排队。跨 Topic 的
  调度仍由单一 `agent-flow` 驱动，文件层互不影响，但“多个 Topic 同时跑”属于
  调度策略，不是工作区隔离能自动提供的。
- 当前真实运行验收以 macOS 本机为唯一平台（通过数与联调证据以 docs/STATUS_ZH.md 顶部速览与
  CI 实际结果为准，不在此复制；桌面端以 `cd desktop && node scripts/smoke.mjs` 真机冒烟为证据）；
  Linux / Windows 由 GitHub Actions 三平台矩阵 + cross-platform-smoke 实跑验证，保持可移植与
  测试可跑，不在本阶段做真机验收。
- 跨平台能力（2026-12-30）：三平台原生沙箱/服务/进程/锁/资源/入口已落地并各有真机或
  CI 覆盖。诚实边界：macOS overlay 是显式只读降级（需真实写后丢弃必须用 Linux bwrap
  或自行提供副本/挂载方案）；Windows AppContainer 与 Task Scheduler 的真机负向由
  Windows CI 覆盖；Windows 进程树用 `taskkill /T` + 启动令牌身份校验（非 Job Object
  级进程树）；`priv-exec` 特权层仅 Linux。
- 外部驱动（http/mailbox）与跨平台执行器已有离线契约与 macOS 真实链路验证；
  Linux bwrap/systemd 生产联调仍按平台边界保留。
- 公开仓库不包含内部工作分析（`analysis/`）、设计草稿、历史清理计划、个人配置与运行数据；
  发布前以 `scripts/privacy-scan.py` 与 `git status` 复核，历史内容只在 Git 历史中可追溯。
