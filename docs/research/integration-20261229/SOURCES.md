# 联网检索来源清单（SOURCES）

访问日期：**2026-12-29**。以下均为本次任务中真实联网检索到的公开官方页面/规范/仓库页面；引用要点为短引或准确转述，原文以 URL 为准。凡属工程推断、非官方强制条款，在来源内或正文中明确标注「设计建议/推断」。

编号在后文 `PROTOCOL_GAP.md` / `REPORT.md` 中作为引用标识（S1–S26）。

---

## A2A 协议（Agent2Agent）

### S1 — Agent2Agent (A2A) Protocol Specification v1.0.1

- 发布方：A2A Protocol 官方文档站
- URL：https://a2a-protocol.org/v1.0.1/specification/
- 访问日期：2026-12-29
- 版本说明：官方 Releases 最新 tag 为 v1.0.1；该页面顶部 “Latest Released Version” 横幅仍显示 1.0.0，属于站点版本横幅与 release 同步不一致，内容按 v1.0.1 URL 与 proto 为准。
- 可核验要点：
  - Agent Card 标准发现路径：`https://{server_domain}/.well-known/agent-card.json`；第 14.3 节注册 URI suffix `agent-card.json` 为 Permanent，该资源 MUST 返回 AgentCard 对象。
  - `AgentCard` 必填字段：`name`、`description`、`supportedInterfaces`、`version`、`capabilities`、`defaultInputModes`、`defaultOutputModes`、`skills`。可选：`provider`、`documentationUrl`、`securitySchemes`、`securityRequirements`、`signatures`、`iconUrl` 等。
  - `supportedInterfaces` 为有序数组，首项首选；每项含 `url`、`protocolBinding`、`protocolVersion`；核心 binding 为 `JSONRPC`、`GRPC`、`HTTP+JSON`。
  - `capabilities` 必填对象，其 `streaming`/`pushNotifications`/`extensions`/`extendedAgentCard` 可选；缺失按 false/不支持处理（不支持时对应操作应返回不支持错误）。
  - 第 9.1 节要求 JSON-RPC 2.0 over HTTP(S)，v1.0 方法名 PascalCase：`SendMessage`、`SendStreamingMessage`、`GetTask`、`ListTasks`、`CancelTask`、`SubscribeToTask`、`CreateTaskPushNotificationConfig` 等；HTTP+JSON 绑定为 `POST /message:send`、`GET /tasks/{id}`、`POST /tasks/{id}:cancel` 等。
  - Task：`id` 必填（服务端生成）；`status` 必填，`status.state` 必填；输出 SHOULD 放 Artifacts，不能只靠 Message；`Artifact.artifactId` 与至少一个 `parts` 必填。
  - v1.0.1 `TaskState` 枚举：`TASK_STATE_UNSPECIFIED`、`SUBMITTED`、`WORKING`、`COMPLETED`、`FAILED`、`CANCELED`、`INPUT_REQUIRED`、`REJECTED`、`AUTH_REQUIRED`；终态 COMPLETED/FAILED/CANCELED/REJECTED，中断态 INPUT_REQUIRED/AUTH_REQUIRED。规范未给完整状态迁移图。
  - 告终态任务不应再接受消息（应返回 UnsupportedOperationError）；流式订阅在终态关闭。
  - PushNotificationConfig：`url` 必填，`id`/`taskId`/`token`/`authentication` 可选；`AuthenticationInfo.scheme` 必填、`credentials` 可选。webhook payload 是 StreamResponse，恰好包含 `task`、`message`、`statusUpdate`、`artifactUpdate` 之一。
  - Push 服务端至少投递一次；指数退避是 SHOULD，超时建议 10–30 秒；接收端必须回 2xx、校验 `taskId` 是预期任务、应幂等处理重复，并使用所提供认证凭据校验 webhook 真实性。
  - 鉴权：生产 HTTP 绑定必须 HTTPS/TLS；服务端必须按 card 声明的方案与自身策略认证每个请求，并对 GetTask/ListTasks/Cancel/订阅/push config 等做授权范围检查；`securitySchemes` 支持 apiKey、httpAuth、oauth2、openIdConnect、mtls 五种 oneOf。

