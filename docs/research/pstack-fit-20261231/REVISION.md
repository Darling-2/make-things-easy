# 修订：pstack × Quad × 自主 RSI —— 让低价模型逼近顶尖模型质量

> 2026-12-31。本文修正同日 `REPORT.md` 的两处错误，并把主题从"逐条扫一遍、尽量少改"改为
> **以 pstack 的验证/环境工程为主干，服务"低价模型经 Quad 分解、在自主 RSI 中做出接近顶尖模型的质量"**。
> 性质：只读分析 + 方案；未改任何代码。
>
> **先认两个错**：
> 1. 上一版把 pstack 当成"单个 coding agent 的个人习惯"，把 mte 已经有对应物的地方判为"不必抄"。
>    这是层级错判：pstack 的 **verification skill / Feature Map / maintain / arena / 模型角色分工 /
>    reflect→correct** 是可直接落到 mte 控制面里的一等机制，且 mte 目前明显弱于它。
> 2. 上一版把"验证"与 `tests/run-local.py` 全绿混为一谈。**全绿只证明开发回归没坏，不证明交付物
>    在真实用户路径上成立**。pstack 的验证是"驱动真应用、按 Feature Map 走用户路径、留下证据、
>    cleanup 后证据仍在、检查必须能失败（负向/变异）"；本项目的验收仍停留在"planner 写的 shell
>    命令 + 模型看材料"。这才是本项目相对 pstack 最大的差距，也是便宜模型能否逼近顶尖模型的关键变量。

---

## 1. pstack 到底做了什么（2026-11/12 版本口径）

- 规模：**23 个 playbook、34 个职能技能 + 24 条原则（合计 58 个 skill 目录）**、2 个子代理
  （`poteto-agent`、`comment-sicko`）。版本间 playbook 22–23 浮动；以仓库 README 为准。
- 入口 `/poteto-mode`：读目标 → 选 playbook → 按需调用其他 skill。另有 `/setup-pstack` 配
  角色-模型；`/how` `/why` `/recall` `/sharpen` `/in-your-own-words` `/architect` `/arena`
  `/interrogate` `/tdd` `/unslop` `/correct` `/reflect` `/show-me-your-work` `/benchmark-checklist` 等。
- **她最重要的判断**：
  - "**验证是软件开发的限制性步骤/长杆**"（Verification is all you need, Pt.1；同系列 Pt.2 讲复述/研究/原型/架构）。
  - **verification skill = 一个小 CLI + 一份 Feature Map**，是项目级基础设施（提交进 git，人和
    agent 共用），不是一次性脚本。CLI 能 launch/doctor/drive/evidence/cleanup，输出机器可读 JSON，
    破坏性操作带 `--dry-run`，报错写"下一步怎么改"（**Build the Lever**）。Feature Map 每个功能四块：
    是什么 / 怎么走到（用户视角）/ 怎么驱动 / 坑（**materialized memory**）。
  - 生成器（`/create-verification-skill`）**必须自证**：launch → doctor → drive 一个已映射功能 →
    抓证据 → cleanup → 确认 cleanup 后证据仍在；**没执行过的 harness 只是草稿**。
  - **维护是另一半**：`/maintain-verification-skill`（每天/每轮跑）输出 clean / changed / blocked；
    blocked 不推进同步点；只改验证侧。`/maintain-formal-verification-skill` 解决"代码变了、检查
    没变却还在通过"——这种通过最危险，因为它看起来像证明；性质在当前代码失败时**不许放宽性质求过**。
  - **反空洞（negative proof）**：一个从没见过失败的检查什么也证明不了——故意做坏版本，确认检查能抓到。
  - **证明标准按目标类型分级**：CLI 要真跑真命令看 stdout/exit code；UI 要像用户一样驱动运行中应用、
    前后截图/视频/无障碍树；bug 修复要先在基线复现再修再重跑；性能要前后 profile + 七点清单
    （只允许 faster/slower/no measurable difference/inconclusive）；验证跑不了就报 **inconclusive**，
    绝不假装通过。形式化验证只用于并发/重试/状态机/解析器且出错代价高的性质（事件顺序默认 TLA+）。
  - **模型按角色分**："主对话用强模型、写代码的角色用更便宜更快的模型是个好分工"；判断/写作/最难
    变更用强模型；验证始终用指定验证模型；panel 用跨家族模型互查盲点（"同模型审自己有同样盲点"）。
  - **不迷信计划**："i don't believe in planning. the best spec is code."——设计用 2–3 个可跑原型
    加证据回答，而不是把抽象方案磨长；plan 文档只做临时协调、做完删。
  - **encode lessons in structure**：把规则编码成 lint、元数据、运行时检查或脚本，而不是写更多文字。
  - **并行在验证之后**："先把验证跑通，再谈并行"；pstack 自己的做法是云 agent 各自一台机器（本项目
    用原生沙箱 + 隔离工作区/worktree 对应）。

