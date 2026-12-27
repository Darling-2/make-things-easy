# DESIGN-SPEC.md — agent-stack 控制台（仪表级 · 简约 · 实用版规格）

> 规格基线：agent-stack v6.85.0（`pyproject.toml:10`）；真实状态采样 **2026-12-27 19:18:41 GMT+8**，来自本机 `http://127.0.0.1:9200/api/console/*`。**v7**：按当时真实状态重新采样（旧的 9 主题 / 3 在飞快照已随账本清理失效）；同源实时模式改为优先读实时 API 并递归读取子 Unit；环节轨改为真实 `unit.phase` 事件轨迹；修复缩放失效、命令面板 Enter 失效、发送意见抛错、交付只显 1 条、硬编码事实、长模型标签挤压等 16 类问题（§3.2 E12–E27），并用 47 条无头浏览器交互断言 + 9 条同源实时断言复核。v6：Unit 树节点名称改为该 Unit 被分配到的任务（`unit.goal`）；点击 Unit 在下方展开「内部 Unit 结构 + 执行链路 + Agent 构成」图表。v5 新增「项目 · Unit 树画板 → Unit 内部 → 会话 → 人工意见」下钻设计（见附录 A），并把总览设备、诊断分布、执行者角色、环节轨、事件时间线全部图表化。
> 本规格不虚构运行状态；所有数值、字段名与文案均可在「§3.2 真实状态审计」与 API 端点中复核。预览为单文件提案，不改动现役 `/console` 文件，除非用户确认合并。

## 1. 任务摘要

- **目标**：在「三层渐进披露 + 仪表级深色」基础上，把控制台最关键的一屏做真做准：**项目 → 实时 Unit 树 → Unit 内部真实环节 → Agent 会话 → 向该环节/会话留人工意见**。参考 Orca Agent Dashboard / Orchestration、Langfuse Graph、LangGraph Studio、Temporal Web UI、OpenAI Agents traces 的成熟模式（附录 A），按本项目真实数据契约落地；仍保持 L0/L1 一眼可读与 L2 按需展开。v7 的主线是**去掉一切「看起来真」但实际硬编码、过期、点不动的部分**。
- **受众**：本机运维者与控制面开发者；使用场景是打开 `/console` 三秒内回答「系统现在能不能用、有什么要处理」，并顺手完成跳转、复制、排查。
- **交付形态**：网页（`DESIGN-PREVIEW.html` 单文件内联、1440 宽验收；`DESIGN-SPEC.md` 本规格）。
- **成功标准**：
  1. **高级感**：深色石墨仪表盘为默认主题（非纯黑、无霓虹、无渐变紫），单一余烬橙强调色，发丝线与点阵画布承载精度；浅色主题可一键切换且两套对比度均 ≥4.5:1。
  2. **简约且可读**：沿用 L0 结论 / L1 关键事实 / L2 默认折叠三层披露；主导航 6 项（新增「项目」）；1440×900 首屏读得到 L0 与 L1 主体（结论、3 个读数、需留意、能不能跑），「最近结果」与折叠区位于首屏下缘、轻滚可见（不虚报一屏装完）；**应放图表处不放字**——项目 Unit 树为可平移缩放的节点连线画板，节点名称即该 Unit 被分配的任务；设备改为仪表条、诊断改为分布条、环节改为**真实事件轨迹**步进图、事件改为时间线；点任意 Unit 展开「内部 Unit 结构 + 执行链路 + Agent 构成」图表。
  3. **真实且实用**：诊断环、数字、文案、Unit 树、环节、检查、会话全部来自真实 API；`null` 只显示「未知」、未完成检查只显「未完成」；发消息明确「下一轮 prompt 注入 · 投递≠已读 · 预览不写账本」；⌘K（含 ↑↓/Enter）、`1–6`、`T`、`R`、缩放/适应/拖拽画板、复制摘要/命令、`?theme=light`、`?p=<项目>&u=<unit_id>` 深链全部实测可用。
  4. **可复核**：离线快照带采样时间；同源可达时刷新读实时 API（含递归子 Unit），项目页优先实时而不是过期快照；结论与证据可以一路点开到原始 check / 事件 / 转录。

---

## 2. 信息架构

唯一入口 `/console`，三个命名子视图 `/cockpit`、`/flow`、`/obs` 保持现状；本提案把 16 个侧栏入口收为 **6 项主导航**（总览 / 项目 / 诊断 / 执行者 / 交付物 / 更多），其余页签与子视图收进「更多」。项目页是「Unit 树 → Unit 内部 → 会话 → 人工意见」的下钻入口（详见附录 A）。

**三层渐进披露（全局逻辑）**

| 层 | 展示内容 | 默认状态 | 进入方式 |
|---|---|---|---|
| L0 结论 | Hero 一句话结论 + 诊断环 + 唯一主操作 +「为什么这样判断」次级入口 | 常显 | 打开页面即见 |
| L1 关键事实 | 3 个统计块、2 条需留意项、3 条「能不能跑」、1 个最近交付结果（位于首屏下缘） | 常显 | 打开页面即见 |
| L2 原始细节 | 其余诊断、设备与准入遥测、目标正文、门禁修复史、运行机制与旋钮、待办空状态、事件流、角色名册、后端目录、沙箱策略、全部检查项 | **默认折叠** | 统一折叠条 / 证据抽屉 / 「更多」页 |

| 区块 | 目的 | 优先级 | 1440×900 高度占比 |
|---|---|---|---|
| 顶部工具栏 | 当前页名、刷新、复制摘要、搜索、数据源状态 | P0 | 5% |
| 左侧精简导航 | 6 项主导航 + 数字键提示；底部数据源脉冲 + 主题切换 | P0 | 常驻 224px |
| Hero（L0） | 结论 + 副标题 + 为什么 + **诊断环（按真实计数：24 正常 / 2 警告 / 5 未知）** + 主操作 | P0 | 20% |
| 统计条（L1） | 推进中的主题 / 需要留意 / 今日模型调用（2fr 3fr 3fr 单卡分隔） | P0 | 12% |
| 主区 Bento（7+5） | 需要你留意（2 条 + 折叠）；这台机器现在能跑吗（3 条 + 折叠） | P0 | 24% |
| 次区 Bento（5+7） | 最近结果（紧凑摘要 + 折叠）；收起的内容（3 条折叠入口） | P1 | 24% |
| 项目（树画板 + 内部） | 顶部项目选择器（按更新时间倒序，最新在前）+ 完整目标；全宽 Unit 树画板（节点连线 + 缩放/适应/平移；可切时间线）；下方被选 Unit 展开「内部 Unit 结构（子 Unit chips）→ 执行链路（任务→按 task_id 绑定会话→检查者→交付）→ Agent 构成条形图」，再下为左右 5:7（左：真实 `unit.phase` 轨迹步进器、检查闸门与审查者/跨家族、任务与会话；右：真实转录与意见输入） | P0 | 切换显示 |
| 诊断 / 执行者 / 交付物 / 更多 | 深视图同样默认只显 L1，名册与目录按需展开；交付物页列出**全部**已收口交付（当前 2 个） | P1 | 切换显示 |

