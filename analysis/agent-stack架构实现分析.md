# agent-stack 架构实现分析

> 分析对象：`<repo-root>`（agent-stack v6.85.0）
> 分析日期：2026-12-26
> 依据：当前工作树源码（`src/agent_stack` 233 个 py / 114,884 行；`scripts` 110 个 py / 40,757 行）+ 静态闸门实测
> 结论先行：这是一套**把"不可靠模型产出"转成"可审计交付"的控制面系统**。架构的核心不是多智能体角色，而是四道结构性防线：分层 AST 锁、端口唯一 IO 收口、确定性状态机 + CAS、独立检查者与确定性交付评分卡。模型只提供工作与判断，权威始终在程序手里。

## 1. 仓库总览与职责分配

### 1.1 规模与构成

| 区域 | 规模 | 角色 |
| --- | --- | --- |
| `src/agent_stack/` | 233 py / 114,884 行 | 主体：控制面 + 执行面 + 供给 + 存储 + 观测 |
| `scripts/` | 110 py / 40,757 行 | CLI/运维/评测薄壳，入口层 |
| `tests/` | 344 文件（257 unit + 75 顶层 + run-local/fixtures/invariants） | 脚本式回归与架构闸 |
| `dashboard/` | console/cockpit/obs/flow 4 页 + 原生 JS/CSS | 只读控制台 |
| `docs/` | 33 篇 md + 5 ADR + 1 份 HTML 深读 | 契约/现状/专题 |
| `config/` | 21 个 JSON/示例 + schema | 旋钮与冻结区清单 |
| `roles/`、`skills/`、`hooks/`、`systemd/`、`plugins/` | 资源与集成 | 角色提示、技能、钩子、服务模板、插件 |

### 1.2 分层图（依赖方向）

```
┌─────────────────────────────────────────────────────────────┐
│ apps/       控制台数据层 · bootstrap · config_cli · doctor   │
├─────────────────────────────────────────────────────────────┤
│ flow/       编排：quad_runner / 闸门 / 升级 / 工作区 / 交付  │
├─────────────────────────────────────────────────────────────┤
│ agents/     角色适配（不知流程）· shell 执行壳 · drivers     │
├─────────────────────────────────────────────────────────────┤
│ gateways/   model 选模额度计量 · message · external · mcp   │
├─────────────────────────────────────────────────────────────┤
│ runtime/    sandbox · capacity · paths · ast_executor       │
├─────────────────────────────────────────────────────────────┤
│ ports/      exec · state · clock · event · filelock · session│
├─────────────────────────────────────────────────────────────┤
│ contracts/  Topic / QuadUnit / brief / port / serde（零依赖）│
└─────────────────────────────────────────────────────────────┘
   横切：store/（持久化，只被上层调用）  ops/（判定/审计/治理）
```

**分层成立的证据**：`scripts/arch-map.py --check` 实测 0 项失败；`tests/test-architecture.py` 实测 40/40 通过（A1–A15，含 AST 分层锁、A13 不测替身、A14 单测清单、A15 文档链接）。`contracts/` 内无任何 `from agent_stack` 外部依赖；`ports/` 只依赖标准库与本地路径契约（`ports/state.py` 末尾注释明确说明为遵守分层在本地推导路径）；`src/` 内无 import `scripts/`（核心已晋升到 `src/agent_stack/ops/`，脚本侧保留薄壳转发）。

### 1.3 六个限界上下文（对应 `docs/ARCHITECTURE-MAP.md` §1）

| 上下文 | 职责 | 代码位置 |
| --- | --- | --- |
| 控制面 Control | 入口、路由、调度、状态机、C1/C2/E1/C3/C4/F1、交付收口 | `flow/`、`store/` |
| 执行面 Execution | 角色会话、项目级工作区、沙箱、提交闸 | `agents/`、`runtime/`、`flow/workspace.py` |
| 模型供给 Supply | provider、选模、额度、冷却、计量 | `gateways/model/` |
| 外部接入 External | 外部提交、拓扑投影、回执 | `gateways/external/`、`plugins/agent_stack/` |
| 观测面 Observability | 控制台、事件、指标、审计、维护 | `apps/`、`ops/`、`dashboard/`、`scripts/` |
| 内容资源 Resources | 角色提示、技能、hooks、服务模板、配置样例 | `roles/`、`skills/`、`hooks/`、`systemd/`、`config/` |

