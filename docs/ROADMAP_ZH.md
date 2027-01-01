# 完善路线图

> 更新：2027-01-02 · 对应版本 **6.88.0**（`pyproject.toml`；v7.1 核心智能与受控自进化已落地）。
> v7.1 增量：两阶段根级合同（Provisional → Committed + Holdout 延后承诺）、探索后 `verify_commands` 确定性重绑、Ring 0 / Ring 1 同心权限圈与 Dream-RSI 0-Token 晋升门；`config/policy-knobs.json` 已登记出厂资产与领域校验，`plan_weights` / `context_allocation` / `calibration` 安全读取生效覆盖值。
> 本文件是当前路线口径；现状细节见 [STATUS_ZH.md](STATUS_ZH.md)，版本历史见 [CHANGELOG.md](../CHANGELOG.md)。
> 6.54–6.71 的历史更新记录只保留在 Git 历史中（工作树不保留过程归档）；阶段定义与验收标准保留在文末供追溯。

## 阶段落地状态（以代码与闸门为准）

| 阶段 | 状态 | 已落地依据 | 未完成 / 边界 |
|---|---|---|---|
| 1 用户体验与交付闭环 | 基本完成 | `src/agent_stack/store/delivery_outbox.py`、`src/agent_stack/flow/delivery_dispatch.py`、`src/agent_stack/gateways/external/api.py`（统一 schema_version）、`src/agent_stack/flow/deliverables.py`；控制台 `/console` 与结果卡同源 | 真实渠道投递与真实会话联调仍属未证明项（STATUS §8） |
| 2 树 / 依赖 / 并发语义 | 已落地 | `src/agent_stack/store/quad.py` 事务与子节点/DAG/预算校验、`src/agent_stack/contracts/unit.py` 状态合法性矩阵、`src/agent_stack/flow/quad_runner.py`；负向测试 + `scripts/arch-map.py::RETIRED_LEGACY_MODULES` 防复活闸 | 超大规模压测与崩溃注入持续补强 |
| 3 上下文与工件 | 已落地 | `src/agent_stack/flow/context_budget.py`、`src/agent_stack/flow/quad_artifacts.py`、FTS5 `search_archive`、typed handoff/port | 预算按任务类型更细估算仍待校准（AGENTS §9） |
| 4 审核 / 返工闭环 | 已落地 | C1/C2/E1/C3/C4/F1（`src/agent_stack/flow/quad_runner_check.py`、`src/agent_stack/flow/quad_verdict_rules.py`）、`src/agent_stack/flow/feedback_render.py`、`src/agent_stack/flow/quad_escalation.py`、`src/agent_stack/flow/decision_gate.py`、`src/agent_stack/flow/human_actions.py` | 真实模型检查者分歧/误报率无数据；跨家族盲审待配置恢复 |
| 5 复杂大型任务证明 | **进行中 / 未证明** | 基准 harness：`scripts/quad-bench.py`、`scripts/eval_paper.py`、`src/agent_stack/flow/pilot_stats.py`（fake 行标 `capability_claim=false`） | 真实 equal-budget pilot 未跑，Quad 优于单 agent **未证明** |
| 6 安装 / 运维 / 公开维护 | 部分完成 | `scripts/bootstrap.py`、`install.sh`、`scripts/backup.py`、`scripts/recover.py`、`scripts/checkpoint.py`、`scripts/privacy-scan.py`、三平台原生沙箱/服务/原语与入口、三平台 CI 矩阵 + `cross-platform-smoke` | Python CLI、dashboard 收敛、配置合并、生成模型数据出 git 未完成（覆盖率棘轮 2026-12-30 已落地：`scripts/coverage-gate.py` + CI `coverage-ratchet` job + `tests/coverage-baseline.json`；src 裸 `Path.home()` 收尾已完成） |

## 当前优先事项（按证据价值排序）

1. **真实 equal-budget pilot**：Q1 live adapter vs 单 agent 基线（隐藏验收），并实机核对真实模型 usage 字段形状与估算精度；当前只有 fake harness 证据。
2. **真实联调**：允许额度下跑 worker-start 真 agent/真模型；真网关 HTTP / LiteLLM / Orca 桌面端 / 真远端 A2A / 真 OAuth IdP / 真 GitHub·Slack·Linear webhook / 真 OTel collector。
3. **CI 与平台**：三平台原生能力已落地（Linux bwrap/systemd、macOS Seatbelt/launchd、Windows AppContainer+Job Object/Task Scheduler），以 GitHub Actions 三平台矩阵 + `cross-platform-smoke` 实跑结果为准；补 Pi 真机联调；覆盖率报告与只增不减棘轮已接入（`scripts/coverage-gate.py`、`tests/coverage-baseline.json`、CI `coverage-ratchet` job，本机 macOS 实测 80.42% / 基线 80.0%）。
4. **产品面收敛**：Python CLI 替代 bash、dashboard 大文件收敛、配置合并/校验深化、生成数据出 git。
5. **真实运行数据积累后**：复核校准阈值、探索者/管理者提议质量与观测阈值标定。
6. **文档持续维护**：深度文档补齐英文；新状态同步 `STATUS_ZH.md` / `CHANGELOG.md`，历史流水交给 Git 历史保存（工作树不留过程草稿）。

