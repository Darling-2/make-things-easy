# Swarm / Orca 复用对照表（adopt / adapt / reject）

> 2026-12-22 调研结论；第十批（同日）销账审计，第二十批按第十三至十九批、第二十五批按第二十至二十四批、第三十批按第二十五至二十九批、第三十五批按第三十至三十四批、第四十批按第三十五至三十九批、第四十五批按第四十至四十四批、第五十批按第四十五至四十九批、第五十五批按第五十至五十四批、第六十批按第五十五至五十九批、第六十五批按第六十至六十四批、第七十批按第六十五至六十九批更新整合就绪报告。
> 整合注记（integrate/swarm-full）：本线六十九批已整体合入
> v6.85.0，并已随 v6.85.0 合入 main（`7712854`，2026-12-26 核对）；dashboard Swarm 页移植到 main 的
> console.html/css/js 拆分结构（section 在 html、样式在 css、
> 渲染在 js），下文 console.html 行数口径为合入前分支账。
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
| 执行后端 | CLI/HTTP/mailbox/API 四驱动 | Orca CLI；Agents SDK | drivers/orca.py + drivers/openai_agents.py 可选适配（惰性 import/外部进程，缺失明确失败不回退、不传跳权限参数），drivers/__init__ 已注册；第二十三批补 Orca 只读查询面（按 2026-12-22 版编排文档核实：task-list/dispatch-show/worker-show/worker-read/check --peek 有，task-get/worker-list 无——get_task/workers 明示派生；状态词表六值从严，坏形状抛 OrcaQueryError）；第四十七批版本 pin 与漂移检测（命令面只核实到 2026-12-22 版文档、无已核实发布版本号故不编造默认 pin：opts.pinned_version/AGENT_STACK_ORCA_PINNED_VERSION 声明 pin，driver 探测 `orca --version` 比对 match/drift/unpinned/unknown/unavailable，除 match 外明说警告进 meta 与 doctor warnings，漂移只警告不拦派发） | 第一批落地、第二十三批查询补全、第四十七批版本 pin（真后端未联调） |
| 测试替身 | fake executor 散布 | Agents SDK ScriptedModel | drivers/scripted.py（脚本回复+调用记录） | 第一批落地 |
| Guardrails | 原缺失 | Agents SDK tripwire（并行、熔断） | agents/guardrails.py + session.py 双路径接线：output 密钥护栏默认开（tripwire 判失败+脱敏）、input 注入预筛只记录不阻断，AGENT_STACK_GUARDRAILS 可调（off/output/input）；report_failure 与 policy.fail 落账脱敏（第八/九批）；预筛校准两轮：语料 tests/fixtures/guardrail_calibration.jsonl 144 条（72 正/72 负，中英/直接/间接/代码/引用/安全讨论 + 第二十一批多轮渐进/编码混淆 base64·leet/工具结果注入/正常长任务）+ scripts/guardrail-calibrate.py；一轮调前 52.1%/16.7%，二轮新语料调前全语料 72.2%/0%（新正例仅中 4/24），调后语料内 100%/0%（base64 解码扫描+leet 归一化扫描+渐进/伪权威话术绑定模型自身规则；语料内数字有过拟合风险，语料外变体抽查 6/6 正、0/6 误报，真实分布未证明）；控制台 guardrail 面带账本汇总（第六十七批：命中事件/条目分开数、tripwire 类别/护栏/同条组合分布、回放 checked/clean/errors 与 markers 分布、坏子字段计数、窗口截断明说；input/output 只在命中时落 meta 故检查分母未知写 None；误报只认显式裁决标记 guardrail_adjudication/guardrail_review/guardrail_false_positive，未标记命中计 unadjudicated、无裁决样本误报率写 None，不把命中当误报）；裁决回写面（第六十八批：agents/guardrail_adjudication.py + scripts/guardrail-adjudicate.py list/mark/history，裁决不改转录原行、追加旁路账本 <topic>/guardrail-adjudications.jsonl，改判最新生效历史全留、actor 必填 reason 脱敏，只裁真命中、坏词/无 actor/指纹对不上拒绝不落账，目标以 key+序号+内容指纹绑定；控制台账本合并旁路裁决覆盖 meta 标记、来源分开计数、漂移/窗口外行计 unapplied 明说）；批量面（第六十九批：plan_batch dry-run 预览零落账、adjudicate_batch 同理由精确/子串匹配整批单锁追加共享 batch_id 审计、已裁决默认跳过不静默改判、超 limit 整批拒绝，CLI batch 子命令） | 已销账（预筛启发式非边界） |
| Agent 间通信 | 文件队列+黑板，原无权限矩阵/群地址 | Agency Swarm flows；Orca 群地址 | gateways/message/flows.py + queue.send 接线（第二批）：AGENT_STACK_COMM_FLOWS 声明边才启用、默认关，未声明边/worker_done 群发拒绝；拒绝真账本（第六十八批：gateways/message/denial_ledger.py，矩阵拒绝落 <queue_root>/comm-denial-events.jsonl 脱敏只追加、正文只存指纹、轮转共用 ledger_rotation，AGENT_STACK_COMM_DENIAL_LEDGER=off 关/设路径改落点，落账失败挂 CommunicationDenied.ledger_error 照常拒绝不放行；控制台 handoff 面真账与存量复核 denied 并列不相加，doctor 账本面扩第五本账）；拒绝趋势/告警（第六十九批：denial_ledger.denial_trend 只读判定，锚点为账上最新行时间，近 1 小时逐分类对前 6 小时基线均值——近窗 ≥10 且 ≥3× 基线每小时均值判激增、近窗 ≥20 判绝对爆发，基线覆盖不全未达爆发写 unknown 不冒充未激增，坏时间戳/坏行未触发整体 unknown；阈值 AGENT_STACK_DENIAL_TREND_MIN_RECENT/_FACTOR/_BURST 可调、写错判定 config_error 不回默认；denial_summary 同账带 trend，doctor denial 行随行、触发进 warnings 抬 level、阈值写错进 warnings，控制台 handoff 面同账渲染；阈值未实测标定） | 已销账（矩阵默认关、拒绝账本默认开） |
| Decision gate / escalation | needs-human 只有通知清单，无结构化选项/阻塞语义/线程 | Orca decision gate + escalation/question | flow/decision_gate.py：问题/选项/阻塞 unit/裁决人/超时三策略（hold 默认永不自动放行），can_advance 安全点谓词，ask/reply 线程，默认不镜像 needs-human | 第五批落地、第六批接线：quad_runner 安全点咨询 can_advance（AGENT_STACK_DECISION_GATE 默认关，pending 真挡派发不烧预算、裁决自动恢复、账本读失败 fail-closed），Orca escalation/question 自动建 gate（dedupe）；第十批核源码确认回推命令面存在（`orchestration approve|deny --dispatch --prompt <approvalId> --reason`，approve 须用户在 Orca 设置开启 coordinator 批准；question 回复 `send --for <messageId>`），裁决后可选回推（`AGENT_STACK_ORCA_APPROVE_PUSHBACK` 默认关，失败/personOnly/缺 id 只留痕 unsupported/failed 不改裁决）；第三十八批账本接共用轮转（ledger_rotation 同开关/阈值/保留段：创建时现役段到阈值归档、读面跨保留段同 id 最新段胜出、保留段 pending 照常可裁决/取消/留言且阻塞谓词照常挡，清理段 pending 先落 expired 墓碑行+审计再删段、resolve 明说轮转清理过期不报「没有 gate」，dedupe 命中不轮转，轮转/配置失败不挡创建）；第三十九批 human-actions 审计账本接共用轮转（human_actions.append_audit_row 唯一入口、decision_gate 审计改委托同入口，只追加写前归档+写后 fsync 沿用耐久口径，recover 幂等 already 判定跨保留段读、被清理段不再覆盖） |
| 交接 handoff | typed handoff 靠正则抠小节 | Agents SDK handoff-as-tool+input_filter；Orca worker_done 双 ID | agents/handoff_filter.py 类型化载荷（认 Orca camelCase）+双 ID 恰好一次账本+裁剪留痕（第三批）；payload 投影进 quad_handoff、父级裁剪 AGENT_STACK_HANDOFF_FILTER 默认关、Orca driver WorkerDoneLedger 去重（第四批） | 已销账（裁剪默认关） |
| 结构化输出解析 | 四份 JSON 抽取器重复，model 版不跳字符串字面量（已知截断 bug 形状） | —（内部收敛） | 统一 core.jsonx，删三份重复，修字符串内括号截断 | 第一批落地 |
| Checker 面板 | 单 checker+跨家族盲审 | kyegomez 投票/辩论裁判/MoA | flow/checker_panel.py（平票 fail-closed）+ checker_panel_wiring.py 接 review_loop（AGENT_STACK_CHECKER_PANEL 默认关，第三批）+ F1 双路径面板（AGENT_STACK_F1_PANEL 专属开关默认关、调用计入预算信封，第七批）；分歧落账本、控制台分歧率投影、结果账本投影（第六十六批：投票分布/平票/辩论轮次只读汇总，词表外 unknown 桶、平票只认 meta.tie 明记） | 已销账（默认关；真模型分歧率无数据） |
| 工具调用 | ApiAgent 提示词 JSON 仿真（可移植线已补原生 tool_calls） | Agents SDK function tool+needs_approval；Orca permission escalation | agents/tool_approval.py 策略分类（只读放行/写·执行·外发·未知需审批）+ decision gate 裁决，AGENT_STACK_TOOL_APPROVAL 默认关 | 第十三批 api_agent 执行点接线；第十四批扩 CLI/Hermes 路径的 MCP 面：`agent-stack mcp call` 经 scripts/mcp-tools.py 组合根装 sink+hook（gate 账本文件面跨进程成立），开关开而 hook 未装 fail-closed，session.py 透传开关与 topic/key 穿沙箱 env 白名单；第十七批声明式策略配置 config/tool-approval.json（工具名模式 allow/deny/ask、角色覆盖、配置优先于动词分类、坏配置当场报错 fail-closed、无配置行为不变，样例 config/tool-approval.example.json）。**边界（接不了）**：Hermes/CLI 运行时内部 shell/file 等原生工具在本系统无拦截点（进程内执行，只见 argv 与输出），审批面覆盖不到——缓解靠沙箱 default-deny + toolsets 收窄 + output 护栏，不是逐调用审批；真逐调用需运行时提供 pre-tool hook（Hermes 当前无此面核实）或改走 api_agent 壳 |
| MCP client | 手写 stdio，协议停在 2024-11-05 | 官方 MCP SDK | 可选依赖隔离或跟进协议版本 | 其他线在做，不重复 |
| 记忆与上下文 | 三层摄入+FTS5，无向量、无 tokenizer | Agents SDK Session 四方法 | store/session_items.py 四方法+sha256 完整性（第二批）；drivers/session_history.py 包装（opts 启用，第四批）；resume 回放 opt-in+额度裁剪联动 context_budget+预筛留痕（第八批） | 上限保护（第四十二批评估不接文件轮转：SQLite 多 session 共库改名归档会搬走其他 session/连接写旧 inode，sha256 与文件位置无关非障碍；改条数 500/字节 8MiB/session 数 1000 三上限裁剪+LRU 淘汰留痕，包装层默认不再传 None 绕过） | 已销账（回放默认关；tokenizer 仍开放，字符口径） |
| 状态持久化 | 文件 JSON+CAS/epoch/outbox | LangGraph checkpoint+serde 白名单 | 审计：src 无 pickle/marshal/yaml.load/eval/exec，动态 import 均固定表；contracts/serde.py 类型白名单信封 + jsonio typed 读（第三批）；store 逐面 typed 迁移：topic/workstream/quad_unit（第八批）+ outbox/external_requests/handoff/feature-list/transcripts（第九批），带内 _record_type 标记、旧格式兼容读过校验、坏账 fail-closed 不覆盖 | 已销账（第十二批旧形状样本模拟验证：无 phase/executing/ws done·failed/rounds 双形/各面无标记均兼容读，坏账批量隔离不砖全表；真生产账本仍未拿来验） |
| 可观测 | 手写 OTel 形状翻译，无真管线 | Agents SDK span 树；OTel SDK | apps/otel_pipeline.py：可选 extras `otel` 真管线（BatchSpanProcessor+OTLP/HTTP，惰性 import），endpoint 显式配置才发、缺 SDK 降级 JSONL 不变、失败有界重试不阻塞；span 类型 agent/generation/function/guardrail/handoff 映射账本/护栏/交接事件，账本仍是事实源；apps/otel_metrics.py metrics 面（unit 终态计数/耗时直方图/guardrail 命中/checker 面板+分歧率，MeterProvider+PeriodicExportingMetricReader，属性低基数）；apps/otel_logs.py logs 面（纯 stdlib OTLP/HTTP JSON，把 llm calls、attempt/事件与 transcripts 审计派生为 resourceLogs/scopeLogs/logRecords，复用认证头/超时/有界重试/ack 失败语义） | 第五批落地、第六批接交付关闭导出 hook、第二十七批 metrics 面（`AGENT_STACK_OTEL_METRICS_ENDPOINT` 独立显式开关，trace 不派生；随关闭 hook 派生发送、marker 分面去重）、第二十八批 span 生产面补齐（spans_from_topic 修 nodes/ 事件目录、topic panel 事件成 checker span 带 disagreement_rate、unit 记录终态补产按 (unit,outcome) 去重，metrics 派生真覆盖）、2026-12-30 logs 面增量（`AGENT_STACK_OTEL_LOGS_ENDPOINT`/标准 logs endpoint 独立开关，`logs_status` marker 分面去重，本地 fake collector 覆盖形状/关联/重试/失败）；同日 opt-in 真机测试用 otelcol-contrib 0.142.0 验证 logs 经 `/v1/logs` 被 file exporter 落盘，真实非 2xx/宕机关闭失败不写 marker。生产外部 collector、TLS/鉴权、高吞吐与 partialSuccess 仍未联调 |
| 沙箱执行 | bwrap default-deny 本体 | smolagents AST 执行器；E2B | runtime/ast_executor.py vendoring（第二批）+ runtime/ast_fallback.py 双键 opt-in 降级层（AGENT_STACK_AST_FALLBACK=1 且 ACK=not-a-sandbox，required/strict 永不降级，第九批）；未接 sandbox.py 本体 | 已销账（降级层默认关；非安全边界） |
| 模型供应 | 自研 policy/rateplan + external_gateway 只探测 | LiteLLM/magpie 聚合 | 外部进程接入，接通而非再写路由 | 其他线在做 |
| A2A / agent card | 原缺失 | A2A 协议 | gateways/external/agent_card.py 投影不编造（第二批）+ GET /.well-known/agent-card.json 路由（同鉴权，缺 AGENT_STACK_CARD_DESCRIPTION/URL 回 503，第四批）+ gateways/external/a2a_client.py client 侧（第十三批）：fetch_card 形状从严校验、按 card skill 发 message/send（未声明 skill 联网前拒）、tasks/get、结果归一化进 NormalizedRequest 走 api.submit；显式调用才联网、AGENT_STACK_A2A_CLIENT=off 硬拉闸、超时/HTTP/RPC error 明确报错不伪造；flow/a2a_delegate.py 编排接线（第十四批）：config/a2a-delegates.json 声明 card URL+skill+匹配条件、AGENT_STACK_A2A_DELEGATE 开关默认关、远端结果进 phase2 材料过既有 C2/E1 checker 不直信、失败 fallback_local/fail 策略留痕、有界轮询 | 已销账（真远端 A2A agent 未联调，本地假服务器钉形状；message/stream SSE 流式第十六批落地：未声明 streaming 联网前拒、增量回调、断流/超时带已收事件数；push notification 第十八批落地：send_task 带 pushNotificationConfig（url+token_env，card 未声明 pushNotifications 联网前拒）、gateway POST /v1/a2a/push 回调接收同鉴权归一化进账本（重放幂等、文本脱敏）；OAuth2 client-credentials 第二十一批落地：card securitySchemes 声明 oauth2 时按 tokenUrl 取 token（凭据只读环境变量、缓存到过期前、401 刷新一次重试、未声明不走 OAuth、失败明确报错不降级匿名、authorizationCode-only 报 unsupported），delegate 配置可点名 oauth 凭据环境变量；agent card 服务端 securitySchemes 声明第二十二批落地：`AGENT_STACK_CARD_SECURITY=bearer/oauth2` 声明才发射、未声明形状逐字节不变，声明与 gateway 鉴权不一致拒绝发射回 503 留痕，前置层终止鉴权须 `AGENT_STACK_CARD_SECURITY_EXTERNAL=1` 显式断言，gateway 本体不验 OAuth JWT） |
| 多触发源 intake | 原只有外部 submit 单入口 | Orca Bots（webhook/定时/issue/文件投递） | gateways/external/triggers.py 四类归一化/幂等/HMAC fail-closed（第五批）+ webhook 路由、supervisor 巡检泵（第六批）+ 五字段 cron 求值器 cron_expr.py（第七批）+ 签名变体第二十六批：`signature_scheme=github/slack/linear` 按源声明、头形状从严不跨变体兜底（GitHub `sha256=`、Slack `v0=`+timestamp 5 分钟窗、Linear 裸 hex+webhookTimestamp 60 秒窗），声明 scheme 没配 secret_env 配置期拒绝，gateway 按 scheme 选签名头；无 triggers 配置文件零行为变化 | 已销账（真平台未联调；第二十七批 payload 归一化随 scheme 选平台形状：Slack event_callback app_mention/message + url_verification challenge 应答、Linear Issue create/update、GitHub issues/pull_request/push，通用形状喂平台源明确拒绝，结构合法不受理事件过滤 202；第二十八批 `slack_events` 独立开关 app_mention/message，默认两类都受理，关掉走 202 且 note 明说，未知/空集/非 slack 源声明配置期拒绝；第二十九批 Linear Comment/Project 与 GitHub workflow_run 归一化补全，`linear_events`/`github_events` 开关同构 slack_events、新增类型默认过滤配置开启才受理，workflow_run 只受理 completed+失败结论，Comment 只受理 create，202 note 经 filter_reason 明说；第三十一批 Slack blocks 富文本提取：rich_text/section/header/context 拼正文优先于 text 兜底、纯 blocks 无 text 受理、已知形状坏掉明确拒绝、未知类型跳过不编造、meta.body_source 留痕；第三十一批 Slack slash command：`slack_slash_commands` 命令白名单默认关，form-encoded 验签同 v0、归一化 command/text/user/channel、幂等键 trigger_id、response_url 不回发不落账、ephemeral 应答明说，未开启/不在白名单/空 text 过滤明说未建 topic；第三十二批 Slack attachments 附件面提取：pretext/title/text/fields 与内嵌 blocks、fallback 只作无其它文本时摘要、正文优先链 blocks > attachments > text、纯 attachments 无 text 受理、坏形状明确拒绝；第三十二批 Linear Cycle/Document 归一化：`linear_events` 扩域 cycle/document 默认过滤配置开启才受理，Cycle 受理 create 与带 completedAt 的 update（进度类 update 过滤防噪音）、Document 只受理 create（编辑过滤），开启后关键字段缺失/类型不对明确拒绝不编造，202 note 经 filter_reason 明说；第三十三批 GitHub release/discussion 归一化：`github_events` 扩域 release/discussion 默认过滤配置开启才受理，release 只受理 published 正式发布、discussion 只受理 created 新建，开启后关键字段缺失/类型不对/draft 与 published 矛盾明确拒绝不编造，202 note 经 filter_reason 明说；第三十四批受理账本：每次 dispatch 结果（受理 created/duplicate、过滤、验签/形状/intake 拒绝、未预期异常）只追加 `~/life/trigger-dispatch-events.jsonl`（trigger_ledger.py，脱敏不存正文/goal/meta，原因文本 redact 截断，幂等键留痕、topic 只存指纹不存原名），gateway 已知源验签预检拒绝同账，账本写失败明确抛错走重试幂等（gateway 500），控制台 triggers 面与 swarm doctor 读三态/逐源计数（关闭/读不出计数 null 不写 0，坏行计数、窗口截断明说）；第三十六批 dashboard 触发源卡渲染账本子面（三态/逐源/最近行，关闭/读不到/子面缺失计数未知不写 0，真零明说，尝试数口径与截断/封顶明说）；第三十七批账本轮转：受理账本与 A2A push 账本共用 ledger_rotation（写前 ≥10000 行/≥8 MiB 归档、保留 3 段、env 可关可调、轮转/配置失败不丢新行、读面跨保留段计数口径明说、push 判重跨段）） |
| 配置校验 | 16 个 JSON 手写读，无 schema | pydantic/jsonschema | 不引依赖：validate_json_schema 子集补全（additionalProperties/pattern/数值与长度界/const/type 列表），config_cli 有 config/schemas/*.schema.json 才校验（已附 runtime.schema.json） | 第三批落地 |

## 取舍说明（依赖与隔离）

- 本项目此前 stdlib-only 零依赖。三十九批**未新增任何核心运行时依赖**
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
- guardrails 内置启发式是预筛不是安全边界；已用 144 条语料两轮校准（第二轮调前全语料 72.2%/0% → 调后语料内 100%/0%），真实分布误报率仍未证明。

## 整合就绪报告（第七十批更新，基线 bfa1b38 → 本分支六十九批）

改动总量：209 文件、+66754/−241（`git diff --shortstat bfa1b38..HEAD`；
其中 124 个 test_swarm_* 测试文件，新测试累计 3242 项（各批提交信息口径：
一至九批 732 + 十至十二批 106 + 十三至十九批 359 + 二十一至二十四批 175
+ 二十六至二十九批 229 + 三十一至三十四批 283 + 三十六至三十九批 180
+ 四十一至四十四批 162 + 四十六至四十九批 178 + 五十一至五十四批 202
+ 五十六至五十九批 214 + 六十一至六十四批 205 + 六十六至六十九批 217，
二十、二十五、三十、三十五、四十、四十五、五十、五十五、六十、
六十五批为文档刷新；第五十批另修 a2a stream 测试竞态、第五十一批
另修三处 flaky、第五十五批另修 privacy 占位用户名）；
ast_executor vendoring 占 +1876）。
全量回归（第六十五批，HEAD 531ca15）：284 通过 / 3 失败 / 11 跳过，
3 失败与基线 bfa1b38 逐项同数（bwrap namespace 被 VM 内核拒绝），
本线零新增失败；
六十六至六十九批未再跑全量，各批新旧相关测试与五闸门全绿
（提交信息口径），整合前须复跑全量，CI 是绿证据。

### 第十三至十九批新增改动面

- **十三批**：工具执行前审批 `agents/tool_approval.py`（api_agent 执行点
  接线，decision gate 裁决）；A2A client `gateways/external/a2a_client.py`
  （拉卡校验/send/get/归一化进 intake）；guardrail 预筛校准语料 96 条
  + `scripts/guardrail-calibrate.py`（语料内召回 52.1%→100%、误报
  16.7%→0%，过拟合风险见未证明项）。
- **十四批**：A2A 远端委派编排 `flow/a2a_delegate.py` 接 quad_runner
  （远端只是生产者、结果过 C2/E1 checker 不直信）；工具审批扩 MCP CLI
  路径（`scripts/mcp-tools.py` 组合根装 sink+hook、`gateways/mcp_tools.py`、
  session 透传开关与 topic/key 穿沙箱 env 白名单；Hermes 原生工具无
  拦截点边界明说）；`bin/agent-stack` 一行改动（整合时勿漏）。
- **十五批**：通信矩阵新主体 a2a/trigger/tool-approval（类通配、群地址、
  fail-closed，`gateways/message/{flows,queue}.py`）；控制台投影扩七面
  （tool-approval 单列/A2A 委派/guardrail 命中，`apps/swarm_views.py`）。
- **十六批**：A2A `message/stream` SSE 客户端（未声明 streaming 联网前拒、
  断流带已收事件数）；主体构造器统一三处手拼标注（合法名逐字节不变、
  非法名 fail-closed，触 decision_gate/quad_runner/triggers）。
- **十七批**：A2A 委派流式选项（配置 `stream: true`，未声明回退同步
  留痕）+ submitted_by 构造器收口；工具审批声明式策略
  config/tool-approval.json（由 example 复制）（角色>全局>default>动词，坏配置 fail-closed，
  样例 `config/tool-approval.example.json`）。
- **十八批**：A2A push notification 双向（send 带 pushNotificationConfig、
  card 未声明联网前拒；gateway `POST /v1/a2a/push` 回调接收同鉴权、
  归一化进账本、重放幂等、文本脱敏，`gateways/external/a2a_push.py`）；
  swarm doctor 自检 `apps/swarm_doctor.py`（开关/配置/可选依赖/隔离
  计数/错配警告）。
- **十九批**：push 回调消费面（控制台投影第八面 + supervisor 互斥提示
  默认关）；`scripts/swarm-doctor.py` 薄入口（bin 冻结区不碰）。
- **二十批**：整合就绪报告刷新至十九批 + 全量回归归因（纯文档）。
- **二十一批**：A2A OAuth2 client-credentials（card 声明才走、凭据只读
  环境变量、缓存/401 刷新一次/不降级匿名，delegate 配置透传）；
  guardrail 校准语料第二轮 96→144 条（多轮渐进/编码混淆/工具结果
  注入/正常长任务，调前全语料召回 72.2%→调后语料内 100%、误报 0%，
  base64 解码扫描+leet 归一化扫描）。
- **二十二批**：agent card 服务端 securitySchemes 声明（不一致拒绝
  发射 503 留痕、未声明形状不变）；swarm doctor 第五面 A2A/OAuth
  一致性与 push 账本计数（凭据只报设置与否不回显）。
- **二十三批**：Orca driver 只读查询面（命令面核实后落地，不发明
  task-get/worker-list，派生面明示）；Agents SDK driver 补全
  （handoff 工具面/input_filter、guardrail 原生形状、session 适配）。
- **二十四批**：Orca 查询接控制台投影第九面（显式开关才调 CLI、
  缺失 unavailable 不写 0）；SDK session 与 session_history 包装层
  双开程序拦截（标记面在 drivers/base.py）。
- **二十五批**：整合就绪报告刷新至二十四批 + 全量回归归因（纯文档）。
- **二十六批**：dashboard「Swarm 面」页九卡只读渲染（console.html，
  null 写未知不写假 0、真零标注数过、XSS 转义、读失败保留快照）；
  triggers 平台签名变体 `signature_scheme=github/slack/linear`
  （头形状从严不跨变体兜底、Slack timestamp 5 分钟窗、Linear
  webhookTimestamp 60 秒窗、声明 scheme 没配 secret 配置期拒绝）。
- **二十七批**：Slack/Linear/GitHub payload 归一化随 scheme 选平台
  形状（Slack challenge 验签后应答、通用形状喂平台源拒绝、不受理
  事件过滤 202）；OTel metrics 面 `apps/otel_metrics.py`（四类指标、
  独立 endpoint 开关、属性低基数、关闭 hook 派生发送分面去重）。
- **二十八批**：`slack_events` 独立受理开关（默认两类都受理、关掉
  202 note 明说）；checker/unit 终态 span 生产面补齐（修 nodes/
  事件目录、topic panel 成 checker span、unit 记录终态补产去重，
  metrics 派生真覆盖）。
- **OTel logs 增量（2026-12-30）**：`apps/otel_logs.py` 增加纯 stdlib
  `/v1/logs` 导出面；llm calls、attempt/topic 事件与 transcripts 审计
  按真实时间和可验证 ID 派生 `logRecords`，复用认证、超时、重试、
  ack/partialSuccess 与关闭 marker 语义，新增 `test_otel_logs.py`。
  同日扩展 `test_otel_real.py` opt-in 真机用例：otelcol-contrib 0.142.0
  file exporter 实际收到并落盘 logs；真实非 2xx/collector 宕机时关闭
  hook 失败且不写成功 marker。
- **二十九批**：Linear Comment/Project 与 GitHub workflow_run 归一化
  （`linear_events`/`github_events` 开关、新增类型默认过滤、
  workflow_run 只受理 completed+失败结论、Comment 只受理 create）；
  swarm doctor 第六面 triggers 一致性（scheme/secret 存在性/
  slack 口径，只报设置与否不回显）。
- **三十批**：整合就绪报告刷新至二十九批 + 全量回归归因（纯文档）。
- **三十一批**：Slack slash command 白名单受理（form-encoded 验签同
  v0、幂等键 trigger_id、response_url 不回发不落账、ephemeral 应答
  明说）；Slack blocks 富文本提取（纯 blocks 受理、正文优先 blocks
  > text、坏形状明确拒绝、meta.body_source 留痕）。
- **三十二批**：Slack attachments 附件面提取（正文优先链 blocks >
  attachments > text、fallback 只作摘要兜底）；Linear Cycle/Document
  归一化（linear_events 扩域默认过滤、Cycle 只受理 create 与已完成
  update 防进度噪音、Document 只受理 create）。
- **三十三批**：GitHub release/discussion 归一化（github_events 扩域
  默认过滤、release 只受理 published、discussion 只受理 created）；
  swarm doctor triggers 事件开关三列（开启/未开启/默认关明示）与
  slash 白名单一致性（开启记 info 噪音提示）。
- **三十四批**：控制台 triggers 投影事件开关/slash 面 + dashboard
  渲染（默认关明示、secret 环境变量名不进投影）；triggers 受理账本
  `gateways/external/trigger_ledger.py`（每次 dispatch 三态只追加、
  脱敏不存正文/goal/meta、topic 只存指纹、写失败抛错走重试幂等、
  控制台与 doctor 读三态/逐源计数、关闭/读不出计数 null 不写 0）。
- **三十五批**：整合就绪报告刷新至三十四批 + 全量回归归因（237 通过/
  3 基线 bwrap 失败/零新增，纯文档）。
- **三十六批**：dashboard 触发源卡渲染受理账本子面（三态/逐源/最近行，
  关闭/读不到/子面缺失计数未知不写 0）；gateway 入口层三态进账本
  （未知触发源/配置坏/challenge 单独 outcome 词表不混 dispatch 三态、
  challenge 值不落账、入口写失败 500 且 challenge 不应答，汇总
  entry/dispatch 分开读）。
- **三十七批**：账本轮转共用模块 `gateways/external/ledger_rotation.py`
  （trigger/push 两本账写前 ≥10000 行/≥8 MiB 归档、保留 3 段、唯一段名、
  轮转/配置失败不丢新行、读面跨保留段、push 判重窗口=保留窗口）；
  swarm doctor 第七面账本文件（大小/行数/坏行/段数/轮转配置、超阈
  按轮转未生效逐因归因、开关清单登记 ledger_rotation）。
- **三十八批**：decision gate 账本接共用轮转（创建时触发、读面跨段同
  id 最新段胜出、保留段 pending 照常可裁决/阻塞、清理段 pending 先落
  expired 墓碑+审计再删段、resolve 明说过期）；dashboard 账本子面补
  轮转段数/配置渲染（受理/push 共用 swLedgerRotation，缺失明说未知）。
- **三十九批**：human-actions 审计账本接共用轮转（append_audit_row
  唯一入口收口两写入方、写后 fsync 沿用、recover 幂等判定跨保留段）；
  swarm doctor 账本面扩 decision（段数/轮转/pending·expired·unknown
  计数全保留段扫描、坏行/读不出本面进 warnings、无锁快照不落 .lock）。
- **四十批**：整合就绪报告刷新至三十九批 + 全量回归归因（245 通过/
  3 基线 bwrap 失败/零新增，纯文档）。
- **四十一批**：swarm doctor 账本面扩 human-actions 审计账本第四行
  （段数/轮转/行数，文案三本改四本）；控制台 decision 投影补
  expired/轮转面（gate_counts 全状态计数、expired 墓碑清单新在前
  封顶明说、段数透传、账本读不出来计数 null 不冒充空账本，
  dashboard 同步渲染）。
- **四十二批**：swarm doctor 审计账本 action/result 分布（尾部窗口
  真数、词表补零、词表外原值 unknown 明示不进 warnings）；session_items
  评估不接文件轮转（SQLite 状态库改名归档破隔离/续跑语义）落三上限
  （500 条/8 MiB/1000 session，修包装层 max_items=None 绕过默认上限、
  单条超限整批拒绝、LRU 淘汰留痕、stats 面）。
- **四十三批**：swarm doctor 第八面 session_items 库（大小/session 数/
  条数/默认上限口径，只读三态打开不落文件、不读 payload 不验 sha256
  明示）；控制台审计投影第十面（最近行脱敏白名单+action/result 分布、
  词表与 doctor 单一事实源、overview 九面→十面，dashboard 审计卡）。
- **四十四批**：审计 who/target 分布（doctor 与控制台共用
  `audit_who_target_counts`、脱敏截断展示形计数、封顶 20 + other/
  distinct 明说）；session 淘汰/裁剪计数持久化（库内 meta 表四计数
  与删行同事务、旧库迁移种子 0 + counters_since 起算口径、doctor
  可读、旧库未迁移计数 null 不冒充 0）。
- **四十五批**：整合就绪报告刷新至四十四批 + 全量回归归因（253 通过/
  3 基线 bwrap 失败/零新增，纯文档）。
- **四十六批**：存量 session db `auto_vacuum` 显式 opt-in 迁移
  （备份与完整性核对）；控制台 session 投影第十一面与 dashboard
  session 卡（不存在真数 0、读不到 error、迁移前计数 null）。
- **四十七批**：Orca 版本探测/pin 漂移警告（不编造默认 pin）；
  Agents SDK 五面兼容矩阵与发行版本面（缺面错误带版本，doctor
  只读发行元数据不 import 探形状）。
- **四十八批**：doctor 依赖面补 OTel 三发行包/tiktoken 版本与
  partial/元数据未知状态（只读发行元数据、形状面未 import 不
  探测）；控制台依赖/版本投影第十二面 + dashboard 依赖卡
  （Orca/SDK/OTel/tokenizer 逐项 available/ready/status/version，
  缺失/partial/降级/未探测明说，endpoint 值与 origin 不进投影；
  Orca `--version` 默认不探测，查询开关开或显式 probe 才跑）。
- **四十九批**：doctor 第九面模型 gateway/magpie 配置一致性
  （providers/agents/life/GATEWAY_URL 四处互核、endpoint 只报
  形状摘要不回显原文、密钥只报设置与否与来源、default/egress/
  fallback 引用与实际路由、magpie direct/dynamic 与同名 agent
  驱动 endpoint/key env 一致性；不联网不探活，preset 只作参照）；
  doctor 依赖面补 Hermes CLI 在场/版本（默认引擎缺失进
  warnings，engine=command 只明说，关探测不执行 CLI）。
- **五十批**：整合就绪报告刷新至四十九批 + 全量回归归因（260 通过/
  3 基线 bwrap 失败 + 1 本线 a2a stream 竞态，竞态已修：先清门再发
  首事件；文档刷新 + 测试修复）。
- **五十一批**：控制台依赖面扩 Hermes 行 + gateway/magpie 投影
  第十三面与 dashboard gateway 卡（复用 doctor 单一事实源，命令只给
  basename，endpoint 原文/host、密钥值、配置路径不进投影，读面异常
  计数 null 明说）；flaky 审计扫 93 个 test_swarm_*，修三处真竞态/
  负载敏感点（a2a oauth 假 monotonic 时钟、tool_approval 去固定
  sleep 改轮询 pending、a2a client/stream 慢服务器裕量），未改生产语义。
- **五十二批**：控制台 overview 十三面逐面耗时/错误隔离（顶层
  `meta` 非第十四面数据：逐面 elapsed/ok/skipped/error 脱敏、失败面
  计数缺席不写假 0、未选主题 topology skipped 不冒充 0ms、
  KeyboardInterrupt/SystemExit 上抛；dashboard 耗时条 + 单卡渲染
  隔离）；doctor snapshot 耗时剖面（九面逐面墙钟耗时
  进 `performance`、总耗时/最慢面/慢面清单、单面超阈值
  默认 1000 ms 逐面进 warnings 带 remedy，
  `AGENT_STACK_DOCTOR_PERF_WARN_MS` 可调、写错回默认明说；
  render 剖面段；单次实测受负载影响，只作定位慢面证据）。
- **五十三批**：控制台 overview 并行投影（开关默认关、串行旧口径
  不变；有界线程池默认 4 workers、单面超时默认 5000 ms 含排队，
  超时面降级明说已在跑/排队取消命运、结果恒按面序、墙钟与各面
  耗时和分开报、并行时 store 独立实例避竞态，dashboard 并行渲染）；
  doctor JSON 契约版本化（顶层整数
  `schema_version=1`；同版本只做加法、已有键不删不改名不改
  类型、消费方忽略未知键，破坏性变更才升版；无版本遗留形状
  判 legacy_unversioned 只能尽力读核心键，高于支持版本判
  newer 不硬读；`validate_snapshot`/`schema_compatibility`
  公开校验面，CLI `--json` 发射前自校验、坏契约 stderr
  明说退出 1 不静默）。
- **五十四批**：控制台 overview JSON 契约版本化（顶层首键整数
  `schema_version=1` + 十三面 + `meta`；同版本只做加法、遗留无版本
  判 legacy_unversioned 尽力读核心面、高于支持版本判 newer 不硬读；
  `validate_overview`/`overview_schema_compatibility` 公开校验面，
  dashboard 明说 v1/遗留/新版）；doctor snapshot diff（`diff_snapshots`/
  `render_diff_text` 对比两份已存 snapshot：level 方向、
  warnings 按 code 新增/消失/持续/等级变化、九面 +
  performance 深 diff 行按 name 匹配、墙钟抖动键排除、
  条目封顶省略明说；自由文本脱敏、路径只留末段、敏感键
  整值脱敏、容器只报形状；legacy 尽力比、newer/invalid
  不可比；CLI `--diff before.json after.json [--json]`，
  变差/不可比退出 1、用法/读文件错退出 2，可作部署前后
  回归闸）。
- **五十五批**：整合就绪报告刷新至五十四批 + 全量回归归因（267 通过/
  3 基线 bwrap 失败 + 1 本线 privacy 占位真命中，命中已修：字面
  home 路径改白名单占位；文档刷新 + 测试修复）。
- **五十六批**：doctor snapshot 历史存档（默认不写盘、只读
  纪律不变；显式 opt-in `--archive-dir <dir>` 或 env
  `AGENT_STACK_DOCTOR_HISTORY_DIR` 才存档，`--no-archive`
  压过 env；存档名 `snapshot-<UTC时间戳>.json`、0600、
  临时文件+硬链接原子落盘永不覆盖、内容为 snapshot 原文
  可直接喂 `--diff`；轮转保留最近 N 份默认 20
  （`--history-keep`/env `AGENT_STACK_DOCTOR_HISTORY_KEEP`，
  须 ≥1），只删严格命名旧存档、外来文件永不碰；坏契约
  snapshot 不进历史。`--diff-latest` 新 snapshot 与存档中
  最新一份比、对比成立才存档新一份，首次无上一份明说并
  存档作基线，上一份坏 JSON/不可比不存档不埋坏证据退出
  1，变差或 level=error 退出 1，可作周期回归闸）；
  控制台 overview diff（`diff_overviews`/
  `render_overview_diff_text` 对比两份已存 overview：十三面
  + meta 深 diff、失败面新增/消失/持续单列、verdict
  worsened/improved/changed/unchanged/incomparable；
  meta 耗时与各面 wait_seconds 墙钟噪声排除、mode/workers/
  ok/timed_out/error 照报；脱敏/深 diff/封顶复用 doctor
  diff 单一事实源；legacy 尽力比且失败面未知不升降档、
  newer/invalid/坏契约不可比、未知新面不比）。
- **五十七批**：doctor 历史趋势（`history_trend`/
  `render_trend_text` 只读多份历史存档：level 分布/首末走向/
  变化步（中间跳过坏档数明说）/最新连续段、warnings 按 code
  出现频次/首末见/最新新增/已消失/全程持续（明细封顶省略
  明说）、慢面频次与逐面耗时中位/最大/最新+总耗时趋势；
  坏存档（坏 JSON/newer/invalid/契约不过）逐份明说跳过不进
  统计，legacy 尽力读 level/warnings 且 performance 缺席时
  慢面未知不写 0；默认读最近 100 份、截断省略明说；只读不
  生成新 snapshot 不存档不轮转。CLI `--trend
  [--archive-dir <dir>] [--trend-limit <N>] [--json]`，目录
  可由 env 历史目录给；无可用存档/含坏存档/最新
  level=error 退出 1、用法错 2）；
  控制台 doctor 历史投影面（overview 第十四面
  `doctor_history`，schema v1 同版本加法：旧十三面缺此面
  仍过 `validate_overview`、diff 按 added 报；只读存档
  目录最近 20 份窗口的份数/最近 level/level 计数/趋势
  （最新 vs 上一份可读）/警告数差/recent 清单，不跑
  doctor、不存档、不建目录，目录路径不进投影；未配置
  计数 null 明说 opt-in、已配置无存档真零、目录读不出
  计数 null、最新坏档趋势 unknown 不拿旧档冒充；
  dashboard Doctor 历史卡同口径渲染）。
- **五十八批**：doctor 趋势告警口径（`trend_alerts` 纯函数 +
  `history_trend` 常带 `alerts`，trend schema v1 同版本加法：
  连续 worsened——最新往回相邻存档 level 逐份升档步数，
  默认 ≥1 步触发，坏档间隔断开明说、error 饱和不算
  worsened、阈值 >2 永不触发明说；新 error code 持续——
  窗口内首次 error 后连续相邻存档都以 error 在场，默认
  ≥3 份触发，窗口首份已 error 不算新、warn 升级算新、
  limit 截断时新旧未知且持续份数只是下限；阈值
  `alert_worsened_steps`/`alert_error_streak` 可调须 ≥1。
  CLI `--trend-alert` 或任一 `--trend-alert-*` 阈值参数
  开启退出码闸：触发退出 1，只加严不放松无可用/坏存档/
  最新 level=error 既有口径，未开启只报告；`--json` 带
  `alert_gate` 明说闸状态）；
  控制台历史面收敛单一事实源（`doctor_history_view` 删自有
  读档判坏逻辑，改调 `history_trend(limit=20)` 组装轻量
  投影：轻量窗口/recent 封顶/error 词表/same→stable 保留，
  坏档分类/level 计数/最新一步方向与 doctor `--trend`
  同账，精确分类带 `error_code`、legacy 份数与兼容状态
  明说，doctor skipped 条目补稳定 `code/timestamp/
  schema_version`；行为变化：契约不过的 current 存档判
  坏档跳过，不再只读顶层当可读）。
- **五十九批**：doctor 趋势导出（`trend_export_rows`/
  `render_trend_export` 把趋势压成同列摘要行：summary 首行
  （存档计数/走向/最新 level/告警触发与原因/errors）+ 每份
  存档一行（point：level、warnings 三计数与 code 清单、慢
  面/总耗时；skipped 坏存档占行带稳定 code 与原因，不静默
  丢行）；CSV（表头、null 空、bool true/false）与 JSONL
  （逐行 JSON、null 保留未知）同行同列，行带
  `export_schema_version=1` 同版本只做加法。脱敏：存档目录
  路径不进导出，自由文本过 diff 同一口径（密钥打码/路径
  只留末段/截断）、清单封顶省略明说、CSV 单元格防公式注入
  （= + - @ | %/制表/回车起头加单引号，JSONL 不改值）；
  旧形状 trend 无 alerts 时告警触发写未知不冒充未触发。
  CLI `--trend --trend-export csv|jsonl` 打 stdout 重定向
  落文件，与 `--json` 同用退出 2、缺 `--trend` 退出 2，
  告警闸注走 stderr 不污染导出流，退出码同 `--trend`
  口径只加严不放松）；
  控制台历史面带趋势告警摘要（`doctor_history.alerts`
  面内同版本加法：status/triggered/reasons 与两规则进度
  直接组装自 `history_trend(limit=20)` 的 alerts 与
  doctor 同账不重判，阈值默认 doctor 常量 worsened
  ≥1 步/新 error 持续 ≥3 份、视图参数可调并明说来源，
  窗口最近 20 份与 doctor 默认 100 份同读法不同窗口；
  控制台只报告不作 `--trend-alert` 退出码闸；未配置/
  目录读不出/无可用样本/最新坏档/阈值非法时
  status=unknown、triggered=null 不冒充未触发，最新
  坏档保留上一份可读 reasons/进度并明说；dashboard
  Doctor 历史卡渲染触发/未触发/未知三态与进度）。

- **六十批**：整合就绪报告刷新至五十九批 + 全量回归归因（276 通过/
  3 基线 bwrap 失败/零新增，纯文档）。
- **六十一批**：doctor 趋势导出原子落文件
  （`write_trend_export_file` / CLI `--trend --trend-export
  csv|jsonl --trend-export-file <path>`：同目录临时文件
  0600 写满 fsync 后 os.link 到终名，终名已存在（普通
  文件/目录/符号链接含断链）明确失败绝不覆盖、不跟随
  链接，并发同写只有一份能落；父目录不存在不创建，格式
  须 `--trend-export` 明示不按后缀猜；落盘成功 stdout
  不打导出、确认与告警闸注走 stderr，落盘失败退出 1
  且不回退打 stdout；趋势退出码口径不变，坏存档/最新
  error/告警闸触发时文件照常落、退出仍 1；目录 fsync
  失败明说耐久性未确认不冒充已耐久）；
  overview 告警阈值 env 透传（`doctor_history.alerts`
  阈值逐项参数 > env
  `AGENT_STACK_CONSOLE_ALERT_WORSENED_STEPS` /
  `AGENT_STACK_CONSOLE_ALERT_ERROR_STREAK` > doctor 默认，
  env 与 `dependencies_env` 同包经 `swarm_overview` 透传，
  注入保 hermetic、真部署设 env 即生效，不必再走 doctor
  CLI 调阈值；来源随摘要明说，混合来源逐项标。env 写错
  （非整数/<1）同参数非法口径：告警 status=unknown、
  triggered=null 带 errors 明说 env 名与原值，其余面
  照常，不静默回默认冒充判定；参数给定时同名 env
  不咨询，env 空白视为未设）。

- **六十二批**：doctor 趋势导出周期轮转
  （`rotate_trend_export` / CLI `--trend --trend-export
  csv|jsonl --trend-export-dir <dir> [--trend-export-keep
  <N>]`：目录显式 opt-in 才创建（flag 或 env
  `AGENT_STACK_DOCTOR_EXPORT_DIR` 配 `--trend-export` 触发，
  显式 `--trend-export-file` 压过 env 走单份，flag 目录与
  单文件同用退出 2）；文件名
  `trend-export-<UTC时间戳>-<序号>.<fmt>` 恒带序号保文件名
  时间序、同名换序号永不覆盖，落盘走六十一批原子写
  （0600/fsync/不跟随链接）；写成功后保留最近 keep 份
  （默认 20，`--trend-export-keep`/env
  `AGENT_STACK_DOCTOR_EXPORT_KEEP` 可调须 ≥1），只删同格式
  严格命名导出，外来文件/另一格式/符号链接永不删，csv 与
  jsonl 各留 keep 份互不挤占；轮转删失败不回滚已落导出
  明说，落盘失败退出 1 不回退 stdout，趋势退出码口径
  不变）；
  控制台历史面带导出状态（`doctor_history.exports` 面内
  同版本加法：趋势导出无登记表，控制台只扫约定目录一层
  ——`export_dir` 参数 > env
  `AGENT_STACK_DOCTOR_EXPORT_DIR`（与本批轮转落目录同
  env）> 存档目录同扫，overview 经
  `doctor_export_dir`/同包 env 透传——逐个验 .csv/.jsonl
  文件头认出真趋势导出，报份数/分格式计数/最近一份
  文件名/格式/大小/修改时间/schema 版本，目录路径不进
  投影；验不过同后缀单列 unrecognized、符号链接不
  跟随、子目录不扫。未配置计数 null 明说未知、目录
  不存在真零、读不出来 null+error，历史未配置但导出
  目录已配置照常给数；note 明说只扫该目录、单份导出
  到别处不可见、份数不是全部导出数；dashboard Doctor
  历史卡渲染份数/最近一份/未知/真零）。

- **六十三批**：doctor 趋势导出显式 stdout 开关
  （CLI `--trend --trend-export csv|jsonl
  --trend-export-stdout`：env
  `AGENT_STACK_DOCTOR_EXPORT_DIR` 部署级 opt-in 下临时
  打 stdout 不必再显式单文件或 unset env——显式开关
  压过 env 轮转目录，本次不建目录、不落文件、不轮转
  删、env keep 不咨询，stderr 明说压过口径不污染导出
  流；须配 `--trend` 与 `--trend-export` 明示格式不猜
  格式，与显式落盘目的地 `--trend-export-file` /
  `--trend-export-dir`、只对轮转有意义的
  `--trend-export-keep`、以及 `--json` 同用都是用法错
  退出 2 不导出；无 env 目录时与默认 stdout 导出同
  口径，坏存档/最新 error/告警闸退出码不变）；
  控制台导出扫描有界化（`doctor_history.exports` 验头
  只做最近优先窗口：同后缀普通文件按 (修改时间,
  文件名) 取最近 `EXPORT_SCAN_LIMIT`（默认 100，
  `doctor_history_view` 的 `export_scan_limit` /
  overview 的 `doctor_export_scan_limit` 参数可调）个
  验头，候选以有界堆保留不全量驻留，符号链接/目录等
  非普通文件不占验头名额、仍全量计 unrecognized；
  超限 `truncated=true` 并明说 candidate/scanned/
  omitted 计数，份数/分格式/unrecognized 为窗口口径
  （下限）不冒充全量数，窗口内认出的最近一份仍是全
  目录最近认出的一份，窗口内零认出且超限时最近一份
  写未知不写真零；`scan_limit` 非法（非整数/<1）导出
  计数 null+error 不回默认冒充扫描过；dashboard 历史
  卡渲染 truncated 窗口口径与省略数，旧响应无
  truncated 键按未截断渲染）。

- **六十四批**：控制台导出扫描上限 env 透传
  （`export_scan_limit`/`doctor_export_scan_limit` 参数
  默认改 None=未给，逐级按参数 > env
  `AGENT_STACK_CONSOLE_EXPORT_SCAN_LIMIT` > 默认
  `EXPORT_SCAN_LIMIT=100` 解析，env 与 dependencies_env
  同包读、overview 注入保 hermetic，真部署 dashboard
  设 env 即生效不必改代码；来源进
  `exports.scan_limit_source`（param/env/default）明说，
  dashboard 历史卡渲染上限与来源、旧响应无来源键不编；
  env 写错（非整数/<1）同参数非法口径：导出计数 null
  + error 明说 env 名与原值、scan_limit 写 null，不静默
  回默认冒充扫描过，参数给定时 env 不咨询、env 空白
  视为未设。行为变化：显式传 `export_scan_limit=None`
  此前判非法，现为未给参数走 env/默认）；doctor CLI
  参数面审计（参数表与 usage 单一事实源收进模块
  `CLI_BOOLEAN_FLAGS`/`CLI_VALUE_FLAGS`/`CLI_USAGE`，
  薄入口 `scripts/swarm-doctor.py` 只引用不复制；统一
  口径：布尔开关重复幂等含 `--diff` 模式 `--json`
  （此前 diff 独严），带值参数重复退出 2 不静默
  last-wins（`--archive-dir` 写两次不再悄悄存进第二
  个目录），值位是已知参数词判缺参数值（`--archive-dir
  --trend` 不再把模式词当目录名劫持模式跑假趋势），
  `--history-keep` 显式给却无存档目录退出 2 不静默
  忽略（env keep 无存档仍不咨询），trend 专属参数缺
  `--trend`/自检专属参数配 `--trend` 明说模式不符，
  模块入口 `main(["--help"/"-h"])` 与薄脚本同口径独立
  退出 0、同用其它参数退出 2；等号形与 `--` 终止符
  不支持、未知参数退出 2）。

- **六十五批**：整合就绪报告刷新至六十四批 + 全量回归归因
  （284 通过/3 基线 bwrap 失败/11 跳过，纯文档）。

- **六十六批**：拓扑投影校验扩面 + checker 面板结果账本投影
  （`flow/topology_projection.check_topology` 只读诊断：
  依赖环/父子环/自环、孤儿（指定根沿 children 不可达）、
  重复 children/depends_on 边、多父引用、缺引用
  （children/depends_on/parent_id 指向集合外）、父子
  不一致、重复 id、非法 id、坏形状逐类明说不抛，healthy
  树 ok 且 issues 空数过为零；多根/无根/指定根缺失时
  可达集写 None 不冒充全可达、孤儿口径不硬判；明细封顶
  counts 是全数 truncated 明说。投影本身仍 fail-closed
  报错、调度裁决不归校验面。控制台 `unit_topology` 带
  `check` 子面（根口径同投影：唯一无 parent_id 者），
  dashboard 拓扑卡渲染校验问题 chips+明细/通过/旧响应
  无 check 写未知不冒充通过）；checker 面板账本投影
  （panel 面带 ledger 只读汇总：投票分布词表外 unknown 桶、
  平票只认 meta.tie 是 bool、无可判样本 tie_rate 写 None、
  辩论轮次/judge/首轮分歧/缺陷/checker 分布封顶明说，
  dashboard 渲染、ledger 缺失写未知不写假 0）。

- **六十七批**：guardrail 账本汇总 + handoff/通信账本汇总投影
  （`apps/swarm_views.handoff_ledger` 第十五面，schema v1
  同版本加法可选面、旧十四面 overview 缺席仍过校验；
  通信账扫队列存量消息：sender_kind→recipient_kind 方向
  分布、发送→收件对封顶、类型/状态/优先级/已读/触发类/
  群发分布、完成类群发违规单列、坏文件计数；handoff 账
  扫各 topic unit 的 handoff.payload 现场校验：outcome
  分布、from→to 方向封顶、校验错误分类、双 ID 完成信号
  与重复幂等键、无/坏 payload 计数、坏 unit 计数。拒绝
  原因口径诚实：矩阵拒绝入队不落盘、历史拒绝无账——
  denied 只在矩阵启用（policy 参数或 env
  AGENT_STACK_COMM_FLOWS 同包读）时按当前声明复核存量
  消息并分类（未声明边/自发/完成类群发/主体非法/空端点），
  未启用/声明非法 denied 写 null 明说不写 0；handoff
  错误同为存量复核。消息正文与 summary 不进投影；队列
  文件与 unit 扫描各封顶 truncated 明说窗口口径，队列根
  不存在真零、读不出来计数 null。dashboard 新增
  Handoff/通信账本卡，面缺失/矩阵未启用写未知不写假 0）；
  guardrail 账本汇总（命中事件/条目分开数、tripwire 类别/
  护栏/同条组合分布、回放 checked/clean/errors 与 markers
  分布、坏子字段计数；input/output 只在命中时落 meta 故
  检查分母未知写 None；误报只认显式裁决标记、未标记计
  unadjudicated、无裁决样本误报率写 None 不把命中当误报；
  修 markers 计数被当理由标签的既有口径 bug）。

- **六十八批**：通信拒绝真账本
  （`gateways/message/denial_ledger.py` 新文件：queue.send
  矩阵拒绝先落一行拒绝事件再抛 CommunicationDenied，
  消息仍不入队不敲门；账本与队列同根
  comm-denial-events.jsonl，AGENT_STACK_COMM_DENIAL_LEDGER
  =off 关闭/设路径改落点，脱敏不存正文——发送/收件标注、
  主体类、类型/优先级、flows.deny_category 稳定分类
  （分类词表收口 flows 单一事实源，控制台复核同口径）、
  脱敏截断理由、正文 sha256 指纹+字符数；轮转共用
  ledger_rotation 写前归档/保留段跨段读。落账失败不掩盖
  拒绝：挂 CommunicationDenied.ledger_error 照常抛、绝不
  放行入队，计数是下限读面明说。控制台 handoff 面
  comm.denial_ledger 真账汇总与存量复核 denied 并列明说
  不相加，矩阵未启用 denied 写未知、真账照常给，账本
  不存在 count 0 只表示账上没有、关闭/无从定位/读不出
  写 null，队列根路径不进投影；dashboard 真账子面渲染
  分类/方向/recent 与五态未知口径。doctor 账本文件面扩
  第五本账 denial（分类分布随行、读不出/坏行进 warnings、
  开关面 comm_denial_ledger），五本账文案同步。矩阵关时
  无拒绝不建账本文件，行为与接线前一致；env 矩阵声明
  本身非法在 check 前抛 ValueError，不进拒绝账）；
  guardrail 裁决回写面（agents/guardrail_adjudication.py +
  scripts/guardrail-adjudicate.py list/mark/history：不改
  转录原行、追加旁路账本 <topic>/guardrail-adjudications.jsonl，
  改判最新生效历史全留、actor 必填 reason 脱敏、只裁真命中、
  目标以 key+序号+内容指纹绑定、指纹对不上不应用计
  unapplied；控制台账本合并旁路裁决覆盖 meta 标记、
  来源分开计数）。

- **六十九批**：拒绝趋势/告警 + guardrail 裁决批量面
  （denial_ledger.denial_trend 只读判定：锚点为账上最新行
  时间、近 1 小时逐分类对前 6 小时基线均值，近窗 ≥10 且
  ≥3× 基线判激增、近窗 ≥20 判绝对爆发，基线覆盖不全未达
  爆发写 unknown、坏时间戳/坏行未触发整体 unknown，阈值
  env 可调写错判 config_error 不回默认；denial_summary 同账
  带 trend，doctor 触发进 warnings 抬 level，控制台同账
  渲染，阈值未实测标定）；裁决批量面（plan_batch 同理由
  精确/子串匹配 dry-run 预览零落账、adjudicate_batch 整批
  单锁追加共享 batch_id 审计、已裁决默认跳过不静默改判、
  include_adjudicated 才改判、超 limit 整批拒绝零落账，
  CLI batch 子命令）。

### 改动面清单（文件域，六十九批累计）

- **新建模块（零撞车面）**：agents/{guardrails,guardrail_adjudication,handoff_filter,tool_approval}.py、
  agents/drivers/{orca,openai_agents,scripted,session_history}.py（base.py 加 session 标记常量）、
  flow/{checker_panel,checker_panel_wiring,decision_gate,topology_projection,
  a2a_delegate}.py、gateways/message/{flows,denial_ledger}.py、
  gateways/external/{agent_card,a2a_client,a2a_push,triggers,trigger_ledger,ledger_rotation,trigger_pump,
  cron_expr}.py、apps/{otel_pipeline,otel_metrics,swarm_views,swarm_doctor}.py、
  contracts/serde.py、runtime/{ast_executor,ast_fallback}.py、
  store/session_items.py、core/token_count.py、
  scripts/{guardrail-calibrate,guardrail-adjudicate,swarm-doctor,session-vacuum}.py、
  config/{triggers,a2a-delegates,tool-approval}.example.json、
  config/schemas/runtime.schema.json、tests/fixtures/guardrail_calibration.jsonl。
- **改既有文件（撞车面，按累计改动量）**：scripts/agent-gateway.py
  （+369/−13，三路由+签名选头+challenge+slash form 缝+账本故障 500+
  入口层落账）、dashboard/console.html（+1413/−2，Swarm 面页十五面+triggers
  开关/账本/轮转+decision expired+审计/session/依赖/gateway/
  doctor 历史/告警摘要/导出状态与扫描截断/拓扑校验/面板·guardrail·handoff 账本/逐面耗时/并行/契约版本渲染）、flow/decision_gate.py（本线新文件，累计
  +1223，含轮转/expired 墓碑）、flow/human_actions.py（+56/−3，审计
  入口收口+轮转）、
  flow/quad_runner.py（+271/−2）、apps/otel_export.py（+171/−20）、
  agents/session.py（+146/−13）、store/topic.py、flow/final_review.py、
  scripts/supervisor.py（+66）、gateways/mcp_tools.py（+67/−1）、
  agents/drivers/api_agent.py（+62/−5）、scripts/mcp-tools.py（+56）、
  store/quad.py、flow/review_loop.py、gateways/model/{__init__,policy}.py、
  scripts/agent-dashboard.py（+30）、scripts/flow.py（+10）、
  flow/{delivery_dispatch,quad_handoff,workstream}.py、
  gateways/message/queue.py（+94/−1，拒绝落账接线）、store/{jsonio,delivery_outbox,
  external_requests,handoff,transcripts,outbox}.py、contracts/port.py、
  apps/config_cli.py、agents/{checker,explorer,manager,planner}.py（JSON 收敛）、
  agents/drivers/__init__.py、bin/agent-stack（一行）、
  pyproject.toml（仅 extras）、docs/{ARCHITECTURE_ZH,TESTING-INVENTORY,
  README}.md（清单计数 103→227）。

### 与其它线撞车风险面

| 面 | 本线触点 | 风险与整合建议 |
|---|---|---|
| quad_runner | decision gate 安全点、F1 面板判位、handoff 裁剪、A2A 委派调用点、主体构造器五处插入（累计 +271/−2） | **最高**：能力/可靠性线同改推进器。插入点均为开关守卫的独立小函数，冲突以保留五处守卫调用为准逐段合并，勿整文件取边；合并后复跑 test_swarm_decision_gate_wiring/panel_f1/a2a_delegate |
| session.py | guardrails 双路径收口 + 工具审批开关/topic/key 穿沙箱 env 白名单（累计 +146/−13） | 高：可移植线动驱动/模型面。收口点单一事实源 `_apply_output_guardrail`；env 白名单三键（TOOL_APPROVAL/_CONFIG/TOPIC）合并时勿丢，丢了 MCP 审批在沙箱内静默失效；复跑 test_swarm_wiring/input_guardrail/tool_approval_cli |
| supervisor | trigger 巡检泵 + A2A push 互斥提示（累计 +66） | 中高：可靠性线动巡检/恢复。两处均为默认关/无配置零行为的周期调用，逐段合并；push hints 关时连账本都不读可作回归判据 |
| dashboard/console | console.html 累计 +1413/−2（Swarm 面页十五面渲染+triggers 开关/账本/轮转+decision expired+审计/session/依赖/gateway/doctor 历史与告警摘要/导出状态与扫描截断/拓扑校验/面板·guardrail·handoff 账本与拒绝真账·趋势/逐面耗时与单卡隔离/并行超时/契约版本、导航 idx 11 未重排 07–10）、agent-dashboard +30（swarm 只读路由、OTel hook 注册）、apps/swarm_views.py 新文件十五面投影 + meta/schema/diff/告警 env/导出扫描（4109 行） | **中高**：产品线同改 HTML。Swarm 页为追加式 section+接线锚点，逐段合并勿整文件取边；导航编号整合时决定是否重排（须连 ph-k 与命令面板一起改）；复跑 test_swarm_dashboard_views/console_api |
| gateway/mcp 脚本 | webhook+agent-card+a2a/push 三条路由 + card security 声明校验/启动自检 + 按 scheme 选签名头/challenge 应答/202 filter_reason + slash form-encoded 缝（仅 triggers 路由）+ 验签拒绝与入口层三态落账/账本故障 500（累计 +369/−13）、mcp-tools 组合根装审批 sink+hook | 中：路由表追加式逐行合并；无配置时行为不变可作回归判据；form 缝勿扩到其它 POST（其余仍 415）；mcp-tools 装配丢了则审批开关开而 hook 未装 fail-closed（会红，不会静默放行） |
| triggers/doctor/账本 | triggers.py 新文件 2052 行（四类归一化+签名变体+平台 payload+事件开关+slash/blocks/attachments+账本落账）、trigger_ledger.py/ledger_rotation.py 新文件、swarm_doctor.py 新文件九面（7009 行，含五本账文件面+审计分布+session 库面+依赖版本面+gateway/magpie 配置面+耗时剖面/schema 校验/snapshot diff/历史存档/趋势/告警/导出落文件·轮转·stdout/CLI 参数表单一事实源/拒绝趋势 warnings）、scripts/swarm-doctor.py 薄入口（--json 自校验/--diff/--diff-latest/--trend/--trend-alert/--trend-export[-file/-dir/-stdout]，参数表与 usage 只引用模块常量）、decision_gate.py 新文件（轮转/expired 墓碑）、human_actions.py 审计入口收口、store/session_items.py 新文件 714 行（三上限+meta 计数表+auto_vacuum 迁移入口）、scripts/session-vacuum.py 新文件、config/triggers.example.json | 低-中：多为本线新文件，撞车在 example 配置、doctor 开关清单与 human_actions 既有审计调用方；平台形状收紧（通用形状喂平台源 400）、新增事件类型默认过滤、受理账本与五本账轮转默认开、session 历史默认有界（500 条/8 MiB/1000 session）整合时须知会；decision 清理段 pending 过期解除阻塞是保留窗口取舍，勿在合并时改回静默丢弃 |
| message queue/flows | flows.py 新文件（矩阵/主体/deny_category 分类单一事实源）、denial_ledger.py 新文件（拒绝真账+趋势）、queue.py +94/−1（拒绝先落账再抛、CommunicationDenied.category/ledger_error 加法属性） | 中：通信/可靠性线同改队列。拒绝落账失败不放行是 fail-closed 口径，合并勿改回静默丢弃或放行；矩阵关时零变化可作回归判据；复跑 test_swarm_comm_denial_ledger/denial_trend/flows_subjects |
| store（topic/quad 及六面） | serde `_record_type` 标记+校验器注册、坏账 fail-closed、list 坏账隔离清单 | 高：可靠性线动 store CAS/epoch。校验器只查出现字段、未知字段放行；合并后拿真实账本副本跑 list() 再上线 |
| 清单文档 | ARCHITECTURE_ZH §14.1 + TESTING-INVENTORY 计数（现 227） | 中：七线都改计数，整合时按合并后 tests/unit 实际文件数重算，勿取任一边数字 |

### 开关清单（新行为默认口径）

默认关（显式开才生效）：`AGENT_STACK_COMM_FLOWS`（通信矩阵）、
`AGENT_STACK_CHECKER_PANEL` / `AGENT_STACK_F1_PANEL`（面板，另有
`_N`/`_MAX_CALLS` 额度旋钮）、`AGENT_STACK_DECISION_GATE`（gate 挡派发）、
`AGENT_STACK_ORCA_APPROVE_PUSHBACK`（裁决回推 Orca approve/deny/send）、
`AGENT_STACK_TOOL_APPROVAL`（工具执行前审批；策略文件
config/tool-approval.json（由 example 复制） 或 `AGENT_STACK_TOOL_APPROVAL_CONFIG` 指定，
无文件=纯动词分类，裁决超时 `AGENT_STACK_TOOL_APPROVAL_TIMEOUT_S`）、
`AGENT_STACK_A2A_DELEGATE=on`（远端委派；声明文件
config/a2a-delegates.json（由 example 复制） 或 `AGENT_STACK_A2A_DELEGATES_CONFIG` 指定，
含 `stream` 选项）、`AGENT_STACK_A2A_PUSH_HINTS`（supervisor 读 push
账本给轮询互斥提示；账本路径 `AGENT_STACK_A2A_PUSH_LEDGER` 可指定）、
`AGENT_STACK_HANDOFF_FILTER`（+`_BUDGET`）、`AGENT_STACK_OTEL_ENDPOINT`
（+`_SERVICE`，不配不上报）、`AGENT_STACK_OTEL_METRICS_ENDPOINT`
（metrics 面独立开关，不配不上报）、`AGENT_STACK_OTEL_LOGS_ENDPOINT`
（logs 面独立开关；也认 `OTEL_EXPORTER_OTLP_LOGS_ENDPOINT` 与标准
generic `OTEL_EXPORTER_OTLP_ENDPOINT`，认证头可由 logs 专用/通用
`OTEL_EXPORTER_OTLP_HEADERS` 与 `AGENT_STACK_OTEL_HEADERS` 提供，
不配不上报）、`AGENT_STACK_AST_FALLBACK=1` 且
`AGENT_STACK_AST_FALLBACK_ACK=not-a-sandbox`（双键）、
session opts `session_items`/`session_replay`（回放额度
`AGENT_STACK_SESSION_REPLAY_MAX_CHARS`）、triggers 需自备 config 目录下
triggers.json（由 example 复制，路径可由 `AGENT_STACK_TRIGGERS_CONFIG`
指定；源级 `signature_scheme`/`slack_events`/`linear_events`/
`github_events`/`slack_slash_commands` 为配置字段非环境开关，
新增事件类型与 slash 白名单默认关、配置开启才受理）、
agent-card 需 `AGENT_STACK_CARD_DESCRIPTION/URL`（缺则 503）。
`AGENT_STACK_ORCA_CONSOLE_QUERY`（控制台 orca 面调 CLI，默认关、
写错词按关；关时连 driver 都不构造）、agent-card security 声明
`AGENT_STACK_CARD_SECURITY=bearer|oauth2|bearer,oauth2`（未声明不
发射；oauth2 需 `AGENT_STACK_CARD_OAUTH_TOKEN_URL`，可选
`..._AUTHORIZATION_URL`/`..._SCOPES`；声明与 gateway 鉴权不一致
拒绝发射 503，前置层终止鉴权须 `AGENT_STACK_CARD_SECURITY_EXTERNAL=1`
显式断言）、A2A OAuth 凭据环境变量
`AGENT_STACK_A2A_OAUTH_CLIENT_ID`/`AGENT_STACK_A2A_OAUTH_CLIENT_SECRET`
（delegate 配置可点名覆盖，只在 card 声明 oauth2 时读）。
Orca/Agents SDK driver 需在驱动配置里显式选型，缺失明确失败；
SDK driver opts `session`/`guardrails`/`guardrails_input_tripwire`
为显式 opt-in，与 session_history 包装层双开明确失败。
Orca 版本 pin `AGENT_STACK_ORCA_PINNED_VERSION` 或 driver opts
`pinned_version`（未 pin/漂移/探不到只警告不拦派发，
`version_check=false` 关探测）；doctor 依赖面 Hermes/OTel/tiktoken/
Agents SDK 版本只读发行元数据或 `--version` 探测、形状面未 import
不探测；doctor gateway/magpie 面只读配置互核不联网。
A2A client 无启用开关（显式调用才联网），`AGENT_STACK_A2A_CLIENT=off`
是硬拉闸（显式调用也拒）；gateway push 回调路由常开但同鉴权、
只落账不建 topic 不推进。控制台 overview 并行投影默认关
（`AGENT_STACK_CONSOLE_PARALLEL` 显式开才并行，关时串行旧口径；
`AGENT_STACK_CONSOLE_PARALLEL_WORKERS` 默认 4、
`AGENT_STACK_CONSOLE_PARALLEL_TIMEOUT_MS` 默认 5000，配置越界/非数
回默认并在 meta 明说；单面超时截断降级不写假 0）。
doctor 历史存档默认不写盘（第五十六批：`--archive-dir` 或 env
`AGENT_STACK_DOCTOR_HISTORY_DIR` 显式 opt-in 才存档，
`--no-archive` 压过 env，保留份数 `--history-keep`/env
`AGENT_STACK_DOCTOR_HISTORY_KEEP` 默认 20；`--diff-latest`/
`--trend` 只读存档，趋势告警退出码闸 `--trend-alert` 默认关、
只报告，开启后触发退出 1 且只加严不放松既有口径，阈值
`--trend-alert-worsened` 默认 1 步/`--trend-alert-error-streak`
默认 3 份；`--trend-export csv|jsonl` 默认打 stdout，
`--trend-export-file <path>` 第六十一批起原子落文件
0600、不覆盖、父目录不创建，失败退出 1 不回退 stdout；
`--trend-export-dir <dir>` 第六十二批起周期轮转落目录
（时间戳+序号命名、保留最近 keep 份默认 20、目录 opt-in
才创建，env `AGENT_STACK_DOCTOR_EXPORT_DIR`/
`AGENT_STACK_DOCTOR_EXPORT_KEEP` 同口径；
`--trend-export-stdout` 第六十三批起显式压过 env 轮转
目录打 stdout，与单文件/轮转目录/keep/--json 同用退出 2）。
guardrail 裁决回写无自动开关（第六十八/六十九批：显式
API/CLI list/mark/history/batch 才落旁路账本，批量须先
dry-run 预览人工确认、已裁决默认跳过，dashboard 只读
无回写按钮，谁有权裁决靠部署侧 actor 约定、系统只留痕
不鉴权）。
控制台 doctor 历史面未配置存档目录时计数 null 明说 opt-in，
告警摘要只报告不作退出码闸（窗口最近 20 份 vs doctor
`--trend` 默认 100 份，同读法不同窗口；告警阈值第六十一批
起 env `AGENT_STACK_CONSOLE_ALERT_WORSENED_STEPS` /
`AGENT_STACK_CONSOLE_ALERT_ERROR_STREAK` 可调，参数 > env >
doctor 默认，env 写错告警写未知不回默认冒充；导出状态
第六十二批起扫约定目录——env
`AGENT_STACK_DOCTOR_EXPORT_DIR`（同轮转落目录）或与
存档目录同扫，只认验过文件头的 csv/jsonl，未配置
计数 null、导出到别处不可见明说；导出扫描上限
第六十四批起 env `AGENT_STACK_CONSOLE_EXPORT_SCAN_LIMIT`
可调，参数 > env > 默认 100，来源随投影明说，env 写错
导出计数未知不回默认冒充）。

**默认开（整合时须知会）**：`AGENT_STACK_GUARDRAILS` 默认
output+input（output 密钥 tripwire 判失败+脱敏、input 只记录；
`=off` 回到接线前）；serde store 校验与 policy/report_failure
落账脱敏无开关常开（坏账由静默吞改明确报错、密钥形状落账打码）；
session 槽位回放额度裁剪常开（默认 12000 字符，短历史不变）；
triggers 受理账本默认开（每次 dispatch 只追加一行脱敏三态记录到
`~/life/trigger-dispatch-events.jsonl`，`AGENT_STACK_TRIGGER_LEDGER=off`
关闭、设路径改落点；账本写失败 gateway 回 500 让对面重试，
受理已建 topic 时幂等键落回同一 topic）；通信拒绝账本默认开
（第六十八批：矩阵拒绝只追加一行脱敏记录到队列根
comm-denial-events.jsonl、正文只存指纹，
AGENT_STACK_COMM_DENIAL_LEDGER=off 关闭、设路径改落点；
落账失败挂 ledger_error 照常拒绝不放行，计数是下限；
第六十九批起拒绝分类激增/爆发进 doctor warnings 抬 level，
阈值未标定、真部署量级无数据，整合时须知会）；
五本账（受理账本 + A2A push 回调账本 + decision gate 账本 +
human-actions 审计账本 + 通信拒绝账本）轮转默认开（第三十七批 ledger_rotation 共用、第三十八批 decision gate 接入、第三十九批审计账本接入、第六十八批拒绝账本接入：写前/创建时 ≥10000 行或 ≥8 MiB 归档现役段、保留最近 3 段，decision gate 清理段 pending 落 expired 墓碑明说过期，
`AGENT_STACK_LEDGER_ROTATION=off` 关闭、阈值/保留段 env
`AGENT_STACK_LEDGER_MAX_LINES/_MAX_BYTES/_KEEP_SEGMENTS`；
轮转失败不丢新行，读面跨保留段、total_lines 只覆盖保留段）；
session_items 历史默认有界（第四十二批：500 条/8 MiB payload/
1000 session 三上限，超限裁最旧/LRU 淘汰最久未更新 session、
单条超 8 MiB 整批拒绝不截断；此前包装层默认无界，整合时须知会；
per-driver opts `session_items_max_items/max_bytes/max_sessions`
可覆盖、显式 None 才 opt-out；淘汰/裁剪累计计数第四十四批落库内
meta 表，旧库迁移时点起算）；doctor snapshot 耗时剖面常开
（第五十二批：九面逐面计时进 performance，单面超默认 1000 ms
逐面进 warnings 并抬高 snapshot level，
`AGENT_STACK_DOCTOR_PERF_WARN_MS` 可调、写错回默认明说；慢机/大账本
可能常态 warn，部署方若把 level 当健康闸整合时须知会）；
doctor snapshot 与控制台 overview 均带顶层 `schema_version=1`
（第五十三/五十四批，同版本只做加法、消费方忽略未知键，
遗留无版本与高于支持版本明说不硬读）；控制台 overview 逐面
错误隔离常开（单面异常只降级该面、计数缺席写未知，其余面照常）。

### 仍开放项（对照表未销账）

- MCP 协议跟进、模型供应聚合：其他线在做，本线不重复。
- A2A OAuth client 侧已实现（第二十一批），现支持
  client_secret_basic/client_secret_post，并按 RFC 8414 metadata 或
  `AGENT_STACK_A2A_OAUTH_TOKEN_AUTH_METHOD` 选择；metadata 缺失/404
  保持 basic，畸形、矛盾或显式方法不被支持时 fail-closed。仅本地
  loopback 假 IdP 验证，真实 IdP 未联调。card 发现面若被 OAuth
  保护仍靠静态 token 拉卡。
  push 回调只落账，消费面只有控制台投影与 supervisor 互斥提示，
  不自动驱动推进（刻意）。
- Hermes/CLI 运行时内部原生工具无逐调用审批拦截点（见功能面表
  工具调用行边界），缓解靠沙箱+toolsets+output 护栏。
- 控制台 swarm HTML 第二十六批已落地、第五十一批扩第十三面 gateway、第五十七批扩第十四面 doctor 历史、第六十七批扩第十五面 handoff/通信账本（console.html #p-swarm 十五面只读渲染，含 orca/push/tool-approval/decision expired/审计/session/依赖/gateway/doctor 历史与告警摘要/拓扑校验/面板·guardrail·handoff 账本 + 逐面耗时/并行/schema 明说；null 写未知不写假 0）；导航编号 11 未重排，真浏览器视觉未验。overview 发射侧未自校验（agent-dashboard 在冻结区未动），坏契约靠 validate_overview/dashboard schema 明说兜底；dashboard 支持版本 v1 在 JS 硬编码，升版须与 OVERVIEW_SCHEMA_VERSION 两处同改。
- triggers 平台面未覆盖：Linear Comment/Cycle/Document 嵌套形状实测、workflow_run `action_required` 等结论当前过滤、release `prereleased`/`released` 当前过滤（published 已覆盖预发布主路径）；Slack blocks/attachments 已提取、slash command 已受理（第三十一/三十二批，真 Slack 未联调）；gateway 入口层三态第三十六批已进受理账本（鉴权层 401/403 与 body 解析失败在进 triggers 路由前，仍不进账本）；真平台直连仍需部署层处理 gateway 鉴权。
- swarm doctor 命令面：`bin/agent-stack` 在冻结区，未接
  `doctor --swarm`；入口是薄脚本 `scripts/swarm-doctor.py`
  （第十九批，`--json` 可选且发射前自校验，`--diff` 对比两份
  已存 snapshot、`--diff-latest`/`--trend`/`--trend-alert`/
  `--trend-export` 历史面，level=error/变差/不可比退出 1）。整合时若要
  并进 doctor 子段，由人审改冻结区时一并做。
- cron 本地墙钟语义，DST 跳变不特殊处理（docstring 明示）。
- doctor 账本文件面第四十一批扩 human-actions 审计账本第四行、
  第四十二批补 action/result 分布、第四十四批补 who/target 分布
  （doctor 与控制台共用口径、尾部窗口真数、词表外/封顶明说）；
  审计历史超保留窗口即被清理，长期归档靠部署层在清理前搬走。
- session_items 不接文件轮转（第四十二批评估：SQLite 状态库语义），
  有界靠三上限裁剪/淘汰；存量 db 的 auto_vacuum 迁移第四十六批
  落地显式 opt-in 入口 `scripts/session-vacuum.py`（无 `--yes`
  只 dry-run，默认备份+integrity/逐行 sha256 前后核对，构造器
  永不自动 VACUUM 大库，doctor 对存量库记 info 指入口）。

### 未证明项汇总（六十九批）

- 真 Orca 桌面端（含只读查询面 `--json` 嵌套形状）、真 Agents SDK
  （handoff/guardrail/session 参数名与 tripwire 异常类名按公开 API
  形状假模块钉住）、真 OTel SDK+collector、真远端 A2A
  agent（含 stream/push 回调）、真 OAuth IdP（basic/post 与 RFC8414
  metadata 形状由本地假服务器钉住）、真 GitHub/Slack/Linear webhook（签名头形状、
  时间窗、payload 形状按公开文档假 payload 钉住；Linear 重投
  webhookTimestamp 是否刷新未实测，60 秒窗可能拒重投）均未联调
  （本环境无）。OTel traces/metrics/logs 已在本机用 otelcol-contrib
  0.142.0 做本地 file exporter 真机联调，但生产外部 collector/后端、
  TLS/鉴权、高吞吐、批量与 partialSuccess 仍未证明；HTTP 5xx、
  重试与 partialSuccess 语义仍由本地 fake HTTP 测试钉住。契约由假
  CLI/假模块/本地假服务器/真 HMAC 测试钉形状，不等于真后端跑通。
  Orca 编排层实验性、命令面快速变动，
  升级前先跑契约测试并 pin 版本（第四十七批 pin/漂移警告已落地，
  真 `--version` 输出形状未联调、探不到报 unknown 不误判 match；
  真 Hermes `--version` 形状、真 gateway/magpie 探活/鉴权、真
  OTel/tiktoken 包形状同样未联调，doctor 只报元数据/配置形状）。
- kyegomez/swarms LICENSE 已直读核实 Apache-2.0（2026-12-22，
  证据与 vendoring 评估见上文未证明项）；维持 Reject 代码是
  质量/依赖取舍，非许可障碍。
- guardrails 注入预筛启发式非安全边界；144 条语料两轮校准后
  语料内 100%/0% 有过拟合风险，真实分布误报率未证明；
  ast 白名单可绕过是官方明示，只作双键 opt-in 降级层。
- checker 面板真模型分歧率无数据（开开关跑真任务才有）；面板
  token 记账仍估算预留，calls 维已记实。工具审批动词分类对
  未知工具默认需审批，真 MCP server 工具面未联调校准。
- serde 校验器对出现字段从严：真实历史账本若有类型漂移字段，
  load/list 会明确报错而非降级——刻意 fail-closed；第十二批旧
  形状样本模拟已过，真生产账本副本仍须验一遍；`_record_type`
  防串文件/形状漂移，不防伪造。
- supervisor 巡检泵与 push hints 未在真 systemd 长跑；webhook/push
  鉴权不弱于现有面（真平台不能带 Bearer 需部署层反代注入，
  不开免 token 后门）。agent card oauth2 声明的真实性依赖部署方
  断言（gateway 不验 JWT，docstring 明示）；doctor 不联网，远端
  card 声明与凭据能否真换 token、平台 webhook 投递地址与 secret
  是否与后台一致不在自检核。dashboard Swarm 页未在真浏览器看
  视觉/布局（Node 验渲染逻辑与转义）；metrics 实时记录 API 仍无
  生产调用点，生产路径是关闭 hook 账本派生（快照语义，同结局
  重复转移只计一次）。受理账本计数是 dispatch 尝试数（平台重试
  是新行、duplicate 明示）非去重事件数，扫描尾部 2000 行窗口
  超窗只覆盖窗口（truncated 明说）；账本轮转第三十七批落地、第三十八批 decision gate 账本接入、
  第三十九批 human-actions 审计账本接入（四本账共用 ledger_rotation：写前/创建时行数/字节阈值归档、保留
  N 段、轮转失败不丢新行、读面跨保留段且 total_lines 只覆盖
  保留段、push 判重窗口=保留窗口；decision gate 清理段 pending expired 墓碑明说过期、墓碑段再被清理后该 gate 不再可查），真长期量级/多进程同写
  轮转交错未实测（交错口径 docstring 明示：行不丢、可能落
  归档段；decision gate 读写同锁串行、doctor 账本无锁快照与轮转改名交错可能报读不出、均未做真双进程压测；审计账本保留窗口即 recover 幂等判定窗口，超窗靠 topic phase CAS 兜底）；dashboard 账本子面第三十六批已渲染、第三十八批补轮转段数/配置渲染（受理账本与 push 账本共用 swLedgerRotation：开/关/配置错误、段数/归档数、行数/字节阈值、保留段，缺失/段数 null 明说未知不写 0，计数只覆盖保留段明说；真浏览器视觉未验，同上）。
  Slack 真重试语义（3 秒超时重投是否同 trigger_id）、blocks 与
  attachments 并存取舍、Linear Cycle 进度 update 高频假设均未实测。
  审计分布（action/result/who/target）只覆盖尾部 2000 行窗口与
  轮转保留段，超窗口/超保留段历史不在 doctor/控制台面；who/target
  按脱敏截断展示形计数，截断同前缀长值并入同一标签，distinct 是
  展示形个数不冒充原文个数。session 三上限是行为变化：单条超
  8 MiB 的会话项整批拒绝（真大工具结果需调 max_bytes）、淘汰即
  失忆重开（保留窗口即续跑窗口）；淘汰/裁剪计数是运维统计不是
  完整性证据（能写库者能改计数），迁移前历史计数无从追溯靠
  counters_since 划清；多进程同库淘汰/计数交错未压测（同事务
  串行口径 docstring 明示）。doctor session 面只读三态打开：
  活跃 WAL 时 mode=ro 会更新 -shm 读标记，严格字节不变只在已
  checkpoint 的 immutable 路径成立；上限实际值 per-driver opts
  决定，doctor 只报默认口径，超默认上限不冒充违规。
- 第五十至五十四批新增未证明项：flaky 修复只在本机空载连跑验证，
  未做真高负载/CI 慢机压测（orca/handoff 的 1s 超时在极慢 CI 上
  仍可能误判）；控制台 gateway/Hermes 面与 doctor 同口径只读配置/
  `--version` 形状，真 Hermes/gateway/magpie 未联调，usable 不证明
  服务在监听或凭据有效；doctor 耗时阈值 1000 ms 是口径选择非实测
  标定，真部署哪面常态超阈无数据；overview 并行真慢面收益未实测
  （默认关，靠 meta 墙钟在部署方实测后决定），超时面已在跑的线程
  不可强杀、后台跑完才释放，某面真挂死时 overview 按时返回但
  进程退出会被拖住，未做守护线程改造；doctor/overview schema
  校验只钉顶层契约，各面内部字段靠同版本加法纪律与各面测试，
  未做逐字段 JSON Schema，存量外部消费方是否忽略未知键未联调；
  doctor diff 是状态摘要非审计级逐字段比对（无 name 的 list 行、
  容器增删只报形状，封顶后省略不展开），脱敏依赖密钥形状与敏感
  键名表，裸口令词/敏感文件名可能漏过，报告外发前仍应人工扫，
  真部署两份 snapshot 的变化量级未实测。
- 第五十五至五十九批新增未证明项：doctor 历史存档并发同存未真
  双进程压测（唯一命名+硬链接不覆盖、轮转删已不存在忽略是口径
  推理，两进程同时轮转保留份数可能短暂多于 keep、下次存档自愈）；
  存档含 snapshot 全文 0600，共享盘仍按部署数据对待；趋势只汇总
  level/warnings/慢面三面，真部署长期存档自然变化量级（计数增长、
  阈值变更混排）未实测，`--trend` 含坏存档即退出 1 是口径选择；
  告警阈值默认（worsened ≥1 步/新 error 持续 ≥3 份）非实测标定，
  真部署存档频率下误报/漏报率无数据，「新」是窗口相对口径
  （窗口外已 error、消失后重现会被判新），告警闸只加严、单份
  error 仍先响，无降噪模式；趋势导出脱敏同 diff 边界（裸口令
  可能漏过、CSV 公式防护 Unicode 同形触发形未实测），summary 与
  point 同表须按 kind 过滤；overview diff 无 CLI 入口（消费方调
  diff_overviews），复用 doctor diff 私有助手、doctor 侧改名会
  当场红；控制台历史面窗口 20 份 vs doctor 100 份同读法不同
  窗口、同一存档判定可能不同，真浏览器视觉未验。
- 第六十至六十四批新增未证明项：导出落文件/轮转并发同写未真
  双进程压测（唯一临时名/序号名 + 硬链接不覆盖、轮转删已不
  存在忽略是口径推理，两进程同轮转保留份数可能短暂多于 keep、
  下次自愈），fsync 耐久性未做断电级实证，Windows 硬链接/目录
  fsync 跳过口径未实测（跨平台 CI 是证据）；轮转只认严格命名，
  手工改名/拷贝进目录的同名形文件会计入 keep 并可能被删，目录
  应专供导出；env 导出目录配格式即触发轮转是部署级 opt-in，
  临时 stdout 须显式 `--trend-export-stdout`（第六十三批）或
  单文件；控制台导出扫描只扫约定目录一层、单份导出到别处不可
  见，最近一份与验头窗口按文件系统 mtime 定序（拷贝/改时间戳
  后非导出生成序），扫描上限 100 非实测标定，枚举/lstat 仍
  O(n)（验头读有界），真部署极端量级未实测；告警/扫描上限 env
  在真部署 dashboard 进程生效未联调（同包注入透传测试钉形状）；
  doctor CLI 参数审计只覆盖参数面形状/冲突矩阵，不含各模式
  语义正确性，真部署脚本调用形未联调。
- 第六十五至六十九批新增未证明项：拓扑校验是结构诊断不自动
  修复，孤儿判定依赖指定根（多根/无根只报根问题、可达未知），
  真部署坏树量级未联调；面板/guardrail 账本只读已落账形状，
  真面板默认关、真模型分歧/平票率与真部署 guardrail 命中
  量级/分布无数据，input/output 检查分母结构性未知（只落
  命中），回放分母只覆盖开回放且有历史保留的轮次，窗口外
  样本不进汇总（截断明说）；误报率要有人真裁才有数——裁决
  无自动/批量自动判定、无控制台回写按钮、actor 鉴权靠部署
  约定，批量同理由不证明同为误报（dry-run 是人工确认面），
  整批原子性靠单锁一次 write+fsync 未做双进程/断电压测，
  批上限 200 未标定，理由匹配对脱敏截断后标签；handoff 面
  历史拒绝在真账启用前仍无账、存量复核不是历史拒绝数，
  真 Orca worker_done 重复投递只由存量 payload 双 ID 重复
  键间接反映；拒绝真账落账失败/关闭期间拒绝不在账上、计数
  与趋势判定都是下限，env 矩阵声明非法不进拒绝账，真部署
  拒绝量级/双进程同写交错未压测；拒绝趋势阈值（近窗 1 小时/
  基线 6 小时/最小量 10/倍数 3/爆发 20）非实测标定，锚点
  是账上最新行、停写后判定冻结不随墙钟衰减（须结合
  latest_at 新鲜度），扫描窗口 2000 行外更早行不进判定，
  doctor 触发抬 level 可能常态 warn（env 可调）；真浏览器
  视觉/布局未验（Node 验渲染逻辑与转义）。

### 行为变化知会（六十一至六十九批，整合时须知会）

- **六十一批**：告警阈值来源混合逐项标——此前只给一个参数笼统
  写「参数阈值」，现写「参数+doctor 默认阈值」等混合来源，消费
  方若按来源文案匹配须同步；导出落文件终名已存在一律失败不
  覆盖，周期导出须给带时间戳文件名或走六十二批轮转目录。
- **六十二批**：设了 env `AGENT_STACK_DOCTOR_EXPORT_DIR` 的部署，
  `--trend-export` 即触发轮转落目录不再打 stdout（显式
  `--trend-export-file` 压过 env，六十三批起
  `--trend-export-stdout` 显式压回 stdout）；轮转只删同格式
  严格命名导出，目录应专供导出使用。
- **六十四批**：显式传 `export_scan_limit=None` 由判非法改为
  未给参数走 env/默认；doctor CLI 三类此前 rc=0/1 的调用现
  退出 2——带值参数重复给出（不再静默 last-wins，靠覆盖传参
  的部署脚本须改成只给一次）、值位是已知参数词（目录真叫
  `--trend` 须写 `./--trend`）、`--history-keep` 显式给却无
  存档目录；反向放宽一处：`--diff` 模式重复 `--json` 由退出
  2 改为幂等。
- **六十六批**：拓扑校验只诊断不改调度裁决（投影仍
  fail-closed）；guardrail markers 计数不再当理由标签进
  分布（既有口径 bug 修正，消费方若按旧标签匹配须同步）。
- **六十七批**：overview 新增第十五面 handoff（schema v1
  同版本加法，旧十四面缺席仍过校验）；denied 是存量复核
  不是历史拒绝数，矩阵未启用写 null 不写 0。
- **六十八批**：矩阵启用时每次拒绝多一次账本 append
  （队列根新文件 comm-denial-events.jsonl + 轮转段，
  默认开、`AGENT_STACK_COMM_DENIAL_LEDGER=off` 关）；
  CommunicationDenied 新增 category/ledger_error 属性
  （加法）；doctor 账本面四行→五行、开关面多一项；
  guardrail 裁决落旁路账本不改转录原行，误报率口径
  改为有裁决才有率。
- **六十九批**：拒绝分类激增/爆发进 doctor warnings
  抬 snapshot level（阈值未标定，env 可调，level 当
  健康闸的部署须知会）；裁决批量已裁决默认跳过、
  改判须显式 include_adjudicated，超 limit 整批拒绝。

## 附录：控制台 swarm 面投影契约与逐批扩面史（原 `apps/swarm/views.py` 模块头，结构收敛迁出）

> 迁出说明：以下为原 views.py 模块 docstring 全文逐字保留，记录十五面来源口径与逐批扩面史；代码侧文件头只留契约摘要，行为口径以代码与测试为准，本文为追溯材料。

三十四/四十一/四十三/四十六/四十八/五十一/五十七批扩面，
第五十二批 overview 逐面耗时/错误隔离，第五十三批 overview
并行投影，第五十四批 overview JSON 契约版本化，第五十六批
overview diff，第五十八批 doctor 历史面收敛单一事实源，
第五十九批 doctor 历史面带趋势告警摘要，
第六十六批 checker 面板结果账本投影，
第六十七批 handoff/通信账本汇总投影）。

把 swarm 复用线落地的机制面（unit 树拓扑投影、decision gate、
checker 面板分歧、触发源派发、tool-approval 待审批单列、A2A
委派记录、A2A push 回调事件、guardrail 预筛命中、Orca task/
worker 查询）投影成控制台可直接渲染的 dict。Orca 面是唯一会
调外部 CLI 的面：显式开关（AGENT_STACK_ORCA_CONSOLE_QUERY）
才调，默认关时连驱动都不构造、不联网不探活。
与 `apps/console.py` 同纪律：

1. **只读**：本模块不写任何状态、不建目录、不持锁。看一眼不能留下
   副作用（decision gate 账本、trigger 状态都只读文件本身）。
2. **读不到写 null，不写 0**：等待时长算不出（时间戳坏）写 None；
   分歧率无样本写 None。0 只在真数过且为零时出现。
3. **每个数字带来源**：拓扑来自 QuadStore 的 unit 记录、gate 来自
   decision_gate 账本、面板分歧来自 topic 事件账本的 `panel` 字段、
   触发源来自 config/triggers.json + 泵状态 + topic 来源标签，
   触发受理计数来自受理账本 trigger-dispatch-events.jsonl
   （第三十四批，受理/过滤/拒绝三态，关闭/读不出计数 null）；
   decision 面带全状态计数与 expired 墓碑、账本轮转段数
   （第四十一批，计数只覆盖轮转保留段，读不出写 null）；
   tool-approval 是 decision gate 账本里 external.source=
   tool_approval 的子集单列；A2A 委派来自 topic 事件账本的
   unit.a2a_delegate.* 事件；A2A push 来自回调账本
   a2a-push-events.jsonl（gateways.external.a2a_push 落账）；
   审计面来自 human-actions.jsonl 审计账本（第四十三批，
   最近行白名单字段脱敏、action/result 分布尾部窗口真数；
   第四十四批 who/target 分布同窗口、与 doctor 共用
   audit_who_target_counts 口径）；session 面来自
   session_items 库（第四十六批，复用 doctor session_states
   只读三态口径：库大小/session 数/条数/累计淘汰裁剪计数，
   读不到写 null、库不存在真零，不读 payload 不验 sha256）；
   guardrail 命中来自转录 meta
   （input_prescreen / guardrail_tripped / session_items_guardrail，
   事件账本无 guardrail 事件，不编造第二来源；第六十七批同面
   带 ledger 账本汇总——命中事件/条目分开数、tripwire 类别/
   护栏/同条组合分布、回放 checked/clean/errors 与 markers
   分布，input/output 检查分母未知写 None；误报只认显式
   裁决标记，未标记不推断、无裁决样本误报率写 None）；Orca 面来自
   agents.drivers.orca 只读查询（task-list + dispatch-show，
   开关关/Orca 缺失时计数写 null 不写 0）；依赖/版本面来自
   swarm_doctor dependency_states/switch_states（第四十八批，
   Orca/Agents SDK/OTel/tokenizer 四项，版本只读发行元数据
   不 import 包本体；Orca --version 只随控制台查询开关探测，
   开关关时版本写未探测/未知，不为看一眼执行外部 CLI；
   第五十一批扩 Hermes CLI 第五项，同探测纪律）；
   gateway/magpie 面来自 swarm_doctor gateway_states
   （第五十一批，只读配置互核不联网：endpoint 只报形状摘要、
   密钥只报设置与否与来源，原文与值永不进投影）；
   doctor 历史面来自 swarm_doctor history_trend
   （第五十七批建面、第五十八批收敛单一事实源：最近 20 份
   窗口与 doctor --trend 同一读法——current 严查契约、
   legacy 尽力读、坏档逐份跳过同口径；不跑 doctor、不
   存档、不建目录；未配置存档目录计数写 null 明说
   opt-in，不冒充零份，目录路径不进投影；第五十九批
   同面带趋势告警摘要，判定直接取 history_trend 的
   alerts 与 doctor --trend 同账，阈值默认 doctor 口径
   （连续 worsened ≥1 步、新 error code 持续 ≥3 份，
   参数可调），控制台只报告不作 CLI 退出码闸；无可用
   样本/最新坏档/阈值非法时告警写未知，不冒充未触发）。

接线：`scripts/agent-dashboard.py` 的 `GET /api/console/swarm`
（可选 `?name=<topic>` 带单 topic 拓扑）。dashboard HTML 第二十六批
已渲染十五面（console.html #p-swarm，只读；null 写未知不写假 0）。

overview 逐面隔离（第五十二批）：十三面逐个计时、逐个兜异常——
单面投影抛错只降级该面（ok=False + 脱敏 error，计数缺席写未知
不写假 0），其余面照常给数，整页不因一面坏账/坏配置全灭；
每面耗时与成败进顶层 meta（faces/total_elapsed_ms/slowest_face/
failed_faces），耗时是本机串行投影实测，不冒充端到端延迟。
KeyboardInterrupt/SystemExit 不吞（进程级信号不是单面故障）。

overview 并行投影（第五十三批）：开关 AGENT_STACK_CONSOLE_PARALLEL
默认关，关时串行旧口径逐字不变；开时十三面进有界线程池
（workers 默认 4、上限十三面数，env/参数可调），单面超
timeout（默认 5000 ms）截断降级该面并明说（timed_out_faces），
结果与 failed_faces 恒按面序组装、与完成序无关。线程不可强杀：
超时面若已在跑会在后台跑完、结果丢弃（各面只读，无写副作用；
store 面各用独立 TopicStore 实例避开 corrupt_topics 共享竞态），
未启动的排队面取消。meta 带 mode/workers/timeout_ms/
wall_elapsed_ms（整页墙钟）与 total_elapsed_ms（各面耗时和，
并行时大于墙钟，两者分开报不混）。配置写错回默认并在
meta.parallel_config_error 明说，不静默当没配。

overview JSON 契约版本化（第五十四批，口径同 swarm_doctor
snapshot 第五十三批）：顶层首键带整数 `schema_version`
（当前 1）。向后兼容口径——同一版本内只做加法（新增面/键/
枚举值），已有键不删、不改名、不改类型；消费方必须忽略
不认识的键，读不到的数仍是 null 不冒充 0。删键/改名/改
类型/改语义等破坏性变更必须升 schema_version。无
schema_version 的旧 overview 是版本化之前的遗留形状
（legacy_unversioned，可能缺新面与 meta），只能尽力读核心
面、不能假装是当前契约；高于本模块支持版本的 overview
明确报 newer 不硬读。`validate_overview` 是契约校验单一
事实源（顶层十三面/meta 形状/JSON 可序列化），
`overview_schema_compatibility` 给消费方判
current/legacy/newer/invalid。dashboard 耗时卡带 schema
口径（遗留/高于支持版本明说），不把旧形状静默当当前契约。

overview diff（第五十六批，口径同 swarm_doctor snapshot diff
第五十四批）：`diff_overviews` 对比两份已存 overview，十三面
+ meta 逐面深 diff（list 行按唯一 name 键匹配），失败面
新增/消失/持续单列，verdict 判 worsened（新增失败面）/
improved（失败面消失且无新增）/changed/unchanged/
incomparable。耗时噪声不进 diff：meta 的 elapsed_ms/
total_elapsed_ms/wall_elapsed_ms/slowest_face 与各面
wait_seconds（墙钟派生、每秒自增）排除并明说，mode/
workers/timeout/ok/skipped/timed_out/error 变化照报。
脱敏与深 diff 复用 swarm_doctor diff 单一事实源（密钥打码、
路径只留末段、敏感键整值脱敏、容器只报形状、条目封顶省略
明说），不另写一份。legacy 尽力比核心面（meta 缺席时失败面
未知、verdict 不靠失败面升降档），newer/invalid 不可比不硬比；
未知新键/新面不比（同版本加法，消费方忽略）。

doctor 历史面（第五十七批）是 schema v1 同版本加法新增的
第十四面：新 overview 带 doctor_history 面与 meta.faces
同名行，旧十三面 v1 overview 缺此面仍过 validate_overview
（可选面口径），dashboard 对缺席面写未知不写假 0；diff
对比新旧时该面按 added 报。趋势只看最近 20 份窗口内可读
存档的 level 与警告数，最新一份坏档时趋势写 unknown
不拿旧档冒充最新。第五十八批读法收敛：本面不再自读
存档判坏档，窗口读法/坏档分类/level 计数/最新一步方向
全部复用 swarm_doctor history_trend(limit=20)，与 doctor
--trend 同账；轻量窗口与本面形状（recent 封顶、error
词表、same→stable）保留，精确坏档分类另带 error_code。
行为变化：契约不过的 current 存档此前本面只读顶层会
当可读，现与 doctor 同口径判坏档跳过。

趋势告警摘要（第五十九批）是 doctor_history 面内同版本
加法新键 `alerts`：triggered/status/reasons 与两条规则
进度（连续 worsened 步数、新 error code 持续份数）直接
组装自 history_trend(limit=20) 的 alerts，不在本面重判；
阈值默认取 doctor 常量（worsened ≥1 步、error 持续
≥3 份），doctor_history_view 参数可调并明说来源。窗口
仍是最近 20 份（doctor --trend 默认 100 份，同读法不同
窗口，截断时新旧未知口径随 alerts 明说）。控制台只
报告：告警触发不改变 overview 成败、更不是 CLI
--trend-alert 退出码闸。未配置/目录读不出/无可用样本/
最新一份坏档（告警只覆盖到上一份可读）/阈值非法时
status=unknown、triggered=null，不冒充未触发；最新坏档
时上一份可读的 reasons/进度保留并明说口径。

告警阈值 env 透传（第六十一批）：overview 此前不透传
阈值，部署方只能走 doctor CLI 调；现 doctor_history_view
逐阈值按参数 > env > doctor 默认解析，env 名
AGENT_STACK_CONSOLE_ALERT_WORSENED_STEPS /
AGENT_STACK_CONSOLE_ALERT_ERROR_STREAK，与 dependencies_env
同包读（overview 注入保 hermetic，未注入读 os.environ，
dashboard 真部署设 env 即生效）。来源随摘要明说（纯
参数/纯 env/纯默认/混合逐项标）；env 写错（非整数/<1）
同参数非法口径：告警 status=unknown、triggered=null 带
errors 明说 env 名与原值，其余面照常，不静默回默认
冒充判定。参数给定时同名 env 不再咨询（写错也不毒化）。

doctor 导出状态（第六十二批）是 doctor_history 面内同版本
加法新键 `exports`：趋势导出（第五十九/六十一批）没有登记
表、落点由调用方给路径，控制台无从知道全部导出——本面
只扫一个约定目录一层（export_dir 参数 > env
AGENT_STACK_DOCTOR_EXPORT_DIR > 存档目录同扫），逐个验
.csv/.jsonl 文件头（CSV 表头列序 / JSONL 首行 summary 形状）
认出真趋势导出，报份数/分格式计数/最近一份（文件名/格式/
大小/修改时间/导出 schema 版本），目录路径不进投影。
验不过的同后缀文件单列 unrecognized 不冒充导出，符号
链接不跟随。未配置任何目录计数写 null 明说未知；目录
不存在真零；读不出来计数 null + error。note 明说只扫
该目录、导出到别处不可见，份数不是全部导出数。

导出扫描有界化（第六十三批）：约定目录里同后缀文件极
多时逐个验头会拖慢 overview，现验头只做最近优先的
有界窗口——同后缀普通文件按 (修改时间, 文件名) 取最近
EXPORT_SCAN_LIMIT（默认 100，doctor_history_view /
swarm_overview 参数可调）个验头，候选只以有界堆保留
不全量驻留；符号链接/目录等非普通文件不占验头名额、
仍全量计 unrecognized。超限时 truncated=true 并明说
candidate_count（同后缀普通文件总数）/scanned_count
（实际验头数）/omitted_count（较旧未验头数）：份数/
分格式/unrecognized 是窗口口径、真实值只会更多（下限），
不冒充全量数。窗口内认出的最近一份仍是全目录最近
认出的一份（未扫的都更旧）；窗口内零认出且 truncated
时最近一份写未知（较旧未扫文件里可能有导出），不写
真零。scan_limit 参数非法（非整数/<1）时导出计数写
null + error 明说，不回默认冒充扫描过。

扫描上限 env 透传（第六十四批）：上限此前只有参数可调，
真部署 dashboard 进程改不了；现 export_scan_limit 参数
默认 None=未给，逐级按参数 > env
AGENT_STACK_CONSOLE_EXPORT_SCAN_LIMIT > 默认
EXPORT_SCAN_LIMIT=100 解析，env 与 dependencies_env
同包读（overview 注入保 hermetic，未注入读 os.environ，
部署设 env 即生效）。来源随 exports.scan_limit_source
明说（param/env/default）；env 写错（非整数/<1）同
参数非法口径：导出计数 null + error 明说 env 名与原值，
scan_limit 写 null，不静默回默认冒充扫描过。参数给定时
env 不咨询（写错也不毒化）；env 空白视为未设。

handoff/通信账本面（第六十七批）是 schema v1 同版本加法
新增的第十五面：旧十四面 v1 overview 缺此面仍过
validate_overview（可选面口径），dashboard 缺席写未知。
两本账只读汇总——通信队列存量消息（方向分布按
sender_kind→recipient_kind 与发送→收件对、类型/状态/已读、
群发与完成类群发违规）与各 topic unit 的 handoff payload
（outcome 分布、from→to 方向、校验错误分类、双 ID 完成
信号与重复幂等键）。拒绝原因口径必须诚实（第六十八批真账本落地后两数并列）：
comm.denial_ledger 是拒绝真账（queue.send 矩阵拒绝时落
comm-denial-events.jsonl，与队列同根、轮转共用
ledger_rotation、正文只存指纹，AGENT_STACK_COMM_DENIAL_LEDGER
可关/改落点），count 是账上拒绝尝试数（落账失败的那次
不在账上、关闭期间的拒绝也不在，计数是下限）；comm.denied
仍是存量消息按当前矩阵（参数 policy 或 env
AGENT_STACK_COMM_FLOWS 同包读）复核的「按当前声明会被
拒」，与真账不是同一数、不相加不互相冒充；矩阵未启用
denied 写 null 明说，真账照常给。账本不存在 count 写 0
只表示账上没有（从未拒绝与账本从未启用读面分不开，
note 明说）；关闭/无从定位/读不出来 count 写 null。
denial_ledger.trend 是第六十九批趋势/激增判定（近 1 小时
对前 6 小时基线均值逐分类，锚点为账上最新行时间；
基线覆盖不全写 unknown 不冒充未激增，与 doctor 同账）。
handoff 拒绝原因来自
payload 现场校验（validate_payload 错误分类），同样是
存量形状复核不是历史事件。消息正文与 handoff summary
永不进投影（只给方向/类型/状态元数据）。扫描有界：
队列文件与 unit 数各封顶 limit、超限 truncated 明说
窗口口径；队列根不存在真零（从未用过），读不出来计数
null + error。handoff_queue_root 参数注入队列根保
hermetic，缺省 env AGENT_STACK_QUEUE 同包读、再缺省
queue.queue_root() 口径。