## 2. 基础层：只懂机制不懂业务

### 2.1 `contracts/`：数据形状与纯函数

| 文件 | 职责 | 关键点 |
| --- | --- | --- |
| `contracts/unit.py`（192 行） | Unit 九态、调度态、控制态、合法转移表 | `ALLOWED_TRANSITIONS` 是状态机的唯一权威；`QuadUnit` 带 `rev`、`extra` 前向兼容字段 |
| `contracts/brief.py` | 模糊目标 → 可验收交付合同（纯函数） | `validate_brief` / `brief_summary`，零 IO |
| `contracts/unit_spec.py` | typed Unit spec 归一化 | deliverable/acceptance/interface/budget/risk/ports |
| `contracts/port.py` | 端口契约校验 | JSON schema 子集、符号/参数、文件/CLI/HTTP 声明 |
| `contracts/serde.py` | 记录 stamping/版本化序列化 | `stamp_record(UNIT_RECORD, …)` |
| 其余 14 个文件 | topic/task/review/handoff/delivery/escalation/intervention/proposal/workstream/enums/records/base | dataclass + 枚举 + 校验 |

九态转移表（节选，`contracts/unit.py:39`）：

```python
ALLOWED_TRANSITIONS = {
    QuadPhase.INIT.value: {QuadPhase.MICRO_PLANNING.value, QuadPhase.FAILED.value},
    QuadPhase.MICRO_PLANNING.value: {
        QuadPhase.EXPLORING.value, QuadPhase.EXECUTING.value,
        QuadPhase.FAILED.value,
    },
    QuadPhase.EXPLORING.value: {QuadPhase.AGGREGATING.value, QuadPhase.FAILED.value},
    QuadPhase.EXECUTING.value: {
        QuadPhase.AGGREGATING.value, QuadPhase.WAITING_CHILDREN.value,
        QuadPhase.FAILED.value,
    },
    QuadPhase.AGGREGATING.value: {QuadPhase.MACRO_PLANNING.value, QuadPhase.FAILED.value},
    QuadPhase.MACRO_PLANNING.value: {
        QuadPhase.WAITING_CHILDREN.value, QuadPhase.EXECUTING.value,
        QuadPhase.COMPLETED.value, QuadPhase.FAILED.value,
    },
    QuadPhase.WAITING_CHILDREN.value: {QuadPhase.EXECUTING.value, QuadPhase.FAILED.value},
    QuadPhase.COMPLETED.value: set(),
    QuadPhase.FAILED.value: set(),
}
```

要点：终态不可再转移；`MICRO_PLANNING` 可直接进 `EXECUTING`（`direct`/叶子快车道）；`MACRO_PLANNING` 可 `COMPLETED`（收尾）或 `WAITING_CHILDREN`（拆分）；任何态都可 `FAILED`。

### 2.2 `ports/`：唯一 IO 收口

`ports/state.py` 的模块 docstring 直接交代了动机：改造前 `json.load / write_text` 在 `scripts/` 有 194 处，散在 20 多个文件，"有的原子写有的直接写，有的读失败返回 {} 有的抛"——没人能回答系统记住了什么。现在把三件事定死：

1. **写必须原子**：`mkstemp` → `fsync` → `os.replace` → `fsync_dir`；
2. **读必须容错**：缺失/坏 JSON 返回默认值，不抛；
3. **追加单行单写**：`open("a")` 写一整行 + fsync，避免两个进程交错写坏行。

`JsonState` 另加两道防线：

```python
def _resolve(self, name: str) -> Path:
    """解析并拒绝越出 root 的路径（读/写/追加共用同一口径）。"""
    p = (self.root / name).resolve()
    if not p.is_relative_to(self.root.resolve()):
        raise ValueError(f"状态路径越出根目录：{name!r}")
    return p
```

