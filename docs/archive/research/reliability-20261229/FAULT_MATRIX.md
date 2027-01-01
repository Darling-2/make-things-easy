# 故障注入矩阵 —— 可靠性 / 故障注入 / 崩溃恢复

> 方向：reliability　｜　日期：2026-12-29　｜　审计基线：`main` @ `7b7eeaf353de9e1fd7e05f99fdd1854f8ba45596`
> 本文件是**设计交付物与审阅后的故障矩阵**，不是完整结论报告；结论与差距见 [REPORT.md](REPORT.md)，外部来源见 [SOURCES.md](SOURCES.md)，实跑证据见 [VERIFY.md](VERIFY.md)，代码原型见 [changes.patch](changes.patch)，本次故障探针见 [verify_fault_injection.py](verify_fault_injection.py)。

> **审阅说明（2026-12-29，接续原外部调研草稿）**
> 1. 原稿基线为 `f778345`，且引用不存在的 `test_fault_injection_reliability.py` 与 `A1.2/B1.1/D3.1/E1.1/G1.2` 等判定编号；本次按当前 HEAD 复核，把这些无法核验的“已验证”改为真实证据等级（本次实跑／现有单测／读码确认／未验证）。
> 2. `flow/workspace.py` 行号因当前 HEAD 改动整体后移：`project_write_lock:210`、`commit_lock:272`、`repo_lock:300`、`make_worktree:537`、`commit_paths:963`、`merge:985`。
> 3. L8 修正：`store/transcripts.py:327/_append_transcript` 当前已有 `os.O_APPEND + 文件锁 + fsync(:357)`，不存在“无 fsync”问题；真正缺口仅 Topic 级 `store/topic.py:823::append_event`。
> 4. 修正 C6、E6 的原判断（见对应行）；所有相对链接均指向同目录真实文件。

## 0. 这张表怎么读

**列含义**

| 列 | 含义 |
|---|---|
| 注入点 | 故障被注入的位置（落盘点 + file:line） |
| 注入方式 | 怎么把故障放进去（可复现的具体手法） |
| 期望不变量 | 注入之后**必须仍然成立**的那句话（不是“没抛异常”） |
| 基线行为 | 以当前 `main` 为准，这条不变量**成立 / 不成立 / 有窗口** |
| 判定 | 本次实际证据位置（脚本/单测/读码） |
| 状态 | ✅ 已实跑／现有测试 ／ ⚠️ 读码或共享机制未单独注入 ／ ❓ 推测未验证 |

**为什么用不变量，不用“没崩”**：本仓库三条不变量（生产与判断分离／程序负责落权／失败不是成功）都是**状态**命题，不是过程命题。`store/quad.py:418` 的 `_cas_many` 注释写着“全成功或全不变”，但原实现只对 Python 异常成立——A1 就是进程强杀导致半提交闭包的实证。

**符号约定**：本文件所有 file:line 指向**未打补丁的当前基线** `7b7eeaf...`；本次原型 patch 后的行号见 [changes.patch](changes.patch) 的 diff 上下文。

## 1. 注入点目录（按落盘点）

