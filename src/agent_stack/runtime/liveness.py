#!/usr/bin/env python3
"""liveness.py — 会话"结束 / 活着 / 孤儿"的**状态判定**，不靠墙钟猜。

为什么不能再用 timeout 判死
--------------------------
一个 agent 会话绝大部分时间在等模型。从进程外面看：

  · 正在等一个慢模型回包的会话；
  · 已经卡死、再也不会回包的会话；

两者都是 `S` 状态、CPU≈0、socket 还在。用"跑了多少秒 / 多久没输出"区分，
只能二选一：要么误杀正在干活的，要么放过真挂死的。实测 300 秒的角色超时
连续 6 轮把调查任务砍成零产物，就是前者。

真正的判据在会话自己的账本里
----------------------------
Hermes 把每一轮都记进 `~/.hermes/profiles/<profile>/state.db`：

  · `sessions.ended_at / end_reason` —— 会话自己宣布结束；
  · `sessions.last_activity_at / last_activity_description` —— 它最后在干什么；
  · `session_turn_leases` —— 谁拥有这一轮（holder 里带 pid + pidns），
    以及这个所有权**协议上**什么时候到期（TTL 300 秒，有进展就续）。

所以这里只认四种**可证明**的状态：

    ended      ended_at 非空                        → 会话结束
    active     lease 未过期且 holder 进程还活着      → 正在跑（跑多久都算活着）
    orphaned   holder 进程已死，或 lease 已过期      → 没有所有者了
    starting   进程活着，但还没建立 lease            → 刚启动 / 轮次间隙

只有 `orphaned` 会被杀。它不是"我们觉得它太久没动"，而是"会话账本说这一轮
已经没有合法持有者"——和数据库自己回收 stale lease 用的是同一条规则
（`hermes_state_messages._stale_holder`）。

外层等的是内核事件
------------------
  · `pidfd`：进程退出时内核直接通知（不轮询）；
  · `inotify`：state.db / -wal 变化时通知（会话状态更新）；
  · lease 的 `expires_at`：这是会话自己写的协议截止时间，不是我们的秒表。

除此之外没有任何"多久算久"的阈值。运维需要强制上限时显式传
`operator_timeout`（或 `AGENT_STACK_OPERATOR_TIMEOUT_S`），它只作为最后手段，
日志里会明确写"运维显式指定"。
"""
from __future__ import annotations

import ctypes
import os
import re
import select
import threading

last_session_rss_mb: float = 0.0   # 最近一次会话子进程的 VmHWM 峰值（MB，兼容旧读法）
_TLS = threading.local()


def last_rss_mb() -> float:
    """本线程刚结束会话的 VmHWM 峰值（MB）。0 = 没测到。

    并发会话可能同时结束；用线程本地量避免 A 会话读到 B 会话的峰值。
    """
    return float(getattr(_TLS, "mb", 0.0))


def record_last_rss(mb: float) -> None:
    """回填本线程刚结束会话的峰值样本（MB）。

    非 Linux 的本地执行器（agents/drivers/local.py）没有 `wait_session`
    的采样循环，由自己的采样线程把最大读数交给这里，`session.py` 收尾
    读 `last_rss_mb()` 的数据源因此跨平台一致。只增不减：同一线程里
    多段采样取最大值；非法/非正值当没测到，不覆盖已有样本。
    """
    global last_session_rss_mb
    try:
        value = float(mb)
    except (TypeError, ValueError):  # noqa: swallow（非法样本值当没测到：不覆盖已有峰值）
        return
    if not (value > 0):
        return
    current = float(getattr(_TLS, "mb", 0.0) or 0.0)
    if value > current:
        _TLS.mb = value
        last_session_rss_mb = value


def reset_last_rss() -> None:
    """会话启动前清掉本线程上一轮的残留峰值：本轮没测到就必须是 0。"""
    _TLS.mb = 0.0
import signal
import sqlite3
import struct
import subprocess
import sys
import tempfile
import time
from pathlib import Path

# 不在 import 时冻结 Path.home()（AGENT_STACK_HOME 隔离下旧版仍
# 探真 ~/.hermes/profiles）。__getattr__ 调用时走 runtime.paths；
# 显式赋值 HOME/PROFILES 优先（test-liveness 注入临时目录）——
# 内部引用必须经 _home()/_profiles()，裸名字只在模块外解析。
from agent_stack.runtime.paths import hermes_dir as _hermes_dir
from agent_stack.runtime.paths import home as _paths_home


def _home() -> Path:
    override = globals().get("HOME")
    return Path(override) if override is not None else _paths_home()


def _profiles() -> Path:
    override = globals().get("PROFILES")
    if override is not None:
        return Path(override)
    if globals().get("HOME") is not None:
        return _home() / ".hermes" / "profiles"
    return _hermes_dir() / "profiles"


