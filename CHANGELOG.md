# Changelog

版本口径：**一个系统一个版本**——这里与 git tag（`v2-final`…`v6.1`）和
`pyproject.toml` 的 version 同步；历史版本的代码只活在 git 里
（`git show v3-final:...`），活代码不挂旧名头。

格式参考 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)。

## [Unreleased] — 2026-12-31（终审材料保真：质量合同不省略 + 主交付物正文直读）

### Fixed
- **任务书提示词节不再整节省略**（`contracts/brief.py::_fit_prompt_sections`）：旧固定比例预算把真实 F1 材料里的「质量评分标准 / 完成定义 DoD / 约束 / 待澄清」挤进省略清单，终审看不到质量 rubric；改为每节保底可见 + 短节结余按权重迭代补给长节（只在本节内截断），质量评分标准权重 12→20。C1/C4/E1/F1 的 brief 块同样受益。

### Added
- **F1 主交付物正文摘录**（`flow/deliverable_samples.py` + `quad_runner_final._final_material`）：从项目工作区按浅层/文档优先选最多 4 个文本产物摘录前部（路径限制在工作区内、拒绝符号链接/越界、文本 2MB 上限、跳过 vendor/缓存/内部报告/证据 JSON），非文本产物列路径+大小；注入 F1 材料独立章节，让终审直接核对真实产物是否偏题/空泛/与合同矛盾，而非只信报告转述。

### Tests
- `tests/unit/test_task_brief_delivery.py`：新增预算内保留质量 rubric/DoD/约束/交付物且无省略章节断言（limit 1400/2400）。
- `tests/unit/test_delivery_completeness.py`：新增主交付物采样（正文摘录/二进制元数据/排除内部报告、vendor、越界路径）与 F1 材料注入断言。

## [Unreleased] — 2026-12-31（Topic Field Guide：探索产出确定性交接下游）

### Added
- **Topic Field Guide**（`flow/field_guide.py` + `_context_text` / `_checker_contract_text` / `_run_session` / F1 材料注入）：确定性扫描所有已完成的 explorer 任务交付（`task_runs` 失败/未验不入、路径限制在工作区内、惰性文本类型与大小上限），按通用章节信号抽取有界摘要并写 `<topic>/FIELD_GUIDE.md`；下游 C1/C4 规划、C1/C2/E1/C3 检查、executor/explorer/assembler 会话与 F1 终审自动获得系统自己探索出的事实/约束/推荐路径（如 verify 可见工具路径、许可限制、对标基准）。内容完全来自运行期探索，不是预置项目事实；无探索产出时为空对既有流程零影响。

### Tests
- `tests/unit/test_quad_artifacts.py::FieldGuideTests`：有界摘要来自已完成 explorer、失败/未验/越界路径排除、`FIELD_GUIDE.md` 落盘稳定、`_context_text` 注入且保留继承契约。

## [Unreleased] — 2026-12-31（项目文件夹 Unit 视图 + 持续改进/自主 RSI 循环）

### Added
- **项目文件夹布局（并行 Unit 文件夹）**（`flow/project_layout.py`、`deliverables.collect` 收口钩子）：每个项目仍是 `<topics>/<project>/` 一个文件夹；每次交付收口同步可读视图 `units/<unit_id>/{README.md,manifest.json,files/}`（硬链接优先、跨设备复制）、`units/tree.json`、`PROJECT.md`（目标/标签/版本表/缩进 Unit 树）、`versions/vN/`（README/RESULT/report/scorecard/BRIEF 摘要）。**布局决策：Unit 文件夹并行同级放在 `units/`，不嵌套在父 Unit 下**（稳定 id、重挂/替换不搬家、Windows 路径深度固定、控制面/交付包本就按 unit_id 平铺；父子关系由 `parent_id/children` 与 `PROJECT.md`/`tree.json` 表达）。`nodes/<unit_id>/` 内部状态与 `workspace/` 不变；`~/deliverables/<topic>/` 为外部镜像。
- **持续改进 / 自主 RSI 循环**（`flow/improvement.py`、`scripts/flow.py` 注册的 topic 关闭 hook、`autonomy.tick` 兜底、CLI `flow improve` / `flow submit --tag/--target/--max-iterations`）：给项目设置启用标签（`rsi`/`improve`/`continuous`/`持续优化`/`持续提升`）与提升目标/`max_iterations` 后，一版成功 `closed` 并完成交付收口会自动创建下一版 Topic `<project>-vN`（幂等键 `rsi:<project>:vN`）；新版把上一版 workspace 复制为基线并提交 baseline commit、把上一版交付包摘要放到 `previous_delivery/`，目标写明上一版交付包/report 路径与提升目标；每版保留独立 Topic/交付包、项目 `PROJECT.md` 记录全部版本；同项目单在飞版本；FAILED 不自动续版；达到上限或关闭标签/`--off` 停止（可调高上限继续）；`flow improve <topic> --status/--advance/--off` 可查看/手动补派/停止。停机上界由用户标签/目标/上限控制，程序不伪判「是否达到 AAA」。

### Tests
- `tests/unit/test_delivery_completeness.py`：新增项目文件夹布局测试（`units/<uid>` 并行兄弟、`files/` 产物、`PROJECT.md`/`tree.json`、子 Unit 文件夹不在父目录内）与持续改进测试（设 `rsi` 标签后成功收口自动派 `<project>-v2`、基线工作区复制与 `previous_delivery/`、幂等/上限/调高上限继续/关闭标签停止）。

### Verification
- 本机 macOS、Python 3.14.10：`tests/unit/test_delivery_completeness.py` **21 通过 / 0 失败**；`lint`（527 文件）、`arch-map --check`（0）、`docscheck`（计数同步 527/1159）、`tests/test-architecture.py` 64/0、`tests/test-layering.py` 15/0、`entrypoint-check` 通过（完整全量回归见提交前复跑；与并发未提交工作批次分开提交）。

## [Unreleased] — 2026-12-31（结构性递归与本地调研：领域分支强制本地调研子 Unit + 能力可见；撤回提示词注入方向）

背景：交付反馈指出上一批把「项目事实/过程质量要求」抽进提示词、用提示词提醒反思是错误方向；要求抽象泛用的核心机制：大任务应自动形成多层 Unit（领域分支→调研/设计→制作），且 Unit 外部搜索能力要可见。记录见 `REAL_RUN_INTRO_VIDEO_2026-12-31.md §7`。

### Changed
- **撤回提示词注入**：`contracts/brief.py` 移除上一批新增的 `facts`/`user_expectations` 抽取/注入、关键词 `experience` rubric 及对应提示词权重逻辑；只保留「用户显式写【交付物】分区 → 覆盖类型模板交付物」与既有通用合同（objective/约束/通用 rubric）；`ops/checker_gate_prompts.py` 恢复原版；`quad_runner_micro.py`/`quad_runner_macro.py`/`quad_runner_final.py`/`quad_runner_planning.py` 删除上一批追加的事实/期望/质量 rubric 对齐话术与流程提示句。事实与质量基准改由分支 Unit 调研产出。
- **领域分支本地调研依据**（`flow/quad_decomposition.py`、`flow/quad_runner_macro.py`、`flow/quad_runner_micro.py`）：新增 `INQUIRY_CHILD_KINDS`/`PRODUCTION_CHILD_KINDS`/`scope_surface`/`is_domain_branch`（根直接子、build/integrate、写集/交付物≥2 或预估 tokens≥20 万/calls≥20）与 `grounding_split_problem`；领域分支 C1 `direct` 被强制改 `standard` 并记 `unit.mode.grounded_required`；C4 进入制作前必须有本地 explorer 调研证据或拆出至少一个 discover/reference/design 调研设计子 Unit + 一个 build/integrate 交付子 Unit，且每个交付子 Unit 沿 `depends_on` 传递依赖调研子 Unit；不满足时 `_grounding_reject` 写反馈退回重规划（不烧产品失败轮，最多 3 次后转常规 C4 拒绝），不先付 C4 模型费。
- **调研/设计叶子快车道**：`_inquiry_leaf_ready` 让只有 explorer 任务且已完成的 discover/reference/design 子 Unit 跳过 Macro-Planner/C4 模型直接完成；`_commit_staged_if_pending` 对仅探索任务计划跳过 assembler/C3 叙述复审（确定性事实报告进入宏观规划）。
- **拆分接管父级预排 executor**（`flow/quad_runner_planning._supersede_pending_executors`，`_macro_spawn_children` 调用）：C4 拆分时，父级 executor 写集与 children 写集重叠的（或领域分支被调研+交付子 Unit 替代时的父 executor）从 plan/task_runs 移除，父级只保留独有整合任务或由 `_ensure_reverse_plan` 生成反向整合——修掉根 t2–t6 与子 Unit 重复劳动的根因，同时保留父级基于子交付做系统集成的合法 executor（原有四层协作测试回归通过）。
- **外部搜索能力可见可审计**（`core/capabilities.session_capabilities`、`flow/quad_runner_session._record_session_capabilities`）：每 Unit 每角色首跑写 `unit.session.capabilities` 事件（toolsets/web_search/terminal/external_driver/agent）；调研/交付角色默认工具集含 `web,search`，调研子 Unit 的探索能力在审计中明确可见。

### Tests
- `tests/unit/test_quad_unit.py`：新增 `test_domain_branch_grounds_locally_with_research_child_units`（mock 全链路：领域拆分→direct 阻断→调研闸门退回→discover+build 子 Unit→调研叶子收口→父级反向整合→根完成；断言树深≥2、调研子 Unit 存在、父 executor 被接管、`unit.session.capabilities` 中 explorer `web_search=true`）；原有 107 项四层/父子协作/拒绝有界测试全部保持通过。
- `tests/unit/test_task_brief_delivery.py`：改为验证只抽显式交付物、不再产生 `facts`/`user_expectations`/`experience` 提示词注入；复用既有测试文件，不新增/删除跟踪文件。

### Verification
- 本机 macOS、Python 3.14.10：`tests/unit/test_quad_unit.py` **108 通过 / 0 失败**（含新增领域分支本地调研全链路用例与四层/父子协作/拒绝有界回归）；`tests/unit/test_task_brief_delivery.py` **14 通过**；`tests/unit/test_prompt_pack.py` 通过；`tests/run-local.py` 382 通过 / 4 跳过，唯一瞬态失败为 `test-architecture.py` 的 arch-map「未用 import」检查（随后代码稳定后复跑：`arch-map --check`、`test-architecture.py` 64/0、`lint`、`docscheck`、`entrypoint-check`、`test-layering` 15/0、`privacy-scan`、`hygiene --summary` 复杂度热点 0 全部通过）。

## [Unreleased] — 2026-12-31（真实任务反馈驱动的通用优化：brief 对齐/质量 rubric、checker 材料保真、交付去噪、收尾去重）

背景：对真实 Topic `mte-intro-video` 的交付反馈（报告乱且不完整/文件多、prompt 过长读不全、成片与音质一般、Unit 树仅 1 层、闸门重复烧 token、内容偏题且 AI 味/防御性重）做根因剖析与泛化修复；完整证据与逐条分析见 `REAL_RUN_INTRO_VIDEO_2026-12-31.md §6`。全部机制通用，不对视频/单任务特判。

### Changed
- **任务书对齐与质量 rubric**（`contracts/brief.py`）：确定性抽取目标里的 `【…】` 分区——交付物分区生成显式 `deliverables`（取代无 `build_tool` 模板「可运行产物/使用说明」）、事实分区入 `facts`、过程/质量/受众/风格要求入 `user_expectations`；目标含受众/质量/观感/风格信号时追加 `experience` rubric（要求受众/核心信息/对标标准 + 按产物类型的可复核质量自检，不能只靠格式存在证明效果好）；`honesty`/d4/DoD 明确「限制与风险写在交付报告/说明，不塞进面向受众的主交付物正文」；`brief_prompt_text` 高权重保事实/期望/交付物，长 objective 截断不再丢关键约束。
- **Checker/planner 材料保真、不再腰斩**（`flow/prompt_pack.py`、`flow/quad_checker_material.py`、`flow/quad_plan_views.py`、`flow/quad_runner_micro.py`、`flow/quad_runner_final.py`、`flow/quad_aggregation_flow.py`、`ops/checker.py`）：新增 `compact_json`（结构化优先收缩、永不输出非法 JSON）、`compact_plan_json`（按档位收缩但保留全部 task 的 id/goal/deliverable/verify_commands/rubric，次要字段省略列名）、`compact_document`（标题索引 + 优先章节公平预算，保住「限制/风险」）、`compact_manifest_summary`（浅层交付物优先 + total/omitted）、`_compact_child_deliverables` 摘要化；`_compact_shrink` 改为 manifest→phase2→task_runs.output→verify 顺序且最终仍合法 JSON；C1 材料去掉 Contract/Plan 重复 tasks 并用 `compact_plan_json(9800)`；C4 决策 `_compact_macro_decision` 逐级短摘要保留 children name/契约/aspects，报告走 `compact_document`；Task Specs 改 `compact_json(5200)`；evidence manifest 按路径深度排序（顶层成片先于深目录内部文件）；`recalled_markdown` 原始 JSON 超 1400 字紧凑收缩；`MATERIAL_BUDGET` 12K→14K（去重后真实 C1 材料 12.7K 含全部 6 个 task 无章节截断，旧版 7K 硬切丢 t4–t6）。
- **收尾不再重复调宏观模型**（`flow/quad_runner_macro.py`）：`_post_execution_finish` 在执行/反向阶段且子节点全终态时把「收尾」当确定性决定，跳过 Macro-Planner 与 C4 checker 并记 `unit.check.skipped`；安全边界保留——上轮 C4 为 reject/revise 或已计失败轮次仍走原复审路径，根最终仍只由 F1 独立终审；direct 快车道不再白付 Macro+C4 两次调用。
- **递归引导与闸门分工口径**（`flow/quad_runner_micro.py`、`ops/checker_gate_prompts.py`、`flow/quad_runner_macro.py`）：C1 prompt 明确「多独立交付面应给多 task 并选 standard/full；单 task 不是优点」，C1 checker 反向检查「是否把大目标糊成单 task」；C1/E1/F1 增加「逐条对齐用户目标/事实/期望/质量 rubric；偏题或只有格式存在按 major 指出」；macro prompt 说明子目标可按需继续细分（不强制增加树深）。C1/C2 保持分离（执行前计划 vs 探索后证据，且生产判断分离，不合并）。
- **交付报告去噪与完整性口径**（`flow/deliverables.py`、`flow/delivery_standard.py`、`flow/quad_aggregation_flow.py`、`flow/quad_runner_planning.py`）：`_skipped` 增加 vendor/node_modules/.venv/.cache/`.tmp*`/`.DS_Store`/`Thumbs.db` 等依赖缓存与临时物；`too_large` 与「聚合已确认无缺件时的历史声明残留」记入 `skipped`（披露但不算 missing，completeness 增 `skipped_count/skipped_examples`）；聚合 `changed_files` 只进 files 快照、不再写进 `declared` 缺件清单；README 改「产物总览（分组）+ 主产物前 40（浅层优先）+ 跳过摘要」；RESULT/主要交付物按路径层级/大小排序；canonical report 清单 40 条 + 汇总，assembler prompt 要求按类别汇总不逐行列文件。

### Tests
- `tests/unit/test_task_brief_delivery.py`：结构化 goal 抽取显式交付物/事实/期望 + experience rubric + 长 objective 截断仍保留事实期望。
- `tests/unit/test_prompt_pack.py`：plan 全 task/verify 保真、文档限制节保真、浅层 manifest/verify 保真、`compact_json` 合法 JSON。
- `tests/unit/test_delivery_completeness.py`：too_large 不计 incomplete、vendor/tmp 不进包、历史声明残留 skipped、changed_files 不进 declared、README 摘要体积；既有 symlink fail-closed 保持。
- `tests/unit/test_quad_unit.py`：direct/常规路径执行后跳过 C4（并断言 direct 不调 Macro-Planner），C4 reject 仍受控失败；复用既有测试文件，未新增/删除跟踪文件，文档计数口径不变。
- `scripts/arch-map.py`：`flow/quad_aggregation_flow.py` 未用 import 清零后从棘轮基线删除该条目。

### Verification
- 本机 macOS、Python 3.14.10：`tests/run-local.py` **383 通过 / 0 失败 / 4 跳过（EXIT=0）**；`scripts/lint.py`（525 文件）、`scripts/docscheck.py`、`scripts/arch-map.py --check`（0 失败）、`scripts/entrypoint-check.py`、`tests/test-architecture.py`（64/0）、`tests/test-layering.py`（15/0）、`scripts/privacy-scan.py`（1157 跟踪文件 0 命中）、`hygiene --summary`（死代码 0 / 上帝模块 0 / 复杂度热点 0）全部通过。
- 运行时验证：用新交付收集逻辑重打包 `mte-intro-video`（备份 `/tmp/mte-intro-video-deliverables-bak`）：`completeness.status=complete`、missing 0、files 617→204、skipped 6（too_large 2 + 历史声明残留 4）、README 137 KB→14.8 KB、manifest 244 KB→86 KB；真实运行产物重算 C1 材料 12,707 字含全部 t1–t6/verify/事实/期望无章节截断，C4 材料 13,261 字含限制节，F1 材料 9,072 字含事实与限制。
- 诚实边界：本轮未重新生成视频/旁白；目标/质量 rubric/闸门对齐均为通用机制，实际观感与听感改善需下一次真实任务验证；树深不强制增加；C1/C2 不合并；既有 Topic 的 `brief.json` 按不可变合同保持不变（新抽取只对新 Topic 生效）；§3 未解项（strict Seatbelt 对第三方 CLI 足迹、超时丢工作树、单家族 checker 降级）仍未解决。

## [Unreleased] — 2026-12-31（真实任务试跑修复批：沙箱/恢复/证据视图/终审快照/交付密钥闸）

背景：下发真实 Topic `mte-intro-video` 让系统用真实 doubao CLI 跑完整交付（过程、分解评价与 16 类问题记录见 `docs/REAL_RUN_INTRO_VIDEO_2026-12-31.md`）。过程中暴露的通用缺陷在本批修复（确定性、不调模型）：

### Fixed
- **严格沙箱预检与 profile 引导**：`runtime/sandbox_toolchain.probe_quad_profile` 只读预检（原生后端 + execution profile `state.db` 存在且非链接）；`apps/onboarding.quick_check` 在主后端可用时增加"严格沙箱"warn 项（不阻塞 ready、`render` 支持 warn 并显示修法），`init_minimal` 补建最小 execution profile `state.db`（0600 sqlite）。此前 setup 报"可以开始了"后首个真实会话立即 `SandboxUnavailable` 三连暂停。
- **严格沙箱工具链闭包**：`sandbox_toolchain._closure_dirs` 递归解析 `#!/usr/bin/env node` 的 PATH 解释器；Node lib 探测支持 Homebrew `<prefix>/lib/libnode*.dylib/.so`（真实 doubao CLI 在 macOS Seatbelt 下曾因 `libnode.147.dylib` 被拦 dyld 崩溃）。
- **人工 resume 清熔断计数**：`cockpit.resume_task` 自暂停分支与 `quad_intervention._build_resume_affected`（Unit 暂停分支）都清零 `infra_streak`/`last_infra_at`/`rounds.step_error`——修好环境后的第一次普通失败不再立刻再次暂停。
- **Evidence 紧凑视图**：`flow/prompt_pack._compact_shrink` 先压 manifest（去 sha→`{path,bytes}`、记 `manifest_total`、必要时 6 条 + `manifest_omitted`），避免几十个产物（音频/帧/依赖目录）的 manifest 吃满预算把 `task_runs` 的 verify 输出整段截掉——曾致 C4 checker 误判"没有控制面 verify 输出"触发 10 分钟级返工。
- **F1 干净快照复验**：`flow/final_verify` 快照复制保留 symlink（`symlinks=True`），新增 `_overlay_tree` 在 worktree 快照上原位替换已存在文件/symlink；修掉系统字体 `EPERM` 与 `FileExistsError` 导致的 `工作区叠加失败：Error` → 误判"工作区不存在"env_failure 三连暂停。实测 `_make_snapshot` 返回 `degraded=False`。
- **交付密钥闸去误报**：`ports/obslog.py` 新增 `secret_material_hit(text)`（只认凭据形状：跳过家目录 PII 模式；裸 Bearer/Basic 要求 token 特征；KV 形态要求非代码值/强键名），`flow/deliverables._secret_refused` 改用它。真实任务中正常调研文档/渲染脚本/vendor PIL 共 80 个文件曾被 `redact(text)!=text` 误拒进不了交付包；重打包后 `secret_refused` 80→0。安全语义未放宽：显式 symlink/越界声明仍 fail-closed（新增 `test_declared_dir_symlink_remains_fail_closed`）。
- **Prompt 防错**：holdout 生成提示单条命令 ≤1800 字符（超 2000 会整批降级）；macro 拆分提示 `children[].constraints` 必须是 JSON 对象（否则确定性 reject 多耗一轮）。

### Tests
- `test_sandbox_claim.py`：env-shebang 解释器 + `libnode*.dylib` 闭包用例；`test_cockpit.py`：沙箱预检 warn / `init_minimal` 补 profile 用例；`test_cockpit.py` + `test_quad_intervention.py`：人工 resume 计数清零断言；`test_prompt_pack.py`：大 manifest 不遮 `task_runs` verify；`test_delivery_completeness.py`：快照不 deref symlink、overlay 替换已存在 symlink、声明目录 symlink 仍 fail-closed；`test_trust_boundary.py`：交付密钥闸误报正反回归（敏感形状运行时拼接避免发布卫生扫描命中）。复用既有测试文件，不新增文件，测试/lint 计数口径不变。

### Verification
- 本机 macOS、Python 3.14.10：`tests/run-local.py` **383 通过 / 0 失败 / 4 跳过（EXIT=0）**；`scripts/lint.py`（525 文件）、`scripts/docscheck.py`、`scripts/arch-map.py --check`、`scripts/entrypoint-check.py`、`tests/test-architecture.py`（64/0）、`tests/test-layering.py`（15/0）、`scripts/privacy-scan.py`、`hygiene` 全部通过。
- 真实任务：Topic `mte-intro-video` `closed/succeeded`，scorecard **100**，F1 干净快照复验 **14/14** verify 通过；交付包 617 文件（`secret_refused=0`，仅 `too_large=2` 与 `missing=6` 详见运行记录）；真实 doubao CLI 49 次调用 / 416,000 tokens（估算）/ 活跃 140.4 分钟。

## [Unreleased] — 2026-12-31（CI 三平台矩阵修复：Linux 3.10/3.11 HTTPS 替身 + Windows 7 测试）

### Fixed
- **Ubuntu 3.10/3.11 `test_outbound_webhook.py` 失败 1**（`tests/unit/test_outbound_webhook.py`）：根因不是 IP 钉扎的 `_create_connection` 缝缺失（3.10/3.11 均有该缝，HTTP 钉扎用例全过），而是测试里的 `_FakeContext` 缺少 `verify_mode` / `check_hostname`，3.10/3.11 的 `HTTPSConnection.__init__` 无条件读取这两个属性直接抛 `AttributeError`；3.12 初始化路径不同故仅在旧版复现。补上默认安全上下文同值属性；测试 HTTP 服务器新增 `_QuietHTTPServer.handle_error` 仅吞掉对端超时断开产生的 `BrokenPipeError/ConnectionResetError/ConnectionAbortedError` 噪声（其它处理器异常仍打印），不改任何 TLS/SSRF/钉扎/重定向断言。
- **Windows `test_coverage_gate.py` coveragerc 断言**（`tests/unit/test_coverage_gate.py`）：实现统一写 POSIX 风格绝对路径（`.as_posix()`，coverage 在 Windows 也认），测试却用 Windows 反斜杠 `str(work)` 做子串断言。改为解析 `source`/`data_file` 实际值与 `resolve()` 后绝对路径精确比较（强度更高）；缺 coverage 时的 rc=2 是预期缺包路径，不变。
- **Windows 3.12 liveness「ended → 立即清理残余进程组」偶发超过 5s 预算**（`runtime/liveness.py`、`ports/process.py`）：控制台子进程在 `CREATE_NEW_PROCESS_GROUP` 下收不到 CTRL_C、无可收 WM_CLOSE 的窗口，温和 `taskkill /T` 基本不杀进程；两段式先温和等待再强杀在高负载 Windows CI 上仍会偶发越界。ended/orphaned 清理改为直接一次 `ports.process.terminate(force=True, timeout=3.0)`（`taskkill /T /F`）收整棵树，GUI 温和关闭仍保留在 `terminate(force=False)` 供其他调用方使用；跨平台回归 `test_windows_console_close_does_not_block_force_escalation` 钉住单次强制、有界超时与耗时上界。
- **Windows `test_trust_boundary.py` FAIL 2**（`tests/unit/test_trust_boundary.py`）：真正失败的是 `Path`/`SystemRoot` 两条精确大小写断言——Windows 上 `os.environ` 会把键规范成大写，`"Path" in runner` / `"SystemRoot" in runner` 必红；改为按大小写不敏感键查找并断言对应值与宿主环境一致，保留值级强度。
- **Windows `test-rateplan.py` 并发偶发 `queue.Empty` / 观测缺失**（`ports/state.py`、`gateways/model/rateplan.py`、`tests/test-rateplan.py`）：根因是 `JsonState._resolve` 对同一个 root 连续两次 `resolve()`，Windows 上 root 尚不存在时解析为 8.3 短名/原样路径、而并发 mkdir 落在两次 resolve() 之间后 `root.resolve()` 变为长名/规范路径，`is_relative_to` 误判合法 `calls.jsonl` 越界，导致 gate/record/release 在并发下随机失败丢观测。root 不存在时改做词法越界检查（磁盘上尚无符号链接可逃逸），root 存在时仍走完整 resolve 防符号链接逃逸；同时把瞬态 OSError 重试退避扩到 0.05/0.1/0.2/0.4/0.8/1.5s（≤3.05s，真限速 violations 仍不重试），并让并发测试在放行数不匹配/等待超时时把 reject 原因与 LAST_ERRORS 直接记失败，不再以 `Empty` 吞栈。
- **Windows `test_stack_cli_parity.py` agents 网关探测输出抖动**（`tests/unit/test_stack_cli_parity.py`）：本机关闭端口对不同进程偶发连接超时 vs 立即 `WinError 10061` 拒绝连接，导致 bash/Python 两入口 stdout 的“未响应”括号错误串漂移；只归一化该行末尾网络异常括号，网关清单/URL/密钥状态及其它所有输出仍逐行比较。
- **`run-local.py` 失败详情保留 `✗` 后的缩进诊断行**（`tests/run-local.py`）：此前只保留 `输入:/输出:` 两类探针详情，test-liveness 的 `dt/rc/out` 等缩进原因在 CI 日志中丢失；现保留 `✗` 后紧随的两行缩进详情（不改失败判定）。
- **Windows CLI parity ModuleNotFoundError**（`bin/agent-stack`）：MSYS/Git Bash 对 `PYTHONPATH` 转换不稳定，原仅 heredoc 路径显式插入 `src`；给 `-m` 入口同样注入 `AGENT_STACK_PYSRC` 后 `runpy.run_module(..., alter_sys=True)`，不依赖跨壳环境变量。
- **Windows `test_stack_cli_parity.py` HOME 归一化**（`tests/unit/test_stack_cli_parity.py`）：JSON 输出把反斜杠编码为 `\\`，原归一化只替换原始路径/`resolve()`，漏掉隔离 HOME 前缀；补齐 POSIX 与 JSON 转义形式，除 HOME 前缀外输出比较强度不变。
- **Windows `test_session_live.py` fake codebuddy 无法执行**（`tests/unit/test_session_live.py`）：无扩展名 `#!/usr/bin/env python3` 脚本在 Windows 原生进程不按 shebang 执行；Windows 分支改写 `.py` 并经 `sys.executable` + 显式 `argv_template` 启动，POSIX 仍用可执行 shebang 脚本，`--settings` 注入/hooks/会话账本断言不变。
- **Windows `test_v676_portable.py` 路径混杂斜杠**（`agents/registry.py::augmented_which`）：字符串替换 `~` 后拼出 `C:\...\tmp/.local/bin/...`；改用 `Path` 拼接归一化平台分隔符。

### Tests
- 全部复用既有测试文件，未新增/删除跟踪文件，文档计数口径不变（`tests/unit` 308 / lint 525 / Git 跟踪 1156）。

### Verification
- 本机 macOS、conda 环境 `make-things-easy` Python 3.12.16：`tests/run-local.py` **383 通过 / 0 失败 / 4 跳过（EXIT=0）**；`scripts/lint.py`（525 文件）、`scripts/docscheck.py`、`scripts/arch-map.py --check`（0 失败）、`scripts/entrypoint-check.py`、`tests/test-architecture.py`（64/0）、`tests/test-layering.py`（15/0）、`scripts/privacy-scan.py`（1156 跟踪文件 0 命中）、`scripts/hygiene.py --summary`（复杂度热点 0 / 上帝模块 0）通过。
- 云主机 Ubuntu 用系统 Python 3.10.12 / 3.11.13 对基线 `f289554` 与补丁后复跑 `test_outbound_webhook.py`：修复前同报 `verify_mode` AttributeError、修复后 rc=0 且无 BrokenPipe；CI 3.10.22/3.11.18 的 `http.client` 相关实现已核对一致。
- 诚实边界：Windows 侧修复经代码路径与模拟（PATH 大小写、Path 归一化、Windows 分支单测）验证，真实 Windows 行为仍以推送后的 GitHub Actions Windows 3.12 矩阵复跑为准；本次未改动 `config/frozen.json`、未装依赖、未移动 `v6.87.0` tag。

## [Unreleased] — 2026-12-31（Quad 验收强度透出 + Python 3.13+ Windows 路径归一化修复）

### Changed
- **验收强度在 Quad（唯一现役引擎）链路恢复端到端透出**（`flow/unit_acceptance.py`、`flow/quad_checker_material.py`、`flow/quad_runner_micro.py`、`flow/deliverables.py`、`flow/delivery_standard.py`，纯确定性、不调模型）：legacy 引擎删除后，`acceptance_strength` 只在已退役 workstream 行上被消费，Quad 主题的检查者材料、C1 事件、交付 manifest/README、F1 评分卡都不再披露 `test -f` 类存在性弱验收（`tests/unit/test_acceptance_strength.py` 文档声明的 `[B]` 也从未有实现/执行）。
  - 新增 `plan_acceptance` / `node_plan_acceptance` / `task_acceptance_strength`：explorer 不参与分级；executor 跨 task 汇总（任一 task 无判据 → `none`，强弱混杂 → `mixed`，全同档 → 该档）；弱项逐 task 列出。
  - `_checker_contract_text` 对弱验收 task 追加 `### ⚠ 验收强度（控制面确定性分级）` 块（存在性/混合/无命令；只披露不硬拒，由检查者按合同裁定）；C1 通过后弱验收落 `unit.acceptance.strength` 事件（强验收不发，事件只挑信号）。
  - Quad 交付 `manifest.verify.acceptance` / `quad_units[].acceptance` 写入各 Unit 计划强度，README `⚠ 验收强度（弱）` 行与控制台 weak_acceptance 在 Quad 交付恢复可见；评分卡 `verification` 行 detail 与 F1 评分卡文本披露 `验收强度弱（...交终审裁定）`，硬拒语义不变（status 仍 ready）。

### Fixed
- **Python 3.13+ 下 Windows 沙箱路径归一化不再因 POSIX 宿主 HOME 崩溃**（`runtime/sandbox_windows.py::normalize_windows_path`）：Python 3.13 起 `ntpath.isabs` 对单反斜杠 root-relative 路径（`\Users\x`，也包含 POSIX 路径 `/Users/x` 替换分隔符后的结果）返回 False，使 `validate_named_path` 把宿主 `HOME` 当相对路径并抛 `相对路径缺少 wd`，macOS + Python 3.13/3.14 上 `build_spec` 8 个用例报错。恢复 3.10–3.12 与 Windows root-relative 语义：单反斜杠开头不要求 `wd`；真正相对路径仍必须给 `wd`。

### Tests
- `tests/unit/test_acceptance_strength.py` 扩到 21 检查：新增 `[B]` plan 汇总与检查者材料弱验收块（existence/mixed/none 有块、behavioral 无块、explorer 忽略）、`[C]` Quad manifest/README/quad_units 强度、`[D]` C1 事件（弱发强不发）；`tests/unit/test_task_brief_delivery.py` 增弱/强验收评分卡披露与不硬拒断言；`tests/unit/test_sandbox_windows.py` 增 root-relative/POSIX HOME 回归（30 tests）。
- 全部复用既有测试文件，不新增/删除文件，测试与 lint 计数口径不变（unit 308 / lint 525）。

### Verification
- 本机 macOS、Python 3.14.10：`tests/run-local.py` **383 通过 / 0 失败 / 4 跳过（EXIT=0）**（本轮修复前同环境为 382 通过 / 1 失败 / 4 跳过，失败即 `test_sandbox_windows.py`）；`scripts/demo.py` 5 步 / scorecard 100 / 0 API key / 0 网络。
- 静态闸：`scripts/lint.py`（525 文件）、`scripts/docscheck.py`、`scripts/arch-map.py --check`（0 失败）、`scripts/entrypoint-check.py`、`tests/test-architecture.py`（64/0）、`tests/test-layering.py`（15/0）、`scripts/privacy-scan.py`（1156 跟踪文件 0 命中）、`scripts/hygiene.py --summary`（死代码 0 / 复杂度热点 0 / 上帝模块 0）、`scripts/model-provenance.py --check`、`python3 -m agent_stack.apps.config_cli validate` 均通过。
- 诚实边界：弱验收披露只把「文件在 ≠ 能用」交给检查者/终审，不改变确定性硬拒语义（rubric-only 仍合法、不因弱验收单独拒收）；修复只覆盖 Python 3.13+ 的 `ntpath.isabs` 语义回归，Windows AppContainer 真机负向仍由 Windows CI 覆盖。

