# 《土豆姐 Vibe Coding 完整技巧报告》× 本地项目：逐条判断（学 / 改后学 / 不学）

> 2026-12-31。依据：`pasted-text-99b8bc1e164991e1.txt`（"信任倒金字塔 + 六条反直觉 + 沟通/工程化/成本 + pstack + 进阶路径"）。
> 方法：每条对照本仓库代码与实跑，不采信文档自述；判断目标锚定"**便宜模型经 Quad 分解 + 自主 RSI
> 逼近顶尖模型质量**"（详见 [REVISION.md](REVISION.md)）。
> 结论口径：**学**＝直接落地；**改后学**＝原则对、形态要改；**不学**＝对本项目不成立或有反效果；
> **已覆盖**＝机制已存在且够硬，不需再加。

---

## 0. 一句话结论

> **2026-12-31 二次修订**：本文"二.2 删普通代码注释"与"二.3 路径即上下文"两条已改判，
> 以 [COMMENTS-AND-PATHS.md](COMMENTS-AND-PATHS.md) 为准：**普通注释要删（迁移后删 + 棘轮禁新增，保留
> 工具指令/URL）；路径即上下文要学（限定新子系统，不重排存量）**。下文对应行已标注"已改判"。
>
> 这份报告里对 mte 最值钱的是四条：**① 规则是负债（文档/提示词要消融清理）；② 同错二次必须变成闸门；
> ③ 验证必须是真实用户路径 + 实证，不是单测全绿；④ 设计空间用 2–3 个竞争原型 + 盲测，而不是写长方案。**
> 最不该照搬的是：**无迁移地裸删注释/连工具指令一起删、云 VM、去 CI、全仓重写为单功能目录、
> 硬编码 70% 验证预算、把 unslop/bro/sharpen/reframe 做成运行时规则**——它们要么反噬本仓库的
> "代码即记忆"，要么与自托管、三平台、无依赖的定位冲突。另有一批已被本项目做得更硬（信任倒金字塔
> 前两层、领域建模、幂等、只给结果不教步骤、实证原则、渐进放权），不要被"重构"口号带回头。

**它对当前核心目标的增量**：上一版 `REVISION.md` 已确认"验证/选择/角色分工/RSI 验证资产"四个缺口；
这份报告补充了四把钥匙——**规则消融**（防上下文债）、**同错成闸**（让环境自我进化）、
**原型竞争 + 盲测**（便宜模型的设计选择）、**量化目标/决策优先级**（给便宜模型可裁决的约束）。

---

## 1. 最值得学的（按优先级，先做这些）