### S2 — `a2a.proto` (tag v1.0.1)

- 发布方：A2A Protocol Project（GitHub）
- URL：https://raw.githubusercontent.com/a2aproject/A2A/v1.0.1/specification/a2a.proto
- 访问日期：2026-12-29
- 可核验要点：
  - `AgentCard` REQUIRED 字段：`name`、`description`、`supported_interfaces`、`version`、`capabilities`、`default_input_modes`、`default_output_modes`、`skills`。
  - 安全字段为 `security_schemes` + `security_requirements`；`SecurityRequirement` 形状为 `map<string, StringList> schemes`（不是旧版 `security`）。
  - `SecurityScheme` 为 oneof：`apiKeySecurityScheme`、`httpAuthSecurityScheme`、`oauth2SecurityScheme`、`openIdConnectSecurityScheme`、`mtlsSecurityScheme`。
  - OAuth flows 为 `authorizationCode`、`clientCredentials`、`deviceCode`；`implicit`/`password` 仍存在但 deprecated。
  - Agent Card 的 `supported_interfaces` 为 `repeated AgentInterface`，协议协商使用 Major.Minor（1.0），不是 patch 版本。

### S3 — Releases · a2aproject/A2A

- 发布方：A2A Protocol Project（GitHub）
- URL：https://github.com/a2aproject/A2A/releases
- 访问日期：2026-12-29
- 可核验要点：
  - 最新 tag 为 **v1.0.1**（页面标注 2026-05-28），v1.0.0 标注 2026-03-12，v0.3.0 标注 2025-07-31。
  - v0.3.0 breaking change 明确：**“Change Well-Known URI for Agent Card hosting from `agent.json` to `agent-card.json`”**。
  - v1.0.0 breaking changes 包含：合并 `TaskPushNotificationConfig` 与 `PushNotificationConfig`、枚举改为 ProtoJSON 风格、HTTP 路径移除 `/v1` 前缀、OAuth 流程现代化、增加 `tasks/list` 等。
  - v1.0.1 为 bug-fix release，包含 HTTP 绑定优先 `application/a2a+json` 等修正。

### S4 — Agent2Agent Protocol Specification v0.2.1（历史版本）

- 发布方：A2A Protocol 官方文档站
- URL：https://a2a-protocol.org/v0.2.1/specification/
- 访问日期：2026-12-29
- 可核验要点：
  - 旧版推荐发现路径为 `https://{server_domain}/.well-known/agent.json`（recommended location，不是唯一 well-known URI）。
  - 旧版 JSON-RPC 方法名为斜杠命名：`message/send`、`message/stream`、`tasks/get`、`tasks/cancel`、`tasks/pushNotificationConfig/set`、`tasks/pushNotificationConfig/get`、`tasks/resubscribe`。
  - 旧版状态为小写：`submitted`、`working`、`input-required`、`completed`、`canceled`、`failed`、`rejected`、`auth-required`、`unknown`。
  - 旧版 SSE 事件用 `kind` 判别 `status-update` / `artifact-update`，包含 `final` 字段；旧版 `Task.contextId` 必填。
  - 旧版 `tasks/cancel` 说明取消不保证成功，可能返回 `TaskNotCancelableError`。

### S5 — A2A and MCP: Detailed Comparison

- 发布方：A2A Protocol 官方文档站
- URL：https://a2a-protocol.org/latest/topics/a2a-and-mcp/
- 访问日期：2026-12-29
- 可核验要点：
  - 官方定位表述：“MCP is vertical. It deepens a single agent.” / “A2A is horizontal. It connects agents across that boundary.”
  - 组合方式：“A2A connects the agents to each other; MCP connects each agent to its own tools.”
  - A2A 文档承认部分结构清晰、无状态 skill 可表示为 MCP resource/tool，但指出 A2A 的主要优势是支持灵活、有状态、协作式交互，超出典型工具调用。
  - 结论边界：把远程 A2A agent 包成 MCP tool 是官方描述的一种集成模式，不是 MCP 核心规范规定的标准 A2A 映射。

