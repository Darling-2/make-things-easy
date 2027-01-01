# 外部来源清单 —— 可靠性工程与崩溃一致性

- 访问日期：**2026-12-29**（以下链接均为当日通过联网检索/抓取实际获得的页面，未凭记忆补写）
- 选择口径：优先官方文档、系统调用手册、USENIX 论文与成熟工程模式站点；每条均摘录与本次仓库审计相关的结论
- 标注：★ = 报告结论的直接依据；○ = 背景/边界对照
- 说明：本文件只记录真实抓取到的公开资料；仓库内部事实与验证结果见 [REPORT.md](REPORT.md)、[VERIFY.md](VERIFY.md)

---

## 一、Durable execution / 事件历史与重放

### S1 ★ Events and Event History — Temporal Documentation
- URL：https://docs.temporal.io/workflow-execution/event
- 类型：官方文档（Temporal）
- 关键结论：
  - Temporal Service 把工作流进度以 **append-only log**（Event History）持久化；该日志是 Durable Execution 的基础，使工作流在崩溃后能恢复并继续推进，同时充当审计日志。
  - Event History 有明确大小限制：约 10,240 条事件开始告警，超过 51,200 条会终止工作流；文档建议用 Continue-As-New 分段。
  - Side Effect 的记录结果会在重放时复用；若 Side Effect 自身可能失败，可能执行多次，应改用 Activity。
- 对本报告的作用：支持“追加式事件账是崩溃恢复凭据”的范式；同时说明事件日志需要可靠落盘、有边界/分段与幂等边界（对照本仓 `store/topic.py::append_event` 缺 fsync 与 `events.jsonl` 无截断/分段治理）。

---

## 二、崩溃一致性、原子替换与 fsync

### S2 ★ Atomic Commit In SQLite
- URL：https://www.sqlite.org/atomiccommit.html
- 类型：官方设计文档（SQLite）
- 关键结论：
  - 原子提交（atomic commit）意味着一个事务内全部修改**要么全生效、要么全不生效**，即使被操作系统崩溃或掉电打断。
  - SQLite rollback journal 模式在修改数据库文件前先把原页内容写入 journal，并在关键步骤执行 flush/fsync；journal 完整落盘前不改数据库文件，恢复时用 hot journal 回滚。
  - 文档明确指出 fsync/flush 在部分平台/版本可能不可靠；应用必须认识到持久化依赖底层文件系统与硬件的真实语义。
- 对本报告的作用：直接支撑 `_cas_many` 多文件批量写需要“事务标记 + 可重放恢复”的设计（原型 `changes.patch` 即采用 marker + 幂等回滚）；也说明单文件 `atomic_text` 的 fsync+replace+fsync_dir 只是单文件一致性，达不到跨文件原子性。

### S3 ★ fsync(2) — Linux manual page
- URL：https://man7.org/linux/man-pages/man2/fsync.2.html
- 类型：Linux 系统调用手册（man7.org 在线版）
- 关键结论：
  - `fsync()` 将文件所有已修改的内存数据（含 inode 元数据）刷到存储设备，并阻塞到设备报告传输完成，保证系统崩溃/重启后仍可读回。
  - **仅 fsync 文件还不够**：文档明确“does not necessarily ensure that the entry in the directory containing the file has also reached disk”，需要再对目录 fd 调用 `fsync()`。
  - `fsync()` 可能报 `EIO`、`ENOSPC` 等错误；错误应被处理，不能假定写入一定成功。
- 对本报告的作用：解释本仓 `store/jsonio.py::atomic_text` 的 `tmp → fsync(file) → os.replace → fsync_dir(parent)` 是正确的最小单文件持久化配方；也支撑 `topic.append_event` 缺 fsync 的耐久性缺口判断（文件数据 + 目录项）。

### S4 ★ rename(2) — Linux manual page
- URL：https://man7.org/linux/man-pages/man2/rename.2.html
- 类型：Linux 系统调用手册（man7.org 在线版）
- 关键结论：
  - 若 `newpath` 已存在，`rename()` 会**原子替换**它，其他进程访问 `newpath` 不会遇到缺失窗口；若操作失败，则保证原有 `newpath` 仍留在原位。
  - 重命名同文件系统内路径是原子操作；跨挂载点会报 `EXDEV`。
- 对本报告的作用：支撑 `atomic_text`/`_atomic_raw` 用同目录临时文件 + `os.replace` 发布单文件版本；也提示“原子替换单文件”不能自动升级为“多个文件同时生效”。

### S5 ★ All File Systems Are Not Created Equal: On the Complexity of Crafting Crash-Consistent Applications (OSDI '14)
- URL：https://www.usenix.org/conference/osdi14/technical-sessions/presentation/pillai
- 类型：USENIX OSDI 2014 论文（Pillai 等，Wisconsin–Madison）
- 关键结论：
  - 应用层崩溃一致性协议的正确性高度依赖底层文件系统微妙的 **persistence properties**；作者用 BOB 测出六种 Linux 文件系统这些属性差异很大。
  - ALICE 分析 11 个广泛使用系统，发现 60 个崩溃漏洞；许多会导致严重后果。
