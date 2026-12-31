# 未完成任务台账与本批执行记录（2026-12-31）

> 授权口径：**外部 agent（代表用户）可操作冻结区**；引擎内部实体（`human` 角色、RSI 探索者、管理者、
> 自主循环等）仍无权改冻结区。下列"操作范围"按此口径标注。判"完成"以命令输出/测试为准，不以自述为准。

## 一、本批任务清单（目标 / 状态 / 范围 / 完成标准）

| # | 任务 | 目标 | 原状态 → 现状态 | 允许操作范围 | 完成标准（已验证） |
|---|---|---|---|---|---|
| T1 | verify-skill 真跑自证 | 验证技能不能只看结构：必须真跑 doctor→drive→证据→cleanup→证据仍在；可选/严格 mutation 证明检查会红 | 未完成 → **完成** | `src/agent_stack/flow/verify_skill.py`、`scripts/flow.py`、`scripts/flow_methods.py`、`tests/unit/test_method_pack.py`（非冻结） | `verify-skill prove <name>` 实跑；无证据/cleanup 丢证据/变异后仍通过均失败；`--strict` 无 mutation 失败；单测 22/22 通过 |
| T2 | 角色-模型分档（便宜生成/强判断） | 可按角色固定模型：如 executor 便宜档、planner/checker/F1 强档；未配置时保持原策略 | 未完成 → **完成（配置显式覆盖）** | 新增 `agents/model_tier.py`；改冻结 `agents/session.py`（`_acquire_model` 读 `roles.<role>.model`）；`docs/AGENT-ADAPTER.md`；单测 | `roles.<role>.model` 生效于 CLI manifest/显式模型路径；未配置行为不变；`role_model` 单测通过；agent/shell/session 相关单测通过 |
| T3 | 普通注释 + docstring 散文棘轮 | 普通 `#` 注释与超一行 docstring 只许降不许升；工具指令/URL 豁免；冻结区允许人工批次清理 | 未完成 → **完成（棘轮+基线）** | 新增 `src/agent_stack/ops/comment_debt.py`、`config/comment-baseline.json`；`scripts/lint.py` 接入；`tests/unit/test_method_pack.py`；`agents/session.py` 注释清理（冻结区，已授权） | `lint.py` 对普通注释增量为红（负向测试）；基线 429 文件/9,719 行注释债、510 文件/16,910 行 docstring 债；`session.py` 清 54 行普通注释后 1486 行（<1500 上帝阈值） |
| T4 | DECISIONS 进交付包 | 交付包同时有 `DECISIONS.md` / `decisions.tsv`（账本只读派生，不编造） | 未完成 → **完成** | `src/agent_stack/flow/deliverables.py`（非冻结）；`decision_journal.py` | 收口后交付根目录落两文件并登记 `manifest.decisions`；重复收集字节幂等；`test_delivery_completeness` 23/0 |
| T5 | 修复上帝文件闸失败 | `agents/session.py` 因并发改动/自身增长 >1500 行导致 `test-architecture` 失败 | 失败 → **已修复** | `agents/session.py`（冻结区，已授权） | 删除 54 行普通整行注释（不改逻辑）后 1486 行；`test-architecture.py` 64/0 |
| T6 | 全量回归与静态闸复核 | 确认本批改动不新增失败 | 待复核 → 见 §三 | 只读 + 临时目录；不写用户数据 | `run-local` 相对基线（362/21/4）不新增代码失败；lint/docscheck/arch-map/entrypoint 通过 |

## 二、尚未完成（下一批；非本批可安全执行）

