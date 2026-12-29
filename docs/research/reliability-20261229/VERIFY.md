# VERIFY —— 实际跑过的命令、结果与未验证项

- 日期：2026-12-29
- 环境：macOS 27.3.1（darwin arm64），`conda run -n make-things-easy python` → Python 3.12.16
- 主工作区基线：`main` @ `7b7eeaf353de9e1fd7e05f99fdd1854f8ba45596`
- 主工作区：**全程只读**（未修改源码、测试、`config/`；未 commit/push/切分支/装依赖/用 sudo）；仅在本目录新增交付物（`REPORT.md`、`SOURCES.md`、`VERIFY.md`、`changes.patch`、`verify_fault_injection.py`）并对既有 `FAULT_MATRIX.md` 做审阅修正。
- 代码原型副本：`/tmp/mte-reliability`（`git clone --shared` 自当前 HEAD，应用了 `changes.patch`）
- 对照基线副本：`/tmp/mte-reliability-pristine`（同一 HEAD，**未打补丁**）
- 说明：`changes.patch` 仅修改 `src/agent_stack/store/quad.py`，只存在于本目录，未应用到主工作区。

---

## 1. 主工作区必需闸门（任务要求）

```bash
cd <repo-root>
conda run -n make-things-easy python tests/test-architecture.py
conda run -n make-things-easy python scripts/lint.py
```

| 命令 | 实际结果 |
|---|---|
| `conda run -n make-things-easy python tests/test-architecture.py` | **通过 50 / 失败 0**（`全部通过`）。过程说明：首次运行时 A15 曾因同级 `docs/research/integration-20261229/PROTOCOL_GAP.md:46 → VERIFY.md` 尚未落盘而报 1 项失败（与本方向无关）；对方补齐 `VERIFY.md` 后复跑已全绿。本目录所有相对链接均指向真实文件（见 §5.1）。 |
| `conda run -n make-things-easy python scripts/lint.py` | **通过**：`✓ 静态检查通过（417 个文件）` |

---

## 2. 补丁本身

```bash
$ cd /tmp/mte-reliability-pristine
$ git apply --check <repo-root>/docs/research/reliability-20261229/changes.patch
$ git apply --stat <repo-root>/docs/research/reliability-20261229/changes.patch
 src/agent_stack/store/quad.py |  169 +++++++++++++++++++++++++++++++++--------
 1 file changed, 136 insertions(+), 33 deletions(-)
```

- `git apply --check`：**通过（无输出，退出码 0）**，说明可干净应用到当前 HEAD 基线副本。
- 只改既有文件 `src/agent_stack/store/quad.py`，不新增跟踪文件，不影响 docscheck 跟踪文件计数。
- 主工作区 `git status --short` 中该文件没有改动；只有本目录未跟踪交付物。

---

## 3. 故障注入对照实验（独立副本）

探针文件：[verify_fault_injection.py](verify_fault_injection.py)（从 `/tmp/fault_probe.py` 复制入本目录；同一脚本分别在两个副本执行）。

注入方式：父进程创建临时 TopicStore 与 `root`、子 Unit `a`/`b`（初始 `rev=0, control_state=running`）；子进程 monkeypatch `QuadStore._atomic_raw`，在第 2 次调用（写完 `a`、写 `b` 前）执行 `os._exit(9)`，模拟 SIGKILL；父进程随后调用 `qs.list()`（基线无恢复逻辑，补丁触发 marker 回滚）并读取两 Unit 状态。

### 3.1 未打补丁基线（`/tmp/mte-reliability-pristine`）

```bash
$ cd /tmp/mte-reliability-pristine
$ conda run -n make-things-easy python <repo-root>/docs/research/reliability-20261229/verify_fault_injection.py /tmp/mte-probe-pristine2
initial {'root': (1, 'running'), 'a': (0, 'running'), 'b': (0, 'running')}
child rc 9
marker after crash False
after list() {'root': (1, 'running'), 'a': (1, 'paused'), 'b': (0, 'running')} marker False
after load() {'a': (1, 'paused'), 'b': (0, 'running')}
```

→ **复现半提交闭包**：`a` 已推进到 `rev=1 paused`，`b` 仍 `rev=0 running`，且没有恢复凭据（无 marker）。

### 3.2 打补丁副本（`/tmp/mte-reliability`）

```bash
$ cd /tmp/mte-reliability
$ conda run -n make-things-easy python <repo-root>/docs/research/reliability-20261229/verify_fault_injection.py /tmp/mte-probe-patched
initial {'root': (1, 'running'), 'a': (0, 'running'), 'b': (0, 'running')}
child rc 9
marker after crash True
after list() {'root': (1, 'running'), 'a': (0, 'running'), 'b': (0, 'running')} marker False
after load() {'a': (0, 'running'), 'b': (0, 'running')}
```

