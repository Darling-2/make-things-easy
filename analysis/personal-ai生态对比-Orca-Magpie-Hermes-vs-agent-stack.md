# 个人 AI / 多 Agent 生态深度对比：Orca × Magpie × Hermes × OpenClaw vs agent-stack v6.85.0

> 对比对象：本项目 `agent-stack v6.85.0`（main `edb7c71`）· Orca（stablyai/orca）· Magpie（yetone/magpie）· Hermes Agent（NousResearch/hermes-agent），并以 OpenClaw / NanoClaw / ZeroClaw / nanobot 作生态旁证。
> 对比日期：2026-12-26。
> 口径：外部事实来自当日公开 GitHub/官方文档/第三方横评（版本与 star 快速变动，见附录 A 的置信度说明）；本项目事实取自当前工作树源码与 `docs/STATUS_ZH.md`，不抄宣传口径。
> 结论先行：**四者不在同一层，比较重点不在"谁更强"，而在"谁补谁的位"**。Orca 是面向编码的 Agent 控制面 + IDE；Magpie 是模型供给/路由网关；Hermes 是个人长期运行时的壳 + 渠道 + 记忆；本项目是**确定性的多 Agent 交付控制面与验证内核**。本项目最该借的是"运行时韧性/产品面"的成熟零件，最不该做的是把自己改造成个人助手或桌面 IDE。

---

## 1. 一页结论

### 1.1 层次定位（先摆正，否则对比失真）

```
使用者 / 任务来源
   │
   ├─ 人（桌面 / 手机 / Slack / Linear / GitHub / Telegram…）
   │
   ▼
┌───────────────────────── 入口与壳 ─────────────────────────┐
│ Orca（ADE + Bots + 移动端）    Hermes（Gateway + 多平台 + 桌面） │
│ OpenClaw（Gateway + 多设备节点）                               │
└───────────────┬────────────────────────────────────────────┘
                │ 派发 / 提交
                ▼
┌───────────────────────── 编排与控制面 ──────────────────────┐
│ Orca Orchestration（Run/Task/Dispatch/Decision Gate，模型驱动） │
│ ★ agent-stack（Topic/Quad Unit/C1–F1/预算/验证/交付，程序权威） │
└───────────────┬────────────────────────────────────────────┘
                │ 调用任意执行体
                ▼
┌───────────────────────── 执行体与供给 ──────────────────────┐
│ Claude Code / Codex / Hermes / OpenCode / Gemini…（CLI/HTTP） │
│ Magpie（订阅池 + 路由组 + 协议互译 + 脱敏）                     │
│ 模型供应商（Anthropic / OpenAI / DeepSeek / 本地模型…）         │
└────────────────────────────────────────────────────────────┘
```

- **Orca 与 agent-stack 是最近的"同类"**（都做多 Agent 编排与隔离），但哲学相反：Orca 把编排交给模型协调者 + 人审 diff，agent-stack 把拆分/预算/验证/合并/交付收归确定性程序。
- **Hermes 是上游/宿主**：它可以是 agent-stack 的 `cli` 执行壳（`agents/registry.py` 已发现 `hermes`），也可以是 agent-stack 的渠道层（外部 Hermes 通过 `stack_*` 工具提交与取回执）。
- **Magpie 是供给层**：`gateways/model/external_gateway.py` 已内置 `magpie` 预设（`127.0.0.1:3425/v1`），不需要重造路由网关。
- **OpenClaw 等**代表另一条路线：单 Agent 常驻个人助手 + 渠道生态，与 agent-stack 的"交付可靠性"路线正交。

### 1.2 一句话对比

| 项目 | 一句话定位 | 核心权威 | 优化目标 | 对本项目的角色 |
|---|---|---|---|---|
| **agent-stack** | 把不可靠模型产出转成可审计交付的确定性控制面 | **程序**（状态机/闸门/账本） | 交付正确性、可恢复、可审计 | 本体 |
| **Orca** | 并行调度多个编码 Agent 的 ADE + Bots | 模型协调者 + 人审 + 平台约束 | 编码吞吐、评审效率、随时介入 | 最接近的竞品/对照组；可借编排语义与产品面 |
| **Magpie** | 把多订阅/多账号/多供应商池成统一本地网关 | 用户配置 + 轮换策略 | 订阅利用率、不中断 | 供给层，可直接接入；借供给弹性与脱敏 |
| **Hermes** | 常驻个人 Agent 运行时（记忆/技能/渠道/定时） | 模型循环（单 Agent 自主） | 跨会话连续、个性化、随时触达 | 执行壳与渠道层；借运行时韧性/记忆/技能 |
| **OpenClaw** | 以 Gateway 为中心的个人助手平台 | Gateway + 用户授权 | 渠道生态、多端设备 | 渠道/记忆设计的参照，不作控制面 |

---

## 2. 四个项目画像（事实基线）

### 2.1 agent-stack v6.85.0（本项目）

| 项 | 事实（源码/文档可核） |
|---|---|
| 定位 | 递归 Quad Unit 树 + 确定性闸门的多 Agent 交付系统；`unit.intake_cutover=true`，Quad 是唯一引擎 |
| 规模 | `src/` 233 个 py ≈ 11.5 万行；`scripts/` 110 个 py ≈ 4.1 万行；`tests/` 344 文件；版本 6.85.0 |
| 依赖 | 运行期零第三方依赖（`pyproject.toml` `dependencies = []`）；Orca/Agents SDK/OTel 走可选 driver 或 extras |
| 核心对象 | Topic → 递归 Unit（九态）→ Task；typed spec/handoff/port；C1/C2/E1/C3/C4/F1 六类闸门 |
| 权威机制 | 验收命令、合并、交付、终止、预算均由控制面执行；checker 由控制面派发；默认跨模型家族 |
| 隔离 | 项目级工作区 + task 级轻量 worktree 乐观并发 + 验绿才合入；bwrap 沙箱默认拒绝最小可见 + env 白名单 |
| 失败语义 | 失败局部化（`partial_delivery`）；`replaces_unit_id` 替换；attempt 策略阶梯；`error_fingerprint`；不伪造完成 |
| 记忆/上下文 | 三层递进摄入 + 预算比例装配；Topic 级 FTS5 `search_archive`；`inspect_artifact` 审计逃生舱 |
| 技能 | `skills/` 7 个 SKILL.md（含 `skill-capture` / `skill-authoring` / `reuse-first`），偏人工/模型自觉触发 |
| 调度/触发 | 连续补位 + 价值/老化评分；通用 webhook 触发（GitHub/Slack/Linear 验签）、`cron_expr`、autonomy 双角色循环 |
| 入口 | `bin/agent-stack`、控制台 `/console`（含 cockpit/diagnostics/trace）、HTTP gateway `:9300`、MCP client、A2A client/server、外部 Hermes 工具组 |
| 模型供给 | 自研 policy/rateplan/probe + `external_gateway` 预设（magpie/litellm/ollama/openrouter），按模型排名与配额冷却选路 |
| 可观测 | 账本 + 转录 + 诊断四态（ok/warn/error/unknown）+ OTel 可选导出 + `/api/metrics` |
| 未证明 | 真实 adapter 同预算 pilot（单 Agent vs Quad）未跑；checker 独立性收益未实测；magpie/LiteLLM/Orca/Hermes 真机联调未完成（见 STATUS §4.2/§8） |

