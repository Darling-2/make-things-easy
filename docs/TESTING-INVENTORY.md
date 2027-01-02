# 测试清单与验证边界

版本：agent-stack 6.88.0（2027-01-02 **v8 分形能力放大器四线合流**：跟踪文件 1157、`tests/unit/` 327、顶层 66、lint 530；同日残余接线闭环已补入既有单测：任务提示词显式传真实 `<topic>/workspace` 挂载地基导航、`_visibility` 默认按模型窗口伸缩渲染上限、动态提权 `consume_slot` 接入 `claim_escalation`/`resolve_escalation`/`_apply_stage_escalation` 真链路、velocity 零增益接入 task rework 与升级路径并由 `api_agent` 工具步弹性续步，计数不变；此前 2027-01-01 **v7.1 核心突破后全量实跑**：当前受控 macOS 宿主 `tests/run-local.py -j 8` **374 通过 / 20 失败 / 0 跳过（EXIT=1）**，20 项均为 `macOS Seatbelt sandbox_apply: Operation not permitted` 环境性失败，与 `fe7cfdb` 基线副本 371 通过 / 20 失败 / 0 跳过逐项一致、零回归，新增 3 个单测文件全部通过；跟踪文件 1151、`tests/unit/` 324、顶层 66、lint 527；此前具备原生 Seatbelt 的宿主 v7 校准基线 390 通过 / 0 失败 / 0 跳过（EXIT=0），跟踪文件 1144、`tests/unit/` 321、顶层 66、lint 525；此前 Batch 5 历史记录为 391 通过 / 0 失败 / 4 跳过（EXIT=0），当时 4 个跳过来自已清空的 `EXTERNAL_DEPS`；Batch 4 历史基线 390/0/4 与真实本地端到端验收：多文件任务 10/10 判据、多子 Unit 拆分/根整合任务 21/21 判据（3 子 Unit + 根整合）均 `closed/succeeded`、scorecard 100、F1 pass；历史基线：2026-12-28 325 通过 / 0 失败 / 31 跳过、2026-12-27 第二轮 314/0/40、首轮 313/0/40、2026-12-26 292 通过 / 1 失败 / 44 跳过）

## 规模

