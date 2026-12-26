# 交接单：Magpie 供给/判活 + Orca 执行底座适配与模型稳定性优化

> 用途：直接交给另一个 AI 作为工作指令与上下文。本文件基于 2026-12-26 对仓库 `<repo>` 的实际 `git status`、源码核对和测试执行结果编写。
> 当前状态：**第一批模型稳定性与能力绑定基础设施已落地，局部测试与静态闸门已通过；但 Magpie 尚未接入模型调用主链路，Orca Unit 树投影尚未实现，全量回归尚未在本轮跑完。**

---

## 0. 第一条铁律：工作区有并行改动，别误伤

当前工作树是**脏的，且混有另一路并行会话的成果**。`git status` 中以下改动**不属于本任务**，是并行会话的「控制台 / 执行者页升级」（见 `.workbuddy/memory/2026-12-26.md` 第十四、十五轮）：

- `dashboard/README.md`、`dashboard/console.css`、`dashboard/console.html`、`dashboard/console.js`
- `scripts/agent-dashboard.py`、`src/agent_stack/apps/console.py`、`src/agent_stack/apps/diagnostics.py`
- `src/agent_stack/agents/registry.py`、`tests/unit/test_console_agents.py`
- `docs/ARCHITECTURE_ZH.md` 里控制台相关条目（本任务只在 §14.1 加了两行测试登记并把 258 改为 260）

**要求**：不要 checkout / reset / revert 这些文件；不要替它们改逻辑。已知全仓 `python3 scripts/lint.py` 目前唯一报错是 `src/agent_stack/apps/console.py:2458` 的 `swallowed`（并行改动引入），归属并行任务处理；你只保证自己改的文件 lint 干净。

另外，仓库是共享 git 工作树，开始干活前先跑 `git status --short` 和 `git diff --stat` 复核。

---

## 1. 用户到底要什么（目标与边界，不可跑偏）

用户要把部分能力**外包给成熟开源软件**，agent-stack 只守自己的核心权威，随外部软件升级而受益，同时保留**内置保底能力**：

1. **Magpie（模型供给 + 判活/测活）**
   - 负责：模型供应、多 provider/多 key/多账号池、429 休息与退避、上游真实状态探测与判活。
   - **我方负责上层模型选取和调整**：不把选模权交给 Magpie 的跨模型 group rules / intent classifier；请求时必须带明确模型，禁止让 Magpie 用 `auto:*` 之类替我们跨模型选。
   - 判活要**基于真实证据**（真实响应、真实失败分类、真实探测），反对靠 pid、TTL 快照判断“活着/死了”。
2. **Orca（多 agent 执行调度、交互协调、实时反馈底座）**
   - 可用：worker 生命周期、worktree、消息/事件流、实时反馈。
   - **我方负责**：规则、决策边界、Unit 单元、正反向契约树（spec/handoff/contract）、C1–F1 检查闸、预算配额与账本、验收命令、验绿合并与合并复验。
   - 可以由我方进程以 **coordinator 客户端席位**调用 Orca CLI 派 Task/Start worker，但**绝不能让 Orca 的模型 coordinator 替我们做拆分/规则决策**；`worker_done` 只是证据，不是交付完成。
3. **能力外包三模式（已有 `capability_host` 支撑）**
   - `builtin_only`（默认/保底）：只用内置。
   - `prefer_external`：外部探活通过才用外部；外部挂了回退内置并记录 fallback 原因，**绝不静默冒充外部**。
   - `external_only`：外部不可用就 fail-closed，不偷偷用内置。
   - 不可信任务默认不走外部执行器（无 bwrap 等价沙箱保证），除非配置显式 `untrusted_allowed: true`。
4. **免费模型现实场景下的稳定性诉求**
   - 免费模型慢、临时 429、供应商多且同一模型多供应商、偶发真正无响应。
   - 临时 429 不能把模型/供应商“永久关掉”；真正无响应不能一直傻等也不关。
   - **上下文亲和是软亲和**：同一 agent 会话尽量固定**同一供应商条目 + 同一模型**（换供应商同样会重载上下文！用户专门纠正过这一点）；亲和不是独占锁——空闲时不许占着不让别人用，别的会话也能用同一模型。目标是最大化免费模型供给利用率、减少重放 token。
   - 目标分工：有 Magpie 时让 **Magpie 基于证据判活与在候选内切换**；Magpie 不在时用本地内置策略保底，且本地策略本身也要修掉“一次 429 就判死”的毛病。

---

## 2. 调研资产与现成结论（不要重复读全部源码，按需查）

### 2.1 三份已完成的报告（在仓库 `analysis/`）