def __getattr__(name: str):
    if name == "HOME":
        return _home()
    if name == "PROFILES":
        return _profiles()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

# inotify 常量
IN_MODIFY = 0x00000002
IN_CLOSE_WRITE = 0x00000008
IN_MOVED_TO = 0x00000080
IN_CREATE = 0x00000100
IN_DELETE = 0x00000200
IN_IGNORED = 0x00008000

_HOLDER_RE = re.compile(r"(?:^|:)pid=(\d+)(?::pidns=(\d+))?")
_NSpid_RE = re.compile(r"^NSpid:\s*(.+)$", re.M)

#: 状态重读下限（秒）。`wait_session` 的循环里两次真实读状态之间至少隔这么多。
#: 见循环里的节流注释：这不是"轮询间隔"，是**事件驱动的刹车**。
STATE_POLL_MIN_S = 0.5

#: Windows 两段式清理的有界时长。控制台子进程（python -c、agent CLI）在
#: CREATE_NEW_PROCESS_GROUP 下收不到 CTRL_C，也没有可收 WM_CLOSE 的顶层窗口，
#: 不带 /F 的 `taskkill /T` 通常立刻失败或只发关闭消息、进程并不退出。
#: 因此温和请求的 taskkill 执行超时与退出等待都必须短：否则高负载 CI 上
#: 一次"ended 立即清理"会被固定 3s 宽限 + taskkill 阻塞拖过调用方时限。
#: GUI 进程仍有这一小段窗口响应 WM_CLOSE；到点强杀 /T /F 收整棵树。
_WIN_CLOSE_EXEC_S = 2.0
_WIN_CLOSE_GRACE_S = 0.5


class Inotify:
    """最小 inotify 封装：监听目录，返回 (dir, name, mask)。"""

    def __init__(self) -> None:
        libc = ctypes.CDLL("libc.so.6", use_errno=True)
        self._add = libc.inotify_add_watch
        self._add.restype = ctypes.c_int
        self._add.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32]
        fd = libc.inotify_init1(os.O_NONBLOCK | os.O_CLOEXEC)
        if fd < 0:
            raise OSError(ctypes.get_errno(), "inotify_init1 失败")
        self.fd = fd
        self.wd: dict[int, Path] = {}

    def watch(self, path: Path) -> bool:
        try:
            if not Path(path).is_dir():
                return False
            wd = self._add(self.fd, str(path).encode(),
                           IN_MODIFY | IN_CLOSE_WRITE | IN_MOVED_TO
                           | IN_CREATE | IN_DELETE)
        except OSError:
            return False
        if wd < 0:
            return False
        self.wd[wd] = Path(path)
        return True

    def read(self) -> list[tuple[Path, str, int]]:
        out: list[tuple[Path, str, int]] = []
        try:
            data = os.read(self.fd, 64 * 1024)
        except (BlockingIOError, OSError):
            return out
        off = 0
        while off + 16 <= len(data):
            wd, mask, _cookie, length = struct.unpack_from("iIII", data, off)
            off += 16
            name = data[off:off + length].split(b"\0", 1)[0].decode(
                "utf-8", "replace")
            off += length
            d = self.wd.get(wd)
            if d is not None and not (mask & IN_IGNORED):
                out.append((d, name, mask))
        return out

    def close(self) -> None:
        try:
            os.close(self.fd)
        except OSError:  # noqa: BLE001  # noqa: swallow（inotify fd 已被内核回收：重复 close 只会 EBADF，监听目的已经达到）
            pass


def db_path(profile: str) -> Path:
    return _profiles() / str(profile) / "state.db"


def _connect(profile: str) -> sqlite3.Connection | None:
    p = db_path(profile)
    if not p.exists():
        return None
    try:
        c = sqlite3.connect(f"file:{p}?mode=ro", uri=True, timeout=2.0)
        c.row_factory = sqlite3.Row
        c.execute("select 1 from sessions limit 1")
        return c
    except sqlite3.Error:
        return None


def _proc_stat(pid: int) -> tuple[str, int]:
    """返回 (state, ppid)。读不到 → ("", 0)。"""
    try:
        data = Path(f"/proc/{pid}/stat").read_text(
            encoding="utf-8", errors="replace")
        rest = data[data.rindex(")") + 2:].split()
        return str(rest[0]), int(rest[1])
    except (OSError, ValueError, IndexError):
        return "", 0


