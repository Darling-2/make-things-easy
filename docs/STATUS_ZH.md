# 系统现状（STATUS）

> 更新：2026-12-30 · 当前版本 **6.87.0**（`pyproject.toml` / `src/agent_stack/__init__.py` / `CHANGELOG.md` 三处一致）。
> 本文件是**当前口径**；版本历史见 [CHANGELOG.md](../CHANGELOG.md)。
> 验收范围：Linux / macOS / Windows 三平台均用原生机制实现（bwrap / Seatbelt / AppContainer+Job Object、systemd / launchd / Task Scheduler、flock / LockFileEx、libproc / GetProcessTimes）；macOS 本机跑全量回归与静态闸门，Linux/Windows 由 GitHub Actions 三平台矩阵 + `cross-platform-smoke` 真机验证（CI run 以 Actions 实际结果为准）。
> 测试阶段路由：本机忽略配置可将角色路由到单一模型；同模型独立上下文检查沿用单家族降级机制（阈值 0.75），跨家族检查能力保留在配置/代码中。

## 当前状态速览（2026-12-30）

**定位**：确定性控制面 + 任意 agent 执行的自托管自主多 agent 交付系统；Quad 是唯一交付引擎，模型只生产，程序掌握状态、验证、合并与交付权威。

**已落地（以代码与闸门为准）**：
- **引擎**：递归 Quad Unit 树，Unit 九态状态机、C1/C2/E1/C3/C4/F1 独立闸门、自适应委派与探索后重规划、typed spec/handoff/port、子树预算信封与硬预算闸、合并前验绿与失败局部化。
- **legacy 收口**：legacy unit 引擎与经典 pipeline 的退役模块已物理删除（清单 `scripts/arch-map.py::RETIRED_LEGACY_MODULES` 共 10 项：`unit_runner` / `decompose` / `microfix` / `turnaround` / `budget` / `assembly` / `delivery_gate` / `escalation` / `slots` / `workstream`，其中 v6.86 删除 6 个共 2461 行），arch-map 退役闸防复活；`flow/runner.py` 是推进器入口、`flow/final_review.py` 是现役 F1 终审实现，均非 legacy 模块；legacy Topic 由 intake 显式拒绝，`scripts/legacy-drain.py` 只读观测遗留记录。
- **安全与外部接入**：三平台原生默认拒绝最小可见沙箱（Linux bwrap / macOS Seatbelt / Windows AppContainer + Job Object；verify 默认无网络；`sandbox: auto` 缺后端即 fail-closed）、冻结区 fail-closed、工具执行审批、决策闸门、护栏裁决、账本轮转、A2A 客户端/服务端与 Agent Card、A2A OAuth2 `client_secret_basic`/`client_secret_post` 与 RFC 8414 metadata 发现、多触发源（GitHub/Slack/Linear）、MCP client 与工具面审计、OTel traces/metrics/logs 导出。
- **信任边界批（2026-12-30）**：脱敏单源、非沙箱会话 env 白名单、MCP 分级只升不降、permission gate 禁超时自动批准、坏 limits restrictive、decision gate 默认开、webhook 无签名拒绝、verify 硬黑名单+env 白名单、交付包密钥闸、push 专用凭据+A2A 归属主体化、SSRF 编码拒绝、出站禁重定向、账本 0600（`test_trust_boundary.py` 127 checks）。未证明：通信矩阵/工具审批默认关、sender 凭证化、Windows ACL/.bat。
- **交互协议（6.87.0）**：QUESTION 提问建 decision gate 且推进默认咨询、裁决答案回注 prompt；route_to 先遣侦察真消费；返工指纹内容键跨轮收敛、objective 反馈合并、checker 跨轮缺陷记忆与 convergence 指标、申辩内容键摘除；子 Unit 层级状态不下沉、动态委派契约 finalize 合并、READY 载荷注入；compact_context 字段级装配；CI 五平台为绿证据。
- **三平台原生能力（2026-12-30）**：macOS Seatbelt 沙箱、Windows AppContainer + Job Object 沙箱与每会话 overlay 副本、`ops/services.py` 统一用户服务（systemd / launchd / Task Scheduler）、Windows `LockFileEx` 文件锁 / 原生判活与进程树终止 / 真实资源读数、Windows 原生入口 `bin/agent-stack.{py,cmd,ps1}`；`run-local` 不再按平台整文件跳过（仅剩仓库外 Hermes 外部依赖跳过），CI 三平台矩阵 + cross-platform-smoke 实跑；诚实边界见 AGENTS §9。
- **交付与观测**：任务书 `BRIEF.md`、转录与脱敏捕获、attempt 账本与策略阶梯、交付评分卡/RESULT.md、交付 outbox 幂等回执、控制台 `/console`（13 页签含 delivery-outbox 回执页）与任务驾驶舱 `/cockpit`（提交/介入/验收/决策全通）；2026-12-30 产品四批：驾驶舱闭环、上手一条龙（setup --init 接 bootstrap 发现）、决策写者结构化迁移、console 总览与驾驶舱同源收敛（hero/待办卡/标签表单一事实源）。默认入口仍 `/console`，是否升驾驶舱待用户决定。

- **工程收口（2026-12-30 续）**：src 裸 `Path.home()` 全量分类并由 `test_v682_closure.py` [I] 白名单闸锁定，修掉 `agents/context.py` CodeBuddy 遥测跨隔离读宿主 `~/.codebuddy`；`docscheck.version_drift` 扩面到 README 中英/AGENTS/desktop 包清单与说明（ACP `clientInfo.version` 改走 `__version__`）；`scripts/live-proof.py::cmd_magpie` 拆为参数/探活/请求/证据/结局 helpers（并补编排单测）后 hygiene 复杂度热点（≥40）归零。
- **Python CLI 收敛第一批（2026-12-30）**：新增 `src/agent_stack/apps/stack_cli.py`，把 `version/tasks/keys/unit/tools/inbox/agents/task` 的 POSIX bash 内联实现改为共享 Python 模块；`bin/agent-stack` 仅保留 `-m` 薄壳，Windows `bin/agent-stack.py` 复用同一模块。`unit` 直接执行仍保持原 bash 退出码 0，doctor 聚合通过 `AGENT_STACK_UNIT_PROBE=1` 获得非零失败信号；`--help` 明确剩余命令仍在 bash/scripts/平台服务后端。新增 `tests/unit/test_stack_cli_parity.py`，用隔离 `AGENT_STACK_HOME/AGENT_STACK_ROOT` 做双路径 parity、密钥不泄漏、空格/Windows 路径安全与不一致负向检测。`tasks` 拆为 `_quad_row`/`_legacy_row`/`_read_json_dict` helpers 后复杂度热点归零。
- **出站 Webhook 通道（2026-12-30）**：`gateways/external/outbound_webhook.py` 默认关闭，支持 HMAC-SHA256 时间戳签名（±300s 防重放）、稳定幂等键、有限指数退避与 429 `Retry-After`、禁重定向/禁环境代理、SSRF DNS 分类与 allowlist、密钥仅 env:/secret: 引用、日志脱敏，并接入 `flow/delivery_dispatch.py` 交付终态与 outbox 重试/死信分类；`config/webhooks.json` 出厂默认关闭，`config_cli validate/warnings` 复用同一通道唯一实现；连接层 IP 钉扎已补齐（每端点整轮仅一次 DNS 解析，TCP 直连校验过的 IP，Host/SNI 仍用原域名，多地址按序故障转移）。已知边界：仅 loopback 与离线假解析/假连接验证，尚未联调真实公网端点；解析当下权威 DNS 可信性、证书钉扎/DoH 等仍未覆盖（见 [OUTBOUND_WEBHOOK_ZH.md](OUTBOUND_WEBHOOK_ZH.md) §7）。
- **OTel logs 导出面（2026-12-30）**：`apps/otel_logs.py` 纯 stdlib OTLP/HTTP JSON `/v1/logs`，从 attempts/topic 事件/转录/可选 calls 派生，真实时间戳缺失不补造、trace/span 关联不可证明时留空、失败与 partialSuccess 不写成功 marker；默认关闭，支持 env/CLI/`--dry-run`，接入 flow/dashboard/doctor 开关与控制台详情。
- **配置校验深化与工程卫生（2026-12-30）**：`config validate` 覆盖全部 21 个顶层 JSON + runtime schema（通用叶子/env 名/URL/密钥形状/大表摘要），model-provenance 哈希与坏 manifest 纳入硬校验，`config warnings` 覆盖 active 与 example agents + webhook 未知字段；收敛 6 组 small_dups，新增英文入门指南 `docs/BEGINNER_GUIDE_EN.md`；生成模型数据出 git 评估结论为暂不移动（见 §8.4）。
- **五批整合（2026-12-30）**：五条并行 worktree 分支已按序合入 main，并修复整合缺陷：`views_common.py` 恢复 `datetime` re-export（修复 swarm 视图导入链）、`config/webhooks.json(+example)` 登记进 `discovery.REQUIRED_RESOURCES`/pyproject data-files、`config_cli` 接受 `secret:` 与 `_ref` 裸环境名引用、`tasks` 复杂度拆分、`test_v678_reuse` 入口断言改指 `stack_cli`。
- **验收强度透出 + Python 3.13+ 兼容（2026-12-31）**：Quad 唯一引擎链路恢复弱验收端到端披露（checker 合同材料 `### ⚠ 验收强度` 块、C1 `unit.acceptance.strength` 事件、交付 manifest/README/控制台、F1 评分卡 verification detail；只披露不硬拒；`flow/unit_acceptance.py::plan_acceptance/node_plan_acceptance`）；修复 `runtime/sandbox_windows.py::normalize_windows_path` 在 Python 3.13+ 把单反斜杠 root-relative 路径当相对路径、导致 POSIX 宿主 `HOME` 下 `build_spec` 抛错（macOS Python 3.14 全量回归原 1 失败→0 失败；383 通过 / 0 失败 / 4 跳过）。
- **真实任务试跑（2026-12-31，Topic `mte-intro-video`）**：用真实 doubao CLI 跑完 60 秒中文介绍视频交付（`closed/succeeded`，scorecard 100，F1 干净快照复验 14/14 verify 通过；主片 64.91 s 1920×1080 + 竖屏 1080×1920 + 封面 + storyboard/research/README/promo/evidence）。过程中暴露并修复的通用缺陷：setup 严格沙箱预检与最小 profile 补建、`env node`/Homebrew `libnode` 工具链闭包、人工 resume 清熔断计数、大 manifest 截断 verify 证据（`prompt_pack._compact_shrink`）、F1 快照 symlink/overlay 失败（`final_verify._overlay_tree`）、交付密钥闸把家目录 PII 与 `key=lambda` 等代码散文误拒 80 文件（`obslog.secret_material_hit`，重打包后 `secret_refused` 80→0）。未解/后续：strict Seatbelt 对第三方 Node CLI 运行期足迹仍不兼容（本次操作员显式 `sandbox=off` 留痕后恢复 auto）、会话超时丢工作树重试、父级子拆分后原 executor 任务重复、单家族 checker 全程降级；完整 16 项问题与证据见 `docs/REAL_RUN_INTRO_VIDEO_2026-12-31.md`。本批全量回归 383 通过 / 0 失败 / 4 跳过。
- **真实任务反馈驱动的通用优化（2026-12-31，第二批）**：针对交付反馈（报告 incomplete/乱/文件多、prompt 截断读不全、成片与音质一般、Unit 树仅 1 层、闸门重复烧 token、内容偏题/AI 味/防御性重）做根因修复（记录见同文档 §6）：① 任务书确定性抽取 `【交付物/事实/期望】` 分区替代通用模板，新增 `experience` 受众/质量 rubric，`honesty`/d4 区分内部报告与主交付物正文；② checker/planner 材料改结构化优先收缩（`compact_json`/`compact_plan_json`/`compact_document`/浅层优先 manifest），不再腰斩 JSON/截掉 verify 与限制节（真实数据重算 C1 12.7K 含全部 t1–t6、C4 13.3K 含限制节、F1 9.1K 含事实）；③ 执行/反向阶段收尾确定性跳过 Macro-Planner+C4（保留 C4 reject 复判与根 F1），direct 快车道不再白付宏观两次调用；C1 明确多交付面应拆/选 standard 但**不强制树深**，C1/C2 保持分离不合并；④ 交付收集跳过 vendor/缓存/临时物、`too_large` 与历史声明残留记 `skipped` 不算缺件、changed_files 不进 declared、README/RESULT 分组摘要+主产物优先（重打包本 Topic：complete、missing 0、617→204 文件、README 137 KB→14.8 KB）。诚实边界：未重做视频，观感/听感需下一次真实任务验证；§3 的沙箱/超时/单家族等未解项仍在。
- **结构性递归与本地调研（2026-12-31，第三批，纠偏）**：按反馈撤回「把项目事实/过程质量要求抽进 brief 提示词、用提示词提醒反思」的做法（§6 的 facts/user_expectations/experience rubric 注入与闸门话术已移除），改为抽象结构机制（记录见同文档 §7）：领域分支（根直接 build/integrate 且多写集/大预估）不能 direct 跳过探索，C4 进入制作前必须有本地调研证据或拆出 `discover/reference/design` 调研设计子 Unit + 依赖它的 `build/integrate` 交付子 Unit（确定性闸门退回重规划不烧产品轮，最多 3 次转常规拒绝）；调研叶子确定性收口并跳过 assembler/C3；拆分时父级与子 Unit 写集重叠的 executor 由子接管（修重复劳动，保留父级独有集成）；每 Unit 每角色首跑写 `unit.session.capabilities` 审计事件（明确 web_search/toolsets），调研分支探案例/规律/成熟工具/方案能力可见。新机制经 mock 全链路 + 真实首轮 Unit spec 判定 + 108 项 quad 单测验证；未重跑真实 doubao 任务，需下一次真实任务验证效果；§3 未解项仍在。
- **终审材料保真：质量合同不省略 + 主交付物正文直读（2026-12-31，第七批）**：① `contracts/brief.py::_fit_prompt_sections` 改「每节保底可见 + 短节结余按权重补给长节」，修复真实 F1 材料中「质量评分标准/DoD/约束」被预算挤成省略章节、终审看不到质量 rubric 的问题（质量 rubric 权重 12→20，C1/C4/E1/F1 同受益）；② 新增 `flow/deliverable_samples.py` 并注入 F1 材料：按浅层/文档优先摘录最多 4 个主交付文本产物前部 + 非文本产物路径/大小（限制工作区内、拒绝符号链接、跳过 vendor/缓存/内部报告），让终审直接看真实产物而非只读生产者报告。测试：task_brief 15/0（新增预算保真）、delivery_completeness 23/0（新增采样与 F1 注入）；未重跑真实任务，终审质量改善需下一次真实任务验证。