## [Unreleased] — 2026-12-30（出站 webhook 连接层 IP 钉扎：关闭 DNS rebinding TOCTOU）

### Changed
- **出站 webhook SSRF 从「解析时刻校验」升级为「连接层 IP 钉扎」**（`gateways/external/outbound_webhook.py`，纯 stdlib）：每个端点整轮投递在发送前只做一次 DNS 解析（字面 IP 不解析），对全部结果地址沿用既有 SSRF 分类（回环/私网/链路本地/组播/保留/未指定，`allow_loopback`/`allowed_hosts`/`allowed_cidrs` 例外）；随后经自定义 `http.client` 连接（`_PinnedHTTPConnection`/`_PinnedHTTPSConnection` + 对应 handler）直连本次校验过的具体 IP，底层不再按 hostname 二次解析，多地址按解析顺序尝试、传输层失败可在已校验地址间故障转移。请求 `Host` 头与 HTTPS 的 TLS SNI/证书主机名校验仍使用原始 hostname（不用 IP 校验证书）；重试不重新解析、不更换钉扎地址。解析/校验失败在建立任何 TCP 连接前抛出。
- **解析与策略 helper 重构**：抽出 `_url_host_port`/`_dns_resolve`/`_resolve_ips`/`_classify_ips`/`_resolve_pinned`；公共 `check_url_allowed` 保持原语义（含 `resolve=False` 与 host 白名单提前返回）。`dispatch_for_row`/`_send_to_endpoint` 新增仅测试用的 `resolver`、`connection_factory` 注入点；显式注入 `opener`（测试替身）的既有契约不变，生产默认 opener 才套钉扎 handler。
- **httpguard 可追加 handler**：`ports/httpguard.no_redirect_opener(*extra_handlers)` 支持注入自定义 HTTP/HTTPS handler（`build_opener` 的 isinstance 去重会顶替默认 handler），禁重定向与 `ProxyHandler({})` 禁环境代理语义不变。

### Tests
- `tests/unit/test_outbound_webhook.py` 由 14 组扩到 **20 组**（不新增文件）：单次解析且重试不二次解析、TCP 目标为校验过的 IP 而非域名、解析后 DNS 变化不改变已钉扎目标、被拒地址与 DNS 失败零 TCP 连接、`Host` 头保持原域名、HTTPS `server_hostname`/SNI 用原 hostname、多已校验地址顺序故障转移、字面 IPv6 与 `allowed_hosts` 解析钉扎共存；原有 SSRF/allowlist/loopback/CIDR/重定向/429/退避/超时/脱敏/outbox 语义全部保留。

### Verification
- 本机 macOS、conda 环境 `make-things-easy` 的 Python 3.12.16：`tests/unit/test_outbound_webhook.py` 20/20 通过；`test_delivery_dispatch.py`、`test_delivery_outbox.py`、`test_delivery_completeness.py`（11）、`test_config_cli_upgrade.py`（17）、`test_live_proof_webhook_proxy.py`（20）均通过。
- 静态闸：`scripts/lint.py`（525 文件）、`scripts/docscheck.py`、`scripts/arch-map.py --check`、`scripts/entrypoint-check.py`、`tests/test-architecture.py`（64/0）、`tests/test-layering.py`（15/0）、`scripts/privacy-scan.py`（1156 跟踪文件 0 命中）、`scripts/hygiene.py --summary`（复杂度热点 0）通过。
- 未新增/删除跟踪文件，计数口径不变（`tests/unit` 307、lint 525、Git 跟踪 1156）。
- 诚实边界：未做真实公网 webhook 端点/TLS 证书链联调；钉扎只关闭「同一轮解析后、连接前被二次解析替换」的窗口，不防御解析当下权威 DNS 即返回被策略允许的地址（或域名在 `allowed_hosts` 内），也未做 TLS 证书钉扎/DoH；详见 `docs/OUTBOUND_WEBHOOK_ZH.md` §7。

## [Unreleased] — 2026-12-30（A2A OAuth client_secret_post + RFC 8414 metadata 发现）

### Added
- **A2A OAuth2 客户端认证方式**：`a2a_oauth.py` 新增 `client_secret_post`；post 模式把 `client_id`/`client_secret` 放入 `application/x-www-form-urlencoded` 请求体，不发送 HTTP Basic 头。`client_secret_basic` 仍是 metadata 缺失/未声明方法时的默认行为。
- **RFC 8414 Authorization Server Metadata 发现**：从 token endpoint 的 origin 尝试 `/.well-known/oauth-authorization-server`，并按常见 issuer path（如 Keycloak `/realms/{realm}/protocol/openid-connect/token`）尝试 path-inserted 位置；metadata 请求不携带凭据，沿用超时、响应大小、禁重定向、禁环境代理、同源/allowlist 与 https/loopback 传输检查。
- **可预测的方法选择与 fail-closed**：`token_endpoint_auth_methods_supported` 仅声明 post 时自动选 post；basic/post 同时声明时保持 basic；`AGENT_STACK_A2A_OAUTH_TOKEN_AUTH_METHOD=basic|post` 可显式指定。metadata 404/缺失回落 basic；metadata 畸形、issuer 与发现位置不一致、token_endpoint 与 card 不一致或跨未批准 origin、显式方法未被声明支持、无 basic/post 可用时均报 `oauth`/`bad_url` 错误且不发 token 请求，不静默换方法或降级匿名。
- **测试**：在既有 `tests/unit/test_swarm_a2a_oauth.py` 内扩展 loopback 假 IdP 用例（41→57 项检查），覆盖 post 请求体与无 Authorization 头、metadata 驱动选择、env 显式指定、basic 回归、404 回落、path insertion、畸形/矛盾/不支持方法、跨 origin token_endpoint、secret 不进异常链、缓存与 401 刷新。未新增测试文件。

### Changed
- `a2a_client.py` 再导出 `OAUTH_TOKEN_AUTH_METHOD_ENV`、两种认证方式常量与 metadata 选择/发现 helper；`clear_oauth_token_cache()` 同时清理 metadata 缓存。
- 文档同步：`docs/STATUS_ZH.md` 顶部能力、§4.7、§7、§8 与 `docs/ARCHITECTURE_ZH.md`、`docs/SWARM_ORCA_REUSE_ZH.md` 明确“仅 loopback 假 IdP 验证，真实 OAuth IdP/Keycloak 未联调”。

### Verification
- conda Python 3.12.16：`tests/unit/test_swarm_a2a_oauth.py` **57 通过 / 0 失败**；`test_live_proof_a2a_v1.py` 15/0、`test_swarm_a2a_push_views.py` 21/0、`test_swarm_doctor.py` 34/0、`test_swarm_doctor_deps.py` 16/0、`test_config_cli_upgrade.py` 17/0。
- 静态闸：`scripts/lint.py` 525 文件通过；`scripts/docscheck.py`、`scripts/arch-map.py --check`、`scripts/entrypoint-check.py`、`tests/test-architecture.py` 64/0、`tests/test-layering.py` 15/0、`scripts/privacy-scan.py` 1156 个 Git 跟踪文件 0 命中、`scripts/hygiene.py --summary`（死代码 0、复杂度热点 0、上帝模块 0）通过。
- 未跑全量 `tests/run-local.py`；未连接真实 IdP，metadata 真实发布形态、真实 post 兼容与独立 IdP allowlist 的生产网络行为仍待真机/真账号验证。计数口径不变：未新增或删除跟踪文件、测试文件。

## [Unreleased] — 2026-12-30（五批整合收口：覆盖率棘轮 + 出站 webhook + OTel logs + Python CLI + 配置卫生）

### Changed
- 五条独立 worktree 分支（`feat/coverage-ratchet`、`feat/outbound-webhook`、`feat/otel-logs`、`feat/py-cli-batch`、`feat/config-hygiene`）按序合并入 main，统一收口 `STATUS_ZH` / `CHANGELOG` / `TESTING-INVENTORY` / `ARCHITECTURE_ZH §14.1` / `PUBLICATION_MANIFEST` 计数与索引：`tests/unit` 303→**307**、lint 517→**525** 文件、Git 跟踪文件 1139→**1156**。
- 整合缺陷修复：`swarm/views_common.py` 恢复 `datetime` re-export（修复 swarm 视图导入链）；`config/webhooks.json` 与示例登记 `discovery.REQUIRED_RESOURCES` 与 pyproject data-files；`config_cli` 接受 `secret:` 与 `_ref` 裸环境名密钥引用；`stack_cli.tasks` 拆 helpers 使复杂度热点归零；`test_v678_reuse` 入口断言改指 `stack_cli`。
- OTel logs 真机联调补齐：扩展 `tests/unit/test_otel_real.py`，新增 opt-in `RealOtelLogsCollectorTests`，用 `/tmp` 下解包的 `otelcol-contrib` 0.142.0 darwin_arm64 与 file exporter 验证账本派生 logs 经 OTLP/HTTP `/v1/logs` 真实落盘，断言 resource/scope/logRecord、severity/body/`timeUnixNano` 及可证明的 trace/span 关联；真实 collector 非 2xx 或进程关闭后连接失败时，关闭 hook 判 `failed` 且不写成功 marker。生产外部 collector/后端、TLS/鉴权、高吞吐与 partialSuccess 仍未证明。

### Verification
- 主工作区 conda Python 3.12.16：`tests/run-local.py` **382 通过 / 0 失败 / 4 跳过（EXIT=0）**；`lint` 525 文件、`docscheck`、`privacy-scan` 1156 文件 0 命中、`arch-map.py --check` 0 失败、`entrypoint-check`、`test-architecture` 64/0、`test-layering` 15/0、`hygiene --summary` 死代码 0 / 复杂度热点 0 / 上帝模块 0、`node desktop/scripts/smoke.mjs` 全部视图渲染通过。

## [Unreleased] — 2026-12-30（覆盖率测量与只增不减棘轮）

### Added
- **覆盖率采集与棘轮**：新增 `scripts/coverage-gate.py` 薄壳 + 核心 `src/agent_stack/apps/coverage_gate.py`（纯 stdlib、子进程走 ExecPort）：临时目录生成 `coveragerc`（`parallel=True`/`source=src/agent_stack`）与 `sitecustomize.py`，经 `COVERAGE_PROCESS_START` / `COVERAGE_RCFILE` / `COVERAGE_FILE` / `AGENT_STACK_COVERAGE_BOOT_DIR` 启动 `tests/run-local.py`；`run-local.py` 仅在显式采样引导存在时透传给测试子进程并前置 `PYTHONPATH`（常规回归零依赖零开销）。`coverage combine`+`coverage json` 后按文件自行汇总行覆盖（不信 `totals`），空 scope/坏 JSON fail-closed 退出 2。
- **基线棘轮**：新增 `tests/coverage-baseline.json`（`schema=1`/`scope=src/agent_stack`/`metric=line_percent`）；低于基线退出 1，基线缺失/损坏退出 2，`percent=null` 仅报告；`--update-baseline` 是唯一写基线途径（向下取整、默认拒绝下调，确需下调须 `--allow-decrease`）；`--from-json` 可零依赖离线评估报告，`--json` 输出机器可读摘要。
- **CI 接入**：`.github/workflows/ci.yml` 新增独立 `coverage-ratchet` job（ubuntu-latest / Python 3.12，`pip install pyyaml coverage`），测量并上传 `.localtest/coverage/coverage.json` + `coverage-summary.json` + 日志 artifact；不拖慢既有 5 路矩阵（矩阵其余腿不装 coverage、不采样）。运行期仍零第三方依赖（`dependencies = []`）。
- **测试与文档**：`tests/unit/test_coverage_gate.py`（63 项检查：解析/路径归一/坏输入 fail-closed、棘轮边界、基线校验与更新语义、引导生成、缺 coverage 退出 2、`--from-json` CLI 契约、迷你仓库 + 最小 coverage 协议替身端到端验证 ENV 透传与 combine 失败 fail-closed）；同步 `docs/TESTING-INVENTORY.md`（覆盖率章节）、`docs/STATUS_ZH.md`（§7/§8/§9 与速览）、`docs/ROADMAP_ZH.md`、`docs/ARCHITECTURE_ZH.md` §14.1 单测清单与计数闸（304 单测 / 519 lint 文件 / 1143 跟踪文件）。

### Verification
- 本地 macOS（Python 3.12.16，coverage 7.18.1 wheel 解包到临时目录经 PYTHONPATH 注入、未装进项目/conda）全量 `scripts/coverage-gate.py`：`run-local` **379 通过 / 0 失败 / 4 跳过**，`src/agent_stack` 行覆盖 **80.42%（69071/85883 行，391 文件）**；基线保守取 80.0%，`--from-json .localtest/coverage/coverage.json` 复算通过（+0.42pt）；`tests/unit/test_coverage_gate.py` 63/0；`lint`（519 文件）、`docscheck`、`arch-map.py --check`、`entrypoint-check`、`test-architecture`（64/0）、`test-layering`、`privacy-scan`（1143 文件 0 命中）全绿。诚实边界：CI ubuntu 首次采集若有平台差异，需用 artifact 的 coverage.json 执行 `--update-baseline --from-json` 校准基线。

## [Unreleased] — 2026-12-30（出站 Webhook 通道：默认关闭、HMAC 签名、接入交付终态）

### Added
- **出站 webhook 通道**（`gateways/external/outbound_webhook.py`，纯 stdlib）：默认 `enabled=false`、配置缺失即关、`AGENT_STACK_WEBHOOK_DISABLE` 紧急开关，关闭时零网络请求。支持多端点、事件订阅（`delivery.finalized` / `topic.succeeded|partial|failed|cancelled` / `*`）、HMAC-SHA256 时间戳签名（`X-Webhook-Signature` 等头）+ ±300s 防重放窗口、稳定 `Idempotency-Key` 与确定性 body、有限指数退避（仅网络/超时/5xx/408/409/425/429，429 尊重 `Retry-After`）、禁跟随重定向与禁环境代理、SSRF 解析后地址分类（回环/私网/链路本地/组播/保留默认拒，`allow_loopback`/`allowed_hosts`/`allowed_cidrs` 例外）、密钥仅 `env:`/`secret:`/`$VAR`/`${VAR}`/裸环境名引用、日志与异常脱敏。
- **出厂配置与示例**：`config/webhooks.json`（`enabled=false`、空端点，随库入库）与 `config/webhooks.example.json`（含全量字段与 failed-only 端点示例）；`config/README.md` 文件地图登记。
- **文档**：新增 `docs/OUTBOUND_WEBHOOK_ZH.md`（schema、签名/幂等/重试/SSRF 语义、outbox 衔接、DNS rebinding TOCTOU 等已知边界），登记 `docs/README.md` 索引；更新 `docs/WEBHOOK_REVERSE_PROXY_ZH.md` 状态块与 `docs/STATUS_ZH.md` 顶部速览/§8 口径（原「出站 webhook 未实现」改为已落地但仅 loopback 验证、真实公网端点未联调）。
- **测试**：`tests/unit/test_outbound_webhook.py`（14 组，loopback `ThreadingHTTPServer` 真投递 + 服务端验签、防重放、幂等/确定性、退避/429、超时、3xx、SSRF/DNS 失败/allowlist、默认关与紧急开关、`config_cli` 集成、脱敏、`default_sink`+outbox 成功/5xx 可重试/401 死信/关闭零网络）；`docs/ARCHITECTURE_ZH.md` §14.1 清单与标题、`docs/TESTING-INVENTORY.md` 同步（unit 303→304、lint 517→518）。

### Changed
- **配置校验**：`apps/config_cli.py` 把 `webhooks.json` 纳入 `_JSON_CONFIGS`，`validate` 复用通道唯一实现做 fail-closed 校验（非法 URL/明文密钥/未知事件/越界数值/坏 CIDR/重名），`warnings` 独立收集 webhook 未知字段（agents.json 缺失不再短路）。
- **真实出口接线**：`flow/delivery_dispatch.py::default_sink` 在本地副本与外部 hook 后调用 `_dispatch_webhooks`；成功时 `delivery.sent` 事件追加无密钥的 webhook 摘要，失败时把通道异常的显式 `error_category`/`status_code`/`retry_after` 透传给 `OUTBOX.try_mark_attempt`（可重试留队、不可重试进 dead），失败不写 `delivery.sent`、不假报送达。

### Verification
- 本机 macOS、系统 `python3`（纯 stdlib，未装依赖）：`PYTHONPATH=src python3 tests/unit/test_outbound_webhook.py` 14 组全通过；受影响既有回归 `test_delivery_dispatch.py`、`test_delivery_outbox.py`、`test_delivery_completeness.py`、`test_config_cli_upgrade.py`、`test_live_proof_webhook_proxy.py` 均通过。
- 静态闸：`scripts/lint.py` 通过（518 文件）、`scripts/docscheck.py` 计数/引用一致（unit 304、lint 518、跟踪 1144）、`scripts/privacy-scan.py` 1144 文件 0 命中、`scripts/arch-map.py --check` 0 失败、`tests/test-architecture.py` 64/0、`scripts/entrypoint-check.py` 入口清单一致；`agent-stack config validate` 对出厂与示例配置 0 error/0 warning，非法 URL/明文密钥/未知事件/越界/坏 CIDR/重名等负向配置均被拒。
- **边界**：未重跑全量 `tests/run-local.py`（耗时较长，仅跑上述相关单测与静态闸）；未做真实公网 webhook 端点联调；DNS 解析与连接间 TOCTOU（DNS rebinding）未做连接层 IP 钉扎（见新文档 §7）。

## [Unreleased] — 2026-12-30（OTel logs 导出面）

### Added
- **OTLP logs 导出**：新增 `apps/otel_logs.py`，纯 stdlib HTTP/JSON 向 `/v1/logs` 发送 `resourceLogs/scopeLogs/logRecords`；把 llm calls、topic attempt/事件、`transcripts/*.jsonl` 审计派生为日志，保留真实事件时间、severity、低基数属性与可验证 trace/span 关联。llm calls/审计无法匹配现有 span 时只写可确定的 trace 或留空，不伪造 span；错误原文、自由文本 reason/detail 与绝对路径不进属性。
- **配置/CLI/关闭 hook**：支持 `AGENT_STACK_OTEL_LOGS_ENDPOINT`、`OTEL_EXPORTER_OTLP_LOGS_ENDPOINT`、标准 generic endpoint 与 logs/通用认证头；`python -m agent_stack.apps.otel_logs` 支持 topic/calls/audit 文件、`--dry-run` 与显式 endpoint。`export_topic_on_close` 新增独立 `logs_status`/`logs_records` marker 面，flow/dashboard 注册条件与 doctor/控制台依赖视图同步显示 logs 配置状态；默认关闭、空队列不发请求。
- **失败语义与测试**：复用超时、认证头、有界重试、2xx 与 OTLP `partialSuccess` ack；collector 宕机、非 2xx、partialSuccess 拒绝均判 failed，不写成功 marker，恢复后下次收口重试。新增 `tests/unit/test_otel_logs.py` 10 项本地 `http.server` 测试，覆盖 payload 形状、trace 关联、severity/时间戳、认证头、重试恢复、连接失败、未启用不发送、非法配置 hook 可见、CLI dry-run 与 marker 去重。

### Verification
- 增量测试全绿：`test_otel_logs.py` 10/10，以及 `test_swarm_otel_pipeline`、`test_swarm_otel_metrics`、`test_swarm_otel_topology`、`test_swarm_otel_console`、`test_swarm_console_deps`、`test_swarm_doctor`、`test_swarm_doctor_deps`。
- `python3 scripts/lint.py`：518 文件通过；`arch-map.py --check`、`tests/test-architecture.py`、docscheck、privacy-scan、entrypoint-check 均通过。完整 `tests/run-local.py` 已跑一次：379 个测试文件中 377 通过、2 失败、4 跳过；两个失败位于未修改的 `test_sandbox_windows.py`（macOS 临时 POSIX 路径被 Windows 路径归一化拒绝）与 `test_demo.py`（unittest 输出文案断言），与本增量无文件交集，需在干净基线/对应平台复核。logs 尚未接真实 otelcol/外部 collector 联调。

## [Unreleased] — 2026-12-30（Python CLI 收敛第一批：共享 stack_cli）

### Added
- 新增 `src/agent_stack/apps/stack_cli.py`，承接 `version`、`tasks`、`keys`、`unit`、`tools`、`inbox`、`agents`、`task` 的共享实现；路径统一走 `runtime.paths`，子进程使用 list argv，不依赖 POSIX-only 模块。
- 新增 `tests/unit/test_stack_cli_parity.py`：隔离 `AGENT_STACK_HOME`/`AGENT_STACK_ROOT` 下比较 POSIX bash 与 Windows Python launcher 的 stdout/stderr/退出码，覆盖任务账本、密钥不泄漏、单位语义失败、参数错误、空格路径与不一致负向检测。

### Changed
- `bin/agent-stack` 中上述命令改为 `python3 -m agent_stack.apps.stack_cli` 薄壳；`cmd_unit` 保留为 doctor 聚合适配器，直接执行仍维持原 bash 退出码 0。
- `bin/agent-stack.py` 与 `--help` 同步列出已迁移命令和仍由 bash/scripts/平台服务承载的边界，不再把未迁移的重运维命令描述成 Windows 已覆盖。
- 文档计数同步：`tests/unit` 303→304、lint 覆盖 517→518、ARCHITECTURE §14.1 与 TESTING-INVENTORY/ENTRYPOINTS/STATUS 同步。

### Verification
- 新增 parity 测试 11/11 通过；`scripts/lint.py`、`scripts/arch-map.py --check`、`scripts/privacy-scan.py`（1141 个 Git 跟踪文件）、`scripts/entrypoint-check.py`、`scripts/docscheck.py`、`tests/test-architecture.py` 均通过。本批未重复跑完整 `tests/run-local.py`，仅通过 `tests/run-local.py stack_cli` 与相关 CLI/入口测试验证。

## [Unreleased] — 2026-12-30（配置校验深化、工程卫生与英文入门指南）

### Added
- **配置全量校验**：`agent_stack.apps.config_cli.validate` 从 12 个硬编码 JSON 扩到 `config/` 全部 21 个顶层 JSON（另校验 `config/schemas/runtime.schema.json`），覆盖示例配置、大表摘要、环境变量名、URL/内嵌凭据、敏感键明文形状、引用一致性和模型表哈希清单；大表错误按条目摘要并截断展开数量。
- **provenance 共享核心**：新增 `agent_stack.ops.model_provenance`，统一 manifest 解析、SHA-256/字节校验、缺失/坏条目/未知表/哈希与字节漂移判定；`scripts/model-provenance.py` 保留为兼容薄壳。
- **warnings 覆盖示例**：`config warnings` 同时检查 active `agents.json` 与 `agents.example.json` 的驱动/角色形状；模板占位的 model/endpoint 空值不作为活跃配置迁移警告。
- **共享值 helper**：`contracts.values` 新增/统一 `as_float`、`is_real_number`、`config_entry`、`goal_sha256`、`parse_naive_second_datetime`、`parse_second_timestamp`、`sha256_hex`；`runtime.paths.life_json_state` 收敛 life 状态构造。
- **英文入门指南**：新增 `docs/BEGINNER_GUIDE_EN.md` 并登记 `docs/README.md`。

### Changed
- 收敛 hygiene 原始 10 组 small_dups 中的 6 组：数字转换、时间解析、agent 配置入口、goal 摘要、数值判断和 life JsonState 构造；剩余 4 组（不同运行时类构造器、脚本深度兜底、动态模块代理、脚本日志）保留并在 STATUS §7.1 说明原因。
- `ARCHITECTURE-MAP.md`、`PROJECT-MAP.md` 核对基线更新到 6.87.0；`GETTING_STARTED_EN.md` 修正非 Linux 沙箱已禁用的过期表述；`EXTERNAL-HERMES-GUIDE.md` 增加当前代码/AGENTS/STATUS 权威边界说明；`GOOD_FIRST_ISSUES.md` 增加时间快照 triage 说明。
- `docs/STATUS_ZH.md`、`docs/TESTING-INVENTORY.md`、`docs/PUBLICATION_MANIFEST.md` 同步本轮文件数、lint 文件数、配置覆盖、stale docs 处置与“生成模型数据暂不出 git”的评估。

### Verification
- 定向通过：`PYTHONPATH=src python3 -m agent_stack.apps.config_cli validate`、`config warnings`、`python3 scripts/model-provenance.py --check`、`tests.unit.test_config_cli_upgrade`（17 项）及 config/decision/human/intake/verify/doctor 相关单测（合计 130 项通过）。
- 静态闸实测：`scripts/lint.py`（520 个 Python 文件）、`scripts/docscheck.py`、`scripts/privacy-scan.py`（1143 个 Git 跟踪文件 0 命中）、`scripts/arch-map.py --check`、`tests/test-architecture.py`（64/0）、`scripts/entrypoint-check.py` 均通过。完整 `tests/run-local.py` 未在本工作树重跑，不宣称全量回归。

## [Unreleased] — 2026-12-30（工程收口：路径隔离闸、版本单一事实源扩面、live-proof 复杂度归零）

### Changed
- **路径隔离收口**：`agents/context.py::codebuddy_context_meter` 改走 `runtime.paths.home()`，隔离 `AGENT_STACK_HOME` 下不再读宿主真 `~/.codebuddy` 会话转录（隐私/串读修复）；`test_v682_closure.py` 新增 [I] AST 白名单闸，逐项登记 src 剩余裸 `Path.home()` 的宿主口径理由并要求清单与扫描严格一致（新增未登记即红、修好未删即红），另加隔离行为钉。
- **版本单一事实源扩面**：`ops/docscheck.version_drift` 从三处必查扩到 README 中英徽章/正文、AGENTS.md、desktop/README、desktop/package.json 与 package-lock（文件存在即核同值，坏/缺声明即报），并补负向单测；同步对齐 README.zh-CN（6.86.0→6.87.0）、AGENTS、desktop 包/锁/说明与相关当前口径文档；ACP `initialize.clientInfo.version` 改读 `agent_stack.__version__` 不再手写常量。
- **复杂度热点归零**：`scripts/live-proof.py::cmd_magpie`（复杂度 46 / 151 行）拆为 `_magpie_missing_args` / `_magpie_probe_missing` / `_magpie_request` / `_magpie_evidence` / `_magpie_outcome`，主流程只做编排与证据落盘；`test_live_proof_script.py` 补结局纯函数与主流程编排单测（打桩不联网）；`hygiene --json` 复杂度热点（≥40）0。
- **文档口径**：STATUS §8.4/§9 更正路径残留过期清单（原列 mailbox/manager/diagnostics/console/discovery/sandbox pydeps 等均已修复），README 中英当前状态日期/测试基线更新为 2026-12-30 的 378 通过 / 0 失败 / 4 跳过。

### Verification
- 本地 macOS 全量 `tests/run-local.py` **378 通过 / 0 失败 / 4 跳过**（4 项跳过均为仓库外 Hermes 外部依赖）；`lint` 517 文件、`docscheck`、`arch-map.py --check` 0 失败、`entrypoint-check`、`tests/test-architecture.py` 64/0、`privacy-scan` 1139 文件 0 命中、`hygiene --summary`（死代码 0 / 复杂度热点 0 / 上帝模块 0）全绿；桌面端 `desktop && node scripts/smoke.mjs` 全视图渲染通过。

## [Unreleased] — 2026-12-30（深度合并：origin/main #13..#30 × 三平台原生能力 × 桌面工作台/简报/实时会话线）

### Merged
- 语义合并三条线：origin/main 10 个 squash 提交（自进化二期、交互协议 6.87.0、真实证明线、产品可观测四批、Alma 复用、信任边界、结构收敛 #29/#30）、`origin/feat/cross-platform`（66 提交三平台原生沙箱/服务/进程/锁/资源/入口）与本地开发线（Electron 桌面工作台、`flow/agent_brief.py`、`store/session_live.py`、`apps/console_sessions.py`、agent hooks、流式 local driver）。
- 冲突按语义并集解决：`sandbox.py` 保留 bwrap/Seatbelt/Windows/overlay 分发与上游 toolchain/hard-deny/refuse_reason 再导出；`local.py` 融合流式读+空闲看门狗与启动令牌身份校验整组终止、精确 env 语义；`prompt_pack.py` 统一结构化收缩为单一 `_shrink_value`（保留 `_shrink_json_value` 别名、身份/决策字段优先、转义回缩）；`session.py` 护栏函数拆到 `session_guardrails.py` 守 1500 行闸并保留再导出，env 白名单并入实时账本键；`cockpit.py` 保留 gate 四裁决与 `run` 下一步动作；`eval_paper.py`/`react_baseline.py` 默认输出走 `life_dir()`。
- 结构闸善后：上游清空 God-file 豁免后拆出 `sandbox_pydeps.py`/`sandbox_windows_ctypes.py`/`services_windows.py`/`session_guardrails.py`；swallow noqa 补齐并下调 lint/arch-map 基线；死代码 helper 清零；文档计数对齐（1139 跟踪文件 / 303 单测 / 75 顶层测试 / 517 lint 文件）。

### Verification
- 本地 macOS 全量 `run-local` **378 通过 / 0 失败 / 4 跳过**；`lint`（517 文件）、`docscheck`、`arch-map --check`（0 失败）、`entrypoint-check`、`test-architecture`、`privacy-scan`（1139 文件 0 命中）、`hygiene --summary`（死代码 0 / 上帝模块 0）全绿。

## [Unreleased] — 2026-12-30（产品与可观测四批：驾驶舱闭环/上手一条龙/决策闭环/同源收敛）

### Added / Changed
- 批1 驾驶舱闭环：snapshot 新增 recent_done 分区修验收死链（accept 按钮此前永远等不到数据）；驾驶舱补 submit/steer/pause 带 instruction/reject UI 形态；gate allow/deny 进 Web 白名单真裁决；attention 完整、verdict 按件计含 orphan；决策卡渲染 choices/deadline/等待时长；任务卡深链控制台。
- 批2 上手一条龙：`setup --init` 接 bootstrap 发现生成可用配置（退役复制样例假向导，探测不到不生成假配置）；next-step 统一 submit→run→cockpit；watch 无推进器显形；UserError 推广到老命令、顶层异常收敛；不存在任务不再误报 legacy；指南/README 对齐一条路。
- 批3 决策闭环：decision schema 下沉 `flow/human_decision.py` 单一事实源，五类系统写者迁移结构化 decision；gate 镜像带 options/deadline、Orca gate 可见、cancel/轮转收口僵尸卡；choice 落账 `resolved.choice` 消费端优先；单一动作契约测试防白名单漂移；ask 加锁/校验。
- 批4 同源收敛：console 总览 hero 与待办卡改渲染 overview 内嵌 cockpit 摘要（机器健康降并列警示条）；console 白名单补 gate_option/choice；phase 标签后端 `cockpit.labels()` 下发、console.js 删自有译名表；cockpit/flow 条件请求+超时+旧数据标注、obs 限额失败显形；docscheck 补根 README/裸命令/flow.py 子命令/help 反向完整性；docs/README 补 §5 体检分工。

### Verification
- 各批相关单测与五闸门全绿（test_cockpit、test_console_api、test-obs 等）；未证明项不变：默认入口待用户决定、doctor bash 收敛、通知催办、outbox affordance、SSE 未做。

## [Unreleased] — 2026-12-30（Linux / macOS / Windows 三平台原生能力）

### Added
- **三平台 OS 沙箱**：`runtime/sandbox_seatbelt.py`（macOS Seatbelt `sandbox-exec`：默认 deny、最小可见只读白名单、只写 workspace/显式路径、`.git` 只读、会话私有 TMPDIR、`deny network*` 真禁网、`env -i` 清环境、root/HOME wd 拒绝、HOME 兄弟不可枚举、fail-closed）；`runtime/sandbox_windows.py` + `sandbox_windows_launch.py`（纯 ctypes AppContainer + Job Object：按 SID 精确 ACL、默认无网络 capability、`KILL_ON_JOB_CLOSE`、overlay 每会话临时副本、fail-closed）；`runtime/sandbox.py` 统一分发与 `is_isolated_note()`；`sandbox_policy.decision` 的 `auto` 三平台都要求原生沙箱、未知平台 fail-closed。
- **三平台用户服务**：`ops/services.py` 统一抽象（Linux systemd `--user`、macOS launchd LaunchAgent、Windows Task Scheduler + `service_runner`），提供 status/install/start/stop/restart/reload/failed_units/diagnose 等；`ops/engine.py`、`bin/agent-stack`、supervisor、dashboard/console/诊断/外部 API 等调用面全部迁移，不再直调 systemctl。
- **原生原语与入口**：`ports/filelock` Windows `LockFileEx/UnlockFileEx` 真共享/独占锁；`ports.process` / `runtime/liveness` 平台原生判活、启动令牌与进程树终止；`runtime/platform_resources` 增加真实磁盘/负载/峰值读数（不可用返回 None 不伪 0）；`runtime/priv.py` 显式能力查询与 `PrivilegeUnavailable` fail-closed（`priv-exec` 仅 Linux）；Windows 原生入口 `bin/agent-stack.cmd` / `.ps1` / `bin/agent-stack.py`。
- **测试与 CI**：删除 `run-local.py` 的 `LINUX_ONLY`/`POSIX_MODULE_MISSING`/`PLATFORM_SKIP`/`PORTABLE_TESTS` 整文件平台跳过（仅剩外部 Hermes 依赖 `EXTERNAL_DEPS`）；平台夹具改为跨平台 Python/原生命令；新增 macOS/Windows/服务/锁/判活/特权/入口测试；`.github/workflows/ci.yml` 三平台矩阵 + `cross-platform-smoke` 真跑。

### 诚实边界
- macOS Seatbelt 无原生 mount/overlay：overlay 会话显式只读降级并记 `sandbox.overlay.degraded`（`AGENT_STACK_REQUIRE_OVERLAY_DISCARD=1` 可硬失败）；Windows AppContainer overlay 用静态路径改写的每会话副本；`priv-exec` 特权层仅 Linux；Windows 进程树用 `taskkill /T` + 身份校验。