### 2.2 Orca（stablyai/orca）

| 项 | 事实（公开资料，2026-12-26） |
|---|---|
| 形态 | Electron/TypeScript 桌面应用 + CLI + 云 Server + iOS/Android App；MIT；约 21.4 万 star（增长极快） |
| 定位 | "ADE（Agent Development Environment）"：并行跑多个编码 Agent 的工作台；不捆绑模型，带自己的订阅（Claude Code / Codex 等 30+ CLI） |
| 编排模型 | **Run**（命名空间/收件箱）→ **Task**（pending/ready/dispatched/completed/failed/blocked）→ **Dispatch**（一次尝试，`worker_done` 生命周期权）→ **Message**（status/dispatch/worker_done/escalation/question/heartbeat）→ **Decision Gate**（阻塞任务等人类裁决）；worker 嵌套深度默认 4 |
| 隔离 | 每任务独立 git worktree（含 SSH worktree、云 VM）；不是安全沙箱，默认给 CLI 加跳过确认参数（与本项目 default-deny 相反） |
| 证据/评审 | 人看 diff、逐行批注、PR 流程、CI 失败回传；没有确定性评分卡与程序化 F1 终审 |
| 记忆/技能 | Bot 级 Markdown：`SOUL.md`（身份）+ `MEMORY.md`（记忆索引）+ AGENTS.md；技能走"混合发现存根"：`SKILL.md` 只存触发条件，完整指南由运行中的 `orca skills get` 按版本取，避免文档与二进制漂移 |
| 触发/渠道 | Bot 定时/事件触发（工作日 9 点、PR、check 失败、webhook）；Slack/Linear/GitHub/Jira 集成；移动端推送"需要你时"；GitHub/Linear/Jira 原生任务 |
| 其他 | 内嵌浏览器 + Design Mode（点元素取 HTML/CSS/selector）；模拟器；插件市场；"能 CLI 就 CLI"（App 能做的 CLI 都能做） |

### 2.3 Magpie（yetone/magpie）

| 项 | 事实（公开资料，2026-12-26） |
|---|---|
| 形态 | Go 单二进制（约 7MB），桌面用 Wails + 系统 WebView；MIT；约 5.2 万 star |
| 定位 | **本地模型网关 + 订阅统一池**，本身不跑 Agent、不做编排 |
| 数据面 | `127.0.0.1:3425` 同端口四套协议：`/v1/chat/completions`、`/v1/responses`、`/v1/messages`（Anthropic）、`/v1beta/models/{m}:generateContent`（Gemini）；流式/tool call/thinking 保真 |
| 供给策略 | 路由组（多账号多套餐归到同一模型名下，小模型按意图分类选路）；账号"最先重置优先"，配额耗尽冷却 30 分钟、429 按 Retry-After 避让、错误退避指数拉长 |
| 控制面 | 精准改写各 Agent 原生配置（JSON/JSONC/TOML/YAML/dotenv 编辑器，保留注释/顺序，原子写，旧值 stash，可切回）；记录写入历史，发现外部改坏就报 **Drift** 告警 |
| 隐私 | 出站脱敏（默认关）：API key/私钥/token/邮箱/卡号在本机替换为 `{{API_KEY_xxx}}` 占位符，回包还原；同一值同一占位符，不碎 prompt cache |
| 入口 | 菜单栏 / 窗口 / TUI / Web UI / CLI / Docker / Termux；70+ Agent 预设与客户端；插件（社区 `magpie-community/plugins`） |

### 2.4 Hermes Agent（NousResearch/hermes-agent）

| 项 | 事实（公开资料，2026-12-26；版本 v1.1.x） |
|---|---|
| 形态 | Python 个人 Agent 运行时；MIT；约 27.6 万 star；单一 `AIAgent` 核心驱动 7 个入口（CLI/TUI/Web Dashboard/Desktop/Gateway/ACP/MCP Server） |
| 循环 | 单主 Agent；`delegate_task` 派生子 Agent（上下文隔离、只回摘要、默认 `max_iterations=50`、并发 3、嵌套深度 1）；迭代预算默认 90 |
| 上下文 | 双层压缩：Agent 压缩器（真实 token，默认 50% 阈值，target 20%，保护尾部 20 条）+ Gateway 会话卫生（85% 安全网）；结构化摘要 + 工具结果修剪 + 边界对齐 + 失败冷却阶梯（60s→300s→900s）；可插拔 ContextEngine（如无损 lcm） |
| 记忆 | 有界 `MEMORY.md`（2,200 字符）+ `USER.md`（1,375 字符），会话开始冻结注入（保 prefix cache）；超限**写入报错不静默淘汰**；SQLite `state.db` + FTS5 全会话检索；可插 8 家外部 memory provider |
| 技能 | 自进化技能：复杂任务后自动生成 `~/.hermes/skills/`；agentskills.io 开放标准；**Curator** 后台策展（stale/archive 定时、LLM 审查保留/修补/合并/归档，从不自动删，pinned 保护） |
| 定时/委派 | Cron 是一等 Agent 任务（相对/间隔/5 字段/ISO；job 可带 skills、可回传平台、可读记忆）；**Kanban** 持久任务板（SQLite + worker 独立进程，替代进程内子代理群） |
| 渠道 | 单体 Gateway 桥接 20–28 个平台（Telegram/Discord/Slack/WhatsApp/Signal/飞书/企业微信/邮件…）；授权顺序：平台全放行 → 白名单 → DM 配对 → 全局放行 → 默认拒绝；斜杠命令 |
| 凭证/供给 | 凭证池：同 provider 多 key/OAuth，429/402/401 分别处理（同 key 重试一次→轮换；402 立即轮换 24h 冷却；401 先刷新 token）；策略 fill_first/round_robin/least_used/random；凭证池耗尽才走跨 provider fallback |
| 安全 | 八层：用户授权 → 危险命令审批（smart/manual/off，超时拒绝）→ 写文件 denylist/沙箱 → 容器隔离 → MCP env 隔离 → 上下文注入扫描 → 跨会话隔离 → 输入净化；硬黑名单在 yolo/无人值守下仍生效 |
| 接口 | ACP Server（VS Code/Zed/JetBrains）、MCP client + MCP server、OpenAI 兼容 API、Webhook 触发 |
| 旁证 OpenClaw | MIT/TS，约 39.7 万 star，Gateway 控制平面（127.0.0.1:18789）+ 50+ 渠道 + 移动端 + 每日笔记记忆 + Dreaming 后台整理 + 向量/关键词混合检索 + Skill Workshop（可一键 Undo）；无确定性交付闸门 |

