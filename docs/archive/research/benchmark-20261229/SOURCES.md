# SOURCES — 2025–2026 Agent / 多 Agent 评测方法检索记录

- 检索日期：2026-12-29（UTC+8）。
- 检索方式：先用通用搜索定位候选，再对每条候选打开 arXiv abs 页面（`web_fetch`）逐条核对标题、作者、提交/修订日期与摘要原文；结论只引用核对到的摘要/正文片段。
- 入选标准：2025-01 至 2026-12 公开可核验的论文/技术报告；主题覆盖 benchmark 设计、equal-budget 对照、trajectory/process metrics、LLM-as-judge 校准、统计显著性与污染控制。共 19 条。
- 说明：本表不含无法打开原文核验的二手转述；2024 年经典（如 LiveBench、Chatbot Arena）未计入 19 条主来源，仅在需要背景时另行标注。

## 速查表

| 编号 | 主题 | 文献（第一作者，年份） | 链接 | 关键可核验事实 | 本报告用途 |
|---|---|---|---|---|---|
| S01 | 多 Agent 失败/轨迹 | Cemri et al., 2025（v3 2025-10） | https://arxiv.org/abs/2503.13657 | MAST：3 大类 14 种失败模式；1600+ 条 7 框架轨迹标注；人标注者一致性 κ=0.88；LLM-as-a-Judge 标注流水线与人工高一致；NeurIPS 2025 D&B | 轨迹失败分类（MAST）与人工标注校准范式 |
| S02 | 轨迹错误定位 | Deshpande et al., 2025 | https://arxiv.org/abs/2505.08638 | TRAIL：148 条人工标注 agent 轨迹（GAIA/SWE-bench，单/多 agent）、841 个错误；摘要称最佳 Gemini-2.5-pro 在 TRAIL 上仅 11% | 说明未校准 LLM 评委做轨迹定位不可靠 |
| S03 | 轨迹自动评判评测 | Lù et al., 2025（v2 2025-10） | https://arxiv.org/abs/2504.08942 | AgentRewardBench：1302 条轨迹、5 benchmark、4 LLM；评了 12 个 LLM 评委，没有一个在所有 benchmark 上最优；规则评测低估成功率 | 轨迹指标/LLM 评委必须做 meta-evaluation；规则与判官各有偏差 |
| S04 |  rubric + LLM 判官 | Starace et al., 2025 | https://arxiv.org/abs/2504.01848 | PaperBench：20 篇 ICML 论文复现、8316 个可评分小任务；rubric 与原作者共建；单独建 judge benchmark 评估判官；最佳 agent 21.0%，人类 PhD 子集 41.4% | 任务分解 rubric + 判官单独验收的模板 |
| S05 | 在线 Agent 评测/判官 | Xue et al., 2025（v4 2025-10，COLM 2025） | https://arxiv.org/abs/2504.01382 | Online-Mind2Web：300 题/136 网站；LLM-as-a-Judge 与人类判断约 85% 一致；报告多次重跑检查判官稳健性 | 判官与人类一致性目标、重复评估 |
| S06 | 污染抗性 benchmark | Deng et al., 2025（v2 2025-11） | https://arxiv.org/abs/2509.16941 | SWE-Bench Pro：1865 题/41 仓库，分 public（11 仓）/held-out（12 仓）/commercial（18 私有仓）三档；统一 scaffold；按轨迹聚类失败模式 | 私有 holdout 切分与统一 scaffold 对照设计 |
| S07 | 基准记忆/污染诊断 | Liang et al., 2025（v4 2025-12） | https://arxiv.org/abs/2506.12286 | The SWE-Bench Illusion：只看 issue 描述识别 bug 文件路径，SWE-Bench 上最高 76%，非 SWE-Bench 仓库仅 53%；函数复现 5-gram 相似度最高 35% vs 18% | 污染/记忆诊断探针与私有新题必要性 |
| S08 | 静态→动态评测综述 | Chen et al., 2025（v2 2025-09） | https://arxiv.org/abs/2502.17521 | 系统梳理数据污染与静态→动态 benchmark 方法，提出动态 benchmark 的设计原则并指出既有方法局限 | 动态轮换/私有题池/时效控制的设计依据 |
| S09 | 排行榜偏差 | Singh et al., 2025（v2 2025-05） | https://arxiv.org/abs/2504.20879 | The Leaderboard Illusion：私有测试、选择性披露/撤回、数据访问不对称（Google 19.2%、OpenAI 20.4% 对战数据 vs 83 个开源模型合计 29.7%）导致榜单失真 | 预注册、全量报告、禁止看结果重跑 |
| S10 | 小样本统计 | Bowyer et al., 2025（ICML 2025 Spotlight Position） | https://arxiv.org/abs/2503.01747 | 少于“几百个数据点”时 CLT 置信区间会显著低估不确定性（区间过窄）；推荐 bootstrap/Bayesian 方法 | 20 题 pilot 不得用 CLT/正态近似 |
| S11 | 模型+数据双源方差 | Sälevä et al., 2025（IJCNLP-AACL 2025） | https://arxiv.org/abs/2509.22612 | 重采样方法量化模型侧与数据侧两类方差；同时计入两者才能避免严重低估复现变异性；可给排行榜成对差与排名不确定性 | 题级 + 运行级分层不确定性与配对差 |
| S12 | LLM 评测噪声分解 | Wang, 2025（v3 2026-10） | https://arxiv.org/abs/2512.21326 | 定义 prediction noise / data noise / total noise；all-pairs paired 方法；配对 prediction noise 通常大于 data noise，多次平均可提高统计功效 | k 次重复取均值、配对分析、功效来源 |
| S13 | Equal-budget 多 Agent | Tran & Kiela, 2026 | https://arxiv.org/abs/2604.02460 | 固定 thinking token 预算下，3 个模型家族 × 5 种 MAS 架构：SAS 在多跳推理上匹配或优于 MAS；指认 API 预算控制与 benchmark 伪影会夸大 MAS 收益 | equal-budget 必须显式归一计算并审预算计量伪影 |
| S14 | 多 Agent 缩放律 | Kim et al., 2025（v3 2026-04） | https://arxiv.org/abs/2512.08296 | 260 配置、6 benchmark、5 架构、3 模型家族；标准化工具/prompt/compute 隔离架构效应；相对单 agent 变化 +80.8% 到 −70.0%；协调指标（效率/开销/错误放大/冗余） | 固定工具/prompt/预算；过程协调指标与 task-architecture 对齐 |
| S15 | 等推理成本对照 | Dylan et al., 2026 | https://arxiv.org/abs/2609.04217 | 固定模型调用总次数（iso-call）：ALFWorld n=134，团队 0.769 vs 单 agent 0.754，Δ=+0.015，p=0.80，但团队用 1.8× 调用；价值几乎全来自 executor | 等成本对照、统计不可分、成本比必报 |
| S16 | 单/多 Agent 对比 | Gao et al., 2025 | https://arxiv.org/abs/2505.18286 | 跨多应用实证比较 MAS 与 SAS；随 LLM 能力提升 MAS 相对收益缩小；提出定位 MAS 错误 agent 的机制与混合级联（精度 +1.1–12%，成本最多 −20%） | SAS 基线必须足够强；按任务类型预注册架构假设 |
| S17 | 配对显著性 | Tian et al., 2025（v2 2025-10） | https://arxiv.org/abs/2509.23537 | 多轮多 Agent 编排 vs 单 LLM；对配对差异使用精确 McNemar 检验；消融显示公开作者/实时投票造成 self-voting/herding | 题级配对二元主指标用精确 McNemar |
| S18 | 判官校准/位置偏差 | Li et al., 2025 | https://arxiv.org/abs/2510.00263 | 将 autorater 校准到偏好分布：分布匹配目标让口头概率更对齐、校准改善且位置偏差显著降低，同时不伤客观任务 | LLM 评委的概率校准与位置偏差控制 |
| S19 | 长任务难度标定 | METR（arXiv abs 元数据 2026-07 修订），2025 | https://arxiv.org/abs/2503.14499 | 提出 50% 任务完成时间视界：以人类专家完成时间表示 AI 以 50% 成功率能完成的任务时长；覆盖 RE-Bench/HCAST + 66 个新短任务 | 用“人类耗时/步骤”标定难度，不用主观 estimated_steps |

