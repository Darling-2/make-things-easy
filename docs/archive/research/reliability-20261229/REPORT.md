# 可靠性 / 崩溃一致性 / 故障注入深度调研报告

- 方向：reliability（durable execution、崩溃一致性、atomic write + fsync、transactional outbox、幂等重试、租约 fencing、混沌工程）
- 日期：2026-12-29
- 审计基线：`main` @ `7b7eeaf353de9e1fd7e05f99fdd1854f8ba45596`（原既有多矩阵写的是 `f778345`，本次按当前 HEAD 重新核对行号）
- 配套交付物：[FAULT_MATRIX.md](FAULT_MATRIX.md)（审阅修正后的故障矩阵）、[SOURCES.md](SOURCES.md)（外部来源清单）、[VERIFY.md](VERIFY.md)（实际命令与结果）、[changes.patch](changes.patch)（独立副本代码原型）、[verify_fault_injection.py](verify_fault_injection.py)（本次 kill-9 故障探针）
- 纪律：主工作区只读，不改源码/测试/配置、不提交/不切分支/不装依赖；所有运行验证与代码原型都在独立副本 `/tmp/mte-reliability`（打补丁）、`/tmp/mte-reliability-pristine`（未打补丁基线）完成。

---

## 1. 结论摘要（先看这里）

1. **最高风险的真实缺陷：批量 Unit 更新没有跨文件原子性。**
   `store/quad.py::_cas_many`（原代码 `store/quad.py:418`）对闭包内多个 Unit 逐个 `_atomic_raw` 写入；异常路径有逆序补偿回滚，但 **kill -9 / 掉电不会进入 `except`**。本次用独立子进程在写完第一个 `unit.json` 后 `os._exit(9)` 复现：基线在随后 `list()` 时看到 `a=(rev=1, paused)`、`b=(rev=0, running)` 的半提交闭包。`reopen_many`（`:330`）、`resume_many`（`:374`）是同类逐文件写模型。
   → 已在独立副本实现 **事务 marker + 幂等回滚** 原型（复用 `store/jsonio.py::atomic_text` 落 marker；`_locked()`/`load()`/`list()` 检查并恢复），同一探针打补丁后恢复为 `a=0/b=0` 全旧状态；见 [changes.patch](changes.patch) 与 [VERIFY.md](VERIFY.md)。

2. **现有事件账的耐久性口径不一致：Topic 事件仍缺 fsync。**
   `store/topic.py::append_event`（`:823`）用 `with open(p, "a")` 追加一行，没有文件 flock、没有 `flush+fsync`；`store/quad_contracts.py::append_event`（`:17`，fsync 在 `:26`）已有 lock+fsync；`store/transcripts.py::_append_transcript`（`:327`，fsync 在 `:357`）在当前 HEAD **已经有** `os.O_APPEND + 文件锁 + fsync`。原矩阵 L8 写“转录无 fsync”已过时，本次修正。Topic 事件掉电可能丢最后若干行（行内容单次 write 的撕裂风险较小，但无持久化保证）。

3. **delivery outbox 是全仓最完整的“租约 + 幂等”实现，但不是无懈可击。**
   `store/delivery_outbox.py` 的 `claim`（`:555`）预增 attempts、过期 `sending` 可接管并标记 `duplicate_risk`/`recovered_claims`/`duplicate_notice`；`_lease_ok`（`:621`）用 `hmac.compare_digest` 校验当前 token 并检查租约时间；`_mark_attempt` 退避 + `max_attempts` 转 `dead`。缺口：租约过期与退避都依赖 `time.time()`（wall clock，时钟回拨/跳跃会影响判定）；退避没有 jitter（对照 AWS S10 的重试风暴建议）。

4. **预留租约（预算/在途）依赖 wall clock TTL + PID 判活。**
   `store/quad_common.py::_reservation_expired`（`:70`）以 `now_ts - created_at > 2h` 或 `not _pid_alive(owner_pid)` 回收；`created_at` 来自 `time.time()`（`quad_budget.py`）。时钟回拨可能提前回收在飞预留；PID 复用可能把死 owner 误判为活（或反过来同 pid 特例）。本次只做读码分析，未注入系统时钟（原矩阵 B7 的风险项成立，但“已验证”表述不实）。