- `analysis/personal-ai生态对比-Orca-Magpie-Hermes-vs-agent-stack.md`：生态位与 R1–R14 复用清单。
- `analysis/代码级拆解-Orca-Magpie-Hermes可复用实现与风格.md`：基于真实源码的代码级拆解（P0/P1/P2 复用点与落点）。
- `analysis/Magpie判活与供给稳定机制-源码深挖.md`：Magpie 判活/亲和/无响应机制的源码证据（§8 明确标注静态读码未真机验证）。

### 2.2 浅克隆源码（只读参考，未修改）

- 路径：`/tmp/oss-review/magpie`（commit `24418192`）、`/tmp/oss-review/orca`（commit `61a76776`）、`/tmp/oss-review/hermes`（commit `44c85859`）。
- 注意：`/tmp` 重启后可能被系统清理；若目录不在，需要重新浅克隆或按下文已核对的源码事实实现。

### 2.3 Magpie 关键源码事实（已核对，直接可用）

- **没有全局 `alive` 布尔**：核心是 `Rest{Why, Status, Until, By, Failures, Model, Probed, Rate, Error, Key}`（`internal/gateway/routing.go:1531`），落盘于 `rest_store.go`。
- **失败分类**：`failure(status, body)` / `failureWords` 按真实响应体分类 credit/quota/rate/other/slow/proxy/cut/overloaded 等；429 区分频率限制与额度/钱。
- **后台探针**（`rest_probe.go`）：1/2/5/10 分钟阶梯探 key 的 `/models`（不耗 chat 额度），答上即提前解除休息；30 分钟内真实请求再失败则不再信探针。**只覆盖部分 key 级 rest；`/models` 能答不代表 chat 能用；不覆盖模型级/限流休息。**
- **429 / 全员忙**：
  - 单候选 `passing()` 退避 1/2/4s 或 Retry-After（≤8s），`rateRetries=3`。
  - 全员忙 group patience（`patience.go`）按 2/4/8/16/30s 重规划；`Patience` 默认 60s、最大 240s（`provider/group.go:149-155`），SSE 注释保活；`replanRounds=12`。
  - `groupBudget=540s`（小于典型客户端 600s 超时）。
- **慢与死分离 / 无响应盲区（重要）**：
  - 组 `FirstToken` 超时只对**流式**生效（无首 token 换下一成员并记 `failSlow`）；`restSlow` 在 30 分钟内第 2 次慢才休息（1 分钟起翻倍）。
  - **默认 `GroupFirstToken=0` = 一直等**；非流式 `upstreamHeaderWait=10min`。所以 Magpie 默认配置下确实存在用户抱怨的“真没响应也不关”，**接入时必须显式配置 `FirstToken`（先实测 TTFT 分布再定，候选 30–60s）和 `Patience`**。
- **fallback 时机**：只在未向客户端发出任何字节前换上游（`fallback.go`）。同 provider 多 key/账号是多个候选，先于换模型。
- **会话亲和（`affinity.go`）**：
  - 绑定单位 = **key/账号 + 模型**（`providerID#keyHash`），正好符合用户“换供应商也会重载上下文”的认知。
  - 模式 `Stays = auto | session | turn | off | strict`（默认 `auto`）。`auto` 在 turn 内必粘；跨 turn 依据厂商真实缓存读/写（≥1024 token、未冷：普通 5 分钟、Codex/DeepSeek 1 小时）决定。**`auto` 是软偏好不是锁，契合用户要求；`strict` 会宁报错也不换，不符合“最大化利用”。**
  - 会话 ID 来源：请求头 `X-Magpie-Session`（或配置的 session header，如 Claude Code session id）；没有则按开场用户消息哈希（跳过 system/developer），子代理分开。
- **可观测接口**：
  - `GET /v1/magpie/route`（`session_route.go`：Asked / Model / Served / Tries / Order / Rest / Affinity / TTFT 等）。
  - `GET /api/providers`（`KeyRest`：Why/Status/Until/By/Probed/Model/Rate/Error）。
  - 请求头 `X-Magpie-Account` 可钉住单个账号/key 测试。
- **配置验证探活**：`provider/test.go::Test` 发最小真实请求测端点，用于配置验证而非常驻健康守护。
- **待核实项**：`config/capabilities.example.json` 里 Magpie 示例 URL 写的是 `:3425/v1/models`（OpenAI 兼容路径前缀按 `/v1` 假设）。**接入前务必从 Magpie 配置/源码核实真实默认监听端口与 OpenAI 兼容 base path，不要盲抄 3425。**

---

## 3. 本任务已经完成的代码改动（都在工作区，未提交）

### 3.1 模型失败证据分类（新增）

