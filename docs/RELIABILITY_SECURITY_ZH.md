# 企业级可靠性与安全专题（feat/reliability-security / PR #5）

> 目标：真敢放它自己跑大任务——出事能查、能停、能恢复，不会悄悄搞砸。
> 本文记录审计确认的 P0、四批结构性修复、行为变更与未证明项。
> CI 状态以 PR #5 的三平台结果为准，本文不预写结论。

## 1. 审计确认的 P0（修复前，均实测/读码证实）

1. **沙箱 env 敞开**：只有 verify 的 `wrap()` 做 `--clearenv`，
   strict Quad 的 `wrap_argv` 与 overlay 会话（life/manager/topic）
   全量继承宿主 env，密钥变量直达 agent，文件系统最小可见被 env
   通道绕过。overlay 路径校验只字面查 `/`，symlink 指向根目录可把
   宿主根只读/可写挂入。
2. **坏账静默抹除 + 审批复活**：topic meta 一字节损坏，任意状态
   更新用空账覆盖全部字段；执行完的外部联系审批包仍被当有效批准，
   `decide` 可把已执行项复活重发。
3. **对外接口与工具面**：dashboard 无 Host 校验，默认无 token 时
   DNS rebinding 可同源读全部数据；MCP server 全量 env + 无沙箱
   宿主进程，工具不校验发现清单、无分级、审计事后写失败不阻断；
   priv-exec `apt-remove` 无 denylist，可拆系统底座。
4. **预算熔断失明**：LLM/checker token 实际永远记 0；预留票据无
   ID 无租约，进程被杀永久泄漏需人工清理；上限 0/缺失 = 不限量，
   无跨 Topic 全局熔断。
5. **观测错位**：指标计数器在 dashboard 进程、事件在 flow/autonomy
   进程，`/api/metrics` 看不到真实运行；attempt 账本无时间戳，
   OTel 导出 start 恒 null。

## 2. 四批结构性修复

### 第一批：沙箱硬边界 / 状态账 fail-closed / 接口与工具权限

- 沙箱 env 契约下沉 `runtime/sandbox.py`：所有 `wrap_*` 一律
  `--clearenv` + 安全白名单（PATH 清洗防 cwd 劫持）+ 调用方显式
  声明清单；session/life/manager/topic 改传 curated env（只带模型
  出口密钥）。overlay/闭包路径 canonicalize：symlink→`/`、writable
  symlink、HOME 本身、密钥分区全部拒绝。
- 状态账：坏 meta/workstreams/outbox 行抛 `CorruptStoreError` +
  隔离副本 + 原件保留、不覆盖；`_locked` 无变化不写回。
  审批包单向状态机：已执行不可复活、重复 decide 报错、批准
  7 天过期转 `expired`、`decided_by` 落账、id 路径穿越堵死。
- dashboard Host 白名单门（无 token 时 rebinding 也被挡）、gateway
  Origin 精确解析 + 认证失败限速；MCP env 白名单 + 发现清单校验
  + 四级分级 write+ 默认拒绝 + 审计先行；apt-remove denylist、
  删 actions.json sudo 直达、冻结清单补齐权限边界文件。

### 第二批：预算租约 / 哈希链审计 / 执行硬限额

- 预算预留租约：票据带 id + owner pid + TTL，进程被杀后过期租约
  自动回收并按估算入账（不能靠反复崩溃绕上限），重复结算幂等。
  LLM/checker 结算带实际 usage，拿不到按估算全额入账（不记 0）。
  上限 0/缺失/NaN 回退 limits 永不不限量；跨 Topic 全局日账熔断
  （缺省 6000 calls / 2000 万 tokens 每日，limits 可配
  `global_daily_*`）；结算超限不再吞成功 verdict。
- 哈希链审计端口 `ports/audit.py`：seq 单调、篡改可验断点、写
  失败抛错；human 动作审计先行，落不了账拒绝执行；console 旧
  审计旁路删除，身份只认认证口径；obslog 事件统一信封 + 跨进程
  聚合，关键事件默认可见。
