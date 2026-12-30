"""activity.py — "哪个 agent 干了什么、内容是什么"。

为什么单独一个模块
------------------
看板原来只知道**会话级**的事（模型、token、是否在跑），回答不了用户真正问的
那句话：*它刚才到底做了什么、写了什么*。这些信息在会话库的 `messages` 表里：
assistant 行的 `tool_calls` 带参数（写哪个文件、跑哪条命令），紧随其后的
tool 行带结果（字节数、退出码、输出首行）。

把它做成 `apps/` 层的模块而不是脚本里的函数，是因为有三处要用：
  1. `scripts/activity.py`（CLI / Telegram 文本）
  2. `scripts/agent-dashboard.py` 的 `/api/activity`
  3. `~/.hermes/plugins/agent_stack` 的 `agent_status`（Telegram 里问"在干什么"）

设计约束
--------
- **只读**：会话库一律 `mode=ro` 打开，绝不写。看板不能影响正在跑的会话。
- **不猜时间**：每条事件都带真实时间戳，来自消息表本身，不用"多久没动静"推断。
- **截断而非省略**：内容取首行 + 定长，够人判断"它在做什么"，又不至于刷屏。
"""
from __future__ import annotations

import json
import os
import sqlite3
import time
from datetime import datetime
from pathlib import Path

# 不在 import 时冻结 Path.home()：隔离环境（AGENT_STACK_HOME）下
# 旧版仍读真 ~/.hermes。__getattr__ 调用时走 runtime.paths；
# 显式赋值 HERMES 仍优先（测试注入）。
from agent_stack.runtime.paths import hermes_dir as _hermes_dir


def __getattr__(name: str):
    if name == "HERMES":
        return _hermes_dir()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

# 工具 → 用哪个参数当"对象"，以及怎么描述
_TOOL_HINT = {
    "terminal": ("command", "跑"),
    "write_file": ("path", "写"),
    "patch": ("path", "改"),
    "apply_patch": ("path", "改"),
    "read_file": ("path", "读"),
    "search_files": ("pattern", "搜"),
    "list_directory": ("path", "列"),
    "web_search": ("query", "搜网页"),
    "fetch_url": ("url", "取"),
}


def profile_dbs(hermes: Path | None = None) -> list[tuple[str, Path]]:
    """所有 profile 的会话库。名字取目录名（worker / life / default …）。"""
    root = Path(hermes or globals().get("HERMES") or _hermes_dir()) / "profiles"
    out: list[tuple[str, Path]] = []
    try:
        for p in sorted(root.iterdir()):
            db = p / "state.db"
            if db.is_file():
                out.append((p.name, db))
    except OSError:  # noqa: swallow（没有 profiles 目录 = 还没跑过会话）
        return []
    return out


def _clip(s: object, n: int = 110) -> str:
    t = " ".join(str(s or "").split())
    return t if len(t) <= n else t[:n] + "…"


def _short(path: str, n: int = 86) -> str:
    """把绝对路径缩成好认的形状。

    `~/builder/worktrees/real-t1-010113/install_hooks.sh` 在 12 字宽的一列里
    根本看不出来是哪个文件——**保留尾部**（文件名比前缀重要），前缀一律去掉
    HOME。这不是美化，是让人一眼能判断"它动的是哪个文件"。
    """
    # Windows 工具参数是反斜杠路径（C:\Users\<名>\...），先与
    # ops.manager.norm_path 同口径归一化分隔符，否则家前缀剥不掉、
    # 用户名漏进面板（Windows CI 实测）。
    s = str(path or "").replace("\\", "/")
    # 保留裸 Path.home()：这里剥的是真实宿主家前缀做展示脱敏/缩短，
    # 活动流里的路径来自宿主进程；用 paths.home() 在隔离环境下反而
    # 剥不掉真家前缀、把用户名漏进面板。
    home = str(Path.home()).replace("\\", "/").rstrip("/")
    # Windows 路径大小写不敏感，盘符/用户名大小写可能与 Path.home() 不一致。
    probe, home_probe = (s.casefold(), home.casefold()) \
        if os.name == "nt" else (s, home)
    if probe == home_probe:
        s = "~"
    elif probe.startswith(home_probe + "/"):
        s = s[len(home) + 1:]
    # 注意别写 "/builder/worktrees/"：剥掉 HOME 之后这里没有前导斜杠。
    s = s.replace("builder/worktrees/", "…/")
    return s if len(s) <= n else "…" + s[-(n - 1):]


