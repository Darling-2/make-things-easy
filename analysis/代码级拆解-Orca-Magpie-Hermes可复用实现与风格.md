# 代码级拆解：Orca / Magpie / Hermes 真实源码 vs agent-stack v6.85.0

> 调研方式：`git clone --depth 1` 三个仓库到 `/tmp/oss-review/`（未改动任何外部仓库代码），按子系统读真实实现、常量、错误分支与测试，不引用 README 宣传语作结论。
> 快照：Hermes `44c85859`（2026-12-26）· Magpie `24418192`（2026-12-26）· Orca `61a76776`（2026-12-26）· 本项目 `539e5e3`（v6.85.0）。
> 许可：三者均为 MIT，设计与短引用可复用（保留署名）；本项目仍守"设计移植 / 可选外部进程，不进运行期依赖"。
> 本文只做拆解与建议，未改任何源码与闸门。

---

## 0. 先给结论

1. **它们的价值不在"功能多"，在几套被大量真实故障打磨出的"决策表 + 不变量"**：Hermes 的 API 错误分类→恢复动作、凭证池冷却分类与租约四动词、压缩失败冷却阶梯与"失败不丢消息"、记忆写入"钉住被审条目"；Magpie 的"首字节前才可切上游"、同值同占位符脱敏、按状态码定冷却；Orca 的"退出必须有证明，否则不释放"与"永不 broad close"。
2. **最值钱的是语义细节，不是代码量**。Hermes `agent/` 632 个 py、20.6 万行；Magpie `internal/` 1.13 万个 Go 文件；Orca 编排目录 20 万行 TS——**照搬结构会死**，照搬它们用注释写下来的"为什么"和几张常量表却能直接补我方 P0 缺口。
3. **我方在"确定性交付"上仍是最强的一档**；差距集中在四个已确认的真实代码缺口：① 模型错误只有 `over_quota`/冷却，没有分类→恢复动作；② 没有同 provider 多凭证池与 `choose/commit/reclaim` 语义；③ 出站请求无脱敏；④ outbox 缺"发送中"状态，崩溃中点可能被当成未发送重投。四者都有现成设计可抄语义。
4. **写法上最该学三件事**：把不变量与失败语义写进模块 docstring（我方已强，但可再学 Hermes 把 message-flow invariant 单列成节）；把"纯决策函数"和"IO/落账"拆开（`decideWorkerTerminalRelease` / `_exhausted_ttl` / `classify_api_error`）；测试以"保证"命名并先证明红（Orca/Magpie 的明规矩）。
5. **反例也要看清**：Hermes 的 200+ 兄弟文件、17k 行的 `gateway.go`、Orca 20 万行编排都是"大项目税"，不是审美目标；我方 `docs/ARCHITECTURE-MAP.md` 的分层与 `AGENTS.md` 的取舍已经更克制，不要反向加复杂度。

---

## 1. 三个仓库的代码地形（实测）

| 项 | Hermes Agent | Magpie | Orca | 本项目 agent-stack |
|---|---|---|---|---|
| 主语言 | Python | Go | TypeScript/Electron | Python |
| 总文件 | 14,778 py | `internal/` 11,305 go（其中 8,008 `_test.go`） | 36,165 ts（其中 3,631 `.test.ts`） | 233 py（src）+ 110 py（scripts） |
| 核心规模 | `agent/` 632 py / **206,733 行** | `internal/gateway/` **741,870 行**（含测试，`gateway.go` 单文件 16,698 行） | `src/`；仅 orchestration 约 **202,697 行** | `src/` ≈11.5 万行 |
| 测试体量 | `tests/` 115 MB vs `agent/` 12 MB | 71% 文件是测试；`testenv` 强制离线/沙箱 HOME | 每个行为一个 `.test.ts`，与源文件同目录 | 344 个测试文件 |
| 文档即规矩 | 根 `AGENTS.md`（171 行）+ 每子目录 `AGENTS.md`（`agent/AGENTS.md` 151 行高密度不变量） | `AGENTS.md`（145 行）+ `LESSONS.md`（2,496 行，从夜间 agent review 沉淀）+ `docs/code-standards.md`（333 行） | 根 `AGENTS.md`（69 行硬规矩："不要默认加测试"等） | `AGENTS.md` + `docs/*`（33 篇） |
| 组织方式 | facade（`run_agent.py`）+ 阶段兄弟文件（`turn_*.py`，每阶段 1 文件） | 单职能 `xxx.go` + 同名 `xxx_test.go` 成对 | 按概念分目录（mailbox / workers / turn-stops / release / gates / federation），单文件多为 150–350 行 | 按层分目录（flow/agents/gateways/store…），单文件多为 100–600 行 |
| 释放节奏 | 高频，大量版本兼容垫片 | 日均上百 commits，nightly review 回写 LESSONS | 日更多版本，每周多次 | v6.85.0，10 天演化 |

### 1.1 代码风格的第一手观察