---

## 3. 十二维深度对比

> 符号：✅ 原生强项 · 🟡 部分/需配置 · ❌ 无或很弱 · ⚠️ 有但不解决同类问题。重点看 agent-stack 与 Orca（同类）以及 Hermes（宿主）的错位。

| 维度 | agent-stack | Orca | Magpie | Hermes |
|---|---|---|---|---|
| **1. 层级** | 编排+交付控制面内核 | ADE+编排+产品面 | 模型供给网关 | 个人 Agent 运行时+渠道 |
| **2. 核心抽象** | Topic / Unit 树 / typed spec·handoff·port / 闸门 / 账本 | Run / Task / Dispatch / Message / Decision Gate / Bot | Provider / Account / Routing Group / Protocol | AIAgent / Session / Profile / Skill / Cron Job / Kanban Task |
| **3. 谁做决定** | 程序掌握拆分、预算、验收、合并、交付；模型只生产与判断 | 模型协调者拆分并派 worker，人审结果 | 配置与轮换策略决定；不涉及任务 | 模型自主循环；用户审批危险动作 |
| **4. 拆分/编排** | 经济学闸门（默认 solo）；C1/C4 结构校验；执行期动态委派；预算信封 85/15 | 模型把大任务拆给 worker（每 task 一 worktree）；嵌套上限 4；联邦 worker | ❌ | 单 Agent；子代理只能回摘要，无 DAG/预算经济学 |
| **5. 隔离** | bwrap 默认拒绝 + env 白名单 + worktree + 验绿合并 | git worktree（含远程/云 VM）；非安全沙箱、默认跳过确认 ⚠️ | ❌（只管模型请求） | 6–8 种执行后端（Docker/SSH/Modal 等）+ 容器隔离；本机默认直连 |
| **6. 验证/证据** | ✅ 客观 verify_commands + 独立 checker + 跨家族盲审 + 交付评分卡 + F1 唯一终审 | 人审 diff/批注/PR；CI 失败回传；无确定性评分卡与程序终审 | ❌ | 工具级审批与测试可跑，但无独立生产者/判断者分离与交付合同 |
| **7. 失败处理** | 局部隔离、替代重开、attempt 策略阶梯、`partial_delivery`、隔离区、治理队列 | task failed 重派、worker 监督、escalation/question；失败处理偏人 | 429/402 冷却轮换、断流重试 | 重试/审批/压缩冷却；崩溃恢复会话；不保证交付完整 |
| **8. 记忆** | Topic 级上下文预算 + FTS5 归档 + 审计检索；**无跨 Topic 用户画像/长期记忆** | Bot 级 `SOUL.md`+`MEMORY.md`（人可读可改） | ❌ | ✅ 有界 `MEMORY.md`/`USER.md` 冻结快照 + `state.db` FTS5 + 外部 provider |
| **9. 技能** | `skills/` 静态 SKILL.md + `skill-capture`（靠自觉/提示）；有进化账本但无技能生命周期 | 安装式 skills；混合存根按版本取指南；社区技能 | ❌（有插件） | ✅ 自动生成+自迭代+Curator 策展+归档，开放标准、可分享 |
| **10. 调度/触发** | webhook（三类签名）、`cron_expr`、autonomy 循环、连续补位调度 | Bot 定时+事件触发（PR/check/webhook）、移动推送 | ❌ | Cron 一等任务 + 20+ 渠道转发 + 会话内并发守卫 |
| **11. 渠道/入口** | HTTP gateway + 控制台 + 外部 Hermes 工具 + MCP/A2A；无原生命中平台 | Slack/Linear/GitHub/Jira + 手机 App + 桌面 | 菜单栏/TUI/Web/CLI | ✅ 20–28 平台 + 桌面 + TUI + Web + ACP + MCP + 语音 |
| **12. 模型供给** | 自研 policy/rateplan/probe + 外部网关预设（含 magpie `:3425`）；**无显式同 provider 多 key 池** | 自带订阅，各 CLI 各自管 | ✅ 路由组/账号池/协议互译/配置修改/脱敏 | ✅ 凭证池 + fallback + 30+ 供应商 |
| **13. 安全** | 默认拒绝沙箱、冻结区、工具审批、输出护栏、脱敏落盘；出站 prompt 未脱敏 | 权限升级重试；**非安全边界** | ✅ 出站脱敏占位符（默认关） | ✅ 八层（授权/审批/写保护/容器/MCP/注入扫描/会话隔离/输入净化） |
| **14. 可观测** | 账本/事件/转录/四态诊断/OTel/metrics；只读控制台 | 会话/任务/diff/用量面板 | 成本与路由面板 | 会话库/日志/仪表盘/分析页 |
| **15. 产品化** | CLI+setup+doctor+控制台；安装/升级/文档仍在硬化 | ✅ 桌面/手机/插件/市场/自动更新 | ✅ 一键安装/多形态 | ✅ 全套桌面/移动?/安装/迁移器 |
| **16. 外部代码复用** | 只借设计 + 可选 driver；零运行时依赖 | ⚠️ 自身是产品，可被驱动 | 可作为外部进程接入 | 可作为执行壳/渠道/工具服务 |

**读表要点（四个不对称）**

