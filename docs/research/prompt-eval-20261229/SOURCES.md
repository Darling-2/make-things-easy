# 外部来源清单

- 访问日期：**2026-12-29**（全部为当日实际抓取；arXiv 页面取 abstract/HTML 原文，Anthropic 页面取正文段落）
- 复核日期：**2026-12-29**（第二轮：S1–S15 全部 URL 逐条重新抓取核对标题与摘要；见文末「复核记录」）
- 选择口径：优先官方文档 / 论文原文 / 开源仓库；二手博客只用于定位原始来源，不作为结论依据
- 标注：★ = 本报告结论的直接依据；○ = 背景或边界条件

---

## 一、LLM-as-a-judge：偏差与校准

### S1 ★ Judging LLM-as-a-Judge with MT-Bench and Chatbot Arena
- URL：https://arxiv.org/abs/2306.05685
- 类型：论文（arXiv:2306.05685，v1 2023-06-09，v4 2023-12-24）
- 关键结论：把强模型当裁判评估开放式回答可行，但存在三类系统性偏差——
  **位置偏差**（position）、**冗长偏差**（verbosity）、**自我增强偏差**（self-enhancement）；
  作者给出多裁判、交换顺序、引导推理等缓解手段。
- 对本报告的作用：支持"同模型/同家族裁判存在系统性偏袒，独立上下文不能消除家族偏好"这一判断（G9、P2-1）。

### S2 ★ Large Language Models are not Fair Evaluators
- URL：https://arxiv.org/abs/2305.17926
- 类型：论文（arXiv:2305.17926，v1 2023-05-29，v2 2023-08-30）
- 关键结论：仅改变候选答案在上下文中的**出现顺序**就能显著改变质量排名；
  论文报告 Vicuna-13B 在 80 题中的 66 题上可以借顺序优势"赢过" ChatGPT；
  提出多证据校准（Multiple Evidence Calibration）、平衡位置校准（Balanced Position Calibration）
  与人在回路校准（Human-in-the-Loop Calibration）三类修正策略。
- 对本报告的作用：说明"裁判顺序/呈现方式"本身会改变结论，是 G3（口径不可见）与 G4（位置/引用不可核）
  之外必须纳入设计的第三个变量。

### S3 ★ LLM Evaluators Recognize and Favor Their Own Generations
- URL：https://arxiv.org/abs/2404.13076
- 类型：论文（arXiv:2404.13076，2024-04-15）
- 关键结论：自评偏差的机制是**自我识别**——GPT-4、Llama 2 对"这段是我自己生成的"有非平凡识别准确率；
  微调实验显示自我识别强度与自偏好强度**线性相关**；作者认为自识别会干扰无偏评测。
- 对本报告的作用：直接支撑"同一模型在独立上下文里审自己家族的产物 ≠ 盲审"，
  是本方向背景（测试阶段统一路由到同模型）必须配标注集的根本原因。

---

## 二、verifier / checker 的有效性

### S4 ★ Let's Verify Step by Step
- URL：https://arxiv.org/abs/2305.20050
- 类型：论文（arXiv:2305.20050，2023-05-31）
- 关键结论：把监督拆成**结果监督**与**过程监督**后对比，**过程监督显著优于结果监督**——
  对中间推理步骤的反馈比只对最终答案的反馈更有效。
- 对本报告的作用：支持"缺陷必须落在可定位的中间产物上"（G4、P0-3）；
  过程监督的前提是反馈指向具体位置，否则过程监督退化为结果监督。

### S5 ○ Training Verifiers to Solve Math Word Problems
- URL：https://arxiv.org/abs/2110.14168
- 类型：论文（arXiv:2110.14168，2021-10-27）
- 关键结论：可验证性可以单独训练成一种能力（verifier 给候选答案排序），
  在 GSM8K 上显著提升正确率。
- 对本报告的作用：说明"验证"是一个独立能力维度，可以被度量；本仓库的
  `evidence_strength`（none/weak/ok）是同方向的既有实现。

---

## 三、分解与多 agent 失败模式