- **Topic Field Guide 探索→下游交接（2026-12-31，第六批）**：新增 `flow/field_guide.py`，把已完成 explorer 交付（`research.md` 等）中的环境实测/工具路径/约束风险/推荐路线/对标基准确定性抽取为有界 `<topic>/FIELD_GUIDE.md`，注入 `_context_text`（C1/C4/汇总/handoff）、`_checker_contract_text`（C1/C2/E1/C3 检查材料）、`_run_session`（executor/explorer/assembler 提示词）与 F1 终审材料；失败/未验探索、工作区外路径不进入；无探索产出为空对老流程零影响。解决真实试跑“探索已证实 verify 沙箱路径，下游规划/验收未消费”的交接断点（动态发现的事实，不预置项目事实/质量要求）。测试：`test_quad_artifacts.py::FieldGuideTests` 3 项；未重跑真实任务，下游消费效果需下一次真实任务验证。

- **项目文件夹 Unit 视图 + 持续改进/自主 RSI（2026-12-31，第五批）**：① 项目文件夹 `<topics>/<project>/` 增加可读视图：`units/<unit_id>/{README.md,manifest.json,files/}`（**并行兄弟、不嵌套在父 Unit 下**：稳定 id、重挂/替换不搬家、Windows 路径、控制面/交付包本就按 unit_id 平铺）、`PROJECT.md`（版本表 + 缩进 Unit 树）、`units/tree.json`、`versions/vN/`；`nodes/` 内部状态与 `workspace/` 不变；交付收口自动同步（已有 `mte-intro-video` 已物化 4 个 Unit 文件夹 + PROJECT.md/versions/v1）。② 项目标签 `rsi`/`improve`/`continuous`/`持续优化`/`持续提升` 开启持续改进：成功后自动派 `<project>-vN`，复制上一版 workspace 基线并提交 baseline commit、附 `previous_delivery/` 报告摘要，版本保留不覆盖；`autonomy.tick` 兜底补派、同项目单在飞、FAILED 不续版、达到 `max_iterations`/关闭标签停止（可调高上限继续）；CLI `flow improve <topic> --tag/--target/--max-iterations/--status/--advance/--off` 与 `flow submit --tag...`。诚实边界：不自动判定“达到 AAA”，停机上界由用户标签/目标/上限控制；新版依赖 `agent-flow` 引擎调度；新代码经 21 项交付单测（含布局/RSI 全流程）与静态闸门验证，尚未真实跑多轮迭代。

**验证口径**：
- 测试清单：`tests/unit/` **307** 个 `test_*.py` + `tests/` **75** 个顶层 `test*.py`（2026-12-30 五批整合后实测，与 [TESTING-INVENTORY.md](TESTING-INVENTORY.md) 及 docscheck 计数闸一致）。
- 五批整合后主工作区全量回归（2026-12-30，conda Python 3.12.16）：`tests/run-local.py` **382 通过 / 0 失败 / 4 跳过（EXIT=0）**；`lint` 525 文件、`docscheck`、`privacy-scan`（1156 个跟踪文件 0 命中）、`arch-map.py --check` 0 失败、`entrypoint-check`、`test-architecture` 64/0、`test-layering` 15/0、`hygiene --summary`（死代码 0 / 复杂度热点 0 / 上帝模块 0）全绿；桌面冒烟 `node desktop/scripts/smoke.mjs` 全部视图渲染通过。
- 深度合并基线（2026-12-30：origin/main #13..#30 + 三平台原生能力 `feat/cross-platform` + 本地桌面工作台/子智能体式简报/实时会话线）本地 macOS 全量回归：**378 通过 / 0 失败 / 4 跳过**；PR/CI 以 GitHub Actions 实际结果为准。

**未做项（摘要，详见 §8 / §9）**：
- 真实 equal-budget 单 agent 对照 pilot 尚未运行（Quad 优于单 agent **未证明**；目前只有 fake executor harness 证据）。live 一键路径接线阻塞已修（见 §8.1），但真实 pilot 仍未跑。
- 真网关 HTTP（真账号供给）/ 真 Orca 桌面端 / 公网真远端 A2A / 真 OAuth IdP / 真 GitHub/Slack/Linear webhook 公网联调未完成（反代形态样例+威胁模型+本地真 HTTP 模拟已落地，见 [WEBHOOK_REVERSE_PROXY_ZH.md](WEBHOOK_REVERSE_PROXY_ZH.md)；出站 webhook 通道已落地但默认关闭、仅 loopback/离线假连接验证、真实公网端点未联调（连接层 IP 钉扎已补齐），见 [OUTBOUND_WEBHOOK_ZH.md](OUTBOUND_WEBHOOK_ZH.md)）；需用户设备/密钥的四件（pilot k=1 smoke/Orca 真派/magpie 429 消化/overlay bwrap≥0.10）一键脚本 `scripts/live-proof.py` 与判读标准 [LIVE_PROOF_RUNBOOK_ZH.md](LIVE_PROOF_RUNBOOK_ZH.md) 已落地，四件本身待真机真账号跑；MCP 真包、官方 A2A SDK 本地服务、真 OTel collector 已联调（§8.2/§8.8）。
- Linux / Pi 真机全量验收本轮不做；三平台 CI 绿证据以 Actions 为准。
- **覆盖率棘轮已落地（2026-12-30）**：`scripts/coverage-gate.py`（核心 `src/agent_stack/apps/coverage_gate.py`，纯 stdlib、执行走 ExecPort）为 `tests/run-local.py` 子进程链采集 `src/agent_stack` 行覆盖（`coverage` 仅 CI 测试工具，运行期零依赖不变），CI 单条 ubuntu `coverage-ratchet` job 报告+拦截；基线 `tests/coverage-baseline.json`（本机 macOS Python 3.12 实测 80.42% → 保守基线 80.0%），低于基线退出 1、`--update-baseline` 显式更新且默认拒绝下调。产品面收敛仍在进行：Python CLI 第一批已落地，其余命令与 dashboard 体量收敛、生成模型数据出 git 未完成。
- 真实运行数据积累前，委派/调度/校准阈值未经实证校准；探索者/管理者提议质量未实证。

---


## 1. 定位

一句话：**确定性控制面 + 任意 agent 执行**的自主多 agent 系统。
程序掌握权威（拆分、预算、验证、合并、交付、终止），模型只负责生产；
模型说"完成"不算数，确定性验证和独立 checker 说了才算。

- 不是角色扮演流水线，不是 swarm：Unit 是可调度、可验证、可恢复的
  **工作契约**，不是模拟岗位。默认一个能干的 lead，拆分要过经济学闸门。
- 拆分判据：并行 + 上下文隔离 + 风险隔离收益 > 协调 / 交接 / 聚合 /
  检查 / token / 延迟成本，才拆。
- 便携插件形态：任意设备、任意 agent/API、每 Unit 可混用不同 agent
  （一个 Unit 用 Claude、另一个用 Codex），协议优先于 SDK，不锁厂商。
