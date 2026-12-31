# 文档索引

项目主页：[English](../README.md) · [简体中文](../README.zh-CN.md)

## 入门

- [English Getting Started：demo → 真模型 → 首次交付](GETTING_STARTED_EN.md)
- [新手指南：一条消息如何变成最终交付](BEGINNER_GUIDE_ZH.md)
- [Beginner's Guide: How a Message Becomes a Final Delivery](BEGINNER_GUIDE_EN.md)
- [开发入口：给冷启动 AI agent 的单一入口](../AGENTS.md)
- [运行与验收手册（当前实现）](系统运行手册-当前实现与验收状态.md)

## 架构与契约

- [系统架构和运行拓扑](ARCHITECTURE_ZH.md)
- [架构地图：域、模块、放置规则](ARCHITECTURE-MAP.md)
- [架构决策记录（ADR）](adr/README.md)
- [Unit 树主体设计审计与自适应委派改造](UNIT_TREE_REDESIGN_ZH.md)
- [系统深度解读（HTML，9 张内联架构图）](SYSTEM-DEEP-DIVE.html)
- [Agent 接入契约：任何运行时都能当执行者](AGENT-ADAPTER.md)
- [CLI 引擎适配：runtime.json](RUNTIME-ADAPTER.md)
- [外部 Hermes 接入指南](EXTERNAL-HERMES-GUIDE.md)
- [Webhook 公网入站反代形态：nginx/Caddy 样例、威胁模型与本地证据](WEBHOOK_REVERSE_PROXY_ZH.md)
- [出站 Webhook 通道：终态交付事件的 HMAC 签名投递（默认关闭、可审计）](OUTBOUND_WEBHOOK_ZH.md)
- [真实证明判读标准：pilot/Orca/magpie/overlay 一键脚本 runbook](LIVE_PROOF_RUNBOOK_ZH.md)
- [便携插件架构：任意设备、任意 agent、任意 API](PORTABLE_PLUGIN_ZH.md)

## 现状与路线

- [系统现状：定位、架构、六目标、版本演进、限制与下一步（当前口径）](STATUS_ZH.md)（含 OTel traces/metrics/logs 观测口径）
- [全景体检与改进报告（2026-12-28：六维评分、风险清单、实际改进）](HEALTH_AUDIT_2026-12-28.md)
- [能力上限与分解质量：计量/接地信号/经济学闸门/equal-budget 对照](CAPABILITY_CEILING_ZH.md)
- [多路并发稳定供应：加权并发池、供应商/设备并发与节奏、事件级判活、当轮改派、持久化与运维](SUPPLY_STABILITY_ZH.md)
- [企业级可靠性与安全专题：审计 P0、四批修复、行为变更与未证明项](RELIABILITY_SECURITY_ZH.md)
- [工程完善路线图（v6.88.0 当前口径）](ROADMAP_ZH.md)
- [可认领的新手任务（基于真实卫生扫描数据）](GOOD_FIRST_ISSUES.md)

## 历史归档（只读，结论以 STATUS_ZH.md 为准）

- [路线图历史更新记录（6.54.0–6.71.0）](archive/ROADMAP_UPDATE_LOG_ZH.md)
- [PR #2 合并材料：v6.75–v6.80 整系统升级](PR2_SUMMARY_ZH.md)
- [系统审计发现：能力、缺陷与限制（6.62 时期快照）](AUDIT_FINDINGS_ZH.md)
- [Swarm / Orca 复用对照表：adopt/adapt/reject 与功能面映射](SWARM_ORCA_REUSE_ZH.md)
- [外部项目对照：缺点、优点与复用决策](EXTERNAL_REUSE_ZH.md)
- [Alma 与成熟程序复用对照：ACP/herdr/magpie adopt/adapt/reject](ALMA_REUSE_ZH.md)
- [自主进化闭环：设计记录与历史断点（feat/self-evolution）](SELF_EVOLUTION_ZH.md)

## 研究

- [paper-2027 预注册协议（2026-12-22 历史协议重建：R2/R3/R4/R5/R6/R8.3 代码已实现口径）](research/paper-2027/PREREGISTRATION.md)
- [外部多智能体协作实践对照（土豆姐 / Cognition / Anthropic / Cursor，2026-12-31）](research/multi-agent-practices-20261231/REPORT.md)
- [第二轮深度研究：上下文压缩 / 裁判 / 路由 / 奖励黑客 / 技能 / 人机监督（2026-12-31）](research/multi-agent-practices-20261231/ROUND2.md)
- [第三轮深度研究：验证独立性 / 交接失败模式 / 提示注入 / 工具契约（2026-12-31）](research/multi-agent-practices-20261231/ROUND3.md)
- [第四轮深度优化：断点续做 / 终审判据自改披露 / 生产可靠性（2026-12-31）](research/multi-agent-practices-20261231/ROUND4.md)
- [Agent-facing 文本审计（规则增殖治理，2026-12-31）](research/multi-agent-practices-20261231/RULE_AUDIT.md)

## 测试、发布与仓库

- [入口清单（manifest）](ENTRYPOINTS.md)
- [产品与交互：任务驾驶舱契约](PRODUCT_UX_ZH.md)
- [桌面端（Electron 原生控制台）：使用、架构与边界](../desktop/README.md)
- [测试清单与验证边界](TESTING-INVENTORY.md)
- [仓库地图：哪份是源码，哪份是历史](PROJECT-MAP.md)
- [安全配置与公开发布](SECURITY_AND_GITHUB_ZH.md)
- [本发布包清单](PUBLICATION_MANIFEST.md)

## 四个「体检」的分工

`bin/agent-stack --help` 指向本节。四个入口的职责范围如下：

| 入口 | 查什么 | 什么时候敲 |
|---|---|---|
| `agent-stack setup`（`flow.py setup` / `doctor --quick`） | 阻塞项快速体检：Python 版本、agent 后端可用性、数据目录可写；结论先行、只给一条下一步，只读不写配置 | 第一次上手、或「能不能开始」不确定时 |
| `flow.py setup --init` / `scripts/bootstrap.py` | 发现与生成：探测 PATH 上 agent CLI 与活网关（magpie/LiteLLM/Ollama），生成 default 指向可用后端的 `config/agents.json`（不覆盖已有配置、不写密钥）；探测不到如实报阻塞 | setup 报后端缺失时；bootstrap 另有 `--check` 只读预演与能力矩阵 |
| `agent-stack doctor` | 深度部署体检（bash 清单）：Hermes 配置段、profile 同步、systemd 单元、模型链、权限、running_stale | 改了配置/部署后；有红项先跑这个。注意 `--full` 开关不存在（参数会被忽略），quick 即 setup |
| diagnostics（控制台诊断页 `/api/console/diagnostics`） | 结构化八组体检（engine/services/store/dag/transcripts/delivery/capacity/config），level/evidence/remedy 机器可读 | 在控制台里看系统健康与深度追踪时；CLI 入口未做 |

另：`agent-stack health` 只采样资源（内存/温度/负载）不做判断，
与上面四个都不同。setup 与 doctor 后端判定走不同路径
（setup 查实际可执行后端，doctor 查 Hermes 部署配置），
结论不一致时以 setup 的「能不能派活」为准、doctor 的
「部署对不对」为辅。