```python
def write(self, name: str, data: Any) -> bool:
    p = self.path(name)
    tmp: Path | None = None
    try:
        # 先序列化再建临时文件：坏数据（不可 JSON 化）不留孤儿 .tmp。
        payload = json.dumps(data, ensure_ascii=False, indent=1)
        fd, tmp_name = tempfile.mkstemp(dir=str(p.parent),
                                        prefix=p.name + ".", suffix=".tmp")
        tmp = Path(tmp_name)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(payload); f.flush(); os.fsync(f.fileno())
        os.replace(tmp, p)
        tmp = None
        fsync_dir(p.parent)
        return True
    except (OSError, TypeError, ValueError):
        if tmp is not None:
            tmp.unlink(missing_ok=True)
        return False
```

`update_lines`（`:179`）用伴生 `.lock` + `flock` 把"读→改→写"圈进临界区，解决 `needs-human.jsonl` 被流程闭环与巡检同时整表重写互相覆盖的静默丢待办问题。

其余端口：`ports/exec.py`（`ExecPort`/`SubprocessExec`）、`ports/event.py`（`FileEvent`）、`ports/clock.py`（`SystemClock`/`FakeClock`）、`ports/filelock.py`（跨平台 flock）、`ports/process.py`、`ports/session.py`、`ports/obslog.py`（结构化日志 + 敏感键脱敏）、`ports/audit.py`、`ports/gitcmd.py`。

### 2.3 `store/jsonio.py`：原子写的第二处收口

`store/jsonio.py` 的 docstring 说明它为什么必须存在：回执箱、外部请求索引、信箱、流程记录都需要"写一半崩掉也不留坏 JSON"；两份逐字相同的 `_atomic` 会被 `scripts/lint.py` 的重复函数检查拦下——"这类写盘原语一旦分叉，'一边 fsync 了、另一边没有'不会在测试里显形，只会在掉电后出现一份读不出来的账"。

## 3. 运行时 / 网关 / 执行层

### 3.1 `runtime/`：沙箱、容量、路径

| 文件 | 职责 | 关键设计 |
| --- | --- | --- |
| `runtime/sandbox.py`（1347 行） | bwrap 沙箱 | 只读根、仅工作区可写、`.git` 只读、清环境、密钥路径遮罩、默认无网 |
| `runtime/capacity.py`（1231 行） | 统一并发准入 | `system_slots()` 三层共用一个判定；租约目录 + 续租 + 优先级等待队列 |
| `runtime/admission.py` | 会话峰值实测 | 记录 VmHWM 的 EMA，作为 `session_mb` 自动值 |
| `runtime/paths.py` | 路径唯一推导 | 认 `AGENT_STACK_ROOT/HOME/TOPICS/LIFE_DIR`，安装布局双路 |
| `runtime/ast_executor.py`（1866 行） | AST 安全求值/回退 | 不执行任意代码的受控表达式执行 |
| `runtime/liveness.py` | 会话/进程判活 | 租约过期与 PID 存活判定 |
| `runtime/platform_resources.py` | 跨平台内存/CPU 读数 | Linux `/proc`、macOS/Windows 分支 |

`system_slots` 的规则（`runtime/capacity.py:492` 起）：槽总量 = min(设计上限 = `concurrency.system_budget_mb / session_mb`, 硬件额度)；已满 → 0；MemAvailable ≤300MB → 0；API 饱和 → 0；CPU ≥90% 且已有活跃 → 0；否则返回 `min(请求, 剩余)`。注释明确"只有当前一个活跃会话都没有时才允许起 1 个探活，避免永久停摆"。

### 3.2 `gateways/`：模型供给、外部接入、消息

- `gateways/model/policy.py`（1785 行）：按 kind 排行、家族排除、策略选择；`rateplan.py`（1060 行）：额度/限速/冷却；`supply.py`：免费池探活与供给自优化；`usage.py`：调用账本/计量；`providers.py`：provider 注册表。
- `gateways/external/intake.py`：外部提交、幂等、`request_id`/`reply_to`；`api.py`：状态/Topic/Quad 树/回执/提交（9 个外部工具）；`triggers.py`（2052 行）、`a2a_client.py`（1189 行）。
- `gateways/message/queue.py`：agent 间消息队列；`gateways/mcp.py`（1136 行）：MCP 客户端/工具。

### 3.3 `agents/`：角色不知流程，壳决定谁执行

