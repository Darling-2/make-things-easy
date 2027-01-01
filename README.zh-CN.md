<div align="center">

# mte

**Make Things Easy — 面向复杂任务的自托管多 agent 交付系统。**
**拆分只在收益大于协调成本时发生，验证靠证据，失败如实记录。**

[![CI](https://github.com/Darling-2/make-things-easy/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/Darling-2/make-things-easy/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-3776AB?logo=python&logoColor=white)](pyproject.toml)
[![Dependencies: none](https://img.shields.io/badge/dependencies-none-brightgreen)](#快速开始)
[![Platforms](https://img.shields.io/badge/platform-Linux%20%7C%20macOS%20%7C%20Windows-lightgrey)](#平台支持)
[![Version](https://img.shields.io/badge/version-6.88.0-informational)](CHANGELOG.md)

[English](README.md) · **简体中文**

[![mte banner](docs/assets/banner.svg)](docs/ARCHITECTURE_ZH.md)

[30 秒演示](#30-秒零密钥演示) · [为什么是 mte](#为什么是-mte) · [如何工作](#如何工作) · [快速开始](#快速开始) · [安全](#安全边界) · [已知边界](#已知边界) · [文档](#文档)

</div>

## 30 秒零密钥演示

**不需要 API key、不需要联网、不需要任何第三方运行依赖。** 用确定性剧本驱动真实的 Quad 控制面跑完一条完整交付链，验证命令由控制面真实执行：

```bash
git clone https://github.com/Darling-2/make-things-easy.git
cd make-things-easy
python3 scripts/demo.py
```

```
Unit 状态链  : MICRO_PLANNING → EXECUTING → AGGREGATING → MACRO_PLANNING
verify 命令  : python3 -m unittest -q test_greeting.py
  ✓ rc=0  Ran 3 tests in 0.000s  OK
final_verify : True · scorecard: 100/100
结果    : closed / COMPLETED · 5 步 · ~1.5s · 0 API keys · 0 network
产物    : README.md, greeting.py, test_greeting.py
```

[![mte 30 秒零密钥演示](docs/assets/demo.svg)](docs/assets/demo.svg)

演示中的 planner / agent / checker 是确定性剧本（`mode=fake`）；状态机、闸门、verify 执行、任务书、评分卡与交付收口全部是**生产代码**，用来验证控制面的运转；真实模型产出质量的证据见[快速开始](#快速开始)。

## 这是什么

mte 把一个目标变成 **Topic**：隔离工作区、递归 **Quad Unit** 树、任务书、预算、转录和交付包。确定性控制面拥有状态、调度、验证、合并与交付关闭权；模型只产出工作与判断。模型自称“完成”不作为证据。

它服务于需要分解、上下文隔离、独立验证和审计轨迹的长周期复杂开发、调研与运维任务。

## 为什么是 mte

多数 agent 框架要么是聊天循环，要么是模型自己宣布完成的固定 DAG。mte 翻转了权威归属：**模型产出工作和判断，程序拥有状态、验证、提交与交付权。**

| | mte | 常见 agent 框架 | 编码 agent（CLI/IDE） |
|---|---|---|---|
| 工作单元 | 类型化 **Unit 合同**（目标/交付物/验收/写集/预算份额） | 消息 / 提示词 / 图节点 | 会话 / 轮次 |
| 谁判「完成」 | 确定性 `verify_commands` + 独立检查闸门（C1/C2/E1/C3/C4/F1） | 模型自报或人工 | 模型自报 |
| 分解方式 | 自适应：默认 solo，收益超过协调成本才拆 | 固定角色或静态图 | 隐式 / 手动 |
| 执行边界 | 项目级工作区、验绿才合入、三平台原生 OS 沙箱（Linux bubblewrap / macOS Seatbelt / Windows AppContainer + Job Object） | 各异，常直连宿主 | 直接宿主 |
| 可审计性 | 任务书、转录、attempt 账本、评分卡、`RESULT.md` | 通常只有日志 | 会话历史 |
| 运行依赖 | **仅 Python 标准库**，4GB 树莓派可跑 | 通常多依赖 | 原生二进制 + 云服务 |

如果你需要一套自托管、可检查、能承接长任务的运行时，请继续。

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

状态机唯一真源是 `contracts/unit.py`（`QuadUnit`）：**九态 `QuadPhase`**（`INIT / MICRO_PLANNING / EXPLORING / EXECUTING / AGGREGATING / MACRO_PLANNING / WAITING_CHILDREN / COMPLETED / FAILED`）× **四态 `ScheduleState`**（`ready / blocked / running / done`）× **六态 `ControlState`**（`running / requested / pausing / paused / replanning / retired`），由 `ALLOWED_TRANSITIONS` 与 `validate_state()` 校验 9×4×6=216 组合中的 74 个 `LEGAL_STATES`。上方演示输出只列出本次运行经过的 4 个 phase。闸门：C1 计划、C2 探索、E1 执行、C3 聚合、C4 拆分/执行决策、F1 根终审。Direct 模式跳过冗余审查但必须有可执行验证；只有 rubric 的 direct 会被升为 standard。

## 设计哲学

1. **默认一个能干的 lead agent。** 只有并行收益 + 上下文隔离收益 + 风险隔离收益 > 协调/交接/聚合/检查/token/延迟成本时才拆。
2. **Unit 是工作合同**：目标、交付物、验收、接口、独立性、写集、预算份额、类型化端口。
3. **先证据后分解。** 规划者先看确定性工作区索引，可请求有界只读摘录，再承诺计划。
4. **生产与判断分离。** 检查者由控制面派发，生产者不能审自己。
5. **程序拥有权威。** 验证命令、状态迁移、合并、交付都由确定性代码执行。
6. **失败局部化。** 失败子 Unit 被隔离，交给父级决策、替换或显式降级；部分交付在终审前如实标注。
7. **校准靠测量。** attempt 账本、checker 置信与同预算基准用于校准策略。

## 最高宪章（校准红线）

1. **生产主路硬锁 k=1（No Best-of-N）**：`flow/arena.py::requested_k()` 默认恒返 1；多候选 Arena 只在显式 `AGENT_STACK_ARENA_ALLOW_EXPERIMENT=1` 实验开关下（executor 任务带非空洞 verify 命令、`AGENT_STACK_ARENA_K=2..5`）才可达；生产交付不靠多候选并行抽奖刷通过率。
2. **双低价异构家族互审 + ≤5% 高阶提权槽**：常规生产与跨家族盲审优先使用两个独立低价模型家族（避免 `family_degraded`）；高阶旗舰模型仅限 C4 拆解、F1 终审与同指纹连败 ≥2 诊断（`c4_decompose` / `f1_final` / `same_error_diag`），由 `gateways/model/policy_scoring/escalation.py::claim_escalation()` 硬帽 Topic 级调用 `<= 5%`。严禁把常规 planner/checker 全量绑定到高价推理模型。
3. **冻结考卷绝对隔离**：`eval/equal-budget-pilot.json`（20 题）是 100% 冻结终极盲测考卷，物理严禁接入任何自动 RSI 晋升环、超参搜索或策略筛选门；`flow/evolution.py::leakage_critic` 运行时阻断评测泄漏，`scripts/lint.py::check_benchmark_leakage` 是静态铁幕，`_benchmark_ids()` 跳过该冻结考卷不读。自动化策略演进只用本地历史轨迹池（World Pool）0-Token 反事实重放、物理隔离的内部开发校准集与线上观察窗（`L0 <= 2` / `L2 CoP` 购买力锁）。
4. **Harness² 双轨物理边界**：Manager（`INV` 内治轨，只读/离线 file 工具）只产 0-Token 静态规则候选（故障样本正例必拦 + 全仓 0 误报双盲验真后入 `config/learned-gates.json`）或签发 ResearchBounty；Explorer（`DOM` 外拓轨，70% 响应悬赏 / 30% 自由巡航）经断网沙箱实测（`flow/spike_verify.py`）后只写领域胶囊，`kernel_path_hits` 物理禁止修改 `src/agent_stack/` 内核源码。
5. **状态机唯一真源**：`contracts/unit.py`（见上方九态三轴定义），文档不得自造状态名。
6. **工程硬护栏**：100% Python 标准库；`scripts/arch-map.py --check` 单向分层（Rank 0 = `contracts/ports/core/runtime`）；所有文件 `< 1500` 行且 `config/god-file-exemptions.json == {}`；新建代码 0 普通注释、docstring 单行；零本机真实隐私路径。

## 核心机制

### 自适应 Unit 树
- **动态委派：** executor 工作中发现可隔离子问题，可输出显式 `DELEGATION_JSON` 章程；控制面校验交付物/验收/接口/独立性/预算/写集重叠，追加子波次，等待后父级恢复整合。支持单子委派与失败子替换；被策略拒绝的工作不能靠委派绕过。
- **探索改变计划：** 声明 unknowns 或显式 `PLAN_CHANGE:` 触发一次证据驱动的 confirm/revise 重规划（executor 运行前）。
- **类型化 spec 与 handoff：** 决策、假设、风险、未决问题、证据、交付物、验证结构化向上传递，聚合不再把语义压扁。
- **类型化端口：** JSON schema 子集、Python 符号/参数、文件产物、CLI/HTTP 声明校验通过才可发布 READY；端口指纹变化使版本递增并 supersede 旧形状，消费者可钉 `expected_port_sha256`。

### 带证据规划
- 确定性规划证据包：有界工作区索引、测试、兄弟状态/handoff 决策与失败记录——不读文件正文，不头截 JSON——并附耦合图：Python import 边 + 多语言 RepoMap（`core/repomap.py`：TS/JS/Go/Rust/C/C++ 导入边与符号骨架）。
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
- Checker 通过需要数值 confidence/evidence_coverage ≥ 0.5（standard/full），单家族降级审查时抬到 ≥ 0.75；`pass` 但仍有未解决 blocker/major，或降级审查缺少数值评分，会被降为返工复核（`quad_verdict_rules.py`）。

### 测量
- Append-only attempt 账本（跨进程锁、字段有界、spec 哈希）+ `recommend()` 按成功率与单位成功成本校准；样本不足不下结论。
- `scripts/quad-bench.py` 在同预算下比较 `single_lead` / `quad_direct` / `quad_adaptive` / `flat_fanout` / `Q1` 臂，hidden acceptance 对 adapter 不可见。Fake 模式验证 harness 形状；pilot 任务是校准占位。
- `scripts/eval_paper.py run-matrix --task <tasks.json> --arms Q1` 是当前 Quad 基准臂（`pilot` 包装冻结的 equal-budget 考卷；`run`/`run-matrix` 接受任意任务文件）：在临时 store 提交 Quad topic、驱动执行、事后跑 hidden acceptance，并把 `tokens`/`wall_s`/`tool_calls` 记入同预算账本。Fake 行标记 `mode=fake`、`capability_claim=false`，属 harness 证据。硬 token/wall 预算在派发前原子预留，超限 fail-closed，事后按实际结算。`eval/equal-budget-pilot.json` 20 题为 100% 冻结终极盲测考卷，只手动运行，绝不作为自动 RSI 输入。

### 可插拔执行壳
- 任意 CLI agent（argv 模板）、HTTP agent、文件 mailbox、内置 OpenAI 兼容 API agent 都可作为角色后端——换壳不改流程。每轮提示词、输出、用量与产物都会写入 `store/transcripts/`。内置 API agent 提供 ACI 工具引擎（`edit_file` 唯一命中精确编辑、分页 `read_file`、`outline_file`、`search_code`）与按深度分档的步数预算、连续失败纠偏，修改文件不再只能整文件覆写；超时脏工作区快照到 `refs/quad/checkpoints` 并在重试时确定性恢复（`flow/worktree_checkpoint.py`）。

## 安全边界

- 验证/假设命令与 agent 会话都在平台原生 OS 沙箱中运行：Linux bubblewrap、macOS Seatbelt（`sandbox-exec`）、Windows AppContainer + Job Object。三平台统一默认拒绝最小可见、系统/工具链只读白名单、只写工作区/显式可写路径、清空环境后按白名单注入、**默认无网络**（Seatbelt `deny network*`；AppContainer 默认无网络 capability SID；bwrap 用网络命名空间，不可用时显式 fail-closed/opt-in）。后端缺失或构造失败一律 fail-closed（`sandbox: auto` 在任一平台缺后端都如此，并留痕）；需要模型 API 的会话显式 opt-in 联网。
- Frozen 区 fail-closed；委派不能绕策略拒绝；预算/深度/环/验收 fail-closed。
- Gateway/dashboard 做 Host/Origin/Sec-Fetch/Content-Type 校验；转录捕获拒绝敏感路径、落盘前脱敏，副本 `0600`。
- 密钥只在 gitignored 的 `config/private/`（0700/0600）或环境变量中，仓库不含任何密钥。

## 快速开始

**要求：** Python ≥ 3.10，运行时仅标准库。安装器配置校验另需 PyYAML（`python3 -m pip install pyyaml`，跑 `install.sh` 或安装器测试时）。`install.sh` 用于把定制重新应用到已有 Hermes 部署；新用户按下面流程开始。

一条路走到底——demo → 生成配置 → 体检确认 → submit → run →
cockpit → result：

```bash
python3 scripts/demo.py                # 30 秒零密钥跑通真实控制面（推荐第一步）
python3 scripts/flow.py setup --init   # 按本机已装 agent 生成配置（不覆盖、不碰密钥）
# 完整等价版：python3 scripts/bootstrap.py --check   # 能力矩阵，零写入
python3 scripts/bootstrap.py           # 或直接 bootstrap（另合并 secrets.env 模板键）
python3 scripts/flow.py setup          # 体检确认：能不能开始、先敲哪一条
# 开发验证（改代码时跑）：
python3 tests/run-local.py
python3 scripts/lint.py
python3 scripts/docscheck.py
python3 scripts/privacy-scan.py
python3 scripts/arch-map.py --check
python3 tests/test-architecture.py
```

> Windows 用 `python` 代替 `python3`。平台能力在三平台均为原生实现：Linux bubblewrap / systemd `--user`，macOS Seatbelt / launchd LaunchAgent，Windows AppContainer+Job Object / Task Scheduler；v7 测试自包含（外部依赖跳过清单为空），当前本机全量实跑为 0 跳过。CI 在 Linux/macOS/Windows 跑同一套。
> `bin/agent-stack` 是同一组入口（`demo`/`setup`/`submit`/`brief`/`result`/`doctor`）的包装：Linux/macOS 用 `bin/agent-stack`（bash），Windows 用原生 `bin\agent-stack.cmd` 或 `bin\agent-stack.ps1`（由 `bin/agent-stack.py` 承载），委托同一批 Python CLI 并保留参数与退出码。

```bash
python3 scripts/flow.py submit "做一个整理桌面文件的工具，必须跨平台" --origin human --name my-task
python3 scripts/flow.py run --topic my-task   # 推进一轮（submit 只受理；--loop 常驻自动接手）
python3 scripts/flow.py brief my-task     # 看系统如何理解目标与验收标准
python3 scripts/flow.py cockpit           # 驾驶舱：在干什么/卡在哪/花多少/需要你什么
python3 scripts/flow.py result my-task    # 交付结果卡（--json 机器可读）
python3 scripts/flow.py accept my-task    # 验收交付（不满意 reject --reason "..."）
python3 scripts/agent-gateway.py --port 9300 --token <TOKEN>
python3 scripts/agent-dashboard.py --port 9200

# 原生桌面端（Electron）：独立窗口/菜单/托盘/通知，自动拉起本机控制面
cd desktop && npm install && npm start    # 详见 desktop/README.md
```

关闭后 `~/deliverables/<topic>/` 含 `RESULT.md`、`BRIEF.md`、`report.md`、`scorecard.json`、`manifest.json` 与 `files/`。

配置模型访问（仓库不带任何模型配置）：

```bash
mkdir -p config/private && chmod 700 config/private
cp config/stack.env.example config/private/secrets.env
chmod 600 config/private/secrets.env
# 编辑 GATEWAY_URL / GATEWAY_KEY / DASH_TOKEN ...
```

见 [config/README.md](config/README.md)。可选角色后端 `config/agents.example.json` → `config/agents.json`（默认 CLI；支持 HTTP agent、文件 mailbox、内置 OpenAI 兼容 API agent）。探索者/管理者状态、校准数据与基准结果使用 `life/` 运行目录。

**数据与代码分离。** 运行状态不放在仓库里：桌面端设置/日志/缓存位于系统应用数据目录（或 `MTE_USER_DATA_DIR`），项目/转录/交付物位于 `$AGENT_STACK_HOME`（未设置时为 `$HOME`）下的 `topics/`、`life/`、`deliverables/`、`agent-stack-mailbox/`、`epics/`。仓库只提交通用 `*.example.*` 模板；本机 `config/agents.json`、`config/hermes-profiles.json`、`config/private/` 与运行数据均被 Git 忽略，也不会进入桌面安装包。干净 clone 或 Release 包启动时使用空用户数据，不内置任何个人路径或历史。

### 平台支持

| 平台 | 能力 |
|---|---|
| **Linux** | 全能力：bubblewrap OS 沙箱（fail-closed、最小可见）、`agent_stack.ops.services` 管理的 systemd `--user` 服务、`install.sh`、worktree/提交闸门、带白名单/黑名单的 Linux `priv-exec` helper。 |
| **macOS** | 全能力，全部用原生机制：Seatbelt `sandbox-exec` 沙箱（默认 deny、只读白名单、只写工作区/显式路径、真实 `deny network*`、清环境、fail-closed；overlay 会话显式记录只读降级，可设 `AGENT_STACK_REQUIRE_OVERLAY_DISCARD=1` 硬失败）、launchd LaunchAgent 服务（自动生成 plist、`launchctl bootstrap/bootout/kickstart`、经 `services` 读真实状态/MainPID）、原生判活/进程令牌、POSIX `flock` 共享/独占锁、真实资源指标（`proc_pid_rusage`/host_statistics）、`bin/agent-stack`。`priv-exec` 特权 helper 在未单独安装管理员 helper 时显式不可用（fail-closed）。 |
| **Windows** | 全能力，全部用原生机制：纯 ctypes AppContainer + Job Object 沙箱（`CreateAppContainerProfile`、按 SID 精确 ACL 授权、默认无网络 capability、`KILL_ON_JOB_CLOSE`、fail-closed）、Task Scheduler 用户任务服务（`schtasks` + 生成 XML + `service_runner` PID/日志包装）、`LockFileEx`/`UnlockFileEx` 真共享/独占文件锁、`GetProcessTimes` 启动令牌与进程树终止、GlobalMemoryStatusEx/GetSystemTimes 指标（无原生等价物如实返回 `None`）、Windows 原生入口 `bin\agent-stack.cmd` / `.ps1` / `bin/agent-stack.py`。`priv-exec` 特权 helper 在 Windows 上显式不可用（fail-closed）。 |

服务抽象层 `agent_stack.ops.services` 在三平台统一提供 `install/uninstall/start/stop/restart/status/is_active/is_enabled/main_pid/list_installed/failed_units/diagnose`；`bin/agent-stack`、`doctor`、诊断与控制台都走它，不再直调 `systemctl`。测试在三平台原生运行，`EXTERNAL_DEPS` 已清空（不依赖仓库外 Hermes 运行时），当前本机全量实跑为 0 跳过。详细运行时契约见 [docs/RUNTIME-ADAPTER.md](docs/RUNTIME-ADAPTER.md) 与 [docs/ARCHITECTURE_ZH.md](docs/ARCHITECTURE_ZH.md)。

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
| `desktop/` | 原生 Electron 桌面端（独立窗口/菜单/托盘/通知；自动探测并驱动本机控制面） |
| `tests/` | 脚本式离线测试，闸门带负向用例 |

**引擎说明：** Quad 是唯一交付引擎——legacy unit 引擎与经典 pipeline 已物理删除（清单见 `scripts/arch-map.py::RETIRED_LEGACY_MODULES`）；intake 显式拒绝 legacy topic，`scripts/legacy-drain.py` 只观测遗留 legacy 记录。模型供给数据带 provenance 清单（`scripts/model-provenance.py`）。

## 当前状态（2027-01-01）

- 版本 **6.88.0**；核心运行期保持 **零第三方依赖**。
- 当前跟踪文件 **1144** 个、`tests/unit` 测试文件 **320** 个、顶层测试脚本 **66** 个、`scripts/lint.py` 覆盖 Python 文件 **525** 个。最新本地 macOS 实跑 **390 通过 / 0 失败 / 0 跳过**（`tests/run-local.py -j 8`，2027-01-01）；lint、lint-gate、docscheck、privacy-scan、arch-map、entrypoint-check、hygiene 与 test-architecture 全绿。详情见 [docs/TESTING-INVENTORY.md](docs/TESTING-INVENTORY.md)；[docs/STATUS_ZH.md](docs/STATUS_ZH.md) 保留分批次历史证据。
- v7 落地 ACI 工具引擎、工作区检查点、沙箱 profile、多语言仓库映射与学习闸门；旧 life 自动整合环的生产文件及已删除的旧 life 专属顶层测试已清理。
- 近期版本：v6.87 深化交互协议（QUESTION 建决策门、返工收敛与缺陷记忆）；v6.86 收紧 agent 间反馈/交接保真、堵住工具审批绕过与 A2A 外发安全漏洞、物理删除 6 个 legacy 退役模块；v6.85 引入 A2A 客户端/服务端、多触发源、decision gate、护栏裁决与 OTel metrics。完整历史见 [CHANGELOG.md](CHANGELOG.md)。

## 已知边界

- 同预算单 agent 对照实测尚未运行：机制设计有原理依据，收益待真实 adapter 的 bench pilot 测量。
- 规划调查走控制面摘录回读，不属于自由工具会话；委派/调度/预算评分是待校准启发式。
- 沙箱：verify 命令与 strict Quad agent 会话在 Linux 上同为默认拒绝最小可见（verify 在内核支持时无网络）；ApiAgent shell 模式与兼容 CLI overlay 会话隔离粒度较粗。
- 这是自托管源码发布。当前边界以 [docs/STATUS_ZH.md](docs/STATUS_ZH.md) 与 [docs/ROADMAP_ZH.md](docs/ROADMAP_ZH.md) 为准；[docs/AUDIT_FINDINGS_ZH.md](docs/AUDIT_FINDINGS_ZH.md) 与 [docs/HEALTH_AUDIT_2026-12-28.md](docs/HEALTH_AUDIT_2026-12-28.md) 是带日期的历史快照。

## 参与共建

欢迎贡献，尤其是**英文文档**（当前深度文档以中文为主）、真实模型基准试点、跨平台 CI 修复，以及按 `scripts/hygiene.py --summary` 的清单拆分巨型模块。

- [CONTRIBUTING.md](CONTRIBUTING.md) — 开发环境、门禁与冻结区规则
- [GOVERNANCE.md](GOVERNANCE.md) — 维护者角色与决策流程
- [docs/GOOD_FIRST_ISSUES.md](docs/GOOD_FIRST_ISSUES.md) — 基于真实扫描数据的可认领任务
- [docs/GETTING_STARTED_EN.md](docs/GETTING_STARTED_EN.md) — 英文 10 分钟上手指南
- [.github/CODEOWNERS](.github/CODEOWNERS) — 评审归属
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

[MIT](LICENSE) © mte contributors。