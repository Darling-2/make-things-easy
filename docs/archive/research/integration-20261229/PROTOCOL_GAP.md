# 协议要求 vs 已实现 vs 缺口（PROTOCOL_GAP）

审计基线：2026-12-29，仓库 `<repo-root>`，只读审计；未修改源码/测试/配置。来源编号见 [SOURCES.md](SOURCES.md)。

> 重要版本结论：仓库当前 A2A 相关代码/测试钉住的是 **v0.2.x 时代（斜杠方法名、小写 state、`kind` 判别 SSE、扁平 `url` 卡片、`security` 字段）** 的形状，而 A2A 官方最新发布为 **v1.0.1**（协议协商 Major.Minor = `1.0`，PascalCase 方法名、`supportedInterfaces`、`securityRequirements`、`TASK_STATE_*` 枚举、`statusUpdate`/`artifactUpdate` 等，见 S1–S3）。两者属于不同的 wire profile；文档/卡片若直接写“已接入 A2A”会产生兼容性误判。

---

## 0. 总览表（按域）

| 域 | 规范/平台要求（来源） | 当前已实现（代码/文档证据） | 缺口/风险等级 |
|---|---|---|---|
| A2A Agent Card 发现路径 | `/.well-known/agent-card.json` 返回 AgentCard（S1、S2、S3） | `agent_card.py:65` `WELL_KNOWN_PATH`；`scripts/agent-gateway.py:401` 路由；`_agent_card` 437+ | 路径正确；**卡片字段为旧版形状**，P0/P1 兼容风险 |
| Agent Card 必填面 | name/description/supportedInterfaces/version/capabilities/defaultInputModes/defaultOutputModes/skills（S1、S2） | `descriptor_to_card` 241–296 只发射 name/description/url/version/可选 skills/capabilities/default*；`system_card` 303–334 仅 name/description/url/version/security | 缺 `supportedInterfaces`、`capabilities`、`defaultInputModes`、`defaultOutputModes`、`skills`；P0 |
| Agent Card 鉴权字段 | `securitySchemes` + `securityRequirements`，五类 oneOf（S1、S2） | `agent_card.py:281-282` 发射旧 `securitySchemes` + `security`；只认 bearer/oauth2（SECURITY_KINDS） | 字段名与方案形状不兼容 v1.0.1；不支持 apiKey/openIdConnect/mtls；P1 |
| A2A 服务端任务协议 | 至少 SendMessage/GetTask/CancelTask/SubscribeToTask 等（S1、S4） | gateway 路由表/`_route_get` 390–435、`_route_post` 783–810：只有 card、`/v1/a2a/push` 回调、`/v1/triggers`；**没有任何 A2A 任务 JSON-RPC 路由**；`agent_card.py:8-14` docstring 自认“未实现 A2A 任务协议本体” | 外部 A2A agent 不能向本系统发任务/查状态/取消/订阅；P0 |
| A2A 客户端协议 | v1.0.1 PascalCase/`A2A-Version`；v0.2.1 斜杠方法名（S1、S4） | `a2a_client.py:919` `message/send`，`1227` `message/stream`，`1285` `tasks/get`；`validate_card` 709–735 认旧 `url`/`security`/`securitySchemes` | 仅旧 v0.2.x 形状；无 `tasks/cancel`、`tasks/resubscribe`、push config CRUD；无 v1.0 PascalCase / `A2A-Version` 协商；P0/P1 |
| A2A 任务状态/结果 | `TASK_STATE_*`、终态/中断态、artifact（S1） | `a2a_client.py:72-76` `_TERMINAL_STATES` 认小写 `input-required`/`auth-required` 为终态；`_normalize_result` 799–837 认 `kind=="message"` / `status.state` | 与 v1.0 枚举不兼容；`input-required/auth-required` 在 v1.0 是 interrupted 不是 terminal；结果/artifact 语义校验偏弱；P1 |
| A2A push 配置/发送 | `PushNotificationConfig` url/id/taskId/token/authentication（S1） | `a2a_client.py:861-889` `_push_config` 只产 `{url, token}`；`send_task` 918 嵌入 `configuration.pushNotificationConfig`；无 `authentication`/`id`/`taskId` | 形状旧；无 webhook URL SSRF 的私网/链路本地全面拒绝（只硬拒 metadata host + 同 origin）；P1 |
| A2A push 回调接收 | StreamResponse `task`/`message`/`statusUpdate`/`artifactUpdate`；2xx、校验 taskId、幂等、认证凭据（S1） | `a2a_push.py:136-151` 只认 `status-update`/`artifact-update`/`message`/`task`；`normalize_push_event` 154–176；`record_push_event` 186–215 按归一化文本哈希去重；gateway `_a2a_push` 760–781 只落账不推进 | 不认 v1.0 `statusUpdate`/`artifactUpdate`（会 400）；无按发送任务白名单校验 taskId；只校验全局 gateway Bearer token，不校验 `authentication` 凭据；P1 |
| A2A 传输/鉴权 | 生产 HTTPS/TLS、每请求认证/授权、OAuth2 支持 authorizationCode/clientCredentials/deviceCode（S1、S2） | gateway 仅 `http.server`；`a2a_client.py` `_require_credential_transport` 257–268 要求 https/loopback；OAuth 只支持 clientCredentials（`_validate_oauth_flow` 627–652）；gateway 只验静态 token，不验 OAuth JWT；card 声明一致性检查 `agent_card.py` 160+ | 依赖部署层反代终止 TLS/OAuth；card oauth2 为“声明真实性依赖部署方”；只支持 clientCredentials + client_secret_basic，无 PKCE/device code/authorizationCode；P1/P2 |
| MCP 协议边界 | MCP 是纵向工具/资源/prompt 协议；2026-07-28 无状态单 endpoint、per-request negotiation；HTTP 授权 OAuth 2.1/PRM（S5–S10） | `gateways/mcp.py` 是**客户端**：PROTOCOL_VERSION=`2024-11-05`（130），initialize + notifications/initialized + `Mcp-Session-Id`（14–35、797–922）；传输支持 stdio 与 Streamable HTTP；`mcp_tools.py` 管工具分级/审批；无对外 MCP server | 版本/会话模型落后于 2026-07-28（新版移除 initialize/session 依赖，改每请求 `_meta`/`MCP-Protocol-Version`）；无 OAuth 2.1 PRM/Bearer 自动发现；无 A2A↔MCP 标准映射（官方也无此规范，见 S5/S10）；P1/P2 |
| HTTP Agent 接口边界 | A2A 面向异步任务生命周期；MCP 面向工具；自研 HTTP envelope 仅为同步轮次协议（S1/S5/S6/S9） | `agents/drivers/http.py:28` PROTOCOL=`agent-stack/http@1`；`_body` 50–73；`run` 123–170：envelope 单次 POST、不自动重试，openai 模式有限重试；`agents/shell.py` 壳选择 fail-closed | envelope 无 task id/状态机/取消/推送/幂等键；超时/连接错误无重试；仅适合同步角色轮次，不应冒充 A2A；P1（明确边界） |
| GitHub webhook 签名 | `X-Hub-Signature-256: sha256=HMAC_SHA256(secret, raw)`；原始字节；恒定时间比较（S11） | `triggers.py:1031-1035` 校验 `sha256=` 前缀、HMAC-SHA256、`hmac.compare_digest`；gateway 原始 body 传入 | 实现符合签名核心；缺签名 header 缺失时明确 fail-closed（`not sig` false）；P3 |
| GitHub delivery 幂等/重投 | `X-GitHub-Delivery` 全局唯一、redelivery 不变；10 秒内 2xx（S12、S13） | gateway `_trigger_inject` 718–732 注入 `delivery_id`/`github_event`/`event_id`；`trigger_normalize.py` 304+ 用 delivery 优先，否则 repo#number:action:updated_at；`dispatch_event` 走 `api.submit` request_id 幂等 | 幂等键覆盖 delivery；**同步处理并回包**无队列快速 ACK，库存/账本/索引慢时可能超过 10 秒；无 delivery 头时 fallback 仅靠 updated_at；不记录 `X-GitHub-Event` 与 delivery 审计字段到账本（仅部分）；P1/P2 |
| Slack 签名/时间窗 | v0=`HMAC_SHA256(secret, "v0:"+ts+":"+raw)`；不差 5 分钟；原始 body；常量时间（S14） | `triggers.py:1036-1042` 构造 `v0:`+ts+`:`+raw，`SLACK_REPLAY_WINDOW_S=300`（190），`hmac.compare_digest`；gateway 原始 raw body | 核心符合；缺 `Content-Type`/重试头审计；无时钟偏移/多密钥轮换；P2 |
| Slack Events API | 3 秒内 2xx；最多重试 3 次；`x-slack-retry-num/reason`；event_id 全局唯一（S15） | gateway `_trigger_dispatch` 734+ 同步 dispatch 后回包；`normalize_slack` 693–726 用 `event_id` 作幂等键；challenge 695+ 验签后应答 | 无异步快速 ACK；未读取/记录 retry num/reason（无法区分重试与首次、无重试指标）；`message` 事件过滤/机器人消息等需按平台真实 payload 再核；P1/P2 |
| Slack `url_verification` | 验签后 200 返回 challenge（JSON/form/plain 均可）（S16） | gateway `_trigger_challenge` 695–716 调用 `platform_challenge`，验签后回 `{"challenge":...}`，先落账再应答 | 符合；真实 Slack 不携带 gateway token，公网部署需反代注入/终结鉴权（文档 S? 见 `docs/SWARM_ORCA_REUSE_ZH.md:799`）；P1 部署缺口 |
| Slack slash command | form-encoded，v0 签名覆盖原始 form 字节，3000ms 内响应，旧 token 废弃（S14、S17） | `do_POST` 仅对 `/v1/triggers/<name>` 开 form-encoded（366–377）；`parse_slack_slash_form` 730+；`normalize_slack_slash` 755–800 用 `trigger_id` 幂等；`_trigger_slack_form` 657–693 返回 ephemeral | 核心符合；3 秒内依赖同步数据库/账本写入；不接受真实 Slack 无 gateway token 请求（需部署层）；未校验签名时间戳外的重放但 v0 已含 5 分钟窗；P1/P2 |
| Transactional outbox 模型 | 业务与 outbox 同事务；独立 relay；at-least-once；消费者幂等；保留窗口（S18–S21） | `delivery_dispatch.py` 在 Topic 终态后 `finalize_topic` 写 pending marker（360–399），`_enqueue_delivery_rows` 调 `OUTBOX.enqueue` 512；`default_sink` 写 sent 副本再执行 hook（233–253）；`dispatch_due` 620–635 | 非数据库事务：topic 状态与 outbox 分文件原子写，靠 pending marker/重对账补偿；无独立 relay 进程，runner/CLI 调 `dispatch_due`；P1/P2 |
| 重试/退避/jitter | 指数退避 + jitter + 最大退避/最大次数（S22、S23） | `delivery_outbox.py:90` DEFAULT_MAX_ATTEMPTS=8；`claim` 555–619 预增 attempts/租约/fencing；`_mark_attempt` 681–701 `min(3600, 60*2^(attempts-1))`；`due` 517–533 | 有指数退避与上限，但**无 jitter**；`dispatch_one` 固定 `force=True`（279–295）会绕过退避，自动收口路径 `_enqueue_delivery_rows` 也直接调用它；无按错误分类决定可重试性；无 Retry-After；P1 |
| 死信/毒消息 | maxReceiveCount 转 DLQ；隔离、保留上下文、告警/诊断、修复后重放（S22、S23） | `mark_attempt` attempts>=max 转 `DEAD`（694–696）；`mark_dead` 718–745 需 lease；`diagnostics.py:830-870` 对 dead 报 error + 明细；`prune` 786–812 会清 30 天前 dead | 有 dead 状态与错误保留；**无独立 DLQ 目录/队列、无自动/CLI 重放 dead 的路径**（`claim` 对 DEAD 直接 return）；`diagnostics` 建议“CLI 重投”但未找到实际命令；P1 |
| 幂等消费者/唯一约束 | 稳定去重键、原子提交、唯一约束仲裁（S20、S24、S25） | `delivery_outbox.py` 行级文件锁+原子 rename（`_update` 535–552、`enqueue` 380–423），delivery_id=topic|request_id|outcome（`delivery_id` 268+）；`api.submit` request_id 幂等（`api.py:407-470`）；`external_requests` 锁 | 文件锁语义在单机可靠，但无数据库唯一约束/跨进程 NFS 保证；payload fingerprint 冲突检查在 `_existing_delivery`；外部 hook 成功但本地落账失败会重复投递（已有 duplicate_risk 提示）；P2 |

