#!/usr/bin/env bash
# install.sh — 把 agent-stack 安装/重新应用到 Hermes
#
# 幂等：跑多少次结果一样。Hermes 升级后重跑本脚本即可恢复全部定制。
#
#   ./install.sh              # 安装/修复（自治默认不开启）
#   ./install.sh --check      # 只检查，不写入
#   ./install.sh --no-systemd # 跳过 systemd 单元
#   ./install.sh --with-autonomy    # opt-in：enable 自治探索服务
#   ./install.sh --without-autonomy # 显式 disable 自治探索服务
set -uo pipefail

STACK="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
HERMES_HOME="${HERMES_HOME:-$HOME/.hermes}"
HERMES_BIN="${HERMES_BIN:-$HOME/.local/bin/hermes}"
CHECK_ONLY=0
NO_SYSTEMD=0
WITH_AUTONOMY=0
WITHOUT_AUTONOMY=0
FAILED=0

for arg in "$@"; do
  case "$arg" in
    --check) CHECK_ONLY=1 ;;
    --no-systemd) NO_SYSTEMD=1 ;;
    --with-autonomy) WITH_AUTONOMY=1 ;;
    --without-autonomy) WITHOUT_AUTONOMY=1 ;;
    -h|--help) sed -n '2,10p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
  esac
done

say() { printf '%s\n' "$*"; }
ok()  { printf '  ✓ %s\n' "$*"; }
# 打 ✗ 不再只是"看得见"：原来本脚本无论多少条 ✗ 都 exit 0，`install.sh --check`
# 于是能被上层当成"检查通过"。失败要落到退出码上才算闸门。
bad() { printf '  ✗ %s\n' "$*" >&2; FAILED=1; }

say "== 1/7 环境检查 =="
if [ ! -x "$HERMES_BIN" ]; then
  bad "找不到 hermes: $HERMES_BIN"
  exit 1
fi
ok "hermes: $("$HERMES_BIN" --version 2>/dev/null | head -1)"
command -v python3 >/dev/null && ok "python3: $(python3 -V 2>&1)" || { bad "缺 python3"; exit 1; }

say "== 2/7 探测本地网关 =="
GATEWAY_URL="${GATEWAY_URL:-http://127.0.0.1:3001/v1}"
# 只保留网关地址。g4f / AMD / Nous 都是网关背后的上游，hermes 不再直连，
# 因此也不再需要它们的 URL 或密钥。

GATEWAY_KEY="${GATEWAY_KEY:-}"
if [ -z "$GATEWAY_KEY" ] && [ -f "$STACK/config/private/secrets.env" ]; then
  GATEWAY_KEY="$(grep -E '^GATEWAY_KEY=' "$STACK/config/private/secrets.env" | cut -d= -f2- || true)"
fi
if [ -z "$GATEWAY_KEY" ] && [ -f "$STACK/config/stack.env" ]; then
  GATEWAY_KEY="$(grep -E '^GATEWAY_KEY=' "$STACK/config/stack.env" | cut -d= -f2- || true)"
fi
# Public release: read credentials only from explicit environment/config input.

if [ -n "$GATEWAY_KEY" ]; then
  # 打**指纹**，不用前 14 个字符：`due.py` 的 drift_check 每 12 小时就会把这份输出
  # 写进 journal 一次（以前只有人手动 install 时才打印，一天一两回）。密钥前缀和真
  # 密钥只差长度，而 journal 是会被日报、快照、`--user -u agent-due` 复制来复制去的地方。
  ok "网关密钥已读取（指纹 $(printf '%s' "$GATEWAY_KEY" | sha256sum | cut -c1-12)…）"
else
  bad "读不到网关密钥。请通过安全环境变量或本机忽略的 config/private/secrets.env（或旧版 config/stack.env）提供密钥"
  [ "$CHECK_ONLY" = "1" ] || exit 1
fi

mkdir -p "$STACK/config"
PRIVATE_DIR="$STACK/config/private"
PRIVATE_ENV="$PRIVATE_DIR/secrets.env"
if [ "$CHECK_ONLY" = "1" ]; then
  ok "检查模式：跳过写密钥文件"
