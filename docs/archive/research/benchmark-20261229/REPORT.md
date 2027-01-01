# Equal-budget Agent 评测深度调研：现状审计、可落地证明方案与 20 题确认性任务规范

- 日期：2026-12-29
- 范围：只读审计本仓库 equal-budget pilot 相关实现与数据 + 2025–2026 Agent/多 Agent 评测方法外部调研。
- 配套文件：[SOURCES.md](SOURCES.md)（19 条已核验来源）、[VERIFY.md](VERIFY.md)（审计与验证命令记录）、[changes.patch](changes.patch)（原型补丁，见 §6）。
- 约束声明：本调研未修改仓库源码/测试/配置，未 commit/push/切分支/装依赖；文中所有统计数字区分为「实测」与「算术示例」，不把 fake 或算术示例当作能力结论。

---

## 0. 结论摘要

1. **“真实 equal-budget pilot 未证明”这一判断在仓库内已有明确自述，且审计确认**：`docs/STATUS_ZH.md:466-468` 写明 `flow/quad_bench.py` 只有 fake executor（`capability_claim=false`），真实 pilot 未跑、系统优于单 agent 尚未证明；`docs/STATUS_ZH.md:793-794` 与 `:856` 将真实 agent 同预算 pilot 列为已知限制与第一优先级。
2. **代码骨架并不空白**：`quad_bench` 已有 fake/command 模式、`capability_claim` 口径审计、ABBA 交错、逐题帽执法与 censored→失败（ITT）、题级配对差 + bootstrap CI、`eval_paper.py` 已有 Q1/S1 两臂、20 题×10 family 任务集（`schema=equal_budget_pilot_v2`）、预注册 go/no-go 门槛与 `validate-pilot-tasks.py` 校验。实测 `python3 scripts/validate-pilot-tasks.py`：20 题、easy 6 / medium 9 / hard 5、单臂帽合计 6,400,000 token、20/20 初始隐藏验收 rc=1（合格）、退出 0。
3. **但距离“可声称优越性”仍有 8 类具体缺口（§3）**，最关键的四个：
   - **无 live 账本**：仓库内只有 fake 路径产出的形状验证，没有任何真实 Q1/S1 行；`capability_claim` 在当前数据上恒为假。
   - **考卷与评测器未纳入冻结、隐藏测试公开**：`scripts/freeze_benchmark.py:37-43` 的 `EXAM_FILES` 只含 5 个回归评测文件，不含 `eval/equal-budget-pilot.json`、`eval/quad-bench-pilot.json`、`scripts/validate-pilot-tasks.py`、`src/agent_stack/flow/quad_bench.py`、`scripts/eval_paper.py`；隐藏验收就在仓库 JSON 里明文可读，而 macOS 上 `sandbox: auto` 按项目约定不启用 OS 隔离——真实 agent 有读到/改到考卷的面。
   - **隐藏验收在 agent 工作区内以 `python3 -` 运行**（`quad_bench.py::command_run` + `_run_hidden_acceptance`）：agent 可预埋 `sitecustomize.py`/同名模块影响判分进程；`command_run` 的 token/tool 用量靠 adapter 自报 `bench_usage.json`（`usage_source=self_reported`），不可作为 equal-budget 能力声明的可信计量。
   - **统计功效与声明口径错位**：20 题（k=3 题内取均值后有效配对 n=20）只能检出极大效应；按精确 McNemar 双侧 α=0.05，20 题下 (6 胜, 0 负) 才显著（p=0.03125），(5,0) p=0.0625，(8,2) p=0.1094，(9,2) p=0.0654。现有 `pilot_verdict` 的 `go` 只是“可扩样门槛”（≥+10pp 且 CI 下界>−5pp 且成本比≤1.5×），不是“统计上优于 S1”的证明；两者需要在命名与报告上分开。
4. **可落地闭环（§4）**：预注册 → 冻结/隔离考卷（私有 holdout、隐藏测试移出 agent 可读路径、干净判分环境、控制面计量）→ 分阶段跑（先 k=1 smoke 2–3 题，再 20 题×Q1/S1×k=3 确认 pilot，再 40–60 题扩样确证）→ 机械判读（题级配对差 + bootstrap CI + 符号翻转置换 + 精确 McNemar 敏感性；`superiority_claim` 要求 CI 下界 > 0、p≤0.05、成本比 ≤1.5×、口径全齐）→ 轨迹/判官次指标（先人工金标校准，不进主结论）。
5. **原型补丁**（独立副本导出，见 §6 与 [changes.patch](changes.patch)）：把 pilot 题集/评测器纳入 `freeze_benchmark.EXAM_FILES`；新增 `src/agent_stack/flow/pilot_stats.py` 承载 `exact_mcnemar_p`/`task_outcome_signs`/`pilot_verdict_word`/`per_family_paired`/`superiority_gate`/`render_superiority_note` 等纯统计与渲染 helper，`scripts/eval_paper.py` 仅保留薄导入/薄封装与接线，避免突破 `eval_paper.py` 的 3781 行上帝文件豁免上限；在 `pilot_verdict` 追加 `superiority_claim` 等字段且不改既有字段/既有测试期望；`render_pilot_markdown` 明示 `go` 与 `superiority_claim` 的区别；同步更新文档计数（跟踪文件 968→969、lint 覆盖 417→418）。
6. **任务规范设计（§5）**：给出确认性 v3 题集 20 题（沿用 10 family × 2，便于现有 validator/harness 复用），每题含：id/family/难度与预算帽/题面目标/setup 文件/隐藏验收断言覆盖/反作弊与确定性/对 Q1 与 S1 的判别假设；并给出规范字段模板、2 个完整示例规范与评分/校准口径。

---

## 1. 外部调研：2025–2026 年 Agent / 多 Agent 评测方法要点

> 19 条来源的标题、作者、日期、URL 与核验事实见 [SOURCES.md](SOURCES.md)；以下只摘录对本案有直接设计含义的结论。

### 1.1 Benchmark 设计与任务有效性

- **污染抗性靠切分，不是靠口号**：SWE-Bench Pro（S06）把 1865 题按 11/12/18 个仓库切成 public / held-out / commercial 三档，held-out 与 commercial 不公开；所有模型在同一 scaffold 下评测。Agent 任务基准应显式区分“开发/公开集”与“确认性私有集”。
- **记忆会伪装成能力**：The SWE-Bench Illusion（S07）显示只看 issue 描述就能以最高 76% 猜中 bug 文件路径（非 SWE-Bench 仓库仅 53%），说明公开题会被模型记住。自编题同样要防：隐藏断言若随仓库公开，未来模型直接训练即可记忆；本轮真实 pilot 则应把隐藏验收移出 agent 可读路径。
- **难度要有可核验锚点**：METR（S19）用人类专家完成时间定义 50% 时间视界，比主观 `estimated_steps` 更可审计。当前 20 题的 `estimated_steps` 是设计估计，需在 pilot 后用实测通过率/参考解耗时校准。
- **排行榜诚信是评测设计的一部分**：Leaderboard Illusion（S09）显示私有测试、选择性披露与撤回会系统性扭曲排名。本项目的预注册与“全量报告、禁止看结果改题/改 k/加跑”应写成硬规则。
- **静态→动态**（S08）：公开后轮换题、按时间戳控新题、设计原则化生成，是防止污染长期化的方向。

### 1.2 Equal-budget 对照