- exec 流式截断（GB 输出不打爆父进程）、timeout=0 变配置错误、
  `RLIMIT_CORE=0`、进程 terminate 身份校验防 pid 复用误杀；
  ApiAgent 文件工具拒写 `.git/` 与敏感名、2MB 上限；无沙箱/
  netns 不可用时模型 shell 默认拒绝。

### 第三批：原子受理 / 脱敏配置 / attempt·OTel·git

- intake 候选名提交锁 + 受理 journal 崩溃续完 + `idempotency_key`
  三语义；delivery_outbox claim 预增 attempts、尊重退避、
  mark_dead 必须持租约、坏行隔离墓碑防复活、payload 指纹冲突。
- transcripts 脱敏补齐 JSON 形/JWT/DSN/Cookie/header/URL、meta
  递归脱敏、capture 包含性 fail-closed + 内容扫描、0600/0700；
  config validate 逐条点名；坏配置抛 `ConfigError` 不静默回落。
- attempt 行带 `ts_utc` + `attempt_id` + 幂等键不双计；OTel 真实
  start/end、span_id 身份派生、unit 容器 span 不悬空；workspace
  git 全收口硬化（预置 hooksPath 不执行 hook、filter 配置拒绝）。

### 第四批：git 全仓收口 / MCP 沙箱 / 无人值守三件套

- git 硬化下沉 `ports/gitcmd.py`，`src/` 内宿主 git 调用全部收口
  （quad_runner/checker/final_review 等只读命令同样硬化，防
  fsmonitor/textconv 在"只读"时执行）。`scripts/` 残余见 §4。
- MCP server 进 bwrap 最小可见沙箱：可见面 = 系统必需 + 工具链
  闭包 + 配置声明路径（`sandbox_paths`/`read_only_paths`/`cwd`），
  网络默认关；env `${VAR}`/`env:VAR` 引用展开。obslog 脱敏地基
  补齐增量模式，日志/审计/转录/MCP 审计四处同一口径。
- 进度心跳：心跳带主循环 progress + 单调钟，supervisor 判"心跳
  新鲜但 progress 停滞"死锁；flow 主循环步骤边界显式 `beat()`。
  磁盘水位闸：intake 新受理低水位拒绝，supervisor 写 `DISK-LOW`
  旗，autonomy 读旗暂停新活（在飞/重试不受影响）。账本轮转：
  attempts/events 按大小轮转保留 N 代，跨代读取不丢样本。
- 外部受理收编：gateways/external 与 flow 入口同一候选名提交锁
  文件、同一 intake journal、同一磁盘水位闸口径（分层不允许
  gateways import flow，口径在两处同形实现，改一处须同步另一处）。

## 3. 行为变更清单（有意 fail-closed，升级须知）

