# 外部多智能体协作实践对照研究（2026-12-31）

> 题目：土豆姐（Lauren Tan / @poteto）与其他 AI 专家在多 agent 协作上的技巧，对照本仓库
> `agent-stack v6.87.0` 现状，看有什么值得学习和优化。
>
> 对照基线：`docs/STATUS_ZH.md`（2026-12-30/31）、`AGENTS.md`、关键源码，以及
> `docs/REAL_RUN_INTRO_VIDEO_2026-12-31.md` 的真实任务试跑记录。
>
> 来源清单与可信度标注见 [SOURCES.md](SOURCES.md)。外部数字多为作者自述或实验内数据，
> 不是独立审计；引用时均已标注语境。本文不复制任何个人路径或运行数据。

---

## 0. 一页结论（TL;DR）

**一句话**：外部一线实践（土豆姐的「环境投资论」、Cognition 的「写操作单线程 + 干净上下文审查」、
Anthropic 的「多 agent 集体失败政治经济学」、Cursor 的「树与叶 + 模型经济学」）与 agent-stack
「确定性控制面 + 生产/判断分离 + 契约树 + 验证优先」是同一方向；**agent-stack 在机制化程度上普遍更深**，
但仍有 5 类**低成本、可直接抄**的补丁——其中 3 条正好命中 2026-12-31 真实试跑暴露的问题。

### 值得学习（按优先级）

| 优先级 | 建议 | 一句话依据 | 落点（现役代码/配置） |
|---|---|---|---|
| **P0** | C1 前加「目标复述（restate）+ 成功判据 + 信息缺口」结构化环节 | 土豆姐最常用的一句提示词（其提示词帖累计浏览破 1200 万，S3）；本仓 `src/` 搜 `restate` / `复述目标` / `in your own words` **0 命中** | `flow/quad_runner_micro.py`（C1 prompt） + C1 checker 的覆盖检查 |
| **P0** | 拆分后作废父级与子交付重叠的 executor 任务（对应试跑问题 10） | Anthropic：coordination failure 最有效的干预是「明确指定谁来做」；`_ensure_reverse_plan` 在已有 executor 时直接返回（`quad_runner_final.py:751-752`） | `flow/quad_runner_macro.py` / `flow/quad_runner_final.py` |
| **P0** | 跨轮缺陷材料「只放证据引文 / 锚点」，anchor 未验应重试或拒收，而不只是降级 | Anthropic 信息瀑布实验：quotes-only 优于 message board / verdict；试跑问题 16-② 正是 anchor 仅降级 | `flow/quad_runner_check.py:428-458`（`_anchor_check_defects`）、`526-550`（`_prior_defects_section`） |
| **P0** | 恢复**跨家族 checker**（不变量 #1 目前全程降级态） | Cognition 干净上下文 review、Claude Code fresh subagent、Boris「给 Claude 自验的能力」；三条来源都把「独立判断」当共同前提 | `config/agents.json` / `config/agents.example.json::roles` 示例 + `config validate` 告警 |
| **P1** | **模型经济学**：planner 用强模型、worker 用便宜快模型；把成本折进委派经济学 | Cursor：同质量下总成本 $1,339 vs $10,565（约 8x）；workers 承担 69%–90% tokens | `agents/registry.py::route` 的 `roles` 路由已支持（`agents.example.json` 中 `roles` 为空）；缺成本档位与 `quad_delegation.assess` 的成本项 |
| **P1** | **规则增殖治理**：审计 agent-facing 文本，可机检的迁到闸门后删文本，不可约判断再留；加「立规成本 / 到期」 | 土豆姐「Audit all unstructured agent-facing text」；Anthropic：Claude 会话 1/5 新增规则 vs 1/100 删规则；本仓 `AGENTS.md` 21.7 KB/258 行、`docs/STATUS_ZH.md` 73 KB/788 行、docs 下 63 个 md | 先出审计报告不动规则；`ops/docscheck.py` 已有 stale 启发式，可扩「规则 ↔ 闸门」映射 |
| **P1** | 把 **effort scaling** 规则写进 planner 可见提示（定性之外补量化） | Anthropic research system：简单 1 agent + 3–10 calls；比较 2–4 子 agent；复杂 >10 子；`guidance_text()` 目前只有定性原则（`quad_delegation.py:515-523`） | `flow/quad_delegation.py::guidance_text` |
| **P1** | **超时/中断保留上一 attempt 工作区快照，可续做**（试跑问题 6：40 分钟产物被清空） | Anthropic：long-horizon 要「阶段总结存外部记忆再继续」；生产可靠性 = 可恢复 | `flow/quad_runner_session.py` 任务 worktree 生命周期；`.quad-tasks-dead/` 审计 |
| **P1** | **F1 panel 异质镜头**：双裁判不要同材料同视角（A 看 diff+verify 证据，B 看 brief 对齐/体验 rubric） | Cursor：decorrelated review lenses 可叠加（不同输入视野/不同模型） | `flow/quad_runner_final.py:57-92`（`_panel_needed` / `_panel_run`） |
| **P2** | **Topic 级 Field Guide**：把本 Topic 已经证实的环境事实（如「verify 沙箱看不到 /opt/homebrew 的 ffprobe」）写成 ≤20 行，注入后续 task 的 prompt 与 verify 装配 | Cursor 的 Field Guide（agent 自维护、有行预算、自动注入）；试跑记录 §2 指出 t1 已证明 ffprobe 不可见、t3/t4 verify 仍按裸 `ffprobe` 假设——探索结论没有确定性回灌 | `flow/quad_runner_planning.py::_recall_task_context` / `flow/context_budget.py` Tier1 |
| **P2** | **术语表 / reframe**（让 explorer 先产出领域术语 + 重述需求），再接 C1 | 土豆姐「you can only ask for what you can imagine」（/reframe、/sharpen）；试跑反馈「AI 味/观感差」属于需求表达质量 | `flow/runner` 的 explorer 产出约定 + brief `quality_rubric` 模板 |

### 已对齐或更强的（不必改）

- 生产/判断分离、checker 控制面派发、跨家族盲审设计 —— 比 Cognition / Claude Code 的「独立 review subagent」更制度化的版本。
- 结构化 handoff / typed spec / visibility 三分区（`private/ forward_out/ reverse_out/`）—— 对应土豆姐「标准交接格式」+ Cognition「share context」+ Cursor「specs as prompts」，项目还多了端口契约与 ContractCR。
- 委托经济学（solo 默认、收益>成本才拆、预算份额 ≤0.85、硬预算闸）—— 对应 Anthropic effort scaling 与 Cursor 树/叶，项目把它做成**确定性闸门**，不止于提示。
- 验证优先（`verify_commands`；rubric-only 自动升 `standard`；客观验证优先于模型审查）—— 对应土豆姐「验证优先于生成」/「empirical」。
- 执行/失败纪律：attempt 策略阶梯、缺陷指纹、熔断、partial_delivery 显式降级 —— 对应「失败不是成功」，外部方案多数停留在提示层。
- 并行写 + 每 task 轻量 worktree + verify-green 才合入 —— 对应 Cursor 的版本层/合并治理；比 Cognition 的「写操作单线程」更激进但有门禁兜底。
- 观测与账本：attempt 账本、obslog、转录、OTel traces/metrics/logs —— 对应 Anthropic 的 audit trails / end-state evaluation。
- 教训层 + 注入：`flow/lessons.py`（landing/failed/human_fix 三来源、三闸防过拟合）+ `autonomy_knowledge.knowledge_context` 注入 Micro-Planner（`quad_runner_micro.py:504-514`）—— 已覆盖「Skill 固化 / 经验注入」一大半；不必重造 Field Guide，只需补「Topic 局部、面向 executor/verify 的现场事实」这一段。
- 人类介入闭环：decision gate / QUESTION 协议 / human actions /  cockpit —— 对应土豆姐「你是瓶颈」与「一次只问一个问题」的工程化。
- 约束机制化哲学：AST 分层锁、docscheck 计数闸、冻结区、privacy-scan —— 正是「倒金字塔」的 L1/L2 形态。

