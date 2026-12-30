# Webhook 公网入站：反向代理形态

> 状态（2026-12-30，真实证明线批次3-C）：反代配置样例与本地真 HTTP
> 模拟验证已落地；**真 GitHub/Slack/Linear 公网回调仍未联调**——需要
> 用户的公网域名/反代主机与平台侧配置，本机证据只证明「反代改写后
> 的请求形态」被 gateway 从严受理/拒绝。出站 webhook 通道已于同日
> 落地（默认关闭、HMAC 签名+幂等+重试+SSRF 防护，接入交付 outbox
> 终态事件，见 [OUTBOUND_WEBHOOK_ZH.md](OUTBOUND_WEBHOOK_ZH.md)）；
> Slack `response_url` 仍不回发，控制台/outbox 为默认交付口径，
> 见 [STATUS_ZH.md](STATUS_ZH.md) §8。

## 1. 为什么必须反代

入站路由 `POST /v1/triggers/<name>`（`scripts/agent-gateway.py`）
在两道既有守卫之后：

1. **Host/Origin 守卫**：Host 必须是 `localhost` 或 IP 字面量
   （防 DNS rebinding 把攻击者域名伪装成本地服务），Origin 存在时
   必须与 Host 精确同源，`Sec-Fetch-Site: cross-site/same-site`
   直接拒。平台回调的 Host 是你的公网域名——直连必被 403。
2. **token 鉴权**：POST 要 operate 角色
   （`AGENT_STACK_GATEWAY_TOKEN_OPERATE`）。平台回调不带这个
   token——直连必被 401。

这两道守卫是安全不变量，**不为 webhook 放宽**。公网形态是把
反向代理放在 gateway 前面，由反代完成两件改写，gateway 本体
零改动、继续只绑回环：

```
GitHub/Slack/Linear ──HTTPS──▶ 反代（公网域名，TLS 终止）
                                 │  只转发 POST /v1/triggers/*
                                 │  Host := localhost
                                 │  Authorization := Bearer <operate token>
                                 │  剥 Origin/Sec-Fetch-Site/X-Forwarded-For/X-Real-IP
                                 │  签名头与原始 body 原样透传
                                 ▼
                        agent-gateway 127.0.0.1:9300
                                 │  Host 守卫 → operate 鉴权 →
                                 │  HMAC 验签（四变体从严）→ 受理账本 → intake
```

样例（最小可用，secret 只用环境变量占位符）：

- nginx：[config/webhook-proxy.nginx.example.conf](../config/webhook-proxy.nginx.example.conf)
  （`envsubst` 只替换 token 变量后部署，渲染产物 0600 不进仓库）
- Caddy：[config/webhook-proxy.caddy.example](../config/webhook-proxy.caddy.example)
  （`{$AGENT_STACK_GATEWAY_TOKEN_OPERATE}` 原生 env 占位符，自动 TLS）

## 2. 部署清单

1. gateway 用分级令牌启动并保持回环绑定（旧单 token 是 approve
   全权，**不要**拿它做反代注入）：
   `AGENT_STACK_GATEWAY_TOKEN_OPERATE=<值> python3 scripts/agent-gateway.py --host 127.0.0.1 --port 9300`
2. `config/triggers.json`（照 `config/triggers.example.json` 复制）
   里每个要对外暴露的触发源都配 `secret_env` + `signature_scheme`
   （`github`/`slack`/`linear`；通用源不写 scheme 走通用 HMAC），
   密钥真值只进 gateway 进程环境，不进配置文件。
3. 反代进程环境注入同一个 operate token，套用样例，域名换成
   自己的；平台侧把 webhook URL 填
   `https://<域名>/v1/triggers/<name>`，签名密钥与 `secret_env`
   指向的值一致。
4. 自检：无签名 `curl -X POST https://<域名>/v1/triggers/<name>
   -H 'Content-Type: application/json' -d '{}'` 应得 **401**
   （签名校验失败）——说明反代改写已通、验签在岗；得 403 是
   Host 没改写对，得 401「需要 token」是注入的 token 与 gateway
   不一致（注意：鉴权失败限速按来源 IP 计，反代后所有请求同为
   127.0.0.1，token 配错会把整条链限速 5 分钟，先修 token）。

