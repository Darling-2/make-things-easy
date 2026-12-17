#!/usr/bin/env bash
# refresh.sh – wrapper for daily refresh task

show_help() {
  cat <<HELP
Usage: $(basename "$0") [--help]

--help    Show this help message and exit with status 0.
HELP
}

if [[ "$1" == "--help" ]]; then
  show_help
  exit 0
fi

# 默认行为：执行系统的 daily-refresh 脚本
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
"$SCRIPT_DIR/../.."/scripts/daily-refresh.sh "$@"