| # | 落盘点 | file:line | 写形态 | 已有保护 | 缺口 / 审阅结论 |
|---|---|---|---|---|---|
| L1 | Unit 记录 | `src/agent_stack/store/quad.py:99` `_atomic_raw` | tmp → fsync → `os.replace` → `fsync_dir` | 单文件原子 | 单文件本身安全；**批量**写入没有跨文件原子性 |
| L2 | 批量 CAS | `src/agent_stack/store/quad.py:418` `_cas_many` | 逐文件原子写 + `except` 内补偿回滚 | 异常路径可回滚 | **进程死亡（kill -9／掉电）不走 `except`** → 半提交闭包留在盘上（本次已复现） |
| L3 | 受控重开 / 恢复 | `src/agent_stack/store/quad.py:330` `reopen_many`、`:374` `resume_many` | 逐文件 `_write`（内部 `_atomic`） | 单个文件原子；重跑有 rev/epoch 幂等跳过 | 与 L2 同类：批量写无恢复凭据；补丁已共用同一事务提交（未单独 kill 注入） |
| L4 | 子 Unit 创建 | `src/agent_stack/store/quad_children.py:200` `_persist_children_locked` + `src/agent_stack/store/quad.py:177` `_recover_children_transaction_locked` | 事务 marker `.children-transaction.json` → 建子 → 写父 → 删 marker | **有 marker + 恢复** | 仓内已有的正确范式；但 LCA contracts 合并发生在 marker 删除之后（见 E7） |
| L5 | Topic 元账 | `src/agent_stack/store/topic.py:348` `_locked` / `:387` `_atomic` | flock（独立锁文件）+ 原子写 | 多进程读改写串行 | ✅ 读码 + 现有损坏/重写单测通过 |
| L6 | Topic 坏账读 | `src/agent_stack/store/topic.py:321` `_read_strict` | 存在但读不了／坏 JSON → `CorruptStoreError` + 隔离副本 | fail-closed | ✅ 读码 + `test_v269_reliability.py` 通过 |
| L7 | **Topic 事件账** | `src/agent_stack/store/topic.py:823` `append_event` | `open(p, "a")` 单次 write | **无 fsync、无文件锁** | 掉电可能丢行；与 Unit 级事件（`store/quad_contracts.py:17`，fsync `:26`）及 transcripts 口径不一致；sidecar `event_envelope.py:133-156` 有锁+fsync 但非权威源 |
| L8 | 会话转录 | `src/agent_stack/store/transcripts.py:327` `_append_transcript`（fsync `:357`） | O_APPEND + flock + fsync | **已有 fsync（本次纠正原稿）** | 原稿“无 fsync”过时；本次读码确认已有持久化 |
| L9 | 回执箱行 | `src/agent_stack/store/delivery_outbox.py:535` `_update` | 行级 flock + 原子写 | 多进程改同一行串行；坏行 fail-closed | ✅ 现有单测 |
| L10 | 回执发送租约 | `src/agent_stack/store/delivery_outbox.py:555` `claim`、`:621` `_lease_ok` | 租约 + 每次 claim 新 token + `hmac.compare_digest` | 过期可接管、`duplicate_risk` 标记、`attempts` 预增、达成上限转 dead | ✅ 现有单测；token 为随机 generation token（等价单行 fencing），但租约/退避用 wall clock 且退避无 jitter |
| L11 | 预算预留租约 | `src/agent_stack/store/quad_common.py:70` `_reservation_expired`、`:50` `_pid_alive`、`:45` TTL=2h | TTL 2h + owner pid 判活 | 死进程可回收 | ⚠️ 用 `time.time()` 判 TTL（时钟回拨/跳跃风险，见 B7）；PID 复用只延迟回收，不误杀活 owner |
| L12 | 工作区锁 | `src/agent_stack/flow/workspace.py:210` `project_write_lock`、`:272` `commit_lock`、`:300` `repo_lock` | 本地 `flock`（内核级互斥）+ 进程内锁 | 持锁者崩溃自动释放 | ⚠️ 本地锁不是租约锁：SIGSTOP 不会让他人接管；风险是锁文件被替换/绕过锁的第三方写者/跨机语义（见 C6） |
| L13 | worktree / 合并 | `src/agent_stack/flow/workspace.py:537` `make_worktree`、`:963` `commit_paths`、`:985` `merge`、`:1272` `merge_isolated_branch` | 串行锁 + git 返回值判读 | 孤儿注册自愈、冲突 abort、冻结区检查 | ✅ 读码 + `tests/test-worktree-roots.py` 19 项通过 |
| L14 | 状态机不变量 | `src/agent_stack/contracts/unit.py:37` `ALLOWED_TRANSITIONS`、`:82` `validate_state`、`:148` `audit_unit_states` | 数据化迁移表 + 三轴矩阵 | 非法转移在 store 层被拒 | ✅ 读码 + 单测；是做故障注入断言的现成地基 |
| L15 | 通用原子写 | `src/agent_stack/store/jsonio.py:29` `atomic_text` | tmp → fsync → replace → `fsync_dir` | 单一实现收口 | ✅（原型 marker 复用此实现） |

