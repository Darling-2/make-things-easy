#!/bin/bash
# 全功能体检：只跑只读/无副作用的命令。期望非零退出的用 run_rc 标注。
cd "$(dirname "$0")/.." || exit 1
P=0; F=0; FAILED=""
run() {
  local name="$1"; shift
  local out rc
  out=$(timeout 90 "$@" 2>&1); rc=$?
  if [ $rc -eq 0 ]; then
    printf '  ✓ %-30s %s\n' "$name" "$(printf '%s' "$out" | head -1 | cut -c1-50)"
    P=$((P+1))
  else
    printf '  ✗ %-30s rc=%s %s\n' "$name" "$rc" "$(printf '%s' "$out" | head -1 | cut -c1-60)"
    F=$((F+1)); FAILED="$FAILED $name"
  fi
}
# 期望特定退出码（例如 user-activity 用 rc=1 表示"空闲"）
run_rc() {
  local want="$1" name="$2"; shift 2
  local out rc
  out=$(timeout 90 "$@" 2>&1); rc=$?
  if [ "$rc" = "$want" ]; then
    printf '  ✓ %-30s rc=%s %s\n' "$name" "$rc" "$(printf '%s' "$out" | head -1 | cut -c1-44)"
    P=$((P+1))
  else
    printf '  ✗ %-30s rc=%s(期望%s)\n' "$name" "$rc" "$want"
    F=$((F+1)); FAILED="$FAILED $name"
  fi
}
echo "════ CLI ════"
for c in status doctor tasks agents tiers keys "dash text" "rsi status" "--help"; do
  run "agent-stack $c" ./bin/agent-stack $c
done
run "health 1"   ./bin/agent-stack health 1
run "report 1"   ./bin/agent-stack report 1
run "inbox human" ./bin/agent-stack inbox human

echo "════ 脚本 ════"
run "life status"        python3 scripts/life.py status
run "life observe"       python3 scripts/life.py observe
run "metrics --json"     python3 scripts/metrics.py --json
run "health --sample"    python3 scripts/health.py --sample --json
run "allocator status"   python3 scripts/model-allocator.py status
run "checkpoint list"    python3 scripts/checkpoint.py list
run "checkpoint verify"  python3 scripts/checkpoint.py verify
run "reuse-search"       python3 scripts/reuse-search.py "磁盘告警"
run "dash-text"          python3 scripts/dash-text.py
run "room read"          python3 scripts/room.py read
run "room agents"        python3 scripts/room.py agents
# 这个用例必须自建状态。原来直接断言 rc=1（空闲），结果只要有人在 10 分钟内
# 用过系统就失败——失败与代码无关，纯属测试依赖外部状态。改成两条都测：
# TTL=0 走空闲分支，mark 后走活跃分支，最后 clear 复原。
run_rc 1 "user-activity 空闲"  env USER_ACTIVE_TTL=0 python3 scripts/user-activity.py why
run     "user-activity mark"  python3 scripts/user-activity.py mark selftest
run_rc 0 "user-activity 活跃"  python3 scripts/user-activity.py why
# 只清自己写的标记：外部（如 builder）的忙标记不能被体检删掉，
# 否则后台循环会误判"没人用"而抢资源。
run     "user-activity clear" python3 scripts/user-activity.py clear selftest