- **Hermes：用文件系统表达"阶段"。** `agent/AGENTS.md` 明确：一次迭代拆成 `turn_preflight` / `turn_iteration_prep` / `turn_api_call` / `turn_tool_round` / `turn_overflow` / `turn_finalizer` 等兄弟文件；工具执行用 `INLINE_TOOL_EXECUTORS` 表注册，禁止 `if name == ...` 链；扩张出来的主题变成 `<stem>/__init__.py` facade + 子模块；**文件不超过 2000 行、函数 CC≤20 / ≤300 行、嵌套≤6**，并有脚本按单元棘轮。根 `AGENTS.md` 把"per-conversation prompt caching is sacred"写成立法级不变量。
- **Magpie：注释写"为什么 + 真实世界后果"。** 例：`internal/gateway/routing.go:1-12` 开头就说清"一个 key 失败后要休息多久：没信用 30 分钟、没配额到它说重置、订阅到填满的窗口、限流按它说的时间、否则 1 分钟且再次失败翻倍"；`internal/redact/redact.go:1-15` 开头讲清占位符为什么必须同值同号（保住供应商缓存命中与 thinking 签名）。`LESSONS.md` 每条原则后都跟 SHA 与事故，`docs/code-standards.md` 把"失败读=unknown、测试不碰网络、默认不覆盖用户设置、尺寸预算只能满足不能上调"写成评审否决项。
- **Orca：行为保证写进文件名。** `worker-release-exit-proof.test.ts`、`worker-release-unknown-recovery.ts`、`worker-turn-failure-settlement.test.ts`、`structured-mail-in-doubt-handover.test.ts`——看过文件名就知道保证什么。`AGENTS.md` 反而要求"不要默认写测试，能用运行证明就别写；写测试必须能说出它挡住的丢数据/安全洞/竞态/线上格式破坏"——这与 Magpie 的"每个 fix 必须有先红后绿的测试"是两种合理取舍：**Orca 偏产品验证，Magpie 偏协议/存储契约**。我方是控制面 + 存储契约，应偏 Magpie 一侧。

---

## 2. 十个值得抄的机制（代码级）

### 2.1 API 错误分类 → 恢复动作表（Hermes）

**代码事实**
- `agent/error_classifier.py`：枚举 `FailoverReason` 约 30 个值（`auth`/`auth_permanent`/`billing`/`rate_limit`/`upstream_rate_limit`/`upstream_blocked`/`region_blocked`/`overloaded`/`server_error`/`timeout`/`context_overflow`/`payload_too_large`/`model_not_found`/`model_entitlement`/`format_error`/`role_alternation`/`content_policy_blocked`/`guardrail_blocked`/`unknown`…）。
- 归并表：`TRANSIENT_REASONS = {timeout, overloaded, server_error}`、`POLICY_REFUSAL_REASONS = {data_policy_denied, content_policy_blocked, guardrail_blocked}`；结构化错误码表 `_BILLING_ERROR_CODES`（\"insufficient_quota\" / \"payment_required\" / \"terminal_quota_exhausted\"…）+ 子串表 `_BILLING_PATTERNS`/`_RATE_LIMIT_PATTERNS`/`_OVERLOADED_PATTERNS`，并注明哪些是"看起来 429 其实是上游过载、key 健康别轮换"。
- `ClassifiedError` 只带四个恢复提示：`retryable / should_compress / should_rotate_credential / should_fallback`（另有 `status_code/provider/model/error_context`）。重试循环**只读提示，不再二次匹配字符串**。
- 特例被显式建模：Anthropic 的 400 \"out of extra usage\" 也可能是内容过滤（`billing_unverified` → 短冷却而非一小时）；xAI 的 403 `spending-limit` 是计费不是鉴权（provider 限定，不外溢）。每个特例都有 `#issue` 注释。

**为什么好**：把"错误→动作"集中成一张可测试的表。改一个供应商的特殊响应只动一个文件，不用在七个调用点加 `if \"429\" in msg`。

**我方现状**：`gateways/model/policy.py` 有冷却阶梯（45/120/240/420s）与 `over_quota`/`free_only`/`paid_allow`，`supply.py` 学 429 前的 spacing；但没有统一枚举与"恢复动作"结构，判断仍分散在函数里。

**可借**：在 `gateways/model/errors.py` 落一张精简表（不必 30 类，先覆盖我方真实会遇到的 8–10 类：`auth`/`auth_permanent`/`billing`/`billing_unverified`/`rate_limit`/`upstream_overload`/`timeout`/`context_overflow`/`model_entitlement`/`unknown`），输出 `Recovery(reason, retryable, rotate_credential, fallback, cooldown_kind, cooldown_s)`。`policy.py`/`supply.py` 只消费结论。补测试用"状态码 × 正文 × provider"三列表驱动。

### 2.2 凭证池：四个动词与冷却分类（Hermes）

**代码事实**（`agent/credential_pool/pool.py:339`、`credential_pool_selection.py`、`entries.py`、`credential_pool_errors.py`）
- 策略：`fill_first / round_robin / least_used / random`（`entries.py:56-64`）；`least_used` 计数持久化。
- **租约化 API**：`choose()`（只选不计数，先看能否用）→ `commit(id)`（真用上了才计请求数和轮转顺序）→ `select()`（一步到位）→ `reclaim(id)`（冷却到期后"我能不能回去用它"，不计请求数）；`acquire_lease/release_lease` 限制每个凭证最大并发（默认 1）。
- 冷却按"谁导致"分类（`credential_pool_errors.py:24-31`、`entries.py:313`）：
  - `401` → 5 分钟（瞬态 401 给单 key 用户恢复机会），401 先刷新 token；
  - `429` / 默认 → 1 小时；但 `402` 或分类为 `billing` → 满 1 小时，不缩；
  - `transient`（没给 reset 的限流）→ `(30s, 120s, 300s)` 按连续次数递增，静默 15 分钟重置序列；
  - **只有一条非 DEAD 凭证时**（没别的可轮），非计费类冷却截到 60s——否则单 key 用户被锁死一小时；
  - 供应商给了 `reset_at` / `Retry-After` 就用绝对时间，压倒默认表。
