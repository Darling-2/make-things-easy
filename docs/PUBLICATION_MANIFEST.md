# 发布目录清单

## 收录

- 当前 Pi 工作树的核心 Python 包、角色、技能、插件、hooks、dashboard 静态界面、CLI/运维脚本和 Linux 服务模板。
- 与源码配套的离线测试（排除了 live probes、端到端实时 Agent loop、外部模型冒烟脚本及个人研究测试/数据）。
- 通用 `config/stack.env.example`，只含变量名和空值/回环地址。
- 为公开发布新写的中文 README、入门运行说明、架构图、审计清单、路线图和安全指南。
- 6.54.0 增补：`AGENTS.md`（冷启动 AI 入口）、`SECURITY.md`、`CODE_OF_CONDUCT.md`、
  `.github` 的 PR/Issue 模板、`docs/TESTING-INVENTORY.md`、`docs/PROJECT-MAP.md`、
  外部 Hermes 接入指南，以及 Quad 跨父级依赖/交付回执相关代码与测试。
- 6.55.0 增补：统一执行壳（`agents/shell.py`：默认 CLI，壳内可换 agent/API）、
  默认 API agent（`agents/drivers/api_agent.py`）、可插拔执行后端
  （`agents/drivers/` + `config/agents.example.json`）、系统自有转录
  （`store/transcripts.py`）、HTTP 接口（`scripts/agent-gateway.py`）、
  系统外信箱助手（`scripts/agent-inbox.py`）、跨平台沙箱策略
  （`core/sandbox_policy.py`），以及 `docs/AGENT-ADAPTER.md`、
  `docs/RUNTIME-ADAPTER.md` 与对应单测。
- 6.56.0 增补：项目级单工作区 + 写集并行（`flow/workspace.py`）、每层探索+执行、
  父级集成交付、C2/E1 分关、C4 改为宏观决策、根节点 F1 交付前终审、动态 Unit
  预算/深度，以及对应的 Quad 回归与文档更新。
- 6.57.0 增补：C1/C4 拆分契约（`flow/quad_decomposition.py`）——C1 未知项→
  explorer、purpose/deliverable、并行/串行理由；C4 children + aspects 项目解剖
  覆盖矩阵、孤儿分支与验收责任检查；子单元 contract 随树传递；拆错先退回
  重规划。新增 `tests/unit/test_quad_decomposition.py`。
- 6.58.0 加固：C1/C4 输入归一化与上限（task/children/aspects 数量、字段长度）、
  每个 task 的 write_set/deliverable 必须落盘、依赖引用/重名/自依赖/兄弟环预检、
  损坏 plan/decision 自动重建、已创建子树恢复等待、执行后禁止再拆；`tree_view`
  暴露 `child_contract`，新增 plan/decision 损坏与子树恢复事件。
- 6.61.0 优化：C1 规划附项目工作区清单；`verify_timeout_s`（60..1200）可声明；
  聚合 manifest 按路径去重并写 `task_runs` 审计摘要；调度器对退役依赖/子节点
  fail-closed；F1 终审排除退役/被替代 Unit；`_preorder` 改显式栈支持深树。