## [Unreleased] — 2026-12-30（桌面工作台 agent 卡片、子智能体式简报与质量收尾）

### Added
- 桌面工作台 agent 卡片：`apps/console_sessions.py` 新增 `card` 投影（清晰短标题/单元/状态/最近进展/耗时/tokens/模型）与 `live_agents()` 实时「已开始」投影（未结算预算预留 + 已派发未完成任务，结算即消失、6 小时老化、已结束主题不展示）；会话页、项目抽屉、实时页与主题页统一卡片渲染（`desktop/renderer/components/session-card.js`、`views/live.js` 等），`tests/unit/test_console_session_cards.py` 32 项检查。
- 子智能体式人话简报 `flow/agent_brief.py`：任务短名（`task_title`/`unit_label`/`action_phrase`）、上下文/兄弟契约/召回材料可读渲染；`prompt_pack`、`context_budget`、`unit_tasks`（新增 `title`）与 planner/runner 提示统一接入；`tests/unit/test_agent_brief.py` 24 测试。
- 桌面转录把角色说明拆成默认折叠的 `<details class="msg-brief">`，任务提示保留为正文；会话选择器与页头使用清晰短名 + 单元标签。
- 驾驶舱与侧栏「疑似停滞」提示：running/blocked 超过 1 小时未更新时 verdict 点名、侧栏行显示疑似停滞、聚焦卡加警示 pill。
- 路径隔离收尾：`eval_paper_metrics.default_out()`、`scripts/eval_paper.py`、`scripts/react_baseline.py` 默认输出改走 `runtime.paths.life_dir()` 调用时求值；`test_v682_closure` [G] 豁免缩到 `self_evolve.py`/`daily_digest.py`。
- 桌面 `scripts/smoke.mjs` 增加会话卡短标题、单元标签、无 task_id chip、抽屉会话名无 task_id 后缀、角色说明默认折叠断言。

### 界面精简（桌面端直觉化）
- 8 个视图移除与标题栏重复的 `.page-head` 页头与开发向说明文字，页面直接从内容开始；全局动作（搜索/刷新/新建任务/打开目录）留在标题栏或内容行右侧。
- `desktop/renderer/dom.js` 新增人话化映射 `humanPhase` / `humanTaskType` / `humanScore` / `humanBudget` / `humanPreset` 与显式展开组件 `expandableText`：顶栏、概览、抽屉、实时、执行者、交付与投递回执、设置页不再直接暴露 `quad_step_v1`、`COMPLETED`、`rubric`、`UNIT/EDGE`、`incomplete`、接口路径等内部词；用户可见处「主题」统一为「任务」、「外部回执」改为「投递回执」、「交付与文件」改为「交付」。
- 任务长目标与项目目标默认两行截断并提供「展开全文 / 收起」按钮；消息拓扑 SVG 按节点范围动态计算 `viewBox` 高度，去掉固定 420 高位留白。
- 设置页：预设改中文 chip（不限量/均衡/省额度，说明放悬停与确认弹窗）；86 个系统参数收进「高级参数」分组 `<details>` 默认折叠，每行仅留名称+控件（路径/说明进 title），左侧导航点击自动展开目标分组，重绘后保持已展开状态。
- 驾驶舱动作/决策文案缩短为「查看成果 / 查看失败原因 / 重跑」等短句，任务行支持 Enter/Space 打开；新建任务弹窗去掉提示 chip、字段改「任务目标」；执行者卡片/角色列表/交付状态/回执统计改中文短标签。
- `desktop/scripts/smoke.mjs` 增加去重复页头、视图无接口路径、状态栏「个任务」、目标展开/收起、抽屉无原始枚举、拓扑画布不留大片空白、高级参数默认折叠与展开可见、新建任务精简等断言，并新增 `16b-settings-advanced.png` 截图。

### 界面精简（第二轮：角色/事件/单元标签与驾驶舱分工）
- 单元标签人话化：`console_sessions.unit_hint` 新增 `human_unit_name`（`root-integration`→根整合、`beta-impl`→beta 实现、`root`→根单元），会话卡、转录、单元树节点与检查器标题统一中文单元名，不再把英文 slug 或短哈希当名称；会话卡耗时改「59 秒 / 1 分 24 秒 / 1 小时 5 分」。
- 会话转录角色与工具 pill 中文化（执行者/汇总者/命令行等）；交付页评分卡与任务书状态、检查结论（通过/未通过）、工作契约类型（单单元/执行单元/标准流程）、时间线与实时页事件及附加字段（原因、质量、路径、类型等）不再在行内暴露原始枚举，原始值保留在悬停提示；项目列表目标去「工作区当前为空…」套话，项目抽屉头去掉裸 hash。
- 驾驶舱把失败任务从「其他进行中」拆为独立「已失败」分组并带状态标签；焦点卡「在汇总子成果：…」与任务标题重复时只留动作短语；状态栏删除引擎与重复版本号、改为「可用内存 / 待你处理」，侧栏改「工作区任务」并去掉底部版本号。
- 检查器交接摘要长文本默认折叠 6 行并提供「展开全文」；`desktop/scripts/smoke.mjs` 增加失败分组与状态标签、会话单元/耗时中文化、抽屉无原始角色/工具、单元树与检查器无裸哈希、交付/时间线/实时无原始枚举、状态栏去噪等断言。

### 界面精简（第三轮：术语统一、路径剥离与页面收尾）
- 状态词统一为「正在推进」（任务列表、筛选与状态标签不再混用「运行中」）；任务/项目概览的「进度」改「阶段」，预算单位统一 `Token`，质量评分标题简化为「质量评分项」，交付标准全部通过时不再重复显示成功总结。
- 交付包文件列表与预览头只显示包内相对路径（如 `alpha/metrics.py`），存储层 `files/units/<unit_id>/` 路径与哈希仅保留在悬停提示/复制/定位用的原路径中；任务详情文件预览头区分「交付包 / …」与「工作区 / …」。
- 项目概览仅在启用契约库时渲染契约库卡片，未启用时不再出现「未启用 / 未启用（默认）」重复空卡。
- 执行者页后端与路由改中文（本机命令行 / HTTP 接口 / 模型 API，`doubao · cli` → `doubao · 本机命令行`），扩展类型去掉原始枚举，「MCP server」改「MCP 服务」。
- 实时页 agent 卡片在名称已表达身份（你 / 消息总线 / 同一中文角色）时隐藏重复角色副行。
- 设置页左侧导航高亮当前分组并随点击切换；去掉右栏顶部与导航重复的「桌面端偏好」标题；底部平台只显示中文名（macOS / Windows / Linux），不再出现 `darwin arm64`。
- `desktop/scripts/smoke.mjs` 增加第三轮断言：任务列表无「运行中」且筛选为「正在推进」、项目/任务概览无「未启用（默认）」与 `token` 小写、文件/交付预览头与列表无 `files/units/`、执行者无 `agent-cli`/`· cli`、实时卡片无重复名称角色、设置导航唯一高亮且无原始平台标识。

### 工程规范与可访问性（标准对照：WCAG 2.2 / WAI-ARIA APG / PEP 621+639 / Electron 安全）
- 模态弹窗管理器（`desktop/renderer/overlay.js`）按 WAI-ARIA Dialog 模式重写：同一时刻仅一个弹窗、背景 `#app` inert、焦点陷阱（Tab/Shift+Tab 环绕）、Esc 只触发一次关闭并归还焦点、自动用 `.modal-title` 绑定 `aria-labelledby`；并修复 Esc 触发 `onClose` 两次的旧问题。
- 全局快捷键在弹窗打开时停用，避免在新建任务弹窗内按 ⌘N/⌘K 叠出第二个弹窗；侧栏切钮同步 `aria-expanded`。
- 命令面板改为标准 combobox/listbox：输入框 `role=combobox` + `aria-controls`/`aria-expanded`/`aria-activedescendant`，选项 `role=option` + `aria-selected`，支持 ↑/↓/Home/End 与悬停同步，弹窗带 `aria-label`。
- 页签统一 WAI-ARIA Tabs 手动激活模式（`role=tablist/tab`、`aria-selected`、`tabindex`、方向键与 Home/End 移动焦点）；任务/项目/交付/抽屉页签全部接入。
- 单元树节点主体改为原生 `<button class="ut-main">`（可 Tab 聚焦、Enter/Space 选择、`aria-label`/`aria-pressed`），折叠按钮为兄弟节点并带 `aria-expanded`，消除嵌套交互控件；拓扑图会话提示去掉嵌套按钮角色。
- 语义与无障碍名称补齐：侧栏改 `<nav aria-label="主导航">` 且当前页 `aria-current="page"`；标题栏/侧栏图标按钮补 `aria-label`；设置导航改 `<nav>` + `aria-current="location"`，外观分组 `role=group`/`aria-label`、按钮 `aria-pressed`，开关 `role=switch` 带名称，高级参数输入补 `aria-label`；项目抽屉改 `role=complementary`，关闭按钮带名称且 Esc 尊重弹窗优先级；滚动动画尊重 `prefers-reduced-motion`。
- Electron 安全：自定义协议响应补 `X-Content-Type-Options: nosniff` 与 `Referrer-Policy: no-referrer`；页面补 `color-scheme` 声明。
- 打包元数据：`pyproject.toml` 升到 PEP 639 写法（`setuptools>=77`、`license = "MIT"`、`license-files`、`authors`、`[project.urls]`，移除已弃用的 License classifier）；`desktop/package.json` 与 lock 补 `engines.node >=20`、`repository`/`bugs`/`homepage`。
- `desktop/scripts/smoke.mjs` 增加规范回归断言：导航地标与 `aria-current`、图标按钮可访问名、模态焦点陷阱/inert/单实例/快捷键隔离/Esc 焦点归还、command palette combobox 语义与方向键、页签 ARIA 与方向键、单元树原生按钮、设置控件语义；并同步单元树选择器到 `.ut-main`。

### Changed
- `store/session_live.py::fold_records` 拆出 `_round_gate` / `_live_info`，消除复杂度热点（hygiene 复杂度热点回到 0）。
- `agent_brief.context_brief` 拆分为小 helper；写集路径做 Windows 反斜杠归一化并跳过 src/lib/tests 等通用容器目录再推模块名；`console_sessions.live_agents` 拆成事件折叠/在途任务/预留卡小函数，hygiene 复杂度热点与死代码清零。
- 文档同步：`AGENTS.md` 补桌面端与简报/会话投影入口、验证基线；`docs/STATUS_ZH.md` 同步计数与路径隔离口径。

### Fixed
- `context_brief` 对单条 dict 形状的 `sibling_contracts` 输出「1 条」且无空白行；Windows 风格写集 `alpha\a.py` 可正确推出「实现 alpha 模块」，`src/legacy_inventory.py` 不再误称「实现 src 模块」。
- 陈旧 running 主题不再在侧栏只显示「运行中 · 2 天前」。

### Verification
- macOS 本地 `run-local` 332 通过 / 0 失败 / 30 跳过（含 `test_console_session_cards.py` 32/0）；`lint` 493 文件、`docscheck`、`privacy-scan` 1082 文件 0 命中、`arch-map --check` 0 失败、`entrypoint-check`、`test-architecture` 50/0、`hygiene --summary`（死代码 0 / 复杂度热点 0 / 上帝模块 0）全绿；桌面 Electron smoke 通过（含三轮去页头/人话化/目标展开收起/高级参数折叠/失败分组/角色与事件翻译/单元树去哈希/状态词统一/交付包路径剥离/设置导航高亮断言）。

## [6.87.0] — 2026-12-30（交互协议深化：机制变默认主路径）

### Added / Changed
- 返工收敛地基：策略阶梯指纹改用缺陷内容键（跨轮同缺陷指纹一致，level 2/3 与 fresh_session 真正可达）；objective verify 证据合并进 task_feedback 不再覆盖 guidance/阶梯；verify 输出摘录保头+保尾、未运行命令显式列出；defect_anchors 接线，编造位置缺陷降为待补证。
- 提问协议：agent 输出 `QUESTION:` 建 decision gate（镜像 needs-human、dedupe），推进安全点默认咨询 gate（显式 off 才关），裁决答案回注 `decision_answers` 进下一拍 prompt；`route_to=explorer/planner` 真消费——返工前先遣侦察注入上下文。
- 交接统一：子 Unit 创建层级状态不下沉（sibling/export/partial 等），动态委派与 Macro 共用 finalize_contracts（merge 不覆盖），depends_on 契约带 provider 语义，export READY 载荷注入消费者 `ready_exports`。
- checker 跨轮记忆：上一轮缺陷清单进 evidence 受保护节 + `prior_defect_status`，控制面确定性算 convergence 指标；申辩段移入 evidence 头部、withdrawn 按内容键摘除、裁决理由回写反馈；panel 与单裁判同形；minor 不进必修、低分降级无可行动缺陷退轮次补证。
- 上下文装配：compact_context 结构字段子字段级收缩（永不输出截断 JSON）、超预算跳过大键、优先级顺序输出；assembler inline 内联 evidence；父级投影保留 spec 关键字段与 deliverables 指纹。
- 提案/账本：manager FLOW_SCHEMA 要求 alternatives/touched_paths/effort/new_dimensions 并直通 Finding；通信拒绝账本进 manager digest；needs-human 投影保留 evidence/risks/options；A2A 委派带 verify_commands/rubric/write_set/child_contract。

### Removed
- 删除零实例化死契约 `contracts.Proposal` / `contracts.Integration`，proposal 形状收敛为 Finding + autonomy dict。

### Verification
- 相关单测（test_prompt_pack 52、decision gate wiring 26、test-contracts、test-ports、test-architecture 50/0）与五闸门全绿；本地 VM bwrap 基线失败为环境问题，CI 为绿证据。真实 equal-budget pilot、真网关/Orca/A2A 联调仍未证明。

## [6.86.0] — 2026-12-29（agent 间交互质量：反馈/交接保真、安全闭环与结构收敛）

### Added / Changed
- 反馈保真：统一 `flow/feedback_render.py`，控制面分配确定性 defect_id，结构化缺陷全字段进反馈并按 task 归属分发；REBUTTAL 解析、持久化与下一轮 checker 复核裁决（申辩不直接放行）；vague 缺陷分流不烧轮次；route_to 校验留痕。
- 交接保真：typed handoff 进父级有界摘要，handoff_filter 默认开且裁剪留痕，sibling contracts 合法 JSON 装配，文件包 `pack_manifest.json` 回执（sha256/pack_sha），transcript 截断保留最新整条。
- 材料与契约：checker 材料章节预算装配（合同前置、去重、省略清单），C1 确定性闸不浪费 checker 调用，planner 字段契约透传不静默丢，五要素下达 executor，build 类 rubric 不能逃逸 verify_commands，brief 含 non_goals/assumptions/DoD。
- 提案贯通：Finding 注入根 Unit 与 BRIEF，提案字段白名单贯通账本/seed，frozen 查 touched_paths，manager 结局回流，治理上报进全局 needs-human，子 Unit constraints 保留键 denylist。

### Fixed（安全）
- 原生 tool_calls 不再绕过工具审批（审批下沉 `_tool` 单一拦截点）；A2A card.url/tokenUrl 同 origin + https/回环 + 元数据地址硬拒 + 拒重定向，委派总 deadline/退避，input-required 转 decision gate 可恢复，外发脱敏；decision gate needs-human 真放行、迟批原子 claim、deny 负缓存。

### Removed / 收敛
- 物理删除 6 个 legacy 模块（budget/assembly/delivery_gate/escalation/slots/workstream，共 2461 行）及纯 legacy 测试，加入 retired 防复活闸；分层事实源统一为 arch-map 11 层表；docscheck 计数闸（跟踪/unit/lint 实测）；hygiene 上帝文件增长闸。

### Verification
- 各批相关单测与五闸门全绿（见 docs/STATUS_ZH.md 顶部条目）；真实 equal-budget pilot、真网关/Orca/A2A 联调仍未证明，不宣称已证明。

## [Unreleased] — 2026-12-28（会话连续性、交接边界与跨平台 CI 迭代）

### Fixed
- Quad 会话槽键去掉 epoch 依赖（`root:unit:role[:task:id]`）：打回/定向重开/重规划后继续同一条会话，不再以新会话重灌 prompt 伪装连续；旧 `:eN:` 槽首次访问自动迁入（`adopted-legacy`）。
- handoff 收紧为「同一会话压缩多次」触发的交接：`agents/context.py` 有压缩遥测时只看 `flow.handoff_compress_limit`，仅遥测不可用才退回超窗口兜底。
- 控制台与转录按选中 `session_id` 精确对应会话记录（`store/transcripts.py::messages` 支持过滤，`session_messages` 回退保留 `seq/total`）；Unit 详情与时间线兼容旧/新两种会话键。
- 跨平台修复：`store/event_envelope.py` 单句柄回读 `seq`（Windows 强制锁下不再全部为 1）；`ports/sse.py` 中止不等待阻塞式 `close()`；`runtime/sandbox.py` 拒绝 Windows 盘符根；`api_agent` 补 `python3` 解释器拒绝前缀；`bin/agent-stack` 选 `python` 兜底；`scripts/demo.py` Windows 命令引用；测试夹具平台化（.cmd 假 CLI、字节写入、平台化命令构造等）。
- CI：入口闸门与卫生脚本 stdout/stderr 强制 UTF-8、job 级 `PYTHONIOENCODING=utf-8`/`PYTHONUTF8=1`（修 Windows cp1252 `UnicodeEncodeError`）；全量回归步骤加 `shell: bash` + `pipefail` 防 `tee` 吞退出码；新增 cp1252 编码回归测试。
- 提示词契约：`TASK.md` 收尾指引结论/决策/假设/风险/未决问题/证据小节（对齐 `quad_handoff` 抽取）；指针提示补交付物与验收执行说明。

### Verification
- 定向测试：`test_quad_unit`、`test_quad_intervention`、`test_console_api`、`test-handoff`、`test_transcripts`、`test_prompt_pack`、`test_demo` 等通过；`lint` / `docscheck` / `arch-map --check` / `test-architecture` / `entrypoint-check` / `privacy-scan` 全绿；本地 `PYTHONIOENCODING=cp1252` 复现验证入口与卫生闸门通过。

## [Unreleased] — 2026-12-28（全量测试、修复与仓库整理）

### Added
- 文件任务包 `src/agent_stack/flow/prompt_pack.py`（能力型 CLI agent 读文件任务包、探针能力不满足时回退内联）及 `tests/unit/test_prompt_pack.py`。
- 角色提示与任务材料改为自主判断型（`roles/*.md`、`flow/quad_runner.py`）；`flow/planner_investigation.py`、`flow/context_budget.py` 等支持文件读取交接。
- 真实多 Unit 验收：多文件任务（10/10 验收、scorecard 100、F1 pass）与多子 Unit 拆分/根整合任务（3 子 Unit + 父级反向整合，21/21 验收、scorecard 100、F1 pass、`closed/succeeded`）均通过。
- 新增 `CheckerUnitGoalScopeTests`（`tests/unit/test_quad_unit.py`）、`VerifyInterpreterNormalizationTests`、`ShellCliPortabilityTests`（`tests/unit/test_cli_parity.py`）。

### Fixed
- 验收命令解释器归一（`flow/workspace.py::_normalize_verify_command`）仅在 shell 命令位归一 `python`/`pytest`，不再改写引号/heredoc 内的字面量（修复真实 e2e 脚本自伤导致 E1 假失败与空转返工）。
- 子 Unit 闸门授权边界：`_check()` 向所有 checker 注入当前 Unit 目标（`_checker_unit_goal`），子 Unit 明确只对本 Unit 目标/合同负责，根任务书由多子 Unit 与父级整合共同兑现；Micro-Planner 与 C1 材料任务书标题同步说明，修复真实拆分后子 Unit C1 被根任务书误判缺失的问题。
- macOS CLI：`bin/agent-stack` 的 `dash`/`console`/`enter` 用跨平台 `_primary_ip()` 取代无条件 `hostname -I`；`keys` 自包含实现（`keys list` 不打印密钥值）；`scripts/flow.py phases` 适配当前 Topic 生命周期与 Quad 九态，不再导入已删除的 `runner.HANDLERS`。
- 阶段汇总直通与 `evidence.json` 保留 `verify_ok`；返工谱系、探索 `PLAN_CHANGE` 文件触发、C3 材料口径、进度账本停滞判断与 checker 评分口径（见同日前序批次及 `docs/STATUS_ZH.md`）。
- 测试可移植性：`run-local.py` `PORTABLE_TESTS` 补 9 个被误跳过的可移植测试；`test_console_agents` 按 `MANIFESTS.BUILTIN` 动态断言；`test_v683_portability` 隔离宿主 `XDG_CONFIG_HOME`。

### Changed / Removed
- 文档同步：重写 `docs/系统运行手册-当前实现与验收状态.md`（当前 v6.85.0 实现），重建 `docs/README.md` 索引并区分当前文档与历史只读文档；同步 `docs/TESTING-INVENTORY.md`、`docs/PUBLICATION_MANIFEST.md`、`docs/SECURITY_AND_GITHUB_ZH.md`、`docs/PROJECT-MAP.md`、`docs/adr/0006–0010`、中英文 README 与 `docs/STATUS_ZH.md`。
- 仓库整理：移除公开树中的内部 `analysis/` 工作分析（16 文件）、v7 设计草稿 `DESIGN-SPEC.md` / `DESIGN-PREVIEW.html`、过时的 `docs/DELETION_PLAN_ZH.md`（历史保留在 Git 中），跟踪文件 909 → 892（移除 19 个旧文件、新增 2 个 prompt_pack 文件）；`docs/adr` 去掉指向内部评审稿的链接。
- 公开边界：Git 跟踪口径 `privacy-scan.py` 0 命中；本机运行配置、`config/private/`、`topics/`、`deliverables/`、`.workbuddy/`、`.localtest/` 与缓存不进入版本库。

### Verification
- 本地 macOS 全量回归 `tests/run-local.py`：**324 通过 / 0 失败 / 31 跳过**；`test_quad_unit.py` 86/86；lint（377 文件）、docscheck、privacy-scan（892 跟踪文件 0 命中）、arch-map `--check`（0 失败）、`test-architecture.py`（45/0）、`entrypoint-check.py`、`hygiene.py --summary`、`git diff --check`、`bash -n bin/agent-stack` 全绿。

## [Unreleased] — 2026-12-27（深度优化批次）

### Added
- 动态稳定模型供应（其他会话 WIP 收编）：`agents/supply_pool.py`、
  `gateways/model/resilience.py`、`ports/liveness.py`、`ports/sse.py`、
  `scripts/supply-status.py`、内置 codebuddy / copilot / doubao 清单与
  `core/execution.py::unwrap_cli_output` 重写；多路并发/事件级判活/SSE 聚合/
  执行器空闲看门狗/能力探活冷却（`runtime/capability_host.py`）。
- 三轴状态合法性矩阵（F2 / ADR-0009）：`contracts/unit.py::validate_state()`、
  `LEGAL_STATES`（216→74）、`audit_unit_states()`、`QuadUnit.state_violations()`；
  全枚举单测 `tests/unit/test_quad_unit.py::StateMatrixTests`。
- `gateways/message/hermes_compat.py`：无 Hermes `agent_communication` 时
  tell/room/agents/inbox 回退本地消息队列（stderr 明示降级）。
- ADR-0009（状态矩阵，Accepted）、ADR-0010（冻结区分层方案，Proposed 待拍板）。
- `tests/_fixtures.py::write_fake_cli` / `isolated_agents_config`。

### Fixed
- C1 驳回反馈丢 checker `suggestions`（planner 只能对着症状猜）→ `_reject()` 拼入建议；
  `_micro_planning` 提示单 task 必须 `parallel_enabled:false` 等自洽约束。
- `flow/plan_check.py` 误杀：`printf … | cmp -s` 按管道末段退出码归属；
  `python -c` 代码花括号不算占位符；`self.assertXxx()/self.fail()` 算可失败。
- 壳 CLI 控制面 `_run_json` 重问 2→3 次（第 3 次最短 JSON-only 纠偏），
  针对 copilot 等 thinking CLI 偶发整段散文非 JSON 导致 checker 反复 infra。
- `runtime/liveness.py::pid_alive` 无 `/proc` 的 POSIX（macOS）退回 `os.kill(pid, 0)`
  （此前恒 False → SIGTERM 后不升级 SIGKILL、`wait_session` 干等 15s）（冻结区，需人审）。
- `runtime/capability_host.py::_cli_probe` 支持含空格的解释器路径（`shlex.split`）。
- `scripts/checkpoint.py` 目录不存在不抛异常；`scripts/recover.py` 外部壳后端不要求 Hermes 运行时；
  `scripts/canary.py` 平台/外部依赖缺失如实「跳过」并单列计数（6/8 + 2 跳过）。
- macOS 测试卫生：shebang 假 CLI→`/bin/sh` 包装、路径 `shlex.quote`、
  `config/agents.json` 隔离、跨进程租约目录隔离、子进程 SIGKILL 兜底；`run-local` 带本地配置 313/0/40。
- `flow/delivery_standard.py::render_result_md` 终态（`closed/failed/quarantined`）空 `closed_reason`
  时按 `outcome` 显示，不再把已结束任务误写成“尚未结束”。
- `bin/agent-stack doctor` 的 `unit.*` 自检改走 `limits.unit_panel_problems()`，动态预算下
  `max_total_units=0` 不再误红，并补 `cutover`/`wave_size`/`adapt_promotion` 同源校验。
- 控制台诊断 verdict 前置、未知值不伪装为正常，驱动内置清单文案取消硬编码数量（`c386a8c`）。

### 第二轮 — 深度合并 / 收尾 / 发布（2026-12-27 晚）

**Added**
- F4 失败→动作单一策略：`gateways/model/resilience.decide()` 新增 `retry_wait_s`/`wait_base_s`/`wait_cap_s`/`jitter`
  （注入等待原样采用、预算 `budget < wait` → SURFACE）；`session._rate_retry`、`drivers/api_agent` 瞬态分支、
  `policy._fast_429`（认 `AGENT_STACK_SUPPLY_POOL`）三处对齐同一策略；`src` 内除 `resilience.py` 自身外再无
  `backoff_s(` 直调（冻结 `895f58b`，测试/文档 `f762cab`）。
- B7 legacy/swarm 隔离：`apps/swarm_views.py`/`swarm_doctor.py` 迁入 `apps/swarm/{views,doctor}.py`，旧路径保留
  模块别名薄壳（`SV is V`、`SD is D`）；`scripts/arch-map.py` 新增隔离面判据
  （`SWARM_SCRIPTS_ALLOWED` / `SWARM_SHIM_MODULES` / `RETIRED_LEGACY_MODULES`）+ `tests/test-architecture.py` A16b
  正负向（`22a9c56`/`2e36437`）。
- B8 外部 API schema 版本：`gateways/external/api.py::SCHEMA_VERSION = 1` + `stamp_schema()`，网关 `_send` 唯一
  出口盖章（含错误响应与 POST 回执）；`tests/fixtures/external_api_schema.json` 10 路由字段快照 +
  `test_agent_gateway.py` 漂移/版本断言（`AGENT_STACK_UPDATE_SCHEMA_SNAPSHOT=1` 刷新；`de21732`/`85ed0e0`）。
- F3 统一事件信封（低风险阶段 1）：`store/event_envelope.py`——`schema_version/seq/ts/topic/unit/kind/actor/from/to/
  refs/outcome/reason_code/payload(+partial)`；`store/topic.py`/`store/quad.py::append_event` 在 legacy 行后双写
  sidecar `events.envelope.jsonl`（失败被兜住只留痕，不影响 legacy）；只读投影 `read_events()`（envelope→legacy
  回退 partial + seq 补号→missing 空投影）与 `diagnose()`（lag/in_sync/seq_ok）；`tests/unit/test_event_envelope.py`
  （`04070f4`/`648509a`；ADR-0007）。
- F1 `quad_runner` 小步拆分（阶段 1 两刀，逐字搬出 + 头部 re-export，行为等价）：`flow/quad_verify_view.py`
  （`_cap/_stage_view/_verify_output/_task_diff_text/_phase2_verify`，5747→5633 行）、`flow/quad_human_text.py`
  （`_HUMAN_*`、`_human_key_scope/_human_scopes_for_surface/_human_text/_governance_text`，→5537 行）
  （`9f5d7d7`/`6dc59d1`；ADR-0008）。
- 壳 CLI 散文非 JSON 最后兜底：`agents/shell_backend.py` `llm_complete` 三次仍 None → 网关 `LLM.complete_json`
  并在结果留 `shell_cli_fallback{role,error}`；`gate_judge` → 控制面 `GATE.judge` 并标
  `auditor_route="shell-cli-fallback-gateway"`（不假绿；`test_agent_shell.py::test_shell_backend_prose_fallback`）。
- 看板后台启停：`scripts/dashboard-serve.sh`（start/stop/status/restart/logs；pidfile+日志+`/api/state` 健康探测；
  端口已有服务只报告不覆盖；macOS 无 systemd 可用）+ `dashboard/README.md` 服务方式 + `docs/ENTRYPOINTS.md` 登记。
- 文档：`analysis/集成一致性审查-2026-12-27.md`、`analysis/最终收尾与发布报告-2026-12-27.md`；
  `docs/adr/0006-modular-monolith-single-driver.md`（Accepted）、`0007-unified-event-envelope.md`（Proposed，阶段 1
  已落地）、`0008-quad-kernel-subdomain-split.md`（Proposed，阶段 1 已落地）；`docs/ARCHITECTURE-MAP.md` 登记
  `store/event_envelope.py`、`flow/quad_verify_view.py`、`flow/quad_human_text.py`；`docs/EXTERNAL-HERMES-GUIDE.md`
  增「响应信封与版本（schema_version）」；`docs/ARCHITECTURE_ZH.md` §14.1 单测清单 273→274。

**Fixed**
- 集成一致性审查（A/B/C/D 线，报告见 `analysis/集成一致性审查-2026-12-27.md`）全部修复：
  `supply_pool.report()` 落盘受 `persist:false` 约束（此前只挡加载）；`policy._fast_429()` 认
  `AGENT_STACK_SUPPLY_POOL` env（此前 env 单开池会「会话跳过重试、账本仍 15–120s 冷却」分裂）；`resilience.decide`
  docstring 注明 `retry_wait_s` 不封顶（调用方 session 封顶 180s）；删 `prior.py` 死分支；
  `core/execution._first_dig` 空白串视为未命中；`console.js::renderHero` 增 `dgUnknown`/`servicesUnknown`
  两个 warn 分支（服务不可用+诊断拉取失败窄条件下不再显绿）；SUPPLY 文档「105 项」→「116 项（2026-12-27 实测）」、
  §5.5 开关口径与 persist 语义改写；TESTING-INVENTORY 补 `test_config_cli_upgrade.py`。
- `scripts/agent-bridge.py`：未装 Hermes `agent_communication` 时回退 `gateways/message/hermes_compat.py` 本地队列
  （`_COMM_BACKEND=local-queue`，离线 send/receive 往返实测）；`_reply` 的房间 `broadcast` 保持**运行期解析**
  （修回 `test-bridge-budget.py` 67/0；`cb8394b`）。`scripts/daily_review.py` 同款回退。
- `scripts/dashboard-serve.sh`：`$var` 紧跟全角字符在 `set -u` 下 unbound（`${LOG}` 等全部加花括号）。
- 收编并行会话未提交改动：`DESIGN-PREVIEW.html`/`DESIGN-SPEC.md`（v7 预览/规格，已脱敏为 `~`，`96f860e`）。
- `tests/test-architecture.py`：A11 v3 分层在 F3 首版把 `event_envelope` 放 `ops/` 时抓到 `store→ops` 向上依赖，
  改住 `store/event_envelope.py` 后通过（45/0）。

**验证（2026-12-27 第二轮，带本机 `config/agents.json`）**：`tests/run-local.py` **314 通过 / 0 失败 / 40 跳过
（EXIT=0）**；整仓副本删 `config/agents.json` 对照 **314/0/40**；lint 376 文件✓、docscheck✓、arch-map --check
0 失败、test-architecture 45/0、entrypoint-check✓、privacy-scan 0 命中、`./bin/agent-stack doctor --quick` rc=0。

## [6.85.0] — 2026-12-25（Swarm 全量纳入，integrate/swarm-full，已合入 main `7712854`）

按能力上限最高原则，在七线整合 v6.84.0（`2035948`，已合入
main）之上全量纳入 Swarm 批次 13–70（merge `3f576f2`，
152 文件 +51159/−365）与可靠性 attempt 账本缓存修复
（`b5c7ed2`）。冲突取更先进实现机制合并；Swarm 功能零排除
（新增 167 文件全在，唯一删除 `scripts/build_graph.py`
为 main 侧已删死代码），证据见 docs/STATUS_ZH.md §6.1。

- 工具执行前审批（api_agent + MCP CLI 双接线、声明式策略
  config/tool-approval.json、decision gate 裁决，默认关；
  Hermes/CLI 内部原生工具无拦截点边界明说）。
- A2A 全面：client 拉卡/send/get、SSE stream、push 双向、
  OAuth2 client-credentials、agent card securitySchemes、
  远端委派编排（结果过 C2/E1 checker 不直信，默认关）。
- 多触发源 intake：GitHub/Slack/Linear 签名变体与 payload
  归一化、事件开关、受理账本 + 轮转；无配置零行为变化。
- decision gate 深化：无主 gate 拒绝、hold 永不自动放行、
  安全点真挡派发、Orca 建 gate/回推、账本轮转墓碑。
- 通信矩阵主体扩展 + 拒绝真账本 + 拒绝趋势告警判定。
- guardrail 裁决闭环：144 条校准语料、旁路裁决账本、
  批量 dry-run/单锁审计（预筛非安全边界）。
- 四本账共用 ledger_rotation；Swarm 控制台十五面移植到
  console html/css/js 拆分结构 + swarm doctor 自检
  （历史/趋势/告警/导出，薄脚本入口，冻结区未动）。