- 未知身份（`_rotate_unmatched`）：401 回显的身份认不出任何 row 时，不误杀健康 key；但最多空转"可用凭证数"次，之后把错误抛出，防死循环。

**为什么好**：冷却不是"失败就罚一小时"，而是按错误性质、池大小、有没有 reset 时间三个输入算；选择/提交分离让"选了但请求没发出去"不会污染计数；租约让并发不超用同一个 key。

**我方现状**：`policy.py` 用模型名下的 `acquire(agent)` 占位（pid 存活回收）、`_sibling_keys` 合并同模型多标签冷却、`_order` 压位不剔除；没有多凭证池、没有 `choose/commit`，也没有"单凭证时缩短冷却"（单 key 被 401/429 后会被自己锁住）。

**可借**：新增 `gateways/model/pool.py` + `errors.py`；先实现 4 个动词与 TTL 表；数据放 `config/private/credentials.json` 元数据（id/label/priority/state/cooldown_until/counters），密钥仍只读 env；默认关，单凭证时走现有路径但**补上"单凭证短冷却"**（这是现在就能做的低风险修复）。

### 2.3 上下文压缩：先免费剪枝，再付费摘要，失败不丢消息（Hermes）

**代码事实**
- `agent/context_compressor.py:1-3`：廉价辅助模型总结中间轮次，保护头（系统提示）与尾（按 token 预算），**先剪旧工具结果再摘要**。
- 预算常量：`_MIN_SUMMARY_TOKENS = 2000`、`_SUMMARY_RATIO = 0.20`、`_SUMMARY_TOKENS_CEILING = 10_000`（摘要预算 = clamp(窗口×5%, 下限, 上限)），尾预算 `TAIL_MAX_CONTEXT_FRACTION = 0.20`。
- 触发：`should_compress()`（50% 阈值，可按模型覆盖；cooldown 期间不压）；网关另有 85% 安全网（两层）。
- 失败处理（`agent/compaction/context_compressor_summary_errors.py:94` 与 `_TERMINAL_SUMMARY_FAILURES`）：
  - 摘要超时阶梯 `(60, 300, 900)`；`_SUMMARY_FAILURE_COOLDOWN_SECONDS = 600`；
  - 终态失败（鉴权/配额、网络、输出被 `finish_reason=length` 截断、空内容、上游过载、5xx）→ **中止压缩并保留全部消息**，只给用户明确告警与下一步（`/compress` 或 `/new`），**绝不提交半截摘要**；
  - `compression_facade.py` 的 docstring 写清"fence 是栈不是 save/restore 单元；超时不得把 prune 提交到 fence 外"。
- 摘要提示有锚点与"Before Summary"规则：旧文本引用加标签、未验证假设单列、`TYPED_TURNS_POINTER`，防止摘要把推测写成事实。

**为什么好**：把"压缩"当一次有事务边界（fence/租约）的提交；任何失败就回到压缩前状态并降级，这是"失败不是成功"的极致体现。成本上先做 O(n) 的字符串剪枝再说模型摘要。

**我方现状**：`agents/context.py` 的 `ContextTracker` 只读外部 Hermes 库、算占用、`should_handoff()`、统计压缩次数；`flow/context_budget.py` 是**跨 Unit** 的三层摄入。没有自有的会话内压缩器。

**可借**：只在 `api` 壳（自有消息循环）实现；纯函数 `plan_compaction(messages, budget) -> CompactionPlan`（剪枝区/摘要区/保留头尾）+ 有界摘要调用 + 失败冷却；提交前快照，失败回滚；`unknown` 占比不决策（占不到 50% 就不压）。**不要**第一个版本就抄 3,577 行的 `conversation_compression.py`，先 150–250 行的核心即可。

### 2.4 技能生命周期：Curator 硬规则 + provenance + linter（Hermes）

**代码事实**
- `agent/curator.py:1-9` 开头四条不变量：**只动 curator 管理的技能**；**只归档不删除**（`skills/.archive/` 可恢复）；**pinned 跳过一切自动流转**；**后台 fork 用辅助客户端，不碰主会话 prompt cache**。
- 默认参数：`interval_hours=168`、`min_idle_hours=2`、`stale_after_days=14`、`archive_after_days=30`；确定性 inactivity 流转始终跑，LLM 合并 `consolidate` 默认关（opt-in）。
- 提示词（`:293-370`）把"什么是失败"写清楚：一堆一事一议的窄技能是库的失败；目标是"类级技能（umbrella）+ 少量 references/templates/scripts"；吸收 = 提炼成规则，禁止把整文件换目录当合并；`SKILL.md` >24k 字符本身是合并目标；**use=0 既不是保留理由也不是删除理由**，`cron` 引用的技能不得剪掉（合并后要改写 cron 引用）。
- `tools/skill_provenance.py`：用 `ContextVar` 区分"前台用户要求写的技能"与"后台 review 写的技能"，只有后者归 curator 管。`tools/skill_linter.py`：frontmatter/描述预算/营销词/平台声明等 advisory 行；配套还有 `skill_lock.py`、`skill_revocation.py`、`skills_guard.py`（安全扫描）。
- Orca 的 `src/cli/skills/stubs/*.md`：存根只写"什么时候用 + `ORCA skills get <name>` 取当前版本"，完整指南在 `src/cli/skills/guides/*.md`；`skill-guide-get.ts` 支持 `--full/--reference/--references` 且参数互斥显式报 `invalid_argument`——**文档不随版本腐烂**。

