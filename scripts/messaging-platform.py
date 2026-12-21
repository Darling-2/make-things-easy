#!/usr/bin/env python3
"""messaging-platform.py — 配置消息平台，让 Hermes 从微信/Telegram 等入口进入本系统

原理
----
`agent_stack` 工具插件是**全局**的：任何 Hermes 会话都能调用
`agent_tell` / `agent_room` / `agent_status`。

所以只要把一个消息平台接上网关，从那个平台发消息给 Hermes，
它就和在 CLI 里一样能指挥整个多智能体系统——不需要额外配置。

这个脚本只负责把平台接上。

改名原因：原来叫 platform.py，在 scripts/ 目录下运行时会把标准库 `platform`
遮掉，报 `module 'platform' has no attribute ...`。虽然当前不触发，但这是埋着的雷。

用法
    messaging-platform.py status
    messaging-platform.py wecom <bot_id> <secret>
    messaging-platform.py telegram <bot_token>
    messaging-platform.py disable wecom
"""
from __future__ import annotations

import argparse
import os
import re
import sys
from pathlib import Path

HERMES = (Path(os.environ.get("AGENT_STACK_HOME") or Path.home()).expanduser()
          / ".hermes")
ENV = HERMES / ".env"
CFG = HERMES / "config.yaml"

# 平台 → (必填环境变量, 说明)
PLATFORMS = {
    "wecom": (
        ["WECOM_BOT_ID", "WECOM_SECRET"],
        "企业微信智能机器人（WebSocket）",
    ),
    "telegram": (
        ["TELEGRAM_BOT_TOKEN"],
        "Telegram Bot（最容易，找 @BotFather 要 token）",
    ),
    "feishu": (
        ["FEISHU_APP_ID", "FEISHU_APP_SECRET"],
        "飞书自建应用",
    ),
    "dingtalk": (
        ["DINGTALK_CLIENT_ID", "DINGTALK_CLIENT_SECRET"],
        "钉钉",
    ),
}


def read_env() -> dict[str, str]:
    out = {}
    if ENV.exists():
        for line in ENV.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                out[k.strip()] = v.strip()
    return out


def write_env(updates: dict[str, str]) -> None:
    """把键写进 .env，保留其余内容。"""
    cur = read_env()
    cur.update(updates)
    lines = ["# Hermes 环境变量（由 agent-stack platform 维护，勿提交到 git）"]
    for k in sorted(cur):
        lines.append(f"{k}={cur[k]}")
    ENV.parent.mkdir(parents=True, exist_ok=True)
    ENV.write_text("\n".join(lines) + "\n", encoding="utf-8")
    ENV.chmod(0o600)


def set_platform_enabled(name: str, enabled: bool) -> None:
    """在 config.yaml 里写 platforms.<name>.enabled。"""
    text = CFG.read_text(encoding="utf-8")
    val = "true" if enabled else "false"

    if re.search(r"^platforms:", text, re.M):
        # 已有 platforms 段：找到它，检查有没有 <name> 子键
        m = re.search(r"^platforms:\s*\n", text, re.M)
        start = m.end()
        nxt = re.search(r"^[a-zA-Z_]+:", text[start:], re.M)
        end = start + (nxt.start() if nxt else len(text) - start)
        seg = text[start:end]

        sub = re.search(rf"^  {re.escape(name)}:\s*\n", seg, re.M)
        if sub:
            # 已有该平台子段，替换其 enabled
            s2 = start + sub.end()
            n2 = re.search(r"^  [a-zA-Z_]+:", seg[sub.end():], re.M)
            e2 = s2 + (n2.start() if n2 else len(seg) - sub.end())
            block = seg[sub.end():n2.start() if n2 else len(seg)]
            if re.search(r"^    enabled:", block, re.M):
                block = re.sub(r"^    enabled:.*$", f"    enabled: {val}", block, flags=re.M)
            else:
                block = f"    enabled: {val}\n" + block
            text = text[:s2] + block + text[e2:]
        else:
            text = text[:start] + f"  {name}:\n    enabled: {val}\n" + text[start:]
    else:
        text = text.rstrip() + f"\n\nplatforms:\n  {name}:\n    enabled: {val}\n"

    CFG.write_text(text, encoding="utf-8")


def cmd_status(_args) -> int:
    env = read_env()
    print("\n消息平台\n")
    any_on = False
    for name, (keys, desc) in PLATFORMS.items():
        have = [k for k in keys if env.get(k)]
        ok = len(have) == len(keys)
        mark = "✓" if ok else "·"
        state = "已配置" if ok else f"缺 {', '.join(k for k in keys if not env.get(k))}"
        print(f"  {mark} {name:<10}{desc:<38}{state}")
        any_on = any_on or ok

    if not any_on:
        print("\n  还没有配置任何平台。接一个就能从手机给 Hermes 发消息指挥系统。")
        print("  最容易的是 Telegram：找 @BotFather 要个 token，然后")
        print("      agent-stack platform telegram <token>")
        print("  企业微信：在管理后台建「智能机器人」，拿到 Bot ID 和 Secret，然后")
        print("      agent-stack platform wecom <bot_id> <secret>")
    print()
    return 0


def cmd_wecom(args) -> int:
    bot_id, secret = args.values[0], args.values[1]
    write_env({"WECOM_BOT_ID": bot_id, "WECOM_SECRET": secret})
    set_platform_enabled("wecom", True)
    print("✓ 企业微信凭据已写入 ~/.hermes/.env（0600）")
    print("✓ config.yaml 已设 platforms.wecom.enabled: true")
    print("\n重启网关生效：")
    print("  systemctl --user restart hermes-gateway")
    print("\n然后从企业微信给这个机器人发消息，它就能用 agent_tell 等工具指挥系统。")
    return 0


def cmd_telegram(args) -> int:
    write_env({"TELEGRAM_BOT_TOKEN": args.values[0]})
    set_platform_enabled("telegram", True)
    print("✓ Telegram token 已写入 ~/.hermes/.env（0600）")
    print("✓ config.yaml 已设 platforms.telegram.enabled: true")
    print("\n重启网关生效：systemctl --user restart hermes-gateway")
    return 0


def cmd_disable(args) -> int:
    name = args.values[0]
    set_platform_enabled(name, False)
    print(f"✓ 已停用平台 {name}（凭据保留，随时可重新启用）")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(prog="platform")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("status", help="看哪些平台已配置").set_defaults(fn=cmd_status)

    w = sub.add_parser("wecom", help="配置企业微信智能机器人")
    w.add_argument("values", nargs=2, metavar=("BOT_ID", "SECRET"))
    w.set_defaults(fn=cmd_wecom)

    t = sub.add_parser("telegram", help="配置 Telegram Bot")
    t.add_argument("values", nargs=1, metavar=("BOT_TOKEN",))
    t.set_defaults(fn=cmd_telegram)

    d = sub.add_parser("disable", help="停用某个平台")
    d.add_argument("values", nargs=1, metavar=("NAME",))
    d.set_defaults(fn=cmd_disable)

    args = ap.parse_args()
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
