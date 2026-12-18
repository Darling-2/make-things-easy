<div align="center">

# Agent Stack

**递归单元式多智能体交付系统：把一条目标变成一棵单元树，在隔离工作区里执行，用确定性闸门逐层验证，最后交付真实产物。**

[![CI](https://github.com/Darling-2/make-things-easy/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/Darling-2/make-things-easy/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-3776AB?logo=python&logoColor=white)](pyproject.toml)
[![Dependencies: none](https://img.shields.io/badge/dependencies-none-brightgreen)](#快速开始)
[![Platforms](https://img.shields.io/badge/platform-Linux%20%7C%20macOS%20%7C%20Windows-lightgrey)](#平台支持)
[![Version](https://img.shields.io/badge/version-6.70.2-informational)](CHANGELOG.md)
[![GitHub stars](https://img.shields.io/github/stars/Darling-2/make-things-easy?style=flat&logo=github&color=a8432a)](https://github.com/Darling-2/make-things-easy/stargazers)

[English](README.md) · **简体中文**

[![Agent Stack 横幅](docs/assets/banner.svg)](docs/ARCHITECTURE_ZH.md)

[概览](#概览) · [为什么是 Agent Stack](#为什么是-agent-stack) · [架构一览](#架构一览) · [快速开始](#快速开始) · [配置](#配置) · [常见问题](#常见问题) · [文档](#文档)

</div>

## 概览

Agent Stack 是一个自托管的 LLM 任务**交付系统**。提交一条目标，系统把它登记为 **Topic**，围绕它建立一棵递归的 **Quad Unit** 树：根单元先探索并决定是否拆分，叶子单元在隔离的项目工作区里执行，每一次交接都要通过确定性闸门，才会被汇报为"完成"。

它不是一群 Agent 的自由聊天。状态机、工作区、预算、提示词、转录与最终交付都由单一控制面掌握——模型自己说"做完了"不算证据。

- **递归计划树**：根单元先探索，判断目标是否能拆成 ≥ 2 个可独立交付的子目标，子单元继续递归。深度与单元数由真实的 calls / tokens / 时长预算推导，不设固定树深。
- **一个 Topic 一个隔离工作区**：所有单元共用 `<topics>/<topic>/workspace`；写会话声明 `write_set`，写集不相交的任务真正并行，相交的排队。
- **确定性验证闸门**：C1 微观计划 → C2 探索审查 → E1 产物审查 → C3 聚合 → C4 拆/做/收决策 → F1 根级终审。闸门失败产生结构化缺陷与有界返工，不会静默成功。
- **程序负责落权**：验收命令、状态转移、提交/合并、交付收口都由控制面执行；生产者不能给自己派审查。
- **可插拔执行壳**：默认 CLI 后端（Hermes / argv 模板），也可以在 `config/agents.json` 里把角色换成 HTTP agent、系统外文件信箱，或内置的 OpenAI 兼容 API agent——流程与角色层不动。
- **系统自有转录与证据**：每一轮的提示词、输出、用量和声明的产物都由系统记录（`store/transcripts.py`）；换 agent 不会丢对话。
- **幂等外部交付**：Topic 终态时收口交付物，外部请求通过持久化 delivery outbox 拿到回执——带租约、重试、退避与确认。
- **零运行时依赖**：只用 Python 标准库，Python ≥ 3.10。Linux 拥有完整能力；macOS / Windows 可跑控制面、编排、数据层与外部驱动。
- **任务书 → 可审计交付**：一句模糊目标会被落成确定性任务书（交付物、验收标准、约束、默认假设、质量 rubric、完成定义）；C1/C4/F1 对齐同一份合同，确定性交付评分卡把守终审；每个交付包都带 `RESULT.md`、`BRIEF.md`、`report.md`、`scorecard.json` 与 `manifest.json`。

## 为什么是 Agent Stack？

大多数 Agent 框架优化的是**对话**；Agent Stack 优化的是**可审计的交付**。

| | 典型 Agent 循环 | Agent Stack |
|---|---|---|
| **工作单元** | 一段不断变长的聊天记录 | 明确的 `Topic` + 递归 `Quad Unit` 状态机 |
| **工作区** | 所有任务共用一个目录 | 每个 Topic 独立工作区，按 `write_set` 加路径锁 |
| **"完成"** | 模型自己说完成了 | 确定性闸门 C1 → C2 → E1 → C3 → C4 → F1 |
| **落权** | Agent 自己决定提交或合并 | 控制面掌握验收命令、提交与收口 |
| **证据** | 日志散落在各个工具里 | 系统自有转录、产物哈希与验收账本 |
| **交付** | 发完即忘的消息 | 交付包 + 带重试与确认的幂等回执 |
| **后端** | 绑定某一个运行时 | 可插拔执行壳：CLI / HTTP / 信箱 / API agent |

**适合：** 长链路代码修改与重构、多步骤调研分析、需要审计痕迹的运维任务，以及任何"请拿出证据"的工作流。

**不适合：** 单轮聊天、简单问答，或希望开箱即用的 SaaS 产品。Agent Stack 是给愿意自己掌控运行时的团队用的自托管基础设施。

## 架构一览

![Agent Stack 架构一览](docs/assets/architecture.svg)

- **入口**：CLI、HTTP 网关、聊天插件与自主循环都走同一个 Intake。
- **控制面**：唯一 flow 循环持有单一租约；依赖、容量与状态转移都在这里判定。
- **执行面**：一侧是 Topic 级隔离工作区，另一侧是可插拔执行壳。
- **产出**：交付包、系统自有转录与幂等交付回执。

## 工作方式

```mermaid
flowchart TD
  G["目标 — CLI · HTTP Gateway · 聊天插件 · 自主循环"] --> I["Intake — 校验、配额，创建 Topic + 根 Unit"]
  I --> R["根 Unit — C1 微观计划 → 探索 → C2 → 聚合 → C3 → C4 宏观决策"]
  R -->|"拆成 ≥ 2 个可独立交付的子目标"| C["子 Unit — 递归"]
  R -->|"原子任务，或预算到界"| L["叶 Unit — 执行 → E1 审查 → 在 write_set 内提交"]
  C --> A["叶子执行；每个父级整合子交付物"]
  L --> A
  A --> F["根级 F1 交付前终审（全程唯一一次）"]
  F --> D["交付包 + 幂等交付回执"]
```

1. **Intake** 把目标登记为 Topic（状态、预算、工作区、转录），并创建处于 `INIT` 的根 Unit。
2. **唯一执行循环**（`scripts/flow.py --loop`，单一 `agent-flow` 服务）领取可运行的单元，检查依赖与容量，推进状态机。
3. **先探索再拆分**：单元依次经过 C1 微观计划 → 探索 → C2 审查 → 聚合 + C3 → C4 宏观决策。C4 只判"继续拆 / 转执行 / 收尾"，不是终审。
4. **拆分或执行**：容器创建子单元并等待；叶子进入 `EXECUTING`，产出工件、通过 **E1**，并在自己的 `write_set` 内提交。兄弟单元可以声明 `depends_on`（含跨父级引用），构成全局等待 DAG，创建时检查环与隐式死锁。
5. **逐层向上整合**：每个父单元在子单元完成后运行自己的执行器——读取子交付，产出父级自己的集成产物，而不是只做转发。
6. **终审与交付**：根节点跑唯一一次 **F1** 终审，随后 Topic 关闭：交付物收口到 `~/deliverables/<topic>/`，外部调用方收到幂等回执。

## 60 秒读懂核心概念

| 概念 | 含义 |
|---|---|
| **Topic** | 一条提交的目标：状态、预算、隔离工作区与转录（`received → tagged → running → closed / failed`，另有 `paused / quarantined`）。 |
| **Quad Unit** | 递归计划树的一个节点。`INIT → MICRO_PLANNING → EXPLORING → AGGREGATING → MACRO_PLANNING → EXECUTING → WAITING_CHILDREN → COMPLETED / FAILED`；容器负责拆分，叶子负责执行。 |
| **闸门 C1 / C2 / E1 / C3 / C4** | C1 微观计划；C2 只判前期探索；E1 只判执行产物；C3 聚合；C4 决定拆 / 做 / 收。 |
| **F1** | 根节点在交付前唯一一次独立终审。 |
| **`write_set`** | 任务声明会改动的路径。它是提交/合并闸门与路径锁——让不相交任务并行、相交任务排队；不是操作系统级权限（ACL）。 |
| **项目工作区** | 一个 Topic 一个工作区（`<topics>/<topic>/workspace`），整棵单元树共用。 |
| **执行壳** | `src/agent_stack/agents/shell.py`——默认 CLI，或 HTTP agent / 文件信箱 / 内置 API agent（`config/agents.json`）。 |
| **转录与捕获** | 每一轮会话的提示词、输出、用量、rc 与声明的产物，由系统保存（`store/transcripts.py`）。 |
| **任务书（Task Brief）** | 提交时确定性生成的交付合同（`brief.json` / `BRIEF.md`）：任务类型、交付物与验收标准、约束、默认假设、质量 rubric 与完成定义；C1/C4/F1 都对齐它。 |
| **交付标准评分卡** | F1 前的确定性闸（`flow/delivery_standard.py`）：任务书完整、报告含 结论/交付物/验证/限制、聚合证据可读、产物 sha256 逐字节一致、有运行级验收信号、无失败 Unit；必需项未过直接打回，不烧模型终审。 |
| **结果卡** | 每个交付包里的 `RESULT.md`：系统如何理解目标、交付了什么、验证与评分卡、已知限制、下一步；用 `agent-stack result <topic>` 查看。 |
| **Delivery outbox** | 持久化、幂等的外部回执：租约、重试、退避与确认（`store/delivery_outbox.py`）。 |

## 设计不变量

下面三条违反即 bug，不是风格问题：

1. **生产与判断分离**：检查者由控制面调用，生产者不能给自己派审查。
2. **程序负责落权**：验收命令、状态转移、提交/合并、交付收口由控制面执行；模型自报"完成"不算证据。
3. **失败不是成功**：有界救援 / 重试 / 重规划后仍无进展 → 隔离归档，不伪造交付；读不到的值写 `null`，不写 `0`。

## 快速开始

**要求**：Python ≥ 3.10；运行时无任何第三方依赖——只用标准库。安装器的配置校验（`lib/apply-config.py`）另需 PyYAML；在 Linux 上计划运行 `install.sh` 或安装器测试时，先执行 `python3 -m pip install pyyaml`。

```bash
git clone https://github.com/Darling-2/make-things-easy.git
cd make-things-easy
```

### 1. 跑离线闸门（不需要密钥和网络）

```bash
python3 tests/run-local.py          # 可移植全量回归（脚本式测试，不用 pytest）
python3 scripts/lint.py             # 语法 / 未定义名 / 吞异常注解检查
python3 scripts/docscheck.py        # 文档 ↔ CLI 一致性 + 版本单一事实源
python3 scripts/privacy-scan.py     # 发布卫生：Git 跟踪文件里无密钥 / 个人信息
python3 scripts/arch-map.py --check # 分层方向、角色覆盖、入口存在
python3 tests/test-architecture.py  # AST 分层锁 + 文档链接检查
```

> Windows 上用 `python` 代替 `python3`。依赖 Linux 专有接口（bwrap、systemd、`/proc`）或外部 Hermes 运行时的用例会带原因显示为*跳过*——CI 工作流会在 Linux、macOS、Windows 上运行同一套测试。

### 2. 不装 systemd，直接起控制面

```bash
python3 scripts/flow.py run                                    # 推进一步流程
python3 scripts/agent-gateway.py --port 9300 --token <TOKEN>   # 给程序和 agent 用的 HTTP 接口
python3 scripts/agent-inbox.py list --channel worker           # 系统外 agent 的文件信箱
python3 scripts/agent-dashboard.py --port 9200                 # 网页控制台（默认仅回环）
```

### 3. 提交目标并读取结果卡

```bash
python3 scripts/flow.py submit "做一个能自动整理桌面文件的工具，必须跨平台" \
  --origin human --name my-task
python3 scripts/flow.py brief my-task          # 系统如何理解目标（BRIEF.md）
python3 scripts/flow.py result my-task         # 交付结果卡（RESULT.md 视图；--json 给机器读）
python3 scripts/flow.py result my-task --json
```

流程关闭 Topic 后，`~/deliverables/my-task/` 里会有 `RESULT.md`（结果卡）、`BRIEF.md`（任务书）、`report.md`、`scorecard.json`、`manifest.json` 与 `files/`。Linux 上同一组命令也通过 `./bin/agent-stack submit|brief|result` 提供。

### 4. 配置真实模型接入

仓库里不包含任何模型配置。复制样例，填自己的 OpenAI 兼容端点：

```bash
mkdir -p config/private && chmod 700 config/private
cp config/stack.env.example config/private/secrets.env
chmod 600 config/private/secrets.env
# 编辑 config/private/secrets.env：GATEWAY_URL、GATEWAY_KEY、DASH_TOKEN 等
```

- [config/README.md](config/README.md) 说明每个配置文件及其安全默认值。
- 可选的角色后端：复制 `config/agents.example.json` → `config/agents.json`。
- 自主实现者线：复制 `config/life.example.json` → `config/life.json`（默认关闭自动集成）。

### 平台支持

| 平台 | 能力 |
|---|---|
| **Linux** | 完整能力：bwrap 沙箱（fail-closed）、systemd 用户服务、`install.sh`、worktree 与提交闸门。 |
| **macOS / Windows** | 控制面、Quad 编排、数据层与外部驱动。因为 bwrap 只有 Linux 有，`sandbox: "auto"` 会显式降级（日志与转录留痕）——只对可信任务使用；需要强制隔离时设 `"required"` 并在 Linux 上运行。 |

## 配置

| 文件 | 用途 | 安全默认 |
|---|---|---|
| `config/stack.env.example` | 全部密钥与端点变量模板 | 复制为 `config/private/secrets.env`（0700/0600，已忽略） |
| `config/agents.example.json` | 各角色执行壳后端 | 复制为 `config/agents.json`；默认 CLI |
| `config/life.example.json` | 自主循环策略与限额 | 复制为 `config/life.json`；默认关闭自动集成 |
| `config/runtime.json` | CLI 引擎模板与沙箱策略 | `sandbox: "auto"`（Linux fail-closed，其他平台留痕降级） |
| `config/limits.json` | 并发、预算、闸门与面板旋钮 | 已提交安全默认值；需要时本机覆盖 |
| `config/providers.json`、`config/models.json` | 供应商注册表与模型路由 | 不含密钥，只做路由 |

密钥永远不要写进被跟踪的文件。`config/private/` 已被 git 忽略，沙箱也会遮蔽它，模型跑出的命令读不到。

## 仓库地图

| 路径 | 内容 |
|---|---|
| `src/agent_stack/flow/` | Intake、调度、Quad 运行器、C1–F1 闸门、升级、交付、兼容 |
| `src/agent_stack/contracts/` | 数据形状：Topic、QuadUnit、Verdict、Defect …（零依赖） |
| `src/agent_stack/agents/` | 角色适配器、执行壳（`shell.py`）与其驱动 |
| `src/agent_stack/gateways/` | 模型路由、外部提交与投影、agent 消息队列 |
| `src/agent_stack/runtime/` | 并发准入、沙箱、特权、生命周期 |
| `src/agent_stack/store/` | Topic / Quad / handoff / delivery-outbox / transcripts 持久化 |
| `src/agent_stack/apps/` | 控制台数据层（只读） |
| `src/agent_stack/ops/` | 引擎判定、租约、审计、文档与卫生检查 |
| `scripts/`, `bin/` | CLI 入口、运维、诊断、安装脚本 |
| `dashboard/` | 网页控制台静态资源 |
| `roles/`, `skills/`, `hooks/`, `plugins/` | 角色提示、复用技能、hooks、Hermes 插件入口 |
| `config/` | 通用配置与 `*.example` 模板（无密钥） |
| `systemd/` | Linux 用户服务模板 |
| `tests/` | 脚本式离线测试（不含 live 探针） |

## 常见问题

**可以直接上生产吗？**
这是可审阅、可自托管的源码发布，不是开箱即用的成品。Linux 具备完整能力，macOS / Windows 可跑控制面与编排。哪些已就绪、哪些尚未证明，以 [docs/AUDIT_FINDINGS_ZH.md](docs/AUDIT_FINDINGS_ZH.md) 与 [docs/ROADMAP_ZH.md](docs/ROADMAP_ZH.md) 为准。

**必须装 Hermes 吗？**
不必须。Hermes 是默认 CLI 后端，但执行壳（`src/agent_stack/agents/shell.py`）可以把角色路由到 HTTP agent、系统外文件信箱或内置的 OpenAI 兼容 API agent；流程层与角色层不写死 Hermes。

**支持哪些模型供应商？**
任何 OpenAI 兼容端点都可以通过 `GATEWAY_URL` / `GATEWAY_KEY` 接入；[config/stack.env.example](config/stack.env.example) 也列出了可选直连供应商的占位键名。供应商注册表与模型目录在 `config/providers.json` 与 `config/models.json`，仓库不含任何密钥。

**Windows / macOS 能跑吗？**
可以跑控制面、Quad 编排、数据层与外部驱动。bwrap 提供的操作系统隔离只有 Linux 有；其他平台 `sandbox: "auto"` 会显式降级，并在日志与转录里留痕。需要严格隔离时，在 Linux 上设 `sandbox: "required"`。

**密钥放在哪里？**
放在 `config/private/secrets.env`（目录 0700、文件 0600，已被 git 忽略）或进程环境变量里。`config/stack.env.example` 只有占位键名。详见 [docs/SECURITY_AND_GITHUB_ZH.md](docs/SECURITY_AND_GITHUB_ZH.md)。

**怎么参与贡献？**
欢迎补深度文档的英文翻译、闸门的确定性负向测试、在 Linux 上运行平台相关测试、新增执行驱动或改进文档。先看 [CONTRIBUTING.md](CONTRIBUTING.md)。

## 文档

- [docs/README.md](docs/README.md) — 完整文档索引
- [AGENTS.md](AGENTS.md) — 给在本仓库工作的 AI agent 的单一入口
- [docs/BEGINNER_GUIDE_ZH.md](docs/BEGINNER_GUIDE_ZH.md) — 一条消息如何变成最终交付
- [docs/ARCHITECTURE_ZH.md](docs/ARCHITECTURE_ZH.md) — 架构、拓扑与执行时序
- [docs/ARCHITECTURE-MAP.md](docs/ARCHITECTURE-MAP.md) — 域、模块归属、依赖方向
- [docs/adr/README.md](docs/adr/README.md) — 架构决策记录（ADR）
- [docs/AGENT-ADAPTER.md](docs/AGENT-ADAPTER.md) — 任何 CLI / HTTP / 系统外 agent 如何接入
- [docs/RUNTIME-ADAPTER.md](docs/RUNTIME-ADAPTER.md) — CLI 引擎模板与沙箱策略
- [docs/EXTERNAL-HERMES-GUIDE.md](docs/EXTERNAL-HERMES-GUIDE.md) — 外部提交、拓扑与回执
- [docs/TESTING-INVENTORY.md](docs/TESTING-INVENTORY.md) — 测试分组、运行方式与平台边界
- [docs/AUDIT_FINDINGS_ZH.md](docs/AUDIT_FINDINGS_ZH.md) — 审计：能力、已知缺陷与限制
- [docs/SECURITY_AND_GITHUB_ZH.md](docs/SECURITY_AND_GITHUB_ZH.md) — 安全边界与发布检查
- [CHANGELOG.md](CHANGELOG.md) — 版本历史

## 项目状态与边界

- **版本 6.70.2** — 活跃开发中。这是可审阅、可自托管的源码发布，**不是解压即用的成品**：模型端点需要自备，目标机器上按 [config/README.md](config/README.md) 重建配置。
- **验证范围** — 可移植测试集在任何系统上都能跑；Linux 专属与外部依赖用例在 macOS / Windows 会带原因跳过，由 CI 工作流（`.github/workflows/ci.yml`）的 Linux、macOS、Windows 任务覆盖。当前 CI 结果看 Actions 页；每个闸门证明了什么、没证明什么见 [docs/TESTING-INVENTORY.md](docs/TESTING-INVENTORY.md)。Linux/Pi 全量回归与真实端到端模型运行仍是最终依据。
- **已知缺口** — 项目对自身边界是明示的：见 [docs/AUDIT_FINDINGS_ZH.md](docs/AUDIT_FINDINGS_ZH.md) 与 [docs/ROADMAP_ZH.md](docs/ROADMAP_ZH.md)。哪些已就绪、哪些没有，以审计文档为准，而不是这一页。
- **仓库里永远不会有** — API 密钥、运行状态、个人配置、聊天记录或用户数据。密钥放在被 git 忽略的 `config/private/` 分区。

### 路线图重点

- C1–F1 各闸门独立契约，以及更强的角色/模型隔离。
- 类型化预算估算与可重复的大型任务基准。
- Linux / Raspberry Pi 全量回归与真实端到端验证。
- 更多执行驱动与跨平台故障注入测试。

完整计划见 [docs/ROADMAP_ZH.md](docs/ROADMAP_ZH.md)。

## 安全

见 [SECURITY.md](SECURITY.md)：安全姿态与部署加固清单（服务默认只监听回环、控制台令牌门禁、沙箱 fail-closed、密钥隔离）。

## 贡献

欢迎 Issue 和 PR——见 [CONTRIBUTING.md](CONTRIBUTING.md) 与 [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md)。适合的贡献包括：深度文档的英文翻译、针对闸门的确定性负向测试、在 Linux 上运行平台相关测试。

## 许可证

[MIT](LICENSE) © agent-stack contributors

网页控制台内置的 Light UI 来自 Lancer / pi-gui（MIT），署名见 [dashboard/vendor/light-ui/NOTICE](dashboard/vendor/light-ui/NOTICE)。

---

如果这个项目对你有用，点个 Star 能让更多人找到它。
