# 测试清单与验证边界

版本：agent-stack 6.85.0（2026-12-28 **全量功能测试与发布前复验**：本地 macOS 全量 `tests/run-local.py` **325 通过 / 0 失败 / 31 跳过（EXIT=0）**；`test_quad_unit.py` 92/92；`test_prompt_pack.py` 通过；真实 Topic `e2e-multi-1228` 10/10 判据、`e2e-split-1228` 21/21 判据（3 子 Unit + 根整合）均 `closed/succeeded`、scorecard 100、F1 pass；历史基线：2026-12-27 第二轮 314/0/40、首轮 313/0/40、2026-12-26 292 通过 / 1 失败 / 44 跳过）

## 规模

- `tests/unit/`：**289 个** `test_*.py` 单元/集成脚本（含 1 个在无 Node.js 时明确跳过的前端 JS 行为测试；2026-12-30 新增 `test_console_outbox_view.py`、`test_packaging_smoke.py`、Alma 复用线 `test_acp_driver.py`、真实证明线 `test_live_proof_a2a_v1.py`/`test_live_proof_webhook_proxy.py`/`test_live_proof_script.py` 与 opt-in 真机 `test_mcp_real.py`/`test_otel_real.py`/`test_a2a_official_real.py`/`test_agents_sdk_real.py`（缺条件 skip 不假绿）；2026-12-29 新增 `test_prompt_eval.py`、`test_benchmark_contracts.py`、`test_trajectory_annotation.py`；2026-12-28/29 新增 `test_prompt_pack.py`、`test_proposal_fidelity.py`、`test_security_interaction_closure.py`，批F 删除 5 个纯 legacy 单测）
- `tests/`：**75 个**顶层 `test*.py` 回归脚本
- lint 覆盖：**491 个文件**（`scripts/lint.py` 默认路径实测口径；与跟踪文件数、unit 数一起由 `scripts/docscheck.py` 计数闸核对，漂移即红）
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
- 需要 Linux 专属运行时（bwrap / `~/.hermes/autonomous/agent_communication.py`）的用例在 run-local
  的 EXTERNAL_DEPS 中如实跳过，不算失败。

## 分组（按主要钉住的对象）

| 组 | 代表文件 | 钉住什么 |
|---|---|---|
| Quad 单元树 | `test_quad_unit.py`、`test_quad_cross_deps.py`、`test_quad_decomposition.py`、`test_quad_escalation.py`、`test_quad_targeted_rework.py`、`test_quad_intervention.py`、`test_quad_artifacts.py`、`test_quad_sandbox.py`、`test_quad_delegation.py`、`test_capability_ceiling.py`、`test_tree_surgery_scoring.py`、`test_surgery_wiring.py`、`test_reconciliation_partial.py`、`test_holdout_panel.py`、`test_pilot_package.py`、`test_reparent_merge.py`、`test_evidence_ledger.py`、`test_decomposition_review.py`、`test_convergence_mode.py`、`test_critical_path.py`、`test_burn_rate_rebalance.py`、`test_verify_tier.py`、`test_recovery_policy.py`、`test_context_allocation.py`、`test_pilot_taskset.py`、`test_capability_report.py`、`test_candidate_regret.py`、`test_holdout_quality.py`、`test_hardening_v266.py` | 九态/CAS、C1/C2/E1/C3/C4/F1、项目级共享工作区、写集不相交并行、每层探索+执行与父级集成、动态 Unit 预算/深度、跨父级依赖与隐式等待环、C1/C4 拆分契约（未知项/并行理由/覆盖矩阵）、升级重开、F1 定向返工与旧证据失效、干预、工件检索、OS 隔离、自适应动态委派/探索后 replan/typed handoff/失败隔离替代、token/wall 硬预算并行预留（超上限 fail-closed 拒绝新派发、结算释放差额、实际超估算如实入账暂停） |
| Unit 状态/任务 | `test_unit_state.py`、`test_unit_tasks.py`、`test_unit_aggregation.py`、`test_unit_ledger.py` | 状态机、task DAG/并行、聚合、验收剧本、交付包契约 |
| 交付与回执 | `test_delivery_outbox.py`、`test_delivery_dispatch.py`、`test_delivery_completeness.py`、`test_request_delivery_concurrency.py`、`test_task_brief_delivery.py` | 回执幂等/租约 fencing/退避/确认、请求身份与配额并发、交付完整性与链接安全、Quad 关单收口、Unit 聚合产物收集、叶树回收、任务书/确定性交付评分卡/F1 打回/结果卡与交付包 |
| 上下文预算 | `test_child_context_budget.py`、`test_blackboard.py`、`test_quad_artifacts.py` | 2400 字符硬预算、黑板/工件引用、FTS 检索 |
| 外部接入 | `test_external_intake.py`、`test_external_tools.py`、`test_external_projection.py`、`tests/test-contract.py`、`tests/test-contracts.py` | 打标签/抢占/幂等、9 个外部工具、Quad 树投影、契约兼容 |
| Agent 后端与转录 | `test_acp_driver.py`、`test_agent_drivers.py`、`test_agent_gateway.py`、`test_agent_shell.py`、`test_config_cli_upgrade.py`、`test_transcripts.py` | 驱动选择、信箱/HTTP 契约、Agent 壳与默认 API agent、跨平台执行、沙箱策略、对话与产物留存、首次使用闭环（submit 推进路径 run/daemon、后端缺失明确报错不伪造 running）、壳 CLI 控制面 JSON 重问最多 3 次（第 3 次最短 JSON-only 纠偏） |
| 检查与质量 | `test_acceptance_strength.py`、`test_review_loop.py`、`test_review_effort.py` | 验收强度、内容真实性、复核/返工、申辩、复用优先 |
| 模型供给 | `test_supply.py`、`tests/test-providers.py`、`tests/test-rateplan.py`、`test_session_failover.py`、`test_model_resilience.py`、`test_concurrent_supply.py`、`test_magpie_supply.py` | 选模、免费池、限速/额度、会话故障转移、动态稳定供应（单一失败→动作矩阵、三态熔断、候选池亲和非锁、能力探活冷却）、多路并发（事件级判活/ConcurrentPool/当轮改派/空闲早停）、Magpie 外部供给 |
| 状态契约 | `test_quad_unit.py::StateMatrixTests`、`test_unit_state.py` | 三轴状态合法性矩阵全枚举（9×4×6=216 组合：`validate_state()` 与 `LEGAL_STATES` 正向/负向对照）、旧记录巡检只报告不改（`audit_unit_states`）、Topic/Workstream 状态转移 CAS |
| 运行时/存储 | `test_engine.py`、`test_store_handoff.py`、`test_message_queue.py`、`test_event_envelope.py` | 引擎租约、交接包、agent 消息、F3 事件信封双写/投影读 |
| 跨平台与敏感分区 | `test_process_port.py`、`test_secrets_partition.py`、`test_platform_resources.py` | 进程原语判活/终止跨平台、密钥分区优先级/权限体检/沙箱遮罩、资源遥测 |
| 运维/发布 | `test_daily_digest.py`、`test_due_dispatch.py`、`test_version_single_source.py`、`test_metrics.py` | 维护、树深闸、版本单一事实源、指标 |
| 可观测/诊断 | `test_diagnostics.py`、`test_console_api.py`、`test_cockpit.py` | 体检四态与证据、坏账本/依赖环/交付哈希、深度追踪合并、只读约束 |