- 运行期零第三方依赖：Python ≥3.10 标准库 only（`pyproject.toml`
  `dependencies = []`）。当前代码规模以 `python3 scripts/hygiene.py --summary`
  实测为准（架构拆分持续进行，不在文档里固化易漂移的行数）。

三条不变量：

1. **生产 / 判断分离**——执行者不能给自己判卷，checker 由控制面派发。
2. **程序拥有权威**——预算、深度、依赖、验收、合并全部 fail-closed。
3. **失败不是成功**——降级、部分交付、未验证都显式标注，不伪装。

## 2. 架构分层

依赖只能向下，由 `tests/test-architecture.py` 的 AST 检查和
`scripts/arch-map.py --check` 锁死（分层事实源为 `scripts/arch-map.py`）：

```
contracts → ports → runtime → gateways → agents → flow → apps
                         ↘ store（横切持久化，只被上层调用）
                         ↘ ops（横切治理/审计，不反向依赖 flow 业务）
```

| 层 | 职责 |
|---|---|
| `contracts/` | 零依赖数据形状：Unit 九态、typed spec/handoff/port、brief、proposal、serde 白名单 |
| `ports/` | IO 边界：exec、filelock、state、event、obslog、process、clock |
| `runtime/` | 三平台原生沙箱（bwrap/Seatbelt/AppContainer+Job Object）、容量准入、liveness、平台资源指标、路径推导、AST 执行降级层 |
| `gateways/` | 模型供给、消息队列+通信矩阵、外部接入（A2A/triggers/账本轮转）、MCP client 与工具面 |
| `agents/` | 角色适配、执行壳、驱动（CLI/HTTP/mailbox/API/Orca/Agents SDK）、guardrails、工具审批、注册表发现 |
| `flow/` | 控制面主体：Quad 引擎、委派、预算、自治双角色、校准、人工干预、decision gate、A2A 委派、交付 |
| `apps/` | 控制台只读数据层、Swarm 视图投影、swarm doctor、OTel traces/metrics/logs 导出、发现、config CLI |
| `store/` | Topic/Quad 持久化（CAS、原子写）、outbox 回执、transcripts、session items |
| `ops/` | 引擎判定、租约、审计、docscheck、privacy |
| `core/` + `llm/` + `config.py` + `limits.py` | 执行模板、配置、限额合法域（`config/limits.json` 为值） |

入口面：`bin/agent-stack`（主 CLI）、`scripts/flow.py`（推进器）、
`scripts/autonomy.py` / `manager.py` / `life.py`（自治）、
`scripts/agent-dashboard.py`（控制台，统一入口 `/console`，
`/flow`、`/obs` 为命名子视图）、`scripts/agent-gateway.py`（HTTP :9300）、
`scripts/agent-bridge.py`、`scripts/agent-inbox.py`、
`scripts/supervisor.py`、`scripts/quad-bench.py`（同预算基准）。
完整清单见 [ENTRYPOINTS.md](ENTRYPOINTS.md)。

数据在仓库外：`~/topics/`、`~/life/`、`~/builder/worktrees/`、
`~/deliverables/`、`~/delivery-outbox/`、`~/agent-stack-mailbox/`。
密钥只进 gitignored 的 `config/private/` 或环境变量。

## 3. 运行流程

```
目标（人 / 外部 / 自主提议）
  → intake（幂等落盘、任务书 brief、分级）
  → Unit 树拆分（委派经济学闸门：收益 > 协调成本才拆）
  → 每 Unit 按 spec.agent 选 agent（Unit > 角色 > 默认，降级显式标记）
  → 隔离 worktree 执行（沙箱默认拒绝最小可见）
  → 确定性验证（verify_commands；direct 模式必须有可执行验收）
  → 独立 checker（默认跨模型家族；单家族降级提阈并留痕）
  → verify-green 合并（确定性 git merge 优先，合并后复验）
  → 聚合 → F1 单根终审 → 交付 ~/deliverables/<topic>/ + outbox 回执
```

Unit 九态（`contracts/unit.py` 的 `QuadPhase`，合法转移表锁死）：

`INIT → MICRO_PLANNING → EXPLORING → AGGREGATING → MACRO_PLANNING →
EXECUTING → WAITING_CHILDREN → COMPLETED / FAILED`

闸门：C1 微计划、C2 仅探索、E1 工件、C3 聚合、C4 拆分/执行/收尾、
F1 单根终审。执行模式 direct / standard / full；rubric-only 任务自动
升 standard；客观验收失败不再调用无权豁免的 checker。

关键语义：

- 一 Topic 一工作区；`write_set` 软划分 + 提交/合并闸，不是 OS ACL；
  并行任务用轻量 worktree/分支乐观并发，verify-green 才合并。
- Unit 目录分 `private/`、`forward_out/`、`reverse_out/`（正反向交付）；
  父级持有兄弟接口契约 `contracts/`，ContractCR 协商至多 2 轮；
  typed port 指纹变化使旧 READY 失效，形状不对不能假兼容。
- 上下文三层摄入 + FTS5 `search_archive` + 审计过的 `inspect_artifact`；
  规划器可先调查（有界只读摘录，至多 2 轮）再分解。
- 动态委派：执行期 lead 可追加子 Unit（每 Unit ≤3 波），政策拒绝者
  不得委派；`depends_on` 跨父级允许，未知/祖先/失败/退役/自指/成环
  全部 fail-closed。
- 调度连续补位（任一 Unit 完成立即补入下一个 ready）+ 价值/老化评分，
  低扇出 Unit 不无限饥饿；容量准入走 `runtime/capacity`。
- 失败定位与部分交付诚实标注；降级部分不能通过 F1。

## 4. 六目标逐项现状

### 4.1 自主（探索者向外 / 管理者向内）

双角色按定义实现于 `flow/autonomy_roles.py` + `flow/autonomy.py`：

- **探索者向外**：高强度上网者。8 个能力缺口主题（编排/验证/上下文/
  沙箱/观测/供应/基准/工具协议）生成结构化研究任务，GitHub/arXiv/文档
  三源 fetcher（协议化可注入、限速、24h 缓存、来源标注），对比后产出
  `adopt / adapt / reject` 结构化提议（来源/证据/与自身差异/预期收益/
  成本/风险）。无来源拒绝入库；无网明确 `degraded` 不伪造。深度对比
  默认走模型 analyzer（提议只能引用实际取到的文档，防伪造来源），
  确定性相关性评估作降级并标注。
- **管理者向内**：监控自身内部系统。采集 attempt 账本、失败模式 Top5、
  checker 分歧、token、停滞、topic 相位、代码规模指标，阈值规则产出
  带证据数字与根因假设的内部提议；指标不足不硬凑。
- 两者节奏与配额分离（探索者默认 1h / 12 次每天 / 每轮 fetch 预算 6；
  管理者 6h / 4 次每天，限额在 `limits.py` 合法域内）；管理者发现的
  弱主题优先喂给探索者——向内发现问题、向外找答案。提议统一队列、
  新颖度去重（`flow/progress_ledger.py`）、经 discovery 检查者审查后
  经 Quad intake 落地，自进化与交付同一条链。
- 停滞检测（Magentic-One 式进展账本）与 attempt 策略阶梯（缺陷指纹、
  换会话/换策略/禁原样重试）在判定后落事件。

未证明：探索者 fetcher 与模型 analyzer 未实网/真机验证（fake
fetcher/runner 测试）；真实运行数据积累前，提议质量未经检验。

### 4.2 高效

- 委派经济学闸门（`flow/quad_delegation.py`）：默认 solo，形状
  solo/scout_solo/fanout/pipeline/tree/tournament 按收益成本净值选。
- 子树预算信封（`flow/budget_envelope.py`）：`budget_share` 沿路径
  相乘下沉，85% 软上限禁新委派并压并行、保留 15% 整合/终审；
  token/wall **硬预算闸**：同锁预留结算，并行预留超限整单拒绝
  fail-closed，六个派发点 try/finally 结算。
- token 预算单一事实源（`core/token_budget.py`，`b30759e`+`2f19802`）：
  按角色分档（探活/文本/JSON/裁判/规划/交接/管理者/API agent 等），
  推理模型 reasoning 计入 `max_tokens` 的口径全仓统一；空回复/截断
  （EMPTY/TRUNCATED 标记）有界升档重试一次、上游以输出上限拒收时
  有界降档一次，截断不把健康模型打进冷却。src 与 scripts 均无裸
  `max_tokens` 数值（`test_v682_closure` 扫描锁死）；无消费点的
  limits digest 旋钮已删，不留会撒谎的开关。
- 用量接缝（`2f19802`）：网关每次真发 HTTP 的 usage 经 contextvar
  收集器（`gateways/model/attempts.py::collect_usage`）回流 Quad
  派发结算——LLM/checker/交接摘要的真实 tokens 入硬预算账（此前
  记 0）；上游不回报 usage 的尝试计 `usage_known=False`，实际值
  标注为下界不冒充完整。CLI 会话用量仍走会话账（见 §8.3）。
- 校准有界自动调阈（`flow/calibration.py`）：样本门槛（solo/split
  各 ≥20）、信号阈、单步+绝对区间双封顶、留痕、可回滚；委派与调度
  真读校准值。真实账本积累前基本不触发（门槛保护）。
- 同预算基准骨架（`flow/quad_bench.py`）：Q1 Quad 臂可跑，但只有
  fake executor（`capability_claim=false`）；隐藏验收、配对统计就绪，
  真实 pilot 未跑——**系统优于单 agent 这一点尚未证明**。

### 4.3 结构清晰

- 分层 AST 锁死（见 §2）；typed spec/handoff/port；一角色一文件；
  执行壳与驱动分离，换 agent 不动流程。
- Quad 是**唯一引擎**：legacy unit 引擎与经典 pipeline 已删（见 §6），
  legacy topic 明确抛 `LegacyEngineRetiredError` 拒绝，不假装兼容。
- 便携插件：`agents/registry.py` 按 PATH 发现本机
  claude/codex/hermes/gemini/opencode/aider 等；`gateways/model/
  external_gateway.py` 预设 magpie（`127.0.0.1:3425`）、LiteLLM
  （`127.0.0.1:4000`）、ollama、openrouter，只认 OpenAI 兼容协议、
  不存密钥；MCP stdio JSON-RPC client（`gateways/mcp.py`）+ 工具面
  注入（`gateways/mcp_tools.py`，调用经控制面审计）。
- 字段保真（`b30759e`）：契约未知字段保留在 `_extra` 并由
  `to_dict()` 写回（新版数据被旧版读—改—写不丢字段），已知字段
  覆盖同名 extra 不可冒充；spec 的 `name/shape`（校准分组键）、
  port 的 `description`/顶层 schema、Event 扁平+嵌套 payload
  并存保留，文本字段列表逐项拼接不再塞 Python repr。