else
  mkdir -p "$PRIVATE_DIR"
  chmod 700 "$PRIVATE_DIR" 2>/dev/null || true
  # magpie 网关密钥：沿用已有的，没有就留空（看板会显示占位符）
  MAGPIE_KEY="${MAGPIE_KEY:-}"
  if [ -z "$MAGPIE_KEY" ] && [ -f "$PRIVATE_ENV" ]; then
    MAGPIE_KEY="$(grep -E '^MAGPIE_KEY=' "$PRIVATE_ENV" | cut -d= -f2- || true)"
  fi
  if [ -z "$MAGPIE_KEY" ] && [ -f "$STACK/config/stack.env" ]; then
    MAGPIE_KEY="$(grep -E '^MAGPIE_KEY=' "$STACK/config/stack.env" | cut -d= -f2- || true)"
  fi
  # 看板令牌：沿用已有的，没有就生成一个。
  # 看板会把 agent 之间的消息原文和模型 prompt 吐出来，只靠私网白名单
  # 挡不住同网段的其它设备。令牌写在这里，install 重跑不会把它清掉。
  DASH_TOKEN="${DASH_TOKEN:-}"
  if [ -z "$DASH_TOKEN" ] && [ -f "$PRIVATE_ENV" ]; then
    DASH_TOKEN="$(grep -E '^DASH_TOKEN=' "$PRIVATE_ENV" | cut -d= -f2- || true)"
  fi
  if [ -z "$DASH_TOKEN" ] && [ -f "$STACK/config/stack.env" ]; then
    DASH_TOKEN="$(grep -E '^DASH_TOKEN=' "$STACK/config/stack.env" | cut -d= -f2- || true)"
  fi
  if [ -z "$DASH_TOKEN" ]; then
    DASH_TOKEN="$(python3 -c 'import secrets; print(secrets.token_urlsafe(24))' 2>/dev/null || true)"
  fi
  umask 077
  cat > "$PRIVATE_ENV" <<EOF
# 由 install.sh 生成，勿提交到 git（敏感文件分区：目录 700 / 文件 600）
GATEWAY_URL=$GATEWAY_URL
GATEWAY_KEY=$GATEWAY_KEY
MAGPIE_KEY=$MAGPIE_KEY
DASH_TOKEN=$DASH_TOKEN
EOF
  chmod 600 "$PRIVATE_ENV" 2>/dev/null || true
  umask 022
  ok "已写入 config/private/secrets.env（目录 700 / 文件 600）"
  if [ -f "$STACK/config/stack.env" ]; then
    say "  · 旧版 config/stack.env 仍在：读取已优先 private/secrets.env，确认无其它引用后可删除旧文件"
  fi
fi

say "== 3/7 安装插件 =="
# local-http 抓取器：必须装在 bundled 目录（plugins/web/<name>），
# 因为 Hermes 对 web 后端插件的模块路径写死了 plugins.web.<name>。
PLUGIN_SRC="$STACK/plugins/web/local_http"
PLUGIN_DST="$HERMES_HOME/hermes-agent/plugins/web/local_http"

# agent_stack 工具插件：装在用户目录（~/.hermes/plugins/<name>），升级不丢。
TOOLS_SRC="$STACK/plugins/agent_stack"
TOOLS_DST="$HERMES_HOME/plugins/agent_stack"

# 「装没装对」比的是内容，不是文件在不在。
# 原来这里只 `[ -f "$DST/__init__.py" ]`，于是安装件落后于仓库时一路绿灯：
# 2026-11-04 实测 ~/.hermes/plugins/agent_stack 里整段 v3 外部工具
# （stack_status / stack_topics / stack_workstreams / stack_handoff / stack_submit）
# 都不存在，而仓库副本早就有——按仓库路径加载插件的单元测试全绿，真机上的会话
# 一个都调不到。「测的是源码、跑的是安装件」这种分叉只有比内容才看得见。
# 检查与安装两条路共用它：装完立刻量一遍，别把"cp 没报错"当成"装对了"。
_drift() {  # <源> <安装件> <名字>
  if [ ! -d "$2" ]; then bad "$3 未安装（缺 $2）"; return; fi
  local n
  n="$(diff -r -x '__pycache__' "$1" "$2" | grep -c '^[<>]' || true)"
  if [ "$n" = 0 ]; then
    ok "$3 与仓库一致"
  else
    bad "$3 与仓库不一致（$n 行差异）→ 重跑 ./install.sh"
  fi
}

