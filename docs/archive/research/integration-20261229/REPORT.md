# 外部集成协议深度调研报告（integration-20261229）

- 日期：2026-12-29
- 范围：A2A 协议规范 / Agent Card / 任务生命周期 / push notification / 鉴权；MCP 或 HTTP Agent 接口边界；GitHub webhook 签名/重放/幂等；Slack Events API / Slash Command；transactional outbox 重试退避死信。
- 方法：真实联网检索官方规范与文档（访问日期 2026-12-29，共 26 组可核验来源，见 [SOURCES.md](SOURCES.md)）；只读审计 `gateways/external/`、`agents/shell.py`、`agents/drivers/`、`store/delivery_outbox.py`、`flow/delivery_dispatch.py`、`scripts/agent-gateway.py` 及 `docs/` 相关文档；独立副本实现离线联调 harness 原型，见 [changes.patch](changes.patch)。
- 约束遵守：未修改仓库源码/测试/配置；未 commit/push/切分支/安装依赖；本目录只写入 `REPORT.md`、`SOURCES.md`、`PROTOCOL_GAP.md`、`VERIFY.md`、`changes.patch`。

## 1. 结论摘要（先看这里）

1. **A2A 是最大协议代差**：仓库已有 Agent Card 的 `/.well-known/agent-card.json` 发现路径正确，也实现了客户端委派、SSE 流、push 回调账本与签名/鉴权防呆；但 wire 形状是 **A2A v0.2.x 旧协议**（`message/send`、`tasks/get`、小写 state、`kind: status-update`、扁平 `url` card、`security` 字段、push config 嵌入 send），不是 2026-12-29 时最新发布 **v1.0.1**（`SendMessage`/`GetTask`、`supportedInterfaces`、`securityRequirements`、`TASK_STATE_*`、`statusUpdate`/`artifactUpdate`、`A2A-Version` 协商）。详见 [PROTOCOL_GAP.md](PROTOCOL_GAP.md) §1。
2. **A2A 服务端任务协议尚未实现**：gateway 只提供 Agent Card（GET）、push 回调（POST `/v1/a2a/push`）与自有 HTTP 提交接口 `/v1/tasks`，没有 A2A JSON-RPC 的 `SendMessage/tasks` 入口；外部 A2A agent 无法向本系统派任务。当前能力是 **A2A client-only 出站委派 + push 回调账本**，不是双向 A2A 节点。卡片 `agent_card.py` 文档已自认这一点，但对外文档容易把“A2A 全面”误读为服务端已接入。
3. **MCP 与 A2A 边界清晰但 MCP 版本偏旧**：仓库 `gateways/mcp.py` 是纯客户端（stdio + Streamable HTTP JSON-RPC），PROTOCOL_VERSION=`2024-11-05`，依赖 `initialize`/`Mcp-Session-Id`；检索到的 MCP `2026-07-28` 规范已转为 stateless、单 endpoint、per-request negotiation、移除独立 GET SSE 与协议级 session；MCP HTTP 授权基于 OAuth 2.1/PRM/Bearer，仓库仅静态 headers/env 注入。官方明确 MCP 管 agent 内工具、A2A 管 agent 间任务（S5/S6/S10），不应把 MCP `tools/call` 当 A2A 任务协议。`agents/drivers/http.py` 的 `agent-stack/http@1` 是同步单轮 envelope，不是异步任务协议。
4. **Webhook 验签与幂等实现基本正确，但缺异步快速 ACK 与真实平台鉴权桥**：GitHub `X-Hub-Signature-256` HMAC-SHA256 + 恒定时间比较 + `X-GitHub-Delivery` 幂等、Slack v0 签名（raw body、5 分钟窗、challenge、`event_id`/`trigger_id` 幂等、slash form）均有代码和 harness 实测（27 项断言全过）；缺口是 gateway 在请求线程同步完成验签→dispatch→建 Topic，没有“先落持久队列立即 2xx”的解耦（GitHub 10 秒、Slack 3 秒要求），未读取 `x-slack-retry-num/reason`，真实 Slack/GitHub 不带本系统 Bearer token，公网直连需要部署层反代/鉴权注入。
5. **Transactional outbox 已有扎实基础但死信运维面不足**：幂等入队、文件锁/原子写、claim 预增 attempts、租约过期接管 + fencing、指数退避上限 3600s、最大 8 次转 DEAD、diagnostics 报 dead error 都已实现；缺口是无 jitter、`dispatch_one(force=True)` 自动收口路径可能绕过已有退避、无独立 DLQ 查询/重放命令（`claim` 对 DEAD 不接管，CLI 只有 `--dispatch`/`--ack`/`--finalize`）、无主动告警和错误分类、文件系统不是数据库同事务模型（靠 pending marker 对账补偿），以及 hook 完成但落账失败时的 duplicate_risk 需消费者幂等。
6. **离线联调 harness 原型已实现并跑通**：独立新增原型 `scripts/integration-harness.py`，不修改现有文件；覆盖 Agent Card 缺失面 503/鉴权声明、Slack challenge/事件/slash/验签/重放、GitHub 验签/重放、A2A fetch card → send → get → push 双向回调/重复判重、outbox 幂等/退避/死信，结果 **PASS 27 / FAIL 0**，详见 [VERIFY.md](VERIFY.md)；补丁见 [changes.patch](changes.patch)。