def pid_alive(pid: int) -> bool:
    """进程存在且不是僵尸。

    三平台统一走 :func:`agent_stack.ports.process.alive`：Windows 用
    OpenProcess+GetExitCodeProcess（绝不用 kill(pid,0)，那在 Windows 是
    TerminateProcess）；Linux 读 /proc 状态、macOS 用 libproc/ps 识别僵尸，
    避免仅靠 kill(pid,0) 把"已退出未回收"的僵尸误判成活着。

    端口自身异常（理论上不应发生）时退回 kill(pid,0) 兜底；连探活都无法
    判定时返回 False 会让上层以 proc.wait/退出码为准，不假装会话活着。
    """
    if pid <= 0:
        return False
    try:
        from agent_stack.ports import process as PPROC
        return PPROC.alive(pid)
    except Exception:  # noqa: BLE001  # noqa: swallow（端口意外失败：退回最朴素的 POSIX 探活）
        pass
    if os.name == "nt":
        # 端口在 Windows 上不应该抛；取不到确定结论时不伪造"活着"。
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:  # noqa: swallow（其它 errno 按不可判活处理，上层以 proc.wait 为准）
        return False
    return True


def _ns_inode(pid: int) -> str:
    try:
        link = os.readlink(f"/proc/{pid}/ns/pid")
        return link.split("[", 1)[1].rstrip("]")
    except (OSError, IndexError):
        return ""


def self_pidns() -> str:
    """本进程的 pid 命名空间 inode；读不到返回空串。"""
    try:
        link = os.readlink("/proc/self/ns/pid")
        return link.split("[", 1)[1].rstrip("]")
    except (OSError, IndexError):
        return ""


def _ns_pid_lookup(pid: int, pidns: str) -> int:
    """把 pid 命名空间里的 pid 映射回宿主 pid。

    `holder` 里记的是会话进程**自己看到的** pid。bwrap `--unshare-pid`
    之后那是内层 pid，直接 os.kill 会打到错误的进程。这里扫 /proc/<p>/status
    的 NSpid（从外到内），同时核对 pidns inode，找到对应的宿主进程。

    **同命名空间先判死，不扫 /proc。** `pidns` 等于本进程的 pidns 时，
    holder 里那个 pid 就是宿主 pid（它是在我们这个编号空间里取到的），
    调用方已经确认 `pid_alive(pid)` 为假——扫描能找到唯一的结果还是"没有"：
    扫描要求候选进程 `_ns_inode(host) == pidns`，即候选在本命名空间内，
    而本命名空间内内层 pid == 宿主 pid，那个号已经没人占了。
    直接返回 0 与扫描等价，但省掉一整轮 /proc。

    原来这里写着"只在直接检查失败时调用，不是热路径"——那句话被实测打破：
    `resolve_holder` 就在推进循环里（每轮 `session_state` 都调），而
    state.db 的 `session_turn_leases` 会留下一批** holder 已死的**历史租约，
    每条都要付一次 /proc 扫描。实测 2026-11-04 Pi 5：worker profile 里
    5 条租约有 4 条是死的，225 个进程，单轮 4 × 9.5ms = 38ms。
    """
    if not pidns:
        return 0
    if pidns == self_pidns():
        return 0
    try:
        entries = list(Path("/proc").iterdir())
    except OSError:
        return 0
    for ent in entries:
        if not ent.name.isdigit():
            continue
        host = int(ent.name)
        try:
            status = (ent / "status").read_text(
                encoding="utf-8", errors="replace")
        except OSError:  # noqa: BLE001  # noqa: swallow（/proc 条目扫描中消失）
            continue
        m = _NSpid_RE.search(status)
        if not m:
            continue
        ns_pids = [int(x) for x in m.group(1).split() if x.isdigit()]
        if not ns_pids or ns_pids[-1] != pid:
            continue
        if _ns_inode(host) == str(pidns):
            return host
    return 0


def parse_holder(holder: str) -> tuple[int, str]:
    """`holder` → (pid, pidns)，缺字段返回 0/空串。"""
    m = _HOLDER_RE.search(str(holder or ""))
    if not m:
        return 0, ""
    return int(m.group(1)), str(m.group(2) or "")


def resolve_holder(holder: str) -> int:
    """holder 对应的**宿主** pid；进程已死返回 0。"""
    pid, pidns = parse_holder(holder)
    if pid <= 0:
        return 0
    if pid_alive(pid):
        if not sys.platform.startswith("linux"):
            # macOS/Windows 没有 Linux pid namespace：holder 里的 pid 就是
            # 本机 pid（pidns 字段在这些平台不会有真实值）。不能因为
            # _ns_inode 读不到 /proc 就把活进程误判成"已死、需要扫命名空间"。
            return pid
        if not pidns or _ns_inode(pid) == pidns:
            return pid
    return _ns_pid_lookup(pid, pidns)