- 6.62–6.85 增补概要（2026-12-26 补记并核对；测试复验口径见 [TESTING-INVENTORY.md](TESTING-INVENTORY.md)，详见 [CHANGELOG.md](../CHANGELOG.md)）：
  - 6.62–6.64：任务书 + 确定性交付评分卡/结果卡 + 发布隐私扫描闸门（`flow/task_brief.py`、`flow/delivery_standard.py`、`ops/privacy.py`）。
  - 6.65–6.76：自适应 Unit 委派/typed handoff/typed ports、预算配额与规划证据包、attempt 策略阶梯、执行壳 `agents/shell.py` + `agents/drivers/`、转录 `store/transcripts.py`、沙箱网络策略、可移植 agent 注册表。
  - 6.77–6.80：删除 legacy unit 引擎/经典 pipeline/omniroute shim（Quad 唯一引擎）；MCP client、checker 跨家族独立、默认拒绝沙箱、人工闭环、结构化观测。
  - 6.81：overlay/ApiAgent 沙箱默认拒绝、控制台入口统一。
  - 6.84：七线整合（一致性/能力上限/可移植/Swarm 复用/自进化/产品 UX/可靠性安全）。
  - 6.85：Swarm 批次 13–70 全量纳入（工具审批、A2A、多触发源 intake、decision gate、guardrail 闭环、账本轮转、控制台十五面、OTel metrics 等）；核心运行期仍零第三方依赖。
  - 当前跟踪文件总数：**1076**（2026-12-30 结构接力栈合并 origin/main 实测；此前 1069（2026-12-30 结构收敛拆 scripts/flow.py 新增 `scripts/flow_loop.py`；此前 1068（2026-12-30 结构收敛拆 a2a_client 新增 `gateways/external/a2a_card.py`、`gateways/external/a2a_oauth.py`；此前 1066（2026-12-30 结构收敛拆 decision_gate 新增 `flow/decision_gate_store.py`、`flow/decision_gate_orca.py`；此前 1064（2026-12-30 结构收敛拆 autonomy 新增 `flow/autonomy_knowledge.py`、`flow/autonomy_seed.py`；此前 1062（2026-12-30 产品批3 新增 `flow/human_decision.py`；真实证明线批次3 新增 8 个文件：`tests/unit/test_agents_sdk_real.py`、`scripts/live-proof.py`、`config/webhook-proxy.{nginx.example.conf,caddy.example}`、`docs/{WEBHOOK_REVERSE_PROXY,LIVE_PROOF_RUNBOOK}_ZH.md`、`tests/unit/test_live_proof_{webhook_proxy,script}.py`；此前 1053（真实证明线批次1–2 新增 4 个真机/回归测试文件；此前 1049（2026-12-30 自进化二期新增 `flow/evolution_experiment.py`、`tests/unit/test_evolution_experiment.py`；此前 1046（2026-12-30 追加 console 回执页与打包/CI  smoke：`apps/console_outbox.py`、`tests/unit/test_console_outbox_view.py`、`tests/unit/test_packaging_smoke.py`、`.github/workflows/security.yml`；`git add` 后实测 `git ls-files`。此前 2026-12-29 复杂度收尾新增 7 个 helper 模块：`flow/plan_check_verify.py`、`scripts/agent_dashboard_http.py`、`runtime/sandbox_env.py`、`flow/decision_gate_approval.py`、`runtime/ast_executor_code.py`、`ops/checker_gate_prompts.py`、`gateways/model/policy_scoring/tuning.py`；`git add` 本批源码后实测 `git ls-files`。此前 2026-12-29 新增 `gateways/external/{a2a_server,a2a_wire}.py`、`apps/a2a_endpoint.py` 后为 1035；此前新增 `gateways/external/a2a_guard.py` 后为 1030；此前在 1024 基础上新增 `flow/benchmark_contracts.py`、`flow/trajectory_export.py`、`flow/eval_annotation.py`、`tests/unit/test_benchmark_contracts.py`、`tests/unit/test_trajectory_annotation.py` 共 5 个文件；此前拆分新增 `runtime/ast_executor_support.py`、`apps/swarm/doctor_support.py`、`flow/verify_command.py`、`limits_schema.py`、`flow/pilot_stats.py`、`scripts/integration-harness.py`、`docs/research/{prompt-eval,reliability,benchmark,integration}-20261229/` 共 25 个调研文件，以及本批拆出的 53 个支持模块（`apps/console_*`、`apps/swarm/{doctor,views}_*`、`agents/session_*`、`flow/quad_runner_*`、`flow/eval_paper_*`、`apps/life_*`、`apps/dashboard_data.py`、`gateways/model/policy_scoring/`）；prompt-eval 装置已从调研目录迁到产品测试区 `eval/prompt_eval/` 并新增 `tests/unit/test_prompt_eval.py`；docscheck 计数闸核对；`privacy-scan.py` Git 跟踪口径 0 命中；2026-12-28 历史口径为 892；2026-12-29 文档收敛新增 `docs/archive/{STATUS_BATCH_LOG,ROADMAP_UPDATE_LOG}_ZH.md` 2 个归档文件后为 1035））。
  - 2026-12-28 整理：移除内部 `analysis/` 工作分析、v7 设计草稿 `DESIGN-SPEC.md` / `DESIGN-PREVIEW.html`、内部清理计划文档；重写运行手册并同步全部文档与测试口径（`tests/unit` 275 个、`run-local` 325 通过 / 0 失败 / 31 跳过）。

