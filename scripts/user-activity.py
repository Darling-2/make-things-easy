#!/usr/bin/env python3
"""user-activity.py — 判断"人现在是不是在用这台机器"

为什么需要它
------------
后台任务（自主循环、定期重排、自查）和用户任务抢的是**同一份额度**。
用户敲一条命令，结果被一个跑着探索任务的 agent 占着模型，体感就是"卡"。

要让路，先得知道"有人在用"。两种信号，取并集：

1. **标记文件**：bridge 收到 human 的消息时写一个 `~/.hermes/state/user-active.json`，
   TTL 10 分钟。这是最准的信号——明确知道是谁发的。
2. **进程探测**：扫 /proc，找 `hermes ... -z` 且**没有 AGENT_STACK_SELF 环境变量**的进程。
   后台起的会话都会带这个变量（bridge 和 life 都会写），人手动敲的不会。
   这条覆盖 CLI 直连的情况，不需要任何入口配合。

用法
----
    user-activity.py is-active          # 有人用 → exit 0，否则 exit 1
    user-activity.py why                # 打印判断依据
    user-activity.py mark [来源]        # 手动标记（入口没有自动标记时用）
    user-activity.py clear              # 清掉标记（测试/排障用）
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

HOME = Path(os.environ.get("AGENT_STACK_HOME") or Path.home()).expanduser()
MARKER = HOME / ".hermes" / "state" / "user-active.json"
DEFAULT_TTL = 600          # 10 分钟：用户任务通常在这个窗口内
SELF_ENV = b"AGENT_STACK_SELF="


def clear(only: str = "") -> bool:
    """删掉活跃标记。返回是否真的删了。

    存在的理由：测试要能**确定性地**验证"空闲"分支。没有 clear 的话，
    只要有人在 10 分钟内用过系统，体检里 `why` 就会返回 0 而不是 1 ——
    测试失败与代码无关，纯粹是"刚才有人用了"，这种测试等于没测。

    `only` 指定来源时只删该来源的标记。
    **为什么需要这个**：实测过一次——体检跑完 `clear` 把一个真实的外部
    忙碌标记（来源 builder）删掉了，于是后台循环以为没人用、差点抢资源。
    测试只能清自己写的东西。
    """
    if only:
        try:
            d = json.loads(MARKER.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001  # noqa: swallow（活跃标记读坏就不删返回False，只清自己写的那份）
            return False
        if str(d.get("source") or "") != only:
            return False
    try:
        MARKER.unlink()
        return True
    except FileNotFoundError:
        return False


def mark(source: str = "cli", ttl: int = DEFAULT_TTL, force: bool = False) -> bool:
    """写活跃标记。返回是否真的写了。

    **不允许覆盖其他来源的有效标记**（force 除外）。
    实测过一次：体检里的 `mark selftest` 把外部 builder 的忙标记盖掉了，
    随后 `clear` 又把它删掉 —— 后台循环于是以为没人用。测试可以清自己的，
    但不能顶掉别人的信号。
    """
    if not force:
        try:
            d = json.loads(MARKER.read_text(encoding="utf-8"))
            other = str(d.get("source") or "")
            age = time.time() - float(d.get("ts") or 0)
            if other and other != source and age <= DEFAULT_TTL:
                return False
        except Exception:  # noqa: BLE001  # noqa: swallow（标记读不出就当没人刚用过：最多让后台任务多抢一次额度）
            pass
    MARKER.parent.mkdir(parents=True, exist_ok=True)
    MARKER.write_text(json.dumps({
        "source": source, "ts": time.time(), "pid": os.getppid(),
    }), encoding="utf-8")
    return True


def marker_active(ttl: int = DEFAULT_TTL) -> tuple[bool, str]:
    try:
        d = json.loads(MARKER.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001  # noqa: swallow（活跃标记读坏按不活跃返回，调用方靠TTL逻辑兜底）
        return False, ""
    age = time.time() - float(d.get("ts", 0))
    if age > ttl:
        return False, ""
    return True, f"标记：{d.get('source')}（{int(age)}s 前）"


def _read(path: str) -> bytes:
    try:
        with open(path, "rb") as f:
            return f.read()
    except OSError:
        return b""


def cli_agents(ttl: int = DEFAULT_TTL) -> list[str]:
    """人手动起的 hermes 一次性会话（没有 AGENT_STACK_SELF）。"""
    found = []
    now = time.time()
    try:
        pids = [p for p in os.listdir("/proc") if p.isdigit()]
    except OSError:
        return found
    for pid in pids:
        try:
            cmdline = _read(f"/proc/{pid}/cmdline").replace(b"\x00", b" ")
            if b"hermes" not in cmdline or b" -z " not in cmdline:
                continue
            # 后台起的会话都会带 AGENT_STACK_SELF；没有的才是人敲的
            if SELF_ENV in _read(f"/proc/{pid}/environ"):
                continue
            started = os.stat(f"/proc/{pid}").st_mtime
            if now - started > ttl:
                continue
            found.append(pid)
        except (OSError, ProcessLookupError):  # noqa: swallow（这个 pid 读不到（已经退了/没权限）就跳过，活跃判定看读得到的那些）
            continue
    return found


def is_active(ttl: int = DEFAULT_TTL) -> tuple[bool, str]:
    ok, why = marker_active(ttl)
    if ok:
        return True, why
    pids = cli_agents(ttl)
    if pids:
        return True, f"有 {len(pids)} 个人工会话在跑（pid {','.join(pids[:3])}）"
    return False, ""


def main() -> int:
    ttl = int(os.environ.get("USER_ACTIVE_TTL", DEFAULT_TTL))
    cmd = sys.argv[1] if len(sys.argv) > 1 else "is-active"

    if cmd == "mark":
        src = sys.argv[2] if len(sys.argv) > 2 else "cli"
        if mark(src, ttl):
            print("已标记用户活跃")
        else:
            print("已有其他来源的有效标记，未覆盖")
        return 0
    if cmd == "clear":
        only = sys.argv[2] if len(sys.argv) > 2 else ""
        done = clear(only)
        print(("已清除活跃标记" + (f"（仅来源 {only}）" if only else ""))
              if done else "没有匹配的活跃标记")
        return 0
    if cmd == "why":
        ok, why = is_active(ttl)
        print(("活跃：" + why) if ok else "空闲")
        return 0 if ok else 1
    if cmd == "is-active":
        ok, _why = is_active(ttl)
        return 0 if ok else 1
    print("用法: user-activity.py [is-active|why|mark [来源]|clear]", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