---

## 1. A2A 详细对照

### 1.1 版本与发现

- **规范**：v1.0.1 协议协商版本为 `1.0`，发现路径 `/.well-known/agent-card.json`；v0.2.1 旧路径为 `/.well-known/agent.json`（S1–S4）。
- **已实现**：`src/agent_stack/gateways/external/agent_card.py:65` 使用 `WELL_KNOWN_PATH = "/.well-known/agent-card.json"`；`scripts/agent-gateway.py:401` GET 路由；`agent_card.py:738` client `fetch_card` 也只拉该路径。
- **缺口**：
  - 路径符合现代规范，但卡片字段形状为旧版：只有单个 `url`（无 `supportedInterfaces` 及其 `protocolBinding`/`protocolVersion`）；只有旧 `security`（无 v1.0 的 `securityRequirements`）；无 `A2A-Version` 请求/响应版本协商。
  - `scripts/agent-gateway.py:437-518` 的 `_agent_card`：缺 `AGENT_STACK_CARD_DESCRIPTION`/`URL` 返回 503 是诚实的（不编造）；但系统卡 `system_card`（`agent_card.py:303-334`）只从各 descriptor 收 capability 字符串列表，并不发射 `capabilities` 对象、`skills`、`defaultInputModes`/`defaultOutputModes`，与 v1.0 必填字段清单差距大。
  - 实测 harness 确认：配置 description/url 后 card 200，但返回对象无 `capabilities`（见 [VERIFY.md](VERIFY.md)）。当前实现是“可发现但不满规范必填面”，外部 v1.0 客户端可能直接拒绝采用。