## 2. 主矩阵

### A. 崩溃一致性（进程在写的半途消失）

| # | 注入点 | 注入方式 | 期望不变量 | 基线行为 | 判定 | 状态 |
|---|---|---|---|---|---|---|
| A1 | L2 `_cas_many` | 子进程在写完第 1 个 `unit.json` 后 `os._exit(9)`（等价 SIGKILL）；父进程随后 `list()` | 批量 CAS **要么全进要么全不进**（所有 Unit 的 rev 同进同退） | ❌ **不成立**：基线实测 `a=(rev=1, paused)`、`b=(rev=0, running)`，无 marker 可恢复；补丁后恢复为 `a=0,b=0` 全旧 | [verify_fault_injection.py](verify_fault_injection.py) + [VERIFY.md](VERIFY.md) §3 | ✅ 本次实跑（基线红／补丁绿） |
| A2 | L2 `_cas_many` | 杀在**最后一个**文件写完之后、marker 删除前 | 原子性满足“全进或全不进”；**提交点（marker 删除+目录 fsync）之后**不被回滚 | 基线无日志可回滚，恰好保留全量新值；补丁语义：提交点前被杀会回滚整批到旧状态（未到达提交点不保留新值），提交点后保持新值 | [REPORT.md](REPORT.md) §4；原型读码，未单独注入该时点 | ⚠️ 语义已澄清，未实跑 |
| A3 | L2 `_cas_many` | 写第 2 个文件时抛 `OSError`（磁盘满/权限） | `except` 补偿回滚把已写文件退回旧内容 | ✅ 现有回归 `test_cas_many_rolls_back_on_mid_batch_write_failure` 在补丁副本通过（主基线同一测试存在） | `tests/unit/test_quad_unit.py` | ✅ 现有单测 + 补丁副本实跑 |
| A4 | L3 `reopen_many` / `resume_many` | 同 A1 的手法（写完一个 Unit 后强杀） | 受控重开/恢复也是全成功或全不变 | ❌ 基线读码同类风险：逐文件 `_write`、无恢复凭据；补丁已改为共享 `_commit_batch_locked`（marker+幂等回滚） | 读码 + 补丁共享机制；`test_quad_escalation.py` 45 项通过（异常恢复非强杀） | ⚠️ 原型已接共享提交，未单独 kill 注入 |
| A5 | L4 子 Unit 创建 | 建子写完一半时杀进程 | 磁盘子目录与父记录**一一对应**，无孤儿 Unit | ✅ 读码：marker + `_recover_children_transaction_locked()`；现有事务恢复路径有测试覆盖（未单独强杀复验） | `store/quad_children.py:200`、`store/quad.py:177` | ⚠️ 读码确认 |
| A6 | L5 Topic 元账 | 写 `meta.json` 途中杀进程 | 元账要么旧版要么新版，不出现半截 JSON | ✅ 读码：独立锁文件 + `_atomic`（tmp+fsync+replace+fsync_dir）；`test_v269_reliability.py` 通过 | `store/topic.py:348,387` | ⚠️ 读码 + 单测（未强杀注入） |
| A7 | L7 事件账 | 追加行途中杀进程 / 掉电 | 事件账不出现半行；已“写成功”的事件不丢 | ⚠️ 追加写无 fsync：单次 write 通常不截断，但**掉电可丢已写入的行**；与 transcripts/quad_contracts 口径不一致 | `store/topic.py:823` 读码 | ❓ 读码推测（掉电不可在本机安全注入） |

### B. 文件级损坏

