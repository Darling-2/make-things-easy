# 使用技巧逐条裁定：要不要用、怎么用、哪些不用、为什么

> 2026-12-31。范围：两份"土豆姐"报告里的**每一条使用技巧**（第一份：核心理念/沟通/工程化/pstack/规模化；
> 第二份《Vibe Coding 完整技巧报告》：信任倒金字塔/6 条反直觉/沟通/工程化/成本/pstack 新三技能/进阶路径），
> 去重后 47 条，逐条对照本仓库代码与"便宜模型 × Quad 分解 × 自主 RSI"目标裁定。
> 口径：**用**＝直接或改后落地；**部分用**＝限定条件/场景；**不用**＝对本项目不成立或反效果；
> **已覆盖**＝机制已存在且够硬，保持即可。只分析，不改代码。
> 关联：[REVISION.md](REVISION.md)（验证/选择/角色分工/RSI）、[VIBE-CHECKLIST.md](VIBE-CHECKLIST.md)、
> [COMMENTS-AND-PATHS.md](COMMENTS-AND-PATHS.md)。

**计数**：用 **20** · 部分用 **7** · 不用 **7** · 已覆盖 **13**（共 47）。

| # | 技巧（来源） | 判定 | 怎么用（落到哪） | 为什么 / 边界 |
|---|---|---|---|---|
| **一、环境与规则** | | | | |
| 1 | 信任倒金字塔：架构→静态检查→测试→文字规则→人工（两份） | **已覆盖** | 保持；每条新规则先问"能否上移到更高一层"：能进契约/AST 就进，能进测试就进；只有不可约判断留文字 | 架构锁/冻结/AST 已是最硬；弱在第三层"真实行为验证"与第四层文字存量（见 #4/#5/#21/#22） |
| 2 | 代码即记忆：不变量进类型/架构/确定性检查，不靠外置记忆（两份） | **已覆盖** | 继续把约束写进 `contracts/`、`unit.py` 合法性矩阵、`arch-map.py` 层秩、测试；**不新增** RAG/向量库 | 已有机制就是这句话的实现；Python 无编译期类型，用契约+AST+测试替代；缺口在"文字/注释里的约束没迁进来"（#3/#5） |
| 3 | 规则极简 + 同错二次→自动检查（Shift Left）（两份） | **用（P0）** | `flow/lessons.py` 增 `action: check/rule/drop`；`check` 进 `life/gate-candidates.jsonl`；跨 Topic 同类缺陷指纹 ≥2 次由确定性扫描产候选；正常 Quad 关闭/失败也触发（有界可关）；**人批**后才改测试/lint（冻结区不自动） | 现在只有 Unit 内指纹阶梯（`attempt_strategy.py`），`lessons` 只产文字且触发面窄（`lessons.py:170`；调用仅 `intervention.py:438`、`autonomy_state.py:331/469`）。这是 RSI 的"环境复利"：错误不变成检查，下一版还会犯 |
| 4 | 停堆 Markdown 规则、清旧模型遗留规则、规则是负债、盲测消融（两份） | **用（P0）** | `ops/docscheck.py` 加 report-only `agent_doc_budget`；修 `RULE_AUDIT` 过期数字（现写 258 行/21,749 字节，实际 114 行/14,041）；3–5 条指针化；**按模型世代复审 roles/prompts** 删过时条款；只对 3–5 条高频规则做消融 | 69 篇 docs / 12,736 行、`AGENTS.md` 14 KB、C1 提示词单条 2.2k 字符；规则债务会转嫁给每一轮上下文；全量消融成本高，抽样即可 |
| 5 | 删普通代码注释，只留带 URL 的注释（两份） | **用（P0，改判）** | 普通注释约 7,500 行 + docstring 约 23,229 行；先把承重约束迁到测试/断言/契约/ADR/verify doctor，再删；docstring 压到 ≤3 行；保留工具指令（`noqa`/`type: ignore`/shebang/许可）与 URL；lint 棘轮只许降、新文件为 0；冻结区人工 PR | 注释是未经验证的断言，模型当权威读；过期后仍交上下文税；`policy.py` 约 40% 非空行是散文。经验应住在可执行载体里。详见 `COMMENTS-AND-PATHS.md` §1 |
| 6 | 规则藏进文件名/目录结构，路径即上下文，Lint 禁跨目录（二.3） | **用（P1，限定新子系统）** | `flow/verify/`、`flow/arena/`、`flow/journal/` 一功能一子包；`arch-map.py` 加能力边界 + 负向测试；报错写"从哪 import/放哪"；存量分层（`LAYER_RANK`、46 条冻结 glob、`roles/`/`skills/`）保持不重排 | 项目已有"路径即规则"主干，缺 `flow/` 能力边界（124 个 `.py`，34 个 `quad_*` 平铺）；对便宜模型是零 token 先验 + 缩小检索范围 + 错误即教程 |
| 7 | `.hot` 后缀语义（渲染热路径禁分配）等（二.3） | **不用** | 不进 mte 内核；若交付物是游戏/前端，写进该项目 verification skill 模板作可选约定 | mte 是 Python 控制面，无每帧分配问题；命名规则离运行时越远越易变成谜语 |
| 8 | Dune：单功能单目录 / 禁注释 / 内置 lint / 目录体现边界（四.6） | **部分用** | 取"新功能独立子包 + 边界由 lint/AST 锁"；注释按 #5 迁移后删；**不造框架、不重排存量** | 单功能目录适合新增能力；17.7 万行重排会撞冻结区/再导出桥/测试；注释必须迁移后删，不是贴一条禁令 |
| 9 | 架构级约束：模块物理隔离、依赖分析禁止跨层（四.2） | **已覆盖** | 保持 `tests/test-architecture.py` A1–A16、`arch-map.py --check`、`config/frozen.json`；新子包沿用 | 分层方向、角色覆盖、入口存在、swarm/legacy 隔离都已 AST 锁死；比 Dune 的目录禁令更系统 |
| 10 | 全局禁用危险 API（`useEffect`/定时器），仅框架入口可用（四.2） | **部分用** | 只对**新 verification CLI** 与生成项目模板：仅 stdlib、默认无网络、`--dry-run`、不自启进程残留；控制面内 `subprocess`/socket 按层与审批管，不全局禁 | 控制面本就需要 subprocess/文件锁/线程；一刀切会让系统不能工作；pstack 的禁令针对其特定产品代码 |
| 11 | 领域建模优先：状态机/类型/注册表替代散条件，非法状态不可表示（四.2） | **已覆盖** | 保持 `contracts/unit.py` 九态合法性矩阵、`flow/roles.py` 唯一映射、typed spec/port；新概念（verify/arena/journal）先建状态模型再写流程 | 这正是项目强项，不需要"补课" |
| 12 | 操作幂等化：命令/生命周期可重试可中断、收敛同一状态（四.2） | **已覆盖** | 保持 outbox 幂等、intent/reconcile、`atomic_json`、账本追加；新模块沿用 | 项目已有崩溃恢复语义与对应测试 |
| **二、沟通与对齐** | | | | |
| 13 | 复述校验：动手前用自己的话复述目标与问题 | **已覆盖** | C1 `restate{goal,success,gaps}`（`quad_runner_micro.py:408`）+ C1 checker 第 0 条核对；保持软告警（`quad_decomposition.py:655`） | 硬拒会催生抄目标；软检查已能暴露偏差 |
| 14 | 反向采访：围绕决策标准/验收/边界每次只问一个问题 | **部分用** | 已有 `QUESTION:` → decision gate、`flow ask`；`brief` 的 `clarifications` 可显式露出、给 `--clarify` 可选路径；**不默认阻塞采访** | mte 的无人值守/非阻塞默认是刻意设计；只在模糊且人在场时启用 |
| 15 | sharpen：复杂任务开工前先答 4 问 | **不用为运行时** | 用户侧在写任务/写 brief 时用（或在编辑器里用 pstack）；C1 的"事实/关键未知/可逆假设"已覆盖一半 | brief 是确定性合同；让模型改写需求会破坏"同一目标同一合同" |
| 16 | reframe：模糊体感需求→8-12 个行业术语+跨界解法 | **不用** | 用户侧思考工具；系统侧只保留 `discovery.py` 的领域标签映射 | 通用交付系统不应硬编码行业术语；写进系统会造规则债 |
| 17 | 只给结果，不教过程（不指挥第一步第二步） | **已覆盖** | `roles/executor.md` 明确"控制面只给目标、边界、验收，路径由你安排"；新增的验收/证据要求也只写要求不写步骤 | 保持；防止把 plabook 写成步骤教材 |
| 18 | 极致目标指令：删一半代码/提速 100x/所有 bug 转属性测试 | **部分用** | 只用于 RSI/重构任务：`improve --target` + benchmark-checklist + 前后测量 + 隐藏验收；不进普通任务默认提示 | 空喊目标会被便宜模型"嘴硬完成"；没有强验证时先诱发伪造指标 |
| 19 | 设计空间穷尽：陌生领域先做 2–3 个竞争原型横向对比 | **用（P1）** | 设计/原型类 Unit 交 2–3 个可跑变体 + 证据（Feature Map/verify）；与 arena/盲测合并；纯文档设计单元不再只交长文 | 对便宜模型，"跑出来的原型"比"写出来的方案"更可判定；但只限设计/原型单元，避免成本 |
| 20 | 并行拆分调度，人只调度与验收 | **已覆盖** | Quad 树/ready 波/容量准入/worktree 验绿合入/预算份额已实现；保留"默认 solo + 经济学闸" | 项目已比报告更硬；注意：**先有验证/选择再谈并行**（见 #34） |
| **三、验证与验收** | | | | |
| 21 | 实证原则：不接受"我修好了"，要录屏/截图/性能数据/测试日志 | **用（升级）** | 控制面真跑 verify 已有（`final_verify.py`、`verify_tier.py`）；升级为**证据工件链**：证据清单（截图/录屏/命令输出/退出码/指标）进交付包，cleanup 后仍在，无证据=inconclusive | 现在只有 shell 命令结果与文本报告；对 UI/交互/性能类任务，真实证据才是"实证" |
| 22 | 全链路验证：以真实用户视角完整操作功能，不只跑单测 | **用（P0）** | 项目级 verification skill（`control doctor/drive/evidence/cleanup`，`--dry-run`）+ Feature Map；C1 verify/holdout 优先走它；`agents/computer_use.py`/`gui_backend.py` 可做桌面 surface 驱动 | `verify_commands` 是 planner 现写的单点 shell；没有用户路径驱动、没有 cleanup 后证据保留、跑不了不能报 inconclusive（现在 holdout 可降级到 0 继续走） |
| 23 | 功能地图校验：按预先梳理的用户视角功能地图走查 | **用（P0）** | Feature Map 放 `<workspace>/.agent-stack/verify/<project>/features/*.md`（是什么/怎么走到/怎么驱动/坑），先 3–5 条，随 RSI 增长；E1/F1 材料引用 | 当前 `aspects` 是规划解剖矩阵（现状/环境/工具/参考/实现/验证/交付），不是用户路径；缺"怎么走到"就无法从用户视角验 |
| 24 | 盲测打分：抹除标识 + 独立模型 + 自动化测试客观评分 | **用（P1）** | 候选/方案抹标识、随机顺序、执行测试先行；强/跨家族 judge 只在幸存者上裁非执行维度；重复判定或记录位置偏差；落账 | 现在单生产者 gate 不暴露推理（`roles/checker.md`），但**没有多候选匿名比较**（无 arena）；LLM judge 有表面/位置偏差，judge 间一致≠实际执行一致 |
| 25 | 验证体系建设 + Token 预算向验证倾斜（"七成花验证"） | **用（原则+计量）** | 先给账本加阶段分账（生成/验证/返工），按任务类型看返工占比再定验证预算下限；验证弱时禁止加 K/并行；不硬编码 70% | 现在只有 `rework` 计数，无 token 占比；硬编码 70% 对调查/构建类任务会浪费；原则（验证是长杆）成立 |
| 26 | 错误治理一类一次：lint/重构 API/收紧类型；报错写根因+修复 | **已覆盖** | 已有 `lint.py`（吞异常理由质量）、`docscheck` 修复建议、arch-map 报错、负向测试；新闸门沿用"根因+修法+示例" | 本项目报错文案一直可操作；缺的是"跨 Topic 同错→新闸"（#3） |
| 27 | 形式化验证 / 属性测试（pstack create/maintain formal; ROADMAP 阶段 2） | **用（P1）** | 针对 3 类核心不变量做纯 stdlib 穷举/属性测试：状态转移合法性（`contracts/unit.py`）、预算份额 ≤1、DAG 无环/outbox 幂等；带"故意违反必被抓"；维护同步点 | 项目有强状态机但属性测试缺位；形式化只用于高代价性质，不泛化到所有代码 |
| 28 | pstack 核心：create-verification-skill / maintain-verification-skill（小 CLI + Feature Map + 三态维护 + 负向证明） | **用（P0）** | 见 REVISION P0-1：生成→自证（launch/doctor/drive/evidence/cleanup/证据仍在）→变异证明；RSI 每版开场跑 maintain（clean/changed/blocked，blocked 不推进 sync）；只改 verify 目录 | 这是 pstack 对 mte 最大的增量（"验证是限制循环的长杆"）；当前完全没有 |
| **四、学习、记忆、复盘** | | | | |
| 29 | reflect 复盘三分法：可自动化→脚本 / 值得留→待确认 / 一次性→丢弃；规则变更须人批 | **用（P0）** | `lessons` schema 增 `action`；`check` 候选、`rule` 仍需人批；正常 Quad 收口/失败也触发（有界）；候选队列 `life/gate-candidates.jsonl` | 现在 lessons 只产原则文字，且只在人工介入/自治 landing/失败重试用尽触发；不落地为检查就不是学习 |
| 30 | /correct：同类错误反复出现时写一个能拦住的检查 | **用（P0）** | 与 #3/#29 合并：跨 Topic 缺陷指纹/类别聚合 → 候选 → 人批 → 测试/lint/verify；`skill_curator` 已有"非作者审查/版本/回滚"可复用 | 同一件事三个入口（lessons/correct/reflect），在本项目应合成一个闭环，不建多套 |
| 31 | 规避记忆系统陷阱：不迷信外置记忆/RAG/知识图谱 | **部分用** | 不新增 RAG/向量库；审计现有 `life/knowledge`、`lessons`、`evolution`、`user_memory`、`recall_fts`：设上限/过期/命中率；能转检查的转检查后删；只留少量可检索经验 | mte 是跨 Topic 长生命周期系统，不能像单仓库那样全删；但"写了没人读/读了过期"的散文记忆是负债，按此裁 |
| 32 | 落地建议：只装 1–2 个技能；新规则先消融再纳入；团队内部技能仓库 | **用（P0/P1）** | 先止血：`skills/` 3 个坏件（daily-refresh 断链、failed-units 语义错位、manual-task-template 占位）；`docscheck` 加 skill 引用路径闸；`skill_curator` 接发布；新提示词条款必须绑定闸门/测试或带删除条件的观察期；**不 import 58 个** | 坏技能会在未来每次会话被相信；内部技能仓库机制已有（`skills/`+`skill_curator.py`）只是没良治 |
| 33 | 持续迭代环境：每次纠错都加固环境（环境越用越严） | **用（P1）** | RSI 每版：维护验证技能 + 新功能必须新增 Feature Map/驱动命令 + `verification_coverage` 棘轮只增不减 + 质量指标（见 REVISION P0-4） | 当前 `improvement.py` 每版只复制 workspace、写 target；不携带/不增长验证资产，RSI 只长产品不长环境 |
| **五、成本、规模与流程** | | | | |
| 34 | 额度有限别硬拼并发，核心成本是返工，先降返工再谈并发（二.6） | **用（P1）** | 加阶段成本分账与返工率指标；K（arena 宽度）/并行度以"验证能分辨 + 返工成本"为门槛；验证不成立时不开 K；保留现有默认 solo+经济学闸 | 便宜模型靠选择提质量，但**没有验证时多候选只是放大返工**；pstack 与本项目默认 solo 同向 |
| 35 | 渐进式放权：小任务建立信任，再放大权限/无人值守（五.4） | **已覆盖** | 已有 direct/standard/full、`verify_tier` 风险分级、工具审批、决策门、冻结区、人工 accept/reject；**补**模型分档：便宜模型先只做低风险 Unit，基准证明后再放宽 | 放权机制已硬；缺的是"按模型档位的试用期"（与 REVISION P0-3 一致） |
| 36 | Code Review 转型：只看验证产物（录屏/数据/报告），不逐行读码（五.2） | **已覆盖（+加强）** | 已有 `RESULT.md` 四节 + `delivery_scorecard.json` + `manifest.json`（sha/bytes）+ F1 快照复验；补 `DECISIONS.md/tsv` 从账本派生进交付包 | 审阅面已成型；缺的是一页"为什么这么拆/否过什么/返工几次/人在哪介入"的决策链 |
| 37 | 云化 Agent 环境：每 Agent 独立云端 Linux VM（五.2） | **不用** | 用现有三平台原生沙箱 + 项目工作区 + 每候选 worktree + 容量准入；若将来有大批量不可信代码再评估容器后端 | 与自托管/离线/树莓派/零依赖定位冲突；且引入运维、费用、数据出本机风险 |
| 38 | 去 CI 化：不配统一 CI，让 Agent 合并前跑完所有检查（五.3） | **不用** | 保留 `.github/workflows/ci.yml` 三平台矩阵；保持"本地闸门先跑完"（`AGENTS.md §8` + `run-local`）；CI 作 backstop | 三平台原生能力（bwrap/Seatbelt/AppContainer、systemd/launchd/schtasks）只能靠矩阵真跑；报告前提是"非核心项目" |
| 39 | 2026 新三大核心技能：设计原则（决策优先级）/ 项目目标（量化阈值）/ 实证研究（实验数据）（六.2） | **用（P1）** | `contracts/brief.py` 加 `success_metrics`（指标+阈值+测法）与 `decision_priority`（少量、按任务类型可覆盖）；设计类 Unit 要求实验/原型数据；RSI 每版对照指标 | 现在只有非阻塞澄清"目标未指定量化验收阈值？"（`brief.py:298`），rubric 有可维护性但无冲突优先级；便宜模型在冲突时最需要可裁决的顺序 |
| 40 | 落地进阶路径：入门→成长→成熟→规模化（七） | **部分用** | 作为路线图：项目在"成长→成熟"之间——补 P0（同错成闸、验证技能、规则治理）；"云化"不学；"规模化"用角色分档 + arena + RSI 验证资产替代 | 路径方向对；但它的"规模化"默认云环境；本项目按自托管路线走 |
| **六、pstack 工具** | | | | |
| 41 | `/poteto-mode` 统一入口（六.1） | **不用新增入口** | 保持 Intake + 确定性 brief + Quad 路由；场景差异只写进 brief 的验收/证据要求 | 已有控制面路由；再叠"模式"是重复层，且依赖 IDE 交互模型 |
| 42 | `/loop` 过夜执行 + `decisions.tsv` 决策日志 | **部分用** | `flow.py run --loop`/autonomy/RSI 已有；补 `flow/decision_journal.py` 纯函数从 events/attempts/brief 派生 `DECISIONS.md/tsv`（`time kind unit decision evidence_ref`，每行带事件引用）进交付包 | 执行循环已有；缺人类-readable 的决策链；只读派生、不编造 |
| 43 | `/how` `/why` `/recall` | **已覆盖** | `docs/ARCHITECTURE_ZH.md`、`docs/adr/`（10 篇）、代码注释中的设计理由、`search_archive` FTS5、`scripts/recall_fts.py`；配文档治理（#4/#5） | 问题不是缺 how/why，是文档/注释会过期；ADR 是 `/why` 的好归宿 |
| 44 | `/architect` 多模型竞争方案 + 独立裁判 | **已覆盖** | F1 面板（`quad_runner_final.py:57/75`）、第二裁判（`final_review.py:359`）、C4 第二候选（`quad_runner_aggregation.py:776-830`）；`tournament` 仅是标签 | 规划层已有竞争/裁判；缺的是**执行产物层**的候选竞争（见 #45/#19） |
| 45 | `/arena`（多完整尝试对比）+ `/interrogate`（多模型攻击设计/差异） | **用（P0/P1）** | 实现 `tournament`/arena：便宜模型 K 候选（隔离 worktree、不同 lens）→ 同套 verify/holdout/属性测试过滤 → 行为聚类/双重执行一致 → 幸存者由强跨家族 judge 盲评非执行维度；高风险单元加 interrogate（跨家族攻击，必须给可执行 repro/变异） | 研究证据：pass@N≫pass@1、选择是瓶颈（CodeT +18.8、Agentless 41% 补丁可解）；现在执行层是"单候选+返工"，`tournament` 无实现 |
| 46 | `/setup-pstack` 角色-模型分工（判断用强模型、实现用通用/便宜模型） | **用（P0）** | 新增 `roles.<role>.model_tier`；executor/explorer=fast，planner/checker/F1/verifier-author=strong，验证固定强档；`agents/session.py:535-600` 把 role 传给策略；账本按角色记成本 | `gateways/model/policy.py:1-10` 是"功能最强优先"且 `acquire` 不收 role；默认用强模型干便宜活，与"便宜生成+强判断"相反 |
| 47 | `/unslop` `/bro` `/tdd` | **不用为运行时** | unslop 可做交付报告的可选确定性 lint；bro 不适用；tdd 只保留"可失败的真实验收命令"要求，不强制方法 | 文本改写是用户侧工具；塞进系统提示词增加规则债；tdd 是开发者习惯，不是控制面该强制的流程 |

