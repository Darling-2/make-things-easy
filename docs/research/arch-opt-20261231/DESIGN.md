# 架构优化设计说明（基于 Archify Code Analysis 报告）

- 日期：2026-12-31
- 输入报告：`.archify/archify-delivery-20261231/04-code-analysis.html`（Archify Code Analysis，语言 py，543 个源文件）
- 基线版本：HEAD `407d8e8669460a90be230e0ae2fc3c5c6d9c439f`（含上一轮修复：error 1→0、循环 4 组→1 组、warning 46→39）
- 实施状态：**已实现并验证**（见 §7 实测结果；提交 `63fcad6` 与其后两个增量，未 push）
- 图证据：`05-target-architecture.html`（目标架构）、`06-optimization-plan.html`（实施波次），均通过 finalize 全部闸门（validate / deliver / check / browser-check）

---

## 1. 现状结论（与报告一致）

| 维度 | 报告数据 | 结论 |
|---|---|---|
| 总量 | 677 条发现：0 error / 39 warning / 638 info | 无错误级问题；39 条 warning 全部可按域收敛 |
| 循环依赖 | 仅剩 1 组：`runtime/sandbox_windows.py ↔ sandbox_windows_launch.py`（L940 延迟导入 launcher；L45 顶层导入常量） | 唯一残留的结构不变量风险，P0 |
| 集中度 | `src/agent_stack` 401 文件 / 177,543 行，占 80% | 共享内核式有意集中，不拆包，按子域治理 |
| 内部泄露 | info：5 个外部模块 1089 条 import 直达 156 个内部文件 | scripts/plugins/eval 等直达内部；随 P3 顺带收敛，不单独立项 |
| 复杂度 | 37 条 warning（阈值 info≥15/warning≥25 圈复杂度或嵌套≥5/6） | 按域分布见 §4，全部有明确落点 |
| info 638 条 | 多为 15–25 圈复杂度的维护信号 | 不单独清零，随各波热点顺带处理 |

复杂度 warning 域分布（37 条）：agents 6、apps 9、flow 9、runtime(sandbox_windows*) 5、scripts 6、store 1、gateways 1。

## 2. 目标架构（详见 05-target-architecture.html）

保持 `AGENTS.md` 与 `scripts/arch-map.py::LAYER_RANK` 锁定的分层不变：

```
contracts/ports(0) → runtime(0) → store(1) → gateways(2) → llm(3) → ops(4) → agents(5) → flow(6) → apps(7)
```

优化点在层内职责收敛，不改层间方向。三个子域（图中 region）：

1. **接入与服务面**：apps（console/cockpit/stack_cli）、ops（三平台用户服务）、gateways（agent-gateway :9300、出站 webhook）——所有对外 I/O 与人机界面。
2. **Quad 执行引擎**：flow（quad_runner/拆分/治理/预算）+ agents（shell/session/drivers）——主交付路径 `hermes→gateways→flow→agents→runtime`，图中 emphasis。
3. **共享内核（基础面）**：contracts/ports、runtime（三平台原生沙箱，fail-closed）、store（状态与转录）、llm（模型供给）。

职责划分原则：

- apps 只做「数据装配与渲染」，不再内嵌状态机判断（对应 P2 拆渲染器）。
- agents/drivers 只做「协议适配」，解析、前置校验、结果归并成具名 helper（对应 P1）。
- runtime 平台文件之间只允许向上引用共享叶模块，禁止横向互导（对应 P0 断环，把"层内无环"变成可被 arch-map 验证的约束）。
- store 只做「持久化与折叠」，live 状态判定按来源拆 helper（对应 P3）。
- 集中度（80%）按报告 supportedFixes 的第二条路径处理：列出变化原因并"accept with reason"——src/agent_stack 是有意设计的共享内核；扩展方案 = 新代码按层秩落位 + 子域 region 分组，而不是物理拆包。

## 3. 关键改动清单、优先级与预期影响

优先级依据：结构不变量 > 执行引擎主路径 > 高频人机界面 > 外围。默认 solo 顺序执行，波内多项拆分可并行。

### P0 · A1 断开最后一组循环（runtime）

- 改动：新增 `src/agent_stack/runtime/sandbox_winapi.py` 叶模块，承载 Windows 常量（CREATE_SUSPENDED、GRANT_ACCESS、JOB_OBJECT_* 等）与 ctypes 结构；`sandbox_windows.py` 与 `sandbox_windows_launch.py` 双双改为只向上引用该叶。
- 证据：sandbox_windows.py:940（probe 内延迟导入 launcher）、sandbox_windows_launch.py:45（顶层导入常量）。
- 预期影响：import-cycle warning 1→0，运行时加载顺序风险归零；`arch-map --check` 与 code-analysis 双重可验证。风险低：纯常量/结构下沉，无行为变化。
- 闸门：arch-map --check 0 项失败；code-analysis 复跑循环=0。