| 优先级 | 学什么（对应报告条目） | 落点（文件/机制） | 理由（为什么对"便宜模型 ≈ 顶尖"关键） |
|---|---|---|---|
| **P0** | 同错二次 → 自动检查（二.4、三.4 reflect、四.1 永不回退） | `flow/lessons.py` 增 `action: check/rule/drop` + 闸门候选队列；跨 Topic 同类指纹 ≥2 次由确定性扫描产生候选；人批后改测试/lint/verify | 这是 RSI 的"环境复利"：便宜模型的错误不变成新检查，下一版还会犯；`lessons` 现在只产文字（仅在人工介入/自治 landing/失败重试用尽触发，`intervention.py:438`、`autonomy_state.py:331/469`） |
| **P0** | 验证不是全绿：真实用户路径、按 surface 的证明标准、证据保留、inconclusive（三.3、三.2、五.1） | 新增项目级 verification skill + Feature Map（见 REVISION §5 P0-1）；C1 verify/holdout 优先走它；E1/F1 无证据只能 inconclusive | 便宜模型的能力上限 ≈ 验证器能分辨的精度（Verifier's Law）；本项目现在只有 `flow/final_verify.py` 的 shell 复验，没有 CLI/Feature Map/真实应用驱动 |
| **P0** | 规则是负债：文档/提示词消融、清老模型遗留（二.1、四.1、六.3） | `ops/docscheck.py` 加 report-only 文档预算；修 `RULE_AUDIT` 过期数字；3–5 条指针化；**按模型世代重新审 roles/prompts**，删过时条款 | 本项目 69 篇 docs / 12,736 行、`AGENTS.md` 14 KB、C1 提示词单条 2.2k 字符；规则照单全收会把上下文税和"老模型习惯"一起继承（本项目自己的 RULE_AUDIT 也承认，但数据已过期且未落地） |
| **P0** | 只装 1–2 个技能、技能要能审查/回滚（六.3） | `skills/` 先止血：`daily-refresh` 断链、`failed-units` 误把 Quad Unit 当 systemd unit、`manual-task-template` 占位；`docscheck` 加 skill 引用路径闸；`skill_curator`（已有）接入发布流程 | 坏技能会在未来每次会话被相信；**不是加 58 个技能，而是让已有 6 个真的可信** |
| **P0** | 量化项目目标 + 决策优先级（六.2 新三大技能前两条） | `contracts/brief.py` 目前只有非阻塞澄清"目标未指定量化验收阈值？"（`brief.py:298`）；加结构化 `success_metrics` 与 `decision_priority`（少量、按任务类型）；RSI 每版对照指标 | 便宜模型在冲突取舍时最需要"先说清什么优先"；没有量化阈值，RSI 无法判断一版是否更好 |
| **P1** | 设计空间穷尽：2–3 个竞争原型 + 盲测打分（三.2 第 7、三.3 盲测） | 设计/原型类 Unit 交 2–3 个可运行变体 + 证据；候选抹标识/随机顺序，先执行测试、再强跨家族模型只在幸存者上裁非执行维度（与 REVISION 的 arena 合并） | 研究显示便宜模型的瓶颈是"选"不是"写"（pass@N≫pass@1；CodeT +18.8；Agentless 41% 补丁可解）；judge 有表面/位置偏差，**盲测**是让便宜方案可比较的最低要求 |
| **P1** | 降返工优先于并发 + 验证预算倾斜（二.6、五.1） | 在账本里按阶段记账（生成 / 验证 / 返工，当前只有 `rework` 计数，无 token 占比）；K（arena 宽度）/并行度以"验证能分辨"与返工成本为门槛；不要硬编码 70% | 便宜模型靠多候选提质量，但**只有验证/选择成立时**才成立；没有验证就开并发只是放大返工（报告二.6 与 Verifier's Law 一致） |
| **P1** | 新机制"单功能一个目录" + 边界由布局/lint 锁（二.3、四.2、Dune） | 新子系统（verify / arena / decision journal）各成子包，不塞进 `flow/` 126 个平铺模块；在 `arch-map.py` 给新包加边界规则 | 仓库 401 个源文件 / 17.7 万行、`flow/` 过度拥挤；用目录表达边界比写规则便宜，但**不重写既有分层** |
| **P1** | 渐进式放权 × 模型分档（五.4） | 便宜模型先只做低风险 Unit，经基准证明后再放宽；与 REVISION 的 `roles.<role>.model_tier` 合并 | 给便宜模型"试用期"而不是一次全开；这是成本与质量的可控开关 |
| **P1** | 极致目标只用于重构/RSI（三.2 第 5） | 保留 `improve --target`；提供"删除一半代码/提速 100x"式目标模板，但必须配 benchmark-checklist + 前后测量 | 空喊目标会被便宜模型"嘴硬完成"骗过；只有在可测量验证下，"痴人说梦"才逼出真重构 |

---

## 2. 明确不学的（及理由）