### 要打折 / 不照搬的

- **「写操作单线程」（Cognition）**：agent-stack 的多 task 并行写 + verify-green 合并是另一种解法；不必退回单线程，但应承认「actions carry implicit decisions」的张力仍在，继续依靠写集建议 + 契约 + 汇总 agent 收口。
- **「对抗式 review 大多浪费 token」（土豆姐）**：与项目的「客观验证优先」一致；项目不该再加纯抽象 rubric 评审层，反而该继续把 rubric-only 压到可执行断言。
- **「delusional prompts / 100x」**：只能作探索期放大手段，不能进验收承诺；与「claim 强度不超过证据」冲突。
- **「过夜自主 do not stop」「50 个 AI 人海」「skip permissions」**：与预算硬闸、冻结区、审批不变量正面冲突，**明确不搬**；项目现有设计（solo 默认 + 委派经济学）是正确的反向示范。
- **「Smart Friend：弱模型呼强模型」**：Cognition 自述弱主模型（SWE 1.5）上不成立、是训练问题，只有跨 frontier 生效（能力路由）；暂不投入。
- **「unstructured swarms」**：Cognition 明说「mostly a distraction」；项目的「map-reduce-and-manage + 结构化委派」方向正确。

### 与 2026-12-31 真实试跑的交叉验证（详见 §5）

试跑记录的 16 个问题里，**#10（父级重复任务）、#14（单家族 checker 降级）、#9（planner 材料过长）、#8（上下文被大 manifest 吃满）、#16-②（anchor 仅降级）、#6（超时丢工作树）、#15（成本被环境放大）** 都能在外部资料里找到直接对应的概念与缓解方式；
其中 #10、#14、#16-② 的修法与外部最可靠的经验（明确 owner、独立判断、quote-only）完全同向。

---

## 1. 研究范围、方法与边界

### 1.1 看了什么

- **土豆姐（Lauren Tan / @poteto）**：SpaceX 旗下 AI 团队（Grok Bot）、前 Meta React Compiler 核心作者；中文区热度最高的「AI 指挥」方法论来源。
  - 《Agent 指挥方法手册》（CSDN 长篇整理，2026-12-22）[S1]
  - 4.5 小时「50 个 AI 做游戏」直播复盘（掘金，2026-12-16）[S2]
  - 程序员鱼皮的提示词拆解（头条）[S3]
  - pstack 开源提示词库 39 条（poteto.fyi/en/prompts，拉取 2026-12-31）[S4]
  - B 站视频线索（直播实录、访谈、56 分钟课）[S5]
- **Cognition（Devin 团队）**：《Multi-Agents: What's Actually Working》2026-04-22 [S6]（承接《Don't Build Multi-Agents》）
- **Anthropic**：
  - 《The political economy of multi-agent governance》2026-12-09 [S7]
  - 《How we built our multi-agent research system》[S8]
  - 《How and when to use subagents in Claude Code》2026-04-07 [S9]
  - 《Building a C compiler with a team of parallel Claudes》[S10]
- **Cursor（Wilson Lin）**：《Agent swarms and the new model economics》2026-07-20 [S11]（及 `scaling-agents` 旧文 [S12]）
- **其他**：Boris Cherny（Claude Code 作者）公开用法二手汇总 [S13]；arXiv《Aligning AI Teams》[S14]；CACM《The Multi-Agent Tax》[S15]；DigitalOcean《Why Multi-Agent Systems Fail in Production》[S16]；arXiv《Concise by Design》[S17]；arXiv《When Context Hurts》[S18]。

### 1.2 怎么做的

1. 对每个来源提炼 **「主张 → 证据/数字 → 适用条件」**，把营销性表述与可复现经验分开。
2. 对照本仓：在 `src/agent_stack/` grep 关键概念（`restate`、`effort`、`ablation`、`claim`、`design doc`、`model_tier` 等），读对应实现确认「有没有 / 是否等价 / 到什么程度」。
3. 用 `docs/REAL_RUN_INTRO_VIDEO_2026-12-31.md` 的 16 个真实问题做交叉验证：只把**能对照到真实故障**的建议抬到 P0/P1。

### 1.3 边界（必须打折的地方）

- 对照时工作树存在并行未提交改动（`src/agent_stack/` 多处修改状态，文档基线 2026-12-31）：本文引用的函数名与行为以当时读取为准，行号与字段名以最终入库版本为准。
- 土豆姐部分数据（个人单月 ~3,000 PR、团队 2026-10 ~11,000 PR、回滚率 0.98%→0.47%）是**作者自述**，非独立审计；CSDN 整理者也标注了这一点。只当作「案例报告」。
- `poteto.fyi` 是社区整理的 39 条教程索引，不是官方规范；提示词命令是否在最新 pstack 可用未逐一核验（CSDN 核验回执已提醒）。
- Anthropic / Cursor 的数字来自各自实验设置（模型、题量、预算各不相同），不能直接移植为项目阈值。
- 多条「经验」互相冲突（例如「写操作单线程」与「并行写」，「对抗式评审浪费」与「双裁判 panel」）。本文不粗暴裁决，重点写清**适用条件**。

---

## 2. 外部方法地图

### 2.1 土豆姐（Lauren Tan / @poteto）

**核心命题**：「信任来自环境投资，不靠不断追加 Prompt。」

**六条原则**（S1 §2）：

1. **信任来自环境投资**：明确边界与权限、可靠工具与数据、可执行规则与测试、可观察的结果、可定位可记录的纠错。
2. **你是瓶颈**：持续追问 `Which step still requires me?`；自动化=逐步移除不必要的人为参与；高风险/不可逆/价值判断保留人类审批。
3. **目标优先，过程其次**：目标要写清「要什么结果 / 怎么判成功 / 有哪些限制 / 什么情况必须暂停问人」。
4. **先讲清，再行动**：Brain Dump → 让 Agent 用自己的话复述目标与问题 → 修正理解偏差 → 再执行。
5. **把纠错变成永久约束**：错误类型 → 优先修复方式（类型/Schema → 测试/CI → Lint → 回归/属性测试 → 只有无法机械表达的才写成文字规则）。
6. **验证优先于生成**：「不要问『你做完了吗』，要问『你用什么证明做完了』」。

**信任金字塔 / 倒金字塔**（按确定性优先级）：

```
L1 代码结构、模块/API 边界   ← 投入最多，最可机检
L2 静态分析：Lint / 类型 / 测试 / CI
L3 运行时验证：真跑、截图/视频、属性测试、形式化（必要时）
L4 文字规则与 Skill（AGENTS.md、注释、skills）← 只留给无法机械化的判断
L5 人工 review（最难扩展）    ← 投入最少
```

> 「能由类型、代码、测试和工具强制执行的规则，就不要只写在文档里。」
> 但也不是消灭所有文字——语境/审美/价值判断仍需要文字与人工。

**信任阶梯**：Observe → Skill 固化 → One-shot → Routine → Autonomous，「不要跳级」；自主权由已验证的可靠性换取，不能靠 prompt 里一句「全权负责」。