def is_descendant(child: int, root: int) -> bool:
    """child 是否 root 的后代（最多上溯 32 层，防环）。"""
    if child <= 0 or root <= 0:
        return False
    cur = child
    for _ in range(32):
        if cur == root:
            return True
        _, ppid = _proc_stat(cur)
        if ppid <= 1 or ppid == cur:
            return False
        cur = ppid
    return False


def lease_rows(profile: str, session_id: str = "") -> list[dict]:
    c = _connect(profile)
    if c is None:
        return []
    try:
        q = ("select conversation_id, holder, acquired_at, expires_at "
             "from session_turn_leases")
        args: tuple = ()
        if session_id:
            q += " where conversation_id = ?"
            args = (session_id,)
        out = [dict(r) for r in c.execute(q, args)]
    except sqlite3.Error:
        out = []
    finally:
        c.close()
    return out


def session_row(profile: str, session_id: str = "",
                since: float | None = None,
                cwd: str = "") -> dict | None:
    """取会话行。优先精确 id；否则取 since 之后、指定 cwd 的最新一条。"""
    c = _connect(profile)
    if c is None:
        return None
    try:
        if session_id:
            row = c.execute(
                "select * from sessions where id = ?", (session_id,)).fetchone()
            return dict(row) if row else None
        q = "select * from sessions where 1=1"
        args: list = []
        if since is not None:
            q += " and started_at >= ?"
            args.append(float(since) - 2.0)
        if cwd:
            q += " and cwd = ?"
            args.append(os.path.realpath(str(cwd)))
        q += " order by started_at desc limit 1"
        row = c.execute(q, tuple(args)).fetchone()
        return dict(row) if row else None
    except sqlite3.Error:
        return None
    finally:
        c.close()


def _session_by_pid(profile: str, root_pid: int,
                    since: float | None = None) -> tuple[dict | None, dict]:
    """用 lease holder 的 pid 找到**这次启动**对应的会话。

    这是并发下唯一可靠的相关性：同一个 cwd 可能同时跑两个会话（审计/管理者/
    续跑），只按 started_at + cwd 会认错人。lease 里记的 pid 是会话进程自己，
    直接进程（pipeline）就是 root_pid，bwrap 里的是 root_pid 的后代。
    """
    for lease in lease_rows(profile):
        if since is not None:
            try:
                if float(lease.get("acquired_at") or 0) < float(since) - 2.0:
                    continue
            except (TypeError, ValueError):  # noqa: swallow（坏 acquired_at 不参与本次会话相关性）
                continue
        host = resolve_holder(str(lease.get("holder") or ""))
        if host and (host == root_pid or is_descendant(host, root_pid)):
            sid = str(lease.get("conversation_id") or "")
            row = session_row(profile, sid)
            if row:
                return row, lease
    return None, {}


def _session_terminal_phase(session: dict | None):
    """无会话记录或已结束时的早期相位；否则返回 None 继续看租约。"""
    if not session:
        return "starting", "会话尚未写入 state.db"
    if session.get("ended_at"):
        return "ended", f"会话已结束（{session.get('end_reason') or 'unknown'}）"
    return None


def _resolve_session_lease(profile: str, session: dict,
                           lease: dict | None) -> dict:
    """优先用传入租约，否则按会话 id 查最新一行；查不到返回空 dict。"""
    sid = str(session.get("id") or "")
    leases = [lease] if lease else lease_rows(profile, sid)
    return leases[0] if leases else {}


def _owner_in_current_tree(host: int, root_pid: int) -> bool:
    """持有者是否属于本次进程树；未给 root_pid 时不做树校验（视为在树内）。"""
    if not root_pid:
        return True
    return host > 0 and (host == root_pid or is_descendant(host, root_pid))


def _lease_is_expired(lease: dict) -> bool:
    """expires_at 无法解析时按未过期处理；仅当时间戳已到才算过期。"""
    try:
        expires = float(lease.get("expires_at") or 0)
    except (TypeError, ValueError):
        expires = 0.0
    return bool(expires) and expires <= time.time()