- 仍显重：`scripts/` 仍含较多运维/兼容脚本（按需手动工具已在
  `scripts/README.md` §4.2 登记，不接调度）；`bin/agent-stack` 仍是大型 bash 入口；
  dashboard 已统一入口 /console（Swarm 页为其内 section），
  console.js/css 仍是大文件。

### 4.4 权责分明

- 生产/判断分离；checker 控制面派发，默认要求**跨模型家族独立**
  （`flow/review_loop.py`），单家族显式降级事件 + 置信/证据覆盖
  阈值提高到 0.75；低置信或低证据覆盖的 pass 降返工。
- 终态结构锁：COMPLETED/FAILED 的结构字段封锁（goal/spec 除外，
  重开协议需要改写）；坏 `unit.json` 隔离不砖全树；Unit 状态
  枚举/类型校验，未知字段前向保留。
- 冻结区（`config/frozen.json`）自治环不得自动落地；冻结清单损坏
  fail-closed、大小写不敏感。Gateway 有 Host/Origin/Sec-Fetch/
  Content-Type 校验防回环 CSRF；治理 approve 缺省 False。
- 审计身份不可冒充（`2f19802`）：控制台动作的 `who` 只由服务端
  调用方给，请求体自报的 author/who/origin/submitted_by 一律忽略，
  submit 的 origin 固定 human；outbox 审批落 `who`。旧
  nh_resolve/nh_snooze 别名与无 dashboard 入口的死 op 已删，
  未决议升级（escalations）进控制台决议面。
- 人工干预闭环（`flow/human_actions.py`）：needs-human 带稳定编号的
  一键动作 resolve/snooze/retry/recover，隔离区一键恢复不用内部
  参数，全部动作（含失败）审计落账，控制台与 CLI 同源；不可映射
  明确报错不假装。install 自治改 opt-in。

### 4.5 可控

- 沙箱**全路径默认拒绝最小可见**（`runtime/sandbox.py`）：verify、
  非 strict、strict Quad agent 会话、overlay 会话
  （`wrap_overlay_session`，life/manager/topic）、ApiAgent shell、
  MCP server 全部 tmpfs 根 + 系统必需路径 + Python 前缀 +
  工具链闭包 + 显式点名路径；宿主 secret 路径不存在而非遮罩。
  **env 同样默认拒绝**：所有包裹 `--clearenv` + 安全白名单 +
  调用方显式声明清单（只带模型出口密钥），宿主密钥不进沙箱；
  命名路径 canonicalize，symlink→根/HOME 本身/密钥分区拒绝。
  降级 fail-closed：ApiAgent/MCP 无沙箱默认拒绝执行，运维 opt-in
  才裸跑并落事件，绝不静默回退全盘。详见
  [RELIABILITY_SECURITY_ZH.md](RELIABILITY_SECURITY_ZH.md)。
- exec 资源硬限额（流式截断、timeout 必正、rlimit 可见、
  `RLIMIT_CORE=0`、进程身份校验）；ApiAgent 文件工具拒 `.git/` 与
  敏感名；transcript 脱敏单点化（JSON 形/JWT/DSN/Cookie 全补）、
  capture 包含性 fail-closed、0600/0700。
- 状态可靠性：原子写、CAS、文件锁；坏账抛 `CorruptStoreError`
  + 隔离副本绝不静默覆盖；审批单向状态机 + 过期 + `decided_by`；
  intake 原子受理（候选锁 + journal 崩溃续完 + 幂等键，外部入口
  同锁同 journal 同磁盘闸）；预算预留租约（id/owner/TTL 回收、
  幂等结算、实际 usage 入账、全局日账熔断）；哈希链审计先行
  落账；宿主 git 全仓硬化（`ports/gitcmd.py`）。
- 无人值守：进度心跳判停滞死锁、磁盘水位闸 + `DISK-LOW` 旗
  （autonomy 读旗暂停新活）、账本轮转。
- 首次使用闭环：submit 输出推进路径，后端缺失明确报错不伪造
  running；`config validate/show` 逐条点名坏配置，密钥只报有无；
  路径全部由文件位置推导，无硬编码 `~/agent-stack`。
- 路径单一事实源（`b30759e`+`2f19802`+本批）：仓库根优先级
  `AGENT_STACK_ROOT` > 源码树 > `<home>/agent-stack`，
  `AGENT_STACK_HOME` 只管个人目录不单独决定仓库根（旧 config.py
  分叉已删）；`runtime/paths.py` 提供 config/hermes/topics/life
  唯一推导，config.py 与 limits.py 的路径常量改调用时求值
  （模块 `__getattr__`，显式重绑优先），liveness、usage 账本
  STORE、activity、outbox 等 import 冻结路径同批动态化。
  scripts 层裸 `Path.home()`（不认 `AGENT_STACK_HOME`、隔离时
  读写真 `~/life`/`~/.hermes`/`~/topics`）本批收尾：31 个
  `HOME = Path.home()` 与 agent-bridge/dashboard/bootstrap-check/
  eval_baseline/freeze_benchmark/legacy-drain/messaging-platform/
  patch-rsi/programmatic_profile_compression/wake 等散点统一走
  `runtime.paths` 或同口径 env 表达式，2 个零引用死常量删除；
  `test_v682_closure` [G] AST 扫描锁死（豁免 self_evolve/
  daily_digest 两个由各自批次负责的文件；eval_paper 与
  react_baseline 的默认输出已改走 `runtime.paths.life_dir()`
  调用时求值，移出豁免）。src 内仍有散点裸 `Path.home()`
  （见 §8.4），未宣称全仓清零。
  坏配置抛 `ConfigError` 不静默回落。

### 4.6 结构化 / 自进化

- 结构化观测（`ports/obslog.py`）：JSON 一行一事件、脱敏、永不抛、
  失败计数可见；Prometheus 指标经 `/api/metrics` 导出；阶段转移/
  判定/隔离/intake/autonomy 已接线。OTel gen_ai span 导出
  （`apps/otel_export.py`，确定性 trace/span ID，缺失数据不编造）。
- OTel logs 导出面（`apps/otel_logs.py`）：把 llm calls、topic attempt/
  事件、`transcripts/*.jsonl` 审计派生为 OTLP JSON `logRecords`；
  真实事件时间缺失时省略 `timeUnixNano`，不补当前时间。attempt/事件
  可复用既有确定性 trace/span；llm calls 仅在 `attempt_id` 能匹配当前
  topic span 时带 `span_id`，审计仅在能匹配 attempt 或真实 unit 容器
  span 时带 `span_id`，否则只保留可确定的 topic `trace_id` 或留空。
  日志面使用纯 stdlib HTTP/JSON，独立 endpoint/headers/超时/重试/
  ack 与关闭 marker，默认关闭；`AGENT_STACK_OTEL_LOGS_ENDPOINT`、
  `OTEL_EXPORTER_OTLP_LOGS_ENDPOINT` 或标准通用 endpoint 显式配置才发。
- 证据环：attempt 账本 → 校准建议/自动调阈；进展账本停滞评估；
  管理者内省指标；探索者外部提议。反馈环已接线（不再是只写账本）。
- 自进化边界：提议必须经检查者审查才立项；冻结区不可自动落地；
  校准调整有界可回滚。系统不会未经审查改自己的核心。
- 自进化二期（2026-12-30）：提案带可证伪实验契约
  （`flow/evolution_experiment.py`：指标注册表/立项实测基线/
  护栏/观察窗），landed 后观察窗满自动判
  confirmed/regressed/inconclusive，fitness 从奖交付改为奖
  兑现（未验证封顶 0.6、regressed 转负并自动生成回滚提案）；
  调度 backlog 感知修 discover 结构性饿死（默认节律下先消费
  提案再生产）；parent_id/variant_note 谱系使反思变体豁免
  新颖度抑制（每父 ≤3）。真实兑现判定需真实运行数据积累，
  未实证。

### 4.7 Swarm 批次 13–70 全量纳入（v6.85.0 能力提升逐项）

默认行为口径不变：新能力绝大多数开关默认关、显式配置才启用，
核心运行时仍零第三方依赖（Orca/Agents SDK/OTel 走可选
driver/extras，缺失明确失败不伪造、不静默回退）。逐项：

- **工具执行前审批**（`agents/tool_approval.py`）：只读放行、
  写/执行/外发/未知需审批，decision gate 裁决；api_agent 执行点
  与 MCP CLI 路径双接线，声明式策略（由 `config/tool-approval.example.json` 复制为
  本地 tool-approval.json）
  （角色 > 全局 > default > 动词分类，坏配置 fail-closed）。
  Hermes/CLI 运行时内部原生工具无拦截点，边界明说（靠沙箱 +
  toolsets + output 护栏）。`AGENT_STACK_TOOL_APPROVAL` 默认关。
- **A2A 全面**（`gateways/external/a2a_client.py`、`a2a_push.py`、
  `agent_card.py`、`flow/a2a_delegate.py`）：agent card 投影与
  securitySchemes 声明、client 拉卡校验/message-send/tasks-get、
  SSE 流式（v0.2 `message/stream` / v1 `SendStreamingMessage`
  随方言）、push notification 接收面（回调同鉴权、重放幂等；
  服务端不发送 push，带 pushNotificationConfig 显式拒绝）、
  OAuth2 client-credentials（凭据只读环境变量、
  401 刷新一次、不降级匿名；支持 `client_secret_basic`/
  `client_secret_post`，可按 RFC 8414 metadata 或
  `AGENT_STACK_A2A_OAUTH_TOKEN_AUTH_METHOD` 选择，metadata 缺失/404
  保持 basic，畸形/矛盾/不支持方法 fail-closed）；远端委派编排结果过既有 C2/E1
  checker 不直信，`AGENT_STACK_A2A_DELEGATE` 默认关。
- **多触发源 intake**（`gateways/external/triggers.py`）：webhook/
  定时/issue/文件投递四类归一化、HMAC fail-closed、五字段 cron；
  GitHub/Slack/Linear 签名变体与 payload 归一化（blocks/
  attachments/slash command、Cycle/Document、release/discussion
  等，事件开关默认过滤、开启才受理）；受理账本只追加、脱敏、
  轮转，gateway 验签预检拒绝同账。无 triggers 配置零行为变化。
- **decision gate 深化**（`flow/decision_gate.py`）：结构化问题/
  选项/阻塞绑定（无主 gate 拒绝创建）、超时三策略 hold 默认永不
  自动放行、ask/reply 线程、quad_runner 安全点 `can_advance`
  真挡派发不烧预算、Orca escalation 建 gate 与裁决回推
  （默认关）、账本与 human-actions 审计账本共用轮转
  （清理段 pending 落 expired 墓碑不冒充不存在）。
- **通信矩阵与拒绝账本**（`gateways/message/flows.py`、
  `denial_ledger.py`）：方向性 communication_flows 权限矩阵
  （声明边才启用、默认关，主体扩 a2a/trigger/tool-approval）；
  拒绝落真账本（正文只存指纹、脱敏、轮转），拒绝趋势/激增
  告警判定（基线不全写 unknown 不冒充未激增，阈值可调、
  写错报 config_error）。