> 结论：pstack 的强项不是"又有 58 个 prompt"，而是 **把验证做成可维护的项目基础设施**，并让
> **强模型只花在判断/验证、便宜模型花在生成**。这正是"低价模型≈顶尖质量"的机制。

---

## 2. 为什么"低价模型 + Quad 分解"可能逼近顶尖模型：机制与证据

唯一成立的路径是 **验证不对称（Verifier's Law）+ 选择**，不是便宜模型突然变聪明：

| 机制 | 证据（二手/论文摘要，数字为原文自述） | 对 mte 的含义 |
|---|---|---|
| **pass@N ≫ pass@1，差距在"选"** | Codex HumanEval pass@1 33.5% vs pass@100 77.4%；CodeT 报 code-davinci-002 47.0→77.4；CodeT 双重执行一致 +18.8 绝对（65.8%） | 便宜模型一次生成成功率低，但多次生成里常有对的；Quad 当前"一个 task 一次生成→失败才返工"**丢掉了这个上限**，应做 K 候选 + 可执行选择 |
| **执行是 ground truth，自审/语感 judge 不可靠** | 无外部反馈的自我纠错常退化（Huang et al., ICLR 2024）；给错误定位后修复才稳（Tyen et al., ACL Findings 2024）；LLM judge 被表面特征偏移，准确率可掉 26.7 分；judge-judge 一致性 vs 实际执行 κ≤0.26 | E1/F1 的模型裁判必须建立在**真执行证据**上；judge 只在执行幸存者上裁决语义/风格/安全；不能拿"便宜模型说通过"当 gate |
| **多样性 + 过滤/聚类** | AlphaCode：99% 样本被示例测试过滤，再按行为聚类取 ≤10 个提交，CodeContests 29.6%；**≥30% 通过全部测试的程序其实不对**（测试覆盖是上限） | 候选要来自不同 lens/上下文（不能同 prompt 重复采样）；同一套验证要“能失败、有覆盖”；测试弱的验证会系统性高估 |
| **分解本身不是目的，可验证的单元才是** | Agentless：固定"定位→补丁→验证/重排"流水线在 SWE-bench Lite 27.33% @ $0.34/issue；41% 生成的补丁能解 → 上限在**排序/选择**；naive Zero-Shot CoT 对代码可能反而退化 | Quad 的 C1/C4 拆分量大，但拆完的**每单元验收必须能真失败、可独立复跑**；否则拆得越细只是把错误藏进更多壳 |
| **有可靠 verifier 时，钱花在采样/验证最划算** | test-time compute 的最优分配取决于是否强 verifier（Snell et al. 2024）；compute-optimal 小模型可胜 ~14× 大模型 | 预算信封要有"生成 : 验证"比例；验证覆盖不足时先补验证，而不是加 K 或换强模型 |
| **弱→强的残余是不可验证部分** | Verifier's Law：验证与生成同样难的任务（品味、开放式设计、无客观判据）没有 best-of-N 红利 | 对这部分保留"升级到强模型/人"的显式路由（mte 的 escalation 可承载），不要假装便宜模型能全覆盖 |

**目标函数的正确定义**（否则会自我欺骗）：
> 在**同任务集、同预算上限、同验收（hidden acceptance）**下，比较 ①强模型单 agent、②便宜模型×Quad、
> ③便宜模型×Quad×验证/选择增强（本文方案） 的 **质量通过率 + 成本 + 人工介入 + 交付后缺陷**。
> "接近"= ③的通过率/评分与①的差距显著小于成本差，且不是靠弱验收（测试覆盖、同族裁判）虚高。

---

## 3. 本地项目对照：四个关键轴的现状与差距（代码证据）

