---
name: failed-units
description: "处理系统中出现多个单元进入 failed 状态的常规步骤。提供检查、恢复和记录的可复用流程。"
---
# 处理多个单元 failed 状态的步骤

1. **确认状态**
   ```bash
   ./bin/agent-stack status | grep -E "failed"
   ```
2. **收集日志**
   ```bash
   journalctl -u <unit-name> -n 100 > logs/<unit-name>.log
   ```
3. **尝试重启**
   ```bash
   systemctl restart <unit-name>
   ```
4. **验证恢复**
   ```bash
   ./bin/agent-stack status | grep -v "failed"
   ```
5. **记录**
   将上述命令输出写入 `reports/failed-units-$(date +%F).md`。

> 该 skill 仅提供流程模板，实际单元名需替换为具体出现 failed 的单元。