1. **权威归属相反**：Orca/Hermes 的编排与终止权在模型协调者（Orca 还加人类审批）；agent-stack 的拆分/预算/验证/合并/交付/终止全在确定性代码。Orca 的 Gate 只为"纠偏/升级"服务，不是"每个节点都过独立闸门"。
2. **记忆层级不同**：本项目是"树内、按 Topic、按预算"的信息流治理；Hermes/Orca 是"跨会话、按 Bot/用户"的长期人格/偏好记忆。两者解决的完全不是同一个问题，不能互相替代——但也意味着本项目确实缺一个**用户级长期记忆层**。
3. **验证深度不同**：本项目有"验绿才合并 + 合并后复验 + 根终审 + 确定性评分卡"；Orca 依赖人看 diff；Hermes 只有工具审批。这是本项目最硬、且外部没有的护城河。
4. **产品面差距明显**：渠道、移动端、桌面、技能生态、安装体验、迁移器，Orca/Hermes/OpenClaw 都远超本项目。这属于"要不要补"的战略选择，而不是技术债。

---

## 4. 相同点（殊途同归的部分）

1. **都承认"模型不可信"**：Orca 用 worktree + 人审 + Dispatch 生命周期权威；Hermes 用审批/沙箱/硬黑名单；Magpie 用配置 stash/drift + 脱敏；本项目用程序权威 + 独立检查者。差别只在"不信任之后由谁裁决"。
2. **都用 Markdown/文件作为可读契约**：本项目 `SKILL.md`/`BRIEF.md`/`RESULT.md`/`handoff`；Orca `SOUL.md`/`MEMORY.md`/`SKILL.md`；Hermes `MEMORY.md`/`USER.md`/`SKILL.md`；OpenClaw `SKILL.md`/`MEMORY.md`。文件即事实、人可读可改、可进 git——方向一致。
3. **都做任务隔离**：本项目 worktree + bwrap；Orca worktree/远程/云 VM；Hermes 多执行后端与容器。
4. **都不锁模型/供应商**：本项目执行壳 + 多 driver + 外部网关；Orca 接 30+ Agent CLI；Hermes 30+ 供应商。Magpie 则是把这条推到极致的供给层。
5. **都有多 Agent 协作抽象**：Run/Task/Dispatch/Decision Gate（Orca）↔ Topic/Unit/闸门（本项目）；父 Agent + `delegate_task` + Kanban（Hermes）。命名不同，问题同源。
6. **都在往"证据/可观测"走**：Orca 的 dispatch/message 账本、Hermes 的 `state.db` 与轨迹、本项目的账本 + 转录 + 诊断。只是本项目的账本是**闸门与预算的事实源**，而不只是日志。
7. **都有开源许可优势**：四者均为 MIT，可合法学习与复用；本项目一贯只做"设计移植或可选外部进程"，不让外部代码进运行时依赖。

---

## 5. 本质不同点（四条分水岭）

| 分水岭 | Orca / Hermes / Magpie | agent-stack |
|---|---|---|
| **A. 控制权** | 模型或用户是调度者；平台提供容器与护栏 | 程序是调度者；模型是生产者与判断提供者之一 |
| **B. 优化目标** | 吞吐 / 个人连续性 / 订阅利用率 | 交付正确性 + 可恢复 + 可审计（宁可不交付也不伪造） |
| **C. 时间尺度** | 常驻、长记忆、多会话连续（天~年） | 任务生命周期（小时~天），按 Topic 隔离，交付后收口 |
| **D. 产品形态** | 面向人的完整产品（UI/渠道/移动/市场） | 面向"自动化交付"的内核 + 控制台（可被任意壳驱动） |

由此推出战略判断：

- **不要**把 agent-stack 改成另一个 Orca/Hermes（补 UI/渠道/记忆会稀释确定性内核，且是红海）。
- **要**把它做成"**任意壳都能调用、且可信**的交付内核"：对外暴露 MCP / HTTP / ACP / 外部工具组（已有大半），让 Orca 当 IDE、Hermes 当个人壳与渠道、Magpie 当供给层——本项目提供它们都不擅长的"程序化验收 + 预算 + 交付审计"。
- **要**补齐内核自身的运行时韧性（供给弹性、出站脱敏、会话内压缩、技能生命周期、全局检索、存活判定语义），这些借来就能用，不改变定位。

---

## 6. 本项目的真实短板（按杀伤排序，带证据）

| # | 短板 | 证据 | 外部参照 |
|---|---|---|---|
| 1 | **真实交付能力未证明** | `eval/` 只有 fake pilot；README/STATUS 明说"同预算单 agent 对照未跑" | Hermes 有 RL 轨迹与真实用户量；Orca 有日更实战 |
| 2 | **同 provider 多凭证缺失** | `grep credential_pool` 在 `src/` 无命中；`rateplan/policy` 只有按模型/provider 标签的配额与冷却 | Hermes 凭证池；Magpie 账号池/路由组 |
| 3 | **出站 prompt 未脱敏** | 脱敏覆盖 transcript/ledger/`policy` 落盘；未见发送前把密钥替换占位符、回包还原（`mask_secret` 无命中） | Magpie 隐私脱敏占位符 |
| 4 | **会话内上下文治理偏薄** | `agents/context.py` 有 `ContextTracker`（读 Hermes db、`should_handoff`、压缩计数）与 `context_budget.py`（跨 Unit 三层摄入）；但缺少自有的结构化摘要/双阈值/失败冷却策略，深度依赖外部 Hermes 壳 | Hermes 双压缩 + 冷却 + 后台预备摘要 |
| 5 | **技能生命周期缺失** | `skills/` 7 个静态 SKILL.md；`skill-capture` 靠提示触发；有 `flow/evolution.py` 账本但无"自动沉淀→审查→版本→撤销→归档"链 | Hermes 自动技能 + Curator；OpenClaw Skill Workshop Undo |
| 6 | **跨 Topic 无检索/无用户长期记忆** | FTS5 只在 Topic 级（`flow/context_budget.py` / `quad_artifacts.py`）；无 `USER.md`/长期偏好/跨 Topic `session_search` | Hermes `state.db` FTS5 + `USER.md`；Orca Bot `SOUL/MEMORY` |
| 7 | **存活/放弃语义不够显式** | 有 lease/attempt 账本/事件；但没有"静默、超时、unverifiable 都不构成退出证据"的统一谓词与 `worker-abandon` 对应物 | Orca dispatch `worker_done` + `worker-abandon` |
| 8 | **产品面/入口厚重不均衡** | `bin/agent-stack` 仍是 ~1991 行 bash；`scripts/` 110 个入口；无原生渠道适配、无移动端 | Orca/Hermes 产品面完整；本项目定位不同，但入口契约可收敛 |
| 9 | **文档与代码漂移风险** | 多轮重构后需 `docscheck`/`STATUS` 手工同步；已有闸门但靠人工维护基线 | Orca 混合技能存根（活文档按版本取） |
| 10 | **技能/知识可移植性弱** | 本项目 skills 非 agentskills.io 标准形态；外部技能无法直接复用 | Hermes/OpenClaw 都走开放 `SKILL.md` 标准 |