**主指标只定一次**：「系统自洽性结论（诊断 verdict + 需留意项数）」。诊断环是它的可视化，不是第二个主指标；移动端若后续适配，主指标不变，仅折叠为单列。

---

## 3. 内容清单

### 3.1 真实文案（2026-12-27 19:18:41 采样，数据驱动渲染）

| 区块 | 真实文案 |
|---|---|
| Hero（L0） | 标题「有 2 项需要留意，5 项无法确认」；副标题「0 个主题在推进 · 2 个已交付 · 今日模型调用 0 次」；诊断环中心「31 / 项检查」，图例「正常 24 · 警告 2 · 未知 5」；主操作「查看警告」；次级「为什么这样判断」 |
| 为什么这样判断（展开） | 结论取自诊断 warn：2 警告 · 5 未知 · 0 错误；推进器 flow 为推定值（`engine.why`：无 systemd 用户总线，按出厂默认汇报…）；沙箱 auto → 关闭（`sandbox.why`：darwin 没有 bwrap，显式降级为无沙箱）；今日 tokens 未记录，显示「未知」而不是 0 —— 四条证据全部由 API 字段推导，无硬编码 |
| 统计条（L1） | 「推进中的主题 0（尚未结束）」「需要留意 2（另有 5 项无法确认）」「今日模型调用 0（tokens 未记录）」；点第 1 块进入项目页（有在飞项目时直达该项目） |
| 需要你留意（L1） | 顶部分布条（正常 24 / 警告 2 / 未知 5，0 值不渲染）；第 1 条「有 1 个目录缺少账本 · 1 个目录没有 meta.json」；第 2 条「还没有自动备份 · 还没有自动备份目录」；折叠「展开其余 5 项」 |
| 这台机器现在能跑吗（L1） | 3 枚胶囊「执行器 doubao · 可用」「沙箱 · auto 降级关闭」「服务存活 · 未知」（均带真实 `title` 来源）；内存 66.6%、磁盘 24%、并发会话槽 0 / 48（条宽=active/budget，不再固定 8 格 pips）；折叠「展开设备与准入细节」含 CPU/负载/温度/失败单元/会话峰值 EMA/内置 CLI 清单 14 个名称 |
| 最近结果（L1） | `e2e-opt-1227` 已收口 · 4 个产物 · 3.3 KB · 2026-12-27 18:55:53 收口；门禁「C1 通过 · 修复 3」「C4 通过 · 修复 2」「F1 通过 · 修复 4」+「完整性 complete」；卡片头「共 2 个」；折叠「展开目标与门禁明细」 |
| 收起的内容（L1 摘要） | 「运行机制与预算 6 条」（旋钮值来自 `config/limits.json → unit`：dynamic_budget=true · max_depth=0 · max_total_units=0 · require_independent_checker=false）」「待办与审批 0（待人工裁决 0 · 待审批外发 0）」「最近事件 5」 |
| 项目页 · 真实项目 | 默认选中 `e2e-opt-1227`（按 `updated_at` 最新）；页头「已关闭 · 终态 succeeded · 1 个 Unit · 1 个会话 · 人工提交 · P0」+ 完整目标；画板单节点 + 虚线注释「未拆子 Unit · direct」；Unit 内部：status 徽标「完成 · 直跑 direct · 调度 已完结 · 控制 未暂停」、用量「模型调用 7 · tokens 估算 48,000 · 活跃 302 s」；环节轨真实经过 5 态「微观规划 → 执行 → 聚合 → 宏规划 → 完成」；检查 `C1/C4/F1 通过 · doubao/cli · 跨家族`；执行链路 `implement-and-verify → executor → 3 项检查 → 已产出交付物`；Agent 构成「执行会话 1 条 · 按角色 / 审查检查 3 次 · 按审查模型」 |
| 项目页 · 真实项目（`mcode-e2e-hello`） | 验收命令 10 条默认折叠（不把 4,839 字符命令平铺）；转录指令 12,434 字符默认 6 行截断 +「展开全文 · 12,434 字符」；检查审查者为 `minimax/MiniMax-M3.1-Flash · 同家族（降级）`（与事件 `unit.checker.family_degraded` 一致），同家族降级用警示色显式标出 |
| 项目页 · 演示样本 | `demo-order-split`（带「演示样本」徽标）：5 个 Unit、树深 3 层、2 层嵌套；根「等子 Unit」、API 契约「完成」、迁移「执行」、回归「失败」、API 子 Unit「完成」；根含 F1 未完成占位；三轴状态全部使用合法枚举（`running / done / paused…`） |
| 技术字段到用户语言 | `verdict=warn` →「有 2 项需要留意，5 项无法确认」；`store.orphan_dirs` →「有 1 个目录缺少账本」；`store.backup` →「还没有自动备份」；`state.escalations` →「有升级等待你裁决」；`transcripts.integrity` →「有转录记录结构漂移」；`engine.driver` →「推进器是推定值，无法实测」；`failed_units=null` →「未知（读不到 systemd）」；`tokens=null` →「未知（tokens 未记录）」；`eval.latest=null` →「尚未运行评测基线（不是 0 分）」；`sandbox=auto,enabled=false` →「auto 降级关闭」；`checks.F1.complete=null` →「F1 未完成」；`cross_family=false` →「同家族（降级）」；`schedule_state=done` →「调度 已完结」；`control_state=running` →「控制 未暂停」；`execution_mode=direct` →「直跑 direct」；`origin=human` →「人工提交」 |

### 3.2 真实系统审计：已核实的过时与错误项