- `tests/unit/`：**327 个** `test_*.py` 单元/集成脚本（含 1 个在无 Node.js 时明确跳过的前端 JS 行为测试；2026-12-30 深度合并后新增本地开发线 `test_agent_brief.py`、`test_console_session_cards.py`、`test_session_live.py`，上游/Alma/证明线/跨平台线 `test_console_outbox_view.py`、`test_packaging_smoke.py`、`test_acp_driver.py`、`test_live_proof_a2a_v1.py`/`test_live_proof_webhook_proxy.py`/`test_live_proof_script.py`、opt-in 真机 `test_mcp_real.py`/`test_otel_real.py`/`test_a2a_official_real.py`/`test_agents_sdk_real.py`（缺条件 skip 不假绿）、`test_sandbox_macos.py`、`test_sandbox_policy.py` 及 Windows/跨平台适配若干；2026-12-29 新增 `test_prompt_eval.py`、`test_benchmark_contracts.py`、`test_trajectory_annotation.py`；2026-12-28/29 新增 `test_prompt_pack.py`、`test_proposal_fidelity.py`、`test_security_interaction_closure.py`，批F 删除 5 个纯 legacy 单测；2026-12-30 新增覆盖率棘轮 `test_coverage_gate.py`、出站 webhook `test_outbound_webhook.py`、OTel logs `test_otel_logs.py`、Python CLI 收敛 parity `test_stack_cli_parity.py`；2027-01-01 新增 lint 左移规则单测 `test_lint_left_shift.py`、Quad 拆桥收口 `test_quad_kernel_v2.py`、RSI/pstack 收口 `test_rsi_pstack_closure.py`、Batch 4 差集补齐 `test_rsi_delta_final.py`、Batch 5 主线真接线 `test_mainline_wiring_audit.py`；2027-01-01 v7 Wave1 新增 `test_aci_tools.py`、`test_checkpoint_and_profile.py`、`test_multilang_repomap.py`、`test_learned_gates.py`；2027-01-01 v7.0.2 新增 `test_a2a_structured_parts.py`；2027-01-01 v7.1 新增 `test_two_phase_brief.py`、`test_verify_rebind.py`、`test_ring1_policy_rsi.py`；2027-01-02 v8 分形能力放大器新增 `test_foundation_pack.py`、`test_velocity_control.py`、`test_context_progressive.py`；同日残余接线闭环追加断言到 `test_context_progressive.py`、`test_rsi_delta_final.py`、`test_velocity_control.py`、`test_aci_tools.py`、`test_quad_escalation.py`、`test_mainline_wiring_audit.py`，文件数不变）
- `tests/`：**66 个**顶层 `test*.py` 回归脚本（v7 Wave2 退役旧 life 环删除 9 个旧 life 专属顶层测试：test-curiosity/explorer/hypotheses/idle/backoff/chat/rollback/role-tools/gate.py）
- lint 覆盖：**530 个文件**（`scripts/lint.py` 默认路径实测口径；与跟踪文件数、unit 数一起由 `scripts/docscheck.py` 计数闸核对，漂移即红；2027-01-01 拆桥删除 quad_flow_bridge.py 后 538→537，Batch 4 新增 flow/spike_verify.py 与 gateways/model/policy_scoring/escalation.py 后 537→539；v7 Wave1 新增 5 个源模块 aci_tools.py、worktree_checkpoint.py、sandbox_profile.py、repomap.py、learned_gates.py 后 539→544；v7 Wave2 退役旧 life 环删除 12 apps/life_*.py、ops/life_regression.py 与 6 个 scripts 后 544→525；2027-01-01 v7.1 新增 flow/verify_rebind.py 与 flow/policy_ring.py 后 525→527；2027-01-02 v8 新增 flow/foundation_pack.py、core/velocity_control.py、flow/velocity_control.py 后 527→530）
- 离线跨组件联调 harness：`scripts/integration-harness.py`（标准库起临时 gateway + 假 A2A 对端，覆盖 Agent Card v1.0.1、Slack/GitHub 验签与重放、A2A 拉卡→send→get→push 与 v1 push 回调归属/SSRF、gateway A2A 服务端 JSON-RPC 入口（SendMessage/GetTask/CancelTask/ListTasks）自环、MCP 2026-07-28 stateless 协商、outbox 幂等/退避/死信/错误分类与时钟跳变，43 项断言；离线、无外网、不写仓库文件）
- 另有 `tests/run-local.py` 汇总器、`tests/functest.sh`、`tests/_fixtures.py`
- 单测文件名与磁盘的逐一对应由 `tests/test-architecture.py` A14 核对；
  清单表在 [ARCHITECTURE_ZH.md](ARCHITECTURE_ZH.md) §14.1

## macOS 测试卫生口径（2026-12-27）

- 假 CLI 一律用 `tests/_fixtures.py::write_fake_cli(path, body)`：写 `<name>.py` + `#!/bin/sh` 包装，
  避免 `#!` shebang 在含空格的解释器路径（macOS 本机 Python 在 `Application Support` 下）处被内核截断。
- 命令行里的解释器路径用 `shlex.quote(sys.executable)`。
- 假定"出厂默认 agents 配置"的用例显式用 `tests/_fixtures.py::isolated_agents_config()` 隔离本机
  `config/agents.json`（同一用例带/不带本地配置结果一致）。
- 跨进程租约测试用 `AGENT_STACK_CAPACITY_LEASE_DIR` 指临时目录，不读真实 `~/life/capacity-leases`。
- v7 起测试自包含：`EXTERNAL_DEPS` 已清空（历史 `~/.hermes/autonomous/agent_communication.py` 依赖已移除），run-local 不再因外部 Hermes 缺失跳过；平台能力（沙箱/服务/锁/进程/资源/入口）不再有平台跳过，测试内部的 `skipUnless` 只用于验证"另一平台专属机制"的段落（由该平台 CI 真机执行）。

