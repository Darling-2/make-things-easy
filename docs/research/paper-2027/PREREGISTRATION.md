# paper-2027 预注册协议（历史协议重建）

> **重建声明（2026-12-22）**：原始预注册协议未入仓（本仓 git 历史中无此
> 文件），`scripts/eval_paper.py`、`scripts/paper_datasets.py`、
> `scripts/react_baseline.py`、`scripts/mast_annotate.py` 长期引用一个
> 不存在的 `docs/research/paper-2027/PREREGISTRATION.md`，靠
> docscheck 豁免表放行。本文于 2026-12-22 从**代码已实现的口径**
> （模块 docstring、钉死常量、函数语义与单测）重建落仓，豁免随之删除。
>
> 本文**不是**原始协议的复刻：不声称原始措辞、原始日期、作者或假设
> 陈述；只写代码里有消费者的条款（R2/R3/R4/R5/R6/R8.3）。代码未
> 引用的编号（如 R1、R7、R8 其余小节、Part II）**不重建、不猜测**——
> 需要时找回原始协议再补，不得从本文反推原文存在过什么。
>
> 改口径纪律（代码已执法处）：改 seed / α / power 等钉死参数 =
> 改协议，须先改本文、再改代码与测试；功效函数会拒绝非钉死取值。

实现落点：`scripts/eval_paper.py`（P1 主实验评测器）、
`scripts/paper_datasets.py`（R3 数据适配）、
`scripts/react_baseline.py`（S0R 外部基线）、
`scripts/mast_annotate.py`（R4 标注面）。口径冲突时以代码与闸门
输出为准，并回改本文。

## R2 变体矩阵与控制变量

臂集合（`eval_paper.ARMS`）与当前状态：

| 臂 | 含义 | 状态（代码执法） |
|---|---|---|
| S0 | 单 agent 经典臂 | 2026-11-19 随经典管道退役：新执行显式 `RetiredArmError`，只留历史数据 collect/report；禁止改标 R1 充当基线 |
| C0 | 平铺 MAS 经典臂 | 同上退役 |
| R1 | 递归 + 契约（历史对照） | legacy 引擎已删除，新执行显式退役报错，只留历史数据 |
| Q1 | 现役 Quad 臂 | 唯一可新跑的臂：临时 store 建 Quad Topic → 推进 → 隐藏验收后置执行 |
| R0 | 递归 − 契约（消融） | 不可行，显式 `NotImplementedError` 待 B3 契约旁路；协议允许该臂缺席，论文如实声明「消融不可行」，不伪造伪 R0（备案近似「契约闸退化为警告模式」同样需改代码，归 B3） |
| S0R | 单 agent ReAct 外部基线（`react_baseline.py`，不在 `ARMS` 内） | 文献标准 minimal single-agent 对照；外部框架（AutoGen/LangGraph/CrewAI 等）不做定量对照、只做定性对比与引用 |

控制变量纪律：臂间唯一允许差异 = R2 变体开关。同模型池/供给配置
（仓库 `config/` 整目录复制进每 run 的 staged config，只允许
`limits.json` 承载臂 overlay）、同闸、同限额；每 run fresh
`AGENT_STACK_HOME` 隔离。S0R 的「三个同」：同模型池（经现役入口
发调用）、同验收（`acceptance.verify_commands` 原样逐条执行）、
同预算帽（超帽终止、`censored=true` 入账），另加同 fresh HOME
隔离。臂间 token 差才可归因于编排层。

fake / live 纪律：fake 模式确定性注入、零模型调用，行内
`mode=fake` / `capability_claim=false`，只验证 harness 与账本
形状，**不是能力分数**；live 走真供给，须先过 preflight
（后端/供应探活/预算为正/隐藏验收存在且未泄漏进 goal/usage
接缝/config 齐全，缺项 fail-closed）。单行 `capability_claim`
恒 false——同预算是跨臂属性，只能由报告层判定（见 R5）。

## R3 数据集与任务适配