- Orca 只读查询面与版本 pin/漂移警告；OTel metrics 与
  span 生产面；session 三上限 + vacuum opt-in；拓扑
  投影校验。核心运行时仍零第三方依赖，新开关默认关。
- attempt 账本读缓存消除 O(n²) 重读（Windows CI 超时
  根因），增回归断言。
- 验证：五闸门全绿（lint 347 文件/docscheck/privacy
  824 文件/arch-map 0 失败/architecture 40/40）；本地
  全量 run-local 320 通过 / 4 失败 / 11 跳过（3 为 bwrap
  环境基线，1 为 test_autonomy 测试隔离真红已修复
  定向复绿，根因见 STATUS §7）；干净克隆端到端
  （Q1 fake 双臂 capability_claim=false、needs-human
  空、sandbox argv 最小可见、dashboard /console 与
  Swarm 页 200、账本种账一致性）通过。三平台 CI 待
  push 后核实，未证明项见 STATUS §8。

## [6.84.0] — 2026-12-22（七线整合，integrate/seven-lines，已合入 main `2035948`）

七条线依次整合完成：#8 一致性/试点准备、#10 能力上限、
#6 可移植生态、#9 swarm/orca 复用、#7 自进化、#4 产品 UX、
#5 可靠性/安全（head `cc5aa60` 三平台 CI 绿后合入）。整合裁决：结算语义合一（Meter 一套，未知用量按
预留估算收费+usage_known 标注）；calibration 留一套（自进化调阈
核心+capability 成本护栏/对账汇总）；双裁判二选一（capability
规模触发 final_review panel 为主，swarm checker_panel 为 opt-in
拓扑，互斥）；capability_claim 单一源（equal_budget_audit 严格
口径：live+同预算+隐藏齐全+用量已知+模型一致+题数≥10）。

### 可靠性与安全线（feat/reliability-security，PR #5）

- 沙箱 env 默认拒绝（`--clearenv`+白名单+显式声明）、命名路径
  canonicalize 拒 symlink→根/HOME/密钥分区、pydeps 按 topic 隔离
  （共享可写缓存是跨 topic 投毒面）；ApiAgent/MCP 无沙箱默认拒绝
  执行，opt-in 裸跑落事件，AST 求值不单独构成裸跑授权。
- 状态 fail-closed：坏账 `CorruptStoreError`+隔离副本不静默覆盖、
  intake 原子受理（候选锁+journal+幂等键，外部入口同口径）、
  outbox 审批单向状态机+过期+`decided_by`、坏包拒绝放行。
- 预算预留租约（id/owner/TTL 回收、幂等结算、全局日账熔断）与
  Meter 实测结算合一：实测为准、result 补未知、双无回报按预留
  估算收费标 `usage_known=False`，绝不记 0 冒充免费。
- 哈希链审计先行落账、attempt 账本身份/幂等/轮转、计数器双写
  （counters.json 持久化+事件文件跨进程，合并取大防双计）、
  宿主 git 全仓硬化（`ports/gitcmd.py`）、config 坏配置抛
  `ConfigError`、控制台审计身份服务端定（`dashboard-token`，
  payload author 只作备注，submit origin 固定 human）。
- 整合裁决：serde 记录校验与严格读叠加（触写补标记、无变化
  不 churn）；`CorruptStoreError` 双继承 SerdeError+RuntimeError；
  MCP 沙箱字段只属 stdio、HTTP 声明即报错，`allowed_tools`
  两传输生效；delivery 坏行隔离+墓碑、终态/unknown 不复活。
  专题见 docs/RELIABILITY_SECURITY_ZH.md。

### 可移植与生态接入（feat/portability-ecosystem）

- per-Unit CLI 混用真接线：CLI agent manifest（内置清单 + `config/agents.d/` 用户文件 + 驱动条目覆盖），claude/codex 等各走各的 argv 模板，不再塌陷成全局 Hermes 引擎；本机已发现 agent 零配置可被 Unit 指定；`registry.route()` 进控制面，fallback 显式降级进转录，无 fallback fail-closed。非 Hermes 本机 CLI 不占模型租约、仍套沙箱。
- 一键 bootstrap（`scripts/bootstrap.py`）：能力矩阵探测 → 生成 agents.json（不覆盖）→ secrets.env 只增不删；新用户不再以 Hermes/systemd 为前置。discovery 扩为平台/agent/网关/MCP/配置能力矩阵（--json/--probe）。
- 供给口径统一：网关预设带统一 key_env（magpie=`MAGPIE_KEY`），probe 带鉴权且不回显密钥，/models 元数据保留（缺失标 unknown），预设可生成 provider/driver 条目；样例配置 `opts.mcp` 误放与密钥名不一致修复，config validate 新增未知字段等警告。
- 厂商更新免疫：ApiAgent 参数协商（temperature/tools 摘除、max_tokens→max_completion_tokens，结论缓存）、原生 tool_calls 优先+文本协议降级、分段 content 拼接、completion id 不再当续跑锚。
- MCP 生态：server 子进程 env 白名单（宿主密钥不全继承，`${VAR}` 显式引用）、协议版本协商、工具提示注入参数 schema、发现缓存键含声明哈希。
- 远程 MCP：Streamable HTTP 传输（JSON/SSE 双响应、session id 回带、headers `${VAR}` 显式引用、坏声明 fail-closed），与 stdio 同口径错误分类；工具面零改动可用。
- 分发形态：pip/pipx 可装（data-files 带 config/roles/dashboard 出厂资源 34 项、MANIFEST.in、entry point `agent-stack-bootstrap`）；包形态 bootstrap 物化资源到用户配置目录只补缺失。flow 推进器未入包，包形态还不能直接跑任务（如实标注）。
- 配置 schema 版本与迁移：agents.json 带 `schema_version`（当前 1，bootstrap 生成即写）；无版本旧格式兼容，未来版本运行时 fail-closed 拒绝猜测；`bootstrap --upgrade` 迁移现有配置（补版本、MAGPIE_API_KEY→MAGPIE_KEY、opts.mcp 上提，先备份、幂等）；config validate 报告版本状态（缺失警告、未来版本报错）。
- .mcp.json 生态导入：`bootstrap --import-mcp <path>` 合并 stdio/HTTP server 声明，一律 disabled 待人工启用，同名跳过不覆盖，明文密钥警告点名不报值，agents.json 不存在时先生成再合并，--check 只预演。
- 供给定义收口：api 驱动条目支持 `provider` 引用预设（magpie/litellm/ollama/openrouter），endpoint/api_key_env 运行时从预设补、显式字段优先、未知 provider fail-closed；bootstrap 生成的网关驱动改 provider 形态不再硬编码 endpoint；api/http 驱动密钥与主路同源（环境 → secrets.env → stack.env，此前只读环境变量）；空 model 不发请求，错误给出可选模型获取方式。
- 真机冒烟工具：`discovery --smoke`（bootstrap `--smoke` 转发）opt-in 留证——已发现 CLI agent 用 manifest 模板跑最小提示（临时空目录、超时杀进程组、不重试）、活网关最小 chat、已启用 MCP 数工具，结果进矩阵 smoke 分区，`--smoke-out` 存无密钥/无完整输出的留证 JSON；默认绝不跑（费 token/起进程），未开启如实标 skipped。
- 真 MCP server 实连留证：官方 @modelcontextprotocol/server-filesystem（npx）discover 18 工具 + list_directory 调用成功；实连暴露 env 白名单剥掉代理变量会让生态 server 在代理后全灭，白名单补 HTTP(S)_PROXY/CA 等出网必需项。
- 设备迁移：`bootstrap --export/--import` 单文件迁移包（export_version=1）——agents.json + agents.d/ + secrets 键名清单 + 能力摘要；密钥值绝不导出（明文密钥字段抹掉点名）、路径脱敏；导入冲突跳过不覆盖（--force 先备份）、secrets 只补空键、导入后能力对比缺失点名给 fallback 建议；未来版本 fail-closed。不含 topics/life 数据。
- 未证明：内置 CLI 模板未逐家真机验证（codex 模板已真机启动、后端在此 VM 超时）；真网关实连待真机冒烟。

### 产品与交互线（feat/product-ux）

- 任务驾驶舱：新增 `apps/cockpit.py` TaskCockpit v1 统一人读投影
  （在干什么/卡在哪/花多少/还差什么/需要你什么），CLI
  `flow.py cockpit/watch` 与 dashboard `/api/console/cockpit` 同源；
  needs-human 翻译成决策卡（选项/后果/不决定的默认结果）。
- 人话控制：`flow.py pause/resume/steer` 只报任务名，内部
  unit/pause_id/epoch 系统自解；改目标走 `pause --instruction`。
- 错误契约：`apps/user_error.py`，用户可见错误必须带下一步命令。
- 上手：`flow.py setup` 阻塞项快速体检，结论先行只给一条下一步；
  README 快速开始改为先 setup 再提交，八个动词为人的入口。
- 验收：`flow.py accept/reject`，打回立链接原交付的返工任务，收据落账。
- 驾驶舱页面 `/cockpit`：待我决定队列 + 任务卡 + 同源动作白名单。
- 修订：`flow.py amend` 版本化任务书账本，改目标/加约束暂停重规划。
- 结构化决策：`flow.py ask` + decision schema，驾驶舱优先结构化字段。
- 上手向导：`flow.py setup --init` 安全落盘最小配置（不覆盖、不碰密钥）。
- 文档：新增 `docs/PRODUCT_UX_ZH.md` 契约与未完成项。

## [6.80.1] — 2026-12-21

真实运行（免费模型经本机网关跑一个完整外部项目）后暴露并修复的主线问题：

### Fixed
- `agents/drivers`：`config/agents.json` 路径从 `src/config/` 修正到仓库根 `config/`（少算一层 `parents`），可移植驱动配置真正生效。
- `flow/quad_decomposition`：规划/复规划 `max_tokens` 4096 → 16384；推理模型的 reasoning tokens 也计入该上限，4096 会在真实规划提示词下耗尽额度返回空内容。
- `ops/checker`：闸门 judge `max_tokens` 1200 → 8192；C1 计划闸门与 planner 契约对齐（explorer 的 `verify_commands` 可为空，用 rubric + 可检查交付物验收）。
- `flow/quad_runner`：Micro-Planner 提示词补齐 `unknowns.area` 词表与 task `kind` 约束，减少模型猜词导致的确定性打回。
- `flow/unit_tasks`：`normalize_plan` 保留五要素字段（`edge_cases`/`human_decisions`/`docs_impact`/`cleanup`/`ui_impact`/`shared_context`），并把列表字段规整为字符串列表，修复补充检查项永远误报“没写”。
- `agents/drivers/api_agent`：上游偶发空回复（`content=null`，推理模型只吐 reasoning）时同一步最多重试 3 次，不再整轮判死并丢弃已完成的工具成果；Windows 无 bwrap 时 `run_command` 增加保守命令白名单（只放行工作区内只读检查/测试类命令）。
- `apps/console` + `dashboard/console.html`：控制台“待你处理”接入 `flow.human_actions` 的稳定编号与 `resolve`/`snooze`/`retry` 动作（与 CLI 同源；保留旧 sig 入口兼容）。
- `flow/intake`：清理 legacy 引擎删除后不可达的 `retry` 旧逻辑，保留统一 fail-closed 拒绝闸。
- `tests`：隔离仓库级 `config/agents.json` 对单测的影响；新增配置路径、空回复重试、Windows 命令护栏、五要素字段保留、控制台 `nh_do` 回归用例。
- 文档：为 6.62.0 / 6.53.x 历史文档加“历史快照”提示；修正 `BEGINNER_GUIDE_ZH.md` 的 legacy 描述与 `STATUS_ZH.md` 的脚本数量。

## [6.80.0] — 2026-12-20

- 人工干预闭环：needs-human 带稳定编号的一键动作（resolve/snooze/retry/recover），隔离区一键恢复不用内部参数，全部动作审计落账，控制台与 CLI 同源。
- 结构化观测地基：JSON 事件日志（脱敏、永不抛、失败可见）+ Prometheus 指标导出，阶段转移/判定/隔离/intake/autonomy 接线。
- strict agent 沙箱改默认拒绝最小可见：Quad 会话不再全盘只读，只挂系统必需路径、Python 前缀、agent 二进制工具链闭包（符号链接目标/venv 根/shebang 解释器）、显式只读路径与 profile 分区；闭包不可用时明确降级事件（note + `sandbox.strict.degraded`），绝不静默回退全盘。
- 文档：PR #2 合并材料 `docs/PR2_SUMMARY_ZH.md`；README 中英文同步 v6.75–v6.80。

## [6.79.0] — 2026-12-19

- 自主双角色按定义重构：探索者向外（GitHub/arXiv/文档三源研究管线、adopt/adapt/reject 结构化提议、无来源拒绝入库、无网明确降级），管理者向内（attempt 账本/失败模式/checker 分歧/停滞/代码规模指标提议）；节奏与配额分离，提议统一队列去重经审查后 Quad 落地。探索者深度对比接模型 analyzer（防伪造来源，确定性评估降级）。
- MCP 工具面注入：发现的工具进 api_agent 工具表与 CLI agent 提示清单，调用经控制面审计落账。
- 校准有界自动调阈：样本门槛+信号阈+双封顶+留痕+可回滚，委派与调度真读校准值。
- 产品面：install 自治改 opt-in、路径全部推导删硬编码、`config validate/show`。

## [6.78.0] — 2026-12-19

- 删除设计冲突旧件不修：omniroute-shim、个人残留、legacy unit 引擎与孤儿模块、经典 pipeline（净删约 1.5 万行），Quad 成为唯一引擎，legacy topic 明确拒绝不假装；自治落地改走 Quad intake。
- 复用成熟协议：OTel gen_ai span 导出、agent/gateway 发现（registry + magpie/LiteLLM probe）、MCP stdio JSON-RPC client。
- 权责与可控：checker 跨家族独立默认要求（单家族降级提阈）、evidence coverage 降级、verify/非 strict 沙箱默认拒绝最小可见、token/wall 硬预算闸（并行预留、超限 fail-closed）、exec 资源限额与 ApiAgent 命令拒绝。
- 首次使用闭环：submit 输出推进路径，后端缺失明确报错不伪造 running；Q1 同预算基准臂可跑（fake executor，capability_claim=false，真实 pilot 未跑）。

## [6.77.0] — 2026-12-19

- 企业级硬化第一批（代码级审计驱动）：每 Unit agent 路由接进派发主路径；反馈学习环接线（停滞评估+校准 advisory 落事件）；checker 低置信度 pass 降返工；终态结构字段封锁；坏 unit.json 隔离不砖全树；Unit 状态枚举/类型校验+未知字段前向保留；事件账加锁；入口脚本执行位；omniroute-shim 改回环绑定。

## [6.76.0] — 2026-12-18

- 便携插件架构（docs/PORTABLE_PLUGIN_ZH.md）：agent 注册表按 PATH 发现本机 claude/codex/hermes 等、每 Unit spec.agent 路由（Unit>角色>默认，降级显式标记）、外部模型供应聚合适配 magpie/LiteLLM/任意 OpenAI 兼容端点（只认协议不存密钥）。任意设备、任意 agent/API、厂商升级不锁死。

## [6.75.0] — 2026-12-18

- 复用外部优点（见 docs/EXTERNAL_REUSE_ZH.md）：Magentic-One 进展账本停滞评估、AI Scientist 提议新颖性去重（manager/explorer 共用）、ROMA/WriteHERE 认知类型标注进 Unit spec。
- 文档：外部对照分析——本系统缺点排序、他人优点与复用/不复用决策、护城河与下一步。

## [6.74.0] — 2026-12-18

- 核心：调度连续补位（任一 Unit 完成立即补入下一个 ready 并重读复核，fatal 信号停补），替代波次屏障。
- 文档：README 中英文重写——设计哲学、核心机制、安全边界、v6.65–v6.74 变更与诚实边界完整说明。

## [6.73.1] — 2026-12-18

- 修复：脱敏测试的假密钥改为动态构造，不再触发 privacy scan。

## [6.73.0] — 2026-12-18

- 全系统：转录落盘脱敏（api_key/token/password/Bearer/私钥形态不进账本，prompt/output/conversation/error 全覆盖）。
- 全系统：attempt ledger 跨进程文件锁防并发丢行；新增校准消费者 `recommend()`（成功率+单位成功成本，样本不足不下结论）。

## [6.72.0] — 2026-12-18

- 全系统：验证/假设命令沙箱默认无网络（`--unshare-net`，先探测内核支持，嵌套环境不支持时显式不加而非全线失败）；确需网络显式 `allow_network=True`。Agent 会话保留网络（模型 API）。
- 全系统：typed port 指纹变化使旧 READY 失效——重发布形状变化时版本递增并记 supersedes，消费者可声明 `expected_port_sha256`，形状不对不再假兼容；同形状重发布保持版本。

## [6.71.0] — 2026-12-18

- 核心：规划调查回路。Micro/Macro Planner 不再是一次性 JSON：证据不足时可先输出 `investigate` 请求，控制面回读工作区内有界只读摘录/搜索命中（敏感路径与逃逸拒绝、总量封顶、最多 2 轮），再基于证据正式分解。
- 核心：调度价值+老化评分（下游解锁×10 + 阶段 + 深度 − 等待老化），低扇出 Unit 不再无限饥饿。
- 核心：预算软上限降级动作落地——根子树超 85% 后并行 wave 压到 1 串行收敛，保留整合/终审预算，并记 degradation 事件。

## [6.70.2] — 2026-12-18

- CI 修复续：architecture legacy import 棘轮路径改 as_posix 归一化（Windows 反斜杠导致误报扩散）。

## [6.70.1] — 2026-12-18

- CI 修复续：hardening 测试改从 `flow/quad_bench.py` 加载（Ubuntu CI 唯一失败项）；`scripts/quad-bench.py` 转发导出公共函数保持兼容。

## [6.70.0] — 2026-12-18

- CI 修复：终态守卫收窄为只拦 schedule_state=ready 改活（兼容终态清理/legacy journal 自愈）；outbox claim 恢复人工重投语义（自动调度由 due() 尊重退避）；quad-bench 实现迁入 `flow/quad_bench.py`，scripts 只留薄入口（layering 闸门）；bench 测试与 pilot 验收改跨平台 Python 命令（Windows 可跑）。

## [6.69.0] — 2026-12-18

- 可靠性守卫：outbox claim 尊重退避、空 token 不能清他人租约、已投递回执不能打成 dead；终态 Unit 不可经 update 改活（retire+superseded 例外）。
- Legacy drain 观测：`scripts/legacy-drain.py` 统计活跃 legacy topic，给出删除就绪判据（只观测不迁移）。
- 入口清单 `docs/ENTRYPOINTS.md` + `scripts/entrypoint-check.py` 校验；模型生成数据 `config/model-provenance.json` 哈希清单与 drift 检查。

## [6.68.0] — 2026-12-18

- Attempt 策略阶梯：缺陷指纹归一化计数，首次保留会话、第二次强制新会话并换策略、第三次禁止原样重试（委派/重规划/降级）。
- 安全：transcript capture 拒绝敏感路径（.ssh/.aws/.env/密钥文件等）且副本 0600；dashboard Sec-Fetch 跨站拒绝、cookie SameSite=Strict。
- 基准真实 adapter：`quad-bench.py --mode command --adapter-cmd` 隔离工作区运行、隐藏验收后置、未知 tokens 记 null；附 12 任务 pilot manifest（harness 校准用，不代表能力结论）。

## [6.67.0] — 2026-12-18

- 子树预算信封：`budget_share` 沿路径相乘下沉为 calls/tokens/时长配额，per-Unit 用量记账，达 85% 软上限禁止新动态委派并提示收敛，父级整合/验证保留 15%；macro 拆分同步校验份额合计。
- 规划证据包：Micro/Macro/replan 规划器获得确定性工作区索引、测试清单、兄弟 spec/handoff 与失败史（有界、带哈希、不读文件体）。
- 合并复验：隔离分支合入主线后在新主线上重跑 verify，失败退回合并前 HEAD；共享回退路径验红改动回滚不提交，隔离失败留痕。

## [6.66.0] — 2026-12-18

- 全仓硬化：verify 沙箱 `--clearenv` + `.git` 只读 bind + 扩大 secret 遮罩；冻结清单损坏 fail-closed、大小写不敏感匹配并补 sandbox/runtime/workspace/quad/store/gateway/dashboard 等自保面；源码树根路径回退，任意 clone 不再把冻结清单读成不存在。
- Gateway 增加 Host/Origin/Sec-Fetch 与 JSON Content-Type 校验，阻断回环 CSRF/DNS rebinding；治理 approve 缺省改为 False；动态委派 signals 必填、写集前缀重叠判定。
- Typed port v2：JSON schema 子集与 Python symbol/参数校验、producer_task 绑定、port 指纹与消费者期望版本；声明 typed interface 后 artifact 形状不对不能假 READY。
- 测量面：checker confidence/evidence_coverage/uncertainties 只记录不拦截；attempt ledger 记录 task/checker 成本与结果供校准；新增 `scripts/quad-bench.py` 同预算 Quad/single 基准骨架（隐藏验收、任务族、配对统计，fake harness 不冒充能力结论）。
- Tier3 archive 提示改绝对路径，审计不可写时显式 `audit_unavailable`；legacy import 与裸 `quad_step_v1` 架构棘轮；生成模型数据标记 linguist-generated。
- CI/run-local：环境白名单、临时 HOME/XDG/Git 配置、单文件超时；CI 最小权限、并发取消、Python 3.10/3.11/3.12 与闸门 always。容量测试夹具不再受宿主 MemAvailable 随机影响。
- 新增 `tests/unit/test_hardening_v266.py`（6 项负向/契约测试）。

## [6.65.0] — 2026-12-18

### 升级（自适应 Unit 树：从静态 WBS 到活树委派）

- **默认 solo、按收益拆分**：新增 `flow/quad_delegation.py` 委派经济学与
  子契约校验；只有并行、上下文隔离或风险隔离收益超过协调成本才拆，
  拒绝按角色拆分与父目标复述。执行期 lead executor 可用
  `DELEGATION_JSON` 动态追加子 Unit（允许单子节点、每波 ≤6、每 Unit
  ≤3 波），父级等待后恢复原任务整合；子预算份额合计 ≤0.85。
- **探索证据改变计划**：计划声明 `unknowns` 或 explorer 输出
  `PLAN_CHANGE:` 时，转执行前 confirm/revise executor；无未知时不付
  replan 固定税。direct 必须有可执行验收，rubric-only 升 standard；
  客观验收失败不再调用无权豁免的 checker；`NO_CHANGE` 合法。
- **typed spec/handoff**：`QuadUnit.spec/handoff` 保存工作契约与
  决策/假设/风险/未决问题/证据；assembler 结构化综合成为正式报告。
  继承上下文改为字段优先级与总预算有界装配。
- **失败局部化与验绿才合入**：隔离改动验收失败不进共享主线；子失败
  不熔断健康兄弟，父级以 `replaces_unit_id` 换策略重试并退役旧分支；
  未替代失败仍被 F1 拒绝。就绪队列按下游解锁/阶段/深度优先。
- **容量口径修复**：`session_budget` 与 `system_slots` 统一走
  `hardware_allowance_mb()`，消除低内存下准入矛盾。
- 版本 6.65.0；新增单测 `tests/unit/test_quad_delegation.py`（12 项）；
  深度审计见 `docs/UNIT_TREE_REDESIGN_ZH.md` 与 ADR-0005。

## [6.64.0] — 2026-12-17

### 升级（任务书 + 交付标准 + 结果卡：模糊高级目标 → 标准化交付）

- **任务书（Task Brief）**：提交目标时由确定性构建器把一句高级指令落成
  可验收合同（`brief.json` + `BRIEF.md`）：任务类型、交付物清单与逐项
  验收标准、显式约束、非目标、默认假设、不阻塞的待澄清问题（附默认答案）、
  质量 rubric 与 Definition of Done；外部 `delivery` 契约合并进交付物。
  同一目标得到同一份合同，不靠模型重写，避免验收标准随轮次漂移。
- **任务书进入主线**：C1 微观计划 / C4 宏观决策 / 任务执行提示词 / C3
  汇总 / F1 终审都携带同一份任务书并逐条对齐；`_canonical_report` 升级为
  标准四节（结论 / 交付物 / 验证 / 限制），限制必须诚实写明未产出项。
- **确定性交付标准评分卡**（`flow/delivery_standard.py`）：根 F1 前由控制面
  校验任务书完整、报告四节、聚合证据、产物 sha256 逐字节一致、运行级验收
  信号、Unit 树无失败成员；必需项未达标直接带结构化缺陷打回（不烧一次
  模型终审），评分卡写入 F1 材料/证据与 `delivery_scorecard.json`。
- **交付包与结果卡**：`~/deliverables/<topic>/` 新增 `RESULT.md`（结果卡：
  目标理解/产物/验证/评分卡/限制/下一步）、`BRIEF.md`、`scorecard.json`；
  `manifest.json` 带 brief/scorecard/result 字段；README 与控制台交付视图
  同步展示。
- **用户入口简化**：`agent-stack submit "目标"` 返回任务书摘要与下一步；
  新增 `agent-stack brief <topic>`（看系统如何理解目标）与
  `agent-stack result <topic> [--json]`（看最终交付结果卡）。
- 版本 6.64.0；新增单测 `tests/unit/test_task_brief_delivery.py`。

## [6.63.0] — 2026-12-17

### 修复（主干：暂停空转、退避死码、波次不确定性）

- **暂停容器不再把主循环钉在"忙"态**：`runner._route_container_phases`
  的控制面步进（`paused_controlled`）相位没变时不进 `out`、不盖
  `last_started_at`；`flow.py:_loop` 不再因暂停稳态每秒空转、`steps`
  虚增，空闲维护与睡眠节律恢复。
- **连续暂停退避接线**：新增 `intake.note_pause_cycle` /
  `clear_pause_cycles`；容器 `unit:error`、Quad 根预算/基建/步骤异常暂停、
  `budget.tick` 根及子容器暂停都记 `pause_cycles`，任何引擎一步 `advance`
  即清零——`resume_paused` 的 ×2 退避（封顶 16×）不再是死码。
- **`_project_topic` 暂停投影幂等**：字段一致且 `paused_at` 已打戳时不再
  重写 Topic（`updated_at` 不再每拍刷新）：`resume_paused` 逆序恢复与
  autonomy 空闲判定恢复正确。
- **Quad 并行波确定性**：波内首选结果与致命 kind（pause > budget >
  infra_pause > error_pause，再按 unit_id）不再依赖 `as_completed` 完成
  顺序。
- **`quad_runner.run_once` 不再空转**：STAY 且树/投影/用量指纹未变立即
  收手（暂停中、等子 Unit、容量闸暂缓不再空转 `max_steps` 次、反复写投影）。
- **忙时维护钩子真正被调用**：`runner.run_once` 在确实推进后调用
  `Context.maintenance`（异常吞掉留痕不阻推进）；`scripts/flow.py`
  `_busy_maintenance` 自带 300s 单调钟节流（`maint_last`），恢复 4h 忙时
  维护门槛。

## [6.62.0] — 2026-12-17

### 加固（深度审计批次：Quad 控制流、终态、交付与双入口）

- **Quad 控制异常不再被误判为基础设施故障**：规划/检查等 LLM 包装层把
  `QuadBudgetExceeded` / `QuadPauseRequested` 原样上抛，不再落到
  `QuadInfra` 计数/重试分支。
- **检查器裁决 CAS 合并**：`_check` 在 checker 返回后重载 Unit 再合并裁决
  （旧 rev 快照写回会覆盖并发人工介入/CAS 更新）；新增 `evidence`（进
  gate_prompt 不被 12000 字截断的验证证据节）与 `count_round` 参数。
- **F1 定向返工轮次账**：`TargetedReworkConflict` 强制拒绝走
  `_record_forced_reject` 且不烧 F1 轮次；返工账不可恢复时不再 STAY 死循环。
- **等待子节点/宏规划转换走 CAS**：先 `_ensure_running` 再
  `wait_for_children(expected_rev=...)`，不把并发暂停的根写回 running。
- **并行波中断不丢兄弟结果**：波内遇到预算超限/暂停先记账继续收完已完成
  兄弟并落盘，循环结束后再抛——预算恢复后不再整波重跑。
- **人工指令贯穿聚合/终审**：C3 聚合、F1 终审读取人工介入并按 scope 路由；
  暂停/恢复覆盖含终态后代的树；C1 微计划新增验收命令质量闸
  （`quad_decomposition.micro_problems`）。
- **交付收口 fail-closed**：`deliverables.collect` 失败不再复用陈旧 manifest；
  Quad 关单也收口内部主题交付包；`build_payload` 新增 `_identity()`，
  匿名请求不再继承同名具名请求的 `request_id`。
- **Quad 终态闸**：`_project_topic` 对终态 Topic 直接返回（手动终止不再被
  "复活"回 running）；`step` 对终态 Topic 返回 DONE 并把挂起人工介入以
  `quad:terminal` 拒绝；`run_once` 遇终态即停。
- **控制台 close 与管线收口同口径**：终止写 `terminal_outcome="cancelled"`
  （已是 failed 的保留 failed），事件 `topic.closed` 带 `outcome`，并立即
  `finalize_topic` 收口交付包与回执。
- **双入口同一受理闸**：`limits.intake_admission()` / `unit_budget()` 成为
  唯一出处；flow 入口与外部网关入口共用 `unit.intake_cutover` +
  `unit_gate_problems` + `max_depth` 闸；外部入口同样给新根 Container 盖
  预算戳、拒绝撞非外部来源的非容器旧账。
- **暂停语义**：新增 `PausedBy.unit:error`（进入冷却集）；`routable` 排除
  PAUSED；已暂停 Topic 不重写 `paused_at_phase/paused_by`；同一目标重提
  不修改 RUNNING/CLOSED Topic 与交付账。
- **外部投影**：`status().inflight` 纳入 Quad 主题（带 `engine` 与
  `workstreams` 计数，网页进度条不再被跳过）。
- **CLI 与运维脚本**：`scripts/flow.py run` 认急停旗与单司机租约
  （`LOOPD.acquire`），legacy_classic 给显式退役说明而非 AttributeError；
  `recover.py`/`maintenance.py`/`health.py`/`queue-gc.py`/`agent-bridge.py`
  路径改由 `runtime.paths` / `queue_root()` 推导；`agent-gateway.py` 查询
  带上限、`system_status.py` 目录自建、控制台树视图空值防护。
- 测试：新增/扩展现有文件用例——`test_console_api.py`（134 项）、
  `test_external_intake.py`（125 项）、`test_loopd.py`（44 项）、
  `test_due_dispatch.py`（56 项）、`test_agent_gateway.py`（limit 夹紧
  与超大 limit 请求）、`test_quad_escalation.py` 等；每批均做修复前反向验证（临时还原改动 →
  新断言失败 → 还原通过），本机全量 `tests/run-local.py` 通过 140 / 失败 0 /
  跳过 41（Windows；Linux/Pi 未在本机复验）。

## [6.61.0] — 2026-12-12

### 新增（全系统诊断与深度追踪）

- 控制台新增「诊断」页（06）：总判定四态（ok/warn/error/unknown）、资源与准入、
  九组检查项、每主题审计表与项目追踪。每项检查带 `evidence / paths / remedy /
  source`，**unknown 不再被写成正常**。
- 数据层 `apps/diagnostics.py`（只读）：推进器判定/租约/心跳/部署新鲜度、
  systemd 单元、账本可解析性与 `.tmp` 残留、依赖树（未知依赖/显式环/父等子
  隐式死锁/缺失父子/不可达 Unit）、转录坏行与覆盖、交付 manifest 的文件
  存在性/字节数/sha256、回执箱死信与积压、内存/CPU/磁盘/会话槽/API 压力、
  `limits.json` 可解析性。
- 每主题审计行带事件/转录坏行、Unit 相位分布、介入/升级/回执计数，以及在
  POSIX 下非阻塞试锁得到的**真实写者**（Windows 写 `null`，不猜）。
- 深度追踪：`GET /api/console/trace?name=` 把主题事件、`nodes/*/events.jsonl`、
  会话槽、人工介入、转录与外部回执按时间合并；没有时间戳的行不输出。
- `capacity.admission_snapshot()` 摊开"现在为什么只开了 N 路"：活跃/槽总量/
  等待者/设计上限/实测会话占用/硬件额度/API 压力。
- `/api/metrics` 增加体检与准入指标（30 秒缓存），供外部监控直接采集。
- 扫描有预算：最多深扫 80 个最相关主题、每主题 600 Unit、事件尾部窗口
  2MB/2000 行；超出标 `partial/truncated`，不把抽样说成全量。
- 测试：新增 `tests/unit/test_diagnostics.py`（29 项），钉住四态/证据/remedy、
  坏账本与依赖环、交付哈希、追踪合并，以及"诊断前后目录集合相等"的只读约束。

### 优化（Unit 内外生命周期与调度闭环）

- **C1 规划看到真实现状**：Micro-Planner 的提示词附上项目工作区一层文件清单
  （有界 200 项），规划时能复用已有文件、避免把“改 README”规划成“新建 README”。
  规划器仍不持有工具，清单是事实材料，不是执行权限。
- **验收超时可声明**：C1 计划新增 `verify_timeout_s`（默认 120，允许 60..1200），
  `plan_verify_timeout` 统一归一化；长构建/全量回归不再被 120 秒误判为失败。
  每个 task 的验收命令都按计划声明的超时执行。
- **聚合去重与审计**：`_aggregating` 按路径去重 manifest（多个 task 写同一文件
  只登记一次）；`evidence.json` 增加 `task_runs` 摘要（状态/验收/提交/模型），
  C3/F1 与交付证据能直接追溯每个 task 的结局。
- **退役依赖 fail-closed**：调度器发现某 Unit 的 `depends_on` 里有退役 Unit，
  或父 Unit 的子节点里有退役 Unit，直接结构化失败并写
  `unit.dependency.retired` / `unit.child.retired`，不再无声阻塞等待。