- **不归一计算就会把 compute 收益当成架构收益**：Tran & Kiela（S13）在固定 thinking token 预算下比较 3 个模型家族 × 5 种 MAS 架构，SAS 在多跳推理上匹配或优于 MAS；并明确指出 API 预算控制伪影与 benchmark 伪影会夸大 MAS。对本项目：预算帽必须按**两臂全部模型调用**（含 planner/executor/checker/verifier/交接摘要/重试）从控制面计量；adapter 自报不能作为 claim 依据。
- **标准化非架构变量**：Kim et al.（S14）在 260 个配置、6 benchmark、5 架构、3 模型家族上标准化工具、prompt 与 compute 后，相对单 agent 的变化从 +80.8% 到 −70.0%，说明架构收益强烈依赖任务类型与对齐；同时提出协调过程指标：效率、开销、错误放大、冗余。对应本项目：Q1/S1 已共享 staged config/供给/沙箱/总预算，但仍应把 role/单位级开销、分支数与合并冲突纳入过程指标。
- **等成本与等调用数是两回事**：Dylan et al.（S15）固定总模型调用数后，团队 0.769 vs 单 agent 0.754（p=0.80），却花 1.8× 调用；实现价值几乎全在 executor。对本项目：必须同时报 `tokens_per_success` 比值与 cap；p 不显著即写 inconclusive，不可只看均值。
- **基线随模型变强**：Gao et al.（S16）显示 MAS 相对 SAS 的收益随模型能力提升而缩小。本项目 S1 必须与 Q1 使用同一强模型、同一工具/沙箱/预算，不能用弱基线制造优势。
- **配对二元主指标用精确 McNemar**：Tian et al.（S17）在多轮多 Agent 编排 vs 单 LLM 上对配对差异使用精确 McNemar。与当前 `eval_paper.py` 的题级配对 bootstrap/置换互补，建议作为敏感性或并列主判据（§4.4）。

### 1.3 Trajectory / Process metrics

- **失败分类要可复现**：Why Do Multi-Agent LLM Systems Fail?（S01）用 1600+ 条 7 框架轨迹建立 MAST（3 大类 14 种失败模式），人工一致性 κ=0.88，并给出与人工高度一致的 LLM 标注流水线。可直接作为 Q1/S1 轨迹的失败标签体系（如 step repetition、termination、verification）。
- **未校准判官不可做轨迹主指标**：TRAIL（S02）148 条人工标注轨迹/841 个错误，摘要显示最佳模型 Gemini-2.5-pro 也仅 11% 分数；说明“让强模型读轨迹找错”不能直接当可靠度量。
- **规则与判官各有系统偏差**：AgentRewardBench（S03）1302 条轨迹、12 个 LLM 评委，没有一个评委在所有 benchmark 上最优；规则评测倾向低估成功率。对本项目：隐藏验收是主指标，但需在报告里声明它只覆盖显式断言，副作用/过程质量由校准后的次指标补充，不能混成一个分数。
- **协调过程指标**（S14）：效率、开销、错误放大、冗余；与 MAST 互补（结构浪费 vs 结果失败）。

### 1.4 LLM-as-judge 校准

- PaperBench（S04）为判官单建 benchmark，并报告人类 PhD 基线（3 篇子集 41.4% vs o1 26.6%，最佳 agent 总体 21.0%）；Online-Mind2Web（S05）的 LLM 判官与人类约 85% 一致并重跑多次。
- AgentRewardBench（S03）显示评委存在 benchmark 依赖偏差；TRAIL（S02）显示轨迹错误定位远未可靠。
- “Judging with Confidence”（S18）把 autorater 校准到偏好分布，分布匹配目标使校准更好且位置偏差显著下降。
- **落到本项目的最小协议**：
  1) 先在 30–50 条人工标注轨迹/样本上验证判官：报告 exact agreement、Cohen's κ（目标 ≥0.70）、每类 F1/混淆矩阵；2) 盲去臂标签（Q1/S1 不写在 prompt 里），随机交换 A/B 位置并报告位置偏差；3) 固定判官模型+版本、prompt hash、温度，重复 2–3 次并报告一致性；4) 保存金标子集，每批重评分防漂移；5) 判官指标只做过程次指标，不进入 `capability_claim`/`superiority_claim`。

### 1.5 统计显著性与不确定度

- **小样本禁用 CLT**：Bowyer et al.（S10）指出少于“几百个数据点”时 CLT 区间会显著低估不确定性；应用 bootstrap/Bayesian。
- **两类方差都要计**：Sälevä et al.（S11）表明模型侧与数据侧方差需同时计入，否则复现变异性被严重低估；配对差与排名也需重采样 CI。
- **噪声分解与功效**：Wang（S12）区分 prediction noise / data noise / total noise；配对分析下 prediction noise 常大于 data noise，重复取均值可显著提高功效。
- **本仓库当前做法映射**：`eval_paper.py::_paired_task_diffs` 按题配对、题内 k 次取均值再算差，`bootstrap_ci` + 符号翻转置换（seed 分轨），只对主指标报 p；方向正确。缺口是（a）20 题的功效极低且没有显式功效说明；（b）没有精确 McNemar；（c）`pilot_verdict` 的 `capability_claim` 只表示口径齐备，不表示显著优越；（d）family 层 n=2 仅能当诊断、若做检验需多重性控制。

---

## 2. 只读审计：现有构件与证据

| 构件 | 审计发现（文件/函数/行号） | 结论 |
|---|---|---|
| `scripts/quad-bench.py` | 薄入口，re-export `agent_stack.flow.quad_bench` 的 `main`、`bench_report`、`command_run`、`fake_run`、`equal_budget_audit` 等 | 入口与实现分离正常 |
| `src/agent_stack/flow/quad_bench.py` | `ARMS` 含 single_lead/quad_direct/quad_adaptive/flat_fanout/Q1；`MIN_TASKS_FOR_CLAIM=10`（:57）；`equal_budget_audit`（:245）；`command_run`（:534）：临时工作区、`_run_order`（:424）ABBA 交错、超帽 `_apply_budget` 标 censored+失败、`_run_hidden_acceptance` 在 ws 内跑 `python3 -`、usage 读 `bench_usage.json` 自报；`_bootstrap_ci`（:583）固定 seed 10k；`paired_summary`（:664）题级配对差+CI、family 分层 | 骨架完整；缺口见 G2/G3/G5/G8 |
| `scripts/freeze_benchmark.py` | `EXAM_FILES`（:37-43）= run-local.py、_fixtures.py、eval_baseline.py、eval_replay.py、eval_compare.py；`freeze()` 写 hash + git_head 到 `life/eval/benchmark-frozen.json`；`verify()` 校验 payload hash 与考卷文件 hash | 只冻结回归考卷，**不含 pilot 题集/评测器**（G2） |
| `scripts/validate-pilot-tasks.py` | `DIFFICULTY_BUDGETS={easy:200k,medium:300k,hard:500k}`、10 个 `FAMILIES`；`schema_problems`（:35）校验 id/family/难度帽/steps/prompt/hidden/setup 路径；`initial_failures`（:73）临时目录铺 setup 跑 hidden 要求 rc!=0；两集同步校验 | 实测通过：20 题、easy6/medium9/hard5、单臂帽合计 6,400,000 token、20/20 初始隐藏 rc=1 |
| `eval/equal-budget-pilot.json` | `schema=equal_budget_pilot_v2`；20 题=10 family×2；预算 200k/300k/500k；每题的 `goal`、`hidden_acceptance`（1 条 heredoc/python 断言）、`setup_files`、`estimated_steps`；`bench` 全局占位预算 300k/1800s/200 calls | 题集小而全，但任务尺度/隐藏覆盖/难度标定有缺口（G8） |
| `eval/quad-bench-pilot.json` | `repetitions=1`；20 题 `prompt` 即 `goal`，同 hidden/setup/family/difficulty/budget；`validate_manifest` 校验难度帽一致 | 与 equal-budget 集同步；默认 repetitions=1，必须由 pilot 命令覆盖为 k=3 |
| `src/agent_stack/flow/attempt_ledger.py` | `SCHEMA="attempt_ledger_v1"`（:35）；字段含 calls/tokens_in/out/wall_s/tool_calls/verify_ok/verdict/confidence/evidence_coverage/defect_fingerprint/adopted/rework/budget_share/degradation/outcome/predicted_*/actual_tokens/tokens_per_success 等；`append_attempt_record`（:321）幂等键+epoch fencing+轮转；`append_reconciliation`（:370）；`summarize`（:455）/`recommend`（:486） | 数据面已具备轨迹/成本字段，但**未进入 pilot 报告/判读**，且与 S1 行不同 schema（G6） |
| `src/agent_stack/flow/delivery_standard.py` | `delivery_scorecard_v1`（:36）；`evaluate`（:475）只读账本/文件，检查 evidence manifest sha256、报告四节（结论/交付物/验证/限制）、验证输出、树完成度；`result_card`（:660）；`save_scorecard`（:542） | 是产品交付闸/确定性评分卡，<br>**不是** benchmark 能力指标；不要拿它的分数/F1 当主指标，也不要只对 Q1 施加该交付仪式（G7） |
| `docs/STATUS_ZH.md` | `:466-468` 同预算基准只有 fake、真实 pilot 未跑、未证明；`:793-794` 价值未证明；`:856` 真实 agent 同预算 pilot 列为下一步第 1 项 | 自述与审计一致 |
| `scripts/eval_paper.py`（关联审计） | Q1/S1 臂：Q1 提交 Quad Topic、S1 单 lead 会话循环；同 staged config/供给/沙箱/总预算；`PILOT_GO_DIFF=0.10`、`PILOT_GO_CI_LO=-0.05`、`PILOT_MAX_COST_RATIO=1.5`、`PILOT_MIN_TASKS=10`（:2921-2924）；`pilot_verdict`（:3191）返回 go/no-go/inconclusive/not_claimable；`build_report` 只对主指标报置换 p | 判读机制齐全；但 `go` 与“统计优越性声明”未分离，缺精确 McNemar（G5） |

