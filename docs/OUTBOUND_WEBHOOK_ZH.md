# 出站 Webhook 通道（终态交付事件）

> 状态（2026-12-30，`feat/webhook-ip-pinning`）：纯标准库实现，**出厂默认关闭**；
> 已接入真实交付出口（`flow/delivery_dispatch.py` 的 `default_sink`），
> 由本地 loopback HTTP 服务器的 20 组断言钉住签名/防重放/幂等/重试/超时/
> 禁重定向/SSRF/默认关/配置校验/脱敏/outbox 端到端，以及连接层 IP 钉扎
> （单次解析、TCP 直连已校验 IP、Host/SNI 保留原域名、多地址故障转移）。
> **未做真实公网端点联调**（真实公网 TLS 证书链、公网 DNS 与网关行为未验证）；
> 连接层钉扎的剩余边界见文末「已知边界」。
>
> 入站 webhook（GitHub/Slack/Linear 回调）走反向代理形态，见
> [WEBHOOK_REVERSE_PROXY_ZH.md](WEBHOOK_REVERSE_PROXY_ZH.md)；本文只讲系统**主动向外发**的交付通知。

## 1. 它解决什么

交付行（delivery outbox 记录）走到终态（成功/部分/失败/取消）或完成本地回执时，
系统可以把确定性的 JSON 事件 POST 到一个或多个已配置端点，供外部通知、工单、
对账或自有服务消费。

设计口径：

- **默认关闭、缺文件即关**：`config/webhooks.json` 不存在或 `enabled=false` 时，
  不产生任何网络请求；运行时紧急开关 `AGENT_STACK_WEBHOOK_DISABLE=1` 可立即停用。
- **失败如实记账，不假报成功**：端点返回不可重试错误（4xx/3xx/SSRF/配置或密钥错误）
  时，异常带显式分类交回 delivery-outbox，由既有重试/死信机制处理；
  只有全部端点 2xx 才在 Topic 事件里记 `delivery.sent` 并附脱敏后的 webhook 证据。
- **至少一次投递 + 稳定幂等键**：重试不换 `Idempotency-Key`，接收方应按该键去重。
- **密钥不入明文**：`secret_ref` 只接受环境变量或 secrets 引用，配置校验拒绝明文密钥。
- **纯 stdlib**：`urllib`/`http.client`/`hashlib`/`hmac`/`ipaddress`/`socket`，
  不引入第三方依赖；复用 `ports/httpguard.py` 的禁重定向、禁环境代理 opener。

## 2. 配置

出厂文件 `config/webhooks.json`（`enabled=false`、空端点）随仓库入库；
完整示例见 `config/webhooks.example.json`。复制示例为 `webhooks.json` 后按需启用。
配置路径可用 `AGENT_STACK_WEBHOOK_CONFIG` 覆盖；默认经
`runtime.paths.config_file("webhooks.json")` 解析（尊重 `AGENT_STACK_ROOT`）。

`agent-stack config validate`（`config_cli`）会校验该文件；非法 URL、明文密钥、
未知事件、越界数值、非法 CIDR、重复端点名等全部 fail-closed 并给出可读错误。
未知字段（拼错的键）走 warnings，不阻断。

### 2.1 顶层字段

| 字段 | 类型 | 默认 | 说明 |
|---|---|---|---|
| `schema_version` | int | `1` | 当前只接受 1 |
| `enabled` | bool | `false` | 总开关；`false` 或缺文件时零网络请求 |
| `timeout_s` | number | `5.0` | 单次请求超时，允许 `0.01..60` 秒 |
| `retry` | object | 见下 | 顶层默认重试参数，端点可覆盖 |
| `ssrf` | object | 见下 | 顶层默认 SSRF 策略，端点可覆盖 |
| `endpoints` | array | `[]` | 端点列表，按序尝试；任一端点最终失败会聚合抛错 |

### 2.2 端点字段

| 字段 | 类型 | 说明 |
|---|---|---|
| `name` | string（必填，非空、不重复） | 审计/日志里的端点标识，只含安全字符，不携带密钥 |
| `enabled` | bool | 缺省 `true`；可单独停用某端点 |
| `url` | string（必填） | 仅 `http`/`https`；不得内嵌 `user:pass@` 凭据；域名/字面 IP 均校验 |
| `secret_ref` | string | 签名密钥引用（见 §2.4）；也接受历史别名 `secret_env` |
| `events` | string[] | 订阅事件（见 §3）；省略或 `[]` 表示不订阅任何事件（该端点跳过） |
| `timeout_s` | number | 覆盖顶层超时 |
| `retry` | object | 覆盖顶层重试 |
| `ssrf` | object | 覆盖顶层 SSRF 策略（深合并） |

