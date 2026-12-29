# macOS 常驻：launchd 模板（Linux 才用 systemd）

Linux 下 `agent-flow` / `agent-dashboard` 由 `systemd --user` 常驻。
macOS 没有 systemd：`agent-stack doctor` 的常驻单元一栏会查不到状态，
推进器与到期维护不会自己跑（topic 停在 `running` 没人收）。

本目录提供三份 launchd 模板（等价于 Linux 的 `agent-flow.service`、
`agent-dashboard.service` 与 `agent-autonomy.service`）：

| 模板 | 作用 | 日志 |
|---|---|---|
| `com.agent-stack.flow.plist.template` | 推进器 `scripts/flow.py run --loop` | `~/life/logs/agent-flow.{out,err}.log` |
| `com.agent-stack.dashboard.plist.template` | 看板 `scripts/agent-dashboard.py`（仅 127.0.0.1:9200） | `~/life/logs/agent-dashboard.{out,err}.log` |
| `com.agent-stack.autonomy.plist.template` | 自主探索 `scripts/autonomy.py --loop`（管理者/探索者/立项，自进化闭环常驻触发器） | `~/life/logs/agent-autonomy.{out,err}.log` |

`agent-supervisor` 与 systemd 强耦合（`systemctl --user` 查 MainPID / 重启单元 /
`agent-bridge.path`），macOS 上没有等价实现：不提供模板。进程级崩溃重启由
launchd 的 `KeepAlive` 承担；心跳卡死看门狗在 macOS 上缺位（如实降级）。

## 安装

```bash
STACK="/path/to/make-things-easy"        # 本仓库绝对路径
PY="$HOME/miniconda3/bin/python"          # 项目 conda 环境的 python（≥3.10）
mkdir -p "$HOME/life/logs" "$HOME/Library/LaunchAgents"
for name in com.agent-stack.flow com.agent-stack.dashboard com.agent-stack.autonomy; do
  sed -e "s|__STACK__|$STACK|g" -e "s|__PYTHON__|$PY|g" -e "s|__HOME__|$HOME|g" \
    "$STACK/launchd/${name}.plist.template" \
    > "$HOME/Library/LaunchAgents/${name}.plist"
  launchctl bootout "gui/$(id -u)/${name}" 2>/dev/null || true
  launchctl bootstrap "gui/$(id -u)" "$HOME/Library/LaunchAgents/${name}.plist"
done
```

验收：`launchctl print "gui/$(id -u)/com.agent-stack.flow" | head` 应显示
`state = running`，`~/life/logs/agent-flow.out.log` 有循环日志；`agent-stack doctor`
的常驻单元一栏会按 launchd 标签判定 active/inactive。

## 卸载

```bash
launchctl bootout "gui/$(id -u)/com.agent-stack.flow" 2>/dev/null || true
launchctl bootout "gui/$(id -u)/com.agent-stack.dashboard" 2>/dev/null || true
launchctl bootout "gui/$(id -u)/com.agent-stack.autonomy" 2>/dev/null || true
rm -f "$HOME/Library/LaunchAgents/com.agent-stack."{flow,dashboard,autonomy}.plist
```

## 不装 launchd 的手动方式

只想临时跑一轮：`python3 scripts/flow.py run --loop`（前台运行，Ctrl-C 退出；
loop.lease 文件锁保证不会与 launchd 版本双跑）。
