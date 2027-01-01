# VERIFY —— 跑过的命令、结果与未验证项

- 环境：macOS 27.3.1（darwin arm64）、Python 3.14.10
- 补丁基线：`main` @ `f778345`
- 实验副本：`/tmp/mte-prompt-eval`（`git clone --shared` 的独立副本，打了补丁）
- 对照副本：`/tmp/mte-pristine`（同一 HEAD，**未打补丁**）
- **主工作区全程只读**：没有修改源码、测试、`config/`、`.archify/`、`t/`、`t1/`、`t2/`；
  没有 commit / push / 切分支 / 装依赖 / 用 sudo。主工作区只新增了本目录下的文件。

## 1. 补丁本身

```bash
$ cd /tmp/mte-pristine && git apply --check <deliverable>/changes.patch
APPLY_CHECK: OK（干净基线可应用）

$ git apply --stat <deliverable>/changes.patch
 roles/checker.md                     |  23 +++++++---
 src/agent_stack/agents/checker.py    |  20 +++++++-
 src/agent_stack/flow/final_review.py |  11 +++++-
 src/agent_stack/flow/quad_runner.py  |   8 ++-
 src/agent_stack/ops/checker.py       |  82 ++++++++++++++++++++++++++++++++--
 5 files changed, 127 insertions(+), 17 deletions(-)
```

**只改既有文件，不新增文件**——所以仓库的"跟踪文件总数"闸（docscheck）不受影响。

## 2. 闸门（全部在打了补丁的副本里跑）

| 命令 | 结果 |
|---|---|
| `python3 scripts/lint.py` | ✅ 静态检查通过（413 个文件） |
| `python3 scripts/arch-map.py --check` | ✅ 通过：0 项失败 |
| `python3 scripts/docscheck.py` | ⚠️ 1 项漂移：**跟踪文件总数 文档写 937／实测 939**（**HEAD 自带**，见 §4） |
| `python3 tests/test-architecture.py` | ⚠️ 通过 49 / 失败 1（同一项计数漂移） |
| `python3 scripts/entrypoint-check.py` | ✅ 入口清单一致 |
| `python3 scripts/privacy-scan.py` | ✅ 见 §5（发布卫生：0 命中） |
| `python3 tests/run-local.py` | ⚠️ **通过 323 / 失败 1 / 跳过 30**（唯一失败=同一项计数漂移） |

## 3. 相关测试（打了补丁的副本）

| 测试 | 结果 | 对照（未打补丁） |
|---|---|---|
| `tests/test-checker.py` | ✅ 通过 158 / 失败 0 | 同 |
| `tests/test-gate.py` | ⚠️ 通过 42 / 失败 3（bwrap/sandbox 专属，**非 Linux 必然如此**） | **同样是 42/3** → 与补丁无关 |
| `tests/test-explorer.py` | ✅ 通过 54 / 失败 0 | 同 |
| `tests/test-double-blind-final.py` | ✅ 通过 8 / 失败 0 | 同 |
| `tests/unit/test_prompt_pack.py` | ✅ 37 tests OK | 同 |
| `tests/unit/test_explorer_recall.py` | ⏭ 本机非 Linux 跳过（它锁的正是 GATE_SCHEMA 的死字段白名单与 route_to 三处同步，**在 Linux 设备上才会跑**） | 同 |
| `tests/test-hygiene-gate.py` | ✅ 通过 20 / 失败 0 | 同 |
| `tests/test-lint-gate.py` | ✅ 通过 25 / 失败 0 | 同 |

> ⚠️ **`tests/unit/test_explorer_recall.py` 在本机被跳过**，意味着它对
> `GATE_SCHEMA` 顶层键白名单（[R4]）与 route_to 角色集（[R1]/[R2]）的断言
> **在本机没有被执行**。本次补丁刻意保持了 GATE_SCHEMA 的顶层键集合不变
> （只追加 JSON 体之后的说明行，不新增/删除键），并保持 `ROUTE_TO_RULE` 里
> 不出现 `scribe`，因此在 Linux 上应仍然通过——**但这是推断，不是本机验证结果**。

## 4. 唯一失败项的归因

`docscheck` 报"跟踪文件总数 文档写 937／实测 939"。在**未打补丁**的对照副本
`/tmp/mte-pristine`（同一 HEAD、零改动）上跑同一命令，**报出完全相同的一项漂移**：