### 轴 A：验证（最大差距）

**已有（且不错，不要推翻）**：
- 控制面真实执行 `verify_commands`，F1 前在**干净快照**里整体重跑全树 verify + holdout
  （`flow/final_verify.py:1-30`）；环境失败 vs 产物失败分开记；holdout 原文不泄漏给 executor。
- 抗空洞命令的基本过滤：`plan_check.toothless_verify` / `placeholder_verify` / `_malformed_verify`
  （`flow/plan_check.py`）；生成式 holdout 有独立 verify 角色 + 独立复核（`quad_runner_micro.py:67-190`）。
- 风险分级决定审查强度（`flow/verify_tier.py`：高风险强制独立/跨家族、阈值 0.65、材料翻倍）。
- 模型裁判面板（`flow/checker_panel.py`：majority / debate_judge / mixture）与终审第二裁判
  （`flow/final_review.py:359`）。
- 桌面临界工具存在：`agents/computer_use.py` + `agents/gui_backend.py`（AX 树、点击/输入/截图/快照/diff）；
  `store/transcripts.py` 的 `captures/` 能落产物；`delivery_standard.py` 要求四节 + 证据哈希。

**缺（正是 pstack 的强项）**：
1. **没有项目级、持久的 verification skill**。验收是每个 task 的 planner 现写的 shell 命令：
   没有小 CLI（launch/doctor/drive/evidence/cleanup）、没有 `--dry-run`/机器可读输出约定、
   没有"按用户路径驱动真应用"的驱动层。
2. **没有 Feature Map**（物化记忆/用户路径）。`aspects` 是给规划看的解剖矩阵，不是用户视角的
   "怎么走到/怎么驱动/坑"，也不参与 E1/F1 证据。
3. **没有自证与反空洞**：`toothless_verify` 只做静态文本启发式；没有"先证明检查会失败"的变异/负向
   执行验证；`holdout` 生成失败可整批降级到 `count=0` 还继续走（`quad_runner_micro.py:67-97`；
   `REAL_RUN` 里真的发生过）。
4. **没有维护循环**：没有 `maintain-verification` 的 clean/changed/blocked 三态、没有 sync commit；
   代码变了/Feature Map 过时不会被判为"验证漂移"，验证可能继续通过但描述的代码已不存在。
5. **没有按目标类型的证明标准**：CLI/UI/bugfix/perf 共用同一种"shell 退出码"；`ui_impact` 只是
   文本字段，没有要求截图/视频/无障碍树/性能前后数字；也没有 `benchmark-checklist` 那种"数字能不能信"的核查。
6. **没有形式化验证**：项目自身有状态机（`contracts/unit.py`）、单 driver 租约、outbox 幂等、
   预算 ≤1 等性质，ROADMAP 也承认"属性/模型测试未做"；pstack 的 create/maintain formal verification
   正好对症（本项目也有强模型，能写 TLA+ 或小模型枚举器）。

### 轴 B：选择（便宜模型逼近顶尖的第二大差距）

- 当前执行是**单候选 + 失败才返工**：task 失败按 `attempt_strategy` 指纹阶梯重试，同路线到第 3 次
  才禁重试；没有"成功候选之间择优"，也没有"多候选并行后选最好"。
- 唯一的多候选：C4 **规划**的第二候选 `_maybe_second_candidate`（`quad_runner_aggregation.py:776-830`，
  有成本封顶 15%/2%）；**执行产物层没有**。
- `tournament` 只存在于常量/经济学分类/校准分组（`contracts/unit_spec.py:11`、`quad_delegation.py:111-113`、
  `calibration.py:71`），全仓 grep 无执行/选择实现——**形状是空壳**。
- 没有行为聚类/双重执行一致/小 ranker；没有把"通过不同测试集"当作区分信号。
- 结论： Quad 的分解 + 经济学闸门是好的骨架，但"低价模型的上限是选择"这一条没接上。

### 轴 C：模型分工（便宜生成 / 强判断）

- `agents/session.py:535-600`：`_acquire_exclusive_model` 调 `llm.acquire(difficulty=..., kind=...)`
  **不把 role 传给模型策略**；`role` 只进亲和键/日志。
- `gateways/model/policy.py:1-10` 明说"功能最强优先"；模型排序 `config/model-rank.json` 里有
  `tier=strong/fast`，但选择按 difficulty（light/normal/heavy）+ 经济性，**不是按角色**。
