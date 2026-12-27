# 多路并发稳定供应：设计与运维

> 范围：模型 / agent 供给层（`gateways/model`、`agents/supply_pool.py`、`agents/shell.py`、
> `agents/session.py`、`ports/liveness.py`、`ports/sse.py`、`ports/exec.py`、
> `runtime/capability_host.py`）。对应测试：`tests/unit/test_concurrent_supply.py`（116 项，2026-12-27 实测 `通过 116 / 失败 0`；以脚本末行输出为准）。
> 相关：`docs/ARCHITECTURE_ZH.md`「多路并发供应池」、`config/agents.example.json`。

## 1. 目标与结论

**目标**：尽可能同时有更多相对稳定的供应（本机 CLI agent、Magpie 代理、API 端点/模型）
共同承接任务；任何单路抖动（临时 429、忙、思考不出字、静默挂死、鉴权失效）都不应
放大成整轮失败，也不应把该路永久踢出——几秒后它要能自动回到轮转。

**一句话**：不是主备降级，而是**加权并发池 + 软惩罚 + 事件级判活 + 当轮改派 +
状态持久化**。

### 供应层次

| 层次 | 形态 | 谁负责供给 |
|---|---|---|
| ① CLI agent | 本机 agent 自带模型供给（Hermes / claude / codex / mcode / 发现的 CLI） | agent 自身；我方只调度与判活 |
| ② Magpie 代理 | `model.supply` 解析为 external，聚合多账号/多供应商 | Magpie：Rest、首字节前切换、亲和 |
| ③ API 直连 | `config/agents.json` 的 `type: api` 驱动（可带 `fallback_endpoints`） | 我方 `ConcurrentPool` + SSE 判活 |

三层都在 `agents/supply_pool.py` 的同一张 `ConcurrentPool` 里并发抽样（Magpie 在线时作为一个
高权重供应加入；API 驱动内部的多端点由自己的 `ConcurrentPool` 并发分担）。

## 2. 之前为什么不稳（证据）

| 根因 | 代码位置 | 后果 |
|---|---|---|
| 执行层只有总超时 | `ports/exec.py` `p.wait(timeout=tmo)`、`session_timeout_s=900` | NIM 静默挂死干等 15 分钟 |
| 无思考/心跳/挂死区分 | 我方 HTTP 全 `stream=False`；CLI 输出只看最终文本 | 按首 token 判活误杀长思考；按任意字节又防不住 ping 假活 |
| 429 三层放大 | `policy.fail` 无精确等待冻 15–45s；`policy.acquire` 亲和等 45s；`session._rate_retry` 原地 15s×2 | 几秒恢复的 429 放大成几十秒空转并把供应踢出轮转 |
| 壳层只能选一个 agent | `agents/registry.py::route`、`agents/shell.py::resolve` 返回单个决定 | 装了多个 CLI + Magpie + 多 API，也只走一个 |
| API 单端点 + 盲等重试 | `api_agent` 单 `endpoint`、3 次 1.5/3s 重试；`transport.py` 丢弃 `Retry-After` | 单路抖动整轮失败 |
| 429 连坐与误升级 | `policy.fail` shared 池连坐；第 3 次 429 升级到当日重置 | 高频并发下批量冻结到午夜 |

## 3. 设计原则（开源口径）

| 来源 | 借用的机制 |
|---|---|
| LiteLLM Router | 「唯一重试决策者」；`stream_timeout` 与 `stream_ttft_timeout` 分离（ping/隐藏推理不算输出）；同组有健康部署时等待 0；Retry-After 封顶 60s；默认 5s 短冷却；全冷却仍返回候选 |
| OpenRouter | 429 只作 adjusted price 小惩罚（2–8s），不逐出；持续远高才 breaker；每个端点保留 exploration 份额 |
| Envoy | 429 不算 outlier 驱逐；多数保持活跃；panic 阈值；重试避开上一跳 |
| Portkey | 加权归一化分发；全 OPEN 旁路（panic）；`Retry-After` 头消费 |
| New API | 429 默认不禁用渠道；逐跳请求策略决策记录 |
| Magpie | 首字节前才换上游；Rest 证据化；会话亲和是偏好不是锁 |
| Claude Code / Hermes | 事件级空闲超时（任意字节含 ping 重置）；推理模型空闲下限按模型 180/240/600s |