| 报告条目 | 不学/不能照搬的理由 | 可取的内核（若要做，怎么做） |
|---|---|---|
| ~~二.2 / Dune：删除普通代码注释~~ **（已改判：学，迁移后删）** | 普通注释约 9,212 行（其中指令 1,704、普通散文约 7,500）；docstring 约 23,229 行；含日期/事故词的注释 338 行；`policy.py` 约 40% 非空行是散文。它们是**未经验证的断言**，模型当权威读、过期仍交上下文税 | **学（改判）** | 见 [COMMENTS-AND-PATHS.md](COMMENTS-AND-PATHS.md) §1：先迁到测试/断言/ADR/verify doctor，再删；只留工具指令（`noqa`/`type: ignore`/shebang/许可）、外部 URL；docstring 同步治理；棘轮禁新增；冻结区人工 PR |
| ~~二.3 / Dune：全仓按功能一目录 + `.hot` 后缀 + 全局禁 `new`/分配~~ **（部分改判）** | 分层目录 + `arch-map` AST + 冻结 glob 已是"路径即上下文"；缺 `flow/` 的**能力边界**（124 个平铺文件，34 个 `quad_*`） | **学（P1，限定新子系统）** | 见 [COMMENTS-AND-PATHS.md](COMMENTS-AND-PATHS.md) §2：新能力一功能一子包（`flow/verify/` 等）+ AST 锁边界 + 报错即教程；**不重排存量**、不学 `.hot`（非 JS/Electron 内核）、命名必须配闸门 |
| **五.2 云化 Agent 环境（独立云 VM）** | mte 定位是**自托管**、三平台原生、4GB 树莓派可跑、仓库零依赖；已有原生沙箱 + worktree + 容量准入。引入云 VM 会增加运维、费用、隐私面（密钥/数据出本机） | 用现有 `runtime/sandbox` + 每候选独立 worktree；若未来有"不可信代码大批量执行"再评估容器化，作为可选后端而非默认 |
| **五.3 去 CI 化** | mte 有 Linux/macOS/Windows 三平台矩阵与发布安全网；本地 `run-local` 无法替代 Windows AppContainer/launchd/systemd 真机差异。报告的前提是"非核心项目" | 保留 CI，同时保持"合并前 Agent/控制面自己先跑完全部闸门"（现在已如此，`AGENTS.md §8`）；CI 是 backstop 不是第一道 |
| **五.1 硬性"七成 Token 花在验证"** | 70% 是报告的经验值，非普适；mte 的任务差异极大（调查/文档类验证很便宜，构建/渲染类验证很贵）。硬编码会迫使简单任务浪费或复杂任务验证不足 | **先计量再定标**：按阶段记 token（生成/验证/返工），按任务类型看返工占比，再给每类设最低验证预算；验证不足时禁止加 K/加并行（与二.6 一致） |
| **六.1 `/poteto-mode` 作为新运行入口** | mte 已有 Intake + brief + Quad 路由；再叠一个"模式入口"是重复控制面、且外部技能依赖 IDE 交互模型 | 按场景差异只写进 brief 的验收/证据要求（如 bugfix/perf/UI），不引入模式开关 |
| **三.1 sharpen / reframe、三.4 unslop / bro 做成运行时技能** | 这些是**用户侧**改写需求/文风的工具；更关键的是 `brief` 是确定性合同（同一目标必须同一合同）。把改写/文风塞进系统提示词，恰好违反报告自己的"规则是负债" | 用户侧：用 pstack 的 `sharpen`/`unslop` 即可。系统侧：`brief` 暴露"待澄清问题"；交付文风可做**可选确定性 lint**，不写进 prompt 大段 |
| **二.5 完全不折腾外部记忆（一刀切）** | mte 是跨 Topic 的长生命周期系统，合法的跨项目经验（如"某工具链在沙箱里不可见"）需要保留；报告说的是"别迷信 RAG/知识图谱"，不等于删除一切经验 | **不新增** RAG/向量库；对现有 `life/knowledge`、`lessons`、`evolution`、`user_memory` 做上限/过期/命中率审计；凡是能转检查的，转检查后从记忆里删（见 P0） |
| **三.2 极致目标做全局默认** | 对普通任务喊"删一半/快 100 倍"会诱发便宜模型伪造指标、改验收或夸大交付（本项目的评分卡/限制非空能挡一部分，但得不偿失） | 只作为 RSI/重构任务的可选目标模板，且必须绑定 benchmark-checklist、前后测量、隐藏验收 |
| **六.3 "只装 1–2 个技能"照字面用于本项目** | 这句话是给用户装 pstack 插件的建议；mte 的 `skills/` 是运行时技能/控制面资产，不是可随手关的插件 | 取其精神：**宁少勿滥、先修再增、每个技能可审查/回滚**；当前 6 个先修 3 个坏件 |
| **四.3 全局禁用"危险 API"** | mte 控制面必须用 `subprocess`/socket/线程/文件锁；一刀切禁令会让系统无法工作。它的"禁用 `useEffect`/定时器"是产品代码架构，不适用于编排运行时 | 定向策略：新 verification-control CLI 仅 stdlib、默认无网络、破坏性操作 `--dry-run`；已有沙箱/工具审批/危险命令过滤继续；在 arch-map 按层管，不全局禁 |