| # | 位置 | 原表述 / 行为 | 真实情况 | 状态 |
|---|---|---|---|---|
| E1 | `dashboard/console.js` Hero | 忽略诊断 verdict，输出「一切运行正常」 | 诊断 warn（E1 已修：Hero 消费 diagnostics） | 已修 |
| E2 | `dashboard/console.js` 设备卡 | `failed_units \|\| []` →「失败单元 无」 | 问不到应为 `null` | 已修 |
| E3 | `dashboard/console.js` 运行时架构 | 未知闸门显示「开」、未知队列显示「0」 | 三态显式判定 | 已修 |
| E4 | `dashboard/console.js` 架构 chip | 推定 `flow` 当实测 | 标「推定 flow」 | 已修 |
| E5 | `src/agent_stack/apps/console.py` | CLI「默认 Hermes」「内置清单 10 个」 | 默认 `config/agents.json` 决定；清单 11 个 | 已修 |
| E6 | `src/agent_stack/apps/console.py` | `flow.py`「阶段机」 | Quad 唯一引擎 | 已修 |
| E7 | `dashboard/README.md` | 重复的「样式内联」过时段落 | 控制台外链同源静态文件 | 已修 |
| E8 | `scripts/agent-dashboard.py` | 旧「多智能体看板」模块头 | 12 页签控制面 | 已修 |
| E9 | 编号眉标 / 装饰破折号 / —% | `01 · Overview`、`一次通过率 ——` | 风格硬门禁止 | 提案中已消除 |
| E10 | 首屏 `opacity:0` 入场 | 无头截图近乎空白 | 取消首屏透明度入场 | 提案中已消除 |
| E11 | `delivery-outbox` 回执页 | 尚未单列 | 标注「规划中」，不伪造 | 已知缺口 |
| E12 | 离线快照（v6 内嵌） | 仍是 18:46 的 9 个主题（含已被账本清理的 `e2e-smoke5 / e2e-smoke7`）、3 个在飞、4 个交付 | 19:18 真实：2 个主题（均 closed）、0 在飞、2 个交付 | 已修：重新采样 |
| E13 | 同源实时模式 `loadProject` | 先命中内嵌旧快照，实时 API 永远读不到；只载根 Unit，子 Unit 树为空 | 实时优先并递归 `children_ids` 读取全部子 Unit + 各会话转录；离线回退快照 | 已修 |
| E14 | 画板缩放/适应 | `[data-z]` 绑定在 `#proj-tree` 内部，按钮却在卡片头部，三个缩放键全部点不动；首帧在隐藏视图里按 1100px 宽 fit，窄屏算错比例 | 绑到 `#tree-tools [data-z]`；切到项目视图与窗口 resize 时按真实宽度重算 fit（仅未手动缩放时） | 已修 |
| E15 | ⌘K 命令面板 | 焦点在输入框时 `if (typing) return` 先拦截，Enter 无法选择；不能选项目/Unit/检查项 | 面板打开时优先处理 ↑↓/Enter；命中项含 6 页面 + 真实项目 + 当前项目各 Unit + 需留意检查项；项目↔项目页、检查项↔抽屉 | 已修 |
| E16 | 「发送意见」 | 未初始化 `state.localMsgs` 就写入，真实点击抛 TypeError，消息发不出去 | `state.localMsgs` 初始化 + 写入判空；44 条交互断言覆盖 | 已修 |
| E17 | 交付物页 / 最近结果 | 只渲染 `deliveries.items[0]`，真实有 2 个已收口交付 | 全部列出并按 `closed_at` 倒序；每条可展开目标、缺失文件、门禁修复史、收口原因、目录 | 已修 |
| E18 | 「待办与审批」 | 硬编码「当前没有待人工裁决项」，不看 `overview.needs_human / outbox` | 按真实计数与 items 渲染；`count=null` 显示「读取失败」而不是 0 | 已修 |
| E19 | 执行者页「命令」 | 取 `agents[0].command`（第一个是 codebuddy），挂在默认执行器 doubao 名下 | 按 `agents.default` 匹配；补「已配置 4 个 · 可用 4 个」 | 已修 |
| E20 | 多处硬编码 | 服务存活恒「未知」、温度/失败单元恒「未知」、Swarm 恒「全部正常」、推进器/沙箱理由写死 macOS 文案 | 全部由 `diagnostics.checks / agents.sandbox / overview.health / swarm.meta` 推导；`failed_units` 区分 null（读不到）与空数组（0 个） | 已修 |
| E21 | 环节轨 | 固定线性九态（INIT→…→COMPLETED）并只按集合点亮点，真实 direct 单位事件顺序是 `MICRO_PLANNING → EXECUTING → AGGREGATING → MACRO_PLANNING → COMPLETED`，被画成断链与错误顺序 | 改为读取 `unit.phase` 事件序列的真实轨迹，最后一步为当前阶段；每步 tooltip 带阶段码与时间；失败态末步红色 | 已修 |
| E22 | 演示样本 | `control_state:"active"` 与 `schedule_state:"failed"` 都不是合法枚举（契约合法值：running/requested/pausing/paused/replanning/retired 与 ready/blocked/running/done） | 改为合法三轴组合；根节点补 `F1.complete=null` 占位；事件补齐真实阶段轨迹 | 已修 |
| E23 | 长文本平铺 | 会话指令最长 12,434 字符、验收命令 4,839 字符（10 条）直接撑爆卡片 | 对话气泡 6 行 clamp +「展开全文 · N 字符」；验收命令默认折叠的 `<details>` 逐条展示（单条最大高 160px 滚动）；交付物节选标注「原文 17,592 字符」 | 已修 |
| E24 | 长模型名挤压 | `minimax/MiniMax-M3.1-Flash · 同家族（降级）` 在 112px 标签列折行 / 在检查节点里把「同家族（降级）」省略掉 | Agent 条形图标签列改 184px + ellipsis + title；执行链路检查节点把模型与家族拆成两行，同家族（降级）警示色常显 | 已修 |
| E25 | 执行链路 | 四列垂直居中导致表头错位；箭头只按「列非空」点亮，不反映真实绑定 | 顶部对齐、箭头 48px 对齐首行；任务↔会话按 `task_id` 真实匹配，未绑定任务的会话单列「未绑定任务（规划 / 探索）」；首段箭头只在有绑定会话时点亮 | 已修 |
| E26 | 窄屏横向溢出 | `.u-grid` 子项 `min-width:auto` 被 8 步 stepper 撑到 448px，整页出现横向滚动 | `.u-grid>div{min-width:0}`，溢出收回 stepper 内部滚动；492px 视口实测 `scrollWidth == innerWidth` | 已修 |
| E27 | 默认项目与排序 | 写死 `e2e-smoke5`（已不存在），项目下拉按 API 原始顺序 | 项目按 `updated_at` 倒序，默认选最新的 `e2e-opt-1227`；离线无数据的主题才标注「需连服务」 | 已修 |

### 3.3 待确认（≤5 条）

1. **是否把本提案合并回 `/console` 现役文件**（`console.html / console.css / console.js`）：需用户确认后才动。
2. **默认主题**：提案默认深色、可切浅色；若现役用户偏好浅色，可改默认并保留切换。
3. **导航收敛幅度**：16 → 5 项；若需保留「项目」「设置」直达，请给白名单。
4. **`/cockpit` 是否升为默认入口**：`dashboard/README.md` 已记录待产品拍板，本提案维持 `/console` 唯一入口。

---

## 4. 视觉方向

- **三个形容词**：精密、克制、有操作感。
- **参考锚点**：夜航仪表 / 高端音频设备的显示面板——深石墨底、发丝线分区、余烬橙单一强调色、等宽字体承载读数；延续 agent-stack 既有陶土红品牌基因（深色下提亮为 `#E07A52`）。
- **高级感来源**：不是发光和渐变，而是 ① 两级表面（surface / soft）与 1px 发丝线；② 32px hero 标题与 28px 等宽数字的对比；③ 点阵画布（24px 节距、低对比）；④ 真实比例诊断环；⑤ 200ms 微动效与清晰 focus-visible。
- **明确反例**：不用纯黑 `#000000`、不用霓虹外发光、不用蓝紫渐变、不用玻璃拟态堆叠、不用三张等宽等高卡片、不用 `01 / 02` 编号眉标与装饰性 `——`、不默认铺开 31 项检查 / 86 项旋钮 / 角色名册。
- **换 App 测试预判**：点阵画布 + 诊断环 + 「真 0 / 未知 / 推定」三态形状共同绑定「控制面读数仪表」，换成营销页或内容社区即不成立。

---

## 5. 设计 token