### 1.2 A2A 服务端任务协议（最大缺口）

- **规范**：v1.0.1 至少要求 JSON-RPC `SendMessage`/`SendStreamingMessage`/`GetTask`/`ListTasks`/`CancelTask`/`SubscribeToTask` 与 push config CRUD（S1、S2）；v0.2.1 对应 `message/send`/`message/stream`/`tasks/get`/`tasks/cancel`/`tasks/pushNotificationConfig/*`/`tasks/resubscribe`（S4）。
- **已实现**：
  - `scripts/agent-gateway.py:23-44` 路由文档明确只列 card、`/v1/tasks`（自有 HTTP API）、`/v1/deliveries`、`/v1/a2a/push`、`/v1/triggers/<name>`。
  - `_route_get`（390–435）与 `_route_post`（783–810）没有 A2A JSON-RPC 路由；`/v1/tasks` 是外部自有 HTTP 提交接口（`EXT.topics`/`EXT.tree`/`submit_external`），不是 A2A `SendMessage`。
  - `agent_card.py:8-14` docstring 自认“未实现 A2A 任务协议本体（message/send、tasks/get、流式事件等）……不要把卡挂到公网假装已接入 A2A”。
- **缺口/影响**：
  - **本系统只能作为 A2A 客户端向外委派，不能作为 A2A 服务端接收入站任务。** 任何外部 A2A v0.2/v1.0 agent 按 card 的 `url` 发送 `message/send` 或 `SendMessage` 都会得到 404（或 415/401，视网关层），不会创建 Topic/Unit。
  - 现有 card 的 `url` 由 `AGENT_STACK_CARD_URL` 任意提供，可指向并不存在的任务端点，存在“卡片声明与真实服务不一致”的配置风险；`security_consistency_problems` 只查鉴权声明，不查是否真有任务端点。

### 1.3 A2A 客户端与任务生命周期

- **已实现**：
  - `a2a_client.py`：`fetch_card` 738+、`send_task` 894–925（`message/send` 919）、`send_task_stream` 1188–1270（`message/stream` 1227）、`get_task` 1275–1291（`tasks/get` 1285）。
  - `validate_card` 709–735 校验 `name`/`url`/`skills`/`capabilities`/`default*Modes`/`securitySchemes`/`security`；`_normalize_result` 799–837 认 `kind=="message"` 或带 `status.state` 的 Task；`_TERMINAL_STATES` 72–76 小写状态集合。
  - 关键防呆已实现：skill 未声明联网前拒绝（`_message_params` 840–859）、`AGENT_STACK_A2A_CLIENT=off` 硬拉闸（184–189）、只允许 http/https 且拒 userinfo（220–234）、拒云元数据 host、同 origin 约束（235–254）、凭据只走 https/loopback（257–268）、不跟随重定向（268+）、响应大小上限 1MB/10MB（60+）。