- **guardrail 裁决闭环**（`agents/guardrail_adjudication.py` +
  `scripts/guardrail-adjudicate.py`）：144 条校准语料两轮
  （语料内召回 100%/误报 0%，过拟合风险见 §8）、命中裁决
  旁路账本（不改转录原行、改判最新生效历史全留、指纹绑定）、
  批量裁决 dry-run 预览零落账、整批单锁审计。预筛是启发式
  不是安全边界。
- **账本轮转统一**（`gateways/external/ledger_rotation.py`）：
  trigger 受理、A2A push、decision gate、human-actions 审计
  四本账共用（写前/创建时阈值归档、保留段跨段读、判重窗口 =
  保留窗口、轮转失败不丢新行）；控制台与 doctor 同口径渲染
  段数/阈值/截断，未知写 null 不写假 0。
- **Swarm 控制台十五面 + doctor**（`apps/swarm_views.py`、
  `apps/swarm_doctor.py`、`scripts/swarm-doctor.py`）：拓扑/
  gate/tool-approval/面板/guardrail/handoff 账本/审计/session/
  依赖/gateway/doctor 历史与告警/导出等只读投影移植到
  console.html/css/js 拆分结构（`/console` 内 Swarm 页，
  `/api/console/swarm`，schema_version=1、逐面错误隔离、
  逐面耗时）；doctor 开关/配置/可选依赖/账本/历史趋势/告警/
  导出轮转自检，`--json` 发射前自校验。`bin/agent-stack`
  冻结区未动，doctor 入口是薄脚本，未接 `doctor --swarm`。
- **Orca/Agents SDK 适配深化**（`agents/drivers/orca.py`、
  `openai_agents.py`）：Orca 只读查询面（按核实命令面实现、
  无此命令明示派生不发明）、版本 pin/漂移检测（只警告不拦
  派发）；Agents SDK session/guardrail/handoff 形状适配。
  Orca 真 headless 已联调；Agents SDK 真包 openai-agents
  0.30.0 形状已验（五面矩阵全 true，修 on_handoff 一参断裂与
  子 agent 默认模型名漏出）、base_url/endpoint 配置面已补
  （magpie/本地兼容端点，默认 Chat Completions + 关云端
  tracing，密钥只从环境）、pyproject 已补 `agents` extra，
  本地假上游真 HTTP 真跑（opt-in `test_agents_sdk_real.py`）；
  真 OpenAI 云端仍未联调（§8）。
- **OTel metrics 与 span 生产面**（`apps/otel_metrics.py`、
  `otel_pipeline.py`）：可选 extras 真管线、endpoint 显式配置
  才发、缺 SDK 降级 JSONL；metrics 独立开关、关闭 hook 账本
  派生、marker 分面去重。真 collector 已联调（§8.8）。
- **OTel logs 导出面**（`apps/otel_logs.py`）：与 traces/metrics 共用
  认证头解析、超时、有界重试、2xx/partialSuccess ack 与失败语义；
  collector 宕机、非 2xx 或 OTLP partialSuccess 明确拒绝时返回
  `failed` 且不写成功 marker，恢复后下次收口重试。关闭 hook 新增
  `logs_status`/`logs_records` marker 分面；也可用
  `python -m agent_stack.apps.otel_logs <topic-dir>` 显式导出/
  `--dry-run` 检查 payload。本地 fake HTTP server 已覆盖 payload
  形状、trace/span 关联、severity/attributes、真实时间、认证头、
  失败重试恢复、未启用不发送、配置校验与 marker 去重。
- **session 上限与真空**（`store/session_items.py`、
  `scripts/session-vacuum.py`）：条数/字节/session 数三上限
  裁剪 + LRU 淘汰留痕；存量库 auto_vacuum 显式 opt-in
  （dry-run 默认、备份 + integrity/sha256 前后核对）。
- **拓扑投影与校验**（`flow/topology_projection.py`）：流语法
  投影 + 往返校验 + 结构诊断（孤儿/环只诊断不自动修复、
  不改调度裁决）。
- **可靠性 attempt 账本缓存**（`b5c7ed2`）：账本读缓存消除
  O(n²) 重读（Windows CI 超时根因），`test_v273_calibration`
  增回归断言；与 Swarm 合并同批纳入。
- 测试面：`tests/unit/test_swarm_*.py` 覆盖 Swarm 面；全仓 `tests/unit/` 307 个 + 顶层 75 个（§7）。

结构债如实标注：Swarm 视图与 doctor 已按模块拆分（入口为
`apps/swarm_doctor.py` / `apps/swarm_views.py`，核心逻辑在 `apps/swarm/` 子模块），
结构债继续以 `scripts/hygiene.py --summary` 报告为准，不视为合并排除理由。

## 5. 版本演进 v6.65–v6.86

| 版本 | 主题 | 要点 |
|---|---|---|
| 6.65 | 自适应委派 | 委派经济学、动态追加子 Unit、typed spec/handoff、探索改计划、verify-before-merge |
| 6.66 | 全仓硬化 | 沙箱 clearenv、冻结 fail-closed、Gateway 防 CSRF、typed port v2、attempt 账本、基准骨架 |
| 6.67 | 预算/证据/合并 | 子树预算信封、规划证据包、合并复验回滚 |
| 6.68 | 策略阶梯 | 缺陷指纹 attempt 策略、capture/dashboard 硬化、bench command adapter |
| 6.69 | 可靠性守卫 | outbox/终态守卫、legacy drain 观测、入口清单、模型数据 provenance |
| 6.70 | CI 修复 | 终态守卫收窄、bench 迁入 flow、跨平台测试 |
| 6.71 | 规划调查 | planner investigation 回路、调度价值+老化、预算软降级 |
| 6.72 | 沙箱网络 | verify 默认无网络、typed port 指纹失效 |
| 6.73 | 脱敏/校准 | transcript 脱敏、attempt 账本锁与 `recommend()` |
| 6.74 | 连续补位 | 调度连续补位替代波次屏障、README 中英文重写；PR #1 合并 |
| 6.75 | 外部复用 | 进展账本停滞评估、提议新颖度去重、认知类型（Magentic-One / AI Scientist / ROMA） |
| 6.76 | 便携插件 | agent 注册表发现、每 Unit 路由、magpie/LiteLLM 供应聚合预设 |
| 6.77 | 企业硬化 | 每 Unit 派发接线、反馈环、checker 置信降级、终态锁、坏 Unit 隔离 |
| 6.78 | 删旧 + 协议复用 | 删 omniroute/legacy 引擎/pipeline、OTel 导出、MCP client、checker 独立、沙箱默认拒绝、硬预算闸、Q1 臂、首次闭环 |
| 6.79 | 双角色/工具面/校准 | 探索者向外+管理者向内、模型 analyzer、MCP 工具注入审计、校准自动调阈、产品面 opt-in |
| 6.80 | 人工闭环/观测/strict 沙箱 | needs-human 一键动作、结构化日志/指标、strict 默认拒绝；PR #2 合并 main |
| 6.81 | overlay/ApiAgent 沙箱 | overlay 会话与 ApiAgent shell 默认拒绝、dashboard 入口统一删死代码；PR #3 已合并 main（`a9ae742`） |
| 6.82（分支，未发版） | 单一事实源/用量接缝 | 配置路径+token 预算+字段保真收口（`b30759e`）；scripts 预算、审计身份不可冒充、动态路径第二梯队、网关 usage→Quad 结算（`2f19802`）；scripts 裸 `Path.home()` 收尾（工作区） |
| 6.84 | 七线整合 | 一致性/能力上限/可移植/swarm 复用（1–12 批）/自进化/产品 UX/可靠性安全七线机制合并，裁决见 CHANGELOG [6.84.0]；已合入 main（`2035948`） |
| 6.85 | Swarm 全量 + 账本缓存 | Swarm 13–70 全量纳入（§4.7）+ attempt 账本缓存 `b5c7ed2`；已合入 main（`7712854`） |
| 6.86 | agent 间交互质量 | 反馈与交接保真、工具审批/A2A 安全闭环、checker 材料契约、legacy 6 模块物理删除（2461 行）、分层事实源与 docscheck 计数闸、hygiene 上帝文件增长闸（2026-12-29） |

细节见 [CHANGELOG.md](../CHANGELOG.md) 与
[PR2_SUMMARY_ZH.md](PR2_SUMMARY_ZH.md)。

## 6. 已删除清单（删不修）

原则：过时、废弃、与设计冲突、偏离核心的直接删除，不修；该保留的
不删。v6.74→当前分支净删约 1.1 万行（153 文件变更，+9329/−20509）。

- omniroute-shim 脚本——无认证自研代理，与供应聚合设计冲突。
- legacy unit 引擎 unit_runner（约 2800 行）
  及 18 个 legacy 测试、eval_depth3 脚本；引擎路由改为
  Quad-only，legacy 明确拒绝。
- 孤儿模块 `microfix.py`、`decompose.py`、`turnaround.py` 及对应测试。
- v6.86 物理删除 6 个 legacy 退役模块 `budget.py` / `assembly.py` /
  `delivery_gate.py` / `escalation.py` / `slots.py` / `workstream.py`
  （共 2461 行）及纯 legacy 测试，并登记进
  `scripts/arch-map.py::RETIRED_LEGACY_MODULES` 防复活；当前该清单
  10 个模块在 `src/agent_stack/flow/` 下均不存在。`flow/runner.py`
  （推进器入口）与 `flow/final_review.py`（F1 终审）是现役模块，不属 legacy。
- 经典 pipeline 管道脚本及其 diff 测试；
  必要分级函数迁入 `flow/tier.py`，自治落地改走 Quad intake。
- 个人残留：bin 内 bot-desktop/bot-novnc/VNC、install 内
  bot-desktop/bot-x11vnc 启用项、死 help 引用
  （setup-tiers/add-omniroute/probe-*/ARCHITECTURE-V4）。
- 硬编码路径：各脚本与 systemd 单元内写死的 `~/agent-stack`，
  改为文件位置推导/安装时渲染。
- `dashboard/base.css`（305 行零引用）、`/consolea` 别名、
  不存在的 index 回退、needs-human 旧内嵌展示脚本。
- 旧沙箱形状：全盘只读 + secret mask 的各处构造，统一改为
  默认拒绝最小可见地基。

删除判定原则：过时、废弃、与设计冲突、偏离核心的直接删除，不修；公开树只保留源码、
离线测试、通用模板与公开文档（历史清理记录保留在 git 历史中，内部清理清单不再随发布树分发）。

### 6.1 Swarm 全量合并的排除项（仅死代码/重复/违反不变量）

最高上限原则下逐项核对，结论：**Swarm 13–70 无功能排除**。

- 证据：Swarm 线相对基线 `bfa1b38` 新增的 167 个文件在
  合并后 HEAD 全部存在（逐文件核对，缺失 0）；合并
  `3f576f2` 相对七线 `2035948` 为 152 文件 +51159/−365，
  删除量是共享文件机制合并的旧形状替换，不是功能删除。