两套主题共用同一语义变量名，`:root[data-theme="dark"]` 为默认，`:root[data-theme="light"]` 可切换。正文对比度逐项计算均 ≥4.5:1。

### 5.1 颜色（深色默认 / 浅色可切）

| token 名 | 深色值 | 浅色值 | 用途 | 对比度（对 surface / soft） |
|---|---|---|---|---|
| `color-bg` | `#121418` | `#F4F5F6` | 页面底色（叠加 `color-grid` 点阵，节距 24px） | 文本见下 |
| `color-surface` | `#181B20` | `#FFFFFF` | 卡片、侧栏、抽屉 | — |
| `color-surface-soft` | `#1E2228` | `#ECEEF0` | 次级卡片、表头、事实标签底 | — |
| `color-surface-raised` | `#232830` | `#E4E7EA` | hover 态 | — |
| `color-grid` | `#1B1F25` | `#E7E9EC` | 画布 1px 点阵 | 装饰 |
| `color-line` | `#2A2F37` | `#D8DCE0` | 1px 发丝线、分隔线 | 结构 |
| `color-line-strong` | `#3A414B` | `#B8BFC6` | 强边框、focus 邻近 | 结构 |
| `color-ink` | `#ECF0F4` | `#1C1F22` | 主文字、主数值 | 15.07 / 13.95（浅色 15.17 / 14.4） |
| `color-ink-secondary` | `#AEB7C2` | `#545B62` | 正文、说明 | 8.51 / 7.87（浅色 6.89） |
| `color-ink-muted` | `#8A94A0` | `#666E76` | 元信息、未知值 | 5.61 / 5.19（浅色 5.18 / 4.74） |
| `color-accent` | `#E07A52` | `#A8432A` | 唯一强调色：主操作、激活导航、品牌标记、链接 | 5.82 / 5.38（浅色 6.0） |
| `color-accent-tint` | `#2A1D19` | `#F6E9E5` | 激活导航底、次级按钮 hover | 其上文字 9.03 |
| `color-status-ok` | `#5FC79A` | `#2F6B4F` | 正常 / 通过 / 环段 | 8.32 / 7.7（浅色 6.29） |
| `color-status-warn` | `#E3B05C` | `#9A6418` | 警告 / 环段 | 8.74 / 8.09（浅色 4.99） |
| `color-status-error` | `#F07167` | `#B3342A` | 错误 / 急停 / 环段 | 5.97 / 5.52（浅色 6.10） |
| `color-status-unknown` | `#8A94A0` | `#666E76` | 未知（配虚线边框） | 5.61 / 5.19 |
| `color-tint-ok` | `#172A21` | `#E8F1EC` | 正常徽标底 | — |
| `color-tint-warn` | `#2C2418` | `#F8F0E2` | 警告徽标底 | — |
| `color-tint-error` | `#2E1C1A` | `#F9EAE8` | 错误徽标底 | — |

面积占比（深色首屏）：底色 55%、surface 25%、soft 10%、强调 3%、状态色合计 ≤3%，其余为发丝线与留白。强调色白名单：主按钮、激活导航底与 2px 竖条、品牌 hex 标记、诊断环余烬段、链接与 hover 文字。

### 5.2 字体

| token 名 | 值 | 用途 |
|---|---|---|
| `font-family-ui` | `"SF Pro Text","PingFang SC","Hiragino Sans GB","Microsoft YaHei","Segoe UI",system-ui,sans-serif` | 全部界面文字；无衬线，无外链字体 |
| `font-family-mono` | `"SF Mono","JetBrains Mono",ui-monospace,Menlo,Consolas,monospace` | 端点、check id、时间、数值、路径、键帽 |
| `font-display` | 32px / 1.2 / 650 | Hero 结论 |
| `font-h1` | 24px / 1.3 / 650 | 深视图标题 |
| `font-h2` | 16px / 1.4 / 650 | 卡片标题 |
| `font-body` | 13px / 1.5 / 400 | 正文与列表 |
| `font-caption` | 11px / 1.4 / 500 | 元信息、键帽、口径说明 |
| `font-metric` | 28px / 1.1 / 650，tabular-nums | 统计数值、诊断环中心数 |

### 5.3 间距、尺寸、圆角、描边、阴影、动效

- 间距：`space-1` 4px、`space-2` 8px、`space-3` 12px、`space-4` 16px、`space-6` 24px、`space-8` 32px、`space-10` 40px、`space-12` 48px、`space-16` 64px。
- 尺寸档位：`size-tree-node-w` 184px、`size-tree-node-h` 88px（kicker 16 + 任务标题 2 行 ≈32 + 页脚 16 + 间距 8 + padding 8×2 派生）、`size-tree-gap-x` 16px、`size-tree-gap-y` 40px、`size-tree-pad` 24px、`size-tree-viewport` 240–400px（画板视口高，封顶 400px = 40×10 档位倍数，超出时画板内滚动）、`size-step-min` 56px（真实轨迹步进器单步最小宽，内容 40 + padding 8×2）、`size-vcmd-max` 160px（单条验收命令 `<pre>` 最大高，超出内部滚动）、`size-hbar-label` 184px（Agent 构成条形图左侧标签列，与树节点同档，容纳长模型名；超长 ellipsis + title）、`size-flow-arrow` 24px（执行链路列间连接线宽）；`size-sidebar` 224px；`size-toolbar` 48px；`size-row` 40px（内容 24 + padding 8×2，折叠条与导航项同高）；`size-brand-mark` 32px；`size-button-sm` 28px（内容 16 + 6×2 归入 8 档邻近值，立名）；`size-button-md` 36px（内容 20 + 8×2）；`size-badge` 20px（徽标与数字键帽，内容 12 + 4×2）；`size-icon` 16px（折叠箭头）；`size-indicator` 2px（导航激活竖条）；`size-ring` 112px（诊断环直径，viewBox 120，描边 12，半径 44 派生）；`size-drawer` 440px；`size-palette` 560px；`size-palette-list` 320px（8 行 × 40px 派生）；`size-palette-top` 96px（工具栏 48px + 间距 48px）；`size-stat` 96px（内容 64 + padding 16×2）。
- 圆角：`radius-sm` 4px（徽标、输入框、键帽）、`radius-card` 8px（按钮、事实标签、抽屉小卡）、`radius-lg` 12px（Hero、卡片、抽屉面板、命令面板）、`radius-pill` 999px（状态徽标、数字徽标、脉冲点）。
- 描边：`border-hairline` 1px（`color-line`）；未知态 1px dashed（`color-line-strong`）；`border-focus` 2px（focus-visible，`color-accent`，非间距微调）。
- 阴影：`shadow-card` 深色 `inset 0 1px 0 rgba(255,255,255,.04), 0 1px 2px rgba(0,0,0,.35)` / 浅色 `0 1px 2px rgba(28,31,34,.05)`；`shadow-overlay` 深色 `0 24px 64px rgba(0,0,0,.55)` / 浅色 `0 8px 32px rgba(28,31,34,.12)`。禁止外发光。
- 动效：`duration-fast` 120ms（hover 底色/文字）、`duration-base` 200ms（折叠、抽屉、命令面板）、`ease-standard` `cubic-bezier(.2,.8,.2,1)`；脉冲点 2.2s 透明度呼吸（1 → .45）；`prefers-reduced-motion: reduce` 下全部动效关闭；首屏无 `opacity:0` 入场。