---

## 3. 已被本项目覆盖、不要改回去的（报告说对了，但本地已经更硬）

| 报告条目 | 本地现状（证据） | 判断 |
|---|---|---|
| 信任倒金字塔（架构 → 静态检查 → 测试 → 文字 → 人工） | 契约/状态合法性矩阵/AST 分层锁/冻结区（`contracts/`、`tests/test-architecture.py`、`scripts/arch-map.py`、`config/frozen.json`）；lint；真实 verify + holdout + F1 快照复验（`final_verify.py`）；文字规则还有存量（见 P0 清理） | **前两层已覆盖**；第三层弱在"真实应用验证"（P0-1）；别把金字塔解读成"再加文字规则" |
| 三.2 只给结果不教过程 | `roles/executor.md`：控制面只给目标、边界、验收，路径由 agent 自己定 | 已覆盖，保持 |
| 三.3 实证原则 / 四.2 领域建模 / 四.2 幂等化 | 控制面真跑 verify、评分卡四节、holdout；状态机 + typed spec/port；outbox 幂等、intent/reconcile、崩溃恢复 | 已覆盖；只需补"真实应用证据 + 证据保留"和"跨 Topic 错误→检查" |
| 三.1 复述校验 | C1 `restate`（`quad_runner_micro.py:408`）+ C1 checker 第 0 条核对；确定性层软告警（`quad_decomposition.py:655`） | 已覆盖（软）；不要硬化成拒收 |
| 五.4 渐进式放权 | direct/standard/full、`verify_tier` 风险分级、工具审批、决策门、冻结区、human accept/reject | 已覆盖；加"便宜模型按风险与基准表现逐级放权"即可 |
| 六.3 团队内部技能仓库 | 已有 `skills/` + `skill_curator.py`（提案/非作者审查/版本/回滚/pinned）；但当前未接自动，且技能有坏件 | 机制已存在但**没良治**：先修引用闸、接发布流程（P0） |
| 二.1 停堆规则 / 四.1 文档大扫除 | `RULE_AUDIT.md` 已做抽样分类与建议（16 条），但数字过期（写 258 行/21,749 字节，实际 114 行/14,041）、未执行；无文档预算闸 | 方向对，**执行没完成**（P0） |
| 二.4 同错二次 → Lint | Unit 内已有指纹阶梯（`attempt_strategy.py`）；跨 Topic 无、lessons 不产检查 | 只覆盖了一半（P0 补另一半） |

---

## 4. 逐条判断表（按报告结构，完整不跳过）

### 一、底层核心理念