- **缺口**：
  - **wire 协议仅 v0.2.x 风格**：斜杠方法名、小写 state、SSE `kind` 事件（`status-update`/`artifact-update`）；v1.0.1 要求的 PascalCase、`TASK_STATE_*`、`statusUpdate`/`artifactUpdate`、`supportedInterfaces`、`A2A-Version` 全部未支持；与 v1.0 server 通信时需要适配层。
  - **无取消/订阅/列表/push config CRUD**：没有 `CancelTask`/`tasks/cancel`、`SubscribeToTask`/`tasks/resubscribe`、`ListTasks`/`tasks/list`；`message/send` 把 push config 嵌在 `configuration.pushNotificationConfig`（v0.2 旧形状），没有 v1.0 的 `CreateTaskPushNotificationConfig` 等方法。
  - **状态语义**：`_TERMINAL_STATES` 把 `input-required`/`auth-required` 当终态停止流/轮询；v1.0 规范把 `INPUT_REQUIRED`/`AUTH_REQUIRED` 标为 interrupted，blocking 调用可在此暂停，终态仅 COMPLETED/FAILED/CANCELED/REJECTED（S1）。这会导致需要用户补输入/授权的远端任务被客户端视为“终态完成/结束”而无法继续处理。
  - **Task 结果**：`_normalize_result` 从 artifacts/status.message/history 抽文本，不校验 artifactId/parts 必填；`kind=="message"` 直接映射为 `state="completed"`，未区分 message 回复与 task 终态。

### 1.4 A2A Push Notification

- **规范**：S1 要求 PushNotificationConfig `url` 必填、可选 `authentication`（scheme/credentials）、`id`/`taskId`/`token`；webhook 载荷为 StreamResponse（`task`/`message`/`statusUpdate`/`artifactUpdate`）；至少一次投递、指数退避 SHOULD、10–30 秒建议超时；接收端 2xx、校验 taskId、幂等、校验凭据；发送端需校验 URL 防 SSRF。
- **已实现**：
  - client `_push_config`（`a2a_client.py:861-889`）要求 card `capabilities.pushNotifications is True`（`supports_push` 136–142），产出 `{url, token}`；`send_task` 918 嵌入 `configuration.pushNotificationConfig`；token 从环境变量读，不写日志；push token 也要求 https/loopback（`_require_credential_transport`）。
  - receiver `a2a_push.py`：`normalize_push_event` 154–176 认四种旧 `kind`；`record_push_event` 186–215 归一化后 `event_id=sha256`，跨轮转账本扫描同 id 返回 duplicate；文本 `redact` 截断 4000 字；gateway `_a2a_push` 760–781 用网关统一鉴权（Bearer token/回环 + Host/Origin 守卫），不自动建 Topic/推进（刻意边界）。
- **缺口**：
  - **v1.0 回调形状不兼容**：`_extract_push_fields` 只认 `status-update`/`artifact-update`（连字符小写），v1.0 是 `statusUpdate`/`artifactUpdate` 且无 `final` 字段；v1.0 服务端回调本 receiver 会因 kind 不认识返回 400。`final` 依赖旧字段/状态推断（`a2a_push.py:91,101,130`）。
  - **认证不匹配规范**：client 发 `{token}`，receiver 实际只验 gateway 全局 Bearer token（`do_POST` → `_authorized_or_reject("operate")`），不识别 `authentication.scheme/credentials`；也没有按“本机发过的 taskId 白名单”校验 taskId 属于预期任务（`normalize_push_event` 只要求非空 taskId，156–175）。
  - **URL/SSRF 防面不完整**：`_validate_url` 只拒 userinfo 和几个云 metadata host，未拒私网/链路本地/回环范围（loopback 是本地测试允许），同 origin 约束在手工构造 card（无 source_url）时跳过；规范建议 webhook 使用 HTTPS 且由服务端校验 URL 防 SSRF（S1）。push url 在非 https/非回环且带 token 时会被 `_require_credential_transport` 拒绝，但不带 token 时明文 http 仍可能通过 `_validate_url`。
  - **无推送重试/超时指标**：receiving side 只落账；发送 side 由远端负责；本系统无 push 投递记录/重试（因不做发送端 webhook 投递，只接收对方回调；如果未来做服务端 push 需补）。

### 1.5 A2A 鉴权

- **规范**：生产 HTTPS/TLS；按 card `securitySchemes`/`securityRequirements` 认证每个请求并授权每个操作（GetTask/ListTasks/Cancel/Subscribe/push config）；支持 apiKey/http/oauth2/openIdConnect/mtls；OAuth 现代流程与 PKCE/device code；token 不进日志/URL（S1、S2、S14 类似安全原则）。
- **已实现**：
  - gateway 角色化静态 token：`ROLE_RANK` 83，GET 需 read、POST 需 operate；无 token 时仅允许回环直连（`_authorized_or_reject` 294+）；Host/Origin 守卫 `_request_guard_ok` 188+；认证失败限速 10/5min。
  - `agent_card.py` 只在显式 `AGENT_STACK_CARD_SECURITY=bearer/oauth2` 时发射 `securitySchemes` + `security`；声明与“gateway 配置 token 或 `AGENT_STACK_CARD_SECURITY_EXTERNAL=1`”不一致时 503 拒发；oauth2 需要 token_url；server 不验 OAuth JWT（docstring 明示）。
  - client 支持 card 声明 oauth2 + clientCredentials：`_OAuthTokenProvider` 355+，token 缓存/401 刷新一次/凭据只从环境读；`_validate_oauth_flow` 只校验 clientCredentials，authorizationCode 明确 unsupported。