---

## MCP（Model Context Protocol）

### S6 — Specification — Model Context Protocol（2026-07-28）

- 发布方：Model Context Protocol 官方文档站
- URL：https://modelcontextprotocol.io/specification/2026-07-28/
- 访问日期：2026-12-29
- 规范版本：`2026-07-28`
- 可核验要点：
  - MCP 使用 JSON-RPC 2.0；Host/Client/Server 角色；Server 能力含 Resources、Prompts、Tools（“Functions for the AI model to execute”）。
  - 当前版本强调 stateless、self-contained requests、per-request capability negotiation，`_meta` 携带协议版本、client info、client capabilities。
  - 异步长任务能力属于可选 Tasks extension，不是核心工具调用内建 TaskState 生命周期（与 A2A TaskState 不是同一规范）。
  - 工具注解在非可信 server 场景应视为不可信；需用户同意与数据隐私边界。

### S7 — Streamable HTTP — MCP（2026-07-28）

- 发布方：Model Context Protocol 官方文档站
- URL：https://modelcontextprotocol.io/specification/2026-07-28/basic/transports/streamable-http
- 访问日期：2026-12-29
- 可核验要点：
  - 当前版本 MCP server 暴露单一 HTTP endpoint，所有 JSON-RPC request/notification 通过独立 HTTP POST 发送。
  - 客户端 POST 需 `Accept: application/json, text/event-stream`、每请求带 `MCP-Protocol-Version`，必要时带 `Mcp-Method`/`Mcp-Name`。
  - 响应可为单 JSON 或请求级 SSE 流；notification 成功返回 202。
  - 当前版本移除独立 GET SSE stream endpoint、协议级 session、`Mcp-Session-Id`、`Last-Event-ID` 恢复。
  - 本地 server 应只绑 localhost；服务端必须校验 `Origin`，无效 Origin 返回 403。

### S8 — Authorization — MCP（2026-07-28）

- 发布方：Model Context Protocol 官方文档站
- URL：https://modelcontextprotocol.io/specification/2026-07-28/basic/authorization
- 访问日期：2026-12-29
- 可核验要点：
  - MCP authorization 可选；HTTP transport SHOULD 遵循该规范，stdio SHOULD NOT 使用 HTTP OAuth 流程。
  - 基于 OAuth 2.1、RFC 6750 Bearer、RFC 8414、RFC 9728 Protected Resource Metadata、RFC 8707 Resource Indicators。
  - MCP server MUST 实现 OAuth 2.0 Protected Resource Metadata；client MUST 使用其发现 authorization server。
  - 每个 HTTP 请求发送 `Authorization: Bearer <access-token>`，access token 不放 URI query；invalid/expired 401，scope 不足 403，并通过 `WWW-Authenticate` 提供 resource metadata/scope 提示。
  - 当前 MCP 授权规范没有 A2A 式多方案 `securitySchemes` 结构，也不把 API key 作为标准 OAuth security scheme。

### S9 — Tools — MCP（2026-07-28）

- 发布方：Model Context Protocol 官方文档站
- URL：https://modelcontextprotocol.io/specification/2026-07-28/server/tools
- 访问日期：2026-12-29
- 可核验要点：
  - 支持 tools 的 server 必须声明 `tools` capability 并响应 `tools/list`。
  - 调用为 `tools/call`，参数 `name` + `arguments`；Tool 定义必填 `inputSchema`（合法 JSON Schema），可选 `outputSchema`、`annotations` 等。
  - 工具是 model-controlled；规范建议保留 human-in-the-loop，敏感操作需用户确认。
  - 工具执行错误与 JSON-RPC 协议错误分开：协议错误走 JSON-RPC `error`，业务失败可在 result 用 `isError: true`。
  - 核心协议无协议级跨调用状态句柄；若响应丢失，工具可能已执行；`readOnlyHint`/`idempotentHint` 仅提示且注解不可信。