| 条目 | 本地现状（证据） | 判断 | 理由 |
|---|---|---|---|
| 信任倒金字塔（架构→静态→测试→文字→人工） | 架构/契约/AST/冻结、lint、verify/holdout/F1 均已有；文字规则存量仍大；第三层"真实应用验证"弱 | **学（补第三层）** | 金字塔方向完全正确；本项目最强的是 1/2/4，最弱是 3 的"真实行为"；不是再加规则，而是把 3 做厚、把 4 压薄 |

### 二、Vibe Coding 6 条反直觉经验

| # | 条目 | 本地现状（证据） | 判断 | 理由 / 落地 |
|---|---|---|---|---|
| 1 | 停堆 Markdown 规则；旧模型规则是负债；规则要验证是否赚回上下文 | 69 篇 docs / 12,736 行；`AGENTS.md` 14 KB；prompt 内嵌规则长；`RULE_AUDIT` 过期未执行；无消融 | **学（P0）** | 规则税在 mte 上尤其高（每轮 C1/C4/checker 都带）；做文档预算报告 + 修审计 + 按模型世代复审 roles/prompts；盲测只做高频 3–5 条 |
| 2 | 删普通注释，只留带 URL 注释 | 普通注释约 9,212 行（指令 1,704 / 普通散文约 7,500）；docstring 约 23,229 行；含日期/事故词 338 行 | **学（已改判：迁移后删）** | 见 [COMMENTS-AND-PATHS.md](COMMENTS-AND-PATHS.md) §1：注释是未验证断言、会误导便宜模型；承重约束先迁到测试/断言/ADR/verify doctor 再删；保留工具指令/URL；docstring 同步治理；棘轮禁新增；冻结区人工 PR |
| 3 | 规则藏进文件名/目录；路径即上下文；`.hot`；Lint 禁跨目录；一功能一目录 | 分层+`arch-map` AST+冻结 glob+roles/skills 路径规则已有；缺 `flow/` 能力边界（124 个平铺文件，34 个 `quad_*`） | **学（P1，限定新子系统）** | 见 [COMMENTS-AND-PATHS.md](COMMENTS-AND-PATHS.md) §2：新能力一功能一子包 + AST 边界 + 可操作报错；不重排存量；`.hot` 不适用于 Python 控制面；命名必须配闸门 |
| 4 | 同错二次 → 自动检查卡死（Shift Left） | `attempt_strategy.py` 仅 Unit 内阶梯；`lessons.py` 只产文字且触发面窄 | **学（P0）** | 改 `lessons` 为 `check/rule/drop`，check 进候选队列；跨 Topic 指纹 ≥2 必产候选；人批（冻结区不自动） |
| 5 | 不折腾外挂记忆/RAG；代码库即记忆；不变量进类型 | 多套记忆面并存（knowledge/lessons/evolution/user_memory/recall_fts）；不变量已在 contracts/矩阵/AST，但 Python 无编译类型 | **学原则 + 改后学** | 不新建 RAG；给现有记忆设上限/过期/命中率；能转检查的转检查；把可机检不变量继续加到 contracts/AST 校验，不靠文字记忆 |
| 6 | 额度有限别硬拼并发；核心成本是返工 | 默认 solo + 经济学闸 + 预算信封；`attempt_ledger` 有 rework 计数但无 token 占比；仍有"并行"卖点 | **学（P1）；机制已半覆盖** | 加"生成/验证/返工"分账；K/并行度以验证分辨力和返工成本为门槛；不是禁 arena，而是"验证不成立前不开 K" |

### 三、任务沟通与提示词