**可借**：
- 我方 `skills/` 改成"存根 + `bin/agent-stack skills get` 取权威正文"（R7），并把 `docscheck` 加一条"每个存根有可执行入口"；
- 技能维护只做**人工批准 + 归档可恢复 + pinned + 保留清单**，LLM 策展后置；
- 写入加 `origin`（`foreground` / `evolution`），供检查者区分"谁要求写的"。我方的 `flow/evolution.py` 已有账本，缺的正是 origin 与归档目录。

### 2.5 记忆写入：先审批，且"钉住被审的那一条"（Hermes）

**代码事实**（`tools/memory_tool.py:64-110`、`tools/memory_tool_store.py:305`）
- 上限 `memory_char_limit=2200` / `user_char_limit=1375`（可配），超限返回错误让模型自己合并，不静默淘汰。
- 写操作过 `approval.write_approval.evaluate_gate`：allow / blocked / staged；staged 时记录 `pending_id`，批准后重放。
- 关键细节 `_pin_matched_entries`：staged 的 `old_text` 匹配在**提交时**就解析成整条 `matched_entry` 存进 payload；批准时按这条比对，变了就拒绝——避免"审的时候是 A，批准时 `old_text` 匹配到已被改过的 B"。批量操作整体作为一个单元审。
- `agent/memory_context.py`：召回记忆用 fence 包裹注入，输出时用流式 scrubber 把 fence 去掉，保证不把上下文围栏泄漏给用户；`provider_visible_messages` 去掉仅展示用字段。

**可借**：我方的 decision gate / 工具审批已经是"人工裁决"模型，但批准对象是**id/文本**；把"批准绑定到当时解析出的完整内容指纹"加上，能消灭 TOCTOU（审 A 批 B）。这对 `flow/decision_gate.py`、`agents/tool_approval.py` 都是小改动、强语义。记忆上限与 fence 可等做 R5 时再借。

### 2.6 投递账本：`attempting` 态与"模糊发送不静默重发"（Hermes）

**代码事实**（`gateway/delivery_ledger.py:1-14`）
- 状态：`pending`（没开始）→ `attempting`（在 await 发送，**发前立刻写**）→ `delivered`（仅 `SendResult.success`）/ `failed`（明确拒绝）。崩溃语义写明：
  - `pending` 崩溃 = 没发过 → 直接重投；
  - `attempting` 崩溃 = **平台可能已经收到** → 重投时带可见标记（`♻️ Recovered reply — the gateway restarted during delivery, so this may be a duplicate:`）；断连重投有 `RECONNECTED_MARKER`，限流重投有 `FLOOD_MARKER`（因为适配器可能已发出前几段）；
  - 重试有上限、过期行进 `abandoned`，全部保留"尽力而为"：账本失败不得阻断发送。
- 对比我方 `store/delivery_outbox.py`：状态只有 `queued/delivered/acked/dead`；`claim` 即计一次 attempt，崩溃后重投会消耗配额但**正文没有 `sending` 状态**，无法区分"崩溃在发送前"与"崩溃在发送中"，因此要么静默重发（可能重复），要么不重发（可能丢失），二选一。文档说"崩溃重投也消耗配额，毒行终会 dead"——语义上是诚实的 at-least-once，但缺了 Hermes 那个**可见的重复标记**。

**建议（很小、很值）**：outbox 加 `sending` 过渡态（claim 时写 `sending`+`claimed_ts`，ack 时写 `delivered/acked`）；崩溃回收时若见 `sending`，重投文案带 `[recovered; may be duplicate]` 标记并记事件；`attempts` 计数规则不变。这就是把"可以重复"变成"重复时用户看得见"。

### 2.7 路由/降级：切上游的截止点与预算（Magpie）

**代码事实**
- `internal/gateway/fallback.go:1-12`：**只有在一个字节都还没发给客户端前才允许换上游**（避免用户看到"半个 A + 半个 B"）；刚失败的 provider 排到队尾冷却 `fallbackCooldown = time.Minute`；同 provider 的多个账号是多个候选，**用完先轮同 provider 的下一个账号，再轮到别的模型**。
- `fallback.go:53`：`groupBudget = 540 * time.Second`（小于客户端 600s 超时），保证错误来自 magpie 并报出预算，而不是被客户端先断开、让成员背锅。
- `routing.go:46`：`usageHalfLife = time.Hour`，`tokenUse.now()` 用 `n * 2^(-Δt/halfLife)` 衰减——`least_used`/排序不是终身计数，是"最近一小时等效用量"；`slowRun` 记录连续慢启动/过载，连续多次才惩罚。
- 休息时长按原因：没信用 30 分钟 / 没配额到 reset / 订阅到窗口结束 / 限流按 `Retry-After` / 否则 1 分钟且每次再失败翻倍；trace 里原样记录"多久+为什么"，页面显示真实恢复时间。

**可借**：我方 `policy.py` 已有冷却阶梯与占位租约，可直接补两点：① 决策点前置于"首个字节"（若走流式，一旦开始输出不再换路）；② `least_used`/排序用量改**半衰期计数**而不是累计或固定窗口；③ 给"组级等待"设小于调用方超时的预算（我方跑任务常带 timeout，别让候选轮流等到外层超时）。这三条都不引入依赖，纯算术。

### 2.8 出站脱敏：同值同占位符 + 可还原 + 流式（Magpie）

