#!/usr/bin/env bash
# skill-gate.sh — pre_tool_call hook：建 skill 之前先过质检
#
# 为什么要卡这一道
# ----------------
# `creation_nudge_interval` 每 15 轮提醒一次"该沉淀 skill 了"，这个机制是对的：
# 干完活把方法固化下来，下次不用从零开始。但它只负责**提醒**，不负责**质量**。
#
# 实测过垃圾长什么样：一份自动生成的文档，关键词齐全、结构完整，但命令是编的、
# 参数不存在、机制描述与实现相反——它照样通过了当时的"检查"。skill 比文档更危险：
# 它会在**未来每一次会话**里被加载、被相信、被执行。
#
# 所以这里做四类硬检查（前两类直接拦，后两类给建议）：
#   硬：缺 frontmatter / 同名 skill 已存在 / 含明文密钥
#   软：description 太短（没有触发信息）/ 没有"何时使用"章节 / 正文过短
#
# 同一个 skill 名在同一会话里只拦一次，第二次放行——避免和 agent 互相顶死。
set -uo pipefail

allow() { printf '{}\n'; exit 0; }

[ "${HERMES_SKILL_GATE:-1}" = "0" ] && allow

payload="$(cat - 2>/dev/null || true)"
[ -z "$payload" ] && allow
command -v jq >/dev/null 2>&1 || allow

tool="$(printf '%s' "$payload" | jq -r '.tool_name // empty' 2>/dev/null)"
[ "$tool" = "skill_manage" ] || allow

# 兼容两种调用形状：新的 operations 数组，和老的扁平字段
ops="$(printf '%s' "$payload" | jq -c '
  (.tool_input.operations // .extra.tool_input.operations //
   (if (.tool_input.action // .extra.tool_input.action) then
      [ {action: (.tool_input.action // .extra.tool_input.action),
         name:   (.tool_input.name   // .extra.tool_input.name),
         content:(.tool_input.content// .extra.tool_input.content)} ]
    else [] end))' 2>/dev/null)"
[ -z "$ops" ] || [ "$ops" = "[]" ] && allow

# 只看 create
create_ops="$(printf '%s' "$ops" | jq -c '[.[] | select((.action // "") == "create")]' 2>/dev/null)"
[ -z "$create_ops" ] || [ "$create_ops" = "[]" ] && allow

STATE="${HOME}/.hermes/state/skill-gate"
mkdir -p "$STATE" 2>/dev/null || allow

problems=""
checked=0

while IFS= read -r op; do
  [ -z "$op" ] && continue
  checked=$((checked + 1))

  name="$(printf '%s' "$op" | jq -r '.name // empty')"
  content="$(printf '%s' "$op" | jq -r '.content // empty')"

  # frontmatter 里的 name 优先（工具允许省略顶层 name）
  if [ -z "$name" ]; then
    name="$(printf '%s' "$content" | sed -n '1,12p' | grep -m1 '^name:' | sed 's/^name:[[:space:]]*//' | tr -d '"'"'"'')"
  fi
  [ -z "$name" ] && name="(未命名)"

  bad=""

  # 1) frontmatter
  case "$content" in
    "---"*) ;;
    *) bad="$bad\n- 缺 YAML frontmatter（开头必须是 --- ，里面要有 name 和 description）" ;;
  esac
  printf '%s' "$content" | sed -n '1,14p' | grep -q '^description:' \
    || bad="$bad\n- frontmatter 里没有 description（它决定这个 skill 什么时候会被想起来）"

  # 2) 同名已存在
  if [ -n "$name" ] && [ "$name" != "(未命名)" ]; then
    if find "$HOME/.hermes/skills" -name SKILL.md -path "*/$name/SKILL.md" 2>/dev/null | grep -q .; then
      bad="$bad\n- 已存在同名 skill \`$name\`。要改它请用 action=patch，不要新建一个覆盖"
    fi
  fi

  # 3) 明文密钥（这一类不给第二次机会）
  if printf '%s' "$content" | grep -qE 'gsk_[A-Za-z0-9]{20,}|sk-[A-Za-z0-9]{24,}|AIza[0-9A-Za-z_-]{30,}|freellmapi-[a-f0-9]{20,}'; then
    bad="$bad\n- 正文里疑似有明文密钥。skill 是模型可见文件，密钥不能进去"
  fi

  # 4) 软检查：触发信息
  dlen=$(printf '%s' "$content" | sed -n '1,14p' | grep -m1 '^description:' | wc -m)
  [ "$dlen" -lt 45 ] && bad="$bad\n- description 太短（${dlen} 字符）。要写清楚「什么时候该用它」，否则以后想不起来"
  printf '%s' "$content" | grep -qiE 'when to use|何时使用|适用场景|use when|什么时候用' \
    || bad="$bad\n- 没有「何时使用」章节。skill 的价值一半在触发条件，不在步骤"
  clen=$(printf '%s' "$content" | wc -m)
  [ "$clen" -lt 400 ] && bad="$bad\n- 正文只有 ${clen} 字符，太薄。至少要有：适用场景、步骤、坑、怎么验证"

  if [ -n "$bad" ]; then
    sid="$(printf '%s' "$payload" | jq -r '.session_id // "nosession"' 2>/dev/null)"
    key="$(printf '%s|%s' "$sid" "$name" | sha1sum | cut -c1-16)"
    if [ -f "$STATE/$key" ]; then
      continue   # 第二次放行
    fi
    : > "$STATE/$key" 2>/dev/null
    problems="$problems\n### $name$bad"
  fi
done < <(printf '%s' "$create_ops" | jq -c '.[]' 2>/dev/null)

[ -z "$problems" ] && allow

LOG="${HOME}/.hermes/logs/skill-gate.log"
[ -f "$LOG" ] && [ "$(stat -c%s "$LOG" 2>/dev/null || echo 0)" -gt 524288 ] && : > "$LOG"
printf '[%s] skill-gate 拦下 %s 项\n' "$(date '+%F %T')" "$checked" >> "$LOG" 2>/dev/null || true

reason="建 skill 前先补齐这几项（同类问题同一会话只提醒一次，改完重试即可）：

$(printf '%b' "$problems")

判断标准：这个 skill 未来会被**每一次相关会话**加载。写错一个参数，
以后每一轮都在传错的知识——比不写更糟。
格式参考：~/.hermes/skills/agent-ops/multi-agent-verification/SKILL.md"

jq -n --arg r "$reason" '{decision: "block", reason: $r}' 2>/dev/null || allow