| # | 条目 | 本地现状（证据） | 判断 | 理由 / 落地 |
|---|---|---|---|---|
| 1 | 复述校验 | C1 `restate`（`micro:408`，软检查 `decomposition:655`）；checker 第 0 条 | **已覆盖** | 保持软；硬拒会催生抄目标 |
| 2 | 反向采访（一次一问） | brief 有非阻塞 `clarifications`（含"量化验收阈值？"）；执行期 `QUESTION:`+decision gate；`flow ask` | **改后学（低）** | 可以把 `clarifications` 在 `flow brief` 显式露出、提供可选 `--clarify`；默认不阻塞 |
| 3 | sharpen 4 问 | 无；C1 已有"事实/未知/假设"与调查回路 | **不学为运行时** | 用户侧改写工具；塞进 brief 破坏确定性 |
| 4 | reframe 术语化 | 无；`discovery.py` 只做领域标签 | **不学** | 通用系统不硬编码行业术语 |
| 5 | 极致目标（删一半/快 100 倍/全转属性测试） | `improve --target` 已有；普通任务无 | **改后学（P1）** | 只用于 RSI/重构模板 + benchmark-checklist + 前后测量；全局默认会诱发造假 |
| 6 | 只给结果不教过程 | `roles/executor.md` 明确"路径由你安排" | **已覆盖** | 保持；新增证据配方也写成验收要求 |
| 7 | 设计空间穷尽：2–3 竞争原型 | 无；设计类只出文档；C4 只有规划第二候选 | **学（P1）** | 设计/原型 Unit 交 2–3 可跑变体 + 证据；接 arena |
| 8 | 实证原则（录屏/截图/数据/日志） | 控制面真跑 verify、评分卡、holdout；但证据仅命令/文本；桌面工具未接成验证面 | **学（P0）** | 项目级 verification skill + Feature Map + 证据清单（见 REVISION P0-1） |
| 9 | 全链路验证（真实用户视角） | 无用户路径驱动；`ui_impact` 只是字段；`verify_commands` 单点 shell | **学（P0）** | 同 P0-1；按 surface（CLI/web/desktop/lib）分别给证明标准；跑不了报 inconclusive |
| 10 | 盲测打分（抹标识+独立模型+自动化测试） | 单生产者 gate 材料不暴露推理（`roles/checker.md`）；但候选层无匿名比较/随机顺序；F1 知道 producer 模型用于跨家族 | **学（P1，随 arena）** | 候选匿名+随机顺序+执行测试先行；judge 只看幸存者+证据；记录位置偏差/重复判定 |
| 11 | unslop | 无；报告四节+限制非空 | **不学为运行时** | 可选报告 lint；不写进 prompt |
| 12 | bro | 无 | **不学** | 不适用 |
| 13 | reflect 三分法 | `lessons.py` 只有原则；触发=人工介入/自治 landing/失败重试用尽；无 action | **学（P0）** | 同二.4；正常 Quad 关闭/失败也触发（有界、可关） |

### 四、工程化落地

| # | 条目 | 本地现状（证据） | 判断 | 理由 / 落地 |
|---|---|---|---|---|
| 1 | 文档大扫除三步法（分类/消融/永不回退） | `RULE_AUDIT` 已分类 16 样但未落地且数字过期；无预算 | **学（P0）** | 落地第一/三步（指针化 + 预算 + 迁闸）；盲测只抽样高频规则，不搞全量 |
| 2 | 模块边界物理隔离 | AST 分层锁 + arch-map + 冻结区 + 每层目录 | **已覆盖** | 给新子包加边界规则即可 |
| 3 | 禁用危险 API（useEffect/定时器） | 无同类全局禁令；有沙箱/审批/危险 verify 过滤 | **改后学** | 仅约束 verification CLI（stdlib、默认断网、破坏性 --dry-run）；控制面本身需要 subprocess/socket，不全局禁 |
| 4 | 领域建模优先（状态机/类型/注册表） | 九态状态机、合法性矩阵、typed spec/port、`roles.py` 映射表、注册表 | **已覆盖** | 保持 |
| 5 | 操作幂等化 | outbox 幂等、intent/reconcile、事件账本、崩溃重放 | **已覆盖** | 保持 |
| 6 | Dune：单功能单目录/禁注释/内置 lint/目录体现边界 | 部分同二.3；注释/长 docstring 多（见 COMMENTS-AND-PATHS §1） | **改后学（已修订）** | 学"新功能独立子包 + lint/AST 边界"；禁注释按 COMMENTS-AND-PATHS：**迁移后删 + 棘轮**（保留指令/URL）；不造框架、不重排存量 |