5. **工作区锁不是“带租约的分布式锁”，原矩阵 C6 的论断需要纠正。**
   `flow/workspace.py::project_write_lock`（`:210`）、`commit_lock`（`:272`）、`repo_lock`（`:300`）都是本地 `flock`（内核锁）。持有者被 SIGSTOP 时 fd 仍打开、锁不会自动过期，其他进程拿不到同一把锁；不存在 Kleppmann S11 描述的“lease 到期被接管后旧 holder 复活写入”的自动窗口。真正风险是：锁文件被删除/替换导致不同 inode、绕过锁的第三方写者、跨机/网络文件系统语义、以及 `project_write_lock` 的路径锁粒度并不阻止直接写文件。报告不把原 C6 的“❌ 不成立（已验证）”当成事实保留。

6. **交付收集与关单收口存在崩溃窗口（读码确认，未单独注入）。**
   - `flow/deliverables.py::finalize`（`:690`）在写新 `manifest.json`（`:729`）**之前**调用 `_prune`（`:727`）删除旧文件中不再交付的副本；若在 prune 后、manifest 原子替换前崩溃，旧 manifest 仍指向已被删除的文件。存在“清单与文件不一致”窗口。
   - `flow/quad_schedule.py::_project_topic`（`:38`）先 `set_phase(closed)` 再调用 `DD.finalize_topic`（`:70`）；`retry_pending_finalize`（`delivery_dispatch.py:580`）只扫描 `delivery-finalize-pending.json`，而 `_mark_pending`（`:385`）只在 Python 异常路径写入；**进程被 kill -9 时不会留下 pending 标记**，tick 顶部对终态 Topic 又直接 return（`quad_schedule.py:39-43`），因此崩溃在关单投影之后、收口完成之前时，不会自动重试收口。现有 `test_crash_after_reopen_cas_is_recoverable` 覆盖的是 reopen 后的恢复，未覆盖这个 finalize 窗口。

7. **LCA 契约与子 Unit 创建之间也有半成品窗口（读码确认）。**
   `store/quad_children.py::create_children` 在 `:299` 调用 `_persist_children_locked`（`：200`，内部 marker 在提交后删除），随后 `:300` 才 `_merge_lca_contracts`；若崩在两者之间，子 Unit 已入账但 `contracts/current.json` 尚未写入跨分支 LCA 契约。原矩阵 E7 的推测成立；消费方是否早发布取决于导出路径，但树/契约不一致真实存在。

8. **仓库测试与可靠性验证的真实边界。**
   原既有 `FAULT_MATRIX.md` 引用的 `test_fault_injection_reliability.py` 以及 `A1.2`/`B1.1`/`D3.1`/`E1.1`/`G1.2` 等判定编号在仓库中不存在（全仓 grep 仅在 FAULT_MATRIX 自身命中），因此其中大量“✅ 已验证”不能原样采信。本次按“真实跑过 / 代码审阅 / 仅推测”重新标注，见矩阵与 [VERIFY.md](VERIFY.md)；已有仓库单测确实覆盖了部分面（如 `tests/unit/test_v269_reliability.py`、`test_delivery_outbox.py`、`test_delivery_dispatch.py`、`test_quad_unit.py`、`test_quad_escalation.py` 等），本次在基线与补丁副本均做了针对性实跑。

---

## 2. 调研方法、基线与外部来源

### 2.1 取证分层

| 证据等级 | 含义 | 本报告中的例子 |
|---|---|---|
| E1 实跑复现 | 独立副本中用子进程/注入实际运行并观察输出 | kill -9 打在 `_cas_many` 中途（基线红/补丁绿）；补丁副本跑单测/架构闸 |
| E2 现有单测/代码审阅 | 现有测试通过，或逐行读码可确认行为 | outbox claim/fencing、Topic `_read_strict`、Unit 状态机、workspace flock |
| E3 仅推断/未验证 | 未注入或本机不可注入（掉电、系统时钟、真磁盘满） | 掉电丢事件行、时钟回拨、fsync 硬件错误、finalize kill 窗口 |