### 2.3 重试与 SSRF

`retry`：

| 字段 | 默认 | 边界 |
|---|---|---|
| `max_attempts` | `3` | 整数 `1..10` |
| `base_delay_s` | `0.2` | `0..30` 秒 |
| `max_delay_s` | `2.0` | `0..30` 秒，且 `base ≤ max` |

指数退避：第 `n` 次失败后等待 `min(max_delay, base * 2**(n-1))`；
429 且响应带 `Retry-After`（delta-seconds）时，等待时间取退避与 `Retry-After`
的较大值。仅对**网络错误/超时/5xx/408/409/425/429** 重试；4xx（除上述）、
3xx 重定向、SSRF 拒绝、配置/密钥错误为不可重试。

`ssrf`（顶层与端点同构，端点深合并）：

| 字段 | 默认 | 说明 |
|---|---|---|
| `deny_private` | `true` | 拒绝解析到回环/私网/链路本地/组播/保留/未指定地址的目标 |
| `allow_loopback` | `false` | 仅当解析结果**全部**是回环地址时放行（本机测试/内网 agent） |
| `allowed_hosts` | `[]` | 显式 host 白名单，精确匹配或 `*.example.com` 后缀匹配 |
| `allowed_cidrs` | `[]` | 显式 CIDR 白名单（IPv4/IPv6），命中即放行 |

配置期对**字面 IP** 立即分类（不做 DNS）；运行时每个端点的整轮投递在发送前
**只做一次** DNS 解析（字面 IP 不解析），并对全部结果地址分类。DNS 解析失败/
无可用地址属于可重试的网络错误（区别于策略拒绝）。

> 连接层 IP 钉扎（关闭 DNS rebinding 的解析/连接 TOCTOU）：校验通过后，实际
> TCP 连接直接落到本次解析出并校验过的具体 IP（多地址按解析顺序尝试，传输层
> 失败可在已校验地址间故障转移），底层 `http.client` 不会再按 hostname 重新
> 解析；请求 `Host` 头仍为原始 hostname，HTTPS 的 TLS SNI 与证书主机名校验也
> 仍使用原始 hostname（不会拿 IP 校验证书）。重试不重新解析、不更换钉扎地址。
> 显式 `allowed_hosts` 是运维确认的 host 例外：仍会解析以取得可连 IP，但跳过
> 地址分类。
>
> 仍存在的边界（见 §7）：钉扎只消除「同一轮解析结果在连接时被替换」的窗口，
> 不防御解析当下权威 DNS 本身返回恶意地址（那是 SSRF 策略/出口代理的信任边界）；
> 也不做证书钉扎或 DoH。默认拒绝私网地址是缓解措施，完整边界需配合网络层控制。

### 2.4 密钥引用（禁止明文）

`secret_ref` 只允许以下形态：

- `env:VAR_NAME`：**仅**从进程环境变量读取（不读 secrets 文件）；
- `secret:NAME`：经 `agent_stack.config.secret()` 解析（进程 env →
  `config/private/secrets.env` → 旧 `config/stack.env`）；
- `$VAR` / `${VAR}`：等价于 `secret:VAR`（走同一解析链）；
- 裸大写环境变量名（如 `WEBHOOK_SECRET`）：等价于 `secret:WEBHOOK_SECRET`。

密钥解析为空时，已启用端点**拒绝无签名发送**（fail-closed），并以不可重试的
配置错误进入 outbox。配置校验还会拦截 `sk-...`、`ghp_...`、`AKIA...`、
`Bearer ...`、`Basic ...` 等明文密钥形状；URL 内嵌入用户名密码同样被拒。
异常文本与审计证据统一经 `ports.obslog.redact` 清洗，不回显密钥、签名、
`Authorization` 头或 URL query 凭据。

## 3. 事件与载荷

### 3.1 订阅事件

- `delivery.finalized`：通用交付回执事件（所有终态/完成路径）；
- `topic.succeeded` / `topic.partial` / `topic.failed` / `topic.cancelled`：
  按交付 outcome 拆分的终态事件；
- `*`：订阅全部（通配）。

选择优先级：端点订阅了具体的 `topic.<outcome>` 或 `*` 时，发对应终态事件；
否则若订阅了 `delivery.finalized`，发通用回执；都不匹配则该端点跳过
（审计记 `skipped: event_not_subscribed`），不发请求。未知事件名在配置校验期报错。

### 3.2 请求体

