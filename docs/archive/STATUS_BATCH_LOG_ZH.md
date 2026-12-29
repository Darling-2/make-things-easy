# 系统现状批次流水归档（2026-12-26 至 2026-12-29）

> 归档说明（2026-12-29 文档收敛）：本文件由原 `docs/STATUS_ZH.md` 顶部的带日期批次流水迁出，仅供追溯；**当前口径以 [STATUS_ZH.md](../STATUS_ZH.md) 为准**。
> 其中 commit/push 状态为当时快照记录，可能已过时。
> 事实更正（2026-12-29）：原条目中「legacy 旧引擎模块（runner/workstream/final_review 等）仍未物理删除归档」与代码/闸门不符——退役模块清单 `scripts/arch-map.py::RETIRED_LEGACY_MODULES` 中 10 个模块均已物理删除并由 arch-map 防复活；`flow/runner.py` 为现役推进入口、`flow/final_review.py` 为现役 F1 实现、`flow/workstream` 不存在。下方对应条目已就地标注更正。

---

> **2026-12-29 A2A 服务端任务入口批次（本地提交，未 push）**：
> 新增 `gateways/external/a2a_server.py`（纯 JSON-RPC 协议翻译，不 import
> flow/apps）与 `apps/a2a_endpoint.py`（外部提交/任务视图/取消/ListTasks
> 回调接线）；gateway 新增 `POST /v1/a2a`（兼容根路径 POST）实现 v1.0
> `SendMessage`/`GetTask`/`CancelTask`/`ListTasks` 与旧斜杠方法
> `message/send`、`tasks/get`、`tasks/cancel`：messageId 作幂等 request_id，
> task id/contextId=topic 名；CancelTask 复用控制台 close（outcome=cancelled），
> 已取消幂等、终态返回 -32002；错误码 -32700/-32600/-32601/-32602/-32603/
> -32001/-32002；JSON-RPC 响应不盖 `schema_version` 并回 `A2A-Version` 头；
> 流式/push 配置/扩展卡未实现（-32601，capabilities 不宣称）。
> Agent Card 在配置 CARD_URL 时显式声明 supportedInterfaces（`/v1/a2a`，
> 可用 `AGENT_STACK_CARD_A2A_URL` 覆盖）；`a2a_client` 修复 v1 兼容：解包
> `SendMessageResponse` 的 `{"task"}`/`{"message"}`、v1 发送 ROLE_USER+纯
> text part、`TASK_STATE_*` 的 completed/终态归一、StreamResponse 包装识别；
> 协议线形状/方言辅助拆到 `gateways/external/a2a_wire.py`（`a2a_client.py`
> 1534→1468 行，回到 1500 行阈值内）。
> 测试：`test_agent_gateway` 增 A2A 服务端自环/幂等/取消/错误码/卡片声明，
> `test_swarm_a2a_client` 增 v1 包装与请求形状断言；`integration-harness`
> 38→43 项（A2A 服务端自环）。全量回归 **327 通过 / 0 失败 / 30 跳过**；
> lint 479 文件、docscheck、arch-map、entrypoint、test-architecture 50/0、
> privacy-scan 1033 文件 0 命中全绿。

