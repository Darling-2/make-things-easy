# agent-stack 架构演化分析

> 分析对象：`<repo-root>`（agent-stack，v6.63.0 → v6.85.0+）
> 分析日期：2026-12-26
> 依据：`git log --all` 共 110 个提交，时间跨度 2026-12-17 → 2026-12-26（10 天）；核心提交逐一 `git show --stat` 核对
> 结论先行：这不是一个"从零长出来"的仓库，而是**在 10 天内把一套个人 Hermes 自动化系统压缩重构成一个可发布的多智能体交付系统**。演化主线是三次范式切换：① 从"角色流水线"到"递归 Quad 单元活树"；② 从"多引擎并存"到"Quad 唯一引擎 + 删旧链"；③ 从"脚本堆"到"分层端口 + 确定性闸门 + 可发布产品面"。最后一次大合并（`7712854`，+51,857 行）把 Swarm 全量能力并入，随后 `539e5e3` 做了修复/产品化/可视化收口。

## 1. 演化时间线总览

| 阶段 | 时间 | 代表提交 | 主题 | 规模信号 |
| --- | --- | --- | --- | --- |
| A 初始导入 | 12-17 | `9391696` | 导入 agent-stack v6.63.0（含前史） | 547 文件 +204,823 |
| B 交付标准化 | 12-17 | `e3da892` | v6.64：任务书 + 确定性评分卡 + 结果卡 + 隐私闸 | 35 文件 +2,650 |
| C 自适应树成形 | 12-18 | `ba2304a`→`73c129d` | v6.65–v6.76：typed handoff、端口、预算、委派、调查循环、连续补给、可移植 | 十余个版本提交 |
| D 弹性双相与治理 | 12-18 | `0c6396d` | 弹性双相 Unit 树、分层上下文、严格逐层打回、契约 CR、树外治理 | 25 文件 +3,710 |
| E 删旧链，Quad 唯一 | 12-19 | `6c4954f` 等 | 删除 legacy unit 引擎/经典 pipeline/omniroute shim；Quad sole engine | 26 文件 +198/−281（该提交） |
| F 整系统升级 | 12-20 | `5136c75` / `a9ae742` | PR #2 v6.80：人工闭环/观测/模型分析/沙箱；PR #3 默认拒绝/控制台收敛 | 145 文件 +8,446/−19,897；19 文件 +1,209/−626 |
| G 七线 + Swarm 全量 | 12-25 | `2035948` / `7712854` | v6.84 七线整合；v6.85 Swarm 13–70 全量 + 账本缓存 | 164 文件 +51,857/−438 |
| H 修复/产品化/可视化 | 12-26 | `539e5e3` | 修复批次、config explain/profile、cockpit 接入、tokens 生命带、路径收敛、死代码清零 | 68 文件 +1,540/−178 |

## 2. 阶段详解

### 阶段 A：初始导入（2026-12-17，`9391696`）

- 一次性导入 547 个文件、204,823 行，commit message 为 `feat: import agent-stack v6.63.0 — recursive multi-agent delivery system`。
- 同一天还有 `6a9c524 Initial commit`、`746d8f1 docs: polish README`、若干 macOS/Windows CI 修复（`4382d6d`、`62696ad`、`47e5a5e`、`7835a53`）。
- **含义**：起点已经是一个有历史积累的 v6.63.0 系统（CHANGELOG 可追到 6.0），本仓库的演化从"发布化/产品化"开始，而不是从零原型。

### 阶段 B：交付标准化（`e3da892`，v6.64.0）

- 新增 `contracts/brief.py`、`flow/task_brief.py`、`flow/delivery_standard.py`、`scripts/privacy-scan.py` 与对应测试（`tests/unit/test_task_brief_delivery.py`、`test_privacy_scan.py`）。
- 文档同步 `PUBLICATION_MANIFEST.md`、`SECURITY_AND_GITHUB_ZH.md`、`ROADMAP_ZH.md`、`TESTING-INVENTORY.md`。
- **关键转向**："模型说做完了"不算证据 → 任务书（可验收合同）+ 确定性评分卡 + `RESULT.md` 结果卡 + 发布前隐私扫描。后续所有交付闸门都建立在这三个原语上。

