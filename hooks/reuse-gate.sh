#!/usr/bin/env bash
# reuse-gate.sh — pre_tool_call hook：写新文件前，先把"现成的东西"摆到桌上
#
# 为什么用 hook 而不是提示词
# --------------------------
# 提示词是建议，agent 会绕过（和防递归那次的教训一样）。这个 hook 是
# Hermes 原生的 pre_tool_call，能直接拦下工具调用。
#
# 但它**不禁止**，只做两件事：
#   1. 第一次在某个目录里新建文件时，把本机已有的相近实现塞进拒绝理由里
#      —— agent 不用额外花一次工具调用就能看到，信息直接到位
#   2. 同一目录 30 分钟内不再拦，原样重试即可放行
#
# 所以它是个"递资料的人"，不是"卡流程的闸"。既不会死锁，也不会刷屏。
#
# 只拦真正的新建文件；改已有文件、写 /tmp、写日志一律放行。
# 想整体关掉：export HERMES_REUSE_GATE=0
set -uo pipefail

allow() { printf '{}\n'; exit 0; }

[ "${HERMES_REUSE_GATE:-1}" = "0" ] && allow

payload="$(cat - 2>/dev/null || true)"
[ -z "$payload" ] && allow
command -v jq >/dev/null 2>&1 || allow

# 调试用：把真实载荷落盘，确认字段名（Hermes 各版本可能给 tool_input 或 args）
if [ "${HERMES_REUSE_DEBUG:-0}" = "1" ]; then
  mkdir -p "${HOME}/.hermes/logs" 2>/dev/null
  printf '%s\n' "$payload" >> "${HOME}/.hermes/logs/reuse-gate-payload.json" 2>/dev/null
fi

tool="$(printf '%s' "$payload" | jq -r '.tool_name // empty' 2>/dev/null)"
case "$tool" in
  write_file|patch|apply_patch) ;;
  *) allow ;;
esac

# 路径字段在不同版本/不同工具下叫法不一，按优先级都试一遍。
# extra.tool_input 是 `hermes hooks test` 合成载荷放参数的位置，
# 生产环境在 tool_input；两条都兼容，官方测试命令才能验到真实路径。
path="$(printf '%s' "$payload" | jq -r '
  .tool_input.path // .tool_input.file_path // .tool_input.target_file //
  .args.path // .args.file_path // .args.target_file //
  .extra.tool_input.path // .extra.tool_input.file_path // empty' 2>/dev/null)"
[ -z "$path" ] && allow

# 改已有文件不算"造新东西"
[ -e "$path" ] && allow

case "$path" in
  /tmp/*|/var/tmp/*|/dev/*|*/__pycache__/*|*/.git/*) allow ;;
  # 自主循环的沙箱产物不是"系统新代码"，拦它等于给实现者添堵
  "$HOME"/life/*) allow ;;
  *.log|*.tmp|*.pyc|*.lock|*.pid) allow ;;
esac
case "$path" in
  *.py|*.sh|*.js|*.ts|*.go|*.rs|*.yaml|*.yml|*.toml|*.md|*.json) ;;
  *) allow ;;
esac

# ── 同一目录 30 分钟内只提醒一次 ──────────────────────────────
STATE="${HOME}/.hermes/state/reuse-gate"
mkdir -p "$STATE" 2>/dev/null || allow

dir="$(dirname "$path")"
key="$(printf '%s' "$dir" | sha1sum | cut -c1-16)"
marker="$STATE/$key"
now="$(date +%s)"

if [ -f "$marker" ]; then
  prev="$(cat "$marker" 2>/dev/null || echo 0)"
  case "$prev" in ''|*[!0-9]*) prev=0 ;; esac
  [ $((now - prev)) -lt 1800 ] && allow
fi
printf '%s' "$now" > "$marker" 2>/dev/null || allow

# ── 关键词：文件名 + 所在目录 ─────────────────────────────────
# 注意别用 tr '_-.'，'-' 会被当成字符范围（_-.' 是反向区间，直接报错），
# 报错后关键词全空 → 搜索根本不跑 → 闸门退化成一句空话。
stem="$(basename "$path")"; stem="${stem%.*}"
parent="$(basename "$dir")"
kws="$(printf '%s %s' "$stem" "$parent" | sed -e 's/[_.-]/ /g' -e 's/  */ /g')"
set --
for w in $kws; do
  [ "${#w}" -ge 3 ] && set -- "$@" "$w"
done

SEARCH="${HOME}/agent-stack/scripts/reuse-search.py"
report=""
if [ "$#" -gt 0 ] && [ -f "$SEARCH" ]; then
  report="$(timeout 8 python3 "$SEARCH" "$@" --limit 5 2>/dev/null || true)"
fi
if [ -z "$report" ]; then
  report="  （本机没检索到，直接往外找：hermes skills search \"${stem}\"）"
fi

reason="先看现成的：$path 还不存在，在动手写之前确认一下本机/外部有没有可复用的东西。

${report}

—— 确实要自研就原样重试这次写入，会直接放行（同一目录 30 分钟内不再拦）。
规则全文：~/.hermes/skills/reuse-first/SKILL.md"

LOG="${HOME}/.hermes/logs/reuse-gate.log"
# 日志上限 512KB：长期运行时这个文件会被每次新建文件追加一行
[ -f "$LOG" ] && [ "$(stat -c%s "$LOG" 2>/dev/null || echo 0)" -gt 524288 ] && : > "$LOG"
printf '[%s] gate %s\n' "$(date '+%F %T')" "$path" >> "$LOG" 2>/dev/null || true

jq -n --arg r "$reason" '{decision: "block", reason: $r}' 2>/dev/null || allow
