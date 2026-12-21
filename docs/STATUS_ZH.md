# 系统现状（STATUS）

> 快照日期：2026-12-22。基于当前代码核实，不抄旧文档。
> 分支状态：`main` = v6.80.1（PR #3 已合并，merge commit `a9ae742`，其上
> v6.80.1 修复批次 `bfa1b38`）；当前分支 `feat/v682-deep-optimization`
> 在 `origin/main` 之上领先 2 个本地提交（未 push、版本号仍 6.80.1，
> 未发版）：`b30759e` 配置路径/token 预算/字段保真单一事实源，
> `2f19802` scripts 预算/审计身份/动态路径/用量接缝。本快照另含
> 工作区未提交的 scripts 路径冻结收尾（见 §4.5）。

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
  `dependencies = []`）。`src/` 176 个 Python 文件、约 6.8 万行；
  `scripts/` 105 个脚本；`bin/agent-stack` 约 1990 行 bash 入口。

三条不变量：

1. **生产 / 判断分离**——执行者不能给自己判卷，checker 由控制面派发。
2. **程序拥有权威**——预算、深度、依赖、验收、合并全部 fail-closed。
3. **失败不是成功**——降级、部分交付、未验证都显式标注，不伪装。

## 2. 架构分层

依赖只能向下，由 `tests/test-architecture.py` 的 AST 检查和
`scripts/arch-map.py --check` 锁死（40/40 项架构检查）：

```
contracts → ports → runtime → gateways → agents → flow → apps
                         ↘ store（横切持久化，只被上层调用）
                         ↘ ops（横切治理/审计，不反向依赖 flow 业务）
```

| 层 | 职责 | 规模（文件/行） |
|---|---|---|
| `contracts/` | 零依赖数据形状：Unit 九态、typed spec/handoff/port、brief、proposal | 18 / ~4000 |
| `ports/` | IO 边界：exec、filelock、state、event、obslog、process、clock | 9 / ~1400 |
| `runtime/` | bwrap 沙箱、容量准入、liveness、路径推导 | 9 / ~3600 |
| `gateways/` | 模型供给（providers/policy/rateplan/external）、消息队列、外部接入、MCP client 与工具面 | 21 / ~8600 |
| `agents/` | 角色适配（explorer/planner/executor/assembler/checker/manager）、执行壳、驱动（CLI/HTTP/mailbox/API）、注册表发现 | 20 / ~5500 |
| `flow/` | 控制面主体：Quad 引擎、委派、预算、自治双角色、校准、人工干预、交付 | 55 / ~27700 |
| `apps/` | 控制台只读数据层、OTel 导出、agent/gateway 发现、config CLI、诊断 | 7 / ~5500 |
| `store/` | Topic/Quad 持久化（CAS、原子写）、outbox 回执、transcripts | 9 / ~3200 |
| `ops/` | 引擎判定、租约、审计、docscheck、privacy | 10 / ~3800 |
| `core/` + `llm/` + `config.py` + `limits.py` | 执行模板、配置、限额合法域（`config/limits.json` 为值） | — |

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
- 仍显重：`scripts/` 105 个脚本（引用分析确认零真死脚本，4 个无接线
  可疑项待决策）；`bin/agent-stack` 仍是约 1990 行 bash；
  dashboard 三页已统一入口但仍是三个大 HTML。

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
  （`wrap_overlay_session`，life/manager/topic，v6.81 分支）、
  ApiAgent shell 全部 tmpfs 根 + 系统必需路径 + Python 前缀 +
  工具链闭包（argv[0] 目录/符号链接目标/venv 根/shebang 解释器）+
  显式点名只读路径；宿主 secret 路径不存在而非遮罩；降级一律
  note + obslog 事件，绝不静默回退全盘。默认断网（netns 探针，
  不可用显式警告，`AGENT_STACK_REQUIRE_NETNS=1` 时拒绝）。
- exec 资源限额（输出上限、POSIX rlimits）；ApiAgent 命令拒绝清单 +
  沙箱包裹；transcript 落盘脱敏；capture 拒绝敏感路径且副本 0600。
- 状态可靠性：原子写（临时文件→fsync→replace→目录刷盘）、CAS、
  文件锁、事件账加锁、attempt 账本跨进程锁；outbox 回执幂等/退避。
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
  `test_v682_closure` [G] AST 扫描锁死（豁免 eval_paper/
  react_baseline/self_evolve/daily_digest 四个由各自批次负责的
  文件）。src 内仍有散点裸 `Path.home()`（见 §8.4），未宣称全仓清零。

### 4.6 结构化 / 自进化

- 结构化观测（`ports/obslog.py`）：JSON 一行一事件、脱敏、永不抛、
  失败计数可见；Prometheus 指标经 `/api/metrics` 导出；阶段转移/
  判定/隔离/intake/autonomy 已接线。OTel gen_ai span 导出
  （`apps/otel_export.py`，确定性 trace/span ID，缺失数据不编造）。
- 证据环：attempt 账本 → 校准建议/自动调阈；进展账本停滞评估；
  管理者内省指标；探索者外部提议。反馈环已接线（不再是只写账本）。