所有仓库内 file:line 均以当前 HEAD `7b7eeaf...` 为准；原矩阵在 workspace.py 的行号整体偏移约 +11（例如 `project_write_lock` 从 :199 → :210，`make_worktree` :526 → :537，`merge` :974 → :985，`commit_paths` :952 → :963），已在矩阵中修正。

### 2.2 外部资料（12 条真实来源，详见 SOURCES.md）

本次实际检索并核对了 12 条公开资料，覆盖任务要求的全部主题：

| 主题 | 来源 | 对本仓的关键映射 |
|---|---|---|
| Durable execution / 重放 | S1 Temporal Event History | 追加式事件历史是恢复凭据；`topic.append_event` 需可靠落盘、边界与幂等 |
| 崩溃一致性 / 原子提交 | S2 SQLite Atomic Commit、S5 OSDI'14、S6 ATC'20 | 单文件原子 ≠ 跨文件原子；需要 journal/marker + 恢复；fsync 失败不可假装成功 |
| atomic write + fsync | S3 fsync(2)、S4 rename(2)、S7 SQLite WAL | `tmp+fsync+replace+fsync_dir` 是单文件正确配方；目录项也需 fsync |
| transactional outbox | S8 microservices.io | outbox 同事务落库，relay 可能重复投递，消费方必须幂等 |
| 幂等重试 | S9 Stripe、S10 AWS | idempotency key 有保留窗口；退避需 capped + jitter + 限重试，副作用接口需幂等 |
| 租约 fencing | S11 Kleppmann | lease 超时 + 暂停会导致旧持有者写入；需单调 token 由存储端校验；时钟不可靠 |
| 混沌工程 | S12 Principles of Chaos | 用 steady-state 不变量、真实变量、最小爆炸半径、自动化实验替代“没抛异常” |

---

## 3. 仓库风险面只读审计（按落盘/并发面）

### 3.1 Unit 批量写：`_cas_many` / `reopen_many` / `resume_many`（L2/L3）

**位置**（当前 HEAD）：
- `src/agent_stack/store/quad.py:99` `_atomic_raw`：`mkstemp → write+flush+fsync → os.replace → fsync_dir`，单文件正确。
- `src/agent_stack/store/quad.py:418` `_cas_many`：锁内加载全部 Unit、校验 rev/字段、预构造全部新 JSON，然后循环 `_atomic_raw` 写每个文件；捕获 `Exception` 时逆序恢复已写文件。**进程死亡不触发 `except`** → 中途已写的文件留在新版本，未写的保持旧版本。
- `src/agent_stack/store/quad.py:330` `reopen_many`、`:374` `resume_many`：同样是循环 `self._write(fresh)`（内部 `_atomic`），无跨文件 journal/marker；且有“重跑时若 rev/epoch 已推进则 continue”的幂等容错，但恢复前的一致性窗口仍存在（例如父级看到部分重开）。
- `src/agent_stack/store/quad.py:136` `load` / `:142` `list`：原实现没有批量事务恢复入口；`list()` 只对 `.children-transaction.json` 做恢复。

**实测（基线红）**：
`/tmp/mte-reliability-pristine` 上运行 `verify_fault_injection.py`：子进程在 `_atomic_raw` 第 2 次调用（写完 `a` 后、写 `b` 前）执行 `os._exit(9)`；父进程 `list()` 后得到 `a=(rev=1, paused)`、`b=(rev=0, running)`。这与原矩阵 A1 的 `rev={u0:1,u1:1,u2:0}` 形状一致（本次是 2 个 Unit 的等价实验）。

