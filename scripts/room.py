#!/usr/bin/env python3
"""room.py — 群聊房间（所有 agent 可见的共享频道）

复用 agent_communication 的 broadcast 机制，补上 @提及 路由：
  · 不带 @  → 只是广播，所有人可见，不触发执行（避免刷屏）
  · 带 @x   → 广播 + 单独给 x 投一条 request，x 干完回话也会进房间

用法
    agent-stack room say "大家好，上游恢复了"
    agent-stack room say "@worker 查一下 Groq 额度还剩多少"
    agent-stack room read            # 看最近 20 条
    agent-stack room read 50
"""
from __future__ import annotations

import argparse
import os
import re
import sys
from pathlib import Path

# 与 runtime.paths.home() 同一 env 口径（此处 agent_stack 还不在
# sys.path 上，不能 import）：AGENT_STACK_HOME 隔离时不读真 ~/.hermes。
AUTONOMOUS = (Path(os.environ.get("AGENT_STACK_HOME") or Path.home()).expanduser()
              / ".hermes" / "autonomous")
sys.path.insert(0, str(AUTONOMOUS))
# delegation.py 住在 scripts/，它自己要读面板所以要能看见 src
_SCRIPTS = Path(__file__).resolve().parent
for _p in (str(_SCRIPTS), str(_SCRIPTS.parent / "src")):
    # 先移除再置顶：同 lint.py 的教训，去重守卫会放弃置顶而被 worktree 劫持
    if _p in sys.path:
        sys.path.remove(_p)
    sys.path.insert(0, _p)

# 同 tell.py：Hermes 的 agent_communication 优先；没有时退回仓库自己的队列
# 数据层兼容实现（agent_stack.gateways.message.hermes_compat），不再直接退出。
try:
    from agent_communication import (
        BROADCAST_DIR,
        Message,
        get_broadcast_messages,
        list_agents,
        send_message,
    )
except Exception as exc:  # noqa: BLE001
    from agent_stack.gateways.message import hermes_compat as _COMPAT
    BROADCAST_DIR = _COMPAT.BROADCAST_DIR
    Message = _COMPAT.Message
    get_broadcast_messages = _COMPAT.get_broadcast_messages
    list_agents = _COMPAT.list_agents
    send_message = _COMPAT.send_message
    print(f"! 未找到 Hermes agent_communication，改用本地消息队列兼容层："
          f"{_COMPAT.queue_root()}", file=sys.stderr)

MENTION = re.compile(r"@([A-Za-z0-9_\-]+)")


def broadcast_except_sender(message: Message) -> list[str]:
    """广播给所有 agent，但**不给自己发一份**。

    `agent_communication.broadcast()` 会给队列里每个目录都放一份副本，
    包括发送者自己。后果：
      · 发送者收件箱里永远躺着一条自己说的话（unread），看板 pending 永远不为 0；
      · bridge 每次都要把这条读出来、判成 self-send、再标记完成，白跑一趟。
    实测房间测试发了 2 条消息，`human` 的 pending 就变成 7，全是自己发的广播。
    """
    out = []
    for agent in sorted(set(list_agents())):
        if agent == message.sender:
            continue
        out.append(send_message(agent, Message(
            sender=message.sender,
            recipient=agent,
            type=message.type,
            content=message.content,
            timestamp=message.timestamp,
            priority=message.priority,
            read=False,
        )))
    # 仍然写一份到 _broadcast：晚创建的 agent 也能看到房间历史
    try:
        BROADCAST_DIR.mkdir(parents=True, exist_ok=True)
        out.append(send_message("_broadcast", Message(
            sender=message.sender,
            recipient="*",
            type=message.type,
            content=message.content,
            timestamp=message.timestamp,
            priority=message.priority,
            read=False,
        )))
    except Exception:  # noqa: BLE001  # noqa: swallow（广播副本写不下去不影响已逐个送达的消息：晚建的 agent 看不到这条历史）
        pass
    return out


# 防循环嵌套：与 tell.py / 插件层同一套判定（delegation.py）。群聊里 @ 某人
# 会触发对方，所以同样需要闸门，否则 A 在群里 @B、B 在群里 @A 会无限循环。
#
# 原来这里读的是**纯环境变量** `AGENT_STACK_DEPTH`——而 tell.py 早就改成按
# /proc 进程树判深度了。后果很具体：子 agent 只要在 env 里写回 0，
# 群聊这条路的递归闸就永远不合上（"三处判断一致"是 RECURSION-GUARD.md 的承诺）。
try:
    from delegation import current_depth as _current_depth, max_depth as _max_depth