- **缺口**：
  - 仅旧 `security` 字段与 bearer/oauth2 两方案，不覆盖 v1.0 的 apiKey/openIdConnect/mtls 及 `securityRequirement` 新版结构。
  - OAuth 只支持 clientCredentials + `client_secret_basic`（文档亦自认 `SWARM_ORCA_REUSE_ZH.md:791-797`），缺 Authorization Code + PKCE、Device Code、`oauth2MetadataUrl` 发现；`tokenUrl` 要求同 origin（`a2a_client.py:639-650`）比 OAuth 允许独立 IdP origin 更严，可能拒绝合法部署。
  - gateway 本身是明文 HTTP server（scripts/agent-gateway.py 用 `ThreadingHTTPServer`），TLS 依赖反代；card `AGENT_STACK_CARD_URL` 未强制 https（只要求非空文本），生产需部署侧校验；声明 oauth2 时“真实性依赖部署方”是文档化边界，代码不作强制。
  - 无按资源/任务所有者的授权模型；gateway token 是全权/分级静态凭据，A2A 多调用方场景下无法隔离任务可见范围。

---

## 2. MCP / HTTP Agent 接口边界

### 2.1 MCP 边界与当前实现

- **官方边界**（S5–S10）：
  - MCP 是纵向：agent ↔ tools/resources/prompts，核心工具方法 `tools/list`/`tools/call`，模型可控；工具错误 `isError` 与 JSON-RPC error 分开；核心无协议级任务状态机，异步 Tasks 属可选扩展且与 A2A TaskState 不同。
  - 2026-07-28 规范：JSON-RPC 2.0、stateless/self-contained 请求、`_meta` per-request capability negotiation；Streamable HTTP 单 endpoint，POST `Accept: application/json, text/event-stream`，每请求 `MCP-Protocol-Version`；移除 initialize/session/独立 GET SSE；HTTP authorization 可选但遵循 OAuth 2.1 + PRM + Bearer（S7/S8）。
- **已实现**（`src/agent_stack/gateways/mcp.py`）：
  - 纯标准库 MCP **client**；`PROTOCOL_VERSION = "2024-11-05"`（130），握手 `initialize` → `notifications/initialized`（797–820），请求 id 匹配、超时、错误 `McpError`；stdio newline JSON-RPC；Streamable HTTP POST + 解析 JSON/SSE，保存并回带 `Mcp-Session-Id`（870、922），关闭时 DELETE；`tools/list` 分页 / `tools/call`；不支持 server 反向请求（回 -32601）；不做 GET SSE 长连接。
  - 配置 `mcp_servers`：command/url 二选一、`headers`/`env` 可用 `${VAR}` 引用宿主环境变量、URL 禁 userinfo、allowed_tools 默认只读、stdio 子进程进 bwrap 沙箱（无 bwrap fail-closed 除非显式降级）；`gateways/mcp_tools.py` 做工具分级/审计/审批 hook。
- **缺口**：
  - 协议版本与 handshake/session 模型落后于 2026-07-28：新版移除 initialize/协议级 session/`Mcp-Session-Id` 依赖，要求每请求 `MCP-Protocol-Version` + `_meta`；当前客户端按 2024-11-05 协商，与 2026-07-28 server 的兼容性需实测/升级。
  - 无 OAuth 2.1 / RFC 9728 Protected Resource Metadata 自动发现；鉴权仅静态 headers 环境变量注入；只适合本地/内网/静态 token MCP server，不满足标准 HTTP 授权流程（S8）。
  - 无 MCP server 对外暴露面（`grep` 只有 client/tools CLI），外部 agent 不能通过 MCP 调用本系统工具；如果目标是工具互操作，这是空白；如果目标是 A2A 任务互操作，也不应误用 MCP tool 代替 A2A 任务协议。
  - 不要把 MCP `tools/call` 的 `isError` 当 A2A `TaskState.FAILED`；当前仓库也没有二者映射代码（符合“不混用”但需在文档中明说）。

### 2.2 HTTP Agent Driver（自有协议）

- **已实现**（`src/agent_stack/agents/drivers/http.py`、`base.py`、`transport.py`、`shell.py`）：
  - `PROTOCOL = "agent-stack/http@1"`（28）；envelope 请求 `{protocol, role, prompt, cwd, session_id, model, topic, key, difficulty}`（50–73），响应 `{rc, output, session_id, model, usage, files, conversation, meta}`（`_parse` 77–121）。
  - `openai` 模式仅做 `{model, messages, stream:false}` 调用；瞬态错误/空截断有限重试（135–170，最多 3 次，仅在 openai 分支）；envelope 模式“对面是可能有副作用的外部 agent，不自动重试”（127–135）。
  - `agents/shell.py` 统一壳：`cli` 默认，`driver` 可选 http/mailbox/api/orca/desktop/scripted/openai_agents；`AGENTS_SCHEMA_VERSION=1`（41），壳嵌套/配置版本过高 fail-closed；`mailbox` 用目录 JSON envelope（`drivers/mailbox.py:1-11,32,86-199`）。
- **边界/缺口**：
  - envelope 是**同步单轮 RPC**：无 `taskId`/`contextId`、无状态机、无取消/订阅/推送/artifact、无幂等键、无超时后的重试安全语义；对长期异步外部 agent 应使用 A2A（或本项目 mailbox 轮询），不应期望 envelope 提供 A2A 语义。
  - `HttpDriver` envelope 不重试瞬态网络错误（fail-fast 返回 rc=1），若需要幂等重试需调用方/外部 agent 提供 `Idempotency-Key` 或改用任务协议（S23/S24）。
  - mailbox 协议是文件 envelope + `task_id` outbox，无签名/重放保护/租约（适合可信本地目录），不应暴露到公网；文档已定位于“系统外目录/容器/人工”。
  - `transport.py` 是唯一 HTTP JSON 出口、有响应体上限 4MB、Retry-After 解析（供上层使用）；这属于驱动基础设施，不是协议层缺口。