def classify(profile: str, session: dict | None,
             lease: dict | None = None,
             root_pid: int = 0) -> tuple[str, str]:
    """返回 (phase, reason)。只做状态判定，不杀进程。"""
    terminal = _session_terminal_phase(session)
    if terminal is not None:
        return terminal

    lease = _resolve_session_lease(profile, session, lease)
    if not lease:
        return "starting", "还没有轮次租约（启动中或轮次间隙）"

    holder = str(lease.get("holder") or "")
    host = resolve_holder(holder)
    holder_pid, holder_ns = parse_holder(holder)

    # **只有属于本次进程树的租约才能用来杀进程。**
    #
    # 续跑时旧会话可能还留着一行过期 lease（实测 t2/t3 结束后行仍在），
    # 新进程刚启动、还没重新拿到 lease 的瞬间，如果直接按这行判 orphaned，
    # 就会把正在启动的新会话杀掉。所以先确认 owner 属于 root_pid 的进程树；
    # 不属于就只是"旧租约"，继续等新租约出现。
    in_tree = _owner_in_current_tree(host, root_pid)
    if root_pid and not in_tree:
        return "starting", (
            f"当前会话尚未建立自己的租约（看到旧 owner pid="
            f"{holder_pid or '?'}，不属于本次进程树）")

    if not host:
        return "orphaned", (
            f"轮次租约的持有进程已死（pid={holder_pid or '?'}"
            f"{', pidns=' + holder_ns if holder_ns else ''}）")
    if _lease_is_expired(lease):
        expires = float(lease.get("expires_at") or 0)
        return "orphaned", (
            f"轮次租约已过期（owner pid={host}，"
            f"过期 {int(time.time() - expires)}s 未续约）")
    if root_pid and not in_tree:
        return "active", (
            f"租约持有者 pid={host} 活着，但不属于本次进程树"
            f"（root={root_pid}）")
    return "active", f"租约有效（owner pid={host}）"


def session_state(profile: str, root_pid: int = 0,
                  since: float | None = None,
                  cwd: str = "", session_id: str = "") -> dict:
    """对外的一次性状态快照（管理者 / doctor 用）。"""
    row, lease = (_session_by_pid(profile, root_pid, since=since)
                  if root_pid else (None, {}))
    if row is None and session_id:
        row = session_row(profile, session_id)
    if row is None and since is not None:
        row = session_row(profile, since=since, cwd=cwd)
    if row is None and since is None and not session_id:
        # 一次性状态快照（没有本次启动的 pid / 时间锚点）就看该 profile 最新
        # 一条会话。注意：**有 since 时绝不回退**——否则等待新会话时可能读到
        # 上一条已结束的会话，把刚启动的进程误判成 ended 而立即放行。
        row = session_row(profile)
    phase, why = classify(profile, row, lease, root_pid=root_pid)
    return {
        "profile": profile,
        "session_id": str((row or {}).get("id") or session_id or ""),
        "phase": phase,
        "reason": why,
        "ended_at": (row or {}).get("ended_at"),
        "end_reason": (row or {}).get("end_reason"),
        "last_activity_at": (row or {}).get("last_activity_at"),
        "last_activity": (row or {}).get("last_activity_description"),
        "lease": lease or None,
        "holder_pid": resolve_holder(str((lease or {}).get("holder") or "")),
    }


def open_sessions(profile: str, limit: int = 20) -> list[dict]:
    """还没结束的会话 + 租约状态。给管理者的全局快照用。"""
    c = _connect(profile)
    if c is None:
        return []
    try:
        rows = [dict(r) for r in c.execute(
            "select id, started_at, ended_at, end_reason, last_activity_at, "
            "last_activity_description, cwd, message_count, tool_call_count "
            "from sessions where ended_at is null "
            "order by started_at desc limit ?", (int(limit),))]
    except sqlite3.Error:
        rows = []
    finally:
        c.close()
    out = []
    for r in rows:
        phase, why = classify(profile, r)
        out.append({"profile": profile, "session_id": r.get("id"),
                    "phase": phase, "reason": why,
                    "last_activity_at": r.get("last_activity_at"),
                    "last_activity": r.get("last_activity_description"),
                    "cwd": r.get("cwd")})
    return out


def _kill_group(pid: int, why: str) -> str:
    """杀掉整个进程组。orphan 没有合法所有者，直接终止；
    先温和请求只是为了给 flush 一点机会，不是判活依据。

    跨平台：POSIX 用 killpg；Windows 没有进程组信号，走 ports.process
    的 taskkill /T（GUI 进程先温和、控制台进程靠 /F；宽限期后强杀）。
    """
    if os.name == "nt":
        from agent_stack.ports import process as PPROC
        try:
            PPROC.terminate(pid, force=False,
                           timeout=_WIN_CLOSE_EXEC_S)
        except OSError:  # noqa: swallow（进程已退出/taskkill 超时或无权发信号：判活靠随后的 pid_alive 检查与强杀兜底）
            pass
        deadline = time.time() + _WIN_CLOSE_GRACE_S
        while time.time() < deadline:
            if not pid_alive(pid):
                return f"{why}；已退出"
            time.sleep(0.05)
        try:
            PPROC.terminate(pid, force=True)
            return f"{why}；已强杀（taskkill /T /F）"
        except OSError:
            return (f"{why}；进程已不在" if not pid_alive(pid)
                    else f"{why}；强杀失败（进程仍在）")
    try:
        pgid = os.getpgid(pid)
    except OSError:
        pgid = pid
    try:
        os.killpg(pgid, signal.SIGTERM)
    except OSError:  # noqa: swallow（这个进程组在 SIGTERM 前就消失了：判活靠随后的 pid_alive，不依赖这次信号成功）
        pass
    deadline = time.time() + 3.0
    while time.time() < deadline:
        if not pid_alive(pid):
            return f"{why}；已退出"
        time.sleep(0.1)
    try:
        os.killpg(pgid, signal.SIGKILL)
        return f"{why}；已 SIGKILL"
    except OSError:
        return f"{why}；进程已不在"