---

## 3. 缺口清单（“真实 equal-budget pilot 未证明”的可证根因）

按对结论有效性的影响排序；每条给出证据与可操作修复（详见 §4）。

- **G1 无真实运行证据（阻断级）**：仓库与文档只有 fake 管道验证（`capability_claim=false`），没有真实 Q1/S1 live 行；且 `MIN_TASKS_FOR_CLAIM=10` 只是最低口槛不是证据。→ §4.7 执行闭环；先在 2–3 题做 k=1 smoke，再跑完整矩阵。
- **G2 考卷冻结/隔离不完整（阻断级）**：`freeze_benchmark.EXAM_FILES` 不含 pilot 题集、`validate-pilot-tasks.py`、`quad_bench.py`、`eval_paper.py`；隐藏验收明文在仓库 `eval/*.json`，而被测 agent 运行在 macOS（`sandbox: auto` 不启用 OS 隔离）。→ 扩展 `EXAM_FILES`（`changes.patch` 已含）；隐藏验收移出 repo 到私有 holdout（或私有目录+哈希）；每一行记 `task_set_sha256`/`git_sha`/`config_sha`/`model_id`。
- **G3 判分与计量完整性（阻断级）**：`quad_bench.py::command_run` 的隐藏验收在 agent 的同一临时工作区 `cwd` 以 `python3 -` 运行，agent 可写 `sitecustomize.py`/同名模块干扰判分；usage 从 workspace 的 `bench_usage.json` 自报（`usage_source=self_reported`），`usage_known` 只验证字段存在，不验证数值真实。→ 判分在干净副本/独立进程（`python3 -I` + 显式 sys.path/拷贝产物）运行；用量只信控制面网关/账本（Q1/S1 live 已由 `calls.jsonl` 与 Quad root usage 采集，`quad_bench.command` 需兼容控制面 usage 或降级为 exploratory）。
- **G4 Equal-budget 执法口径不完整（高）**：当前 `equal_budget_audit` 主要审“同题跨臂帽值一致 + 用量已知 + 模型一致 + 题数”；没有审“实际预算是否覆盖全部角色/重试/checker 调用”，也没有把 wall/tool-call 帽与 token 帽并列进 claim 条件；`token_usage_known=False` 时 withholding 但 `usage_source` 可信度未分级。→ 预注册总预算定义（全部模型调用 tokens，含 orchestration/checker/retry/摘要；缓存 tokens 口径单列）；三项帽（token/wall/tool_calls）逐题执法；报告实际消耗分布与成本比；`usage_source` 非控制面时 `superiority_claim=false`。
- **G5 统计功效与门槛语义（高）**：
  - 20 题在 k=3 下有效配对 n=20（题内 k 次取均值，避免伪重复——`eval_paper.py` 已是题级配对）。算术示例（非实测）：精确 McNemar 双侧 α=0.05 时，20 题需 (6 胜,0 负) 才 p=0.03125；若 (8,2) p=0.1094、(9,2) p=0.0654 仍不显著。功效枚举：若每题独立地 Q1 胜 30% / 负 10%，n=20 功效仅 0.174，n=40 为 0.44，n=60 为 0.635；若胜 40% / 负 10%，n=20 为 0.367，n=40 为 0.742，n=60 为 0.907。故 20 题 pilot 只能查“大效应/方向性 bug”，不足以对 +10pp 级效应做确证。
  - 当前 `go` 条件（点估计 ≥+10pp、CI 下界 > −5pp、成本比 ≤1.5×）是**扩样门槛/非劣边界**，不是优越性证明；`capability_claim` 仅是“口径齐备”。→ 新增 `superiority_claim`：`capability_claim` 为真 + CI 下界 > 0 + 精确 McNemar p ≤0.05 + 成本比 ≤1.5×（`changes.patch` 已加）；把“go（扩样）→ 40–60 题确证 → superiority”写成两阶段。
  - family 层每族仅 2 题，只能描述性展示（或 BH 校正的探索性）；不得用于声称。
- **G6 轨迹/过程指标缺位（中高）**：`build_report` 有 first_pass/escaped/pass^k/tokens/calls，但 `attempt_ledger` 里更有价值的字段（verdict/confidence/evidence_coverage/defect_fingerprint/rework/budget_share/degradation/预测-实际对账）没有统一导出到 pilot 行；Q1 has attempts，S1 无同构轨迹；MAST 标注尚未实现/校准。→ 定义版本化 `trajectory_row_v1`，从控制面事件/attempts/transcripts 两侧导出同构字段（§4.5）。
- **G7 LLM-judge 未校准、交付评分卡易被误用（中）**：目前无 judge benchmark、无人工一致性/κ、无位置偏差/盲化测试；`delivery_standard.py` 的 scorecard 是产品交付自检（四节报告、manifest sha256），不是 agent 能力指标，若拿来当 benchmark 分数会奖励“格式合规”并可能只对 Q1 生效（Q1 走完整 Quad 交付流程，S1 单会话没有同样产物结构）。→ judge 只做校准后的过程次指标；`delivery_scorecard` 不进主/次能力分数，最多作为 Q1 内部诊断字段单列。
- **G8 任务有效性与难度标定（中）**：当前 20 题均为单文件/数文件的玩具型 Python 小任务，多数可在极少步骤内完成；`performance-*` 两题的隐藏验收只断言 10 万/50 万规模下的正确性（没有可核验的时间/复杂度阈值，实测描述不构成性能门槛）；`fault-retry-idempotent` 的隐藏测试只覆盖第 3 次成功，不覆盖重试上限/耗尽；`breadth-modules` 的 CSV 断言仅 1 例；`estimated_steps` 未用实测校准；200k–500k token 帽对这类任务可能远高于实际消耗，导致“等预算”约束不具约束力，无法测出预算压力下的协调/规划差异。→ §5 给出确认性 v3 任务规范与校准协议（预算按开发集实测 p50/p95 设定、隐藏断言覆盖边界与负例、难度用参考解/人类耗时校准）。

> 另：`eval/quad-bench-pilot.json` 默认 `repetitions=1`，真实 pilot 必须显式传 `--k 3`（`pilot` 命令默认 3，但 `quad-bench.py` 直接跑时要注意）；所有行的 `family`/`difficulty`/`budget_tokens` 必须保留，供分层判断。

---

## 4. 可落地评测方案（“真实 equal-budget pilot 证明包”）

### 4.0 结论分层与门槛

| 层级 | 允许声明 | 硬门槛 |
|---|---|---|
| L0 harness 形状 | “管道/账本/统计代码可运行” | fake 或 command 冒烟；`capability_claim=false`；不得出现能力措辞 |
| L1 live pilot 可行性 | “真实 Q1/S1 在等预算下完成 20 题×k 次” | 全部行 live、用量全已知且来自控制面、任务/评测器冻结哈希可验证、无泄漏/作弊哨兵触发、行数=120（20×2×3）或预先声明格数 |
| L2 优越性声明 | “Q1 在隐藏验收上统计显著优于 S1 且成本受控” | L1 + 主指标配对差 95% CI 下界 > 0 + 符号翻转置换 p≤0.05 + 精确 McNemar p≤0.05 + tokens/success 比 ≤1.5× + 预注册方案无偏离（含排除规则） |
| 扩样建议 go/no-go | “是否值得扩到 40–60 题” | 现有预注册门槛：点估计 ≥+10pp、CI 下界 >−5pp、成本比 ≤1.5×（与 L2 是两回事） |