---

## 3. Webhook 平台对照

### 3.1 GitHub Webhook

| 项 | 规范（S11–S13） | 实现 | 结论/缺口 |
|---|---|---|---|
| 签名算法 | `X-Hub-Signature-256` = `sha256=` + HMAC-SHA256(secret, raw body) | `triggers.py:1031-1035` `startswith("sha256=")` + `hmac.new(...sha256).hexdigest()` + `hmac.compare_digest` | 符合；原始 bytes 由 gateway `_read_body` 提供（313+） |
| UTF-8/raw body | 必须原始字节，不能 JSON 重序列化 | `verify_webhook_signature` 接收 `body: bytes`，gateway 传 `raw`（`_trigger` 520+） | 符合；若在测试/内部调用省略 body 会 fail-closed（`dispatch_event` docstring 1197+） |
| 恒定时间比较 | 禁止普通 == | `hmac.compare_digest`（1034） | 符合 |
| 投递去重 | `X-GitHub-Delivery` 全局唯一，重投不变 | gateway 718–732 将 `X-GitHub-Delivery` 注入 `delivery_id`/`event_id`；`trigger_normalize.py:304+` 优先用 delivery 生成 `request_id=trigger:<name>:delivery` | 符合；缺失 delivery 时退回 `repo#number:action:updated_at` / event 字段，减少但非完美 |
| 重放/重投语义 | 手动 redeliver 3 天内、同 delivery | 同 delivery 第二次 `api.submit` 命中 request_id 幂等返回 created=False；harness 已验证 | 符合；但无显式“delivery 已处理”账本字段，仅触发账本行（`trigger_ledger`） |
| 10 秒 2xx 响应 | 10 秒内 2xx 否则失败 | gateway 在请求线程同步 `dispatch_event` → `api.submit` → 建 Topic，然后返回 200/202 | **缺口**：无“验签→持久化队列→立即 2xx→后台 worker”解耦；文件锁/账本轮转/磁盘慢或 intake 锁竞争时可能超 10 秒；无请求处理时长指标/告警 |
| 失败自动重投 | 官方不自动 redeliver（或手动 3 天内） | 无特殊处理，返回非 2xx 由平台决定 | 可接受；文档需提醒运维手动 redeliver 与幂等窗口 |
| 平台鉴权 | 平台只带签名头，不带本项目 Bearer token | `do_POST` 先 `_authorized_or_reject("operate")` | **部署缺口**：真实 GitHub webhook 无法直连带 token 的 gateway；需反代注入 token 或监听回环+代理（文档 `SWARM_ORCA_REUSE_ZH.md:799` 自认） |

### 3.2 Slack Events API / Slash Command

| 项 | 规范（S14–S17） | 实现 | 结论/缺口 |
|---|---|---|---|
| v0 签名 | `v0=HMAC_SHA256(secret, "v0:"+ts+":"+raw)` | `triggers.py:1036-1042` | 符合；`hmac.compare_digest` |
| 原始 body | 未反序列化 raw body | gateway 保留 raw bytes 传入验签/解析 form | 符合 |
| 5 分钟重放窗 | `abs(now - ts) > 300s` 拒绝 | `SLACK_REPLAY_WINDOW_S=300`（190），1035–1036 | 符合；依赖主机时钟准确/NTP；未做未来时间单独处理（绝对值已覆盖） |
| `url_verification` | 验签后 200 回 challenge；先验签防伪造 | gateway `_trigger_challenge` 695–716；`platform_challenge` 返回 challenge；harness 已验证 | 符合；先落账再应答（账本故障回 500 让 Slack 重试） |
| Events `event_id` 幂等 | 重试可能重复，`event_id` 全局唯一/稳定 | `triggers.py:635-637` 强制 event_id；`normalize_slack` 717 `event_key=event_id`；`request_id=trigger:<name>:<event_id>` | 符合；harness 验证同 event_id 重投 created=False |
| 3 秒确认 | 3 秒内 2xx，最多重试 3 次 | gateway 同步处理并回包；harness 本地耗时 <3s（见 VERIFY） | **缺口**：同样无异步快速 ACK/队列；真实部署账本/磁盘/锁慢可能超时；无 p95 指标 |
| retry headers | `x-slack-retry-num/reason` 可观测 | 全仓 grep 未发现读取/记录这两个头 | **缺口**：无法区分首次/重试，无重试率/原因指标；幂等靠 event_id/trigger_id 兜底，但运维诊断缺失 |
| slash command | form-encoded、v0 签名覆盖 form 原文、3000ms 内确认、旧 token 废弃 | `do_POST` 366–377 仅 `/v1/triggers` 接受 form；`parse_slack_slash_form` 730+；`normalize_slack_slash` 755–800；`_trigger_slack_form` 657–693 ephemeral；`trigger_id` 幂等 | 核心符合；同 3 秒同步瓶颈；真实 Slack 无 gateway Bearer token（部署层需代理注入/鉴权）；`response_url` 不回发（文档明示，边界选择） |
| Slack 真实 payload 变体 | block/attachments/mentions 等 | `trigger_slack_text.py` 提取，`SWARM_ORCA_REUSE_ZH.md:821-825` 声明真平台未联调 | 未证明：星号 payload/字段漂移、message subtype/bot 过滤需真实事件样本核验 |

### 3.3 通用 webhook