def _args(call: dict) -> dict:
    fn = call.get("function") or {}
    raw = fn.get("arguments")
    if isinstance(raw, dict):
        return raw
    try:
        d = json.loads(raw or "{}")
        return d if isinstance(d, dict) else {}
    except (ValueError, TypeError):  # noqa: swallow（参数不是 JSON 就当空）
        return {}


def _describe(name: str, args: dict) -> str:
    key, verb = _TOOL_HINT.get(name, ("", name or "调用"))
    target = str(args.get(key) or "").strip() if key else ""
    if not target:
        # 没有约定的参数就退回"第一个字符串参数"，总比只写工具名强
        target = next((str(v) for v in args.values() if isinstance(v, str)), "")
    target = _short(_clip(target, 160))
    return f"{verb} {target}".strip()


def _result_line(row: dict) -> str:
    """从 tool 结果里取一句人话：退出码 / 字节数 / 输出首行。"""
    raw = row.get("content") or ""
    try:
        d = json.loads(raw)
    except (ValueError, TypeError):  # noqa: swallow（不是 JSON 就直接用原文）
        return _clip(raw, 90)
    if not isinstance(d, dict):
        return _clip(raw, 90)
    bits = []
    if d.get("exit_code") not in (None, 0):
        bits.append(f"rc={d['exit_code']}")
    if d.get("bytes_written") is not None:
        bits.append(f"{d['bytes_written']}B")
    if d.get("total_count") is not None:
        bits.append(f"{d['total_count']} 条")
    out = str(d.get("output") or d.get("content") or d.get("error") or "")
    first = next((ln for ln in out.splitlines() if ln.strip()), "")
    if first:
        bits.append(_clip(first, 70))
    return "｜".join(bits)


def _rows(db: Path, since_ts: float, limit: int) -> list[dict]:
    try:
        c = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=4)
        try:
            cur = c.execute(
                "select role, tool_name, content, tool_calls, timestamp "
                "from messages where timestamp >= ? order by id desc limit ?",
                (since_ts, limit))
            cols = [d[0] for d in cur.description]
            rows = [dict(zip(cols, r)) for r in cur.fetchall()]
        finally:
            c.close()
    except sqlite3.Error:  # noqa: swallow（库被锁/表没建好 → 这个 profile 跳过）
        return []
    rows.reverse()               # 正序：先发生的在前
    return rows


def _safe_timestamp(r: dict) -> float:
    try:
        return float(r.get("timestamp") or 0)
    except (TypeError, ValueError):
        return 0.0


def _assistant_row(r: dict, ts: float, prof: str,
                  events: list, pending: list) -> None:
    """assistant 消息：解析工具调用入流并配对，再抽“人话”文本。"""
    calls = r.get("tool_calls")
    if calls:
        try:
            arr = json.loads(calls) if isinstance(calls, str) else calls
        except (ValueError, TypeError):  # noqa: swallow（tool_calls 不是合法 JSON：这条消息就当没有工具调用）
            arr = []
        for call in (arr or []):
            fn = (call or {}).get("function") or {}
            name = str(fn.get("name") or "")
            ev = {"ts": ts, "agent": prof, "kind": "act",
                  "text": _describe(name, _args(call)),
                  "detail": ""}
            events.append(ev)
            pending.append(ev)
    txt = str(r.get("content") or "").strip()
    # 只留"人话"：JSON（计划/参数）和空串不进流，否则满屏是花括号
    if txt and not txt.lstrip().startswith(("{", "[")):
        events.append({"ts": ts, "agent": prof, "kind": "say",
                       "text": _clip(txt, 140), "detail": ""})


def _tool_result_row(r: dict, pending: list) -> None:
    """tool 结果并入最近一个未配对的工具调用；无结果行也出队。"""
    if not pending:
        return
    line = _result_line(r)
    if line:
        pending[-1]["detail"] = line
    pending.pop()