### S6 ★ Why Do Multi-Agent LLM Systems Fail?
- URL：https://arxiv.org/abs/2503.13657
- 类型：论文（arXiv:2503.13657，v1 2025-03-17，v3 2025-10-26）
- 关键结论：用扎根理论从 **1600+ 标注轨迹**归纳出 14 类失败模式，分三大类——
  **系统设计缺陷**（system design issues）、**agent 间错位**（inter-agent misalignment）、
  **任务验证**（task verification，含提前终止）；配套 LLM-as-a-judge 标注管线的可靠性被专门验证；
  干预（规范、对话管理、验证策略）把任务完成率最高提高约 15.6%（v3 正文
  「max improvements of 15.6%」），仍不足以解决 MAS 失败。
- 对本报告的作用：核心依据——多 agent 系统的失败第一大类在**规范侧**，
  因此"先修提示词/schema/契约，再谈加裁判或加辩论"。

### S7 ★ SWE-bench: Can Language Models Resolve Real-World GitHub Issues?
- URL：https://arxiv.org/abs/2310.06770
- 仓库：https://github.com/SWE-bench/SWE-bench
- 类型：论文（arXiv:2310.06770）+ 开源项目
- 关键结论：2294 个来自真实 GitHub issue 的软件工程任务构成可复现评测；
  判定靠**实际执行测试**，不靠模型自述"已完成"。
- 对本报告的作用：支撑本仓库"程序负责落权、模型自报完成不算证据"的不变量，
  也是本报告把"缺陷能不能在真实上下文里被复现"列为关键指标的依据。

---

## 四、证据引用与 claim 强度

### S8 ★ Enabling Large Language Models to Generate Text with Citations (ALCE)
- URL：https://arxiv.org/abs/2305.14627
- 类型：论文（arXiv:2305.14627，v1 2023-05-24，v2 2023-10-31）
- 关键结论：提出首个"生成带引用文本"的自动评测基准 ALCE，
  用 citation precision / recall 等**专门指标**衡量——
  文本流畅不等于引用正确，且引用质量必须被单独度量。
- 对本报告的作用：支持把"缺陷引用能否在材料里定位"（`path_anchor_rate`）
  做成独立指标，而不是混在"整体质量"里。

---

## 五、上下文与位置效应

### S9 ★ Lost in the Middle: How Language Models Use Long Contexts
- URL：https://arxiv.org/abs/2307.03172
- 类型：论文（arXiv:2307.03172，v1 2023-07-06，v3 2023-11-20）
- 关键结论：相关信息在长上下文中的**位置**会显著影响模型表现——
  开头与结尾最好，中段明显变差。
- 对本报告的作用：解释本仓库 `assemble_material`（合同前置、章节截断留痕）为什么必要，
  也是 G8（合同优先靠标题关键词启发）的风险依据。

---

## 六、结构化输出 / 约束解码

### S10 ★ Guiding LLMs The Right Way: Fast, Non-Invasive Constrained Generation (DOMINO)
- URL：https://arxiv.org/abs/2403.06988
- 类型：论文（arXiv:2403.06988，2024-02-07）
- 关键结论：形式语言约束解码能保证输出符合 schema，但既有方案**有生成开销**，
  且若与模型子词词表对齐不当会**显著降低任务准确率**；
  DOMINO 通过子词对齐 + 预计算 + 投机解码做到几乎零开销。
- 对本报告的作用：支持"格式问题应由约束解决"的方向，
  同时解释了本报告为什么**不**在本仓库引入约束解码（网关层不统一、收益不确定）。

---

## 七、debate / self-consistency 的边界

### S11 ★ Self-Consistency Improves Chain of Thought Reasoning in Language Models
- URL：https://arxiv.org/abs/2203.11171
- 类型：论文（arXiv:2203.11171，v1 2022-03-21，v4 2023-03-07）
- 关键结论：采样多条推理路径再边缘化投票，在**答案唯一但解法多样**的推理任务上带来显著提升。
- 对本报告的作用：界定适用边界——代码审查里同一份 diff 的正确结论基本唯一，
  self-consistency 的前提不成立。