### 五、成本与效率

| # | 条目 | 本地现状（证据） | 判断 | 理由 / 落地 |
|---|---|---|---|---|
| 1 | 七成 Token 花验证 | 无阶段分账；有预算信封/attempt 账本 | **改后学（P0 计量）** | 记 生成/验证/返工 比例；按任务类型定目标；验证弱时禁止加 K |
| 2 | 云化 Agent（独立云 VM） | 原生沙箱 + worktree + 容量；自托管三平台 | **不学** | 与定位冲突（见 §2） |
| 3 | 去 CI 化 | 三平台 CI + run-local | **不学** | 见 §2 |
| 4 | 渐进式放权 | 模式/风险分级/审批/冻结/人工验收 | **改后学** | 加"便宜模型按风险 + 基准表现放权" |

### 六、pstack 工具与落地建议

| # | 条目 | 本地现状（证据） | 判断 | 理由 / 落地 |
|---|---|---|---|---|
| 1 | `/poteto-mode` 入口 | Intake/brief/Quad | **不学新入口** | 已有控制面路由 |
| 2a | 设计原则（决策优先级：兼容/健壮/可维护） | brief 的 rubric 有 maintainability 等，无冲突优先级；`brief.py:298` 只问量化阈值 | **学（P1）** | 在 brief 加短小 `decision_priority`（按任务类型可覆盖）；防止便宜模型在冲突时乱选 |
| 2b | 项目目标（量化成功标准/阈值） | `improve --target` 自由文本；brief 只提示"未指定量化阈值" | **学（P1）** | 结构化 `success_metrics`（可测指标+阈值+测法），RSI 每版对比；否则"提升"无法判 |
| 2c | 实证研究（实验+数据验证想法） | explorer 证据/规划证据有；缺"设计实验" | **学（P1）** | 与原型竞争/benchmark 合并：先做实验拿数据再定方案 |
| 3a | 只装 1–2 技能 | `skills/` 6 个、3 个坏件；`skill_curator` 未接自动 | **学（P0）** | 修/删坏件；新技能走 curator 审查；不导入 58 个 |
| 3b | 新规则先消融再纳入 | 无；RULE_AUDIT 提过未做 | **学（P1）** | 新提示词条款必须绑定闸门/测试或观察期+删除条件；高频规则做一次小消融 |
| 3c | 团队内部技能仓库 | `skills/` + curator | **已覆盖（缺治理）** | 把 curator 的"提案-非作者审查-发布-回滚"接成默认流程 |

### 七、落地进阶路径

| 阶段 | 本地位置 | 判断 |
|---|---|---|
| 入门：对齐需求 + 实证验收 | brief/restate/scorecard/verify 已有，但验证深度不足 | 补 P0-1（真实行为证据） |
| 成长：高频错误 → Lint/类型 | 有 Unit 内阶梯；缺跨 Topic 错误→闸 | 补 P0 同错成闸 |
| 成熟：重构架构，把规则写进目录/API/框架 | 分层/AST/冻结/领域建模已强；新模块仍需边界 | 新子系统单功能子包 + arch-map |
| 规模化：验证体系 + 云环境 + 无人在岗 | 无人值守/并发已有；验证资产/角色分档/RSI 验证覆盖缺；云不采用 | 按 REVISION P0-2/P0-3/P0-4 做；云 VM 不学 |

---

## 5. 对当前核心目标（便宜模型 ≈ 顶尖模型 + 自主 RSI）的意义