- 对本报告的作用：说明不能用“单机测试没崩”代替崩溃一致性论证；跨文件批量提交、目录 fsync、锁文件/临时文件重命名等协议必须按持久化属性审视（对应本报告对 `_cas_many`、`deliveries` 收集窗口、锁 inode 的审阅）。

### S6 ★ Can Applications Recover from fsync Failures? (USENIX ATC '20)
- URL：https://research.cs.wisc.edu/adsl/Publications/atc20-cuttlefs.pdf
- 类型：USENIX ATC 2020 论文（Rebello 等，Wisconsin–Madison）
- 关键结论：
  - 研究 3 种 Linux 文件系统（ext4/XFS/Btrfs）与 5 个应用（PostgreSQL/LMDB/LevelDB/SQLite/Redis）在 fsync 失败下的行为；发现 **fsync 失败可导致数据丢失与损坏**，现有应用失败处理策略不足。
  - 摘要指出部分应用甚至不检查 fsync 返回码；也有应用出现假失败上报或缓存清空后返回旧数据。
- 对本报告的作用：支持报告把“写入成功”定义为 fsync 真正返回成功且错误被处理；同时提醒原型/仓库测试只模拟进程被杀/OSError，未覆盖真实 fsync/硬件故障。

### S7 ○ Write-Ahead Logging — SQLite
- URL：https://www.sqlite.org/wal.html
- 类型：官方文档（SQLite）
- 关键结论：
  - WAL 模式把修改追加到 `-wal` 文件并写 commit mark，提交点可用 `fdatasync` 持久化；若省略该同步，事务可能已报告提交但掉电后回滚（不再 durable，但数据库仍保持一致）。
  - 这与 rollback journal 是两套不同的原子提交机制。
- 对本报告的作用：作为对比背景——本仓采用“临时文件+rename+目录 fsync”的单文件方案，不是 WAL；批量多文件需要额外事务日志/标记（本报告原型用 marker 实现等价的回滚日志）。

---

## 三、Transactional outbox / 幂等投递

### S8 ★ Pattern: Transactional outbox — microservices.io
- URL：https://microservices.io/patterns/data/transactional-outbox.html
- 类型：架构模式文档（Chris Richardson / microservices.io）
- 关键结论：
  - 问题：业务数据库更新与消息发送需要原子完成；不用 2PC 时，事务提交前发消息可能回滚，提交后发消息可能崩溃丢消息。
  - 解决：在**同一数据库事务**中把待发消息写入 outbox 表，由独立 Message Relay 读取并发送。
  - 文档明确指出 relay **可能重复发布**（发布后、记录完成前崩溃）；因此消费者必须幂等（如按消息 ID 去重）。
- 对本报告的作用：对应本仓 `store/delivery_outbox.py` + `flow/delivery_dispatch.py` 的 outbox/relay 结构；说明 `duplicate_risk`、`idempotency_key` 与外部按 id 去重是 outbox 语义的必要部分，不是可选装饰；同时指出本仓 outbox 与 Unit 状态文件不在同一事务，需靠“先持久化再投递/重试对账”补偿。

### S9 ★ Idempotent requests — Stripe API Reference
- URL：https://docs.stripe.com/api/idempotent_requests
- 类型：官方 API 文档（Stripe）
- 关键结论：
  - 客户端提供 idempotency key 后，连接错误可安全重试，不会重复创建对象或重复执行更新。
  - API v1 保存首次请求（endpoint 开始执行后）的状态码和响应体，重试返回同一响应（包括 500）；服务端会对比参数，参数不同会报 idempotency error。
  - v1 key 至少保留 24 小时后可自动清除；复用已清除 key 会被当作新请求。Stripe 建议使用 V4 UUID 或高熵随机串，避免敏感数据作为 key。
- 对本报告的作用：对应本仓 `delivery_outbox.enqueue` 的 `idempotency_key/request_key/request_id` 与 `delivery_id` 去重；也支持报告提醒：key 保留窗口/过期后重放会变成新操作，本地 outbox 行 ID 与外部去重窗口需对齐。

### S10 ★ Timeouts, retries, and backoff with jitter — AWS Builders' Library
- URL：https://aws.amazon.com/builders-library/timeouts-retries-and-backoff-with-jitter/
- 类型：官方工程指南（Amazon Web Services）
- 关键结论：
  - 超时、重试、退避与 jitter 是防止瞬时故障放大为全局故障的三类工具；重试会增加被调用方负载，过载时可能加剧故障并延迟恢复。
  - 推荐 capped exponential backoff、限制重试次数、单层重试、token bucket 限流；jitter 用于打散同时重试，避免 correlation 导致的重试风暴。
  - 带副作用且非幂等的 API 不应盲目重试；应设计成幂等或提供 token 机制。