六条律：① 事件空闲 ≠ 首可见输出；② 429 是软成本不是硬故障；③ 每个供应保留最低份额；
④ 加权抽样 + 在途负载，而非固定优先级；⑤ 亲和是加分不是锁；⑥ 全暂停 panic 兜底。

## 4. 架构与职责

```
agents/supply_pool.py     建池（agents.json 驱动 + 本机发现 CLI + 在线 Magpie）
                          温启动/落盘 ~/.hermes/state/supply-pool.json；enabled/stall_s/pick/report
gateways/model/resilience.py
                          ConcurrentPool（加权并发、软惩罚、panic、状态导出/导入）
                          decide()（唯一失败→动作）；backoff_s()
ports/liveness.py         classify_chunk + ActivityMonitor（事件级判活，五时钟）
ports/sse.py              读 SSE 并聚合回非流式形状；空闲/TTFT 早断
ports/exec.py             CLI 子进程事件级空闲看门狗 + 活跃度证据
agents/shell.py           supply_pool 开启时按池抽样选 agent，写 meta.supply_pool
agents/session.py         当轮失败自动改派（≤3 路）；结果回写池；buffer 证据
agents/drivers/transport.py   post_json 支持 SSE 自动聚合；Retry-After→cool=N
agents/drivers/api_agent.py   默认流式；fallback_endpoints 用 ConcurrentPool 并发分担
gateways/model/gateway.py      _Client 流式（3 变体降级）；模型层判活
gateways/model/policy.py       _fast_429：池模式下 429 冻 3–8s、亲和等待 ≤8s
runtime/capability_host.py     探活冷却（首次失败即降级，之后指数冷却不摆动）
scripts/supply-status.py       只读观测：每路权重/停顿/统计 + 探活冷却快照
```

分层：`ports`（纯 IO/判活）← `gateways`（供应池与决策）← `agents`（壳/会话/驱动）。
`gateways` 不 import `agents`；`ports` 不 import 上层。`arch-map --check` 守门。

## 5. 关键机制

### 5.1 并发加权池（`ConcurrentPool`）

- `allocate(key, exclude)`：排除硬暂停（鉴权/额度/下线）；跳过软停顿（除非全在停）；
  有效权重 = `max(min_weight, weight) × 1/(1+0.4×inflight)` × 亲和 1.35 × 未证明 0.35；
  按权重抽样返回，**永不等待某一路**（`wait_s` 恒 0）。
- `on_result(name, ok, kind, retry_after_s)`：
  - 成功：权重 `×1.25+0.02` 向基础值恢复，清零连续计数与硬暂停；
  - 429：权重 `×0.55`，软停 `2–8s`（取 `Retry-After` 封顶 8s）；连续 ≥4 次或 `Retry-After>30`
    才短暂 breaker（20s 起指数，≤300s）；
  - 忙/无响应/传输：权重 `×0.65`，软停 ≤10s；连续 ≥3 次 20s 起指数（≤600s）；
  - 硬失败：权重 `×0.3`，暂停 30s 起指数（≤1h）；成功即清零；
  - `UNKNOWN`/上下文超长：不记账（绝不把任务报错算到供应头上）。
- `export_state/import_state`：按相对剩余时长持久化，避免存单调时钟。
- 全暂停：按权重 panic 放一路并标 `panic=True`，绝不整体断供。

### 5.1.1 并发与节奏治理（不超发、吃满产能）

目标：**不因为并发太多把供应商打出 429，也不因为保守而让某家空闲**。三层约束
在 `reserve()` 里原子判定，占不到就返回原因与等待秒数，由调用方暂缓而不是硬开：