if [ "$CHECK_ONLY" = "1" ]; then
  _drift "$PLUGIN_SRC" "$PLUGIN_DST" "抓取插件"
  _drift "$TOOLS_SRC" "$TOOLS_DST" "工具插件"
else
  if [ -d "$PLUGIN_SRC" ]; then
    mkdir -p "$(dirname "$PLUGIN_DST")"
    rm -rf "$PLUGIN_DST"
    cp -r "$PLUGIN_SRC" "$PLUGIN_DST"
    # 旧字节码会让刚装好的插件继续跑改之前的逻辑（docs/RECURSION-GUARD.md 第七节
    # 记着这个坑：cp/pscp 可能保留旧 mtime，Python 的 mtime 检查就失效了）。
    rm -rf "$PLUGIN_DST/__pycache__" "$TOOLS_DST/__pycache__"
    _drift "$PLUGIN_SRC" "$PLUGIN_DST" "抓取插件"
  else
    bad "缺少插件源: $PLUGIN_SRC"
  fi

  if [ -d "$TOOLS_SRC" ]; then
    mkdir -p "$(dirname "$TOOLS_DST")"
    rm -rf "$TOOLS_DST"
    cp -r "$TOOLS_SRC" "$TOOLS_DST"
    rm -rf "$TOOLS_DST/__pycache__"
    _drift "$TOOLS_SRC" "$TOOLS_DST" "工具插件"
  else
    bad "缺少插件源: $TOOLS_SRC"
  fi
fi

say "== 3b/7 安装复用优先（skill + hook）=="
# 自主循环的实现者要有独立 profile：ps 里能认出来、有自己的 SOUL，
# 而且不跟 worker（消息投递）抢同一套身份。
# 必须在装 skill 之前建好——skill 是按 profile 分发的。
if [ "$CHECK_ONLY" = "0" ] && [ ! -d "$HERMES_HOME/profiles/life" ]; then
  mkdir -p "$HERMES_HOME/profiles/life"
  cp "$HERMES_HOME/config.yaml" "$HERMES_HOME/profiles/life/config.yaml" 2>/dev/null || true
  ok "已创建 profile 'life'（自主循环的实现者）"
fi

# 管理者（manager）也是独立 profile：它做只读复核，需要自己的 SOUL.md、
# 自身的历史和一套精简工具集。之前只由 scripts/manager.py 在首次审核时
# 惰性创建目录，跳过了本脚本的 skill / SOUL / 配置分发——doctor 因此报
# "SOUL.md 缺 manager 规则 / 缺 reuse-first skill"。必须在装 skill 前建好。
if [ "$CHECK_ONLY" = "0" ] && [ ! -d "$HERMES_HOME/profiles/manager" ]; then
  mkdir -p "$HERMES_HOME/profiles/manager"
  cp "$HERMES_HOME/config.yaml" "$HERMES_HOME/profiles/manager/config.yaml" 2>/dev/null || true
  ok "已创建 profile 'manager'（全局只读复核者）"
fi

# 本项目自带的 skill（入口 reuse-first / 出口 skill-capture）装到 ~/.hermes/skills/
# 和每个 profile 的 skills/ 下——skill 索引是按 profile 独立的，只装根目录子 agent 看不到
HOOK_SRC="$STACK/hooks"
HOOK_DST="$HERMES_HOME/agent-hooks"

