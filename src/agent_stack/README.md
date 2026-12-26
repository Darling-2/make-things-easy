# src/agent_stack — 包结构

依赖只能向下：`contracts → ports → runtime → gateways → agents → flow → apps`。
`store` 与 `ops` 是横切层。分层方向由 `scripts/arch-map.py --check` 与
`tests/test-architecture.py` 锁死。

| 目录 | 职责 | 不该放什么 |
|---|---|---|
| `contracts/` | 纯数据形状：Topic、QuadUnit、Verdict、Defect、Handoff | 业务判断、IO、模型调用 |
| `ports/` | IO 边界：exec、state、clock、session、filelock | 具体 provider、业务流程 |
| `runtime/` | 沙箱、特权、容量、准入、优雅停止 | 编排逻辑 |
| `gateways/` | model / message / external 三类外部世界适配 | 流程状态机 |
| `agents/` | 角色适配与会话；`shell.py` 是统一执行壳，`drivers/` 是 cli/http/mailbox/api 及 A2A/OpenAI 等后端 | 跨角色编排 |
| `flow/` | 编排：入口、Quad（引擎/拆分/委派/契约/治理/打回）、交付、质量、自主 | 直接环境/网络访问 |
| `apps/` | 控制台只读数据层、引导（bootstrap/onboarding/discovery）、配置 CLI、诊断与 Swarm 视图 | 写业务状态 |
| `ops/` | 引擎租约、检查者调用、文档/卫生、常驻壳 | 业务流程 |
| `store/` | Topic / Quad / handoff / outbox / transcripts 持久化 | 业务判断 |

阅读顺序：`contracts/topic.py` → `contracts/unit.py` → `store/topic.py` →
`store/quad.py` → `agents/shell.py` → `agents/session.py` →
`agents/drivers/base.py` → `flow/quad_runner.py` → `flow/deliverables.py`。

更完整的模块登记见 [docs/ARCHITECTURE-MAP.md](../../docs/ARCHITECTURE-MAP.md)。