## 2. 交付物

| 文件 | 内容 |
|---|---|
| [REPORT.md](REPORT.md) | 本报告：结论、审计摘要、harness 方案、优先级建议 |
| [SOURCES.md](SOURCES.md) | 26 组真实联网可核验来源（A2A v1.0.1/v0.2.1、MCP 2026-07-28、GitHub、Slack、Microsoft/AWS/Debezium、IETF、Stripe），带 URL、访问日期与要点 |
| [PROTOCOL_GAP.md](PROTOCOL_GAP.md) | 逐协议要求 vs 代码已实现（带文件:行号）vs 缺口/风险/优先级 |
| [VERIFY.md](VERIFY.md) | 离线 harness 运行记录、patch 校验、以及按要求执行的 `tests/test-architecture.py` 与 `scripts/lint.py` 结果（含与已有基线对比） |
| [changes.patch](changes.patch) | 独立原型 `scripts/integration-harness.py` 的新增文件 diff（仅导出，未应用到仓库） |

## 3. 分域审计摘要

### 3.1 A2A 协议（S1–S4）

- **规范基线**：官方最新发布 v1.0.1（协议协商 Major.Minor=`1.0`）；发现路径 `/.well-known/agent-card.json`；Agent Card 必填 8 项（name/description/supportedInterfaces/version/capabilities/defaultInputModes/defaultOutputModes/skills）；v1.0.1 方法为 PascalCase（`SendMessage`/`SendStreamingMessage`/`GetTask`/`ListTasks`/`CancelTask`/`SubscribeToTask`/push config CRUD），状态枚举 `TASK_STATE_*`；push 至少一次、接收端 2xx + taskId 校验 + 幂等 + 凭据校验；生产必须 HTTPS/TLS 且每请求认证/授权。v0.2.1 旧路径 `/.well-known/agent.json`、斜杠方法名、小写 state、`kind` 判别 SSE。
- **已实现**：`agent_card.py:65` 路径正确；gateway 401 提供 card、437+ `_agent_card` 在缺 description/url 时诚实 503；card security 声明一致性检查；`a2a_client.py` 客户端支持 fetch card、skill 预检、`message/send`、`message/stream` SSE、`tasks/get`、push config 嵌入、OAuth2 clientCredentials、https/loopback 凭据硬线、同 origin、不跟随重定向、云元数据 host 硬拒；`a2a_push.py` 接收旧形状 push 并做归一化/哈希幂等/账本；`swarm/doctor` 有 A2A/OAuth 面。
- **缺口**：card 不满足 v1.0 必填面（无 `supportedInterfaces`/`capabilities`/`defaultInputModes`/`defaultOutputModes`/`skills`），`security` vs `securityRequirements` 不兼容；无 A2A 服务端任务入口；客户端仅 v0.2 wire profile、无 cancel/resubscribe/list/push config CRUD；`input-required/auth-required` 被当终态，未识别为 interrupted；push receiver 不认 `statusUpdate`/`artifactUpdate`，不校验 taskId 归属白名单与 `authentication` 凭据；OAuth 仅 clientCredentials + secret_basic，缺 PKCE/device code/authorizationCode/PRM，gateway 无 TLS 与 JWT 验证（依赖反代/声明）。

### 3.2 MCP / HTTP Agent 边界（S5–S10）

- **MCP 已实现**：`gateways/mcp.py` 客户端（PROTOCOL_VERSION `2024-11-05`；initialize + session；stdio/Streamable HTTP；tools/list/call；额度/超时/错误分类）；`mcp_tools.py` 工具登记/默认只读/审批 hook；`agents/drivers/api_agent.py` 是模型 API 驱动（不是 MCP server）。
- **缺口**：滞后于 2026-07-28 规范（stateless、per-request `_meta`/`MCP-Protocol-Version`、无 session）；无 OAuth 2.1/PRM/Bearer 自动发现；无对外 MCP server 面；与 A2A 没有也不应假设官方标准映射（MCP Agents IG 仍在评估）。
- **HTTP driver 边界**：`agent-stack/http@1` envelope 同步、单轮、无 taskId/状态机/push/取消/幂等键；openai 模式有限重试，envelope 不自动重试（外部 agent 可能有副作用，需幂等键），适合作为 shell 内的同步 agent 适配器，不是 A2A 替代。

