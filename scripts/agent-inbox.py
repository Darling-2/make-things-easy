#!/usr/bin/env python3
"""agent-inbox —— 系统外 agent 的文件信箱命令行助手。

系统通过 `mailbox` 驱动把任务写进 `<root>/<channel>/inbox/`；重 agent
（Claude Code / Codex / 另一个容器里的自研程序 / 人）用本命令取任务、
写回结果：

    python3 scripts/agent-inbox.py list   --channel worker
    python3 scripts/agent-inbox.py show   <task_id> --channel worker
    python3 scripts/agent-inbox.py complete <task_id> --channel worker \\
        --output-file ./report.md --file ./report.md

`complete` 会把结果写到 `outbox/<task_id>.json`，系统随即收下输出、
声明的产物与用量，写进 topic 的转录账本。纯标准库，任何平台可用。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8")

ROOT = Path(__file__).resolve().parents[1]
_SRC = ROOT / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from agent_stack.agents.drivers import mailbox as MB  # noqa: E402


def _root(args) -> str:
    return args.root or MB.default_root()


def _print(obj) -> None:
    print(json.dumps(obj, ensure_ascii=False, indent=1))


def cmd_channels(args) -> int:
    base = MB.resolve_root(_root(args))
    rows = []
    try:
        for d in sorted(base.iterdir()):
            if d.is_dir():
                rows.append({"channel": d.name,
                             "pending": len(MB.pending_tasks(base, d.name))})
    except OSError:
        rows = []
    _print({"ok": True, "root": str(base), "channels": rows})
    return 0


def cmd_list(args) -> int:
    rows = MB.pending_tasks(_root(args), args.channel)
    brief = [{"task_id": t.get("task_id"), "role": t.get("role"),
              "created_at": t.get("created_at"), "model": t.get("model"),
              "cwd": t.get("cwd"), "prompt_file": t.get("prompt_file")}
             for t in rows]
    _print({"ok": True, "channel": args.channel, "count": len(brief),
            "tasks": brief})
    return 0


def cmd_show(args) -> int:
    task = MB.load_task(_root(args), args.channel, args.task_id)
    if task is None:
        _print({"ok": False, "error": f"没有任务 {args.task_id}"})
        return 1
    prompt_file = str(task.get("prompt_file") or "")
    prompt = ""
    if prompt_file:
        # prompt_file 是任务 JSON 里的自报路径：植入 ~/.ssh/id_rsa
        # 运维一 show 即泄私钥。只读本 channel inbox 内的普通文件。
        inbox = (MB.channel_dir(_root(args), args.channel)
                 / "inbox").resolve()
        try:
            target = Path(prompt_file).resolve()
            if inbox not in target.parents or not target.is_file():
                prompt = "<prompt_file 不在本 channel inbox 内，拒绝读取>"
            else:
                prompt = target.read_text(
                    encoding="utf-8", errors="replace")[:200_000]
        except OSError as exc:
            prompt = f"<prompt_file 读取失败：{type(exc).__name__}: {exc}>"
    _print({"ok": True, "task": task, "prompt": prompt})
    return 0


def cmd_complete(args) -> int:
    if args.output and args.output_file:
        _print({"ok": False, "error": "--output 与 --output-file 只能给一个"})
        return 1
    if args.output_file:
        try:
            output = Path(args.output_file).read_text(encoding="utf-8",
                                                      errors="replace")
        except OSError as exc:
            _print({"ok": False,
                    "error": f"读不到输出文件：{type(exc).__name__}: {exc}"})
            return 1
    elif args.output is not None:
        output = args.output
    else:
        output = sys.stdin.read()
    meta: dict = {}
    for item in args.meta or []:
        key, _, value = str(item).partition("=")
        if key:
            meta[key] = value
    conversation: list = []
    if args.conversation_file:
        try:
            data = json.loads(Path(args.conversation_file)
                              .read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            _print({"ok": False, "error": f"对话文件读不了：{exc}"})
            return 1
        if isinstance(data, list):
            conversation = [x for x in data if isinstance(x, dict)]
    result = {
        "rc": int(args.rc),
        "output": output,
        "session_id": args.session_id,
        "model": args.model,
        "usage": {"input": max(0, args.usage_in),
                  "output": max(0, args.usage_out)},
        "files": args.file or [],
        "conversation": conversation,
        "meta": {**meta, "agent": args.agent},
    }
    try:
        path = MB.save_result(_root(args), args.channel, args.task_id, result)
    except ValueError as exc:
        _print({"ok": False, "error": str(exc)})
        return 1
    _print({"ok": True, "result": str(path)})
    return 0


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="agent-inbox",
        description="系统外 agent 的任务信箱：取任务、写结果")
    ap.add_argument("--root", default="",
                    help="信箱根（默认 env AGENT_STACK_MAILBOX 或 ~/agent-stack-mailbox）")
    sub = ap.add_subparsers(dest="command", required=True)

    def _root_after(p):
        # 让 `--root` 写在子命令后也能用；SUPPRESS 保证不覆盖顶层已给的值。
        p.add_argument("--root", default=argparse.SUPPRESS,
                       help="信箱根（也可写在子命令前）")

    p = sub.add_parser("channels", help="列出所有 channel 与待办数")
    _root_after(p)
    p.set_defaults(fn=cmd_channels)

    p = sub.add_parser("list", help="列出待办任务")
    _root_after(p)
    p.add_argument("--channel", default="worker")
    p.set_defaults(fn=cmd_list)

    p = sub.add_parser("show", help="查看一个任务与完整提示词")
    _root_after(p)
    p.add_argument("task_id")
    p.add_argument("--channel", default="worker")
    p.set_defaults(fn=cmd_show)

    p = sub.add_parser("complete", help="写回结果")
    _root_after(p)
    p.add_argument("task_id")
    p.add_argument("--channel", default="worker")
    p.add_argument("--output", default=None, help="直接给输出文本")
    p.add_argument("--output-file", default="", help="从文件读输出文本")
    p.add_argument("--rc", type=int, default=0)
    p.add_argument("--session-id", default="")
    p.add_argument("--model", default="")
    p.add_argument("--usage-in", type=int, default=0)
    p.add_argument("--usage-out", type=int, default=0)
    p.add_argument("--file", action="append", default=[],
                   help="声明产物路径（可重复；系统会复制并哈希）")
    p.add_argument("--conversation-file", default="",
                   help="可选：完整对话 JSON（[{role, content, ts?}]）")
    p.add_argument("--meta", action="append", default=[],
                   help="额外的 k=v 元数据（可重复）")
    p.add_argument("--agent", default="external-agent",
                   help="写进 meta.agent 的执行者名称")
    p.set_defaults(fn=cmd_complete)
    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return int(args.fn(args))


if __name__ == "__main__":
    sys.exit(main())