def _attach_event_clock(events: list) -> None:
    """把 ts 格式化成 HH:MM:SS；越界时间戳显示占位而非编造时刻。"""
    for e in events:
        try:
            e["at"] = datetime.fromtimestamp(e["ts"]).strftime("%H:%M:%S")
        except (OSError, ValueError, OverflowError):  # noqa: swallow（时间戳超出历法范围：显示成 ??:??:??，不编一个假时刻）
            e["at"] = "??:??:??"


def feed(limit: int = 40, minutes: int = 180, hermes: Path | None = None) -> list[dict]:
    """跨 profile 的动作流，按时间正序。

    每条：{ts, at, agent, kind, text, detail}
      kind = say（模型说的话）/ act（调工具）/ result（工具结果已并入 act）
    """
    since = time.time() - max(1, minutes) * 60
    events: list[dict] = []
    for prof, db in profile_dbs(hermes):
        rows = _rows(db, since, limit * 3)
        pending: list[dict] = []     # 还没配上结果的工具调用
        for r in rows:
            ts = _safe_timestamp(r)
            role = str(r.get("role") or "")
            if role == "assistant":
                _assistant_row(r, ts, prof, events, pending)
            elif role == "tool":
                _tool_result_row(r, pending)
    events.sort(key=lambda e: e["ts"])
    _attach_event_clock(events)
    return events[-limit:]


def current(hermes: Path | None = None) -> list[dict]:
    """每个 profile 当前那一条会话：在跑吗、用什么模型、多久了、花多少 token。

    "在跑吗"用会话是否结束 + 消息时间判断，**不**用 ps——ps 只能证明进程在，
    证明不了它在干活；而消息表里有真实的活动时间。
    """
    out: list[dict] = []
    now = time.time()
    for prof, db in profile_dbs(hermes):
        try:
            c = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=4)
            try:
                row = c.execute(
                    "select model, cwd, message_count, tool_call_count, "
                    "input_tokens, output_tokens, started_at, end_reason "
                    "from sessions order by rowid desc limit 1").fetchone()
                last = c.execute(
                    "select max(timestamp) from messages").fetchone()
            finally:
                c.close()
        except sqlite3.Error:  # noqa: swallow（这个 profile 的库被锁/表没建好：跳过它，其余 profile 照样列）
            continue
        if not row:
            continue
        model, cwd, msgs, tools, tin, tout, started, ended = row
        last_ts = float((last or [0])[0] or 0)
        idle_s = int(now - last_ts) if last_ts else -1
        try:
            last_at = (datetime.fromtimestamp(last_ts).strftime("%m-%d %H:%M:%S")
                       if last_ts else "—")
        except (OSError, ValueError, OverflowError):  # noqa: swallow（坏时间戳显示成破折号且不参与排序，活动行其余字段照常）
            last_at = "—"
        out.append({
            "agent": prof,
            "model": str(model or ""),
            "cwd": str(cwd or ""),
            "msgs": int(msgs or 0),
            "tools": int(tools or 0),
            "tokens_in": int(tin or 0),
            "tokens_out": int(tout or 0),
            "elapsed": int(now - float(started or now)),
            "ended": bool(ended),
            # 最近一次真实动作的时间。**只报事实**：这里不判"多久算死"，
            # 要不要把它当"在跑"由调用方结合进程是否存在决定。
            "last_at": last_at,
            "idle_s": idle_s,
        })
    # 最近有动作的排前面（idle_s 小 = 刚刚动过）。**这只是排序**，
    # 不代表"idle_s 大就是死了"——那件事由进程是否存在决定。
    out.sort(key=lambda c: (c["idle_s"] < 0, c["idle_s"]))
    return out


def render(events: list[dict], limit: int = 24) -> str:
    """纯文本流，给终端和 Telegram 用（Telegram 不渲染 HTML）。"""
    lines = []
    for e in events[-limit:]:
        who = f"{e['agent']:<10}"[:10]
        if e["kind"] == "say":
            lines.append(f"{e['at']} {who} 说   {e['text']}")
        else:
            tail = f"  →  {e['detail']}" if e.get("detail") else ""
            lines.append(f"{e['at']} {who} {e['text']}{tail}")
    return "\n".join(lines)
