# 入口清单（manifest）

新增/删除入口必须同步本表；`python3 scripts/entrypoint-check.py` 校验。
核对基线：2026-12-26（v6.85.0 + 收口提交）；校验范围含 `systemd/` 单元交叉引用与脚本 `src` 路径引导。

| 入口 | 用途 |
|---|---|
| `bin/agent-stack` | CLI 主入口（POSIX bash，Linux/macOS/Git Bash） |
| `bin/agent-stack.py` | 跨平台 Python 启动器（Windows 原生；注入 PYTHONPATH/AGENT_STACK_PYSRC，委托 flow.py 等现有 Python 入口，透传退出码） |
| `bin/agent-stack.cmd` | Windows cmd.exe 包装：选 `py -3`/`python` 运行 `agent-stack.py`（路径加引号，`%*` 透传） |
| `bin/agent-stack.ps1` | Windows PowerShell 包装：选 `py`/`python` 运行 `agent-stack.py`（`@args` 透传） |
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

## Windows 原生入口说明

- `bin/agent-stack.py` 是跨平台 Python 启动器（macOS/Linux 也可直接 `python bin/agent-stack.py`）：注入 `PYTHONPATH=<root>/src`、`AGENT_STACK_PYSRC`、`AGENT_STACK_ROOT`，保留调用方的 `AGENT_STACK_HOME`，并把 `result/brief/status/flow/setup` 等核心命令原样委托给 `scripts/flow.py` 等现有 Python 入口，退出码透传。
- `bin/agent-stack.cmd` / `bin/agent-stack.ps1` 是薄包装：分别用 `py -3`（不可用时回退 `python`）运行上述启动器，路径统一加引号、参数原样透传（`%*` / `@args`）。
- 形态边界：`bin/` 与 `scripts/` 不进 wheel（`pyproject.toml` 仅注册 `agent-stack-bootstrap` console script，`packages.find` 只收 `src`）。因此 `result/brief/flow` 等源码入口在**源码检出**中可用；pip 安装形态只有 `agent-stack-bootstrap` 与 `python -m agent_stack.apps.*`，启动器在缺 `scripts/flow.py` 时会明确报错而非伪造成功。
- 完整 `doctor` 配置/profile 体检、`install`、服务/`loop` 等由 POSIX bash 入口与 systemd/launchd 承载的命令，Windows 原生启动器尚未移植，会明确提示改用 Git Bash/WSL；这是诚实的能力边界，不是静默成功。
- `.cmd` 为线性脚本（无 label/goto/括号块）以兼容 LF 检出；若 Windows 真机出现批处理解析问题，持久修复是在 `.gitattributes` 为 `*.cmd` 增加 `text eol=crlf`（该文件不在本入口 owner 改动范围）。Windows 真机行为由 CI 的 `cmd /c bin\agent-stack.cmd --help` 与 PowerShell 用例验证。
