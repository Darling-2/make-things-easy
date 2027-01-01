# AGENTS.md — 给冷启动 AI agent 的单一入口

> 你是来理解或修改这个仓库的 agent。**先读完本页，再决定打开别的文件。**
> 本页是地图：细节指向权威文件，两处不一致时以代码和闸门输出为准。人类用户入口是 [README.md](README.md)，文档总索引是 [docs/README.md](docs/README.md)。

## 1. 这是什么

面向 Linux / macOS / Windows（三平台原生 OS 沙箱、原生用户服务、原生进程/判活/文件锁/资源指标；Linux 另含 Raspberry Pi 模板）的**递归单元式多智能体交付系统**（agent-stack v6.88.0）。`sandbox: auto` 在三平台都要求原生沙箱，缺后端即 fail-closed。

一条目标进入系统后成为 Topic，由根 Unit 先探索、再决定拆分；子 Unit 递归执行，所有 Unit 共用**一个项目级隔离工作区**，逐层过 C1/C2/E1/C3/C4 检查并向上汇总，根节点在提交给用户前做一次 F1 终审后关闭。Quad 是唯一引擎（`unit.intake_cutover=true`）；legacy topic 明确拒绝，legacy 引擎/经典 pipeline 退役模块已物理删除（清单：`scripts/arch-map.py::RETIRED_LEGACY_MODULES`，历史见 `git log --diff-filter=D`）。

系统经由“壳”使用 agent（`agents/shell.py`）：默认 CLI 壳（Hermes / argv 模板），可换 `http`、`mailbox` 或 `api`；每轮提示词、输出、用量与产物写入 `store/transcripts`。

三条不变量（违反即 bug）：

1. **生产与判断分离**：检查者由控制面调用，生产者不能给自己派审查；standard/full 默认要求跨模型家族盲审，单家族明确降级并提高阈值。
2. **程序负责落权**：验收命令、状态转移、提交/合并、交付收口由控制面执行；模型自报“完成”不算证据。
3. **失败如实记录**：降级、部分交付、未验证都显式标注；读不到的数写 `null`。

## 校准红线（最高宪章；与文档冲突时以代码为准）

1. **生产主路硬锁 k=1**：`flow/arena.py::requested_k()` 默认恒返 1；只有显式设 `AGENT_STACK_ARENA_ALLOW_EXPERIMENT=1` 才允许 executor 按 `AGENT_STACK_ARENA_K=2..5` 做显式实验，生产交付不靠 Best-of-N 抽奖。
2. **双低价异构家族互审 + ≤5% 高阶提权槽**：常规生产与跨家族盲审优先用两个独立低价模型家族（避免 `family_degraded`）；高阶旗舰模型只限 `c4_decompose` / `f1_final` / `same_error_diag`（同指纹连败 ≥2），由 `gateways/model/policy_scoring/escalation.py::claim_escalation()` 硬帽 Topic 级调用 `<= 5%`。不得把常规 planner/checker 全量绑定到高价模型。
3. **冻结考卷绝对隔离**：`eval/equal-budget-pilot.json`（20 题）是 100% 冻结终极盲测考卷，严禁接入任何自动 RSI 晋升环、超参搜索或策略筛选门；`flow/evolution.py::leakage_critic` 运行时拦截评测泄漏，`scripts/lint.py::check_benchmark_leakage` 静态铁幕，`_benchmark_ids()` 不读取该冻结考卷。自动化演进只用 Dream-RSI 本地历史轨迹池（World Pool）0-Token 反事实重放、隔离内部开发校准集与线上观察窗（`L0 <= 2` / `L2 CoP`）。
4. **Harness² 双轨物理边界**：Manager（`INV` 内治轨，只读/离线 file 工具）只产 0-Token 静态规则候选（故障样本正例必拦 + 全仓 0 误报双盲验真后入 `config/learned-gates.json`）或签发 ResearchBounty；Explorer（`DOM` 外拓轨，70% 响应悬赏 / 30% 自由巡航）经断网沙箱实测后只写领域胶囊，物理禁止改动 `src/agent_stack/` 内核源码。
5. **状态机唯一真源**：`contracts/unit.py` 定义九态三轴（`QuadPhase` 9 × `ScheduleState` 4 × `ControlState` 6 → 74 个 `LEGAL_STATES`），文档不得自造状态名。
6. **工程硬护栏**：Python 标准库 only；`scripts/arch-map.py --check` 单向分层（Rank 0 = `contracts/ports/core/runtime`）；文件 `< 1500` 行且 `config/god-file-exemptions.json == {}`；新建代码 0 普通注释、docstring 单行；零本机真实隐私路径。

