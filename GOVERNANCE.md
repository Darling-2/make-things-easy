# Governance / 治理模型

> 当前阶段：**BDFL（项目作者最终裁决）+ 逐步开放的核心贡献者评审**。
> 项目由个人发起并维护，随着贡献者增长按下列规则逐步分散决策权。

## 角色

| 角色 | 职责 | 权限 |
|---|---|---|
| **Maintainer（BDFL）** | 架构方向、发布节奏、冻结区变更、最终合并裁决、安全响应 | 全部路径审批与 tag/release 发布 |
| **Reviewer** | 评审 PR、复现问题、维护文档与测试 | 非冻结区 `Approve`；由 Maintainer 邀请 |
| **Contributor** | 提交 issue / PR / 文档 / 测试 / 基准数据 | 非冻结区 PR；需通过 CI 门禁 |

当前 Maintainer：`@Darling-2`（见 `git shortlog` 与 GitHub 仓库归属）。

## 决策规则

1. **非冻结区 PR**：至少 1 位 Reviewer 或 Maintainer 评审 + CI 全绿即可合并。
2. **冻结区变更**（`config/frozen.json` 列出的路径，含运行时、契约、状态存储、安全边界）：必须由 Maintainer 人工确认；PR 描述须写明失败模式、兼容策略与恢复办法；需附对应负向测试。
3. **架构决策**：新增子系统、状态机语义变化、权限/沙箱边界变化须先写 ADR（`docs/adr/`），再进入实现。
4. **分歧**：先在 issue/PR 中基于证据讨论；48 小时无共识由 Maintainer 裁决并写下理由。涉及安全与许可的变更不接受"先合并再讨论"。
5. **发布**：tag 遵循 `v<pyproject.toml version>`（如 `v6.85.0`），由 `.github/workflows/release.yml` 校验版本、跑门禁、构建分发包并创建 Release。

## 贡献者晋升

持续提供高质量 PR / 评审 / 问题复现 ≥3 次的贡献者，可经 Maintainer 邀请成为 Reviewer；Reviewer 连续 6 个月无活动转为 Emeritus（保留致谢，不再要求评审）。

## 安全披露

见 [SECURITY.md](SECURITY.md)。请勿在公开 issue 中披露可复现的漏洞。

## 行为准则

见 [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md)。
