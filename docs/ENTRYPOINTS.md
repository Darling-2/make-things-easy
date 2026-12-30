# 入口清单（manifest）

新增/删除入口必须同步本表；`python3 scripts/entrypoint-check.py` 校验。
核对基线：2026-12-26（v6.85.0 + 收口提交）；校验范围含 `systemd/` 单元交叉引用与脚本 `src` 路径引导。

| 入口 | 用途 |
|---|---|
| `bin/agent-stack` | CLI 主入口 |
| `scripts/flow.py` | Topic 推进/结果 |
| `scripts/autonomy.py` | 自主探索 |
| `scripts/manager.py` | Topic Manager 巡检 |
| `scripts/agent-dashboard.py` | 控制台 HTTP（:9200） |
| `scripts/dashboard-serve.sh` | 看板后台启停/状态脚本（手动入口：start/stop/status/restart/logs，macOS 与无 systemd 机器用） |
| `scripts/agent-gateway.py` | 外部提交 HTTP（:9300） |
| `scripts/agent-bridge.py` | 消息投递桥 |
| `scripts/agent-inbox.py` | 外部信箱 |
| `scripts/supervisor.py` | 监督/恢复 |
| `scripts/quad-bench.py` | Quad/single 同预算基准 |
| `scripts/agent-hooks.py` | 会话实时状态 hook 安装/检查（codebuddy 每轮 --settings 自动注入；copilot/codex 显式 install/uninstall，保留他人条目） |
| `scripts/legacy-drain.py` | legacy 排空观测 |
| `scripts/model-provenance.py` | 模型生成数据 provenance |
| `scripts/entrypoint-check.py` | 本清单校验 |
| `scripts/system_manager.py` | 系统 Manager（systemd agent-system-manager） |
| `scripts/daily_digest.py` | 每日状态摘要 dead-man switch（systemd agent-daily-digest.timer 08:30） |
| `scripts/self_evolve.py` | 沙盒自进化（**手动入口**：默认 prepare-only，不接调度/探索者自动落地） |
| `scripts/model-rateplan.py` | 限速计划查看/检查（**手动入口**：薄壳转发 gateways.model.rateplan.main，bin 无对应命令） |
| `scripts/skills.py` | 技能生命周期 CLI（`bin/agent-stack skills`） |
| `scripts/search.py` | 跨 Topic 只读 FTS5 检索与索引（`bin/agent-stack search`） |
| `scripts/memory.py` | 有界用户画像/长期记忆（`bin/agent-stack memory`） |
| `dashboard/console.html` | 控制台页面 |