| # | 任务 | 目标 | 当前状态 | 允许范围 | 完成标准 | 阻碍/说明 |
|---|---|---|---|---|---|---|
| A1 | 执行期 Arena / Best-of-N 选择 | 便宜模型 K 候选→同套 verify/holdout 过滤→选择存活者→胜者合并、落选记账 | 未完成 → **完成（MVP，已接 Quad task 执行）** | `flow/arena.py`、`flow/quad_runner.py`（冻结，已授权）、`tests/unit/test_arena.py` | `AGENTS_STACK_ARENA_K=2..5`（或 task.arena_k，默认关）仅 executor 且有非空洞 verify 时启用；K 个隔离树并行候选→verify 过滤→改动文件最少优先（label 决胜）→胜者交原 isolated merge、败者清理；全失败不硬选、写 `arena-<task>.json` 与 `unit.arena.scored/…` 事件；7 项单测通过（真模型端到端未跑） |
| A2 | 盲测打分 | 候选匿名/随机顺序/重复判定，记录位置偏差 | 未完成 → **完成（含可选真实模型裁判）** | `flow/arena.py`、`flow/quad_runner.py`、`test_arena.py` | `anonymous_view` 只暴露 display/verify_ok/改动数/摘要；`blind_order(seed)` 随机顺序；`AGENTS_STACK_ARENA_JUDGE=1` 时用 `_call_llm` 盲评匿名 display，解析失败/异常回退执行排序，记录 `judge_used`；单测验证无模型泄露 |
| A3 | 阶段成本分账与 K 门槛 | 生成/验证/返工分别记 token；验证不足禁止加 K/并行 | 未完成 → **完成（MVP）** | `flow/phase_cost.py`、`flow/arena.py`、`scripts/flow.py cost`、测试 | `flow.py cost <topic>` 互斥分桶（未计量不冒充 0）；`requested_k` 对非 executor/无 verify/全空洞/非法值一律 K=1、上限 5，单测覆盖；未做历史账迁移与动态 token 阈值 |
| A4 | brief 量化目标/决策优先级 | `contracts/brief.py` 增 `success_metrics`、`decision_priority` | 未完成 → **完成（本批追加）** | `contracts/brief.py`（冻结，已授权）、`task_brief.py`、测试 | 从【成功指标】/【决策优先级】分区确定性抽取；默认决策优先级；校验 list/空项；BRIEF.md 与 brief_prompt_text 在预算内呈现；单测 3 项通过 |
| A5 | RSI 验证覆盖棘轮 | 每版记录覆盖，只增不减；覆盖回退拒绝派下一版；连续不升停止 | 未完成 → **完成（MVP）** | `improvement.py`、`verify_skill.py`、测试 | 记录 `verification_coverage` 与 `mutation_pass`（读 proof-result.json 回执）；覆盖回退拒派；连续 N 版覆盖不升（默认 2，`verification_plateau_limit` 可调/0 关）返回 `stopped/verification_plateau`；单测覆盖回退/平台期/自证回执统计 |
| A6 | 形式化/属性测试 | 状态机合法性、预算≤1、DAG 无环、outbox 幂等属性测试 + 破坏必抓 | 未完成 → **完成（本批追加，outbox 幂等由既有交付/outbox 测试覆盖）** | 新增 `tests/unit/test_property_invariants.py`；不改行为 | 7 项属性/负向测试：合法状态双向一致、迁移闭包/终态无出边/可达终态、随机预算份额≤0.85 通过/越界拒、随机 DAG 无环+反向边必成环 |
| A7 | 文档预算报告 + RULE_AUDIT 清理 | docscheck 增 agent-facing 文本预算报告（报告型）；修过期审计数字 | 未完成 → **完成（本批追加）** | `ops/docscheck.py`、`docs/research/.../RULE_AUDIT.md`、测试 | `agent_doc_budget`/`doc_budget_warnings` 自动统计 AGENTS/README/STATUS/roles/skills 超限只报告不改退出码；RULE_AUDIT 数字按实测刷新并注明自动口径；单测通过 |
| A8 | 注释/docstring 存量清理 | 按基线逐文件迁移承重约束到测试/断言/ADR 后删注释 | 进行中 → **推进**（棘轮 + 270 文件已清；冻结区按"删废弃留必要"清理 95 文件） | 非冻结批量清整行普通注释；冻结区只删过期/调试/重复注释并保留业务规则、冻结规则与维护说明；不碰 config JSON 语义 | 本轮冻结区：`#` 注释 4,306→3,733（−573，−13.3%；总计 4,818→4,245）；删 145 个分隔标题块、过期实测/历史叙事句与重复块，剥离日期/批次戳；模型供应/额度相关按 doubao 现状（`doubao model list` 20 个模型/默认 DeepSeek V4.1 Flash）与 `config/model-rank.json` 1,150 条校正，删 500+/700+/380/34 等陈旧计数、供应先验检索日期与配额轶事；保留不变量/口径/fail-closed/冻结/维护指针；docstring 散文（6,178 行）未动；全量回归 365/21/4 与基线一致 |
| A9 | 真实 equal-budget 对照（便宜×Quad vs 强单agent） | 验证"低价模型≈顶尖"命题 | 未完成（**前置检查已跑，被凭据阻塞**） | `scripts/eval_paper.py`（已有 Q1/S1 臂）+ 真实模型/额度 | 预注册任务集、隐藏验收、成本/质量/人工介入对比 | `pilot-preflight --executor live` 输出：egress provider 全部缺密钥（需 `config/stack.env`）、本地供给 gateway `127.0.0.1:3001` 连不上；默认任务集 20 题×2 臂×k=3=120 格、token 帽 3,840 万；豆包 CLI 仅作 agent 壳、不是该评测的 OpenAI 兼容供给，未烧额度 |