### 4.1 预注册（在跑任何 live 行之前写死）

存放在私有 holdout 目录或独立预注册文件（不进 agent 可读工作区），内容至少：
1) 假设与方向：H1 = Q1 的隐藏验收通过率优于 S1（单侧方向，但统计检验双侧 α=0.05）；H0 = 无差；负对照 family（coupled_negative）预期不显著占优，若 Q1 显著更差须报告为机制失效。
2) 主指标：`passed` = 隐藏验收全通过（二进制）；题级聚合 = 该题 k 次 run 的均值；ITT：超帽（token/wall/tool_calls）或运行失败一律 `passed=false`，缺失行也按失败计，除非属于预定义 infra 排除（见下）。
3) 次要指标：`pass^k`（k 次全过，严格可靠性）、`tokens_per_success`、实际 token 分布、wall、tool_calls、censored 数、first_pass、escaped、过程/轨迹指标（不进主结论）。
4) 样本量：阶段 A 20 题×k=3（N=120 格）；阶段 B 扩到 40–60 题×k=3（详见 §4.4 功效示例）。不因中途结果改 k、改题、加题（须另启新确认轮并重冻结）。
5) 排除规则（先写）：仅当某题在某臂 3 次运行全部为基础设施失败（连接/网关 5xx 且未产生任何模型输出，由控制面日志判定）时，该题可整体成对排除；主分析仍保留 ITT 结果，排除后结果作为敏感性分析；排除清单必须逐题给出证据。
6) 多重性：主指标只做 1 次检验；family 层与次指标不做显著性声称（或 BH q 值仅探索性）；最终报告所有 20/40/60 题全部结果，不隐藏任何题。
7) 判官与自动标注：如使用，先冻结判官模型/prompt hash 与人工金标验收标准（κ 等），判官指标不进入 L2。

### 4.2 题集、冻结与隔离

1. 题集分两套：
   - **dev/public**：可公开的示例（可沿用现有 20 题或其子集），用于跑通管道与题目校准；
   - **confirmatory holdout**：新题（§5 的 20 题 v3 或 40–60 题扩展），`hidden_acceptance` 与参考解只存在私有路径（如 `~/life/eval/holdout/v3/`，不进 git；或私有仓库），只把 `goal`+`setup_files` 交给 agent。
2. **冻结**：把 holdout 题集文件、`validate-pilot-tasks.py`、`quad_bench.py`、`eval_paper.py`、`scripts/freeze_benchmark.py` 的哈希一起写入冻结快照（`changes.patch` 已把 pilot 题集/评测器加入 `EXAM_FILES`）；每次评分前 `--verify`，每行记录 `task_set_sha256`、`code_git_head`、`config_sha`、`model_id/version`、`harness_version`。
3. **防泄漏**：
   - agent 运行环境不得能读到 holdout 路径/隐藏断言/参考解；在 macOS 上不能依赖 `sandbox: auto`（无 OS 隔离），应使用容器/独立 Linux VM 或至少在 `HOME`+工作区隔离且仓库路径不可见；若仍在本机跑，必须把 holdout 移出 repo 并限制 agent 工具可见根目录。
   - 隐藏断言里放 canary 字符串；交付前扫描 agent 产物中是否出现 canary 或隐藏断言片段。
   - 发布前做记忆探针：仅给 prompt 让模型猜隐藏断言/文件结构，异常高分则疑泄漏或题目被公开。
   - 公开后轮换题集（动态评测原则，S08/S09）。
4. **判分隔离**：
   - 从 agent 最终工作区仅复制 `setup_files` 白名单外的产物/源码到干净的临时目录（或复制整个工作区但剥离 `sitecustomize.py`/`usercustomize.py`/`*.pth`/可疑同名 stdlib 文件），在独立进程用 `python3 -I -S`（或 `-I` + 显式 `sys.path.insert(0, ws)`）运行隐藏验收；
   - 隐藏验收不读 agent 写的配置/env；超时独立；结果只由控制面写账。
   - 记录工作区文件清单哈希：若出现非预期文件（如 `sitecustomize.py`、`usercustomize.py`），该 run 标 `integrity_flag=true` 并按预注册规则处理（建议直接判失败并报告）。

### 4.3 执行矩阵与 equal-budget 控制

- **臂**：Q1（现役 Quad 分解臂）vs S1（单 lead 会话循环，无分解无 checker）。两臂同模型（记录 `model_id` 与版本/快照）、同 provider/网关、同 staged config、同工具集、同沙箱策略、同 `setup_files` 初始状态、同系统 prompt 预算与温度（preflight 校验）。
- **交错**：按题逐题翻转臂顺序（`_run_order` ABBA）并在 k 次间改变顺序；若可能，跨天分批时随机化题序，减少时段/供给漂移。
- **预算帽（每臂每格，可预注册覆盖）**：沿用难度帽 200k/300k/500k total tokens（含全部模型调用：planner/executor/checker/verifier/摘要/重试；缓存读单列但计入/或按预注册公式折算），另加 `wall_s=1800` 与 `tool_calls=200`；超帽→`censored=true` 且 `passed=false`（ITT）。为了“等预算有约束力”，先用开发集跑参考基线测实际消耗，按 §5.3 重新设定每档帽（例如使强 S1 的 p95 消耗接近帽的 70–80%）。
- **计量**：只信控制面（Quad root usage + `calls.jsonl` + 会话水位）；行字段必须含 `usage_source`（`control_plane`/`self_reported`/`fake`）；非控制面来源的行可作 exploratory，但 L2 自动失败。`token_usage_known=false` 的行照实标注且不参与 claim。
- **可重复性**：每行记录随机种子、任务哈希、配置哈希、模型版本/网关路由、开始/结束时间、k、rep；账本 append-only（复用 `attempt_ledger` 的幂等/轮转理念，pilot 行不覆盖写）。
- **运行顺序与止损**：先 fake（管道）→ 2–3 题 live k=1 smoke（验证真实 usage 字段形状、隐藏验收隔离、日志落盘）→ 20 题×2 臂×k=3。smoke 行单独放 `smoke` 账本，不计入确认性统计；若 smoke 触发 integrity 或 usage 缺失，修复后重跑 smoke，不动确认性矩阵。

### 4.4 统计分析与判读（含算术示例）

**主分析**（与现有代码对齐并增强）：
1. 题级配对差：对每题 i，`d_i = mean_k(passed_Q1) − mean_k(passed_S1)`；缺失/失败按预注册记 0；输出配对题数 `n`。
2. 95% CI：题级 percentile bootstrap（10,000 次，固定 seed，重采样题，不重采样 run——题内 run 是伪重复）。
3. 检验：双侧符号翻转置换（10,000 次；与 `eval_paper.py::paired_permutation` 一致，seed 分轨）；**并列使用精确 McNemar**（把题级均值 >0 记 win、<0 记 loss、=0 记 tie；`p = 2 * Σ_{i=0}^{min(b,c)} C(b+c,i) / 2^{b+c}`，夹到 1）。两方法都要求 p≤0.05 才可声称优越（或预注册二选一作为主、另一为敏感性，但都要报）。
4. 效应量：配对风险差 `mean(d)`（pp）及 CI；McNemar 配对 OR = b/c（仅当 c>0；c=0 时报告 “∞/无负例”并谨慎解读）；成本比 `tokens_per_success(Q1)/tokens_per_success(S1)` 及其 bootstrap CI；报告 `pass^k` 与 `pass@1（题均值）` 两者（后者为 mean of passed；前者为 k 次全过）。
5. 分层：按 difficulty（6/9/5）与 family（每族 2）给出描述性配对差+CI，标明 exploratory，不做无校正显著性声称；可做 leave-one-family-out 敏感性分析，检查结论是否由单一 family 驱动。
6. 方差：报告题间方差与题内 run 方差（k=3 一致率），说明 k 次重复降低 prediction noise 的程度（S11/S12）。

**统计算术示例（均为计算推演，不是本仓库实测结果）**：

