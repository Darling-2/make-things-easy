# 入口清单（manifest）

新增/删除入口必须同步本表；`python3 scripts/entrypoint-check.py` 校验。
核对基线：2026-12-30（main 134faab / v6.86.0）；校验范围含 manifest 条目
is_file、`bin/agent-stack` 与 `launchd/` plist、`systemd/` 单元的反向引用
登记、pyproject `[project.scripts]` 入口可解析且登记、脚本 `src` 路径引导。
本机专属引用（发布副本排除）登记在 entrypoint-check 的 `LOCAL_ONLY_REFS`
并写理由，当前无条目。

## 主入口与安装

| 入口 | 用途 |
|---|---|
| `bin/agent-stack` | CLI 主入口（子命令分发） |
| `install.sh` | 幂等安装/重新应用到 Hermes（`agent-stack install`） |
| `lib/apply-config.py` | 把 agent-stack 配置段幂等写入 Hermes config.yaml（doctor 读其 OWNED） |
| `agent-stack-bootstrap`（pyproject `[project.scripts]` → `src/agent_stack/apps/bootstrap.py` 的 main） | pip 安装后的一键引导入口 |
| `plugins/agent_stack/__init__.py` | Hermes 原生工具插件（暴露 agent-stack 能力） |
| `plugins/web/local_http/provider.py` | 免费本地 HTTP web extract provider |

## 常驻与调度（systemd / launchd 引用）

| 入口 | 用途 |
|---|---|
| `scripts/flow.py` | Topic 推进/结果（systemd agent-flow / launchd flow） |
| `scripts/autonomy.py` | 自主探索（systemd agent-autonomy / launchd autonomy） |
| `scripts/agent-dashboard.py` | 控制台 HTTP（:9200，systemd agent-dashboard / launchd dashboard） |
| `scripts/agent-bridge.py` | 消息投递桥（systemd agent-bridge） |
| `scripts/supervisor.py` | 监督/恢复（systemd agent-supervisor） |
| `scripts/system_manager.py` | 系统 Manager（systemd agent-system-manager） |
| `scripts/daily_digest.py` | 每日状态摘要 dead-man switch（systemd agent-daily-digest.timer 08:30） |
| `launchd/com.agent-stack.flow.plist.template` | macOS 推进器 launchd 模板 |
| `launchd/com.agent-stack.autonomy.plist.template` | macOS 自主探索 launchd 模板 |
| `launchd/com.agent-stack.dashboard.plist.template` | macOS 控制台 launchd 模板 |
| `scripts/dashboard-serve.sh` | 看板后台启停/状态脚本（手动入口：start/stop/status/restart/logs，macOS 与无 systemd 机器用） |
| `dashboard/console.html` | 控制台页面 |

## bin/agent-stack 分发引用的脚本

| 入口 | 用途 |
|---|---|
| `scripts/activity.py` | 看哪个 agent 刚才干了什么、内容是什么 |
| `scripts/arch-map.py` | 架构分层/隔离/循环闸（`--check`） |
| `scripts/backup.py` | 状态备份（due.py 到期触发） |
| `scripts/daily_review.py` | 每日审核：改了什么、要不要回滚 |
| `scripts/dash-shot.py` | 观测台截图发到手机 |
| `scripts/dash-text.py` | 终端版 agent 看板 |
| `scripts/demo.py` | 30 秒零密钥演示：真实 Quad 控制面跑完整交付链 |
| `scripts/docscheck.py` | 文档↔CLI/计数一致性闸（薄壳，核心在 ops.docscheck） |
| `scripts/due.py` | 到期任务条件触发调度 |
| `scripts/fitness.py` | 尝试打分与最佳尝试判定 |
| `scripts/health.py` | 长期健康档案（只记录不动作） |
| `scripts/hygiene.py` | 长期卫生周检 + 上帝文件增长闸 |
| `scripts/intake.py` | 请求分诊：该不该进系统、属于哪个项目 |
| `scripts/life.py` | 自主循环：观察→提议→实现→盲审→集成→归档 |
| `scripts/lint.py` | 无依赖静态检查（未定义名/吞异常/语法/重复函数） |
| `scripts/maintenance.py` | 每周维护（Hermes 未用能力盘点） |
| `scripts/mcp-tools.py` | `agent-stack mcp tools|call` 入口 |
| `scripts/memory.py` | 有界用户画像/长期记忆（`agent-stack memory`） |
| `scripts/messaging-platform.py` | 配置消息平台入口（微信/Telegram 等） |
| `scripts/metrics.py` | 系统改进度量 |
| `scripts/model-allocator.py` | 按任务类型分配模型、防并发撞车 |
| `scripts/model-stats.py` | 模型稳定性实账 |
| `scripts/notify.py` | 重要事项推送到手机 |
| `scripts/policy-status.py` | 调用策略状态（doctor/status 用） |
| `scripts/priv-exec` | 特权动作唯一入口（root 拥有，agent 不可写；部署副本逐字比对） |
| `scripts/programmatic_profile_compression.py` | 程序化 profile 功能裁剪 |
| `scripts/providers-status.py` | 模型供应商摘要（doctor/status 用） |
| `scripts/quad-bench.py` | Quad/single 同预算基准 |
| `scripts/queue-gc.py` | 消息队列死水清理 |
| `scripts/recover.py` | 独立于主执行器的恢复路径 |
| `scripts/room.py` | 群聊房间（共享频道） |
| `scripts/search.py` | 跨 Topic 只读 FTS5 检索与索引（`agent-stack search`） |
| `scripts/selftest.py` | 网关与档位自检 |
| `scripts/skills.py` | 技能生命周期 CLI（`agent-stack skills`） |
| `scripts/switch-tier.sh` | 一键切换 Hermes 主模型档位（`agent-stack tiers`） |
| `scripts/sync-profile.py` | 主 profile 关键配置同步到所有 profile |
| `scripts/tell.py` | 给另一个 agent 写一句话（投递消息队列） |
| `scripts/topic.py` | Topic 隔离/任务账本/事件日志 |
| `scripts/user-activity.py` | 判断人是否在用这台机器 |
| `scripts/wake.py` | 叫醒空闲推进器（事件驱动） |
| `src/agent_stack/apps/config_cli.py` | 配置面收口（`agent-stack config`，bin 以 `-m` 调用） |
| `src/agent_stack/apps/discovery.py` | 本机能力发现矩阵（bin 以 `-m` 调用） |
| `src/agent_stack/flow/human_actions.py` | 人工干预闭环处置（bin 以 `-m` 调用） |

## 手动入口（无自动调用方，登记保命）

| 入口 | 用途 |
|---|---|
| `scripts/manager.py` | Topic Manager 巡检 |
| `scripts/agent-gateway.py` | 外部提交 HTTP（:9300） |
| `scripts/agent-inbox.py` | 外部信箱 |
| `scripts/legacy-drain.py` | legacy 排空观测 |
| `scripts/model-provenance.py` | 模型生成数据 provenance |
| `scripts/entrypoint-check.py` | 本清单校验 |
| `scripts/self_evolve.py` | 沙盒自进化（默认 prepare-only，不接调度自动落地） |
| `scripts/live-proof.py` | 真实证明一键入口（手动入口：pilot/orca/magpie/overlay 四件，判读见 docs/LIVE_PROOF_RUNBOOK_ZH.md） |
| `scripts/model-rateplan.py` | 限速计划查看/检查（薄壳转发 gateways.model.rateplan.main，bin 无对应命令） |
