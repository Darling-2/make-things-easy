# VERIFY — 命令、输出与核验记录

- 日期：2026-12-29
- 环境：macOS 本机（`make-things-easy` conda 环境，Python 3.12.16）；仓库根 `<repo-root>`，原始审计 HEAD `7b7eeaf`（工作树无源码未提交改动）；§7 补丁瘦身复核基线 HEAD `46983fb`。
- 原则：本记录只写实际执行过的命令与观察到的输出；未执行的步骤明确标“未执行”。本调研不修改仓库源码/测试/配置，不 commit/push/切分支/装依赖。

## 1. 外部来源核验（19 条，2026-12-29）

- 方法：通过网页抓取逐条访问 arXiv `https://arxiv.org/abs/<id>`，核对标题、作者、日期与摘要；结果写入 [SOURCES.md](SOURCES.md)（S01–S19）。
- 结果：19/19 条 arXiv ID 页面真实存在且题名/摘要与引用一致；无编造引用。
- 限制：只核对摘要/元数据，未复现论文代码或数据。

## 2. 只读审计（仓库文件）

读取（只读，未修改）：
- `scripts/quad-bench.py`、`src/agent_stack/flow/quad_bench.py`
- `scripts/freeze_benchmark.py`
- `scripts/validate-pilot-tasks.py`
- `eval/equal-budget-pilot.json`、`eval/quad-bench-pilot.json`
- `src/agent_stack/flow/attempt_ledger.py`
- `src/agent_stack/flow/delivery_standard.py`
- `scripts/eval_paper.py`（关联：`pilot_*` 判定/门槛/渲染）
- `docs/STATUS_ZH.md`（`466-468`、`793-794`、`856` 行）

实测任务集校验（只读脚本，临时目录自清理）：

```
$ python3 scripts/validate-pilot-tasks.py
（输出要点）20 题、10 family ×2、difficulty easy 6 / medium 9 / hard 5；
单臂帽合计 6,400,000 tokens（easy 200k / medium 300k / hard 500k）；
20/20 初始隐藏验收 rc=1（全部合格）；退出码 0
```

## 3. 统计数字核验（算术示例，非实测结果）

用 Python 独立计算并在 [REPORT.md](REPORT.md) §4.4 引用的数值：
- 精确 McNemar 双侧 p（n=20）：(6,0)=0.03125、(5,0)=0.0625、(6,1)=0.125、(7,1)=0.0703、(8,1)=0.0391、(8,2)=0.1094、(9,2)=0.0654、(10,2)=0.0386。
- 配对差/bootstrap 宽度示例：10 胜/10 平（n=20）时差=0.50，二项 95% 区间 6–14 胜对应差约 0.30–0.70。
- 功效枚举（精确 McNemar，双侧 α=0.05）：胜率 30%/负率 10% 时 n=20/40/60 为 0.174/0.44/0.635；胜率 40%/负率 10% 时为 0.367/0.742/0.907。
- 声明：以上为推演，不是本仓库任何真实 pilot 的测量结果；当前仓库无 live pilot 行。

## 4. 原型补丁（独立副本，不触碰原仓库）

- 副本路径：`/tmp/bench-prototype-20261229`（rsync 自仓库，`git init` 建基线 `55236a4 baseline: make-things-easy @ 7b7eeaf`；原仓库未修改）。
- 产物：`docs/research/benchmark-20261229/changes.patch`（10,392 B，232 行；`git apply --stat` = 2 files changed, 179 insertions(+), 17 deletions(-)；删除行是 `pilot_verdict` 原 `return {...}` 改为 `v = {...}` 的机械移动）。
- 改动点（仅 2 文件）：
  1. `scripts/freeze_benchmark.py`：`EXAM_FILES` 5→10 项，新增 `eval/equal-budget-pilot.json`、`eval/quad-bench-pilot.json`、`scripts/validate-pilot-tasks.py`、`src/agent_stack/flow/quad_bench.py`、`scripts/eval_paper.py`。
  2. `scripts/eval_paper.py`：新增 `exact_mcnemar_p(wins, losses)`、`_task_outcome_signs(rows, arm, base)`、`pilot_superiority_gate(rows, *, base="S1", arm="Q1")`；`pilot_verdict` 追加 `superiority_claim`、`superiority_blockers`、`exact_mcnemar_p`、`paired_wins`、`paired_losses` 五个字段（既有字段值不变）；`render_pilot_markdown` 追加区分 `go`（扩样门槛）与 `superiority_claim`（严格优越性）的说明段。