- **F1 只审当前树**：根终审材料排除退役/被替代 Unit，避免对旧版本产物提缺陷；
  交付包收集仍按既有规则排除退役单元。
- **深树遍历**：`_preorder` 改为显式栈，树深由预算动态决定时不再撞 Python
  递归上限；保留 seen 防环。
- 测试：`test_quad_unit.py` 扩到 55 项，`test_quad_decomposition.py` 扩到 20 项，
  `test_unit_tasks.py` 增加 `verify_timeout_s` 归一化用例；新增聚合去重、
  F1 退役过滤、退役依赖/子节点调度失败、C1 工作区清单等用例。

## [6.60.0] — 2026-12-11

### 变更（会话占用只按实测，不再预设 320MB）

- **实测优先**：`admission.typical_mb()` 从真实会话子进程的 VmHWM 峰值
  （按角色 EMA）取最重角色作为单会话核算值；`capacity.session_cost()` 用它
  折算设计上限。`concurrency.session_mb` 默认改为 **0 = 按实测自动**，
  只有显式 >0 才人工覆盖；生产准入不再有 320MB 的默认值。
- **没有样本时先取样**：还没测到任何真实会话时只放 1 路，跑完拿到峰值后
  自动扩到“设计上限 ÷ 实测峰值”；不拿常量冒充实测。
- **并发会话的样本不串味**：`liveness` 增加线程本地 `last_rss_mb()`，
  `session.py` 读本线程的峰值；结束/超时/被杀都算样本，不再只在正常退出
  路径赋值。
- 面板/预设：`concurrency.session_mb` 默认 0（0 = 自动），三档预设同步为 0。
- 测试：`test_api_pressure` 增加实测折算、无样本取样、admission 聚合用例；
  `tests/test-capacity.py [I]` 改为显式夹具并覆盖“无样本只放 1 路”。

## [6.59.0] — 2026-12-11

### 变更（两层资源上限 + 会话级优先级）

- **设计上限与硬件额度分开**：`concurrency.system_budget_mb`（默认 4096MB）是
  系统自己愿意占的内存，与设备大小无关；`hardware_allowance_mb()` 读真实
  MemAvailable——设备比设计上限宽裕时按设计上限，设备更紧时只拿“可用内存 -
  300MB 保留线”的 75%，给 OS/其他程序留 25%（例如可用 2GB → 系统最多约
  1.3GB，而不是硬塞 4GB 把设备占满）。
- **最小占用单位是 agent 会话**：`concurrency.session_mb`（默认 320MB）把设计
  上限折成会话槽；Topic/Unit/task 只是“谁先拿到槽”的调度层级，不各自维护
  并发上限。读不到硬件内存（非 Linux）时不虚构硬件上限，按设计上限。
- **槽位优先级**：同 Unit 内并行 task（0）> 同 Topic 内并行 Unit（1）>
  不同 Topic（2）。`priority_scope` 在线程内声明层级，`acquire_session_slot`
  在槽位释放时按 (优先级, 排队序号) 发槽；低优先级仍可在余额里跑满，只在
  抢槽时让位。
- `concurrency.ceiling` 保留给经典调度器（`scheduler.py`）；Quad 引擎的会话
  总量由系统设计内存预算决定。
- 测试：`test_api_pressure` 增加两层上限与优先级发槽用例（38 项）；
  `tests/test-capacity.py [I]` 覆盖 10GB / 2GB / 250MB 三个硬件边界。

## [6.58.0] — 2026-12-11

### 加固（C1/C4 拆分契约的企业级健壮性）

- **输入归一化**：`normalize_plan` 拒绝非列表 `verify_commands`、非字符串依赖/
  命令/写集路径、非标量字段，单 Unit task 上限 32；`parallel`/`parallel_enabled`
  统一按 `_flag` 读取，`max_parallel` 统一由 `plan_parallelism` 归一化并夹到 1..8，
  不再出现字符串 "false" 被当成真、或非法并行度让执行器抛异常。
- **计划闭环**：每个 task 必须有非空 `write_set` 与 `deliverable`；explorer 的
  证据也必须落盘进 manifest，父级/交付包才能追溯到调研结论。
- **C4 树契约加固**：`tree_problems` 增加子单元重名（与已有 Unit ID 冲突）、
  未知/祖先依赖、自依赖、兄弟依赖环、字段长度、children/aspects 数量上限
  （12/24）检查；发现问题退回重规划，不再等到 `create_children` 硬失败。
- **损坏状态恢复**：落盘的 `phase1_plan.json` / `phase4_subdivision.json` 若损坏，
  不再被当成“无任务/不细分”静默跳过；新 schema 计划会带原因重写，C4 决策会
  删除重建。`create_children` 已提交但 `wait_for_children` 未落时，重入直接恢复
  等待，不会重新规划出一棵与已存在子树不一致的新树。
- **执行后再拆闸**：本 Unit 已进入 EXECUTING 后禁止新拆子 Unit（拆分必须在
  执行前决定），避免父级 executor 已完成、子交付却不再被整合的断链。
- **可观测性**：`tree_view` 暴露 `child_contract`（kind/deliverable/acceptance），
  新增 `unit.plan.corrupt`、`unit.decision.corrupt`、`unit.children.recovered`
  事件；结构拒绝先落 feedback 再记轮次，缩小崩溃窗口。
- **树深语义统一**：旧容器链 `_tree_depth_cap` 不再把 `max_depth=0` 用 `or 1`
  吃成 1 层；`test_depth_gate` 改为注入拍板值，并新增 0=动态口径用例。
- 测试：`test_quad_unit.py` 扩到 52 项，`test_quad_decomposition.py` 扩到 19 项，
  `test_unit_tasks.py` 增加非法命令/依赖/并行度/任务上限负向用例。

## [6.57.0] — 2026-12-11

### 新增（C1/C4 拆分契约：族内 task 分解 + 族间项目结构树）

- **C4 项目结构树契约**：Macro-Planner 细分时必须同时给出 `children`（WBS 工作包）
  与 `aspects`（项目解剖覆盖矩阵）。每个子单元写 `kind/deliverable/acceptance`；
  每个 aspect 必须落到 `covered_by_child / covered_by_parent / resolved /
  not_applicable` 之一并给 owner/evidence/理由。程序闸检查：子目标数量与去重、
  交付物不重叠、无孤儿分支、构建类树必须交代现状/环境/工具/参考项目与验证责任。
- **C1 族内分解契约**：Micro-Planner 先拆问题再拆 task；未知项（现状/环境/
  工具/参考项目/外部行为）必须映射到 explorer task；每个 executor 写 `purpose`
  与 `deliverable`；同一阶段内写集不相交、互不依赖的 task 若串行化必须写
  `serial_reason`，声明并行必须有真实可并行 task 与 `parallel_reason`。
- **拆错可迭代**：C4 结构不完整的拆分不再一次判死；先写 feedback 退回
  MACRO_PLANNING 重规划，回合耗尽才走 `subdivision_rejected` 升级。
- **子单元契约随树传递**：`kind/deliverable/acceptance` 写入子 Unit 的
  `inherit_context.child_contract`，子 Unit 的 C1 与 executor prompt 都可见。
- **树深口径对齐**：`config/limits.json` 的 `unit.max_depth` 回到 0（由预算与
  实际分解动态决定），与 6.56.0 的发布说明和文档一致；显式树深仍可用正数覆盖。
- 新模块 `flow/quad_decomposition.py`（纯函数），新增
  `tests/unit/test_quad_decomposition.py`；C1/C4 检查者问法补上未知项驱动、
  并行/串行理由、覆盖矩阵、项目解剖完整性等审查点。

### 变更（三层共用一个系统并发上限）

- **统一准入**：多 Topic、同 Topic 多 Unit、同 Unit 多 task 不再各自维护并发目标，
  全部问 `runtime/capacity.system_slots`。总量上限 = `concurrency.ceiling`
  （`config/limits.json`，面板可改）；当前活跃会话占满即不新增。
- **硬件触顶只维持不新增**：MemAvailable ≤ 300MB、API 观测饱和、CPU ≥ 90%
  （且已有活跃会话）时停止新增并行 agent，已有会话继续跑；只有零活跃时才允许
  起 1 路探活。一个会话结束就释放槽位，活跃数随之下降，硬件回落后才回填。
- **上限内尽量占满**：同 Topic 的 Unit 波次按“当前就绪 Unit 数”申请，Unit 内
  task 波次按计划声明与实际就绪数申请，最终都由系统余额收口；`unit.wave_size`
  只保留在兼容容器链，不再给 Quad 树另加一层小上限。
  `session_budget` / `acquire_session_slot` 是原子执行点，三层同时看到余额也
  不会超发。
- 测试：`test_api_pressure`、`test_route_parallel`、`test_quad_unit`、
  `test_quad_escalation`、`test-unit-gate`、`test_console_api`、`test_delivery_close`
  覆盖三层统一准入；`tests/test-capacity.py [H]` 覆盖上限占满/CPU/内存边界。

## [6.56.0] — 2026-12-11

### 变更（项目级隔离 + 关卡职责重构 + 动态预算）

- **项目级单工作区 + 写集并行**：Quad 不再给每个 Unit / task 建 worktree。一个 Topic
  只有一个 `<topics>/<topic>/workspace`；写会话按 `write_set` 加路径锁，**写集不相交的
  task/Unit 真正并行，相交的才排队**；聚合/证据读取用独占快照锁。不同 Topic 有独立
  工作区和锁目录，文件层互不影响。task 在锁内完成“读基线 → 会话 → 验收 → 提交”，
  只提交本 task 的写集；执行者自己 commit 的越界文件会被识别并撤回。
- **每层都探索 + 执行**：C1 强制每个 Unit 至少规划 1 个 explorer task 和 1 个有写集的
  executor task。父 Unit 在子 Unit 完成后进入自己的执行阶段，读取子交付并产出父级
  集成/交付文件，不再只有最底层子叶执行。父 Unit 的探索报告/文件指纹作为
  `parent_brief` 传给子 Unit，子 Unit 在自己的 C1/C2 里继续细化。
- **拆分契约 v2（`quad_decomposition`）**：C1 计划必须写 `purpose`（discover/
  environment/reference/design/build/verify/integrate/deliver）、executor 的
  `deliverable`；有新未知项时必须由 explorer 查明；声明并行要写 `parallel_reason`，
  无理由串行要写 `serial_reason`。C4 细分必须写 `children(kind/deliverable/acceptance)`
  与 `aspects` 覆盖矩阵（现状/环境/工具/参考/实现/验证/交付），避免“随便列几个 goal”。
- **关卡职责拆分**：C2 只判前期探索，没有探索任务就跳过；新增 **E1** 判执行产物；
  C4 改为普通宏观决策关（gate=`macro`），只判“继续拆 / 转执行 / 收尾”，不再承担终审；
  新增根节点 **F1** 交付前终审，全项目只跑一次。非根 Unit 的 checks 为
  C1/C2/E1/C3/C4，根 Unit 额外有 F1。
- **检查者家族隔离开关**：新增 `unit.require_independent_checker`，默认 **false**，
  暂不强制换模型家族；流程上仍由控制面独立调用 Checker，生产者不能给自己派审查。
  置 true 才恢复“生产者家族不得自审”，并保留 `exclude_family_extra` 全量排除。
- **动态 Unit 预算**：`unit.dynamic_budget=true` 时 `max_total_units=0` 由 Topic 的真实
  calls/tokens/时长推导（`6 calls / 40k tokens / 120s` 为最低 Unit 成本下界）；
  `unit.max_depth=0` 不设固定树深。拆分要求至少 2 个可独立交付、goal 互不重复的子目标，
  并检查剩余 Unit 预算；深度由实际分解和资源自然约束，不再用 `max_depth=2` 兜底。
- **可移植性修复**：`unit_aggregation._read` 在 Windows 上不再比较 `st_ctime_ns`
  （杀毒/索引器读文件会刷新它，导致 `export_changed_while_reading` 误报）；Linux 仍保留
  ctime 作为并发替换证据。

### 测试与文档

- `test_quad_unit.py` 扩到 44 项：新增共享工作区、写集不相交并行（Barrier 证明）、
  同一路径写串行、不同 Topic 锁互不阻塞、父 Unit 读取子交付并执行、`parent_brief`
  下发、C2/E1 分关、动态预算耗尽、深度 3（`max_depth=0`）、独立检查开关等用例。
- `test_quad_escalation.py` 同步新关卡与共享工作区，43 项全绿；`test_unit_tasks.py`
  补上“探索 + 执行双段”的计划契约；`tests/test-wbs-dimensions.py` 在 Linux/Pi 上
  验证 C1/C4 拆分契约（Windows 无 `fcntl` 时跳过）。
- 更新 AGENTS.md、ARCHITECTURE_ZH.md、ARCHITECTURE-MAP.md、BEGINNER_GUIDE_ZH.md、
  flow/README.md 与 config/limits.json；版本升到 6.56.0。

## [6.55.0] — 2026-12-11

### 新增（统一执行壳：系统不再直接使用 Hermes）

- **壳**（`agents/shell.py`）：系统只调用一个执行接口；默认壳是 CLI
  （Hermes / argv 模板，行为与旧版一致），壳内可换成 `http` / `mailbox`
  外部 agent，或 `api`（默认 agent 包住模型 API）。壳的选择结果写进日志与
  转录 `meta.shell / meta.backend`，所以壳里换成了谁对系统可见，但流程
  与角色层零改动。
- **默认 agent + API**（`agents/drivers/api_agent.py`）：只有 API、没有
  指定 agent 时使用。`tools` 显式开关：`none`（纯模型）/ `files`
  （读写/列目录，cwd 限界）/ `full`（再加 run_command）。工具循环有步数与
  时间预算，路径越界、HTTP 错误如实失败。
- **统一 HTTP 出口**（`agents/drivers/transport.py`）：http 与默认 agent
  共用 POST JSON、鉴权头、超时与响应体上限。

### 新增（agent 可插拔执行后端 + 系统自有转录）

- **驱动层**（`agents/drivers/`）：角色会话不再绑定 Hermes。`config/agents.json`
  可按角色选择 `cli`（默认，行为不变）/ `http`（任意端点，envelope 或
  OpenAI 兼容协议）/ `mailbox`（文件信箱，重 agent 可跑在另一台机器或容器）。
  未知驱动类型 fail-closed，不静默换人执行。契约见 `docs/AGENT-ADAPTER.md`。
- **系统自有转录**（`store/transcripts.py`）：每轮把提示词、输出、模型、
  用量、rc、错误与声明产物写进 `<topic>/transcripts/*.jsonl`；产物复制到
  `<topic>/captures/...` 并记 sha256。外部 agent 还可以交回完整
  `conversation`，系统以它作为该轮对话记录。Hermes 会话库读不到时，
  控制台会话页自动回退到这份转录。
- **HTTP 接口**（`scripts/agent-gateway.py`，:9300）：任何系统/agent 可提交
  目标、看状态与真实拓扑、读转录、取回执；默认只绑回环，配置 token 后强制
  校验。
- **系统外信箱助手**（`scripts/agent-inbox.py`）：外部 agent 用 `list / show /
  complete` 取任务、写结果；超时 rc=124、停止不伪装成功。
- **CLI 会话 id 抓取**：`config/runtime.json::session_id_regex` 让没有 Hermes
  state.db 的 CLI（claude/codex/自研）也能续会话；抓不到不伪造。

### 加固（接口与外部边界）

- Agent 网关：未配置 token 时只接受**直连回环**；带 `X-Forwarded-For` /
  `X-Real-IP` 的匿名请求一律拒绝（避免反代把无鉴权接口暴露出去）。
  访问日志把 `?t=`/`?token=` 脱敏。
- 外部信箱：任务 id 只允许单层安全文件名，拒绝 `..` 与斜杠，防止
  结果路径穿越；用量解析收口到 `drivers/base.usage_tokens` 一份实现。
- 会话层：外部驱动不再要求本机模型层可用；转录写盘失败会显式记日志。
- 回归守护：`tests/run-local.py` 在运行前后快照本机配置（`config/limits.json`、
  `runtime.json`、`agents.json`、`life.json`、`stack.env`）；测试若改写或新建
  这些文件，会恢复/删除并让回归变红，避免"测试夹具写进本机限额"导致下一次
  提交被配置闸拒绝。

### 修复（跨平台运行）

- `agents/session.py` 在非 Linux 平台改走可移植进程执行器（超时杀进程树，
  rc=124），不再依赖 `/proc`、inotify、pidfd 或 Hermes 的 state.db。
- 新增 `core/sandbox_policy.py`：`config/runtime.json::sandbox` 支持
  `auto/required/off`。Linux `auto` 仍 fail-closed 要求 bwrap；macOS / Windows
  显式降级并在日志与转录 `meta.sandbox` 留痕。`quad_runner` 与检查者会话
  统一走这份判定。
- `store/jsonio.py`：回执箱与外部信箱共用同一份原子 JSON 写入。

### 测试与文档

- 新增 `tests/unit/test_agent_drivers.py`、`test_agent_gateway.py`、
  `test_transcripts.py`；`test_execution_adapter.py` 增加 `session_id_regex` 用例。
- 新增 `docs/AGENT-ADAPTER.md`、`docs/RUNTIME-ADAPTER.md`；更新架构地图、
  AGENTS.md、README、测试清单与配置说明。
- `config/runtime.json` 增加 `sandbox` 与 `session_id_regex`；新增
  `config/agents.example.json`（`config/agents.json` 已被 Git 忽略）。

### 边界（未验证）

- 外部驱动与跨平台执行器目前只有离线契约测试；Windows / macOS 的真实长任务
  回归、无沙箱路径的故障注入仍待补。Linux 仍是唯一提供 OS 隔离的平台。

## [6.54.0] — 2026-12-11

### 新增（外部交付回执闭环 + Quad 关单收口）

- **外部回执箱**（`store/delivery_outbox.py`）：Topic 终态时把交付摘要、产物清单（path/bytes/sha256）、验证结论和 `request_id`/`reply_to` 写成持久行；幂等 ID、指数退避、dead 终态、prune。外部用 `stack_deliveries` 取回、`stack_delivery_ack` 确认；可选 `AGENT_STACK_DELIVERY_HOOK` 把回执推到真实渠道。
- **Quad 关单即收口**：`quad_runner._project_topic` 在根 Unit 终态时调用 `delivery_dispatch.finalize_topic`，先把交付包集中到 `~/deliverables/<topic>/`，再入回执箱并尝试投递；此前 Quad 只改相位，交付包要等维护任务或人工补发。旧容器链在 `_h_tail_planning` 同步接入。
- **Quad 交付收集**：`deliverables.collect` 识别 `quad_step_v1`，从每个 Unit 的 `phase3_aggregated/manifest.json` 收产物到 `files/units/<unit_id>/...`，根报告作为 `report.md`，根 C1–C4 checks 作为验证证据；不再出现“关单了但交付包为空”。
- **跨父级依赖（6.54.0）**：`QuadStore.create_children` 允许 `depends_on` 引用本 Topic 已存在的 Unit（跨父级/跨分支），并在写入前校验全局 DAG：未知 ID、祖先依赖、失败/退役 Unit、自依赖与环全部 fail-closed。Macro-Planner 提示词附带可依赖候选列表（排除祖先/失败/退役），跨父级依赖不再靠人工复制。
- **外部拓扑投影**：`stack_tree` 返回 Quad Unit 树；`stack_topics`/`stack_workstreams` 带引擎、根 Unit、总单元数、终态；`submit` 支持 `request_id`/`reply_to`。
- **CLI**：`agent-stack flow deliveries [--state/--reply-to/--topic/--dispatch/--finalize/--ack]`。

### 修复（父级上下文硬预算）

- `flow/context_budget.py`：子交付进入父级上下文前按 2400 字符硬预算压缩；保留 unit_id/goal/工件 URI/生产者模型，完整子交付清单与工件引用落 `child_deliverables.json`；不再随子节点数量线性膨胀。

### 修复（跨平台可测性）

- `ports/filelock.py`：POSIX 用 flock，Windows 用 msvcrt；`store/topic`、`store/quad`、`flow/workspace` 改用它，数据层可在 Windows 上直接跑单测。
- `ports/state.fsync_dir` 与 `store/quad._fsync_dir` 在 Windows 跳过目录 fsync（数据文件仍原子 replace）。
- `gateways/external/api.health` 兼容非 POSIX 平台（无 statvfs 时磁盘项留 null）。

### 修复（版本与发布卫生）

- console `_VERSION` 与 pyproject/`__init__`/CHANGELOG 对齐 6.54.0（修复 6.53.1 副本里 console 仍为 6.53.0 的漂移）。
- 清理发布副本中的 `__pycache__`/`.pyc`/`.localtest`（发布清单声称排除的缓存与本地测试状态）。

### 文档与结构（企业级可读性）

- 新增 `AGENTS.md`（冷启动 AI 单一入口）、`docs/ARCHITECTURE-MAP.md`（域/模块/放置规则）、
  ADR 0001–0004（Quad、单 driver、回执箱、跨父级依赖）、
  `docs/TESTING-INVENTORY.md`、`docs/PROJECT-MAP.md`。
- 新增包级 README：`src/agent_stack/README.md`、`src/agent_stack/flow/README.md`、
  `scripts/README.md`、`tests/README.md`、`dashboard/README.md`、`lib/README.md`、`tools/README.md`。
- 补齐公共项目文件：`SECURITY.md`、`CODE_OF_CONDUCT.md`、`.github` PR/Issue 模板。
- 工作区整理：旧发布副本、旧升级副本、运行快照、11 月设计文档统一移入
  `archive/`，当前源码只保留 `agent-stack-github-ready/`；根目录新增工作区 README。

### 测试

- 新增 `tests/unit/test_delivery_outbox.py`、`test_delivery_dispatch.py`、
  `test_external_projection.py`、`test_child_context_budget.py`、
  `test_topic_tag_callback.py`、`test_quad_cross_deps.py`。
- 补齐 `tests/fixtures/old-topic` 迁移夹具；更新外部工具测试以覆盖 9 个 `stack_*` 工具。

## [6.53.1] — 2026-11-28

### Fixed（安装检查复用已有网关密钥）

- `install.sh --check` 在环境变量未提供 `GATEWAY_KEY` 时回读只读 `config/stack.env`，不再误报 drift。
- 增加正/负向回归：能够读取既有密钥，输出只显示指纹，不泄露原文。

## [6.53.0] — 2026-11-28

### Added（Quad 失败升级与受控重开）

- 失败时写入确定性升级审计记录；支持 `keep_failed` 与带 CAS/epoch/证据的 `reopen`。
- 重开归档旧证据、保留下游工作树与生产者身份，并重新经过相关 C1–C4 门。
- 暂停/恢复、子 Unit 等待、终态完成、并行用量和 infra/budget 熔断补齐崩溃恢复与并发边界。
- C2–C4 排除全部生产者家族；CLI/控制台可查询和决议升级记录。

## [6.52.3] — 2026-11-23

### Fixed（观测态键入边身份——同名接口多边不再互相清台）

**晨检实锤**：fallback-doc 双边同名 iface-fb-policy（19:35 提交了一条，
另一条消费端缺 digest）——已提交边拍首按 iface 前缀 pop 观测态，把另一
条未提交边的条目一起弹掉：evidence_missing 每拍重建+每拍重发（刷屏回
归），补探索阶梯永远无法起表。

- 观测态 sk 键改 iface:provider_uid->consumer_uid:role（边身份域）；
  提交清理/证据到达清理/新建/升级四处同口径。
- test_evidence_exit 新增 [H] 双断言（双边同名接口：首拍 1 条、第二拍
  零重发）；[A]/[B]/[C] 键格式同步。31/0（八节全绿）。

## [6.52.2] — 2026-11-23

### Fixed（契约拒绝预算按接口计——收敛中的循环不再被全局计数误杀）

**晨检实锤**：repo-bootstrap 死亡链路=重建守卫生效→会话真成功→digest
落地→契约循环正在收敛（violations 回注后逐接口 committed）——但
contract_rejections 是 topic 级全局计数，4 条边各 1 次拒绝+2 次提交就
打满 3 次预算，19:35 误杀隔离。

- bump 键改 （同接口共享预算，不同接口互
  不挤兑）；隔离原因点名未过接口。
- test_evidence_exit 新增 [G] 三断言（repo-bootstrap 误杀回归钉）；
  test_unit_runner 种子同步。test_evidence_exit 29/0、test_unit_runner
  139/0。
- 隔离坟场 105 个整族归档 ~/topics-archive/20261123-quarantine/（家族全
  终态才整族搬，归档不删除可恢复）。

## [6.52.1] — 2026-11-22

### Fixed（清淤+跨代词表根治——tidy 不再回收在飞容器的成员树）

**实锤**：v6.52.0 部署后 nudge 活体触发但会话全部 rc=127 秒败。根因=
tidy.py 的 ACTIVE_PHASES 是经典机九相位词表，递归容器 11 相位全被当
「终态」——quarantined 根的整棵 D8 成员树被 rmtree（根终态≠子容器终态，
在飞子容器的成员检出一起陪葬），nudge 重派 spawn 到已删除目录。

- **ACTIVE_PHASES 枚举派生**：TopicPhase 全集−closed/failed/quarantined/
  legacy，新相位自动纳入；gc 前逐行核查在飞 topic 的成员引用，树还被
  引用就跳过；_explore_one 重建守卫扩到「路径不存在」（live：被误删的
  Fork-GitProfile 树自动重建 14→18 目录）。
- **run_failed 的 why 回退读 res.out**（原只读 error 恒空——127 真因
  早就躺在账本里没人看）。
- **管理者决策一次有界重试**（供给垃圾 rc=1 秒败不再直接降级 watch）。
- **孤儿文档检测器修复**：索引本体进语料——原实现把 docs/README.md
  排除出引用语料，自己的修复建议永远无效，9 篇误判孤儿→0。
- **清淤**：死代码摘除 5（含 v2 承重墙文件内的单函数）；候选 5→3、
  孤儿 9→0；/tmp 审计残留清理。

新钉面：tests/test-tidy.py [D] 三断言。回归 152/1（唯一红=eval_paper 在册）。

## [6.52.0] — 2026-11-22

### Fixed（证据死端出口+事件去重+契约反馈闭环——"机制全亮、产出为零"的三大死因）

**深检实锤**（11-22 午后）：昨日 E2E 真目标终态=隔离非交付；9 个自治容器在
interface_refining 挂 2 天+，`contract.evidence_missing` 每 tick 一条刷出
4.8 万条/天账本洪峰；契约提案被拒后下一轮仍发同一静态提示——模型吃不到
自己上一轮错在哪（E2E 实锤 3 轮同错→隔离）。

- **证据死端阶梯**（unit_runner）：explorer 终态失败的成员带病推进到
  interface_refining（研究相位对终态成员"不阻塞推进"），digest 永远等不来
  ——原实现 STAY 无轮数、无 stall 出口（stall 只挂 execution_dispatching）。
  阶梯：首次缺失留痕一次 → EVIDENCE_NUDGE1_S(600s) 补探索（_evidence_nudge，
  supplement 同款回 explorer 会话）→ NUDGE2_S(1800s) 再补 →
  DEADLINE_S(3600s) quarantined（degraded=["contract_evidence"]，诚实终态
  owner 可恢复）。时限=防死循环止损节拍，非设备预估类提前限制。
- **事件去重三处**：evidence_missing 集合变化才记（观察态 _evidence_watch）；
  assembly.wait_children 集合变化才记+300 拍心跳（profile-content 卡 22h
  刷 4849 条/天实锤）；resume.deferred 同 (topic,by,why) 30 分钟最多一条
  （冷却中 topic 4800+ 条/天实锤），恢复成功清键。
- **契约反馈闭环**：违规明细持久化进 unit_plan._contract_feedback 并回注
  下一轮提案提示（"上一轮提案被确定性闸拒绝，违规：…必须逐条修正"）；提示
  内嵌逐字段合法方言示例（params=[{name,type,required}]、returns=类型名
  字符串——模型此前把 returns 写成 JSON schema/散文，type.unknown 三连拒）。
- **needs-human 透出隔离区**：quarantined 容器是死端终态、恢复入口只有
  topic set-state/resume——原面板零透出，99 个存量对 owner 不可见。现列出
  存量+原因+恢复命令（前 12 条）。
- 新套件 tests/unit/test_evidence_exit.py（26 断言六节：留痕一次/补探索/
  死线隔离/违规回注/wait_children 去重/resume 节流）。


## [6.51.0] — 2026-11-22

### Added（网页端适配——新机制在数据面可读，前端零改动即得）

**口径**：这三天的全部新机制（交付收口/质量迭代/申辩/验收强度/叶树回收/退役）在账本里都有事件与字段，但控制台时间线让人读原始事件名、交付页不带验证证据——数据面适配缺口。

- **事件人话标题映射**：console.EVENT_TITLES（22 条）——交付包已收集/人工迭代指令（再调一轮）/申辩提交（成立）/僵局强制裁决/验收强度分级/深度到顶子容器被裁/容器隔离/补充研究三连/叶子抢救/探索结论晋升等，时间线 title 出中文。**未映射事件按原名透出**——新机制上线即自动可见，映射是锦上添花不是门槛。
- **事件 detail 人话化**：_event_detail 挑有信息量的键（why/reason/outcome/round/files/dir/…）拼紧凑行——不再让人倒 JSON。
- **交付 API 验证证据透出**：delivery()/deliveries()/_delivery_brief 带manifest.verify（gates 三闸结论+acceptance 每叶强度）——网页交付页能回答"验没验过、什么强度"。
- **叶树回收标记透出**：files[].source=leaf_worktree/merged=false 原样透出+leaf_output_files 计数+弱验收单元清单（weak_acceptance）——partial 交付包自解释。
- 新增 tests/unit/test_console_api.py [P] 段（8 断言：标题映射三态/detail 挑键/未映射透出/verify+叶树+弱验收四路透出）。
## [6.50.0] — 2026-11-22

### Changed（并行路由+预估器废除——"等达到高占用再设限"全链统一）

**用户口径**："刻意的单 topic 串行（4GB 防 OOM）是错误的——错误估计设备性能进行硬性限制。所有限制都应该是等达到高占用再设限制，不要有任何提前设置限制。其他地方也一样，检查并修复。"

**审计**（提前式性能限制全查）：
1. **runner 串行**：run_once 旧 docstring 明写"一次只推一个：4GB 的板子上会话互相抢内存"——设备性能预估当硬性上限。
2. **预估器家族**：capacity.plan/plan_parallelism 按"每会话 400MB"折算并发（实测单会话 220~240MB 且 95% 时间在等网络回包）——预估错误时凭空砍掉设备明明装得下的并行度（不变量测试抓到：1049MB 真实可用时预估只放 1 路，planner 被错杀）。
3. **幽灵旋钮**：capacity.topic_target（利用率闸的项目级并行档）做出来后从未接线。

**三修**：
- **runner 并行路由**：_route_container_phases 改为利用率闸驱动——topic_target 按真实利用率放行（MemAvailable≤300MB→0 路；CPU≥90%→保持上一拍；其余全量路由有几个推几个），batch 走 ThreadPoolExecutor 并发步进。会话级保护分层在位（role_caps/wave 容量闸/session 级内存闸），OOM 防护由真实利用率闸承担。
- **预估器废除**：plan() 语义改为利用率下限闸——MemAvailable≤300MB→0（真闸会 OOM）；其余不按每会话预估折算，并发数由调用方意愿与 CEILING 保险丝（16，防模型额度自抢的保险丝而非性能闸）定。plan_parallelism 同口径（per_session_mb 参数废除）；discovery 的 EMA 预估折算同步移除；admission 注释同步。
- **死旋钮复活**：capacity.topic_target 从幽灵旋钮变为路由主控。
- **审计保留项（非设备预估类，不动）**：wave_size/role_caps=供给负载旋钮；HARD_CEILING=失控护栏；max_rework/replan 等=成本预算滑块（owner 拍板）。
- **连带观察**：串行排队时延（新目标在长会话后等 40+ 分钟、boost 在 tick 内不生效）随并行路由自然消解。
- 新套件 tests/unit/test_route_parallel.py（11 断言）+ test-capacity.py 预估段重写（52 断言）+ smoke-exec S4 同步 + invariants 多轮自愈验证（101/0）。

## [6.49.0] — 2026-11-21

### Added（验收强度分级——"能用"必须被运行级判据验证）

**第一性追问**：交付包里的文件"能用"被验证过吗？`test -f x.py` 只证明文件在——存在性判据意味着**可用性从未被执行级验收**（SSO 的 oidc-provider 有 pytest、deploy-docs 只有 test -f——前者能证明能用，后者不能）。规划层提示词（v6.44）是软推，缺程序判据与透出。

- **`unit_acceptance.acceptance_strength(commands)`**：程序分级四态——behavioral（运行/断言类）/ existence（test -[fdesxwre]/ls/stat 元查询类，词表口径）/ mixed（混合，弱项按存在性算）/ none（无验收）。**宁可把 grep -q 内容检查高估成 behavioral，不把运行类误标成"已验证存在"**。纯文档单元 existence 合法（弱=知情，不硬拒——硬拒会让弱模型死循环）。
- **检查者材料弱验收提示**：workstream.material 对 existence/none/mixed 附"⚠ 验收强度"块——逻辑正确性、内容真实性、实际可用性**全部由检查者裁定**，验收命令全绿不构成放行理由（行为al 零噪音）。
- **规划接受信号**：skeleton 接受拍 `acceptance.strength` 事件（有弱项才发——事件只挑信号纪律）。
- **manifest/README 透出**：manifest.verify.acceptance 每叶强度（独立于闸账：闸账缺失也照出）；README 一眼看清加"⚠ 验收强度（弱）：ws（existence）…"与"⚠ 叶树回收"两行——交付包自解释"哪些成果被什么强度的验收背书过"。
- 修复连带发现：verify 组装链残留孤儿 `verify = None`（v6.47.0 引入的 try/except 重构尾巴）无条件清空验证证据——闸账+强度曾双双被吞。审计连贡献一个真 bug。
- 新套件 tests/unit/test_acceptance_strength.py（12 断言：分类器四态/词表口径/材料提示三态/manifest+README 透出）。

