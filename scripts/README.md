# scripts — 脚本分类

`scripts/` 同时承载现役入口、运维工具、评测工具和旧兼容库。**按类别找，不要按文件名猜。**

## 1. 现役入口（systemd / CLI / 用户命令）

| 脚本 | 用途 |
|---|---|
| `flow.py` | Topic/Unit CLI：run/status/topics/workstreams/delivery/deliveries/handoff |
| `autonomy.py` | 自主探索服务入口 |
| `agent-dashboard.py` | 控制台 HTTP :9200 |
| `agent-bridge.py` | 外部消息桥 |
| `supervisor.py` | 服务监督 |
| `manager.py` / `manager_patrol.py` | 管理者巡检 |
| `system_manager.py` | 系统 Manager |
| `system_status.py` | 系统状态快照 |
| `due.py` / `maintenance.py` | 到期任务与维护 |
| `daily_digest.py` | 每日摘要 dead-man switch（systemd timer 08:30，独立 oneshot，不寄生 autonomy） |
| `skills.py` | 技能生命周期 CLI（`bin/agent-stack skills`：list/get/draft/review/publish/rollback/archive/pin/curate） |
| `search.py` | 跨 Topic 只读 FTS5 检索与索引（`bin/agent-stack search`：`--index` / `--json` / `--status`） |
| `memory.py` | 有界用户画像/长期记忆（`bin/agent-stack memory`：status/get/write，超限报错不截断） |

### 1.1 外部 agent 接入（按需启动，不进 systemd）

| 脚本 | 用途 |
|---|---|
| `agent-gateway.py` | 面向任意系统/agent 的 HTTP 接口 :9300（提交/拓扑/转录/回执） |
| `agent-inbox.py` | 系统外 agent 的信箱 CLI（list / show / complete） |

这两个是**可选接口**：不配置 `config/agents.json` 时系统仍走默认 CLI，
不会因为没启动它们而缺失能力。

## 2. 运维 / 恢复 / 安全

`backup.py`、`recover.py`、`checkpoint.py`、`health.py`、`liveness.py`、
`bootstrap-check.py`、`security-audit.py`、`hygiene.py`、`tidy.py`、
`queue-gc.py`、`canary.py`、`skills-audit.py`、`collect_deliverables.py`（交付物回填/索引重建兜底，due 任务与手动 `--topic`）。

## 3. 模型供给

`build-model-catalog.py`、`model-allocator.py`、`model-learn.py`、
`model-rateplan.py`、`model-stats.py`、`model-supply-sync.py`、
`providers-status.py`、`policy-status.py`、`refresh-models.py`、`selftest.py`。

## 4. 评测 / 研究

`eval_*.py`（含 `eval_checker.py` 检查者对照）、`paper_*.py`、`react_baseline.py`、`freeze_benchmark.py`、
`mast_annotate.py`、`dep_check.py`（依赖图 mermaid/JSON/环检测；原 build_graph.py 与之重复已删）。

## 4.1 手动入口（登记在 docs/ENTRYPOINTS.md，不接调度）

`self_evolve.py`（沙盒自进化，默认 prepare-only，候选 diff 由人提交、证明更好才准备替换；不接探索者自动落地，冻结区永不自动动）。

### 4.2 按需手动工具（不接调度、无运行期自动调用——按需人工运行）

| 脚本 | 用途 |
|---|---|
| `capability-report.py` | 能力账本聚合报告：分散账本 → 一份只读 markdown |
| `decomposition-review.py` | 分解质量事后评分：对账账本 → 分桶报告 + 权重建议 |
| `guardrail-calibrate.py` | 注入预筛校准集跑分（只量 prompt_injection_guardrail 启发式） |
| `legacy-drain.py` | 旧引擎排空报告：只观测活动 legacy topic，不删不迁 |
| `paper_datasets.py` | paper-2027 R3 数据集适配器（MBPP/HumanEval/SWE-bench Lite/tau2-bench） |
| `validate-pilot-tasks.py` | equal-budget pilot 任务集校验（隐藏验收初始必须失败） |
| `live-proof.py` | 真实证明一键入口：pilot k=1 smoke/Orca 真派/magpie 429 消化/overlay 三断言，缺条件 fail-closed 逐项报缺（判读见 docs/LIVE_PROOF_RUNBOOK_ZH.md） |

## 5. 开发 / 兼容 / 一次性工具

`fake-hermes.py`（零 token 假模型桩）、`dash-shot.py`、`dash-text.py`、`patch-rsi.py`、
`patch-selfheal.py`、`propagate-soul.py`、`sync-profile.py`、`switch-tier.sh`、
`safe_edit.py`（命中恰好一次的脚本化替换原语）、`recall_fts.py`（FTS5 历史会话检索）、
`priv-exec`、`_shell.py`、`sandbox.py`、`priv.py`、`msgtypes.py` 等。

> `scripts/` 不是废弃目录：`life.py`、`manager.py`、
> `dispatch.py`、`delegation.py` 等旧库仍有现役引用（迁移债）。删前必须
> `grep` 全仓引用；不要把"看起来旧"当"可以删"。

## 规则

- 新的一次性工具放 `scripts/` 并在此登记；不要把它接进 systemd 或 `bin/agent-stack`。
- 新现役入口必须同时更新 `bin/agent-stack` 帮助、systemd 模板（如需要）和
  `docs/ARCHITECTURE_ZH.md` / 本文件。
- 脚本里的路径使用 `STACK = Path(__file__).resolve().parents[1]`，不要硬编码本机路径。