## 2. 心智模型

- **分层**：`contracts/ → ports/ → runtime/ → gateways/ · agents/ → flow/ → apps/ · ops/ · store/`，依赖只能向下，AST 锁死（`scripts/arch-map.py --check`）；模块归属见 [docs/ARCHITECTURE-MAP.md](docs/ARCHITECTURE-MAP.md)。
- **角色**：可派工作流角色只有 `explorer / planner / executor / assembler`（以 `flow/roles.py` 为准）；`checker` 由控制面调用，`manager` 巡检/提议，`handoff` 是程序化交接机制，`scribe` 并入 `assembler`。流程代码里不出现 `if role == ...`，谁来做是数据字段。
- **Topic**：`received → tagged → running → closed / failed`（+ paused / quarantined）；字段与约束见 `contracts/topic.py`。
- **Unit**：九态三轴状态机（唯一真源 `contracts/unit.py`：`QuadPhase` = INIT / MICRO_PLANNING / EXPLORING / EXECUTING / AGGREGATING / MACRO_PLANNING / WAITING_CHILDREN / COMPLETED / FAILED；`ScheduleState` = ready / blocked / running / done；`ControlState` = running / requested / pausing / paused / replanning / retired；合法转移 `ALLOWED_TRANSITIONS` 与 74 个 `LEGAL_STATES` 由 `validate_state()` 校验）。C1 微观计划；C2 判前期探索；E1 判执行产物；C3 聚合；C4 判继续拆/转执行/收尾；F1 是根节点交付前唯一一次独立终审。`QuadUnit.execution_mode` 支持 `direct`（单会话探+写+自测，跳过 C2/C3 冗余审查，必须有可执行 `verify_commands`；rubric-only 自动升 `standard`）/ `standard` / `full`。默认 solo：只有并行、上下文隔离或风险隔离收益超过协调成本才拆。执行期 lead executor 可用 `DELEGATION_JSON` 动态追加子 Unit（波次与数量上限见 `flow/quad_delegation.py`）；探索声明 `unknowns` 或输出 `PLAN_CHANGE:` 时，executor 计划先经证据 confirm/revise。
- **契约与交接**：`QuadUnit.spec/handoff` 是一等工作契约与交接（`contracts/unit_spec.py`、`contracts/port.py`、`flow/quad_handoff.py`）；任意层父级通过 `quad_rework.reject_child` 严格逐层打回**直接子节点**。同一 `error_fingerprint` 连续两次触发时软挂起分支并唤醒树外 Topic Manager。
- **隔离与并行**：一个 Topic 一个项目级工作区（`<topics>/<topic>/workspace`）。同阶段无依赖 task 默认并行（真实并发度由 `runtime/capacity.py` 准入）；`write_set` 是提交/合并的软分工建议，并行波内每个 task 使用轻量临时 worktree/分支，验绿才合入共享主线。子 Unit 失败先局部隔离，父级拿到 `partial_delivery` 后换策略重试或显式降级。
- **可见性与契约**：Unit 目录分 `private/`（永不对外）、`forward_out/`、`reverse_out/`，父节点持有 `contracts/` 兄弟接口契约；上下文按模型窗口三层递进装配（`flow/context_budget.py`：常驻摘要/契约 → 强相关文件清单 → 全树只读可寻址 + 全局 FTS5 `search_archive` 与带审计的 `inspect_artifact`）。契约协商轮次与跨深度依赖的提前发布见 `flow/quad_handoff.py`。
- **动态预算**：`unit.dynamic_budget=true` 时单位数/深度由 Topic 真实 calls/tokens/时长推导；子 Unit `budget_share` 合计 ≤0.85，父级保留 ≥15%；达软上限后禁止新委派。细节：`flow/budget_envelope.py`、`limits.py`、`config/limits.json`。
- **并发准入**：多 Topic / 同 Topic 多 Unit / 同 Unit 多 task 三层都问 `runtime/capacity.py`，最小占用单位是 agent 会话；阈值来自 `config/limits.json` 与机器实测内存。可用内存 ≤300MB、API 饱和、CPU ≥90% 时不再新增，已有会话继续。
- **依赖与治理**：`depends_on` 可引用本 Topic 已存在的 Unit（跨父级）；未知 ID、祖先、失败/退役 Unit、自依赖与环全部 fail-closed。失败升级、契约僵局、打回触顶路由给树外 Topic Manager（`flow/quad_governance.py` + `agents/manager.py`）。
- **交付**：根 Unit 终态时 `deliverables.collect` 收口到 `~/deliverables/<topic>/`，从各 Unit 的 `phase3_aggregated/manifest.json` 收产物到 `files/units/<unit_id>/...`；同时写 `delivery-outbox`，按 `reply_to` 供原会话取回。项目文件夹视图与 RSI 版本见 `flow/project_layout.py`、`flow/improvement.py`。