---

## 6. 组件清单

| 组件 | 变体 | 状态 | 关键尺寸 | 依赖 token |
|---|---|---|---|---|
| 导航项 | 带数字键 / 带数量徽标 / 激活 | default / hover / active | 高 40px，左 2px 激活竖条 | `color-accent`、`color-accent-tint`、`size-row`、`size-indicator` |
| 工具按钮 | 默认 / 带键帽 / 数据源胶囊 | default / hover / focus | 高 28px，圆角 4px | `color-surface`、`color-line`、`size-button-sm` |
| 诊断环 | 四段（正常/警告/未知/错误），按真实比例 | static | 112px 直径，描边 12px | `color-status-*`、`color-line`、`font-metric` |
| 统计块 | 常规 / 警告 / 未知 | hover（可点击下钻） | 高约 96px，单卡内 1px 分隔 | `color-surface`、`color-line`、`font-metric` |
| 状态徽标 | ok / warn / err / unknown | static | 高 20px，圆角 999px | `color-tint-*`、`color-status-*`、`size-badge` |
| 折叠条（disclosure） | 带数量 / 无数量 | collapsed（默认）/ expanded | 最小高 40px，右侧 16px 线性箭头 | `color-line`、`size-icon`、`duration-base` |
| 事实行 | 中文短句 + 摘要 + 徽标 | hover（打开证据抽屉） | 高自适应 ≥40px | `font-body`、`font-caption` |
| 按钮 | primary / secondary / link | default / hover / focus / disabled | 36px / 28px | `color-accent`、`radius-card` |
| 抽屉 | 检查详情；含「复制命令」 | open / focus | 宽 440px | `shadow-overlay`、`radius-lg`、`size-drawer` |
| 项目选择器 | `select.sel` + 演示徽标 | default / focus | 高 36px，圆角 8px | `color-soft`、`color-line`、`radius-card` |
| 任务卡与会话按钮 | 任务状态 + 验收 + 会话入口 | default / hover / selected | 会话按钮高 ≥40px，虚线框 | `color-line-strong`、`color-accent`、`radius-sm` |
| 对话流与意见输入 | 消息气泡（指令 / Agent / 待注入人工意见）+ scope/mode 选择 + 发送 | focus / disabled | 滚动区最大高 320px；输入框最小高 64px | `color-soft`、`color-line`、`radius-card`、`space-16` |
| **Unit 树画板** | 节点卡（根/子；kicker=根/子 Unit，标题=被分配任务）+ 贝塞尔连线 + 视口 + 缩放工具条 | hover / selected（祖先路径高亮）/ drag-pan | 节点 184×88，横向间距 16，纵向 40，边距 24；视口高 240–400 | `color-accent`、`color-line-strong`、`shadow-card`、`size-tree-*` |
| 内部结构区 | 子 Unit chips + 执行链路四列（任务 / 按 `task_id` 绑定的会话 / 检查者 / 交付）+ Agent 构成双条形图（次数口径） | 子 Unit 可下钻 / 会话节点可选中 | 上下发丝线分隔，不套卡片；列顶对齐，箭头 24px 宽、距顶 48px 对齐首行节点中心 | `color-line`、`color-accent`、`color-ok`、`size-flow-arrow`、`size-hbar-label` |
| 检查闸门 chip | 徽标 + 审查模型 + 跨家族 / 同家族（降级，警示色） | static | 高 ≥28px，圆角 4px，超长 ellipsis + title | `color-status-*`、`color-status-warn`、`font-family-mono` |
| 验收命令折叠 | `<details>` 默认收起，逐条 `<pre>`，单条最大高 160px 滚动 | collapsed / expanded | 折叠条 28px | `color-soft`、`color-line`、`size-vcmd-max` |
| 长消息折叠 | 超过 6 行默认 clamp，按钮「展开全文 · N 字符」 | clamped / expanded | 6 行；按钮高 28px | `color-accent`、`color-line`、`size-button-sm` |
| 交付物列表 | 每条：主题 + 已收口 + 时间 + 门禁修复次数 + 完整性 + 折叠明细 | collapsed / expanded | 条目间距 16px，不套卡片 | `color-line`、`color-status-ok`、`radius-sm` |
| 区间分布条 `.segbar` | 正常 / 警告 / 未知 / 错误按真实比例分段；0 值不渲染 | static | 高 8px，段间 4px | `color-status-*`、`color-line` |
| 仪表条 `.meter` | 内存 / 磁盘 / 并发会话槽（条宽 = active/budget） | static | 轨道高 8px | `color-accent`、`color-line` |
| 步进器 `.stepper` | 环节轨：真实 `unit.phase` 事件轨迹（已完成 / 当前 / 失败）；连接线只连真实相邻步 | static | 节点 16px，单步最小宽 56px，连线 2px | `color-status-ok`、`color-accent`、`color-status-error`、`color-line` |
| 时间线 `.vt` | 事件竖线 + 8px 圆点 + 时间 / 事件 / 原因 | static | 左轴 1px，圆点 8px | `color-line`、`color-accent` |
| 命令面板 | ⌘K 搜索 | open / focus | 宽 560px，顶距 96px，列表高 320px | `shadow-overlay`、`size-palette*` |
| 空状态 / 事实标签 | 空状态 / `.fact` 证据签 | static | 容器随内容 | `color-soft`、`color-line` |

---

## 7. 布局与响应式

- **验收视口**：1440px 固定单页，无横向溢出；内容区 `max-width: 1152px`，侧栏 224px，左右内边距 32px。
- **网格**：12 列 `gutter 16px`；统计条 `2fr 3fr 3fr`；Bento `7+5` / `5+7`；**项目页纵向堆叠：全宽树画板（视口高 240–400px）+ 全宽 Unit 内部（内部 `5fr 7fr`：左信息 / 右对话）**；禁止等宽三/四卡并列；1440×900 首屏内可见 L0 与 L1 主体，最近结果与折叠区在首屏下缘（实测文档高约 1100px，轻滚一屏内读完）。
- **断点**（已实现到冒烟级）：`< 1120px` 侧栏收为 64px 圆点轨，Hero / Bento / 统计条 / 项目页双栏折为单列，内容内边距 32 → 16px，工具栏隐藏键帽与数据源胶囊；`.u-grid` 子项允许收缩，stepper 内部滚动；492px 视口实测无整页横向溢出。`< 768px` 的抽屉化导航与 44px 触控目标为后续项。
- 容器高度跟随内容；空列表给空状态，不撑高。

---

## 8. 交互与动效