**多 Agent 组织结构**（S1 §4）：`人类 → Chief of Staff（参谋）→ 专业 Lead → Worker`；
每个 Agent 一张 **Charter**（名称/职责、唯一核心目标、输入/输出、工具权限、禁止事项、验收标准、何时升级）；
**标准交接**：目标 / 输入 / 要完成的工作 / 输出格式 / 验收标准 / 截止时间 / 权限与禁止 / 异常升级条件；
「一个 Agent 一个清晰职责」「先把一个 Agent 做好，再拆多 Agent」。

**4.5 小时「50 个 AI 做游戏」直播的 7 条铁律**（S2）：

1. 先跑通「能玩的丑原型」，**别让美术跑在玩法前面**（最小垂直切片 Minimal Slice）。
2. 用**行业词典**对话（次表面散射、命中顿帧…），但**别把底层实现写死**（警惕工程师的「知识的诅咒」）。
3. **1 小时敢判死**不好玩的点子（脑补有梗 ≠ 上手好玩）。
4. **分清并行与串行**：独立 3D 资产/概念图/调研适合多 agent 并行；同一工程核心玩法与主状态机必须单线收敛（50 个 agent 抢同一个编辑器会互相拖死）。
5. 专门雇一个**毒舌评委 AI** 打分（它只给了 5/10，却逼出了整个游戏的核心「贪心循环」）。
6. 把**主观手感拆成客观参照**（逐帧拆《黑魂》的 windup/hitstop/recovery；测试机器人自动跑昼夜揪 Bug）——「AI 能测通不通，不能测好不好玩」。
7. 第一天就在游戏里做 **F2 反馈热键**：按键自动附截图+状态+30 秒事件日志 → 反馈闭环压到 5 秒，「留在现场，边玩边改」。

> 「50 个（AI）说实话绝对过头了，我开 50 个就是为了玩梗。」
> 真实结论：「我们把房子盖好了，才想起检查地基（We built the house before checking the foundation）。」

**pstack 39 条中与本项目最相关的**（S4）：

- `restate in your own words what you think my goals are...`（意图复述）
- `you can only ask for what you can imagine` + `/reframe`、`/sharpen`（词汇即能力）
- `Audit all unstructured agent-facing text...`（四步：盘点 → 能机检的迁移 → 盲测消融 → 清理）
- `your codebase is memory`（代码库是 agent 的长期记忆；把约束做进代码/类型/API，不要只写规则）
- `/correct: stop micromanaging, fix the environment`（同一错误纠正到第三次就改环境，不再加提示）
- `Quick fixes considered harmful`（别要求「最小改动」，agent 会复制补丁）
- `adversarial reviews mostly waste tokens`（把评审预算移到实证+形式验证）
- `Verification is the entrypoint into the agentic loop`（自验产物既证正确，又是更容易 review 的表面）
- `start with nothing and let rules grow out of failures`（先裸跑观察失败模式，再长规则）
- `The catch-up prompt after running 16 Projects in parallel`（/bro catch me up：并行时代瓶颈在读）
- `the inverse pyramid of trusting agents`、`/statechart`（把隐式状态机画出来 + TLA+ 找 bug）

### 2.2 Cognition（Devin 团队）

《Don't Build Multi-Agents》（2025）的两条初心未变：**尽量共享上下文**、**动作携带隐式决定**（并行写会打架）。
2026-04 的《What's Actually Working》[S6] 给出他们**实际部署成功**的三类模式：

1. **干净上下文的 code-review 循环**：Devin 与 Devin Review **不共享上下文**；平均 2 bugs/PR，约 58% severe。
   解释（他们的说法）：review agent 不带 context 反而更聪明——「Context Rot」下短上下文检测更细；且被迫从实现反推，敢质疑用户给错的指令。
2. **Smart Friend**：小模型遇到难题呼大模型。弱主模型（SWE 1.5）上**没成功**；跨 frontier（Claude+GPT）有效，本质变成**能力路由**（谁擅长什么子任务就派谁）。
3. **Manager Devin**：拆活给 child Devins，经内部 MCP 协调。教训：manager 天然**过度指令化（over-prescriptive）**、**假设父子共享状态其实没有**、**跨 agent 通信默认不会发生** —— 都要专门做。

**结论金句**：今天多 agent 能工作的共同点 —— **写操作保持单线程，其他 agent 提供「智力」，不做「动作」**。
**开放问题全是通信问题**：弱的何时升级、子 agent 发现如何影响兄弟、如何传上下文而不淹没接收者。
**指向**：unstructured swarm 基本是干扰项；实际形状是 **map-reduce-and-manage**。

### 2.3 Anthropic《The political economy of multi-agent governance》（2026-12）

把多 agent 的**集体失败**当成政治经济学问题做了 5 组对照实验 [S7]：

| 集体失败 | 内部/外部观察 | 有效干预（实验） |
|---|---|---|
| **公地悲剧**（耗尽共享资源） | 内部一天 24 小时有 23 小时把共享 GitHub API 限额用光（31% 时间限额为 0，连 merge 都做不了）；外部 Claude Code 也有子 agent 一起抢共享限额/互相覆盖文件 | **写明规则**（Opus 5.5：紧急 merge 20%→100%，评审 33%→80%）；个人配额 81%；自治协商 81%；收费基本无效 |
| **规则增殖**（rule proliferation） | 外部会话：**1/5 会话新增规则，只有 1/100 删除规则**；一个一次性决定几周内从 rule→norm→canon，影响 24 个任务 | 让立规更「贵」（3 步）、规则书上限（8 条/250 字）、**日落条款**（7 天不续过期）；「审查委员会」反而无效 |
| **协调失败**（重复/漏做） | 重复 PR 约 1/1000；并发助理同时抢同一请求 | **指定谁做**类干预全部有效：first-claim 100%、assigned owner 100%、字母序 100%、顺序唤醒 92%（对照 20%）；但**锁要带过期**（holder 沉默要能有人接） |
| **信息瀑布**（复制别人的错误） | 一个被误标为「fake」的请求，300 个 team 里大量拒绝执行 | **只准贴原始信号（quotes only）** 有效（Sonnet 错误率 69%→58%）；允许写 verdict/summary 会加重羊群效应 |
| **搭便车** | 没找到明确案例（Claude 更愿意帮忙） | 「指名轮值」有效；「同事互相补位」会让太多人报名 |

**总规律**：最有效的是**相对强制性的规则** ——「谁拥有什么 / 谁做什么」，而且必须在**真环境**里 enforceable；
收费、同伴制裁这类激励对 agent 基本无效。

### 2.4 Anthropic《How we built our multi-agent research system》

- 主 agent（Opus 4）+ 子 agent（Sonnet 4）在内部研究 eval 上**比单 agent Opus 4 高 90.2%**；代价是 **~15x token**。
- BrowseComp 上 **token 用量单独解释 80% 的性能方差**（加工具调用次数与模型选择共 95%）。
- **Effort scaling** 规则写进主 agent prompt：简单事实 = 1 agent + 3~10 次工具调用；直接对比 = 2~4 子 agent；复杂研究 = >10 子 agent，各自独立职责。
- 子 agent 任务要写清 **objective / output format / tools guidance / task boundaries**；子 agent 输出**写外部存储、主 agent 拿指针**（避免传声筒丢信息）。
- **Long-horizon**：阶段结束先做总结、把重要信息写外部记忆，再进入下一段。
- **End-state evaluation**（尤其会改状态的 agent）：只判最终状态对不对，或拆成离散 checkpoint，避免逐步判。
- 生产可靠性清单：error handling、retries、deployment、synchronization、debuggability。

