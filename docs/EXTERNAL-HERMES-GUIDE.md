# 外部 Hermes 接入指南

> **这份文档写给你的 agent 读**：你（外部 Hermes 会话）通过 `agent_stack`
> 工具组接入这套多智能体交付系统。本文讲清楚：系统是什么、你能做什么、
> 怎么提交、怎么取回执、什么不该做。`stack_guide` 工具返回的就是这份文档。
>
> 维护说明（2026-12-30）：文中的 v6.85 是写作时的叙述基线；工具 schema、
> 鉴权与回执行为以当前代码、`AGENTS.md`、`docs/STATUS_ZH.md` 和相关测试为准。
> 本轮只做链接/计数与过期平台口径核对，未重写整篇接入协议。

## 这套系统是什么

一套以**递归 Quad 单元树**执行的交付系统（agent-stack v6.88.0；本文写作基线 v6.85，见文首维护说明）。它接目标、
先探索再决定拆分、叶子执行、逐层汇总、C1–C4 独立检查，根节点终审后关闭。
每一步都有账本，验收命令由控制面执行，模型自报"完成"不算证据。

一条目标（Topic）的一生：

```
受理 → C1 规划 → 探索 + C2 → 聚合 + C3 → C4 决策
     → 子 Unit 递归 / 叶子执行 + E1 → 逐层汇总 → 根 F1 终审 → 交付关闭
```

- 拆分按「可独立交付的部分」，不是按阶段；相互独立的兄弟 Unit 可并行。
- 每个 Unit 按 C1/C2/E1/C3/C4 分工检查（`direct` 模式跳过冗余模型审查但必须有可执行验收）；根节点交付前有唯一一次 F1 独立终审；返工带结构化缺陷，不会"假装成功"。
- 生产者与检查者尽量跨模型家族；检查者由控制面调用。
- 交付关闭时，系统会把交付包集中到 `~/deliverables/<topic>/`，并写一条
  **外部回执**到 `delivery-outbox`。

## 优先级：你在第几档

| 来源 | 优先级 | 效果 |
|---|---|---|
| 人（机主） | P0 | 暂停一切在飞工作流，处理完再继续 |
| **外部 Hermes（你）** | P0 | 与人同档，进入同一条优先队列 |
| 管理者提议 | P2 | 只能提议，经探索核实后才立项 |
| 自主探索 | P3 | 系统空闲时自己找的活 |

## 响应信封与版本（schema_version）

外部 HTTP 接口（`scripts/agent-gateway.py`）与 `agent_stack` 工具组返回的每个 JSON
对象都是同一个信封：

```json
{ "ok": true, "schema_version": 1, "...": "各路由自己的字段" }
```

- `schema_version` 的单一事实源是 `src/agent_stack/gateways/external/api.py::SCHEMA_VERSION`，
  网关在唯一出口 `_send` 统一盖章——成功、错误（`ok:false`）、POST 提交回执全部有。
- 各路由顶层字段集合冻结在 `tests/fixtures/external_api_schema.json` 快照里，
  由 `tests/unit/test_agent_gateway.py` 断言对比：字段增删/改名让测试变红，
  改代码的人必须 bump `SCHEMA_VERSION` 并刷新快照（`AGENT_STACK_UPDATE_SCHEMA_SNAPSHOT=1`）。
- 下游消费方：**读到比自己认识的更大的 `schema_version` 就应拒绝自动解析、降级为人工看**；
  同版本内字段只会按快照稳定存在。

## 你的工具

| 工具 | 干什么 | 什么时候用 |
|---|---|---|
| `stack_status` | 总览：阶段分布、在飞主题、回执统计、设备健康、**你的剩余提交额度** | **先调这个** |
| `stack_topics` | Topic 列表：阶段、来源、引擎、总单元数、终态、`request_id`/`reply_to` | 找已有的活，避免重复提交 |
| `stack_tree` | 一个 Topic 的真实执行拓扑：Quad 返回 Unit 树，旧账返回工作流 | 想知道"拆成什么样、卡在哪" |
| `stack_workstreams` | 某 Topic 的工作流；Quad Topic 会附带 Unit 树 | 跟进细节 |
| `stack_handoff` | 读交接包（上一任做到哪、哪些路不行） | 会话被交接时接手 |
| `stack_deliveries` | **取回执**：交付摘要、产物清单/哈希、验证结论、回执状态 | Topic 关闭后 |
| `stack_delivery_ack` | 确认已收到回执（幂等） | 取回并处理完后 |
| `stack_submit` | **提交新目标**（唯一改变状态的工具） | 用户明确要求时 |
| `stack_guide` | 返回本文 | 忘了怎么用时 |