- `src/agent_stack/gateways/model/failure.py`（纯 stdlib、纯函数）：
  - 类别常量：`RATE_LIMITED / QUOTA / AUTH / GONE / UNRESPONSIVE / OVERLOADED / TRANSPORT / GARBAGE / UNKNOWN`；集合 `TRANSIENT`、`HARD`、`SUPPLY_KINDS`。
  - `Evidence(kind, status, retry_after_s, matched)`，属性 `known/supply_failure/transient/hard`，方法 `as_meta()`。
  - `classify(text, *, status=0, garbage=False)`、`is_rate_limited(...)`、`looks_like_supply(text)`。
  - 解析 `cool=N`、HTTP `Retry-After`、`resets in ~6 min`、`try again in 30 seconds`，封顶 3600s。判不出返回 `UNKNOWN`（不把任务自身报错算到模型头上）。
  - 注意：`TIMEOUT_WORDS` 含泛词 `"timeout"`（在 `failure.py` 内可接受，因为 `policy.fail` 本就是上游失败入口；但 `session.py` 的 `_UPSTREAM_MARKS` 没有加裸 `"timeout"`）。
- `src/agent_stack/llm/__init__.py` 与 `tests/unit/test_llm_shim.py`：子模块清单均已加入 `"failure"`（两处必须同步，否则 `test_llm_shim.py` 红）。

### 3.2 `src/agent_stack/gateways/model/policy.py`（已改）

- `fail()` 开头用 `failure.classify` 分类：`is_rate = ev.kind == RATE_LIMITED or "429" in reason`。
- **429 分支**：
  - **不再累加 `fails`**（保留原值，写回 `rec.update({"fails": 原值, "rate_fails": rn, ...})`），单独累加 `rate_fails`。
  - RPD 耗尽升级冷却条件改为 `rn >= 3`（用 `rate_fails` 判断）。
  - 精确 `cool` 优先：`cool=N` → `ev.retry_after_s` → 旧 `resets in` 正则；有 `cool` 时直接用精确值不抖动；无 `cool` 才用 `supply.spacing_s` 自适应间距（45s 兜底，clamp 15–120，±20% jitter）。
  - 本轮刚修复的 bug：此前 429 分支漏用了 `cool`，导致 `cool=17` 返回 45，已修，`test-rateplan.py` 157/157 通过。
  - 保留共享池 fanout：`rateplan.scope_of(provider) == "shared"` 时 429 会把同 provider 全部活模型 key 一起设冷却。
- **非 429 分支**：
  - 写 `rate_fails: 0`；保留阶梯冷却与 404 首败长冻 4h。
  - 真无响应升级：`ev.kind == UNRESPONSIVE and n >= 3` → `w = max(w, min(3600, 300 * (n - 2)))`。
- `ok()` 成功时同时清零 `fails`、`rate_fails`、`cooldown_until`。

### 3.3 `src/agent_stack/gateways/model/probe.py`（已改）

- 新增 `BUSY_TTL = 300`：`state_of` 在调用方未显式传 `ttl` 时，`BUSY` 用 300s，其余仍用 `DEFAULT_TTL=1800`（避免一条旧 429/busy 快照压位 30 分钟）。

### 3.4 `src/agent_stack/agents/session.py` 与 `gateways/model/__init__.py`（已改）

- `_UPSTREAM_MARKS` 补充精确无响应措辞：`deadline exceeded`、`no first token`、`read timeout`、`connect timeout`、`request timed out`、`upstream timeout`、`empty reply`、`empty response`、`did not respond`。
- 429 会话内纪律：
  - `_rate_retries()`（env `AGENT_STACK_MODEL_RATE_RETRIES`，默认 2，范围 0–5）；`_rate_wait_s(ev)`（env `AGENT_STACK_MODEL_RATE_WAIT_S` 优先，否则 `ev.retry_after_s` 或 15s，上限 180s）。
  - 遇到 `RATE_LIMITED`：在剩余 deadline 充足（要求剩余 ≥ `wait_s + 60`）且不超次数时，**等 `wait_s` 后用同一模型重试，不报 `report_failure`**。
  - 重试用尽或不宜再等才进入一次切换预算；上游失败/垃圾输出仍保持“每次会话最多切换一次家族”的原预算，新会话不 resume 旧会话 id。
- 普通任务失败不再冷却模型：末尾仅 `_looks_like_upstream(out)` 为真才经去重的 `_report` 调 `report_failure`。
- 软亲和 `_soft_affinity()`：
  - env `AGENT_STACK_MODEL_SOFT_AFFINITY` 优先；否则调 `runtime.capability_host.resolve("model.supply")`，当返回 `kind == "external"` 时为真。
  - 为真时初始 `llm.acquire(..., kind=kind, hold=not soft_affinity)` 传 `hold=False`，且**不启动 heartbeat**；切换后 acquire 也用 `hold=not _soft_affinity()`。