| # | 注入点 | 注入方式 | 期望不变量 | 基线行为 | 判定 | 状态 |
|---|---|---|---|---|---|---|
| B1 | L1 `unit.json` | 截断到一半 | 读时 **fail-closed 抛错**，不静默当空账 | ✅ 读码：`_read` 经 SERDE 抛错；`test_swarm_serde_store.py` 28 项通过 | `tests/unit/test_swarm_serde_store.py` | ✅ 现有单测 + 读码 |
| B2 | L1 `unit.json` | 同上 | 一个坏叶子**不砖死整棵树**，且留 `corrupt_units` 隔离清单 | ✅ 现有单测通过（含“坏 unit 隔离进 corrupt_units 不砖全树”） | 同上 | ✅ 现有单测 |
| B3 | L5 `meta.json` | 写坏 JSON | 抛 `CorruptStoreError` + 留 `.corrupt-*` 隔离副本，原件不动 | ✅ 现有 `test_v269_reliability.py` 20 项通过 | `tests/unit/test_v269_reliability.py` | ✅ 现有单测 |
| B4 | L1/L5 | 残留 `*.tmp`（写一半被杀） | 残留临时文件不被当成账本 | ✅ 读码：glob 只认 `unit.json`/目标文件名，临时文件不在读取集合 | `store/quad.py`、`store/jsonio.py` | ⚠️ 读码确认（未单独注入） |
| B5 | L1 `unit.json` | `chmod 000` | 权限错误不被当成“文件不存在” | ✅ 读码：`path.exists()` 后 `read_bytes()` 抛 `PermissionError`，由调用方隔离/抛错 | `store/quad.py:190` 附近 | ⚠️ 读码确认 |
| B6 | L1 `unit.json` | 半写 + 坏 JSON 组合 | 同一 Unit 连续两次损坏仍不砖树 | 推论自 B1/B2，未单独构造 | — | ❓ 未验证 |
| B7 | L11 预留租约 | owner 死 / TTL 超时 / 系统时钟回拨 | 死进程预留可回收；活 owner 不被误杀 | ✅ 读码：`_pid_alive` + TTL 逻辑；⚠️ `created_at/now` 均 `time.time()`，回拨可能提前回收在飞预留，前跳可能延迟回收；PID 复用只延迟回收 | `store/quad_common.py:45,50,70`、`store/quad_budget.py:378,415` | ⚠️ 读码（时钟回拨未注入） |

### C. 重复投递 / 重复回调

| # | 注入点 | 注入方式 | 期望不变量 | 基线行为 | 判定 | 状态 |
|---|---|---|---|---|---|---|
| C1 | L9/L10 | 同一 `topic+request_id+outcome` 重复 enqueue | 只产生一行、同一 id；重复入队不改摘要 | ✅ 现有 `test_delivery_outbox.py` 通过（全部通过） | `tests/unit/test_delivery_outbox.py` | ✅ 现有单测 |
| C2 | L10 | 发送中进程死、租约过期 | 过期 `sending` 行可被接管，并标 `duplicate_risk`/`recovered_claims`，`attempts` 增长 | ✅ 现有 outbox/dispatch 单测通过；`claim` 读码确认 | `store/delivery_outbox.py:555`、现有单测 | ✅ 现有单测 + 读码 |
| C3 | L10 | 用过期 token 回写 | 旧持有者不能把行标成已投递（fencing） | ✅ 读码：`_lease_ok` 校验 token 相等且未过期；现有 `test_v269_reliability.py` 执行租约回收使旧 token 失效通过 | `store/delivery_outbox.py:621`、`tests/unit/test_v269_reliability.py` | ✅ 现有单测 + 读码 |
| C4 | L10 | 同一行投递两次 | 已投递的行不会被二次投递 | ✅ 现有 `test_delivery_outbox.py`/`test_delivery_dispatch.py` 通过 | 现有单测 | ✅ 现有单测 |
| C5 | L10 | 毒行反复崩溃 | `attempts` 达上限转 `dead`，不再热重试永生 | ✅ 现有单测通过；`claim` 预增 attempts 且达上限直接 dead | `store/delivery_outbox.py:555`、现有单测 | ✅ 现有单测 + 读码 |
| C6 | L12 flock | 旧持有者被 SIGSTOP 后继续写 | （修正）单机 flock 下 `SIGSTOP` 不会让他人取得同一锁；真正要防的是锁文件被替换/绕过锁的写者 | ✅ 读码纠正：fd 持有期间锁不自动过期，不存在 lease 过期接管窗口；原“旧持有者复活后仍可写”不适用于本地 flock。若锁文件被删除重建（新 inode）或第三方直接写文件，互斥失效（缺 fencing） | `flow/workspace.py:210,272,300` | ⚠️ 读码纠正（非原稿“已验证失败”） |

