# ADR-0007：统一事件信封作为账本族的上层投影（目标态；已落地低风险阶段 1）

- 状态：**Proposed（目标态未全量落地）**；**阶段 1 已落地（2026-12-27）**：
  双写 sidecar + 只读投影，见 `src/agent_stack/store/event_envelope.py`
  （commit `04070f4` / `648509a`）
- 日期：2026-12-27
- 相关：`store/topic.py::append_event`、`store/quad.py::append_event`、
  `store/event_envelope.py`、`tests/unit/test_event_envelope.py`、
  [系统架构评审与目标架构设计.md](../../analysis/系统架构评审与目标架构设计.md) §5.4 / §6 F3

## 上下文

事件账本 `events.jsonl` 的行形状「谁写谁定」：topic 级写 `{"ts", "event", …自由字段}`，
unit 级写 `{"ts", "event", "to"/"phase"/"action"…}`；字段不统一、没有序号、没有版本号。
消费方（看板、巡检、外部投影）只能猜键名；新增观测面往往又带一套新账本文件（F3 的成本来源）。
`contracts/**`、`store/**` 都在冻结区（ADR-0010 未拍板），不能大改写入主路径。

## 决策

**目标态**（Proposed）：所有状态变化写 `schema_version=1` 的统一信封；读模型只读信封投影，
现有各账本降级为同一信封族上的 `kind` 视图，新增面不再自带账本文件。

**本版落地的阶段 1（低风险、非破坏性）**：

1. **信封字段**：`schema_version` / `seq` / `ts` / `topic` / `unit` / `kind` / `actor` /
   `from` / `to` / `refs` / `outcome` / `reason_code` / `payload`（+ `partial`）。
   映射口径：旧行 `event`→`kind`、`by`→`actor`，其余自由字段进 `payload`；
   缺 `kind` 或 `ts` 标 `partial: true`。
2. **双写 sidecar**：legacy `events.jsonl` 原样不变；`append_event` 在 legacy 行写出成功后
   追加同目录 `events.envelope.jsonl`（`FILELOCK` + `fsync`，`seq` 取最后一条 +1）。
   sidecar 失败被 `try/except` 兜住只 stderr 留痕，**不影响 legacy 行与异常语义**。
3. **只读投影**：`read_events()` 有 sidecar 读 sidecar，无 sidecar 回退 legacy 归一化
   （`partial: true`、`seq` 按行序补 1..N），两者都无 → `source="missing"` 空投影；
   `diagnose()` 报 `legacy_lines` / `envelope_lines` / `lag` / `in_sync` / `seq_ok`。

## 备选（未采用）

- **继续多账本**：拒绝——把 F3 的成本转嫁给每个消费方。
- **完整事件溯源（ES）**：拒绝——外部副作用不可重放（评审 §4）。
- **直接改写入主路径为唯一信封、legacy 一次性迁移**：本轮不做——冻结区未拍板 + 存量
  `~/topics` 账本兼容面大；阶段 1 的 sidecar 为将来的切换留出对照与回滚面。

## 后果

- 正面：消费方有了稳定字段与序号；旧目录无需迁移即可归一到信封（partial 可识别）；
  sidecar 落后/损坏可被 `diagnose` 检出，恢复后 `seq` 续号不重号。
- 负面：同一条事件写两份（磁盘约 2×）；阶段 2（把信封升为唯一写入口、legacy 变视图）
  仍需要人审，且要迁移消费方逐个切到 `read_events()`。
- 踩坑记录：模块最初放 `ops/`，被 `tests/test-architecture.py` A11 判 `store→ops` 向上依赖
  （store 秩 1 只许依赖 contracts/ports）——最终住 `store/event_envelope.py`。