## 顶层回归

`tests/test-architecture.py`、`test-limits.py`、`test-policy.py`、
`test-session.py`、`test-install-drift.py`、`test-lint-gate.py`、
`test-progress-gates.py`、`test-unit-gate.py` 等 75 个脚本负责：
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

## 平台边界

- 纯 Python 单测与静态闸可以在 Windows 跑（6.54.0 起数据层文件锁跨平台，
  6.55.0 起会话层在非 Linux 平台走可移植执行器）。
- `test_agent_drivers.py` / `test_agent_shell.py` / `test_agent_gateway.py` /
  `test_transcripts.py` 在 Windows 上真跑（本地 HTTP / 文件信箱 / API 假服务 /
  进程执行），不依赖 Linux 接口。
- `tests/run-local.py` 会在所有平台执行可移植用例，并明确跳过真实依赖
  Linux 内核/服务的用例。Windows 上的 Quad 与验收流程可以运行，但
  `sandbox: auto` 会显式降级为无 OS 隔离；日志、转录与验收账本会留痕，
  只能用于可信任务，不能据此声称 OS 隔离已验证。
- git worktree 的行为测试可在有 Git 的 Windows/macOS 上执行；bwrap 沙箱、
  systemd 与 Hermes/Gateway 生产联调仍须在 Linux / Pi 上验证。
- 联网探针（e2e-agent-loop / smoke-agents / smoke-checker）会花真实模型额度，
  不在默认回归内，改到相关链路后手工跑。
- 通过闸门只证明它声明检查的内容；不能据此推断"任意大型任务可靠"。

### 跳过的四种来源（`run-local.py` 汇总里的"跳过"）

跳过必须打印原因；静默跳过会让"全绿"变成一句谎话。只有下面四种情况会跳过：

| 机制 | 触发条件 | 例子 |
|---|---|---|
| `LINUX_ONLY` | 源码里出现 `/proc`、`bwrap`、`systemctl`、`/bin/sh` 等 Linux 接口，且当前不是 Linux | 沙箱、systemd、热区探针 |
| `POSIX_MODULE_MISSING` | 运行期报 `No module named 'fcntl'` 一类 POSIX 标准库缺失（测试本身没写死 Linux 符号，但它 import 的脚本用了） | 数据层脚本在 Windows 上被间接拉起 |
| `EXTERNAL_DEPS` | 依赖仓库外运行时文件 `~/.hermes/autonomous/agent_communication.py`，且该文件不存在（bridge 纯逻辑已可在缺外部库时导入，相关测试不再依赖） | `test-bus` / `test-core` / `test-delivery-wiring` |
| `PLATFORM_SKIP` | 夹具本身就是 POSIX 命令（test/grep/sleep）或跑 git worktree 合并链路，非 Linux 无法用同一套验收命令复现 | `test_react_baseline` / `test_eval_paper` / `test_depth3_bench` |

这些文件在 Linux / Pi 上会照常执行；跳过只在"当前平台跑不动"时发生，
不代表那里已经验证过。`run-local.py` 的 `PORTABLE_TESTS` 会显式豁免
源码里只把 Linux 字样当夹具的跨平台测试（如 `test_platform_resources.py`
的三平台解析样例、`test_external_intake.py` 假 ExecPort 文案）。
