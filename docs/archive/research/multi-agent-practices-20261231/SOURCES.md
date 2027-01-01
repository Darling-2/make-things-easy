# 来源清单（2026-12-31 抓取）

> 可信度说明：
> - **一手**：作者本人发布（博客/X 长文/prompt 库）。
> - **二手**：社区整理/翻译/汇总（数字可能有出入，已标注）。
> - **视频线索**：B 站搬运/翻译视频（仅作为存在性与主题线索，不作为数字依据）。
> - 所有外部数字均为作者自述或其实验设定内结果，未做独立实验复现。

| 编号 | 标题 | 类型 | 链接 | 备注 |
|---|---|---|---|---|
| S1 | Lauren Tan（@poteto / 土豆姐）Agent 指挥方法手册 | 二手整理（CSDN） | https://blog.csdn.net/Helen_Liang_1989/article/details/172891539 | 2026-12-22 发布；含六原则、七步、多 Agent 组织、信任金字塔、提示词库、核验回执（指出 3,000/11,000 PR 等为作者自述）。本文 §2.1 / §3 的主要来源。 |
| S2 | 土豆姐带 50 个 AI 做游戏 4.5 小时，她却说还不好玩 | 二手复盘（掘金） | https://juejin.cn/post/7719503864631410723 | 2026-12-16；直播时间轴、并行/串行判断、毒舌评委 5/10、F2 反馈热键、7 条铁律。 |
| S3 | 浏览破千万！全网刷屏的「土豆姐」提示词，核心居然这么简单？ | 二手解读（头条 · 程序员鱼皮） | http://m.toutiao.com/group/7716832725931393579/ | 2026-12；restate、反向访谈、/bro、词汇即能力、delusional prompt、删规则、倒金字塔。 |
| S4 | Lauren Tan X Prompt Tutorials & Guides（39 条） | 社区聚合（poteto.fyi） | https://poteto.fyi/en/prompts | 2026-12-31 拉取；39 条按主题分类、逐字 X 原文。含 audit agent-facing text、inverse pyramid、quick fixes、codebase is memory、verification entrypoint、catch-up prompt、/correct、/reframe。 |
| S5 | B 站视频线索（4 小时直播实录 / 2500 PR 访谈 / 56 分钟完整课） | 视频 | https://www.bilibili.com/video/BV1uqmdzGEa6/ · https://www.bilibili.com/video/BV1JiSxzEEYx/ · https://www.bilibili.com/video/BV1y7s66JEGs/ | 仅作主题存在性线索，未逐帧核验。 |
| S6 | Multi-Agents: What's Actually Working（Cognition · Walden Yan） | 一手 | https://cognition.com/blog/multi-agents-working | 2026-04-22；clean-context review（2 bugs/PR，58% severe）、Smart Friend、manager Devin、writes single-threaded、map-reduce-and-manage。承接《Don't Build Multi-Agents》(2025)。 |
| S7 | The political economy of multi-agent governance（Anthropic） | 一手 | https://www.anthropic.com/research/multi-agent-governance | 2026-12-09；5 类集体失败与对照实验数字（rate limit 23/24h·31%；规则 1/5 加 vs 1/100 删；quotes-only 58% vs 69%；coordination 20%→100%）。 |
| S8 | How we built our multi-agent research system（Anthropic） | 一手 | https://www.anthropic.com/engineering/multi-agent-research-system | 90.2% 提升、~15x token、token 解释 80% 方差、effort scaling（1 agent 3–10 calls / 2–4 子 / >10 子）、output 存外部只回指针、end-state eval、long-horizon 总结。 |
| S9 | How and when to use subagents in Claude Code（Claude 团队） | 一手 | https://claude.com/blog/subagents-in-claude-code | 2026-04-07；何时用 subagent（研究/并行/新鲜视角/验证/流水线）、10+ 文件或 ≥3 独立块信号、custom subagent 的 description 触发、when overhead isn't worth it。 |
| S10 | Building a C compiler with a team of parallel Claudes（Anthropic） | 一手 | https://www.anthropic.com/engineering/building-c-compiler | 2026-02；超高质量测试、lock file 认领、per-agent container、put yourself in Claude's shoes。 |
| S11 | Agent swarms and the new model economics（Cursor · Wilson Lin） | 一手 | https://cursor.com/blog/agent-swarm-model-economics | 2026-07-20；trees/leaves、5 类失败模式与修法、review lenses、Field Guide、模型经济学（$1,339 vs $10,565；workers 69–90% tokens）、specs as prompts。 |
| S12 | Scaling long-running autonomous coding（Cursor） | 一手 | https://cursor.com/blog/scaling-agents | 2026-01；长期 swarm / 200k LOC 浏览器实验背景。 |
| S13 | How I Manage 13 AI Coding Agents Across 10 Projects（Boris Cherny 实践汇总） | 二手汇总 | https://dev.to/turman17/how-i-manage-13-ai-coding-agents-across-10-projects-160k | 汇总 Boris Cherny（Claude Code 作者）公开用法：5 并行会话、plan mode first、单一 CLAUDE.md、subagents、hook、给 Claude 验证自身的能力（2–3x）。未直接核验一手发言。 |
| S14 | Aligning AI Teams（arXiv 2611.17820） | 预印本 | https://arxiv.org/abs/2611.17820 | 团队安全对齐缺口、diffusion of responsibility、designated safety lead + safety specification 文档有效。 |
| S15 | The Multi-Agent Tax（CACM blog） | 二手/评论 | https://cacm.acm.org/blogcacm/the-multi-agent-tax/ | 把 effort 规则写下；pass references instead of copies（150K → 2K）。 |
| S16 | Why Multi-Agent Systems Fail in Production（DigitalOcean） | 二手 | https://www.digitalocean.com/community/conceptual-articles/why-multi-agent-systems-fail-in-production | hand off structure not stories；每个等待有 timeout + referee。 |
| S17 | Concise by Design: Right-Sizing Agent Communication Networks（arXiv 2612.28309） | 预印本 | https://arxiv.org/pdf/2612.28309 | 传决定，不传转录；嵌套小团队 3–5 个；只在能修正、避免重复时通信。 |
| S18 | When Context Hurts: The Crossover Effect of Knowledge Transfer on Multi-Agent Design Exploration（arXiv 2605.04361） | 预印本 | https://arxiv.org/pdf/2605.04361 | 设计类任务中「相关上下文」可能锚定设计空间、反而有害；按基线探索度决定是否注入。仅作 P2 观察，不入本轮建议。 |