1. **单路自适应并发（AIMD）**：初始 `initial_inflight`（默认 1），连续成功
   `increase_after`（默认 4）次并发 +1，上限 `min(Supply.max_inflight,
   ProviderLimit.max_inflight)`；遇 429/忙/挂死并发减半（≥1），硬失败回落 1。
   与权重调整同步发生，但两者独立：权重决定"选谁"，并发决定"能开几路"。
2. **供应商分组上限**：同一 `supply_provider`（或 manifest family / agent 名）
   的所有供应共享 `ProviderLimit.max_inflight`；例如两个同一家的 API key/端点
   不会各开 4 路变成 8 路。驱动可写 `"supply_provider": "nvidia"` 显式分组。
3. **启动节奏（频率）**：`ProviderLimit.min_gap_s`（同供应商两次启动最小间隔）、
   `rpm`（60s 滑窗启动数上限）、全局 `stagger_s`（任意两次启动错峰，默认 0.5s，
   防止一波同时拉起多名 agent）。`rateplan.json` / `model-limits.json` 的规则只
   作为**参考起点**（见 §5.1.2），实测状态按事实调制；显式 `provider_limits` 仍优先。
4. **设备上限**：`device_aware=true` 时 `reserve()` 额外受
   `runtime.capacity.session_budget()` 约束（与内存/CPU/API 压力同源；头部
   `device_headroom` 可保留余量）。会话层本身已有 `acquire_session_slot` 设备
   闸门；供应池这层保证"即使绕过会话槽做批量规划（`allocate_many(device_cap=)`）
   也不超设备"。
5. **池满 → deferred**：`session.run` 起会话前先 `reserve()` 原子占位；占不到
   （`saturated / paced / device_busy`）直接返回 `deferred`（rc=75，不占槽、
   不起进程），由调度下一拍重试，绝不为了"反正有配额"多开一路。
6. **利用率最大化**：权重乘 `(1 + 0.5 × 剩余并发余量)`，空闲供应分到更多流量；
   一个供应商被节奏挡住时其他供应商仍可被选中；`allocate_many(n, device_cap=)`
   按每个供应商与设备余量给满并发波次。

### 5.1.2 硬规则是参考，真实状态是事实

用户已有 `config/rateplan.json`（厂商/平台手写规则与出处）与
`config/model-limits.json`（逐模型 rpm/rpd/tpm/tpd），另有 `supply.learn`
从真实 429 间隔学出的 `model-supply.json`（由 `supply.learn` 运行时生成）。它们的定位：

| 来源 | 角色 | 用法 |
|---|---|---|
| `rateplan.json` / `model-limits.json` | **参考** | 折算供应商级 `rpm` / `min_gap_s` 作为节奏起点；`origin` 与 `source` 可追溯 |
| `supply.learn` 生成的模型供给规则（`model-supply.json`） | **事实** | 学到过的 `spacing_s`（真实 429 经验）与 `burst60_peak`（真实突发峰值）；有模型对应时覆盖参考间隔 |
| 并发池运行结果 | **事实** | 每次成功/429/忙/挂死即时更新 `ProviderFact`，双向调制参考节奏 |

- **实现**：`gateways/model/prior.py::get(provider, models)` 合成 `Reference`
  （`rpm/rpd/tpm/tpd/scope/spacing_s/learned_spacing_s/origin/source`），按文件签名
  缓存、读不到即空参考；`agents/supply_pool.py::_provider_limits` 消费它生成
  `ProviderLimit(..., prior_rpm, prior_spacing_s, learned_spacing_s, source)`。
- **事实优先的双向调制**（`ConcurrentPool._pace_effective`）：
  `tight` 为供应商节奏因子，初始 1.0；成功每 `relax_after`（默认 3）次干净成功
  `tight × 0.8`，**放宽**参考间隔并提高有效 RPM（下限 `PACE_RELAX_FLOOR=0.25`，
  RPM 最多 ×4）；429 `tight × 1.5`、忙/挂死 `× 1.25`，**收紧**参考节奏（上限
  `PACE_TIGHT_CEIL=4.0`）。有效间隔 `= min_gap_s × factor`，有效 RPM
  `= round(rpm / factor)`。