### 阶段 C：自适应树成形（2026-12-18，v6.65–v6.76）

一天内密集提交十余个版本，主线是把"静态 WBS 拆分"改造成"按收益拆分的活树"：

| 版本 | 提交 | 变化 |
| --- | --- | --- |
| v6.65 | `ba2304a` | 自适应 Unit 委派 + typed handoff（+1,951 行，`test_quad_delegation.py` 465 行） |
| v6.66 | `3f64199` | 全项目加固、typed ports、测量（attempt ledger） |
| v6.67 | `6abcf1a` | 子树预算配额、规划证据、合并复验 |
| v6.68 | `3902ccb` | 尝试策略阶梯、捕获/控制台加固、bench adapter |
| v6.69 | `7920ad1` | outbox/终态守卫、legacy drain、入口清单 |
| v6.70 | `963f33e` | CI 守卫、bench 分层、跨平台测试 |
| v6.71 | `fc3665f` | 规划调查循环、aging 调度、预算降级 |
| v6.72 | `5ea722f` | 沙箱网络策略、端口指纹失效 |
| v6.73 | `b039ec8` | 转录脱敏、尝试校准 |
| v6.74 | `5c4c5b7` / `1e66bab` | 连续补给调度、README 重写；Merge PR #1 |
| v6.75 | `bdc3250` | 复用进展账本、提议新颖性、认知类型 |
| v6.76 | `73c129d` | 可移植 agent 注册表、按 Unit 路由、magpie/LiteLLM 网关 |

**可观察的规律**：每个版本都同时带"机制 + 负向测试 + 文档 + 单测清单更新"。例如 `ba2304a` 的 25 个文件里，`store/quad.py` 只改 30 行，`test_quad_delegation.py` 新增 465 行——**测试增量远大于机制增量**，这是后期能安全大合并的基础。

### 阶段 D：弹性双相与治理（`0c6396d`，+3,710 行）

commit message：`feat(quad): elastic dual-phase unit tree with tiered context, strict layered rework, contracts CR and topic manager governance`。

逐文件看语义迁移：

| 文件 | 增量 | 语义变化 |
| --- | --- | --- |
| `flow/quad_runner.py` | +726 | 主循环接入双相（FORWARD⇄REVERSE）、分层打回、契约 CR |
| `flow/quad_contracts.py` | +498（新） | 跨分支契约协商/导出（LCA exports） |
| `flow/quad_governance.py` | +357（新） | 树外 Topic Manager 干预队列 |
| `flow/quad_rework.py` | +414 | 严格逐层打回直接子节点，禁止跨层穿透 |
| `flow/context_budget.py` | +299 | 三层递进上下文 + 动态窗口比例 |
| `flow/quad_artifacts.py` | +113 | 工件登记与 FTS 检索 |
| `flow/workspace.py` | +178 | 项目级共享工作区增强 |
| `contracts/unit.py` | +5 | 新增 `phase_mode` 等字段 |
| `tests/unit/test_quad_unit.py` 等 | +300+ | 覆盖新状态与新闸门 |

**含义**：架构从"树形拆分 + 顺序执行"演进为"双相流转（正向探索拆分 / 反向构建收敛）+ 逐层打回 + 契约协商 + 树外治理"。`contracts/unit.py` 只加 5 行，说明数据形状在早期就被设计成可扩展（`spec`/`handoff`/`extra` 字段），后续演进主要发生在流程层而不是推翻合约。

### 阶段 E：删旧链，Quad 唯一引擎（2026-12-19）