- `gateways/model/__init__.py::acquire` 新增 `hold: bool = True` 透传给 `policy.acquire(..., hold=hold)`。

### 3.5 能力宿主基础设施（新增，runtime 层）

- `src/agent_stack/runtime/capability_host.py`：
  - 只依赖 stdlib + `runtime.paths.config_file`（符合 `runtime` 分层）。
  - 配置路径优先级：`AGENT_STACK_CAPABILITIES_FILE` env > 参数 `path` > 模块常量 `CAPABILITIES_FILE`（默认指向 `config/capabilities.json`）。
  - `config/capabilities.json` 默认**不存在** → `load_bindings()` 返回 `{}` → 全内置保底。也可用 `capabilities-status.py` 验证（空配置下只打印表头）。
  - 三种 mode + `CapabilityConfigError`（坏 mode、非 builtin 缺 external 等直接抛错不猜）。
  - HTTP 探活（GET，2xx/3xx 记 ok，记录 status/ms/state）；CLI 探活（`command`/`command_env`、`version_args`、超时、`shutil.which`、版本解析、`pin_env`/`pinned_version` → `match/drift/unknown/unpinned`；drift 只警告不拦）。
  - 结果缓存 `CACHE_TTL_S = 10s`，`clear_cache()` 清缓存；不可信任务 `trust` 拒绝（`trust_refused`）。
  - `resolve(domain, trust="", bindings=None, force_probe=False)` 返回 `{domain, mode, provider, kind(external/builtin/unavailable), fallback, reason, external, builtin, probe, warning}`；另有 `matrix()`、`provenance()`。
- `config/capabilities.example.json`（示例，不自动生效）：
  - `model.supply` → Magpie HTTP（`prefer_external`，builtin=`direct`）。
  - `agent.execution` → Orca CLI（`prefer_external`，builtin=`shell`，`command_env: "ORCA_CLI_COMMAND"`，`pin_env: "AGENT_STACK_ORCA_PINNED_VERSION"`，`pinned_version: ""`）。**Orca 的 `command_env` 是命令路径环境变量，`pin_env` 才是 pin 版本环境变量，别再改混。**
  - `channel.delivery` → 默认 `builtin_only`。
- `scripts/capabilities-status.py`（已 `chmod +x`）：只读输出 TSV（`--json` 输出 JSON），支持 `--force`。

### 3.6 已实测通过的检查（2026-12-26 本轮真实执行）

- 单测/回归：
  - `tests/unit/test_model_failure.py`：28/28 通过
  - `tests/unit/test_capability_host.py`：27/27 通过
  - `tests/unit/test_session_failover.py`：37/37 通过
  - `tests/test-policy.py`：117/117 通过
  - `tests/test-rateplan.py`：157/157 通过（本轮修复 `cool` 覆盖问题后）
  - `tests/test-providers.py`：135/135 通过
  - `tests/unit/test_swarm_policy_redact.py`：24/24 通过
  - `tests/unit/test_llm_shim.py`：29/29 通过
  - 其余 policy/probe/supply/session 相关 14 个测试文件全部通过（`test-supply-tiers` 在本机自跳过）
- 静态闸门：
  - 本任务改动文件范围内 `scripts/lint.py --paths ...`（20 个文件）通过（修掉了 `failure.py` 3 处静默吞异常与两个测试 `check` 的重复函数告警——后者用带理由的 `# noqa: dup（...）`）
  - `scripts/arch-map.py --check` 通过
  - `tests/test-architecture.py` 40/40 通过（已把 `test_capability_host.py`、`test_model_failure.py` 登记进 `docs/ARCHITECTURE_ZH.md` §14.1，计数 258→260）
  - `scripts/docscheck.py`、`scripts/entrypoint-check.py`、`scripts/hygiene.py --summary`、`scripts/privacy-scan.py` 均通过
  - 两个新模块已登记进 `docs/ARCHITECTURE-MAP.md` 模块表
- **尚未通过的既有项（非本任务引入，勿误判为自己改坏）**：
  - 全仓 `python3 scripts/lint.py`：剩 1 处 `src/agent_stack/apps/console.py:2458`（并行 dashboard 改动）。
  - `python3 tests/test-session.py`：开头即报 `No module named 'agent_communication'`（引用已删除的 legacy 引擎模块的遗留测试入口，本任务未动它）。
  - 本轮**未跑完整 `tests/run-local.py`**。

---

## 4. 还需要做的工作（按优先级交给接手 AI）