**原型（补丁后绿）**：
- 新增 `_BATCH_TX = ".batch-transaction.json"`；`_prepare_batch_entry()` 统一构造新序列化字节并保留旧字节；`_commit_batch_locked()` 先 `atomic_text` 写 marker（含每个 `unit_id` 与旧内容 base64），再逐个 `_atomic_raw` 写新文件；全部成功后删除 marker 并 `fsync_dir(self.root)`。**提交点 = marker 删除并 fsync 目录**。
- `_recover_batch_transaction_locked()` 按 marker 逆序把每个 Unit 恢复到旧内容（相同则跳过），删除 marker 并 fsync；损坏/非法 marker 走隔离并记录 `corrupt_transactions`（沿用子 Unit marker 的隔离范式）。
- `_locked()` 入口调用恢复；`load()`/`list()` 若发现 marker 存在则先经 `_locked()` 触发恢复；`_cas_many`、`reopen_many`、`resume_many` 全部改走 `_commit_batch_locked`。
- 实测同一探针：子进程被杀后 `marker` 存在；`list()` 后 `a=(rev=0, running)`、`b=(rev=0, running)`、marker 消失，全旧状态一致。
- **边界**：如果进程在全部文件写完后、marker 删除前被杀，恢复会回滚整批到旧状态（原子性满足“全进或全不进”，但未到达提交点的批次不保留新值）。A2 原表述“已完成的批次不被回滚”需按“提交点”重新定义；本次矩阵已修正。补丁不改变成功路径的返回值与 rev 语义。

### 3.2 子 Unit 事务创建（L4）——已有正确范式

`store/quad_children.py:200` `_persist_children_locked` 先写 `.children-transaction.json`（含 parent_id/child_ids），再写子 Unit 文件，再更新父 `children_ids`；异常时 `_recover_children_transaction_locked()` 清理孤儿目录；正常结束才删 marker。`store/quad.py:177` 的恢复函数在 `list()`/`create_children()` 中调用，且对损坏 marker 会隔离，不会砖死整树。本次补丁的 `_recover_batch_transaction_locked` 即对齐该范式。

### 3.3 Topic 账本与事件账（L5/L6/L7/L8）

- `store/topic.py:348` `_locked`：锁文件是目标文件旁的独立 `.lock`（避免 replace 换 inode 导致锁失效），`flock` 串行读改写；`:321` `_read_strict` 对坏 JSON/非 dict/读不了抛 `CorruptStoreError` 并保留隔离副本（fail-closed）。`:387` `_atomic` 为 tmp+fsync+replace+fsync_dir。现有单测 `tests/unit/test_v269_reliability.py` 覆盖损坏 meta 抛错、不覆盖写、无变化不重写等。
- `store/topic.py:823` `append_event`：`p.parent.mkdir` 后 `open(p,"a")` 直接 `write(json.dumps(row)+"\n")`，**无 flock、无 flush、无 fsync**；捕获 `OSError` 只打印 stderr 不抛（注释设计为推进器不因盘红停步）。之后 `event_envelope.dual_write` 会写 sidecar（有 lock+fsync），但 legacy `events.jsonl` 是权威源且未同步；sidecar 失败只留痕。掉电可能丢失最后的事件行；多进程并发依赖 O_APPEND 的原子追加假设（本机 POSIX 单次小 write 通常原子，但无锁不保证跨平台/大行）。
- `store/quad_contracts.py:17` `append_event`：文件锁 + `flush` + `os.fsync`，与 Unit 级事件一致；因此 L7/L8 的不一致确实存在，但只指向 Topic 级 `append_event`，不指向 transcripts（`transcripts.py:327`/`:357` 已有锁+fsync，原矩阵需修正）。

### 3.4 delivery outbox：租约、fencing、幂等、重试（L9/L10）