- 唯一相对 Swarm 线头 `3977714` 被删的文件是
  scripts/build_graph.py——它在 main 侧已被
  `c66f0a1` 删除，
  属死代码，合并保留删除，不复活。
- 共享文件冲突取更先进实现：dashboard Swarm 页移植到
  console.html/css/js 拆分结构（Swarm 测试的接线断言改读
  三件套拼接，断言内容不变）；结算/校准/capability_claim
  沿用七线裁决（Meter 单一结算、严格 claim 口径），
  Swarm 侧旧口径属重复实现，不并存两套。
- 未发现违反不变量需排除的 Swarm 代码：新开关默认关、
  账本 fail-closed、审计身份服务端定、沙箱默认拒绝
  均未被 Swarm 面绕过（五闸门 + 全量回归 §7）。
  `bin/agent-stack` 冻结区未动，swarm doctor 走薄脚本
  是冻结纪律，不是能力排除。

## 7. 验证证据

- 测试清单：`tests/unit/` **307** 个 `test_*.py` + `tests/` **75** 个顶层 `test*.py`
  （2026-12-30 五批整合后实测，与 [TESTING-INVENTORY.md](TESTING-INVENTORY.md) 及 docscheck 计数闸一致）。
- 2026-12-30 出站 webhook 连接层 IP 钉扎（branch `feat/webhook-ip-pinning`，基线 `935289c`）：`outbound_webhook.py` 把「解析时刻校验」升级为「解析一次 + 连接层钉扎」——每端点整轮投递仅一次 DNS 解析，对全部结果地址套用既有 SSRF 策略，随后经自定义 `http.client` 连接（HTTP/HTTPS handler + 钉扎建连工厂）直连本次校验过的具体 IP，`Host` 头与 HTTPS 的 SNI/证书主机名校验仍用原始 hostname，多已校验地址按解析顺序尝试、传输失败可故障转移；`ports/httpguard.no_redirect_opener` 增加可选 `extra_handlers`（禁重定向/禁环境代理语义不变）；`test_outbound_webhook.py` 由 14 组扩到 20 组，新增单次解析、TCP 目标为已校验 IP、解析后 DNS 变化不改变钉扎、被拒/DNS 失败零连接、Host/SNI 用原域名、地址故障转移、IPv6 字面量与 `allowed_hosts` 共存等离线确定性断言。定向测试 `test_outbound_webhook.py`、`test_delivery_dispatch/outbox/completeness`、`test_config_cli_upgrade`、`test_live_proof_webhook_proxy` 全绿；`lint`（525 文件）、`docscheck`、`arch-map --check`、`entrypoint-check`、`test-architecture`（64/0）、`test-layering`（15/0）、`privacy-scan`（1156 文件 0 命中）、`hygiene --summary`（复杂度热点 0）通过。未新增/删除跟踪文件，计数不变（unit 307、lint 525、跟踪 1156）。诚实边界：未做真实公网端点/TLS 联调；钉扎不防御解析当下权威 DNS 返回被策略允许的地址，也未做证书钉扎/DoH（见 [OUTBOUND_WEBHOOK_ZH.md](OUTBOUND_WEBHOOK_ZH.md) §7）。
- 2026-12-30 五批整合（coverage-ratchet / outbound-webhook / otel-logs / py-cli-batch / config-hygiene）验证：主工作区 conda Python 3.12.16 `tests/run-local.py` **382 通过 / 0 失败 / 4 跳过（EXIT=0）**；`lint` 525 文件、`docscheck`、`privacy-scan` 1156 跟踪文件 0 命中、`arch-map.py --check` 0 失败、`entrypoint-check`、`test-architecture` 64/0、`test-layering` 15/0、`hygiene --summary` 热点 0、桌面冒烟通过。
- 2026-12-30 OTel logs 增量验证：新增 `tests/unit/test_otel_logs.py`
  10 项本地 fake HTTP/账本/marker 测试全绿；相关 `test_swarm_otel_pipeline`、
  `test_swarm_otel_metrics`、`test_swarm_otel_topology`、
  `test_swarm_otel_console`、`test_swarm_console_deps`、
  `test_swarm_doctor`、`test_swarm_doctor_deps` 全绿；`lint` 518 文件、
  `arch-map --check`、`test-architecture`、docscheck、privacy-scan 与
  entrypoint-check 通过。已跑一次完整 `tests/run-local.py`：379 个测试
  文件中 377 通过、2 失败、4 跳过；失败为未修改文件
  `test_sandbox_windows.py`（macOS 临时 POSIX 路径进入 Windows 路径归一化）
  与 `test_demo.py`（子进程 unittest 输出文案断言），与 OTel logs 改动无
  文件交集，需主集成方在干净基线/对应平台复核。
- 2026-12-30 OTel logs 真 collector 补证（独立 worktree `feat/otel-real-logs`）：
  `otelcol-contrib` 0.142.0 darwin_arm64 仅解包在 `/tmp/mte-otel-real-bin`，
  未装入仓库/conda。执行
  `PYTHONPATH=src AGENT_STACK_TEST_REAL_OTEL=1 AGENT_STACK_OTELCOL_BIN=/tmp/mte-otel-real-bin/otelcol-contrib <conda-python> tests/unit/test_otel_real.py -v`
  后，`RealOtelLogsCollectorTests` 通过：file exporter 实际落盘 5 条 logs，
  输出摘要为 `call_time=1798624800000000000 trace=801b5a26bb158bda98dffd813ffd971e span=aab7c0c7ce485855 audit_time=1798624802000000000 blocked_without_ids=True non2xx_http=404 down_status=failed marker_exists=False`。
  同次运行的 traces/metrics 真机类因该 conda Python 未安装 `opentelemetry`
  模块而明确 skip，本次未重跑这两个信号；`test_otel_logs.py` 等 9 个指定
  回归文件及 `lint`/`docscheck`/`arch-map --check`/`entrypoint-check`/
  `test-architecture`/`test-layering`/`privacy-scan`/`hygiene --summary`
  均通过。本次只扩展既有测试与文档，未新增/删除跟踪文件，单测文件计数仍为
  307 个、顶层测试仍为 75 个。
- 深度合并基线（2026-12-30：origin/main #13..#30 + 三平台原生能力 `feat/cross-platform` +
  本地桌面工作台/子智能体式简报/实时会话线）本地 macOS 全量回归：`run-local`
  **378 通过 / 0 失败 / 4 跳过（EXIT=0）**；静态闸：`lint`（519 文件）、
  `docscheck`、`privacy-scan`（Git 跟踪口径 **1143** 文件 0 命中）、
  `arch-map.py --check`（0 失败）、`entrypoint-check`、`test-architecture`（64/0）、
  `hygiene --summary`（死代码 0 / 复杂度热点 0 / 上帝模块 0）全部通过。
- 跨平台批次（2026-12-30，branch `feat/cross-platform`）本地 macOS 全量回归：`run-local`
  **365 通过 / 0 失败 / 4 跳过（EXIT=0）**；4 个跳过全部是 `EXTERNAL_DEPS`（外部 Hermes
  运行时缺失，打印路径），无平台能力跳过。静态闸：`lint`（493 文件）、`docscheck`、
  `arch-map.py --check`（0 失败）、`entrypoint-check`、`test-architecture`（50/0）、
  `privacy-scan`（见 PUBLICATION_MANIFEST 跟踪文件数，0 命中）全绿。
- 本轮新增/加强的真实负向行为：macOS Seatbelt 越界读/写拒绝、HOME 兄弟目录/宿主 `/tmp`
  邻居不可见、root/HOME wd 拒绝、`deny network*` 外连/回环拒绝、env 秘密不泄漏、overlay
  只读降级与 hide 拒绝、文件锁跨进程共享/独占、launchd plist/`launchctl` 解析、Windows
  AppContainer 规格/ACL/Job 纯函数测试（Windows CI 真机跑 Win32 分支）、三平台入口 smoke。
- 2026-12-30 桌面工作台/简报/实时会话线（本地开发线，已并入深度合并）：Electron 桌面端
  `desktop/`（8 视图 + 合并网页控制台的 项目视图 / Unit 树 / 真实 agent 拓扑图 / 会话转录
  与 agent 卡片组件；`node scripts/smoke.mjs` 真机冒烟通过：会话卡短标题、中文单元标签、
  无 task_id chip、角色说明默认折叠、目标展开收起、高级参数默认折叠、WCAG 2.2 / WAI-ARIA APG
  焦点陷阱与命令面板 combobox、页签与单元树键盘语义、PEP 621+639 打包元数据与响应安全头）；
  子智能体式简报 `flow/agent_brief.py`（任务书/继承上下文/兄弟契约/召回材料人话渲染）；
  会话实时状态层 `store/session_live.py`（实时账本、终态防复活与 token 换轮隔离、心跳判活、
  控制台 `live_agents` 实时覆盖）、`local.py` 流式读输出/空闲停滞看门狗、标准 hook 上报与
  安装器（`hooks/agent-session-hook.py` + `ops/agent_hooks.py`，CodeBuddy 每轮 `--settings`
  注入，Copilot/Codex 显式 install/uninstall 且保留他人条目）；`scripts/eval_paper.py` /
  `scripts/react_baseline.py` 默认输出改走 `runtime.paths.life_dir()`（移出裸 `Path.home()`
  豁免）。
- 2026-12-30 质量优化批：Archify 热点复杂度优化、控制台 delivery-outbox 回执页与
  打包/CI 冒烟（`packaging-smoke` + `.github/workflows/security.yml`）；并修复
  `bin/agent-stack` 可执行位与非 POSIX 平台保留期死 pid 断言的兼容性。
- CI：`.github/workflows/ci.yml` 三平台（Ubuntu 3.10–3.12 / Windows 3.12 / macOS 3.12）跑
  全量回归 + 静态闸门 + Python 3.10–3.12 矩阵 + `packaging-smoke` 打包安装冒烟 +
  `cross-platform-smoke`（windows/macos 真跑 锁/进程/资源/入口/服务/沙箱 family）；
  `.github/workflows/security.yml` 跑 CodeQL 与咨询式 pip-audit；
  绿证据以 GitHub Actions 实际运行结果为准。
- 覆盖率棘轮批次（2026-12-30，branch `feat/coverage-ratchet`）：`scripts/coverage-gate.py`
  （核心 `src/agent_stack/apps/coverage_gate.py`）为 `tests/run-local.py` 子进程链采集
  `src/agent_stack` 行覆盖并做只增不减棘轮；本机 macOS（Python 3.12.16 + coverage 7.18.1
  临时解包注入，未装进项目/conda）全量实跑 **379 通过 / 0 失败 / 4 跳过**，
  `src/agent_stack` 行覆盖 **80.42%（69071/85883 行，391 文件）**，基线 80.0%；
  `tests/unit/test_coverage_gate.py` 63 检查覆盖解析/棘轮/CLI/接线（含负向）。