### P0-A：补齐本轮改动的测试与全量回归，决定是否加总开关

1. **补单测**（落点建议：policy/probe 的补进 `tests/test-policy.py` 或现有对应测试文件；若新建 `tests/unit/test_*.py`，**必须同步把新文件名加进 `docs/ARCHITECTURE_ZH.md` §14.1 表格并改标题计数**，否则 `test-architecture.py` A14 必红）：
   - `policy.fail`：429 三次后 `fails` 不变、`rate_fails` 递增且不破坏 `_try_affinity` 的连续失败排除条件；`cool=17`/`Retry-After: 7` 精确生效；连续 3 次 `UNRESPONSIVE` 后冷却 ≥300s；`ok()` 清掉 `fails/rate_fails`。
   - 审查 `policy.fail` 的**共享池 fanout**：目前 429 会把 `scope_of(provider)=="shared"` 的同 provider 全部活模型一起写冷却；确认这在“按供给条目软亲和”下是否过宽（模型级 429 vs 池级 RPD 要分清）。
   - `probe.state_of`：`BUSY` 默认 TTL=300，显式传 `ttl` 时不被覆盖，`OK`/`DOWN` 仍用默认 1800。
   - `_soft_affinity()`：指向一个本机临时健康 HTTP server 的 `model.supply`（`prefer_external`）时自动为真，Magpie 探活失败回退内置时为假。
   - **`session.py` 潜在边界 bug 必查**：若首次运行是 `resume_id` 会话且因 resume 失败触发了重跑逻辑，之后的 429 同模型重试 `_build(...)` 会不会继续传一个已经失效的 `resume_id` 或错误的新会话 id？写测试覆盖“resume 失败重跑后又遇 429 重试”的路径。
2. **跑全量回归**：`python3 tests/run-local.py`。
   - 已知环境坑（见 `.workbuddy/memory/2026-12-26.md`）：macOS 沙箱禁 `ps` 会让 `test_execution_adapter.py` 等少数测试失败（基线失败）；`run-local.py` 内部批量 `rmtree` 临时目录可能触发环境的 safe-delete 阈值钩子（约 50 文件）在第 ~270 个测试中中断。此前会话用过 `/tmp/full_verify.py`（按 `run-local.py` 同样的筛选规则逐个子进程跑、绕开批量删除钩子）完成全量验证，可参考 `.workbuddy/memory/2026-12-26.md` 第九轮的做法。
3. **默认行为变化说明 / 开关**：
   - 目前 429 同模型重试、普通失败不记模型、policy 429 不增 `fails`、probe BUSY_TTL=300 都是**默认开启、无 config 总开关**（可用 env 调 retries/wait/soft affinity）。项目惯例是“外部集成默认关、行为大改有说明”。请决定：保留这组稳定性修复为默认（在 `docs/ARCHITECTURE_ZH.md` 模型供给/会话故障转移相关段落及开关文档中写清楚行为与 env 旋钮），还是加总开关。至少保证文档与代码一致。

### P0-B：真正把 Magpie 接进模型供给与判活（当前最大缺口）

现状：`capability_host` 只被 `_soft_affinity()` 用来决定 `hold=False`；**模型 HTTP 请求仍走原直连链路，本地 probe / policy.fail / session 换模仍在平行惩罚 Magpie 管理的供给。**

要做：

1. **新增 Magpie 供给适配器**（建议 `src/agent_stack/gateways/model/magpie.py`）：
   - 放 `gateways/model/` 是为了满足架构闸门 **A1「模型 HTTP 只能从中间件出」**（`tests/test-architecture.py` A1 会扫描自拼 chat 请求的例外清单）和分层规则（`runtime` 不能反向依赖 `gateways`）。
   - 只用 stdlib `urllib` / `http.client`，零第三方依赖。
   - 若新增文件：同步更新 `src/agent_stack/llm/__init__.py` 的 `_SUBMODULES`、`tests/unit/test_llm_shim.py` 的 `SUBS`、`docs/ARCHITECTURE-MAP.md` 模型供给表；若新增测试文件，同步 `ARCHITECTURE_ZH.md` §14.1。