## 提交：带好回执关联

推荐调用：

```json
{
  "goal": "给 myproj 加一个 verify_hook.sh（放在 myproj/scripts/ 下），运行后输出每条 git hook 的存在性与可执行位，全部通过退出 0；同时更新 README 的 hook 一节。",
  "note": "用户希望外部 agent 也能验证 hooks",
  "request_id": "conv-20261211-001",
  "reply_to": "telegram:chat-12345"
}
```

- `goal` 要点名**可验收的产物**（文件、命令、可观察行为）；能写出会失败的
  验收命令就写进去。`echo ok` 这类恒真命令会被计划闸剔掉。
- `request_id` 是幂等键：重复提交同一个 `request_id` 不会产生两条回执。
- `reply_to` 是你自己的会话标识，系统不解释语义，只原样带回。
- 提交后先用 `stack_topics` / `stack_tree` 跟进，不要反复重提同目标。

## 取回执：关闭后不用猜

Topic 进入 `closed`/`failed` 后，系统会写一条回执：

```json
{
  "id": "c96f1d05172d1850",
  "topic": "给-myproj-加一个-verify-hook-sh",
  "request_id": "conv-20261211-001",
  "reply_to": "telegram:chat-12345",
  "outcome": "succeeded",
  "state": "delivered",
  "summary": "# 交付报告 …",
  "artifacts": [{"path": "scripts/verify_hook.sh", "bytes": 1234, "sha256": "…"}],
  "verify": {"gates": [{"gate": "C4", "passed": true}]},
  "delivery_dir": "/home/<user>/deliverables/<topic>"
}
```

取回与确认：

1. `stack_deliveries(reply_to="telegram:chat-12345")` —— 只取你这个会话的回执；
2. 用 `summary` 回复用户，用 `artifacts` 里的 `sha256` 核对产物；
3. `stack_delivery_ack(id)` —— 确认收到，幂等。

回执状态：`queued`（待投递/重试中）、`delivered`（已写 sent 副本或 hook
成功）、`acked`（你已确认）、`dead`（超过重试上限，保留最后错误，需人工）。
投递失败会指数退避重试；`stack_status().deliveries` 能看到积压。

## 看拓扑：不要只看阶段

`stack_tree(name)` 返回真实的 Unit 树，每个节点带：

- `unit_id` / `goal` / `phase` / `schedule_state` / `control_state`；
- `depends_on` / `children` / `checks` / `failure_reason`；
- `escalations`（失败升级与决议状态）。

Quad Topic 没有"工作流"这个概念；不要拿旧 Workstream 字段去猜它的结构。

## 边界与礼仪

1. **提交有闸**：面板 `external.submit_enabled` × 环境变量
   `AGENT_STACK_EXTERNAL_SUBMIT`，任一为关即拒绝；受理准入与人工入口同一道
   闸（`unit.intake_cutover` 未开或 `unit.*` 配置未过闸时同样拒绝）；每天新建
   topic 数有限额（`stack_status` 的 `external.left`）。同目标重复提交落在
   同一条 topic，不重复占额。目标名撞上非外部来源的旧账（旧系统遗留的
   非容器 topic）会被拒绝——换名字，不要试图接管旧账。
2. **failed 的 topic 你救不回来**：那是转人工态。不要重提同目标绕过；
   在讨论里讲清楚，让人 `agent-stack flow retry <topic>`。
3. **只读纪律**：不要直接改 `~/topics`、`~/life`、`~/delivery-outbox` 下的
   文件；那会绕过审查与账本。
4. **回执不是新任务**：`stack_deliveries` 只读；不要用 `stack_submit` 去
   "确认"回执，确认用 `stack_delivery_ack`。
5. **系统 7×24 自主运行**：提交前先 `stack_status` + `stack_topics`，别和它
   正在干的活撞车。

## 想深入了解

- 架构与运行拓扑：`docs/ARCHITECTURE_ZH.md`
- 已知边界与路线：`docs/AUDIT_FINDINGS_ZH.md`、`docs/ROADMAP_ZH.md`
- 运行手册：`docs/系统运行手册-当前实现与验收状态.md`