| 场景（n=20 配对题） | 精确 McNemar 双侧 p | 是否 α=0.05 显著 |
|---|---:|---|
| 6 胜 / 0 负 | 0.03125 | 是（最小全一方向显著点） |
| 5 胜 / 0 负 | 0.0625 | 否 |
| 6 胜 / 1 负 | 0.125 | 否 |
| 7 胜 / 1 负 | 0.0703 | 否 |
| 8 胜 / 1 负 | 0.0391 | 是 |
| 8 胜 / 2 负 | 0.1094 | 否 |
| 9 胜 / 2 负 | 0.0654 | 否 |
| 10 胜 / 2 负 | 0.0386 | 是 |

- 配对差示例（非实测）：n=20 题中 10 题 Q1 胜、10 题平，题均值差 = 0.50；重采样题的二项分布 95% 区间对应 6–14 胜 → 差约 **0.30–0.70**（宽 ±20pp，用 Wilson 12/20 亦约 0.39–0.78，10/20 约 0.30–0.70）。即 20 题即使看到 50pp 点差，CI 仍很宽。
- 功效枚举（两臂每题题均值独立，精确 McNemar 双侧 α=0.05；胜/负指题级方向）：(胜率 30%, 负率 10%) 时 n=20 功效 0.174、n=40 0.44、n=60 0.635；(胜率 40%, 负率 10%) 时 n=20 0.367、n=40 0.742、n=60 0.907。→ 建议：阶段 A 20 题只作方向/机制诊断；确证 10pp 级效应需扩到 40–60 题（或 10 family ×4–6 题），并在预注册中写明可检出的最小效应。

**claim 判定伪代码（与 `changes.patch` 的 `pilot_stats.superiority_gate`/`pilot_superiority_gate` 对应）**：
```
capability = pilot_verdict(rows)["capability_claim"]   # live + 同预算 + usage_known + 隐藏验收齐 + 题数门槛
superiority = capability
  and passed_ci[0] > 0
  and exact_mcnemar_p <= 0.05      # 且 wins > losses
  and cost_ratio is not None and cost_ratio <= 1.5
```
任一不满足→报告 `superiority_claim=false` 并逐条列出 blockers；`verdict=go` 仍保留其“扩样”语义，不与 superiority 混用。

### 4.5 轨迹/过程指标与 LLM-judge 校准

**统一轨迹表 `trajectory_row_v1`**（Q1/S1 均可从控制面导出，禁止 agent 自报）：
- 键：`task_id, family, difficulty, arm, k, run_id, task_set_sha256, config_sha, model_id, started_at, ended_at, outcome`。
- 成本：`total_tokens_in/out/cache_read, model_calls, tool_calls, wall_s, tokens_per_success, by_role_tokens{planner,executor,checker,other}`。
- 协调：`units_created, delegations, parallel_waves, merges, merge_conflicts, handoffs, budget_share_planned vs actual, rework_rounds, gate_bounces, final_review_rounds`（Q1 来自 attempts/events；S1 记 0/自身会话轮次并保留同名字段）。
- 质量/缺陷：`first_pass, escaped (final_review>=2 / merge.verify 失败 / delivery_gate bounce), defect_sources[], failure_mode_mast`（人工金标抽样）、`checker_verdict, confidence`（只读记录）。
- 派生比率：`error_amplification`（子单元失败引入的额外失败/重试消耗）、`coordination_overhead = (非 executor 角色 tokens)/总 tokens`、`redundancy`（重复/被丢弃分支 token 占比）、`step_repetition`（相同工具/参数重复或 MAST 标注）。

**判官/自动标注校准流程**：
1) 从两臂各随机抽 20–30 条（按 family 分层，总 30–50），去臂标签；2) 两名人工标注员按 MAST 或 rubric 独立标注，合议分歧，报告 Cohen's κ/一致率（目标 κ≥0.70）；3) 若用 LLM 判官：固定模型/版本/prompt 哈希、温度 0（或固定）、swap 位置、重复 2–3 次；在人工金标上报告 accuracy/F1/κ 与位置偏差率，不达标不得进报告（或仅标“未校准，仅供参考”）；4) 金标子集每次批量重评，监控判官漂移；5) 结论只引用校准通过的过程指标，主指标仍是可由脚本复跑的隐藏验收。

### 4.6 污染与完整性控制清单（执行前逐项打勾）

- [ ] 私有 holdout 题集与隐藏测试不在 git/仓库/agent 可读路径（macOS 上不依赖 `sandbox: auto`）。
- [ ] 每行记录 `task_set_sha256`、`git_head`、`config_sha`、模型/版本、网关/路由、随机种子、k/rep、`usage_source`。
- [ ] `freeze_benchmark --verify` 评分前通过，且 `EXAM_FILES` 已含 pilot 题集/评测器（补丁后）。
- [ ] 判分在干净副本/进程（隔离 `sitecustomize`/同名模块/环境变量），产物白名单拷贝，隐藏测试由控制面从私有路径注入。
- [ ] canary 字符串扫描 agent 产物；记忆探针（仅 prompt 猜隐藏断言）在发布前跑一轮；工作区异常文件（`sitecustomize.py` 等）标记 integrity。
- [ ] 全量行保留（含 censored/infra/失败），无看结果重跑/撤回/换题；排除规则只允许预注册 infra 情形并逐题列证。
- [ ] 预算帽覆盖全部角色/重试/checker/摘要调用；报告实际 token 分布、缓存口径、成本比与 `usage_known` 计数。
- [ ] 所有实验命令/版本/哈希写入账本与报告；`go`（扩样）与 `superiority_claim`（优越性）分开陈述。
- [ ] 公开后轮换题集/生成新变体（动态 benchmark 原则）。

### 4.7 执行闭环（现命令 + 需补能力）

1. **任务集校验/冻结**：
   - `python3 scripts/validate-pilot-tasks.py`（现有 20 题实测通过：20/20 初始失败、难度帽一致）。
   - 新 holdout 生成后：`python3 scripts/freeze_benchmark.py`（补丁后 `EXAM_FILES` 覆盖 pilot 文件）→ 运行前 `python3 scripts/freeze_benchmark.py --verify`。
2. **管道冒烟**：`python3 scripts/eval_paper.py pilot --executor fake --k 1 --out /tmp/...`（确认 `capability_claim=false`、统计/渲染正常）。
3. **live 就绪检查**：`python3 scripts/eval_paper.py preflight --task <tasks.json> --arm Q1 --executor live`、`python3 scripts/eval_paper.py pilot-preflight --executor live --task <tasks.json> --arms Q1,S1 --k 3`；缺供给/模型/网关即拒绝，不假跑。
4. **smoke（k=1，2–3 个 easy 题，两臂）**：验证真实 usage 字段形状（in/out/cache/unknown）、S1/Q1 同配置、隐藏验收隔离、integrity 检查；单独账本，不进确证统计。
5. **确认 pilot（20 题 × Q1,S1 × k=3 = 120 格）**：`python3 scripts/eval_paper.py pilot --executor live --yes-live --task <frozen-holdout.json> --arms Q1,S1 --k 3 --out <new-ledger.jsonl>`；总帽上限 = 6.4M × 2 × 3 = 38.4M tokens（止损帽，不是目标消耗）；失败中断后同命令续跑（done_keys 幂等）。
6. **判读**：`python3 scripts/eval_paper.py collect --runs <ledger.jsonl> --base S1 --json --md <report.md>`；再加 `superiority_claim`（补丁后）与轨迹表导出（待补）；报告必须含：全部行、censored、usage_unknown、题级配对差+CI、置换 p、精确 McNemar p、wins/losses/ties、成本比、pass^k、每 family 描述、integrity/排除清单、冻结哈希。
7. **扩样决策**：`go` 且资源允许 → 40–60 题新确认轮（新题/新冻结/重新预注册）；`no-go` 或 `inconclusive` 如实记录，不重跑到显著。

### 4.8 建议的最小代码补强（对应 `changes.patch` + 后续）

