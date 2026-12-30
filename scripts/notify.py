#!/usr/bin/env python3
"""notify.py — 把"值得你知道的事"推到手机（Telegram 等已配置的平台）。

为什么单独一个脚本
------------------
`hermes send` 能直接把文本发到已配置的平台，**不需要模型、不需要网关会话**。
所以"推送"可以做成一次命令调用，不必再起一个 agent。

但它必须满足三条，否则会变成噪音源：
  1. **只在真事件上推**：交付完成、需要人、三振冷却。不推"我还在跑"。
  2. **失败静默**：没配平台、网络不通、hermes 不在——一律不影响调用方。
     推送是增益，不是主流程的一部分。
  3. **可去重**：同一件事 24 小时内只推一次（`--dedupe-h`）。

用法
----
    notify.py "文本"                      # 直接推
    notify.py "文本" --event needs-human:x --dedupe-h 24
    notify.py --test                      # 发一条测试消息
    notify.py --status                    # 有没有可用的推送通道
"""
from __future__ import annotations

import argparse
import hashlib
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
from agent_stack.ports import exec as PEXEC      # noqa: E402  唯一执行实现
from agent_stack.ports import state as PSTATE    # noqa: E402  唯一状态实现

from agent_stack.runtime.paths import home as _paths_home

HOME = _paths_home()
HERMES_HOME = HOME / ".hermes"          # 配置与 .env 在这里
HERMES_BIN = HOME / ".local" / "bin" / "hermes"
LIFE = HOME / "life"
STATE = LIFE / "notify.json"
MAX_LEN = 3500          # Telegram 单条上限 4096，留余量


def _platform() -> str:
    """有 telegram 就发 telegram；没有就返回空（不猜、不硬编码）。"""
    env = HERMES_HOME / ".env"
    try:
        body = env.read_text(encoding="utf-8", errors="replace")
    except OSError:  # noqa: swallow（hermes的.env读不到按未配平台返回空串，通知不猜渠道）
        return ""
    if "TELEGRAM_BOT_TOKEN=" in body:
        return "telegram"
    return ""


def _seen(event: str, hours: float) -> bool:
    """这个事件在窗口内推过没有。窗口 ≤0 表示不去重。"""
    if not event or hours <= 0:
        return False
    st = PSTATE.JsonState(LIFE).read("notify.json", {}) or {}
    key = hashlib.sha1(event.encode("utf-8")).hexdigest()[:16]
    last = float((st.get("events") or {}).get(key) or 0)
    if last and (time.time() - last) < hours * 3600:
        return True
    st.setdefault("events", {})[key] = time.time()
    # 只留最近 200 条，避免状态文件无限长
    ev = st["events"]
    if len(ev) > 200:
        keep = sorted(ev.items(), key=lambda kv: kv[1], reverse=True)[:200]
        st["events"] = dict(keep)
    PSTATE.JsonState(LIFE).write("notify.json", st)
    return False


def send(text: str, event: str = "", dedupe_h: float = 0) -> bool:
    """推一条。成功 True。**任何失败都不抛**——调用方不该为推送失败买单。"""
    body = str(text or "").strip()
    if not body:
        return False
    if _seen(event, dedupe_h):
        return False
    plat = _platform()
    if not plat:
        return False
    try:
        r = PEXEC.run([str(HERMES_BIN), "send", "-t", plat, body[:MAX_LEN]],
                      timeout=30)
        return r.rc == 0
    except Exception:  # noqa: BLE001  # noqa: swallow（推送命令跑不起来返回False，调用方知道这条通知没送达）
        return False


def main() -> int:
    ap = argparse.ArgumentParser(prog="notify")
    ap.add_argument("text", nargs="?", default="")
    ap.add_argument("--event", default="", help="去重键（同一件事只推一次）")
    ap.add_argument("--dedupe-h", type=float, default=0)
    ap.add_argument("--test", action="store_true")
    ap.add_argument("--status", action="store_true")
    a = ap.parse_args()

    if a.status:
        plat = _platform()
        print(f"推送通道：{plat or '未配置（agent-stack platform telegram <token>）'}")
        return 0 if plat else 1
    if a.test:
        ok = send(f"✅ 推送通道正常 · {time.strftime('%Y-%m-%d %H:%M:%S')}")
        print("已发送" if ok else "发送失败（看 hermes send 的输出）")
        return 0 if ok else 1
    if not a.text:
        ap.print_help()
        return 2
    ok = send(a.text, event=a.event, dedupe_h=a.dedupe_h)
    print("已推送" if ok else "未推送（无通道 / 已去重 / 发送失败）")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