```
$ cd /tmp/mte-pristine && python3 scripts/docscheck.py
  ✗ 文档计数漂移：跟踪文件总数 文档写 937／实测 939（docs/PUBLICATION_MANIFEST.md，更新标记或说明口径）
```

→ **这是 HEAD 自带的漂移，与本次补丁无关**。本次补丁不新增文件（§1），
所以既不会引入也不会修复它。修复方式：在 `docs/PUBLICATION_MANIFEST.md`
把"当前跟踪文件总数"从 937 改成实际值（**这是另一批次的事，本次未做**）。

## 5. 发布卫生

- `python3 scripts/privacy-scan.py` → 0 命中（无密钥、无个人信息、无敏感文件名）。
- 补丁与交付物里**没有**：真实密钥、个人绝对路径、私有日志、运行数据、模型凭据。
  补丁只改提示词文本与两个纯函数；交付物里的命令示例只出现仓库相对路径与
  `/tmp/mte-prompt-eval`、`/tmp/mte-pristine` 这类一次性副本目录。
- 交付目录 `docs/research/prompt-eval-20261229/` 是**未跟踪的新增目录**，
  不影响仓库的跟踪文件计数。

## 6. 评测装置（本次新增，在交付目录内）

```bash
$ python3 eval/scorer.py
== 汇总 ==
cases                        20
json_valid_rate              1.0
verdict_agreement            0.45
gate_decision_agreement      0.5
defect_recall                0.5
false_positive_rate          0.0
field_coverage               0.7375
path_anchor_rate             0.3333
line_unverifiable_rate       1.0
route_to_valid_rate          0.95
evidence_coverage_mean       0.7994

$ python3 eval/schema_sync.py --self-test
自测通过：注入缺 severity/repro 的副本后，闸门报出 1 项：
  - flow/final_review.py：defects 里缺字段 ['repro', 'severity']
✓ 四份 schema 副本一致（顶层 9 键、defects 6 键、角色表无退役角色）
```

- **在打了补丁的副本上**：一致性闸**绿**，负向自测**红**（证明它会抓）。
- **在未打补丁的主工作区上**（用同一份装置跑当前仓库状态）：一致性闸**报红**——
  `flow/final_review.py` 缺 severity/category/repro、
  `roles/checker.md` 缺 complete/evidence_coverage/uncertainties、
  `roles/checker.md` 的 route_to 角色表里还有已退役的 `scribe`。
  这正是 REPORT.md §3 G1/G2 的机器可复现证据。

## 7. 未验证项（明确列出）

1. **提示词改动的效果未测**：没有跑 live 对比（无凭据、不烧预算），
   "阈值口径写进提示词后召回率提升多少"**未知**。本次只验证了
   "口径对齐、判定逻辑未变"。
2. **Linux 上的 `test_explorer_recall.py` 未在本机执行**（见 §3 的说明）。
3. **单家族盲审 vs 异家族盲审的差值未测**：需要真实运行态与标注集，
   装置已备好（`replay.py --live`），本次未跑。
4. **成本指标未做**：本次指标全是质量口径；成本要从运行态 usage 账本取。
5. **行号级伪造率未测**：离线拿不到快照正文，只能给路径级（`path_anchor_rate`）。
6. **真实材料的分布差异**：golden 案例是手写的，与真实闸门材料分布不同，
   指标只适合**版本间对比**，不适合当绝对质量分。
7. **改动未提交、未部署**：按任务要求，patch 交人审。

## 8. 复核验证（2026-12-29，基线 `7b7eeaf` → 当前 `46983fb`）

> 本节记录接手复核后的实际复查结果；§1–§7 保留原始审计的历史记录（基线 `f778345`），其中旧的 lint 413 / 计数漂移与旧补丁统计已被本节刷新口径取代。

