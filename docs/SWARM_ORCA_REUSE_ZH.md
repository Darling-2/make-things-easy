# Swarm / Orca 复用对照表（adopt / adapt / reject）

> 2026-12-22 调研结论。范围：GitHub swarm 类多 agent 项目 + orca。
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
| kyegomez/swarms | Apache-2.0（旧 PyPI 元数据曾标 MIT，不一致） | 约 7.5k★，push 活跃但 release 与版本号脱节、质量信号差 | Reject 代码，Adapt 拓扑 | 只借 AgentRearrange 流语法、MoA/投票/辩论裁判拓扑目录 |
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
| 编排调度 | Quad 九态+闸门+经济学，差异化本身 | LangGraph super-step；kyegomez 拓扑目录 | 移植设计（屏障=checkpoint 点、拓扑命名） | 禁止换引擎 |
| 执行后端 | CLI/HTTP/mailbox/API 四驱动 | Orca CLI；Agents SDK | 可选 driver 适配，缺失明确失败 | 本批落地 |
| 测试替身 | fake executor 散布 | Agents SDK ScriptedModel | scripted driver（脚本回复+调用记录） | 本批落地 |
| Guardrails | **缺失**（grep guardrail 零命中） | Agents SDK tripwire（并行、熔断） | agents/guardrails.py，预筛非边界，异常 fail-closed | 本批落地 |
| Agent 间通信 | 文件队列+黑板，无权限矩阵、无群地址 | Agency Swarm flows；Orca 群地址 | gateways/message/flows.py 纯逻辑，默认拒绝未声明边 | 本批落地（queue 接线后续） |
| Decision gate / escalation | needs-human 只有通知清单，无结构化选项/阻塞语义/线程 | Orca decision gate + escalation/question | flow/decision_gate.py：问题/选项/阻塞 unit/裁决人/超时三策略（hold 默认永不自动放行），can_advance 安全点谓词，ask/reply 线程，默认不镜像 needs-human | 第五批落地（quad_runner 咨询谓词接线后续） |
| 交接 handoff | typed handoff 靠正则抠小节 | Agents SDK handoff-as-tool+input_filter；Orca worker_done 双 ID | 类型化交接+上下文裁剪，落权留控制面 | 后续批次 |
| 结构化输出解析 | 四份 JSON 抽取器重复，model 版不跳字符串字面量（已知截断 bug 形状） | —（内部收敛） | 统一 core.jsonx，删三份重复 | 本批落地 |
| Checker 面板 | 单 checker+跨家族盲审 | kyegomez 投票/辩论裁判/MoA | flow/checker_panel.py 纯逻辑，裁决权留程序侧 | 本批落地（接线后续） |
| 工具调用 | ApiAgent 提示词 JSON 仿真（可移植线已补原生 tool_calls） | Agents SDK function tool+needs_approval | 工具执行前审批与 needs-human 同构 | 其他线在做，不重复 |
| MCP client | 手写 stdio，协议停在 2024-11-05 | 官方 MCP SDK | 可选依赖隔离或跟进协议版本 | 其他线在做，不重复 |
| 记忆与上下文 | 三层摄入+FTS5，无向量、无 tokenizer | Agents SDK Session 四方法 | sqlite3 Session 协议移植；tokenizer 可选适配 | 后续批次 |
| 状态持久化 | 文件 JSON+CAS/epoch/outbox | LangGraph checkpoint+serde 白名单 | 审计：src 无 pickle/marshal/yaml.load/eval/exec，动态 import 均固定表；contracts/serde.py 类型白名单信封 + jsonio.read_json_typed 接线，未注册 tag 明确报错 | 第三批落地 |
| 可观测 | 手写 OTel 形状翻译，无真管线 | Agents SDK span 树；OTel SDK | apps/otel_pipeline.py：可选 extras `otel` 真管线（BatchSpanProcessor+OTLP/HTTP，惰性 import），endpoint 显式配置才发、缺 SDK 降级 JSONL 不变、失败有界重试不阻塞；span 类型 agent/generation/function/guardrail/handoff 映射账本/护栏/交接事件，账本仍是事实源 | 第五批落地（真 collector 未联调） |
| 沙箱执行 | bwrap default-deny 本体 | smolagents AST 执行器；E2B | AST 执行器仅作无 bwrap 降级，标注非边界 | 已 vendoring（未接线，sandbox.py 其他分支在动） |
| 模型供应 | 自研 policy/rateplan + external_gateway 只探测 | LiteLLM/magpie 聚合 | 外部进程接入，接通而非再写路由 | 其他线在做 |
| A2A / agent card | **缺失**（零命中） | A2A 协议 | 描述符对外投影 | 后续批次 |
| 配置校验 | 16 个 JSON 手写读，无 schema | pydantic/jsonschema | 不引依赖：validate_json_schema 子集补全（additionalProperties/pattern/数值与长度界/const/type 列表），config_cli 有 config/schemas/*.schema.json 才校验（已附 runtime.schema.json） | 第三批落地 |

## 取舍说明（依赖与隔离）

- 本项目此前 stdlib-only 零依赖。本批**不新增任何运行时依赖**：
  Orca/Agents SDK 走可选 driver（惰性 import/外部进程，缺失明确
  失败），guardrails/flows/panel/scripted 均为 stdlib 设计移植，
  JSON 收敛是删代码。安装面不变。
- 设计移植与代码复制的界线：第一批无 vendoring 代码；所有借鉴在
  模块 docstring 标注来源项目与许可证。第二批 smolagents AST
  执行器已 vendoring（Apache-2.0，保留版权声明，改动清单在
  ast_executor.py 文件头），标注“非安全边界、默认关+显式
  opt-in”，未接线进 sandbox.py 降级路径。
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
- kyegomez/swarms LICENSE 原文未直读（Apache-2.0 与旧 MIT 元数据
  冲突）；本批只借拓扑思想不抄代码，不受影响，动代码前必须直读。
- guardrails 内置启发式是预筛不是安全边界；flows/panel 本批为
  纯逻辑模块，queue/quad 接线在后续批次，接线前不产生行为变化。