## 排除

- `.git` 历史、`.venv`、缓存、数据库、模型/Provider 实际配置、`stack.env`、运行目录、Topic、日志、真实交付物和本机 profile。
- 私人研究与自主提案、历史架构归档、草稿截图、Pi 机器文档、个人模型管理/密钥查看脚本、桌面 Bot 服务、live 探针。
- Pi 工作树中未跟踪的个人研究提案文件。

## 发布副本中的通用化改动

- 将 `scripts/system_status.py` 的 Topic 根目录改为读取 `AGENT_STACK_TOPICS` 或 `AGENT_STACK_HOME`，否则按用户 home 推导。
- 将日报 Dashboard URL 改为 `AGENT_STACK_DASHBOARD_URL`，默认使用 loopback。
- 移除公开 installer 从个人相邻 FreeLLM 数据库读取网关密钥的行为，只允许显式环境/本机安全配置。
- 在保留源码副本中，将 systemd home 路径改为 `%h`，移除测试/技能文档里的个人路径和桌面认证信息。
- 新建 `.gitignore`，覆盖本机凭据、运行数据、状态库、日志和 Python 缓存。

## 验证边界

2026-12-11（6.56.0）本地 Windows 环境已跑通：`test_quad_unit.py` 44 项、
`test_quad_escalation.py` 43 项、`test_unit_tasks.py`、`test-unit-gate.py` 50 项、
`test_console_api.py` 123 项、`test_delivery_close.py` 12 项、`test_quad_cross_deps.py`，
以及 lint/docscheck/arch-map。这些用例覆盖共享项目工作区、写集不相交并行、
每层探索+执行与父级集成、C2/E1 分关、C4/F1、动态预算/深度和检查者开关；
bwrap、真实 git worktree 与 Linux 全量回归仍以 Pi/Linux 为准。

2026-12-11（6.57.0）本地 Windows 环境已跑通：`test_quad_unit.py` 46 项、
`test_quad_decomposition.py` 11 项、`test_quad_escalation.py` 43 项、
`test_unit_tasks.py`、`test_console_api.py`，以及 lint/docscheck/arch-map/
`test-architecture.py`。新增覆盖 C4 结构不完整退回重规划、C4 语义拒绝留在宏观
规划重拆、子单元 contract 传参、C1 并行/串行理由与未知项映射；Windows 上
`fcntl` 相关用例仍按既有边界跳过/报错，Linux 全量回归以 Pi 为准。

2026-12-11（6.58.0）本地 Windows 环境已跑通：`test_quad_unit.py` 52 项、
`test_quad_decomposition.py` 19 项、`test_quad_escalation.py` 43 项、
`test_unit_tasks.py`、`test_console_api.py`、`test_external_projection.py`、
`test_delivery_close.py`、`test_delivery_dispatch.py`、`test_migration_b0b.py`，
以及 lint/docscheck/arch-map/`test-architecture.py`。新增覆盖损坏 C4 决策重建、
未知依赖退回重规划、已创建子树恢复等待、执行后禁止再拆、旧版无 schema 计划
兼容、非法命令/依赖/并行度与 task 上限。Windows 上 `fcntl` 相关用例仍按既有
边界跳过/报错，Linux 全量回归以 Pi 为准。