---

## 7. 可复用 / 参考引入清单（核心）

> 判定沿用本项目 `adopt / adapt / reject` 口径；所有条目默认**不新增运行期第三方依赖**、**默认可关或行为不变**、**带账本与测试**。成本估计：S ≤ 2 天，M ≈ 3–5 天，L ≈ 1–2 周（单人，含测试，不含真机联调）。

### 7.1 总表

| ID | 来源 | 能力 | 我方现状/缺口 | 落点模块 | 方式 | 优先级 | 成本 |
|---|---|---|---|---|---|---|---|
| **R1** | Hermes 凭证池 + Magpie 路由组 | 同 provider 多 key/OAuth 池 + 429/402/401 语义 + 冷却策略 | 有配额/冷却/同名键合并，无显式多凭证池 | `gateways/model/`（新增 `pool.py` 或扩 `supply.py`） | Adapt | **P0** | M |
| **R2** | Magpie 隐私脱敏 + Hermes 硬黑名单 | 出站占位符脱敏/回包还原；审批关闭时硬黑名单仍生效 | 落盘脱敏已有；出站未脱敏；审批 off 待核 | `agents/session.py`、`gateways/model/`、`agents/tool_approval.py` | Adapt | **P0** | M |
| **R3** | Hermes 双层上下文压缩 | 结构化摘要、工具结果修剪、边界对齐、失败冷却、后台预备 | 仅有预算/追踪/交接，缺自有压缩策略 | `agents/context.py`、`agents/session.py`（API 壳优先） | Adapt | **P1** | M |
| **R4** | Hermes Curator + OpenClaw Undo | 技能自动沉淀 → 审查 → 版本化 → 撤销 → 归档（绝不自动删、pinned 保护） | 有 `skills/`、`evolution.py`、`skill-capture`，缺生命周期 | `flow/lessons.py` / `flow/discovery.py` / 新 `flow/skill_curator.py` + `skills/` | Adapt | **P1** | M–L |
| **R5** | Hermes `session_search` + 记忆分层 | 跨 Topic 只读 FTS5 检索；有界 `USER.md`/偏好记忆（超限报错不静默淘汰） | 仅 Topic 内 FTS5，无跨 Topic/用户画像 | `store/` 新 `global_index.py`、`ports/`、`apps/console` | Adapt | **P1** | M |
| **R6** | Orca Dispatch/abandon | Dispatch 为尝试级生命周期权威；静默/超时/`unverifiable` 不构成退出证据；可 abandon 不杀进程 | attempt 账本/lease 已有；缺统一"不可验证存活"谓词 | `flow/attempt_ledger.py`、`flow/quad_schedule.py`、`flow/quad_runner.py` | Adapt | **P1** | S–M |
| **R7** | Orca 混合技能发现存根 | 存根只留触发条件，权威指南按运行版本从 CLI 取，治"文档与二进制漂移" | docs/STATUS 需手工同步；已有 docscheck 但非活文档 | `skills/*/SKILL.md`、`scripts/`、`bin/agent-stack` | Adapt | **P1** | S |
| **R8** | Orca CLI-first parity | 控制台/服务能做的动作 CLI 都能做且同契约（JSON） | CLI 入口多但契约不齐（~1991 行 bash） | `bin/agent-stack`、`scripts/` | Adapt | **P1** | M–L |
| **R9** | Magpie 协议互译入站 | 同端口接 Anthropic Messages / OpenAI Responses / Gemini 形状 | 外部提交仅自有 HTTP schema；出站只 OpenAI 兼容 | `gateways/external/` 或明确交给 Magpie | Adapt / 明确不做 | **P2** | L |
| **R10** | Hermes ACP Server | 编辑器（VS Code/Zed/JetBrains）原生接入 agent | 已有 MCP client/server 与 HTTP gateway，无 ACP | `gateways/` 新 `acp_server.py`（可选） | Adopt（可选） | **P2** | M |
| **R11** | Hermes 渠道配对/授权模型 | 白名单 + DM 配对 + 明确拒绝的授权顺序 | 控制台有令牌/Origin 校验；gateway 无"配对/白名单" | `gateways/external/`、`scripts/agent-gateway.py` | Adapt | **P2** | S |
| **R12** | Magpie 配置精修 + Drift | 保留注释的 AST 改写、原子写、stash 回滚、外部改动告警 | 有 `config validate` 与原子写，无改写外部 Agent 配置的能力 | `config_cli`、新 `ops/config_edit.py`（仅当要写外部配置时） | Adapt | **P2** | M |
| **R13** | Hermes `claw migrate` | 迁移器：`--dry-run` 预览 + 恢复点备份 + 冲突策略 | setup/doctor/profile 已有；升级/迁移路径待补 | `scripts/agent-stack upgrade/migrate` | Adapt | **P2** | S–M |
| **R14** | Hermes 凭证池语义（细） / Magpie 重置优先 | 429 同 key 重试一次再换、402 立即换 24h、401 先刷新；"最先重置优先"选号 | R1 的子项，可并做 | `gateways/model/pool.py` | Adapt | P0 内 | — |

### 7.2 P0 详解

#### R1 同提供商凭证池 + 路由组降级