`agents/shell.py` 的模块 docstring 定义了壳契约：`resolve(role) -> ShellDecision(kind, driver, meta)`，`kind="cli"` 是默认 CLI 后端，`kind="driver"` 是外部 agent/API。壳内可换的东西来自 `config/agents.json` 的 `type: "shell"` 条目：

```python
def load_agents_config(cfg: dict | None = None) -> dict:
    """读 agents 配置并校验 schema_version。"""
    if cfg is None:
        cfg = DRIVERS.config()
    if not isinstance(cfg, dict):
        raise DRIVERS.DriverConfigError("agents 配置必须是对象")
    version = cfg.get("schema_version", AGENTS_SCHEMA_VERSION)
    if isinstance(version, bool) or not isinstance(version, int) or version < 1:
        raise DRIVERS.DriverConfigError(...)
    if version > AGENTS_SCHEMA_VERSION:
        raise DRIVERS.DriverConfigError(
            f"config/agents.json schema_version={version} 高于本版"
            f"支持的 {AGENTS_SCHEMA_VERSION}：拒绝按旧语义猜新格式，"
            "请升级 agent-stack 后再跑")
    return cfg
```

`resolve()`（`:146`）按"Unit 指定 > 角色 > `fallbacks` > 默认"路由；指定者未声明且无 fallback 时 fail-closed 点名，绝不静默换人；有 fallback 时显式降级并记 `meta.degraded=True` 与 `tried` 链进转录。

角色文件：`explorer / planner / executor / assembler` 是可派工作流角色（`flow/roles.py::_RUNNABLE`）；`checker` 由控制面调用；`manager` 做巡检/提议；`handoff` 是程序化交接机制；`scribe` 已并入 assembler。流程里不出现 `if role == ...`——"谁来做"是数据字段。

驱动：`agents/drivers/{cli,http,mailbox,api_agent,transport,orca}.py`，统一 `Driver.run(RunRequest) -> RunResult`。

### 3.4 `ops/`：判定与审计

| 文件 | 职责 |
| --- | --- |
| `ops/checker.py`（1151 行） | 检查者调用、`model_family` 家族判定、独立审查 |
| `ops/engine.py`（837 行） | 唯一 driver 租约（`bin/agent-stack` 只问不判） |
| `ops/hygiene.py`（294 行） | 工作区卫生：逐字重复/死代码/硬编码/文档健康 |
| `ops/docscheck.py` | 文档↔CLI 一致、路径存在、过期候选、孤儿文档 |
| `ops/privacy.py` | 发布前密钥/个人信息扫描 |
| `ops/{dispatch,ledger_rotate,loopd,manager,reviewlog,verdicts}.py` | 派发/账本轮转/常驻壳/管理/评审账/结论 |

## 4. 控制面：`flow/` 与 `store/`

### 4.1 模块分工（域视角，`src/agent_stack/flow/README.md`）

| 域 | 文件 | 职责 |
| --- | --- | --- |
| Quad 引擎 | `quad_runner.py`(5598)、`quad_context.py`、`quad_schedule.py`、`quad_decomposition.py`、`quad_delegation.py`、`quad_contracts.py`、`quad_governance.py`、`quad_escalation.py`、`quad_intervention.py`、`quad_rework.py`、`quad_artifacts.py`、`quad_handoff.py` | 单步循环、C1–F1、拆分/委派、契约 CR、树外治理、升级/干预/打回、工件检索、typed handoff |
| 计划与质量 | `planner_evidence.py`、`planner_investigation.py`、`budget_envelope.py`、`context_budget.py`、`plan_check.py`、`plan_scoring.py`、`review_loop.py`、`merged_verify.py`、`final_review.py`、`final_verify.py`、`delivery_standard.py` | 证据包/调查、预算信封、上下文装配、计划闸、复核/复验/终审、交付评分卡 |
| 执行与工作区 | `unit_tasks.py`、`workspace.py`、`unit_aggregation.py`、`unit_acceptance.py`、`blackboard.py`、`cancel_queue.py`、`slots.py`、`budget.py` | task DAG、项目级工作区/合并、聚合/验收、黑板 WAL、取消队列、槽位/预算 |
| 入口与路由 | `intake.py`、`task_brief.py`、`tier.py`、`engine_router.py`、`runner.py`、`roles.py`、`autonomy.py`、`autonomy_roles.py` | 统一入口/任务书/分级/路由/推进器/角色表/自主双角色 |
| 交付 | `deliverables.py`、`delivery_dispatch.py`、`delivery_gate.py` | 交付收集/投递/交付闸 |
| 测量与校准 | `attempt_ledger.py`、`attempt_strategy.py`、`calibration.py`、`progress_ledger.py`、`quad_bench.py`、`capability_report.py` | 尝试账本/策略阶梯/校准/进展/基准/能力报告 |
| 兼容旧链 | `workstream.py`、`runner.py` 旧路径、`escalation.py`、`intervention.py` | 只修兼容，不扩散新功能 |