## 按主题归纳（与 REPORT 的映射）

### A. Benchmark 设计、任务有效性与污染控制

- **私有 holdout + 统一 scaffold（S06）**：SWE-Bench Pro 明确把题集切成 public / held-out / commercial 三层，且所有模型在同一 scaffold 下评，避免“模型 × harness”混淆。对 equal-budget pilot 的直接含义：当前 `eval/equal-budget-pilot.json` 的 hidden 测试全部提交在仓库内（且 macOS 上 `sandbox: auto` 不启用 OS 隔离），应拆分 dev/public 集与私有 holdout 集，并把评测器/harness 与题集一起冻结哈希。
- **记忆与污染诊断（S07）**：只看 issue 描述猜文件路径、5-gram 复现等探针能揭示基准泄漏。对本项目：除私有题集外，应加“仅凭 prompt 重建隐藏断言/实现”的记忆探针作为发布前检查（对自编题预期接近 0，若异常高说明题面泄漏或题库已公开）。
- **静态→动态（S08）**：动态 benchmark 需明确轮换、时间戳与生成规则。对本项目：确认性题集一次性冻结用于本轮声明，公开后轮换新题，避免未来模型训练吃到公开的 hidden tests。
- **排行榜诚信（S09）**：私有测试与选择性披露会制造虚假领先。对本项目：预注册主指标/样本量/排除规则，报告全部 censored 与 infra 行，不允许看到结果后改任务/加 k/换臂。
- **时间视界标定（S19）**：用人类耗时标定难度比 `estimated_steps` 更可核验。对本项目：20 题应补人类参考时长（或参考解耗时）作为难度分层依据，并在 pilot 后按实测通过率重新校准难度帽。