- **外部怎么做**：Hermes 在 `auth.json` 的 `credential_pool` 存同 provider 多凭证，四种策略（`fill_first` 默认 / `round_robin` / `least_used` / `random`）；以 429/402/401 分类处理，凭证池耗尽才跨 provider fallback；换 key 会重置 provider 侧 prompt cache，所以非必要不换。Magpie 把它做成"路由组"：多个账号/套餐挂同一模型名下，按"最先重置优先"，配额耗尽冷却 30 分钟，429 按 `Retry-After` 避让。
- **我方现状**：`gateways/model/policy.py` 已有按"模型名"聚合冷却键（`_sibling_keys` 修过同请求多标签重复冷却的真 bug）、`rateplan.py` 有配额/日切/headroom/`blocked`、`supply.py` 做选路与降级；缺的是**同 provider 多凭证**这一层。
- **落点设计**：
  1. `gateways/model/pool.py`：纯标准库。数据放 `config/private/credentials.json`（gitignored）或环境变量，只存 `id/label/provider/priority/state/counters`，**不落明文密钥**；密钥仍从 env 取。
  2. 错误语义表（对齐 Hermes，同时兼容 `rateplan`）：429 → 同 key 重试一次 → 换 key（冷却 1h）；402 → 立即换（冷却 24h）；401 → 先尝试刷新（若登记了 refresh 方式）→ 失败换 key；`Retry-After` 优先于固定冷却。
  3. 策略默认 `fill_first`，可配 `round_robin/least_used`；换 key 事件写账本（`attempt_ledger` 的旁路事件），供诊断页统计"因凭证轮换产生的成本/延迟"。
  4. 默认关：`AGENT_STACK_CREDENTIAL_POOL=off`（无池时行为与现在逐字节一致）；只有显式配置了多凭证才启用。
- **约束/不变量**：事件账本追加；密钥只报"有无/指纹"；换 key 不改变 attempt 的身份与预算归属；不引入新依赖；与 `policy._sibling_keys` 不冲突（池是 key 维度，policy 是 model 维度）。
- **验收**：假 provider 按错误码脚本回放（429×2、402、401+refresh、Retry-After）；单凭证路径回归现有 `policy/rateplan/supply` 测试全绿；`privacy-scan` 无明文密钥；账本可被诊断页读出"轮换次数/冷却中凭证数"，读不到写 `unknown` 不写 0。
- **边界**：Magpie 已经是成熟实现——**优先把 Magpie 接成外部供给（已有预设）**，R1 只解决"不经 Magpie、直连多 key"的场景。

#### R2 出站隐私脱敏 + 不可绕过的硬黑名单

- **外部怎么做**：Magpie 在请求离开本机前，把 API key/私钥/token/邮箱/卡号替换成 `{{API_KEY_xxx}}` 等占位符，回包（含流式与 tool call 参数）再还原；同一值永远同一占位符以保 prompt cache；脱敏失败直接拦请求。Hermes 的硬黑名单即使 `--yolo`、`approvals.mode: off`、cron 无头模式也拒绝极端破坏命令（不可逆清盘、fork bomb、写块设备）。
- **我方现状**：`agents/session.py`、`guardrails.py`、`policy.py` 等有落盘脱敏（JSON/JWT/DSN/Cookie）；但**请求体发往上游前没有占位符化**；`tool_approval` 的 off 档是否仍保留硬黑名单需核对（见 §6 #2/#3）。
- **落点设计**：
  1. `agents/guardrails.py` 或新 `ports/masking.py`：纯函数 `mask(text) -> (masked, map)` 与 `unmask(text, map)`；正则窄而保守（高置信模式才替换，避免误伤代码/日志）；占位符形如 `{{SECRET_<kind>_<n>}}`，同值同号（会话内映射表），映射表不落盘、不写转录。
  2. 接线：`agents/session.py` 调模型前 mask prompt，收到回复（含流式增量缓冲到完整段后）unmask；tool call 参数同样处理；失败时按策略 `fail-closed`（拒绝发送）或 `fail-open`（记录并放行），默认 `fail-closed` 但可由环境变量切换。
  3. `agents/tool_approval.py`：在 `off`/无人值守下仍保留一张**极短硬黑名单**（纯危险模式，不含业务命令），匹配即拒绝并写账本；明确写进 docstring"off 只关审批，不关硬黑名单"。
- **约束/不变量**：不改变消息语义与 token 计数口径；脱敏不得把 usage 统计打乱；占位符不进入账本/转录；失败事件可观测。
- **验收**：语料测试（key/私钥/邮箱/卡号/误伤样例：代码里的 `user@host` 邮箱形状要看策略）；往返还原逐字节一致；流式与 tool call 参数覆盖；`off` 下硬黑名单命中用例必须拒绝；现有 guardrail 校准语料不回归。
- **风险**：脱敏会改 prompt 文本，可能轻微影响模型理解（Magpie 也默认关）；因此**默认关**，配置开启并在日志写明。

### 7.3 P1 详解（摘要版）

#### R3 会话内上下文压缩（Hermes）
- 现状：`agents/context.py` 的 `ContextTracker` 已经能读外部会话库、算占比、`should_handoff()`、统计压缩次数；`flow/context_budget.py` 管的是**跨 Unit 的三层摄入**，不是单会话内增长。
- 借：双阈值（主压缩 50%、网关/入口卫生 85% 安全网）、结构化摘要模板（头部保系统提示 + 摘要 + 受保护尾部）、先修剪旧工具结果（免费）再调辅助模型、摘要预算按上下文比例（下限 2k token、上限窗口 5%）、摘要失败冷却阶梯（60/300/900s，持久化）、摘要模型窗口 ≥ 主模型。
- 落点：`agents/session.py` 的 `api` 壳/自有循环优先（`api_agent` 有完整消息历史）；CLI/Hermes 壳仍交给外部会话自身压缩，不重复实现。
- 验收：假摘要器测试（正常/失败/窗口不足/超限）、冷却持久化、压缩后消息角色合法（无连续同角色）、token 账单调不变；默认关 `AGENT_STACK_SESSION_COMPRESS=off`。

#### R4 技能生命周期（Hermes Curator + OpenClaw Undo）
- 现状：`skills/` 是静态文件；`flow/evolution.py` 是提议账本；`skill-capture` 是写给模型的规范文档。
- 借：任务终态/成功复盘后，由确定性信号（例如：失败重试次数、返工轮次、新踩的坑）触发"技能草稿"；草稿必须经独立检查者审查才进 `skills/`；每次修改旧版进 `.archive/` 可 Undo；周期性策展（stale/archive 阈值、LLM 审查保留/合并/归档、**绝不自动删**、`pinned` 保护）。
- 落点：`flow/skill_curator.py`（只读扫描 + 状态机 + 账本），写入走现有 `store` 原子写；与 `proposal_lineage` 共用立项/对账。
- 验收：撤销后逐字节还原；pinned 不可改；坏文件隔离不砖库；策展提案必须过检查者；`hygiene` 不把 `.archive/` 当死代码。