### D. 并发写

| # | 注入点 | 注入方式 | 期望不变量 | 基线行为 | 判定 | 状态 |
|---|---|---|---|---|---|---|
| D1 | L1/L5 | 两进程并发 CAS 同一 Unit | 恰好一个赢家，另一个报 CAS 冲突，不静默覆盖 | ✅ 现有 `test_quad_unit.py` 在补丁副本 92 项通过（含 stale revision 测试）；主基线同一测试存在 | `tests/unit/test_quad_unit.py` | ✅ 现有单测（补丁副本） |
| D2 | L4 | 两进程并发建子 Unit | 磁盘子目录与父记录一一对应，无孤儿、无重复 | 读码：`_locked` + marker + 父记录校验，理论成立；未做多进程并发注入 | `store/quad_children.py:200` | ⚠️ 读码确认 |
| D3 | L7 事件账 | 三进程并发追加 | 每行都是完整 JSON，不出现半行/串行 | 读码：无文件锁，依赖 `O_APPEND` 单次 write 的原子性；跨平台/大行不保证；掉电丢行见 A7 | `store/topic.py:823` | ⚠️ 读码确认（未并发注入） |
| D4 | L2 | 两进程并发跑批量 CAS | 第二个必须 CAS 冲突，不得静默覆盖先者闭包 | `_locked` 内校验 rev，理论成立；未注入 | — | ❓ 读码推测 |
| D5 | L5 | 同 Topic / 跨 Topic 并发 | 不同 Topic 的工作区与锁目录互不影响 | 读码：workspace 锁目录按 topic 分；未实测 | `flow/workspace.py` | ❓ 读码推测 |

### E. 不变量与“失败不是成功”