### 4.2 `store/`：持久化与并发

| 文件 | 职责 | 关键实现 |
| --- | --- | --- |
| `store/quad.py`（1575 行） | Unit 持久化、CAS、子节点、依赖校验、调度就绪 | `transition`(287)、`_cas_many`(632)、`create_children`(1083) |
| `store/topic.py`（928 行） | Topic 元数据/事件/相位/租约 | — |
| `store/delivery_outbox.py`（731 行） | 回执幂等/租约/退避/确认 | `enqueue`(263)、`claim`(496)、`release_claim`(549) |
| `store/transcripts.py` | 与运行时无关的转录/产物捕获/脱敏 | `redact`(88)、`_sensitive_path`(140)、0600 副本 |
| `store/jsonio.py` | 原子 JSON/文本 | `atomic_text`、`atomic_json` |
| `store/{handoff,external_requests,outbox,session_items}.py` | 交接/外部请求/出站/会话条目 | — |

`_cas_many` 的"先全体校验/预构造/序列化，再提交，失败逆序回滚"：

```python
with self._locked():
    recs = {uid: self.load(uid) for uid in sorted(ids)}
    for uid, rec in recs.items():
        if rec.rev != int(expected_revs[uid]):
            raise RuntimeError(
                f"Unit CAS 冲突：{uid} expected rev={expected_revs[uid]} actual={rec.rev}")
        ...
    # 所有构造/序列化在任何写入之前完成：坏数据零副作用。
    prepared: list[tuple[Path, bytes | None, bytes, QuadUnit]] = []
    for uid, rec in recs.items():
        ...
        stamped = SERDE.stamp_record(UNIT_RECORD, fresh.to_dict(), where=str(path))
        new = (json.dumps(stamped, ensure_ascii=False, sort_keys=True, indent=2)
               + "\n").encode("utf-8")
        prepared.append((path, old, new, fresh))
    committed = []
    try:
        for path, old, new, _fresh in prepared:
            self._atomic_raw(path, new)
            committed.append((path, old))
    except Exception:
        for path, old in reversed(committed):
            ...  # 补偿回滚
        raise
```

### 4.3 闸门体系（`flow/quad_runner.py`）

| 闸 | 位置/职责 | 判什么 |
| --- | --- | --- |
| C1 微观计划 | `_micro_planning`(1760) + `flow/plan_check.py` | 任务 purpose/deliverable、未知项落 explorer、依赖/环预检、验收双轨（`verify_commands` 或结构化 `rubric`） |
| C2 探索 | `_check` 的 C2 分支 | 只判前期探索；无探索任务则跳过 |
| E1 执行 | `_check` 的 E1 分支 | 执行产物/客观 verify；`direct` 跳过模型审查但保留 `verify_commands`，rubric-only 自动升 `standard` |
| C3 聚合 | `_check` 的 C3 分支 | 父级整合真实子交付；单任务且客观验收通过可跳过冗余组装审查 |
| C4 宏观决策 | `_check` 的 C4 分支 + `flow/quad_decomposition.py` | 继续拆/转执行/收尾；children + aspects 覆盖矩阵、无孤儿分支、验收责任方 |
| F1 终审 | `flow/final_review.py` + `delivery_standard.py::evaluate` | 根节点交付前唯一一次独立终审；确定性评分卡必需项未过直接打回 |
| 独立检查者 | `_dispatch_checker`(1105)、`:1223-1252` | 跨模型家族盲审；单家族标 `family_degraded` 并抬高置信/证据阈值 |

