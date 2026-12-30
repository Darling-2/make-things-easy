#!/usr/bin/env bash
# switch-tier.sh — 一键切换 Hermes 主模型档位
#
#   ./switch-tier.sh              # 看当前状态
#   ./switch-tier.sh planner      # 主模型用高级档（规划优先）
#   ./switch-tier.sh executor     # 主模型用执行档（速度优先）
#   ./switch-tier.sh reviewer     # 主模型用终检档
#   ./switch-tier.sh <模型名>      # 直接指定具体模型，如 gpt-4o
#
# 注意：这里只改 `model.default` 一行，**不做 YAML 往返**。
# 用 yaml.safe_load + dump 会把 config.yaml 里几百行注释全部抹掉，
# 而那份注释是这套系统的设计说明，丢了就再也找不回来。
set -uo pipefail

CFG="${HERMES_HOME:-$HOME/.hermes}/config.yaml"

die() { echo "✗ $*" >&2; exit 1; }

[ -f "$CFG" ] || die "找不到配置：$CFG"

cur() {
  python3 - "$CFG" <<'PY'
import sys, yaml
try:
    c = yaml.safe_load(open(sys.argv[1], encoding="utf-8")) or {}
    print((c.get("model") or {}).get("default") or "")
except Exception:
    print("")
PY
}

status() {
  python3 - "$CFG" <<'PY'
import sys, yaml
c = yaml.safe_load(open(sys.argv[1], encoding="utf-8")) or {}
m = c.get("model") or {}
print("当前配置")
print(f"  主模型   : {m.get('default')}  ({m.get('provider')})")
print(f"  子 agent : {c.get('delegation', {}).get('model') or '继承主模型'}")
a = c.get("auxiliary") or {}
for k in ("review", "kanban_decomposer", "goal_judge", "compression", "approval"):
    if k in a:
        print(f"  aux.{k:<16}: {a[k].get('model')}")
print()
print("可切换：planner / executor / reviewer / 任意模型名")
PY
}

if [ $# -eq 0 ] || [ "$1" = "status" ]; then
  status
  exit 0
fi

TARGET="$1"
case "$TARGET" in
  planner|executor|reviewer) MODEL="auto:$TARGET" ;;
  *) MODEL="$TARGET" ;;
esac

OLD="$(cur)"
if [ "$OLD" = "$MODEL" ]; then
  echo "已经是 $MODEL，无需切换"
  exit 0
fi

# 改一行，并且**验证真的改到了**。
#
# 原来这里有两个坑：
#   1. 正则写死 `^  default: "`，只认带双引号的写法。Hermes 自己写回配置时
#      可能是 `  default: auto:planner`（无引号，合法 YAML），于是循环一行都
#      没改，但脚本照样打印"配置已改"并重启网关——用户以为切了，实际没切。
#   2. 找不到 `model:` 段时 `next()` 抛 StopIteration，traceback 之后
#      `set -uo pipefail` 没有 -e，脚本继续往下跑，照样重启网关。
python3 - "$CFG" "$MODEL" <<'PY' || die "改配置失败，未重启网关"
import re, sys, yaml
from pathlib import Path

p, new = Path(sys.argv[1]), sys.argv[2]
text = p.read_text(encoding="utf-8")
lines = text.splitlines()

start = next((i for i, l in enumerate(lines) if l.rstrip() == "model:"), None)
if start is None:
    print("配置里没有顶层 `model:` 段", file=sys.stderr)
    sys.exit(1)

# 只在这个段的缩进块里找 default（遇到下一个顶层键就停）
end = len(lines)
for i in range(start + 1, len(lines)):
    if lines[i] and not lines[i][0].isspace() and not lines[i].lstrip().startswith("#"):
        end = i
        break

hit = None
for i in range(start + 1, end):
    if re.match(r"^\s+default:\s*", lines[i]):
        hit = i
        break
if hit is None:
    print("model 段里没有 default 行", file=sys.stderr)
    sys.exit(1)

# 保留原缩进，只换值。用双引号包住，避免 auto:planner 里的冒号被误解析。
indent = re.match(r"^(\s+)", lines[hit]).group(1)
lines[hit] = f'{indent}default: "{new}"'
p.write_text("\n".join(lines) + "\n", encoding="utf-8")

# 写完必须回读确认，否则"改没改"全靠猜
back = ((yaml.safe_load(p.read_text(encoding="utf-8")) or {}).get("model") or {}).get("default")
if back != new:
    print(f"写入后回读不一致：期望 {new}，实际 {back}", file=sys.stderr)
    sys.exit(1)
print(f"配置已改：{new}（回读确认）")
PY

# S3b：不再直调 systemctl，统一走 agent_stack.ops.services
# （Linux systemd --user / macOS launchd / Windows Task Scheduler）。
SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)/src"
SVC_PY="${AGENT_STACK_PYTHON:-}"
if [ -z "$SVC_PY" ]; then
  for cand in "$HOME/miniconda3/envs/make-things-easy/bin/python" \
              "$HOME/miniconda3/bin/python" python3; do
    if [ -x "$cand" ] || command -v "$cand" >/dev/null 2>&1; then
      SVC_PY="$cand"; break
    fi
  done
fi

svc() {
  # svc restart|active|loghint <unit>
  PYTHONPATH="$SRC_DIR" "$SVC_PY" - "$@" <<'PY'
import sys
from agent_stack.ops import services
action, unit = sys.argv[1], sys.argv[2]
if action == "active":
    sys.exit(0 if services.is_active(unit) else 1)
if action == "loghint":
    try:
        from agent_stack.ops.loopd import service_remedy
        print(service_remedy("", unit, log=True))
    except Exception:
        print(f"journalctl --user -u {unit} -n 50")
    sys.exit(0)
if action == "restart":
    ok, msg = services.restart(unit)
    print(msg)
    sys.exit(0 if ok else 1)
print(f"unsupported svc action: {action}", file=sys.stderr)
sys.exit(2)
PY
}

echo "→ 重启网关 ..."
if ! svc restart hermes-gateway.service; then
  echo "✗ 网关重启失败（配置已写入）" >&2
  exit 1
fi
sleep 6
if svc active hermes-gateway.service; then
  echo "✓ 网关已重启"
else
  LOG_HINT="$(svc loghint hermes-gateway.service 2>/dev/null || true)"
  echo "✗ 网关启动失败，配置已写入但服务没起来——查日志：${LOG_HINT}" >&2
  exit 1
fi
echo
status