- `config/agents.example.json` 的 `roles.<role>` 选的是 driver（cli/http/api 等），不是模型档位。
- 结果：默认所有角色抢同一池子里最强可用模型；这跟 pstack 的"执行便宜、判断/验证强"是**反的**。
  没有一个配置项能表达"executor 只许用便宜档，checker/F1/verifier 必须强且跨家族"。

### 轴 D：RSI（现在的 RSI 只长产品，不长验证）

- `improvement.py`：`schedule_next` 复制上一版 workspace → 新建 `<project>-vN` Topic；
  `_next_goal` 只是把 target/上一版路径写进目标；`iterations` 记录 status/delivery，没有质量/验证
  覆盖指标；没有"先维护验证技能"，没有"新功能必须进 Feature Map"，没有回归套件（口头说"不回归"）。
- `lessons.py`（reflect）只在人工介入/自治 landing/失败重试用尽触发；常态 Quad 关闭不产；
  只产原则文字，不产检查；`evolution.py` 有"触冻结区 needs_human"的人批语义可复用。
- 结果：RSI 每一版用的是**同一副弱验证**；便宜模型的错误会以相同方式重复；"环境"没有随版本
  变严——与 pstack 的"每次纠错都加固环境"相反。
- 评测：`eval_paper` 已有 Q1 / S1 臂与隐藏验收、bootstrap/置换/Wilson 统计（`eval_paper_metrics.py`），
  但从未有"便宜模型池 vs 强模型池"的预注册对照（STATUS 也承认未跑）。

---

## 4. pstack 方法采用清单（能用的都用）

| pstack 方法 | 采用方式（落到 mte） | 优先级 |
|---|---|---|
| **create-verification-skill**（小 CLI + Feature Map） | 作为项目级工件 `<project>/.agent-stack/verify/`；强模型生成，控制面按 launch→doctor→drive→evidence→cleanup→证据仍在 自证；Quad 的 verify_commands / holdout 优先走它 | **P0** |
| **maintain-verification-skill**（clean/changed/blocked + sync commit） | RSI 每版开始前跑；blocked 不推进 sync；只改验证目录；漂移作为缺陷（不降级为文档更新） | **P0** |
| **prove-it-works / 反空洞** | 新 verify 命令/Feature 驱动必须过"故意破坏版本仍红"（变异/负向执行）；拿不到证据报 inconclusive，不报 pass | **P0** |
| **Feature Map**（是什么/怎么走到/怎么驱动/坑） | `<verify>/features/*.md`；由探索/强模型初建 3–5 条，随 RSI 增长；E1/F1 材料引用；用户路径走查用它 | **P0** |
| **arena / 多候选选择** | 实现 `tournament`：K 个隔离 worktree 候选（便宜模型、不同 lens）→ 同套可执行验证过滤 → 行为聚类/双重执行一致 → 幸存者由强 judge 裁决非执行维度 → 胜者合并，落选进账本 | **P0** |
| **interrogate / 跨家族攻击** | 高风险单元在 E1/F1 用跨家族 checker 尝试击破候选（已有 checker_panel；补"必须给出可执行 repro/变异"） | P1 |
| **模型角色分工（setup-pstack）** | 新增 `roles.<role>.model_tier/model`：executor/explorer=便宜档，planner/checker/F1/verifier-author=强档，验证用指定模型；让 `llm.acquire` 读角色档位并记成本账 | **P0** |
| **create/maintain-formal-verification-skill** | 对状态机/租约/outbox/预算不变量做 2–3 条形式化或穷举属性验证 + 同步点维护；先做"故意违反性质必被抓" | P1 |
| **show-me-your-work** | 从 events/attempts/decision 账本派生 `DECISIONS.md`/`decisions.tsv` 进交付包 | P1 |
| **reflect / correct → encode lessons in structure** | lessons 三分法（check/rule/drop）；check 候选进人批队列；跨 Topic 同类缺陷 ≥2 次必出候选；Quad 正常关闭也触发（有界） | P1 |
| **benchmark-checklist** | perf 类交付必须有前后 profile 与七点口径；评分卡拒绝不达标数字 | P1 |
| **prototype as plan** | 设计类单元（design/prototype）要求 2–3 个可跑变体 + 证据（用 verify skill），而不是长方案；C1 不再只收发散文档 | P1 |
| **in-your-own-words / restate** | 已有（`quad_runner_micro.py:408`，软告警）；保持，可让 C1 checker 强核对 | 已覆盖 |
| **how / why / recall** | 已有（docs/ADR/FTS/`recall_fts.py`）；保持；配合 Feature Map 补"用户路径"视角 | 已覆盖 |
| **laziness / minimal change / fix root causes** | 写进较弱模型的少量约束（executor 已有"不硬编码/清理旧实现"）；不需要新增 prompt 大段 | P2 |
| **no-comments / unslop / bro** | 不直接套在 17.7 万行有设计注释的代码库上；unslop 可作为交付报告的可选文风 lint | 不适用/可选 |