权威数据集（commit 全部钉死，tag = `r3-<commit8>`，manifest 记
source URL/commit/sha256/题数）：

- MBPP：`google-research/google-research` @
  `f46ca8374b4cddef97ca4208ad986049d74d296a`，主文件
  sanitized-mbpp.json（427 题）。
- HumanEval：`openai/human-eval` @
  `b9453e8f1865df0a0057a1383767caa400acfbcf`（164 题）。
- SWE-bench Lite：HF `SWE-bench/SWE-bench_Lite` @
  `b0dde1093fe417d83b7184254edf8199c1f0dff5`，split=test 恰 300
  实例（钉死校验，上游漂移拒绝入库）；经官方 datasets-server
  JSON API 取数。
- tau2-bench：`sierra-research/tau2-bench` @
  `c06b07dd7c4d4ec61ba6ff9bcdf0b15dd7ef36d4`，**只交付 loader**
  （需 LLM 用户模拟器，集成缓行，select 显式报错）。
- MARBLE 场景（`ulab-uiuc/MARBLE` @
  `eae9f15e5b9f1e808f8ff61800b129d5538c1b47`）只作 goal 包装
  模板出处；MBPP/HumanEval 用原题（机器可判验收），LLM 里程碑
  评分一概不用。

适配器交付物 = task spec JSON，与 `eval_paper` 的 tasks.json
同字段：`id`（无路径分隔符）、`dataset`（`name@r3-<commit8>`）、
`goal`、`acceptance.verify_commands`（非空，全部通过才闭环；
SWE-bench 另带 `fail_to_pass` / `pass_to_pass`）、
`workspace_setup`、`budget_tokens`（逐题帽，默认 5,000,000）、
`difficulty`（easy/medium/hard）、`artifacts`、`meta`（来源指纹）。
`validate_task` 逐项校验，适配产物不合法直接红，不静默。

验收防改卷：MBPP/HumanEval 预置测试文件，验收含 sha256 完整性
校验 + 真跑测试；HumanEval 复刻官方 concat 执行语义。
SWE-bench 偏差声明：官方 harness 依赖 x86_64 + docker，本项目
不复刻——`problem_statement` → goal 原文，FAIL_TO_PASS →
verify_commands 的 pytest 命令，PASS_TO_PASS 只作审计清单；
结果只能与本项目交付闸口径纵向比，不得与官方 leaderboard
横向比。ARM 过滤默认只取纯 Python repo（`arm_try=True`）。

难度分层是**代理启发式**（官方无标注）：score = 100×测试断言数
+ 题面长度，三等分位切 easy/medium/hard，只服务分层抽样均衡，
论文表述为 adapter-level proxy strata。确定性子集选择：默认
seed = 20271117（钉死），`rng = Random(f"{dataset}:{seed}")`，
同 (dataset, seed) 同题序且与 n 无关（pilot 题是主实验同
stratum 前缀，嵌套无污染）；配额 base = N//3 每 stratum，
余量按 [easy, medium, hard] 轮转；输出 meta 无时间戳，字节级
可复现。

剔除规则：任一臂 3 次（tries）内全部 infra 失败的题标记为
剔除**候选**（collect 输出点名）；是否剔除由分析者按账定夺，
工具只标记、不自动删。

## R4 指标与成本口径

主指标 = 缺陷逃逸率：分母 = 交付数（phase=closed），分子 =
交付了却带着终审/验收后缺陷的 run（机械口径：`defects[]` 含
`merge.verify` / `final_review` / `delivery_gate` 来源）。
透视表带原始分子/分母（esc_num/esc_den），任何人可从
runs.jsonl 复算；MAST 标注只解释分子中真缺陷占比，不改变分母。

次指标：first_pass 率（经典链收割口径 = 无 `topic.retried`
事件；Q1 口径 = closed 且 F1 轮数 ≤1——两口径按臂实现如实
区分，不假装统一）、pass^k（题×臂组内前 k 个 run 全 closed）、
单位交付 token、缺陷捕获层级分布（root / checking /
merged_verify 三段，计数含未交付 run 的缺陷引用，未知 source
落 other 不静默丢账）。