- `triggers.py` 通用 sign scheme 支持 `sha256=` 或裸 hex（1060+），但声明了 `signature_scheme` 后不跨平台兜底（设计 fail-closed）；无 scheme 且无 secret_env 可显式不验签（仅限内网自用，模块 docstring 20-21 自认）。
- 通用 `normalize_webhook` 用 `payload.id/event_id` 作 `event_key`，没有时间窗/防重放（无平台要求，依赖幂等键；若公网使用应加时间戳/HMAC 约定）。

---

## 4. Transactional Outbox / 重试退避 / 死信

### 4.1 模型与事务边界

- **规范/模式**（S18–S20）：业务对象与 outbox 事件在同一事务提交；独立 relay/CDC 读取 outbox、发布并标记 processed；at-least-once 投递；消费者幂等；outbox 保留覆盖最长停机。
- **已实现**：
  - `flow/delivery_dispatch.py:360-399` `finalize_topic`：Topic 已终态后收集产物/入箱/立即投递；异常写 `delivery-finalize-pending.json`，由 `retry_pending_finalize` 580+ 对账重试；同一 Topic 文件锁串行（`_finalize_lock` 258+）。
  - `_enqueue_delivery_rows` 497–534：`OUTBOX.enqueue` 幂等写行（`rows/<id>.json`），随后 `dispatch_one` 立即尝试；`delivery-outbox/sent/<id>.json` 为默认 sink 副本（`default_sink` 233–253）。
  - `store/delivery_outbox.py` 使用文件锁（`ports.filelock`）+ `atomic_json` 原子写；`enqueue` 380–423 幂等；`_existing_delivery` 273+ 检查 payload fingerprint/evidence 冲突；没有数据库事务，但通过单目录原子文件 + 行锁 + 墓碑/隔离实现单机持久性。
- **缺口**：
  - **不是严格“同事务”**：Topic 状态与 outbox 行分属不同文件/锁；若终态落盘后进程崩溃且 pending marker 未写成功，可能要靠 `retry_pending_finalize`/下次收口扫描恢复；无统一数据库事务或 CDC；单机文件锁不保证网络文件系统语义。
  - 无独立 relay 进程，投递由 runner 周期/CLI `deliveries --dispatch` 触发（`scripts/flow.py:745-750`、`flow/runner.py:374`）；进程长期不跑则 queued 积压仅靠诊断发现（`delivery.outbox` 1800 秒 warn）。
  - outbox 行与 `sent/` 副本/外部 hook 不是同一事务；hook 成功但 `try_mark_delivered` 因租约过期失败会产生重复投递（已有 duplicate_risk 提示，符合 at-least-once，但需消费者幂等）。
  - `finalize_topic` 的 `force=True` CLI 补发会重新入箱/重投，可能对已 ack 行产生新投递（幂等键相同返回原行？`enqueue` 对已存在返回原行，仍需核对 force 路径；至少需运维谨慎）。

### 4.2 重试、退避、上限

- **规范/最佳实践**（S22、S23）：仅对瞬时错误重试；指数退避 + jitter + 最大退避/最大次数；避免同步重试风暴；超时/失败不保证副作用未发生，调用方应幂等。
- **已实现**：
  - `DEFAULT_MAX_ATTEMPTS = 8`（`delivery_outbox.py:90`）；`claim` 555–619：`queued` 或租约过期 `sending` 可接管；每次 claim 预增 `attempts`（崩溃也消耗配额）；`force=True` 绕退避；attempts 达上限转 `DEAD`。
  - `_mark_attempt` 681–701：失败落 `last_error`，若 attempts >= max 转 `DEAD`，否则 `delay = backoff_s 或 min(3600, 60 * 2^(attempts-1))`，`next_attempt_ts = now + max(1, int(delay))`。
  - `due` 517–533 只取到期的 queued 或租约过期 sending，按 `created_ts` 排序；`dispatch_due` 620–635 遍历并计数 sent/failed/queued/sending。
  - `default_sink` hook 子进程超时 30 秒（`delivery_dispatch.py:245-252`），失败抛 `RuntimeError` 进入 `try_mark_attempt`；`dispatch_due` 单行失败不影响其余（620–635）。
- **缺口**：
  - **无 jitter**：指数退避固定 60/120/240/.../3600 秒，多个失败行/进程可能同相重试造成尖峰；规范建议 jitter 但非强制（S23）。
  - **`force=True` 绕过退避的调用路径**：`dispatch_one` 279–295 无论调用者是谁都 `force=True`；`dispatch_due` 选出的到期行没问题，但 `_enqueue_delivery_rows` 对已存在 queued 行也会直接调用 `dispatch_one`（512–529），如果该行 `next_attempt_ts` 未到就会被 force 提前重试，破坏退避。需区分“首次即时投递”与“对账重试”或传 `force` 参数。
  - **无错误分类**：所有异常（包括永久配置错误/坏 payload）均同一退避重试，直到 8 次 dead；无 `4xx`/不可重试标记；无 `Retry-After` 采纳（`transport.py` 有解析但 outbox hook 是本地子进程，不适用 HTTP）。
  - **无重试指标/告警**：`stats()` 只有状态计数与 oldest_queued_at，无 attempts 分布、下次重试时间直方图、重试原因分类；`delivery.*` 事件在 Topic 事件账里，聚合指标有限。

### 4.3 死信（DLQ）与毒消息

- **规范/实践**（S22、S23）：超过 maxReceiveCount 移入 DLQ；DLQ 用于隔离/诊断；建议保留原始消息、错误原因、重试次数、上下文，配置告警、修复后重放；毒消息不能无限阻塞队列。
- **已实现**：
  - 超过 `max_attempts` 的 outbox 行标记 `state=DEAD`，保留 `dead_at`/`last_error`/`attempts`/payload 元数据；`claim` 对 DEAD 直接返回（不再投递）。
  - `diagnostics.py:830-870` 对 dead 检查项报 `error`，列出最多 5 条 topic+last_error，并提示“修好收件端后用 CLI 重投或手工 ack；不要直接删死信”。
  - `prune`（`delivery_outbox.py:786-812`）清 30 天前的 ACKED/DEAD 旧行；不删坏行，隔离坏行留清单。
