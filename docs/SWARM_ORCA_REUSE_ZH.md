# Swarm / Orca 复用对照表（adopt / adapt / reject）

> 2026-12-22 调研结论；第十批（同日）按九批落地代码逐行销账审计更新。
> 范围：GitHub swarm 类多 agent 项目 + orca。
> 原则不变（见 EXTERNAL_REUSE_ZH.md）：零件借力、组合自研；程序掌握
> 拆分/预算/验证/合并/交付权威，模型只负责生产；运行期零第三方依赖，
> 外部成熟实现走可选依赖/外部进程/协议适配层隔离，核心不 import。
> 许可证硬线：MIT/Apache 等宽松许可可复用代码并保留署名；
> GPL/AGPL/无许可证只能学设计，绝不抄代码。

## 结论先行

1. **没有 swarm 框架值得作核心依赖。** 候选框架要么把控制权交给模型
   （handoff 自由转移、`max_loops="auto"`），要么依赖重量与零依赖定位
   冲突，要么已停更/归档。本项目的程序权威形态比它们都靠前，
   把项目改造成任何一个的形态都是倒退。
2. **orca 指 stablyai/orca**（MIT，2026-03 新建的 Agent Development
   Environment：每任务一个 git worktree、coordinator-worker 编排、
   任意 CLI agent 混用、Bots 自主交付 PR；topics 含 `swarm`）。
   已 shallow clone 核其编排文档。形态是 TypeScript/Electron 产品，
   代码 vendoring 收益窄，价值在设计移植 + 可选外部进程适配。
   其他同名项目排除：Microsoft Orca 是研究专用许可证的模型，
   spinnaker/orca 已归档，ThakeeNathees/orca 仅 8 stars 不成熟。
3. **唯一 adopt 形态是可选依赖适配器**（OpenAI Agents SDK、Orca CLI
   各作一种 Unit 执行后端，与 Claude/Codex/Hermes 并列，隔离在
   driver 层后，缺失时明确失败不伪造、不静默回退）。
4. **高价值 adapt**：guardrail tripwire、通信权限矩阵、ScriptedModel
   测试替身、checker 面板拓扑、handoff 类型化与上下文裁剪、
   checkpoint/serde 白名单、Session 四方法协议。
5. **护城河禁止替换**：Quad 编排状态机与闸门、委派经济学、子树预算、
   生产/判断分离与跨家族盲审、verify-before-merge、typed 契约指纹、
   黑板事务与 store CAS/epoch、沙箱默认拒绝本体。

## 项目级判定