## [6.48.0] — 2026-11-21

### Added（多轮迭代矩阵——"多次前向反向+生成新节点+删除过时节点"全口径落地）

**用户口径**：系统要能多次前向和反向（根→叶→根反复），同时可产出新的子节点、删除过时废弃旧节点；一次不一定能做到最好，可能要反复调整。

**审计结论**：退役/重建机器已在（replan 接受路径：非复用叶 CAS CANCELLED "superseded by replan"+名册 roster_retire 留痕+新叶照建；join 集 excludes retired；终态行不复活=正确语义）。真缺口两个：
- **迭代次数上限 max_replan=2~3**——"好多次"的直接上限。四表+live 同步提升：unrestricted 3→6 / balanced 2→4 / quiet 1→2 / SAFE_FALLBACK 2→4 / live 3→4（RANGE 0-10 不变）。每轮仍被新颖闸（防 A→B→A）+unit_cap 预算闸+escalation 计数约束——多轮但有界，不是 95 子容器那种失控。
- **质量驱动的迭代入口缺失**——replan 只由失败驱动：全部成功但人要求"再改一轮做得更好"时无路。新增：tail_planning 相位的 pending 人工介入（scope=topic/plan）= 迭代指令——消费（applied_at/applied_phase 落账）→ 触发 replan（预算内）→ 人工意见进 replan 提示词（"人工要求再调一轮（必须遵照）"块）。正向"反复调整直到最好"的入口打通。
- **存量处置**：GitProfile 子树 75 个深度越限（depth>2 违反 max_depth=2 拍板）容器批量隔离（quarantined+reason+事件；可 resume 恢复）——code 闸（v6.43.0）停增量孵化后的存量清偿。
- **澄清（不删）**：attempt_budget 经 overlay_life→life.json 影子键被自治线每日额度消费——不是死旋钮（旧审计记忆过时已纠正）。
- 新套件 tests/unit/test_iteration_matrix.py（16 断言：退役三态/多轮计数/新颖闸/质量驱动四件套/预算档位）。

## [6.47.0] — 2026-11-21

### Fixed（交付最后一公里——判据从"机制对"换成"用户手里有什么"）

**第一性追问**：容器关单后，用户手里到底有什么？实盘核清三个根因：
1. **收口不是关单的一部分**——deliverables.collect 只有手动 CLI/周期回填/控制台三个触发面，而回填正是 doctor 里"超期 19h 饿死"的那个维护任务。关单→成品躺在 topics/<topic>/workspace 里，用户手里什么都没有，全靠维护运气。
2. **partial 关单交不出真东西**——SSO 将以 partial 关单：四叶真代码（oidc-provider/admin-panel/nginx/deploy 全有提交）在叶工作树里，但交付包=0、聚合区近空，collect 只收 workspace → 用户拿不到已建成的组件。
3. **成果不带证据**——manifest 的 audit=null，三道验收闸的真实结论不随交付走，用户拿到文件也不知道"验没验过"。

三修（都是关单/收集路径上的确定性程序步骤，不是规则补丁）：
- **关单即收口**：_h_tail_planning 关单拍同步调 DLV.collect（deliverable.collected/collect_failed 事件）——收口成为关单事务的一部分，回填任务降级为兜底。
- **叶树成果回收**：collect 对 succeeded/blocked/stalled 叶按 write_set 从盖戳工作树收进 files/leaf_output/<ws_id>/（manifest 标 source=leaf_worktree、merged=false）；聚合区已收的同一 rel 不重收；散件不捞（只收 write_set 声明过的）。partial 关单交付的是已建成的真组件，不是空包。
- **验证证据随交付**：manifest.verify 从 unit-acceptance.json 真账读三道闸结论（gate/passed/pin/failures）——成果自带"验没验过"，账本缺失留 null 不编造。
- 新套件 tests/unit/test_delivery_close.py（12 断言：回收/去重/散件不捞/README/verify 真账与缺失留空/关单拍收口+partial 收真成果）。

## [6.46.0] — 2026-11-21

### Fixed（探索→执行文件可见性——"会话切换内容不可见、文件可见"合同落地）

**用户口径**：单元切换为执行后，探索的结果/输出文件必须保持且对执行 agent 可见——执行要能参考探索的结果。实盘核清（SSO 四叶+bench 三层台+代码链）：

- **现状实测**：探索者在 D8 盖戳树（`<worktrees>/<root>/main/<uid>`）写 research.md；执行者被 WSR.run 新建在**平铺树**（`<topic>-<wsid>`）——探索原文对执行者物理不可见，唯一通道=截断 digest（≤3600 字节）。且 SSO 四叶执行者其实在平铺树里干了**真活**（oidc-provider 4+ 提交/admin-panel 完整实现/nginx 配置/deploy.md）——执行没问题，可见性有洞。
- **非边界叶更糟**：只有跨界叶（plan.explorers）才由派发循环盖戳建树；非边界叶从不盖章——探索者回退 **topic workspace 共写**（多叶 research.md 同路径互相覆盖的碰撞实锤路径），执行者回退平铺树，双向分裂。
- **修1（碰撞根治）**：`_explore_one` 对无戳行补齐 D8 盖章（建树+branch/worktree 入行）——所有探索者统一落在 `<root>/main/<uid>` 独立树，research.md 不再共写碰撞；建树失败落 infra 痕迹沿用旧兜底。
- **修2（全量可达）**：digest 注入尾部新增全文指针（`_DIGEST_FULLTEXT_PTR`，文本钉死）——两处落点直读：①黑板归档 `research/<uid>/research.md`（归一入口，必然存在）；②探索者工作树根 research.md。digest 是截断版，全文靠文件。
- **修3（工具预置）**：`workspace.resolve_worktree`（已测备用）：盖戳树优先/坏树摘注册自愈+回落新建/无戳原行为——同树统一的决策函数就位；bench 场景织物（导出声明验收/角色路由）与双树假设咬合过深，**本轮不切换**（改动已实装验证过，回退原因=场景适配成本大于收益，见 bench 97/0 恢复记录）。
- 新套件 tests/unit/test_worktree_unity.py（9 断言：决策三态/非边界叶盖章+碰撞修复/research.md 落树/指针两落点）。

### 说明
- 结构统一（执行者认领盖戳树）已实装并自测通过，但 depth3_bench 的 S1-S6 场景织物按双树假设编织（角色路由按 cwd 形状、导出声明验收按交付路径），切换的场景适配成本失控——按"宁可朴素但真实"收束：本轮交付指针方案（内容可达），统一工具入库存证。

## [6.45.0] — 2026-11-21

### Fixed（内容真实性合同——"精美但虚构"三类造假口子根治）

**逐层取实物内容审计**（不看闸，只看产出）：①closed 容器交付的 testing-inventory.md 内容真实可用（每测试一行边界说明，与实码相符）；②执行者产出 profile/articles.md 精美但**虚构**——文章列表/外链全系编造（curl 实测：dev.to/example 实为陌生人主页、github.com/example 是别人的账号、npm-letsencrypt"维护者"宣称无出处），且 rescue 直派时执行者**手里没有任何探索素材**（digest 被拒两次后未晋升，信封里无 digest 可注入）；③汇总报告编造统计数字（"160 个测试文件""71+3+19+89=182 含跨类重复 22"——实际 tests/ 规模对不上，验收命令 test -f 类弱判据全过）。结论：机制层全部按设计运转，但**没有任何一层对内容真实性负责**。

- **修A 汇总者**：ASSEMBLER_SYS 铁律新增"报告里的数字必须实测"——文件数/行数/条目数一律命令计数（ls|wc/wc -l），不许估算/从记忆里编，数不出写「未统计」（书记员早有"不添加来源里没有的东西"，汇总者一直没有——这是口子）。
- **修B 执行者**：EXECUTOR_SYS 铁律第 8 条"不虚构事实"——外链/用户名/数字/统计/引用必须来自材料或当场实测（curl/wc/ls）；无素材支撑宁可不写或 `BLOCKED: 缺素材`；**素材缺失确定性警告**：exec 派发点程序判 digest 文件缺失时向 seed_feedback 注入 material_warning（`_MATERIAL_WARNING` 文本钉死）——精美但虚构会被判造假，朴素但真实的才算交付。
- **修C 检查者**：workstream.material 判定口径新增"内容真实性"——事实性声明要么能在材料/验证输出核对、要么当场可实测；核对不了又无出处 → reject 并指名条目（fix：删掉或换可核对的）。实弹案例写入口径（编造统计与陌生人主页=同类造假）。
- 新套件 tests/unit/test_content_truth.py（17 断言：三类铁律+警告文本钉死+checker 口径）。

### 说明
- 内容真实性判据是语义层的（模型判"可否核对"），程序层只做确定性触发（素材有无）——不写死、不猜、不伪造判定。
- 音频垃圾（openai.fm）继续污染部分 checker/explorer 会话（llmhub 层已知问题），供给侧冻结账本在岗。

## [6.44.0] — 2026-11-21

### Added（复用优先制度化——"不重复造轮子"从规划到执行的合同链）
- **用户口径**：复杂大型任务的交付必须是真实可用物；从规划阶段起就明确去找现成项目/工具/skill/环境，禁止重复造轮子。
- **规划层（源头）**：head planner 提示词加"复用优先（铁律）"——拆分前先问『这活有没有现成的』（成熟库/开源项目/系统工具/已装 skill/本仓库既有模块）；unit 新增可选 `reuse:{source,name,use}` 字段（写 reuse 的单元 write_set 只剩胶水/集成/配置）；**自研必须在 irreducible_reason 说明为什么现成的不可用**；acceptance 尽量行为验收（跑测试/起服务/调接口），纯 test -f 只许纯文档单元。
- **few-shot 重教**：形状示例的 auth-svc 例改为 reuse 示范（library/authlib——授权码+PKCE/JWKS 用库、自研仅胶水），panel-ui 例的 acceptance 从 test -f 改 pytest（弱模型照抄形状，示范即合同）。
- **探索层（硬结构）**：explore 使命从三节改四节合同——新增必备「## 现成方案」节（候选名称+出处+集成方式，推荐自研必须说明候选为何不可用）；`_compose_digest` 四节合同同步；**程序预检 fail-closed**：DIGEST_SECTIONS 加第四节，缺节在 explorer_precheck 就拦（不烧 checker 模型调用），实质审查归 _review_prompt 复用优先审细则（占位/无名候选 → fail）。
- **执行层（遵照）**：exec-1 信封新送 `reuse_directive` 材料（plan 单元 reuse 字段 → `_reuse_directive` 提取，seed_feedback 与检查者材料同见，who-reads 双消费）；executor 铁律第 7 条"不重复造轮子"（协议/算法/格式解析/存储引擎先装成熟库；材料里的 reuse 指令与 digest 选型结论必须遵照；用标准库/自研须在报告说明理由）。
- 新套件 tests/unit/test_reuse_first.py（19 断言：few-shot reuse 示范/指令提取全形状/四节 digest 合同/checker 细则/角色铁律）；test_turnaround 与 test_b2_negative 的 digest 夹具同步四节钉面。
- 兼容性：reuse 是可选字段，无 reuse 的计划/信封零噪音；老调用面（depth_cap<=0、三节词表消费方）不受影响。

### Audit（全流程逐 agent 跟踪，真实产物）
- 六类 agent 交付真身全部提取：planner（skeleton+unit_plan 树）、explorer（digest 归档链）、executor（增量进度提交+自述 JSON）、checker（拒绝理由具体到字段）、scribe（handoff JSON 包，schema 合规）、aggregator（pipe 提交链+合并复验+report.md）。
- 实锤复用缺口：SSO 规划"轻量 OIDC Provider 自研"（goal 即自研，无现成方案环节）——正是"造轮子"案例；本版后此类规划必须先给现成方案对比。
- 音频垃圾（openai.fm）仍持续污染 checker/explorer 会话输出（llmhub 层），供给侧冻结账本在岗（fails 记账阶梯冻结），stack 侧 llm.bad_verdict fail-closed 在岗。

## [6.43.0] — 2026-11-21

### Fixed（实弹审计：树深闸缺失——递归子容器失控根治）
- **实锤**：unit.max_depth=2（owner 拍板）此前只在 promotion.promote 一条路生效；expanding 具象化路径（`_create_children` 对 unit_kind="topic" 的 store.create）**无深度闸**——弱规划器层层声明 topic 子容器，GitProfile 子树 25h 内 95 个子容器深 6 层（0→1→…→5→6 实测），根 quarantined 后子树仍持续孵化（审计当夜 00:45 还在生 geo-router/quota-*）。
- **gate_skeleton 树深闸**（主修）：新增 keyword 参数 `depth/depth_cap`，topic 类单元 `depth+1 > cap` → 违规码 `skeleton.depth_exceeded.<child_depth>.<cap>`。规划与 replan 两条路都过这道闸（超限计划被拒→重规划自纠，轮尽照旧隔离 degraded）；depth_cap<=0 时老调用面零行为变化。
- **_create_children 保险带**（belt-and-suspenders）：具象化是 store.create 的唯一闸门值——任何绕过结构闸的路径到此就地过滤超深 topic 单元（不入册不建 topic，required_for_join 不悬空）+ `unit.expand.depth_capped` 事件留痕（绝不静默）。
- **弱模型自纠提示**：拒绝反馈附 depth_exceeded 词法提醒（改成 workstream 给自己的 write_set/acceptance 或删除）——与 v6.41.3 requirements 提醒同款模式。
- 新套件 tests/unit/test_depth_gate.py（13 断言：违规码数字口径/护栏内不拦/纯 workstream 不拦/老调用面兼容/保险带就地过滤+事件/正常具象化语义不动）。

### Audit（分层实弹解剖记录）
- closed 容器（测试资产）全生命周期：intake→骨架闸两拒（bad_kind/empty）→单叶直通→审查 3 轮 exhausted→rescue/retry→infra 3 连暂停自愈→审查过→汇总→合并复验→终审→tail 如实 failed（交付包缺失=B4-r1 修复当事人）→closed。闸/梯/诚实记账全部真实发生。
- SSO 在飞容器：4 叶真 DAG（oidc-provider→nginx/panel→deploy-docs）；探索层 9 份 digest（含 pre-supplement/rejected 归档），checker 真拒"见 research 原文"占位符；升级梯全环节实弹（supplement.dispatch/promoted/check.rejected/re-explore/blocked/rescue）；叶 worktree 空壳=v6.41.4 前重建抹杀的历史伤，修复后新容器不再丢。
- 交接机制活体：profile-content 容器执行中，handoff 书记员会话（claude-haiku-4-5）真实压缩上下文换新会话。

## [6.42.0] — 2026-11-21

### Added（申辩通道——Apex 规格书 §2.2 Rebuttal/僵局裁决在容器链落地）
- **Rebuttal 申辩通道**：substantive 打回后 C 不再只能闷头改——可在自己 worktree 根写 `REBUTTAL.md` 申辩书（B 只读不写，物理隔离不破）。`microfix.harvest_rebuttal` 收割进黑板 `rebuttals.jsonl` 账本（(unit_id, text_sha) 去重：同内容只档案化一次，陈旧不再送达），随缺陷包进信封 materials——执行者 seed_feedback 与检查者材料（workstream.material"上一轮审查意见及生产者修复/反驳的事实"）同一份文本双方都读到，who-reads 双消费。
- **申辩裁决闭环**：复验全过 → `harvest_accepted`（merged_verify 通过点挂）对 succeeded 叶子补记 outcome=accepted（`rework.rebuttal.accepted` 事件=缺陷撤回、申辩胜出）；同缺陷反复 → 照旧走轮次梯子。
- **僵局强制裁决轮**：bounce 的最后一轮（round == `pipeline.max_rework`，RANGE 1-20）自动升级 forced——信封带"僵局强制裁决轮"协议（C 无条件按缺陷包执行）+ `rework.forced` 事件；超限照旧 `rework_exhausted` → unresolved → tail 如实记账（不伪造强制成功）。不另设 knob，复用 max_rework（四表已同步旋钮）。
- **checker_suggestion 随包**：缺陷包 `suggestion` 字段透传信封（对齐 Apex Modify_Request 的 suggestion；verdict issues[].fix 未来接合并复验侧时零改动）。
- 新套件 `tests/unit/test_rebuttal.py`（40 断言：协议文本/收割去重/accepted 补记/信封随包/强制轮/物理隔离钉死——B 不写 C 的 worktree）。

## [6.41.4] — 2026-11-20

### 修复（孤儿损失根治两件套 + 版本面卫生）
- **make_worktree 分支尖端保留**：`-B` 不带起点会把分支重置到 workspace HEAD——执行者增量 commit 的进度每轮重建全灭（panel 13 文件被两次 daemon 重启抹掉实锤）。重建起点=分支自身（存在时）：worktree 停在上一轮已提交状态，fresh 会话从磁盘看到真实进度接着干。11-04 教训的正解是"磁盘与记忆一致"，而非双双清零；未提交草稿仍按纪律清除（提示词管住）。
- **executor 增量提交纪律**（提示词）：每完成一个文件即 `git add -A && git commit -m "进度: <文件>"`——会话被中断时只有已提交的工作能被下一轮接续。
- **版本面漂移修复**：v6.41.1-3 只 bump 了 `__init__`+pyproject 两处，console._VERSION 与 CHANGELOG.md 漂到 6.41.0——全量回归（run-local）当场抓出（metrics 闸+version_single_source 闸各一处）。四处版本位（pyproject/__init__/console/CHANGELOG）自此全量同步。
- 文档 §14.1 单测清单 61→62（test_features_budget 补列，A14 闸同步）。
- 回归：run-local **142/1**（唯一红=论文线 eval_paper WIP）、worktree-roots 16/0（新增 [E] 尖端保留钉）、architecture 40/0、lint 227✓。

## [6.41.3] — 2026-11-20

### 修复（逐步深检实弹三连：看每一步，对活容器实射验证）
- **SESSION_QUIESCENT 内置 liveness 探针接线**（round3 兑现）：hermes 会话表按叶子 cwd 查活会话——null-ended 且 session_quiescent_min（默认 15min）内有活动=在飞；僵尸（超阈值=挂死/重启孤儿）→静默可重派。execution 派发闸与 promotion 闸同享。
- **budget 真口径多库扫描**：实锤会话按 profile 分库（SSO 13.25h 全在 worker 库、顶层 0 条）——`_hermes_dbs()` 库全集（顶层+profiles/*）跨库求和、单库坏不影响其余、每库列探测回退（老 schema 无 last_activity_at → 旧口径）。
- **explorer_check 拒绝接补救路径**：nginx 同一 digest 三连拒原地空转实锤——拒后走 supplement 同一补救路径同一配额闸（归档 `.rejected-N` 带拒因重探索），预算尽→如实 BLOCKED 交尾部。
- **features.updated 只报状态翻转**：evidence 抖动（派发/被打回每轮改写）不再刷时间线（63 条事件 22 条噪声实锤）；账本文件永远全量。
- **budget 在飞僵尸护栏**：挂死会话在飞时长封顶 `last_activity+120s`（无护栏虚增数小时实锤）。
- **make_worktree 分支尖端保留**：重建起点=分支自身（存在时）——执行者增量 commit 的进度跨轮幸存（panel 13 文件被两次 daemon 重启抹掉实锤）；未提交草稿按纪律清除。
- **executor 增量提交纪律**（提示词）：每完成一个文件即 `git add -A && git commit`，中断后工作幸存于 git。
- **replan 拒绝反馈词法提醒**：requirements 必须短需求 id（round-2 实锤弱模型把提示词规则抄进 requirements）。
- 回归：run-local 139/4→修版本漂移后全绿（论文线除外）、worktree-roots 16/0（新增 [E] 尖端保留钉）、budget 68/0、budget_active 5/5、features_budget 2/2、unit_runner 139/0、lint 227✓。

## [6.41.0] — 2026-11-20

### 新增（升级闭环最后两个缺口收口：stall 检测 + chunk_to_lesson）
- **stall 检测（§5.7 互补：指纹防策略空转，stall 防执行空转）**：exec Pass-1 尾部——全叶子状态+rework+supplement 快照指纹，连续 N tick 无变化且 pending → 强制走 tail 如实记账（打破无限空转烧预算循环）。阈值=max(review_rounds)×2 与 5 取大者。
- **chunk_to_lesson（§5.7 学习闭环）**：tail 关闭时 failed 叶 → Lessons.record 提取交付失败教训（结构化存档，防过拟合：只记 ws/outcome/note 结构性字段）。失败不影响交付记账。
- 至此设计规格 §5.7 升级闭环的所有机制**全部接线**：L0 rework → L1 bounce → L2 replan → promotion → stall 检测 → chunk_to_lesson → 如实记账。
- 回归：unit_runner **129/0**、lint 零告警。

## [6.40.0] — 2026-11-20

### 新增（owner 拍板：大型项目交付放开 + SSO 实弹启动）
- **owner 拍板**：「让他达到能完整交付大型项目」——深度/提升/预算全放开。
- **配置放开**：max_depth 1→2（多层递归）、b3_gate_passed=true（owner 拍板放行，iso-token 评测未跑登记）、adapt_promotion=true、预算扩容（calls 3000/tokens 10M/wall 72h/units 80）。
- **幽灵旋钮语义成真**：turnaround/contracts 从 false→true（容器路径无条件跑全三角的事实声明——旋钮此前零消费方但被 fail-closed 规则引用）。
- **few-shot 计划形状示例**：_PLAN_FEWSHOT 双 prompt 注入（骨架+replan，已过 gate_skeleton 验证），修复弱模型回声 3 拒隔离。
- **promotion 升级预算闸补漏**：_maybe_promote_failed 此前零 escalation 检查——预算耗尽仍无界触发。真修：escalation_budget_left ≤ 0 → 不触发。
- **SSO 大型项目实弹**：统一认证网关（OIDC Provider/Nginx/管理面板/部署文档 4 组件）提交 → head planner 模型回声 3 拒 → few-shot 修复 → 手写骨架注入跳过规划瓶颈 → 交付链真实运转（4 叶探索研究推进中）。
- 已知限制：free pool 模型对复杂多层分解 JSON 仍弱（模型能力瓶颈非系统问题）；探索超时 1800 秒对复杂任务可能不够（有界重试兜底）。

## [6.40.0] — 2026-11-20

### 新增（owner 拍板：大型项目交付放开 + SSO 实弹启动）
- **owner 拍板**：「让他达到能完整交付大型项目」——深度/提升/预算全放开。
- **配置放开**：max_depth 1→2、b3_gate_passed=true（owner 拍板放行，iso-token 评测未跑登记）、adapt_promotion=true、预算扩容（calls 3000/tokens 10M/wall 72h/units 80）。
- **幽灵旋钮语义成真**：turnaround/contracts false→true（容器路径无条件跑全三角的事实声明）。
- **few-shot 计划形状示例**：_PLAN_FEWSHOT 双 prompt 注入（已过 gate_skeleton 验证），修复弱模型回声 3 拒隔离。
- **promotion 升级预算闸补漏**：_maybe_promote_failed 此前零 escalation 检查——真修：escalation_budget_left ≤ 0 → 不触发。
- **rescue 路径**：探索失败叶子（CANCELLED+explorer evidence+无交付）→ 重置 PENDING 直接 executor 派发。
- **SSO 大型项目实弹**：统一认证网关（4 组件）提交 → 规划模型回声 3 拒 → 手写骨架注入跳瓶颈 → 交付链运转。
- 已知限制：free pool 模型对复杂 JSON 弱（模型能力瓶颈非系统问题）。

## [6.39.0] — 2026-11-20

### 新增（TODO-B5-r3 收尾：supplement 执行期补充探索接线 + RUNNING 双义 + digest 全派发重注入）
- **supplement 执行期补充探索（§5.3 最后一块接线，配额闸早就在位）**：exec Pass-1 新增 supplement 分支——BLOCKED/STALLED 叶且 `turnaround.supplement_allowed`（supplement_rounds < unit.max_supplement）→ 回 EXPLORING 补研究（旧 digest 归档 .pre-supplement-N、新 explorer 会话读 worktree git 状态+失败证据重写 digest）→ explorer_check 重过 → 换角色回执行续做（seed_feedback 带新 digest）。配额耗尽 → 保持终态如实失败。_explore_one prompt 带失败证据行（supplement_rounds>0 时）。
- **digest 全派发重注入（§5.3 handoff 重注入语义补全）**：digest 注入从首派分支移到所有派发——supplement 重写后的新 digest 也经 seed_feedback 到达执行者。
- **RUNNING 双义修正**：RUNNING 叶 = 真在飞（WSR.run 内联，探针 False）vs supplement 换角色回来/崩溃残留（quiescent）——后者可重派；无探针（同步模型 step 边界必然无在飞）→ 重派。
- **实弹确认**：S7 场景 BLOCKED 叶 → supplement.dispatch → digest 重写 → 重过检 → 换角色 → 回执行 succeeded（seed_feedback 带新 digest）；配额耗尽 → BLOCKED 保持。
- 测试：unit_runner **129/0**（sect_supplement 6 断言 + sect_replan/sect_wave/sect_pact/sect_usage 全绿）。

## [6.38.0] — 2026-11-19

### 修正（who-reads 审计收尾：human_note 进 executor seed_feedback + 全链实弹确认）
- **who-reads 审计收尾**：human 介入意见注入了 exec-1 信封 materials，但信封 materials 与 digest 同病——**零消费方**（WSR.run 的执行者 prompt 只吃 seed_feedback 通道）。真修：Pass-2 组装 feedback 时把 human: 台账意见拼进 seed_feedback（「人工介入意见（必须遵照）」块），信封 materials 保留为审计记录。
- **全链实弹确认（简单目标 dogfood）**：「写 200 字系统简介」→ 容器创建（unit_id+budget）→ 全相位链真实会话跑通（received→skeleton→expanding→research→interface→execution，explorer+executor 真会话）→ `flow cancel-subtree` CLI 入队 → **安全点消费**（在飞会话结束后）→ cancel.accepted + unit.cancel.stopped → paused_by=flow:manual（不自动醒，等用户 resume）——取消链端到端活体验证。
- 回归 141/1（唯一红=论文线 eval_paper WIP）；doctor 53✓/0✗；lint 227 文件零告警。
- 实弹暴露的诚实缺口（登记）：在飞会话期间取消只能等安全点（无 per-ws 主动信号）——主动信号面=TODO-B5-r3 剩余项；冒烟容器按取消语义留在 paused（flow:manual，可 resume）。

## [6.37.0] — 2026-11-19

### 新增（升级闭环补全：L2 replan 梯子——容器重规划+新颖闸，审计登记的最大缺口收口）
- **L2 replan（`_tail_replan`）**：tail 失败清单非空 ∧ promotion 未消解 ∧ 升级预算未尽 → 尾 planner 重拆（replan prompt：目标逐字+失败清单+旧子单元概要+**分解策略必须变**+复用规则）。三闸：①**新颖闸** plan_fingerprint ∉ plan_fp_history（防 A→B→A ping-pong——B3 七函数的 accept_replan 语义终于接进生产）②结构闸 gate_skeleton（同骨架门槛）③预算闸 total_units（只计新增）。接受 = escalation_round+1 + fp 入史 + 非复用旧叶退役（非终态 CAS CANCELLED superseded；名册 retire superseded_by=replan；**成功旧叶不动**——交付仍有效只是 join 不再等）+ 复用叶继承 unit_id（name/goal/write_set 与旧 succeeded 叶全等 → _create_children 幂等跳过，交付包不重登记）+ 新叶落册 + 骨架 bump + CAS tail→expanding。拒绝（同构/结构闸/容量）→ 留痕后如实记账。升级闭环至此全梯：L0 rework → L1 microfix bounce → L2 replan（本批）→ 再拆 promotion → 部分交付/失败如实。
- 测试：sect_replan 三场景（novel 接受全链：escalation_round/fp 入史/退役+名册 superseded/新叶落册/回 expanding/事件在账；同构拒+账本不动；耗尽→零模型调用）+ [J] 两场景播种 fp（同构重放被新颖闸拒 → 诚实记账路径保留，partial/failed 语义不变）。unit_runner **122/0**。
- 坑位沉淀：WorkstreamState.terminal() 含 blocked——退役循环按「不复活」原则跳过终态行是**正确行为**，测试断言别按 cancelled 钉；_event 自动加 unit. 前缀（事件名写全称=双前缀）；sect 驱动循环「入口即 break」陷阱（wave 后已在执行相位，先 step 再判退出）。

## [6.36.0] — 2026-11-19

### 修正（第一性审计：四条设计灵魂级断链全修复）
- **审计方法**：不看「测试绿」，沿设计意图追每条机制的真实数据流——对每个 write 路径问 who reads、对每个 design 承诺问 where enforced。七点深查判决：三条灵魂数据流断裂+一条治理数据流静默失效；features rollup 实锤已接（final_review 跑 FEATURES.sync+final_problems ✓）。
- **修复#1 三角灵魂链路（digest→executor 注入）**：dispatch 信封 materials 零消费方——探索发现从未进过执行者上下文。真修：首派 seed_feedback 注入 digest 内容（截断 digest_max_tokens×3 字节口径），rework 意见同通道。
- **修复#2 契约 layer-2 灵魂（pact 消费者判据真跑）**：AGContract.checks 此前零执行点=账本仪式。真修：merged_verify D4 交付包复验后插 pact 段——消费者 checks（argv/expect.exit/stdout_regex/stderr_regex/timeout_s）对 provider worktree 受限真跑（PEXEC），失败 pact.violation+进 D5 梯子 substantive 打回 provider 叶子。实测坏判据→count=2→双叶 revising。
- **修复#3 契约失效闭环（stale-pin 执法）**：check_pins 此前零调用——契约修订后陈旧执行照样跑。真修：派发准备时比对信封冻结 pins vs effective current，stale → 覆写信封带新 pins（本轮执行即新契约）+contract.stale_pin 事件。
- **修复#4 资源治理灵魂（usage 账本写入方）**：record_usage 此前零调用方+实库 0 文件——budget_tick 永远算零=治理静默失效。真修：session.py USAGE_SINK 注入钩子（agents 不 import flow——依赖倒置同 SESSION_QUIESCENT 模式）+unit_runner cwd 反解注册表（worktree 路径表→topic/unit_id）→record_usage 落账。sect_usage 实证：sink→账本→budget 快照计入。
- **登记（诚实账）**：replan 梯子（L2 容器重规划+新颖闸——promotion 已盖"过大"场景，replan 服务"策略错误"场景）下一刀；supplement 执行期补充探索流程接线（配额闸就位）；append_event O_APPEND 并发为实践可靠（低风险留）。
- 测试：unit_runner **111/0**（新增 sect_pact：坏判据→pact.violation count=2→双叶 revising；sect_usage：sink→账本→快照计入）；lint 227 文件零告警；终验回归 **141/1**（唯一红=论文线 eval_paper WIP）。

## [6.35.0] — 2026-11-19

### 变更（清淤扫除：错误与多余物清零）
- **死代码摘除**：intake `_is_simple` 启发式死函数（闸门退役后零调用）、`RUNNING_PHASES` 死常量；runner `INFRA_STREAK` 死常量（经典 _infra_gate 随机拆除后零写者零读者）；console 三块死 epic 代码（`_epic_of_archived` 留档函数、topic_topology/topic_timeline 的 `_found` 残块、①Epic 层 try-import 死块）——连带伤两处即时修复（_flag_on 定义被误切恢复、topic_topology 第二处 _found 块）。
- **TODO-B5-r3 第一件兑现：介入意见注入派发上下文**——human: 前缀的台账意见随本波首派信封 materials 下发（kind=human_note），信封落盘即消费清账+intervention.injected 事件（避免每波重复下发）。
- **worktree 卫生**：20 个孤儿 worktree（已归档 epic/经典 topic 的）git worktree remove+prune；11-18 旧升级 staging worktree（52a82de detached）清除；现役容器 worktree 保留。
- **doctor 措辞**：untracked 告警从「epic/切片越界写入」更新为容器时代措辞。
- 已知保留（有意）：`skip_complexity_gate` 参数保留兼容（eval_paper 三臂/自主线/桥在传，论文线 WIP 不动）；paper 线脚本里的 AGENT_STACK_COMPLEXITY_GATE env set 已成 no-op（惰性，owner 处置）。
- 回归：unit_runner 107/0、console_api 92/0、intake_cutover 12/0、lint 227 文件零告警；终验回归 141/1（唯一红=论文线 eval_paper WIP）。

## [6.34.0] — 2026-11-19

### 新增（B5 深升级续：explorer 波次并行 + 容器人工介入接线）
- **explorer 波次并行**：research_dispatching 循环拆三段（派发+分类 / 波池执行 / 检查）——`_explore_one` 线程化（unit.wave_size 双闸同 executor：capacity.wave_target+slots("explorer")，槽位 finally 取还），**检查滞后一拍语义保留**；会话失败有界重试/明示取消仍在 _explore_one 内部；波化执行异常退回串行兜底（research.wave.fallback 留痕）。**Barrier(2) 并发证明测试**：双 explorer 会话同进（串行=BrokenBarrier 必红）+缺省两会话同 tick 全跑（行为不变）。unit_runner 107/0。
- **容器人工介入接线（登记缺口清偿）**：run_once 分流——容器 topic 的 pending 介入走 `_apply_container_intervention`：scope=workstream+target=ws → **叶子打回带人话意见**（复用 microfix.bounce：CAS→revising→rework_round+1→exec-rework-N 信封，意见进 materials=下次派发 seed_feedback；**ws 行预解析按 unit_id 落信封**——传 ws id 会落错键）；RUNNING 叶子诚实拒（在飞无安全点）；blocked/stalled/cancelled 不复活（bounce 终态闸）；其他 scope → 意见存 human_feedback+事件（台账可见，自动注入派发上下文 TODO-B5-r3）；applied/rejected 全留痕（人的话不能"已应用但从未送达"）。
- 测试：新 test_container_intervention.py 5 断言（A14 60→61）；unit_runner 107/0；live_gates 31/0。
- supplement 执行期补充探索流程仍未接线（配额闸已就位）——登记 TODO-B5-r3。

## [6.33.0] — 2026-11-19

### 新增（B5 三级并行第一级 + 深升级补遗：波次并行派发 + 容器消费端证据豁免 + doctor unit 闸）
- **executor 波次并行（`unit.wave_size`，默认 1=串行行为不变，live=3）**：execution_dispatching 三 pass 重构——①扫描分类（交付再生/可派发，零执行）②派发准备（串行写 store 与 seq 计数；被裁剪的叶子拿到 exec-1 信封下一 tick 续跑，语义一致）③执行（ThreadPoolExecutor 波内并行，**capacity.wave_target 休眠旋钮首次通电**按 CPU/内存收口 + role_caps 槽位双闸，槽位主线程统一取还 finally 防漏）。独立双叶容器一波同时跑完（实测 2 片同 tick 交付+装配）。线程化安全面=run_once 项目级并行的既有实锤。
- **容器消费端证据豁免（深升级探针挖出的真设计缺口）**：独立叶的契约 key 全是 leaf→容器，容器没有 explorer——注释一直承诺「容器自身消费端豁免」但实现没做，**多独立叶容器在 interface_refining 永久停摆**（生产必炸，单叶实弹容器恰好没踩到）。真修：consumer 端为容器类单元/`<container>` 占位/本容器 uid 三重豁免——容器侧的「消费验收」本就由 merged_verify/final_review 闸承担。测试用双 cross-unit 独立叶计划（WAVE_PLAN）钉住全链：双派发→波内执行→双交付→装配。
- **doctor unit 闸（B4+ 登记债清偿）**：bin/agent-stack doctor 新增「递归三角单元闸」段——cutover↔四预算、深度三条件、adapt_promotion↔b3_gate_passed、wave_size 域 [1,8] 的语义一致性；`doctor unit` 子命令同源。
- 关联回归：unit_runner **105/0**（含 wave 节 6 断言：双派发/波内执行/波后装配/双交付/串行缺省不变）、unit-gate 50/0（wave_size 注册）、unit_acceptance 19/0、unit_state 73/0、architecture 40/0、lint/docscheck/arch-map 绿、doctor 52✓/0✗。

## [6.32.0] — 2026-11-19

### 变更（深度升级：全量三角——无论简单复杂都走递归容器，经典固定工作流彻底拆除）
- **用户拍板**：「只保留递归三角和自主等。之前的工作流，无论简单复杂都走三角，不再走老的固定工作流。」
- **intake 全量三角**：复杂度闸门（`_is_simple` 启发式 + AGENT_STACK_COMPLEXITY_GATE 恢复路径）整体退役——简单目标=单叶子容器（努力标度由分解闸处理），行为一致全链审计；`skip_complexity_gate` 参数保留兼容旧调用方（CLI --force/自主线/桥/eval_paper），不再影响路由。
- **runner 经典机整体拆除**：经典 10 相位机（received/tagged/discovering/planning/dispatched/running/assembling/merging/final_review/closed）+ step/run_topic 驱动 + run_once 经典并行尾段——1419+ 行整体移出 `_deprecated/2026-11-19-classic-epic/runner_classic_phases.py`（含 run_once 尾段残余）；runner.py 1797→347 行，只剩容器驱动核心（Context/DEFAULTS/panel_limits/run_once/_route_container_phases/triage_orphans）。生产链=intake → 容器 → unit_runner。
- **planning.py / ascent.py 归档**（经典专属，全仓零活消费方）；runner 头部九个经典专属 import 清理；flow/__init__ 的 planning/ascent 再导出清理（聚合 init 是隐形消费方——归档必查）。
- **CLI `flow run --topic` 容器驱动**：unit_id 戳 → unit_runner.run_once，经典机调用路径不再存在。
- **活闸门移植**：新 `tests/unit/test_live_gates.py`（31 断言）从四个经典场景套件移植仍活着的钉子——limits 四表一致、frozen_match 形状+冻结拦截（autonomy 复检在消费）、shutdown 单一停止答案、生产者血统契约（model 进账本出得来）。
- **测试分层处置**：17 个经典场景套件归档（test_runner/test_flow_adapter/test_b0b_negative/test_ascent/test_flow_budget/test_frozen_gate/test_graceful_stop/test_auditor_independence/test_intervention/test_skip_missing_material/test-autonomy-hardening/test-deep-upgrade/test-long-horizon/test-project-discipline/test-blocked-requeue/test-gate-reopen/test_retry_escalated）；两处「经典机红线」钉子按新现实翻新（unit_runner：HANDLERS 不存在=单元链是唯一链；unit_state §F：runner 无相位机可漏）。A14 70→61。
- **test_eval_paper 挂红（论文线 owner 处置）**：S0 臂 submit 走经典路径的假设随退役失效——评测臂语义需按容器时代重新登记（S0=单叶子容器），属论文线拍板项，本批不动其 WIP。
- 关联回归：intake_cutover 12/0、unit_runner 99/0、unit_state 73/0、unit_gate 50/0、unit_acceptance 19/0、console_api 92/0、autonomy 81/0、architecture 40/0、live_gates 31/0、lint/docscheck/arch-map 绿。

## [6.31.0] — 2026-11-19

### 变更（旧系统退役：epic/经典管道停止并归档，递归容器全面接管）
- **用户拍板**：「不用管旧系统和在跑的任务——可以停止然后用新系统代替；旧系统应该去除的部分不保留，或归档到废弃文件夹。」
- **数据归档**：46 个旧 topic（epic-*/经典/legacy/隔离）全量账本+工作区移至 `~/topics-archive/20261119-retire-classic-epic/`；在飞任务停止（agent-flow/autonomy 停机后归档）；杂散 ASSEMBLY-REPORT.md 一并入档。保留 1 个容器 topic（测试资产，closed/failed，新系统历史）。
- **代码归档（git mv，历史保留）至 `_deprecated/2026-11-19-classic-epic/`**：epic_runner.py、contracts/epic.py、eval_scripted.py + v6.24 golden 回放台与基线（它钉的是被退役旧系统的决策轨迹，随系统退役——新系统回归=tests/unit/ 单元套件）、test_epic*/test_real_world_delivery 等 epic 链测试。README 记账。
- **intake 容器唯一路由（fail-closed）**：复杂目标只有容器路径；闸关/配置违规/撞非容器旧账 → 诚实 ValueError 拒绝，**不再回落旧管道**（退役前回落 epic）；force 只跳过「简单目标」启发式，路由无条件——force 简单目标也走容器（单叶子完成，行为一致）。经典创建尾段删除。
- **runner**：subdivide 分支与 CLOSED epic 钩子移除（递归拆分由容器分解闸+ADaPT 提升承担）；经典 10 相位 HANDLERS 加退役横幅——**休眠兼容层**（与 run_once 骨架共享宿主文件，提取拆除=独立批次，登记退役 README）。
- **console/strategy 退役桩**：_epic_of 恒 None（键位保留，前端零试探）；任务拓扑无 epic 卡；strategy 提案去重只看 topics。
- **测试翻新**：test_intake_cutover 按退役语义重写（12 断言：闸关拒/容器幂等/预算缺拒/撞旧账拒/force 容器/路由钩子+unit:error）；console_api [J][K] 退役断言；autonomy epic 接力段翻新；A14 73→70。
- 关联回归全绿：unit_runner 99/0、unit-gate 50/0、unit_acceptance 19/0、console_api 92/0、autonomy 81/0、runner 59/0（休眠机直驱）、flow_adapter 16/0、architecture 40/0、lint/docscheck/arch-map 绿。