- 当天有大量 `chore: delete legacy engine files`、`chore: delete legacy pipeline`、`chore: delete omniroute-shim` 提交。
- 关键提交 `6c4954f refactor: delete legacy unit engine + orphans, Quad sole engine`：改 `flow/engine_router.py`、`flow/intake.py`、`flow/runner.py`（-93 行）、`scripts/eval_paper.py`、`scripts/flow.py`，并同步 `DELETION_PLAN_ZH.md`、`TESTING-INVENTORY.md`。
- `fb72921 chore: delete design-conflicting legacy (omniroute shim, personal residue, dead refs)`。
- **含义**：这是典型的"减法重构"——不是把旧引擎改成兼容层，而是直接删除并让路由明确拒绝 legacy（`AGENTS.md`："legacy topic 明确拒绝不假装执行"）。代价是短期测试大量改口径（26 文件 +198/−281），收益是之后所有闸门/预算/安全只需维护一条执行路径。

### 阶段 F：整系统升级 v6.80（2026-12-20）

- `5136c75 Merge PR #2: whole-system upgrade v6.80.0`：145 文件，**+8,446 / −19,897**——净删约 1.1 万行。新增 `docs/DELETION_PLAN_ZH.md`、`docs/EXTERNAL_REUSE_ZH.md`、`docs/PORTABLE_PLUGIN_ZH.md`、`docs/PR2_SUMMARY_ZH.md`；删除 `scripts/eval_depth3.py` 等旧物。
- 同日 `9d48751`（模型分析器、MCP 工具、校准、产品面）、`8acc328`（人工闭环 + 结构化观测）、`eb57562`（严格沙箱默认拒绝）。
- `a9ae742 Merge PR #3`：19 文件 +1,209/−626，sandbox default-deny everywhere、dashboard 收敛、`docs/STATUS_ZH.md` 落盘；`ad941b9 Delete dashboard/base.css`。
- `bfa1b38`（12-21）：v6.80.1 修 driver 配置路径、reasoning 模型预算、advisory 字段、API 重试/守卫、控制台人工动作。
- **含义**：从"能力扩张"转向"可发布系统"：删除比新增多，安全默认拒绝，人工闭环与观测面补齐，STATUS 成为正式文档。

### 阶段 G：七线整合 + Swarm 全量（2026-12-25，v6.84 → v6.85）

- v6.84 由多个 `/tmp/mte-part-0N` 分支合并而成（`886d263`…`0bf16b7`、`2035948`），主题是"七线整合"（一致性/能力上限/可移植/Swarm 复用/自进化/产品 UX/可靠性安全）。
- `7712854 integrate: swarm full v6.85.0 capability-ceiling merge`：164 文件，**+51,857 / −438**。新增 `scripts/guardrail-adjudicate.py`、`guardrail-calibrate.py`、`config/tool-approval.example.json`；`dashboard/console.js` +1,386 行；`docs/SWARM_ORCA_REUSE_ZH.md` +907 行；`docs/STATUS_ZH.md` +238 行。
- 随后 Windows 专项修复：`c57d342`（doctor utf8/shim probes）、`f4b4881`（sqlite close/utime/queue encoding/casefold）、`3b152f2`（减少 workspace 热路径 git spawn）、`c3fdb8b`（CI `--replace-all`）。
- **含义**：这是"能力上限最高"原则下的一次大合并——把此前"收官排除"的 Swarm 批次 13–70 全量纳入（`STATUS_ZH.md` §4.7 逐项列）。规模跳变（+5 万行）也带来结构债：`swarm_doctor.py` 涨到 7023 行、`console.js` 涨到 7263 行。

### 阶段 H：修复/产品化/可视化（2026-12-26，`539e5e3`）