### 3.3 GitHub / Slack webhook（S11–S17、S26）

- **正确的部分**：GitHub `sha256=` HMAC-SHA256 raw body + `hmac.compare_digest` + `X-GitHub-Delivery` 幂等；Slack v0 签名公式、5 分钟时间窗、原始 body、恒定时间比较、`url_verification` challenge（验签后）、`event_id` 幂等、slash form-encoded 原文签名 + `trigger_id` 幂等 + ephemeral 应答、block/attachments 文本提取；通用 fail-closed 配置检查与隔离账本。
- **缺口**：同步 dispatch 回包可能超过 3s/10s，无持久队列快速 ACK；不记录 Slack retry headers；真实平台不带 gateway Bearer token（部署需反代注入/放行回环）；Host/Origin 守卫只允许 localhost/IP Host，反代需保留 Host 或扩展白名单；真实平台 payload/时钟/重投未联调（仓库文档已有同样坦承）。

### 3.4 Transactional outbox / 退避 / 死信（S18–S25）

- **已实现**：文件锁/原子写单机持久；enqueue 幂等（topic/request/outcome）；`claim` 预增 attempts、租约、过期接管 `duplicate_risk`/`recovered_claims`/fencing token；指数退避 `min(3600, 60*2^(attempts-1))`、默认最多 8 次转 DEAD；`dispatch_due` 只取到期行；hook 30s 超时；diagnostics 报 dead error；隐私脱敏/轮转在账本侧有实现。
- **缺口**：无 jitter；`dispatch_one` 固定 `force=True` 且 `_enqueue_delivery_rows` 自动路径直接调用，对已存在 queued 行可能绕过退避；无独立 DLQ/重放 CLI（dead 行 claim 不接管）；无错误分类/Retry-After/告警指标；非数据库事务，靠 `delivery-finalize-pending` 对账补偿；hook 成功/落账失败的重复风险需外部按 delivery_id 幂等。
- **HTTP Idempotency-Key**：仓库外部提交接口以 `request_id` 幂等并持久化 `external_requests` 映射，但没有通用 HTTP `Idempotency-Key` 头（S24 draft 非 RFC、S25 Stripe 实现）；若对外开放写接口，建议增加 `Idempotency-Key` 支持、payload fingerprint 冲突拒绝（409/422）与过期策略。

### 3.5 文档对照

- `docs/SWARM_ORCA_REUSE_ZH.md` 与 `docs/STATUS_ZH.md` 对“假服务器钉形状、真平台/真 IdP/真 A2A 未联调”的披露是诚实的，与代码一致；缺口是**没有标注 A2A 协议版本 profile**（v0.2.x wire vs 当前 v1.0.1），且“A2A 全面”等标题字眼容易误导。部署反代要求（真实 Slack/GitHub 无 Bearer、Host/Origin 守卫、TLS 终止）只在零散位置提及，建议集中到集成部署文档。

## 4. 本地离线联调 harness 方案

### 4.1 设计目标与原则

- **离线可重复**：仅用标准库 `http.server`/`urllib`/`hmac` + 仓库现有模块，在临时 `AGENT_STACK_HOME`/`AGENT_STACK_TOPICS` 下运行；不联网、不读真实 `~/topics`、不改仓库文件、不依赖外部 Python 包。
- **跨组件链路（未靠单测复刻）**：覆盖 gateway HTTP 路由 + triggers 归一化/签名 + A2A client + A2A push receiver + outbox 状态机，弥补现有单测各自用 monkeypatch/假对象、未串到真实 gateway server 的空隙。
- **协议边界显式断言**：对“诚实缺口”也写断言（如无 description/url 时 card 503、card 不冒充未实现能力、A2A 未声明 skill 联网前拒绝、push 无 token 401、同事件重放 duplicate），避免未来实现漂移时静默变坏。
- **不污染生产状态**：所有账本路径、limits 文件、triggers 配置均在临时目录；退出清理；不启动 systemd/后台常驻进程。

### 4.2 原型覆盖矩阵（已运行 PASS 27 / FAIL 0）

