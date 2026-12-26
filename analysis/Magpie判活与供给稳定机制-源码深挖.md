# Magpie 判活与供给稳定：源码级调研

- 调研对象：`yetone/magpie`，commit `24418192`（2026-12-26 浅克隆，只读）
- 方法：静态读码，未真机跑 Magpie；行号/符号以该 commit 为准。未验证项单列 §8。
- 关心的问题：它能不能把不稳定的免费供应变成稳定输出？能不能真正判断模型/上游"是否还活着"？而不是靠 pid、TTL 快照这类伪判据。

## 0. 结论

1. **能，且比我上一轮描述的完整得多。** 429 在 Magpie 里是"休息"（可等待、可换账号、可恢复），不是"关掉"；错误从真实响应体分类；有后台恢复探针和真实最小请求测试；会话亲和以 **key/账号 + 模型** 为单位钉住"上次答上来的那条"，按厂商真实缓存读数决定要不要粘，并且落在磁盘上。
2. **它的"活"不是布尔值，是证据状态。** 没有全局 `alive: true`；状态是 `Rest{Why, Status, Until, Failures, Model, Probed, Rate}`（为什么休息、何时再试、是否后台在探）加上每次真实请求的结果。**时间只回答"什么时候可以再问一次"，不回答"它现在活着"。** 恢复靠真实请求成功或探针得到响应。
3. **但"真没响应不关"的观察是对的，属于默认阈值与探针覆盖面的缺口**：流式的首 token 等待默认是 0（= 一直等），只有配置了 `FirstToken` 才会切走并记 `slow`；非流式等响应头最长 10 分钟；后台探针只覆盖 key 级、5xx/超时类、非订阅、非限流/额度类的休息，且只探 `/models`（代码注释自己承认：列表能答不代表 chat 能答）。
4. **接法因而很清楚**：让 Magpie 当唯一供给网关（含 CLI 壳的 base_url），我方只选模型/组、做题级预算；会话 ID 显式传 `X-Magpie-Session`；每组配 `Stays`、`FirstToken`、`Patience`；读 `GET /v1/magpie/route` 拿实时路由/休息/亲和证据；同时**删掉我方并行的 probe 快照、冷却阶梯、pid/TTL 租约**，否则两套判据互相打架（上一轮已看到 429 被三层放大）。

## 1. 它怎样判断"还活着"——证据链

### 1.1 没有 alive 布尔，只有 Rest（休息）记录

`internal/gateway/routing.go:1531` `type Rest struct`：

- `Why`: `failCredit / failQuota / failRate / failOther`（另有 `failSlow`、`failRestricted`、`failVerify`、`failProxy`、`failCut`、`failOverloaded`、`failSuspended` 等；常量见 `routing.go` 约 665 行起）。
- `Until`: 何时再试；`By` 说明时长来源：`retry-after`（厂商头）、`resets`（Claude Code 给的恢复时间）、`window`（额度窗口）、`credit`（半小时起、连续翻倍）、`quota`（厂商没说时间）、`cooldown`（1 分钟）、`backoff`（每次失败更长）、`overloaded`（30 秒起翻倍至 10 分钟）、`restricted / disabled / plan / suspended / turned-away`（等人工或等厂商）。
- `Failures`: 连续第几次，决定退避；成功一次清零（`policy` 里同名的 `ok()` 语义类似）。
- `Model`: 非空时只休息该账号/key 上的这一个模型（例如共享池里某个模型单独用尽），空 = 整个账号/key。
- `Probed`: 这个休息是否正在被后台探针问；`Rate`: 厂商说的是"频率限制"还是"额度用尽"（界面分开显示）。
- `Error`: 厂商原话；`Key`: 休息的作用域键（账号或 key）。

休息表持久化到磁盘（`internal/gateway/rest_store.go` 的 `saveRests/loadRests`，文件 `rests.json` 一类），重启/更新后不丢。

### 1.2 分类看真实响应，不只看状态码

`internal/gateway/routing.go:960` `failure(status, body)` → `failureWords`：