### S12 ★ Improving Factuality and Reasoning in Language Models through Multiagent Debate
- URL：https://arxiv.org/abs/2305.14325
- 类型：论文（arXiv:2305.14325，2023-05-23）
- 关键结论：多个模型实例多轮辩论可在数学/策略推理与事实性上带来提升，
  且可作用于黑盒模型、对所有任务使用同一套提示词；**代价随轮数线性增长**。
- 对本报告的作用：支持"辩论是可选的加法、不是默认配置"，并给出成本口径的提醒。

### S13 ★ More Agents Is All You Need
- URL：https://arxiv.org/abs/2402.05120
- 类型：论文（arXiv:2402.05120，v1 2024-02-03，v2 2024-10-11）
- 关键结论：仅靠"采样 + 投票"（Agent Forest），性能随 agent 数量提升，
  提升幅度**与任务难度相关**；与既有复杂方法正交。
- 对本报告的作用：给出"加裁判数量"的收益条件（任务难度），
  是 P2-1/P2-3（成本口径）讨论的依据。

---

## 八、工程实践（官方）

### S14 ★ Building effective AI agents
- URL：https://www.anthropic.com/engineering/building-effective-agents
- 类型：官方工程文章
- 关键结论：最成功的实现不是用复杂框架，而是**简单可组合的模式**；
  区分 workflow（代码决定路径）与 agent（模型自己决定路径）；
  推荐**从最简单的方案开始**，只在必要时增加复杂度；
  交互式/有状态的 agent 相比一次性调用更贵更容易出错。
- 对本报告的作用：支持本报告的优先级——先修规范（提示词/schema/契约），
  再考虑增加 agent 或辩论这类复杂度。

### S15 ★ Effective context engineering for AI agents
- URL：https://www.anthropic.com/engineering/effective-context-engineering-for-ai-agents
- 类型：官方工程文章
- 关键结论：从 prompt engineering 转向 **context engineering**——
  问题变成"什么样的上下文配置最可能产生想要的行为"；
  上下文是**有限预算**，主张少而准、避免上下文腐化（context rot）与信息拥挤。
- 对本报告的作用：支撑本仓库 `MATERIAL_BUDGET`/`EVIDENCE_BUDGET` 的预算化装配路线，
  以及 G8（合同优先不能只靠标题关键词）的改造方向。

---

## 未采纳/未采信的来源（留档，避免下次重复找）

- OpenAI 官方文档 `platform.openai.com/docs/guides/structured-outputs` 与 `/guides/evals`：
  当日抓取被 Cloudflare 拦截（返回 "Sorry, you have been blocked"），**正文未取到**，
  因此不作为结论依据，仅记录存在。
- Anthropic `docs.anthropic.com/en/docs/build-with-claude/structured-outputs`：
  页面为客户端渲染，抓到的是空壳 HTML，**正文未取到**，不作为结论依据。
- vLLM 仓库 issue（关于 `guided_json` 被静默忽略的讨论）：
  当日只能检索到二手博客的转述，**未能打开原始 issue 正文**，因此不引用其编号。
- 科普/媒体类二手解读（如某中文科技媒体对 MAST 的报道）：只用于定位原始论文，不引用其结论。

---

## 复核记录（2026-12-29）

- **逐条可访问性**：S1–S13 的 13 个 arXiv abs 页面、S14/S15 两个 Anthropic engineering 页面、
  S7 的 `github.com/SWE-bench/SWE-bench` 仓库页均成功返回；页面标题与上列标题一致，
  摘要/正文关键句与各自「关键结论」一致，无失效链接、无编号错配。
- **本轮更正的描述**：
  - S2：校准策略按摘要原文改为「多证据校准 / 平衡位置校准 / 人在回路校准」三类；
  - S6：MAST 三大类按摘要改为「系统设计 / agent 间错位 / 任务验证」，干预收益按 v3 正文改为最高 **15.6%**（原写约 14%）。
- **未采纳来源**仍保持不引用：OpenAI 文档被 Cloudflare 拦、Anthropic structured outputs 为客户端渲染空壳、
  vLLM issue 仅二手转述、中文二手报道不作为结论依据。