检查者独立性片段（`flow/quad_runner.py:1223` 起）：

```python
single_family = len(families) == 1
if require_independent is not None:
    want_independent = bool(require_independent)
elif ...:
    ...
family_degraded = bool(want_independent and single_family)
independent = want_independent and not family_degraded
confidence_threshold = 0.75 if family_degraded else 0.5
evidence_threshold = (0.75 if family_degraded ...)
...
if family_degraded:
    ... "event": "unit.checker.family_degraded", "gate": label ...
```

### 4.4 工作区与合并（`flow/workspace.py`）

- 一个 Topic 一个项目级工作区 `<topics>/<topic>/workspace`；同阶段无依赖 task 默认并行，写集降级为软分工建议，并行波内用轻量临时 worktree/分支乐观并发。
- 隔离改动验绿才合入共享主线：`merge_isolated_branch`(1242) 先 `frozen_hit(changed)` 检查冻结区，再 `git merge --no-ff`；冲突默认 `merge --abort` 保持主线干净，`leave_conflicts=True` 时保留冲突交汇总 Agent 解决（`finish_conflict_resolution`）。
- 合并失败/验证失败回滚到 pre-merge HEAD。

### 4.5 交付收口（`flow/deliverables.py`、`flow/delivery_standard.py`、`store/delivery_outbox.py`）

- `deliverables.collect`(276)：从各 Unit `phase3_aggregated/manifest.json` 收产物到 `files/units/<unit_id>/...`，写 `RESULT.md` / `BRIEF.md` / `delivery_scorecard.json` / `manifest.json`，落 `~/deliverables/<topic>/`。
- `delivery_standard.evaluate`(383)：三件事同时成立——交付物真实存在且 sha256/bytes 与磁盘一致；报告含 结论/交付物/验证/限制 四节（限制不能为空）；有运行级验收信号。判不了写 `not_evaluated`，不冒充 ready。
- `delivery_outbox.enqueue`(263)：`delivery_id(topic, idempotency_key or request_id, outcome)` 做幂等键；`claim`(496) 发租约 token，`_lease_ok`(541) 用 `hmac.compare_digest` + `until_ts` 校验；失败 `release_claim` 退回。

## 5. 结合机制：层与层怎么连起来

| 结合点 | 声明在哪 | 解析/组合在哪 | 绑定/执行在哪 |
| --- | --- | --- | --- |
| 端口实现选择 | `ports/*` Protocol | `wiring.py::build`(61) | `wiring.install`(80) 调各端口 `set_default`；入口进程启动调一次 |
| 执行壳/驱动 | `config/agents.example.json` 的 `type: shell/driver` | `agents/shell.py::resolve`(146) + `agents/registry.py::route` | `agents/session.py` 调 `shell.resolve` 后执行 `Driver.run` |
| 角色注册 | `flow/roles.py::_RUNNABLE` | 流程按角色名取适配器 | `agents/<role>.py` |
| 冻结区 | `config/frozen.json`（46 条 glob） | `flow/workspace.py::frozen_hit` | 提交/合并前拦截 |
| 模型供给 | `config/{models,providers,rateplan,limits}.json` | `gateways/model/policy.py`、`limits.py` | `agents/session.py` 经 gateway 调用并记账 |
| 配置旋钮 | `limits.py` 合法域 + `config/limits.json` 值 | `apps/config_cli.py`（show/explain/profile/validate） | 各模块读 `config.py`/`limits.py` |
| 文档/卫生/隐私闸 | `ops/docscheck.py`/`hygiene.py`/`privacy.py` | 薄壳 `scripts/*` 转发 | CI 与终审材料 |

`wiring.py` 的约束写在 docstring 里："领域模块不许 import 这个文件。它只在进程入口（conductor / supervisor / 命令行工具）调用"。

## 6. 一次任务的数据流（从提交到交付）