| # | 注入点 | 注入方式 | 期望不变量 | 基线行为 | 判定 | 状态 |
|---|---|---|---|---|---|---|
| E1 | L14 | 扫描全树 | 每条 Unit 记录满足 `validate_state()` 三轴合法性 | ✅ 读码 + `test_quad_unit.py` 92 项通过（补丁副本） | `contracts/unit.py:82`、`tests/unit/test_quad_unit.py` | ✅ 现有单测 + 读码 |
| E2 | L1 | 父级在 `WAITING_CHILDREN` 时尝试 `complete_unit` | 不得被判成完成 | ✅ 读码：store 要求 `MACRO_PLANNING` 且 control running；单测覆盖状态机 | `store/quad.py:310`、`contracts/unit.py` | ✅ 读码 + 单测（补丁副本） |
| E3 | L1 | 子 Unit 转 `FAILED` | 失败 Unit 是终态、`schedule_state=done`（不留在就绪队列） | ✅ 读码：transition 对终态写 done；`test_quad_escalation.py` 45 项通过 | `store/quad.py:261`、单测 | ✅ 读码 + 现有单测（补丁副本） |
| E4 | `flow/quad_runner.py:5345` `_waiting_children` | 某子分支失败、兄弟仍活着 | 父级不永久 WAITING：全部子终态后走部分交付/提升路径 | ✅ 读码：`failed` 分支 → `_record_partial_delivery`（`flow/quad_children_flow.py:174`）；未做端到端注入 | 读码 | ⚠️ 读码确认（未端到端注入） |
| E5 | 交付收口 | 崩溃在 `deliverables` 收口写到一半 | 交付目录不出现“有 manifest 无文件”或反之 | ⚠️ **读码发现窗口**：`finalize` 先 `_prune`（`flow/deliverables.py:727`）删旧文件，后写 manifest（`:729`）；单文件各自原子但目录级无事务，prune 后/manifest 前崩溃会留下旧 manifest 指向已删文件 | `flow/deliverables.py:690-735` | ⚠️ 读码确认窗口（未 kill 注入） |
| E6 | 交付收口 | 崩溃在 `finalize_topic` 与 enqueue 之间 | 回执不丢（重跑能补） | ⚠️ **部分成立**：异常路径会 `_mark_pending` 并由 `retry_pending_finalize` 重试；但 kill -9 不走 `except`，不写 pending，且 `_project_topic` 对终态直接 return，下一拍不再调用收口（`quad_schedule.py:38-70`、`delivery_dispatch.py:361,385,580`） | 读码 | ⚠️ 读码确认缺口（未 kill 注入） |
| E7 | 契约协商 | 崩溃在 `create_children` 提交后、`_merge_lca_contracts` 前 | 子 Unit 已存在但 LCA contracts 不得缺失/被消费方早发布 | ⚠️ 读码：`_persist_children_locked` 先删 children marker（`store/quad_children.py:200`），随后 `:300` 才 `_merge_lca_contracts`；中间崩溃留下子 Unit 已入账但 LCA 契约缺失 | `store/quad_children.py:299-300` | ⚠️ 读码确认窗口（未注入） |

### F. git 中断

| # | 注入点 | 注入方式 | 期望不变量 | 基线行为 | 判定 | 状态 |
|---|---|---|---|---|---|---|
| F1 | L13 `merge` | 主线与分支改同一文件 → 冲突 | 判失败（不当作已合上），主线不留 `MERGE_HEAD`，工作区干净 | ✅ 读码 + `tests/test-worktree-roots.py` 19 项通过（覆盖建 worktree/提交/merge） | `flow/workspace.py:985`、`tests/test-worktree-roots.py` | ✅ 现有测试 + 读码 |
| F2 | L13 `make_worktree` | worktree 目录被删，git 注册表还在 | 重建自愈，不永久 rc=128 | ✅ 现有 worktree 测试通过；读码检查 git 返回值/自愈路径 | `flow/workspace.py:537`、`tests/test-worktree-roots.py` | ✅ 现有测试 + 读码 |
| F3 | L13 `merge` | 同一分支合两次 | 幂等，不产生重复提交 | 读码：merge 前检查是否已合并；未单独构造重复 merge | `flow/workspace.py:985` | ⚠️ 读码确认 |
| F4 | L13 `commit_paths` | 残留 `.git/index.lock`（提交中途崩溃） | 判失败，文件内容不丢 | 读码：git 返回非零即失败并传播；`repo_lock` 串行避免自撞 index.lock；未单独注入 | `flow/workspace.py:300,963` | ⚠️ 读码确认 |
| F5 | L13 | 崩溃在 commit 成功、merge 之前 | 重跑能合入（分支尖端保留） | ✅ 读码：`make_worktree` 以现有分支自身为起点保留历史 | `flow/workspace.py:537` | ⚠️ 读码确认（未注入） |

## 3. 与仓库三条不变量的对应

| 仓库不变量（AGENTS.md §1） | 本矩阵直接对应的行 | 覆盖状态 |
|---|---|---|
| 生产与判断分离 | 无直接注入点（本方向不涉及 checker 链路） | 不适用 |
| 程序负责落权（状态转移由控制面执行） | A1–A7、E1–E3、F1–F4：状态转移必须由程序原子落账 | 基线 A1 ❌；补丁原型绿；其余见各行 |
| 失败不是成功 | C2（重投不得静默成功）、E2–E4、F1/F4（git 失败不得判成功） | 现有单测/读码；E4/E5/E6 窗口未端到端注入 |