**代码事实**：
- `store/delivery_outbox.py:121` `_atomic`：经 `jsonio.atomic_json` 原子写+目录 fsync；`:535` `_update` 用行级 `.lock` + flock 串行读改写，行损坏 fail-closed 拒绝迁移。
- `:555` `claim`：只接管 `queued`（尊重 `next_attempt_ts`，`force=True` 例外）与租约过期的 `sending`；claim 即 `attempts += 1`；接管过期 `sending` 时设置 `duplicate_risk=True`、`recovered_claims++`、`duplicate_notice`、`last_recovery_at`；`attempts >= max_attempts` 直接转 `dead`；每次 claim 生成新 `token=uuid4().hex` 和 `until_ts=now+max(5,ttl_s)`。
- `:621` `_lease_ok`：要求 token 非空、`hmac.compare_digest` 相等且 `until_ts >= time.time()`；`_mark_delivered`/`_mark_attempt`/`release_claim` 等都在 `_update` 行锁内检查，旧 token 不能回写（fencing by generation token）。
- `:515` `due`：扫描 queued 到期与 sending 租约过期行；`_mark_attempt` 用 `min(3600, 60 * 2^(attempts-1))` 退避并在达上限转 dead。
- `flow/delivery_dispatch.py:361` `finalize_topic`：`_finalize_lock` 串行收口；异常时 `_mark_pending` 写 pending 标记，成功后清除；`:580` `retry_pending_finalize` 扫描并重试。`_enqueue_delivery_rows` 用 `OUTBOX.enqueue` + `idempotency_key` 去重，并写 `delivery-finalized.json` 标记。

**与外部模式对照**：
- 结构符合 S8 transactional outbox：先持久化 outbox 行再投递；重复投递用 `duplicate_risk` + 外部按 id 幂等去重（S9）。
- 租约 token 是每次 claim 的随机值，不是 Kleppmann S11 的单调递增数字，但对“同一行只认可当前 claim”的场景等价于 generation fencing：只要旧 holder 持有旧 token，新 holder claim 后 token 变化，旧回写被拒。局限是过期判定依赖 wall clock（S11 明确提醒时间/超时不是正确性基础）。
- 退避是确定性的 capped exponential，没有 jitter（S10 建议对重试加 jitter 避免同步风暴）；对单机单行队列影响较小，但多 Topic/多 worker 同时失败时值得改进。

**未做**：没有在本次运行真实外部 sink 的网络超时/重复回调；`test_v269_reliability.py`、`test_delivery_outbox.py`、`test_delivery_dispatch.py` 已做本地状态机/退避/幂等测试（见 VERIFY）。

### 3.5 预算预留租约（L11）

`store/quad_common.py:45` `RESERVATION_TTL_S = 2 * 3600.0`；`:50` `_pid_alive` 对非 POSIX、坏 pid、自身 pid 返回 True（保守）；`:70` `_reservation_expired`：`created_at > 0 and now_ts - created_at > TTL` 或 `not _pid_alive(owner_pid)`。`quad_budget.py` 在 reserve 时把 `created_at=time.time()`；回收/结算也是 `time.time()`。风险：
- 系统时钟回拨/跳跃（NTP）会让 `now_ts - created_at` 变小或变大，可能导致提前回收或长期不回收；
- PID 复用：owner 死后 PID 被新进程复用，`os.kill(pid, 0)` 返回存活 → 只能等 2h TTL（不会误杀活 owner，但延迟回收）；
- `_pid_alive` 在非 POSIX 全返回 True，只靠 TTL（Windows 可移植性上的保守选择）。
本次只读码，未注入系统时钟/PID 复用（原矩阵 B7 的“回拨风险为推测”保留）。

### 3.6 工作区锁、worktree 与 git 合并（L12/L13）

- `flow/workspace.py:210` `project_write_lock`：`paths=None` 走进程内 `_rw_lock(ws).write()` + topic 级 `.quad-gate.lock` 独占 flock；给定 paths 时走 `.read()` + gate 共享 flock + `.quad-locks/<sha256(rel)>.lock` 逐路径 flock + 进程内 `_path_lock`。`paths` 为空集的行为需调用方保证（若传入 `[]`，只持有读锁与 gate 共享锁，不锁具体路径——本次不展开为缺陷，仅记录）。
- `:272` `commit_lock`：`.quad-commit.lock` + 进程内 `__commit__` 锁串行 git index/commit。
- `:300` `repo_lock`：`<ws>/.git/pipeline.lock` flock，要求 `.git` 存在，串行 `make_worktree` 与 `merge`。注释记录了实测 20/20 撞 `.git/index.lock` 的问题，因此引入串行锁。
- `:537` `make_worktree`：检查 git 返回值、`worktree add -q -B pipe/<topic>/<tid>`；分支已存在时以分支自身为起点保留历史；失败时对损坏/半初始化仓库 `git init` 后重试一次；最后 `merge-base` 检查无基线则 fail-closed。
- `:963` `commit_paths`：只提交写集路径，检查冻结区；`:985` `merge`：`repo_lock` 内先 `diff --name-only HEAD...br` 检查冻结区，合并冲突失败并 `merge --abort`；`:1272` `merge_isolated_branch` 为隔离分支合并路径。
- `flock` 崩溃自动释放是优点；但本仓没有跨进程 epoch/fencing 检查，如果锁文件被外部删除重建（新 inode），旧 fd 仍锁旧 inode，可能出现两个进程同时认为持有锁；或第三方工具直接改写 workspace。这个是“本地单机 + 可信合作方”假设，不是分布式共识锁。原矩阵 C6 “SIGSTOP 后仍可写”应改为上述准确表述。