### S10 — Agents Charter — MCP Interest Groups

- 发布方：Model Context Protocol 官方文档站
- URL：https://modelcontextprotocol.io/community/interest-groups/agents
- 访问日期：2026-12-29
- 可核验要点：
  - Agents IG 范围含 agent-as-tool、remote-agent、supervisor/sub-agent patterns；仍在评估具体能力属于 Tasks、Agents Extension 还是既有 MCP 原语。
  - 原句：“The charter does not predetermine where inference or agent loops run, or whether a particular capability belongs in Tasks, an Agents Extension, or existing MCP primitives.”
  - 结论边界：MCP 官方目前没有 A2A Task 生命周期等同于 MCP `tools/call` 的 normative 结论。

---

## GitHub Webhook

### S11 — Validating webhook deliveries

- 发布方：GitHub Docs
- URL：https://docs.github.com/en/webhooks/using-webhooks/validating-webhook-deliveries
- 访问日期：2026-12-29
- 可核验要点：
  - 签名头为 `X-Hub-Signature-256`；使用 HMAC-SHA256 hex digest，以 webhook secret 为 HMAC key，签名总是以 `sha256=` 开头。
  - 官方要求不要把 payload 当 UTF-8 文本以外的形式处理；需使用原始请求体字节校验。
  - 比较必须使用恒定时间比较（如 Python `hmac.compare_digest`、`crypto.timingSafeEqual`），禁止普通 `==`。
  - GitHub 文档的 Python 示例：`hmac.new(..., digestmod=hashlib.sha256)` + `hmac.compare_digest(expected_signature, signature_header)`。

### S12 — Best practices for using webhooks

- 发布方：GitHub Docs
- URL：https://docs.github.com/en/webhooks/using-webhooks/best-practices-for-using-webhooks
- 访问日期：2026-12-29
- 可核验要点：
  - `X-GitHub-Delivery` 是事件的全局唯一标识（GUID）；官方建议用它确保每次投递唯一，以防范重放。
  - 手动重投时 `X-GitHub-Delivery` 与原投递相同。
  - 官方要求/说明服务端应在 10 秒内返回 2XX；超过 10 秒会终止连接并视为投递失败。
  - 设计建议（工程推断）：先验签、持久化/入队，再快速回 2xx；不要在 HTTP 请求线程内做耗时业务。

### S13 — Handling webhook deliveries / Redelivering webhooks

- 发布方：GitHub Docs
- URL：
  - https://docs.github.com/en/webhooks/using-webhooks/handling-webhook-deliveries
  - https://docs.github.com/en/webhooks/testing-and-troubleshooting-webhooks/redelivering-webhooks
- 访问日期：2026-12-29
- 可核验要点：
  - 10 秒响应超时与 2XX 成功口径（见 handling 页面）。
  - 失败投递不会自动重投的说明，以及可在 3 天内手动 redeliver（见 redelivering 页面）。
  - 手动重投保持相同 Delivery ID（用于幂等去重）。

---

## Slack APIs

### S14 — Verifying requests from Slack

- 发布方：Slack Developer Docs
- URL：https://api.slack.com/authentication/verifying-requests-from-slack
- 访问日期：2026-12-29
- 可核验要点：
  - 每个请求带 `X-Slack-Signature`；使用 HMAC-SHA256。
  - 待签名字符串为 `v0:<timestamp>:<raw_request_body>`，结果格式 `v0=<hex>`。
  - 防重放：时间戳与本地时间差超过 5 分钟拒绝（示例条件 `abs(time.time() - timestamp) > 60 * 5`）。
  - 必须使用未反序列化的原始请求体；比较使用 HMAC compare 函数，不用普通相等比较。
  - 适用于 Events API、Slash Commands、Interactive Messages 等；旧 `token` 已废弃，应使用 Signing Secret。

### S15 — The Events API

