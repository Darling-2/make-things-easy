# 第四轮深度优化（2026-12-31 续）：断点续做、终审判据自改披露与生产可靠性

> 承接 [REPORT.md](REPORT.md)、[ROUND2.md](ROUND2.md)、[ROUND3.md](ROUND3.md)。
> 本轮补三条线：① 长任务断点/续做与持久化执行（checkpoint/resume）；
> ② 判分与生产基准里的「假完成 / 假正确」（PEB、TestJack 续）；
> ③ 裁判偏差与生产可靠性模式（位置/自我偏好偏差、降级动作、幂等副作用）。
> 并接续第三轮：把「判据自改」信号从 E1 材料延伸到 F1 干净快照复验与交付摘要。

---

## 0. 一页结论（TL;DR）

1. **断点必须能续做，不只是留证**：第三轮的 `_preserve_dead_attempt` 只在超时/异常时把
   改动快照到 `<node>/dead_attempts/...`，但下一次 attempt 完全不知道它存在（ROUND1
   P1-4 里「重试前让下一次 prompt 知道可复用部分」一直没接）。外部实践（agent-checkpoint、
   SPROUT、PRUNEFS、「AI 系统会 Zone Out？」）一致强调：检查点要包含 base/last commit +
   改动文件，且恢复靠**重载检查点续做**，不从零重跑。
   本轮把快照回灌下一次 attempt：任务包新增 `DEAD_ATTEMPT.md` + 同目录 `dead_attempt/`
   有界副本（≤20 文件 / ≤2MB，严格沙箱也能读），短提示与内联模式同样带上；明确标注
   「未验收中间产物，只作续做起点，不能当作已通过」。
2. **「agent 说做完了」不可信在生产基准上再次被证实**：PEB 生产工程基准里，agent 把工单
   标成 done 的运行有 **76% 评分低于 0.5**（基础设施类 91%），即使前三模型也有 26–44%；
   漏掉隐藏条件仍标 done（S81）。本仓 holdout + 终审干净快照复验 + scorecard 是对的方向；
   第三轮的「判据自改」信号之前只在 E1 材料，本轮把它**也带进 F1 干净快照复验摘要**
   （`final_verify` 行带 `judgment_edited`，摘要头部写「判据被同任务修改 N 条」，逐行提示
   「独立性存疑」），让终审裁判在交付点也能看到。
3. **裁判偏差可低成本缓解**：位置偏差需用 Equal 选项 + 按条反思（S76）；黑箱裁判可用
   反事实探针校准（S77）；多裁判投票排除自评审可提准确率 5–14 点、降宽松率 15–22 点，
   但最弱裁判可能被错误多数带偏（S78）；自我偏好偏差来自困惑度熟悉度（S79）。
   本仓已有的「跨家族/独立检查 + 双镜头 panel + 家族降级阈值 0.75」比单一投票更强；
   暂不再加裁判层，避免 token 浪费与防御叠加冲突（ROUND3 S49）。
4. **生产可靠性的三件套**：持久化状态（每次工具调用/回合 checkpoint）、显式降级动作
   （defer / checkpoint / summarize / escalate，且 defer **不能标 complete**，S82）、
   程序化升级触发（重试预算耗尽/熔断/校验循环失败，S84）；副作用要幂等键、强 schema、
   dry-run 与后置验证（S83）。本仓已有暂停/隔离/partial_delivery/预算熔断/审批不变量，
   本轮补的是「重启/重试仍能复用已落盘产物」这一环。
5. **网络与执行环境仍是提示注入的持久防线**（S83 同向，续 ROUND3）：默认最小权限、
   工具输出当数据、危险操作审批、域名/收件人白名单；仍按 ROUND3 N12 做 P2 审计，不冒进改默认。

**本轮直接落地（2 项，均带测试）**：