→ **父进程 `list()` 触发幂等回滚**：两个 Unit 回到 `rev=0 running` 全旧状态，`.batch-transaction.json` 被清理，无半提交。

---

## 4. 打补丁副本的代码检查与回归

```bash
$ cd /tmp/mte-reliability
$ conda run -n make-things-easy python -m py_compile src/agent_stack/store/quad.py
# 无输出，退出码 0

$ conda run -n make-things-easy python scripts/lint.py
✓ 静态检查通过（415 个文件）

$ conda run -n make-things-easy python tests/test-architecture.py
通过 50 / 失败 0
全部通过

$ conda run -n make-things-easy python tests/unit/test_quad_unit.py
Ran 92 tests in 46.642s
OK

$ conda run -n make-things-easy python tests/unit/test_quad_intervention.py
Ran 47 tests in 1.854s
OK

$ conda run -n make-things-easy python tests/unit/test_quad_escalation.py
Ran 45 tests in 1.702s
OK
```

- 既有 `test_cas_many_rolls_back_on_mid_batch_write_failure` 在补丁副本通过（`Ran 1 test ... OK`）。
- 设计细节：marker 用 `jsonio.atomic_text` 写（不经过被测试替换的 `_atomic_raw`），恢复时先比较当前字节，相同则跳过；因此原有“第 2 次 `_atomic_raw` 抛 OSError”测试仍观察到 `calls==3` 与完整回滚，没有为了通过测试改测试。

---

## 5. 主工作区现有相关测试实跑（用于核对矩阵声明）

以下在原仓库主工作区运行（只读，不写仓库；测试自身使用临时目录）：

| 命令 | 结果 | 覆盖/说明 |
|---|---|---|
| `conda run -n make-things-easy python tests/unit/test_v269_reliability.py` | `Ran 20 tests in 0.091s` OK，exit=0（另输出 `{"ok": true, "drift": []}`） | outbox 退避/token、坏 meta 隔离、审批/执行租约回收使旧 token 失效等 |
| `conda run -n make-things-easy python tests/unit/test_delivery_outbox.py` | `全部通过`，exit=0 | outbox 幂等入队/claim/租约/退避/清理 |
| `conda run -n make-things-easy python tests/unit/test_delivery_dispatch.py` | `全部通过`，exit=0 | 终态收口、回执、重投、幂等 |
| `conda run -n make-things-easy python tests/unit/test_quad_unit.py` | `Ran 92 tests in 67.667s` OK，exit=0 | `_cas_many` 异常回滚、状态机、CAS 冲突等（主基线） |
| `conda run -n make-things-easy python tests/test-worktree-roots.py` | `通过 19 / 失败 0`，exit=0 | worktree 创建/提交/merge 根路径与清理 |
| `conda run -n make-things-easy python tests/unit/test_swarm_serde_store.py` | `通过 28 / 失败 0`，exit=0 | Unit 标记/旧格式/坏类型/坏 unit 隔离不砖树 |

> 这些测试用于区分“仓库已有测试真的覆盖”与“原矩阵虚构的 `test_fault_injection_reliability.py::A1.2` 等断言编号”；不声称这些测试覆盖了 A1 的 kill-9 半写窗口（该窗口由 §3 新探针覆盖）。

### 5.1 本目录 Markdown 相对链接解析检查

```bash
$ cd <repo-root>
$ conda run -n make-things-easy python -c "import re,pathlib; root=pathlib.Path('docs/research/reliability-20261229'); bad=[...]; print('broken_links:', bad); print('files:', sorted(x.name for x in root.iterdir()))"
broken_links: []
files: ['FAULT_MATRIX.md', 'REPORT.md', 'SOURCES.md', 'VERIFY.md', 'changes.patch', 'verify_fault_injection.py']
```

- 本目录 4 份 Markdown 中所有非 http/# 相对链接均解析到同目录真实文件；`changes.patch` 与 `verify_fault_injection.py` 均存在。
- 仓库 A15 检查最终结果：50/0 全绿（同级 integration 方向补齐 `VERIFY.md` 后复跑），本目录无失败链接。

---

## 6. 代码审阅确认但未实跑注入的项