- 先剥离回显（`provider.Unechoed`），再按状态 + body 里的厂商词分类；
- 例：429 带 "credit"/"money" 词 → `failCredit`（长休息）；429 是分钟级限流 → `failRate`（短休息）；402 说的是 usage limit 而不是钱 → `failQuota`；403 "high demand" → 当 `failOther` 的忙（`failbusy` 规则 `demandRefused`，`routing.go` 约 986 起）；
- 代理 502 / 连接被中间层切断 → `failProxy`（不怪账号）；离线/没连上 → `failOffline/failUnreached`（不休息）；请求历史被拒 / 上下文超长 → `failOther/failOverflow`（不休息账号，后者请求太长换有窗口的成员）；
- 流中途被插件主动切断 → `failCut`（重试但不休息任何人）；安全过滤以 502 形式返回 → 不重试（`passing()` 里 `policyRefusal`）。

所以"一个临时 429 就整条拉黑"在这套模型里不会发生：429 先被识别为 rate/credit/quota 之一，再按对应时长休息；`Rate` 与额度用尽是两种语义。

### 1.3 后台恢复探针（不是定时假装健康）

`internal/gateway/rest_probe.go`：

- `restProbeSteps = 1m, 2m, 5m, 10m`（首次在休息开始 1 分钟后，之后 2/5/10 分钟），每次等 20 秒；
- 探的是 `p.List(ctx)`（厂商 `/models` 列表，**不耗额度**），答了就立刻解除休息（`lifted`），不用等 `Until`；
- 若探针刚解除休息，30 分钟内真实请求又失败（`restProbeMiss`），记入 `missed`，不再对这个 key 做后台探测，直到它真正答上一次请求（`probeAnswered` 清掉）；
- **覆盖面有限**（`probeable` 函数写明）：只探 key 自己的休息；只探 `failOther` 且 `By=="backoff"`、状态 5xx / 408 / 0、且没有 Retry-After 的；**不探**订阅账号、插件的 key、模型级休息（`r.Model != ""`）、限流/额度类（它们有明确到点时间）；`/models` 能答不代表 chat 能用，代码注释自己写了这一点，用 `restProbeMiss` 兜。

这就是"真正测活"的正确形态：**用真实结果触发休息，用真实探针争取提前恢复**；但它是 key 级的恢复探针，不是每个模型都持续探。

### 1.4 真活体测试 `provider.Test`

`internal/provider/test.go`：`Test sends the smallest possible request to each endpoint the vendor serves, signed with a key made for it and asking for a model that key sees, and reports what came back.`

- 返回 `Result{OK, Status, Millis, Model, Error, Account, ...}`；
- 用途是编辑器里的 Test / 探测配置（`usage/probes.go` 把这种自发请求标成 `SourceProbe`、`Counted nowhere`，不污染用量/配额）；
- 不是常驻健康守护。也就是说：**要"测一下某个模型/账号还能不能用"时，Magpie 有真实小请求测试；平时靠真实流量 + rest 探针。**

### 1.5 真没响应的边界（关键缺口）

- `internal/gateway/upstream_transport.go`：`upstreamHeaderWait = 10 * time.Minute`（请求发出去后最多等响应头 10 分钟）；`vendorTransport` 还有 `stallGuard`、HTTP/2 静默连接 ping 掉线检测（注释在文件头第 1–30 行）。
- `internal/gateway/fallback.go`：`groupBudget = 540 * time.Second`——小于客户端常见的 600 秒，保证错误由 Magpie 报出来，不让客户端先挂断。
- 首 token：`internal/gateway/gateway.go` 约 5979–6073：`firstToken` 来自组/提供者的 `FirstToken` 配置；**只对 streaming 生效**；`0` 表示不设，等多久都行（`provider/group.go` 注释："0 or less waits as long as it takes"）；超时就放弃这个成员问下一个，并在 `gateway.go:7084-7090` 记为 `failSlow`（无首 token）。
- 慢的积累：`internal/gateway/routing.go` `restSlow` + 常量 `slowRests = 2`、`slowForget = 30 * time.Minute`：一次慢不怪它（长 prompt 到哪都慢），同账号同模型 30 分钟内第 2 次慢才开始休息，从 1 分钟起每次翻倍，到提供者上限。

**所以默认配置下**：一个上游挂起不返回（非流式）最长可以等 10 分钟；流式若没设 `FirstToken` 会一直等；真正挂死的判定依赖到达超时/断开/流超时后的失败，再走休息。你观察到的"真没响应也不会关"不是错觉，是默认阈值松 + 探针只覆盖 key 级的结果，不是完全没有机制。

### 1.6 一句话

> 时间在 Magpie 里只负责"下次什么时候再试"；"是否活"由真实请求结果（含首 token、响应体、状态码）与真实探针决定，休息状态落盘，恢复可以被探针提前触发。

## 2. 它怎样把不稳定变稳定