---

## 5. 改造方案（P0–P2，未实施；按依赖排序）

### P0-1 项目级 Verification Skill + Feature Map（先建"长杆"）

**新增（名字可调）**：`flow/verify_skill.py` + prompts；项目工件目录 `<workspace>/.agent-stack/verify/<name>/`：
- `SKILL.md`：Launch / Doctor / Drive / Evidence / Cleanup / Helpers（每个顶栏写真实命令）；
- `control`（可执行，stdlib；`doctor` `snapshot` `screenshot` `drive <feature>` `evidence` `cleanup`；
  `--dry-run`；错误写"下一步怎么改"；可选 JSON 输出）；
- `features/README.md` + 每功能一文件（四节：是什么 / 怎么走到 / 怎么驱动 / 坑；先 3–5 条）。

**生成/自证**（强模型 verifier-author 角色；结果由控制面确定性验收）：
1. launch → doctor → drive 一个已映射 feature → evidence 落盘 → cleanup → 证据仍在；
2. 变异证明：对驱动路径做一次已知破坏（参数/开关/故意坏 patch）必须抓失败；未破坏运行必须成功 → 否则不收录；
3. 特征完整性：每个 feature 的"怎么驱动"引用的命令真实存在；"用户路径"非空；
4. 清理只杀自己起的进程；证据必须在 cleanup 后保留（否则失败）。
**Quad 接线**：
- brief/任务类型：交互式项目任务（UI/CLI/服务）必须引用 verify skill 的驱动命令（没有就先生成）；
- C1 `verify_commands` 优先调用 `control drive/feature`，holdout 从 Feature Map 抽未公开用户路径；
- E1/F1 材料增加 `evidence_manifest`（截图/录屏/命令输出/退出码）；无证据 = incomplete（不是 pass）；
- `delivery_scorecard` 增"验证强度/覆盖"项：holdout 降级为 0、无 Feature Map 驱动、无负向证明，均扣分/显式标注；
- 降级不静默：holdout 生成失败时不假装有独立判据（保持事件 + 评分卡降级，但 F1 不能把"degraded"当"verified"）。

**负向测试**：删掉证据后 cleanup 应失败；故意破坏后检查应失败；错误命令应给出可读 hint；
超时/无权限应报 inconclusive。

### P0-2 执行期 Arena / 多候选选择（打开选择红利）

**实现 `tournament` 或新 `arena` 模式**（可挂在 task 或 Unit 上，由经济学闸决定 K）：
1. 生成：K 个候选（默认 K=3..5），各自独立 worktree/分支 + 不同 lens（上下文/提示侧重/温度），
   **由便宜档 executor 模型**执行；每个候选都跑同一套 verify_commands + holdout + 属性测试；
2. 过滤与聚类：先剔除执行失败；对通过者做行为聚类/双重执行一致（CodeT）与"通过的测试集相同"
   加权；如果有生成的额外测试，一并执行；
3. 排序/裁决：执行可判定维度用确定性打分（通过测试数/复杂度/最小改动）；不可执行维度
   （可读性、设计、安全）才请强档/跨家族 judge 在**幸存者 + 执行证据**上裁决；judge 匿名顺序、
   重复/跨家族；不得覆盖执行失败；
4. 合并：胜者合入；落选候选、验证结果、成本写 `attempts.jsonl`/`phase4_candidates.json` 同族账本；
5. 成本与收敛：K 受预算封顶；抽检 cheap 模型 pass@K 估计；若 K 内无候选通过 → 不无限加 K，
   走升级（强模型/重分解/降级并标注），并记录"生成上限不足"。