- **缺口**：
  - **无独立 DLQ 存储/队列/人工重放入口**：dead 行仍留在 `rows/`，没有“DLQ 视图/重放命令/批量 redrive”API；`claim` 对 DEAD 返回 None，`enqueue` 同幂等键返回已存在 dead 行，运维按诊断提示“CLI 重投”但仓库中未找到对应 CLI 子命令（`flow.py` 只有 `--dispatch`/`--ack`/`--finalize`），只能手工改文件/调内部 API，违背“可运维死信重放”。
  - **无告警推送**：仅 diagnostics 读时报告；无主动通知/指标计数（可观测依赖人工跑 doctor/控制台）。
  - **无 poison message 分类/熔断**：全部按次数进 dead，不区分永久错误与瞬时错误；大量 dead 会集中在发布/投递故障时，`stats()`/诊断有计数上限但无速率限制。
  - **死信保留与清理耦合**：prune 默认 30 天直接删 DEAD；若未被发现会静默消失（需先导出/告警）。

---

## 5. 文档一致性与已知边界

- `docs/SWARM_ORCA_REUSE_ZH.md:77-78,157-178,791-799,821-849` 已诚实记录：A2A/OAuth/stream/push/triggers 均“本地假服务器/假 payload 钉形状，真远端 A2A/真 OAuth IdP/真 GitHub/Slack 平台未联调”；`docs/STATUS_ZH.md:14,583-590,839-841` 同样列未证明项。本次审计与这些声明一致，不存在“文档声称已联调”的虚假陈述风险；主要风险是**协议版本代差未被明确写出**（文档仅称 A2A，未标注 v0.2.x 形状 vs 当前 v1.0.1）。
- `agent_card.py:8-14` 明确“未实现 A2A 任务协议本体，不要把卡挂到公网假装已接入 A2A”；但 `scripts/agent-gateway.py:23` 路由文档仍写“A2A Agent Card（只读）”，且仓库其他文档把 A2A 列为“全面”，容易被误读为服务端已接入。建议在卡片/文档/控制台显式标注 `protocolProfile: "a2a-v0.2-legacy-client-only"` 或等价说明。
- `scripts/agent-gateway.py` Host/Origin 守卫要求 Host 仅 localhost 或 IP 字面量（188–216）。生产公网部署若反代设置 `Host: example.com` 会被 403 拒绝——需要反代保留 `Host: 127.0.0.1:<port>` 或调整守卫白名单；这是部署集成的重要前置条件，文档未在接入指南中显式展开。
- 平台 webhook 要求外部源带本系统 Bearer token 的问题（`SWARM_ORCA_REUSE_ZH.md:799,845-849` 已提“真平台不能带 Bearer 需部署层反代注入”）：需要在部署指南给出明确反代/网关方案，否则真实 Slack/GitHub 无法直接投递到默认带 token 的 gateway。
- 无真实外部系统凭据/网络联调：本次未运行外网调用仓库服务，仅离线 harness + 读取官方文档；真实平台 payload/重试/时钟偏移/IdP 兼容性仍为未证明项。

---

## 6. 建议优先级（不实施，供后续排期）

1. **P0 — 明确 A2A 版本定位与对外口径**：要么把现有 `a2a_client/card` 标为 v0.2.x legacy 并补兼容测试；要么升级到 v1.0.1（`supportedInterfaces`/`securityRequirements`/PascalCase/`TASK_STATE_*`/`statusUpdate` 等）。在决定前不要在公网发布 card 的 `url` 暗示可接任务。
2. **P0 — 若要 A2A 服务端**：在 gateway 增加 JSON-RPC（或 HTTP+JSON）任务入口，把 `SendMessage`/`GetTask`/`CancelTask` 映射到 Topic 生命周期，复用 `api.submit`/`delivery_dispatch`，并实现任务归属鉴权。
3. **P1 — Push receiver 对齐**：支持 v1.0 `statusUpdate`/`artifactUpdate`（同时兼容 v0.2）、校验 `authentication` 凭据/按已发出 taskId 白名单过滤、SSRF URL 策略（拒私网/链路本地/元数据）；若要服务端主动 push，补至少一次投递/重试/超时。
4. **P1 — Webhook 快速 ACK**：将验签后的平台事件先幂等落盘/入队，立即 2xx（<3s Slack/<10s GitHub），后台 worker 归一化/intake；读取并记录 `X-Slack-Retry-Num/Reason`；部署层解决真实平台无 Bearer token 的反代鉴权注入。
5. **P1 — Outbox 退避/DLQ 运维面**：加 jitter；修复 `dispatch_one(force=True)` 自动路径绕退避；增加 dead-letter 查询/重放/告警（CLI/control/API），区分永久错误与瞬时错误；补 attempts/next_retry 指标。
6. **P1/P2 — MCP 版本升级**：评估 MCP 2026-07-28 stateless/无 session 规范，补每请求 `MCP-Protocol-Version`/`_meta` 协商与 OAuth 2.1 PRM/Bearer（若对接受保护远程 server）；保持“MCP 工具 vs A2A 任务”边界清晰，不做假的 TaskState 映射。
7. **P2 — 文档与验收**：在 `docs/AGENT-ADAPTER.md`/`SWARM_ORCA_REUSE_ZH.md`/`STATUS_ZH.md` 增加版本 profile、部署反代要求、Harness 命令；继续把真实平台联调列为未证明项。