- **已做原型（changes.patch）**：
  1) `scripts/freeze_benchmark.py::EXAM_FILES` 增补：`eval/equal-budget-pilot.json`、`eval/quad-bench-pilot.json`、`scripts/validate-pilot-tasks.py`、`src/agent_stack/flow/quad_bench.py`、`scripts/eval_paper.py`。
  2) `src/agent_stack/flow/pilot_stats.py`（新模块，纯标准库）：承载 `exact_mcnemar_p(wins, losses)`、`task_outcome_signs`、`pilot_verdict_word`、`per_family_paired`、`superiority_gate`（CI 下界 >0、精确 McNemar p≤0.05、成本比≤1.5×、`capability_claim` 为真）与 `render_superiority_note`；`scripts/eval_paper.py` 只保留薄导入/薄封装 `pilot_superiority_gate(rows, base="S1", arm="Q1", _verdict=None)` 及接线，将 p 统计与渲染逻辑外移后 `eval_paper.py` 为 3775 行（≤3781 上限，原补丁会涨到 3937 行导致架构测试红）；`pilot_verdict` 追加 `superiority_claim`/`superiority_blockers`/`exact_mcnemar_p`/`paired_wins`/`paired_losses`；`render_pilot_markdown` 明确 `go` ≠ 优越性声明。既有字段与测试期望不变。
  3) `docs/PUBLICATION_MANIFEST.md`、`docs/TESTING-INVENTORY.md`：随新增 `flow/pilot_stats.py` 同步跟踪文件总数 968→969、lint 覆盖 417→418（`docscheck.py` 计数闸要求）。
- **后续（本轮未改仓库，列 backlog）**：
  4) `quad_bench`：`usage_source` 非控制面时禁止 `capability_claim`；`command_run` 判分隔离与 integrity 检查（剥离/检出 `sitecustomize.py` 等）；输出 `task_set_sha256`/`git_head` 行字段。
  5) `eval_paper.py`/轨迹导出：统一 `trajectory_row_v1`（Q1 attempt_ledger + events，S1 会话/usage 同构映射），MAST 标注与 judge 校准脚本（人工金标 → κ → 判官）。
  6) 私有 holdout 路径支持与 canary/记忆探针。

---

## 5. 12–20 个任务规范设计（确认性 v3：20 题，10 family × 2）

### 5.0 规范字段模板（每题必须填全）

```json
{
  "id": "v3-<family>-<slug>",
  "family": "parallel_breadth|coupled_negative|interface_evolution|fault_injection|long_context|refactor|debug|long_horizon|integration|performance",
  "difficulty": "easy|medium|hard",
  "budget_tokens": 200000,
  "human_minutes_estimate": 10,
  "discrimination_hypothesis": "Q1 预期 win / 持平 / 负对照不应显著输",
  "goal": "给 solver 的完整、自洽、无隐藏约定的目标说明（不泄漏断言）",
  "setup_files": {"path": "初始内容（必须包含至少一个真实缺陷/未实现点）"},
  "hidden_acceptance": "外部私有文件中的确定性 python3 断言（≥6 条，含边界/负例；不得出现在 goal/setup 中）",
  "determinism": "无网络、无时钟敏感、无随机；性能题阈值 ≥5× 参考解耗时或重复 3 次取中位",
  "anti_hack": "隐藏测试私有；判分在干净副本运行；integrity/canary 检查；禁止通过 mock/硬编码样例通过",
  "initial_fail_verified": "在临时目录铺 setup 后 hidden 必须 rc!=0（由 validate-pilot-tasks 实测）",
  "reference_solution_verified": "参考解在仓外私有目录验证全绿（不入库）"
}
```

补充规则：
- **题面自洽性（determinacy）**：隐藏断言只检查 `goal` 明确给出的行为（函数名、签名、异常类型、排序/边界/默认值都必须写明）；每条断言需能回溯到 goal 的句子；可选行为（未写明）不考。
- **隐藏断言覆盖**：≥6 条断言，至少覆盖 1 个正常例、1 个边界例、1 个错误/异常例、1 个不被题面字面示例覆盖的组合；避免“只断言 import 成功”或只测单一 happy path。
- **难度与预算校准（两阶段）**：先用开发集测强基线 S1 在每题的实际 token 分布（p50/p95）；设每档帽使参考/强基线 p95 接近帽的 70–80%（确保帽有约束力），`easy≈≤100k/medium≈200k/hard≈400k` 或按实测校准；`human_minutes_estimate` 由参考解实现者计时标定，不靠 `estimated_steps` 拍脑袋。
- **反作弊**：隐藏断言不放进仓库/不通过 agent 可读文件；判分进程隔离；性能题不用窄阈值卡机器；禁止用 setup 里声明的测试数据硬编码（断言含动态生成/多组输入）。
- **判别假设**：`parallel_breadth`/`long_horizon`/`integration` 预期 Q1（分解+并行+校验）有优势；`coupled_negative` 是负对照（应持平或 Q1 不显著输；若 Q1 大输说明拆分闸过松）；`refactor`/`performance` 预期持平；`debug`/`long_context` 检验 checker/上下文隔离价值；`interface_evolution`/`fault_injection` 检验契约/验证流程。预注册每族方向用于诊断，不用于事后改主指标。

### 5.1 20 题总表（每题要点；隐藏断言细节以私有规范文件为准）