- 发布方：Slack Developer Docs
- URL：https://docs.slack.dev/apis/events-api/
- 访问日期：2026-12-29
- 可核验要点：
  - 应用应在 3 秒内返回 HTTP 2xx，否则视为投递失败。
  - 失败请求最多重试 3 次；第一次几乎立即，第二次约 1 分钟后，第三次约 5 分钟后。
  - 每次重试带 `x-slack-retry-num`（1/2/3）和 `x-slack-retry-reason`（官方枚举含 `http_timeout`、`too_many_redirects`、`connection_failed`、`ssl_error`、`http_error`、`unknown_error`）。
  - `event_id` 是跨工作区全局唯一事件标识；官方页面没有逐字写“必须用 event_id 去重”，但结合失败重试与全局唯一稳定 ID，工程上应作为事件级幂等键（设计推断）。
  - 若返回非 2xx 可带 `x-slack-no-retry: 1` 表示无需重试（不能补救已超时请求）。

### S16 — Using HTTP Request URLs（url_verification）

- 发布方：Slack Developer Docs
- URL：https://docs.slack.dev/apis/events-api/using-http-request-urls/
- 访问日期：2026-12-29
- 可核验要点：
  - 配置 Request URL 时 Slack 发送 `application/json` POST，body 含 `token`、`challenge`、`type: "url_verification"`。
  - 应用需返回 HTTP 200 与 `challenge` 值；响应可为纯文本、form-encoded 或 JSON `{"challenge":"..."}`。
  - 旧 `token` 是已废弃验证方式；真实事件处理应使用 Signing Secret 校验请求。

### S17 — Implementing slash commands

- 发布方：Slack Developer Docs
- URL：https://api.slack.com/interactivity/slash-commands
- 访问日期：2026-12-29
- 可核验要点：
  - Slash Command 以 `Content-Type: application/x-www-form-urlencoded` 发送，body 形如 `token=...&team_id=...&command=/weather&text=...`。
  - 旧 verification token 已废弃，应使用 signed secrets。
  - 确认须在 3000 毫秒内返回，否则 Slack 显示 `operation_timeout`。
  - 签名规则与 Events API 同为 v0 HMAC-SHA256，签名必须覆盖框架解析前的原始编码字节（form 原文）。

---

## Transactional Outbox / 重试退避 / 死信 / 幂等

### S18 — Implement the Transactional Outbox Pattern by Using Azure Cosmos DB

- 发布方：Microsoft Learn / Azure Architecture Center
- URL：https://learn.microsoft.com/en-us/Azure/architecture/databases/guide/transactional-out-box-cosmos
- 访问日期：2026-12-29
- 可核验要点：
  - 业务对象与事件在同一数据库事务写入，保证要么全提交要么全回滚、不丢事件。
  - 独立 service/worker 查询 outbox 未处理项、发布并标记已处理；也可用 change feed/CDC 作为持久变更日志。
  - at-least-once 投递，消费者必须幂等处理。
  - outbox 保留时间必须覆盖最长停机与积压恢复时间；TTL 过短可能删除未投递事件。

### S19 — Outbox Event Router — Debezium

- 发布方：Debezium Documentation
- URL：https://debezium.io/documentation/reference/stable/transformations/outbox-event-router.html
- 访问日期：2026-12-29
- 可核验要点：
  - CDC connector 可捕获 outbox 表变更并通过 Outbox Event Router SMT 路由到 topic。
  - outbox `id` 可作为事件头并用于去重：“You can use this ID, for example, to remove duplicate messages.”
  - 文档明确消费者仍需处理重复/幂等（at-least-once）。

### S20 — Idempotent Consumer Pattern

- 发布方：Microsoft Learn / Azure Architecture Center
- URL：https://learn.microsoft.com/en-us/azure/architecture/patterns/idempotent-consumer
- 访问日期：2026-12-29
- 可核验要点：
  - 分布式系统难以保证 exactly-once；有效 exactly-once 是 at-least-once + 消费者忽略重复。
  - 去重键必须稳定且一致地标识同一逻辑消息跨所有重投；不要使用每次重投变化的 transport-level ID。
  - 去重标记与业务副作用应在同一事务提交（或使用 in-progress → completed 状态并对账）。
  - 数据库唯一约束可作为并发重复的最终仲裁者；多消费者共享存储时去重键应含消费者身份。