## 引用到项目内的对照点（工作树内可查）

- `docs/STATUS_ZH.md`（2026-12-30/31 现状与限制）、`AGENTS.md`（三条不变量、心智模型）
- `docs/REAL_RUN_INTRO_VIDEO_2026-12-31.md`（试跑问题 1–16）
- `flow/quad_delegation.py`（`assess`、`_classify_work_shape`、`guidance_text`）
- `flow/quad_runner_check.py`（`_prior_defects_section`、`_anchor_check_defects`、`_convergence_metrics`）
- `flow/quad_runner_final.py`（`_panel_needed`、`_panel_run`、`_ensure_reverse_plan`）
- `flow/quad_runner_micro.py`（`_micro_generate_plan`、`knowledge_context` 注入）
- `flow/lessons.py`、`flow/autonomy_knowledge.py`（教训层与知识检索）
- `agents/registry.py::route`、`config/agents.example.json`（角色路由）
- `contracts/brief.py`、`flow/prompt_pack.py`（brief 抽取、结构化收缩）
- `src/agent_stack/ops/docscheck.py`（stale 检查、计数闸、orphan 检查）

## 未能一手核验 / 待补

- 土豆姐团队的 PR 数、回滚率等：作者自述，无独立审计。
- pstack 中各斜杠命令（`/reframe`、`/sharpen`、`/poteto-mode`）在最新版是否仍可用：未逐一核验，以项目当前文档为准。
- S13（Boris Cherny）为二手汇总；未找到其一手长文原文链接。
- S8 原页抓取失败（返回空），内容依据检索摘要与公开转述；数字（90.2% / 15x / 80%）为多方转述一致的数据。
