#!/usr/bin/env bash
# topic-nudge.sh — pre_llm_call hook：话题开始时提醒"先查现成"
#
# 为什么不在写文件时提醒
# ----------------------
# reuse-gate 挂在 write_file 上，等它触发时 agent **已经设计完了**——它是在
# 落笔那一刻才被告知"看看有没有现成的"。真正的浪费发生在更早：想方案的时候。
#
# 实测代价：上一轮做"交叉验证"，机器里早就有一个 agent 自建的
# `multi-agent-verification` skill 写着同样的流程，但没人提醒，于是从零又设计了
# 一遍。查的成本是 0.2 秒，没查的成本是一整轮返工。
#
# 所以这个 hook 在**会话的第一次模型调用**时注入一次提醒，之后不再打扰。
#
# 只注入一次：按 session_id 记标记，同会话内不再重复（否则每轮都塞一遍，白烧 token）。
set -uo pipefail

[ "${HERMES_TOPIC_NUDGE:-1}" = "0" ] && { printf '{}\n'; exit 0; }

# 只提醒"人开的会话"。
# agent 之间互相派活时会带 AGENT_STACK_SELF（bridge 和 life 都设），
# 这些会话已经有 skill 和 SOUL 里的规则了，再注入一遍是纯浪费——
# 每次约 300 token，一天十几次派活就是几千 token 白烧。
[ -n "${AGENT_STACK_SELF:-}" ] && { printf '{}\n'; exit 0; }

payload="$(cat - 2>/dev/null || true)"
[ -z "$payload" ] && { printf '{}\n'; exit 0; }
command -v jq >/dev/null 2>&1 || { printf '{}\n'; exit 0; }

if [ "${HERMES_TOPIC_DEBUG:-0}" = "1" ]; then
  mkdir -p "${HOME}/.hermes/logs" 2>/dev/null
  printf '%s\n' "$payload" >> "${HOME}/.hermes/logs/topic-nudge-payload.json" 2>/dev/null
fi

sid="$(printf '%s' "$payload" | jq -r '.session_id // empty' 2>/dev/null)"
[ -z "$sid" ] && { printf '{}\n'; exit 0; }

STATE="${HOME}/.hermes/state/topic-nudge"
mkdir -p "$STATE" 2>/dev/null || { printf '{}\n'; exit 0; }

# 明确不是第一轮就直接跳过——比按会话记标记更准。
# 注意不能用 `.extra.is_first_turn // empty`：jq 的 `//` 把 false 也当空值，
# `false // empty` 的结果是 empty，判断会整个失效。显式比较。
first="$(printf '%s' "$payload" | jq -r 'if .extra.is_first_turn == false then "false" else "true" end' 2>/dev/null)"
[ "$first" = "false" ] && { printf '{}\n'; exit 0; }

# 太短的消息（打招呼、确认）不值得占上下文。
# 这个判断必须在写标记**之前**——否则一句"你好"就把本会话唯一的
# 提醒名额用掉了，后面真正开工时反而不会提示。
# 注意 .extra.extra 的兼容：`hermes hooks test` 会把 payload-file 多嵌一层。
msg="$(printf '%s' "$payload" | jq -r '.extra.user_message // .extra.extra.user_message // empty' 2>/dev/null)"
mlen=$(printf '%s' "$msg" | wc -m)
if [ "$mlen" -lt 12 ]; then
  printf '{}\n'; exit 0
fi

# 同一会话内只注入一次（一轮里可能有多 API 调用）
mark="$STATE/$(printf '%s' "$sid" | sha1sum | cut -c1-16)"
[ -f "$mark" ] && { printf '{}\n'; exit 0; }
: > "$mark" 2>/dev/null || { printf '{}\n'; exit 0; }

ctx="开工前先花 10 秒确认这不是从零开始：
1. 搜现成的：python3 ~/agent-stack/scripts/reuse-search.py \"<这件事的功能关键词>\"
   （扫已装 skill / 本项目 / 相邻项目 / Hermes 自带，约 0.2 秒）
2. 看已有 skill 有没有覆盖：hermes skills list --enabled-only
   很多方法论早就沉淀成 skill 了，重新设计一遍是最贵的浪费。
3. 都没有，再自己设计——并且在**做完之后**把方法沉淀成 skill
   （见 skill \`skill-capture\`，nudge 每 15 轮会提醒一次）。

已经在做了就忽略本提示。"

jq -n --arg c "$ctx" '{context: $c}' 2>/dev/null || printf '{}\n'