---

## 按判定汇总

**用（20）**：#3 同错成闸、#4 规则消融/文档预算、#5 删普通注释（迁移后删）、#6 路径即上下文（新子系统）、
#19 竞争原型、#21 实证证据链、#22 全链路验证、#23 Feature Map、#24 盲测打分、#25 验证预算计量、
#27 形式化/属性测试、#28 verification skill create/maintain、#29 reflect 三分法、#30 /correct、
#32 技能治理/规则先消融、#33 RSI 加固环境、#34 降返工优先并发、#39 量化目标+决策优先级+实证研究、
#45 arena/interrogate、#46 角色-模型分档。

**部分用（7）**：#8 Dune 的目录+lint（不造框架）、#10 危险 API 仅限 verification CLI/模板、
#14 反向采访（可选/不默认）、#18 极致目标（仅 RSI/重构+测量）、#31 记忆治理（裁剪不新增）、
#40 进阶路径（云不学）、#42 /loop 的 decisions 视图。

**不用（7）**：#7 `.hot` 后缀、#15 sharpen 运行时、#16 reframe、#37 云 VM、#38 去 CI、
#41 /poteto-mode 新入口、#47 unslop/bro/tdd 运行时。

**已覆盖（13）**：#1 倒金字塔、#2 代码即记忆、#9 模块物理隔离、#11 领域建模、#12 幂等、
#13 复述、#17 只给目标不教步骤、#20 并行拆分、#26 错误治理（报错可操作）、#35 渐进放权、
#36 Code Review 转型、#43 /how /why /recall、#44 /architect。