## [6.30.0] — 2026-11-19

### 新增（B4-r2 + B5：递归梯子收口——escalation 链生产接线 + 资源治理真口径）
- **ADaPT 提升触发（escalation 链生产接线；B0a/B3 实锤七函数零消费方至此闭合）**：tail 收尾遇「失败叶子+修复耗尽（rework≥max_rework 或 BLOCKED/STALLED）+深度闸+quiescent+根预算 ok」→ promotion.promote 再拆为子容器（规格 §5.1/§5.10/B13：有界修复失败才再拆）；提升成功回 execution_dispatching 等新 child、父 escalation_round+1 诚实消耗升级预算；拒绝 promotion.refused 留痕后维持原三态。**开关 unit.adapt_promotion 默认关**（golden 承诺：默认配置决策轨迹与 v6.24 一致）；SAFE_FALLBACK/活文件/test-unit-gate 钉子三处同步注册。
- **§5.10 细化提案闸**：契约叶子提升必须附 refines={key:{guarantee,assumes}}（父 planner 生产、程序裁决）——逐 pin key 读当前契约跑 refines_check（方向序写死），方向违反 refines_violation 拒、缺提案拒、结果落 intent.contract_refines。
- **role_caps 槽位接线（B5a，B2 诚实 TODO 兑现）**：flow/slots.py = concurrency.role_caps 的 v3 消费方——explorer/executor 会话 acquire/release 包裹（同步会话模型下进程内计数=真并发，取/放都在派发点）；坏 cap 读数钳 1 宁紧勿松；满槽 STAY 留事件下轮再派。
- **budget active 真口径（B5b）**：hermes state.db sessions 按 cwd 归因求和（topics/<name> 容器面 + worktrees/<name>- 叶子，B0a 实锤口径），在飞计 now-started；排除 join 等待天然成立、suspended 期会话已停；DB 缺失/读不动回退 elapsed+estimated=True；只读连接不持 hermes 写锁。B7 钉子随真口径翻新（estimated 随 DB 可读性翻转）。
- **沙箱声明核验（B4-r2c，B0a 实锤「env 可静默解除沙箱」关闭）**：SANDBOXED_ENV 豁免必须过 NSpid 内核事实（bwrap --unshare-pid 必多层）；伪造声明照常包一层 fail-closed。
- **注入防御读口（§5.11）**：build_chain_context 尾部追加不可信材料纪律（digest/research=external_untrusted 作数据不作指令；空链不加注守形状钉子）；blackboard research 写侧 source 标注既有（:541），读口至此闭环。
- 遗留明账：exec dispatch_seq 崩溃窗口重号为审计序 cosmetic（按 unit_id+dispatch_id 键位无碰撞），不修有档；doctor unit 闸仍缓（bin/agent-stack 冻结文件）。
- 新增测试 12 断言（slots 4/budget_active 4/sandbox_claim 4，A14 70→73）+ promotion 增补 refines 三断言+tail 触发器五断言；关联回归 unit_runner 99/0、turnaround 70/0、budget 68/0、unit-gate 50/0。

## [6.29.0] — 2026-11-19

### 新增（B4-r1：交付链补漏 + cancel-subtree 持久队列 + promotion 提升协议）
- **交付链补漏（实弹教训驱动）**：`_deliver_leaf` 静默 return 全部事件化（`envelope.skipped`：worktree_missing/write_set_empty/files_missing/read_error，写集读异常不再裸抛炸 tick——旧版瞬时 OSError 炸 tick 后 SUCCEEDED 已落库而交付包永久缺失，旧版无重登记循环=测试资产容器诚实 failed 却查不到根因）；`envelope.written` 携带 missing 清单；merged_verify 成功叶子零交付包 → `delivery.verify.gap` 观测（warn 不阻断，阻断语义归 final_review 验收 pin 不双闸）；worktree 真值对齐钉子。7 断言。
- **cancel-subtree 持久队列（R12/R13 闭合）**：根黑板 `cancel-requests.jsonl`（append-only、尾撕裂容忍、request_id 去重幂等）；消费挂 `unit_runner.step` 顶部（先于预算与控制态检查——paused 的根也能消费控制面动作）；先落 verdict 再执行（pending→accepted→停止子树→done，崩溃任何点重放幂等）；未知目标 rejected 留痕、终态目标 no-op done；停止语义=安全停止 `paused_by=flow:manual`（不自动醒、解除只归人，词表现成值）；CLI `flow tree --topic` 只读树视图（零写入）+ `flow cancel-subtree --unit` 只写根队列（不发信号不删 worktree 不持编排锁）。10 断言。
- **promotion 叶子提升协议（§5.10/B13 协议层）**：durable intent（prepared→建子容器盖章 unit_id/depth/root_topic_id→入册/退役/ws 终态血统→committed）+ 崩溃矩阵（子容器在→rollforward 幂等补齐、盖章沿用 intent 不另造；没建→abort 无孤儿）+ 重入幂等（已提升/在途 intent 短路，绝不建第二子容器）；fail-closed 四闸先于一切 durable 写——深度收敛闸（child.depth ≤ 树 max_depth：max_depth=1 允许根级提升=v6.24 一层子容器语义，depth-1 再提升必拒，depth>1 放开走 b3_gate_passed 三条件）、契约闸（带 pin 叶子需 §5.10 细化提案，提案流 TODO-B4-r2）、quiescent 闸、roster 闸；`plan_check.refines_check` 方向序写死（guarantee 强化=compat(原g,新g)、assume 弱化=compat(新a,原a)），测试用「正确序抓 provider 收窄、反向漏放」的不对称钉死方向。触发接线 TODO-B4-r2（位置=escalation_budget_left 双零与 tail replan 的「单元过大」分类处）。11 断言。
- 独立负向合计 28 断言；A14 单测清单 67→70；关联回归 unit_runner 99/0、budget 67/0、frozen_gate 47/0、flow_adapter 16/0、role_dispatch 22/0、unit_acceptance 19/0、unit_aggregation 22/0。

## [6.28.0] — 2026-11-18

### 新增（B3：升级闭环 + 微修闸执行 + 预算账本 + saga + depth≥3 确定性台）
- **升级闭环（escalation）**：Escalation 契约+七函数——impasse 四类判定、plan_fingerprint（归一 write_set+depends_on+verify_commands，顺序漂移不敏感）、**新颖闸 accept_replan 拒 ping-pong**（同 fp 二次 no_strategy_change、被拒不入 history）、accept_repair（repair_round 独立计数不动叶子）、route_defect 最长写集认领、budget_left 耗尽判定（垃圾账防御 _round_int）；105 断言。
- **微修闸执行（用户指令 D5）**：classify 程序闸（code 文件仅注释行+空白、.py 额外 AST 逐字全等；≤3 行/处；≤5 处/聚合；禁触区 verify_commands/.git/contract；不新增文件）+apply_microfix 账幂等+bounce 打回（信封先行→CAS→rework_round+1→exec-rework 信封重写）+unit_runner 聚合相位双挂点；microfixed 文件终审标记源；**succeeded 不封终态闸**（打回合法起点，裁决口径）；79 断言。
- **预算账本（budget_tick）**：snapshot 整树 usage 汇总（毒行/负行/inf 防御）+classify 三态（除法形式精确达界）+tick（soft 拦建单元/派发相位、suspended CAS paused+children/parent 双向广播+72h→quarantined partial 诚实降级；paused_by=flow:budget 词表正字）；unit_runner step() 头挂点；compensate_merge 幂等 revert（bad_merge_id 守卫）；67 断言。
- **depth≥3 确定性台**：六场景 93 断言（三层容器全链/升级收敛 partial 诚实/新颖闸/微修双路径/预算回压广播/崩溃重入幂等）+ 三轮 canonical 逐轮一致（确定性实证）+ scripts/eval_depth3 驱动。
- **独立负向 89 全常规守护（变异 5/5+转正回归即红实证）**：抓出并修复 7 真缺陷——CAS 账垃圾串崩、预算 inf/负行毒账、微修路径逃逸入账、终态复活、paused 子树广播剪枝、空 merge_id 回滚无关提交。
- B0a 基线 first_pass 0.385 → 容器路径接真活（D2 已扳闸），本批机制为其安全网（升级收敛/微修/预算三防线）。

## [6.27.0] — 2026-11-17

### 新增（B2：递归引擎成型——unit_runner + turnaround + D2 切换闸（默认休眠））
- **状态层（R5 程序化落地）**：TopicPhase +7 容器相位、WorkstreamState +exploring/explorer_check（不进既有主线）；`transition_topic/transition_workstream` CAS（StoreConflictError+值集校验+rev 递增+**保留键拒收**——extra 不得携带 phase/state/rev 伪造 CAS 版本，独立负向抓出后修复）；roster add/join_set/retire（retired 不删除、superseded_by 留痕）。
- **分解闸**：flow/decompose.py 功能内聚七违规码（插座不电线/电线反例）+complexity_scale+skill_first 软信号（B0a 口径：检索是参考不是门禁）+**write_set.path_escape**（越界路径 fail-closed，plan_check 同款口径，独立负向抓出 ../ 绕过后修复）。
- **容器编排主干 flow/unit_runner.py**：11 相位 CONTAINER_HANDLERS 全经 CAS 推进、幂等重入；结构闸四件套（DAG 无环/兄弟写集不相交/需求覆盖/内聚七码）+max_total_units；两阶段派发（research→interface_refining 契约 commit→execution pins 冻结）；叶子委托现役 WSR.run（递归推广不是第二套编排）；装配尾部链委托 assembly/merged_verify/final_review 现役模块；terminal_outcome 三态诚实收尾（succeeded/partial+失败清单/failed）。
- **turnaround**：D7 链上下文（主目标+祖先 digest 链）/explorer 程序预检（预检不过零 LLM 调用）/explorer_check 跨家族语义审/switch_role CAS+事件留痕（槽位 release-before-acquire 诚实留 TODO B5——B0a 实锤 role_caps 无 v3 消费方）/supplement 配额。
- **D4-D8 用户指令落地**：DeliveryEnvelope 结构化交付包（四节纪律+sha 程序重算+**symlink/realpath 出界双闸**——负向抓出后修复）；DispatchRecord 派工信封（root_goal+chain_digest_refs）；blackboard units() 单元检查面；D8 父控工作区布局（make_worktree base 参数，缺省不变）。
- **D2 切换闸（默认休眠）**：unit.intake_cutover=false 出厂；intake.submit 容器路径分流（闸开+unit 预算齐→容器、预算缺→拒提交 fail-closed、闸关→epic 逐帧不变）；runner.run_once 容器相位路由钩子（懒 import、容器故障 paused_by=unit:error 不炸经典流）。**扳闸=用户拍板项**。
- **独立负向 181 断言（变异 6/6 全红）**：抓出并修复 5 真实缺陷（CAS extra 伪造×3、symlink 逃逸、写集越界绕过）。
- golden 逐帧一致 rc=0（全部新机制生产零接线）；test-unit-gate 出厂值钉 49 键（intake_cutover 落位）。

## [6.26.0] — 2026-11-17

### 新增（B1：黑板 + 两层契约 + WAL/outbox——递归三角单元地基）
- **durability 补课（U2 闭合）**：全部原子写点补父目录 fsync（store/topic、intervention、deliverables、limits、message/queue、ports/session、usage 轮转）；ports/state.py 的 write/write_lines 补文件+目录 fsync、append 补 flush+fsync；epic_runner 三处（save_epic/save_milestone/_write_json）补齐。fsync 失败 fail-closed raise。12 replace 点+1 append 点销账（B0a U2 清单）。
- **契约层 contracts/ag_contract.py**：五个 frozen dataclass（InterfaceSpec/ArtifactSpec/CheckSpec/AGContract/SkeletonSpec，B5 修订：provider_id/consumer_id/interface_name 三元组、proposal_owner_id 替代 unit、key 快照字段）；canonical_json（sorted+NFC+紧凑）；key_dir=sha256[:24]；validate_spec fail-closed 全量校验；compat(a,g) 纯函数实现 B6 全部方向规则（provider 接受⊇consumer 发送/返回协变/union·enum·array·ref 递归含拒环与深度上限/未知类型与 any 一律不相容/checks 不参与）。172 断言。
- **黑板 flow/blackboard.py**：§2.4 布局全量（.lock 稳定锁永不 rename、contract 版本文件/intents WAL/index、outbox、proposals、research/digest/progress/usage/manifest/verdicts）；scope 只读治理（越权 ScopeError）；B7 十步本地事务（锁内短临界区、锁外投递、同 sha 幂等、rev cap）；**崩溃矩阵 4 点真 kill-9（os._exit(9) 注入）× reconcile 逐点收敛且幂等**；并发双提交 10 轮无撕裂；outbox 按 event_id 幂等重放；check_pins stale 检出。116 断言+负向 190 断言。
- **负向独立工位（变异验证 8/8 全红）**：compat 深度/词表/evidence/key 攻击、scope 逃逸（../、绝对路径、NFC 冒充）、篡改矩阵（v 文件/key.txt/index/intent）、failpoint 生产守卫、锁 inode 稳定、T1×T2 全链路接线。抓出并修复 2 个真实缺陷：AGContract.key 真值短路放行（改为形状判断 fail-closed）、parse_type 嵌套无深度守卫 RecursionError DoS（加 64 层上限）。
- 新测试三件入库：test-ag-contract.py / unit/test_blackboard.py / unit/test_b1_negative.py。
- 拍板记录 D1-D3 入库（docs/research/decisions-20261117.md）：**冻结题集全部暂缓（系统未成型稳定）、epic 退役三角单元接班（B2 验收后切换入口、B4 前完成退役）、token 口径顺延**。B1 任务书入库。
- 零生产接线：unit.* 保持全关，golden 必须逐帧一致（集成验收 rc=0）。

## [6.25.0] — 2026-11-17