## 3. 冷启动阅读路径（按需，不要全读）

| 顺序 | 读什么 | 为什么 |
|---|---|---|
| 1 | 本页 | 地图 + 规矩 |
| 2 | [docs/ARCHITECTURE_ZH.md](docs/ARCHITECTURE_ZH.md) | 现状架构、执行时序、依赖/并行、数据位置、已知限制 |
| 3 | [docs/ARCHITECTURE-MAP.md](docs/ARCHITECTURE-MAP.md) | 域、模块归属、依赖方向、新代码放哪里 |
| 4 | [docs/BEGINNER_GUIDE_ZH.md](docs/BEGINNER_GUIDE_ZH.md) | 一条消息从进入系统到结果返回的完整流程 |
| 5 | [docs/EXTERNAL-HERMES-GUIDE.md](docs/EXTERNAL-HERMES-GUIDE.md) | 外部 Hermes 如何提交、取拓扑、取回执 |
| 6 | [docs/AGENT-ADAPTER.md](docs/AGENT-ADAPTER.md) | 任何 CLI/HTTP/系统外 agent 如何接入；转录与产物落哪 |
| 7 | [docs/STATUS_ZH.md](docs/STATUS_ZH.md)、[docs/ROADMAP_ZH.md](docs/ROADMAP_ZH.md) | 当前验证状态、已知限制与后续优先级（历史快照见 `docs/AUDIT_FINDINGS_ZH.md`） |

## 4. 找什么去哪（高频入口；其余查 [docs/README.md](docs/README.md) 与 [docs/ARCHITECTURE-MAP.md](docs/ARCHITECTURE-MAP.md)）