## 分组（按主要钉住的对象）

| 组 | 代表文件 | 钉住什么 |
|---|---|---|
| Quad 单元树 | `test_quad_unit.py`、`test_quad_cross_deps.py`、`test_quad_decomposition.py`、`test_quad_escalation.py`、`test_quad_targeted_rework.py`、`test_quad_intervention.py`、`test_quad_artifacts.py`、`test_quad_sandbox.py`、`test_quad_delegation.py`、`test_capability_ceiling.py`、`test_tree_surgery_scoring.py`、`test_surgery_wiring.py`、`test_reconciliation_partial.py`、`test_holdout_panel.py`、`test_pilot_package.py`、`test_reparent_merge.py`、`test_evidence_ledger.py`、`test_decomposition_review.py`、`test_convergence_mode.py`、`test_critical_path.py`、`test_burn_rate_rebalance.py`、`test_verify_tier.py`、`test_recovery_policy.py`、`test_context_allocation.py`、`test_pilot_taskset.py`、`test_capability_report.py`、`test_candidate_regret.py`、`test_holdout_quality.py`、`test_hardening_v266.py` | 九态/CAS、C1/C2/E1/C3/C4/F1、项目级共享工作区、写集不相交并行、每层探索+执行与父级集成、动态 Unit 预算/深度、跨父级依赖与隐式等待环、C1/C4 拆分契约（未知项/并行理由/覆盖矩阵）、升级重开、F1 定向返工与旧证据失效、干预、工件检索、OS 隔离、自适应动态委派/探索后 replan/typed handoff/失败隔离替代、token/wall 硬预算并行预留（超上限 fail-closed 拒绝新派发、结算释放差额、实际超估算如实入账暂停） |
| Unit 状态/任务 | `test_unit_state.py`、`test_unit_tasks.py`、`test_unit_aggregation.py`、`test_unit_ledger.py` | 状态机、task DAG/并行、聚合、验收剧本、交付包契约 |
| 交付与回执 | `test_delivery_outbox.py`、`test_delivery_dispatch.py`、`test_delivery_completeness.py`、`test_request_delivery_concurrency.py`、`test_task_brief_delivery.py` | 回执幂等/租约 fencing/退避/确认、请求身份与配额并发、交付完整性与链接安全、Quad 关单收口、Unit 聚合产物收集、叶树回收、任务书/确定性交付评分卡/F1 打回/结果卡与交付包 |
| 上下文预算 | `test_child_context_budget.py`、`test_blackboard.py`、`test_quad_artifacts.py` | 2400 字符硬预算、黑板/工件引用、FTS 检索 |
| 外部接入 | `test_external_intake.py`、`test_external_tools.py`、`test_external_projection.py`、`tests/test-contract.py`、`tests/test-contracts.py` | 打标签/抢占/幂等、9 个外部工具、Quad 树投影、契约兼容 |
| Agent 后端与转录 | `test_agent_drivers.py`、`test_agent_gateway.py`、`test_agent_shell.py`、`test_config_cli_upgrade.py`、`test_transcripts.py` | 驱动选择、信箱/HTTP 契约、Agent 壳与默认 API agent、跨平台执行、沙箱策略、对话与产物留存、首次使用闭环（submit 推进路径 run/daemon、后端缺失明确报错不伪造 running）、壳 CLI 控制面 JSON 重问最多 3 次（第 3 次最短 JSON-only 纠偏）；配置校验覆盖全部顶层 JSON/示例、环境引用与明文密钥混合值、大表摘要截断、model-provenance 哈希/字节漂移与坏 manifest，`warnings` 同时覆盖 active 与 example agent 形状 |
| 检查与质量 | `test_acceptance_strength.py`、`test_review_loop.py`、`test_review_effort.py` | 验收强度、内容真实性、复核/返工、申辩、复用优先 |
| 模型供给 | `test_supply.py`、`tests/test-providers.py`、`tests/test-rateplan.py`、`test_session_failover.py`、`test_model_resilience.py`、`test_concurrent_supply.py`、`test_magpie_supply.py` | 选模、免费池、限速/额度、会话故障转移、动态稳定供应（单一失败→动作矩阵、三态熔断、候选池亲和非锁、能力探活冷却）、多路并发（事件级判活/ConcurrentPool/当轮改派/空闲早停）、Magpie 外部供给 |
| 状态契约 | `test_quad_unit.py::StateMatrixTests`、`test_unit_state.py` | 三轴状态合法性矩阵全枚举（9×4×6=216 组合：`validate_state()` 与 `LEGAL_STATES` 正向/负向对照）、旧记录巡检只报告不改（`audit_unit_states`）、Topic/Workstream 状态转移 CAS |
| 运行时/存储 | `test_engine.py`、`test_store_handoff.py`、`test_message_queue.py`、`test_event_envelope.py` | 引擎租约、交接包、agent 消息、F3 事件信封双写/投影读 |
| 跨平台与敏感分区 | `test_process_port.py`、`test_secrets_partition.py`、`test_platform_resources.py`、`test_stack_cli_parity.py`、`test_entrypoint_cross_platform.py` | 进程原语判活/终止跨平台、密钥分区优先级/权限体检/沙箱遮罩、资源遥测；第一批共享 CLI 的 bash/Python 输出与退出码 parity、隔离 home、空格/Windows 路径安全和不一致检测 |
| 运维/发布 | `test_daily_digest.py`、`test_due_dispatch.py`、`test_version_single_source.py`、`test_metrics.py` | 维护、树深闸、版本单一事实源、指标 |
| 可观测/诊断 | `test_diagnostics.py`、`test_console_api.py`、`test_cockpit.py` | 体检四态与证据、坏账本/依赖环/交付哈希、深度追踪合并、只读约束 |