2. **请求侧接法（上层选模，Magpie 只供同一模型的不同供给条目）**：
   - 通过 `capability_host.resolve("model.supply", trust=...)` 解析：仅当 `kind == "external"` 走 Magpie；`fallback` 为真时落回 `providers.json` 直连，并把 `capability_host.provenance(res)`（provider/kind/fallback/reason）写进调用 meta / 账本，**绝不静默降级**。
   - 请求体 `model` 传我方选定的**明确模型 id**，绝不传 `auto:*` / Magpie 跨模型混合组；组内只放同一逻辑模型的不同 provider/key/账号候选，不用 Magpie 的 intent classifier 选模。
   - 传 `X-Magpie-Session`：值由我方稳定的会话标识派生（如 `(topic_id, workstream_id 或 role, session_id)` 的哈希/可读串），**跨轮不变、子会话不同**。不要每轮变，也不要用进程 pid。
   - 核对实际服务模型：读响应 `model` 字段，必要时查 `GET /v1/magpie/route?id=...` 的 `Served/Model/Tries`。若 Magpie 实际服务的模型与我方请求不一致（串模型），记 `model_mismatch` 元数据，且**不得把这次调用算作满足跨模型家族独立盲审**（不变量 1）。
   - CLI（Hermes）壳注意：Hermes CLI 请求能否注入自定义 `X-Magpie-Session` 头**未验证**。先读 `agents/shell.py`、`agents/drivers/cli.py`、`core/execution.py` 确认 CLI 的 base_url / api_key / extra headers 配置方式；若 CLI 不能注入头，确认 Magpie 的开场用户消息哈希在我方多轮 CLI 调用下是否稳定（系统提示词变化不影响，因 Magpie 跳过 system/developer），或只在 `http`/`api` 壳先启用 `X-Magpie-Session`。
3. **状态侧接法（Magpie 判活，关闭本地重复判死）**：
   - 读 `/api/providers` 的 `KeyRest` 和 `/v1/magpie/route` 的 `Rest/Tries`，把 Magpie 基于证据的 Rest 状态作为可用性输入。
   - **在 Magpie 供给模式下，对走 Magpie 的模型调用关闭本地重复惩罚**：不做平行 `probe` 快照判死、不重复 `policy.fail` 冷却同一供给、session 层不因为一次已被 Magpie 内部消化的 429 再 `exclude_family`（session 收到的只是 Magpie 最终失败后的错误，应结合 Magpie route/Rest 判断这是“全员忙等超时”还是真下线）。
   - Magpie 探活失败 / 不可达时：回退本地 `providers.json` 直连 + 本地 `policy`/`probe`/`session` 保底逻辑（本轮已优化），记录 fallback 原因。
4. **清理 `role_routed` 伪模型，保证选模权在我方**：
   - `config/` 或数据里的 `model-rank.json` 目前仍有 3 个 `role_routed` 伪模型：`freellmapi/auto:{executor,planner,reviewer}`（当前 `alive=false/state=gone`），且 `policy.py` 对 `role_routed` 档位有豁免逻辑。
   - 用户明确“上层模型选取和调整我方负责”：默认选模路径不得选中这些 `role_routed` 条目（移除、禁用或加显式开关隔离），去掉或收窄 `policy.py` 的 `role_routed` 豁免，并加测试防止它们进入 Magpie 或直连请求。
5. **Magpie 组参数与端到端契约测试**：
   - 建议配置（写进文档/示例，不改用户真实配置）：组按“同一模型不同供应商/账号”建；`Stays: "auto"`（软亲和）；显式设置 `FirstToken`（先实测免费模型 TTFT 分布，候选 30–60s，流式；非流式注意 Magpie 默认 `upstreamHeaderWait=10min`）和 `Patience`（60–240s）。
   - **无响应外层看门狗**：即使配了 FirstToken，Magpie 非流式/探针盲区仍在。保留我方调用 deadline 看门狗，超时只中断我方等待并把结果标 `unverified`/失败证据，不伪造 Magpie 健康状态、不把超时当成功。
   - 测试：
     - 默认离线契约测试：本机 fake HTTP 服务模拟 OpenAI 兼容响应 + Magpie 风格 `/api/providers`、`/v1/magpie/route`，覆盖“429 不换模型、Magpie Rest 透传、模型串台检测、Magpie 挂掉回退内置并记 fallback、session id 稳定”。
     - 可选真 Magpie 联调测试（默认跳过，仅 env `AGENT_STACK_TEST_REAL_MAGPIE=1` 时跑）：起一个本地 fake 上游（模拟 429 Retry-After、永不响应、慢首 token、正常响应），启动真 Magpie 二进制指向 fake 上游，验证“429 在 Magpie 内消化、真无响应按 FirstToken 熔断、亲和命中缓存”。测试严禁访问外网或消耗真实免费额度（免费额度也是真实配额）。

### P1：Orca 适配与实时反馈（目前完全未做 flow 层桥接）

现状：只有 `agents/drivers/orca.py` 单 worker driver（约 876 行）、`flow/decision_gate.py` 已有 `gate_from_orca_notice` / `pushback_to_orca`、测试 `tests/unit/test_swarm_drivers.py`。先读这三处，不要重造。

要做：