2026-12-11（6.61.0）本地 Windows 环境已跑通：`test_quad_unit.py` 55 项、
`test_quad_decomposition.py` 20 项、`test_quad_escalation.py` 43 项、
`test_unit_tasks.py` 7 项、`test_console_api.py`、`test_depth_gate.py`、
`test_external_projection.py`、`test_delivery_close.py`、`test_delivery_dispatch.py`、
`test_migration_b0b.py`，以及 lint/docscheck/arch-map/`test-architecture.py`。
新增覆盖 C1 工作区清单、验收超时归一化、聚合 manifest 去重、task_runs 审计、
退役依赖/子节点调度失败、F1 退役过滤与深树遍历。Windows 上 `fcntl` 相关用例
仍按既有边界跳过/报错，Linux 全量回归以 Pi 为准。

2026-12-11（6.55.0）本地 Windows 环境已跑通新增单测：`test_agent_drivers.py`、
`test_agent_gateway.py`、`test_transcripts.py`、`test_execution_adapter.py`，
以及 6.54.0 的 `test_delivery_outbox.py`、`test_delivery_dispatch.py`、
`test_external_projection.py`、`test_child_context_budget.py`、
`test_topic_tag_callback.py`、`test_quad_cross_deps.py` 和既有的版本单一事实源
与指标测试。
这些测试覆盖回执幂等/退避/确认、Quad 关单收口与真实产物收集、外部拓扑投影、
父级上下文预算、跨父级依赖与隐式等待环；它们**不等于** Pi/Linux 上的全量回归，
也不替代真实 Hermes/Gateway 联调。

6.52.3 发布副本的公开记录是 **141 通过 / 14 失败 / 0 跳过**（11-26 清单，
未随 6.53.1/6.54.0 更新）。失败原因包括发布时排除的本机配置/退役文件/旧架构
文档/迁移 fixture，以及需要处理的深层旧流程交付传播、Quad 最终验收和过期
checker 测试替身。6.54.0 已补齐 `tests/fixtures/old-topic`、架构文档单测清单、
外部工具测试的新工具集合，并修正发布副本的合影例外清单；这些是发布边界修复，
不等同 Linux 全量复跑。2026-12-17 整理后，GitHub Actions CI
（`.github/workflows/ci.yml`）已在 Ubuntu、macOS、Windows 的 Python 3.12 上通过：
可移植离线回归 + 静态检查 + 架构锁 + 文档一致性。Linux/Pi 真机全量回归与真实
Hermes/模型端到端联调仍以目标部署环境复跑为准。

发布副本已清理 `__pycache__`/`.pyc`/`.localtest`（6.54.0）。但真实配置没有
纳入包，不能声称解压后开箱即连模型；部署仍须在目标机器配置并验证。

这是一份源码完整度较高、配置脱敏的审阅/开发包，不是已完成真实端到端生产验证的
稳定发行版，也不是解压即运行的发行包。

## 最终脱敏整理（2026-12-17）

- 移除 `tests/functest.sh` 中硬编码的网关密钥，改为从环境变量或
  `config/private/secrets.env` / `config/stack.env` 读取；同时移除已不在发布包内的
  `keys-view.py` 检查项。
- 移除 `bin/agent-stack` / `scripts/agent-dashboard.py` 的默认 magpie 口令，
  改为未配置时留空；`doctor` 不再默认读取个人目录下的 FreeLLMAPI 数据库，
  仅在显式设置 `FREELLMAPI_DB` 时显示上游明细。
- 移除 `.github/FUNDING.yml` 中的个人 GitHub 账号，改为占位模板。
- 清理文档、配置、测试与脚本中的个人路径、个人用户名、内网 IP 与个人设备标识；
  `docs/PROJECT-MAP.md` 重写为不含本机路径的仓库地图。