#### R5 跨 Topic 检索 + 有界用户记忆
- 现状：Topic 级 FTS5 只覆盖单 Topic。
- 借：Hermes 的 `session_search`（SQLite + FTS5 全会话，按需检索摘要/片段）+ 有界 `USER.md`（1,375 字符）与 `MEMORY.md`（2,200 字符）——**超限报错不静默淘汰**，会话开始冻结注入保 prefix cache。
- 落点：`store/global_index.py`（只读旁路，索引写入不阻塞主链）；`~/.agent-stack/profile/USER.md` 这类**人可读文件**，经显式开关注入到规划/执行提示；读不到就写 `unknown`。
- 价值：解决"上次那个同类任务怎么失败的、哪个策略有效"跨 Topic 不可见；也是把 `attempt_ledger` 的统计经验变成可读知识。
- 风险：用户画像会漂移/污染；必须人可编辑、可撤销、有字节上限、写失败报错；默认关。

#### R6 Dispatch 级存活与 abandon 语义（Orca）
- 借：Orca 明确"静默、超时、`unverifiable` 都不提供退出证据"；`worker-abandon` 可以撤销指派而不杀进程。本项目已有 attempt 账本、租约、事件；建议补一个统一谓词 `liveness_verdict(unit/attempt) -> alive | exited | unknown`，调度器与诊断页共用；`unknown` 不当作 `exited`（不释放槽位、不推进依赖），只在策略允许时走"放弃并重派"。
- 价值：防止"子进程卡死但被当成结束"或"槽位泄漏"；与现有容量准入直接相关。
- 验收：假进程超时/无心跳/不可探测三态测试；诊断页把 `unknown` 与 `exited` 分列，查不到写 `unknown` 不写 0。

#### R7 混合技能存根（Orca）
- 借：`SKILL.md` 只保留 name/description/触发条件；完整指南由 `agent-stack skills get <name>` 从二进制/运行版本里取。现状 `skills/*/SKILL.md` 是全文，随版本漂移风险；docscheck 只能查引用不能查一致性。
- 落点：`skills/` 拆成存根 + 权威正文；`bin/agent-stack skills get` 子命令；`docscheck` 校验每个存根都有可执行入口。
- 价值：低风险高收益，顺带把"畸形/失效文档"变成运行时取不到即报错。

#### R8 CLI-first parity（Orca）
- 借：Orca 承诺"App 能做的 CLI 都能做"，且 `--json` 输出同一批字段、失败非零退出并写 `error: <code>: <message>`。
- 现状：`bin/agent-stack` ~1991 行 bash；`scripts/` 入口多、契约散；控制台部分动作只走 HTTP。
- 落点：先立"动作—CLI 子命令—JSON 字段"清单（从 `op`/控制台动作反查），再逐步把 bash 逻辑迁到 Python 子命令，`bin` 只做转发；每迁一个加契约测试。
- 价值：不增加产品面，但让任意壳（Orca/Hermes/CI）可靠调用；也顺带减掉 bash 维护税。

### 7.4 P2（按需，不着急）

| ID | 内容 | 建议 |
|---|---|---|
| R9 | Magpie 式协议互译入站 | 若目标只是"让 Claude Code/任意 Agent 把任务交给 agent-stack"，**让 Magpie 做协议层**，本项目只暴露一个自有 HTTP schema + MCP 工具即可；不自己写四套协议（避免重造 Magpie）。 |
| R10 | ACP server | 有编辑器集成需求再做；MCP 已覆盖大部分工具调用场景。 |
| R11 | Gateway 配对/白名单授权 | 现已有令牌/Origin/Host 校验；若开放给多人/多设备，补 Hermes 式"白名单 → 配对码 → 默认拒绝"，且默认拒绝。 |
| R12 | 配置精准改写 + Drift | 只有当本项目开始自动改外部 Agent 配置（如给 Claude/Codex 注入 MCP）时才需要；否则只把 "Drift 告警" 思路用到 `config validate`：配置被外部改坏时显式告警不静默覆盖。 |
| R13 | 升级/迁移器 | `setup --init`/`doctor` 已有；补 `upgrade --dry-run` + 升级前恢复点（对齐 Hermes migrate 的 dry-run/恢复点），运维友好。 |
| R14 | 移动端/推送 | **不做 App**。`needs-human`/decision gate/failed 事件经 `delivery-outbox` 外发，由 Hermes Gateway 或 Orca Bot 推送到人；控制台已有诊断/trace 足够。 |

### 7.5 明确不做（reject 清单）

| 不做的对象 | 为什么 |
|---|---|
| 28–50 个消息平台适配器、移动 App、Electron IDE、diff 逐行批注 UI、Design Mode | 这是 Orca/Hermes/OpenClaw 的护城河与红海；本项目定位是内核，壳可以外包或对接 |
| 用 Orca 的 Run/Task/Dispatch 替换 Quad 状态机 | 两套语义不同：Quad 有 C1–F1 闸门、预算信封、typed 契约、失败局部化；Orca 编排仍标实验性且命令面快变 |
| 用 Hermes 的 `delegate_task` 式"模型自派子代理" | 与本项目"程序掌握拆分/预算/验证"的第一性原理冲突 |
| Kanban 任务板 | 本项目 Quad/Unit 账本 + 依赖图更强；Kanban 解决的是"无确定控制面的多进程协作" |
| 自研四协议模型网关 / 路由组 | Magpie（或 LiteLLM）已成熟且可外部进程接入；不引入运行期依赖 |
| 向量记忆 / 8 家外部 memory provider | 引依赖、且与"零依赖 + 可审计"冲突；最多做可选适配器，默认关 |
| 自进化自动落地核心代码/配置 | 冻结区、审查、F1 终审是底线；技能/阈值只允许"提议→审查→可回滚" |
| 把 agent-stack 做成"个人助理"（SOUL.md 人格、闲聊入口） | 目标用户是"要交付、要审计"的人/系统；人格层由 Hermes 承担 |

---

## 8. 推荐路线（按证据价值排序）

### 波次 1（P0，约 1–2 周）：把"供给弹性 + 安全边界"补齐