- **显式配置只收紧不放宽**：`provider_limits.<p>`（`source=explicit`）是明确意图，
  `factor` 不低于 1.0——遇真实 429 仍按事实收紧，但连续成功不会突破你写的下限。
- **事实持久化**：`ProviderFact(tight/ok_streak/rate_429/ok)` 随状态文件一起落盘
  （导出 `version=2`，兼容 v1），重启不丢已学到的节奏；`scripts/supply-status.py`
  的 provider 表直接显示 `source / prior_rpm / learned_s / tight / eff_rpm / eff_gap / 429`。
- **不改写硬规则文件**：参考表保持只读（它可能由外部同步），事实只活在池状态与
  `model-supply.json`；两者冲突时以事实为准。

### 5.2 判活（思考 vs 假活 vs 挂死）

五时钟：`首活动` / `TTFT 首可见输出` / `事件级空闲` / `推理下限` / `总墙钟`。
`classify_chunk` 识别 `reasoning_content`/`thinking_delta`/`thinking`（推理）、`ping`/注释/usage-only（心跳）、
`content`/`text_delta`（输出）、`tool_calls`/`tool_use`（工具）。

- **CLI 子进程**（`ports/exec.py`）：`_StreamSink` 内嵌 `ActivityMonitor`；`stall_s`（池开启默认 240s）
  内 stdout/stderr 零字节 → 整组早停 `rc=124, stall_reason=...`；见到推理块自动放宽到推理下限；
  任一字节（含 stderr 进度）都续命。
- **OpenAI 兼容 HTTP**（`ports/sse.py`）：`api_agent`（默认 `stream:true` + `include_usage`）与
  `gateway._Client`（`stream+usage → stream → 非流式` 自动降级）读取 SSE；事件级空闲默认
  `AGENT_STACK_API_STREAM_STALL_S=120s`（推理下限 240s）；静默早断返回 `no response ... stalled`
  → `failure.classify` 归 `UNRESPONSIVE`；`ttft_timeout_s` 可单独限制首可见输出（ping 不算）。
- **能力探活**（`runtime/capability_host.py`）：首次失败立即降级；之后 20s 起指数冷却（≤300s），
  冷却期 `suppressed=True` 复用上次真实失败证据不发探针；到期后的下一次真实探针即半开探测。

### 5.3 单一失败→动作（`decide`）

`UNKNOWN`/上下文超长 → `ignore`；硬失败（额度/鉴权/下线/垃圾）→ `fallback`；
瞬态且同池有健康候选 → `rotate_target`（等待 0）；无候选 → `Retry-After`/退避后 `wait_retry`，
预算不够 → `surface`；Magpie 在线瞬态 → `surface`（不叠加本地等待/冷却）。

**「等多久」与「够不够等」也只归 `decide`**：调用方不再各算一份等待。
`session._rate_retry` 只把策略输入（env `AGENT_STACK_MODEL_RATE_WAIT_S` 覆盖 / 上游
`Retry-After` / 默认 15s，见 `session._rate_wait_s`）作为 `retry_wait_s=` 传入，同时把
「剩余时间 − 60s 收尾余量」作为 `budget_s=`，由 `decide` 判 `wait_retry` 还是 `surface`；
`api_agent` 的瞬态重试用 `wait_base_s=1.5 / wait_cap_s=8.0 / jitter` 表达原有短退避口径，
同样直接执行 `decide().wait_s`。`backoff_s` 公式在 `src` 里只有 `resilience.py` 一处调用点。

分工边界（三层不重叠）：
- `resilience.decide()` / `backoff_s()`：**当次调用**的失败证据 → 动作 + 等待（进程内纯函数）；
- `resilience.ConcurrentPool` + `agents/supply_pool.py`：**多路供应**的权重/停顿/持久化；
- `policy.fail()` / `available()`：**模型账本**冷却（跨会话、跨 Topic 的「这个模型现在别用」，
  分类仍复用 `failure.classify`，宽度看账本侧共享池/RPD/精确 `cool=N`）。三者不互相重算对方的口径。