```
① 提交         scripts/flow.py submit → flow/intake.py
                 · 打标签/优先级/复杂度闸
                 · flow/task_brief.py 确定性生成 brief.json/BRIEF.md
② 建树         store/topic.py 落 Topic；store/quad.py 建根 Unit
                 · engine_version=quad_step_v1，unit_kind=container
                 · 工作区 <topics>/<topic>/workspace
③ 规划         flow/quad_runner.py 取 ready Unit → MICRO_PLANNING
                 · flow/planner_evidence.py::evidence_pack(workspace, siblings, failures)
                 · flow/planner_investigation.py 只读调查（≤2 轮，有界）
                 · flow/plan_check.py 确定性计划闸 + C1 评审
④ 探索         EXPLORING → C2（无探索任务则跳过）
⑤ 聚合         AGGREGATING → C3
⑥ 决策         MACRO_PLANNING → C4（flow/quad_decomposition.py 结构闸）
                 ├─ 拆：store/quad.py::create_children（环/祖先/退役 fail-closed）
                 │      父级 WAITING_CHILDREN，子 Unit 递归
                 └─ 执行：flow/unit_tasks.py task DAG
⑦ 执行         agents/session.py → agents/shell.py::resolve
                 → drivers(cli/http/mailbox/api) → 沙箱命令
                 → 客观 verify（runtime/sandbox.py）
                 → E1 独立检查者（ops/checker.py；跨家族盲审）
                 → flow/workspace.py 隔离分支验绿合并
⑧ 回传         子交付写入 forward_out/reverse_out；父级读真实产物再整合
⑨ 终审         根节点 F1（flow/final_review.py）
                 → flow/delivery_standard.py::evaluate 确定性评分卡
⑩ 交付         flow/deliverables.py::collect → ~/deliverables/<topic>/
                 → flow/delivery_dispatch.py → store/delivery_outbox.py
                 → 幂等回执/租约/退避/确认
```

可扩展挂载点：新来源接 `flow/intake.py` 或 `gateways/external/intake.py`；新闸门加在 `flow/quad_runner.py::_check` + `contracts/unit.py` 转移表；新后端加 `agents/drivers/<name>.py`；新投递渠道接 outbox 行。

## 7. 校验与守护体系（多层）

| 层 | 守什么 | 载体 |
| --- | --- | --- |
| L1 语法/静态 | 语法、未定义名、吞异常未注解、逐字重复函数 | `scripts/lint.py`（symtable + ast，零依赖） |
| L2 分层 | 依赖只能向下、入口/角色覆盖 | `scripts/arch-map.py --check`、`tests/test-architecture.py`（A1–A15） |
| L3 数据契约 | Unit/Topic/spec/port 字段与转移合法性 | `contracts/*`、`store/quad.py::_validate_unit`、`ALLOWED_TRANSITIONS` |
| L4 状态并发 | CAS rev、批量回滚、锁内读改写 | `store/quad.py::_cas_many`、`ports/state.py::update_lines` |
| L5 计划/拆分结构 | 未知项落 explorer、purpose/deliverable、依赖环、aspects 覆盖矩阵 | `flow/plan_check.py`、`flow/quad_decomposition.py` |
| L6 执行验收 | 客观 verify（沙箱）→ E1 检查者（跨家族盲审） | `runtime/sandbox.py`、`flow/quad_runner.py::_check`、`ops/checker.py` |
| L7 合并守卫 | 冻结区拦截、验绿合并、冲突不污染主线 | `flow/workspace.py::frozen_hit/merge_isolated_branch` |
| L8 交付评分 | 产物 sha256/bytes、报告四节、验收信号；必需项未过打回 F1 | `flow/delivery_standard.py::evaluate` |
| L9 回执幂等 | 幂等键、租约 token、退避、确认 | `store/delivery_outbox.py` |
| L10 文档/卫生/隐私 | 文档↔CLI/路径、过期候选、密钥/个人信息、死代码/重复/硬编码 | `ops/docscheck.py`、`ops/hygiene.py`、`ops/privacy.py` |
| L11 架构纪律回归 | 单测清单一致（A14）、不测替身（A13）、文档链接（A15） | `tests/test-architecture.py` |
| L12 CI | 三平台矩阵 + 全量回归 + 全部静态闸门 | `.github/workflows/ci.yml` |

实测（2026-12-26）：`lint.py` 通过；`arch-map.py --check` 0 项失败；`test-architecture.py` 40/40；`docscheck.py` 通过；`entrypoint-check.py` 通过；`privacy-scan.py` 828 跟踪文件 0 命中；`hygiene.py --summary` 死代码 0 / 样式重合 0 / 文档失效 0 / 孤儿文档 0 / 文档过期候选 10。