## 顶层回归

`tests/test-architecture.py`、`test-limits.py`、`test-policy.py`、
`test-session.py`、`test-install-drift.py`、`test-lint-gate.py`、
`test-progress-gates.py`、`test-unit-gate.py` 等 66 个脚本负责：
AST 分层锁、面板旋钮合法域、模型策略、会话、安装漂移、文档/卫生闸、
进度闸、单元出厂值等。

## 运行方式

```bash
python3 tests/run-local.py            # 全量离线回归（汇总 通过/失败/跳过）
python3 tests/run-local.py delivery   # 按子串过滤
python3 tests/test-architecture.py    # A1–A14 架构与测试纪律
python3 scripts/lint.py
python3 scripts/docscheck.py
python3 scripts/privacy-scan.py       # 发布卫生：密钥/个人信息/敏感文件名（CI 同款闸门）
python3 scripts/arch-map.py --check
```

`privacy-scan.py` 是 `docs/SECURITY_AND_GITHUB_ZH.md`「上传前检查」的自动化版本：
默认扫 Git 跟踪的文件（= GitHub 上真正可见的那份），`--staged` 用于 pre-commit，
`--all` 扫工作目录全部文件；命中退出 1，证据脱敏后打印。它的单测
`tests/unit/test_privacy_scan.py` 既钉住每类规则能报，也钉住真实仓库当前 0 命中。

`run-local.py` 会在运行前后快照本机配置（`config/limits.json`、`runtime.json`、
`agents.json`、`life.json`、`stack.env`、`config/private/secrets.env`）：任何测试改写或新建这些文件，都会
恢复/删除并让回归变红。

## 覆盖率测量与棘轮（2026-12-30）

`tests/run-local.py` 的 370+ 子进程测试现在可以量化对 `src/agent_stack` 的行覆盖，
并设只增不减的基线棘轮。**运行期仍零第三方依赖**：`coverage` 只在 CI 测试步骤
临时安装（`pyproject.toml dependencies = []` 不变），项目/conda 环境不装。