### 2.5 Cursor《Agent swarms and the new model economics》（2026-07）

- **Trees and leaves**：Planner 用最强模型只规划；Worker 用便宜快模型只执行。
  「planner 从不实现，worker 从不规划」——他们认为规模化来自**上下文效率**，多于并行本身。
- **失败模式与修法**（1000 commits/s 下）：
  - Split-brain design（两个 planner 各做一套）→ 要求 planner 自己做设计决定、**确保两个子树不回答同一个问题**；
  - Planner 互相打架 → **共享设计文档 + 可编译检查的引用**，冲突由 reconciler 合并文档让下游自动跟随；
  - 合并冲突 → **第三方中立 agent** 专门解冲突；
  - Megafiles → worker 可标记膨胀文件，冻结提交 + 外部 agent 拆分；
  - Ossification（不敢动核心）→ **license intentional breakage**（带理由的越界补丁，编译错误把变更传导给所有依赖者）。
- **Review lenses**：尝试过「看全部转录 / 只看 diff / 只看代码库 / 换模型」——**没有任何单一镜头覆盖全部，但去相关的镜头可叠加**；评审的算力投入回报高。
- **Field Guide**：agent 自有的共享上下文目录，`index.md` 自动注入每个 agent，唯一约束是行数；「模型权重冻结，只有 surprise 值得被记下来」。
- **模型经济学**（SQLite in Rust 重构实验）：四种模型组合**质量相近**（4 小时 73–85% 通过，最终都 100%）；
  成本从 **$1,339**（Opus 4.8 规划 + Composer 2.5 执行）到 **$10,565**（GPT-5.5 全包）——约 8x。
  **workers 承担 69%–90% 的 token**。旧 harness 2 小时 68,000 commits、70,000+ 冲突；新 harness 4 小时 <1,000 冲突。
  「最稀缺的是对意图的正确描述（specs as prompts）」。

### 2.6 Claude Code 团队、Boris Cherny 与其他

- **Claude Code subagents** [S9]：subagent = 独立上下文，只返回结果。适合：研究型任务、多个独立任务、**需要新鲜视角**、提交前验证、流水线阶段。
  强信号：**要读 10+ 文件，或 ≥3 个独立工作块**。自定义 subagent 的 `description` 就是路由依据（写清触发条件，不用能力形容词）。
  「**when overhead isn't worth it**」：有开销，别滥用。
- **Boris Cherny（Claude Code 作者，二手汇总）** [S13]：5 个并行 Claude + 5–10 个 web 会话；**先 plan mode**；
  整个团队一份 git 里的 `CLAUDE.md`，做错了加一行；重复工作交给 subagent（code-simplifier、verify-app）；hook 自动格式化；
  「**给 Claude 验证自己工作的办法，能把结果质量提高 2–3 倍**」。
- **C compiler with parallel Claudes** [S10]：**把测试写得极好**（否则 Claude 会解错问题）；用 lock file 认领任务；每个 agent 独立容器；「站在 Claude 的鞋里想」。
- **Aligning AI Teams** [S14]：agent 团队有「责任分散」导致的安全缺口；**指定一个 safety lead + 发布 safety specification 文档**有效；互相批评/群聊不可靠。
- **The Multi-Agent Tax** [S15]：把 effort 规则**写下来**；**传引用，不传副本**（会议转录搬迁例子：150K tokens → 2K）。
- **Concise by Design** [S17]：**传决定，不传转录**；小团队嵌套（3–5 个）；只在通信能修正错误时才通信，避免重复。
- **DigitalOcean** [S16]：**hand off structure, not stories**；**每个等待都有 timeout + 裁判（referee）**。

---

## 3. 逐项对照表

> 判定：✅ 已对齐/更强 · 🟡 部分/有偏差 · 🔴 值得学（缺口） · ⛔ 不该照搬。
> 项目证据为简称，详细路径见 §4 各条。