- 新闸门带负向测试：沙箱最小可见、checker 独立降级、硬预算并行拒绝、
  校准门槛/封顶/回滚、提议无来源拒绝、人工动作 fail-closed、
  config validate 负向、docscheck 计数闸、retired 防复活等均有专门用例。
- 2026-12-30 A2A OAuth `client_secret_post` + RFC 8414 metadata 发现：
  conda Python 3.12.16 下 `test_swarm_a2a_oauth.py` **57 通过 / 0 失败**
  （原 41 项，未新增测试文件），并复跑 `test_live_proof_a2a_v1.py`
  15/0、`test_swarm_a2a_push_views.py` 21/0、`test_swarm_doctor.py` 34/0、
  `test_swarm_doctor_deps.py` 16/0、`test_config_cli_upgrade.py` 17/0；
  `lint` 525 文件、`docscheck`、`arch-map --check`、`entrypoint-check`、
  `test-architecture` 64/0、`test-layering` 15/0、`privacy-scan`
  1156 跟踪文件 0 命中、`hygiene --summary` 全绿。仅 loopback 假 IdP
  验证，真实 OAuth IdP/Keycloak 未联调；未跑全量 `run-local.py`。
- 更早的逐日复验记录含本机真实运行流水标识，不再随公开仓库分发。

### 7.1 配置校验深化、重复 helper 与 stale docs 处置（feat/config-hygiene）

**配置覆盖**：`config_cli.validate` 现在扫描 `config/*.json` 全部 21 个顶层文件（另校验 `config/schemas/runtime.schema.json`，跟踪 JSON 共 22 个）。通用层跳过下划线注释键，检查环境变量名、URL scheme/host/内嵌凭据、敏感键明文形状（先遮蔽 `${VAR}`/`env:VAR`，因此“真实密钥后拼接环境引用”不会被提前豁免）；大表只做摘要级结构校验并限制展开错误数，避免几千条重复字段刷屏。领域校验继续覆盖 limits/agents/frozen/runtime/providers/life，并让 canonical 校验同时作用于 `*.example.json`。

**provenance 单一实现**：`src/agent_stack/ops/model_provenance.py` 提供 manifest 解析、SHA-256/字节校验与写入；`scripts/model-provenance.py` 改为薄壳并保留 `_root`/`_sha256`/`_current`/`_check`/`_write`/`main` 旧入口。manifest 缺失、JSON 坏、schema/条目坏、未知生成表、哈希或字节漂移、已登记表缺失均为 validate 失败；只有生成表或 manifest 存在时才要求 manifest，避免最小临时夹具被无关缺失清单阻塞。

**warnings 边界**：`warnings()` 对 active `agents.json` 保留 schema 迁移、未知字段、驱动/角色形状与密钥别名建议；对 `agents.example.json` 只检查结构与可执行形状，不把模板里待填的 `model`/`endpoint` 当活跃配置缺口。坏 JSON 仍由 validate 点名，warning 层不重复打印。

**small_dups 处置**：hygiene 的 `small_dups` 按节点数列出 Top 10；本轮收敛原始 10 组中的 6 组：

| 原重复组 | 收敛位置 | 行为保留点 |
|---|---|---|
| `doctor_trend._trend_number` / `verify_tier._num` | `contracts.values.as_float` | bool/非数字仍返回 `None`，不把布尔当 1 |
| `views_common._parse_ts` / `decision_gate._parse` | `contracts.values.parse_naive_second_datetime` | 只解析 `YYYY-MM-DD HH:MM:SS`，截断到秒；未改成 ISO epoch 解析 |
| `drivers/__init__._entry` / `shell._opts` | `contracts.values.config_entry` | 字符串简写为 `{"type": raw}`，非 dict 返回 `{}` |
| `intake._goal_sha` / `external_requests.goal_digest` | `contracts.values.goal_sha256` | 仍先 `strip()` 后取 SHA-256 |
| `views_contract._is_number` / `quad_bench._is_number` | `contracts.values.is_real_number` | 排除 bool/NaN/inf |
| `decision_gate._state` / `human_actions._state` | `runtime.paths.life_json_state` | 显式 life 路径优先，缺省走 `life_dir()`；`runtime -> ports.state` 方向合规 |

保留的 4 组及原因：

1. `eval_paper_runtime.py` 两个 `__init__`：属于不同运行时类，初始化字段和副作用不同；强抽基类会扩大本批行为面，需单独的类层级重构与测试补全。
2. `room.py` / `tell.py` 的 `_current_depth`：是 `delegation` 导入失败时的 CLI 兜底；两个入口的降级口径并不完全相同（room 还提供 `max_depth` 环境变量兜底）。为脚本独立启动额外抽共享模块的收益小于启动顺序/路径耦合风险。
3. `config.py` / `limits.py` 的 `__getattr__`、`__dir__`：是模块级动态属性代理与历史兼容表面，合法键、惰性加载和枚举口径不同；通用代理会把两个领域的隐式导入/内省行为耦合。
4. `scripts/autonomy.py` / `scripts/flow_loop.py` 的 `_log`：当前只是带时间戳的打印；两个常驻入口后续日志策略可能分化，且脚本层不宜为一行输出引入新的共享导入。

收敛后 hygiene 仍显示 `small_dups 10`，是因为榜单按 Top 10 展示，原 10 组被移出后，排名靠后的候选（如 `_atomic_json`、`_clean`、时间戳/目录 helper）进入榜单；这不是原 6 组未处理。

**stale docs 处置**：hygiene 的 stale 判定基于“文档引用代码的最后提交晚于文档提交”，是时间启发式，不是链接失效或内容错误证明。本轮逐条核对，不把历史快照强行重写：

| 文档 | 本轮结论 |
|---|---|
| `ARCHITECTURE-MAP.md` | 现役结构文档；更新核对基线到 6.87.0，并说明新增三个文件均在既有层内；arch-map/test-architecture 通过。全文语义复核仍可另开文档批。 |
| `AUDIT_FINDINGS_ZH.md` | 6.62 时期历史审计，已有“历史快照、以 STATUS 为准”横幅；保留原位和入链，不移动、不覆盖历史结论。 |
| `CAPABILITY_CEILING_ZH.md` | 能力上限设计/计量记录；“系统优于单 agent 仍未证明”的结论仍被 STATUS §8 引用，保留；不把历史实验数据改成当前结果。 |
| `EXTERNAL-HERMES-GUIDE.md` | 现役外部接入指南；补维护说明，明确 v6.85 是叙述基线，工具 schema/鉴权/回执以当前代码、AGENTS 和测试为准。 |
| `GETTING_STARTED_EN.md` | 现役英文上手文档；修正已过期的非 Linux 沙箱表述（当前 macOS Seatbelt / Windows AppContainer+Job Object，缺后端 fail-closed）。未在本工作树手工跑完整 demo，不宣称真机端到端。 |
| `GOOD_FIRST_ISSUES.md` | 2026-12-28 的时间敏感 backlog 快照；补 triage 说明，不自动关闭无关 GF 项，当前可做项以 hygiene/STATUS 为准。 |
| `HEALTH_AUDIT_2026-12-28.md` | 带采集时间的历史体检报告；保留，不把当时 CI/规模数字当作当前状态。 |
| `LIVE_PROOF_RUNBOOK_ZH.md` | 现役 runbook；已有“四件未在真机/真账号证明”的状态横幅，本轮未改 live-proof 行为，结论不变。 |
| `PR2_SUMMARY_ZH.md` | PR #2 合并历史材料，已有历史横幅；保留原位和入链。 |
| `PROJECT-MAP.md` | 现役仓库地图；版本基线更新到 6.87.0；目录职责仍以实际源码和 arch-map 为准。 |

**英文指南**：新增 `docs/BEGINNER_GUIDE_EN.md`，并登记到 `docs/README.md`；翻译以中文原文为底，同时把已被当前 STATUS/代码确认的口径写成现在时（legacy 已删除、F1 为唯一终审、跨家族盲审未强制等）。

## 8. 诚实限制与未证明项

1. **价值未证明**：Q1 同预算基准只有 fake executor 数据，真实 agent
   pilot（Quad vs 单 agent、同预算、隐藏验收）未跑；委派/调度阈值
   未用真实账本证明最优。live 一键路径此前在代码层是断的（pilot
   要求 Q1,S1 双臂而 run_matrix live 只放 Q1、任务集顶层 budget
   被丢弃致 wall/tool 帽缺失、verdict 与 equal_budget_audit 两套
   claim 口径、模型一致性闸对 Q1 多值标签不可达），已修通并加
   负向测试；无密钥环境 pilot live 实测 fail-closed 拒绝、不写
   账本。接线修通不等于已证明——真实 pilot 仍未跑。
2. **真实联调部分完成**：Magpie 0.1.7433（隔离 `magpie serve --web` +
   本地 fake 上游，零外网/零真模型：显式模型/`X-Magpie-Session`/
   `/v1/magpie/route`/429 内消化/KeyRest 经 web Cookie 读取）与 Orca CLI
   1.4.321（隔离 headless `orca serve` + 项目/worktree/coordinator 终端，
   零真实 agent：多行 JSON/`runtime.reachable`/`run-create`/
   `task-create --run`/`task-list`/`dispatch-show`/`check --peek`/
   worker-start 拒绝非 agent 终端）已联调通过；LiteLLM 仍只有预设+probe
   未实机联调；MCP 真 server 已联调（2026-12-30 官方
   server-filesystem 2.6.0 真包 stdio + bwrap 沙箱：协商
   2024-11-05、18 工具、allowed 外路径拒读、write 默认拒绝、
   审计账落盘，opt-in `test_mcp_real.py`；远程托管 MCP 与
   OAuth 型 MCP 未联调，client 无 OAuth 发现）；探索者 fetcher
   实网、模型 analyzer、CLI agent 按工具清单调用，仍只经
   fake 测试；Claude/Codex 混跑未在真实
   设备端到端验证；strict/overlay 沙箱下真实 Hermes 会话未真机跑过
   （证据为 argv 断言 + 等价手工 bwrap + CI 边界测试；overlay 真实
   执行需 bwrap ≥0.10 复跑，一键判据 `scripts/live-proof.py overlay`
   三断言，本机 bwrap 0.9.0 已真跑验证 fail-closed 报版本不足）；
   Orca 真桌面端 UI 与 worker-start 真派真实
   agent（会调用真模型）仍未联调。
3. **token 用量接缝部分闭合、未实机验证**：网关 HTTP 路径
   usage 已回流 Quad 硬预算结算（§4.2），无 usage 按预留估算
   入账绝不记 0 并标 `usage_known=False`，预留租约自动回收；
   但 CLI agent 会话用量仍靠会话账事后归集，真实模型/checker
   usage 字段形状与估算精度未实机证明，被杀进程预留靠 TTL 回收。
