# 文档索引

项目主页：[English](../README.md) · [简体中文](../README.zh-CN.md)

## 入门

- [新手指南：一条消息如何变成最终交付](BEGINNER_GUIDE_ZH.md)
- [开发入口：给冷启动 AI agent 的单一入口](../AGENTS.md)
- [系统运行手册：当前实现与验收状态](系统运行手册-当前实现与验收状态.md)

## 架构与契约

- [系统架构和运行拓扑](ARCHITECTURE_ZH.md)
- [架构地图：域、模块、放置规则](ARCHITECTURE-MAP.md)
- [架构决策记录（ADR）](adr/README.md)
- [Unit 树主体设计审计与自适应委派改造](UNIT_TREE_REDESIGN_ZH.md)
- [系统深度解读（HTML，9 张内联架构图）](SYSTEM-DEEP-DIVE.html)
- [Agent 接入契约：任何运行时都能当执行者](AGENT-ADAPTER.md)
- [CLI 引擎适配：runtime.json](RUNTIME-ADAPTER.md)
- [外部 Hermes 接入指南](EXTERNAL-HERMES-GUIDE.md)
- [便携插件架构：任意设备、任意 agent、任意 API](PORTABLE_PLUGIN_ZH.md)

## 现状与路线

- [系统现状：定位、架构、六目标、版本演进、限制与下一步](STATUS_ZH.md)
- [深度优化执行报告 2026-12-27：已实现 / 已验证 / 待确认](../analysis/深度优化执行报告-2026-12-27.md)
- [集成一致性只读审查 2026-12-27：A/B/C/D 四条线 + 证据](../analysis/集成一致性审查-2026-12-27.md)
- [最终收尾与发布报告 2026-12-27：第二轮优化 / 闸门 / 隐私 / push](../analysis/最终收尾与发布报告-2026-12-27.md)
- [系统架构评审与目标架构设计：F1–F11 差距、ADR-0006~0010 提案与分批路径（0006–0008/0010 已落 adr 档案）](../analysis/系统架构评审与目标架构设计.md)
- [能力上限与分解质量：计量/接地信号/经济学闸门/equal-budget 对照](CAPABILITY_CEILING_ZH.md)
- [多路并发稳定供应：加权并发池、供应商/设备并发与节奏、事件级判活、当轮改派、持久化与运维](SUPPLY_STABILITY_ZH.md)
- [企业级可靠性与安全专题：审计 P0、四批修复、行为变更与未证明项](RELIABILITY_SECURITY_ZH.md)
- [PR #2 合并材料：v6.75–v6.80 整系统升级](PR2_SUMMARY_ZH.md)
- [系统审计发现：能力、缺陷与限制](AUDIT_FINDINGS_ZH.md)
- [删除清单：过时/废弃/与设计冲突](DELETION_PLAN_ZH.md)
- [工程完善路线图](ROADMAP_ZH.md)
- [Swarm / Orca 复用对照表：adopt/adapt/reject 与功能面映射](SWARM_ORCA_REUSE_ZH.md)
- [外部项目对照：缺点、优点与复用决策](EXTERNAL_REUSE_ZH.md)
- [自主进化闭环：设计记录与历史断点（feat/self-evolution）](SELF_EVOLUTION_ZH.md)

## 研究

- [paper-2027 预注册协议（2026-12-22 历史协议重建：R2/R3/R4/R5/R6/R8.3 代码已实现口径）](research/paper-2027/PREREGISTRATION.md)

## 测试、发布与仓库

- [入口清单（manifest）](ENTRYPOINTS.md)
- [产品与交互：任务驾驶舱契约](PRODUCT_UX_ZH.md)
- [测试清单与验证边界](TESTING-INVENTORY.md)
- [仓库地图：哪份是源码，哪份是历史](PROJECT-MAP.md)
- [安全配置与公开发布](SECURITY_AND_GITHUB_ZH.md)
- [本发布包清单](PUBLICATION_MANIFEST.md)