| 变更 | 影响 | 出路 |
|---|---|---|
| MCP write+ 工具默认拒绝 | filesystem write_file 等被拒 | agents 配置对应 server 加 `allowed_tools` 列名 |
| MCP server 进沙箱 | 未声明路径沙箱内不存在；需联网 server 被断网 | 声明 `sandbox_paths`/`read_only_paths`/`cwd`，联网加 `allow_network: true` |
| Windows/macOS 无 bwrap 时 MCP 默认拒绝启动 | MCP 不可用 | `AGENT_STACK_ALLOW_UNSANDBOXED_MCP=1` |
| ApiAgent 无沙箱/netns 不可用 shell 默认拒绝 | Windows/macOS 与 netns 不可用机器命令不跑 | `AGENT_STACK_ALLOW_UNSANDBOXED_SHELL=1`（落事件） |
| dashboard/gateway 域名访问被 Host 门拒 | 域名访问 403 | LAN 用 IP 或 localhost |
| 坏账抛 `CorruptStoreError` | 单个坏 topic 可能挡列表调用 | 按隔离副本人工修复后重试 |
| 坏配置抛 `ConfigError` | 坏 JSON 不再按出厂值假装运行 | 修文件或删文件 |
| LLM/checker 无 usage 按估算入账 | token 账面消耗变快 | 接通真实 usage 后自动按实际 |
| 全局日账缺省 6000 calls / 2000 万 tokens | 多 Topic 并行满额可能被挡 | limits 配 `global_daily_max_calls/tokens` |
| capture 跨工作区产物 skipped | 驱动声明的外部产物不捕获 | 调用方传 `allowed_roots` |
| 含非 LFS filter/diff/merge driver 的仓库控制面 git 拒绝 | 该 workspace 推进 fail-closed | 移除危险 git 配置 |
| progress 停滞 45 分钟判死锁 | 合法长轮无步骤边界可能被杀 | 调 `SUPERVISOR_STUCK_S`；flow 已接显式 beat |
| 磁盘低水位拒绝新受理 + 自治暂停新活 | 新 topic 建不了 | 清理磁盘或调水位 env（下表） |
| actions 动作名变更 | `apt-install-approved`/`docker-restart-approved` 不存在 | 改用 `apt-install` / `docker-restart` |

## 4. 运维 opt-in 环境变量表

| 变量 | 作用 | 缺省 |
|---|---|---|
| `AGENT_STACK_ALLOW_UNSANDBOXED_SHELL=1` | ApiAgent 无沙箱 shell 裸跑（落事件） | 关（拒绝） |
| `AGENT_STACK_ALLOW_UNSANDBOXED_MCP=1` | MCP server 无沙箱/网络未隔离降级启动（落事件） | 关（拒绝） |
| `AGENT_STACK_REQUIRE_NETNS=1` | verify 网络隔离不了直接拒绝 | 关（警告降级） |
| `AGENT_STACK_INTAKE_MIN_FREE_MB` / `_PCT` | intake 磁盘水位阈值（设 0 关该维） | clamp(5%, 256MB, 1GB) |
| `AGENT_STACK_OUTBOX_APPROVAL_TTL_DAYS` | 外部联系批准有效期 | 7 天 |
| `AGENT_STACK_LEDGER_MAX_MB` / `_KEEP` | 账本轮转大小/保留代数（MAX_MB≤0 关闭） | 32MB / 4 代 |
| `AGENT_STACK_EVENT_FILE` | obslog 事件文件路径（`=off` 关闭） | `<life>/events.jsonl` |
| `AGENT_STACK_SANDBOX_RO_PATHS` | strict 沙箱显式点名只读工具链路径 | 空 |
| `SUPERVISOR_STUCK_S` | progress 停滞判死锁阈值 | 与旧心跳阈值同档 |

## 5. 未证明项与残余面

- 真实 Hermes/MCP server（npx filesystem 等）端到端未跑：工具链
  闭包对 node/npx 布局、npm 缓存可写面未实机验证，仅 fake server。
- bwrap ≥0.10 overlay 真执行未验（本机 0.9 降级只读路径已覆盖）；
  strict/overlay 下真实 Hermes 会话未真机跑过。
- 真实模型/checker usage 字段形状未实机验证；无 usage 时按估算
  入账，估算精度未证明。
- 哈希链防事后悄悄改账，防不住同 uid 整表重算（需外部锚定，
  docstring 明示）。
- `scripts/` 下 git 裸跑残余：manager/checkpoint/self_evolve 等
  （旧 life 环脚本已退役删除）；manager 仍在 agent 可写仓库里跑 git，
  优先级最高，后续改走 `ports.gitcmd`。
- 并发/崩溃测试为同进程多线程 + journal 状态模拟，未做多进程
  并发与真实 kill -9 中途注入；Pi 实机未验证。
- CI 三平台结果以 PR #5 为准；本地 VM 有已知 bwrap proc 环境
  基线失败，本地结果不计全绿。