```bash
# 采集 + 棘轮（需要当前 Python 可 import coverage；CI 的 coverage-ratchet job 这样跑）
python3 scripts/coverage-gate.py
# 不跑测试，离线评估已有 coverage JSON（零依赖，可在任意机器/本机 conda 跑）
python3 scripts/coverage-gate.py --from-json .localtest/coverage/coverage.json
# 显式建立/更新基线（向下取整到 2 位小数；默认拒绝下调，确需下调加 --allow-decrease）
python3 scripts/coverage-gate.py --update-baseline --from-json coverage.json
```

- **脚本**：`scripts/coverage-gate.py` 薄壳 + 核心 `src/agent_stack/apps/coverage_gate.py`（纯标准库，子进程走 ExecPort 端口）。
  - 采集接线：临时目录写 `coveragerc`（`parallel = True` + 绝对 `data_file` +
    `source = src/agent_stack`）与 `sitecustomize.py`（仅 `import coverage;
    coverage.process_startup()`），设置 `COVERAGE_PROCESS_START` /
    `COVERAGE_RCFILE` / `COVERAGE_FILE` / `AGENT_STACK_COVERAGE_BOOT_DIR` 启动
    `tests/run-local.py`；`run-local.py` **只在** `AGENT_STACK_COVERAGE_BOOT_DIR`
    显式存在时把这些变量透传给测试子进程并把引导目录前置到 `PYTHONPATH`
    （常规回归零开销、不引入依赖）；每个子进程写并行 `.coverage.*`，随后
    `coverage combine` + `coverage json` 汇总。
  - 口径：只统计 `src/agent_stack/` 的行覆盖（`branch = False`），逐文件
    `covered_lines / num_statements` 自行求和（不信任报告的 `totals`）；空 scope、
    坏 JSON、缺字段一律 fail-closed 退出 2。
  - 裁决：测量 < 基线 → 退出 1；基线 `percent = null`（未建立）→ 仅报告退出 0；
    基线缺失/坏 schema/越界 → 退出 2。`--update-baseline` 是唯一写基线途径。
  - 输出：`--json` 给机器可读摘要；报告落 `.localtest/coverage/coverage.json`
    与 `coverage-summary.json`（gitignore 忽略，CI 作为 artifact 上传）。
- **基线**：`tests/coverage-baseline.json`（schema 1，`scope=src/agent_stack`，
  `metric=line_percent`，记录 `percent / covered_lines / num_statements / files / updated`）。
  2026-12-30 本机 macOS（Python 3.12.16 + coverage 7.18.1，wheel 解包到临时目录
  经 `PYTHONPATH` 注入、未装进项目/conda）实跑完整 `run-local`（379 通过 / 0 失败 /
  4 跳过）实测 **80.42%（69071/85883 行，391 文件）**，基线保守取整为 **80.0%**；
  `--from-json .localtest/coverage/coverage.json` 复算通过（+0.42 个百分点）。
  本地单测 `tests/unit/test_coverage_gate.py` 另含迷你仓库 + 最小 coverage 协议
  替身的端到端透传断言（不依赖真实 coverage 包，三平台可跑）。
- **CI**：`.github/workflows/ci.yml` 新增独立单条 `coverage-ratchet` job
  （ubuntu-latest / Python 3.12，`pip install coverage pyyaml`），跑
  `python scripts/coverage-gate.py` 并上传报告 artifact；采集中该 job 只跑一份
  全量回归，不拖慢既有 5 路矩阵（矩阵各腿不装、不采样）。
- **适用范围**：只测行覆盖、以 `src/agent_stack` 为范围；采样依赖测试子进程继承
  环境变量（显式清 env 的测试采不到）；初始基线 80.0% 为本机 macOS 实测的保守整数
  下界（CI ubuntu 首次采集若有平台差异，用 artifact 里的 `coverage.json` 执行
  `--update-baseline --from-json` 刷新，默认拒绝下调）；基线与 CI job 首次跑通前
  不把「覆盖率门槛已绿」当成已验证事实。

## 平台边界

三平台（Linux / macOS / Windows）都具备原生实现与真实行为测试，不再把某个平台整体当"可跑但缺能力"：