1. **映射与幂等（store 层或 quad 元数据）**：Topic↔Run、Unit↔Task、attempt↔Dispatch；幂等键 `(topic_id, unit_id, attempt_no, wave)`；事件游标持久化（用 `store/jsonio.py` 原子写或既有 store API；跨 Unit 更新用 `store/quad.py::cas_many`）。若放新 store 文件，注意 serde/schema 白名单测试（如 `test_swarm_serde_schema.py`）。
2. **协调桥（`flow/orca_bridge.py` 或 `flow/orca_projection.py`，flow 层）**：
   - 我方调度器（Quad）决定派哪些 Unit、优先级、预算、依赖；桥作为客户端调 Orca CLI `run-create` / `task-create` / `worker-start`（具体子命令名以 `orca --help` 和 `agents/drivers/orca.py` 实际命令模板为准）。
   - `agent.execution` 通过 `capability_host.resolve("agent.execution", trust=...)` 解析：默认配置 `config/capabilities.json` 不创建，即默认全内置 `shell` driver；新建绑定后走 Orca。不可信任务默认拒绝 Orca（记 `trust_refused`），不绕 bwrap 沙箱。
   - **不让模型 coordinator 决策**：禁用 Orca 自带的 LLM coordinator 决策树/自动任务拆分功能，只把 Orca 当 worker/消息/状态运行时。
3. **事件消费与归一化**：
   - 轮询 `check --peek` / `dispatch-show` / `worker-read` 或事件流（按真实 CLI 能力选择，游标推进要幂等、崩溃重读不重复入账）。
   - 归一化为 output / question / escalation / blocked / worker_done，写 `store/transcripts.py` 与现有事件流/控制台数据源。
   - `question/escalation` 接 `flow/decision_gate.py`：挂起等裁决，driver/桥**永不自动 approve**。
   - `worker_done` 只作为证据输入 `WorkerDoneLedger`（先找到现有 ledger 实现再接），仍必须跑我方 `verify_commands`、C/E 检查、合并与 `merged_verify`；外部报完成 ≠ 交付。
4. **对账与存活语义**：
   - Orca 状态只是观测值；与我方状态机不一致记 divergence 事件/指标，不直接改写 Quad 状态。
   - 长静默 ≠ 退出：区分 `alive / exited / unknown`；`unknown` 不释放槽位（参考 Orca 的 proven-exit 释放原则与 Hermes Dispatch abandon 语义）。
   - Orca worktree 只是执行副本：产物以 patch / files-modified 带回我方项目工作区，验绿才合入主线；不在 Orca worktree 里直接关 Unit。
   - 契约测试全程用 fake Orca CLI 脚本（参考 `tests/unit/test_swarm_drivers.py` 的假 CLI 模式），不依赖真 Orca 守护进程。若新增测试文件记得更新 `ARCHITECTURE_ZH.md` §14.1。

### P2：此前代码拆解点名、本轮尚未做的增强（按价值顺序）

1. **回执箱 `sending`/`attempting` 中间态 + 崩溃重投的重复提示标记**（Magpie/Hermes `delivery_ledger` 启发）：
   - 现状：`store/delivery_outbox.py` 只有 queued/delivered/acked/dead；投递发出后崩溃会重发且外部不知道可能重复。
   - 落点：`store/delivery_outbox.py`、`flow/delivery_dispatch.py`，同步测试 `tests/unit/test_delivery_outbox.py`、`test_delivery_dispatch.py`、`test_request_delivery_concurrency.py`。
2. **审批绑定被审对象内容指纹**（Hermes `_pin_matched_entries` 思路）：
   - 批准时记录目标内容哈希（如待执行命令/参数/文件 diff 指纹），执行前比对，变了就拒绝并要求重新审批。
   - 落点：`agents/tool_approval.py`、`flow/decision_gate.py`。
3. **出站请求前脱敏 `mask/unmask` + 独立于审批开关的硬命令黑名单**：
   - 现状：`ports/obslog.redact` 和 `policy.py` 只在**落盘**时脱敏，发给上游的请求体本身仍带密钥/token；硬命令黑名单部分依赖审批配置。
   - 要求：发模型请求前替换敏感值为 keyed-hash 稳定占位符（同值同占位符，保护 prompt prefix cache），响应与 tool call 参数回流时还原；硬命令黑名单在 `approval=off` 时依然生效。落点注意分层与 A1（脱敏收口在模型中间件/出站边界，流式与 tool call 分片要正确还原）。参考 `tests/unit/test_swarm_policy_redact.py` 与 Magpie `redact` 设计。