1. **同提供者的多个 key / 账号 = 多个候选**（`fallback.go` 文件头注释）："A provider with several keys on is several candidates, one per key, in order… when one account runs out, the next account of the same provider takes the request before any fallback model does." 换账号/key 在同一提供者内先于换模型发生。
2. **首字节提交点**：`fallback.go:3-13`："The request goes to the next one only while none of the reply has been sent, so an agent sees one clean answer from whoever gave it, never a half from each." 一旦向 agent 写出第一个字节，绝不换上游——不会出现"半段来自 A、半段来自 B"。
3. **429 不是立刻报错，而是等**：
   - 同一候选重试（`fallback.go::passing`）：指数退避 1s/2s/4s，或 `Retry-After`（小于 `longestPause=8s` 时）；`rateRetries = 3`；只对"过得去"的失败（busy 状态、429 的 rate、连接断/区域拒绝）重试；
   - 全员都忙时 **group patience**（`internal/gateway/patience.go` 文件头 24–37 行）：当所有成员都是"可恢复的失败"且还没有回复给 agent，请求不直接结束；按 2/4/8/16/30 秒的间隔轮询重规划（`replanRounds = 12`），最长等组的 `Patience`（默认 60 秒，最大 240 秒；`provider/group.go:149-155`）；流式 agent 期间用 SSE 注释保活；
   - 只有"过得去"的失败进入 patience（`busy()`）：overloaded/unavailable/timeout/忙/分钟级 rate；额度用尽、钱、token wall、代理拒绝、安全保护、后半段切断等不进入，直接下一步或报错。
4. **慢**：组配 `FirstToken` 后，无首 token 就换下一个成员；重复慢则 `restSlow`。把"慢"与"死"分开记账。
5. **错误分类防止误伤**：代理/网络问题不怪账号；安全拒绝不重试；`didNotStream`（流式请求却回整段）不在原地重试；请求历史被拒不当额度问题；`overflow` 换有窗口的成员而不休息。这些都在 `failureWords` / `passing` / `busy` 里逐条有注释与案例编号。

## 3. 它怎样保护上下文——会话亲和

这部分直接对上了你的要求，且比我上一轮的方案更彻底。

### 3.1 粘的单位是"上次答上来的 key/账号 + 模型"

- `fallback.go:364` `candidate.who()`：配了 key 的返回 `providerID#keyHash`，否则 `restKey()`（账号）；`candidate.vendor()` 在 remote magpie 后还带对端 provider。
- `affinity.go` 的 `st.on(c)` 要求 `c.sameVendor(st.who, st.model)` 且 pin 相同（`pinned`），即 **同账号/key + 同模型**，不是仅同模型或同供应商。
- 这正面解决"同模型换供应商/账号也会丢缓存"：Magpie 的缓存是跟账号/key 走的，所以亲和绑定到账号/key。

### 3.2 粘多久由证据决定

`internal/gateway/affinity.go` 文件头 3–27 行 + 常量：

- 模式（`provider/group.go` 55–72）：`off` 从不粘；`turn` 仅在同一个 turn 内（工具结果回传期间），用户再说话就可换；`session` 整个会话；`strict` 整个会话且即使休息/额度用尽/超 cap 也不换（返回错误而不是换人）；默认 `""` = auto。
- `auto`：turn 内总是粘；跨 turn 时看**厂商真实报告的缓存读/写 token**：`cacheWorth = 1024`（读过或写过至少 1024 token 才值得留）；"写过"也算"读过"（首轮写了整段，下一轮留在原地就能读到）；厂商不报缓存（OpenAI 自动前缀缓存、Gemini）时，把发出的 prompt 视为写入，所以下一轮仍留；
- 冷却时间 `cacheCold = 5 分钟`；ChatGPT Codex `chatGPTCold = 1 小时`；DeepSeek 自有 API `deepseekCold = 1 小时`；`cache_control ttl 1h` 的 `cacheHour = 1 小时`；
- 持久化：`stickKeep = 30 天`、最多 4096 个会话（`sticksKept`），落盘到 `affinity.json`（`sticksPath()`），**重启/更新后不把对话交给路由排第一的别人**；保护的是厂商粘贴的缓存与 sealed reasoning（ChatGPT/Claude 的加密推理换账号会被拒）。
- 何时移走：只有绑定的那个在休息 / 额度几乎用尽 / 规则或轮换要求时；`strict` 时可改为拒绝对话（`goneError`），适合"宁报错也不换上下文"的场景。