- 自进化边界：提议必须经检查者审查才立项；冻结区不可自动落地；
  校准调整有界可回滚。系统不会未经审查改自己的核心。

## 5. 版本演进 v6.65–v6.81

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

分类与判定规则见 [DELETION_PLAN_ZH.md](DELETION_PLAN_ZH.md)。

## 7. 验证证据

- 测试清单：`tests/unit/` 106 个 `test_*.py`（与磁盘一致，含新增
  `test_config_paths.py`、`test_token_budget.py`、
  `test_v682_closure.py` [A]–[G]，
  [TESTING-INVENTORY.md](TESTING-INVENTORY.md)），另有
  `tests/test-architecture.py` 40/40 架构检查。
- 静态闸门：`scripts/lint.py`、`scripts/docscheck.py`、
  `scripts/privacy-scan.py`、`scripts/arch-map.py --check`。
- CI：`.github/workflows/ci.yml` 三平台（Ubuntu/Windows/macOS，
  Python 3.12）跑全量回归 + 静态闸门。PR #2 合并前 head 的 CI
  run 50522224724 全绿后合并；PR #3 head 的 CI run 50635521846
  全绿（2026-12-20 核实）。`feat/v682-deep-optimization` 两提交
  未 push，CI 未跑未核实，不宣称绿；2026-12-22 本地
  `scripts/lint.py`（281 文件）与 `scripts/docscheck.py` 通过，
  `test_v682_closure` 7 项通过。
- 本地 VM 全量套件有已知环境基线失败（bwrap proc 挂载不允许、
  git wrapper 剥 `core.autocrlf`、`~/.ssh` 存在假设等），本地不宣称
  全绿，以 CI 三平台为准。
- 新闸门带负向测试：沙箱最小可见、checker 独立降级、硬预算并行
  拒绝、校准门槛/封顶/回滚、提议无来源拒绝、人工动作 fail-closed、
  config validate 负向等均有专门用例。

## 8. 诚实限制与未证明项

1. **价值未证明**：Q1 同预算基准只有 fake executor 数据，真实 agent
   pilot（Quad vs 单 agent、同预算、隐藏验收）未跑；委派/调度阈值
   未用真实账本证明最优。
2. **真实联调未做**：magpie/LiteLLM 只有预设+probe，未实机联调；
   MCP 真 server、探索者 fetcher 实网、模型 analyzer、CLI agent
   按工具清单调用，均只经 fake 测试；Claude/Codex 混跑未在真实
   设备端到端验证；strict/overlay 沙箱下真实 Hermes 会话未真机跑过
   （证据为 argv 断言 + 等价手工 bwrap + CI 边界测试；overlay 真实
   执行需 bwrap ≥0.10 复跑）。
3. **token 用量接缝部分闭合**：网关 HTTP 路径的 usage 已回流
   Quad 硬预算结算（§4.2），但 CLI agent 会话用量仍靠会话账
   事后归集、基准的 token 数未接真实 pilot；上游不回报 usage
   时只有下界（`usage_known=False`）；被杀进程的预留需人工清理。
4. **产品面半成品**：bash CLI 未换 Python；dashboard 三个大 HTML
   未收敛为一；配置仍 16 个 JSON 文件；生成模型数据（model-rank 等）
   仍在 git 内；4 个无接线脚本待决策；
   `entrypoint-check.py` 扫不存在的 `deploy/`，systemd 交叉校验无效。
   路径残留：scripts 豁免四文件（§4.5）与 src 散点裸
   `Path.home()`（mailbox 默认根、manager 报告、diagnostics、
   console 账本路径、discovery SOUL、sandbox pydeps、
   ports event/state 默认实例 import 冻结等）仍不认
   `AGENT_STACK_HOME`，隔离/多实例下会串到真家目录——下一差距。
5. **CI 覆盖面**：workflow 仍是旧版（仅 Python 3.12；改进版因
   集成缺 workflow 写权限未推上，需人工放置 patch）。
6. **观测深度**：计数器进程内聚合、重启清零；OTel 是导出不是实时
   管线；默认 WARNING 下 INFO 事件不可见。
7. **校准信号单一**：只有成功率差+返工率两路；真实数据积累前
   自动调阈基本不触发。

## 9. 下一步（按证据价值排序）

1. 真实 agent 同预算 pilot：Q1 live adapter vs 单 agent 基线，
   隐藏验收（网关 usage 接缝已就绪，预算数字可真实入账）。
2. magpie/LiteLLM 实机联调：本地起网关、probe 模型、一个 Unit
   经网关路由，留证据。
3. 本分支合并后发版（版本号、CHANGELOG、README 同步）并跑 CI
   三平台核实；src 散点裸 `Path.home()` 按 §8.4 清单收尾。
4. 产品面收敛：Python CLI 替代 bash、dashboard 收敛、配置
   合并/校验深化、生成数据出 git、无接线脚本决策。
5. CI workflow 改进版人工放置（Python 3.10/3.11/3.12 矩阵、
   闸门 always）；覆盖率门槛。
6. 真实运行数据积累后复核校准阈值与探索者/管理者提议质量。
