# PR #2 合并材料：v6.75–v6.80 整系统升级

> 历史 PR 合并材料（v6.75–v6.80，已合并 main `5136c75`）；当前实现与限制以 [STATUS_ZH.md](STATUS_ZH.md) 为准（2026-12-26 复核）。

> 分支 `feat/v675-deep-optimization` → `main`。本文是 PR 描述的权威材料：
> 合并前把本文贴进 PR 描述即可。结论先行，证据与限制分开写，
> 已实现 / 已验证 / 未证明不混谈。

## 一句话

把系统从「五套子系统拼凑、legacy 与 Quad 双引擎」收敛为
**一个确定性控制面 + 任意 agent 执行 + 协议层复用**：
Quad 唯一引擎、默认拒绝沙箱、探索者向外/管理者向内自进化、
人工可接手、结构化观测。版本 6.74.0 → 6.80.0。

## 规模（合并前快照）

- 17 个提交（另含本批 strict 沙箱 + 版本/文档同步），约 141 文件变更，
  新增约 8.0k 行、删除约 19.9k 行（净删约 11.9k 行，删除为主）。
- `src/` 约 6.6 万行 Python，stdlib only、零第三方依赖。
- `tests/unit/` 103 个单测文件（PR #2 合并时的时点数字；当前值以 `docs/ARCHITECTURE_ZH.md §14.1` 与 `docs/STATUS_ZH.md` 为准），清单与磁盘由架构闸 A14 核对。

## 按版本做了什么

### v6.75 外部复用
- 进展账本停滞评估（Magentic-One 式）、提议新颖性去重（AI Scientist 式）、
  Unit spec 认知类型（ROMA/WriteHERE 式）。见 `docs/EXTERNAL_REUSE_ZH.md`。

### v6.76 便携插件架构
- agent 注册表按 PATH 发现本机 claude/codex/hermes 等；每 Unit
  `spec.agent` 路由（Unit > 角色 > 默认，降级显式标记）；
  magpie/LiteLLM/任意 OpenAI 兼容端点的供应聚合预设，只认协议不存密钥。
  见 `docs/PORTABLE_PLUGIN_ZH.md`。

### v6.77 企业级硬化第一批
- 每 Unit agent 路由接进派发主路径；反馈学习环接线（停滞评估 +
  校准 advisory 落事件）；checker 低置信度 pass 降返工；终态结构
  字段封锁；坏 unit.json 隔离不砖全树；状态枚举/类型校验与未知
  字段前向保留；事件账加锁。

### v6.78 删除旧件 + 协议复用 + 硬闸
- **删不修**：omniroute-shim、个人残留、legacy unit 引擎与孤儿
  模块、经典 pipeline（净删约 1.5 万行）。Quad 唯一引擎；
  legacy topic 明确拒绝（`LegacyEngineRetiredError`）；
  自治落地改走 Quad intake。
- OTel gen_ai span 导出；agent/gateway 发现接线（registry discover +
  magpie/LiteLLM probe，本机未响应时如实标注）。
- MCP stdio JSON-RPC client（initialize/tools/list/tools/call，
  超时与结构化错误，纯 stdlib）。
- checker 跨家族独立默认要求：单家族明确降级事件 + 阈值提高；
  evidence coverage 低分 pass 降返工。
- verify/非 strict 沙箱默认拒绝最小可见（tmpfs 根 + 系统必需路径 +
  Python 前缀 + 工作区 + 显式只读路径，宿主 HOME 不可见）。
- token/wall 硬预算闸：并行预留、超限整单 fail-closed 拒绝、
  结算释放差额；exec 资源限额；ApiAgent 特权命令拒绝。
- 首次使用闭环：submit 输出推进路径（run/daemon/result），后端
  缺失明确报错，不伪造 running。
- Q1 同预算基准臂可跑：fake executor 下 phase=closed、
  hidden acceptance 通过、capability_claim=false。

### v6.79 自主双角色 + 工具面 + 校准 + 产品面
- **探索者向外**：8 个能力缺口主题生成研究任务，GitHub/arXiv/文档
  三源 fetcher（限速、缓存、来源标注），模型 analyzer 做
  adopt/adapt/reject 深度对比（只能引用实际取到的文档，防伪造
  来源；不可用降级确定性评估并标注）；无来源提议拒绝入库，
  无网明确降级不伪造。
- **管理者向内**：attempt 账本、失败模式、checker 分歧、token、
  停滞、代码规模指标 → 带证据数字与根因假设的内部提议；
  指标不足不硬凑。管理者发现的弱主题优先喂给探索者。
- 两者节奏/配额分离，提议统一队列新颖性去重，经检查者审查后
  Quad intake 落地（生产/判断分离不因自进化破例）。
