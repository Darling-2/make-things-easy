<div align="center">

# Agent Stack

**面向复杂任务的多 agent 自主交付系统：拆分只在收益大于协调成本时发生，验证靠证据，交付可审计。**

[![CI](https://github.com/Darling-2/make-things-easy/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/Darling-2/make-things-easy/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-3776AB?logo=python&logoColor=white)](pyproject.toml)
[![Dependencies: none](https://img.shields.io/badge/dependencies-none-brightgreen)](#快速开始)
[![Platforms](https://img.shields.io/badge/platform-Linux%20%7C%20macOS%20%7C%20Windows-lightgrey)](#平台支持)
[![Version](https://img.shields.io/badge/version-6.86.0-informational)](CHANGELOG.md)

[English](README.md) · **简体中文**

[![Agent Stack banner](docs/assets/banner.svg)](docs/ARCHITECTURE_ZH.md)

[30 秒演示](#30-秒零密钥演示) · [为什么是它](#为什么是-agent-stack) · [如何工作](#如何工作) · [快速开始](#快速开始) · [安全](#安全边界) · [边界](#诚实边界) · [文档](#文档)

</div>

## 30 秒零密钥演示

**不需要 API key、不需要联网、不需要任何第三方运行依赖。** 用确定性剧本驱动真实的 Quad 控制面跑完一条完整交付链，验证命令由控制面真实执行：

```bash
git clone https://github.com/Darling-2/make-things-easy.git
cd make-things-easy
python3 scripts/demo.py        # 或 ./bin/agent-stack demo
```

```
Unit 状态链  : MICRO_PLANNING → EXECUTING → AGGREGATING → MACRO_PLANNING
verify 命令  : python3 -m unittest -q test_greeting.py
  ✓ rc=0  Ran 3 tests in 0.000s  OK
final_verify : True · scorecard: 100/100
结果    : closed / COMPLETED · 5 步 · ~1.4s · 0 API keys · 0 network
产物    : README.md, greeting.py, test_greeting.py
```

[![Agent Stack 30 秒零密钥演示](docs/assets/demo.svg)](docs/assets/demo.svg)

演示中的 planner / agent / checker 是确定性剧本（`mode=fake`）；状态机、闸门、verify 执行、任务书、评分卡与交付收口全部是**生产代码**。它证明控制面真的在运转，不代表真实模型的产出质量。真实任务见[快速开始](#快速开始)。

## 为什么是 Agent Stack

多数 agent 框架要么是聊天循环，要么是模型自己宣布完成的固定 DAG。Agent Stack 翻转了权威归属：**模型产出工作和判断，程序拥有状态、验证、提交与交付权。**

| | Agent Stack | 常见 agent 框架 | 编码 agent（CLI/IDE） |
|---|---|---|---|
| 工作单元 | 类型化 **Unit 合同**（目标/交付物/验收/写集/预算份额） | 消息 / 提示词 / 图节点 | 会话 / 轮次 |
| 谁判「完成」 | 确定性 `verify_commands` + 独立检查闸门（C1/C2/E1/C3/C4/F1） | 模型自报或人工 | 模型自报 |
| 分解方式 | 自适应：默认 solo，收益超过协调成本才拆 | 固定角色或静态图 | 隐式 / 手动 |
| 执行边界 | 项目级工作区、验绿才合入、Linux bwrap 沙箱 | 各异，常直连宿主 | 直接宿主 |
| 可审计性 | 任务书、转录、attempt 账本、评分卡、`RESULT.md` | 通常只有日志 | 会话历史 |
| 运行依赖 | **仅 Python 标准库**，4GB 树莓派可跑 | 通常多依赖 | 原生二进制 + 云服务 |

如果你要的是开箱 SaaS 或聊天式代码助手，它不是。如果你要的是一套自托管、可检查、能挑战长任务且**拒绝把失败伪装成成功**的运行时，请继续。

## 这是什么

Agent Stack 把一个目标变成 **Topic**：隔离工作区、递归 **Quad Unit** 树、任务书、预算、转录和交付包。确定性控制面拥有状态、调度、验证、合并与交付关闭权；模型只产出工作与判断，永远不拥有权威。模型自称“完成”不是证据。

它服务于长周期复杂开发、调研与运维任务——需要分解、上下文隔离、独立验证和审计轨迹的场景。它不是群聊，不是模拟岗位的固定流水线，也不是开箱 SaaS。

## 设计哲学

1. **默认一个能干的 lead agent。** 只有并行收益 + 上下文隔离收益 + 风险隔离收益 > 协调/交接/聚合/检查/token/延迟成本时才拆。
2. **Unit 是工作合同**，不是人设：目标、交付物、验收、接口、独立性、写集、预算份额、类型化端口。
3. **先证据后分解。** 规划者先看确定性工作区索引，可请求有界只读摘录，再承诺计划。
4. **生产与判断分离。** 检查者由控制面派发，生产者不能审自己。
5. **程序拥有权威。** 验证命令、状态迁移、合并、交付都由确定性代码执行。
6. **失败局部化，绝不伪装。** 失败子 Unit 被隔离给父级决策、替换或显式降级；部分交付不能以成功姿态过终审。
7. **测量而非仪式。** attempt 账本、checker 置信与同预算基准的存在，是为了校准策略而非宣称策略。

## 如何工作

```mermaid
flowchart TD
  G["目标"] --> I["Intake：Topic + 任务书 + 根 Unit"]
  I --> P["规划证据 + 调查回路"]
  P --> D{"分解？"}
  D -->|"否：direct lead"| E["执行 + 客观验证"]
  D -->|"是：子 Unit"| C["子 Unit 递归 / 动态委派"]
  C --> A["父级整合真实子交付"]
  E --> V["按风险走 E1 / C3 / C4"]
  A --> V
  V --> F["F1 终审 + 交付记分卡"]
  F --> O["交付物 + 幂等 outbox 回执"]
```

Unit 阶段：`INIT → MICRO_PLANNING → EXPLORING → AGGREGATING → MACRO_PLANNING → EXECUTING → WAITING_CHILDREN → COMPLETED / FAILED`。闸门：C1 计划、C2 探索、E1 执行、C3 聚合、C4 拆分/执行决策、F1 根终审。Direct 模式跳过冗余审查但必须有可执行验证；只有 rubric 的 direct 会被升为 standard。

## 核心机制

### 自适应 Unit 树
- **动态委派：** executor 工作中发现可隔离子问题，可输出显式 `DELEGATION_JSON` 章程；控制面校验交付物/验收/接口/独立性/预算/写集重叠，追加子波次，等待后父级恢复整合。支持单子委派与失败子替换；被策略拒绝的工作不能靠委派绕过。
- **探索改变计划：** 声明 unknowns 或显式 `PLAN_CHANGE:` 触发一次证据驱动的 confirm/revise 重规划（executor 运行前）。
- **类型化 spec 与 handoff：** 决策、假设、风险、未决问题、证据、交付物、验证结构化向上传递，聚合不再把语义压扁。
- **类型化端口：** JSON schema 子集、Python 符号/参数、文件产物、CLI/HTTP 声明校验通过才可发布 READY；端口指纹变化使版本递增并 supersede 旧形状，消费者可钉 `expected_port_sha256`。

### 带证据规划
- 确定性规划证据包：有界工作区索引、测试、兄弟状态/handoff 决策与失败记录——不读文件正文，不头截 JSON。
- **调查回路：** Micro/Macro 规划者可先答 `{"investigate": [...]}`，控制面回读工作区内有界只读摘录/搜索命中（敏感路径与逃逸拒绝、总量封顶、最多 2 轮），再正式分解。

### 预算是分配，不只是熔断器
- 每棵子树按路径 `budget_share` 乘积获得根预算份额（子合计 ≤85%，≥15% 留给父级整合/终审），用量归属到所属 Unit。
- 85% 软上限后拒绝新委派并把并行压到串行收敛；根硬预算仍 fail-closed。

### 调度
- Ready Unit 按下游解锁、阶段、深度、等待老化评分：关键工作优先，低扇出不饥饿。
- **连续补位：** 任一 Unit 完成立即补入下一个 ready（重读复核），不再等整波屏障；fatal 暂停/预算/infra 信号停止补位。

### 验证经济学与失败处理
- 客观验证失败不买模型 checker；验证通过时 `NO_CHANGE:` 是合法结果。
- 隔离改动先验后合，验红分支丢弃；合并后复验，失败退回合并前 HEAD；共享工作区验红回滚改动路径。
- **Attempt 策略阶梯：** 缺陷指纹归一化，换措辞不重置计数——首次精确修复，第二次强制新会话换策略，第三次禁止同路线重试（委派/重规划/显式降级）。
- Checker 置信/证据覆盖只记录校准，不作未校准的拒绝阈值。

### 测量
- Append-only attempt 账本（跨进程锁、字段有界、spec 哈希）+ `recommend()` 按成功率与单位成功成本校准；样本不足不下结论。
- `scripts/quad-bench.py` 在同预算下比较 `single_lead` / `quad_direct` / `quad_adaptive` / `flat_fanout`，hidden acceptance 对 adapter 不可见。Fake 模式只验 harness 形状；pilot 任务是校准占位，不是能力证据。

## 安全边界

- 验证/假设命令在 Linux bwrap 中运行：只读根、仅工作区可写、`.git` 只读、环境清空、密钥路径遮蔽、**默认无网络**（先探测内核支持，显式 opt-in）；agent 会话保留网络走模型 API。
- Frozen 区 fail-closed；委派不能绕策略拒绝；预算/深度/环/验收 fail-closed。
- Gateway/dashboard 做 Host/Origin/Sec-Fetch/Content-Type 校验；转录捕获拒绝敏感路径、落盘前脱敏，副本 `0600`。
- 密钥只在 gitignored 的 `config/private/`（0700/0600）或环境变量中，仓库不含任何密钥。

## 快速开始

**要求：** Python ≥ 3.10，运行时仅标准库。安装器配置校验另需 PyYAML（`python3 -m pip install pyyaml`，跑 `install.sh` 或安装器测试时）。

```bash
./bin/agent-stack demo                # 30 秒零密钥跑通真实控制面（推荐第一步）
./bin/agent-stack setup               # 5 秒体检，只给一条下一步（只读）
python3 scripts/bootstrap.py --check   # 能力矩阵：本机 agent/网关/配置，零写入
python3 scripts/bootstrap.py           # 按探测生成配置（不覆盖已有文件）
python3 scripts/flow.py setup   # 等价 agent-stack setup；--init 跑最小配置向导
```

想理解某个面板旋钮何时生效、或对照场景预设，用只读的
`./bin/agent-stack config explain [旋钮]` 与 `./bin/agent-stack config profile [starter|balanced|research]`；
发布前校验用 `./bin/agent-stack config validate --strict`。

`setup` 会指出缺什么（agent 后端/配置）并只给一条下一步；就绪后提交
第一个任务。人只记八个动词：`setup / submit / cockpit / watch /
pause / resume / steer / result`（见 [docs/PRODUCT_UX_ZH.md](docs/PRODUCT_UX_ZH.md)）。

```bash
python3 scripts/flow.py submit "做一个整理桌面文件的工具，必须跨平台" --name my-task
python3 scripts/flow.py run --topic my-task   # 推进一轮（或 run --loop 常驻自动接手）
python3 scripts/flow.py cockpit               # 驾驶舱：在干什么/卡在哪/花多少/需要你什么
python3 scripts/flow.py watch my-task         # 盯着推进，终态/需你决定时退出
python3 scripts/flow.py pause my-task --instruction "改成只支持 macOS"  # 改目标重规划
python3 scripts/flow.py resume my-task
python3 scripts/flow.py result my-task        # 交付结果卡
python3 scripts/agent-dashboard.py --port 9200
```

开发验证（改代码时跑）：

```bash
python3 tests/run-local.py
python3 scripts/lint.py
python3 scripts/docscheck.py
python3 scripts/privacy-scan.py
python3 scripts/arch-map.py --check
python3 tests/test-architecture.py
```

> Windows 用 `python` 代替 `python3`。Linux 专属（bwrap/systemd/`/proc`）与外部 Hermes 用例会带理由跳过；CI 在 Linux/macOS/Windows 跑同一套。

关闭后 `~/deliverables/<topic>/` 含 `RESULT.md`、`BRIEF.md`、`report.md`、`scorecard.json`、`manifest.json` 与 `files/`。

想离线验证同预算基准管线（不花真额度）：

```bash
./bin/agent-stack bench   # 默认 fake 模式：只验 harness/账本形状，不是能力分数；真跑加 --mode command --adapter-cmd ...
```

配置模型访问（仓库不带任何模型配置）：

```bash
mkdir -p config/private && chmod 700 config/private
cp config/stack.env.example config/private/secrets.env
chmod 600 config/private/secrets.env
# 编辑 GATEWAY_URL / GATEWAY_KEY / DASH_TOKEN ...
```

见 [config/README.md](config/README.md)。可选角色后端 `config/agents.example.json` → `config/agents.json`（默认 CLI；支持 HTTP agent、文件 mailbox、内置 OpenAI 兼容 API agent）；自治策略 `config/life.example.json` → `config/life.json`（自动整合默认关）。

### 平台支持

| 平台 | 能力 |
|---|---|
| **Linux** | 全能力：bwrap 沙箱（fail-closed）、systemd user units、`install.sh`、worktree/提交闸门。 |
| **macOS / Windows** | 控制面、Quad 编排、数据层、外部驱动。bwrap 为 Linux 专属，`sandbox: "auto"` 显式降级并记录；只跑可信任务，严格隔离用 Linux `sandbox: "required"`。macOS 没有 systemd：推进器与看板用 `launchd/` 模板（见 `launchd/README.md`）；`agent-supervisor` 绑定 systemd，macOS 上缺位（进程崩溃重启由 launchd `KeepAlive` 承担）。 |

## 仓库地图

| 路径 | 内容 |
|---|---|
| `src/agent_stack/flow/` | Intake、Quad runner、委派、规划证据/调查、预算信封、attempt 账本/策略、bench、闸门、交付 |
| `src/agent_stack/contracts/` | Topic、QuadUnit、spec、类型化端口、裁决（零依赖） |
| `src/agent_stack/agents/` | 执行壳与驱动（CLI / HTTP / mailbox / API） |
| `src/agent_stack/runtime/` | 容量准入、沙箱、权限、生命周期 |
| `src/agent_stack/store/` | Topic / Quad / 转录 / delivery outbox 持久化 |
| `src/agent_stack/gateways/`、`apps/`、`ops/` | 模型路由、控制台数据层、租约/审计/卫生 |
| `scripts/`、`bin/` | CLI 入口（见 [docs/ENTRYPOINTS.md](docs/ENTRYPOINTS.md)）、运维、诊断 |
| `dashboard/`、`roles/`、`skills/`、`config/`、`systemd/` | Web 控制台、角色提示、技能、配置模板、服务单元 |
| `tests/` | 脚本式离线测试，闸门带负向用例 |

Legacy 说明：Quad 是唯一交付引擎，intake 路由拒绝 legacy topic，`scripts/legacy-drain.py` 只观测遗留 legacy 记录；但 legacy pipeline/unit 模块仍留在树内（被测试与少量控制台/自治路径引用），尚未归档删除，不属于活跃引擎链路。模型供给数据带 provenance 清单（`scripts/model-provenance.py`）。

<details>
<summary>发布记录与稳定化日志（v6.65–v6.85）——点击展开</summary>

## 2026-12-28 全量验证、修复与整理

新增面向能力型 CLI agent 的文件任务包（`flow/prompt_pack.py`，能力不支持时回退内联）；验收命令归一化只在 shell 命令位改写 `python`/`pytest`，不再破坏引号与 heredoc 内的脚本字面量；所有闸门收到当前 Unit 目标与子 Unit 授权边界，避免把只负责子项目的子 Unit 拿根任务书误判；修复 macOS CLI（`hostname -I` 回退、自包含 `keys`、可用的 `flow phases`）。真实 Topic 验收通过：`e2e-multi-1228`（10/10 判据）与 `e2e-split-1228`（C4 拆出 3 个子 Unit + 根整合，21/21 verify 判据、scorecard 100、F1 pass——该轮生成式 holdout 降级未执行，现在会在评分卡与结果卡中明确披露）。公开树清理内部工作分析、v7 设计草稿与过时删除计划（跟踪文件 892 个），重写运行手册并同步全部文档。最终本地 macOS 回归：**324 通过 / 0 失败 / 31 跳过**；lint、docscheck、privacy-scan（Git 跟踪口径 0 命中）、arch-map、entrypoint-check 与 test-architecture 全绿。详见 [docs/STATUS_ZH.md](docs/STATUS_ZH.md) 与 [CHANGELOG.md](CHANGELOG.md)。

## v6.81–v6.85 做了什么

overlay 会话与 ApiAgent 严格默认拒绝沙箱、控制台收敛到单一入口（v6.81）；七线整合——一致性/试点准备、能力上限、可移植生态、Swarm/Orca 复用、自进化、产品 UX、可靠性与安全（v6.84）；Swarm 批次 13–70 全量纳入——工具执行审批、A2A 客户端/流式/推送/OAuth、多触发源 intake（GitHub/Slack/Linear）、decision gate、护栏裁决、账本轮转、控制台 Swarm 面板、OTel metrics（v6.85）。2026-12-26 收口：缺陷修复批次（hygiene 除零、批量 CAS 回滚、状态临时文件/路径越界、unit_spec 重复键、Windows 文件锁）、CI 补 hygiene/entrypoint-check/可执行位闸门与 Python 3.10–3.12 矩阵、首启 `setup` / `doctor --quick`、只读 `config explain/profile` 与 `validate --strict`、`/cockpit` 接入控制台、控制台生命带每桶 tokens、死代码候选清零。核心运行期仍零第三方依赖；Swarm 新开关默认关。见 [CHANGELOG.md](CHANGELOG.md) 与 [docs/STATUS_ZH.md](docs/STATUS_ZH.md)。

## v6.75–v6.80 做了什么

外部复用批次（进展账本停滞评估、提议新颖性去重、认知类型）；便携插件架构（agent 注册表发现、每 Unit agent 路由、magpie/LiteLLM 网关预设）；企业级硬化（每 Unit 派发接线、反馈环、checker 置信、终态锁、坏 Unit 隔离）；删除设计冲突旧件（omniroute shim、legacy unit 引擎、经典 pipeline，Quad 成为唯一引擎）；OTel gen_ai 导出与 agent/gateway 发现；自治落地走 Quad intake、Q1 同预算基准臂（仅 fake executor）、token/wall 硬预算闸、首次使用闭环；MCP client 与工具面注入审计；checker 跨家族独立默认要求；探索者向外/管理者向内自主双角色与模型 analyzer；校准有界自动调阈；人工干预闭环（needs-human 编号动作、隔离一键恢复）；结构化 JSON 观测与 Prometheus 导出；verify 与 strict Quad agent 会话同为默认拒绝最小可见沙箱（工具链闭包显式挂载，降级是明确事件，绝不静默回退全盘）。见 [CHANGELOG.md](CHANGELOG.md) 与 [docs/PR2_SUMMARY_ZH.md](docs/PR2_SUMMARY_ZH.md)。

## v6.65–v6.74 做了什么

自适应动态委派与类型化 handoff；全项目硬化（沙箱环境/`.git`、frozen fail-closed、gateway 校验、类型化端口、checker 置信、attempt 账本、bench 骨架、CI 隔离）；子树预算配额与规划证据包；合并复验与共享回滚；attempt 策略阶梯、capture/dashboard 硬化、bench command adapter；outbox/终态守卫、legacy-drain 观测、入口清单、模型 provenance；三平台 CI 修复；规划调查回路、调度价值+老化、预算降级动作；沙箱网络策略与端口指纹失效；转录脱敏与校准消费者；连续补位调度。见 [CHANGELOG.md](CHANGELOG.md) 与 [docs/UNIT_TREE_REDESIGN_ZH.md](docs/UNIT_TREE_REDESIGN_ZH.md)。

</details>

## 诚实边界

- 尚无同预算单 agent 对照实测：机制设计有原理依据，优越性**尚未**被测量。先用真实 adapter 跑 bench pilot，再谈收益。
- 规划调查是控制面摘录回读，不是自由工具会话；委派/调度/预算评分是待校准启发式。
- 沙箱：verify 命令与 strict Quad agent 会话在 Linux 上同为默认拒绝最小可见（verify 在内核支持时无网络）；ApiAgent shell 模式与 scripts/ 旧 overlay 会话隔离仍较弱。
- Legacy 引擎/经典 pipeline 已退出路由（Quad 是唯一引擎），但遗留模块仍在树内待归档删除；平面拆分、CLI 整合、生成数据移出仓库仍是路线图项，未完成。
- 这是自托管源码发布，不是开箱产品；边界以审计与路线图为准：[docs/AUDIT_FINDINGS_ZH.md](docs/AUDIT_FINDINGS_ZH.md)、[docs/ROADMAP_ZH.md](docs/ROADMAP_ZH.md)。

## 参与共建

欢迎贡献，尤其是**英文文档**（当前深度文档以中文为主）、真实模型基准试点、跨平台 CI 修复，以及按 `scripts/hygiene.py --summary` 的清单拆分巨型模块。

- [CONTRIBUTING.md](CONTRIBUTING.md) — 开发环境、门禁与冻结区规则
- [GOVERNANCE.md](GOVERNANCE.md) — 维护者角色与决策流程
- [docs/HEALTH_AUDIT_2026-12-28.md](docs/HEALTH_AUDIT_2026-12-28.md) — 健康度评分、风险与优先级
- [.github/CODEOWNERS](.github/CODEOWNERS) — 评审归属
- [docs/GOOD_FIRST_ISSUES.md](docs/GOOD_FIRST_ISSUES.md) — 8 个基于真实扫描数据的可认领任务
- [docs/GETTING_STARTED_EN.md](docs/GETTING_STARTED_EN.md) — 英文 10 分钟上手指南
- 提 bug 时请先跑 `python3 scripts/demo.py` 并附上输出。

如果这个项目帮到了你或让你学到东西，欢迎 **Star** —— 这对单人维护的开源项目非常重要。

## 文档

- [docs/README.md](docs/README.md) — 文档索引
- [AGENTS.md](AGENTS.md) — AI agent 入口
- [docs/UNIT_TREE_REDESIGN_ZH.md](docs/UNIT_TREE_REDESIGN_ZH.md) — 自适应 Unit 树重设计
- [docs/ARCHITECTURE_ZH.md](docs/ARCHITECTURE_ZH.md) · [docs/ARCHITECTURE-MAP.md](docs/ARCHITECTURE-MAP.md) · [docs/adr/README.md](docs/adr/README.md)
- [docs/BEGINNER_GUIDE_ZH.md](docs/BEGINNER_GUIDE_ZH.md) · [docs/AGENT-ADAPTER.md](docs/AGENT-ADAPTER.md) · [docs/RUNTIME-ADAPTER.md](docs/RUNTIME-ADAPTER.md)
- [docs/TESTING-INVENTORY.md](docs/TESTING-INVENTORY.md) · [docs/ENTRYPOINTS.md](docs/ENTRYPOINTS.md) · [CHANGELOG.md](CHANGELOG.md)
- [SECURITY.md](SECURITY.md) · [CONTRIBUTING.md](CONTRIBUTING.md) · [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md)

## 许可

[MIT](LICENSE) © agent-stack contributors。Web 控制台 vendored Light UI（Lancer / pi-gui，MIT），见 [dashboard/vendor/light-ui/NOTICE](dashboard/vendor/light-ui/NOTICE)。
