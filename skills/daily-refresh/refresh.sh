#!/usr/bin/env bash
# refresh.sh – 每日刷新：刷新系统状态卡并打印流程总览（不调用模型）
set -euo pipefail

show_help() {
  cat <<HELP
Usage: $(basename "$0") [--help]

每日刷新（可重复执行，无副作用，不调用模型）：
  1. python3 scripts/system_status.py   刷新 ~/life/SYSTEM-STATUS.md 系统状态卡
  2. python3 scripts/flow.py status     打印流程总览（topic 相位/队列/在飞）

--help    Show this help message and exit with status 0.

任一命令失败即以非零退出码结束（set -euo pipefail）。
HELP
}

case "${1:-}" in
  --help|-h)
    show_help
    exit 0
    ;;
  "")
    ;;
  *)
    echo "未知参数：$1（用 --help 查看用法）" >&2
    exit 2
    ;;
esac

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"

python3 "$ROOT/scripts/system_status.py"
python3 "$ROOT/scripts/flow.py" status