成本主账 = sessions 总表（in/out/cache_read 分列），
calls.jsonl 仅作调用数与失败率辅助。S0R 例外如实声明：其
in/out/calls 从 calls.jsonl 窗口收割，cache_read 恒 0 是口径
看不见缓存、不是没有缓存，报告须带此脚注。隐藏验收
（`task.hidden_acceptance`）不进 goal/计划/prompt，推进后
后置执行。

MAST 标注：只标注已交付 run（R4 分母）；双标注 + 仲裁
（两名标注者各标一遍，组级模式集合一致性 + Cohen kappa，
分歧单列供仲裁）。已知未决冲突：`eval_paper` 头部
MAST_PATTERNS 表与 `mast_annotate` 官方 codebook 表编号-名称
不一致，两表统一前各按各的表校验——本文不仲裁、不假装已统一，
发布前须人工校准（见 `scripts/mast_annotate.py` docstring）。

## R5 统计方案（钉死参数）

- 重复次数：主实验每题 k ≥ 5（CLI `--k` 帮助口径；pilot 可小）。
- 比例区间：Wilson 95% CI（z = 1.96）；空分母返回 (0, 0)，
  不冒充 0% 或 100%。
- 配对差 bootstrap：percentile CI，10,000 次重采样，seed =
  20271117 钉死（改 seed = 改协议）。配对单位 = 题：题内两臂
  各取全部 run 均值，差 = 臂 − base；题目缺席任一臂不配对。
- 配对置换检验：同题跨臂符号翻转、10,000 置换、同一 seed
  （按 seed|metric|arm|base 分轨，加/删臂不改变已报 p）、
  双侧 p。**只对主指标 escaped 报 p**；次指标不做 p 值声明，
  只报效应量（配对 Cohen's d_z + bootstrap CI）。
- 样本量/功效：两比例检验正态近似，α = 0.05 双侧、
  power = 0.8 钉死，函数拒绝其他取值（改口径须先改本文）。
  参照口径：逃逸率 0.6 → 0.3（相对降 50%）需 42/臂，
  ≤ 50/臂（10 题 × k=5）达标。
- 报告口径（equal-budget 审计，`quad_bench` 单一事实源）：
  fake/未知行混入 live、或已知 budget_tokens 同题各臂不一致 →
  拒绝出结论；`capability_claim=true` 仅当全部行 live +
  同预算（已知正数且一致）+ 隐藏验收逐行齐全，其余只出描述性
  汇总并逐条列 withheld 原因。

## R6 运行纪律

- 预算帽由评测器自己执法：每推进步边界读 token 水位
  （in+out ≥ 帽 → 终止该 run、`censored=true` 如实入账，
  不删除）；Q1 live 另有 wall/tool_calls 帽，同为 censored
  入账。live 不接受「不限/靠 limits 默认」。
- 失败不重跑：每个 run 一次机会，工具不做重试；run-matrix
  断点续跑只补没跑过的格，已跑过的格哪怕失败绝不重试；单格
  崩溃记缺、不炸矩阵。
- 运行数据只追加 runs.jsonl（append-only），collect/report
  只读；重标覆盖取最后一段（MAST 标注同纪律）。

## R8.3 供给漂移防线

每 run 前后快照该臂 staged config 的 `model-rank.json`
sha256，`config_sha` / `config_sha_post` 两列入行，前后对照
查供给表漂移（S0R 同一文件、同一纪律）。

## 未重建与缺口

- 原始协议的假设、研究问题、R1/R7/R8 其余条款、Part II
  全文：代码无消费者，本文不重建。引用这些内容前须找回原文。
- R0 消融臂、tau2-bench 成跑、MAST 两表统一：均为代码已声明
  的未完成项（见 R2/R3/R4），不是本文能补的口径。
- 本文与代码不一致时：先核代码与测试，再回改本文；不得用
  本文为未实现的行为背书。