| 触发 | 反馈 | 时长 / 缓动 | 可打断 |
|---|---|---|---|
| 点击导航 / 数字键 `1`–`6` | 切换 6 个视图并更新工具栏标题 | 瞬时 | 是 |
| 选择项目 / 深链 `?p=<name>&u=<unit_id>` | 载入该项目的 Unit 树与目标；可直接定位到指定 Unit | 瞬时 | 是 |
| 点 Unit 树节点 | 画板节点选中、祖先路径连线点亮；下方 Unit 内部同步切换（内部结构、执行链路、Agent 构成、环节步进器、检查闸门、任务与会话、会话对话） | 120ms hover / 瞬时选中 | 是 |
| 点「内部 Unit 结构」子 Unit chip | 切到该子 Unit 的树节点高亮与内部详情（等价于点画板节点） | 瞬时 | 是 |
| 点「执行链路」里的 Agent 会话节点 | 选中该会话，右侧会话对话同步切换 | 瞬时 | 是 |
| 画板缩放 / 平移 | `−` / `+` 按 15% 步进（50%–140%）、`适应` 按真实可用宽度自适应；拖动画板平移、滚轮滚动；拖动超过 8px 不触发选中；切回项目视图 / 窗口缩放时（未手动缩放）自动重新 fit | 120ms | 是 |
| 树 / 时间线切换 | 同一数据两种视图：结构（树） vs 经过（真实事件时间线，最近 14 条） | 120ms | 是 |
| 点会话按钮 / 执行链路里的会话节点 | 载入该会话真实转录；默认选该 Unit 的首个会话；超长消息 6 行 clamp，可展开全文 | 瞬时 | 是 |
| 任务卡展开验收命令 | 默认收起的 `<details>` 展开逐条验收命令（单条最大高 160px 内部滚动），不跳页 | 200ms | 是 |
| 发送意见 | 写入本地「待注入」消息（`state.localMsgs`，预览标注不写账本）并显示在对话流；scope 切换时同步作用面说明；真实合并后调用 `POST /api/console/action` → `intervene`，下一轮 prompt 注入，投递≠已读 | 200ms | 是 |
| `T` 或侧栏「切换」 | 深色 ⇄ 浅色；写入 `localStorage["as-vision-theme"]`；支持 `?theme=light` 深链 | 120ms | 是 |
| `R` 或「刷新」 | 同源 `/api/console/*` 可达时重采 10 个端点、刷新项目下拉、重新读取当前项目（含递归子 Unit）并提示「已刷新为实时数据」；离线保持带时间戳的快照并提示 | 120ms | 是 |
| 「复制摘要」 | 生成纯文本摘要（结论、三项读数、需留意清单）写入剪贴板，toast「已复制控制台摘要」 | 瞬时 | 是 |
| 证据抽屉「复制命令」 | 提取 remedy 中首条反引号命令写入剪贴板，toast「已复制命令」 | 瞬时 | 是 |
| 折叠条 / 「为什么这样判断」 | 箭头旋转 180°，内容就地显隐，`aria-expanded` 同步 | 200ms | 是 |
| 事实行 / 统计块 / 主按钮 | 打开证据抽屉 / 切到对应视图 / 切到诊断 | 瞬时 | 是 |
| ⌘K / Ctrl+K | 打开命令面板，搜页面、真实/演示项目、当前项目各 Unit、需留意检查项；`↑/↓` 选择、Enter 打开；检查项打开抽屉、项目/Unit 跳转并定位；Esc 关闭 | 200ms | 是（Esc） |
| 聚焦 | 2px `color-accent` focus-visible 外框（无发光） | 瞬时 | 是 |

---

## 9. 验收清单

- [ ] 深色为默认主题，浅色切换后所有文字对比度 ≥4.5:1；两套主题各自无纯黑 `#000000`、无霓虹发光、无紫色渐变。
- [ ] 诊断环四段比例等于真实计数（当前 24 / 2 / 5 / 0），中心总数 31；`ok` 段不吞并其他段。
- [ ] 首页结论与 `/api/console/diagnostics` 的 `verdict` 一致；`state.escalations` 等优先级更高的警告排在前面。
- [ ] `failed_units=null`、`tokens=null` 显示「未知」；`sandbox`、推进器推定值有「推定/已关闭」措辞。
- [ ] 完整性 `empty` 显示警示色，不显示绿色「通过」。
- [ ] 默认首屏只显 L0/L1；总览 6 处折叠入口默认收起（诊断 1、执行者 3、交付物 1 同规则），Unit 内部 4–5 处证据区默认折叠，统一 40px 折叠条 + 16px 线性箭头。
- [ ] 1440 宽无横向溢出、无裁切、无卡片套卡片；首帧即可读；1440×900 首屏可见 L0 与 L1 主体，最近结果位于首屏下缘。
- [ ] ⌘K、`1–6`、`T`、`R`、Esc、复制摘要、复制命令、`?theme=light`、`?p=&u=` 均可用；键盘聚焦可见。
- [ ] 项目页：Unit 树为**节点连线画板**（根居中于子节点上方、贝塞尔连线、选中节点与祖先路径高亮、缩放/适应/平移可用、单 Unit 时显示虚线「未拆子 Unit」注释节点）；**节点标题等于 `unit.goal`（该 Unit 被分配到的任务）**，kicker 只标根/子；可切时间线。
- [ ] 点任意 Unit 展开「内部 Unit 结构」（直接子 Unit chips，可下钻）、「执行链路」（`plan.tasks` → `sessions` → `checks` → `deliverable` 四列，节点状态来自真实字段，检查结论显示为中文 通过/返工/打回/未完成）、「Agent 构成」（生产 Agent 按 `sessions[].role`、审查 Agent 按 `checks[].auditor_model`，统计范围=本 Unit 含子树，条形宽度按计数比例）。
- [ ] 点 Unit 下方展开**真实轨迹步进器**（按 `unit.phase` 事件顺序；真实 `e2e-opt-1227` 显示「微观规划 → 执行 → 聚合 → 宏规划 → 完成」；失败末步红色）、检查闸门（`complete!==true` 一律显示「未完成」；`cross_family=false` 显式「同家族（降级）」）、任务与会话（验收命令默认折叠、按 `task_id` 绑定会话）；点会话显示真实转录（长消息 6 行 clamp 可展开）；发意见明确 scope/mode/投递语义且预览不写真实账本。
- [ ] 图表优先：总览诊断分布条、设备内存/磁盘/并发会话槽仪表条（0/48）、诊断页分布条、执行者角色分布条、真实轨迹步进器、时间线均按真实比例绘制；计数为 0 的区段不渲染色块。
- [ ] 多 Unit 演示项目在项目选择器与页头均带「演示样本」标记，不与真实主题混淆；三轴状态使用合法枚举、含 F1 未完成占位；离线未内置的主题明确提示需要连接服务，不伪造树。
- [ ] 交付物页列出全部真实交付（当前 2 个），按收口时间倒序；「待办与审批」按 `overview.needs_human / outbox` 真实计数渲染；实时模式优先实时 API 且递归读取子 Unit。
- [ ] 无头浏览器交互回归 47/47 通过（默认项目、缩放/适应、时间线、子树下钻、失败态轨迹、会话切换、发送意见、长消息展开、验收命令折叠、命令面板 ↑↓/Enter、主题切换、数字键、空项目兜底）；同源实时模式 9/9 通过。
- [ ] 窄屏冒烟：492px 可用视口下无整页横向溢出（`scrollWidth == innerWidth`），树按真实宽度 fit 到 0.53 并在画板内滚动；390 截图不破版（单页 1440 固定宽口径）。
- [ ] 无 lorem ipsum、无占位文案；所有数字可追溯到 19:18 真实采样或 `config/limits.json`；离线快照带采样时间。
- [ ] 无 `01/02` 编号眉标、无装饰性 `——`、无 Inter 首选、无衬线字体用于数值与标题。
- [ ] 换 App 测试：点阵画布 + 诊断环 + 三态数值纪律换到其他产品不成立。