4. **产品面半成品**：bash CLI 未换 Python；dashboard 大文件
   未收敛；`config/` 顶层仍有 21 个 JSON（加 `config/schemas/runtime.schema.json` 共 22 个跟踪配置 JSON）；生成模型数据（`model-rank.json` 595,293B、`model-rank-kind.json` 64,688B、`model-limits.json` 25,096B，合计约 685KB，另有 574B provenance manifest）
   仍在 git 内（按需手动工具已登记在 `scripts/README.md` §4.2，不接调度）。
   2026-12-30 评估：**本轮不做“生成模型数据出 git”**。当前 manifest 哈希/字节闸、`config validate`、`scripts/model-provenance.py --check`、离线测试与文档都依赖这些表；仓库也没有完整、确定性的离线再生成链路、外部产物发布/对象存储或下载校验 bootstrap。若未来移出，应先补齐：生成源与可复现命令、release artifact/LFS/对象存储策略、新克隆的 manifest 下载与校验、测试夹具/离线回归替代、文档与发布清单迁移、旧克隆的兼容/升级路径；在这些就绪前，保留跟踪文件和哈希清单的风险低于缺少 bootstrap 的产物外移。
   已修：`entrypoint-check.py` 现扫 `systemd/` 并按裸路径交叉校验；
   `session_history.py` / `trigger_pump.py` 已收编到 `runtime.paths`；
   20 个直接 `python3 scripts/*.py` 调用的入口脚本已补齐 `src` 路径引导
   （含 systemd 直起的 `agent-bridge.py` / `supervisor.py`）。
   路径口径已收口：scripts 豁免两文件保留（§4.5；eval_paper/react_baseline 的默认
   输出已走 `runtime.paths.life_dir()`）；src 裸 `Path.home()` 逐处核对后，mailbox/
   console 账本/diagnostics/discovery/sandbox pydeps 等状态路径均已走
   `AGENT_STACK_HOME`/`runtime.paths`，本轮再修 `agents/context.py` CodeBuddy 遥测
   跨隔离读宿主 `~/.codebuddy` 的串读；剩余裸 `Path.home()` 均为宿主口径
   （展示脱敏、宿主二进制/外置库、端口层零依赖兜底等），由 `test_v682_closure.py`
   AST 白名单闸逐一登记理由并锁定（新增未登记即红，修好未删也红）。
5. **CI 覆盖面**：`.github/workflows/ci.yml` 已补 Python 3.10/3.11/3.12
   矩阵及 hygiene/entrypoint/可执行位闸门，并新增独立 `coverage-ratchet`
   job（ubuntu/Python 3.12）采集 `src/agent_stack` 行覆盖与只增不减棘轮
   （2026-12-30 本机 macOS 实测 80.42%，基线 80.0%，见 TESTING-INVENTORY）；
   仍缺真实 agent pilot 联调。
6. **观测深度**：事件已落持久化文件跨进程聚合、关键事件默认
   可见、attempt 带时间戳 OTel 可算真实 start；traces/metrics/logs
   均为显式启用的导出面（logs 从 llm calls、topic 事件与审计派生，
   缺失真实时间或可验证 trace/span 关联时不补造），但 OTel 仍是导出
   不是实时管线，哈希链无外部锚定（同 uid 整表重算防不住）。
7. **校准信号单一**：只有成功率差+返工率两路；真实数据积累前
   自动调阈基本不触发。
8. **Swarm 面真实联调部分完成**：Orca CLI 1.4.321（隔离 headless
   `orca serve`：status 多行 JSON/`runtime.reachable`、run-create、
   task-create `--run`、task-list、dispatch-show（未派发 null）、
   check `--peek`、coordinator 终端身份、worker-start 拒绝非 agent
   终端）已联调通过；真 Orca 桌面端 UI、worker-start 真派真实 agent
   （会调用真模型）、真 OpenAI 云端 Agents SDK（真包 0.30.0
   形状已验 + 本地兼容假上游真跑 + base_url/agents extra 已补，
   见 §4.7；云端真账号未联调）、公网真远端
   A2A agent（含 stream/push 回调；本地官方 a2a-sdk 1.4.1
   echo 服务已真连：纯 v1 card 端点选择/SendMessage/GetTask
   到 TASK_STATE_COMPLETED，opt-in `test_a2a_official_real.py`；
   v1 三处断裂——delegate 状态归一、流式方法/版本头、端点
   选择——已修复并由 `test_live_proof_a2a_v1.py` 真 HTTP
   loopback + 双 gateway 钉住）、真 OAuth IdP（本地 loopback 假 IdP
   已验证 `client_secret_basic`/`client_secret_post`、RFC 8414
   metadata 发现、显式方法选择、metadata 404 回落 basic、畸形/
   issuer 矛盾/token_endpoint 不一致/不支持方法 fail-closed；
   tokenUrl/metadata 默认必须与 card 同 origin，异域名 IdP 须用户
   把 IdP origin 显式列入
   `AGENT_STACK_A2A_OAUTH_TOKEN_ORIGIN_ALLOWLIST`（https 精确
   origin、无通配符，http 非回环列名也拒）才放行——双 loopback
   origin 假 IdP 全链已由 `test_swarm_a2a_oauth.py` 钉住；这不是真
   IdP 联调，本机无 docker，Keycloak 等真 IdP 仍未真连，真实
   metadata 形态与 post 兼容性仍待验证）、
   真 GitHub/Slack/Linear webhook 公网回调（入站
   路由在 gateway 鉴权后且 Host 守卫只认 localhost/IP，公网
   回调必须反代改写 Host+注入 operate token；此形态已提供：
   nginx/caddy 样例 `config/webhook-proxy.*.example*` + 威胁
   模型 [WEBHOOK_REVERSE_PROXY_ZH.md](WEBHOOK_REVERSE_PROXY_ZH.md)
   + 本地真 HTTP 模拟四签名变体从严/直连仍拒
   `test_live_proof_webhook_proxy.py`，但真平台公网回调未
   联调。出站 webhook 通道本身已落地：默认关闭、纯 stdlib、
   HMAC-SHA256 时间戳签名+幂等键+有限退避重试+禁重定向+SSRF
   默认拒绝+密钥仅 env/secret 引用，挂在交付 outbox 终态出口，
   失败按分类重试/死信且不假报 sent，loopback 与离线假解析/假连接
   共 20 组断言见 `tests/unit/test_outbound_webhook.py` 与
   [OUTBOUND_WEBHOOK_ZH.md](OUTBOUND_WEBHOOK_ZH.md)；连接层 IP
   钉扎已补齐（每端点整轮仅一次解析、TCP 直连本次校验过的 IP、
   Host 头与 HTTPS SNI/证书校验保留原 hostname、多地址按序故障转移），
   真实公网端点联调仍未做）；
   真 OTel SDK+collector 已联调
   （2026-12-30 otelcol-contrib 0.142.0：traces/metrics
   真到达、账本 trace/span/parent id 与 start/end 保真、
   collector 宕机判 failed 不假报 sent 且不写 marker、恢复
   重发成功，opt-in `test_otel_real.py`）；logs 面同日补齐真实
   otelcol file exporter 联调：纯 stdlib `/v1/logs` 请求确实落盘，
   断言 resource/scope/logRecord、severity/body/`timeUnixNano` 与
   可证明的 trace/span 关联，真实 collector 非 2xx/宕机时关闭 hook
   判失败且不写成功 marker。仍未证明的是生产外部 collector/后端、
   TLS/鉴权、高吞吐与部分成功响应；5xx/partialSuccess 等继续由
   本地 fake HTTP 测试覆盖。
   其余契约由假 CLI/假模块/本地假服务器/真 HMAC 测试钉
   形状；magpie 探活已带绑定 `key_env` 的 Bearer 鉴权（经
   `config.secret()` 读 env/secrets.env，magpie 未声明时默认
   `MAGPIE_KEY`，无密钥不带头、带密钥不跟随重定向），且
   prefer_external 选定 external 后请求遇 401/403/5xx/连接类
   失败会直连重试一次（新 attempt 过全部闸、账本两行各自
   结算；429 保留 Magpie 休息语义、external_only 绝不回退、
   预算耗尽不重试）——假网关真 HTTP 已钉住
   （`test_capability_host.py`/`test_magpie_supply.py`），
   但开鉴权的真 Magpie 网关仍未实机联调；guardrail 预筛语料内 100%/0% 有过拟合
   风险，真实分布误报率未证明，裁决无自动判定、actor
   鉴权靠部署约定；checker 面板真模型分歧率无数据；
   拒绝趋势/doctor 耗时/告警等阈值非实测标定；账本轮转
   真长期量级与多进程同写交错未压测（口径 docstring
   明示）；dashboard Swarm 页未在真浏览器验视觉/布局
   （Node 验渲染逻辑与转义 + 本次 HTTP 200/section
   存在性）；Swarm 视图/doctor 结构债已按模块拆分推进，
   仍以 hygiene 报告为准。
   细节见 [SWARM_ORCA_REUSE_ZH.md](SWARM_ORCA_REUSE_ZH.md)
   未证明项汇总。

## 9. 下一步（按证据价值排序）

1. **真实 equal-budget pilot**：`scripts/eval_paper.py pilot
   --executor live --yes-live` 一条命令（Q1,S1 双臂、同预算三元组、
   隐藏验收、供给快照预注册），先 k=1 smoke 核对 S1 usage 回报与
   Q1 model 标签形状，再 20 题 k=3；并实机核对真实模型 usage
   字段形状与估算精度。
2. **真实联调**：允许额度下跑 worker-start 真 agent/真模型，
   真网关 HTTP / LiteLLM / Orca 桌面端 / 真远端 A2A / 真 OAuth IdP /
   真 GitHub/Slack/Linear webhook / 真 OTel collector 联调；
   契约与未证明项清单见 §8。
3. **CI 与平台**：核实三平台 CI（含 Windows 账本缓存与新增测试）绿证据；
   覆盖率报告与只增不减棘轮已接入 CI（`scripts/coverage-gate.py` /
   `tests/coverage-baseline.json`，首次 CI 采集后用 artifact 的
   `coverage.json` 校准基线）；Linux/Pi 真机全量回归按平台条件补。
   （src 裸 `Path.home()` 隔离收口已完成，见 §8.4。）
4. **产品面收敛**：Python CLI 替代 bash、dashboard 大文件收敛、
   配置合并/校验深化（本轮已扩全 JSON、provenance 与 warning 覆盖）、
   生成模型数据出 git（需先完成确定性生成/外部产物/bootstrap/测试夹具迁移；当前评估为暂不移动）。
5. **真实运行数据积累后**：复核校准阈值、探索者/管理者提议质量与
   拒绝趋势等观测阈值标定。
6. **文档维护**：深度文档仍以中文为主，补齐英文文档；新变更同步
   `docs/STATUS_ZH.md` / `CHANGELOG.md`，历史流水进 `docs/archive/`。