### 3.3 会话怎么识别

`gateway.go` 的 `affinityID`（约 15417 行）：
- 先看请求头里的会话 ID（`sessionHeaders`，Claude Code 的 `x-claude-code-session-id` 等；子代理另有 `x-claude-code-agent-id` 区分）；
- 再看 `X-Magpie-Session`（`SessionHeader`，`gateway.go` 约 15360；注释：给用法日志区分同一模型上的多个会话；我方可直接用它把会话 ID 传进去）；
- 都没有时才从会话开头稳定地算哈希（`conversationID` / `historyID`：跳过 system/developer 消息，取首条用户消息，或从首条到首条含用户自有内容的用户消息； compaction 改变不了它）。

### 3.4 亲和不是锁

它只是"下次优先仍走上次答上来的那个"的记录；不占住该账号/key，别的会话仍可用同一账号/key，并发由单独的并发上限/通道（group caps / lanes）控制。**这正是你说的"尽量用这个供应商的这个模型，但空闲也不禁止别人用"**。

## 4. 适配层能看到什么（可观测面）

- `GET /v1/magpie/route`（`internal/gateway/session_route.go` 文件头）：某会话最新一轮路由，回答仍在进行中就能看；字段有 `Asked / Model / Served / Tries / Order / Affinity / Status / Error / TTFT / Sent / Retried`；`?id=` 可看历史某次；`Order` 里每个座位带 `Rest`（休息原因/截止）。这是给 agent UI 实时显示用的，也是我方"实时反馈"最直接的来源。
- `GET /api/providers`（`internal/gui/providers.go:2718`）：账号/key 列表带 `KeyRest`（`providers.go:2380-2393`：Why/Status/Until/By/Probed/Model/Rate/Error），以及 `accountRests`（`gui/api.go`）；这是"哪些账号在休息、为什么"的查询面。
- 请求 trace / 历史里带 `Rest`、`Affinity`、`Tries`（`trace.go:437`、`route_seats.go:37`、`history.go:702`）。
- 请求头：`X-Magpie-Session`（会话 ID）；`X-Magpie-Account`（把请求钉到某个账号/key，只试它，不能服务时直接告诉调用方原因而不是换人——适合我方做单点测活/钉住）；`X-Magpie-Account` 的注释在 `gateway.go` 中 `SessionHeader` 之后。

## 5. 局限与不能指望的

1. 没有"所有模型当前是否 live"的全局表；未试过的模型状态是未知，首个请求本身就是发现过程（这是证据模型的必然代价）。
2. 后台探针只到 key 级 + `/models`，覆盖 5xx/超时类；模型级休息、限流/额度、订阅账号不探；`/models` 能答 ≠ 该模型 chat 可用（代码自己承认）。
3. 无响应默认太有耐心：`GroupFirstToken=0` 即一直等；非流式等头 10 分钟；`failSlow` 只有在配了 `FirstToken` 时才出现。要得到你要的"真没响应就判坏"，必须在组/提供者上配 `FirstToken`，用 `Patience` 吸收短暂忙，`Stays` 定粘性策略；否则只能靠外层超时+看门狗。
4. 它内部也有"模型选择"能力（`classify.go` 的意图分类器、`rules.go` 的规则、`Group` 自动路由/权重）。如果请求交给这种多模型混合组，Magpie 会在成员间换模型——那就变成 Magpie 选模。要保持上层选模权：请求显式指定模型，组内只放**同一个模型**的不同供应商/账号，或者不用它的规则/分类器/混合组。
5. 它不管跨会话任务预算、任务阶段、验收、盲审独立性、交付账本；这些仍是我方。

## 6. 对 agent-stack 的直接结论