- `config/stack.env.example` 补全核心网关、控制台、直连供应商与消息平台的全部
  占位键名，真实值统一放 `config/private/secrets.env`（目录 700 / 文件 600，已忽略）。
- 清理全部 `__pycache__` 与 `.pyc`；修正 systemd 模板中失效的架构文档链接。
- 重写中英文 README，替换横幅并新增 `docs/assets/architecture.svg`，补充 Why、
  Configuration、FAQ、Roadmap 与项目状态说明，便于首次访问者快速理解。
- CI 改为 Python 3.12 × Linux/macOS/Windows 矩阵（`fail-fast: false`），安装
  PyYAML 与测试用 Git 身份；修复脚本对 `~/agent-stack` 的硬编码路径、注入式测试
  在 Linux 沙箱下的夹具、macOS `F_GETPATH` 读取、Windows 文件缓存测试时间粒度、
  R1 历史评测臂入口，以及部署专属检查在 CI 环境中的显式跳过。
- 提交前仍应执行 `docs/SECURITY_AND_GITHUB_ZH.md` 的上传前检查，并在目标 GitHub
  仓库确认最终提交、Actions 日志与 Git 历史中没有敏感值。

### 发布卫生闸门（2026-12-17 补充）

- 新增 `src/agent_stack/ops/privacy.py` 与 `scripts/privacy-scan.py`：把
  「上传前检查」落成可重复执行的确定性闸门（私钥块、token 前缀、Bearer 令牌、
  个人 home 路径、私网 IP、真实邮箱、被跟踪的敏感文件名）；证据脱敏，默认扫
  Git 跟踪文件，支持 `--staged` / `--all` / `--json` / `--stack`。
- 接入 CI（`.github/workflows/ci.yml`）、PR 模板与 `AGENTS.md` / README /
  TESTING-INVENTORY / SECURITY 文档；单测 `tests/unit/test_privacy_scan.py`
  钉住每类规则能报、占位符不误报、证据不回显原值、真实仓库 0 命中。
- 修正 `SECURITY.md` 中「tracked files 泄漏扫描」的不准确描述（原 `doctor`
  只扫模型可见配置文件），并重写 Issue 模板，明确禁止粘贴密钥、`?t=` 令牌、
  私密日志与个人信息。
- 全仓扫描结果：548 个跟踪文件 0 命中（当时口径；2026-12-26 复核为 828 个；2026-12-28 整理后复核为 **892 个跟踪文件 0 命中**；唯一历史误报是 `ag_contract.py` 注释里的 `C:/Users/...` 省略写法，已归入占位符白名单）。

### 2026-12-28 整理与发布复验

- 公开树移除内部工作分析（`analysis/`）、未进入现役的设计草稿（`DESIGN-SPEC.md`、`DESIGN-PREVIEW.html`）与过时的内部删除计划文档；历史内容保留在 Git 历史中。
- `docs/系统运行手册-当前实现与验收状态.md` 更新为当前 v6.85.0 实现；`docs/README.md` 重建索引并区分当前文档与历史只读文档；`docs/adr/0006–0010` 去掉指向已移除内部评审稿的链接。
- 公开仓库仅包含源码、离线测试、通用配置样例、服务模板与公开文档；个人模型配置（`config/agents.json`、`config/hermes-profiles.json`）、`config/private/`、运行数据、`topics/`、`deliverables/`、`.workbuddy/`、`.localtest/` 与缓存均不进入版本库（`.envrc` / `environment.yml` 是通用 conda 开发环境模板，使用 `$HOME` 变量）。
- 发布前复验：`tests/run-local.py` 325 通过 / 0 失败 / 31 跳过；`lint`、`docscheck`、`privacy-scan`（Git 跟踪口径）、`arch-map --check`、`test-architecture`、`entrypoint-check`、`hygiene --summary` 全绿；真实 Topic `e2e-multi-1228`（10/10）与 `e2e-split-1228`（21/21、3 子 Unit + 根整合）均 `closed/succeeded`、scorecard 100、F1 pass。