- MCP 工具注入 agent 工具面（api_agent 工具表 + CLI agent 提示
  清单），调用经控制面审计落账、参数脱敏。
- 校准有界自动调阈：样本门槛 + 信号阈 + 单步/绝对双封顶 +
  history 留痕 + 可回滚；委派与调度真读校准值。
- 产品面：install 自治改 opt-in、路径全部由文件位置推导删硬编码、
  `agent-stack config validate|show`。

### v6.80 人工闭环 + 观测 + strict 沙箱
- needs-human 从只能看变成带稳定编号的一键动作
  （resolve/snooze/retry/recover），隔离区一键恢复不用内部参数，
  全部动作审计落账，控制台与 CLI 同源。
- 结构化观测地基：JSON 事件日志（脱敏、永不抛、失败可见）+
  Prometheus 指标导出；阶段转移/判定/隔离/intake/autonomy 接线。
- **strict agent 沙箱默认拒绝最小可见**：Quad 会话不再
  `--ro-bind / /` 全盘只读 + secret mask，只挂系统必需路径、
  Python 前缀、agent 二进制工具链闭包（符号链接目标、venv 根、
  shebang 解释器目录）、`AGENT_STACK_SANDBOX_RO_PATHS` 显式
  只读路径、Hermes installs（只读）与 profile 分区、workspace
  （.git 只读）。闭包解析不了或点名路径不存在/为根目录时明确
  降级：note 明示 + obslog `sandbox.strict.degraded` 事件 + 计数，
  仍最小可见，不回退全盘。bwrap/userns 不可用仍 fail-closed。

## 验证证据

- 每批本地静态闸全过：`scripts/lint.py`、`scripts/docscheck.py`、
  `scripts/privacy-scan.py`、`scripts/arch-map.py --check`、
  `tests/test-architecture.py`（40/40）。
- 每批相关单测全过并带负向用例（新闸门故意破坏证明会红）；
  代表性新测试：`test_v675_reuse`、`test_v676_portable`、
  `test_v677_enterprise`、`test_v678_reuse`、`test_mcp_client`（21）、
  `test_checker_independence`、`test_sandbox_claim`（含 strict
  最小可见/闭包/降级）、`test_autonomy_roles`、`test_v679_closure`（16）、
  `test_v680_human`、`test_v680_obslog`。
- 分支每批推送后 GitHub Actions 三平台（Ubuntu/Windows/macOS，
  Python 3.12）CI 全绿，以 PR 页面最新 head 的 check-runs 为准。
- 本地 VM 全量套件有环境基线失败（bwrap proc 挂载、git autocrlf
  等），本地未全绿；CI 是全绿证据。

## 已知限制（合并后仍成立）

1. **价值未证明**：Q1 只有 fake executor 数据；真实 agent 同预算
   pilot（Quad vs 单 agent、隐藏验收）未跑，优越性未测量。
2. **真实联调未做**：magpie/LiteLLM 本机未响应、MCP 真 server、
   探索者模型 analyzer、Claude/Codex 混跑均未在真实设备验证；
   接口与降级已备，证据是 fake/离线测试。
3. **strict 闭包靠枚举**：工具链若在二进制目录/Python 前缀/系统
   路径之外且未用 `AGENT_STACK_SANDBOX_RO_PATHS` 点名，agent 会
   起不来——失败显式（降级事件），但部署时需按本机布局点名。
4. **旧路径隔离较弱**：ApiAgent shell 模式未沙箱包裹；
   旧 life 进化环脚本 life.py（原位于 scripts/ 目录，已退役删除）、`manager.py`、`topic.py` 的 overlay 会话
   仍是全盘只读 + secret mask，未迁最小可见。
5. **CI workflow 未升级**：改进版 workflow 因集成权限推不上
   （patch 已导出），远端仍是旧版三平台 Python 3.12。
6. 校准阈值、委派/调度分数是启发式，真实账本积累前基本不触发
   自动调整；最优性未证明。
7. dashboard 单文件体积、scripts 层瘦身、生成数据移出仓库、
   CLI bash→Python 仍是路线图项，未在本 PR 处理。

## 合并检查单

- [ ] PR 页面最新 head 三平台 CI 全绿
- [ ] 版本单一事实源一致（pyproject / `__init__` / CHANGELOG = 6.80.0，
      docscheck 闸门核对）
- [ ] README 中英文与 CHANGELOG 已同步 v6.75–v6.80
- [ ] 合并后删除 `feat/v675-deep-optimization` 分支
- [ ] 部署机按本机 agent 布局核对 `AGENT_STACK_SANDBOX_RO_PATHS`
      与 `agent-stack doctor`，再启用自治（install 默认 opt-in）