except Exception:  # noqa: BLE001  # noqa: swallow（delegation 读不到时退回 env 口径，闸门仍在）
    def _current_depth(_pid=None):
        try:
            return int(os.environ.get("AGENT_STACK_DEPTH", "0")), "env"
        except (TypeError, ValueError):
            return 0, "env"

    def _max_depth():
        try:
            return max(1, int(os.environ.get("AGENT_STACK_MAX_DEPTH", "3")))
        except (TypeError, ValueError):
            return 3


def _depth() -> int:
    return _current_depth()[0]
ROOM_TAG = "[room] "


def _knock() -> None:
    """唤醒 path unit（PathModified 不递归）。"""
    import os
    root = AUTONOMOUS / "message_queue"
    try:
        root.mkdir(parents=True, exist_ok=True)
        os.utime(root, None)
    except Exception:  # noqa: BLE001  # noqa: swallow（敲不动唤醒门（没 systemd/权限）就算了：消息已在队列里，下一次写会再敲）
        pass


def cmd_say(args: argparse.Namespace) -> int:
    text = args.text.strip()
    if not text:
        print("✗ 内容不能为空")
        return 1

    sender = args.sender

    # 深度超限时仍然允许纯广播（不触发任何人），但拒绝 @ 触发
    cap_d = _max_depth()
    at_limit = _depth() >= cap_d
    known = set(list_agents())
    mentions = [m for m in MENTION.findall(text) if m in known]
    unknown = [m for m in MENTION.findall(text) if m not in known]

    # 1) 广播进房间（所有人可见，除了自己）
    # 类型固定为 status_report —— 广播不触发执行；触发只走下面的单独投递。
    # 用 request 类型会让所有人同时去执行同一句话。
    bmsg = Message(
        sender=sender,
        recipient="*",
        type="status_report",
        content=ROOM_TAG + text,
        priority=args.priority,
    )
    broadcast_except_sender(bmsg)

    # 2) 被 @ 的 agent 单独投递（会触发执行）
    if at_limit and mentions:
        print(f"拒绝：嵌套已达上限 {cap_d} 层（当前 {_depth()}）。")
        print("群聊会触发被 @ 的 agent，同样有递归风险。消息已作为广播发出，但没有人会被触发。")
        _knock()
        return 2

    for name in mentions:
        msg = Message(
            sender=sender,
            recipient=name,
            type="request",
            content=ROOM_TAG + text,
            priority=args.priority,
        )
        send_message(name, msg)

    _knock()

    if mentions:
        print(f"✓ 已发到房间，并投递给：{', '.join(mentions)}")
        print("  它们干完会把结果回到房间")
    else:
        print("✓ 已发到房间（仅广播，不触发执行）")
        print("  想让某个 agent 动手，用 @名字")
    if unknown:
        print(f"  ! 未识别的 agent：{', '.join(unknown)}（现有：{', '.join(sorted(known))}）")
    return 0


def cmd_read(args: argparse.Namespace) -> int:
    msgs = get_broadcast_messages()
    if not msgs:
        print("房间还是空的。试试：agent-stack room say \"@worker 你好\"")
        return 0
    msgs.sort(key=lambda m: m.timestamp)
    for m in msgs[-args.n:]:
        ts = m.timestamp[11:19] if len(m.timestamp) > 19 else m.timestamp
        body = (m.content or "").replace(ROOM_TAG, "")
        tag = "" if m.type in ("status_report", "response") else f"[{m.type}] "
        print(f"  {ts}  {m.sender:<12} {tag}{body}")
    return 0


def cmd_agents(_: argparse.Namespace) -> int:
    names = list_agents()
    if not names:
        print("还没有 agent")
        return 0
    print("房间成员：")
    for n in sorted(names):
        print(f"  {n}")
    print("\n用 @名字 让它动手")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(prog="room")
    sub = ap.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("say", help="在房间里说话")
    s.add_argument("text")
    # 默认发送者：优先用 AGENT_STACK_SELF，其次 human。
    # 原来是硬编码 human——agent 在房间里说话会被记成人类说的，
    # @名字 路由和日志都会错。
    s.add_argument("--sender",
                   default=os.environ.get("AGENT_STACK_SELF") or "human")
    s.add_argument("--priority", default="normal",
                   choices=["critical", "high", "normal", "low"])
    s.set_defaults(func=cmd_say)

    r = sub.add_parser("read", help="看房间记录")
    r.add_argument("n", nargs="?", type=int, default=20)
    r.set_defaults(func=cmd_read)

    a = sub.add_parser("agents", help="列出房间成员")
    a.set_defaults(func=cmd_agents)

    args = ap.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