- `539e5e3 feat: 完善多智能体系统功能与架构`：68 文件 +1,540/−178。按 `.workbuddy/memory/2026-12-26.md` 记录，一天内九轮：
  1. 全系统代码级梳理，产出 `docs/SYSTEM-DEEP-DIVE.html`（9 张内联 SVG）；
  2. 全仓缺陷审查（不改代码）：`hygiene.py:202` 除零、`_cas_many` 半提交、`JsonState` tmp 泄漏/路径越界、`unit_spec.py` 重复键、`bin/agent-stack` 缺可执行位等；
  3. 按清单修复 15 个文件 + CI 补 hygiene/entrypoint/可执行位闸门 + 3.10–3.12 矩阵；
  4. 启动缺陷：20 个 `scripts/*.py` 缺 `sys.path` 引导 → 全部补齐 + `entrypoint-check.py` 防回归闸；
  5. 产品化：`setup`/`setup --init`、`doctor --quick`、`config explain/profile/validate --strict`、`bench` 接入；
  6. 卫生规则收紧：`hygiene.css_overlap` 同名同值才算重合；
  7. 可视化：`/cockpit` 接入导航、`obs`/`flow` 无障碍与 `color-scheme`、`console` 每桶 tokens；
  8. 回归自审：`validate --strict` 重复 warning、`doctor --json` 透传、`init_minimal` 写回源码树、路径硬编码收敛到 `runtime.paths`；
  9. 清存量 + 完整复验：死代码 8→0、兼容别名登记 `DEAD_EXEMPT_NAMES`、测试 293 可运行 292 通过（1 失败为 macOS 禁 `ps`）。
- **含义**：大规模合并后的"收口日"——不新增架构范式，而是补缺陷、补入口、补闸门、清死代码、统一路径与产品面。`git status` 显示 `main` 领先 `origin/main` 1 个提交（该提交尚未推送）。

## 3. 决定性重构深挖

### 3.1 `6c4954f`：删除 legacy unit engine（范式收敛）

**文件迁移/职责变化表**

| 旧路径/旧职责 | 新路径/新职责 | 变化性质 |
| --- | --- | --- |
| `flow/engine_router.py` 双引擎路由 | 只路由 Quad；legacy 明确拒绝 | 路由简化（56 行改动） |
| `flow/runner.py` 旧容器推进 | 缩减 93 行，只保留 Quad 推进入口 | 职责上移/删除 |
| `flow/intake.py` 创建旧 Unit | 只创建 Quad 根 Unit | 入口收窄 |
| `scripts/flow.py` / `scripts/eval_paper.py` 兼容旧引擎 | 只走 Quad | 调用方收敛 |
| `tests/unit/test_intake_cutover.py` 等 | 改为断言 legacy 被拒绝 | 测试口径切换 |

**三条分层本质**：
1. **收敛执行路径比兼容更多引擎更值钱**：删掉旧链后，预算、沙箱、闸门、交付只需维护一条路径。
2. **拒绝要显式**：不是"静默不执行"，而是明确拒绝并给出原因（fail-closed 思路从安全扩展到兼容）。
3. **文档与删除同步**：`DELETION_PLAN_ZH.md`、`TESTING-INVENTORY.md`、`ARCHITECTURE_ZH.md` 同提交更新，避免"代码删了文档还在教旧路"。

### 3.2 `0c6396d`：弹性双相 Unit 树（机制扩展）

**语义移动方向**：
- **下移（领域化）**：把"打回"从流程通用逻辑下沉为 `flow/quad_rework.py` 的严格逐层规则（只打回直接子节点，禁止跨层穿透）；把"契约协商"独立为 `flow/quad_contracts.py`。
- **上移（抽象化）**：`flow/context_budget.py` 把固定 2400 字符常量改为"窗口比例 × 软上限"的动态预算（后续 `da9209a refactor(context): remove legacy fixed 2400-char budget constants` 删掉旧常量）；`contracts/unit.py` 只加 5 行（`phase_mode` 等），数据形状保持稳定。
- **新治理层**：`flow/quad_governance.py` 把树外干预（inject_directive/prune_and_replan/force_split/force_merge/arbitrate_contract）从主循环剥离。