def _blocked_by_stop() -> tuple[int, str] | None:
    """正在收工 → `(STOPPED_RC, 原因)`；不在收工 / 读不到旗 → `None`（不拦）。

    两个"不拦"的分支都不是偷懒：
      · **读不到旗**：本模块还有一种"按文件路径独立加载"的身份
        （`scripts/_shell.py`），那条路上 `agent_stack` 可能还没就绪。
        漏拦的代价是这一轮多起一个会话，而抛异常的代价是整个判活不可用——
        上层 `agents/session.py:run` 的闸门和编排层的边界检查都还在。
      · **认死 `is True`**：若 `agent_stack.runtime.shutdown` 被测试换成假
        模块，`requested()` 返回的 Mock **恒为真**，于是所有会话都起不来，
        报错看起来像"判活逻辑坏了"。宁可漏判，不可误判。
    """
    try:
        from agent_stack.runtime import shutdown as SHUTDOWN
    except Exception:  # noqa: BLE001  # noqa: swallow（读不到旗 = 不拦，见上）
        return None
    if SHUTDOWN.requested() is not True:
        return None
    return SHUTDOWN.STOPPED_RC, str(SHUTDOWN.reason() or "停止")


def _resolve_operator_timeout(operator_timeout: float) -> tuple[float, str]:
    timeout_source = "caller"
    if operator_timeout <= 0:
        try:
            operator_timeout = float(
                os.environ.get("AGENT_STACK_OPERATOR_TIMEOUT_S") or 0)
            timeout_source = "env" if operator_timeout > 0 else "default"
        except ValueError:
            operator_timeout = 0.0
            timeout_source = "default"
    return operator_timeout, timeout_source


def _open_pidfd(proc: subprocess.Popen) -> int:
    try:
        return os.pidfd_open(proc.pid)
    except (AttributeError, OSError):
        return -1


def _open_profile_watcher(profile: str):
    if not profile:
        return None
    try:
        ino = Inotify()
        pdir = _profiles() / str(profile)
        if not ino.watch(pdir):
            ino.watch(_profiles())
        return ino
    except Exception:  # noqa: BLE001  # noqa: swallow（inotify监听建不起来返回None，判活退回轮询路径）
        return None


def _timeout_kill(proc: subprocess.Popen, operator_timeout: float,
                  timeout_source: str) -> str:
    return _kill_group(
        proc.pid,
        f"超时（{operator_timeout:g}s，来源={timeout_source}；"
        "进度信号早于上限时不会走到这里）")


def _phase_outcome(proc: subprocess.Popen, st: dict, phase: str, *,
                   profile: str, since: float, session_cwd: str,
                   session_id: str):
    if phase == "ended":
        end_reason = str(st.get("end_reason") or "")
        ended_rc = (0 if end_reason in {"", "agent_close", "completed", "done"}
                    else 1)
        killed = _kill_group(proc.pid, "会话已结束，清理残余子进程")
        return ended_rc, killed, str(st.get("reason") or killed)
    if phase == "orphaned":
        st2 = session_state(profile, root_pid=proc.pid,
                            since=since, cwd=session_cwd,
                            session_id=session_id)
        if st2.get("phase") == "orphaned":
            killed = _kill_group(proc.pid, f"orphaned：{st2['reason']}")
            return None, killed, st2["reason"]
    return None


def _wait_timeout(op_deadline, st: dict, phase: str, profile: str,
                  next_read: float) -> float | None:
    wait_s: float | None = None
    if op_deadline is not None:
        wait_s = max(0.0, op_deadline - time.time())
    lease = st.get("lease") or {}
    try:
        exp = float((lease or {}).get("expires_at") or 0)
    except (TypeError, ValueError):
        exp = 0.0
    if exp and phase == "active":
        left = max(0.0, exp - time.time())
        wait_s = left if wait_s is None else min(wait_s, left)
    if profile:
        floor_left = next_read - time.monotonic()
        if floor_left > 0:
            wait_s = (floor_left if wait_s is None
                      else min(wait_s, floor_left))
    return wait_s