echo "════ 配置一致性 ════"
# 回归项：profile 的配置必须是"一次性会话"形态。
# 上一版 apply-config 把主 profile 的 auxiliary / fallback 原样抄进 profile，
# 等于把辅助调用全部重新打开、回退链换回 auto:* —— 正是会话被判 error 的原因。
run "profile 形态自检" python3 scripts/programmatic_profile_compression.py --check
run "platform status"  python3 scripts/messaging-platform.py status
run "refresh-models 只读" python3 scripts/refresh-models.py --show
# 多智能体不变量（隔离/无环/空验证/事件重建）。文件在冻结区，自主循环改不动。
run "invariants-multiagent" python3 tests/invariants-multiagent.py
run "invariants-privilege" python3 tests/invariants-privilege.py
run "test-idle" python3 tests/test-idle.py
run "test-curiosity" python3 tests/test-curiosity.py
run "test-architecture" python3 tests/test-architecture.py
run "test-providers" python3 tests/test-providers.py
run "test-policy" python3 tests/test-policy.py
run "test-limits（面板自洽+无假旋钮）" python3 tests/test-limits.py
run "test-limits-knobs-real（旋钮真的改变行为）" python3 tests/test-limits-knobs-real.py
run "test-delivery-wiring（投递链路真的接着）" python3 tests/test-delivery-wiring.py
run "test-gen-profile_for（未知角色落到 worker）" python3 tests/test-gen-profile_for.py
run "test-zero-means-unlimited（0=不限量的语义真的传到底）" python3 tests/test-zero-means-unlimited.py

echo "════ 投递层 ════"
run "bridge --dry-run" python3 scripts/agent-bridge.py --dry-run

echo "════ 动作白名单 ════"
cat > /tmp/plan_t.json <<'J'
{"commands":["systemctl --user daemon-reload"],
 "verify_commands":["systemctl --user is-active hermes-gateway"],
 "rollback_commands":[]}
J
run "action-exec dry-run" python3 scripts/action-exec.py /tmp/plan_t.json --dry-run
echo '{"commands":["systemctl --user restart sshd"],"verify_commands":["true"]}' > /tmp/plan_bad.json
run_rc 1 "action-exec 越权拒绝" python3 scripts/action-exec.py /tmp/plan_bad.json --dry-run

echo "════ 网关 ════"
# 密钥只从环境变量或本机敏感文件读取，不在脚本里写死。
GATEWAY_KEY="${GATEWAY_KEY:-}"
[ -n "$GATEWAY_KEY" ] || GATEWAY_KEY="$(grep -E '^GATEWAY_KEY=' config/private/secrets.env 2>/dev/null | cut -d= -f2- || true)"
[ -n "$GATEWAY_KEY" ] || GATEWAY_KEY="$(grep -E '^GATEWAY_KEY=' config/stack.env 2>/dev/null | cut -d= -f2- || true)"
run "gateway /v1/models" env GATEWAY_KEY="$GATEWAY_KEY" bash -c 'curl -sf -m 15 http://127.0.0.1:3001/v1/models -H "Authorization: Bearer $GATEWAY_KEY" | head -c 40'
# 看板现在要求令牌（消息原文和 prompt 不该被同网段任何设备读到），
# 所以体检要带 ?t=。没有配令牌的机器上这段取到空串，URL 退化成原样。
DASH_TOK="$(grep -E '^DASH_TOKEN=' config/private/secrets.env 2>/dev/null | cut -d= -f2- || true)"
[ -n "$DASH_TOK" ] || DASH_TOK="$(grep -E '^DASH_TOKEN=' config/stack.env 2>/dev/null | cut -d= -f2- || true)"
run "dashboard api"      bash -c "curl -sf -m 10 'http://127.0.0.1:9200/api/state?t=$DASH_TOK' | head -c 40"
run "dashboard 无令牌被拒" bash -c "[ -z '$DASH_TOK' ] || [ \"\$(curl -s -o /dev/null -w '%{http_code}' -m 10 http://127.0.0.1:9200/api/state)\" = 401 ]"

echo "════ 测试套件 ════"
out=$(timeout 400 python3 tests/test-core.py 2>&1); rc=$?
line=$(printf '%s' "$out" | grep -E '通过 [0-9]+' | tail -1)
if [ $rc -eq 0 ]; then printf '  ✓ %-30s %s\n' "test-core" "$line"; P=$((P+1));
else printf '  ✗ %-30s %s\n' "test-core" "$line"; F=$((F+1)); FAILED="$FAILED test-core"; fi

echo
echo "结果：通过 $P / 失败 $F"
[ -n "$FAILED" ] && { echo "失败项:$FAILED"; exit 1; }
exit 0