- **OS 沙箱**：Linux `bubblewrap`；macOS Seatbelt `sandbox-exec`（默认 deny、系统/Python 只读白名单、
  仅工作区/显式路径可写、`deny network*` 真禁网、清环境、fail-closed）；Windows AppContainer + Job Object
  （纯 ctypes、按 AppContainer SID 精确 ACL、默认无网络 capability、`KILL_ON_JOB_CLOSE`）。`sandbox: auto`
  三平台都要求原生沙箱，后端不可用即拒绝起会话。
- **用户服务**：Linux systemd `--user`；macOS launchd LaunchAgent；Windows Task Scheduler 用户任务
  （统一封装在 `ops.services`，含 install/status/start/stop/restart/reload/failed_units/diagnose）。
- **原语**：`ports.filelock` POSIX `flock` / Windows `LockFileEx` 真共享/独占锁；`ports.process` 与
  `runtime.liveness` 平台原生判活/启动令牌/进程树终止；`runtime.platform_resources` 用
  `host_statistics`/`sysctl`/`proc_pid_rusage`（macOS）与 `GlobalMemoryStatusEx`/`GetSystemTimes`（Windows），
  无原生等价物（如 Windows 无 loadavg）如实返回 `None`；入口在 Linux/macOS 用 `bin/agent-stack`，
  Windows 用 `bin\agent-stack.cmd` / `.ps1`（`bin/agent-stack.py` 跨平台 launcher）。
- **适用范围**：macOS Seatbelt 无原生 overlay 挂载，overlay 会话显式只读降级并记
  `sandbox.overlay.degraded`（`AGENT_STACK_REQUIRE_OVERLAY_DISCARD=1` 可改硬失败）；Windows AppContainer
  的 overlay 用每会话临时副本 + 静态路径改写（动态拼路径不保证被重定向）；`priv-exec` 特权 helper 仅 Linux，
  其他平台显式 `PrivilegeUnavailable` fail-closed；Windows 进程树用 `taskkill /T` + 启动令牌身份校验。
- CI（`.github/workflows/ci.yml`）在 ubuntu（3.10/3.11/3.12）、macOS 3.12、Windows 3.12 跑同一套
  `run-local.py` 与静态闸门，另有 `cross-platform-smoke`（windows-latest + macos-latest）按 family 真跑
  文件锁/进程/资源/入口/服务/沙箱用例，并校验 Windows 入口 `cmd /c bin\agent-stack.cmd --help` 与
  POSIX `bin/agent-stack --help`。
- 联网探针（e2e-agent-loop / smoke-agents / smoke-checker）会花真实模型额度，不在默认回归内。
- 通过闸门只证明它声明检查的内容；不能据此推断"任意大型任务可靠"。

### 跳过来源（`run-local.py` 汇总里的"跳过"）

跳过必须打印原因；静默跳过会让"全绿"变成一句谎话。`run-local.py` 保留 `EXTERNAL_DEPS` 机制（依赖仓库外运行时文件缺失时带路径跳过），但 v7 Wave2 退役旧 life 环后该清单已清空，2027-01-01 全量回归实测 **跳过 0**。历史口径如下：

| 机制 | 触发条件 | 例子 |
|---|---|---|
| `EXTERNAL_DEPS`（当前为空） | 依赖仓库外运行时文件 `~/.hermes/autonomous/agent_communication.py`，且该文件不存在 | 历史：`test-bus` / `test-core` / `test-delivery-wiring` / `test-limits-knobs-real`（现均已真跑） |

旧的 `LINUX_ONLY` / `POSIX_MODULE_MISSING` / `PLATFORM_SKIP` / `PORTABLE_TESTS` 文件级跳过已移除：
测试必须跨平台可跑（平台专属机制段落用 `unittest.skipUnless(平台)` 在文件内显式限定，并由该平台
CI 真机执行；例如 Windows-only 的 `LockFileEx`/Task Scheduler 真机段、macOS-only 的 Seatbelt 真机段）。
测试内部 skip 表示该平台未验证；以对应平台 CI 或本机真实执行输出为准。