### 5.4 会话当轮改派

`session.run` 取得会话槽后：`supply_pool.enabled` 且未点名 `agent` 时，按池抽样并作为本次
显式供应；本轮失败且证据属 `SUPPLY_KINDS`（429/过载/无响应/传输/鉴权/额度/下线/垃圾），
在剩余预算内自动换下一路（最多 3 路，每路只打一次），结果回写池；`stopped/deferred` 与
普通任务失败不改派，不丢失败语义。`SessionResult.supply / supply_tried` 记录最终承接与尝试链。
未开启池或显式 `agent=` 时行为逐字节不变。

### 5.5 高频 429 快速模式（`policy._fast_429`）

`supply_pool.enabled`（或 `AGENT_STACK_FAST_429=1`）时：无精确等待的 429 只冻 3–8s 并随连续
次数缓慢升级（≤45s）；精确 `cool=N` / `Retry-After` 仍优先；亲和等待上限 45s→8s；
日额度升级从第 3 次推到第 6 次（避免瞬时限流误判耗尽）。开关口径已统一：`AGENT_STACK_SUPPLY_POOL` 与 `supply_pool.enabled` 同口径被 `_fast_429()` 识别（审查 A2 修复）。会话层跳过 15s×2 原地等待的唯一条件是**供应池开启**（`supply_pool.enabled()` 含 `AGENT_STACK_SUPPLY_POOL=1`）；仅 `AGENT_STACK_FAST_429=1`（池关）只改账本冷却，会话内仍按 `_rate_wait_s` 等待。

### 5.6 池状态持久化

`~/.hermes/state/supply-pool.json`（`AGENT_STACK_SUPPLY_POOL_STATE` 可改）：原子写
（临时文件 + `os.replace`），保存权重、软/硬停顿剩余秒、成功/429/挂死计数、TTFT EMA、
最近原因；重启温启动，7 天过期；单条坏数据跳过；写失败只影响下次冷启，不阻断调用。
持久化可配 `supply_pool.persist: false` 关闭（测试用）：关掉 = **不读也不写**（`report()` 的温存落盘同样受控；显式 `save_state()/load_state()` 不受限）。

## 6. 配置与启用

`config/agents.json`（样例见 `config/agents.example.json`）：

```json
{
  "default": "minimax",
  "supply_pool": {
    "enabled": true,
    "stall_s": 240,
    "include_discovered": true,
    "discovered_weight": 1.0,
    "magpie_weight": 1.5,
    "magpie_max_inflight": 6,
    "persist": true,
    "concurrency": {
      "adaptive": true,
      "initial_inflight": 1,
      "increase_after": 4,
      "stagger_s": 0.5,
      "device_aware": true,
      "device_headroom": 0.0,
      "cli_max_inflight": 2, "cli_min_gap_s": 1.0,
      "api_max_inflight": 4, "api_min_gap_s": 0.25,
      "magpie_max_inflight": 6, "magpie_min_gap_s": 0.1,
      "provider_limits": {
        "nvidia": {"max_inflight": 4, "rpm": 40},
        "minimax": {"max_inflight": 2, "min_gap_s": 2.0}
      }
    }
  },
  "drivers": {
    "minimax": {"type": "cli", "command": "/path/mcode",
                "supply_provider": "minimax",
                "supply_weight": 1.5, "supply_max_inflight": 1},
    "api-model": {"type": "api", "endpoint": "http://.../v1/chat/completions",
                  "fallback_endpoints": ["https://.../v1/chat/completions"],
                  "stream": true,
                  "supply_weight": 1.0, "supply_max_inflight": 2}
  }
}
```