### 3.3 `7712854`：Swarm 全量合并（能力扩张）

- 规模：164 文件、+51,857 行。核心不是单点重构，而是把多条外部/历史线的能力面并入：`guardrail-adjudicate.py`/`guardrail-calibrate.py`（护栏裁决/校准）、`config/tool-approval.example.json`（工具审批）、`console.js` 大幅扩展、`SWARM_ORCA_REUSE_ZH.md` 逐项裁决表（976 行）。
- 风险控制：合并同时更新 `STATUS_ZH.md` §4.7/§6.1/§8（能力提升逐项、排除项、未证明项），并在随后 12-25/12-26 用 Windows 修复与九轮收口消化结构债。

## 4. 领域需求反向驱动基础层

| 领域需求 | 反向驱动的基础层改动 | 证据 |
| --- | --- | --- |
| 多 Topic/多 Unit/多 task 并发 | `runtime/capacity.py::system_slots` 成为三层统一准入；租约 + 优先级等待队列 | `runtime/capacity.py:492`、`:1131`；`runtime/admission.py` |
| 跨父级依赖与隐式等待环 | `store/quad.py::create_children` 依赖校验；ADR-0004 | `docs/adr/0004-cross-parent-dependencies.md`、`store/quad.py:1083` |
| 交付回执需要幂等/重试 | `store/delivery_outbox.py` 幂等键 + 租约；ADR-0003 | `docs/adr/0003-delivery-outbox.md`、`store/delivery_outbox.py:263/496` |
| 单 driver 租约（防多推进器） | `ops/engine.py` 唯一租约判定；ADR-0002 | `docs/adr/0002-single-driver-lease.md` |
| 自适应委派（执行中发现可隔离子问题） | `flow/quad_delegation.py` 经济学 + `DELEGATION_JSON` 协议；ADR-0005 | `docs/adr/0005-adaptive-unit-delegation.md`、`flow/quad_delegation.py:24-31` |
| 跨分支契约提前发布 | `flow/quad_contracts.py` LCA `contracts/exports/<key>` | `flow/quad_contracts.py`（阶段 D 新增） |
| 上下文窗口差异 | `flow/context_budget.py` 动态比例（`WINDOW_RATIO=0.15`、`TIER1_MAX_CHARS=2048`） | `flow/context_budget.py:1-45` |
| 掉电/并发写坏账 | `ports/state.py` 原子写 + `store/jsonio.py` 收口 | `ports/state.py:108-178`、`store/jsonio.py:1-40` |
| 代理误改关键路径 | `config/frozen.json` + `flow/workspace.py::frozen_hit` | `config/frozen.json`（46 条）、`flow/workspace.py:1242` |
| 多平台（macOS/Windows） | `runtime/paths.py`、`ports/filelock.py`、`runtime/platform_resources.py` | `runtime/paths.py`、`ports/filelock.py` |

**结论**：基础层不是先验设计出来的，而是被领域需求一条条"顶"出来的——每条能力先落在领域层，出现第二处复用时才下沉到 `ports/`/`runtime/`/`contracts/`（例如原子写从 194 处散落收口成 `ports/state.py` + `store/jsonio.py`；路径从散落 `Path.home()` 收口到 `runtime/paths.py`）。

## 5. 演化规律总结

### 5.1 维度对比表（演化前 vs 演化后）