### 3.7 Unit 状态机与三轴不变量（L14）

- `contracts/unit.py:37` `ALLOWED_TRANSITIONS`：9 态枚举；`COMPLETED`/`FAILED` 终态无出边；`validate_state`（`:82`）检查 R1–R7（枚举域、终态⇒done、done⇒终态或 retired、干预态⇒blocked、retired⇒done、running⇒非终态且 control∈{running,replanning}、replanning 不在终态）；`audit_unit_states`（`:148`）只报告不改旧记录。
- `store/quad.py::transition`（`:261`）校验 `can_transition`、CAS rev、终态写 `schedule_state=done`、`blocked_by=[]`；`complete_unit`（`:310`）要求 `MACRO_PLANNING` 且 control running 且无 pause_id；`update`（`:228`）对终态封锁 `schedule_state=ready` 与结构字段。
- 结论：状态机的语法/不变量较稳，是可靠注入断言的地基；但原矩阵 E1–E3 的“已验证”编号不存在，本次以现有 `test_quad_unit.py`/`test_quad_escalation.py` 与代码审阅为准。

### 3.8 交付收集与关单（E5/E6/E7）

- `flow/deliverables.py:857` `collect` 收集 quad units/report/verify，`finalize`（`:690`）中 `RESULT.md` → `_prune`（`:727`）→ `README` → `MANIFEST`（`:729`）→ `rebuild_index`。各文件自身用 `atomic_text` 原子写，但**目录级不是事务**：prune 先删旧文件、manifest 最后写，中间崩溃会出现清单与文件不一致；`index.json`/`INDEX.md` 在最后重建，崩溃后索引可能滞后（`load_all` 以 manifest 为准，影响相对小）。
- `flow/quad_schedule.py:38-70` 终态投影后同拍调用 `finalize_topic`；如果进程在 `set_phase(closed)` 后、finalize 完成前被杀，不会走 `except`，`_mark_pending` 不会写；下一拍 `_project_topic` 对终态直接 return，`retry_pending_finalize` 无 pending 文件可扫。原矩阵 E6 的“崩溃在 finalize_topic 与 enqueue 之间 → 回执不丢（重跑能补）”**只对异常路径成立，对进程崩溃不成立**，需要持久 pending 标记提前到工作开始前，或对终态缺收口状态做启动对账。
- `store/quad_children.py:299-300` 先提交 children 再 merge LCA contracts；崩在两者之间会留下“子 Unit 已存在但 LCA 契约缺失”（原 E7 推测成立；需要把契约写入纳入同一事务或可重放的后续恢复）。

---

## 4. 代码原型（changes.patch）说明