**代码事实**（`internal/redact/redact.go:1-15`、`:1032` `placeholder()`、`:1417` `Mask`、`:2600` `Restore`）
- 占位符形如 `{{API_KEY_k3v9x2mq}}`（`Kind` + `_` + 8 位 base32）；**由值做带密钥哈希生成**，所以同一值每次同一占位符、一个占位符永不映射两个值——这是为了"对话历史逐轮读起来一致，供应商缓存命中不被打碎、thinking 块签名还对得上"。
- 映射表只在内存（placeholder→value），重启丢失没关系（下次请求会再带进来）。回包/流式里占位符替换回原值；`known.go` 处理"值一旦被脱敏过，之后出现在任何上下文/任何周围词里都继续脱敏"——防止模型把占位符复述出来导致下次没认出来。
- `Warn` 动作：某类（如 EMAIL）设为"只提醒不改写"时，原值照发，但仍生成并记录占位符（页面定位用），且该占位符**不会**在回包里被还原、不会被记住为已知值（测试 `TestWarnedValueToldToThePageAlone`）。
- `internal/pii` 另做可选本地小模型（默认不装，按 sha256 校验下载，独立 `pf-serve` 进程，GPU 连续失败两次自动退回 CPU）——**重型能力外置进程、可降级、默认关**，这个架构决策本身值得学。

**我方现状**：`ports/obslog.redact` 与 `store/transcripts.redact` 有落盘脱敏（且 `guardrails.py` 复用其"脱敏后是否变化"做密钥形状检测）；发往模型的 prompt 没有占位符化。

**可借（落地建议）**：`agents/redaction.py`（纯函数，stdlib）：`placeholder_for(value, key) = \"{{%s_%s}}\" % (kind, base32(hmac_sha256(key, value))[:8].lower())`；`Mask(text) -> (masked, hits)`，`Restore(text) -> text`；映射表仅进程内（per-topic context 更安全），**不写转录、不进日志**；若做流式，维护尾部 32 字符缓冲检测跨 chunk 占位符；失败默认 fail-closed 由开关控制。语料测试必含：同值同号、异值不同号、warn 不还原、占位符不进入 `obslog`/transcripts。

### 2.9 格式保持的配置编辑 + 读取代际（Magpie `internal/edit`）与我方是否真需要

**代码事实**（`internal/edit/file.go:1-27` + `json.go/jsonc_valid.go/toml*.go/yaml*.go/env.go`）
- 只改被点名的键：注释、顺序、缩进不动；处理 BOM/CRLF/JSONC 尾逗号/重复键；原子写；`filememo.Hold` 保证"写用的是读时的字节"，期间别的程序改过就重读，避免 stale write 覆盖别人的改动；被替换的旧值入 stash 可回滚；还有 drift 记录（详见 `internal/agent` / `stash` 相关文件，代码里处处可见 `stash`、`drift` 语义注释）。
- 这解决的是"写别的 App 的配置文件不能弄坏它"的问题——是 **Magpie 的职责**，不是所有项目的必需。

**我方结论**：我方目前不改外部 Agent 配置（`config/` 是自己读的），**不需要**这套格式保持编辑器。可借的只有两条原则：① 任何对共享文件的写都要"读—校验—原子写"且发现外部变更时显式告警（`config validate` / `Drift` 思路）；② 若未来做 `upgrade`/自动注入 MCP 配置，直接把这活交回给 Magpie/用户，不自研 5 种格式编辑器。

### 2.10 退出证明与 Decision Gate（Orca）

**代码事实**
- `src/main/runtime/rpc/methods/orchestration/worker/release/worker-release-proven-exit.ts`：`settleProvenExitedWorkerTerminal()` 先查 `resource.owner_dispatch_id === dispatchId`（前任 owner 的查询只能看，不能释放现任）；再查进程 incarnation 存活性；**只有 `'exited'` 才结算**；如果 chat 已被 store 遗忘，则"不存在"本身就是退出证明。否则返回 `null`，不释放。
- `worker-release-unknown-recovery.ts` 的恢复文案直接写死："用 `worker-show --dispatch ...` 查看，再带新 request id 重试 worker-release；重放旧 id 只会回放这个 `release_unknown` 回执。**Never substitute a broad terminal close.**"
- `coordinator/decision-gates/coordinator-decision-gates.ts`：从 worker 消息开 gate 时校验 `taskId/dispatchId/question` 非空；选项**仅作展示标签**，非字符串合法值转成文本而非丢弃；若 gate 已被关闭/任务不可启动，记 warn 并拒绝，不重开；`reblockTasksWithPendingGates()` 恢复时只把 `pending/ready` 的 task 重新阻塞（`completed/failed` 是终态）。
- 对应的测试文件名就是保证：`worker-release-exit-proof.test.ts`、`worker-release-custody.test.ts`、`structured-mail-in-doubt-handover.test.ts` 等，共 101 个编排测试文件。

**可借**：我方 `flow/attempt_ledger.py` 的 fence/lease 与 `flow/quad_schedule.py` 的等待图已有更强结构，但**存活谓词不唯一**。建议新增纯函数 `liveness_verdict(unit_id, attempt_id, now) -> alive | exited | unknown`：读租约心跳、pid、进程身份、事件；`unknown` 不释放槽位、不推进依赖，只在策略允许时走"放弃并重派"并写事件。再给诊断页把 `unknown` 单独列出（我方已有"unknown 不写 0"的传统，直接接上）。

---

## 3. 写法与工程风格：能落到我方代码的 12 条

> 每条给：外部证据 → 我方现状 → 具体改法（不是泛泛而谈）。