if [ "$CHECK_ONLY" = "1" ]; then
  for d in "$STACK"/skills/*/; do
    n="$(basename "$d")"
    [ -f "$HERMES_HOME/skills/$n/SKILL.md" ] && ok "skill '$n' 已在位" || bad "skill '$n' 未安装"
  done
  for h in reuse-gate.sh skill-gate.sh topic-nudge.sh; do
    [ -x "$HOOK_DST/$h" ] && ok "hook $h 已在位" || bad "hook $h 未安装"
  done
else
  mkdir -p "$HERMES_HOME/skills" "$HOOK_DST"
  for src in "$STACK"/skills/*/; do
    [ -d "$src" ] || continue
    n="$(basename "$src")"
    rm -rf "$HERMES_HOME/skills/$n"
    cp -r "$src" "$HERMES_HOME/skills/$n"
    ok "skill → $HERMES_HOME/skills/$n"
    for pdir in "$HERMES_HOME"/profiles/*/; do
      [ -d "$pdir" ] || continue
      pname="$(basename "$pdir")"
      mkdir -p "$pdir/skills"
      rm -rf "$pdir/skills/$n"
      cp -r "$src" "$pdir/skills/$n" && ok "skill '$n' → profile '$pname'"
    done
  done

  for h in "$HOOK_SRC"/*.sh; do
    [ -f "$h" ] || continue
    hn="$(basename "$h")"
    cp "$h" "$HOOK_DST/$hn"
    # Windows 上编辑过的脚本会带 CRLF，shebang 变成 `bash\r`，
    # 执行时报 "env: 'bash\r': No such file or directory"。装的时候统一清掉。
    sed -i 's/\r$//' "$HOOK_DST/$hn" 2>/dev/null || true
    chmod +x "$HOOK_DST/$hn"
    ok "hook → $HOOK_DST/$hn"
  done
fi

say "== 4/7 应用配置段 =="
APPLY="$STACK/lib/apply-config.py"
if [ "$CHECK_ONLY" = "1" ]; then
  # 检查模式不许在这里 exit：`--check` 的职责是"把**所有**不对的地方一次列出来"，
  # 一处 ✗ 就收工等于让后面的命令行工具、systemd 单元、自检全部变成"没看过"。
  # 2026-11-04 实测：新机器上没有 config.yaml，第 4 节 exit 1，于是第 6 节
  # 永远不会说"agent-flow.service 没装"——闸门自己漏了一段。
  python3 "$APPLY" --check || bad "配置段检查未通过（见上面的 ✗）"
else
  python3 "$APPLY" || exit 1
  # 所有已存在的 profile 都同步一份，否则子 agent 会绕过配置
  for pdir in "$HERMES_HOME"/profiles/*/; do
    [ -d "$pdir" ] || continue
    name="$(basename "$pdir")"
    [ -f "$pdir/config.yaml" ] || continue
    python3 "$APPLY" --profile "$name" >/dev/null 2>&1 && ok "已同步 profile: $name"
  done
fi

say "== 5/7 安装命令行工具 =="
if [ "$CHECK_ONLY" = "0" ]; then
  mkdir -p "$HOME/.local/bin"
  ln -sf "$STACK/bin/agent-stack" "$HOME/.local/bin/agent-stack"
  chmod +x "$STACK/bin/agent-stack" 2>/dev/null
  ok "agent-stack → $HOME/.local/bin/agent-stack"

  # RSI 事件驱动补丁（幂等；给 rsi_loop.py 加 review/plan 入口）
  if [ -f "$STACK/scripts/patch-rsi.py" ]; then
    python3 "$STACK/scripts/patch-rsi.py" 2>&1 | sed 's/^/  /'
  fi

  # 程序化 profile（life/worker）关掉上下文压缩。
  #
  # 原因：这些会话是用 `-m <model>` 起的一次性任务，Hermes 对 `-m` 指定的模型
  # 解析出的上下文窗口偏小，系统提示本身就能顶到 50% 阈值，于是触发压缩；
  # 而压缩目标（auto:executor）窗口更小，直接失败：
  #   "This conversation ... has grown too large to send to auto:executor"
  # 结果每一轮实现阶段都失败，循环永远落不了地。
  #
  # 一次性会话本来就不需要压缩（单条 prompt、≤40 轮），关掉最干净。
  # 交互式 profile（root）保留压缩。
  if [ -f "$STACK/scripts/programmatic_profile_compression.py" ]; then
    python3 "$STACK/scripts/programmatic_profile_compression.py" 2>&1 | sed 's/^/  /'
  fi

  # providers / web / browser 和 agent.turn_liveness 必须在**所有配置改写
  # 完成之后**再同步一次：apply-config 和上面的压缩脚本都会重写 profile，
  # 装完就留一个"profile 配置未对齐"的红灯门禁（2026-11-02 实测四个
  # profile 全部缺 turn_liveness）。sync-profile 幂等，放最后是正确顺序。
  if [ -f "$STACK/scripts/sync-profile.py" ]; then
    python3 "$STACK/scripts/sync-profile.py" 2>&1 | sed 's/^/  /'
  fi

  # 常驻规则写进每个 profile 的 SOUL.md。
  # SOUL.md 按 profile 独立、不合并，所以新增 profile 后要重跑本脚本。
  if [ -f "$STACK/scripts/propagate-soul.py" ]; then
    python3 "$STACK/scripts/propagate-soul.py" 2>&1 | sed 's/^/  /'
  fi