6. 防止同质化：候选必须在不同上下文/提示 lens/文件顺序下生成；不能用同一会话重采样冒充。

**验收**：在假 executor harness 下证明"K=3 且至少一个通过时选择器总能选到通过者"；
"所有候选都失败时不选胜者而是升级"；成本/预算铁律不破；`tournament` 不再只是标签。

### P0-3 角色-模型分档（强判断 / 便宜生成）

- 在 `config/agents*.json` / `limits` 增加 `roles.<role>.model_tier`（如 `fast|standard|strong`）或
  `roles.<role>.model`；让 `agents/session.py::_acquire_exclusive_model` 把 `role` 传入模型策略
  （`gateways/model/policy.py` 的 `acquire`），按角色档位过滤候选（而不是全局最强优先）；
- 默认策略：`explorer/executor` → fast；`planner` / `checker` / `F1` / `verifier-author` / `assembler 关键审阅` → strong；
  **验证始终使用强档**；judge 与生成者跨家族（已有 `family_degraded` 阈值）；
- 账本增加 role/model/tier/cost 分组可对账（`attempt_ledger` 已有 model/family 字段，扩 tier/role）；
- 与 `verify_tier` 联动：高风险强制 strong checker + 跨家族；
- 兼容：未配置角色时保持现状（最强优先），但输出明确提示"未配置角色分档，可能正在用强模型跑便宜活"。

**验收**：单测证明 executor 取不到 strong 池、checker 取不到 fast 池；缺档时按显式 fallback
并留痕（不静默降级）；成本账能按角色分组。

### P0-4 RSI：让验证资产随版本单调进化（目标函数改写）

改 `flow/improvement.py`（和 `flow/lessons.py` / `flow/evolution.py` 协同）：
1. 新版本开场任务 = **maintain verification**（clean/changed/blocked；只改 verify 目录；
   blocked 不推进 sync）；同步点存 `<project>/verify-sync.json`；
2. `_next_goal` 增加硬要求：**新功能/行为变更必须新增或更新 Feature Map 条目与驱动命令，
   且可执行证据通过**；旧功能走回归（Feature Map 全量 drive 或分片）；
3. 版本账本增 `verification_coverage`（有驱动+证据的 feature 数 / 总 feature）、`mutation_pass`（抽样负向
   检查通过率）、`quality`（hidden acceptance/评分卡）；**验证覆盖只增不减**（参照已有 coverage ratchet 思路）；
4. 每版收口后 `reflect`：缺陷类别 → 检查候选（测试/lint/Feature 条目）→ `life/gate-candidates.jsonl`；
   人批后落下一版；跨 Topic 同类指纹 ≥2 → 必产候选；
5. 停止条件：当前只有 `max_iterations`；加"连续 N 版质量/验证覆盖不再上升 → 停并报告"；
6. 实测对照：复用 `eval_paper` 的 S1/Q1 机制，预注册 3 臂（强单 agent / 便宜 Quad / 便宜 Quad+本文增强），
   指标：hidden acceptance、强跨家族 rubric、总成本、人工介入、交付后缺陷。

**验收**：假项目迭代 v1→v2 单测：v2 启动必跑 maintain；新 feature 无驱动命令则不能通过；
验证覆盖下降则拒绝派下一版（或告警）；lessons→check candidate 队列有断言。

### P1（依赖 P0 后做）
- **形式化/属性验证**：状态机合法性、预算份额 ≤1、DAG 无环、outbox 幂等；先小规模穷举/属性测试，
  再考虑 TLA+/TLC；带"破坏性质必被抓"的负向证明与 sync commit 维护；
- **interrogate/diff 攻击 + 跨家族 panel**：高风险单元必须通过跨家族攻击（可执行 repro/变异才算缺陷）；
- **DECISIONS.md/tsv**（show-me-your-work）：从 events/attempts 派生，进交付包；
- **benchmark-checklist**：perf 任务强制 before/after profile；评分卡拒绝 `inconclusive` 之外的未证实数字；
- **prototype-first design**：design/prototype 任务交 2–3 个可跑变体 + verify 证据，不交长文。

### P2（可选）
- 报告文风 lint（unslop 的确定性版本）；`laziness` 提示；非关键 UI 的截图/无障碍快照；
- 云端 executor（当前自托管沙箱已够，不优先）。