| # | 规矩 | 外部证据 | 我方现状 | 具体改法 |
|---|---|---|---|---|
| 1 | **模块 docstring 先写不变量与失败语义** | `gateway/delivery_ledger.py` 开头 14 行把每个崩溃态的语义写死；`agent/AGENTS.md` "Message-flow invariants" | 我方 docstring 已很强（如 `attempt_ledger.py` 把头号机制、fence、旧行兼容写全） | 以后新文件第一段固定三行：**保证什么 / 不保证什么 / 坏了怎么办**；重大不变量汇总到 `docs/ARCHITECTURE-MAP.md` 的"必须保持"节 |
| 2 | **纯决策函数 + 薄 IO/落账** | Orca `decideWorkerTerminalRelease`（纯判定）与 `settleProvenExitedWorkerTerminal`（IO）分开；Hermes `_exhausted_ttl`（纯算术）与 `mark_exhausted_and_rotate`（锁/持久化）分开 | `policy.py` 很多函数既读全局状态又做判断，测试依赖临时状态文件 | 新代码一律"`decide_*` 纯函数 + `apply_*` 落账"；旧代码动到哪个函数就顺手拆哪个 |
| 3 | **常量带单位、带来源** | `EXHAUSTED_TTL_401_SECONDS = 5 * 60`、`TRANSIENT_BACKOFF_SECONDS = (30, 2 * 60, 5 * 60)`、`usageHalfLife = time.Hour`、`groupBudget = 540 * time.Second`（注释说明 < 客户端 600s） | 我方多用 `45 * 60` 风格，但有些阈值散在函数体 | 冷却/预算/超时全提到模块顶部，名字带单位，旁边一行写"为什么是这个数" |
| 4 | **读失败 = unknown，绝不当 0/空** | Magpie `docs/code-standards.md` 专条（3 个真实事故：读不出配置当空列表放行 IP、读不出额度当 0）；Hermes 多处 `unknown` 三态 | 我方 `docs/STATUS` 与诊断页已按四态做（ok/warn/error/unknown），是全仓纪律 | 保持；新加凭证池/脱敏/压缩同样：读不出状态 → `unknown`，不参与"可发/不可发"的乐观分支 |
| 5 | **错误到动作一张表，不做字符串二次匹配** | Hermes `error_classifier` → `ClassifiedError` 四个提示位 | 无统一分类 | 2.1 的 `errors.py`；所有 `except` 后只读 `Recovery` |
| 6 | **默认永不覆盖用户显式设置** | Magpie `code-standards.md` 专条（`CLAUDE_CODE_AUTO_COMPACT_WINDOW` 覆盖用户 `autoCompactWindow` 150 个版本） | 我方 `limits.py` 合法域 + `config/private` 已有"缺文件用出厂"约定 | 新开关语义固定为：`未设置`→默认；`显式设了`→即使等于默认也视为用户选择，不因升级迁移改写 |
| 7 | **尺寸预算只能满足，不能上调；按单元棘轮** | Hermes：函数 CC≤20/≤300 行、文件≤2000 行，超出只能拆；Magpie：`app.js` 预算上调必须写明搬了什么 | 我方 `plan_check` 有字段长度上限，但没有函数/文件复杂度的棘轮 | 在 `scripts/hygiene.py` 或 `ops/` 加只读统计（文件行数、函数 CC、单函数行数）+ 现有超标基线；**先只报告不拦截**，稳定后再作为 `arch-map --check` 的告警项 |
| 8 | **表派发，不写 `if name ==` 链** | Hermes `INLINE_TOOL_EXECUTORS`、`_command_handler_table`、`_STORE_ACTIONS` | 我方 `AGENTS.md` 已规定"谁来做是数据字段"，`flow/roles.py::_RUNNABLE` 就是表 | 复核我方的 `if role ==` / `if kind ==` 残余；新分支加表项 |
| 9 | **测试：以"保证"命名；fix 先证明红** | Orca 文件名即保证；Magpie 验收第 1 条"把旧代码放回去，新测试必须真 FAIL"；Hermes "1–2 invariant tests per fix，在基线上先证明红" | 我方测试 `test_*.py` 按模块命名（`test_delivery_outbox.py` 等），部分用中文"钉住"表述在 docstring；无"先红后绿"记录要求 | 新测试 docstring 第一行写"若无此修复，哪个断言会红"；CI/PR 模板加一格"红灯证据"；不要造只读源码的 change-detector 测试（三方都反对） |
| 10 | **测试用真实输入且离线** | Magpie `testenv` 强制临时 HOME、禁网；Hermes `HERMES_HOME` 隔离 + 禁止写真实 `~/.hermes`（pytest 守卫直接拦）；Orca 默认不写测试但 UI 必须 CDP 截图验证 | 我方 `_home_ctx`/隔离根已做；部分测试在 macOS 因缺 `ps`/bwrap 跳过 | 新模块测试一律临时 `AGENT_STACK_HOME` + 禁网（假服务器）；建一个守卫测试检查测试进程不得触碰真实 `~/life`、`~/topics`、`~/.hermes`（如已有则强化） |
| 11 | **CLI 错误是契约：稳定 code + 下一步** | Orca `cli-exit-code.ts`：`plugin_invalid=2`、`approval_required=3`、`approval_stale=3`，其余 1；`cli-error.ts` 每条错误带 `nextSteps`；`--json` 保留原始 code | 我方 `bin/agent-stack` 1991 行 bash；脚本错误多为退出 1 + 文本 | 先定义错误信封 `{ok:false,error:{code,message,next_steps[]}}` 与 3 个专属退出码（参数错=2、需人工=3、能力不可用=4）；`--json` 一律同构 |
| 12 | **来源/出处可审计** | Hermes `skill_provenance.py`（foreground vs background_review）；Magpie 注释必带 issue/commit；Orca 答复带 invoke 命令上下文 | 我方模块 docstring 普遍写"来源与定位"（如 `guardrails.py` 引 OpenAI Agents SDK 形状来源） | 扩到数据层：影响行为的新提案/技能/阈值记录 `origin`（human/autonomy/evolution）与 `source`，诊断页可查"这条规则谁写的" |