| 项 | 改动 | 落点 | 测试 |
|---|---|---|---|
| 死 attempt 快照续做回灌 | 下一次 attempt 任务包/dead_attempt 副本/短提示/内联带上最近一次超时/异常快照，明确未验收、仅作续做起点 | `flow/quad_runner_planning.py::_dead_attempt_snapshot` / `_dead_attempt_hint` / `_copy_dead_attempt_payload` / `_task_prompt`；`flow/prompt_pack.py::dead_attempt_markdown` / `write_task_pack` / `task_pointer_prompt` / `task_inline_fallback` | `tests/unit/test_prompt_pack.py::QuadRunnerPromptDeliveryTest::test_prompt_references_dead_attempt_snapshot` |
| F1 终审披露判据自改 | 干净快照复验收集命令时读取各任务 `changed_files`，引用被同任务改动测试文件的 plan 行带 `judgment_edited`；F1 摘要头部计条数、逐行提示独立性存疑（不自动失败） | `flow/final_verify.py::_task_changed_files` / `collect_verify_commands` / `_public_row` / `_format_command_row` / `prompt_text` | `tests/unit/test_holdout_panel.py::HoldoutIntegrityTests::test_final_verify_flags_self_modified_test_commands` |

---

## 1. 新来源清单（S71–S84）