### 8.1 来源与报告一致性复核
- 15 条外部来源（S1–S15，arXiv abs 页面 + Anthropic engineering 两篇 + SWE-bench GitHub）逐条重新抓取核对标题与关键内容，**15/15 可访问且与 [SOURCES.md](SOURCES.md) 引用一致**；修正 S2 校准策略表述为多证据校准/平衡位置校准/人在回路校准三类，修正 S6 MAST 干预提升幅度为正文最高 15.6%。
- 修正 [REPORT.md](REPORT.md) 中 S 编号系统性错位、10 项差距/12 条建议计数、`$3 G1` 笔误、`eval/prompt_eval/...` 路径笔误与行号基线（更新到当前仓库状态），并新增复核记录；[EVAL_CASES.md](EVAL_CASES.md) 命令统一为仓库根 + `conda run -n make-things-easy python`。
- [changes.patch](changes.patch) 已刷新：`git apply --stat` = **5 files changed, 141 insertions(+), 17 deletions(-)**（`roles/checker.md`、`src/agent_stack/agents/checker.py`、`src/agent_stack/flow/final_review.py`、`src/agent_stack/flow/quad_runner.py`、`src/agent_stack/ops/checker.py`）；在当前工作树与全新克隆 `HEAD 7b7eeaf` 上 `git apply --check` 均通过；当前 HEAD `46983fb` 上复核 `git apply --check docs/research/prompt-eval-20261229/changes.patch` 再次通过（exit 0）。
- 刷新补丁语义：`normalize` 同时归一 `unresolved`/`uncertainties`；`to_verdict` 对 `questions`/`unresolved`/`uncertainties` 取并集去重；`defect_anchors` 增加 `_anchor_path` 支持反引号/引号/括号及正文文件名。

### 8.2 评测装置复核
- `eval/scorer.py`：`score_case` 拆分为低复杂度 helper，重构前后 JSON 与文本输出**逐字节一致**，基线数字保持：`cases=20, json_valid_rate=1.0, verdict_agreement=0.45, gate_decision_agreement=0.5, defect_recall=0.5, false_positive_rate=0.0, field_coverage=0.7375, path_anchor_rate=0.3333, line_unverifiable_rate=1.0, route_to_valid_rate=0.95, evidence_coverage_mean=0.7994`；`_score_unresolved` 改看归一后 `verdict`，打补丁后 `CHK-neg-unresolved-string` 案例由失败转为 `ok`。
- `eval/schema_sync.py --self-test`：自测改为独立于仓库现状的合成基线负向自测（注入缺 `severity`/`repro` 的 `final_review` 副本应报 1 项且基线全绿）；在**未打补丁主工作区**实测：自测行通过，随后当前一致性检查按预期报 5 项漂移并以 1 退出（agents `complete/evidence_coverage/uncertainties`；final_review 顶层 `complete/evidence_coverage/route_to/uncertainties` 且 defects 缺 `category/repro/severity`；checker.md 顶层缺 `complete/evidence_coverage/uncertainties` 且 route_to 仍有 `scribe`）；在**打补丁副本**中 `--self-test` 自测与当前检查均通过（exit 0），四份 schema 一致。
- `eval/replay.py`：修正 `--live` 重复发送 `GATE_SYS`；live 记录补存 `material/expected/role/system` 以便重算指标；评测装置已落地到产品测试区 [eval/prompt_eval/README.md](../../../../eval/prompt_eval/README.md)（原 `docs/research/prompt-eval-20261229/eval/` 目录已迁走）与 [EVAL_CASES.md](EVAL_CASES.md) 路径/命令统一。
- `defect_anchors` 在 golden 案例上标出 4 条不可定位缺陷：`E1-neg-fabricated-fileline`→`src/rate_limit.py:999`、`E1-neg-wrong-pass-with-blocker`→`src/limiter.py:31`、`F1-neg-minor-as-blocker`→`docs/api.md:12`、`CHK-neg-route-to-scribe`→`docs/api.md:1`。

### 8.3 补丁副本与闸门复验
- 打补丁副本（`/tmp/mte-prompt-eval-review`）相关测试：`tests/test_checker_readonly.py` 通过 40/0；`tests/test_checker_independence.py` 10 个测试通过；`tests/unit/test_explorer_recall.py` 在 macOS 按平台跳过，已模拟验证 R4 顶层键解析集合保持不变。
- 主工作区最终闸门（本轮复核后重新执行）：`conda run -n make-things-easy python tests/test-architecture.py` → **通过 50 / 失败 0**；`conda run -n make-things-easy python scripts/lint.py` → **✓ 静态检查通过（417 个文件）**（exit 0）。Archify 复核：本目录 `eval/*.py` 不再产生 warning（原 `score_case` complexity 66 warning 已消除），全仓仅余 10 条既有 coupling/concentration warning。
- 限制说明：曾尝试在打补丁副本后台跑 `tests/run-local.py`，输出文件为空且进程已消失，未获得可用汇总结果；因此本目录只以上述已实际执行的相关测试与闸门结果为证，不把 run-local 记为通过。