1. **这份报告的方向与本项目目标一致的部分**：验证是长杆（三.3、五.1）、规则要消融（二.1）、
   同错必须变闸（二.4）、设计用原型和盲测（三.2/三.3）——它们让"便宜模型的质量"取决于
   可执行验证而不是模型自述。
2. **报告没有展开、但本项目必须补的**：执行期多候选 + 可执行选择（arena/best-of-N）、
   角色-模型分档（强判断/便宜生成）、RSI 的验证资产只增不减（见 REVISION）。
3. **不要被报告里的"氛围式"口号牵走**：Coding 工具是给人+单 agent 的工作法；mte 是控制面，
   吃的是"可验证/可重放/可审计"的机制，不是更多提示词。

---

## 6. 一页执行清单（若只做 6 件事）

1. `lessons` 三分法 + 闸门候选队列 + 正常 Quad 关闭/失败也触发（有界可关）→ 同错成闸。
2. 项目级 verification skill + Feature Map + 自证/变异负向 + maintain（clean/changed/blocked）。
3. 规则资产：`docscheck` 文档预算报告 + 修 RULE_AUDIT + 3–5 条指针化 + 按模型世代复审 prompts。
4. 技能止血 + skill 引用完整性闸；坏件修/删，不新增。
5. brief 增量化目标 `success_metrics` + `decision_priority`；RSI 记录对照。
6. 阶段成本分账（生成/验证/返工）+ 验证不足禁止加 K；随后再做 arena 与盲测。

**不做的红线**：不无迁移地裸删注释/连工具指令一起删（迁移后删、指令与 URL 保留）、不上云 VM、
不撤 CI、不全仓重排 17.7 万行目录、不硬编码 70%、不把 unslop/bro/sharpen/reframe 写进运行时提示词、
不一刀切放弃跨 Topic 经验、不自动改冻结区。

---

### 附：证据索引（本次判断用到的代码/实测）

- 规模/文档：src 401 个 `.py` / 177,343 行；`docs/*.md` 69 篇 / 12,736 行；`AGENTS.md` 114 行 / 14,041 字节；注释 9,207 行（5.9%）；TODO/FIXME 7 处。
- `RULE_AUDIT.md:14-15`（过期数字）vs `wc -l -c AGENTS.md`。
- `contracts/brief.py:298`（量化阈值仅非阻塞澄清）、`brief.py:514-554`（确定性 brief）。
- `flow/lessons.py:170`（distill）；触发 `intervention.py:438`、`autonomy_state.py:331/469`。
- `flow/attempt_strategy.py`（Unit 内指纹阶梯）；`flow/improvement.py`（RSI 只复制基线、无验证资产）。
- `flow/quad_runner_aggregation.py:776-830`（仅 C4 规划第二候选）；`contracts/unit_spec.py:11`/`quad_delegation.py:111-113`（`tournament` 仅标签）。
- `agents/session.py:535-600`（模型选择不收 role）；`gateways/model/policy.py:1-10`（最强优先）；`config/model-rank.json`（tier 字段分布 strong 284 / fast 433 / 空 433）。
- `flow/final_verify.py:1-30`（F1 快照复验仅命令）；`flow/verify_tier.py`；`flow/plan_check.py`（toothless 检测）；`agents/computer_use.py`、`agents/gui_backend.py`（桌面驱动原语）。
- `roles/checker.md`（只读产物/证据）；`flow/checker_panel.py`（多裁判面板）；`flow/final_review.py:220-265`（生产者家族排除）。
- `skills/daily-refresh/refresh.sh:19`、`skills/failed-units/guide.md:5-18`、`skills/manual-task-template/guide.md`（坏件证据）；`ops/docscheck.py:580-645`（存根闸不查引用路径）。
- `tests/run-local.py` 本机 362 通过 / 21 失败 / 4 跳过（失败多为宿主禁止 Seatbelt）；静态闸门全绿——仅作开发回归，非交付验证。