- 对本报告的作用：对应 `delivery_outbox._mark_attempt` 的指数退避 + `max_attempts` + dead 终止；指出当前退避没有 jitter、且 `claim` 使用 `time.time()` wall clock，应在报告中标记为可改进点，不能写成“范式完整”。

---

## 四、租约、fencing 与锁

### S11 ★ How to do distributed locking — Martin Kleppmann
- URL：https://martin.kleppmann.com/2016/02/08/how-to-do-distributed-locking.html
- 类型：分布式系统工程博客（作者为《Designing Data-Intensive Applications》作者）
- 关键结论：
  - 带超时的 lease 存在经典竞态：持有者发生长时间 GC/进程暂停/网络延迟，lease 过期并被新持有者取得；旧持有者恢复后仍可能写入，造成数据损坏。
  - 仅在写前检查 lease 过期时间不够（暂停可能发生在检查与写之间）；正确做法是**fencing token**：每次授予锁发放单调递增 token，存储端记住已见最大 token，拒绝更小 token 的写。
  - 时间/超时只能作为 failure detector 的猜测，不能承担正确性；时钟可能跳跃。
- 对本报告的作用：
  - 对照 `delivery_outbox`：每次 claim 生成随机 lease token，`_lease_ok` 校验当前 token 相等且未过期，能拒绝旧 holder 的回写（单行生成式 fencing）；但过期判断依赖 wall clock。
  - 对照 `flow/workspace.py` 的本地 `flock`：本仓是单机内核锁，持有者崩溃/暂停时 fd 仍持有锁，不存在 lease 过期后被接管的情形；原矩阵“SIGSTOP 复活仍可写”的表述不准确，真正风险是锁文件被替换/第三方便写者/跨机语义。
  - 对照 `store/quad_common.py::_reservation_expired`：预留租约依赖 wall clock TTL + pid 判活，存在时钟回拨与 PID 复用风险。

---

## 五、混沌工程方法

### S12 ★ Principles of Chaos Engineering
- URL：https://principlesofchaos.org/
- 类型：社区原则文档（last update 2019-03）
- 关键结论：
  - 混沌工程是通过受控实验建立系统承受湍流条件信心的学科。
  - 实验四步：定义可度量的 **steady state**；假设控制组与实验组都保持 steady state；注入真实世界变量（服务器崩溃、硬盘故障、网络断开等）；通过对比寻找反例。
  - 高级原则包括围绕 steady state 建假设、优先真实事件、生产环境优先、持续自动化、最小化爆炸半径。
- 对本报告的作用：本报告在独立 `/tmp` 副本中注入“进程 kill -9 / OSError / 环境变量”并用不变量（全进或全不进、CAS 冲突、状态合法性）作 steady state，不用“没抛异常”，符合该实验结构；同时明确未做生产环境注入，爆炸半径限制在临时目录与副本。

---

## 六、来源与仓库结论的对应关系（速查）

| 来源 | 覆盖的工程主题 | 仓库对应审计面 |
|---|---|---|
| S1 Temporal Event History | durable execution / append-only log / replay | `store/quad.py`、`store/topic.py::append_event`、`store/transcripts.py` |
| S2 SQLite Atomic Commit | 崩溃一致性 / rollback journal / fsync | `store/quad.py::_cas_many`、`store/jsonio.py::atomic_text` |
| S3 fsync(2) | 文件与目录持久化 | `store/jsonio.py`、`store/quad.py::_atomic_raw`、`store/topic.py::append_event` |
| S4 rename(2) | 原子替换语义 | `store/jsonio.py`、`store/quad.py::_atomic_raw` |
| S5 OSDI crash consistency | persistence properties / 应用层协议漏洞 | 跨文件批量提交、锁文件、delivery collect |
| S6 fsync failures | fsync 失败处理 | 所有落盘点错误处理、`atomic_text` |
| S7 SQLite WAL | 提交点与持久化权衡 | 对比 `_cas_many` marker 方案 |
| S8 Transactional outbox | 事务性 outbox / relay 重复投递 | `store/delivery_outbox.py`、`flow/delivery_dispatch.py` |
| S9 Stripe idempotency | idempotency key / 重试去重 | `delivery_outbox.enqueue` / `delivery_id` |
| S10 AWS retries | 退避、jitter、重试风暴 | `delivery_outbox.claim` / `_mark_attempt` |
| S11 Kleppmann fencing | lease 竞态 / fencing token | `delivery_outbox._lease_ok`、`workspace.py` locks、`_reservation_expired` |
| S12 Chaos principles | 不变量驱动故障实验 | 本次 `verify_fault_injection.py` / 独立副本验证 |