### S21 — Amazon SQS at-least-once delivery

- 发布方：AWS Documentation
- URL：https://docs.aws.amazon.com/AWSSimpleQueueService/latest/SQSDeveloperGuide/standard-queues-at-least-once-delivery.html
- 访问日期：2026-12-29
- 可核验要点：
  - 标准队列至少一次投递，应用必须设计为幂等，重复处理同一消息不产生不良影响。

### S22 — Using dead-letter queues in Amazon SQS

- 发布方：AWS Documentation
- URL：https://docs.aws.amazon.com/AWSSimpleQueueService/latest/SQSDeveloperGuide/sqs-dead-letter-queues.html
- 访问日期：2026-12-29
- 可核验要点：
  - DLQ 用于隔离未消费消息、诊断处理失败原因。
  - `maxReceiveCount` 是消息从源队列移动到死信队列前允许的最大接收次数；建议设置足够高以允许充分重试。

### S23 — Timeouts, retries, and backoff with jitter

- 发布方：Amazon Builders' Library
- URL：https://aws.amazon.com/builders-library/timeouts-retries-and-backoff-with-jitter/
- 访问日期：2026-12-29
- 可核验要点：
  - 常见模式是指数退避：每次尝试后等待时间指数增加；同时应设最大退避上限和最大重试次数。
  - Jitter 给退避加入随机性，分散重试时刻，避免同步重试拥塞。
  - 超时/失败时副作用仍可能已发生；最佳实践是 API 幂等、可安全重试。

### S24 — The Idempotency-Key HTTP Header Field（IETF Internet-Draft）

- 发布方：IETF HTTPAPI Working Group
- URL：https://datatracker.ietf.org/doc/html/draft-ietf-httpapi-idempotency-key-header
- 访问日期：2026-12-29
- 状态：Active Internet-Draft，**不是已发布 RFC**。
- 可核验要点：
  - Idempotency-Key 由客户端生成，服务端用于识别同一请求的后续重试。
  - key MUST 唯一，且 MUST NOT 复用于不同请求载荷；建议 UUID 或高熵随机值。
  - 服务端可保存 payload fingerprint；同 key 不同 fingerprint 拒绝（草案建议 422）；原请求仍处理中时并发重试建议 409。

### S25 — Idempotent requests — Stripe Docs

- 发布方：Stripe
- URL：https://docs.stripe.com/api/idempotent_requests
- 访问日期：2026-12-29
- 可核验要点：
  - 连接错误可安全重复 request，不会重复创建对象或重复更新。
  - 建议高熵 V4 UUID/随机串作为 key；避免使用邮箱/个人标识等敏感数据；API v1 文档说明 key 至少保留 24 小时，自动移除；同 key 不同参数/endpoint 会报 idempotency error。

### S26 — Slack Events API / GitHub delivery headers 补充说明

- 发布方：Slack Developer Docs / GitHub Docs
- URL：见 S15、S12 及 GitHub delivery headers 页面 https://docs.github.com/en/webhooks/webhook-events-and-payloads#delivery-headers
- 访问日期：2026-12-29
- 可核验要点：
  - GitHub delivery headers 页面确认 `X-GitHub-Delivery` 是全局唯一事件 GUID、`X-GitHub-Event` 为事件类型、`X-Hub-Signature-256` 为签名头。
  - Slack Events API 页面确认 retry header 名称与重试节奏（见 S15）。

---

## 来源使用约束

1. 本文所有 URL 均按访问日期 2026-12-29 核验；未编造任何来源。
2. A2A v1.0.1 规范页与 Releases 的 patch 版本/横幅存在轻微不一致，正文明确写出版本差异，不混用 v0.2.1 与 v1.0.1 要求。
3. IETF Idempotency-Key 来源明确标注为 Internet-Draft，不当作正式 RFC 强制标准。
4. 所有“设计建议/工程推断”均不与官方原文混淆；对照实现时以规范/官方文档原文为硬依据。
