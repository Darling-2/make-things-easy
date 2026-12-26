# agent-stack 项目架构记忆

> 生成时间：2026-12-26 16:30 | 上次校验：2026-12-26 | 扫描工具：project_scan.py
> 项目根目录：`<repo-root>`
> 状态：已校验（关键约定均直接读码核对；未逐文件验证的条目标 `⚠️ 推断`）

---

## 0. 快速上手（TL;DR）

**启动 / 构建 / 验证命令**（macOS/Linux，Windows 把 `python3` 换成 `python`）

```bash
# 首启体检（5 秒，只报阻塞项）
./bin/agent-stack setup
./bin/agent-stack setup --init          # 物化最小配置，不写源码树

# 能力矩阵（零写入）
python3 scripts/bootstrap.py --check

# 改动后必须执行的静态闸门（CI 同款，按此顺序）
python3 scripts/lint.py                 # 语法/未定义名/吞异常/逐字重复函数
python3 scripts/arch-map.py --check     # 分层方向/入口/角色覆盖
python3 tests/test-architecture.py      # A1–A15：AST 分层锁/单测清单/文档链接
python3 scripts/docscheck.py            # 文档 ↔ CLI 一致 + 路径存在
python3 scripts/entrypoint-check.py     # 入口清单一致
python3 scripts/hygiene.py --summary    # 卫生周检（报告型）
python3 scripts/privacy-scan.py         # 发布前密钥/个人信息扫描
# 全量回归（脚本式测试，不是 pytest；CI 三平台跑它）
python3 tests/run-local.py
```

**核心入口文件**

| 文件 | 作用 |
| --- | --- |
| `bin/agent-stack` | 唯一人类 CLI（bash 门面，只问不判；判定住在 `src/agent_stack/ops/engine.py`） |
| `scripts/flow.py` | 任务提交/推进/结果卡：`submit` / `run` / `brief` / `result` |
| `src/agent_stack/flow/intake.py` | 人/外部/自主统一入口 → Topic + 任务书 + 根 Unit |
| `src/agent_stack/flow/quad_runner.py` | 唯一引擎主循环：C1/C2/E1/C3/C4/F1、子节点、父级整合 |
| `src/agent_stack/wiring.py` | 组合根：`build()/install()` 决定端口用哪个实现（领域层禁止 import） |

**修改代码前必读**