- 副本内自测（来自子代理实测回报，未触碰原仓库）：
  - `python3 tests/run-local.py pilot_package`：1/1 通过；`python3 tests/run-local.py pilot_taskset`：1/1 通过。
  - 两文件 `py_compile` 通过；内联数值核对 McNemar `(9,1)=0.021484375`、`(8,2)=0.109375`、`(10,0)=0.001953125`、`(5,5)=1.0`、`(0,0)=None`。
  - `test_eval_paper.py` 直接运行 136 通过 / 5 失败，经 `git stash` 对比基线同样 5 项失败（fake 执行链单家族降级审查缺少数值评分，属本机环境问题，与补丁无关）；`test-self-evolve.py` 因 macOS 无 `fcntl.flock` 早退，子代理手动复现 S1 freeze/verify 往返（missing 标记、篡改检出、还原恢复）通过；副本真实仓库 `freeze→verify` 成功且 10 个考卷文件 0 missing。
- 原仓库校验（本任务实测）：
  - `git apply --check docs/research/benchmark-20261229/changes.patch` → `APPLY_CHECK_OK`（exit 0）。
  - `git status --short -- scripts/eval_paper.py scripts/freeze_benchmark.py` → 空（原仓库两文件未改）。
  - 未在原仓库应用补丁。

## 5. 架构测试与 lint（最终状态）

本目录四个文件写入后实测（2026-12-29，最终状态）：
- `conda run -n make-things-easy python tests/test-architecture.py` → **通过 50 / 失败 0，全部通过**（exit 0）。写入初期的中间态曾为 49/1，唯一失败是 A15 死链且全部来自 `docs/research/integration-20261229/PROTOCOL_GAP.md` 与 `docs/research/reliability-20261229/` 的缺失 `VERIFY.md`，与本目录无关；随后他人在途文档补齐，最终全绿。
- `conda run -n make-things-easy python scripts/lint.py` → **✓ 静态检查通过（417 个文件）**，exit 0。
- A15 对本目录的约束：本目录 Markdown 仅使用指向同目录真实文件的相对链接（`REPORT.md`、`SOURCES.md`、`VERIFY.md`、`changes.patch`），仓库源码路径全部用反引号不建链接。

## 6. 本目录内部一致性

- Markdown 相对链接只指向同目录真实存在的文件：`[SOURCES.md](SOURCES.md)`、`[VERIFY.md](VERIFY.md)`、`[REPORT.md](REPORT.md)`（及 `changes.patch` 若已产出）。
- 仓库源码路径在文中用反引号，不做 Markdown 相对链接，避免 A15 死链。
- 未修改仓库源码/测试/配置；`git status` 仅显示新增 `docs/research/benchmark-20261229/` 下的文件（以及他人既有在途文件，不归本任务）。

## 7. 补丁瘦身复核（2026-12-29，HEAD `46983fb`）

复核触发：原 `changes.patch` 直接给 `scripts/eval_paper.py` 新增约 179 行，而该文件当前正好 3781 行——恰等于 `config/god-file-exemptions.json` 中 `scripts/eval_paper.py` 的 `max_lines=3781`；应用后文件增至 3937 行，架构测试会因上帝文件闸变红。