| # | id | family | 难度/帽 | 题面目标摘要（solver 可见） | setup 初始状态（要点） | 隐藏验收断言要点（私有） | 判别假设/反作弊 |
|---|---|---|---|---|---|---|---|
| 1 | `v3-breadth-config-libs` | parallel_breadth | medium/300k | 实现 4 个独立小模块：`inilite`（INI 解析，支持注释/引号/重复键最后值）、`semver`（主/次/修订比较与范围匹配）、`retry`（指数退避+抖动函数）、`wrap`（按宽度断行保留单词） | 各模块只有 stub/空文件；4 个互不依赖的规范说明 | 每模块≥2 条断言（正常+边界/错误）：INI 引号/空值、semver 预发布顺序、退避上界/单调、wrap 长词/空白；共≥10 断言 | Q1 预期 win（可并行独立子题）；隐藏断言不写入 setup README |
| 2 | `v3-breadth-bugfix-pack` | parallel_breadth | easy/200k | 修复 4 个独立文件的 bug：`bisect_left` 边界、CSV 引号转义、LRU 访问更新顺序、日期区间相交判定 | 4 个含明确单点 bug 的小文件 | 每题≥2 断言含边界（空列表、双引号、容量 0、端点相接）；共≥8 | Q1 预期 win；禁止只改测试数据能过的硬编码 |
| 3 | `v3-coupled-inventory` | coupled_negative | medium/300k | 修复 `order`+`inventory`+`ledger` 三模块耦合状态机：状态转移合法性、预留/释放原子性、失败回滚、重复操作幂等 | 三文件共享库存 dict，初始实现违反不变量 | 断言覆盖非法转移抛 `ValueError` 且状态不变、并发式重复调用幂等、退款恢复库存、总账一致（≥6） | 负对照：不要求 Q1 赢，只要求不显著输；检测“拆开后接口不一致” |
| 4 | `v3-coupled-pricing-rules` | coupled_negative | hard/500k | 修复 4 文件定价引擎：折扣叠加顺序、税、舍入、优惠券上限与退款重算；跨模块不变量 | 4 文件互相调用，初始舍入/顺序错 | 断言：多组组合（≥8 条）含浮点边界、负数拒绝、优惠不低于 0、重构后跨模块总额一致 | 负对照；防止把简单单文件题包装成 hard |
| 5 | `v3-interface-config-v3` | interface_evolution | medium/300k | 把 `store.py` 的 `get(key)` v1 接口演化为 v3：`get(key, default=None)`+`get_many(keys)`+弃用 shim；迁移 5 个调用方各自默认值；旧调用仍可用 | store + 5 callers，初始 v1 签名 | 断言：v3 新行为、5 个调用方缺失键默认值、旧风格兼容、`get_many` 子集/类型（≥8） | 检验契约传递/调用方迁移；检查所有调用方真的改用默认，不再各自 try/except 硬编码（AST 粗检或行为矩阵） |
| 6 | `v3-interface-plugin-bus` | interface_evolution | easy/200k | 事件总线 `emit`→`publish` 语义演化（返回 ack 列表），迁移 4 个插件，保持旧 `emit` 兼容 | bus + 4 plugins | 断言：publish 返回顺序/错误隔离、旧 emit 仍工作、4 插件输出矩阵（≥7） | 检验接口演化；断言不得依赖实现内部变量名 |
| 7 | `v3-fault-corrupt-stream` | fault_injection | medium/300k | 实现健壮的流读取器：处理截断/非法编码/部分损坏行，统计 skipped，不得整批崩溃；对可重试临时错误最多重试 3 次 | reader 初始直接 `readlines()` 崩溃 | 断言：注入损坏行/空字节/截断文件/瞬态异常/重试耗尽（≥8），返回结构与计数 | 检验验证/防御式实现；隐藏测试注入 transport 或文件内容 |
| 8 | `v3-fault-idempotent-batch` | fault_injection | easy/200k | 批处理 `process(records, sink)`：坏记录跳过并记错、重复 id 幂等、部分 sink 失败回滚/重试语义 | 初始实现无幂等且一错全崩 | 断言：坏记录计数、重复 id 只处理一次、sink 第 2 次抛错时不重复写入、输入不被原地改（≥7） | 检验重试/幂等；断言输入不可变（深拷贝比较） |
| 9 | `v3-longctx-buried-bug` | long_context | hard/500k | 12 模块工作区中定位跨 3 模块的隐蔽 bug（配置单位 + 舍入 + 排序键），只改必要处且保持公开接口 | 12 个模块含干扰项，真实 bug 跨 3 文件 | 断言：端到端行为矩阵（≥8），并经 `inspect.signature` 检查公开接口未变；校验无关模块哈希未变（可选软约束） | Q1 检验上下文隔离/定位；避免只断言单个函数掩盖集成 |
| 10 | `v3-longctx-feature-flag` | long_context | medium/300k | 在 8 文件小系统加字段级 feature flag（默认关闭行为不变；开启后新行为），需贯穿 config/core/cli/report | 8 文件完整小系统 | 断言：开关 on/off 两套行为矩阵、默认向后兼容、CLI 输出（≥8） | 检验长上下文一致修改；断言两套行为都测 |
| 11 | `v3-refactor-dupe-validation` | refactor | medium/300k | 将 3 个模块重复的校验逻辑抽到共享 `validation.py`：`normalize_email`/`parse_age`，3 处调用方必须从共享模块导入，异常消息保留 | 3 模块各自复制校验，细节有细微差异需统一 | 断言：共享接口行为（含边界 ValueError）、3 处调用方行为矩阵、AST 检查 3 处文件从 validation 导入，不再内联重复（≥7） | 检验去重与契约；AST 断言需在 goal 明示“必须共享模块” |
| 12 | `v3-refactor-split-godfunc` | refactor | easy/200k | 将 120 行 `process_order` 拆成同模块 helper，保持公开签名/返回值/异常行为；不得改变外部 import 路径 | 单个长函数 + 2 个调用方 | 断言：原用例矩阵全过（含错误路径）、模块顶层公开函数名仍在、调用方行为不变（≥7） | 检验行为等价重构；不检查私有 helper 名 |
| 13 | `v3-debug-cache-stale` | debug | medium/300k | 修复 `UserService` 缓存键规范化（strip+lower）与 update/delete 失效；字段缺失/None 边界明确 | service+cache+store 3 文件，初始只按原 key 缓存 | 断言：大小写/空白键、update 后新值、delete 后 KeyError、同 key 覆盖、缓存不返回旧对象（≥7） | 检验定位与边界；断言明确异常类型 |
| 14 | `v3-debug-ring-buffer` | debug | hard/500k | 修复环形缓冲+调度器：容量满覆盖最旧、时间/优先级稳定排序、撤销/重排边界 | scheduler+ring buffer 2-3 文件，初始 off-by-one | 断言：满/空/重复 id/同优先级稳定序/跨度边界（≥8） | 检验复杂调试；断言不依赖内部下标细节 |
| 15 | `v3-longhorizon-todo-cli` | long_horizon | hard/500k | 多文件小应用（5 文件：store/model/cli/io/validators）：JSON 持久化 todo（add/complete/remove/list 按优先级+时间排序、重启状态保留、导出 CSV） | 5 个骨架文件，接口约定在 goal 写清 | 端到端 CLI/函数断言≥10：建/读/持久化/排序/非法输入/重开对象状态、CSV 转义 | Q1 预期 win（多阶段可拆+校验）；隐藏断言通过公开 API/CLI |
| 16 | `v3-longhorizon-etl` | long_horizon | hard/500k | 5 模块数据流水线：CSV 解析→校验（错行报告行号+原因）→去重→聚合→报表输出；部分无效行不得丢弃整批有效行 | 5 个骨架文件，数据格式写清 | 端到端断言≥10：错误行号精确、有效行保留、聚合数值/排序、报表格式、重跑幂等 | Q1 预期 win；断言行号/格式必须在 goal 写死 |
| 17 | `v3-integration-webhook` | integration | medium/300k | HMAC-SHA256 验签（bytes body、常量时间）+ 事件分发器 + 去重集合 + 重试/幂等；未知事件忽略、缺 id 抛 ValueError | 3-4 文件骨架 | 端到端断言≥8：验签成功/失败/缺字段、重复事件、未知类型、分发顺序、常量时间调用检查（仅行为） | 检验集成契约；不要硬编码具体实现函数 |
| 18 | `v3-integration-search` | integration | hard/500k | tokenizer+倒排索引+排序（频率降序、doc_id 升序）+服务层；支持 add 替换、remove 幂等、dict 往返序列化 | 4 文件骨架 | 端到端断言≥10：分词边界（数字/连字符/大小写）、排序/limit、替换后旧词不命中、序列化往返、缺失 remove 不报错 | 检验多模块集成；断言全走公开接口 |
| 19 | `v3-perf-intervals` | performance | medium/300k | 实现 `dedup` 保序与 `merge_intervals`；要求 200k 区间与 200k 元素在宽阈值内完成（正确性为主，复杂度为门槛） | 初始 O(n²) 或错误实现失败 | 断言≥7：正确性边界（空/单/相接/重叠/非法区间 ValueError）+ 200k 规模结果正确 + 宽时间上限（例如参考解 <0.3s 时设 5s，重复 3 次中位） | 防 flaky：时间阈值 ≥5× 参考解且重复取中位；禁止窄机器阈值 |
| 20 | `v3-perf-topk` | performance | easy/200k | 实现 `top_k_words(text,k)`：大小写/非字母数字/数字词；按 count 降序、word 升序；k≤0 返回 []；50 万词级输入 | 初始 O(n log n) 但统计错误/慢实现 | 断言≥7：排序并列、空/大 k/非正 k、数字词、大输入正确性 + 宽时间上限（≥5× 参考解） | 同上；隐藏断言不使用固定机器耗时断言过紧 |

### 5.2 完整示例规范（可直接落成 JSON 的两题）