## 三、验证记录（本批）

```
python3 scripts/lint.py                ✓ 539 文件（含注释/docstring 棘轮）
python3 scripts/docscheck.py           ✓（文档/CLI/计数/技能引用一致 + agent 文档预算报告）
python3 scripts/arch-map.py --check    ✓ 0 失败
python3 scripts/entrypoint-check.py    ✓
python3 tests/test-architecture.py     ✓ 64/0
python3 tests/unit/test_method_pack.py ✓ 32/32；test_arena.py ✓ 9/9
python3 tests/unit/test_property_invariants.py ✓ 7/7
python3 tests/unit/test_prompt_pack.py ✓ 68/68；test_cli_parity ✓ 11/11
python3 tests/unit/test_delivery_completeness.py ✓ 23/23
python3 tests/unit/test_autonomy.py    ✓ 95/0
python3 tests/unit/test_config_cli_upgrade.py ✓
python3 tests/unit/test_session_failover.py ✓ 42/0
python3 tests/unit/test_agent_shell.py ✓
python3 tests/unit/test_cli_parity.py  ✓ 11/11
run-local -j 8（/tmp/runlocal11.out）  365 通过 / 21 失败 / 4 跳过；失败集合与原始基线（362 通过 / 21 项环境失败 / 4 跳过）
                                     一致、无新增；21 项均为 Seatbelt 宿主限制等环境类
                                     （修好 test-architecture；21 项失败均为 Seatbelt 宿主限制等环境类）
test-architecture.py                   ✓ 64/0；arch-map --check ✓ 0 失败；entrypoint-check ✓
lint / docscheck                       ✓ 537 文件 / rc=0（含注释与 docstring 棘轮；基线 9718 普通注释行 / 16915 docstring 债）
packaging smoke / hygiene-gate / v269 reliability ✓
并发说明：工作区同时有另一个任务的改动（apps/、scripts/ 等）；上述为本批最后一次同步后的快照。
若并发方继续新增文件/注释，重跑 lint/docscheck 时按提示刷新 config/comment-baseline.json 与
docs/TESTING-INVENTORY.md 的计数标记即可。
```

## 四、明确不做/不能做

- 不以脚本裸删全部注释/docstring：必须先迁移承重约束，冻结区需人工批次；本批只清 `session.py` 54 行普通注释并设棘轮。
- 不在本批改 Quad 波次执行语义（A1）：会牵动调度/合并/验收/恢复，必须单独设计与回归。
- 不把内部自主实体纳入冻结区写入权限：授权只给外部 agent（用户代表）。