## 4. 优先级（按“不变量被破坏的严重度 × 改动成本”）

| 序 | 问题 | 影响 | 建议动作 | 改动面 | 冻结区 |
|---|---|---|---|---|---|
| R1 | A1 批量 CAS 半提交闭包 | 树级卡死（后续 `expected_rev` 全对不上） | 加事务 marker + 幂等回滚；**本次原型已实现**（[changes.patch](changes.patch)） | `store/quad.py` | ⚠️ 是（`store/**`） |
| R2 | A4 `reopen_many`/`resume_many` 同类风险 | 受控重开/恢复中途死 → 部分 Unit 重开、部分没有 | 与 R1 共用 `_commit_batch_locked`（**本次原型已接上**）；补独立 kill-9 回归 | `store/quad.py` | ⚠️ 是 |
| R3 | E6/E5 关单与交付收口窗口 | 终态 Topic 无交付/回执；prune 后旧 manifest 指向已删文件 | `finalize_topic` 工作前先持久化 pending；`finalize` 改 staging/延迟删除或清单先落新版本；启动时扫描终态缺交付对账 | `flow/delivery_dispatch.py`、`flow/deliverables.py`、`flow/quad_schedule.py` | 部分（`flow/quad_*.py` 是） |
| R4 | A7/L7 Topic `append_event` 无 fsync/锁 | 掉电丢事件行；并发追加依赖 O_APPEND 隐含假设 | 对齐 `store/quad_contracts.py:17`：文件锁 + `flush+fsync`；注意 transcripts 已有 fsync，无需再改 | `store/topic.py` | ⚠️ 是 |
| R5 | E7 children 提交与 LCA contract 分开 | 子 Unit 已存在但 LCA 契约缺失 | 把 `_merge_lca_contracts` 纳入 children 事务完成条件或恢复时重放 | `store/quad_children.py` | ⚠️ 是 |
| R6 | B7 预留租约 wall clock | 时钟回拨提前回收在飞预算 | 记录单调时钟/启动 ID 或二次确认；文档标注时钟假设；补 fake clock 单测 | `store/quad_common.py`、`store/quad_budget.py` | ⚠️ 是 |
| R7 | C6 workspace 锁边界说明 | 第三方/锁文件替换下互斥失效 | 明确“单机可信进程”假设；锁文件放稳定位置；若跨机需引入单调 fencing token | `flow/workspace.py` | 否/文档 |
| R8 | D2/D3/D4/D5/E4 未注入面 | 并发/端到端恢复缺少自动闸 | 补多进程追加、并发建子、并发批量 CAS、子失败父离开 WAITING 的注入用例 | `tests/unit/` | 否 |

## 5. 明确**不**注入的东西（以及为什么）

| 不注入 | 理由 |
|---|---|
| 真网络分区 | 单机共享内核时钟与文件系统；本次只做本地故障注入，分布式分区结论仅作外部对照（见 [SOURCES.md](SOURCES.md)） |
| 真掉电 / 磁盘满 | 本机不可安全注入；用“子进程 kill -9 + 坏 JSON + monkeypatch OSError(ENOSPC)”近似，真掉电仅读码/文献分析 |
| 系统时钟回拨 | 需要改系统时钟（有宿主风险）；只做读码分析（B7） |
| CRDT / 多副本收敛 | 单写者 + flock 场景不需要；只有多机并发写同一 topic 才需要 |
| Temporal / DBOS 全量引擎 | 本地已有事件日志与状态机，按需做轻量重放/事务 marker 即可，不引入工作流引擎 |
| 模型额度 / 真实 agent 会话 | 与本方向正交且消耗真实额度；全部在 store/flow 纯逻辑层注入 |
| 生产环境混沌实验 | 按任务约束只做最小爆炸半径的 `/tmp` 副本实验；遵循混沌工程原则（外部来源 S12） |