环境变量（覆盖配置）：`AGENT_STACK_SUPPLY_POOL=1`（总开关）、
`AGENT_STACK_SESSION_STALL_S`（CLI 空闲看门狗，0=关）、
`AGENT_STACK_API_STREAM_STALL_S`（HTTP 流式空闲，默认 120）、
`AGENT_STACK_API_STREAM=0`（关闭 api_agent 流式）、
`AGENT_STACK_MODEL_STREAM=0`（关闭 gateway 流式）、
`AGENT_STACK_FAST_429=0|1`、`AGENT_STACK_SUPPLY_POOL_STATE`（状态文件路径）、
`AGENT_STACK_SUPPLY_DEVICE_AWARE=0`（关掉池层设备上限，只用会话槽闸门）。

## 7. 行为对照表（开启后）

| 事件 | 池内动作 | 本轮请求 |
|---|---|---|
| NIM 静默 240s（无推理/心跳） | 权重 ×0.65、软停 ≤10s | 早停 `rc=124/STALL`，当轮改派另一路 |
| 思考中持续 reasoning/ping | 不惩罚（推理下限 180–600s） | 继续等，不误杀 |
| 高频 429、2s 恢复 | 权重 ×0.55、软停 2–8s；成功恢复 | 立即按剩余权重重抽，不等 15s |
| 连续 ≥4 次 429 | 短暂 breaker（≤300s） | 其余供应承担 |
| 401/额度/404 | 权重 ×0.3、暂停 30s 起指数（≤1h） | 改派并记证据 |
| 同一供应商并发已满 | 该供应商不再放新会话（其他供应商仍可选） | 或暂缓，不超发 |
| 供应商 RPM/最小间隔未到 / 全局错峰未到 | 返回 `paced` + 等待秒数 | 等下一拍/暂缓，不打连发 |
| 设备会话余量用尽 | 返回 `device_busy` | 会话层 `deferred`，不占槽 |
| 某路连续成功 | 自适应并发 +1（直到上限） | 逐步吃满该供应商产能 |
| 全部暂停 | panic 按权重放一路 | 不整体断供，标 `panic` |
| 重启 | 读状态文件温启动 | 权重/停顿/统计延续（7 天内） |

## 8. 观测与排障

- `python3 scripts/supply-status.py`（或 `--json`）：每路 `provider / weight /
  inflight / limit / peak / soft_left / hard_left / ok / 429 / stalls / last_kind`，
  供应商维度 `inflight/max / source / prior_rpm / learned_s / tight / eff_rpm / eff_gap / 429 / starts_60s`，`device_limit` 与
  能力探活冷却快照。
- 会话结果：`SessionResult.supply`（最终承接）与 `supply_tried`（尝试链）；
  转录 `meta.supply_pool`（抽样时选择的供应与候选、panic）；`api_agent` 的
  `meta.supply_chain`（逐端点尝试、错误类别、动作、降权后权重）。
- 模型层流式证据：`gateway._Client._post(meta=...)` 写入 `stream/first_activity_s/
  first_output_s/chunks/reasoning_chunks/heartbeat_chunks/abort`。
- 测试：`python3 tests/unit/test_concurrent_supply.py`（116 项离线断言，含本地 SSE/静默/429 服务；以脚本末行输出为准）。

## 9. 边界与调参

1. Anthropic Messages 模式流式未接（`api_agent` 的 `mode=anthropic` 仍非流式；OpenAI 兼容已覆盖）。
2. `include_discovered=true` 会纳入本机存在但未必登录的 CLI；已用「未证明 0.35 权重 + 失败指数暂停」
   控制风险；生产不确定时先设 `false`，验证登录后再放开。
3. 池状态按单控制面设计（原子替换，不跨进程合并）；多进程控制面需换文件锁/SQLite 合并。
4. 数值默认需按本机校准：`stall_s=240`、HTTP 流式空闲 120s、推理下限 180/240/600s、
   软停 2–10s、硬暂停 30s→1h。以 `supply-status.py` 的 `stalls/rate_fails` 分布为准。
5. 改动路径在 `config/frozen.json` 冻结区，按项目规矩应单独人审提交。
6. 未做真机长时 NIM/429 联调；全部验证来自离线本地服务与注入时钟。