### B. Equal-budget 对照

- **预算归一化是结论成立的前提（S13）**：把 3 个模型家族与 5 种 MAS 架构在相同 thinking token 预算下比较后，SAS 匹配或优于 MAS；并警告 API 预算控制和 benchmark 伪影会夸大 MAS。对本项目：预算帽必须覆盖两臂的**全部**模型调用（含 planner/checker/verifier/retry/摘要/隐藏验收不耗模型但编排要耗）；`quad_bench` command 模式由 adapter 自报 `bench_usage.json` 不足以支撑 capability claim。
- **标准化一切非架构变量（S14）**：工具、prompt、compute 全标准化后才谈架构效应；同时给出协调过程指标（效率、开销、错误放大、冗余）。对本项目：Q1/S1 共享 staged config/供给/沙箱/工具集；除 passed 外要报 role 级 token/调用、委派数、合并冲突、错误放大。
- **等调用数对照与成本比（S15）**：iso-call 下团队不显著优于单 agent（p=0.80），且成本 1.8×。对本项目：`tokens_per_success` 比值与 cap 必须同时进判读；p>0.05 时诚实写 inconclusive/not proven，不可只看点估计。
- **SAS 基线随模型变强（S16）**：多 Agent 的收益随基座模型能力提升而缩小。对本项目：基线 S1 必须用同一强模型与同一 harness；禁用弱基线制造优势。
- **精确 McNemar（S17）**：配对二元结果用精确 McNemar 是合适主检验（与题级配对一致）。本项目 `eval_paper.py` 已用题级配对 bootstrap + 符号翻转置换，但没有精确 McNemar，建议作为敏感性/主判据之一（changes.patch 原型已补）。