---

## 阶段定义与验收口径（原始路线）

## 阶段 1：把用户体验和交付闭环补齐

1. 为外部任务创建稳定的 `conversation_id` / `request_id` / `topic_id` 关联，拒绝重复提交产生重复执行。
2. 增加持久化 delivery outbox：任务完成、失败、需人工处理时均能重试发送到原渠道；记录已发送状态，支持幂等回执。
3. 外部 Topic API 统一暴露 Quad 树、阶段、依赖阻塞原因、关键证据和交付链接；旧 workstream API 仅作为兼容视图。
4. Dashboard 与聊天最终答复采用同一份已审核的根交付，避免两个出口出现不同报告。

**验收**：模拟入口断线、重复消息、进程重启、回调超时和用户重试；每个场景只能产生一个任务和一个最终交付，状态可追踪。

## 阶段 2：保证树、依赖和并发语义正确

1. 在存储事务内批量校验所有 child IDs 唯一、引用范围合法、DAG 无环、深度/总量/预算不超限，然后一次性提交。
2. 定义全局依赖能力；若不支持跨父级依赖，就在接口和审查中明确拒绝，禁止静默降级。
3. 将单元内计划转换成 task DAG；仅并行满足输入、写集合和资源冲突规则的任务。
4. 对取消、重试、超时、失败、子项部分完成、父级恢复编写状态不变量和属性/模型测试。

**验收**：并发创建压测、随机 DAG 与环测试、重复调度测试、崩溃注入；不允许孤儿 Unit、负预算、重复执行、永久 WAITING 或失败被标成成功。

## 阶段 3：上下文和工件可扩展

1. 父级收到固定 token 预算的子结果摘要，不无限堆叠原始长报告。
2. 大文件、长日志、探索记录进入 Artifact Store；父级获得 URI、hash、来源 Unit、验证状态、权限和保留期。
3. 建立“摘要必含字段”schema：结论、证据引用、未解决问题、假设、风险、下游动作。
4. 记录每个 Unit 的 prompt/context/token 使用和丢弃/摘要轨迹，防止关键信息压缩丢失。

**验收**：最大允许树规模下，所有角色上下文在预算内；摘要能通过引用恢复证据；敏感工件不会进入公开报告。

## 阶段 4：让审核和返工形成可追踪闭环

1. 定义 C1/C2/E1/C3/C4/F1 独立合约和证据要求，区分规划正确性、探索充分性、执行验证、宏观决策与整体交付终审。
2. 建立 Quad 专属结构化 `Review → Modify_Request → Rebuttal → Accept/Reject/Escalate` 状态机。
3. 限制返工次数并配置超限升级，保留每轮 diff、缺陷、回应、证据及责任角色。
4. 对需要人类账户、支付、外部发送、提权等动作显式设置人工介入门。

**验收**：负面案例中检查器能发现缺陷；执行者不能自己给自己的变更盖最终通过章；返工超限必停在可操作的升级状态。

## 阶段 5：证明能处理复杂大型任务

建立可重复 benchmark：软件改造、跨文件分析、研究综述、数据处理、长期任务恢复。每个任务提供预期目标、硬约束、参考树或覆盖维度、正确性判据和成本上限。统计拆分遗漏/重复、依赖违反、失败恢复、最终缺陷率、时延、token/金钱成本、人工介入率。

按小型→中型→目标规模分级扩容。只有连续回归满足质量、成本、恢复和安全阈值，才提高动态预算上限；不能仅调大 `max_total_units` 或关掉 `dynamic_budget` 就称为支持大型任务。

## 阶段 6：安装、运维和公开维护

1. 发布明确的配置 schema 与最小无秘密样例；校验缺字段时给出可操作错误。
2. 提供服务安装、升级、备份、恢复、降级、迁移和卸载流程，避免部署只靠复制文件。
3. 将测试分成纯单元、集成、Hermes 契约、故障注入和 live 探针；默认 CI 只跑安全离线集。
4. 为事件、指标、审计日志定义保留和脱敏规则；公开 bug report 模板不得要求上传密钥或私人日志。