- 新增功能 / 新模块 → 先读 [第 3 章](#3-架构分层与模块地图)、[第 7 章](#7-复用模式清单新增功能必读)、`docs/ARCHITECTURE-MAP.md` §5「新代码放哪里」
- 改状态机 / 闸门 / 工作区 → 先读 [第 4 章](#4-关键数据流与调用链路)、[第 5 章](#5-设计模式与实现约定)，注意 `config/frozen.json`
- 改格式 / 命名 → 先读 [第 6 章](#6-代码风格规范强制)
- 加依赖 / 改 CI → 先读 [第 8 章](#8-依赖与工程化约定)

**三条红线**

1. **运行期零第三方依赖**：`pyproject.toml` `dependencies = []`；新增能力优先标准库，可选依赖只能放 `optional-dependencies` 且必须可降级。
2. **依赖只能向下**：`contracts → ports → runtime → gateways → agents → flow → apps`，`store`/`ops` 横切只被上层调用；由 `scripts/arch-map.py --check` 与 `tests/test-architecture.py` AST 锁死，禁止 `flow/` 直接读环境/网络、禁止 `ports/` 向上 import。
3. **冻结区不可被代理改写**：`config/frozen.json` 列出的路径（`contracts/**`、`ports/**`、`runtime/**`、`store/**`、`flow/quad_*.py`、`flow/workspace.py`、`agents/session.py`、`gateways/model/**`、`scripts/life.py` 等）被 `flow/workspace.py::frozen_hit` 拦截；改这些文件必须人工改，不走 agent 提交。

---

## 1. 项目定位与显著特点

**一句话定位**：面向 Linux/树莓派（macOS/Windows 可跑控制面）的递归单元式多智能体交付系统——一条模糊目标进入后成为 Topic，由根 Unit 先探索再决定拆分，子 Unit 递归执行，所有 Unit 共用项目级隔离工作区，逐层过闸并向上汇总，根节点 F1 终审后交付到 `~/deliverables/<topic>/`。

**项目类型**：Python 应用/系统工具（`pyproject.toml` name=agent-stack，version=6.85.0），CLI + 常驻服务 + 静态控制台，无 Web 构建链。

**显著特点**

| 特点 | 对后续开发的含义 |
| --- | --- |
| 零运行期依赖（`pyproject.toml:dependencies=[]`） | 不要为小功能引第三方包；JSON/YAML/HTTP/SQLite 都用标准库；`pyyaml` 只在测试/安装脚本可选 |
| 分层由 AST 强制（`scripts/arch-map.py`、`tests/test-architecture.py`） | 新文件必须归层；`ports/` 是唯一 IO 收口；`flow/` 禁止直连环境/网络 |
| 单文件巨型模块：`apps/swarm_doctor.py`(7023)、`flow/quad_runner.py`(5598)、`dashboard/console.js`(7263)、`runtime/ast_executor.py`(1866) | 改动前先读对应章节并做定向回归；新逻辑优先落到新模块再由巨型文件薄调用 |
| 测试是脚本式（`tests/unit/test_*.py` 257 个 + `tests/test-*.py` 75 个），不是 pytest（`pyproject.toml` 显式 `--ignore=tests`） | 新测试文件需登记到 `docs/ARCHITECTURE_ZH.md` §14.1（A14 会核对）；不要用 `pytest` 收集 |
| 文档极多（docs/ 33 篇 md + ADR 5 篇 + 1 份 HTML 深读） | 改行为必须同步 `AGENTS.md` / `ARCHITECTURE_ZH.md` / `STATUS_ZH.md` / 对应专题；`docscheck` 会查文档里的 CLI 与路径 |
| 平台差异显式化：Linux 用 bwrap/systemd，其他平台显式降级并记日志（`core/sandbox_policy.py`） | 不要写"假设 Linux"的隐藏分支；平台分支必须写日志/转录并在 `tests/run-local.py` 可跳过 |
| 生产/判断分离、程序落权（`AGENTS.md` 三不变量） | 不要让生产者给自己派审查；模型自报完成不算证据；状态转移/合并/交付由控制面执行 |
| 冻结区清单 + 卫生/隐私/架构/文档多闸 | 改冻结区先确认是人工改动；提交前跑 §0 闸门序列 |

---

## 2. 技术栈清单

| 技术 | 版本 | 承担角色 | 证据文件 |
| --- | --- | --- | --- |
| Python | `>=3.10`（CI 3.10/3.11/3.12） | 全部控制面、执行面、脚本 | `pyproject.toml:requires-python`、`.github/workflows/ci.yml` |
| 标准库 only（runtime） | — | JSON/文件锁/SQLite FTS/HTTP/subprocess/ast/symtable | `pyproject.toml:dependencies=[]` |
| setuptools | `>=68` | 打包与 data-files（config/roles/dashboard） | `pyproject.toml:[build-system]` |
| PyYAML（可选 dev） | — | 安装/配置校验、测试夹具 | `pyproject.toml:optional-dependencies.dev` |
| OpenTelemetry SDK（可选） | — | 真 OTel 管线，缺失降级 JSONL | `pyproject.toml:optional-dependencies.otel`、`apps/otel_pipeline.py` |
| tiktoken（可选） | — | 真 tokenizer 计数，显式 `AGENT_STACK_TOKENIZER=tiktoken` 才启用 | `pyproject.toml:optional-dependencies.tokenizer`、`core/token_count.py` |
| Bash | — | 人类 CLI 门面、install.sh、hooks | `bin/agent-stack`、`install.sh` |
| 原生 JS / HTML / CSS（无框架、无构建） | — | 控制台/驾驶舱/观测台静态页 | `dashboard/console.js`、`dashboard/cockpit.html`、`dashboard/obs.html`、`dashboard/flow.html` |
| SQLite（标准库） | — | 工件/会话索引与 FTS5 检索 | `flow/quad_artifacts.py`、`store/session_items.py` |
| bwrap（Linux 外部命令） | — | verify/假设命令沙箱（只读根、仅工作区可写、默认无网） | `runtime/sandbox.py`、`core/sandbox_policy.py` |
| systemd user units | — | 常驻服务：flow/bridge/dashboard/supervisor/autonomy 等 | `systemd/*.service`、`systemd/*.timer` |

**选型倾向**：新增能力优先复用标准库 + 既有 `ports/`；确需第三方（如真 tokenizer/OTel）时只能作为**可选 extra**，运行时缺失必须降级且不击穿主流程。不引入前端框架/构建链；控制台继续用原生 JS + 单文件 HTML。

---

## 3. 架构分层与模块地图

**分层与依赖方向**

```
contracts（零依赖数据形状）
   ↓
ports（唯一 IO 副作用：exec/state/clock/event/filelock/session/obslog）
   ↓
runtime（sandbox/capacity/paths/ast_executor/liveness）
   ↓
gateways（model 选模额度计量 · message 队列 · external 提交投影 · mcp）
   ↓
agents（角色适配 + shell 执行壳 + drivers 后端）
   ↓
flow（编排：quad_runner / 闸门 / 升级 / 交付 / 自主）
   ↓
apps（控制台数据层、bootstrap、config_cli、diagnostics、swarm_doctor）
横切：store（持久化，只被上层调用） · ops（判定/审计/治理，不反向依赖 flow 业务）
```

**边界规则（禁止的调用方向）**

- 禁止 `flow/` 直接读环境变量做 IO 或直接发网络请求（走 `ports/` 与 `gateways/`）。
- 禁止 `ports/`、`contracts/` 向上 import `runtime/` 或 `flow/`（`ports/state.py` 末尾注释明确说明为分层在本地复制路径契约）。
- 禁止 `src/` import `scripts/`（`scripts/*` 是薄壳，核心已晋升到 `src/agent_stack/ops/`，如 `ops/docscheck.py`）。
- 禁止领域模块 import `wiring.py`（组合根只在进程入口调用）。
- 禁止 `flow/` 根继续堆无域名工具文件；`quad_*` 专属引擎，`unit_*` 容器执行，`*_gate` 闸门，`*_dispatch` 出站投递（`docs/ARCHITECTURE-MAP.md` §6）。

**模块清单**（完整文件级接口见 `MODULE_INDEX.md`）

| 模块 | 职责 | 关键文件 | 对外接口 | 依赖方向 |
| --- | --- | --- | --- | --- |
| `contracts` | 数据形状与纯函数契约（Topic/QuadUnit/Verdict/brief/port…） | `contracts/unit.py`(192)、`contracts/brief.py`、`contracts/unit_spec.py`、`contracts/port.py`、`contracts/ag_contract.py` | dataclass + 枚举 + 纯校验函数 | 依赖无；被全层依赖 |
| `ports` | 唯一 IO 边界与默认端口实现 | `ports/state.py`(256)、`ports/exec.py`(400)、`ports/obslog.py`(659)、`ports/session.py`(260)、`ports/filelock.py` | `StatePort/ExecPort/EventPort/ClockPort` Protocol + `set_default()` | 依赖无（本地路径契约）；被 runtime/flow/store 依赖 |
| `runtime` | 沙箱、并发准入、路径、AST 执行、判活、关停 | `runtime/sandbox.py`(1347)、`runtime/capacity.py`(1231)、`runtime/paths.py`、`runtime/ast_executor.py`(1866)、`runtime/admission.py` | `system_slots()/session_budget()/acquire_session_slot()`、`stack_root()/home()` | 依赖 ports；被 flow/gateways/apps 依赖 |
| `gateways` | 模型供给、消息队列、外部接入、MCP | `gateways/model/{policy,rateplan,supply,usage}.py`、`gateways/external/{intake,api,triggers,a2a_client}.py`、`gateways/mcp.py` | 选模/额度/计量、外部提交/投影、工具调用 | 依赖 contracts/ports/runtime；被 agents/flow 依赖 |
| `agents` | 角色适配（不知道流程）+ 统一执行壳 + 驱动 | `agents/session.py`(1104)、`agents/shell.py`(300)、`agents/drivers/*`、`agents/registry.py` | `session.run()`、`shell.resolve()`、`Driver.run(RunRequest)->RunResult` | 依赖 gateways/runtime/ports；被 flow 依赖 |
| `flow` | 编排：Quad 引擎、拆分/委派、闸门、升级/干预、工作区、交付、自主 | `flow/quad_runner.py`(5598)、`flow/workspace.py`(1329)、`flow/quad_*`、`flow/context_budget.py`、`flow/deliverables.py`、`flow/delivery_standard.py`、`flow/autonomy.py` | 单步循环、决策闸、提交/合并、交付收口、评分卡 | 依赖 agents/store/ops/contracts；被 apps/scripts 调用 |
| `store` | 持久化（原子写、CAS、幂等回执、转录） | `store/quad.py`(1575)、`store/topic.py`(928)、`store/delivery_outbox.py`(731)、`store/transcripts.py`、`store/jsonio.py` | `QuadStore`、`TopicStore`、`outbox.enqueue/claim/ack`、`transcripts` | 依赖 contracts/ports（jsonio）；被 flow/apps 依赖 |
| `ops` | 确定性判定/审计/治理/卫生 | `ops/checker.py`(1151)、`ops/engine.py`(837)、`ops/hygiene.py`(294)、`ops/docscheck.py`、`ops/privacy.py`、`ops/verdicts.py` | 检查者调用、driver 租约、卫生/文档/隐私扫描 | 依赖 contracts/ports/runtime；被 flow/scripts 依赖 |
| `apps` | 控制台只读数据层、引导、配置 CLI、诊断 | `apps/console.py`(3283)、`apps/swarm_doctor.py`(7023)、`apps/swarm_views.py`(4109)、`apps/bootstrap.py`(1013)、`apps/config_cli.py`(847)、`apps/onboarding.py` | 只读 JSON 数据、CLI 子命令实现、体检 | 依赖 flow/store/ops；被 `bin/agent-stack`/`scripts/*` 调用 |
| `scripts` | 运维/CLI 薄壳（110 个 py） | `scripts/flow.py`、`scripts/agent-gateway.py`、`scripts/agent-bridge.py`、`scripts/life.py`、`scripts/supervisor.py`、`scripts/eval_paper.py` | 可执行脚本；多数只做 `sys.path` 引导后调 `src` | 依赖 `src`；禁止被 `src` 反向 import |
| `dashboard` | 静态控制台/驾驶舱/观测台 | `dashboard/console.{html,css,js}`、`cockpit.html`、`obs.html`、`flow.html` | 轮询只读 JSON API | 只依赖控制台 HTTP 接口 |
| 资源 | 角色提示/技能/hooks/服务模板/配置样例 | `roles/*.md`、`skills/`、`hooks/`、`systemd/`、`config/` | 运行时读取 | 数据资源，不参与 import 图 |

**目录结构（2 层）**

```
make-things-easy/
├── bin/            agent-stack 唯一人类 CLI
├── config/         limits/frozen/models/runtime/scheduler/... 与 schemas/
├── dashboard/      console / cockpit / obs / flow 静态页 + vendor/light-ui
├── docs/           ARCHITECTURE_ZH / STATUS_ZH / ADR / 专题 / research
├── eval/           equal-budget-pilot.json / quad-bench-pilot.json
├── hooks/          reuse-gate / skill-gate / topic-nudge
├── plugins/        agent_stack 插件（9 个 stack_* 工具）
├── roles/          explorer/planner/executor/assembler/checker/manager/scribe/handoff
├── scripts/        110 个运维/CLI/评测脚本
├── skills/         内置技能（agent-stack/daily-refresh/failed-units/...）
├── src/agent_stack/  contracts ports runtime gateways agents flow store ops apps core llm
├── systemd/        user service/timer/path 模板
├── tests/          run-local.py + unit/(257) + 顶层(75) + invariants
└── tools/          normalize-eol.py
```

---

## 4. 关键数据流与调用链路

### 链路 1：提交一条目标 → Topic + 任务书 + 根 Unit

```
用户/外部/自主 → scripts/flow.py submit → flow/intake.py → store/topic.py 落 Topic
  → flow/task_brief.py 确定性生成 brief.json/BRIEF.md
  → store/quad.py 创建根 Unit（engine_version=quad_step_v1, unit_kind=container）
  → 工作区 <topics>/<topic>/workspace
```

- 关键位置：`flow/intake.py`、`flow/task_brief.py`、`store/topic.py`、`store/quad.py`
- 可扩展挂载点：新来源接入走 `gateways/external/intake.py`（幂等 `request_id`/`reply_to`）或 `flow/autonomy.py`；不要绕过 `intake` 直接建 Topic。

### 链路 2：Quad 单步循环（探索 → 拆分 → 执行 → 汇总 → 终审）

```
flow/quad_runner.py 调度 ready Unit
  → MICRO_PLANNING（C1 计划闸）→ EXPLORING（C2）→ AGGREGATING（C3）
  → MACRO_PLANNING（C4：继续拆 / 转执行 / 收尾）
       ├─ 拆分：store/quad.py::create_children（依赖环/祖先/退役 fail-closed）
       │        → 子 Unit 递归；父级 WAITING_CHILDREN
       └─ 执行：flow/unit_tasks.py task DAG → agents/session.py → agents/shell.py
                → drivers(cli/http/mailbox/api) → 沙箱执行
                → 客观 verify（runtime/sandbox.py）→ E1 检查（ops/checker.py）
                → flow/workspace.py 隔离分支验绿合并
  → 父级整合 → 根节点 F1（flow/final_review.py + flow/delivery_standard.py 评分卡）
```

- 关键位置：`flow/quad_runner.py::_check`（1201 行起）、`_dispatch_checker`（1105）、`store/quad.py::transition`（287）、`contracts/unit.py::ALLOWED_TRANSITIONS`（39）。
- 可扩展挂载点：新闸门加在 `_check` 的 gate 分派 + `contracts/unit.py` 状态表 + 负向测试；新执行后端加 `agents/drivers/<name>.py` 并在 `agents/drivers/__init__.py` 注册。
- 审查独立性：`_dispatch_checker` 记录 `families`，单一家族且要求独立时标 `family_degraded` 并抬高置信/证据阈值（`flow/quad_runner.py:1223-1252`）。

### 链路 3：交付收口与外部回执

```
根 Unit 终态 → flow/deliverables.py::collect（276）
  → 收各 Unit phase3_aggregated/manifest.json → files/units/<unit_id>/...
  → 写 RESULT.md / BRIEF.md / delivery_scorecard.json / manifest.json
  → ~/deliverables/<topic>/
  → flow/delivery_dispatch.py → store/delivery_outbox.py::enqueue（幂等键）
  → claim（租约 fencing）→ 投递 → ack；失败退避重试
```

- 关键位置：`flow/deliverables.py:276`、`flow/delivery_standard.py::evaluate`(383)/`result_card`(486)、`store/delivery_outbox.py:263/496`。
- 可扩展挂载点：新投递渠道在 `flow/delivery_dispatch.py` 接入 outbox 行，不绕过 `enqueue` 幂等键与租约。

### 链路 4：模型供给与并发准入（横切）

```
Unit 要会话 → runtime/capacity.py::system_slots(requested)（三层统一准入）
  → session_budget()/acquire_session_slot()（租约 + 优先级等待队列）
  → gateways/model/policy.py 选模（家族/额度/冷却）→ rateplan.py 扣额度 → usage.py 记账
  → agents/session.py 经 shell 执行 → 转录 store/transcripts.py（脱敏/0600/sha256）
```

- 关键位置：`runtime/capacity.py:492/918/1131`、`runtime/admission.py`（VmHWM EMA 实测）、`store/transcripts.py::redact`(88)。

---

## 5. 设计模式与实现约定

### 端口 + 组合根（Ports & Adapter / Composition Root）

- **实现位置**：`ports/state.py:79`（`JsonState`）、`ports/exec.py`、`ports/event.py`、`ports/clock.py`；`wiring.py:61`（`build`）、`:80`（`install`）。
- **结构说明**：领域只依赖 Protocol；`Deps` 数据类把 exec/state/event/clock/home 一起装配；测试注入 `profile="test"` 或显式端口。
- **解决的问题**：把"生产用真实实现、测试用 Fake"的决定收口到一处，避免每个脚本各自 `set_default` 导致改一处漏一处。
- **沿用要求**：新增 IO 能力必须先定义 Protocol 放 `ports/`，再在 `wiring.build()` 提供默认实现；领域模块不得 import `wiring`。

### 状态机 + 乐观并发（CAS）+ 批量补偿

- **实现位置**：`contracts/unit.py:39`（`ALLOWED_TRANSITIONS`）、`store/quad.py:287`（`transition`）、`store/quad.py:632`（`_cas_many`）。
- **结构说明**：每个 Unit 有 `rev`；转移必须 rev 匹配且目标在允许集合；`_cas_many` 先在锁内全体校验、预构造字节、再逐个原子写，任一失败逆序补偿回滚，回滚失败抛 `RuntimeError` 明示可能不一致。
- **解决的问题**：多进程/多步推进同一 Unit 闭包时不出现半提交（部分 rev 前进）。
- **沿用要求**：任何跨 Unit 的状态更新走 `cas_many`/`replan_many`，不要直接 `load()+save()`。

### 闸门流水线（Gate Pipeline）

- **实现位置**：`flow/quad_runner.py::_check`（1201）、`flow/plan_check.py`（五道确定性计划闸）、`flow/final_review.py`、`flow/delivery_standard.py`。
- **结构说明**：C1/C2/E1/C3/C4/F1 各有确定性前置检查（结构/覆盖/证据）→ 可选模型评审 → 结论落账；`direct` 模式跳过 C2/E1/C3 模型审查但保留客观 `verify_commands`，rubric-only 自动升 `standard`。
- **解决的问题**：把"模型说完成"变成"确定性闸门 + 独立检查者 + 证据"。
- **沿用要求**：新闸门必须同时提供确定性检查和负向测试；不能只写 prompt 约束。

### 执行壳（Shell / Strategy）

- **实现位置**：`agents/shell.py:146`（`resolve`）、`agents/shell.py:34`（`load_agents_config`）、`agents/drivers/`。
- **结构说明**：壳只回答"这一轮谁执行"：`cli`（默认，argv 模板）/`http`/`mailbox`/`api`；`schema_version` 高于当前直接 fail-closed 拒绝猜字段；未声明且无 fallback 时点名报错，不静默换人。
- **解决的问题**：换 agent/API 不改流程与角色层；壳的选择写进日志与转录 `meta.shell/backend`。
- **沿用要求**：新后端实现 `Driver.run(RunRequest)->RunResult`；不要在 `flow/` 里写 `if backend == ...`。

### 幂等回执箱（Outbox + Lease Fencing）

- **实现位置**：`store/delivery_outbox.py:263`（`enqueue`）、`:496`（`claim`）、`:541`（`_lease_ok`）。
- **结构说明**：`delivery_id(topic, idempotency_key|request_id, outcome)` 做幂等键；`claim` 发租约 token（`hmac.compare_digest` 校验 + `until_ts`）；失败 `release_claim` 退回。
- **解决的问题**：重复提交/并发投递不重复交付；多 worker 抢同一行不双发。
- **沿用要求**：新增外部投递一律入 outbox，不直接发送；幂等键不可省。

### 原子落盘原语（Atomic Write）

- **实现位置**：`ports/state.py:108`（`write`）、`:146`（`write_lines`）、`:179`（`update_lines` 锁内读改写）、`:36`（`fsync_dir`）；`store/jsonio.py::atomic_text`。
- **结构说明**：先序列化再 `mkstemp` → `fsync` → `os.replace` → `fsync_dir`；失败清理 tmp；`update_lines` 用伴生 `.lock` + flock 包住读改写。
- **解决的问题**：掉电/并发不留半截 JSON/JSONL；坏数据不产生孤儿 tmp。
- **沿用要求**：写状态文件只用 `store/jsonio.py` 或 `ports/state.py`；禁止 `Path.write_text` 直接写状态。

### 证据包与预算信封（Deterministic Evidence / Budget Envelope）

- **实现位置**：`flow/planner_evidence.py:266`（`evidence_pack`）、`flow/planner_investigation.py`、`flow/budget_envelope.py`、`flow/context_budget.py`（Tier1 2048 字符、窗口 15% 动态预算）。
- **结构说明**：规划者只看确定性索引/测试/兄弟决策/失败史（不给文件正文，不截断 JSON）；子 Unit `budget_share` 合计 ≤0.85，父级保留 ≥15%；上下文按模型窗口动态比例装配，Tier1 常驻摘要、Tier2 相关文件、Tier3 只读可寻址。
- **解决的问题**：规划不靠猜、预算不靠事后熔断、上下文不爆窗。
- **沿用要求**：新规划提示只接 `evidence_pack`/`evidence_text`，不直接把文件全文塞进 prompt。

### 冻结区守卫（Frozen Zone）

- **实现位置**：`config/frozen.json`、`flow/workspace.py::frozen_hit`、`:1242`（`merge_isolated_branch` 合并前检查）。
- **结构说明**：冻结路径清单 fail-closed；隔离分支含冻结区改动直接拒绝合并。
- **解决的问题**：防止代理在自动提交里改合约/端口/检查者/存储等安全关键路径。
- **沿用要求**：新增安全关键文件必须登记进 `config/frozen.json`，并补测试。

---

## 6. 代码风格规范（强制）

> 每条可直接用于代码审查；证据为实际文件。历史偏离见 6.5。

### 6.1 格式

| 项目 | 约定 | 证据 |
| --- | --- | --- |
| 缩进 | Python 4 空格，禁用 Tab；md/yml/yaml/html/css/js/json 2 空格 | `.editorconfig` |
| 引号 | Python 双引号优先（docstring 三双引号）；单引号仅用于含双引号字面量 | `src/agent_stack/ports/state.py`、`wiring.py` |
| 分号 | Python 不用分号；JS 沿用现有 console.js 风格（不强制统一） | `dashboard/console.js` |
| 换行符 | LF；`insert_final_newline=true`；无行尾空格 | `.editorconfig`、`.gitattributes` |
| 行宽 | 软上限约 100–120；`scripts/lint.py` 不强制，但超长行应拆分 | `scripts/lint.py`（实测无行宽规则） |
| 文件命名 | `src/` 与 `scripts/` 用 snake_case / kebab-case 历史约定（`scripts/` 多为 kebab-case，`src/` 为 snake_case）；测试 `tests/unit/test_*.py` 与 `tests/test-*.py` 两种并存 | `src/agent_stack/flow/`、`scripts/`、`tests/unit/` |

### 6.2 命名

| 实体 | 约定 | 证据 |
| --- | --- | --- |
| 变量 / 函数 | snake_case | `ports/state.py`、`flow/quad_runner.py` |
| 类 / 枚举 | PascalCase；枚举成员 UPPER_SNAKE | `contracts/unit.py:8`（`QuadPhase`）、`:20`（`ScheduleState`） |
| 常量 | UPPER_SNAKE，模块级 | `flow/quad_delegation.py:24-31`（`MAX_DYNAMIC_CHILDREN` 等） |
| 私有成员 | `_` 前缀（模块函数 `_xxx`、实例属性 `self._xxx`） | `store/quad.py`、`runtime/capacity.py` |
| 布尔值 | `is_/has_/want_/allow_/require_` 前缀或 `_ok` 后缀 | `flow/quad_delegation.py:276`（`allow_single`）、`flow/quad_runner.py:1224`（`want_independent`） |
| 事件名 | 点分小写：`unit.checker.family_degraded` | `flow/quad_runner.py:1252` |
| 文件域前缀 | `quad_*` 引擎、`unit_*` 容器、`*_gate` 闸、`*_dispatch` 投递、`*_escalation` 升级 | `docs/ARCHITECTURE-MAP.md` §6 |

### 6.3 注释

- **语言**：中文为主，docstring 解释"为什么存在"（多数模块首段就是问题背景 + 取舍），标识符/字段名英文。
- **函数注释**：公开函数必须有 docstring 说明契约/失败语义；私有辅助可单行注释。
- **强制场景**：`except ...: pass/continue/return` 必须带 `# noqa: swallow（原因）`，否则 `scripts/lint.py` 判失败；涉及并发/原子写/安全边界的分支必须写明"为什么这样才对"。
- 证据：`ports/state.py:36-52`、`flow/workspace.py:1242-1250`、`scripts/lint.py:1-20`。

### 6.4 结构

- **模块顺序**：模块 docstring → `from __future__ import annotations` → 标准库 import → 本包 import（绝对导入 `from agent_stack...`）→ 常量 → 类/函数；`__all__` 放末尾（见 `flow/workspace.py` 末尾）。
- **import 规则**：`src/` 内用绝对包导入；`scripts/*.py` 开头必须做 `sys.path` 引导指向 `src`（且先移除再 `insert(0)`，见 `scripts/docscheck.py:20-27`）；禁止 `src` import `scripts`。
- **错误处理**：可预期 IO 失败返回 `False`/默认值并让调用方记账；不可恢复失败抛异常并带上下文（如 `RuntimeError("Unit CAS 冲突：...")`）；`except` 只捕获具体类型，吞异常必须注释原因。
- **异步/并发**：基本是同步代码 + `subprocess` + `flock`/租约/文件锁；线程仅用于续租等后台循环（`runtime/capacity.py::_renewer_loop`）；禁止无锁读改写共享 JSON。
- **路径**：一律走 `runtime/paths.py`（`stack_root()/home()/topics_dir()/config_dir()`），不要手写 `parents[N]` 或 `Path.home()`；`scripts/*` 也尽量经 `runtime.paths`。
- **测试**：脚本式，文件末尾 `sys.exit(1)`；用 `tests/_fixtures.py` 隔离 home/topics；新文件登记 `docs/ARCHITECTURE_ZH.md` §14.1。

### 6.5 风格例外

| 位置 | 偏离项 | 原因 | 处理 |
| --- | --- | --- | --- |
| `scripts/*.py`（110 个） | kebab-case 文件名 vs `src/` snake_case | 历史 CLI 脚本约定 | 保持，不批量改名（会破坏文档/入口清单） |
| `apps/swarm_doctor.py`(7023)、`flow/quad_runner.py`(5598)、`apps/swarm_views.py`(4109)、`dashboard/console.js`(7263) | 巨型单文件 | 历史增量合并（Swarm/控制台） | 新逻辑外置到新模块，巨型文件只做薄调用；拆分待 Linux 全量回归可跑 |
| `ports/state.py` 末尾 | 本地复制 `runtime.paths` 路径推导 | 分层禁止 ports 向上 import runtime | 保持，改契约时两处同改（文件内注释已标明） |
| `scripts/` 与 `src/` 双份薄壳（如 `scripts/docscheck.py`） | 兼容转发层 | 旧导入方/测试依赖旧名 | 保持，核心逻辑只在 `src/agent_stack/ops/` |
| 测试文件命名 `test-*.py` 与 `test_*.py` 并存 | 历史两批测试 | 不统一 | 新测试跟随所在目录既有风格（`tests/unit/` 用下划线） |

---

## 7. 复用模式清单（新增功能必读）

### 7.0 复用决策树

```
需要新增能力？
  ├─ 需要读写文件/跑命令/读时钟/发事件？
  │    └─ 走 ports/（StatePort / ExecPort / ClockPort / EventPort），不要自写 IO
  ├─ 需要写状态文件（JSON/JSONL）？
  │    ├─ 普通原子写 → store/jsonio.py::atomic_json/atomic_text
  │    ├─ 读改写事务（清单类）→ ports/state.py::JsonState.update_lines
  │    └─ 多 Unit 闭包更新 → store/quad.py::cas_many / replan_many
  ├─ 需要调模型/选模型/算额度？
  │    └─ 复用 gateways/model/policy.py + rateplan.py + usage.py，不直接发 HTTP
  ├─ 需要新执行后端/新角色？
  │    ├─ 后端 → agents/drivers/<name>.py + drivers/__init__.py 注册 + config 样例
  │    └─ 角色 → agents/<role>.py + roles/<role>.md + flow/roles.py::_RUNNABLE
  ├─ 需要新阶段/闸门？
  │    ├─ 先定 contracts 字段 → 改 contracts/unit.py 转移表 → flow/quad_runner.py::_check
  │    └─ 补负向测试 + 登记 ARCHITECTURE_ZH §14.1
  ├─ 需要新入口/CLI？
  │    └─ scripts/<name>.py 薄壳（sys.path 引导）+ bin/agent-stack 子命令 + entrypoint-check
  ├─ 需要新控制台页/数据？
  │    └─ apps/console.py 只读数据层 + dashboard/*.html 原生 JS 轮询
  └─ 都不属于 → 先查 docs/ARCHITECTURE-MAP.md §5「新代码放哪里」
```

### 7.1 禁止重复实现清单

以下能力已存在，**禁止重复实现**：

| 能力 | 载体文件 | 说明 |
| --- | --- | --- |
| 原子写 JSON/文本 | `store/jsonio.py::atomic_json/atomic_text`；`ports/state.py::JsonState.write/write_lines` | 含 tmp+fsync+replace+fsync_dir |
| 锁内读改写清单 | `ports/state.py::JsonState.update_lines` | 伴生 `.lock` + flock |
| 批量 Unit CAS | `store/quad.py::cas_many/replan_many` | 预构造 + 逆序补偿回滚 |
| 路径推导 | `runtime/paths.py`（`stack_root` · `home` · `topics_dir` · `config_dir`） | 认 `AGENT_STACK_ROOT/HOME`，禁止 `Path.home()` 散落 |
| 并发准入 | `runtime/capacity.py::system_slots/session_budget/acquire_session_slot` | 三层统一问这一个函数 |
| 沙箱策略 | `core/sandbox_policy.py` + `runtime/sandbox.py` | auto/required/off，Linux fail-closed，其他平台显式降级 |
| 执行壳/驱动 | `agents/shell.py::resolve` + `agents/drivers/` | 新后端实现 `Driver.run` |
| 模型选型/额度/计量 | `gateways/model/{policy,rateplan,usage,supply}.py` | 不绕过账本 |
| 交付评分卡 | `flow/delivery_standard.py::evaluate/result_card` | 确定性，不靠模型自述 |
| 回执幂等 | `store/delivery_outbox.py::enqueue/claim/ack` | 幂等键 + 租约 |
| 转录脱敏/落盘 | `store/transcripts.py` | `redact` + 0600 + sha256 |
| 文档/卫生/隐私/架构检查 | `ops/docscheck.py`、`ops/hygiene.py`、`ops/privacy.py`、`scripts/arch-map.py` | 新增检查加进对应核心，不另起脚本 |
| 证据包/预算信封 | `flow/planner_evidence.py`、`flow/budget_envelope.py` | 规划不塞全文 |
| 上下文预算装配 | `flow/context_budget.py` | 动态窗口比例 + 三层递进 |

### 7.2 复用模式明细

#### 复用模式：端口默认位（Port Default Slot）

- **类型**：工具层
- **载体文件**：`ports/state.py:228-256`（`_default_port/set_default/read/write/append`）；`ports/exec.py`、`ports/clock.py`、`ports/event.py` 同构
- **复用范围**：被 `flow/`、`store/`、`runtime/` 多处调用；`wiring.install()` 统一装配
- **复用方式**：`from agent_stack.ports import state as PSTATE; PSTATE.write(name, data)`
- **新增功能时的动作**：应复用——需要新 IO 时先看 ports 是否已有；没有则加 Protocol + 默认实现 + `wiring.build()` 接线
- **破坏风险**：改默认端口行为会影响全部持久化；改 Protocol 需同步所有实现与 Fake

#### 复用模式：组合根接线（Wiring）

- **类型**：工具层
- **载体文件**：`src/agent_stack/wiring.py:61/80`
- **复用范围**：进程入口（conductor/supervisor/CLI）与测试注入
- **复用方式**：`from agent_stack import wiring; wiring.install()`；测试 `wiring.install(profile="test", home=tmp)`
- **新增功能时的动作**：应扩展 `Deps`/`build()`——加新端口只改这里，不改调用方
- **破坏风险**：领域模块若 import `wiring` 会违反分层并被 arch-map 拒绝

#### 复用模式：确定性规划证据包

- **类型**：数据/生成
- **载体文件**：`flow/planner_evidence.py:266`（`evidence_pack`）、`:288`（`evidence_text`）
- **复用范围**：`flow/quad_runner.py::_planner_evidence_text` 等规划调用点
- **复用方式**：`text = evidence_text(evidence_pack(workspace, siblings, failures))`
- **新增功能时的动作**：应复用——需要给规划者更多上下文时扩证据包字段，不直接塞文件正文
- **破坏风险**：改字段会改变所有规划 prompt 与相关单测

#### 复用模式：闸门分派 + 独立检查者

- **类型**：组合式
- **载体文件**：`flow/quad_runner.py::_check`(1201)、`_dispatch_checker`(1105)；`ops/checker.py`
- **复用范围**：C1/C2/E1/C3/C4/F1 全部评审入口
- **复用方式**：在 `_check` 增加 gate 分支并调用 `_dispatch_checker(..., exclude_family_extra=...)`
- **新增功能时的动作**：应扩展 `_check` 与 `contracts/unit.py` 转移表；不得在业务模块里自己调模型当审查
- **破坏风险**：改 `_check` 会同时影响所有阶段与 F1 重打回路径，必须跑 `tests/unit/test_quad_*.py`

#### 复用模式：工作区隔离分支 + 验绿合并

- **类型**：数据/组合式
- **载体文件**：`flow/workspace.py::merge_isolated_branch`(1242)、`merge`(932)、`collect_changes`(1073)、`frozen_hit`
- **复用范围**：并行 task 执行、动态委派子 Unit、父级整合
- **复用方式**：`make_isolated_tree(...)` → 执行/验证 → `merge_isolated_branch(ws, branch, msg)`
- **新增功能时的动作**：应复用——任何改动共享主线的路径都走验绿合并；不要直接 `git checkout` 覆盖
- **破坏风险**：改合并语义影响并行正确性与冻结区防护

#### 复用模式：统一准入（Capacity）

- **类型**：工具层
- **载体文件**：`runtime/capacity.py::system_slots`(492)、`session_budget`(918)、`acquire_session_slot`(1131)、`runtime/admission.py`
- **复用范围**：多 Topic / 同 Topic 多 Unit / 同 Unit 多 task 三层调度
- **复用方式**：`n, reason = system_slots(requested)`；`acquire_session_slot()` 拿租约
- **新增功能时的动作**：应复用——任何"起一个 agent 会话"前必须问准入
- **破坏风险**：改阈值/租约影响全局并发与稳定性；单测在 `tests/unit/test_capacity.py`、`test_api_pressure.py`

#### 复用模式：回执箱幂等 + 租约

- **类型**：数据
- **载体文件**：`store/delivery_outbox.py::enqueue`(263)/`claim`(496)/`release_claim`(549)/`_lease_ok`(541)
- **复用范围**：外部交付回执、重试、确认
- **复用方式**：`enqueue(topic, outcome=..., idempotency_key=...)` → `claim(item, owner=...)` → `ack`
- **新增功能时的动作**：应复用——新投递渠道只实现"发出去"，幂等/租约/退避由 outbox 负责
- **破坏风险**：改幂等键组成会导致重复或漏投；测试 `tests/unit/test_delivery_outbox.py`

#### 复用模式：原子写原语

- **类型**：工具层
- **载体文件**：`store/jsonio.py::atomic_text/atomic_json`、`ports/state.py::fsync_dir/write/write_lines/update_lines`
- **复用范围**：所有状态/账本/回执/配置落盘
- **复用方式**：`atomic_json(path, obj)`；`PSTATE.write(name, data)`
- **新增功能时的动作**：应复用——禁止 `write_text` 直写状态；新增文件类型沿用同一原语
- **破坏风险**：改原语影响所有持久化；测试覆盖在 `tests/unit/test_state_port.py` 等

#### 复用模式：执行壳与驱动注册

- **类型**：组合式
- **载体文件**：`agents/shell.py:146`、`agents/registry.py`、`agents/drivers/__init__.py`
- **复用范围**：所有角色会话（explorer/planner/executor/assembler/checker/manager）
- **复用方式**：`decision = shell.resolve(role, agent=unit_agent)`；新后端 `class X: def run(self, req: RunRequest) -> RunResult`
- **新增功能时的动作**：应扩展 drivers 并注册；不要在 `flow/` 写后端分支
- **破坏风险**：改 `RunRequest/RunResult` 影响所有驱动与转录字段

#### 复用模式：文档/卫生/隐私扫描核心

- **类型**：工具层
- **载体文件**：`ops/docscheck.py`、`ops/hygiene.py`、`ops/privacy.py`；`scripts/{docscheck,hygiene,privacy-scan}.py` 为薄壳
- **复用范围**：CI、终审材料、`life.py` 自审
- **复用方式**：`from agent_stack.ops import docscheck; docscheck.docs_mismatches(stack=ws)`
- **新增功能时的动作**：应扩展 `ops/` 核心 + 薄壳自动转发；不要在新脚本里重复写扫描逻辑
- **破坏风险**：改扫描规则影响 CI 与终审门槛

#### 复用模式：任务书与交付评分卡

- **类型**：数据/工具层
- **载体文件**：`contracts/brief.py`（纯函数校验）、`flow/task_brief.py`、`flow/delivery_standard.py::evaluate/result_card`
- **复用范围**：`flow/intake.py`、`flow/deliverables.py`、`scripts/flow.py result`、`apps/console.py`
- **复用方式**：`card = evaluate(store, topic)`；`result_card(store, topic)`
- **新增功能时的动作**：应复用——交付结论只能从评分卡派生，不另写"完成判断"
- **破坏风险**：改必需项会导致 F1 打回逻辑与测试大面积变化

#### 复用模式：配置旋钮合法域与只读解释

- **类型**：常量/配置
- **载体文件**：`src/agent_stack/limits.py`（旋钮定义/合法域）、`config/limits.json`（值）、`apps/config_cli.py`（`show/explain/profile/validate --strict`）
- **复用范围**：`bin/agent-stack config`、控制台、`runtime/capacity.py`
- **复用方式**：新增旋钮先在 `limits.py` 声明域，再在 `config/limits.json` 给默认值；用 `config validate --strict` 校验
- **新增功能时的动作**：应扩展 `limits.py` + `config/limits.json`，不要散落魔法数字
- **破坏风险**：`config/frozen.json` 含 `config/limits.json`，自动提交会被拦

#### 复用模式：无依赖静态检查

- **类型**：生成/工具层
- **载体文件**：`scripts/lint.py`（symtable 未定义名、吞异常、逐字重复函数）、`tests/test-architecture.py`（AST 分层锁/单测清单）
- **复用范围**：CI 与本地闸门
- **复用方式**：`python3 scripts/lint.py`、`python3 tests/test-architecture.py`
- **新增功能时的动作**：应复用——新代码规范由闸门钉住，不加外部 linter
- **破坏风险**：改规则会改变全仓通过状态，需同步修代码

---

## 8. 依赖与工程化约定

**依赖增删原则**

- 允许引入新依赖的情形：仅作为 `optional-dependencies` extra，且缺失时自动降级（参考 `otel`/`tokenizer`）；或仅用于测试/安装（`dev = ["pyyaml"]`）。
- 必须复用现有依赖的情形：所有运行期能力——`dependencies` 必须保持 `[]`。
- 版本约束策略：Python `>=3.10`；构建 `setuptools>=68`；可选依赖不锁死小版本。

**构建配置要点**

| 配置项 | 值 | 位置 |
| --- | --- | --- |
| 包目录 | `src/` → `agent_stack` | `pyproject.toml:[tool.setuptools]` |
| 出厂资源 | `config/*.json`、`roles/*.md`、`dashboard/*` 通过 `data-files` 落到 `share/agent-stack/` | `pyproject.toml:[tool.setuptools.data-files]`、`MANIFEST.in` |
| 入口 | `agent-stack-bootstrap = agent_stack.apps.bootstrap:main`；人类入口是 `bin/agent-stack`（bash） | `pyproject.toml:[project.scripts]` |
| 测试收集 | pytest 显式 `--ignore=tests`；真正入口 `tests/run-local.py` | `pyproject.toml:[tool.pytest.ini_options]` |
| 环境变量 | `AGENT_STACK_ROOT`、`AGENT_STACK_HOME`、`AGENT_STACK_TOPICS`、`AGENT_STACK_LIFE_DIR`、`AGENT_STACK_PROFILE`、`AGENT_STACK_TOKENIZER` | `runtime/paths.py`、`wiring.py`、`core/token_count.py` |
| 冻结区 | `config/frozen.json` 46 条 glob | `config/frozen.json` |

**校验流程**（改动后必须依次执行）

```bash
python3 scripts/lint.py
python3 scripts/arch-map.py --check
python3 tests/test-architecture.py
python3 scripts/docscheck.py
python3 scripts/entrypoint-check.py
python3 scripts/hygiene.py --summary
python3 scripts/privacy-scan.py
python3 tests/run-local.py        # 全量；至少跑受影响的 tests/unit/test_*.py
```

**提交与分支约定**

- 主分支 `main`；历史使用 `integrate/*` 功能分支合并（merge commit），无强制 commit 前缀，但常见 `feat(scope):` / `fix:` / `docs:` / `refactor:` / `chore:` / `integrate:`（见 `git log`）。
- 合并前必须过 CI：`.github/workflows/ci.yml` 矩阵 Ubuntu 3.10/3.11/3.12 + Windows 3.12 + macOS 3.12，步骤 = `run-local.py` + lint + test-architecture + arch-map + docscheck + entrypoint-check + hygiene + 可执行位 + privacy-scan。
- 冻结区改动不走 agent 自动提交，人工确认。

---

## 9. 风险、债务与迭代指引

### 9.1 高风险文件清单

| 文件 | 风险 | 改动注意事项 |
| --- | --- | --- |
| `src/agent_stack/flow/quad_runner.py`（5598 行） | 核心链路 + 巨型文件，承载全部闸门/子节点/整合 | 改前读 §4 链路 2 与 §5；只做外科式修改；跑 `tests/unit/test_quad_*.py` + `test-progress-gates.py` |
| `src/agent_stack/store/quad.py`（1575 行） | Unit 状态/CAS/子节点/依赖校验，所有推进都经过 | 改 CAS/转移必须保留"预构造 + 补偿回滚"；跑 `test_quad_unit.py`、`test_quad_cross_deps.py` |
| `src/agent_stack/apps/swarm_doctor.py`（7023 行） | 巨型诊断文件，结构债已登记（STATUS §8） | 新增诊断项尽量外置；不要继续堆行 |
| `src/agent_stack/runtime/capacity.py`（1231 行） | 全局并发/内存/API 准入，影响所有会话 | 改阈值/租约必须跑 `test_capacity.py`、`test_api_pressure.py`；`AGENT_STACK_TEST=1` 夹具不可破坏 |
| `src/agent_stack/flow/workspace.py`（1329 行） | 共享工作区/合并/冻结区，写坏会污染主线 | 合并路径必须保持验绿 + 冻结检查；跑 `test_workspace_*.py`、`test-worktree-roots.py` |
| `src/agent_stack/agents/session.py`（1104 行） | 会话入口、故障转移、转录落账 | 改壳/驱动契约先看 `agents/shell.py` 与 `test_agent_*.py` |
| `src/agent_stack/ports/state.py`（256 行） | 全局状态原子写，所有持久化经过 | 改写入语义要同步 `store/jsonio.py` 与相关单测 |
| `dashboard/console.js`（7263 行） | 巨型前端单文件，轮询/主题/导航耦合 | 改动后 `node --check` + 跑控制台相关测试；优先小函数补丁 |
| `config/frozen.json` | 冻结区清单决定代理能否改关键路径 | 新增/删除冻结项需人工评审，且更新相关测试 |
| `scripts/life.py`（4646 行） | 冻结区内的运维主循环 | 只做外科修改，跑 `test-life-verdicts.py` 等 |

### 9.2 已知债务与不一致项

| 类型 | 位置 | 说明 | 建议 |
| --- | --- | --- | --- |
| 巨型单文件 | `apps/swarm_doctor.py`、`flow/quad_runner.py`、`apps/swarm_views.py`、`dashboard/console.js`、`scripts/life.py` | 拆分成本高，回归面大 | 新逻辑外置；等 Linux 全量回归可跑时按域拆（`docs/ARCHITECTURE-MAP.md` §8 已列 `flow/quad|delivery|legacy|quality` 计划，未执行） |
| 兼容薄壳重复 | `scripts/docscheck.py`、`scripts/hygiene.py` 等转发 `ops/` | 双入口，易误改脚本侧 | 只改 `src/agent_stack/ops/` 核心；脚本侧保持薄壳 |
| 文档过期候选 | 10 篇（见 `docs/STATUS_ZH.md` 与 `python3 scripts/hygiene.py --json`） | 引用的代码在文档之后改过：AGENT-ADAPTER、ARCHITECTURE-MAP、AUDIT_FINDINGS、CAPABILITY_CEILING、ENTRYPOINTS、EXTERNAL-HERMES-GUIDE、PUBLICATION_MANIFEST、SECURITY_AND_GITHUB、SELF_EVOLUTION、SWARM_ORCA_REUSE | 逐篇核对"现状"描述；历史性文档标注快照日期 |
| 路径硬编码残留 | 见 `docs/STATUS_ZH.md` §8.4 清单（src 散点裸 `Path.home()`） | 不认 `AGENT_STACK_HOME`，隔离测试/安装布局可能读错树 | 收敛到 `runtime/paths.py`；新增代码禁止 `Path.home()` |
| 平台差异 | `tests/run-local.py` 的 `LINUX_ONLY`/`POSIX_MODULE_MISSING`/`EXTERNAL_DEPS` 跳过逻辑 | macOS 上部分测试跳过（bwrap/`ps`/外部 Hermes），全绿≠全平台覆盖 | 以 CI 三平台矩阵为准；不要为了让本地全绿删除测试 |
| 大文件历史 | `docs/SWARM_ORCA_REUSE_ZH.md`(976 行)、`CHANGELOG.md`(1469 行) | 信息密度低但检索成本高 | 保持原样；新决策写进 `docs/` 专题并登记索引 |
| 测试计数口径 | `docs/TESTING-INVENTORY.md` 写 257+75；实际磁盘 257+75（`tests/test_dep_check.py` 也算顶层） | 已核对一致 | 新增/删除测试时同步更新 `ARCHITECTURE_ZH.md` §14.1 与 `TESTING-INVENTORY.md` |

### 9.3 待补齐项

| 缺失项 | 现状 | 建议补齐路径 |
| --- | --- | --- |
| 真实长任务 / 真实 agent pilot | `eval/` 只有 fake 模式 pilot 任务；`quad-bench.py`/`eval_paper.py` 已备好接口 | 按 `docs/STATUS_ZH.md` §9 第 1–2 项做 live 运行并记账 |
| 覆盖率门槛 | CI 无覆盖率门禁 | 如需引入，仅作为报告型步骤，避免新增运行期依赖 |
| HTTP API 参考文档 | `scripts/agent-gateway.py` 端点无独立文档，仅散见 `SECURITY_AND_GITHUB_ZH.md`/`AGENT-ADAPTER.md` | 补一篇 `docs/API_REFERENCE.md` 并登记 `docs/README.md` |
| 部署/升级迁移手册 | `install.sh` 可读但无文档 | 补 `docs/DEPLOYMENT_ZH.md`（含 systemd 单元、升级/回滚） |
| 配置项全量参考 | `config/README.md` 仅 15 行；`config_cli explain` 可查但无文档 | 由 `config_cli` 生成/校对 `docs/CONFIG_REFERENCE_ZH.md` |
| 数据保留/隐私策略说明 | `SECURITY.md` + `privacy-scan.py` 有扫描，无保留期限说明 | 在 `SECURITY.md` 补"转录/交付/日志保留与清理"小节 |

### 9.4 平台 / 版本特异性代码

| 位置 | 特异性 | 说明 |
| --- | --- | --- |
| `core/sandbox_policy.py`、`runtime/sandbox.py` | Linux bwrap / 非 Linux 降级 | `auto` 在无 bwrap 平台显式降级并记日志/转录；`required` 强制 |
| `runtime/platform_resources.py`、`runtime/process.py`、`ports/process.py` | Windows/macOS/Linux 进程判活与内存/CPU 读取 | `os.name == "nt"` 分支（如 `fsync_dir` 跳过目录刷盘） |
| `ports/filelock.py` | POSIX flock vs Windows 锁 | Windows 分支已修死循环 |
| `scripts/agent-bridge.py`、`systemd/*.service` | Linux systemd 常驻；`agent-bridge.path` 触发 | 非 Linux 上由 `agent-stack` 手动/前台运行 |
| `tests/run-local.py` | `LINUX_ONLY` 正则 + POSIX 模块缺失 + 外部 Hermes 依赖跳过 | 跳过必须打印原因；CI 三平台矩阵兜底 |
| `runtime/paths.py` | `AGENT_STACK_ROOT/HOME` 与安装布局双路定位 | 改路径推导必须同步 `apps/discovery.py::resource_root` 与 `MANIFEST.in` |

### 9.5 性能敏感路径

| 位置 | 敏感原因 | 优化约束 |
| --- | --- | --- |
| `runtime/capacity.py` | 每次派发都要读 `/proc/meminfo`、`/proc/stat`、PSI、租约扫描 | 有 telemetry 缓存与 `AGENT_STACK_TEST` 夹具；不要去掉缓存或改成同步重读 |
| `store/quad.py::_cas_many` + `_locked()` | 全局 store 锁下多次文件读写 | 保持"先预构造再写"；减少锁内重复 load |
| `flow/context_budget.py`、`flow/planner_evidence.py` | 每个 Unit 规划/聚合都装配上下文；文件索引遍历工作区 | 索引有 `_MAX_FILES` 上限与相关性排序；不要无界遍历 |
| `flow/quad_artifacts.py`、`store/session_items.py` | SQLite FTS 检索/会话条目读写 | 走索引与分页；避免全表 LIKE |
| `dashboard/console.js` / `console.py` | 前端轮询 + 后端聚合 | 隐藏页停轮询、每桶只累加已知 usage（未知标 partial）；不要新增长轮询 |
| `scripts/eval_paper.py`、`flow/attempt_ledger.py` | 基准/账本大文件读写（曾 O(n²) 重读导致 Windows CI 超时） | 保持按文件签名缓存；不要回退成每次全量重读 |

---

*本文件由 `project_architecture_memory` 流程生成并登记于 `.workbuddy/memory/MEMORY.md`。模块级接口清单见同目录 `MODULE_INDEX.md`。*