> **2026-12-29 四方向外部调研 P0/P1 落地批次（本地提交，未 push）**：
> ① 可靠性（docs/research/reliability-20261229）：批量 Unit 更新（cas_many/reopen_many/
> resume_many）引入事务 marker 崩溃回滚与坏 marker 隔离；Topic append_event 对齐文件锁
> +fsync；终态投影前预写收口 pending 标记覆盖 set_phase 后崩溃窗口；deliverables finalize
> 先写 manifest 再 prune 旧副本；children 事务 marker 携带 LCA 契约并在恢复时幂等重放；
> 预留租约时钟回拨夹到 0 并写明 wall clock 假设。新增 kill -9 子进程与回滚回归。
> ② 提示词/Checker（prompt-eval）：四份 checker 输出 schema 副本对齐（补 complete/
> evidence_coverage/uncertainties/route_to 与 defects severity/category/repro，清退役
> scribe）；终审 nit 缺省不拦交付；阈值 0.5/0.75 写进裁判提示词；unresolved/
> uncertainties 归一合并；新增 ops/checker.defect_anchors 路径级定位校验；planner 微计划
> 补 outreach 字段与对外审批硬要求；离线评测装置落地 eval/prompt_eval/ 并配
> tests/unit/test_prompt_eval.py（schema 一致性闸 + 负向自测 + golden 20 例基线）。
> ③ Benchmark：新增 flow/pilot_stats.py（exact McNemar、题级 win/loss/tie、
> superiority_gate 与判读说明），pilot_verdict 增加独立于 go 扩样门槛的
> superiority_claim 及 blockers，freeze_benchmark.EXAM_FILES 纳入 pilot 考卷/评测器。
> ④ 集成（integration）：落地 scripts/integration-harness.py 离线跨组件联调（Agent Card、
> Slack/GitHub 验签与重放、A2A 拉卡→send→get→push、outbox 幂等/退避/死信，27 项断言）；
> outbox 自动退避加 ±25% jitter、新增 dead_letters()/redrive() 与 flow deliveries
> --dead/--redrive；自动收口路径不再 force 绕退避。Archify 复检 0 error / 1 warning
> （仅单包集中度）；本地全量回归 **325 通过 / 0 失败 / 30 跳过**；各静态闸全绿。
> 未做：A2A v1.0.1 profile 升级与双向任务端点、MCP 对齐 2026-07-28、outbox 错误分类/
> Retry-After、PID 复用启动时间令牌；store/**、roles/checker.md、agents/checker.py、
> ops/checker.py、final_review.py、flow/quad_*.py 命中冻结区，待人工审阅。

> **2026-12-29 v6.86.0 agent 间交互质量批次（feat/agent-interaction，基线 main 808f30e）**：
> 审计结论：机制已建成但未成为主链路默认协议，落盘保真强、进模型上下文保真弱。
> 六批落地：①反馈保真（统一 renderer、确定性 defect_id、按 task 归属、REBUTTAL 解析+
> checker 复核、vague 分流）；②安全闭环（原生 tool_calls 过审批、A2A origin/https/
> 元数据绑定+总 deadline+input-required 可恢复、decision gate 真放行/迟批 claim/deny 负缓存）；
> ③交接保真（typed handoff 进父级有界摘要、handoff_filter 默认开、sibling contracts 合法 JSON、
> 文件包 manifest 回执、transcript 截断修复）；④checker 材料章节预算装配+合同前置去重、
> planner 字段契约、check_plan 确定性子集、build rubric 不逃逸 verify；⑤Finding/提案字段贯通、
> 治理全局 needs-human、constraints 保留键 denylist；⑥legacy 6 模块物理删除（2461 行）、
> 分层单一事实源、docscheck 计数闸、god-file 增长闸。版本推进 6.86.0。
> 验证：各批相关单测+五闸门全绿，整合闸门见提交记录；本机 VM bwrap namespace 基线失败
> 已对照基线复跑同败，CI 为绿证据。未证明：真实 equal-budget pilot、真网关/Orca/A2A 联调。

> **2026-12-28 深度审计与修复批次（四轮修复已提交并推送 GitHub，模型配置保持单 doubao 不变）**：
> ① holdout 判据链路：超长生成命令不再静默截断，显式记 `command_too_long` 降级并披露；
> 新增 `task_brief.amend_generated_holdout`（只删不改）与 `flow/holdout_arbitration.py`：
> F1 复验失败可归因错误 holdout 时由独立裁判仲裁删除错误命令（最多 `attempts<2`），
> 修复 plan 命令与 holdout 重复时索引错位（行内落 `holdout_index`，不再误删 plan 可见判据）；
> `holdout_quality` 只对 existence 类做同目标去重（保留同目标不同断言 behavior 命令），
> 每条探针命令独立空目录执行防残留污染；单家族降级阈值 0.75 缺评分 fail-closed；
> `gate_judge` CLI 增加独立性守卫；评分卡/RESULT/manifest 如实披露 holdout 降级。
> ② 交付终态：评分卡 tree 检查覆盖全树所有活跃未完成后代并输出结构化 `degraded` 布尔
> （不再匹配中文文案）；`final_verify` 异常时 `record_env_failure` 覆盖落盘完整记录，
> 不再沿用旧成功记录；`_final_verify_check` 先判 `env_failure` 防空列表误判。
> ③ 缺失写入通道：新增 `flow/partial_delivery.py`，父 executor 可在输出中写
> `PARTIAL_DISPOSITION_JSON:`（或人工 `python -m agent_stack.flow.partial_delivery`）对
> 失败子 Unit 落 degraded/pruned/replaced_by，非法/越权整批拒绝留事件；父级重试与整合
> 提示词同步协议；`_check` 在阈值降档前兜底硬缺陷（blocker/major/未分级）不得 pass；
> `parse_delegation_request` 容忍 JSON 后置标记。
> ④ CLI 与文档/环境：`scripts/topic.py status/list` 与 `bin/agent-stack tasks` 正确识别
> Quad 引擎（显示 engine phase/终态/Unit 统计/根失败原因，不再误报“运行中”或无账本）；
> `bin/agent-stack` 解释器选择覆盖 conda/版本化 python 并在无 ≥3.10 时明确报错退出；
> 修复 `quad_runner.py` 触及 6000 行守卫上限；补 launchd 模板与 doctor 的
> pyyaml/launchd/macOS 兜底；`topic_max_tokens` 10,000,000→120,000,000。
> ⑤ 回归与真实数据：本地回归 **325 通过 / 0 失败 / 31 跳过**；lint（381 文件）/docscheck/
> privacy-scan/arch-map（0 失败）/test-architecture（45/0）/entrypoint-check/test-layering/
> `bash -n bin/agent-stack` 全绿；新增 13 项回归单测覆盖索引、质量去重、树检查、结构化
> degraded、partial 处置、final_verify 异常覆盖、Quad CLI；真实 `~/topics` 复核
> `e2e-split-1228`/`e2e-multi-1228` 等显示 closed/succeeded 与正确 Unit 数。
> ⑥ 第三轮深度审计新增修复（未 commit）：① F1 干净快照复验纯环境失败改抛 `QuadInfra`
> 进入 `infra_streak` 统一通道（原静默 STAY 空转、连续失败也不暂停）；② `final_verify`
> 覆盖产物拒绝反斜杠/点段/绝对与盘符路径，并逐段拒绝快照内 symlink 父目录/目标链接，
> 防路径写穿；③ 预算租约“对账回收 + 同一调用结算”不再二次删除租约 KeyError，全局日账
> 未知/已回收租约退款不再倒扣其他 calls；④ partial `replaced_by` 要求同父级、活跃、
> 已完成且非自身，`apply_from_outputs` 与评分卡合法口径统一（空/非法替代者可被父级
> 补交输出修正）；⑤ `bin/agent-stack tasks` 走 `runtime.paths` 认 `AGENT_STACK_HOME`；
> ⑥ `manager_patrol --report` 严格只读（原会轮询治理写队列），并新增 Quad 巡检
> （stale_running / closed_unfinished / stalled_burnout），治理请求 manager 暂不可用/
> 仲裁失败保留 pending 可重试（原误标终态 failed）；⑦ `eval_baseline`/`eval_compare`/
> `daily_review`/`proposal_lineage` 对 Quad 读取真实活跃 Unit/活动/轮数，修 `infra_events`
> 三重计数与跨 topic 覆盖累计；⑧ 再拆分 `flow/quad_plan_views.py`，`quad_runner.py`
> 降至 5939 行；本轮新增回归覆盖上述路径，全量仍 **325 通过 / 0 失败 / 31 跳过**。
> ⑦ 第四轮深度审计新增修复（未 commit）：① 共享工作区 task 验红回滚改走
> `workspace.changed_files`（正确处理重命名/含空格路径）并检查 `restore_paths` 返回，
> 复位失败抛 `QuadInfra` 不再静默留下脏树；② `unit_tasks.normalize_plan` 对超过 4000
> 字符的 `verify_commands` 显式拒绝而非静默截断；③ 调度等待环检测改显式栈迭代 DFS，
> 3000 层深链不再撞 Python 递归上限；④ 树指纹纳入 `checks`/`spec`，防 STAY 漏判进展；
> ⑤ 损坏/非法 `.children-transaction.json` 改名隔离并记录，不砖死 `list()`（补 marker
> 已删除竞态）；⑥ 契约审阅响应坏 JSON/非对象改名 `.invalid` 隔离；⑦ 定向返工清理/归档
> 以 rev/epoch 越过提交点判断，防误清新 epoch 产物；⑧ 治理 `reopen_conflict` 保持
> pending 可重试、request_id 做安全校验；⑨ 冲突解决会话若已自行 `git commit` 收口，
> `finish_conflict_resolution` 识别并纳入复验不再误报失败；⑩ 自治管理者摘要显示 Quad
> 活跃 Unit 完成数；更新过期 F1 STAY 注释。新增回归覆盖上述路径，`test_quad_unit.py`
> 92/92、`test-workspace-diff.py` 27 项通过；全量仍 **325 通过 / 0 失败 / 31 跳过**。
> ⑧ 未做/保留项（如实说明）：模型路由仍为测试用单家族 doubao（用户明确暂不调整）；
> ~~legacy 旧引擎模块（runner/workstream/final_review 等）仍未物理删除归档~~（2026-12-29 更正：退役模块清单见 `scripts/arch-map.py::RETIRED_LEGACY_MODULES`，均已物理删除并由 arch-map 防复活；`flow/runner.py` 是现役推进入口、`flow/final_review.py` 是现役 F1 实现、`flow/workstream` 不存在）；legacy 旧账本字段在部分只读视图中仍按旧口径展示。上述修复已随 2026-12-28 仓库整理批次提交并推送至
> `origin/main`；更早的日期条目中“未 commit/push”为当时快照记录，均已包含在后续提交中。

> **2026-12-28 仓库整理、文档同步与公开发布批次**：
> ① 清理不属于产品/发布面的历史杂物：移除内部 `analysis/` 工作分析（16 文件）、v7 设计草稿
> `DESIGN-SPEC.md` + `DESIGN-PREVIEW.html`、过时的内部清理计划文档，并同步改写
> `docs/adr/0006–0010` 中指向内部评审稿的链接；公开树从 909 个跟踪文件收敛到 **892 个**（移除 19 个旧文件、新增 2 个 prompt_pack 文件）。
> ② 重写 `docs/系统运行手册-当前实现与验收状态.md`：从过时的 v6.53 历史快照更新为 v6.85.0 当前运行与
> 验收手册（Quad 唯一引擎、Unit 状态/闸门、子 Unit 授权边界、CLI 自检/提交/结果、验证与发布闸门、
> 故障排查顺序、文档权威顺序）；`docs/README.md` 重建索引，并将历史 PR/审计/调研文档归入「历史记录」区。
> ③ 同步当前口径：`docs/TESTING-INVENTORY.md`（`tests/unit` 275 个、`run-local` 324/0/31）、
> `docs/PUBLICATION_MANIFEST.md`（892 跟踪文件、发布排除项与实际一致）、
> `docs/SECURITY_AND_GITHUB_ZH.md`（Git 跟踪口径 0 命中；本机 `--all` 仅 gitignored 的
> `config/agents.json` 含 1 处个人解释器路径，不进入版本库）、`docs/PROJECT-MAP.md`、中英文 `README`、
> `CHANGELOG.md`。
> ④ 公开边界复核：`privacy-scan.py`（Git 跟踪口径）0 命中；全仓未跟踪/忽略的本机配置与运行数据不提交；
> 提交前逐项检查暂存 diff，确认无密钥、token、真实邮箱、个人主目录路径、内网地址与运行产物。
> 本批次与 2026-12-28 既有未提交优化（prompt_pack、verify 归一、子 Unit 闸门边界、CLI 修复等）
> 一并在 `main` 提交并推送 GitHub。

> **2026-12-28 全量功能测试与修复批次**：
> ① 验收命令解释器归一不再破坏脚本字面量：`flow/workspace.verify` 旧实现对整串命令做
> `re.sub(r"\bpython\b(?!3)", "python3", c)` / `re.sub(r"(?<!-m )\bpytest\b", ...)`，
> 会把内联验收脚本里的字面量 `'python'` / `'pytest'` 改成 `'python3'` / `'python3 -m pytest'`，
> 导致隐藏判据自伤、任务被误判失败并空转返工（真实 `e2e-multi-1228` 首轮 E1 两度因
> 断言 `top_words` 里的 `'python'` 被改写而失败）。新实现 `_normalize_verify_command` 仅在
> shell 命令位（行首/`&&`/`||`/`;`/`|` 后、且不在引号与 heredoc 内）归一 `python`/`pytest`，
> 保留引号、参数与 heredoc 正文；新增 2 个单测覆盖。
> ② CLI macOS 兼容与失效命令修复：`bin/agent-stack` 的 `dash`/`console`/`enter` 不再无条件执行
> Linux 专有 `hostname -I`（旧版在 macOS 上连 `dash token` 都泄漏 usage 错误且打印空 IP）；
> 新增跨平台 `_primary_ip()`（hostname → ipconfig → Python socket → 127.0.0.1）且只在需要展示
> 地址时求值。`keys` 不再调用已不在发布包内的旧版密钥/登录辅助脚本（旧版直接 rc=127）：
> 自包含 `keys list` 只报密钥是否配置、不打印值，`keys test` 转 `selftest.py models`，
> `keys login` 给出明确指引；`scripts/flow.py phases` 不再导入已删除的 `runner.HANDLERS`
> 崩溃，改为打印 Topic 生命周期与 Quad Unit 九态。
> ③ 测试可移植性：`run-local.py` 把 9 个仅因文案/夹具里出现 `/bin/sh`、`bwrap` 等关键词被误跳过的
> 可移植测试加入 `PORTABLE_TESTS`（checker_readonly、v683_portability、console_agents、mcp_client、
> swarm_ast_fallback、swarm_doctor_hermes、swarm_doctor_perf、swarm_tool_approval_cli、write_set_paths）；
> 修正 `test_console_agents` 硬编码 10 个 builtin（实际 MANIFESTS.BUILTIN 为 14）与
> `test_v683_portability` 未显式清空宿主 `XDG_CONFIG_HOME` 的环境串扰；并新增
> `ShellCliPortabilityTests`（dash/console token 无 hostname 噪音、keys 不泄密、flow phases 可用）。
> ④ 真实系统与全量验证：`e2e-multi-1228`（textkit 六文件，5 条任务验收 + 5 条生成 holdout）
> 修复前因上述归一 bug 两度 verify 失败；切到修复后进程复用返工结果一次通过，`final_verify`
> “10 条判据干净快照复验全过”、scorecard 100、F1 pass、`closed/succeeded`，交付
> `~/deliverables/e2e-multi-1228/`。全量本地回归 **325 通过 / 0 失败 / 31 跳过**；
> `test_quad_unit.py` 86/86；lint（377 文件）/docscheck/privacy-scan（909 文件）/arch-map（0 失败）/
> test-architecture（45/0）/entrypoint-check/`git diff --check`/`bash -n bin/agent-stack` 全绿；
> 另在隔离环境冒烟了 setup/doctor/config/health/flow/topic/skills/memory/search/delivery/dash/
> supervisor/due/maintenance/queue-gc/backup/activity/models/tools/platform/intake 等 CLI 与
> dashboard/gateway HTTP 服务，均无 traceback（doctor 仅提示未装 priv-exec/Hermes 等预期项）。
> ⑤ 子 Unit 闸门授权边界：真实 `e2e-split-1228` 暴露 C1 裁判只看到根任务书 + 子计划，误判只做 alpha 的
> 子单元“遗漏 beta/根 README/汇总报告”并拒绝；根因 `_check` 从未把当前 Unit 目标传给 checker
> （`gate_prompt` 的 `goal` 恒为空），子 Unit 的 C1 实际在拿根级合同考核。新增 `_checker_unit_goal`
> （当前 Unit 目标 + “子单元只负责本单元目标/合同，根任务书由多子单元与父级整合共同完成”边界；
> 根 Unit 保持原样）并注入所有闸门 `kwargs["goal"]`；Micro-Planner 与 C1 材料的任务书标题同步说明
> 子单元只对齐属于本单元的部分；新增 `CheckerUnitGoalScopeTests` 2 项。重启同一 Topic 后 alpha/beta
> 子单元重新规划并 C1 通过，进入 direct 执行（C4 已正常拆出 alpha、beta、根整合 3 个子 Unit）；
> 随后按依赖唤醒根整合子 Unit，父 Unit 在 3 个子 Unit 全部 COMPLETED 后唤醒，执行反向整合任务、
> E1/C3/C4/F1 全过；`final_verify` 21/21 条 verify 判据干净快照复验全过（该轮生成式 holdout 因超长命令被静默截断而降级未执行）、`delivery_scorecard` 100（8/8）、
> Topic `closed/succeeded`，交付 `~/deliverables/e2e-split-1228/` 含 4 个 Unit 的 18 个文件
> （alpha/beta 各自模块、CLI、unittest、根 README 与证据/报告）。
> 本轮未 commit/push；本轮触及的 frozen 覆盖文件：`bin/agent-stack`、`flow/workspace.py`、
> `flow/quad_runner.py`（以及上一批仍在工作树中的 `flow/quad_runner.py` 等）。

> **2026-12-28 阶段汇总直通与验收证据字段补齐（本轮）**：
> ① 阶段汇总不再为“必然被拒”的中间态付费：`_aggregating` 检测到尚有未运行/未完成任务（且非 direct）时，
> 发 `unit.assembly.staged_deferred` 事件，直接用控制面确定性事实报告（`_commit_staged_report` 统一写
> report.md / evidence.json / handoff / 三分区并清反馈）进入 `MACRO_PLANNING`，跳过 assembler 与 C3；
> 所有任务完成后的最终汇总仍走完整 assembler → C3。真实 `e2e-standard6-1228` 中 C2 后进入 AGGREGATING
> 同一秒即完成确定性报告并进入 MACRO_PLANNING（旧链路 standard5 同位置耗时约 99 秒且 C3 必拒后丢弃草稿），
> 最终汇总 C3 首次通过、干净快照复验 8/8（含 3 条 holdout）、scorecard 100、F1 pass、`closed/succeeded`。
> ② 汇总证据补齐 `verify_ok`：`_aggregating` 写 `evidence.json` 的 `task_runs` 之前只保留 `verify` 文本，
> 丢掉了 F1 评分卡（`delivery_standard`）判断运行级验收信号所需的 `verify_ok`；已保留布尔值，避免在缺少
> phase2 文本时把已通过任务误判成“没有验收证据”。
> ③ 测试与真实链路：`test_quad_unit.py` 82/82、`test_quad_intervention.py` 46/46（更新阶段汇总直通后的
> fixture 与断言）；本地回归 **315 通过 / 0 失败 / 40 跳过**；`test_write_set_paths.py` 20/20；
> lint（377 文件）/docscheck/privacy-scan（909 文件）/arch-map（0 失败）/test-architecture（45/0）/
> entrypoint-check/git diff --check 全绿；本轮改动未 commit/push。
> 触及 frozen 覆盖文件：`flow/quad_runner.py`（本轮同时改动 `_aggregating` 与 `evidence` 行）。

> **2026-12-28 中心链路深检批次（本轮）**：
> ① 返工谱系连续性：`quad_runner._merge_task_result` 保留 `original_base_ref` / `attempt_fingerprints` /
> `attempt_level` / `review_gate`，`_schedule_task_rework` 记录首次基线；任务完成行合并 `write_set`；
> `quad_verify_view._task_diff_text` 优先用 `original_base_ref` 到最新 commit 的受限 diff，真实 `e2e-standard3-1228`
> 验证 t2 返工后 E1 可见 4 个文件完整改动（4754 字符），不再只看最后一次增量提交。
> ② 进度停滞误报：`progress_ledger.assess` 只统计「最近一次成功之后」的活跃失败指纹；`_record_check`
> 失败时写真实缺陷指纹（非 gate 名），pass/infra 置空，并排除 reconciliation 行。真实 standard3 中 C3
> 通过后曾因历史失败误报 `repeated_defect>=3`，修复后同类历史失败不再触发停滞。
> ③ 检查评分口径：`ops/checker.py` 两个分数明确口径（`confidence` 为总体把握；`evidence_coverage` 为验收项与
> 关键主张被硬证据覆盖比例，不因长文截断压低），单家族降级机制与 0.75 高阈值原样保留（frozen 覆盖文件，如实披露）。
> ④ 探索产物可改变计划：`_maybe_replan_after_exploration` 除聊天输出外读取 explorer 的 `write_set` 调查文档，
> 对超长文件围绕 `PLAN_CHANGE:` 截取窗口判断；新增文件-only 触发单测。真实 `e2e-standard4-1228` 中
> explorer 落盘 29600 字节 `INVESTIGATION.md`（含 PLAN_CHANGE），记录 `unit.exploration_replan action=confirm trigger=plan_change`。
> ⑤ 阶段汇总与任务交付物口径：真实 `e2e-standard4-1228` 首次 C3 因 `report.md`（控制面阶段汇总）与任务交付物
> `REPORT.md`（manifest 快照 `_snapshot/REPORT.md`）被误判身份冲突而打回一次；已澄清 assembler 提示并新增
> `_C3_MATERIAL_CONTRACT` 材料口径（阶段汇总不登记 manifest；snapshot 条目按快照核对；d3 只核对报告正文四节与
> evidence/manifest 一致；同时把 C3 材料中的 assembler 收尾说明标为非权威并限长，避免会话回复被当成交付事实；新增单测）。
> 真实 `e2e-standard4-1228` 首次 C3 被该口径误伤后重跑通过（5/5、100、F1 pass、closed/succeeded）；
> 修复后新跑 `e2e-standard5-1228`：C3 首次即通过（不再误判 report.md 与 REPORT.md），23 条 unittest 全过，
> 干净快照复验 6/6（含 3 条 holdout 全过）、scorecard 100、F1 pass、`closed/succeeded`。
> ⑥ 验证：本地回归 **315 通过 / 0 失败 / 40 跳过**；`test_write_set_paths.py` 直接运行 20/20；
> `test_quad_unit.py`、`test_quad_delegation.py`、`test_quad_escalation.py`、`test_v675_reuse.py`、
> `test_prompt_pack.py` 全部通过；lint（377 文件）/docscheck/privacy-scan（909 文件）/arch-map（0 失败）/
> test-architecture（45/0）/entrypoint-check/git diff --check 全绿。本轮改动未 commit/push。
> 触及 frozen 覆盖文件：`flow/quad_runner.py`、`flow/quad_verify_view.py`、`ops/checker.py`（`progress_ledger.py` 未在 frozen 清单内）。

> **2026-12-28 深检批次：standard 真实链路修复与证据公平（本轮）**：
> ① `flow/unit_tasks.py::normalize_plan` 为 `write_set` 为空的 explorer 自动补默认调查文档
> `INVESTIGATION-<task_id>.md`；`roles/explorer.md` 澄清“不修代码/不改业务配置，但允许写调查文档”；
> Micro-Planner 指引 explorer 给调查文档路径。修复真实 standard e2e 中 explorer 只靠被截断的会话回复
> 交调查、C2 证据覆盖降级的问题。
> ② 阶段汇总（尚有未跑 task）的 C3 被拒时增加确定性回退：写 canonical 事实报告、清草稿/反馈并进入
> MACRO_PLANNING；`_assembler_fact_boundary` 与 assembler 提示把“已完成/未运行任务”事实边界和
> “只写 report.md、不替未运行任务实现”放到最前，避免模型把未执行任务写成已完成。
> ③ 验收材料 diff 预算改为「提交→文件」两级公平分配，`_task_diff_text` 基础预算 3200→4800；
> 新增 `_cumulative_diff_text` 把最早基线→HEAD 的交付物累计 diff 传入 C3，解决多文件提交时
> 靠前的大报告吃光预算、E1/C3 看不到代码改动导致单家族高阈值（0.75）下 evidence_coverage 0.72/0.65
> 被自动降级返工的问题（单家族降级机制与 0.75 阈值保留）。
> ④ 动态委派 `parse_delegation_request(parent_goal=...)` 拒绝复述父目标当子任务；
> `agent-stack doctor` 缺 `~/.hermes/config.yaml` 时跳过付费后端检查并简洁退出，不再打印 traceback。
> ⑤ 真实 e2e `e2e-standard3-1228` 全链路 closed/succeeded：C1→explorer（落盘 21442 bytes 调查文档）→C2
> accept→阶段汇总 assembler 幻觉被 C3 拦截→确定性回退→C4 confirm→executor（修复+18 测试）→E1
> 经 diff 公平升级后 accept（0.78）→最终 assembler 汇总→C3 经累计 diff 升级后 accept（0.80）→C4
> →干净快照复验 5/5（含 3 条 holdout 全过）→scorecard 100→F1 pass→closed/succeeded。
> ⑥ 验证：本地回归 **315 通过 / 0 失败 / 40 跳过**；`test_write_set_paths.py` 直接运行 19/19，
> `test_quad_unit.py` 82/82，`test_prompt_pack.py` 24/24，`test_unit_tasks.py`、`test_quad_delegation.py`
> 通过；lint（377 文件）/docscheck/privacy-scan（909 文件）/arch-map（0 失败）/test-architecture（45/0）
> /entrypoint-check/git diff --check 全绿。本轮改动未 commit/push。
> 触及的 frozen 覆盖文件（如实披露）：`flow/quad_runner.py`、`flow/quad_delegation.py`、
> `flow/quad_verify_view.py`、`ops/checker.py`、`roles/checker.md`、`flow/plan_check.py`、
> `flow/workspace.py`、`bin/agent-stack`（其中部分为同日上一轮已改动并保留未提交）。

> **2026-12-28 自主判断型提示词与委派升级（本轮）**：① 角色提示（`roles/{executor,explorer,planner}.md`）
> 与 `flow/prompt_pack.py` 任务包/短提示改为目标导向、简洁交代任务与材料入口，去掉替 agent 拆步骤、
> 固定结尾 `DONE` 与内联长协议；新增「信息不全或需求模糊时」指引（区分已确认事实/关键未知/可逆假设，
> 不编造，不拿空壳迎合验收）。executor 需要动态委派时按任务包内可选 `DELEGATION.md` 自读，不默认塞进提示词。
> ② `flow/quad_delegation.py` 支持从子契约保守推导 `signals`（显式传入仍优先，硬校验保留：写集重叠、
> 预算 ≤0.85、波次/子节点上限）；`quad_runner.py` micro/macro/replan/assembler 提示改为原则式，
> 新增 Unit spec 与任务书 objective 去重（避免真实 prompt 中目标重复四次）。
> ③ `ops/checker.py` 与 `roles/checker.md` 明确「已写出的合理假设/未决点/验证路径不阻塞」，
> 写进 `uncertainties`，不再“判不准一律 revise”；有具体 blocker/major 才打回。
> ④ 真实 e2e 暴露并修复 `plan_check.placeholder_verify` 误杀：Python 验收命令里合法的 `"TODO"` 业务数据
> 不再当占位符；`e2e-autonomy-1228`（C1 重规划后）与最终代码 `e2e-autonomy2-1228` 均 `closed/succeeded`
> （executor 文件包短提示 1025 字符 + 3 份材料 5429 字符，干净快照复验 6 条、holdout 3 条全过，scorecard 100，F1 pass）。
> ⑤ 验证：本地回归 **315 通过 / 0 失败 / 40 跳过**；lint（377 文件）/docscheck/privacy-scan（909 文件）/
> arch-map/test-architecture（45）/entrypoint-check/git diff --check 全绿。本轮改动未 commit/push。
> 涉及 frozen 覆盖文件：`roles/checker.md`、`ops/checker.py`、`flow/quad_runner.py`、`flow/quad_delegation.py`（如实披露）。

> **2026-12-28 收尾批次**：① `prompt_pack.write_text_pack(prune=True)` 在返工重写任务包时
> 清理上一轮遗留且本轮不再提供的 `FEEDBACK.md` / `VISIBILITY.md` 等材料，避免 agent
> 扫目录读到过期意见；可见性文件抬头如实说明 strict 沙箱只挂载工作区与任务包。
> ② `roles/planner.md` 重写为与 executor/explorer 同风格的短角色说明（只写任务相关边界，
> 不再混入旧 v2 JSON 任务图模板；控制面 C1/C4 仍走独立 JSON 通道不读它）。
> ③ 生成式 holdout 提交前复核遇本地 CLI 瞬时失败重试一次再判 unavailable；真实 e2e
> `e2e-final-1228` 跑通 closed/succeeded（executor 文件包提示 666 字符 + 3748 字节材料，
> holdout 5 条，干净快照复验 2 条 plan + 4 条去重后 holdout 全过，scorecard 100，F1 pass；
> 该轮运行时复核一次瞬时 unavailable，随后独立真实模型复跑 64.7s 返回全 keep）。
> ④ 最终验证：本地回归 315 通过 / 0 失败 / 40 跳过；lint/docscheck/privacy-scan/arch-map/entrypoint/test-architecture/git diff --check 全绿；工作树仍未 commit/push。
> **验收范围（2026-12-28 确认）**：本项目以 macOS 本机为唯一实际运行验收平台；新增/修改功能须保持跨平台兼容（不写死 macOS，保持 Linux/Windows 可移植与测试可跑），但不在其他平台真实运行验收；其他平台不再列为阻塞缺口。
> **本机测试阶段路由（2026-12-28）**：`config/agents.json` 当前把 planner/checker/executor 等角色统一路由到 `doubao`，`fallbacks` 置空，暂不使用 copilot/codebuddy/minimax 等外部 agent；同模型独立上下文检查沿用单家族降级机制（更高阈值 0.75）继续可用。`copilot`/`codebuddy`/`minimax` 驱动定义与跨家族检查能力保留在配置/代码中，测试结束后恢复 roles/fallbacks 即可启用。
> 快照日期：2026-12-26；**2026-12-28 增量**：① 能力感知提示词文件包落地（`flow/prompt_pack.py`）：
> executor/explorer/assembler 只拿短提示词，任务书/契约/继承上下文/可见性/打回意见写入
> `<unit>/prompts/task-<id>/TASK.md` 等文件由 agent 自读；无工具 planner/checker 通道改为
> 紧凑去重内联与合法紧凑 JSON；开关 `AGENT_STACK_PROMPT_FILES` / `roles.<role>.prompt_files`。
> 真实 e2e `e2e-files-1228` 成功（executor 会话 prompt 由旧版 7518 字符降至 1471 字符，
> 按文件包交付 4 件共 5806 字节，scorecard 100，F1 通过）。
> ② 修复 Topic 级 infra/budget 自暂停无 Unit pause_id 时 `flow.py resume` 报“不在暂停状态”；
> ③ Linux strict bwrap 经 `session.run(extra_read_only=...)` 精确只读挂载任务包目录与
> `BRIEF.md`，避免 worktree 外 TASK.md 在真机沙箱不可读；
> ④ 生成式 holdout 提交前增加独立 `verify_holdout_review` 复核：逐条按任务书重算边界断言，
> 只剔除明确矛盾命令（复核不可用保留原命令不阻断，承诺后仍不可改写）；真实 e2e
> `e2e-review-1228` 成功（review_status=ok，holdout 原 3 条去重后 2 条，干净快照复验 3/3 过，
> scorecard 100，F1 通过）；
> ⑤ 最终本地回归 `315 通过 / 0 失败 / 40 跳过`，lint/docscheck/privacy-scan/arch-map/
> entrypoint/test-architecture 全绿（macOS sandbox-off）；Linux strict 真机完整 e2e 仍待补，
> F1 仍只有 doubao 单家族降级盲审，工作树改动尚未 commit/push。

> **2026-12-27 深度优化批次（本轮）**：① 状态三轴合法性矩阵 `contracts/unit.py::validate_state()`
> + `LEGAL_STATES`（216 组合中 74 合法）+ `audit_unit_states()` 旧记录巡检，全枚举单测
> `tests/unit/test_quad_unit.py::StateMatrixTests`（ADR-0009）；② C1 驳回反馈带 checker `suggestions`、
> `plan_check` 误杀修复（管道退出码归属 / `python -c` 花括号 / unittest `self.assertXxx()`）、
> 单任务并行元数据自洽提示，真机 `e2e-opt-1227` 首轮 C1 accept → `closed/succeeded`（C1/C4/F1 全 accept）；
> ③ 壳 CLI 控制面 JSON 重问 2→3 次（第 3 次最短 JSON-only 纠偏，针对 thinking CLI 散文非 JSON）；
> ④ macOS 测试卫生（`write_fake_cli` / `isolated_agents_config` / `shlex.quote` / 租约目录隔离 /
> `runtime/liveness.pid_alive` 无 `/proc` 回退 `kill(pid,0)`），`run-local` 带本机 `config/agents.json`
> 313 通过 / 0 失败 / 40 跳过；⑤ tell/room/agents/inbox 去 Hermes 硬依赖（`gateways/message/hermes_compat.py`
> 本地队列回退）、`recover` 外部壳后端不要求 Hermes、`canary` 6/8 通过 + 2 如实跳过、`checkpoint` 目录缺失不炸；
> ⑥ ADR-0010 冻结区分层方案（Proposed，待拍板，未改 `config/frozen.json`）；
> ⑦ 多路并发稳定供应池/事件级判活/节奏先验落库（`8c75ed2`）；`RESULT.md` 终态空 `closed_reason`
> 不再误写“尚未结束”、doctor `unit.*` 动态预算不再误红（`8551c95`）；控制台诊断结论/未知值修正
> 与设计预览收尾（`c386a8c` / `304f6c3`）。
> 本轮验证边界、未做项与待确认项见当轮交付记录（内部工作记录，不随发布树分发）。
> **2026-12-27 第二轮（深度合并 + 收尾 + 发布）**：① 并行会话提交已并入，并以 `70b9280` 为基线做整树体检 +
> 集成一致性只读审查（内部审查记录：无高严重度，中 2 / 低 6 全部修复）；
> ② **F4** 失败→动作与等待时长收敛到 `resilience.decide` 单一策略（`session._rate_retry`、`api_agent`、
> `policy._fast_429` 三处对齐，冻结 `895f58b` + 测试/文档 `f762cab`）；③ **B7** legacy/swarm 物理隔离：
> `apps/swarm/{views,doctor}.py` + 旧路径别名薄壳，`scripts/arch-map.py` 新增隔离面判据（A16b 正负向负向证明，
> `22a9c56`/`2e36437`）；④ **B8** 外部网关每个 JSON 响应统一带 `schema_version=1`
> （`gateways/external/api.py::SCHEMA_VERSION` 单一事实源，`_send` 统一盖章）+ 10 路由字段快照
> `tests/fixtures/external_api_schema.json`（字段/版本漂移即红，`de21732`/`85ed0e0`）；
> ⑤ **F3** 统一事件信封低风险版：`store/event_envelope.py`（topic/unit `append_event` 双写 sidecar
> `events.envelope.jsonl`、只读投影 `read_events`/`diagnose`，legacy 原样不改、sidecar 失败不连累，
> `04070f4`/`648509a`）；⑥ **F1** `quad_runner` 小步拆分两刀（`quad_verify_view.py`、`quad_human_text.py`，
> 逐字搬出 + 头部 re-export，5747→5537 行，`9f5d7d7`/`6dc59d1`）；⑦ 小项：`agent-bridge.py`/`daily_review.py`
> 去 Hermes 硬依赖、壳 CLI 散文非 JSON 最后兜底（走网关裁判不假绿）、`scripts/dashboard-serve.sh` 看板后台
> 常驻启停（macOS 无 systemd）、控制台 hero 未知态不显绿；⑧ `run-local` **314 通过 / 0 失败 / 40 跳过**
> （带/不带本机 `config/agents.json` 一致）、静态闸门全绿、`privacy-scan` 0 命中；本地 `main` 以
> fast-forward 推送 origin。当轮内部收尾报告不随发布树分发，摘要已并入本文件与 `CHANGELOG.md`。
> 分支状态（2026-12-27 更新）：本地 `main` 已改写 7712854 之后的提交，从全部历史抹除 agent 工作笔记 `.workbuddy`（原历史保留在本地分支 `backup/pre-workbuddy-scrub`）；与 origin/main 已分叉，待 `git push --force-with-lease origin main`。
> 2026-12-26 修复批次：`scripts/hygiene.py` 除零崩溃、`ports/state.py` 临时文件泄漏与路径越界、
> `contracts/unit_spec.py` 重复键、`store/quad.py::_cas_many` 批量提交回滚、`ports/filelock.py` Windows 死循环、
> `security-audit.py` 扫描器缺失降级、CI 补 hygiene/entrypoint/可执行位闸门与 Python 3.10–3.12 矩阵、
> `bin/agent-stack` 与 `install.sh` 补可执行位、`session_history.py`/`trigger_pump.py` 收编到
> `runtime.paths` 以认 `AGENT_STACK_HOME`；20 个 `scripts/*.py` 补齐 `src` 引导
> 并在 `entrypoint-check.py` 固化防回归闸。
> 2026-12-26 产品化升级：`bin/agent-stack` 接通 `setup` / `setup --init` 与
> `doctor --quick` 首启路径；`config_cli` 新增只读 `explain`（旋钮生效域解释）、
> `profile`（starter/balanced/research 场景预设对照）与 `validate --strict`；
> 两份 README 把 setup 提到 Quick start 第一步；新增 `test_config_cli_upgrade.py` 固化契约；
> `bin/agent-stack bench` 接入 `scripts/quad-bench.py`（默认 fake 只验 harness 形状）；
> `hygiene.css_overlap` 收紧为「同名同值」才算重合（3 对误报归零，各页主题差异不再算抄袭）。
> 2026-12-26 体验/可视化升级：`/cockpit` 接入控制台导航与总览待办卡（不再隐形）；
> `obs` 空态旧引擎术语中性化并指路控制台项目页；`cockpit` 补 aria-live/role=status/
> focus-visible/隐藏页停轮询；`flow` 演示降级加显眼横幅、隐藏页停轮询、与 `obs` 声明
> `color-scheme: dark`、`obs` 错误行 `role=alert`；控制台生命带 `s-band` 增加每桶
> tokens（只累加已知 usage，未知行标 partial 下界）；新增 `test_console_series_tokens.py`。
> 2026-12-26 第八轮（回归自审 + 路径收敛）：`config validate --strict` 不再重复打印
> 同一条 warning；`agent-stack doctor --quick --json` 透传后续参数；`onboarding.init_minimal`
> 缺省 config_dir 改走 `runtime.paths.config_dir()`（`setup --init` 不再把配置写回源码树）；
> `swarm_doctor`（3 处）、`agents/manifests`、`agents/tool_approval`、`gateways/mcp`
> 的源码树硬编码路径收敛到 `runtime.paths`（认 `AGENT_STACK_ROOT`）。
> 2026-12-26 第九轮（清存量 + 完整复验）：删除 5 个确认零引用的死代码函数
> （`plan_check._norm_role` / `quad_runner._self_commit_violation` / `workspace._repo_valid` /
> `ast_executor.get_iterable` / `capacity._best_waiter`），3 个兼容别名登记进
> `ops/hygiene.DEAD_EXEMPT_NAMES`（卫生报告死代码 8→0）；`onboarding.quick_check`
> 兜底改走 `runtime.paths.topics_dir()`；`scripts/README.md` §4.2 登记 6 个按需手动工具；
> `PR2_SUMMARY_ZH.md` 标明 103 为历史时点数字；§4.3/§8.4/§9 缺口同步。全量复验：静态
> 闸门全过，293 个可运行测试 292 通过 / 1 失败（`test_execution_adapter` 因 macOS 沙箱禁 `ps`）/ 44 跳过。
> 以下历史分支记录保留供追溯：原分支 `integrate/swarm-full` = v6.85.0，
> 在七线整合 v6.84.0（`2035948`，已合入 main）之上按
> **能力上限最高**原则全量纳入 Swarm 批次 13–70
> （merge `3f576f2`，152 文件 +51159/−365）与可靠性
> attempt 账本缓存修复（`b5c7ed2`，原 fec1285 的
> O(n²) 重读修复，Windows CI 超时根因）；冲突一律取
> 更先进实现机制合并，不整文件覆盖。Swarm 线此前
> 「收官排除」的裁决已被用户 2026-12-25 最高上限合并
> 原则取代。排除项与证据见 §6.1，能力提升逐项见
> §4.7，未证明项见 §8。整合裁决见 CHANGELOG [6.85.0]。
> 该分支已合入 main；CI 配置与本地证据见 §7。