fi

say "== 6/7 安装 systemd 单元 =="
UNIT_DIR="$HOME/.config/systemd/user"

# 装没装上，是"能不能切引擎"的执行点：`agent-stack switch flow` 第一件事就是确认
# ~/.config/systemd/user/agent-flow.service 存在。这一段以前只在安装分支里顺手 cp，
# 检查模式整段打印"跳过"——于是仓库里加了新单元、真机根本没装，全量测试照样 78 绿
# （2026-11-04 实测：agent-flow.service 在安装目录里就是 MISSING，没人说）。
# 比对是只读的，所以 --check 也必须做。$1=mark 才算失败；装之前那一次只报现状，
# 因为紧接着就会装好——把"待修"和"修完仍不对"混成一个 ✗，退出码就不可信了。
_check_units() {
  local mark="${1:-}" drift=0 total=0 u name t msg
  for u in "$STACK"/systemd/*.service "$STACK"/systemd/*.timer "$STACK"/systemd/*.path; do
    [ -f "$u" ] || continue
    total=$((total + 1))
    name="$(basename "$u")"
    t="$UNIT_DIR/$name"
    msg=""
    if [ ! -e "$t" ] && [ ! -L "$t" ]; then
      msg="单元没装：$name（仓库有，$t 没有）"
    elif [ "$(readlink -f "$t" 2>/dev/null)" = "/dev/null" ]; then
      say "  – 单元 $name 已被 systemctl mask（人为退役，不算分叉）"
      continue
    elif ! cmp -s "$u" "$t" && ! sed "s|%h/agent-stack|$STACK|g" "$u" | cmp -s - "$t"; then
      msg="单元内容分叉：$name（安装件与仓库不是同一份）"
    fi
    if [ -n "$msg" ]; then
      drift=$((drift + 1))
      if [ "$mark" = "mark" ]; then bad "$msg → 重跑 ./install.sh"; else say "  · $msg"; fi
    fi
  done
  if [ "$drift" = 0 ]; then
    ok "$total 个单元与仓库内容一致（$UNIT_DIR）"
  fi
  return 0
}

if [ "$NO_SYSTEMD" = "0" ] && [ "$CHECK_ONLY" = "1" ] && [ -d "$STACK/systemd" ]; then
  _check_units mark        # 只读模式：这里就是终判
fi

if [ "$NO_SYSTEMD" = "0" ] && [ "$CHECK_ONLY" = "0" ] && [ -d "$STACK/systemd" ]; then
  mkdir -p "$UNIT_DIR"
  copied=0
  # .service / .timer / .path 都要装。
  # 之前漏了 *.path，事件驱动的消息投递单元永远装不上——
  # 只复制 .service 的安装是不完整的。
  for u in "$STACK"/systemd/*.service "$STACK"/systemd/*.timer "$STACK"/systemd/*.path; do
    [ -f "$u" ] || continue
    # 仓库单元用 %h/agent-stack 占位；安装时渲染成实际克隆路径，
    # 克隆到任意目录都成立（路径由文件位置推导，不写死 ~/agent-stack）。
    sed "s|%h/agent-stack|$STACK|g" "$u" > "$UNIT_DIR/$(basename "$u")" \
      && copied=$((copied + 1))
  done
  systemctl --user daemon-reload 2>/dev/null
  ok "已复制 $copied 个单元到 $UNIT_DIR"
  # 复制了 ≠ 复制对了：装完按内容复核，cp 半途失败（盘满、权限、目录不存在）
  # 必须当场变成 ✗，不能留到下次 --check 才说"没装"。
  _check_units mark

  # 复制后还要 enable 才生效：不 enable 的话重启后整套定制就没了，
  # path unit 也不会开始监听。
  enabled=0
  # 2026-11-01：业务定时器全部退役（见 systemd/retired/README.md）。
  # 现在只有一个常驻推进器 + 监督者 + 事件驱动的 path unit：
  #   推进器（会话循环）  agent-flow
  #   agent-supervisor 监督者（事件驱动，Restart=always）
  #   agent-bridge.path inotify 消息投递
  #
  # 推进器名字从 `ops/engine.py` 问，不在这里钉死——"该谁开车"的唯一
  # 判定处在那里，复制一份迟早分叉。
  LOOP_UNIT=$(cd "$STACK" && PYTHONPATH="$STACK/src" python3 -c \
      'from agent_stack.ops import engine as EN; print(EN.ENGINE_UNITS[EN.DEFAULT_ENGINE])' \
      2>/dev/null || echo "agent-flow.service")
  # 自治 opt-in：agent-autonomy 是"没人要求也会干活、花 token"的那条
  # 线，安装默认**不** enable（单元照装）；--with-autonomy 才开启，
  # --without-autonomy 显式关闭。默认重装不改变已有自治状态。
  for u in agent-bridge.path agent-dashboard.service \
           hermes-dashboard.service \
           "$LOOP_UNIT" agent-supervisor.service \
           agent-system-manager.service; do
    [ -f "$UNIT_DIR/$u" ] || continue
    systemctl --user enable "$u" >/dev/null 2>&1 && enabled=$((enabled + 1))
  done
  if [ "$WITH_AUTONOMY" = "1" ] && [ -f "$UNIT_DIR/agent-autonomy.service" ]; then
    systemctl --user enable agent-autonomy.service >/dev/null 2>&1 \
      && enabled=$((enabled + 1)) && ok "自治已 opt-in 开启（agent-autonomy）"
  elif [ "$WITHOUT_AUTONOMY" = "1" ]; then
    systemctl --user disable --now agent-autonomy.service >/dev/null 2>&1
    ok "自治已显式关闭（agent-autonomy disable）"
  else
    say "  · 自治未开启（默认 opt-in：./install.sh --with-autonomy 开启）"
  fi
  ok "已 enable $enabled 个单元（开机自启；推进器=$LOOP_UNIT）"
else
  # 走到这里只有两种可能：--no-systemd，或者检查模式（上面已经核过内容了）。
  # 以前这里无条件打印"跳过"，于是 --check 对 systemd 单元一个字都没说。
  if [ "$CHECK_ONLY" = "0" ]; then say "  跳过（--no-systemd 或没有 systemd 目录）"; fi
fi

# 健康采样（cron 每 10 分钟）：只记录不动作，独立于 user 服务
if [ "$CHECK_ONLY" = "0" ] && command -v crontab >/dev/null 2>&1; then
  if ! crontab -l 2>/dev/null | grep -q 'health.py --sample'; then
    (crontab -l 2>/dev/null; echo "*/10 * * * * cd $STACK && /usr/bin/python3 scripts/health.py --sample") | crontab -
    ok "已加入 cron：health.py 每 10 分钟采样"
  else
    ok "健康采样 cron 已存在"
  fi
fi

say "== 7/7 自检 =="
if [ "$CHECK_ONLY" = "0" ]; then
  bash "$STACK/bin/agent-stack" doctor || true
fi

# 退出码要诚实：以前无论打印多少条 ✗，本脚本都 exit 0，于是 `install.sh --check`
# 的"通过"没有任何含义（上层拿到 0 就以为装好了）。没修完就不说"完成"。
if [ "$FAILED" = 1 ]; then
  say ""
  say "未通过：上面每条 ✗ 要么修掉，要么重跑 ./install.sh。"
  exit 1
fi

say ""
say "完成。进入多智能体模式：  agent-stack"
say "查看全栈状态：          agent-stack status"
