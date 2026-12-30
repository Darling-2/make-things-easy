#!/usr/bin/env python3
"""tell.py — 给另一个 agent 写一句话（投递到它的消息队列）

这是只读问答/信息入口，不创建工作，不执行或验收命令。
需要改动请用 stack_submit；旧队列任务由 bridge 迁移到受审 intake。

    agent-stack tell researcher "去查一下 Groq 免费额度还剩多少"
    agent-stack tell '*' "所有人注意：上游额度恢复，可以继续"
    agent-stack inbox researcher          # 看某人收到什么
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

# 与 runtime.paths.home() 同一 env 口径（此处 agent_stack 还不在
# sys.path 上，不能 import）：AGENT_STACK_HOME 隔离时不读真 ~/.hermes。
AUTONOMOUS = (Path(os.environ.get("AGENT_STACK_HOME") or Path.home()).expanduser()
              / ".hermes" / "autonomous")
sys.path.insert(0, str(AUTONOMOUS))

# ── 防循环嵌套（脚本层闸门）──────────────────────────────────
# 插件层已经有一道闸门，但 agent 可以绕过插件、直接用 terminal 敲
# `agent-stack tell ...`。所以闸门必须下沉到这一层——无论从哪条路进来，
# 只要超限就拒绝。
#
# **深度不以环境变量为准**：agent 可以 `AGENT_STACK_DEPTH=0 hermes -z` 把
# 自己伪装成第 0 层。现在由 delegation.current_depth() 沿 /proc 的 ppid 链
# 找 bridge 登记过的祖先任务，环境变量只在找不到祖先时作兜底。
#
# **数字不在这里写**：以前这一层是 MAX_DEPTH=3 / MAX_CHILDREN=6，插件层是
# 3 / 2，消息桥是 3——同一个闸门三份刻度，面板调到 8 也管不到 agent 派同伴
# 这条路。现在深度与并发都从面板读（turns.recursion_max_depth /
# turns.session_max_children），并发还再和"当前内存还敢开几个"取小值。

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
from agent_stack.ports import exec as PEXEC  # 唯一执行实现
try:
    from delegation import current_depth as _current_depth, delegate_guard
except Exception:  # noqa: BLE001
    def _current_depth(_pid=None):  # 兜底：退回环境变量
        try:
            return int(os.environ.get("AGENT_STACK_DEPTH", "0")), "env"
        except (TypeError, ValueError):
            return 0, "env"

    def delegate_guard(target, sender, depth=None, count=None):  # 兜底：只判自调用
        return (f"拒绝：不能给自己（{sender}）发消息，会形成自循环。"
                if target == sender and target != "*" else None)


def _depth() -> int:
    return _current_depth()[0]


def _guard(target: str, sender: str) -> str | None:
    """薄问答只检查深度/自调用，不调用 ps 或申请 Hermes/RSS 并发。"""
    if target == sender and target != "*":
        return "拒绝：不能给自己发消息"
    try:
        from delegation import max_depth
        cap = max_depth()
    except ImportError:
        cap = 3
    if _depth() >= cap:
        return "拒绝：消息嵌套已达上限，请直接返回信息"
    return None


def _running_children() -> int:
    """当前在跑的 hermes 一次性会话数（含自己）。与插件层同一口径。"""
    try:
        r = PEXEC.run(["ps", "-eo", "args="], timeout=5)
        return sum(1 for ln in (r.out or "").splitlines()
                   if "hermes" in ln and " -z " in ln)
    except Exception:  # noqa: BLE001  # noqa: swallow（hermes子进程数数不出来返回0，tell本轮不拦发送）
        return 0


# 消息层优先用 Hermes 的 agent_communication（bridge 读的是同一份队列目录）；
# 没装 Hermes 的机器上不再直接退出：退回仓库自己的队列数据层兼容实现
# （agent_stack.gateways.message.hermes_compat，磁盘契约同一份）。
try:
    from agent_communication import (
        MESSAGE_TYPES,
        Message,
        broadcast,
        list_agents,
        mark_read,
        receive_messages,
        send_message,
    )
    COMM_BACKEND = "hermes"
except Exception as exc:  # noqa: BLE001
    from agent_stack.gateways.message import hermes_compat as _COMPAT
    MESSAGE_TYPES = _COMPAT.MESSAGE_TYPES
    Message = _COMPAT.Message
    broadcast = _COMPAT.broadcast
    list_agents = _COMPAT.list_agents
    mark_read = _COMPAT.mark_read
    receive_messages = _COMPAT.receive_messages
    send_message = _COMPAT.send_message
    COMM_BACKEND = f"local-queue（Hermes agent_communication 不可用：{exc}）"
    print(f"! 未找到 Hermes agent_communication，改用本地消息队列兼容层："
          f"{_COMPAT.queue_root()}", file=sys.stderr)


def _knock() -> None:
    """敲一下队列根目录的 mtime。

    systemd 的 PathModified 只能监听单个目录、不递归。消息实际写在
    message_queue/<agent>/ 子目录里，父目录 mtime 不变就不会触发。
    这里显式 utime 一下根目录，让 path unit 立刻唤醒投递。
    """
    root = AUTONOMOUS / "message_queue"
    try:
        root.mkdir(parents=True, exist_ok=True)
        os.utime(root, None)
    except Exception:  # noqa: BLE001  # noqa: swallow（敲不动唤醒门就算了：消息已落在队列目录，下一次写入会再敲）
        pass


def cmd_tell(args: argparse.Namespace) -> int:
    # 在落盘/广播前拒绝工作标记，防止 verify 补写与 bridge 认领竞态。
    if args.type == "task_assignment" or getattr(args, "verify", []):
        print("tell 仅只读问答/信息；创建工作或验收请用 stack_submit")
        return 2
    sender = os.environ.get("AGENT_STACK_SELF") or args.sender
    refusal = _guard(args.recipient, sender)
    if refusal:
        print(refusal)
        return 2

    text = str(args.text)
    hops = 0
    if text.startswith("[[hops:"):
        try:
            end = text.index("]]")
            hops = int(text[7:end])
            text = text[end + 2:].lstrip()
        except (ValueError, IndexError):
            print("消息跳数格式无效，未入队", file=sys.stderr)
            return 2
    msg = Message(
        sender=sender,
        recipient=args.recipient,
        type=args.type,
        content=f"[[hops:{max(hops, _depth() + 1)}]] {text}",
        priority=args.priority,
    )
    if args.recipient == "*":
        ids = broadcast(msg)
        print(f"✓ 已广播给 {len(ids)} 个 agent")
        for i in ids:
            print(f"  {i}")
        _knock()
        return 0
    mid = send_message(args.recipient, msg)
    _knock()
    print(f"✓ 已投递给 {args.recipient}（{mid}）")
    print(f"  类型={args.type} 优先级={args.priority}")
    print("  仅问答/信息，无执行能力；需要改动请用 stack_submit")
    return 0


def cmd_inbox(args: argparse.Namespace) -> int:
    msgs = receive_messages(args.agent)
    total = len(msgs)
    unread_all = sum(1 for m in msgs if not m.read)
    if getattr(args, "unread", False):
        msgs = [m for m in msgs if not m.read]
    if not msgs:
        scope = "未读" if getattr(args, "unread", False) else ""
        print(f"{args.agent} 的收件箱{scope}为空"
              + (f"（共 {total} 条，都已读）" if total else ""))
        return 0

    print(f"{args.agent} 的收件箱（显示 {len(msgs)} 条 / 共 {total} 条，未读 {unread_all}）")
    for m in msgs:
        flag = "●" if not m.read else " "
        ts = str(getattr(m, "timestamp", "") or "")[:16].replace("T", " ")
        print(f"  {flag} {ts}  [{m.priority:<8}] {m.type:<16} "
              f"from {m.sender:<12} {m.content[:52]}")

    if getattr(args, "mark_read", False):
        n = 0
        for m in msgs:
            if m.read:
                continue
            try:
                if mark_read(m.message_id):
                    n += 1
            except Exception:  # noqa: BLE001  # noqa: swallow（单条标记失败不影响其余）
                continue
        print(f"\n已标记 {n} 条为已读")
    elif unread_all:
        print(f"\n标记已读：agent-stack inbox {args.agent} --mark-read")
    return 0


def cmd_agents(_: argparse.Namespace) -> int:
    agents = list_agents()
    if not agents:
        print("还没有任何 agent 有消息队列")
        return 0
    # 这里只能看到「消息队列」视角：谁有队列、多少条、最后一条什么时候。
    # 「谁正在跑」要看进程，不在这个脚本的职责里——写清楚，免得读者以为
    # 0 条消息就是没在干活。
    print("已知 agent（消息队列视角）")
    for a in agents:
        msgs = receive_messages(a)
        n = len(msgs)
        # Message 是 dataclass，不是 dict —— 用 getattr 兼容字段缺失
        unread = sum(1 for m in msgs if not getattr(m, "read", False))
        ts = [str(getattr(m, "timestamp", "") or "") for m in msgs]
        last = (max(ts)[:16].replace("T", " ") if ts else "") or "—"
        print(f"  {a:<16} {n:>3} 条 · 未读 {unread:<3} · 最后 {last}")
    print()
    print("  想知道谁正在跑：agent-stack status 或 agent-stack dash")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(prog="tell")
    sub = ap.add_subparsers(dest="cmd", required=True)

    t = sub.add_parser("send", help="给某个 agent 发消息")
    t.add_argument("recipient")
    t.add_argument("text")
    t.add_argument("--sender", default=os.environ.get("AGENT_STACK_SELF") or "human",
                   help="消息署名，不是人类/P0 授权")
    t.add_argument("--type", default="request", choices=list(MESSAGE_TYPES))
    t.add_argument("--priority", default="normal",
                   choices=["critical", "high", "normal", "low"])
    t.add_argument("--verify", action="append", default=[], metavar="命令",
                   help="旧参数，仅用于给出迁移提示；不受理，改用 stack_submit")
    t.set_defaults(func=cmd_tell)

    i = sub.add_parser("inbox", help="看某个 agent 的收件箱")
    i.add_argument("agent")
    i.add_argument("--unread", action="store_true", help="只看未读")
    i.add_argument("--mark-read", action="store_true", dest="mark_read",
                   help="看完后标记为已读")
    i.set_defaults(func=cmd_inbox)

    a = sub.add_parser("agents", help="列出所有 agent")
    a.set_defaults(func=cmd_agents)

    args = ap.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