| 你要找 | 去哪 |
|---|---|
| 入口路由（Quad / 旧引擎） | `flow/intake.py`、`flow/engine_router.py` |
| 任务书（模糊目标 → 可验收交付合同） | `contracts/brief.py`、`flow/task_brief.py`（`brief.json` / `BRIEF.md`） |
| 交付标准评分卡 / 结果卡（F1 确定性闸） | `flow/delivery_standard.py`（`delivery_scorecard.json` / `RESULT.md`） |
| 用户结果入口 | `scripts/flow.py`（`result` / `brief`）、`bin/agent-stack`、`apps/console.py` |
| Quad 主循环 / C1/C2/E1/C3/C4/F1 | `flow/quad_runner.py` |
| 拆分契约 / 委派经济学 | `flow/quad_decomposition.py`、`flow/quad_delegation.py` |
| Unit 状态机 / 子节点 / 依赖校验 | `store/quad.py`、`contracts/unit.py` |
| 项目级工作区 / 写集锁 | `flow/workspace.py` |
| 升级、失败重开、人工介入 | `flow/quad_escalation.py`、`flow/quad_intervention.py`、`flow/intervention.py` |
| 交付包收集 / 回执投递 / 项目视图 | `flow/deliverables.py`、`flow/delivery_dispatch.py`、`flow/project_layout.py` |
| 执行壳 / 壳内 agent 与 API | `agents/shell.py`、`agents/drivers/`、`config/agents.example.json` |
| 控制台 / 桌面工作台 | `apps/console.py` + `dashboard/console.html`（`scripts/agent-dashboard.py` :9200）；`desktop/`（`scripts/smoke.mjs`） |
| 模型选模 / 额度 / 计量 | `gateways/model/policy.py`、`rateplan.py`、`usage.py` |
| 同错成闸 / 闸门候选（人工审批） | `flow/gate_candidates.py`、`flow/lessons.py`、`scripts/flow.py gates` |
| 决策账本（show-me-your-work） | `flow/decision_journal.py`、`scripts/flow.py decisions` |
| 项目级验证技能（小 CLI + Feature Map） | `flow/verify_skill.py`、`scripts/flow.py verify-skill`、`skills/verified-work/` |
| Arena 实验（非生产主路） | `flow/arena.py`；生产主路硬锁 `k=1`（No Best-of-N）；仅显式 `AGENT_STACK_ARENA_ALLOW_EXPERIMENT=1` 才允许 executor 按 `AGENT_STACK_ARENA_K=2..5` 实验（需非空洞 verify 命令）；`AGENT_STACK_ARENA_JUDGE=1` 仅匿名盲测实验 |
| 声明式学习闸门 / 脏工作区检查点 / ACI 工具 / 多语言 RepoMap | `ops/learned_gates.py` + `config/learned-gates.json`（0-Token 规则须双盲验真后挂载）；`flow/worktree_checkpoint.py`（超时快照 `refs/quad/checkpoints`）；`agents/drivers/aci_tools.py`（edit_file 唯一命中/分页 read_file/outline_file/search_code，步数预算）；`core/repomap.py`（Python + TS/JS/Go/Rust/C/C++ 导入边与符号骨架） |
| 当前测试清单 / 验证边界 | `docs/TESTING-INVENTORY.md`、[docs/ARCHITECTURE_ZH.md](docs/ARCHITECTURE_ZH.md) §14.1 |

## 5. 现役 vs 历史（最容易误判的地方）

- **`scripts/` 是现役目录**：`flow.py`、`autonomy.py`、`agent-dashboard.py`、`agent-bridge.py`、`supervisor.py`、`bin/agent-stack` 等都是入口。`sandbox.py`/`priv.py` 等是兼容薄壳，实现在 `src/`；删前 grep 全仓引用。
- **历史快照**：仓库外的旧发布副本、运行快照、设计草稿与 patch/staging 工作区只作对照，不是当前源码；不要用其中的旧副本覆盖本仓库。当前源码与版本以本仓库 `pyproject.toml` 和 `docs/ARCHITECTURE_ZH.md` 为准。
- **`config/model-*.json` 的 git dirty 是运行时数据**：由 `scripts/model-supply-sync.py` 定期重建，不是未提交工作。
- **发布包是脱敏包**：不含模型密钥、Pi 运行数据、个人 Hermes profile；真实配置按 `config/README.md` 在目标机器重建。

## 6. 运行时事实

- 用户服务由 `ops/services.py` 统一管理：Linux `systemd --user`（`agent-flow` 唯一推进器、`agent-autonomy`、`agent-supervisor`、`agent-dashboard`、`agent-bridge` 等）、macOS launchd LaunchAgent、Windows Task Scheduler 用户任务。服务状态读各平台真实结果，查询失败记 unknown；“谁是司机”的判定在 `ops/engine.py`。
- 数据根：`~/topics/`（项目，内含 `transcripts/`、`captures/`）、`~/life/`（仅自主巡检/进化账本/评测输出数据目录；旧 life 自动整合守护循环已退役删除）、`~/builder/worktrees/`、`~/deliverables/`、`~/delivery-outbox/`、`~/agent-stack-mailbox/`、`~/epics/`。**仓库里不存运行状态。**
- 外部接口：`python3 scripts/agent-gateway.py --port 9300 --token <T>`（默认只绑回环）。沙箱策略 `config/runtime.json::sandbox`（auto/required/off）：`auto` 要求三平台各自原生沙箱，后端不可用或构造失败即 fail-closed；`off` 显式关闭并留痕。macOS overlay 会话在无原生 overlay 挂载时显式只读降级并记事件；`priv-exec` 仅 Linux 可用，macOS/Windows fail-closed。
- **部署 ≠ 生效**：服务 active 时新代码未必在跑；核对 `agent-stack doctor` 的 `running_stale` 与重启后的源码哈希。