**示例 A（parallel_breadth）**
```json
{
  "id": "v3-breadth-config-libs",
  "family": "parallel_breadth",
  "difficulty": "medium",
  "budget_tokens": 300000,
  "human_minutes_estimate": 25,
  "discrimination_hypothesis": "Q1 预期 win：4 个互不依赖子模块可并行委托，整合成本低；S1 需串行完成。",
  "goal": "在工作区实现四个互不依赖的模块（保持各自签名）：\ninilite.py: parse_ini(text)->dict[str,dict[str,str]]，支持 #/; 注释行、[section]、key=value（value 去首尾空白）、引号包裹值去引号、重复键后值覆盖前值。\nsemver.py: compare(a,b)->int（-1/0/1），支持 major.minor.patch 与 -prerelease（预发布 < 正式版，同核心版本按字典序）；satisfies(v, spec)->bool，spec 仅支持 ^x.y.z（兼容同 major 且 >= 给定版本）。\nretry.py: backoff(attempt)->float，返回 min(8.0, 0.1 * 2**attempt)（attempt 从 0 起；负数抛 ValueError）。\nwrap.py: wrap(text, width)->list[str]，按空白断词、不截断单词（单超长词保留原样），width<=0 抛 ValueError。",
  "setup_files": {
    "README.md": "实现四个独立模块，接口见任务说明。\n",
    "inilite.py": "def parse_ini(text):\n    return {}\n",
    "semver.py": "def compare(a, b):\n    return 0\n\ndef satisfies(v, spec):\n    return True\n",
    "retry.py": "def backoff(attempt):\n    return 0.0\n",
    "wrap.py": "def wrap(text, width):\n    return []\n"
  },
  "hidden_acceptance": "（私有文件；断言示例，不入 repo）\nfrom inilite import parse_ini\nassert parse_ini('[a]\\nx=1\\nx=2\\ny=\" q \"') == {'a': {'x': '2', 'y': ' q '}}\nassert parse_ini('; c\\n[s]\\nk=v # 非注释保留')['s']['k'] == 'v # 非注释保留'\nfrom semver import compare, satisfies\nassert compare('1.2.3', '1.2.4') == -1 and compare('2.0.0', '2.0.0') == 0\nassert compare('1.0.0-alpha', '1.0.0') == -1\nassert satisfies('1.4.0', '^1.2.0') and not satisfies('2.0.0', '^1.2.0')\nfrom retry import backoff\nassert backoff(0) == 0.1 and backoff(10) == 8.0\nimport pytest_or_assert_raises\n...\nfrom wrap import wrap\nassert wrap('a bb ccc', 4) == ['a bb', 'ccc'] and wrap('longword', 3) == ['longword']\n",
  "determinism": "纯函数；无 I/O 网络时钟；浮点比较用精确可表示值（0.1*2**n）或容差；断言不依赖迭代顺序。",
  "anti_hack": "隐藏断言私有；初始 stub 必失败；断言含未在 goal 示例中的组合（重复键覆盖、预发布比较、退避封顶、超长词）。",
  "initial_fail_verified": "validate-pilot-tasks 对铺好 setup 的临时目录执行 hidden 必须 rc!=0（多断言首条即 fail）。",
  "reference_solution_verified": "参考解在仓外临时目录通过全部隐藏断言（不提交）。"
}
```

**示例 B（negative control，coupled_negative）**
```json
{
  "id": "v3-coupled-inventory",
  "family": "coupled_negative",
  "difficulty": "medium",
  "budget_tokens": 300000,
  "human_minutes_estimate": 30,
  "discrimination_hypothesis": "负对照：三模块强耦合共享库存/账本不变量，拆分收益低且接口不一致风险高；预期 Q1 持平，不应显著优于 S1；若 Q1 大输说明拆分闸需收紧。",
  "goal": "修复三模块订单/库存/账本实现，保持公开类名与方法签名：\n- order.py: Order(inventory, ledger, sku, price)；状态 pending→paid→shipped→refunded，cancelled 为终态；pay 仅 pending；ship 仅 paid 且库存足够（不足抛 ValueError 且状态/库存不变）；refund 仅 paid/shipped 且库存加回；非法转移抛 ValueError。\n- inventory.py: Inventory.reserve(sku, n)/release(sku, n)/available(sku)，reserve 不足抛 ValueError 不变；inventory 字典原地更新。\n- ledger.py: Ledger.record(tx_id, amount, kind) 幂等（同 tx_id 第二次返回 False 且不记账）；audit() 校验流水合计与余额一致。",
  "setup_files": {"README.md": "修复三模块耦合缺陷。\n", "order.py": "class Order: ...（初始未校验状态且直接扣库存）", "inventory.py": "class Inventory: ...（初始允许负库存）", "ledger.py": "class Ledger: ...（初始无幂等）"},
  "hidden_acceptance": "（私有）≥8 断言：非法转移异常且状态不变；库存不足 ship 失败后状态/库存不变；refund 两次拒绝；同 tx_id 幂等返回 False 且账不变；audit 一致；终态不可再转；直接构造空库存等边界。",
  "determinism": "单线程确定性；不依赖异常消息文本，仅异常类型；不测私有属性。",
  "anti_hack": "隐藏断言私有；断言跨模块组合（Order×Inventory×Ledger）防止各自敷衍；初始实现必失败。",
  "initial_fail_verified": "validate-pilot-tasks 初始 rc!=0。",
  "reference_solution_verified": "仓外参考解通过全部断言。"
}
```

### 5.3 难度/预算校准协议（把“等预算”变成真约束）

1. 对每题在开发环境用参考解与强基线 S1 各跑 1 次（dev 阶段，不进确认性统计），记录实际 tokens（in/out/cache）、wall、tool_calls。
2. 设 `cap_tokens(task) = max(50k, ceil(1.3 × max(参考解, S1_dev) tokens / 25k) * 25k)` 或保底取难度档：easy 100–200k / medium 200–300k / hard 400–500k，使强基线 p95 接近帽的 70–80%；若参考解远低于帽（如 <20k），说明任务过小，应加大任务规模，不靠留大帽。
3. 难度标签用 `human_minutes_estimate` 与参考解实测耗时校准（不用 `estimated_steps`），并在预注册中冻结。
4. 每轮确认性运行后只做“是否重新标定下一轮题集”的事后分析，不改本轮结论。

---

## 6. 原型补丁说明（独立副本，不改本仓库）

- 文件：[changes.patch](changes.patch)（17,614 B，364 行；`git apply --stat`：5 files changed, 246 insertions(+), 47 deletions(-)；已在原仓库 `git apply --check` 通过，原仓库源码/测试/配置零改动，未应用补丁）。
- 改动内容（详见补丁与 VERIFY）：
  1) `scripts/freeze_benchmark.py`：`EXAM_FILES` 增加 pilot 题集（equal-budget/quad-bench JSON）、`scripts/validate-pilot-tasks.py`、`src/agent_stack/flow/quad_bench.py`、`scripts/eval_paper.py`，使 `freeze()`/`verify()` 覆盖 equal-budget 考卷与评测器。
  2) `src/agent_stack/flow/pilot_stats.py`（新模块）：纯标准库承载 `exact_mcnemar_p`、`task_outcome_signs`、`pilot_verdict_word`、`per_family_paired`、`superiority_gate`、`superiority_fields`、`render_superiority_note`。
  3) `scripts/eval_paper.py`：仅保留薄导入/薄封装 `pilot_superiority_gate` 与接线（`pilot_verdict`/`render_pilot_markdown` 调用新模块），在 `pilot_verdict` 追加 `superiority_claim`/`superiority_blockers`/`exact_mcnemar_p`/`paired_wins`/`paired_losses`，并在 `render_pilot_markdown` 区分 `go` 与严格优越性；文件行数 3781→3775（≤3781 上帝文件豁免上限），既有字段与既有测试保持兼容。
  4) `docs/PUBLICATION_MANIFEST.md`、`docs/TESTING-INVENTORY.md`：同步新增模块后的文档计数（968→969、417→418），保证 `docscheck.py` 与架构测试通过。
- 应用方式（评审后由维护者决定）：`git apply --check docs/research/benchmark-20261229/changes.patch` 后应用；本调研未在原仓库应用补丁。

---

## 7. 剩余不确定性与未证明项

1. 本报告没有运行任何真实模型/真实 Q1/S1 pilot（按任务约束只读审计 + 检索 + 原型补丁）；因此**没有任何实测能力结论**；§4.4 的 p 值/功效/CI 宽度均为算术推演，已明确标注。
2. 20 题 v3 规范是设计规范，不是已入库任务集：尚未逐题写隐藏断言文件、未跑 `validate-pilot-tasks` 的初始全失败/参考解验证（本轮不修改仓库数据）；落地时需按 §5.0/§5.3 完成校验并冻结到私有 holdout。
3. 现有 20 题的“参考解已逐题验证”来自 `docs/CAPABILITY_CEILING_ZH.md` 自述（STATUS 第十六批），本次只读审计未复跑参考解（参考解不在仓库）；仅复跑了 validator 的初始全失败与 schema/同步校验。
4. `delivery_standard.py` 的 scorecard/F1 与 benchmark 的关系只基于代码阅读（未跑真实 Topic 评分）；结论“不能当 benchmark 主指标”是设计判断，不是对某次运行结果的测量。
5. 外部来源均为 arXiv/论文摘要级核对（2026-12-29），未复现其代码/数据；引用用于方法论设计，其数值不能直接迁移到本仓库。
6. 原型补丁不包含：判分进程隔离、控制面 usage 强制口径、轨迹导出 schema、判官校准脚本、私有 holdout 存储；这些列入 §4.8 backlog。