def _wait_ready(proc: subprocess.Popen, fds: list, wait_s: float | None, *,
                pidfd: int, ino, next_read: float, op_deadline,
                operator_timeout: float, timeout_source: str):
    """等待进程/事件；返回 (action, killed)，action 为 continue/break/None。"""
    if not fds:
        step = 0.25
        if wait_s is not None:
            step = max(0.01, min(step, wait_s))
        try:
            proc.wait(timeout=step)
        except subprocess.TimeoutExpired:  # noqa: swallow（每一步醒来看运维上限/峰值采样：继续回到循环开头）
            return "continue", ""
        except Exception:  # noqa: BLE001  # noqa: swallow（无 fd 可等且 wait 失败：已无法再判活，按现有退出码收尾）
            return "break", ""
        return "break", ""
    try:
        ready, _, _ = select.select(fds, [], [], wait_s)
    except InterruptedError:  # noqa: BLE001  # noqa: swallow（select 被信号打断：continue 回到循环重新计时，判活窗口没有因此前移）
        return "continue", ""
    if pidfd >= 0 and pidfd in ready:
        return "break", ""
    if ino is not None and ino.fd in ready:
        events = ino.read()
        if (events and any(not n or n.startswith("state.db")
                           for _, n, _ in events)
                and time.monotonic() >= next_read):
            return "continue", ""
    if not ready and op_deadline is not None and time.time() >= op_deadline:
        return "break", _timeout_kill(proc, operator_timeout, timeout_source)
    return None, ""


def _wait_loop(proc: subprocess.Popen, *, profile: str, since: float,
               session_cwd: str, session_id: str,
               operator_timeout: float, timeout_source: str,
               op_deadline, ino, pidfd: int, peak_mb, last_rss: list):
    killed = ""
    note = ""
    ended_rc: int | None = None
    st: dict = {}
    next_read = 0.0
    while True:
        if proc.poll() is not None:
            break
        if peak_mb is not None:
            value = peak_mb(proc.pid)
            if value > last_rss[0]:
                last_rss[0] = value
        if op_deadline is not None and time.time() >= op_deadline:
            killed = _timeout_kill(proc, operator_timeout, timeout_source)
            break
        if not profile or time.monotonic() >= next_read:
            if profile:
                st = session_state(profile, root_pid=proc.pid,
                                   since=since, cwd=session_cwd,
                                   session_id=session_id)
                next_read = time.monotonic() + STATE_POLL_MIN_S
        phase = str(st.get("phase") or "")
        outcome = _phase_outcome(proc, st, phase, profile=profile,
                                 since=since, session_cwd=session_cwd,
                                 session_id=session_id)
        if outcome is not None:
            ended_rc, killed, note = outcome
            break
        wait_s = _wait_timeout(op_deadline, st, phase, profile, next_read)
        fds = []
        if pidfd >= 0:
            fds.append(pidfd)
        if ino is not None:
            fds.append(ino.fd)
        action, new_killed = _wait_ready(
            proc, fds, wait_s, pidfd=pidfd, ino=ino, next_read=next_read,
            op_deadline=op_deadline, operator_timeout=operator_timeout,
            timeout_source=timeout_source)
        if new_killed:
            killed = new_killed
        if action == "continue":
            continue
        if action == "break":
            break
    return killed, note, ended_rc


def _reap_process(proc: subprocess.Popen) -> None:
    try:
        proc.wait(timeout=15)
    except subprocess.TimeoutExpired:
        try:
            if os.name == "nt":
                from agent_stack.ports import process as PPROC
                PPROC.terminate(proc.pid, force=True)
            else:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except (OSError, AttributeError):  # noqa: swallow（进程组在强杀前已退出：这正是想要的效果，紧接着的 proc.wait 会再确认一次）
            pass
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:  # noqa: swallow（强杀后仍等不到退出：只能放行，结论已定）
            pass


def _read_process_output(fo, fe) -> tuple[str, str]:
    fo.seek(0)
    fe.seek(0)
    out = fo.read().decode("utf-8", "replace").strip()
    err = fe.read().decode("utf-8", "replace").strip()
    return out, err