### C. Trajectory / Process metrics

- **MAST 失败分类（S01）**：3 类 14 种失败模式、1600+ 轨迹、人工 κ=0.88，并有与人工高一致的 LLM 标注流水线。对本项目：可把 Q1 的 attempts/events 与 S1 的轨迹统一映射到 MAST 类别（如 step repetition、termination、verification），作为过程次指标；标注先做人工金标再上判官。
- **TRAIL 轨迹错误定位（S02）**：148 条人工标注轨迹/841 错误，最佳模型仅 11%。对本项目：不要直接用未校准 LLM 判“轨迹有没有问题”当主指标；若做错误定位，必须先在 30–50 条人工标注样本上验收。
- **AgentRewardBench（S03）**：12 个评委无跨 benchmark 最优；规则评测会低估成功率。对本项目：隐藏验收（规则/测试）是主指标，但需承认其覆盖盲区（副作用、过程质量）用校准后的次指标补，不要把单一路径当全貌。
- **PaperBench rubric（S04）**：层次化 rubric + 独立 judge benchmark。对本项目：若未来用 rubric 给部分分，先建 judge benchmark 与人工基线，再决定是否纳入结论。
- **协调指标（S14）**：效率、开销、错误放大、冗余可作为 Q1 的“多 agent 是否值得”过程证据；与 MAST 互补（结果失败 vs 结构开销）。

### D. LLM-as-judge 校准

- **一致性验证（S03/S04/S05）**：PaperBench 单建 judge benchmark；Online-Mind2Web 报告约 85% 人类一致并重跑多次；AgentRewardBench 显示评委存在 benchmark 偏差。对本项目：任何 LLM 判官指标必须先报告与人工金标的一致率/κ、混淆矩阵/每类 F1、重复 2–3 次的稳定性。
- **位置偏差与概率校准（S18）**：分布匹配校准降低位置偏差并改善校准。对本项目：做 A/B 比较时随机交换顺序、盲去臂标签，必要时用校准概率，不用单个二值裁决。
- **人工标注可靠性（S01）**：高一致性（κ=0.88）是可信标注的门槛范例。对本项目：轨迹标签抽样双人标注，报告 κ（目标 ≥0.70），不一致合议留痕。

### E. 统计显著性与不确定度

- **小样本不用 CLT（S10）**：小样本（远少于几百）时 CLT 区间严重低估不确定性。当前 pilot 20 题（扩展前）必须用精确/重采样方法。
- **模型+数据双源方差（S11）**：必须同时考虑模型生成方差与题目采样方差。当前 `eval_paper.py` 把同题 k 次取均值后再按题 bootstrap，覆盖数据/题方差与部分运行方差（通过题内均值），但无法显式拆出 prediction noise；建议报告方差分量与 k 次重复对功效的贡献。
- **噪声分解与配对功效（S12）**：配对 prediction noise 常大于 paired data noise，重复取平均能显著提高功效。对本项目：k=3 是合理下限；但 20 题时数据噪声（题目抽样）仍主导，加题比加 k 更有效（见 REPORT 的示例功效计算）。
- **效应量与多重性**：主指标只做一次预注册检验；family 诊断与次指标只报效应量/CI（`build_report` 已按此纪律：置换 p 只算主指标）。family 层若做显著性需 BH/Holm 校正并标注探索性。

## 核验记录

- 以上 19 条均在 2026-12-29 通过 `web_fetch` 打开 `https://arxiv.org/abs/<id>` 核对标题/作者/日期/摘要；编号与 REPORT 引用一致。
- 具体命令与核验结论见 [VERIFY.md](VERIFY.md)；报告正文见 [REPORT.md](REPORT.md)。