## 8. 架构评估

### 优势

1. **依赖方向可机器验证，不靠自觉**。`arch-map.py` 与 `test-architecture.py` 用 AST 检查 import 方向；新增文件放错层直接红，架构不会随迭代腐烂（实测 40/40）。
2. **写入可信链完整**：从 `ports/state.py` 原子写到 `store/quad.py::_cas_many` 补偿回滚，再到 `store/jsonio.py` 统一原语——掉电/并发/半提交三类事故都有确定性防线（代码注释直接记录了事故史与修复原因）。
3. **生产与判断分离是结构性的**：检查者由控制面 `_dispatch_checker` 调用，跨家族盲审 + `family_degraded` 显式降级；交付由 `delivery_standard.py` 确定性评分卡裁决，模型自述不构成证据。
4. **可演化性有接口预留**：`contracts` 数据形状 + `ports` Protocol + `wiring` 组合根 + `agents/drivers` 注册 + `flow/roles.py` 角色表，换后端/加角色/加存储不需要改流程。
5. **失败被显式建模**：`partial_delivery`、`replaces_unit_id`、`family_degraded`、`not_evaluated`、`NO_CHANGE:` 都是合法状态；读不到的数写 `null` 不写 `0`。
6. **审计与可解释性**：转录（脱敏、0600、sha256）、尝试账本、评审账、交付 manifest、事件点分命名，任何结论可回溯到文件/证据。

### 代价

1. **巨型文件与认知成本**：`swarm_doctor.py` 7023 行、`quad_runner.py` 5598 行、`console.js` 7263 行、`life.py` 4646 行。新读者必须按域地图读，改动回归面大；`docs/ARCHITECTURE-MAP.md` §8 的 `flow/` 拆域计划尚未执行。
2. **零依赖换来重复造轮子**：自己写 `lint.py`（symtable）、`jsonio`、文件锁、HTTP 服务、FTS 封装；每个都要自己维护边界与测试，`scripts/lint.py` 的规则演进本身也是成本。
3. **冻结区与文档同步成本**：46 条冻结 glob 意味着大量关键改动必须人工；文档 33 篇 + 5 ADR + CHANGELOG，行为变更要同步多处，`hygiene` 已报 10 篇"可能过期"。
4. **平台差异显式降级导致"本地全绿≠全平台覆盖"**：macOS/Windows 上 bwrap/`ps`/外部 Hermes 相关测试跳过；必须依赖 CI 三平台矩阵，而 `STATUS_ZH.md` 明确不代宣称 CI 绿。
5. **协调成本与真实收益未完全证明**：`eval/` 只有 fake pilot；`README` 与 `STATUS_ZH.md` 都承认"真实 agent 同预算 pilot / magpie 实机联调"尚未完成，能力上限结论仍待实机数据校准。
6. **多入口与薄壳双份**：`scripts/*` 110 个脚本 + `bin/agent-stack` bash 门面 + `apps/config_cli.py`；`docscheck` 只查 CLI 子命令/选项，脚本间语义漂移仍需人工审。

## 9. 结论

agent-stack 的架构可以概括为**"一层可信写入链 + 一条递归状态机 + 一组确定性闸门 + 一个组合根"**：

- 基础层（`contracts`/`ports`/`store/jsonio`）只懂机制不懂业务，把 IO、原子写、数据形状钉死；
- 运行时/网关/执行层（`runtime`/`gateways`/`agents`）把沙箱、容量、模型供给、执行壳做成可替换端口；
- 控制面（`flow`/`store`/`ops`）用九态状态机 + CAS + C1–F1 闸门 + 独立检查者 + 确定性评分卡把"模型产出"收敛成"可审计交付"；
- 全部依赖方向由 AST 闸门强制，全部关键路径由冻结区保护，全部结论有文件/证据可查。

它最值得复用的不是某个算法，而是这套**"程序落权、证据先行、失败显式、可机器验证"**的结构纪律——这也是它面向 4GB 设备、零运行期依赖、跨平台仍能保持可审计性的根本原因。