---

## 6. 改后是什么样（把 pstack 装进 Quad 的运行图）

```
RSI target / 用户目标
   │
   ├─ [强模型] restate / brief / Feature Map & verify-skill 维护（create/maintain）
   │
   ├─ [强模型] C1/C4 规划：每 Unit 绑定 可执行验收 + 证据要求（来自 Feature Map）
   │
   ├─ [便宜模型 × K，隔离 worktree] 候选生成（arena / 不同 lens）
   │
   ├─ [控制面确定性] verify CLI / holdout / 属性测试 / 变异负向 → 过滤 + 聚类
   │
   ├─ [强模型 + 跨家族] 只在幸存候选/证据上做语义裁决（interrogate）
   │
   ├─ 选择 → 合并 → 交付包（RESULT + scorecard + evidence + DECISIONS）
   │
   └─ [强模型 reflect] 缺陷 → 检查候选 → 人批 → 写入 verify-skill / tests / lint
                        └─▶ 下一版 RSI：验证资产只增不减
```

三条不变量保持（甚至更硬）：
1. **低价生成、强判断**：验证/检查/终审永远不吃便宜档；便宜模型只负责生产候选。
2. **执行证据高于模型语言**：judge 不覆盖执行结果；无执行证据只能 inconclusive。
3. **验证是资产**：Feature Map / verify-skill / 负向检查随版本累积，RSI 优化的是"产品 + 验证器"整体。

---

## 7. 什么时候不能靠近顶尖（诚实边界）

- 任务本身**验证≈生成**（开放式审美、战略、无客观判据、模糊需求）→ best-of-N 无红利，必须升级强模型/人；
- 便宜模型的 **pass@K 本身太低**（K 内没有正确候选）→ 先改分解/模型，不是加 judge；
- 验证**覆盖不足/被过拟合**（测试弱、Feature Map 漏路径）→ 分数虚高比低分更危险；需 holdout、变异、
  随机化、外部验收；
- UI/桌面/多端驱动成本高：mte 已有桌面工具面，但 Web/移动 surface 需另建 driver（pstack 也是按 surface 建）；
- 安全：便宜模型 + judge 不构成安全保证（verifier/judge 会被绕过）；安全关键代码必须强模型+形式化/人工。

---

## 8. 参考（本轮检索，2026-12-31）

- pstack 官方/解析：`github.com/cursor/plugins/tree/main/pstack`（README 2026-11-16 口径：23 playbooks / 34 skills / 24 principles）；pstack 指南 Pt.1《Verification is all you need》（2026-08-31）、Pt.2（2026-09-09）；`/create-verification-skill`、`/maintain-verification-skill`、`/maintain-formal-verification-skill`（0.15.28）、`/benchmark-checklist`、`/show-me-your-work`；`feature-map` 四节；"strong model in main chat, cheaper models in code roles"。
- Jason Wei, *Asymmetry of Verification and Verifier's Law*。
- Chen et al., *CodeT: Code Generation with Generated Tests*, ICLR 2023（双重执行一致；+18.8 绝对）。
- Li et al., *Competition-Level Code Generation with AlphaCode*, Science 2022（过滤 99% 样本、行为聚类；≥30% 过测但不对）。
- Xia et al., *Agentless*, 2024（SWE-bench Lite 27.33% @ $0.34；41% 补丁可解 → 选择瓶颈）。
- Huang et al., *Large Language Models Cannot Self-Correct Reasoning Yet*, ICLR 2024；Tyen et al., ACL Findings 2024。
- Jiang et al., *Learning to Code by Learning to Verify*（COVERA, EMNLP 2026 Findings）：generation–verification gap。
- Snell et al., 2024：test-time compute 最优分配依赖 verifier 强弱。
- 代码证据：`flow/final_verify.py`、`flow/verify_tier.py`、`flow/plan_check.py`、`flow/quad_runner_micro.py`、`flow/quad_runner_aggregation.py:776-830`、`contracts/unit_spec.py:11`、`quad_delegation.py:111-113`、`agents/session.py:535-600`、`gateways/model/policy.py:1-10`、`flow/improvement.py`、`flow/lessons.py:170`、`agents/computer_use.py`、`store/transcripts.py`、`flow/eval_paper_metrics.py:47`。