---

## 为什么这么分（三条判据）

1. **是否提高"可验证性/可选择性"**：符合 Verifier's Law 的（#3/#5/#22/#23/#24/#28/#29/#45）优先；
   只改文字不改验证的（#15/#16/#47 的运行时化）不做。
2. **是否减少上下文债/规则债**：#4/#5/#6/#31/#32 是把知识从最弱载体（散文、提示词、记忆库）
   迁到最强载体（测试、断言、目录+闸门、验证技能）；凡新增文字规则的必须先绑定闸门/观察期。
3. **是否服务"便宜模型≈顶尖模型 + 自主 RSI"**：强判断/验证必须用强档（#46/#28），
   便宜模型负责多候选生成（#45/#19），RSI 必须增长验证资产（#33/#28/#29），
   先用测量再谈并发（#25/#34）；与自托管定位冲突的（#37/#38）不做。

## 建议实施顺序（只列判定为"用"的）

1. **规则/注释债先止血**：#5 注释棘轮（先 report-only）+ #4 文档预算/修审计 + #32 技能止血。
2. **同错成闸**：#3 + #29 + #30 合成一条闭环（lessons action + 候选队列 + 人批 + 正常关闭触发）。
3. **验证地基**：#28 + #22 + #23 + #21（verification skill/Feature Map/证据链/自证+变异）。
4. **选择与角色**：#46 角色分档 → #45 arena（含 #24 盲测、#19 原型竞争、#34 返工计量门槛）。
5. **RSI 复利**：#33 验证资产只增不减 + #39 量化目标/决策优先级 + #27 属性测试 + #36 DECISIONS。