### P1 · A2 执行链路瘦身（agents，6 处）

- 改动：
  - `session.py`：`_build_session_env`(cc26) 抽环境装配 helper（平台差异/预算/沙箱三段）；`_run_inner`(cc25) 按准备/执行/回收分相。
  - `drivers/acp.py`：`run`(cc35)、`_result`(cc29) 抽协议解析与结果归并 helper。
  - `drivers/local.py`：`run_process`(cc33) 抽前置校验与流处理 helper。
  - `session_dispatch.py`：`_run_via_driver`(cc33) 抽驱动选择与 pre/post 钩子 helper。
- 预期影响：agents 域 6 条 warning 清零；Quad 主执行路径可测性提升（helper 可单测）。风险中：执行语义必须逐字节等价，靠既有 session/drivers 单测 + 新增负向测试兜底。
- 闸门：涉改模块单测绿 + 失败集合=基线。

### P2 · A3 呈现层拆渲染器（apps，9 处）

- 改动：`console_sessions._build_card`(cc42)、`live_agents`(cc38)、`cockpit._decision`(cc26)/`resume_task`(cc27)、`stack_cli._quad_row`(cc30)/`keys`(cc26)、`console_core.units._load`(cc28)、`needs_human._build_needs_human_item`(cc25)、`otel_pipeline.export_topic_on_close`(cc27) 各拆具名渲染/装配函数，状态判断与展示分离。
- 预期影响：apps 域 9 条 warning 清零；控制台卡片与 CLI 视图改动成本下降。风险低-中：纯展示重组，冒烟可覆盖。
- 闸门：dashboard :9200 冒烟 + `desktop/scripts/smoke.mjs`。

### P3 · A4–A7 外围收敛（flow 9 / store 1 / gateways 1 / scripts 6）

- A4 flow：`improvement.schedule_next`(cc28)/`tick`(cc29) 拆独立规划器；`agent_brief._parent_brief_lines`(cc28)、`prompt_pack._compact_shrink`(cc27)、`quad_contracts.finalize_contracts`(cc27)、`quad_rebuttal._record_rebuttals`(cc26)、`feedback_render.render_feedback`(cc25)、`field_guide._explorer_sources`(cc26)、`evolution_experiment.evaluate`(cc25) 抽 helper。
- A5 store：`session_live._live_info`(cc35) 按 watchdog/事件/汇报三类来源拆 helper，折叠与判定分离。
- A6 gateways：`outbound_webhook.dispatch_for_row`(cc25) 行级分发条件抽策略函数表。
- A7 scripts：`live-proof.cmd_pilot`(cc45)/`cmd_orca`(cc33)/`cmd_overlay`(cc28) 子命令改查表分发；`agent-dashboard._cockpit_action`(cc30) 动作表化；`arch-map.scan_cycles`(cc37)/`_imports_full`(嵌套6) 拆扫描步骤（闸门脚本自身保持可读）。
- 预期影响：剩余 17 条 warning 清零，总 warning 39→0；外围域变更风险与回归成本下降。风险低：多为 CLI/报表路径。
- 闸门：lint / arch-map / docscheck / privacy-scan / entrypoint-check + 全量 `run-local.py -j`。

### 长期 · A8 子域分组治理（不立波次）

- 改动：以 05 图三子域为准绳约束新模块落位；内部泄露（info）随触达文件的重构顺带收敛；冻结区与运行时事实照旧。
- 预期影响：集中度 warning 以"accept with reason"留档；新增代码不再加剧 hub 化。

## 4. 实施波次与验证闸门（详见 06-optimization-plan.html）

```
P0 断环 → 静态闸门(循环=0) → P1 执行链路 → 单测闸门 → P2 呈现层 → 冒烟闸门
       → P3 外围 → 全量回归(失败集合=基线) → 一批次一增量提交(不 push，人审放行)
       → 复跑 code-analysis 出收敛对比(warning 39→0 / 循环 0 / error 0)
```

- 每波失败就地回退该波改动，不带病前进；`agent-stack doctor` 核对 `running_stale`（部署≠生效）。
- 回归通过标准 = 失败集合与本机基线（362 通过 / 21 失败 / 4 跳过，Seatbelt 宿主限制）一致，不以形式全绿为目标。
- 新闸门一律配负向测试；单测清单与磁盘一致（AGENTS.md A13/A14）。

## 5. 与报告结论的一致性对照