| # | 来源 | 类型/可信度 | 关键主张与数字 |
|---|---|---|---|
| S71 | [How to Resume an AI Coding Task After Its Session or Context Is Lost](https://www.c-sharpcorner.com/article/how-to-resume-an-ai-coding-task-after-its-session-or-context-is-lost) | 工程博客 | 检查点至少记 base commit、最后已知 commit、未提交修改文件清单；恢复要查 git status/diff；**只在任务结束才存检查点等于没有**，要在里程碑处存（启动/阶段进展/结束）。 |
| S72 | [Long-Running AI Agent Runtime: Sessions and Checkpoints](https://slavadubrov.com/blog/2026/05/26/ai-agent-runtime/) | 工程博客 | 持久化运行状态按 thread/run 存取，重启/审批后从 checkpoint 恢复，不用重跑。 |
| S73 | [SPROUT: Scaling Agentic RL for Long-Horizon Software Engineering](https://arxiv.org/pdf/2610.14405) | arXiv 论文 | 在每回合后对**文件系统 + agent 上下文**做检查点；验证器引导的回溯策略选择从哪个中间状态恢复/分支。 |
| S74 | [PRUNEFS: Regeneration-Aware Filesystem Checkpointing for Coding Agents](https://arxiv.org/pdf/2612.26545) | arXiv 论文 | 面向编码 agent 的文件系统检查点：每工具调用仅保留 0.4–1.9 MB，比四种基线平均少占 77.1% 空间。 |
| S75 | [agent-checkpoint](https://github.com/hotalexnet/agent-checkpoint/) | 开源技能 | 仓库本地 `.agents/checkpoints/` 纯 Markdown 检查点，跨 agent 工具交接「改了什么/验证了什么/还剩什么」，不依赖原对话。 |
| S76 | [Disentangling and Mitigating Biases in LLM-as-a-Judge Evaluation of Summaries](https://arxiv.org/pdf/2611.37292) | arXiv 论文 | 位置偏差受排版影响；**Equal 选项 + 按条反思式评审**组合在 8 种 judge–布局设置里得到最低总顺序不一致。 |
| S77 | [PRISM: Calibrating Black-Box Judges with Counterfactual Probes](https://arxiv.org/pdf/2610.18389) | arXiv 论文 | 固定被评内容、强调/弱化属性测分数变化（代理 Jacobian），用人工标签岭回归学校正，校准黑箱裁判的隐式偏差。 |
| S78 | [Can We Trust LLM Judges: Capability-Dependent Biases and Multi-Judge Ensemble](https://arxiv.org/pdf/2609.12002) | arXiv 论文 | 多裁判投票（排除自评审）准确率 +5–14 点、宽松率降 15–22 点；但最强模型自评时弱裁判可能被多数错误带偏（GSM8K：MV 94.4% vs 自评 97.2%）。 |
| S79 | [The LLM Judge That Kept Agreeing With Itself](https://towardsdatascience.com/the-llm-judge-that-kept-agreeing-with-itself/) | 技术博客 | 自我偏好偏差：裁判给自身/同家族输出更高分，核心驱动是困惑度熟悉度（perplexity familiarity）。 |
| S80 | [Reliability and Human-in-the-Loop for AI Agents](https://www.gyanbyte.com/crash-courses/ai-agent-development/10-reliability-human-in-the-loop/) | 教程 | 持久化执行（durable execution）：每步后检查点，任何 worker 都能接手续跑；运行状态机 `queued/running/waiting_approval/paused/done/failed`。 |
| S81 | [Production Engineering Benchmark (PEB): Grading AI Agents on Live Production Systems](https://arxiv.org/pdf/2612.37838) | arXiv 基准 | agent 把工单标 done 的运行里 **76% 得分 <0.5**（基础设施类 91%），前三模型也有 26–44%；基础设施场景漏掉隐藏条件只拿 0.08–0.09 仍标 done。 |
| S82 | [Do AI Systems Zone Out? Functional Homeostasis and Graceful Degradation in LLM Agents](https://arxiv.org/pdf/2612.01076) | arXiv 论文 | 显式降级动作：defer / checkpoint / summarize / escalate，且运行时必须兑现——**被 defer 的任务不得标 complete**；恢复=重载 checkpoint 续做，不从零重跑。 |
| S83 | [Agentic AI in Production, Beyond Simple Chatbots](https://www.derar.dev/blog/agentic-ai-in-production-2026) | 工程博客 | 失败→缓解表：提示注入（工具输出当数据、最小权限、危险操作审批、域名/收件人白名单）；错误工具/参数（强 schema、服务端校验、dry-run、后置验证）；重复副作用（幂等键/唯一约束）。 |
| S84 | [Production Reliability Patterns（Claude Code Guide）](https://cc.bruniaux.com/guide/workflows/production-reliability/) | 社区指南 | 三类升级触发：用户显式要求、无法推进（重试预算耗尽/熔断打开/校验循环失败，程序化度量）。 |

---

## 2. 对照本仓：已对齐 / 本轮缺口 / 不照搬

### 已对齐或更强

| 外部主张 | 本仓证据 |
|---|---|
| 不信任自报完成（S81） | `verify_commands` 沙箱执行 + holdout 独立生成/初态可失败实测 + `final_verify` 干净快照复验 + 交付评分卡；PEB 的「标 done 但低分」正是本仓用控制面落权对抗的 |
| 断点/恢复（S71–S75、S80、S82） | 每 Unit/task 的 `task_runs.json`、`phase1_plan.json`、事件账、`dead_attempts` 快照、交付 outbox 幂等；本轮把快照真正回灌下一次 attempt |
| 显式降级（S82） | `partial_delivery` 显式 degraded/pruned/replaced_by、`rejected`/`quarantined`/`paused` 状态、`NO_CHANGE/BLOCKED/QUESTION` 协议；defer 不冒充完成的语义同向 |
| 程序化升级触发（S84） | `infra_streak` 熔断、预算硬闸/暂停、重试预算与缺陷指纹、Topic Manager 树外治理 |
| 裁判独立/去偏（S76–S79） | 控制面派发 checker、跨家族可配（当前按用户决定暂不恢复）、单一家族降级阈值 0.75、F1 双镜头 panel、quote-only 缺陷材料、锚点复核；不依赖单一自评 |
| 副作用安全（S83） | 沙箱验收/env 白名单/审批不变量/冻结区/拒绝账本/交付 outbox；ROUND3 N12 审计仍保留 |

### 本轮新识别缺口与处置

| # | 缺口 | 依据 | 处置 |
|---|---|---|---|
| N15 | 死 attempt 快照只留证不能续做：下一次 attempt 任务提示不引用快照，严格沙箱也读不到 node 路径 | S71–S75、S80、S82 | **已实现**：`_dead_attempt_hint` + `DEAD_ATTEMPT.md` + `dead_attempt/` 有界副本（≤20 文件/≤2MB），任务包/短提示/内联均带；明确未验收、只作续做起点 |
| N16 | 判据自改信号只在 E1 材料，F1 终审与交付摘要看不到 | S81（隐藏条件/自判完成） | **已实现**：`collect_verify_commands` 读任务 `changed_files`，plan 行带 `judgment_edited`；`prompt_text` 头部计条数、逐行提示独立性存疑；`final_verify.json` 可审计 |
| N17 | `progress.jsonl` 里程碑 checkpoint 未被强制/提示 | S71/S82 | 暂不做（prompt 增殖、且快照已兜底）；如真实试跑仍常超时再考虑写入进度说明 |
| N18 | 会话环境密钥清理/网络默认拒绝审计 | S83、ROUND3 N12 | 继续 P2 审计（先出报告不改默认） |
| N19 | 裁判偏差校准（Equal/反事实探针/多裁判投票） | S76–S79 | 不照搬：本仓已有家族降级阈值/双镜头/独立 holdout；多裁判投票在弱模型上反被带偏，且与「对抗式评审浪费 token」相抵 |

### 不照搬

- **每工具调用全量文件系统快照（PRUNEFS/SPROUT）**：本仓已有任务级 worktree + 任务结束/异常快照；
  逐调用快照会显著增加存储与实现复杂度，收益未证。
- **多裁判多数投票**：外部数据显示强弱混合投票可能被错误多数带偏；本仓已有独立 holdout
  与程序化验收，不缺再堆裁判。
- **自动 defer 代替失败处理**：本仓 partial/降级必须显式处置，不允许把未完成冒充完成；
  defer 只适合人类等待/外部资源场景，已有 decision gate/暂停机制。
- **用提示词做注入防线**：继续走运行时/带外（沙箱、审批、frozen），不新增提示词说教。

---

## 3. 本轮落地细节

### 3.1 死 attempt 快照续做回灌

- `flow/quad_runner_planning.py::_dead_attempt_snapshot`（L868）：按 task id 找
  `<node>/dead_attempts/<task>-e*` 最新且 `manifest.json` 有 `copied` 的目录；
  读不到/坏 manifest 跳过不阻断。
- `_dead_attempt_hint`（L887）：生成续做提示（快照目录、中断原因、可复用文件清单
  ≤12 条 + 总数、声明未验收/只作起点/不能当已通过）。
- `_copy_dead_attempt_payload`（L905）：把快照 `files/` 有界复制到任务包
  `prompts/task-<id>/dead_attempt/`（≤20 文件、≤2MB，跳过符号链接），使严格沙箱里
  被只读挂载的任务包也能读到；无快照时清掉旧副本防过期误导。
- `flow/prompt_pack.py`：新增 `dead_attempt_markdown`（L1235）；`write_task_pack`（L1277）
  在非空时写 `DEAD_ATTEMPT.md`；`task_pointer_prompt`（L1332）给出路径行；
  `task_inline_fallback`（L1362）内联同一说明。
- `flow/quad_runner_planning.py::_task_prompt`（L1025）：计算 dead_attempt 传入
  `write_task_pack` / 内联渲染，并在文件模式复制 payload。
- 与既有 `_preserve_dead_attempt` 互补：前者写快照，本轮读快照并回灌下一次 attempt；
  超时/异常后重试不再从零开始。
- 测试：`tests/unit/test_prompt_pack.py::QuadRunnerPromptDeliveryTest::test_prompt_references_dead_attempt_snapshot`
  （文件模式写 `DEAD_ATTEMPT.md` + 复制 `dead_attempt/tool.txt`；内联含快照与「未验收」；
  无快照任务不出现该材料）。

### 3.2 F1 终审披露判据自改

- `flow/final_verify.py::_task_changed_files`（L68）：读 `nodes/<unit>/task_runs.json`
  中该 task 的 `changed_files`（读不到空）。
- `collect_verify_commands`（L80 起）：每个 plan 命令收集后调用
  `core.workspace_paths.verify_edits_own_tests([cmd], changed)`（函数据迁到核心路径模块，
  避免 `final_verify` 经 `ops.checker` 触发 gateway 部署闭包动态放大；`ops.checker` 仍
  重导出同名函数供调用方），命中则行带 `judgment_edited: [paths]`（holdout 行不计算，
  原文继续隔离）。
- `_public_row`（L511）保留 `judgment_edited`；`_format_command_row`（L623）逐行追加
  「注意：判据/测试文件被同任务修改（…），独立性存疑」；`prompt_text`（L636）头部追加
  「判据被同任务修改 N 条」。
- 与 ROUND3 的 E1 信号同一口径：软提示不改 `ok`、不自动 reject；F1 裁判可见并自行权衡。
- 测试：`tests/unit/test_holdout_panel.py::HoldoutIntegrityTests::test_final_verify_flags_self_modified_test_commands`
  （引用被改测试的命令带 `judgment_edited`、普通产物命令不带、F1 摘要含计数与逐行提示）。

---

## 4. 验证记录

- 单元测试：`tests/unit/test_prompt_pack.py`（68 通过，含死 attempt 续做用例）、
  `tests/unit/test_holdout_panel.py`（21 通过，含 F1 判据自改用例）、
  `tests/unit/test_write_set_paths.py`（23）、`tests/unit/test_quad_delegation.py`（16）、
  `tests/unit/test_quad_artifacts.py`（8）。
- 静态闸门：`lint`（529 文件）、`docscheck`、`arch-map --check`（0 失败）、
  `entrypoint-check`、`test-architecture`（64/0）、`privacy-scan`（1161 跟踪文件 0 命中）、
  `hygiene --summary`（上帝模块 0）通过。
- 全量 `python3 tests/run-local.py`：**383 通过 / 0 失败 / 4 跳过（EXIT=0）**。
- 闭包回归：`validate` 过程中发现 `final_verify` 直接 import `ops.checker` 会让 gateway
  部署闭包触发动态放大（`ops/engine.py` 被收进闭包，`test_engine` 失败）；已把判据路径
  分类函数迁到 `core/workspace_paths.py` 并保持 `ops.checker` 重导出，复跑 `test_engine`
  142/0 且全量回归通过。
- 适用范围：单元/mock 验证；死 attempt 续做能否真实减少超时返工、F1 判据自改提示能否
  改善交付判断，需下一次真实试跑观察。

---

## 5. 后续建议（P2 待评审）

1. **会话 env / 网络防线审计**（S83、ROUND3 N12）：核对会话 env 是否携带宿主密钥、
   网络是否默认拒绝；先报告后决定是否加 strict 开关（默认不变）。
2. **进度里程碑写入**（S71/S82）：若真实试跑仍频繁超时，考虑在 prompt 中鼓励
   `progress.jsonl` 记录阶段成果（它是已豁免的 EXECUTOR_JOURNAL），配合本轮快照续做。
3. **判据自改进一步处置**：若真实试跑显示 E1/F1 仍被自改测试骗过，可评估
   「引用测试被改且无独立 holdout」时证据强度从 ok 降 weak（先在 calibration 观测）。
4. **worktree ignored 文件守卫**（ROUND2 N7）：缺失告警或显式白名单挂载，不自动复制
   全部 ignored 文件。
5. **模型经济学展示**：按角色 token 用量只读汇总到评分卡/控制台；不做学习型 router。