**反面清单（别学）**
- 不要学 Hermes 的**文件爆炸**：`agent/` 下 600+ 个 py，连 3 行常量都单独成文件；这是为并行团队降低合并冲突的代价，不是可读性收益。我方 100–600 行/文件 + 清晰 docstring 已经合适。
- 不要学 Magpie 的 `gateway.go` 16,698 行单文件；它是历史与性能优化产物（`fastjson`、`lazyre` 等），不是组织范式。
- 不要学 Orca 的"每行为一个 test.ts + 同步维护 202k 行编排"——那需要全职团队与庞大 CI；我方 344 个测试应继续按"风险 × 保证"来加，不按"行为数"堆。

---

## 4. 我方代码对照：已做到的 vs 真差距

| 能力 | 我方对应文件 | 状态 | 差距（具体） |
|---|---|---|---|
| 模块不变量文档 | `src/agent_stack/flow/attempt_ledger.py`、`gateways/model/policy.py`、`agents/session.py` | ✅ 很强 | 无；继续保持 |
| 架构依赖锁 | `scripts/arch-map.py`、`tests/test-architecture.py`（40 项） | ✅ | 可加"新模块 docstring 必须有保证/失败节"的文档检查（advisory） |
| 投递幂等/退避 | `store/delivery_outbox.py`（queued/delivered/acked/dead，租约令牌、指纹证据） | ✅ 结构完整 | **缺 `sending` 中间态与可见重复标记**；崩溃在发送中对端可能重复而无法诚实标注 |
| 人工裁决 | `flow/decision_gate.py`、`agents/tool_approval.py` | ✅ 默认 hold/超时永不自动放行 | 批准未绑定"当时解析出的完整对象指纹"（Hermes `_pin_matched_entries` 可补 TOCTOU） |
| 生产/判断分离与盲审 | `flow/review_loop.py`、`flow/checker_panel.py` | ✅ 强于三方 | 无 |
| 模型配额/冷却 | `gateways/model/policy.py`（阶梯 45→420s、租约占位、`_sibling_keys`）、`rateplan.py`、`supply.py` | 🟡 有能力 | 无错误分类枚举；无多凭证池；**单凭证被 429 会自锁满冷却**；无 `choose/commit/reclaim` |
| 出站脱敏 | `ports/obslog.redact`、`store/transcripts.redact`（仅落盘） | 🟡 落盘有 | 发上游 prompt 无占位符化；`guardrails` 复用 redact 做检测但不改请求体 |
| 会话内上下文压缩 | `agents/context.py`（只读外部库算占用 + `should_handoff`） | ❌ 无自有 | 无剪枝/摘要/冷却阶梯；`api` 壳长会话会一直涨到上限 |
| 跨 Topic 检索 / 用户长期记忆 | 无（仅 Topic 级 FTS5） | ❌ | 见上一份报告 R5 |
| 技能生命周期 | `skills/` 静态 7 个；`skill-capture` 提示词；`flow/evolution.py` 账本 | 🟡 提案有、技能无 | 无存根/版本/归档/pinned/lint/origin |
| 存活判定 | `flow/attempt_ledger.py` fence、`flow/quad_schedule.py`、`ports/event` | 🟡 分散 | 无统一 `alive/exited/unknown` 谓词；`unknown` 在调度侧如何处置未见单点定义 |
| CLI 契约 | `bin/agent-stack`、`scripts/*.py` | 🟡 | 错误码/JSON 信封不统一；部分动作只在控制台/HTTP |
| 格式保持配置编辑 | 不需要 | — | 不要把 Magpie 的 5 种格式编辑器搬进来 |

---

## 5. 落地建议（按"改动小 × 语义收益大"排）

### P0（每个 1–3 天，纯 stdlib）
1. **`gateways/model/errors.py` + 单凭证短冷却**：先写纯函数表（输入 status/body/provider → `Recovery`），测试用表驱动；然后 `policy.py` 在"池里可用只有 1 条"时把非 billing 冷却截到 60s（`EXHAUSTED_TTL_SOLE_CREDENTIAL_SECONDS=60` 的语义）。这不依赖凭证池，立刻堵住单 key 自锁。
2. **outbox `sending` 态 + 重复标记**：`claim()` 落 `sending`；重投发现残留 `sending` 时摘要前加 `[recovered; may be duplicate]` 并写事件，attempt 计数规则不变；`delivery_outbox` 现有测试不动，新增 3 条崩溃点测试（claim 后 / 生成回调前 / ack 前）。
3. **决策审批绑定内容指纹**：`flow/decision_gate.resolve()` 与 `agents/tool_approval` 记录"解析后完整对象的 sha256/规范化 JSON"，批准时若对象变了拒绝并要求重审。`_pin_matched_entries` 的等价物，约 30 行。