复核实测（独立副本，未在原仓库应用）：
- `/tmp/bench-orig-compare` = `HEAD 46983fb` 克隆 + `git apply` 原补丁：`wc -l scripts/eval_paper.py` = **3937**；`conda run -n make-things-easy python tests/test-architecture.py` → **通过 49 / 失败 1**，失败项 `hygiene 上帝文件闸正向：存量豁免内无增长`（exit 1）。
- 瘦身后产物 [changes.patch](changes.patch)：17,614 B、364 行；`git apply --stat` = **5 files changed, 246 insertions(+), 47 deletions(-)**；在原仓库 `git apply --check docs/research/benchmark-20261229/changes.patch` 通过（exit 0），原仓库 `git status` 仅见未跟踪调研目录，源码/测试/配置零改动。
- 改动文件：
  1. 新增 `src/agent_stack/flow/pilot_stats.py`（纯标准库 `math`/`statistics`）：`exact_mcnemar_p`、`task_outcome_signs`、`pilot_verdict_word`、`per_family_paired`、`superiority_gate`、`superiority_fields`、`render_superiority_note`。
  2. `scripts/eval_paper.py`：删除原 `_pilot_verdict_word`/`_pilot_per_family` 与新增大段 helper，顶部薄导入 `pilot_stats as _PS` 并导出 `exact_mcnemar_p`/`_task_outcome_signs` 兼容别名；`pilot_superiority_gate(rows, *, base="S1", arm="Q1", _verdict=None)` 保留为薄封装；`pilot_verdict` 调用 `_PS.pilot_verdict_word`/`_PS.per_family_paired`/`_PS.superiority_gate`+`_PS.superiority_fields`；`render_pilot_markdown` 追加 `_PS.render_superiority_note(v)`。`wc -l scripts/eval_paper.py` = **3775**（≤3781）。
  3. `scripts/freeze_benchmark.py`：沿用原补丁 `EXAM_FILES` 5→10 项。
  4. `docs/PUBLICATION_MANIFEST.md`、`docs/TESTING-INVENTORY.md`：新增模块后同步文档计数（跟踪文件 968→969、lint 覆盖 417→418），满足 `scripts/docscheck.py` 计数闸。
- 行为等价核对：在 `/tmp/bench-orig-compare`（原补丁）与 `/tmp/bench-pilot-fix`（瘦身）分别运行 9 组合成夹具（go_strong/go/no_go/tie/fake/usage_unknown/cost_blocked/incomplete/small），逐项比较 `pilot_verdict`、`pilot_superiority_gate` 与 `render_pilot_markdown` 输出：**9/9 全部 SAME**（公共接口、字段、blockers 文案与 Markdown 完全一致；仅原私有注入参数 `_verdict` 走新封装兼容保留，内部已不再递归调用公共封装）。
- 全新克隆 `/tmp/bench-verify`（`HEAD 46983fb` 克隆 → apply 新补丁 → `git add -A` 模拟新文件已跟踪）实测：
  - `conda run -n make-things-easy python tests/test-architecture.py` → **通过 50 / 失败 0，全部通过**（exit 0）。
  - `conda run -n make-things-easy python scripts/lint.py` → **✓ 静态检查通过（418 个文件）**（exit 0）。
  - `conda run -n make-things-easy python scripts/docscheck.py` → 文档与 CLI 一致，exit 0。
  - `conda run -n make-things-easy python scripts/arch-map.py --check` → 0 项失败（exit 0）。
  - `conda run -n make-things-easy python scripts/privacy-scan.py` → 通过（Git 跟踪 969 个文件，无密钥/个人信息命中，exit 0）。
  - `conda run -n make-things-easy python tests/unit/test_pilot_package.py` → **12 tests OK**；`test_pilot_taskset.py` → **7 tests OK**；`test_eval_paper.py` → **通过 141 / 失败 0，全部通过**（exit 0，当前基线已无旧记录的 5 项环境失败）。
  - Archify `code-analysis check /tmp/bench-verify --language py`：exit 1，现有 10 项既有 failing（同主仓基线），输出中无涉及 `pilot_stats.py` 的新 finding。
- 已更新 [REPORT.md](REPORT.md) §0/§4.8/§6，记录新模块方案、文档计数与验证结果；本复核未修改原仓库源码/测试/配置，未 commit/push/切分支/装依赖。