| 报告 finding | 本方案条目 |
|---|---|
| COUP-c942f3c8dcea import-cycle（sandbox_windows ↔ launch） | A1 / P0 |
| COMP warning ×6（agents） | A2 / P1 |
| COMP warning ×9（apps） | A3 / P2 |
| COMP warning ×17（flow/store/gateways/scripts） | A4–A7 / P3 |
| COUP-4131c2bce5de concentration（80%） | §2 集中度治理 + A8（accept with reason） |
| COUP-633258c63643 internal-leak（info） | A8 随重构顺带收敛 |
| COMP info ×638 | 不单独清零，随各波热点顺带 |

## 6. 交付物

- `docs/research/arch-opt-20261231/DESIGN.md`（本文档）
- `.archify/archify-delivery-20261231/05-target-architecture.html`（目标架构图，finalize 闸门全过）
- `.archify/archify-delivery-20261231/06-optimization-plan.html`（实施波次图，finalize 闸门全过）
- 候选与收据：`.archify/arch-opt-target-20261231-2051/`、`.archify/arch-opt-plan-20261231-2051/`

> 边界说明：本设计与图均为静态分析结论，不证明运行时行为；图上标注的行号以 HEAD `407d8e8` 工作树为准。

---

## 7. 实测结果（已实现 / 已验证，2026-12-31 实施批次）

| 指标 | 实施前（04 报告，HEAD 407d8e8） | 实施后（07 报告） | 变化 |
|---|---|---|---|
| 总发现 | 677（0 error / 39 warning / 638 info） | 668（0 error / 4 warning / 664 info） | warning −35 |
| import-cycle | 1 组（sandbox_windows ↔ launch） | **0** | P0 完成 |
| 复杂度 warning | 37 | 3（全部来自并发会话未提交代码） | §3 计划内 34 处全部清零 |
| 集中度 | 80%（401 文件/177k 行） | 80%（有意设计，accept-with-reason） | 按报告第二条 supportedFixes 留档 |

提交（本地，未 push）：`refactor: 架构优化 P0-P3`（29 文件 +2063/−1312）→ `Windows 沙箱复杂度收尾`（+407/−301）→ `schedule_next 前置闸/覆盖闸抽 helper`。

**验证闸门输出**：lint 538 文件 0 命中；`arch-map --check` 0 项失败（循环=0）；test-architecture 64/0；docscheck / privacy-scan / entrypoint-check 过；`run-local.py -j8` **364 通过 / 21 失败 / 4 跳过，失败集合与本机基线完全一致**（21 项均为 Seatbelt 宿主限制等既有环境因素）。

**实施中的两处契约调整**（闸门驱动的偏离，均有闸门输出作证）：

1. 驾驶舱动作层没有留在 dashboard 脚本内拆 helper，而是整体上收为 `apps/cockpit_web.py`——`scripts/agent-dashboard.py` 已在 1498/1500 行上帝文件闸边缘，原地拆分必然越闸；上收后 dashboard 1418 行，且动作语义进入 apps 层（比设计稿更符合分层）。
2. `improvement.schedule_next` 的目标复杂度被并发的 RSI 会话新增「验证覆盖回退闸」顶回 cc40；在保留其语义与事件口径的前提下拆 `_schedule_skip_reason` / `_max_iter_result` / `_verification_regression_guard` 后清零。

**有意保留 / 遗留**：

- 集中度 warning：共享内核设计，见 §2。
- 并发会话未提交代码引入的 3 条复杂度 warning（`scripts/flow_methods.cmd_verify_skill`、`flow/lessons._validate`、`flow/verify_skill.prove_skill`）：非本批范围，留给对应批次收敛。

**新增/改动模块**：`runtime/sandbox_winapi.py`（新，Win 常量/共享纯函数叶）、`apps/cockpit_web.py`（新，驾驶舱动作层）、`runtime/sandbox_windows{,_launch}.py`、`agents/{session,session_dispatch}.py`、`agents/drivers/{acp,local}.py`、`apps/{cockpit,console_core,console_sessions,needs_human,otel_pipeline,stack_cli}.py`、`flow/{agent_brief,field_guide,prompt_pack,feedback_render,evolution_experiment,improvement,quad_contracts,quad_rebuttal}.py`、`gateways/external/outbound_webhook.py`、`store/session_live.py`、`scripts/{agent-dashboard,arch-map,live-proof}.py`、`tests/unit/test_cockpit.py`（契约随实现迁移）。

**交接快照（2026-12-31 21:58，当前工作树）**：本批提交范围内 warning=0、循环=0 维持不变；当前树复跑 671 条（0 error / 6 warning）——新增的复杂度 warning 全部落在另一会话**未提交的在途文件**（`flow/arena.py select`、`flow/quad_runner._run_arena_phase_task`、`flow/verify_skill.prove_skill`、`flow/lessons._validate`、`scripts/flow_methods.cmd_verify_skill`），随其批次收敛，本批不动在途代码。`.archify/archify-delivery-20261231/07-code-analysis-after.html` 已刷新为该交接快照。