def wait_session(cmd: list[str], cwd: Path, env: dict | None = None, *,
                 profile: str = "", since: float | None = None,
                 session_cwd: str = "", session_id: str = "",
                 operator_timeout: float = 0,
                 log_fn=None) -> tuple[int, str]:
    """起一个会话并等它**真的结束**；返回 (rc, 输出)。

    这里是全系统唯一真正起进程的地方，所以收工期间不许再起会话装在
    第一句：v3 从 `agents/session.py` 进来，v2 从 `scripts/pipeline.py`
    的 `supervise()`、`scripts/life.py`、`scripts/manager.py` 三处直接
    进来。任何一条通路自己不看停止旗，`systemctl stop` 就会变成
    SIGKILL。

    判定顺序（与 hermes 自己的 stale-lease 规则一致）：
      1. ended_at 非空 → 会话结束，等进程退出；
      2. lease holder 已死 / lease 过期 → orphaned，杀整组；
      3. lease 有效且 holder 活着 → active，继续等（不按秒数杀）；
      4. 没有 lease → starting，继续等事件。
    """
    if env is None:
        env = {**os.environ}
    if since is None:
        since = time.time()
    operator_timeout, timeout_source = _resolve_operator_timeout(operator_timeout)

    def _log(msg: str) -> None:
        if log_fn:
            try:
                log_fn(msg)
            except Exception:  # noqa: BLE001  # noqa: swallow（日志失败不能打断等待）
                pass

    _TLS.mb = 0.0
    blocked = _blocked_by_stop()
    if blocked is not None:
        rc, why = blocked
        _log(f"  ⇢ 停止中，不起会话（{why}）")
        return rc, f"停止中：未起会话（{why}）"

    _last_rss = [0.0]
    with tempfile.TemporaryFile() as fo, tempfile.TemporaryFile() as fe:
        # 跨平台独立进程组：POSIX 用 setsid（killpg 收树）；Windows 用
        # CREATE_NEW_PROCESS_GROUP，taskkill /T 才能定位整棵树。
        # start_new_session 是 POSIX 专有参数，Windows 传入会被拒绝。
        popen_kwargs: dict = dict(
            stdout=fo, stderr=fe, cwd=str(cwd), env=env)
        if os.name == "nt":
            popen_kwargs["creationflags"] = getattr(
                subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        else:
            popen_kwargs["start_new_session"] = True
        try:
            proc = subprocess.Popen(
                [str(x) for x in cmd], **popen_kwargs)
        except (OSError, ValueError) as exc:
            return 127, f"{type(exc).__name__}: {exc}"
        pidfd = _open_pidfd(proc)
        ino = _open_profile_watcher(profile)
        op_deadline = (time.time() + operator_timeout) if operator_timeout else None
        try:
            from agent_stack.runtime.platform_resources import (
                process_peak_mb as _peak_mb)
        except Exception:  # noqa: BLE001  # noqa: swallow（独立加载路径下包不可见：采样缺席，判活照常）
            _peak_mb = None
        try:
            killed, note, ended_rc = _wait_loop(
                proc, profile=profile, since=since, session_cwd=session_cwd,
                session_id=session_id, operator_timeout=operator_timeout,
                timeout_source=timeout_source, op_deadline=op_deadline,
                ino=ino, pidfd=pidfd, peak_mb=_peak_mb, last_rss=_last_rss)
        finally:
            if ino is not None:
                ino.close()
            if pidfd >= 0:
                try:
                    os.close(pidfd)
                except OSError:  # noqa: BLE001  # noqa: swallow（pidfd 已失效（会话自己收工了）：这里只是 finally 收尾，不影响已定的判活结论）
                    pass
        global last_session_rss_mb
        last_session_rss_mb = _last_rss[0]
        _TLS.mb = _last_rss[0]
        _reap_process(proc)
        out, err = _read_process_output(fo, fe)
        if ended_rc is not None:
            return ended_rc, out or err or note
        if killed:
            return 124, f"{killed}" + (f"｜最后活动：{note}" if note else "")
        return (proc.returncode if proc.returncode is not None else 1), (out or err)


# 兼容旧调用名：pipeline 里原来叫 supervise()
def supervise(cmd: list[str], cwd: Path, env: dict, timeout: int = 0,
              profile: str = "worker", since: float | None = None,
              session_cwd: str = "", session_id: str = "",
              log_fn=None) -> tuple[int, str]:
    return wait_session(cmd, cwd, env, profile=profile, since=since,
                        session_cwd=session_cwd, session_id=session_id,
                        operator_timeout=timeout, log_fn=log_fn)


def main() -> int:
    """独立排查入口：`liveness.py status [--profile worker]`。"""
    import argparse
    import json

    ap = argparse.ArgumentParser(prog="liveness")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("status")
    s.add_argument("--profile", default="worker")
    s.add_argument("--pid", type=int, default=0)
    s.add_argument("--session", default="")
    a = ap.parse_args()
    if a.cmd == "status":
        if a.pid or a.session:
            print(json.dumps(session_state(a.profile, root_pid=a.pid,
                                           session_id=a.session),
                             ensure_ascii=False, indent=2, default=str))
        else:
            print(json.dumps(open_sessions(a.profile),
                             ensure_ascii=False, indent=2, default=str))
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