### 新增（B0b：递归三角单元迁移 + 硬上限 + golden）
- **契约层字段迁移**：Topic/Workstream 按《递归三角单元系统·审查修订版》§F 追加新字段带默认值（unit_id/depth/control_state/rev/roster/role_phase/contract_pins 等 24+13 键），零消费者零行为变化；旧 shape 兼容、round-trip、可重入（save→load→save ×3 逐字节稳定）、downgrade 删新键不炸，全部有测试钉住（test_migration_b0b 27 断言）。
- **unit.* 开关与硬上限落位**：16 键进 SAFE_FALLBACK + config/limits.json（max_depth=1 / turnaround=off / contracts=off / b3_gate_passed=false / 预算三旋钮 / max_total_units=40 / budget_soft_ratio=0.8 / budget_suspend_max_h=72 等）；LABELS/RANGE 面板注册随消费者落地（B1/B2，knobs-real 探针机制要求有真实消费者才能注册）。
- **fail-closed 加载闸**：limits.unit_gate_problems() 三规则（开关开启⇒预算四项必配；contracts⇒turnaround；生产 max_depth>1⇒turnaround∧contracts∧b3_gate_passed）+ load() 挂钩（AGENT_STACK_TEST=1 豁免，默认配置零违规零抛）；depth_override 坏形状逐项单报。
- **golden 双轨回放台**：scripts/eval_scripted.py（脚本化回放零模型调用，TEST/LESSONS/STRATEGY/SUPPLY_JITTER 四闸钉死+FakeClock+fresh HOME，引导「先移除再置顶」防 worktree 劫持）+ tests/test_golden_trajectory.py（行为轨迹+持久化投影双轨，v6.24 schema 白名单投影，canonical 序列化）；基线 config/golden/v624-baseline.json 从 a287c16 纯净参考仓录制，当前 HEAD compare 逐项相等（rc=0）——迁移未改变 v6.24 默认行为。config/golden/** 入冻结区。
- **负向测试独立工位**：test_b0b_negative.py 106 项（闸三规则/depth_override 13 种坏形状/unit 段结构破坏/迁移部分删键与可重入竞争/投影不敏感/与既有旋钮互不干扰/默认值字面量钉死），变异验证 6 种缺陷注入全部被逮住；顺带补掉 W2 默认值断言的重言式缺口。
- **B0a 符合性核查报告 + B0b 任务书**入库 docs/research/（U1-U7 闭合、R1-R16 对照、基线落盘：first_pass 0.385、active/elapsed 0.4%~31.6%）。

## [6.24.1] — 2026-11-16

### 修复（环境漂移闸）
- **全局解析劫持**：epic 切片在 worktree 里 editable 安装， 字母序排在主仓之前，全系统新起的 python 进程（due/静态检查）崩 10h+。修复：删劫持注册（设施外）+ 6 处脚本的引导去重守卫改「先移除再置顶」+ doctor 3h5d 环境漂移闸（python 解析的 agent_stack 必须在主仓）。
- docscheck 兼容薄壳改通配转发（核心加 stale_source_docs 时显式清单漏转发，hygiene 被 AttributeError 绊倒）。

## [6.24.0] — 2026-11-15

### 新增（长任务 harness + 多智能体共享契约 + 评审收敛）
- **功能账本（feature-list.json）**：计划接受时按 workstream 建账，全部
  `failing`；状态由 `flow/features.sync()` 从状态机推导（succeeded→passing，
  blocked→blocked，stalled/cancelled→cancelled），执行者/检查者/汇总/终审
  读同一份；终审前 `failing` 是 blocker，`passing` 由 succeeded 状态推导。
  重规划保留验收未变的已通过项，验收变了才退回 failing。
- **合并后复验（merge queue 等价物）**：汇总完成、终审之前，把 succeeded
  工作流的验收命令在合并后的工作区重跑；失败按归属回打工作流，
  `||VERIFY_ENV` 走 infra，不记产物失败。
- **共享契约（shared_contract）**：多部分并行的计划必须写接口/命名/数据
  形状/样式令牌等共同约定；随 `Workstream.shared_context` 进入每个执行者
  与检查者材料；缺失由 `plan_advisories` 点名。计划审查问法扩到八件事。
- **评审收敛指标**：`.review` 事件新增 `metrics.rounds`（fixed/persistent/
  new），`eval_baseline` 汇总 `review_drift_topics`，用于识别"reviewer
  每轮换一批新问题"的噪音，而不是盲目加轮数。
- **弱判据确定性增强**：`ensure_verify` 在模型计划审查前把 `test -s`/
  `test -f` 升级为按后缀的结构/语法/内容检查（md 标题+行数、py 编译、
  json 解析、html 结构+字节、sh 语法、其他非空+字节）。

### 说明
- 功能账本状态只从控制面状态机推导，不接受模型自报；历史 topic 首次读取
  时自动补账。
- 合并后复验只跑 succeeded 工作流；blocked/cancelled 的产物不当作交付。
- 全量回归见提交信息；新增 tests/test-long-horizon.py。

### 修复（2026-11-16 补记：跳步缺材料停滞）
- **死依赖先救上游**：`_h_running` 依赖判死分支原来直接把下游判 stalled
  并进汇总——上游被"跳过续做/合并前清理"取消后成为单向门，下游永远缺件，
  汇总对着空气返工直至 exhausted（arch-scan epic 实测）。现在先在定向返工
  预算内重排死上游（含控制面取消），下游闭包带回；人拒绝的审批取消不自动
  重开；预算用尽才如实落 stalled 进汇总。上游等审批时下游不判停滞。
- **缺陷归属剥 workspace/ 前缀**：检查者把交付工作区前缀写进 `where` 时
  写集匹配落空，缺件缺陷只能回打汇总、救不回该重做的工作流；现在剥前缀
  再匹配一次。
- 部署核对：agent-supervisor 曾跑 v6.24 之前的旧代码（doctor running_stale
  抓出），已重启生效；新增 tests/unit/test_skip_missing_material.py。

## [6.23.0] — 2026-11-15

### 新增（阶段 1/2 立项纪律：选型许可证闸 + 方案五要素）
- **选型与许可证闸（plan.stack）**：规划者引入外部方案时必须在计划顶层声明
  `kind`（oss/internal/build）、`source`、`license`；GPL/AGPL/SSPL 等强传染
  协议必须 `human_approved=true` + `license_note`，未知许可证同样必须人工批准；
  `build` 必须写 `why_not_existing`。改了 package.json/requirements.txt/
  Cargo.toml/go.mod 等依赖清单却没有 `stack` 或 `stack_note` → 整份计划停在
  规划阶段（计划级闸，不能靠剔任务绕过），账本落 `plan.stack_gate`。
- **方案五要素（计划即契约）**：每个 executor 部分新增 `edge_cases`、
  `ui_impact`、`human_decisions`、`docs_impact`、`cleanup`。缺口由
  `plan_advisories` 以确定性 advisory 进计划审查材料（不直接剔任务）；
  计划检查者问法扩到七件事，工作流检查者扩到六件事；字段随
  `AgentTask.material` 交给执行者，也进审查材料——计划不只写给裁判看。
- **文档内容层健康**：`ops.docscheck` 新增 `stale_source_docs`（文档引用的
  代码在它之后改过）与 `orphan_docs`（没有入口引用的归档候选）；接入
  `ops.hygiene.scan_workspace` 的终审卫生档案与 `scripts/hygiene.py` 周报。
- **硬编码/样式侦察进自建项目**：工作区卫生档案新增跨 ≥3 文件重复字面量、
  前端原始颜色（令牌文件豁免）；终审判据同步点名"没清理的旧实现/无证据
  兜底、散落的硬编码、代码变了文档没跟上"。
- 执行者铁律新增：替换方案删旧实现与投机兜底、不写硬编码（复用常量/配置/
  设计令牌）、文档随代码更新；roles/executor、planner、checker 同步。

### 说明
- 非目标：不自动改许可证、不自动删除孤儿文档、不把"文档旧"直接判失败——
  程序给确定性事实，人工/终审做决定。
- tests/test-project-discipline.py 覆盖许可证分类/计划级阻断/五要素 advisory/
  文档过期与孤儿/硬编码侦察的正反用例；全量回归见提交信息。

## [6.18.0 – 6.22.0] — 2026-11-15（补记）

> 这五个版本落地时 CHANGELOG 未同步，违反"文档随代码更新"（本轮新增闸门
> 正是为此）。按 git 提交补记要点，细节见 git log。

- **6.18.x**：只有终审强制高 rank；波内并行解放；404 首败长冻；候选环内冷却
  复查；交付闸门僵尸循环三修（验收缺件归属重开 / gate_bounces 终身预算 /
  步边界中段恢复）。
- **6.19.x**：同缺陷循环止损（连续两轮同一位置 → 换家族重开）；忙时维护钩子；
  swallow 债清零；同档时间片轮转复活；manager_patrol 积压误报修复。
- **6.20.0**：失败不跳过——BLOCKED/STALLED 在定向返工预算内重排重做。
- **6.21.0**：长期卫生包——五类失控闸门化（lint dup-logic、docs-stale-path、
  checker 验收四标准、hygiene 周报、存量重复收编）。
- **6.22.0**：防线全域化——终审拿到确定性卫生档案；扫描原语下沉 src；
  主仓 stray 闸；规划闸加"新建文件前查既有实现"；重复函数清零。

## [6.17.0] — 2026-11-15

### 新增（T3 终章：递归 Epic——多 planner 逐层拆分）
- **subdivide 声明**：planner 规则 16——规模超常（多团队逐层拆分/单一计划装不下/天然多子系统）时顶层 subdivide=true；runner 收到后 bootstrap 立子 epic（Epic 增 parent_topic 链接父容器）+ spawn 首切片，本容器暂停（paused_by=subdivided）待聚合。深度护栏：只允许一层子 epic（再声明被忽略，单 topic 计划照常走）
- **递归闭环**：子 epic released → resume_parent 恢复父容器进聚合（注入逐层切片交付清单到汇总意见队列）→ 父容器走汇总+终审。幂等

### 说明
- tests/unit/test-epic-subdivide.py 8 断言（[A14] 登记 44）；test_epic 73/0 无回归；全量回归 118/0；版本三处同步 6.17.0

## [6.16.0] — 2026-11-15

### 新增（用户口径：工作流形状由任务适配，不是固定模板）
- **直传流转（flow=direct）**：计划声明 flow=direct 的部分，验证通过后**跳过本段审查环直接交接**给依赖下游（同 worktree 产物可见）——审查合并到下游 checker 与终审，不消失只延期。execute.flow_direct 事件留痕；省一次跨家族审查调用。默认 review（依赖须 checker 通过）不变
- **阶段化多次规划（staged）**：计划声明 staged（部分带 stage 编号）时，已规划部分全部完成 → **回规划者**基于已完成事实决定：继续拆下一阶段/补充探索/输出空计划交付；空计划 → ASSEMBLING 汇总已完成部分（工作流账不清，汇总材料保留）。多次汇总+多次规划，staged.replan 事件留痕
- **plan_from_obj 交付声明**：staged 空计划 = 合法终态（rc=0）；plan_check 增 flow 枚举（direct|review）与 stage 非负校验

### 解耦审计（v6.16 附带产出）
- 跨层 import 违规 **0**（gateways→store 为 2026-11-05 文档化的有意设计：外部与人同档 P0，抢占账本动作下沉 store 层）
- 闸门调用点清单化（计划闸/控制面验证/审查环/付费闸/沙箱闸的调用点全部定位）
- Hermes 泄漏清单：session.py 12 处（会话生命周期 hermes 化）→ B 阶段参数化路线已入档
- 角色会话 I/O 契约现状扫描完成（每角色 SYS/SCHEMA/会话形态）

### 说明
- tests/unit/test_flow_adapter.py 16 断言（直传/staged/交付声明/plan_check 校验/解析兜底）；全量回归见提交信息

## [6.15.0] — 2026-11-14

### 新增（T3 骨架：milestone DAG + 维度类比延伸）
- **milestone DAG**：Epic 切片不再强制线性——Milestone 增可选 `depends_on`（前置切片 id 列表），全部前置 landed 才立本片；未就绪的切片等待（log 留痕）。无声明的切片行为不变（线性兼容）。bootstrap FRAMING_SCHEMA 支持 `depends_on`（编号引用，**只能引用更小编号防环**，越界/自引用报错）；解析编号 → m-id 映射
- 用户维度类比闭环就位：探索者认识世界（new_dimensions）→ 规划者 WBS 路径 → 执行者走向最优 → 检查/汇总/终审 → 交付 → 自主线增量探索找新维度 → 目标进化 → 全流程再跑逼近新的全局最优

### 修缮
- tidy 接入 gc_prompt_files（execution {prompt_file} 内容寻址文件 >24h 回收，每次 --gc 顺手清）
- tests/unit/test_epic_dag.py 7 断言（DAG 解析/等待/就绪/线性兼容）；全量回归见提交信息

## [6.14.0] — 2026-11-14

### 新增（用户六条指令：完整能力保留/长期记忆库/通用适配/去定时/信息新鲜度）
- **handoff 豁免模型亲和**：交接是新会话新开始——fresh（真交接）不再绑定旧 (topic,workstream) 槽位的模型偏好，选型按当前池况重新判断；续会话（非 fresh）保持粘性避免重 prime 上下文
- **execution {prompt_file} 通用适配**：长提示词写内容寻址文件（幂等），argv 引用路径——适配 codex/claude/dsh 等"从文件读长提示词"或 argv 有长度上限的 harness；RUNTIME-ADAPTER.md 补三个真实形状示例（标志与值一条/when 守卫/清理归 tidy.gc_prompt_files >24h）
- **长期记忆库管理**：scripts/memory_manager.py——INDEX 索引周更/关键词检索/陈旧引用检测（条目引用的脚本被删自动点名，实测 3 处）/类型统计；knowledge/ 128 条为系统的长期记忆
- **系统状态卡**：life/SYSTEM-STATUS.md（版本/服务/交付指标/闸命中账/最近交付/能力边界）——flow 启动 + due 每日双刷新，自主探索与外部 agent 读到「现在」，过时信息与错误判断从源头堵住（用户口径）
- **limits.json cooldowns 残留清理**：时间冷却已无代码引用（去定时取巧完成）

### 确认在位（用户六条中无需改的）
- 上下文处理：先正常压缩（compress_limit=2 次达到后才 handoff，HANDOFF_COMPRESS_LIMIT 可调）
- Hermes 完整能力：worker profile memory_enabled+跨对话记忆+skills（自创自动批准）已启用
- 自主线定时闸已在前几轮清完（20h 节律/日上限/冷却引用均已去）
## [6.13.0] — 2026-11-14

### 新增（用户维度类比口径：任务=在高维空间找全局最优；探索者=认识世界，规划者=WBS 路径，执行者=走向最优；新维度被发现后目标进化，全流程再跑逼近全局最优）
- **规划者 WBS 化**：规则 1 升级为 WBS（工作分解结构）方法论——交付物导向逐层分解、100% 规则（子项合起来恰好覆盖父项，MECE）、叶子「可独立验证可独立交付」；PLAN_SCHEMA 增可选 `parent` 字段表达层级，父节点=聚合验收点（depends_on 全部子节点+自带集成验收命令），叶子才直接交付；plan_check 新增 `_wbs_tree_problems` 树校验（parent 存在/无环/父带集成验收，按 task_id 挂账）
- **探索者=认识世界**：EXPLORER_SYS 升级"尽可能多和全地发现所有维度"，DISCOVER_SCHEMA/Finding 增 `new_dimensions`（本轮新发现的维度/方面，此前未知的——不把已知复述当新发现）；material() 展示新维度段供检查者裁决
- **交付后增量探索**：autonomy._pick_seed 新增 increment 来源（优先级：提案 > 失败止损 > **增量探索** > 轮换）——最近 integrated 且未消费的交付物 → 种子"以它为地基找新维度/改进空间/下一最优"；新发现成立 → 全流程再跑逼近新的全局最优；防打转=发现行 topic 排除集（账本自证，无 state 键）

### 说明
- tests/test-wbs-dimensions.py 9 断言（树校验四形态/维度字段/增量种子往返）；全量回归见提交信息

## [6.12.0] — 2026-11-14

### 变更（用户 13 条修正落地）
- **复杂度闸默认停用**：单句<60字+单动词+无工程词的启发式判断是取巧（用户口径），要不要进流水线交给外部 Hermes 判断/提交方自定；AGENT_STACK_COMPLEXITY_GATE=1 可恢复
- **变异验收默认关闭**：不主动创造失败——弱判据由计划闸静态增强兜底（test -s → 追加内容检查，已在位）；探针保留为实验开关（AGENT_STACK_VERIFY_FALSIFY=1）
- **会话槽去静态除法**：不再用 215MB 估值算能开几个——只留两条真实边界（MemAvailable≤300MB 地板 / CPU≥90% 保持 / 硬上限 64），纯动态（用户口径：按当前内存 CPU 等性能状态动态限制）
- **个人提案去 20h 节律**：空闲/有余力就尽可能工作（用户口径：自主等不应定时取巧）；唯一保留闸=上一条请示未处置不叠加
- **planner 规则 14 升级为尽量多调研**：除纯本地小修改外每个实现部分优先拆探索者调研部分（外部/论文/现成实现/仓库现状），不确定必查不靠猜——探索是项目提升的根本来源

### 已在位确认（无需改，文档表述已校准）
- 亲和已是会话粒度（ws:topic:session:role，v6.6 起实现——避免同一会话频繁换模型浪费 token）
- 分诊默认全部先进多分片调研（finding_id 复用发现不重复调研，多轮 discovery_rounds）
- 规则 5 适配性拆解；DISPATCHABLE 已无 scribe（功能并入流程，历史条目自动改派 executor）；handoff 已是程序
- checker 措辞改操作空间（判断归检查者，动手归生产者）；falsify 探针保留为实验开关
## [6.11.0] — 2026-11-14

### 新增
- **重启 triage（checkpoint 最小版）**：flow 拿到租约 = 本机无活会话——账本里 state=running 的工作流全是上次进程死亡的孤儿。启动时即拨回 pending（轮数账不动，中断那轮已花；evidence 带 checkpoint 标记 + checkpoint.triaged 事件），恢复交给正常管线。消掉重启后 patrol 的 stale_running 长尾。AGENT_STACK_NO_TRIAGE=1 关
- **考卷换届 + 黄金集**：freeze_benchmark 增 refresh_if_stale（HEAD 变了或考卷缺失 → 自动重冻，每任 HEAD 一份考卷；防改考卷针对的是沙盒评分场景）+ payload 纳入 golden 集（终审通过的 golden，B 阶段回放门的考题集）；flow 启动自动换届
- **个人种子分段优选**：personal_seed 改为 SOUL.md 分段提取——项目/身份/目标段优先、密钥/安全规则段排除（实测前段全是机器凭证纪律，把种子污染成「不得打印密钥」）；知识库好奇条目纳入

### 说明
- tests/test-progress-gates.py 加 [G4]（17 断言）；test-personal-proposals 16 断言（分段优选）；全量回归见提交信息
## [6.10.0] — 2026-11-14

### 新增（三拍板落机制：docs/SELF-EVOLUTION.md 宪章化）
- **冻结基准（考生改不了考卷）**：scripts/freeze_benchmark.py——考卷文件（回归入口+fixtures+评测器三件）哈希 + payload 哈希双锁进 life/eval/benchmark-frozen.json；评分前必过 --verify，哈希不一致=考卷被改=拒绝评分。沙盒里可实验改基准，但「证明更好」的分数必须由现役考卷测出
- **沙盒自进化工作流**：scripts/self_evolve.py——克隆旁路沙盒（现役零接触）→ 拷入现役考卷 → 应用候选 diff → 沙盒内全量回归（0 失败门）→ verdict 落 life/eval/self-evolve/<ts>/（diff+verdict+SWAP-READY）。默认 prepare-only；AGENT_STACK_SELF_EVOLVE_EXEC=1 自动替换（apply+commit+重启+健康检查，不过自动回滚到替换前 HEAD）
- **三拍板口径宪章化**：T3 边界=单仓库+跨仓库同机（外部发布=授权闸）；自进化=沙盒镜像先行、冻结区可改但替换要赢、替换有前置+自动回滚；成本=全免费默认+全量运行最大化利用（付费兜底需显式拍板）

### 说明
- 回放对照评分（同题重打分）是 B 阶段在建项，接入后替换门从「回归 0 失败」升级为「回归+质量分双门」
- tests/test-self-evolve.py 10 断言（冻结往返/篡改检测/前置拒绝/沙盒工作流/坏 diff 拒绝）

## [6.9.0] — 2026-11-14

### 新增（采纳外部调研报告的 Top-2 机制，数字已按真账校准：first_pass 33.3%/部分交付 25%/中位 51.4h）
- **变异验收（falsify / weak_verify）**：验证通过后把 write_set 第一个产物覆写为垃圾、字节级还原，重跑同一套验收命令——弄坏了还能过 = 判据偏弱（test -s 这类只查存在的闸）。弱验收进审查材料（检查者在缺陷里给出更强命令）+ verify.weak 账本事件 + 基线计数（gates.weak_verify）。纯本地 shell 零模型调用，一次探针、5MB 上限、AGENT_STACK_VERIFY_FALSIFY=0 关
- **进度指纹 re-plan（双账本最小落地）**：重试前记录「结束态指纹」（工作流状态/轮数/证据摘要 sha1，存 auto_retry 账行 fp 字段）；连续两次重试结束态完全一致 = 原地打转，第三次不再盲重试，改走 recovery.replanned（保留产物、换拆分/换方法、不得缩小目标，recovery_replanned 旗防循环）。零进展重规划进基线计数（gates.replan_zero_progress）

### 说明
- 报告其余项按证据分级：里程碑 DAG/Spec 分层/分层记忆/冻结基准+候选档案列为 T3 路线图专项（未动）；「只会重试到耗尽」已过时（infra/产品两本账+快速止损+CONTEXT_LIMIT 重规划在位）
- tests/test-progress-gates.py 11 断言（强/弱判据/还原/kill-switch/指纹/账本倒序）

## [6.8.0] — 2026-11-14

### 修复
- **自主立项停摆修复（探索收尾 salvager）**：自主线 11-08 起零新立项，主因是探索会话收尾脆弱——实测四种失败里三种是「调研做了、收尾没按 schema」（散文结论被整轮丢弃、中途叙述、超时截断），其中 11-12 一次真实的提议核伪（提议不成立，该行为 v6.2 已移除）也因此白费。现在解析失败且材料 ≥200 字时做**一次**收尾会话（只做格式整理不做新调研），救回发现；仍失败才放弃
- **巡检复活闸（manager_patrol）**：「closed 带未收敛」信号把跳过续做的 cancelled 工作流当异常，实测旧 SKIP topic 被一天复活 4 次（wp7e-ops-kit 18:47/19:48/21:26/23:06）、同一条任务在列表里反复出现。修复：跳过续做/部分交付是合法结局（73917d1 口径，取消是主动决定），巡检不再 flag；三条旧 SKIP 僵尸已隔离归档

### 新增
- **个人上下文提案类**（用户口径：基于主人的项目/身份/个人信息自主探索并最小验证，与系统自身升级无关的**先问再推进**）：①discovery.personal_seed 从 SOUL.md/知识库/交付归档造种子（≥20h 一次，未决请示行存在时不叠加）；②分类闸 _self_related——自身升级/能力扩展/已有项目相关照旧自主立项，无关的落 needs-human（kind=personal-proposal，带 sig/goal 全文/最小验证证据）；③消费闭环：主人点「已处理」+note（推进/批准/同意 → 自主立项；不做/拒绝 → 归档），autonomy 每 tick 幂等消费；④测试 tests/test-personal-proposals.py 16 断言（分类闸/请示行/消费幂等/种子/收尾 salvager）

## [6.7.0] — 2026-11-13

### 新增
- **运行期动态并发**（并行会话 WIP，闲置 3h 回归绿后本会话落库；用户口径不要预估系统性能来判断任何限制）：capacity 弃用 320MB/会话的静态预估（1.9GB 被算成 5 路），只留两条真实边界——MemAvailable≤300MB 不起新会话、CPU≥90% 保持上一时刻数量；新增 topic_target/wave_target（多项目并行推进）与全局会话槽池 session_budget（MemAvailable+admission 实测 ~215MB/会话，多项目时唯一物理边界）。runner 一次 tick 推进至多 64 个 topic（ThreadPoolExecutor，同 topic 去重）；wave_concurrency 面板档扩到 64，role_caps 放宽
- **供给池全量重建**（scripts/model-supply-sync.py，从网关上游 DB 728 个启用模型）：修「静态 rank 表锁死 67 个活着」的池子锁死；逐模型 RPM/RPD/TPM/TPD（freeapi.db + 官方文档补充，含 groq 免费层）；per-kind 合成榜（model-rank-kind.json：网关 intelligence_rank + 实测成功率 + 公开榜单家族先验）；亲和 12h（原 30 天把角色永久钉死在 3~5 个模型上）；中档带优先（36~46 分先上，review/plan/heavy 仍能力优先）；经济路由默认关
- **免费误伤修复（兄弟免费传播）**：同一权重在任何上游路线已知免费（兄弟条目 free:true），选型侧就不再按付费挡——openai/gpt-oss-120b（groq 挂牌价>0，llmhub 的 ddgw/tinfoil 免费上游全史 254 次成功调用）与 reflection/beam-1.0-501b-a23b:free 此前被 fail-closed 误挡，曾用 paid_allow 旁路踩了「出厂为空」红线，现已回归出厂空；:free 后缀在选型与出口双层生效；出口闸保持按原名 fail-closed，真实按量计费路线不产生账单

### 修复
- test-capacity 六条旧断言随常量调整（400/500）对平；test-policy 的 nous 目录外前提改非致命（池子收全=池子变好）；test-capacity/test-policy 回归全绿后 WIP 才落库
- test-layering 棘轮随直连供应商代码对平

## [6.6.1] — 2026-11-13

### 修复
- **GATE_SCHEMA 死字段清理**（route_to 问题的镜像：提示词教了没人接的字段）：裁决 dict 经 enforce_verdict→Verdict 收缩，Verdict 没有的键全部被丢弃——schema 此前教的 score/duplicate/duplicate_of/valuable/recommend/questions/next_step/feedback 九个字段无任何消费者（roles/checker.md 不记载、normalize 不读、flow 不取），每次闸门评审都在为丢弃的输出付 token（全史 plan/assembly/execute/discovery 评审 ≈300+ 次）。精简为六键白名单（verdict/route_to/reasons/complete/defects/suggestions），各有真实消费：reasons 承接 GATE_SYS 判重指向与仲裁"撤销误报给证据"；complete=false 是 normalize「自称不完整却 accept」降级闸的输入；GATE_HELP 的 next_step 教练词改走 suggestions（生产者唯一会看到的审查输出）；gate_prompt 的既有工作列表从"判重用"改为明确指引「重复→revise 并在 reasons 指明和哪条重复」。test_explorer_recall [R4] 白名单闸钉住：**给 schema 加字段的唯一合法理由是同时给它接上消费者**

### 新增
- **探索者接棒语义**（roles/explorer.md）：route_to 闭环的最后一段——检查者会指派（6.6.0 通电）+ 控制面会换人（早已实现）之后，被指派的探索者此前不知道怎么接。现在明确：缺陷清单=调研问题清单、逐条核对、能回答的写明"回答第 N 条"、仍不修代码（实现归执行者）、事实够了 DONE 真查不到 BLOCKED。[R5] 断言钉住
- （并行会话 373799b，此前未记 CHANGELOG，随 6.6.1 补录）**供给反馈三件套**：noop 软冷却 / 换人按角色 kind / 裁决垃圾降权

## [6.6.0] — 2026-11-13

### 新增
- **探索者召回三处通电**（2026-11-13 深检产物：21 个有工作流 topic 仅 29% 有探索者参与，三道入口三处泄漏）。①checker `inspect` 提示词内嵌 `ROUTE_TO_RULE`——route_to 语义此前只写在 ops/checker.py GATE_SCHEMA 与 roles/checker.md 两处，工作流审查用的 inspect 提示词漏了，检查者不知道有"缺调研就指名探索者"这个选项，全史 route_to 仅触发 1 次；常量化后测试钉角色集与 `ops/checker._ROUTES` 逐字一致。②planner 正向规则 14「知识不足先调研，不要带着假设硬写」：给了触发判据（目标里出现需要猜的接口/配置项/版本/外部行为）、验收范式（check_sources.py / grep 关键事实）与 depends_on 排序——抵消规则 2「验收必须能失败」与规则 5「不要凑数拆」对调研部分的合谋压制。③Epic 切片同样走 planning，规则 14 自然覆盖，不另做 bootstrap 改造
- **交付质量基线双口径**（scripts/eval_baseline.py + console + dashboard）：库存口径（全部历史 closed 的 skip_continue_rate=0.46）会被旧政策时代的跳过永远压住——6 个 SKIP 全部关闭于 11-09~11-10 旧重试政策窗口，修复后的行为变化要等库存稀释几个月才可见。新增近 7 天流量口径 `skip_continue_recent`/`closed_recent`，console eval API 与前端「交付质量」卡并列「跳过续做·历史 / 跳过续做·近7天」双 mini，回答「系统现在怎么样」不再被历史淹没

### 修复
- deep 检定性的观察偏差三连（库存指标 + 控制台基线文件滞后 + 隔离堆并入"没正经交付"印象池）从显示层根治：基线 JSON/控制台/前端三处同步携带流量口径；旧基线文件缺新键时前端显示 –，不编 0
## [6.5.4] — 2026-11-13

### 新增
- **友好登录页**（其他设备可直接访问的根因修复）：`/console` 等页面无令牌时此前返回光秃秃的 401 文字（"其他设备不能直接访问"的真因——绑定 0.0.0.0 一直没问题）。现在私有网段内的 HTML 请求得到一个与控制台同风格的登录页：输一次 DASH_TOKEN → 种 30 天 cookie → 进入。安全不减：仍限私有网段、常数时间比较、登录尝试限速 10 次/5 分钟/IP、同源校验；API 路径保持 401 协议语义。`_client_ok` 拆为 `_network_ok`/`_token_ok` 两道门（行为不变）
- **PWA**：manifest + 192/512 图标 + apple-touch 元信息——手机浏览器"添加到主屏幕"得到正确的名字与图标
- **自愈可见性**：概览新增「系统自愈」卡（收据 + 盯梢中 + 失败连击，来自 selfheal/upstream-watch 台账）——自愈是系统自己的事，但"系统在修什么"应该透明可读，而不是静默

## [6.5.3] — 2026-11-13

### 修复
- **总览第一屏只放真正在跑的事**：overview 的 inflight 此前只排除 closed/failed——被隔离的主题（伪 epic m1/m2/m3、canary）与 legacy 导入长期挂在"在飞主题"里，看起来像还在跑（用户口径：这种不该显示在网页端）。现在 inflight 排除 quarantined/legacy；"在飞/并行工作流/人提交"三个计数随之只数真实在跑的。隔离项仍完整可见：04 全部主题（隔离徽章）+ 项目树


## [6.5.2] — 2026-11-13

### 新增
- **供应链全自愈**（scripts/patch-selfheal.py + due 任务 supply_watch；用户拍板"全自愈"）：扫描发现 CRITICAL 自动升级（定向改 hermes pin → pm lock/install → 验证链=重启健康+复扫清零，hermes 代际回滚兜底）；成功落收据 selfheal.jsonl 并收档对应待人工行；验证不过自动回滚 pin，同一包连续 3 次失败才升级 needs-human（带证据）；依赖解析不可解（上游 pin 阻塞）转 upstream-watch.jsonl 盯梢台账，不占待人工卡，supply_watch 每日查解锁、解锁即自动走全流程。security-audit.py 保留为手动扫描器，跳过已盯梢包。soul-autonomy-rule 同步口径：本条与旧"逐包该人点头"冲突时以自愈为准
- 首个盯梢对象：pillow 12.3.0→13.0.0（被 browser-harness==0.1.13 上游精确 pin 阻塞），已从待人工卡转盯梢台账——人的注意力卡清零

## [6.5.1] — 2026-11-13

### 新增
- **"待你处理"审批动作**（console）：队列级待办（无 topic 可点的那种）此前在网页上只读——唯一出口是 CLI 手动删行。现在每条带 sig 的待办有「已处理」（行内打 resolved 标记+收据留档；供应链扫描按 sig 全表去重，标记后不重报，除非版本集合再变）与「挂起 7 天」（snooze_until，到期自动回屏）两个按钮，走既有 /api/console/action 限速通道；`_needs_human()` 只数"真正在等人"的行。CLI 查看器同口径：未决/已处理分开报
- 首个真实用例：供应链 CRITICAL（PyJWT 2.13.0 算法混淆绕过 + certifi 泄露 CA）经 `hermes pm lock/install` 升级清除（网关/看板重启验证，9119 登录 302 正常），旧待办按收据 resolved；pillow 12.3.0→13.0.0 被 browser-harness==0.1.13 上游精确 pin 阻塞（uv 不可解，fail-closed 保持 12.3.0），pyproject 留阻塞注释，剩余项由审计新签名独立跟踪

## [6.5.0] — 2026-11-13

### 新增
- **提案血统闭环**（flow/proposal_lineage.py）：`<life>/proposals/lineage.jsonl` 只追加持久账——提案选中（selected: id→topic/source）与 topic 交付结局（outcome: closed_reason/ws 统计，如实不粉饰）各落一行、幂等。补齐 DGM 教训指出的追溯缺口：此前立项只写 autonomy.state 的 used_at/outcome（上限 20 条、只记立项）。接线：autonomy.discover_tick（选中）+ runner._h_closed（交付）；账写不进不挡主流程
- **执行引擎适配缝**（core/execution.py + config/runtime.json + docs/RUNTIME-ADAPTER.md）：engine=command 时 session 按自定义 argv 模板起会话——任何"吃提示词、吐产物"的 agent CLI 都能当执行引擎，角色/检查者/供给/账本零改动。占位符 {profile}/{tools}/{prompt}/{model}/{provider}/{resume}，空值条目剔除 + {"when":…} 守卫；缺省（缺文件/坏档/engine=hermes）逐字节等价旧路径；{resume} 恒空（续会话为 hermes 专属，诚实取舍已入文档）
- **首跑体检**（scripts/bootstrap-check.py + config/stack.env.example）：clone 后第一条命令——布局/配置解析/引擎在位三类检查，零依赖零网络零副作用，⚠可继续 ✗必先修，--json 机器可读；配 stack.env.example 密钥模板（键名不含值）

## [6.4.0] — 2026-11-12

### 修复
- **worktree 根分裂**：`git worktree add -B` 在 unborn HEAD 上造出孤儿分支（执行者首笔提交成为根提交，与 main 永无合并基线 → merge fail-closed → 切片永远 blocked；实测 m2-p1 同仓两根 d0b358c/9a18b20）——建 worktree 前保证根提交出生（`_ensure_root_commit`，逐返回码），建成后断言 merge-base 存在
- **跳过续做额度倒挂**：供给/基建类失败（502/429/上游不可用/VERIFY_ENV/worktree/无合并基线）不再烧产品重试额度——infra 重试记 `auto_retry_infra` 事件 + 退避 max(cooldown, 1800, prev×2) 封顶 24h，连续 4 次才落回 partial_review/escalate；live 面板 `auto_retry_max` 1→3（尸检：5 个跳过 topic 的取消证据逐字一致 =「自动重试 1 次仍未收敛」）

### 新增
- **计划质量五闸**（plan_check，确定性零 token）：全大写状态词 verify 拒收；跨切片验收引用必须有 depends_on 边；依赖链 ≥6 提示并行化；verify 语法预检（`bash -n` + `python -c` compile，转义变体都试过才判坏）——残废验收命令在派活前拦下重规划，不再白烧 3 轮才 stalled
- **Epic 机器判据闸**：验收命令全部缺失/占位的里程碑拒立（`epic_spawn_refused` 留痕）
- **workflow profile 层**（core/workflow_profile.py）：planner 计划可选声明 per-topic 工作流画像（终审轮数 1-4 / 波并行上界 / 终审深度下限），**只能收紧不能放宽**；plan.accepted 落档；runner 波并行+终审轮数、checker 深度下限消费；缺档/坏档退默认
- **返工空转止损**：rc=0 + <25s + <600 字且验证仍不过 = 空转——第 1 次空转按 policy 排除当前家族换模型，连续 2 次快速止损判 stalled（治同一模型 6.7s/584 字连答三遍空话）
- **golden-v2 对照工具**：scripts/eval_compare.py——同题重放 vs 原账本并排（耗时/轮数/ws ok/infra 事件/结局），首份中途快照已现改善趋势（-76h/-4 轮/-16 infra 事件）
- **供应策略：per-kind 排行**（config/model-rank-kind.json）：不同任务类型调用顺序不同——code 看硬编码（DeepSeek/gpt-oss/o4-mini 前置）、review 看判断力（thinking 变体+大参数）、research 看长上下文（nemotron 1M/dots 512k/sonar 前置）、ops 稳快省、life 创作榜序。合成口径：Artificial Analysis / BenchLM（gemini-3.5-flash 61.8 > Qwen3.5-397B 55.2）/ SWE-bench+社区（Qwen3.5 硬编码弱、gpt-oss-120b 强）/ EQ-Bench 创作（flash-lite 72.4）/ 池内 ok_rate。policy._order 在健康筛后按表主序，表外稳定排尾，env `AGENT_STACK_KIND_RANK_FILE` 可指表
- **RPD 感知冷却**：rateplan 声明了 rpd 的家（OpenRouter 免费层 20 RPM/50 RPD、Groq 1000/天）429 时冷却拉长到当日重置点（封顶 24h，精确值不抖）——分钟级冷却对"当日额度见底"只会反复撞墙；rateplan 补 openrouter/mistral 官方查证条目（2026-11-12）
- **返工空转检测强化**：返工轮 worktree **零变更 = 零进度**（执行者的产出是文件不是 stdout，448.7s/4 字的长会话旧判据抓不到）——与秒回小输出两类形态都判空转
- **eval_baseline 闸命中账**：自愈重试/infra 重试/空转止损/verify 环境/重规划 topic 五个计数进 nightly 基线，优化效果每晚一行可判
- **目录整洁**：scripts/tidy.py（终态 topic 陈旧 worktree 回收 + life 死残留归档 + /tmp 临时目录）+ due 任务（72h 节律）+ RUNBOOK 目录地图；实弹 worktrees 75→17、life 根 48→37

### 变更
- 并行会话 v6.3 WIP 落库为检查点 f301cc0（strategy 战略提案层 / delivery_gate 真实世界交付闸 / check_sources 来源质量闸；回归 101/0 验证后落库）
- test-orchestration / smoke-exec 并发夹具按新契约修正（t2 验自己的产物）——「并发抖动」实为跨切片闸与旧夹具的确定性交互，191/0 + 21/0 复绿

## [6.3.0] — 2026-11-10

### 新增
- **交付质量基线**：`scripts/eval_baseline.py`——只读账本出一次通过率/跳过续做占比/中位耗时与轮数/上游 infra 损耗，golden 行落 `~/life/eval/baseline-<日期>.json`（对标结论「评估回归 harness」的地基；首份基线：闭环 9、一次通过率 0.0、跳过续做占 66.7%、中位 50.5h/6 轮）
- **golden 回放评测器**：`scripts/eval_replay.py`——同题重放对照实验（`--list`/`--dry-run` 默认不烧额度，`--replay` 显式发起）；重放 topic 走正常流水线，产出口径与普通交付完全一致
- **flock 事务**：`JsonState.update_lines`——读→改→写一个临界区（needs-human 双写入方竞态根治：flow 闭环清理 vs 巡检授权 escalate 互相覆盖）
- **巡检程序降级**：`fallback_watch()`——管理者会话超时（rc=124）时全部异常 watch 留痕（by=program-fallback），retry/intervene/escalate 留给下一班会话
- **外部引入**：anthropics/skills 的 webapp-testing/docx/xlsx/skill-creator 进 Hermes skill 库；openpyxl/python-docx/sqlite-utils 落设备（py3.14 user site / uv tool）

### 修复
- **维护饥饿**：「只有没活才派维护」在忙系统上等于永不派（实测机器重启后 17h 零维护）——`idle_maintenance` 加 `min_overdue_h`，忙时放行超期超过 **min(24h, 2×周期)** 的维护
- **自愈死锁**：老账缺 `failed_at_phase` 被 retry 拒收时 `retrial_tick` 直接 return——一个拒收候选挡死整条队列 2.5 天且零日志；改为 rounds 账本数字推断撞墙阶段 + 拒收 continue+留痕
- **needs-human 假待办**：`_escalate_failed` 仍把判死写成「人的决定」清单（73917d1 ④ 漏改，11 条已闭环的挂着）——改为闭环清理，已 closed 的行自动摘除
- **Epic 卡死**：跳过续做关闭绕过 `on_topic_closed` 钩子（只挂终审分支）——milestone 永远 pending、下一切片永不立项；存量两个 m1 已补偿 landed、m2 已立项
- **终审带半死工作流**：blocked/stalled 是终态、assembling 闸只挡非终态，一路带进终审并通过关闭（巡检抓出 closed_unfinished）——`_h_merging` 进终审前明示转 CANCELLED+evidence
- **offsite-backup 静默死法**：`set -euo pipefail` 下 tar 管道非零被 set -e 杀，`die` 永远执行不到（staging 躺过 131MB 半成品）——`--ignore-failed-read` + 排除 cache/scratch + du/sha256 失败可见化
- **digest 两处说谎**：异地行拿 tar 絮叨充结论（11-09 起脚本没跑完的信号被藏住）；备份年龄读目录 mtime（一次只读 sqlite 查询都会重置它 → 0.0h）——只认结论行 + 从目录名解析时刻
- **pipeline 预检**（并行会话 WIP 合规化）：swallow 注释合规、`healthy_model` 死引用删除、退避等待前查停止旗（graceful_stop [10e]）

## [6.2.0] — 2026-11-07

### 新增
- **全自动口径（跳过续做）**：RUNNING 轮数用尽→取消未完成部分照常进汇总；重试额度用尽→有可交付则部分交付关闭、无可交付则指数冷却继续自愈——failed 不再是等人终点；needs-human 只收授权类（上传/发布/花钱），巡检 escalate 走授权闸
- **管理者巡检**：`manager_patrol.py`（due 每 2h）——程序扫四类信号（closed 带未收敛/参与缺岗/烧尽/在飞失联/转人工积压），有异常才起管理者会话决策，程序执行白名单动作并留痕（retry/intervene/escalate 各 ≤2/轮）；暂停/legacy/人工终止永不碰
- **企业级包**：retry 落点产品化（assembling/merging/final_review 有 pending 时自动降回 running）；systemd 内存护栏（flow 1800M/2600M，autonomy 900M/1400M）；控制台动作限速（每 IP 30 次/5 分钟）；CI workflow（py3.12/3.14 matrix）；`docs/RUNBOOK.md` 运维手册
- **备份链**：`backup.py` 补 `state.db` 在线快照（sqlite3 backup API + integrity_check）——会话库此前不在任何备份里
- **死人开关**：`scripts/daily_digest.py` 每日 Telegram 状态摘要（08:30 cron；沉默 = 最高级别告警）
- **指标端点**：控制台 `/api/metrics`（Prometheus 文本格式；服务/topic 相位/待人工/设备/备份年龄）
- **动态路由**：检查者 Verdict.route_to 可指名下一棒角色（每轮独立评估，审查权仍在检查者）
- **Epic 层接线**：`epic_runner.bootstrap` 发电机 + intake 复杂目标入口 + CLOSED 钩子逐切片派单
- **handoff 降级为程序**：旧会话自总结 → 事实层校验 → 程序建新会话顶替（不再由 agent 驱动）

### 变更
- **单引擎化**：conductor + switch 全删，loop.* 旋钮退役，"该谁开车"唯一判定 `ops/engine.py`
- **检查者口径**：证据是生产者的声明可不信，要深度分析（GATE_SYS 与 roles/checker.md 双处同步）
- **探索者口径**：种子全向外（GitHub/skill/省 token 技术），且可提议 topic（`Finding.extra_proposals`）
- **供给侧**：自适应冷却（429 → 供给层学习的安全间距 15–120s）+ 经济路由（code/research/ops 默认不上高 rank）
- **verify 归一**：python→python3 在执行点统一归一；rc=127 判环境问题不烧产物轮数；worktree 失败改判基建
- **控制台**：交互保护（交互中跳过 5s 全量重渲染）、全局错误 toast、会话卡片明示、topic 回放（timeline/topology）

### 修复
- Telegram 重复推送：交付通知加 24h 事件去重（根因是网络抖动下的确认丢失，非主动重发）
- `context.py` handoff 判据收敛为"压缩≥N 次或硬超窗口"（v2 跨会话误报早已修复）
- 浏览器栈：agent-browser 二进制补执行位；Chrome-for-Testing 无 ARM64 包改指 chromium-1208

## [6.1] — 2026-11-07

- **复杂度闸门**：`intake._is_simple()` —— 简单目标拒绝进系统（直接外部 Hermes 解决），不烧终审+双盲审
- 终审材料加 `git diff`（`final_review._workspace_diff`）：评审者零成本看到改了什么

## [6.0] — 2026-11-07

- README/kind 感知：供给层 `_penalty` 按工种分流（review 质量优先 / code 激进分散）
- 事件去重、引导 Skill（外部 Hermes 教学）、topic 回放视图

## [5.0] — 2026-11-06 （tag v5-final）

- **可执行评审**：checker.inspect 在产物快照副本里跑（REVIEW_EXEC_TOOLSETS + REVIEW_DEPTH 深度下限）
- **攀登阶梯**：flow/ascent.py 判死前一次救援（本地知识库 + 联网检索）
- **Epic 契约**：Epic/Milestone/Requirement + 判据三分类 + check_p0_coverage ≥80% 闸
- RSS 准入（runtime/admission.py）、diff 增强审查

## [4.0] — 2026-11-06 （tag v4-final）

- v4.2→v4.6：流程引擎重构（阶段机 + 波内并行 + 五处复用的 review_loop）、git worktree 隔离、双盲跨家族终审、limits.json 统一控制面板

## [3.0] — 2026-11-05 （tag v3-final）

- 多 agent 架构分层（contracts→ports→runtime→gateways→agents→flow→apps/cli，AST 锁死）

## [2.0] — 2026-11-03 （tag v2-final）

- 初代可用版：角色驱动 + Hermes 会话底座

[6.2.0]: https://github.com/local/agent-stack