专项规则建议：`console-progressive-disclosure` — 控制面/仪表盘 — 用户反馈「太复杂」时 — L0/L1/L2 阈值、每屏 ≤3 统计块与 ≤2 常显告警、字段到中文短句映射、统一折叠条。
专项规则建议：`console-truthful-states` — 控制面/仪表盘 — 同类 null→0 问题第 3 次出现时 — 三态渲染函数、nullable 字段白名单、诊断 verdict 优先的 Hero 判定。

---

---

## 附录 A · 项目 / Unit 树 / 会话下钻设计（调研与决策）

### A.1 外部调研：哪些做法值得借鉴

| 来源 | 关键做法 | 本提案采用 | 不照搬 |
|---|---|---|---|
| **Orca Agent Dashboard**（onorca.dev，实验性） | 统一状态符号（working / needs you / done / blocked / idle）；卡片 = 会话名 + 最后消息预览 + 状态；子 agent 嵌套折叠在父行下；「Needs You」卡用琥珀底，点击直达现场 | Unit 树节点用统一状态点 + 阶段标签；会话按钮直接下钻到转录；待裁决升级排最前 | 不做 kanban（本项目以 Unit 树为主轴）；不引入终端直连 |
| **Orca Orchestration**（Run→Task→Dispatch→Worker→helper） | 嵌套深度与级联停止语义；`send` 只证明「消息已存」，**投递 ≠ 已读**；Decision gate 是一级对象；`--json` 机器可读 | 任务/会话/检查/升级分列；意见输入显式声明「下一轮 prompt 注入 · 投递≠已读」；未决升级作为独立告警 | 不支持直接向运行中的 CLI 终端注入消息（本系统无此 API，也不安全） |
| **Langfuse Agent Graphs** | 同一 trace 的 Tree / Timeline / Graph 三视图；Aggregated（看结构）与 Expanded（看本次执行）双模式，偏好记忆 | 项目页提供「树（结构）」与「时间线（真实事件）」切换；Unit 树保持结构，事件折叠看经过 | 不做自动推断的假拓扑；数据不足就明说 |
| **LangGraph Studio** | Interrupt 断点、Edit node state → **Fork**、Re-run from checkpoint（不污染原线程） | 人工意见以独立记录提交（不原地改账本），可追踪 applied/delivered 状态 | Fork/时间旅行需后端支持，当前仅列为路线，不伪造按钮 |
| **Temporal Web UI** | Relations 树（父子/父 ID）；Timeline 事件分组；Saved Views；Signal / Update / Query 三通道；Pending activities 可点开 | Relations 语义 → Unit 树显示根/子与 parent；时间线聚合事件；三通道映射：读=GET，意见=异步介入，恢复/裁决=需参数与 epoch 校验的受控动作 | 不实现 Query/Update 协议（本项目用现成 action API） |
| **OpenAI Agents traces** | span 类型即语义（agent / generation / function / guardrail / handoff）；`group_id` 关联同一会话 | 会话以 `session key` 聚合，任务/检查/事件各自成一级对象，不混进日志行 | 不引入 OpenTelemetry 导出（超出控制台范围） |

### A.2 本系统真实数据契约（全部已在现役 API 核实）

| 层 | 端点 | 关键字段（本页实际消费） |
|---|---|---|
| 项目列表 | `GET /api/console/topics` | `name / phase / goal / origin / priority / updated_at / terminal_outcome` |
| 项目树与会话 | `GET /api/console/project_tree?name=` | `topic.unit_id / topic.total_units / topic.terminal_outcome`（只用于定位根 Unit；注意其 `sessions[].role` 是 unit_id，角色以 `quad_unit.sessions[].role` 为准） |
| Unit 详情 | `GET /api/console/quad_unit?name=&unit_id=` | `unit.phase / schedule_state / control_state / execution_mode / children_ids / failure_reason / checks{C1,C2,E1,C3,C4,F1} / usage`；`plan.tasks[]`（`id,kind,goal,verify_commands,write_set,depends_on`）；`task_runs[task_id]`（`status,verify_ok,merged,changed_files,branch,verify,output,error`）；`sessions[]`（`key,role,task_id,current`）；`events[]`（`ts,event,to,why`）；`deliverable`；`escalations` |
| 会话转录 | `GET /api/console/session?topic=&key=` | `messages[{role,tool,content,ts}] / count / total / truncated / has_more` |
| 人工意见 | `POST /api/console/action {action:"intervene", topic, scope, mode, prompt}` | scope ∈ `topic / plan / assembly / final`（Quad 无 `workstream`）；mode ∈ `note / steer`；写入 `human:<scope>:<id>` 槽，**下一轮对应角色 prompt 读取**；`steer` 用于规划/汇总面时按干预语义重排 |
| Unit 级控制 | `POST /api/console/action` | `quad_pause {unit_id, instruction, request_id}`；`quad_resume {unit_id, request_id, expected_epoch, steer}`（仅 `control_state=paused`）；`quad_escalation_resolve {unit_id, escalation_id, decision, reason, expected_rev, expected_epoch}` |

### A.3 交互模型（最终采用）