| 项目 | 许可证 | 活跃证据（2026-12-21/22 核查） | 判定 | 复用方式 |
|---|---|---|---|---|
| stablyai/orca | MIT | 201,794★、35,451 commits、1,082 releases，日更 | **Adapt + 可选适配** | Orca CLI 可选 driver；Run/Task/Dispatch、typed inbox、decision gate、群地址语义移植 |
| OpenAI Swarm | MIT | 22,345★，29 commits，0 release，README 明说已被 Agents SDK 取代 | Reject（学设计） | 只借 `Result(value, agent, context_variables)` 与函数→schema 思路 |
| OpenAI Agents SDK | MIT | v0.28.0（2026-12-18），近 12 月 84 release，约 31k★ | **Adopt（可选 driver）+ Adapt** | 可选 driver；guardrail/handoff/session/tracing/ScriptedModel 设计移植。依赖 openai SDK+pydantic 等，不进核心 |
| kyegomez/swarms | Apache-2.0（LICENSE 原文已直读核实 2026-12-22，见下） | 约 7.5k★，push 活跃但 release 与版本号脱节、质量信号差 | Reject 代码，Adapt 拓扑 | 只借 AgentRearrange 流语法、MoA/投票/辩论裁判拓扑目录；vendoring 评估结论：无值得搬的部分（见下） |
| Agency Swarm (VRSEN) | MIT | 4,663★，v1.11.0，2026-12-20 有 push | Adapt | 方向性 `communication_flows` 权限矩阵 + send_message 语义移植；不引入依赖 |
| LangGraph | MIT（服务端 Elastic-2.0 不在仓内） | 1.3.5（2026-12-18），约 47k★ | Adapt | checkpoint/interrupt/serde 类型白名单思想；不以 Pregel 替换 Quad |
| CrewAI | MIT | 1.15.54（2026-12-19），约 61k★ | Reject 依赖，少量 Adapt | 借 expected_output 契约、工具执行前审批；依赖含双向量库太重 |
| microsoft/autogen | MIT | **2026-11-20 已归档**，无安全修复 | Reject | 后继 Microsoft Agent Framework，本线不用 |
| AG2 | Apache-2.0 | v1.4.1（2026-12-06），约 5.1k★ | Reject 依赖，观察 | 对话式形态与程序权威冲突 |
| MetaGPT | MIT | 约 71.8k★ 但近一年 1 commit，团队转商业 | Reject | 休眠项目不抄代码；SOP 思想已被更强契约覆盖 |
| CAMEL | Apache-2.0 | 约 18.1k★，稳定 release 停在 2026-03 | Reject 依赖，Adapt 一点 | Workforce 树形分解+质量阈值思想 |
| smolagents | Apache-2.0（LICENSE 原文已核） | v1.26.1（2026-12-16），约 30.9k★ | **Vendoring 已落地** | AST 白名单 LocalPythonExecutor（1831 行、纯标准库）移植为 runtime/ast_executor.py，默认关+显式 opt-in，仅作无 bwrap 降级层，官方明说非安全边界 |
| Desplega agent-swarm | MIT | 约 1,240★，v2.21.1，TypeScript | Adapt 形态 | 形态最同构（lead 分派 CLI worker、Docker 隔离、review gate）；TS 代码不可复用 |
| EOS / farhanic017 agent-swarm | **AGPL-3.0 / GPL-3.0** | — | Reject 代码 | 硬线：只能学设计（worktree 锁、council voting），绝不抄 |

## 功能面级对照（本项目 → 外部参照 → 方式 → 状态）