| 维度 | 演化前（v6.63 导入时 / 早期） | 演化后（v6.85 + 12-26 收口） |
| --- | --- | --- |
| 任务表示 | 自由文本 goal + 角色提示 | Topic + `brief.json`（可验收合同）+ typed Unit `spec`/`handoff`/`ports` |
| 执行单元 | 静态拆分 / legacy unit 引擎 | 递归 Quad Unit 九态活树 + 动态委派（`DELEGATION_JSON`，每波 ≤6、≤3 波） |
| 状态持久化 | 散落 `json.load`/`write_text`（194 处） | `ports/state.py` 原子写 + `store/jsonio.py` + `store/quad.py::_cas_many` 补偿回滚 |
| 闸门与审查 | 模型自评/单一审查 | C1/C2/E1/C3/C4/F1 + 跨家族盲审 + `family_degraded` 降级标记 + 确定性评分卡 |
| 后端接入 | 直接 Hermes CLI | 执行壳 `cli/http/mailbox/api` + `registry.route` + 失败显式降级 |
| 并发控制 | 固定 wave 目标/各自判断 | `capacity.system_slots` 三层统一准入 + 租约 + 优先级等待 |
| 依赖治理 | 文档约定 | AST 锁（`arch-map.py`、`test-architecture.py` 40 项）+ `frozen.json` 冻结区 |
| 交付 | 写报告/复制文件 | `deliverables.collect` → `files/units/<uid>` + `RESULT.md`/scorecard/manifest（sha256）+ outbox 幂等回执 |
| 文档 | README + 少量说明 | 33 篇 docs + 5 ADR + STATUS + 10 项 hygiene 文档健康检查 |
| 测试 | 脚本散测 | 257 unit + 75 顶层 + `run-local.py` + CI 三平台矩阵（Ubuntu 3.10–3.12 / Win / macOS） |
| 领域扩展成本 | 改主循环/复制脚本 | 加 contracts 字段 → 注册 driver/role → 加负向测试 → 登记 §14.1 |

### 5.2 驱动力量

1. **发布化/产品化驱动**（阶段 B、F、H）：从个人自动化到"可 clone、可 install、可解释"的产品——任务书、评分卡、隐私扫描、`setup`/`doctor --quick`、`config explain/profile`、`STATUS_ZH.md` 都是这条力的产物。
2. **范式觉醒**（阶段 C、D）：意识到"拆分是成本不是仪式"，于是默认 solo、按收益拆分、执行中可动态委派、探索后可 replan、父级反向整合；又意识到"打回要逐层"与"契约要可协商"，于是补 `quad_rework`/`quad_contracts`/`quad_governance`。
3. **领域需求反向驱动基础层**（贯穿）：并发、跨父依赖、幂等回执、上下文窗口、掉电写坏账、代理误改——每条领域问题最终都沉淀为 `contracts`/`ports`/`runtime`/`store` 的通用机制。
4. **外部能力整合与删减并行**（阶段 E、G）：一边删旧引擎/旧 shim（−1.1 万行净删），一边把 Swarm 批次 13–70 全量并入（+5.2 万行）；取舍原则是"能力上限最高"，但用后续修复日消化结构债。
5. **可验证性优先**（全程）：每个机制都配负向测试、每条约束都尽量变成确定性闸门（`lint`/`arch-map`/`docscheck`/`hygiene`/`privacy-scan`/`entrypoint-check`），让"架构纪律"不依赖人记忆。

### 5.3 演化健康度判断

- **正面**：合约层（`contracts/unit.py` 192 行）在十天里只做增量扩展，没有推翻重来；端口/分层锁在早期建立，后期大合并没有破坏依赖方向（`arch-map --check` 仍 0 失败）；删除与新增都有 CHANGELOG/STATUS/ADR 留痕。
- **风险**：规模在最后两天跳变（+5.2 万行），`swarm_doctor.py`/`console.js`/`quad_runner.py` 巨型化；`hygiene` 报 10 篇文档"可能过期"；真实 agent pilot 与 CI 三平台证据尚未闭环（`STATUS_ZH.md` §8/§9 自认）。
- **下一步演化建议**（与 `STATUS_ZH.md` §9 对齐）：先完成 `539e5e3` 推送与三平台 CI 核实，再做真实同预算 pilot 获取校准数据，最后在 Linux 全量回归可跑的前提下按 `ARCHITECTURE-MAP.md` §8 拆 `flow/` 子域与巨型文件。
