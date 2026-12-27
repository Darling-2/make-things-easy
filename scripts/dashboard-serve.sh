#!/usr/bin/env bash
# dashboard-serve.sh —— 看板（agent-dashboard.py）的可复现启动/停止/状态脚本
#
# 为什么有它：Linux 上由 systemd 用户单元 `agent-dashboard` 常驻；macOS /
# 无 systemd 的机器此前只有一句「python3 scripts/agent-dashboard.py --port 9200」
# 在终端前台跑，关终端就没了，也没人知道它是不是还活着。本脚本用最朴素的
# nohup + pidfile + 健康探测给出**跨平台一致**的用法：
#
#   scripts/dashboard-serve.sh start     # 后台起（已在跑/端口被占则如实说明，不杀别人的进程）
#   scripts/dashboard-serve.sh status    # pid + /api/state HTTP 状态
#   scripts/dashboard-serve.sh stop      # 只停本脚本起的那个 pid（pidfile 为准）
#   scripts/dashboard-serve.sh restart
#   scripts/dashboard-serve.sh logs      # tail 日志
#
# 环境变量：
#   PORT   监听端口（默认 9200）
#   PYTHON 解释器（默认 PATH 上的 python3；有 conda 环境时：
#          PYTHON=$HOME/miniconda3/envs/make-things-easy/bin/python）
#   AGENT_STACK_DASHBOARD_RUN_DIR / _LOG_DIR 覆盖运行目录（默认 ~/life/run、~/life/logs）
#
# 这是**手动入口**（不接 systemd；Linux 常驻仍用 systemd/agent-dashboard.service）。
set -u

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PORT="${PORT:-9200}"
RUN_DIR="${AGENT_STACK_DASHBOARD_RUN_DIR:-$HOME/life/run}"
LOG_DIR="${AGENT_STACK_DASHBOARD_LOG_DIR:-$HOME/life/logs}"
PIDF="$RUN_DIR/agent-dashboard-$PORT.pid"
LOG="$LOG_DIR/agent-dashboard-$PORT.log"
URL="http://127.0.0.1:$PORT"

_py() {
  if [ -n "${PYTHON:-}" ]; then printf '%s\n' "$PYTHON"; else command -v python3 || true; fi
}

_http_ok() {
  curl -fsS -m 3 -o /dev/null "$URL/api/state" 2>/dev/null
}

_pid_alive() {
  [ -f "$PIDF" ] || return 1
  local pid
  pid="$(cat "$PIDF" 2>/dev/null || true)"
  [ -n "$pid" ] || return 1
  kill -0 "$pid" 2>/dev/null
}

cmd_start() {
  if _pid_alive; then
    echo "已在本脚本管理下运行：pid=$(cat "$PIDF")  ${URL}/console"
    return 0
  fi
  if _http_ok; then
    local other=""
    if command -v lsof >/dev/null 2>&1; then
      other="$(lsof -nP -iTCP:"$PORT" -sTCP:LISTEN -t 2>/dev/null | head -1 || true)"
    fi
    echo "端口 ${PORT} 已有服务在响应${other:+（pid=${other}，非本脚本启动）}；不覆盖、不杀它。"
    echo "如确需重启它：kill ${other} 后再 start，或换 PORT=9201 ${0} start"
    return 0
  fi
  local py
  py="$(_py)"
  if [ -z "$py" ]; then echo "找不到 python3（可用 PYTHON=... 指定）" >&2; return 1; fi
  mkdir -p "$RUN_DIR" "$LOG_DIR"
  (
    cd "$ROOT" || exit 1
    nohup "$py" scripts/agent-dashboard.py --port "$PORT" >>"$LOG" 2>&1 &
    echo $! >"$PIDF"
  )
  local i
  for i in $(seq 1 20); do
    if _http_ok; then
      echo "已启动：pid=$(cat "$PIDF")  ${URL}/console  （日志 ${LOG}）"
      return 0
    fi
    sleep 0.5
  done
  echo "10s 内未就绪；看日志：${LOG}" >&2
  return 1
}

cmd_stop() {
  if ! _pid_alive; then
    rm -f "$PIDF"
    echo "本脚本没有在跑的看板（无存活 pidfile）；端口状态：$( _http_ok && echo 有响应 || echo 无响应 )"
    return 0
  fi
  local pid
  pid="$(cat "$PIDF")"
  kill "$pid" 2>/dev/null || true
  local i
  for i in 1 2 3 4 5 6; do
    kill -0 "$pid" 2>/dev/null || break
    sleep 0.5
  done
  if kill -0 "$pid" 2>/dev/null; then kill -9 "$pid" 2>/dev/null || true; fi
  rm -f "$PIDF"
  echo "已停止 pid=${pid}"
}

cmd_status() {
  if _pid_alive; then
    echo "pid=$(cat "$PIDF") 运行中；HTTP：$( _http_ok && echo 正常 200 || echo 无响应 )  $URL/console"
    return 0
  fi
  if _http_ok; then
    echo "不在本脚本管理下，但 $URL 有服务在响应（可能由 systemd 或别的终端启动）"
    return 0
  fi
  echo "未运行（$URL 无响应）"
  return 1
}

cmd_logs() {
  if [ -f "$LOG" ]; then tail -n "${LINES:-40}" "$LOG"; else echo "尚无日志：${LOG}"; fi
}

case "${1:-status}" in
  start) cmd_start ;;
  stop) cmd_stop ;;
  status) cmd_status ;;
  restart) cmd_stop; cmd_start ;;
  logs) cmd_logs ;;
  *) echo "用法：$0 {start|stop|status|restart|logs}" >&2; exit 2 ;;
esac