| 功能面 | 现状（代码证据） | 外部参照 | 方式 | 状态 |
|---|---|---|---|---|
| 编排调度 | Quad 九态+闸门+经济学，差异化本身 | LangGraph super-step；kyegomez 拓扑目录 | 禁止换引擎；拓扑命名已落地 flow/topology_projection.py（流语法投影+往返校验，第七批）+ 控制台只读投影 apps/swarm_views.py | 已销账（投影面）；引擎未动 |
| 执行后端 | CLI/HTTP/mailbox/API 四驱动 | Orca CLI；Agents SDK | drivers/orca.py + drivers/openai_agents.py 可选适配（惰性 import/外部进程，缺失明确失败不回退、不传跳权限参数），drivers/__init__ 已注册 | 第一批落地（真后端未联调） |
| 测试替身 | fake executor 散布 | Agents SDK ScriptedModel | drivers/scripted.py（脚本回复+调用记录） | 第一批落地 |
| Guardrails | 原缺失 | Agents SDK tripwire（并行、熔断） | agents/guardrails.py + session.py 双路径接线：output 密钥护栏默认开（tripwire 判失败+脱敏）、input 注入预筛只记录不阻断，AGENT_STACK_GUARDRAILS 可调（off/output/input）；report_failure 与 policy.fail 落账脱敏（第八/九批） | 已销账（预筛启发式非边界） |
| Agent 间通信 | 文件队列+黑板，原无权限矩阵/群地址 | Agency Swarm flows；Orca 群地址 | gateways/message/flows.py + queue.send 接线（第二批）：AGENT_STACK_COMM_FLOWS 声明边才启用、默认关，未声明边/worker_done 群发拒绝 | 已销账（默认关） |
| Decision gate / escalation | needs-human 只有通知清单，无结构化选项/阻塞语义/线程 | Orca decision gate + escalation/question | flow/decision_gate.py：问题/选项/阻塞 unit/裁决人/超时三策略（hold 默认永不自动放行），can_advance 安全点谓词，ask/reply 线程，默认不镜像 needs-human | 第五批落地、第六批接线：quad_runner 安全点咨询 can_advance（AGENT_STACK_DECISION_GATE 默认关，pending 真挡派发不烧预算、裁决自动恢复、账本读失败 fail-closed），Orca escalation/question 自动建 gate（dedupe）；第十批核源码确认回推命令面存在（`orchestration approve|deny --dispatch --prompt <approvalId> --reason`，approve 须用户在 Orca 设置开启 coordinator 批准；question 回复 `send --for <messageId>`），裁决后可选回推（`AGENT_STACK_ORCA_APPROVE_PUSHBACK` 默认关，失败/personOnly/缺 id 只留痕 unsupported/failed 不改裁决） |
| 交接 handoff | typed handoff 靠正则抠小节 | Agents SDK handoff-as-tool+input_filter；Orca worker_done 双 ID | agents/handoff_filter.py 类型化载荷（认 Orca camelCase）+双 ID 恰好一次账本+裁剪留痕（第三批）；payload 投影进 quad_handoff、父级裁剪 AGENT_STACK_HANDOFF_FILTER 默认关、Orca driver WorkerDoneLedger 去重（第四批） | 已销账（裁剪默认关） |
| 结构化输出解析 | 四份 JSON 抽取器重复，model 版不跳字符串字面量（已知截断 bug 形状） | —（内部收敛） | 统一 core.jsonx，删三份重复，修字符串内括号截断 | 第一批落地 |
| Checker 面板 | 单 checker+跨家族盲审 | kyegomez 投票/辩论裁判/MoA | flow/checker_panel.py（平票 fail-closed）+ checker_panel_wiring.py 接 review_loop（AGENT_STACK_CHECKER_PANEL 默认关，第三批）+ F1 双路径面板（AGENT_STACK_F1_PANEL 专属开关默认关、调用计入预算信封，第七批）；分歧落账本、控制台分歧率投影 | 已销账（默认关；真模型分歧率无数据） |
| 工具调用 | ApiAgent 提示词 JSON 仿真（可移植线已补原生 tool_calls） | Agents SDK function tool+needs_approval | 工具执行前审批与 needs-human 同构 | 其他线在做，不重复 |
| MCP client | 手写 stdio，协议停在 2024-11-05 | 官方 MCP SDK | 可选依赖隔离或跟进协议版本 | 其他线在做，不重复 |
| 记忆与上下文 | 三层摄入+FTS5，无向量、无 tokenizer | Agents SDK Session 四方法 | store/session_items.py 四方法+sha256 完整性（第二批）；drivers/session_history.py 包装（opts 启用，第四批）；resume 回放 opt-in+额度裁剪联动 context_budget+预筛留痕（第八批） | 已销账（回放默认关；tokenizer 仍开放，字符口径） |
| 状态持久化 | 文件 JSON+CAS/epoch/outbox | LangGraph checkpoint+serde 白名单 | 审计：src 无 pickle/marshal/yaml.load/eval/exec，动态 import 均固定表；contracts/serde.py 类型白名单信封 + jsonio typed 读（第三批）；store 逐面 typed 迁移：topic/workstream/quad_unit（第八批）+ outbox/external_requests/handoff/feature-list/transcripts（第九批），带内 _record_type 标记、旧格式兼容读过校验、坏账 fail-closed 不覆盖 | 已销账（第十二批旧形状样本模拟验证：无 phase/executing/ws done·failed/rounds 双形/各面无标记均兼容读，坏账批量隔离不砖全表；真生产账本仍未拿来验） |
| 可观测 | 手写 OTel 形状翻译，无真管线 | Agents SDK span 树；OTel SDK | apps/otel_pipeline.py：可选 extras `otel` 真管线（BatchSpanProcessor+OTLP/HTTP，惰性 import），endpoint 显式配置才发、缺 SDK 降级 JSONL 不变、失败有界重试不阻塞；span 类型 agent/generation/function/guardrail/handoff 映射账本/护栏/交接事件，账本仍是事实源 | 第五批落地、第六批接交付关闭导出 hook（endpoint 配置才注册，失败不阻塞交付）；真 collector 未联调 |
| 沙箱执行 | bwrap default-deny 本体 | smolagents AST 执行器；E2B | runtime/ast_executor.py vendoring（第二批）+ runtime/ast_fallback.py 双键 opt-in 降级层（AGENT_STACK_AST_FALLBACK=1 且 ACK=not-a-sandbox，required/strict 永不降级，第九批）；未接 sandbox.py 本体 | 已销账（降级层默认关；非安全边界） |
| 模型供应 | 自研 policy/rateplan + external_gateway 只探测 | LiteLLM/magpie 聚合 | 外部进程接入，接通而非再写路由 | 其他线在做 |
| A2A / agent card | 原缺失 | A2A 协议 | gateways/external/agent_card.py 投影不编造（第二批）+ GET /.well-known/agent-card.json 路由（同鉴权，缺 AGENT_STACK_CARD_DESCRIPTION/URL 回 503，第四批） | 已销账（真 A2A client 未联调） |
| 多触发源 intake | 原只有外部 submit 单入口 | Orca Bots（webhook/定时/issue/文件投递） | gateways/external/triggers.py 四类归一化/幂等/HMAC fail-closed（第五批）+ webhook 路由、supervisor 巡检泵（第六批）+ 五字段 cron 求值器 cron_expr.py（第七批）；无 triggers 配置文件零行为变化 | 已销账（真平台未联调） |
| 配置校验 | 16 个 JSON 手写读，无 schema | pydantic/jsonschema | 不引依赖：validate_json_schema 子集补全（additionalProperties/pattern/数值与长度界/const/type 列表），config_cli 有 config/schemas/*.schema.json 才校验（已附 runtime.schema.json） | 第三批落地 |

## 取舍说明（依赖与隔离）

- 本项目此前 stdlib-only 零依赖。九批**未新增任何核心运行时依赖**
  （pyproject dependencies 仍为 []）：Orca/Agents SDK 走可选 driver
  （惰性 import/外部进程，缺失明确失败），OTel 走可选 extras `otel`
  （装 SDK+显式 endpoint 才真发），其余均为 stdlib 设计移植，
  JSON 收敛是删代码。安装面不变。
- 设计移植与代码复制的界线：第一批无 vendoring 代码；所有借鉴在
  模块 docstring 标注来源项目与许可证。第二批 smolagents AST
  执行器已 vendoring（Apache-2.0，保留版权声明，改动清单在
  ast_executor.py 文件头），标注“非安全边界、默认关+显式
  opt-in”；第九批 ast_fallback 双键 opt-in 降级层已接，
  仍未动 sandbox.py 本体，required/strict 永不降级。
- Orca 冲突点：其 worktree 是文件隔离不是安全沙箱，默认给 CLI 加
  跳过确认参数——与本项目 default-deny 取向相反，适配层不传这类
  参数，Orca 后端只用于可信任务，docstring 明示。
- Orca 编排层仍标实验性、命令面快速变动：driver 按文档契约实现
  并用假 CLI 契约测试钉住，真实联调未做（见未证明项），升级
  Orca 前先跑契约测试。

## 未证明项

- 真 Orca 桌面端、真 Agents SDK 均未在本环境联调（无 Orca 运行时、
  未装 SDK）；driver 契约由假 CLI/假模块测试钉住形状，不等于
  真后端跑通。
- kyegomez/swarms LICENSE 已直读核实（2026-12-22，第十一批）：
  shallow clone HEAD `ede948e`（2026-12-21）根目录 `LICENSE` 为
  Apache License 2.0 全文（200 行），附录版权行
  `Copyright [2025] [The Galactic Swarm Corporation]`；
  `pyproject.toml` `license = "Apache-2.0"` + Apache classifier、
  README License 节三处一致，仓内无 NOTICE 文件。旧 PyPI MIT
  元数据为过期标注，现行许可 Apache-2.0 无冲突，宽松许可下
  vendoring 法律上可行（保留 LICENSE/署名即可）。
  vendoring 评估（只评估未抄）：`swarms/structs/agent_rearrange.py`
  1275 行是执行引擎而非解析器，深绑 Conversation/遥测/workspace/
  comms 等十余个内部模块，搬入等于引入其运行时形态，与程序权威
  冲突；纯流语法解析仅 `_split_steps`+`validate_flow` 约 50 行
  （`->` 分段、`,` 分名、名字注册校验），表达力弱于已落
  `flow/topology_projection.py`（249 行 stdlib：父子嵌套、`@dep`
  显式依赖、拓扑分波、往返校验）。结论：维持 Reject 代码，
  理由从许可未明改为质量/依赖/表达力不值得，非许可障碍。
- guardrails 内置启发式是预筛不是安全边界，误报率未校准。

## 整合就绪报告（第十批审计，基线 bfa1b38 → 本分支九批）

改动总量：83 文件、+14673/−182（其中 26 个新测试文件 test_swarm_*，
新测试累计 732 项（九批提交信息口径）；ast_executor vendoring 占 +1876）。

### 改动面清单（文件域）

- **新建模块（零撞车面）**：agents/guardrails.py、agents/handoff_filter.py、
  agents/drivers/{orca,openai_agents,scripted,session_history}.py、
  flow/{checker_panel,checker_panel_wiring,decision_gate,topology_projection}.py、
  gateways/message/flows.py、
  gateways/external/{agent_card,triggers,trigger_pump,cron_expr}.py、
  apps/{otel_pipeline,swarm_views}.py、contracts/serde.py、
  runtime/{ast_executor,ast_fallback}.py、store/session_items.py、
  config/triggers.example.json、config/schemas/runtime.schema.json。
- **改既有文件（撞车面，按改动量）**：flow/quad_runner.py（+149/−2）、
  store/topic.py（+145/−32）、agents/session.py（+134/−13）、
  scripts/agent-gateway.py（+114/−7）、flow/final_review.py（+109）、
  store/quad.py（+43/−9）、flow/review_loop.py、scripts/supervisor.py、
  gateways/model/{__init__,policy}.py、scripts/{flow,agent-dashboard}.py、
  flow/{delivery_dispatch,quad_handoff,workstream}.py、
  gateways/message/queue.py、store/{jsonio,delivery_outbox,
  external_requests,handoff,transcripts}.py、contracts/port.py、
  apps/config_cli.py、agents/{checker,explorer,manager,planner}.py（JSON 收敛）、
  agents/drivers/{__init__,api_agent}.py、pyproject.toml（仅 extras）、
  docs/{ARCHITECTURE_ZH,TESTING-INVENTORY,README}.md（清单计数 103→129）。

### 与其它线撞车风险面

| 面 | 本线触点 | 风险与整合建议 |
|---|---|---|
| quad_runner | decision gate 安全点、F1 面板判位、handoff 裁剪开关三处插入 | **最高**：能力/可靠性线同改推进器。插入点均为开关守卫的独立小函数，冲突以保留三处守卫调用为准逐段合并，勿整文件取边 |
| session.py | guardrails 双路径收口（input 预筛+output 护栏） | 高：可移植线动驱动/模型面。收口点单一事实源 `_apply_output_guardrail`，合并后须复跑 test_swarm_wiring/input_guardrail |
| store（topic/quad 及五面） | serde `_record_type` 标记+校验器注册、坏账 fail-closed | 高：可靠性线动 store CAS/epoch。校验器只查出现字段、未知字段放行；合并后拿真实账本副本跑 list() 再上线 |
| console/dashboard | agent-dashboard +11 行一条只读路由、apps/swarm_views.py 新文件 | 低：产品线动 HTML，本线只供数据；路由行冲突手工保留即可 |
| gateway/supervisor/flow 脚本 | webhook+agent-card 路由、巡检泵、OTel hook 注册 | 中：路由表追加式，逐行合并；无配置时行为不变可作回归判据 |
| 清单文档 | ARCHITECTURE_ZH §14.1 + TESTING-INVENTORY 计数 | 中：七线都改计数，整合时按合并后 tests/unit 实际文件数重算，勿取任一边数字 |

### 开关清单（新行为默认口径）

默认关（显式开才生效）：`AGENT_STACK_COMM_FLOWS`（通信矩阵）、
`AGENT_STACK_CHECKER_PANEL` / `AGENT_STACK_F1_PANEL`（面板，另有
`_N`/`_MAX_CALLS` 额度旋钮）、`AGENT_STACK_DECISION_GATE`（gate 挡派发）、
`AGENT_STACK_ORCA_APPROVE_PUSHBACK`（裁决回推 Orca approve/deny/send）、
`AGENT_STACK_HANDOFF_FILTER`（+`_BUDGET`）、`AGENT_STACK_OTEL_ENDPOINT`
（+`_SERVICE`，不配不上报）、`AGENT_STACK_AST_FALLBACK=1` 且
`AGENT_STACK_AST_FALLBACK_ACK=not-a-sandbox`（双键）、
session opts `session_items`/`session_replay`（回放额度
`AGENT_STACK_SESSION_REPLAY_MAX_CHARS`）、triggers 需自备 config 目录下 triggers.json（由 example 复制，
路径可由 `AGENT_STACK_TRIGGERS_CONFIG` 指定）、
agent-card 需 `AGENT_STACK_CARD_DESCRIPTION/URL`（缺则 503）。
Orca/Agents SDK driver 需在驱动配置里显式选型，缺失明确失败。

**默认开（整合时须知会）**：`AGENT_STACK_GUARDRAILS` 默认
output+input（output 密钥 tripwire 判失败+脱敏、input 只记录；
`=off` 回到接线前）；serde store 校验与 policy/report_failure
落账脱敏无开关常开（坏账由静默吞改明确报错、密钥形状落账打码）；
session 槽位回放额度裁剪常开（默认 12000 字符，短历史不变）。

### 仍开放项（对照表未销账）

- 工具执行前审批、MCP 协议跟进、模型供应聚合：其他线在做，本线不重复。
- tokenizer 可选适配：未做，裁剪/额度仍字符口径（max_tokens 按
  4 字符/token 粗换算）。
- gate 裁决回推 Orca 已接线（第十批，开关默认关，见功能面表）；
  残留语义：approve 仍受 Orca 侧用户设置门控（未开启时回推被拒、
  收据记 failed），worker 等待期 driver 仍轮询到 worker_done/超时，
  回推不唤醒本侧 driver。
- 控制台 swarm HTML 渲染归产品线；OTel hook 只在 scripts/flow.py
  入口注册，console 关闭路径未注册。
- cron 本地墙钟语义，DST 跳变不特殊处理（docstring 明示）。

### 未证明项汇总（九批）

- 真 Orca 桌面端、真 Agents SDK、真 OTel SDK+collector、真 A2A
  client、真 GitHub/Slack webhook 均未联调（本环境无）；契约由
  假 CLI/假模块/真 HMAC 测试钉形状，不等于真后端跑通。Orca
  编排层实验性、命令面快速变动，升级前先跑契约测试并 pin 版本。
- kyegomez/swarms LICENSE 已直读核实 Apache-2.0（2026-12-22，
  证据与 vendoring 评估见上文未证明项）；维持 Reject 代码是
  质量/依赖取舍，非许可障碍。
- guardrails 注入预筛启发式非安全边界、误报率未校准；ast 白名单
  可绕过是官方明示，只作双键 opt-in 降级层。
- checker 面板真模型分歧率无数据（开开关跑真任务才有）；面板
  token 记账仍估算预留，calls 维已记实。
- serde 校验器对出现字段从严：真实历史账本若有类型漂移字段，
  load/list 会明确报错而非降级——刻意 fail-closed，上线前须拿
  真账本副本验一遍；`_record_type` 防串文件/形状漂移，不防伪造。
- supervisor 巡检泵未在真 systemd 长跑；webhook 鉴权不弱于现有面
  （真平台不能带 Bearer 需部署层反代注入，不开免 token 后门）。