| 项 | 代码证据（当前 HEAD） | 证据等级 |
|---|---|---|
| Topic 事件追加无 fsync/flock | `store/topic.py:823` 直接 `open(p,"a")` + write，无 fsync；sidecar `event_envelope.py:133-156` 有锁+fsync 但非权威源 | E2 读码 |
| Transcripts 已有 fsync（纠正原矩阵 L8） | `store/transcripts.py:327` `_append_transcript`，`:348` O_APPEND，`:354` fdopen，`:357` os.fsync | E2 读码 |
| 预留租约 wall clock + pid 判活 | `store/quad_common.py:45,50,70`；`store/quad_budget.py:378,415` 用 `time.time()` 写入 `created_at` | E2 读码；时钟回拨未注入 |
| outbox claim/lease/duplicate_risk | `store/delivery_outbox.py:515,535,555,621`；时间源为 `time.time()` | E1/E2（现有单测待记录） |
| delivery prune→manifest 窗口 | `flow/deliverables.py:690` finalize，`:727` `_prune`，`:729` 写 manifest；原子写单文件但目录级无事务 | E2 读码；未 kill 注入 |
| 终态关闭后 finalize 崩溃不写 pending | `flow/quad_schedule.py:38-70` 先投影 closed 再 finalize；`flow/delivery_dispatch.py:361,385,580` pending 只在异常写入、retry 只扫 pending 文件；`quad_schedule.py:39-43` 终态直接 return | E2 读码；未 kill 注入 |
| children 与 LCA contracts 分开提交 | `store/quad_children.py:299` persist children（内部删 marker）后 `:300` merge contracts | E2 读码；未 kill 注入 |
| workspace flock 属本地锁、非租约 | `flow/workspace.py:210,272,300`；`flock` 随进程/fd 释放，无 lease 过期/token | E2 读码 |
| Unit 三轴/迁移不变量 | `contracts/unit.py:37,82,148`；`store/quad.py:228,261,310` | E2 读码 + 现有单测 |

---

## 7. 原 FAULT_MATRIX 声明的复核结论（避免把未验证写成已验证）

1. **不存在的测试文件/编号**：全仓搜索 `test_fault_injection_reliability` 只在 `FAULT_MATRIX.md` 自身命中；仓库没有该测试文件，`A1.2`、`B1.1`、`D3.1`、`E1.1`、`G1.2` 等断言编号也无对应测试内容。因此原矩阵中所有引用这些编号的“✅ 已验证”都不可作为本次证据；已在矩阵中改为本次实际证据状态。
2. **A1 已用新探针复现**（基线红 / 补丁绿），但原矩阵声称的 `rev={u0:1,u1:1,u2:0}` 是 3 Unit 版本的形状；本次使用 2 Unit 等价实验，输出见 §3。
3. **A2 的定义**：补丁的提交点是 marker 删除 + 目录 fsync；若在最后一个文件写完后、删 marker 前被杀，恢复会回滚整批（仍是全不进/全进）。原矩阵“已完成的批次不被回滚”没有区分提交点，已修正。
4. **A4**：补丁让 `reopen_many`/`resume_many` 复用同一事务提交，但本次没有单独做 kill-9 注入；只能标注“原型共享机制 + 现有异常恢复测试通过”，不标“已验证 kill-9”。
5. **L8**：当前 HEAD transcripts 有 fsync；原 L8/R4“转录无 fsync”过时，已修正为仅 Topic `append_event` 缺口。
6. **C6**：本地 flock 不会因 SIGSTOP 过期而被别人接管，原“旧持有者复活后仍可写”的复现前提不成立；已改为锁文件替换/第三方写者/跨机边界。
7. **E5/E6/E7**：原矩阵中 E6“崩溃在 finalize_topic 与 enqueue 之间回执不丢（重跑能补）”被本次读码否定为**只对异常路径成立**；进程强杀不写 pending 标记且下一拍终态直接 return。E5/E7 明确为读码确认的窗口，未做 kill 注入。

---

## 8. 未验证项（明确列出）

1. 真实掉电、磁盘控制器缓存、fsync 返回 EIO/ENOSPC 后的恢复行为（本机不可安全注入；仅代码审阅与 OSError 单测）。
2. 系统时钟回拨/跳跃对预留租约与 outbox 租约的实际影响（未改系统时间）。
3. `reopen_many`/`resume_many` 独立 kill-9 半写注入（仅 `_cas_many` 做了探针；二者共享提交函数但未单独注入）。
4. `deliverables.collect` prune/manifest 崩溃、LCA 契约崩溃、outbox 与真实外部 sink 网络故障（未端到端注入）。
5. Windows 文件锁/重命名语义（本机仅 macOS；代码保持跨平台但未在 Windows 实跑）。
6. 混沌工程生产环境实验（按任务约束不做；只在 `/tmp` 副本与临时目录做最小爆炸半径实验）。
7. 外部资料时效：来源链接与摘要采集于 2026-12-29（详见 [SOURCES.md](SOURCES.md)）。