- 改动范围：仅 `src/agent_stack/store/quad.py`（+136/-33），不新增文件，不改测试/配置/冻结区之外的评判逻辑；因 `store/**` 属冻结区，本原型仅作为人审 patch，**未提交、未部署、未在主工作区应用**。
- 核心机制：
  1. `_prepare_batch_entry(fresh)`：统一生成与 `_atomic` 相同格式（`SERDE.stamp_record` + `json.dumps(... sort_keys=True, indent=2)`）的字节，并记录旧文件内容（不存在为 None）。
  2. `_commit_batch_locked(prepared)`：先用 `jsonio.atomic_text` 原子写 `.batch-transaction.json`（`version: 1`，entries 含 `unit_id` + base64 旧内容）；再逐文件 `_atomic_raw(new)`；全部成功后删除 marker 并 `fsync_dir(self.root)`。若中间抛异常，立即调用恢复逻辑；恢复失败保留 marker 并抛 `RuntimeError`。
  3. `_recover_batch_transaction_locked()`：在 `_locked()` 入口执行（`load()`/`list()` 检测到 marker 时也会先拿锁触发）；逐项核对当前字节与旧字节，不同才 `_atomic_raw(old)` 或删除，最后 unlink marker + fsync 目录。损坏 marker 隔离到 `.batch-transaction.corrupt.<ms>-<pid>.json` 并记入 `corrupt_transactions`。
  4. `reopen_many` / `resume_many` 与 `_cas_many` 全部改为先预构造、再 `_commit_batch_locked(prepared)`；不再在循环里直接 `_write`。
- 兼容性验证（详见 VERIFY）：
  - 独立副本 `py_compile` 通过；`tests/test-architecture.py` 50 通过/0 失败；`scripts/lint.py` 415 文件通过；
  - `tests/unit/test_quad_unit.py` 92 通过；`test_quad_intervention.py` 47 通过；`test_quad_escalation.py` 45 通过；
  - 既有 `test_cas_many_rolls_back_on_mid_batch_write_failure` 在补丁后通过（本次将 marker 写移到 `atomic_text`，避免打乱 `_atomic_raw` 注入计数；恢复时跳过内容相同的文件，保持原测试期望的 3 次 `_atomic_raw` 调用语义）；
  - 新故障探针：基线半提交，补丁后全旧 + marker 清理。

---

## 5. 优先级建议（按“不变量破坏严重度 × 改动成本”）

| 序 | 问题 | 影响 | 建议动作 | 验证方式 |
|---|---|---|---|---|
| P0-1 | 批量 Unit 更新半提交（L2/L3） | 树级 rev/epoch 不一致，后续 CAS 全冲突或错误恢复 | 采用 [changes.patch](changes.patch) 的 marker + 幂等回滚；若认为事务日志 I/O 成本高，至少把 `_cas_many`/`reopen_many`/`resume_many` 统一到一个事务提交函数，并补 kill-9 子进程回归 | 独立进程 kill-9 注入 + `list()`/`load()` 断言全旧；现有单测全绿 |
| P0-2 | finalize/crash 与交付目录窗口（E5/E6） | 终态 Topic 无交付包/回执；旧 manifest 指向被 prune 的文件 | 在 `_project_topic` 设置终态前或 `finalize_topic` 开始前先写 pending 标记；`finalize` 改为“新目录 staging 完成后原子切换”或至少 manifest 先写新版本/旧文件延迟删除；启动时扫描 closed 且缺 manifest 的 Topic | 注入 kill 在 set_phase 后、prune 后、manifest 前；启动对账恢复 |
| P1-1 | Topic `append_event` 无 fsync/锁（L7） | 掉电丢事件、并发追加/大行依赖隐含假设 | 对齐 `quad_contracts.append_event`：文件锁 + `flush` + `os.fsync`；必要时与 sidecar 双写顺序明确 | 注入写失败/并发追加；检查 fsync 调用 |
| P1-2 | 预留租约 wall clock（L11） | 时钟回拨提前回收在飞预算；PID 复用延迟回收 | 记录单调时钟/启动 ID（pid+start time）或仅用 `time.monotonic` 做进程内 TTL + 外部持久时间二次确认；文档注明时钟假设 | 单测注入时间函数（可用 fake clock） |
| P1-3 | 契约提交与 children 创建分开（E7） | 子 Unit 已存在但 LCA contracts 缺失 | 把 `_merge_lca_contracts` 纳入 children 事务 marker 的完成条件，或在恢复时检测缺失并重放 | kill between writes + 恢复后契约存在 |
| P2-1 | outbox 租约/退避 wall clock、缺 jitter | 时钟异常影响租约；多 worker 同步重试 | 记录 `time.monotonic` 辅助或至少检测大跳变；退避加 jitter（AWS S10） | 现有 outbox 状态机测试扩展 fake time |
| P2-2 | workspace 锁缺 fencing / 文档化边界 | 第三方/锁文件替换下互斥失效 | 明确“仅单机可信进程”假设；锁文件放稳定目录、避免删除；若要跨机引入 fencing token | 文档/负向测试覆盖锁文件被替换 |
| P2-3 | 测试与文档声明不一致 | 原矩阵引用不存在的测试和断言 ID | 已在本目录修正；后续把 `verify_fault_injection.py` 纳入候选回归并删除虚构编号 | 人工审阅 + 仓库 grep 0 命中旧文件名 |