1. **项目选择器**位于项目页顶部：`<select>` 列出真实主题（按阶段标注）+ 末尾「多 Unit 演示」项；演示项带「演示样本」徽标。支持 `?p=<项目>&u=<unit_id>` 深链。
2. **全宽 Unit 树画板**：按 `children_ids` 做 tidy-tree 布局（叶节点等宽排开、父节点居中于首尾子节点之上，节点 184×88、横距 16、纵距 40、边距 24），用 SVG 三次贝塞尔曲线连接父子；**节点卡标题 = 该 Unit 被分配到的任务（`unit.goal`，2 行截断，kicker 仅标「根 Unit / 子 Unit」）**，顶部状态点（完成 ok / 执行中 run 实心 / 等子 Unit 空心环 / 暂停阻塞 warn / 失败 err / 未开始 unk）+ 阶段，底部 C1/C2/E1/C3/C4/F1 小圆点 + 会话数；选中节点与祖先路径连线点亮为强调色；支持 `− / + / 适应` 与拖拽平移；单 Unit 项目画 24px 边距的虚线注释节点「未拆子 Unit · direct」，不伪造子 Unit。右上「树 / 时间线」双视图：时间线把真实 `events[]` 排成竖轴圆点时间线（最近 14 条）。画板在切到项目视图 / 窗口变化时按真实可用宽度重新 fit。
3. **Unit 内部（树画板下方全宽卡片）**：先展开**内部结构区**——① 内部 Unit 结构：直接子 Unit 以 chips 列出（名称同样用被分配任务），点击下钻；② 执行链路四列：`任务 plan.tasks` → `Agent 会话 sessions`（仅按 `task_id` 与任务绑定的会话进入该列；未绑定任务的规划/探索会话单列在下方；点会话即选中）→ `检查者 checks`（审查模型、跨家族 / 同家族（降级）分两行常显、中文裁决）→ `交付 deliverable`，列顶对齐、箭头 48px 对齐首行；③ Agent 构成双条形图：执行会话按 `sessions[].role`、审查检查按 `checks[].auditor_model`，统计本 Unit 含子树，标题直接写明「条 / 次」而非「Agent 个数」。随后是 5:7 双栏：
   - 头：根/子 Unit + `unit_id` + 目标（3 行 clamp，`title` 可看全文）+ 阶段徽标 + `直跑 direct / 调度 已完结 / 控制 未暂停` 中文状态（`title` 保留原始枚举）+ 失败原因（如有）+ 用量事实签（模型调用 / tokens 估算 / 活跃秒）+「发意见」跳转。
   - **环节轨**：不再画固定线性九态；直接按 `events` 中 `unit.phase` 的真实顺序还原轨迹（连续重复去重，末位补当前阶段），首步起每个迁移连线点亮，末步为当前（失败为红）；每步 tooltip 带阶段码与时间。真实 direct 单位呈现 `微观规划 → 执行 → 聚合 → 宏规划 → 完成`，与 `phase_mode=REVERSE` 的实际执行顺序一致。
   - **检查闸门**：按存在的 `checks` 显示 `C1/C2/E1/C3/C4/F1` 徽标 + 审查模型 + 跨家族 / 同家族（降级）；仅 `complete===true` 才映射为通过/返工/打回，否则一律「未完成」；轮次放在 chip `title` 与检查详情。
   - **任务与 Agent 会话**：`plan.tasks[]` 每项展示任务 id、kind、`task_runs` 状态、验收结论（`verify_ok`）、改动文件数；**验收命令默认折叠**（`<details>` 显示「验收命令 N 条」，展开逐条 `<pre>`，单条最大高 160px）；对应 `sessions` 按 `task_id` 匹配渲染会话按钮（角色、会话短 id、消息数、时间）。
   - **会话对话**：真实转录（`messages[].role/content/ts`）；超过 420 字符默认 6 行 clamp +「展开全文 · N 字符」；`human` 本地待注入消息以虚线气泡单独标注「待注入（预览）」。
   - **意见输入**：`scope`（topic/plan/assembly/final，带作用面释义）+ `mode`（note / steer）+ 文本域 + 发送；页脚固定说明「下一轮 prompt 注入 · 不会插入运行中的 CLI 终端 · 投递 ≠ 已读 · 预览不写账本」。
   - **证据折叠**：最近事件、检查详情与缺陷（含 complete/verdict/confidence/rounds/审查者/家族）、任务运行记录、交付物节选（标注原文总字符）、真实干预方式（intervene 的 4 个 Quad scope + workstream 仅经典工作流 + quad_pause / quad_resume / quad_escalation_resolve）。
4. **真实 vs 演示**：离线单文件内嵌**采样当时真实存在的 2 个主题**（`e2e-opt-1227` 18:55 收口、`mcode-e2e-hello` 16:24 收口，均 closed，单 Unit 直跑）与 1 个明确标注的多 Unit 演示项目（`demo-order-split`，5 个 Unit、树深 3 层：根等待子（F1 未完成）→ API 契约完成（其下 schema 子 Unit 完成）/ 迁移脚本执行中 / 回归测试失败）；其余主题在离线时明确提示需连接服务，不伪造树。同源服务可达时改用实时 API：`loadProject` 先 `project_tree` 定位根，再按 `children_ids` BFS 拉取每个 `quad_unit` 与前 3 个会话转录。

### A.4 为什么这样取舍

- **不做「向运行中终端注入 prompt」**：本项目真实机制是安全点人工意见（`intervene`）与 Unit 级 pause/resume，没有终端注入 API；把不安全/不存在的能力画成按钮就是欺骗。UI 用「意见」而不是「发消息」，并在输入区固定解释投递语义，对应 Orca 的「sent ≠ read」教训。
- **树用轻量节点连线画板而不是自由节点编辑器**：采用 tidy-tree 自动布局 + SVG 贝塞尔连线 + 有限缩放（50%–140%）与拖拽平移，既保留「画板/图表」的空间结构感，又避免手排坐标与 DAG 依赖交叉的复杂度；EP 依赖关系仍以 `depends_on` 留在数据里，后续可在画板上叠加依赖虚线（本次不画，避免非树边把结构图搅乱）。
- **不在总览堆下钻信息**：总览回答「能否用」，项目页回答「怎么跑的、卡在哪、要说什么」，两层职责分离，维持 L0/L1 一屏可读。
- **检查/会话必须分开看**：`checks` 是闸门裁决，`task_runs.verify` 是执行自测，二者可能冲突（如 C1 发现验收命令无断言）；UI 并列展示，不合并成单一「通过」。

### A.5 后续路线（未在本次实现，不画假按钮）

1. Unit 级暂停/恢复确认单（preflight：target / epoch / instruction → 调 `quad_pause` / `quad_resume`）。
2. 升级裁决抽屉（`quad_escalation_resolve` 的 decision 表单与证据引用）。
3. 检查缺陷跳转到 `fix.where` 文件/行。
4. 干预状态回执（pending → applied → delivered）与历史时间线合并。

## 收尾说明

本轮（v7）交付：`DESIGN-SPEC.md`（本规格，含 §3.2 两轮审计 E1–E27 与附录 A 调研/下钻设计）+ `DESIGN-PREVIEW.html`（单文件、内联 CSS/JS、内嵌 **2026-12-27 19:18:41** 真实 API 采样：2 个真实主题下钻数据 + 2 个已收口交付 + 1 个标注的多 Unit 演示样本；从控制台服务同源打开会自动切实时并优先实时读取）。

**验证记录**：H1–H4 静态门全过（0 外链、0 占位、0 装饰破折号、0 Inter/衬线首选；36 个 hex 与全部 px 均可追溯本规格）；无头浏览器交互断言 **47/47 通过**；同源代理实时模式断言 **9/9 通过**；1440 深色/浅色、项目/诊断/执行者/交付物/更多、492px 窄屏与 390 截图核对。

预览深链：`DESIGN-PREVIEW.html`（默认最新真实项目 `e2e-opt-1227`）、`?p=mcode-e2e-hello#project`（看真实同家族降级 + 折叠验收命令 + 长转录）、`?p=demo-order-split#project`（多 Unit 画板）、`?p=demo-order-split&u=demo-u-test#project`（失败态真实轨迹）、`?theme=light`（浅色）。

后续可选：① 连上 Ardot MCP 按规格落画布；② 将本提案的视觉与交互合并进现役 `/console` 文件；③ 按 A.5 路线补 Unit 级暂停/恢复确认单与升级裁决抽屉。

要改哪几节告诉我；连上画布后我按规格落稿。