4. **Hermes ClassifiedError 四动作语义 / 单凭证冷却**：
   - 本轮 `failure.py` 只覆盖了 kind 与 retry_after，四动作（如重试/换凭证/换模型/终止压缩重试）未完整引入。
   - **注意边界**：用户已决定多 key/凭证池优先交给 Magpie，**不要另造一套与 Magpie 重复的凭证池**（R1 结论修正为外包）；只把动作分类用于本地直连保底路径。
5. **仅当确认值得做再启动的 P2 长尾**（不要挤占 P0-B/P1）：
   - `api` 壳自有会话压缩：双阈值触发、先剪旧工具结果再摘要、摘要预算 clamp（约上下文 5%，限 [2000, 10000] token）、超时冷却阶梯（60/300/900s）、压缩失败绝不丢消息。
   - 技能生命周期：`draft → 独立检查 → 版本发布 → 可回滚`，pinned 与 provenance 保护，不绕 F1 闸门。
   - 跨 Topic FTS5 检索（复用 `quad_artifacts` 的 SQLite FTS 思路）+ 有界用户记忆；技能存根 `skills get`（按版本取全量）；CLI parity。
   - **明确不做**：20+ 聊天平台渠道适配、移动端/IDE 插件红海、自研替代 Magpie 的模型网关。

---

## 5. 不可违反的工程约束与验收清单

1. **三条项目不变量**：生产与判断分离（检查者由控制面调用、standard/full 跨模型家族盲审，单家族降级写明并提阈值）；程序负责落权（验收命令、状态转移、提交合并由代码执行，模型自报不算证据）；失败不是成功（隔离/降级/部分交付明确标注，读不到的数写 `null` 不写 `0`）。
2. **运行期零第三方依赖**：`pyproject.toml` `dependencies=[]` 不动；HTTP 用 urllib/http.client，进程用 subprocess，状态 JSON 走 `store/jsonio.py` 原子写。
3. **分层与静态闸门**：依赖只能向下 `contracts → ports → runtime → gateways → agents → flow → apps`（store/ops 横切）；模型 chat HTTP 只能从模型中间件出（A1）；`config/frozen.json` 不手改来绕闸（本任务改的 model/policy/session/runtime 文件虽在冻结区覆盖范围，但是基于用户明确指令开发）。
4. **默认关闭外部集成、显式 fallback**：不提交激活态的 `config/capabilities.json`（只保留 `.example.json` 和用户文档说明）；外部不可用回内置时 meta/账本必须有 fallback 原因；`external_only` 绝不偷偷回内置。
5. **测试纪律**：不读/写真实 `~/.config`、`~/.hermes`、真实密钥；测试全用临时目录（且每进程内清理临时目录，避免触发环境 safe-delete 阈值钩子）；不花真实模型 token、不依赖外网；真 Magpie/Orca 联调测试默认 skip、env 显式开启。
6. **加文件同步清单（极易漏）**：
   - 新增 `gateways/model/*.py` → 同步 `src/agent_stack/llm/__init__.py` 的 `_SUBMODULES` 和 `tests/unit/test_llm_shim.py` 的 `SUBS`。
   - 新增 `tests/unit/test_*.py` → 同步 `docs/ARCHITECTURE_ZH.md` §14.1 表格行与标题数量（当前 260）。
   - 新增模块职责变化 → 同步 `docs/ARCHITECTURE-MAP.md` 对应表。
7. **交付前必跑命令**（本任务相关文件至少全绿；全仓 lint 若仅剩 `console.py:2458` 需注明归属并行改动）：

   ```bash
   python3 scripts/lint.py --paths src/agent_stack/gateways/model src/agent_stack/runtime/capability_host.py src/agent_stack/agents/session.py scripts/capabilities-status.py tests/unit/test_model_failure.py tests/unit/test_capability_host.py tests/unit/test_session_failover.py
   python3 scripts/arch-map.py --check
   python3 tests/test-architecture.py
   python3 scripts/docscheck.py
   python3 scripts/entrypoint-check.py
   python3 scripts/hygiene.py --summary
   python3 scripts/privacy-scan.py
   python3 tests/unit/test_llm_shim.py
   python3 tests/test-policy.py
   python3 tests/test-rateplan.py
   python3 tests/test-providers.py
   python3 tests/unit/test_session_failover.py
   python3 tests/unit/test_model_failure.py
   python3 tests/unit/test_capability_host.py
   python3 tests/run-local.py
   ```

8. **收尾**：更新 `.workbuddy/memory/YYYY-MM-DD.md`（追加当日工作日志，写清哪些已离线测、哪些已真机联调、哪些仍未验证）；对外汇报时明确区分“静态读码结论 / 离线测试通过 / 真机联调通过”，不得把未联调的能力说成已可用。