### P1（每项约 3–6 天）
4. **红蓝 `agents/redaction.py`**：`placeholder_for` 用 `hmac.new(key, value, sha256)` + base32 前 8 位；`Mask/Restore`；只接 `agents/session.py` 的发请求与收响应两处（先非流式；流式加 32 字符尾缓冲）；默认关 `AGENT_STACK_EGRESS_MASK=off`；映射只活内存；测试覆盖"同值同号/异值异号/warn 不还原/不落转录"。
5. **`gateways/model/pool.py`**：数据结构（`PooledCredential` frozen dataclass：id/label/provider/priority/status/cooldown_until/failure_kind/request_count）；四动词 `choose/commit/reclaim/select` + `lease`；冷却表抄 2.2 的 5 行规则（401→300s；429→3600s；billing→3600s 不缩；transient→30/120/300；sole→60s；`reset_at/Retry-After` 绝对时间优先）。不接 `policy` 先自测，再用开关接 `supply`。
6. **`flow/liveness.py`**：`liveness_verdict()` 纯函数 + 调度器/诊断页消费；`unknown` 只记录不释放；Orca 的"never substitute a broad close"写进 docstring。

### P2（等 P0 验收后）
7. `agents/context_compressor.py`（先剪旧 tool 输出 → 尾预算 → 摘要；失败回滚 + `(60,300,900)` 冷却 + 保留全部消息）；
8. 技能存根 + `skills get` + `skills` 归档目录与 origin；`Curator` 逻辑只做"归档/合并建议 → 人工批准"；
9. CLI 错误信封 + 3 个专属退出码；把 `bin/agent-stack` 的 bash 分支逐个迁到 `scripts/` Python 子命令。

每项的统一验收（沿用你项目现有口径）：`lint` / `arch-map --check` / `docscheck` / `entrypoint-check` / `hygiene` / `privacy-scan` / `test-architecture` 全过；新测试在旧代码上至少一条断言真红；开关默认关时现有 292 个可运行测试结果不变；新账本/状态字段在诊断页有 `unknown` 三态口径。

---

## 6. 源码索引（供复核）

**Hermes**（`/tmp/oss-review/hermes`）
- `AGENTS.md`、`agent/AGENTS.md`（不变量、文件规模棘轮、表派发规则）
- `agent/error_classifier.py`（`FailoverReason`、`ClassifiedError`、`classify_api_error`）
- `agent/credential_pool/{pool,entries,selection,providers,seeding}.py`、`agent/credential_pool*.py`（`_exhausted_ttl`、`choose/commit/reclaim`、冷却分类）
- `agent/context_compressor.py`、`agent/compaction/*`（预算常量、`record_timeout_failure`、`(60,300,900)` 阶梯、`_TERMINAL_SUMMARY_FAILURES`、`compression_facade.py` fence 栈）
- `agent/curator.py`（默认参数、`CURATOR_REVIEW_PROMPT` 硬规则）、`tools/skill_linter.py`、`tools/skill_provenance.py`
- `tools/memory_tool.py`（`_pin_matched_entries`/`_gate_or_stage`）、`tools/memory_tool_store.py`（2200/1375）、`agent/memory_context.py`
- `gateway/delivery_ledger.py`（状态与三种 recovered marker）
- `agent/subagents/config.py`（`MAX_DEPTH=1`、并发 10、子代理自动拒绝审批）、`agent/iteration_budget.py`

**Magpie**（`/tmp/oss-review/magpie`）
- `internal/gateway/routing.go`（`usageHalfLife`、半衰期计数、`slowRun`）
- `internal/gateway/fallback.go`（首字节前才 fallback、`fallbackCooldown`、`groupBudget=540s`）
- `internal/redact/redact.go`（`placeholder`/`Mask`/`Restore`、同值同号）、`internal/pii/pii.go`（外置可选模型进程、sha256 钉版本、GPU 失败退 CPU）
- `internal/edit/file.go` 及 `json*.go/toml*.go/yaml*.go/env.go`（格式保持、BOM、held read）
- `docs/code-standards.md`、`LESSONS.md`

**Orca**（`/tmp/oss-review/orca`）
- `src/main/runtime/rpc/methods/orchestration/worker/release/worker-release-proven-exit.ts`、`worker-release-unknown-recovery.ts`、`worker-release-custody.test.ts`、`worker-release-exit-proof.test.ts`
- `src/main/runtime/orchestration/coordinator/decision-gates/coordinator-decision-gates.ts`
- `src/cli/skills/stubs/*.md`、`src/cli/skills/skill-guide-get.ts`、`src/cli/skills/bundled-skill-guide-table.ts`
- `src/cli/output/cli-exit-code.ts`、`src/cli/output/cli-error.ts`
- `AGENTS.md`

**复现**（不写入仓库）：
```bash
mkdir -p /tmp/oss-review && cd /tmp/oss-review
git clone --depth 1 https://github.com/NousResearch/hermes-agent.git hermes
git clone --depth 1 https://github.com/yetone/magpie.git magpie
git clone --depth 1 https://github.com/stablyai/orca.git orca
```

---

## 附录：置信度与边界

- 上述机制均以 2026-12-26 的 shallow clone 为准；这三个仓库日均大量提交，文件行号与常量值可能很快变化，引用时以文件路径与函数名为锚，不依赖行号。
- 未运行三个项目的测试，未做真机联调；结论来自读码与既有公开文档交叉核对。
- 复杂度的判断（"不要抄 17k 行 gateway.go"）带主观性，但基于可核对的事实：外层文件规模、单文件长度、行列内测试比例。
- 所有建议均为设计借鉴或纯标准库重写；未复制任何外部源码进入本仓库。