1. **R1 凭证池**：先落数据模型与错误语义，再接 `supply.choose`；默认关，单 key 路径不变。
2. **R2 出站脱敏 + 硬黑名单**：纯函数实现 + 会话接线 + 语料测试；默认关。
3. 同步核一处：`tool_approval` 的 `off` 档是否已保留硬黑名单（没有就补，属 P0 安全缺口）。
4. **验收门槛**：全部现有静态闸门（lint/arch-map/docscheck/entrypoint-check/hygiene/privacy/test-architecture）通过；新增测试覆盖错误码矩阵与脱敏往返；`privacy-scan` 无回归；**行为默认不变**（两个开关都关时现有测试全绿）。

### 波次 2（P1 前半，约 2–3 周）：补齐"运行时韧性"

5. **R6 存活谓词**（先做，最小且与容量/调度直接相关）。
6. **R3 会话内压缩**（只在 `api`/自有壳启用；CLI/Hermes 不重复造）。
7. **R5 跨 Topic 检索**（只读索引 + 默认不注入提示；先做检索，后做 `USER.md` 注入）。
8. 验收：假后端脚本测试；诊断页新增字段三态（有值/零/unknown）；演示用真失败案例（非 fake pilot）。

### 波次 3（P1 后半 + P2 选做，约 3–4 周）

9. **R4 技能生命周期**（起草 → 检查者审查 → 版本 → Undo → 策展；先做"人工批准 + 撤销"两步，策展自动项后置）。
10. **R7 技能存根 + `skills get`**；**R8 CLI parity 清单与首批迁移**。
11. P2 按实际需求选 1–2 项（R10 ACP / R13 upgrade / R9 交给 Magpie）。

每波结束都应有一次 `run-local` 全量 + 文档同步（`STATUS_ZH` / `CHANGELOG` / `docs/README` 索引），避免重演 §6 #9 的文档漂移。

---

## 9. 风险与反模式

1. **把"借功能"做成"换定位"**：加渠道、加人格、加移动端会让内核被产品需求拖垮。任何新功能都要先回答"它是否让交付更可信/更可恢复"，否则放 P2 或不做。
2. **默认开**：本项目大量新能力都走"默认关 + 显式开关 + 账本留痕"，外来机制（脱敏、压缩、凭证池）也应按此办理；否则会改变既有行为契约与测试基线。
3. **用外部数字当承诺**：Orca/Hermes 的 star、渠道数、版本号一天一变（见附录 A）；报告里的数字只作量级参照，不作 SLA。
4. **许可证**：四者均为 MIT（宽松），代码复用需保留版权与许可声明；但本项目惯例是"设计移植 + 可选外部进程"，优先守这条，不把 TS/Go/Python 外部代码搬进 `src/`。
5. **闭环过度自信**：Hermes 的自动技能与 Curator 是"模型审模型"；本项目引入时必须挂在自己的检查者与冻结区后面，不能让"自动沉淀"绕开 F1/评分卡。
6. **真机联调欠账**：Orca/Magpie/Hermes 的适配目前仍是假后端契约测试（见 `SWARM_ORCA_REUSE_ZH.md` 未证明项）；波次 1/2 之后应安排一次真 Magpie（本机已有 `~/.config/magpie`）+ 真 Hermes 的端到端，否则"可复用"只是形状正确。

---

## 附录 A：来源与置信度

| 事实类别 | 来源 | 置信度/口径 |
|---|---|---|
| 本项目规模、模块、闸门、账本、开关 | 当前工作树源码 + `docs/STATUS_ZH.md` + `docs/ARCHITECTURE_ZH.md`（2026-12-26） | 高；直接读码/文档 |
| Orca 定位、编排模型、技能存根、Bot 记忆 | `github.com/stablyai/orca` README 与 `docs/orca.dev` 编排文档（2026-12-26 抓取）；本机 `~/.agents/skills/orca-cli/SKILL.md` | 中高；功能语义清晰，默认值可能随版本变 |
| Magpie 网关/协议/路由组/配置精修/脱敏 | `github.com/yetone/magpie` README 与 `usemagpie.ai` 文档、第三方拆解（2026-12-26） | 中高；数据面细节一致，策略阈值可能调整 |
| Hermes 记忆/压缩/凭证池/安全/技能/看板 | `hermes-agent.nousresearch.com/docs`、`github.com/NousResearch/hermes-agent`、版本说明（2026-12-26，v1.1.x） | 中高；文档与版本页互相印证，个别默认值（如 Curator 天数）不同文档有 14/30/90 口径差 |
| Star/社区规模 | GitHub 页面与 FARS 排行（2026-12-26） | **低—中**：增长极快且不同来源口径冲突（例：Hermes 有 4.7 万与 27.6 万两种时点数字），只作量级参照 |
| OpenClaw / NanoClaw / ZeroClaw / nanobot | 横向评测与官方发布页（2026-12-26） | 中；仅用于说明生态位，不作为引入对象 |

**未能核实/未证明项（诚实列出）**：
- Orca 本机只装了桌面版（`/Applications/Orca.app` 1.4.321），未用真实 Orca 后端跑过编排联调；其编排层自述仍在快速变动。
- Magpie 本机有配置目录（`~/.config/magpie`），但本项目 `external_gateway` 对 magpie 预设目前仍是配置级适配，未做并发/多账号故障注入实测。
- Hermes 本机仅有 `~/.hermes/state` 空状态，未接真实 Hermes 会话做压缩/技能验证。
- 本项目"同预算单 Agent vs Quad"的收益仍未证明（`eval/` 仅 fake pilot），这会限制任何"引入外部机制后收益"的因果判断。

## 附录 B：一句话速查

- **Orca 教我**：把"一次尝试"当一等对象（Dispatch/abandon/不可验证存活）；技能指南按运行版本取，别写死文档；CLI 必须能做完 UI 能做的事。
- **Magpie 教我**：供给要做成"池 + 路由组 + 重置优先 + 失败语义表"；出站脱敏用稳定占位符护住 prompt cache；改配置要留注释、可回滚、报 Drift。
- **Hermes 教我**：记忆要有界、超限要报错不静默丢；压缩要双阈值 + 结构化摘要 + 失败冷却；技能要有生命周期和策展、绝不自动删；凭证池先行、跨 provider fallback 在后。
- **本项目守住**：程序权威、生产/判断分离、验绿才合并、预算信封、失败不伪装、零运行时依赖、冻结区与可审计账本——这六条是外面没有的，别为了补功能把它们稀释掉。
