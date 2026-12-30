# macOS launchd 常驻服务

`agent_stack.ops.services` 是三平台统一的用户服务抽象。在 macOS 上，
`install()` 会用 `plistlib` 生成并幂等注册
`~/Library/LaunchAgents/com.agent-stack.<base>.plist`，不再要求手工 `sed`
模板。`launchd/*.plist.template` 仅保留为字段参考与排障样例。

模板字段参考（等价于 Linux 的 `agent-flow.service`、`agent-dashboard.service`
与 `agent-autonomy.service`）：

| 模板 | 作用 | 日志 |
|---|---|---|
| `com.agent-stack.flow.plist.template` | 推进器 `scripts/flow.py run --loop` | `~/life/logs/agent-flow.{out,err}.log` |
| `com.agent-stack.dashboard.plist.template` | 看板 `scripts/agent-dashboard.py`（仅 127.0.0.1:9200） | `~/life/logs/agent-dashboard.{out,err}.log` |
| `com.agent-stack.autonomy.plist.template` | 自主探索 `scripts/autonomy.py --loop`（管理者/探索者/立项，自进化闭环常驻触发器） | `~/life/logs/agent-autonomy.{out,err}.log` |

`install()` 生成的 plist 包含：

- `Label`：`com.agent-stack.<base>`
- `ProgramArguments`：实际服务命令行
- `WorkingDirectory`：仓库根目录
- `EnvironmentVariables`：`PYTHONPATH`、`AGENT_STACK_ROOT` 等
- `RunAtLoad = true`
- `KeepAlive = true`
- `ThrottleInterval = 10`
- `StandardOutPath` / `StandardErrorPath`：默认在
  `~/Library/Logs/agent-stack/<base>.{out,err}.log`

## 自动安装

```bash
STACK="/path/to/make-things-easy"
PY="$HOME/miniconda3/envs/make-things-easy/bin/python"
cd "$STACK"
"$PY" - <<'PY'
import sys
from pathlib import Path
from agent_stack.ops.services import install

root = Path.cwd()
py = sys.executable

install(
    "flow",
    [py, str(root / "scripts" / "flow.py"), "run", "--loop"],
    cwd=root,
    description="agent-stack flow loop",
)
install(
    "dashboard",
    [py, str(root / "scripts" / "agent-dashboard.py")],
    cwd=root,
    description="agent-stack dashboard",
)
PY
```

`install()` 默认会写入 plist、幂等执行旧服务的 `bootout`，再执行
`bootstrap gui/<uid> <plist>`；`restart=True` 时最后用
`kickstart -k gui/<uid>/<label>` 确保加载新配置。

查询和动作也走同一抽象：

```python
from agent_stack.ops import services

services.status("flow")          # installed/enabled/active/main_pid/detail
services.is_active("flow")       # 仅确定 running 时为 True
services.is_enabled("flow")      # 仅确定 enabled 时为 True
services.start("flow")
services.stop("flow")            # bootout
services.restart("flow")         # kickstart -k；未加载时先 bootstrap
services.uninstall("flow")       # bootout + 删除 plist
services.list_installed()
services.diagnose()
```

CLI 侧的 `agent-stack status`、`agent-stack doctor`、`halt`/`resume` 等服务段
同样通过 `agent_stack.ops.services` 读取真实 launchd 状态；未安装时显示
`not-installed`，查询失败时显示 `unknown`，不会再把“macOS 不支持 systemd”
误报成服务未运行。

## 手工 launchctl 排障

```bash
UID_="$(id -u)"
LABEL="com.agent-stack.flow"

launchctl print "gui/${UID_}/${LABEL}"
launchctl print-disabled "gui/${UID_}"
launchctl kickstart -k "gui/${UID_}/${LABEL}"
launchctl bootout "gui/${UID_}/${LABEL}"
launchctl bootstrap "gui/${UID_}" \
  "$HOME/Library/LaunchAgents/${LABEL}.plist"
```

`launchctl print` 中 `state = running` 且 `pid = N` 才被判定为运行中；
`pid = 0`、任务未加载或查询失败都不会伪造主进程号。

## 卸载

```python
from agent_stack.ops.services import uninstall
uninstall("flow")
uninstall("dashboard")
```

等价手工命令：

```bash
launchctl bootout "gui/$(id -u)/com.agent-stack.flow" 2>/dev/null || true
launchctl bootout "gui/$(id -u)/com.agent-stack.dashboard" 2>/dev/null || true
launchctl bootout "gui/$(id -u)/com.agent-stack.autonomy" 2>/dev/null || true
rm -f "$HOME/Library/LaunchAgents/com.agent-stack."{flow,dashboard,autonomy}.plist
```

## 不装 launchd 的手动方式

只想临时跑一轮：`python scripts/flow.py run --loop`（前台运行，Ctrl-C 退出；
loop.lease 文件锁保证不会与 launchd 版本双跑）。

`agent-supervisor` 也可以由同一抽象安装为 launchd 服务；它的 Linux 专属
`agent-bridge.path` 事件触发单元在 macOS 上没有原生 `.path` 等价物，相关
消息桥能力仍需以实际部署平台为准。