## 3. 威胁模型

**token 注入点是信任边界。** 反代对任何能连上公网端点的人都
注入 operate token，所以注入之后 token 不再区分调用方——它只
证明「请求经反代进来」。由此推出的硬性要求：

- **调用方鉴权只剩平台 HMAC 签名。** 每个暴露的触发源必须配
  `secret_env`（+ 对应 `signature_scheme`）。gateway 对未配
  secret 的源按配置显式选择不验签——这种源经反代等于任何人
  POST 即可建 topic，绝不能暴露。签名校验仍在 gateway 内从严
  执行，四变体口径不变（`gateways/external/triggers.py` 单一
  事实源，声明了 scheme 就只认该平台的头，不跨头兜底）：

  | 变体 | 签名头 | 形状 | 防重放 |
  |---|---|---|---|
  | github | `X-Hub-Signature-256` | `sha256=<hex>` | 无时间窗（靠 delivery 幂等键去重） |
  | slack v0 | `X-Slack-Signature` + `X-Slack-Request-Timestamp` | `v0=<hex>`，签 `v0:<ts>:<body>` | timestamp ±300s |
  | linear | `Linear-Signature` | 裸 hex | body 内 `webhookTimestamp` ±60s（在签名内不可伪造） |
  | generic | `X-Hub-Signature-256`/`X-Signature-256`/`X-Webhook-Signature`/`X-Signature` | `sha256=<hex>` 或裸 hex | 无时间窗 |

  密钥环境变量缺失、签名头缺失/形状不符/错签/过期窗一律 401
  fail-closed，拒绝进受理账本（脱敏、不存正文）。
- **只转发一条路径。** operate token 还能 `POST /v1/tasks` 提交
  任务、ack 交付——样例只开 `POST /v1/triggers/*`，其余 404。
  不要图省事整站反代。
- **token 真值只出现在部署机**：反代进程环境（Caddy）或渲染后
  的 0600 配置（nginx），与 gateway 环境同值；仓库样例只有
  占位符。轮换时两边同换；怀疑泄漏先换 token 再查账本。
- **Host 改写是刻意绕过 rebinding 守卫的那一步**，所以反代
  本身必须可信：TLS 终止在反代、gateway 不绑公网网卡、反代
  到 gateway 只走回环。剥 `Origin`/`Sec-Fetch-Site` 是因为它们
  与改写后的 Host 必然不同源（留着会被守卫拒，且平台回调本就
  不带）；剥 `X-Forwarded-For`/`X-Real-IP` 是因为可伪造、本形态
  不靠它们判定（gateway 无 token 回环口径下见 XFF 直接拒绝，
  也是防「经反代冒充回环直连」的既有防线，不动它）。
- **body 不许被反代变换**：验签覆盖原始字节。不要在反代上开
  会改 body 的模块（重写/解压/注入）；样例已关 nginx 请求缓冲
  并把 body 上限与 gateway 的 1 MiB 对齐。
- 残余风险如实说：github/generic 变体无时间窗，截获的合法
  回调可重放——靠 delivery/event 幂等键去重（同一次调用重投
  不重复建 topic），但换 event id 的伪造仍需签名密钥；平台
  密钥泄漏 = 可触发对应源，处置是轮换平台密钥 + 查受理账本。

## 4. 本地证据（不冒充公网联调）

`tests/unit/test_live_proof_webhook_proxy.py` 起真 gateway
（operate 分级令牌），按反代改写后的形态（`Host: localhost` +
注入 operate token + 平台签名头）打四签名变体，验：正签受理
200、错签 401、slack/linear 过期窗 401；并验直连形态仍被拒：
公网 Host（带不带 token）403、localhost Host 无 token 401、
read 角色 token 403。样例文件本身也被该测试钉住：含 Host 改写
与 token 占位符、只开 triggers 路径、不含 token 真值形状。

未证明：真平台公网回调（域名/TLS/平台配置）、反代软件本身的
配置语法（本机无 nginx/caddy，未跑 `nginx -t`/`caddy validate`；
样例按官方配置语义手写，部署时先跑各自的校验命令）。