body 是确定性 JSON（`sort_keys=True`、紧凑分隔符、`ensure_ascii=False`），
不含墙钟时间、随机数或租约字段，因此同一交付行每次重试字节一致：

```json
{
  "event": "topic.succeeded",
  "delivery_id": "outbox 行 id",
  "idempotency_key": "稳定幂等键",
  "topic": "...",
  "outcome": "succeeded",
  "request_id": "...",
  "reply_to": "...",
  "goal": "...",
  "summary": "...",
  "artifacts": [],
  "verify": null,
  "completeness": null,
  "delivery_dir": "...",
  "created_at": "..."
}
```

字段是白名单摘取；`goal`/`summary` 截断（2000/2400 字符），`artifacts`
最多 24 项。`delivery_dir` 等可能含本机路径，只会发往运维自己配置的端点；
不要把 webhook URL 当作公开日志通道。

幂等键优先取 outbox 行已有的 `idempotency_key`，其次行 `id`，都没有时由
`topic|request_id|outcome|delivery_dir` 的 SHA-256 派生稳定键。

## 4. 签名、防重放与请求头

每个请求携带：

| 请求头 | 内容 |
|---|---|
| `Content-Type` | `application/json; charset=utf-8` |
| `User-Agent` | `agent-stack-outbound-webhook/1` |
| `X-Webhook-Event` | 实际发送的事件名 |
| `X-Webhook-Timestamp` | Unix 秒（字符串） |
| `X-Webhook-Nonce` | 每次请求随机 16 字节 hex |
| `X-Webhook-Signature` | `sha256=<hex>` |
| `Idempotency-Key` | 稳定幂等键（重试不变） |

签名基串为：

```
<timestamp>.<nonce>.<body>
```

HMAC-SHA256，密钥为解析后的明文 secret，输出 `sha256=<hex>`。

接收方验签（仓库内可直接用 `verify_signature`）：

```python
from agent_stack.gateways.external.outbound_webhook import verify_signature

ok = verify_signature(
    secret, raw_body_bytes,
    timestamp=headers["X-Webhook-Timestamp"],
    nonce=headers["X-Webhook-Nonce"],
    provided=headers["X-Webhook-Signature"],
    max_age_s=300,
)
```

`verify_signature` 用 `hmac.compare_digest` 常量时间比较，任何畸形输入返回 `False`，
时间戳默认允许 ±300 秒窗口。**防重放只校验时间新鲜度**；窗口内同一 nonce 的
一次性去重需要接收方自己维护（本通道不做服务端 nonce 存储）。重试会生成新的
timestamp/nonce，但 body 与 `Idempotency-Key` 不变——接收方以幂等键判定业务重复（重试会换 nonce）。

## 5. 重试、超时、重定向与代理

- 超时：`urlopen(timeout=...)`，超时/连接错误归类 `retryable`。
- 重试状态：408/409/425/429 与 500/502/503/504；429 读 `Retry-After`。
- 不可重试：其余 4xx（400/401/403/404/410/415/422 等）、3xx（**不跟随重定向**，
  避免 urllib 默认把签名头带到重定向目标或跟随到被禁地址）、SSRF 拒绝、
  配置/密钥错误。
- 代理：复用 `ports.httpguard.no_redirect_opener()`，`ProxyHandler({})` 禁用
  环境代理，避免 `HTTP_PROXY` 把流量导向非预期出口；生产 opener 在同一工厂上
  追加连接层 IP 钉扎的 HTTP/HTTPS handler（禁重定向与禁代理不变）。
- 多端点：对所有启用端点逐个尝试；任一失败则聚合抛错，错误分类取最保守
  （存在 `non_retryable` 即不可重试，其次 `delayed`，否则 `retryable`）。

## 6. 与交付 outbox / 审计的衔接

真实接入点是 `flow/delivery_dispatch.py::default_sink`：在本地发送副本与
外部 delivery hook 之后，调用 `_dispatch_webhooks(row)`。

- 未启用/紧急关闭/无端点：返回 `{"enabled": false, ...}`，不产生网络请求，
  不影响既有交付流程。
- 成功：返回每个端点的 `name/event/status/attempts/idempotency_key`；
  `_dispatch_with_lease` 在 `delivery.sent` Topic 事件里追加脱敏摘要
  （`name/event/status/attempts/skipped/error_category`，无密钥/签名/URL query）。
- 失败：异常经 `_record_dispatch_failure` 把显式 `error_category`、
  `status_code`、`retry_after` 传给 `OUTBOX.try_mark_attempt`；可重试错误
  留在重试队列并按退避/Retry-After 重投，不可重试错误进 dead 状态。
  **不会写 `delivery.sent`，也不会把本地 outbox 副本当成外部送达。**