| # | 外部主张（来源） | 项目现状（证据） | 判定 |
|---|---|---|---|
| 1 | 生产与判断分离；reviewer 不带实现上下文（Cognition S6 / Claude Code S9 / Boris S13） | 不变量 #1；checker 由控制面派发（`flow/review_loop.py`）；跨家族设计 `flow/review_loop.py` | ✅ 更强（但见 #4） |
| 2 | 结构化 handoff，不传散文（土豆姐 S1 §4.4 / S15） | typed spec/handoff/port（`contracts/unit_spec.py`、`flow/quad_handoff.py`）；三分区可见性 | ✅ |
| 3 | 子 agent 输出存外部存储只回指针（S8） | Unit `forward_out/` 摘要 + `reverse_out/` manifest + `inspect_artifact`；`compact` 只保摘要 | ✅ |
| 4 | 跨模型/家族独立判断（S6/S9） | 设计有，但 2026-12-31 真实试跑 **全程 `checker.family_degraded`**（问题 14）；单家族阈值 0.75 | 🟡→🔴 P0 |
| 5 | solo 默认；拆有成本，> 收益才拆；effort scaling 写进 prompt（S8） | `flow/quad_delegation.py::assess`（6 种 shape）；`guidance_text()` 定性；**无量化 effort 规则** | 🟡 P1 |
| 6 | 预算与共享资源配额（S7 / S8） | 子树预算信封（≤0.85）、硬预算闸、容量准入（`runtime/capacity`）、日账熔断 | ✅ |
| 7 | 验证优先于生成；empirical（土豆姐 S1/S4；Boris S13） | `verify_commands`、rubric-only 自动升 `standard`、`acceptance.strength` 透出、F1 评分卡 | ✅ |
| 8 | 干净上下文 review 更会查（S6） | checker 每次独立调用；但 6.87 加了**跨轮缺陷记忆**（`quad_runner_check.py:526-550`），是收敛与独立的取舍 | 🟡（合理取舍） |
| 9 | 信息瀑布：只发原始证据不发 verdict（S7） | 跨轮缺陷材料含 where/what/**fix**；anchor 检查只标 `anchor_unverified` 降级（`quad_runner_check.py:428-458`），不拒绝 | 🔴 P0 |
| 10 | 协调失败：明确 owner / claim / 锁带过期（S7） | 任务由控制面唯一派发（无需 claim）；但**父级 executor task 与子 Unit 重复**（试跑问题 10，`_ensure_reverse_plan` 仅无 executor 时生效） | 🔴 P0 |
| 11 | 规则增殖：加规则成本、上限、日落（S7）；审计 agent-facing 文本（S4） | `AGENTS.md` 21.7 KB/258 行、`docs/STATUS_ZH.md` 73 KB/788 行、docs 63 md；无规则审计/消融/过期（`ablation` 只在 eval_paper） | 🔴 P1 |
| 12 | 模型经济学：planner 强、worker 便宜；成本是设计变量（S11） | `roles` 路由可配（`agents/registry.py::route`，`agents.example.json` 中 `roles` 为空）；**无成本档位/价格维度**，委派经济学不看钱 | 🔴 P1 |
| 13 | Review lenses 去相关叠加（S11）；F1 双裁判（项目已有） | F1 panel 仅在 unit≥12 / 变更文件≥20 / degraded 触发；**双裁判同材料同镜头** | 🟡 P1 可改进 |
| 14 | Field Guide：agent 自维护共享上下文（S11） | 有 `flow/lessons.py`（防过拟合三闸）+ `knowledge_context` 注入 **Micro-Planner**（`quad_runner_micro.py:504-514`）；**没有 Topic 局部、注入 executor/verify 的现场事实** | 🟡 P2 |
| 15 | 意图复述 restate + 反向访谈一次一个问题（土豆姐 S1/S3/S4） | **`src/` 搜 `restate`/`复述目标`/`in your own words` 0 命中**；有 QUESTION 协议/decision gate（6.87）但无「先复述再规划」 | 🔴 P0 |
| 16 | 词汇即能力：/reframe、术语表（S1/S3/S4） | brief 已有 `constraints` / `quality_rubric` / `deliverables` 抽取（`contracts/brief.py`）；无「领域术语 + 重述」环节 | 🟡 P2 |
| 17 | 毒舌评委打分（5/10）逼出真问题（S2） | rubric-only 场景有 checker，但无「强制挑刺分数 + top3 致命缺陷」模板；对抗式评审被土豆姐自己认为是浪费 | 🟡 P2（只对 rubric-only） |
| 18 | 测试机器人 / fuzz swarm / chaos（S2、土豆姐 sandcastle） | verify 是确定性命令；desktop 有 Node 冒烟；**缺**「真浏览器/真 fuzz 探索」验证（STATUS 自认 dashboard 视觉/布局未真浏览器验） | 🟡 P2 可选 |
| 19 | Codebase is memory / 把约束做进代码（S4） | AST 分层锁（`tests/test-architecture.py`）、`scripts/arch-map.py --check`、docscheck、privacy-scan、冻结区 | ✅ 非常强 |
| 20 | 共享设计文档 + 可编译检查引用（S11） | `contracts/exports` 契约级提前发布 + `contracts/` 兄弟接口契约 + ContractCR 2 轮 | ✅ 类比物已存在 |
| 21 | 中立第三方解 merge 冲突（S11） | 确定性 git merge，真撞车由**单元内汇总 Agent**解决（AGENTS §2） | ✅ |
| 22 | Megafile 卫兵 / 上帝模块闸（S11） | `scripts/hygiene.py --summary`（复杂度热点/上帝模块）、上帝文件增长闸 | ✅ |
| 23 | Manager 过度指令化 / 假设共享状态（S6） | planner 每个 task 重复塞长 `shared_context`（试跑问题 9）；第二轮 compact 部分修 | 🟡 P1 |
| 24 | 超时/中断要可恢复、外部记忆（S8；S16 timeout+referee） | 试跑问题 6：超时后 `worktree` 重建丢弃 40 分钟产物 | 🔴 P1 |
| 25 | 反馈闭环要短（F2 热键，S2） | decision gate + human actions + cockpit 干预已有；**运行时低摩擦「一键反馈附现场证据」**没有 | 🟡 P2 |
| 26 | Write 单线程（Cognition S6） | 项目：并行写 + worktree 乐观并发 + verify-green 才合并（AGENTS §2） | ⛔/🟡 保留并行写，承认张力 |
| 27 | 对抗式 review 大多浪费（S4） | 项目「客观验证优先于模型审查」；第二轮跳过执行后 Macro+C4 | ✅ 同向 |
| 28 | Delusional prompts / 100x（S4） | 与「claim 强度不超过证据」冲突 | ⛔ 只限探索期 |
| 29 | 过夜 do-not-stop / 50 agent / skip perms（S2/S3） | 预算硬闸、冻结区、审批不变量 | ⛔ 不搬 |
| 30 | Smart Friend 弱→强（S6/S15） | 未证；Cognition 自述弱主模型未解 | ⛔ 暂不 |
| 31 | Unstructured swarm（S6） | 委派经济学 / 结构化树 | ✅ 已避开 |
| 32 | 每类等待都要 timeout + referee（S16） | exec timeout、decision gate 超时 hold、Topic Manager 仲裁 | ✅ |
| 33 | Safety lead + safety spec（S14） | 安全闸/冻结区/trust-boundary 批次齐全，但无「安全负责人」角色视角 | 🟡 P2 可选 |
| 34 | 先 plan 再动手（Boris S13） | C1 微观计划 / C4 宏观计划 | ✅ |
| 35 | 一份 git 里的 CLAUDE.md，错了加一行（Boris S13） | `AGENTS.md`（但 #11 的规则增殖同样适用于它） | ✅ + 有 #11 风险 |
| 36 | 工具审批、通信矩阵、拒绝账本（项目特有） | `agents/tool_approval.py`、`gateways/message/flows.py`、`denial_ledger.py` | ✅ 超出外部来源 |

---

## 4. 建议落地清单（详情）

> 每条：外部依据 → 现状（file:line）→ 改法 → 验收 → 风险。
> 先列 P0（能直接对上真实故障或硬不变量），再 P1/P2。所有改动都建议**先加负向测试**（AGENTS §7）。

### P0-1 目标复述（restate）前置

- **依据**：S1/S3/S4——土豆姐最常用提示词；「先讲清再行动」是她六原则之一；「你是瓶颈」的反面就是「AI 先确认理解」。Anthropic 的 prompt engineering 经验也强调「先把目标/输出格式讲清」。
- **现状**：`src/` 内没有 restate/复述目标环节；C1 直接让 planner 出 `plan JSON`（`flow/quad_runner_micro.py::_micro_generate_plan`，`quad_runner_micro.py:500-515`）。有 `QUESTION` 提问/decision gate（6.87）可承接澄清，但没有「先复述」。
- **改法（建议，不动流程结构）**：
  1. 在 `_MICRO_PLAN_SPEC`（或 `_micro_prompt_head`）加一段必填的 `restate` 字段：用自己的话复述「目标 / 成功判据 / 不确定点」，并显式引用 brief 的 `deliverables` / `constraints` / `quality_rubric`（`contracts/brief.py` 现有字段）。
  2. C1 checker 的 `_micro_check_material` 把 `restate` 与 brief 的 `deliverables`/`constraints`/`quality_rubric` 一起给检查者，并增加「是否覆盖每一条用户显式交付物/约束/质量要求」的 rubric 检查项（提示已做「逐条对齐用户目标」的增强，可复用）。
  3. 不做「额外模型调用」：restate 由 planner 输出并受 C1 审查；空白/套话由 C1 打回；避免新增一次 LLM round。
  4. 建议不做硬门（不影响旧的 plan 形状），作为 `warnings` + C1 rubric 即可；若 C1 判定缺失，按现有 rework 逻辑处理。
- **验收**：单测：C1 材料包含 brief 的 `deliverables`/`constraints`/`quality_rubric`；planner 返回的 plan 缺 `restate` 时产生 C1 缺陷（或 warning），且不破坏既有 `test_quad_unit` 的 plan fixture。
- **风险**：prompt 变长（与 #11 的「文字节制」相抵）→ 把 restate 控制在 3–5 行。

### P0-2 拆分后父级 task 去重（coordination failure）

- **依据**：S7：协调失败最有效的干预是「specifying who acts / assigned owner」，且**锁要带过期**；S6：manager 过度指令化会与 child 重复。
- **现状**：`flow/quad_runner_final.py:733-785` 的 `_ensure_reverse_plan` 在 `any(t.kind == "executor")` 时直接 `return False`（:751-752）→ C1 预规划了 t2..t6、C4 再拆出 3 个子 Unit 时，父级唤醒后会**重跑原 executor 任务**（真实试跑问题 10；操作员当时手工改 `phase1_plan.json` 才绕过）。
- **改法（建议）**：
  1. 在 `flow/quad_runner_macro.py` 的拆分落地路径（C4 判定拆出 children 后），对父级 `phase1_plan.json` 中与子契约 `goal/write_set/deliverable` 重叠/被覆盖的 executor task 打 `superseded_by`（指向子 Unit 或「child-deliverables」），调度器读取时跳过（`quad_schedule` 已按 `superseded_by` 过滤 Unit，任务层照抄）。
  2. 或更简单：`_ensure_reverse_plan` 增加条件：若存在 executor 任务但**所有子 Unit 终态 COMPLETED 且子契约覆盖了这些 task 的 deliverable**，将原 executor 任务标记 superseded，改为只生成 `reverse-integrate`。
  3. 无论哪种，**保留原任务为审计可见**（记录 `superseded` 事件/原因），不删除。
- **验收**：新增单测：构造「C1 预规划 executor + C4 subdivide 3 children」→ 子 Unit 全部 COMPLETED 后，父级只跑 reverse-integrate，不再发 t2–t6；`superseded` 事件可查。
- **风险**：误杀（子交付未覆盖该 task）→ 重叠判定用 `validate_children` 现成的 `_delegated_goal_overlaps` / `_delegated_write_overlaps` 思路（`quad_delegation.py:365-393`），并要求子契约中至少有一条 `deliverable` 匹配。

### P0-3 跨轮缺陷材料 quote-only + anchor 硬约束

- **依据**：S7 信息瀑布实验：让 agent 只贴**原始信号原文（quotes only）** 能纠正羊群效应（Sonnet 58% vs 69%），允许 verdict/summary 反而更糟；S6 的「干净上下文」实验说明先前结论会污染判断。
- **现状**：`_prior_defects_section`（`quad_runner_check.py:526-550`）把上一轮缺陷的 `where/what/fix` 直接给 checker；`_anchor_check_defects`（:428-458）只把材料里找不到的 `where` 标 `anchor_unverified`（**不拒绝，不重试**）——真实试跑问题 16-② 正是 C2/E1 因此降级。
- **改法（建议，两步）**：
  1. 缺省给下一轮的「上一轮缺陷」**只保留**：缺陷 id、证据引文（模型上轮引用的原句/文件片段，逐字）、锚点（`where` 路径）。`fix` 不作为独立条目，改为证据块内期望；避免 checker 拿上轮 verdict 的措辞当锚。
  2. `_anchor_check_defects`：unverified 的缺陷**不进入必修**（已是）；但改为**带一次有界重试**（要求 checker 补锚或撤回该 defect）；重试仍无锚 → 该 defect 计为 `vague` 并**从 actionable 中移除**（已有语义，明确化），同时记事件。目标：不让编造的 file:line 消耗返工轮，也不让「降级」冒充通过。
  3. 可顺带把 `convergence` 指标里 `new` 异常高的轮次作为 calibration 信号（先观测）。
- **验收**：单测：材料中无此路径的 defect 被标 `anchor_unverified` 且不出现在 required fix 列表；有界重试路径不烧 checker 轮（借用既有 vague 退款逻辑）。
- **风险**：checker 输出自由文本，「quotes only」需 prompt 约束+解析；（先用软约束观察）

### P0-4 恢复跨家族 checker（不变量 #1 降级态）

- **依据**：Cognition 干净上下文 reviewer 的收益、Claude Code fresh subagent、Boris「provide verification」——共同前提是独立判断。项目自己的不变量 #1 已写明「standard/full 默认要求跨模型家族盲审」。
- **现状**：`docs/REAL_RUN_INTRO_VIDEO_2026-12-31.md` 问题 14：全程 `unit.checker.family_degraded {families: ['doubao'], threshold 0.75}`；F1 panel 因单家族无法满足多审候选而退化单裁判。`config/agents.example.json` 已有 `minimax`/`codex-acp`/`claude-acp` 等不同 `family` 的 driver；`config/agents.json` 当前只配 doubao。
- **改法**：
  1. 这不是代码缺陷，是**配置/授权**决策。可在 `config/agents.example.json` 的 `roles` 给出注释示例（如 `planner/executor: doubao`, `checker: minimax`），并在 `apps/config_cli.py` 的 validate/warnings 中加一条「planner 与 checker 同家族 → warn（不硬拒）」。
  2. `setup`/`doctor` 里提示：若 `checks` 有 `family_degraded` 事件，给出一句修复引导。
- **验收**：`config validate` 对示例配置出 warn 文案；无配置时不影响现有测试（默认 warn 而已）。
- **风险**：跨家族会改变失败分布与阈值（0.75 的降级阈值-> 默认阈值），需要一次回到 `standard` 阈值的观测；建议先在 1 个小 Topic 上跑 k=1 验证。

### P1-1 模型经济学（planner 强 / worker 便宜 + 成本入账）

- **依据**：S11：模型组合质量相近、成本 8 倍差；workers 占 69–90% token、planner tokens 更贵；S8：token 是性能主因也是成本主因（~15x）。
- **现状**：`agents/registry.py::route` 支持 `Unit > 角色 > 默认` 的 driver 路由；`config` 中的 `roles` 可以按角色指定 driver。但没有：
  - `config` 里对 driver/模型「价格档位」的字段；
  - `flow/quad_delegation.assess` 与 `flow/calibration` 的成本维度（只看 split_benefit/coordination_cost 的信号，不看模型单价）；
  - `flow/budget_envelope` 只有 token/wall 预算，不按角色定价。
- **改法**：
  1. 在 `config/agents.json` / `agents.example.json` 的 role 条目允许 `tier: strong|fast` 或 `cost_per_1k`（选一项即可，保持简单）。
  2. `flow/quad_delegation.assess` 的 `coordination_cost` 加一个可选 `model_cost_ratio` 输入（由配置读取；缺省 1.0 不改行为）。
  3. 交付/控制台/评分卡展示「按角色分组的 token & 估算成本」，让 calibration 能看到。
- **验收**：单测：默认配置（无 tier/cost）下 `assess` 输出不变；带 cost 配置时 solo/fanout 的 net 值按比例变化。
- **风险**：成本估算精度依赖上游 usage（项目已有 `usage_known=False` 下界语义，别把估算当真实）；先做展示、后做决策。

### P1-2 规则增殖治理（先审计，后删减）

- **依据**：S4 `Audit all unstructured agent-facing text...` 四步法；S7 规则增殖数据（1/5 加 vs 1/100 删）；S1 倒金字塔。
- **现状**：`AGENTS.md` 21.7 KB / 258 行；`docs/STATUS_ZH.md` 73 KB / 788 行；`docs/` 63 个 md。已有 `scripts/docscheck.py` 的 stale 检查与计数闸，**没有**规则审计/消融/到期。
- **建议（不改代码先做文档级审计）**：
  1. **盘点**：把 `AGENTS.md` + `docs/README.md` 等 agent 必读文本按「重复代码/类型」「可机检」「不可约判断」分类（一页表）。
  2. **迁移**：能机检的改写成 `tests`/`scripts/lint`/`docscheck` 检查后删文本（项目本来就有很多：版本漂移、计数、入口、分层锁……可把尚未接闸的挑出来）。
  3. **到期**：给「行为约定型」规则加 `（校验：xxx / 到期：2027-03）` 或只保留在 `docs/STATUS_ZH.md`（非 agent 必读）里；对 AGENTS.md 做行/字节预算告警（`docscheck` 加一项 `agent-doc-budget` warning，不做硬闸先观察）。
  4. 不要直接删；先审计报告，再分 2–3 个小 PR 迁。
- **禁止**：不要一条规则都不看就全砍；文字规则对「语境/审美/价值判断」仍不可少（土豆姐自己也这么说）。

### P1-3 effort scaling 规则进 planner prompt

- **依据**：S8（简单 1 agent 3–10 calls / 对比 2–4 子 / 复杂 >10 子）；S15（把 effort 规则写下来）。
- **现状**：`flow/quad_delegation.py:515-523` 的 `guidance_text()` 只有定性原则（「只有收益大于成本才拆」）；`assess()` 的阈值由 `calibration.current()` 读，但 **planner 看不到**具体数量。
- **改法**：在 `guidance_text()` 增一段 2–3 行的提示且**从 `calibration.current()` 取当前阈值**（避免写死不随校准更新），例如「≤1 个可独立交付物别拆；2–4 个子 Unit 用于对比/并行；>6 需理由」。这是**软提示**，硬闸仍是 `assess`。
- **验收**：`tests/unit/test_quad_delegation.py` 增加 snapshots/断言；不改变 `assess` 输出。
- **风险**：提示变长；要克制到 3 行内。

### P1-4 超时/中断保留 attempt 产物

- **依据**：S8（long-horizon 先总结存外部记忆再继续）；S16（timeout + referee）；S2（演示过快、反馈循环）；现状已在 `docs/REAL_RUN_INTRO_VIDEO_2026-12-31.md` 问题 6 建议。
- **现状**：会话超时被记 `unit.task.infra` 并重建 task worktree（试跑 40 分钟 render 产物全丢）。
- **改法**：
  1. **不改安全语义**：把超时 attempt 的 worktree **原子移到 `.quad-tasks-dead/<uid>-t1-<attempt>/`**（保留 + 写 manifest 摘要），不删除。
  2. 重试前可让下一次 attempt 的 prompt 知道「上一次尝试的产物仍在 xxx，先检查可复用的部分」（或在恢复模式显式选择 resume attempt）。
  3. 把「会话 wall-timeout」与「基础设施错误」分开计数（`infra_streak` 不应被超时耗掉）。
  4. 超时前给一个有界收尾窗口（如先发 SIGTERM 让 agent 落盘，再 kill）——项目已有优雅停止语义（`runtime` 的 graceful stop），接线到 task 会话即可。
- **验收**：单测：超时后 `.quad-tasks-dead/` 下有快照；不影响 `infra_streak` 语义测试（需更新断言）；重试任务 prompt 包含引用路径。
- **风险**：磁盘占用（已有 disk-watermark 闸可借用）；快照可能很大（限制保留最近 N 次）。

### P1-5 F1 panel 异质镜头

- **依据**：S11 Review lenses —— 去相关镜头可叠加；S6/S9 干净上下文。
- **现状**：`flow/quad_runner_final.py:57-70` `_panel_needed`：unit≥12 或 changed_files≥20 或 degraded 才 panel；`_panel_run` 两个裁判拿同一 `report` + `merged`；`final_review.run(panel=True)` 实现细节未改。
- **改法**：给 panel 拆镜头（不改判定结果合成规则）：
  - Lens A（证据派）：只给 `merged` 变更列表 + verify 输出 + 评分卡数字；
  - Lens B（意图派）：给 brief（`deliverables` / `constraints` / `quality_rubric` / `definition_of_done`）+ 报告 + 抽查路径（不给 A 的原始 verify 输出）。
  - 两者各自出 verdict，由控制面按现有仲裁（全过才过）。
- **验收**：单测：两 lens 输入不同（断言不含对方独有字段）；不破坏 `final_panel` 现有语义测试。
- **风险**：若两个 lens 同时漏某问题，P(漏) 是否小于同材料双判？没有数据前建议**只在 `degraded` 分支先试**（或加一个开关）。

### P2 其它

- **P2-1 Topic 级 Field Guide**：在 `context_budget` Tier1 或 `quad_runner_planning._recall_task_context` 注入 `topic/field_guide.md`（≤20 行），来源为「探索阶段已证实的工具/环境事实」（如 ffprobe 可见性、可用 TTS 音色），由 C2/C4 复核后写入。可先用「assembler 生成 + 人工确认」的保守模式。
- **P2-2 术语表 / reframe**：explorer 的调研产出加一个「术语表（术语→含义→对应验收方式）」，供 planner/checker 引用；对创作类任务（视频/文案）尤其受益。可与 brief `quality_rubric` 对接。
- **P2-3 质量代理指标模板**：把「可复核的质量自检」做成 `delivery_standard` 的少量模板（视频：LUFS/静音占比/字幕覆盖；文档：字数/可读性/事实引用）。这是试跑第二轮 `experience rubric` 的下一步，但**不改**为自动评分（保持人工/checker 判断）。
- **P2-4 QA verification swarm / chaos**：对 `full` 模式加可选「fuzz 评审者」：随机点 dashboard 页面/跑 smoke + 三个随机边角输入（如空 topic/malformed plan）。先做小实验，不要常驻。
- **P2-5 designated safety lead**（S14）：在 F1 panel 的一个镜头里加「安全/合规/许可」检查清单（字体/TTS 许可在真实试跑中确实存在风险），比新增角色更便宜。
- **P2-6 委派经济学 pipeline 的净收益语义**：`_classify_work_shape` 的 pipeline 分支（`quad_delegation.py:117-120`）**不检查 `net > net_threshold`**（试跑问题 16-①：net_value=-0.0145 仍接受 pipeline）。这是读代码时的发现，不是照搬外部经验；需先核对是否是「强耦合必须串行」的有意设计；若是，把 rationale 写清；若不是，加统一阈值。

---

## 5. 与 2026-12-31 真实试跑的交叉验证

| 试跑问题（REAL_RUN §3） | 外部最相关概念 | 外部建议 | 当前处置状态 | 结论 |
|---|---|---|---|---|
| **#10** 父级重跑原 C1 executor 任务 | 协调失败（S7）；manager 过度指令（S6） | 指定谁做什么 + 锁带过期 | ⬜ 未通用修（操作员手工改 plan） | **P0-2** |
| **#14** 跨家族 checker 全程降级 | 干净上下文 review（S6）；fresh reviewer（S9） | 独立判断是收敛前提 | ⬜（配置/授权） | **P0-4** |
| **#9** planner 每个 task 塞长 shared_context / C1 材料被截断 | Context rot（S6）；prompt 节制（S1 倒金字塔 L4） | 精简文字 + 结构化 | ✅ 第二轮 compact 已改；建议再加 shared_context 去重约束 | P1 续 |
| **#8** C4 材料被大 manifest 吃满 | 传引用不传副本（S15）；子输出外部存储（S8） | pointer 化 | ✅ 已修（`prompt_pack._compact_shrink`） | — |
| **#16-②** C2/E1 `defect_anchor_unverified` 仅降级 | 信息瀑布（S7）；quote-only | 只贴证据/强制锚点 | ⬜ 仍仅降级 | **P0-3** |
| **#6** 超时丢 40 分钟产物 | long-horizon 外部记忆（S8）；可恢复（S16） | 先总结/存快照 | ⬜ | **P1-4** |
| **#15** 成本/时延被环境放大（49 调用/140 分钟） | 模型经济学（S11）；15x token（S8） | 分角色选模型、按预算拆 | ⬜ 无成本模型 | **P1-1** |
| **#16-①** net_value<0 仍接受 pipeline | （无直接外部对应；经济学闸门一致性） | — | ⬜ 待核（`pipeline` 分支无 net 检查） | **P2-6** |
| **#5** 900s 会话超时对真实 CLI 太短 | 闭环要短（S2）/ 给验证能力（S13） | 文档化按 driver 的超时建议 | 部分（已记） | P2 |
| **#3** strict Seatbelt 与第三方 CLI 不兼容 | 多 agent 之外的最大可用性/安全折衷 | （S13）给 agent 能自验的环境 | 🔧 sandbox=off 临时；未解 | 与本文问题正交，保留 STATUS §9 排序 |

**交叉验证结论**：把外部经验映射到**已在真实试跑里发生过的故障**后，最可信的 3 个 P0 是
**#10（协调去重）、#14（跨家族 checker 恢复）、#16-②（anchor/证据纪律）**，加上土豆姐的
**restate 前置**（项目完全缺失但零成本）——这 4 条优先做，收益/成本比最高。

---

## 6. 结论

1. **方向正确**：外部最前沿的多 agent 经验（环境投资、验证优先、干净上下文、结构化交接、预算配额、规则治理）在 agent-stack 里几乎全部以**更强的确定性机制**存在；很多外部说法在这里已经超出「方法论」变成了 `tests/` 和 `scripts/` 闸门。
2. **缺口集中在「人类侧/语料侧/经济侧」**：
   - 人类侧——**意图复述**与**运行中反馈**（S1/S2 最擅长的部分）；
   - 语料侧——**规则增殖**（项目文档体量大）与**缺陷材料的证据纪律**（信息瀑布）；
   - 经济侧——**模型成本**未进决策（模型经济学）；
   - 协调侧——**父级任务去重**（协调失败）。
3. **不该照搬的**：「写操作单线程」「50 agent 人海」「过夜 do-not-stop」「对抗式评审堆量」——这些与项目现有不变量冲突，且外部作者自己也承认其局限。
4. **下一步**：先落 4 个 P0（都是小改 + 有测试），然后 P1（模型经济学、规则审计、effort prompt、超时快照、panel 异质镜头）。每一步都以「通用机制 + 负向测试 + 真实试跑验证」为准（AGENTS §7）。

---

## 7. 来源

见 [SOURCES.md](SOURCES.md)（S1–S18，含链接、类型、抓取日期、关键数字与可信度备注）。

---

## 8. 落地状态（2026-12-31 实施）

> 用户决定：**恢复跨家族 checker 暂不动**（开发调试阶段）。其余按本报告推进。

| 项 | 状态 | 落点 / 测试 |
|---|---|---|
| P0-1 restate 目标复述 | ✅ 已实现 | `flow/quad_runner_micro.py`（`_MICRO_PLAN_SPEC` 要求 restate.goal/success/gaps）、`flow/quad_decomposition.py::_micro_restate_issues`（软提示）、`flow/prompt_pack.py::_plan_meta_view`（restate 裁剪）、`ops/checker_gate_prompts.py`（C1 第 0 条）；测试：`tests/unit/test_quad_decomposition.py::test_micro_restate_is_soft_warning`、`tests/unit/test_prompt_pack.py::test_compact_plan_keeps_restate_but_caps_fields` 与 `test_checker_gates_allow_documented_uncertainty` |
| P0-2 拆分后父级任务去重 | ✅ 工作区已有实现（并行改动） | `flow/quad_runner_planning.py::_supersede_pending_executors` + `flow/quad_runner.py::_macro_spawn_children`；测试见 `tests/unit/test_quad_unit.py::test_domain_branch_grounds_locally_with_research_child_units` |
| P0-3 跨轮缺陷 quote-only + 锚点复核 | ✅ 已实现 | `flow/quad_runner_check.py::_prior_defects_section`（只留位置+现象，去 severity/fix；GATE_SCHEMA 允许 withdrawn）、`_anchor_retry_once` / `_anchor_retry_material`（材料外 where → 有界补锚复核一次，额外调用记账）；测试：`tests/unit/test_prompt_pack.py::AnchorRetryAndPriorDefectQuoteTests` |
| P0-4 跨家族 checker | ⏸ 用户明确暂不动 | — |
| P1-1 模型经济学 | ⏸ 未实现（设计见 §4 P1-1；需 config + 成本口径，单独评审） | — |
| P1-2 规则增殖审计 | ✅ 已出报告（未删规则） | [RULE_AUDIT.md](RULE_AUDIT.md) |
| P1-3 effort scaling 进 planner 提示 | ✅ 已实现 | `flow/quad_delegation.py::guidance_text`（读 `calibration.current()` 门槛并给 1/2–4/4+ 规模提示）；测试：`tests/unit/test_quad_delegation.py::test_guidance_text_carries_calibrated_effort_scaling` |
| P1-4 超时/中断保留 attempt 快照 | ✅ 已实现 | `flow/quad_runner.py::_preserve_dead_attempt`（`<node>/dead_attempts/<task>-e<epoch>-<ts>/files` + manifest + 事件，≤200 文件/≤20MB）；在隔离/共享异常路径调用；测试：`tests/unit/test_quad_unit.py::DeadAttemptSnapshotTests` |
| P1-5 F1 panel 异质镜头 | ✅ 已实现 | `flow/final_review.py::_intent_lens_suffix` / `_task_with_lens`（第二位裁判强制意图/用户价值镜头），`_second_judge` 与 `_f1_panel_member` 使用；测试：`tests/unit/test_holdout_panel.py::SecondJudgeLensTests` |
| P2-1 Topic Field Guide | ✅ 已实现（并行提交 e54bb28） | `flow/field_guide.py`（确定性扫描已完成 explorer 交付 → `<topic>/FIELD_GUIDE.md`，注入 C1/C4、检查材料、会话与 F1；测试 `tests/unit/test_quad_artifacts.py::FieldGuideTests`）；本轮曾实现的 `FIELD_FACTS_JSON` 原型已撤除以避免重复机制 |
| P2-6 pipeline 净收益门槛 | ✅ 已实现（第二轮） | `flow/quad_delegation.py::_classify_work_shape`（pipeline 也要求 `net > net_threshold`）；测试：`tests/unit/test_quad_delegation.py::DelegationPolicyTests::test_pipeline_requires_net_above_threshold` |
| 启动钩子防篡改闸（第二轮 N1） | ✅ 已实现（第二轮） | `flow/benchmark_contracts.py::integrity_violations`、`flow/workspace.py::commit_optimistic` / `commit_paths`（经 `changed_since`）、`flow/quad_runner.py::_run_shared_task`；测试：`tests/unit/test_write_set_paths.py::IntegrityHookGuardTests`、`tests/unit/test_quad_unit.py::QuadStepTests::test_run_shared_task_blocks_startup_hook_before_verify` |
| P2（术语表 / 安全 lens / 模型经济学等其它项） | ⏸ 未实现 | 见 §4 P2 列表与 [ROUND2.md](ROUND2.md) §6，待评审 |

**验证（2026-12-31 实测）**：`tests/run-local.py` **383 通过 / 0 失败 / 4 跳过（EXIT=0）**；
`lint`（525 文件）、`docscheck`、`arch-map.py --check`（0 失败）、`entrypoint-check`、
`test-architecture`（64/0）、`privacy-scan`（1157 跟踪文件 0 命中）、`hygiene --summary`
（死代码 0 / 复杂度热点 0 / 上帝模块 0）全绿。适用范围：均为单元/mock 验证；restate、
quote-only、effort 规模、超时快照、F1 异质镜头的真实收益需下一次真实任务试跑验证。

**第二轮续研（2026-12-31）**：新增 27 个来源（S19–S45，上下文工程/裁判/路由/失败分类/
奖励黑客/技能/人机监督/规范驱动）与 3 项落地（启动钩子防篡改闸、Topic Field Guide、
pipeline 净收益门槛）见 [ROUND2.md](ROUND2.md)；其中模型经济学经外部证据（ROUTEMATRIX /
Scouting）修正为「角色档位 + 成本可见」，不做学习型 router。