---

## 6. 对既有 FAULT_MATRIX.md 的审阅记录

本次保留原有 A–F 矩阵与 L1–L15 目录结构，但在 [FAULT_MATRIX.md](FAULT_MATRIX.md) 中做了以下修正（不伪造验证结果）：

1. 基线由 `main @ f778345...` 更新为当前 `7b7eeaf353de9e1fd7e05f99fdd1854f8ba45596`；workspace.py 行号从旧值更新（`project_write_lock:210`、`commit_lock:272`、`repo_lock:300`、`make_worktree:537`、`commit_paths:963`、`merge:985`）。
2. 删除/纠正不存在的验证引用：仓库无 `test_fault_injection_reliability.py`，`A1.2`/`B1.1`/`D3.1`/`E1.1`/`G1.2` 等编号无对应测试；原“✅ 已验证”改为本次实际做到的“本次复现 / 现有单测 / 读码确认 / 未验证”。
3. 修正 L8：`store/transcripts.py` 当前已有 `os.O_APPEND + flock + fsync`（`:327`/`:357`），不是“无 fsync”；真正无 fsync 的是 Topic 级 `store/topic.py::append_event`（`:823`）。
4. 修正 L13/E4 行号：E4 `_waiting_children` 当前在 `flow/quad_runner.py:5345`，不是 :5285。
5. 修正 C6 表述：本地 `flock` 无租约过期，SIGSTOP 不会让其他进程拿到同一把锁；风险改为锁文件替换/第三方写者/跨机。
6. 修正 E5/E6/E7：记录交付 prune/manifest 窗口、finalize kill 不写 pending、LCA contract 与 children 非同一事务；均明确“读码确认、未单独端到端注入”。
7. 所有 Markdown 相对链接指向本目录真实文件：[REPORT.md](REPORT.md)、[SOURCES.md](SOURCES.md)、[VERIFY.md](VERIFY.md)、[changes.patch](changes.patch)、[verify_fault_injection.py](verify_fault_injection.py)。

---

## 7. 未验证项与适用边界

1. **真实掉电/磁盘控制器缓存/fsync 硬件故障**：本机不可注入；只通过代码审阅、子进程 kill -9、异常回滚与现有单测覆盖，不能代表真实掉电语义（参见 S3–S6：fsync 可能被硬件/文件系统虚报或返回 EIO/ENOSPC）。
2. **系统时钟回拨/跳跃、PID 复用**：未修改系统时钟，也未伪造 PID 复用；仅有读码分析。
3. **`reopen_many` / `resume_many` 的独立 kill-9 注入**：补丁让它们复用同一 `_commit_batch_locked`，但本次 kill-9 探针只直接打了 `_cas_many`；现有 `test_crash_after_reopen_cas_is_recoverable` 等测的是异常重试路径，不是进程被强杀的半写窗口，需后续补测。
4. **`deliverables.collect` 崩溃、LCA 契约崩溃、outbox 与外部 sink 真网络故障**：未做端到端注入；结论基于代码顺序分析。
5. **Windows 锁语义**：本机 macOS；`FILELOCK` 在 Windows 的行为与 POSIX flock 不同，未跨平台实跑。
6. **混沌工程生产实验**：按任务约束不做生产注入；仅在 `/tmp` 副本与临时目录最小爆炸半径内实验（符合 S12 的 blast radius 原则）。
7. **第三方来源时效**：所有来源 URL/摘要采集于 2026-12-29；文档可能更新，引用结论以当日抓取内容为准。