outbox 行的幂等键、topic、request_id、reply_to、summary、artifacts、
delivery_dir 等字段即载荷来源；历史行在重试时仍使用同一幂等键。

## 7. 已知边界（诚实声明）

- 只做了本地 loopback HTTP 服务器与离线假解析器/假连接的验证（签名、验签、
  重放窗口、幂等、退避、429、超时、3xx、SSRF/DNS 失败、配置校验、脱敏、
  outbox 端到端，以及单次解析、TCP 钉到已校验 IP、解析后 DNS 变化不影响
  钉扎目标、被拒地址零连接、Host/SNI 用原 hostname、多地址故障转移）；
  **未对接真实公网 webhook 端点**，真实 TLS 证书链、公网 DNS、网关行为未验证。
- DNS rebinding 的「解析后、连接前被二次解析替换」窗口已由连接层 IP 钉扎关闭：
  每个端点整轮投递只解析一次，TCP 直连本次校验过的 IP，Host/SNI 保持原域名。
  但钉扎不覆盖以下残留信任边界：
  - 解析当下权威 DNS 就返回被策略允许的地址（或域名本身在 `allowed_hosts`
    白名单内）时，系统无法识别该地址的真实归属；高安全要求场景仍应配合
    `allowed_cidrs`、固定出口代理或网络层隔离。
  - 未做 TLS 证书钉扎（SPKI pinning）、DNS-over-HTTPS/DoT，也未限制解析器
    自身的可信性；HTTPS 仍依赖系统信任库与域名证书校验。
  - 钉扎作用于本次投递的连接层；若端点在 HTTP 响应中要求跳转到新 URL，
    仍受「不跟随重定向」约束（3xx 原样失败），不会用新 URL 发起二次请求。
- 接收方 nonce 去重、业务幂等落地由外部端点负责；本通道只保证键稳定与
  签名新鲜。
- 载荷可能包含本机 `delivery_dir` 与任务摘要；端点 URL 与密钥应按敏感基础设施
  管理（密钥走 env/secrets，URL 不进日志）。
- 关闭开关优先级：`AGENT_STACK_WEBHOOK_DISABLE` 高于配置 `enabled`；
  配置文件损坏/校验失败会抛错（fail-closed），不会静默退化为「看似关闭」。

## 8. 本地验证

```bash
cd <repo>
PYTHONPATH=src python3 tests/unit/test_outbound_webhook.py
```

该脚本用 `http.server.ThreadingHTTPServer` 在随机端口起 loopback 服务，
不依赖外网、不写仓库文件（独立临时 HOME/TOPICS/OUTBOX）。覆盖：

1. 配置正负向（非法 URL/明文密钥/未知事件/越界/坏 CIDR/重复名）与未知字段警告；
2. 密钥引用解析（env/secret/`$VAR`/裸名/空值）；
3. HMAC 签名、常量时间验签与过期时间窗；
4. 事件订阅与通配/通用事件选择；
5. 真实 loopback 投递、服务端验签、确定性 body 与稳定幂等键；
6. 有限重试、指数退避、429 `Retry-After`；
7. 超时归类可重试；
8. 3xx 不跟随（不向重定向目标发请求）；
9. SSRF 默认拒绝、`allow_loopback`/`allowed_hosts`/`allowed_cidrs` 例外、
   字面 IP 与运行时 DNS 分类、DNS 失败可重试；
10. 默认关闭、缺文件、紧急开关零网络请求；
11. `config/webhooks.json` 经 `config_cli validate` 与运行时加载一致；
12. 异常/日志脱敏（无密钥、签名、Authorization）；
13. `default_sink` + outbox 端到端：成功 delivered 且记 `delivery.sent`，
    5xx 可重试留队，401 不可重试进 dead，关闭时不发请求；
14. 连接层 IP 钉扎：每端点整轮仅一次解析（重试不重解析）、TCP 目标为已校验
    IP 地址、解析后 DNS 变化不改变钉扎目标、被拒/DNS 失败在连接前抛出且
    零 TCP 连接、Host 头与 HTTPS SNI/证书校验使用原 hostname、多已校验地址
    按序故障转移、字面 IPv6 与 `allowed_hosts` 解析钉扎共存。

相关既有回归：`tests/unit/test_delivery_dispatch.py`、
`test_delivery_outbox.py`、`test_delivery_completeness.py`、
`test_config_cli_upgrade.py`。