## 7. 改代码的规矩

1. 优先精确编辑；批量脚本化修改保证 0 次或 1 次命中，禁止静默改错。
2. 吞异常白名单写在代码行上：`# noqa: swallow（理由）`，不集中放文件。
3. **冻结区**（`config/frozen.json`）是自证与自保支点：评判标准、恢复路径、模型层、runtime、invariants 测试等，自主循环不自动落地它们。
4. 测试不测替身（`tests/test-architecture.py` A13）；单测清单 == 磁盘（A14）；新闸门配**负向测试**（故意破坏证明它真的红）。
5. 交付纪律：一批次一个增量提交、**不 push**（人审后放行）；报告区分“已实现/已验证”，用 file:line 或命令输出作证。
6. 仓库卫生：实体一个文件夹、周边不留垃圾；废弃文件交给 Git 历史，过程草稿不留在工作树。
7. 发布卫生：提交前清理 `__pycache__`/`.pyc`/`.localtest`，不带入运行数据、个人配置、聊天记录、密钥。

## 8. 验证闸门（改完必跑）

```bash
python3 tests/run-local.py            # 全量本地回归（汇总行给出 通过/失败/跳过）
python3 scripts/lint.py               # 语法/未定义名/吞异常 + 注释债棘轮（普通注释只许降；基线 config/comment-baseline.json）
python3 scripts/docscheck.py          # 文档↔CLI 一致 + 路径存在 + 版本/计数单一事实源
python3 scripts/privacy-scan.py       # 发布卫生：密钥/个人信息/敏感文件名（Git 跟踪文件，0 命中=过）
python3 scripts/arch-map.py --check   # 分层方向/角色覆盖/入口存在（0 项失败=过）
python3 tests/test-architecture.py    # AST 分层锁 + 测试纪律
python3 scripts/entrypoint-check.py   # 入口清单一致
python3 scripts/hygiene.py --summary  # 长期卫生周检（报告型，不拦门）
./bin/agent-stack doctor              # 部署体检（含 running_stale）
cd desktop && node scripts/smoke.mjs  # 桌面 Electron 冒烟（写 desktop/.smoke/ 截图）
```

`run-local.py` 支持 `-j N` 并行；三平台能力均为原生实现，v7 起 `EXTERNAL_DEPS` 为空（测试自包含、不依赖仓库外 Hermes 运行时），当前本地全量 0 跳过。CI（`.github/workflows/ci.yml`）在 Linux/macOS/Windows 跑同一套回归与跨平台冒烟。闸门通过只说明它声明检查的项目通过，引用结论前先看清检查内容。

## 9. 当前主要缺口（最新口径见 [docs/STATUS_ZH.md](docs/STATUS_ZH.md)）

- 真实 equal-budget 单 agent 对照 pilot 未运行（目前只有 fake executor harness 证据）。
- 真网关 HTTP / 真 Orca 桌面端 / 公网 A2A → 真 OAuth IdP / 公网 webhook 联调未完成；`scripts/live-proof.py` 四件需真实设备与账号。
- 测试阶段 checker 统一路由单一模型（单家族降级阈值 0.75，跨家族盲审能力保留在配置与代码中）。
- 真实试跑遗留：strict Seatbelt 对第三方 Node CLI 运行期足迹不兼容；会话超时丢工作树；父级拆分后原 executor 任务重复。
- macOS overlay 为显式只读降级（需要真实写后丢弃时用 Linux bwrap 或自备副本/挂载方案）；Windows 进程树用 `taskkill /T` + 启动令牌校验；`priv-exec` 特权层仅 Linux。
- 动态预算缺任务类型驱动的细估与大型任务基准；`write_set` 只做提交/合并闸，不是运行期文件系统 ACL；跨 Topic 并行由单一 `agent-flow` 驱动调度。
- 公开仓库不含内部工作分析（`analysis/`）、设计草稿、个人配置与运行数据；发布前用 `scripts/privacy-scan.py` 与 `git status` 复核。
