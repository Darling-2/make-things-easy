# Architecture Decision Records

记录已经落地、会影响后续结构的关键决策。新决策按编号追加；不要改写历史，
被推翻时新增一条并在旧条目上标 `Superseded by ADR-xxxx`。

| 编号 | 决策 | 状态 |
|---|---|---|
| [0001](0001-recursive-quad-unit-engine.md) | 递归 Quad 单元引擎 | Accepted |
| [0002](0002-single-driver-lease.md) | 单 driver 租约 | Accepted |
| [0003](0003-delivery-outbox.md) | 外部交付回执箱 | Accepted |
| [0004](0004-cross-parent-dependencies.md) | 跨父级依赖与隐式等待环 | Accepted |
| [0005](0005-adaptive-unit-delegation.md) | 自适应 Unit 委派（活树替代静态 WBS） | Accepted |
| [0006](0006-modular-monolith-single-driver.md) | 保持模块化单体 + 单 driver 租约，不做服务化 | Accepted |
| [0007](0007-unified-event-envelope.md) | 统一事件信封作为账本族的上层投影（阶段 1：双写 sidecar + 只读投影已落地） | Proposed（阶段 1 已落地） |
| [0008](0008-quad-kernel-subdomain-split.md) | Quad 内核按子域拆分（阶段 1：已搬出 verify_view / human_text 两刀） | Proposed（阶段 1 已落地） |
| [0009](0009-state-legality-matrix.md) | 状态三轴收敛为一张合法性矩阵（`validate_state()`） | Accepted |
| [0010](0010-frozen-layering-proposal.md) | 冻结区分层（A 层自保支点 / B 层内核结构） | Proposed（待拍板） |