1. **模型流量统一进 Magpie**：API 壳与 CLI 壳（Hermes 等）的 base_url 都指到 Magpie；我方只发"选定模型（或同模型组）+ 请求"。上游账号/key 轮换、429 等待、首字节前故障转移、慢首 token 切换、缓存感知粘住，全归 Magpie。这样"同模型换供应商"由 Magpie 的账号亲和兜住，不会变成会话级换模。
2. **会话 ID 显式传**：`X-Magpie-Session` = 我方 `(topic, workstream, role, session)` 派生的稳定 ID（CLI 壳要确认能否注入请求头；不能就用它认得的 session header，或退到首条消息哈希，行为仍成立）。我方不再维护第二套 affinity（`AFFINITY_TTL=12h` 那套在 Magpie 模式应关闭）。
3. **组配置**：每个我方候选模型建一个同模型组（成员 = 该模型在各供应商/账号上的通道）。按需要的切换策略设 `Stays`（`auto` 最省 token；`session` 整会话；`strict` 宁报错不换）；设 `FirstToken`（如 30–60 秒，按免费模型实际 TTFT 分位定）和 `Patience`（60–240 秒）吸收临时 429；不要给它跨模型的混合组和规则/分类器。
4. **我方读状态**：实时用 `/v1/magpie/route`（按 `X-Magpie-Session` 查）；选型/看板用 `/api/providers` 的 rest 状态；不要再用我方 `probe.py` 的 30 分钟 TTL 快照当健康真相。
5. **拆掉我方并行判据（Magpie 在线时）**：`policy.fail` 的冷却/`fails` 累积、`session.py:899/909` 的 `report_failure + exclude_family` 首败换模型，全部改为消费 Magpie 的返回（它已经等了、换了、或明确报错）。`probe.py`、`policy.fail`、`hold` 只保留为无 Magpie 时的保底。
6. **保底模式也要改掉伪判据**：
   - 不要用 pid 判断持有者/会话活着（PID 复用、僵尸、跨容器都不可靠），不要用 TTL 快照当"现在还可用"；保底层也用真实请求结果分类 + 真实小请求探测 + key/账号级休息；
   - 租约/占用只表达"这次调用正在飞"，不表达"这个模型归我"；亲和是偏好不是锁；
   - 进程/会话存活用"被证明的退出"（wait/pidfd 或 Orca 的 proven-exit），不是 `kill(pid,0)` 猜。
7. **无响应的补丁只能两选一**：配置 Magpie 的 `FirstToken` + `Patience`（首选）；同时在适配层留一个外层的 `deadline_ms` 看门狗（只中断我方等待并标记 `unverified`，不冒充 Magpie 的健康结论），专门兜它探不到的模型级挂死。

## 7. 源码索引

| 主题 | 位置 |
|---|---|
| Rest 结构与全部原因 | `internal/gateway/routing.go:1531`、约 665 行常量、`routing.go::restSlow` |
| 失败分类（按响应体） | `internal/gateway/routing.go:960` `failure/failureWords`；`fallback.go::passing/busy` |
| 首字节前才 fallback、key/账号候选 | `internal/gateway/fallback.go` 文件头 3–13 行 |
| 同候选重试、`Retry-After` | `fallback.go::passing`；`longestPause=8s`、`rateRetries=3`、`lastRetries=2` |
| 忙碌等待/重规划 | `internal/gateway/patience.go`（24–37、42–48、195）；`provider/group.go:149-155` |
| 慢首 token 判定与休息 | `gateway.go:5979-6073, 7084-7090`；`routing.go::restSlow`（`slowRests=2`, `slowForget=30m`） |
| 后台探针 | `internal/gateway/rest_probe.go`（steps、`probeable`、`keepProbingRests`） |
| 真实小请求测试 | `internal/provider/test.go`（`Test`、`Result`） |
| 会话亲和 | `internal/gateway/affinity.go`（常量 45–104、`historyID`、`stickKey`）；`fallback.go:364-404`（`who/vendor`） |
| 会话 ID | `gateway.go::affinityID`（约 15417）、`SessionHeader = X-Magpie-Session`、`sessionHeaders` |
| 实时路由查询 | `internal/gateway/session_route.go`（`GET /v1/magpie/route`） |
| 状态查询 | `internal/gui/providers.go:2718`（`/api/providers`）、2380–2393（`KeyRest`） |
| 持久化 | `rest_store.go`（rests）、`affinity.go::sticksPath`（`affinity.json`） |
| 超时 | `internal/gateway/upstream_transport.go::upstreamHeaderWait`（10 分钟）；`fallback.go::groupBudget`（540 秒） |

## 8. 未验证

- 没有真机运行 Magpie；全部来自静态读码。默认值可能随版本变化（commit 24418192 的记录）。
- 未实测在 Hermes/Claude Code 等 CLI 中能否注入 `X-Magpie-Session`（取决于壳能否加请求头；Magpie 另有自动识别与首条消息哈希兜底）。
- 未实测免费供应商的 TTFT 分布，因此 `FirstToken` 具体秒数需实测后定。
- 未验证 Magpie 的 `/v1/magpie/route` 与 `/api/providers` 在我方鉴权方式下如何访问（本地网关是否免鉴权/需 key）。