1. Agent Card：缺 description/url → 503；配置 description/url + bearer 声明 → 200 且 `securitySchemes.bearer.scheme=="bearer"`；card 不发射未实现的 `capabilities`。
2. Slack：`url_verification` 验签回 challenge；`event_callback` 验签受理并建 topic 且 <3s；同 `event_id` 重投 `created=False` 同 topic；坏签名 401；slash form-encoded 原文 v0 签名通过并返回 ephemeral。
3. GitHub：`X-Hub-Signature-256` 验签受理；同 `X-GitHub-Delivery` 重投 `created=False`；坏签名 401。
4. A2A：真实 HTTP `fetch_card` 校验；未声明 skill 不发包拒绝；`message/send` 带 `configuration.pushNotificationConfig{url,token}` 归一化 working；`tasks/get` 归一化 completed+text；gateway `/v1/a2a/push` 带 token 落账、重放 duplicate、无 token 401、账本仅一行。
5. Outbox：首次入队 queued/attempts=0；同幂等键返回同一行；claim 预增 attempts=1+sending；失败回 queued 且 next_attempt_ts 在未来；退避未到非强制 claim 返回 None；force 续试至 max_attempts=3 转 dead 并保留 last_error/dead_at。

### 4.3 现状缺口对应的 harness 后续扩展点（未在原型中假装通过）

- A2A v1.0.1 合规 profile：独立假 server 断言 `supportedInterfaces`、PascalCase 方法与 `A2A-Version` 头、`TASK_STATE_*`、`statusUpdate` push；在实现前不写入“通过”断言。
- A2A 服务端任务入口：待 gateway 实现后，从假 A2A client 发 JSON-RPC 入站并校验 Topic 生命周期/取消/鉴权隔离。
- 3s/10s 延迟与并发：用慢 intake/慢 hook 注入验证是否出现同步超时，驱动“落盘即 ACK + 后台 worker”改造。
- Slack retry 头、签名密钥轮换、时钟偏移边界、真实 payload fixture（从官方示例采集脱敏）+ GitHub redelivery 同 Delivery ID 手工重投。
- Outbox dead-letter 重放：断言 CLI/API 可 redrive 且保留原历史/递增 attempt；重试风暴 jitter 分布统计；租约过期并发接管幂等。
- MCP 2026-07-28 假 server：断言无 session 单 endpoint、`MCP-Protocol-Version`/`_meta` 协商、OAuth 2.1 PRM 401→metadata 发现→Bearer 重试。

### 4.4 原型运行方式与隔离说明

- `changes.patch` 是 `scripts/integration-harness.py` 的新增文件 diff，**没有应用到当前仓库**；可在隔离副本中用 `git apply changes.patch` 后在仓库根执行：
  `conda run -n make-things-easy python scripts/integration-harness.py`
- 本次在 `/tmp/integration-harness` 独立副本中放置同名脚本，以 `AGENT_STACK_REPO=<repo-root>` 指向只读仓库运行，结果 PASS 27 / FAIL 0；未在仓库 `scripts/` 下写入任何文件。

## 5. 后续优先级建议

- **P0**：确定 A2A 目标 profile（维持 v0.2.x legacy 并显式文档化，或升级 v1.0.1）；在对外发布 Agent Card 前补齐 v1.0 必填字段并标注 client-only/无任务端点；若需双向 A2A，新增 gateway 任务 JSON-RPC 入口并映射 Topic/鉴权。
- **P0/P1**：统一 push 回调 v1.0 形状（`statusUpdate`/`artifactUpdate`）与认证（`authentication` 凭据/任务白名单/SSRF 私网拒绝）；若服务端主动推送，补至少一次投递与退避。
- **P1**：Webhook 异步快速 ACK；记录 Slack retry 头；部署指南写清反代 TLS、Host/Origin 守卫与平台鉴权注入；真实平台 fixture 联调。
- **P1**：Outbox 加 jitter、修复自动路径 force 绕退避、增加 dead-letter 查询/重放/告警与错误分类；对外 HTTP 写接口考虑 `Idempotency-Key`（草案语义，非正式 RFC）。
- **P1/P2**：MCP client 对齐 2026-07-28（stateless、`_meta`/`MCP-Protocol-Version`、OAuth 2.1 PRM/Bearer）；保持 MCP 工具与 A2A 任务边界。

## 6. 参考与产物

- 全部外部来源：[SOURCES.md](SOURCES.md)
- 逐项协议对照：[PROTOCOL_GAP.md](PROTOCOL_GAP.md)
- 验证记录：[VERIFY.md](VERIFY.md)
- 独立原型补丁：[changes.patch](changes.patch)
