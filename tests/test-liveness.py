#!/usr/bin/env python3
"""liveness 的状态判定测试：用**真实的 state.db schema** 造数据，不猜。

这里要证明的是用户点名的那个区别：
  · 会话自己宣布结束（ended_at）        → ended
  · 租约有效且持有进程活着（跑多久都行） → active（**不按秒数杀**）
  · 持有进程已死 / 租约过期              → orphaned（可以回收）
  · 旧租约不属于本次进程树               → starting（不能拿来杀新会话）

不测 inotify 细节（内核行为），测 wait_session 对状态的处置。
"""
from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path

STACK = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(STACK / "scripts"))
# 兼容壳 `scripts/liveness.py` 转发到 `src/agent_stack/runtime/liveness.py`，
# 所以 src 也必须在 path 上，否则壳自己 import 失败。
sys.path.insert(0, str(STACK / "src"))

import liveness as LIVE  # noqa: E402

P = F = 0
FAILED: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    global P, F
    if cond:
        P += 1
        print(f"  ✓ {name}")
    else:
        F += 1
        FAILED.append(name)
        print(f"  ✗ {name}" + (f"\n      {detail}" if detail else ""))


def _sleep_cmd(secs) -> list[str]:
    """跨平台睡眠子进程（不依赖 /bin/sh、/bin/sleep；Windows 也能跑）。"""
    return [sys.executable, "-c", f"import time; time.sleep({secs})"]


# 真实存在的临时目录：POSIX 的 /tmp 在 Windows 上不存在。
_TMP_CWD = Path(tempfile.gettempdir())


def _db(root: Path, profile: str, *, ended: float | None = None,
        holder: str = "", expires: float = 0.0,
        session_id: str = "s1") -> None:
    p = root / profile
    p.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(p / "state.db")
    c.executescript("""
        create table sessions(
          id text primary key, started_at real, ended_at real, end_reason text,
          last_activity_at real, last_activity_description text, cwd text,
          message_count integer, tool_call_count integer);
        create table session_turn_leases(
          conversation_id text primary key, holder text,
          acquired_at real, expires_at real);
    """)
    c.execute("insert into sessions values(?,?,?,?,?,?,?,?,?)",
              (session_id, time.time() - 5, ended, "stop" if ended else None,
               time.time() - 1, "working", str(root), 3, 1))
    if holder:
        c.execute("insert into session_turn_leases values(?,?,?,?)",
                  (session_id, holder, time.time() - 5, expires))
    c.commit()
    c.close()


_old = LIVE.PROFILES
_root = Path(tempfile.mkdtemp(prefix="live-db-"))
try:
    LIVE.PROFILES = _root
    print("\n[1] 四种状态（真实 schema）")
    _db(_root, "p-ended", ended=time.time())
    _st = LIVE.session_state("p-ended", session_id="s1")
    check("ended_at 非空 → ended", _st["phase"] == "ended", str(_st))

    _db(_root, "p-start")
    _st = LIVE.session_state("p-start", session_id="s1")
    check("没有租约 → starting", _st["phase"] == "starting", str(_st))

    _db(_root, "p-active", holder=f"pid={os.getpid()}:turn=1",
        expires=time.time() + 300)
    _st = LIVE.session_state("p-active", root_pid=os.getpid())
    check("租约有效 + 持有者活着 → active", _st["phase"] == "active", str(_st))

    _db(_root, "p-expired", holder=f"pid={os.getpid()}:turn=1",
        expires=time.time() - 1)
    _st = LIVE.session_state("p-expired", root_pid=os.getpid())
    check("租约过期 → orphaned", _st["phase"] == "orphaned", str(_st))

    _db(_root, "p-dead", holder="pid=999999:turn=1",
        expires=time.time() + 300)
    _st = LIVE.session_state("p-dead")
    check("持有进程已死 → orphaned", _st["phase"] == "orphaned", str(_st))

    print("\n[2] 旧租约不能杀新会话")
    _db(_root, "p-old", holder=f"pid={os.getppid()}:turn=old",
        expires=time.time() + 300)
    _st = LIVE.session_state("p-old", root_pid=os.getpid())
    check("租约 owner 不在本次进程树 → starting（继续等，不杀）",
          _st["phase"] == "starting" and "旧" in _st["reason"], str(_st))

    _db(_root, "p-old-reuse", holder=f"pid={os.getpid()}:turn=old",
        expires=time.time() - 1)
    _st = LIVE.session_state("p-old-reuse", root_pid=os.getpid(), since=time.time())
    check("同 pid 的历史租约也不能杀新会话（acquired_at 早于本次启动）",
          _st["phase"] == "starting", str(_st))

    print("\n[3] 存活判定不靠墙钟")
    _db(_root, "p-long", holder=f"pid={os.getpid()}:turn=1",
        expires=time.time() + 300)
    t0 = time.time()
    rc, out = LIVE.wait_session(
        _sleep_cmd(2), _TMP_CWD,
        profile="p-long", since=t0, session_cwd=str(_root),
        operator_timeout=0)
    dt = time.time() - t0
    check("会话跑够 2 秒仍被等满（没有按秒数杀）", rc == 0 and dt >= 1.9,
          f"rc={rc} dt={dt:.2f} out={out[:120]}")

finally:
    LIVE.PROFILES = _old
    import shutil
    shutil.rmtree(_root, ignore_errors=True)

print("\n[4] wait_session 的处置：orphaned 回收，显式上限才杀")
_real_state = LIVE.session_state


def _fake(state: dict):
    LIVE.session_state = lambda *a, **k: state


t0 = time.time()
_fake({"phase": "orphaned", "reason": "租约持有进程已死（测试）", "lease": {}})
try:
    rc, out = LIVE.wait_session(_sleep_cmd(30), _TMP_CWD,
                                profile="fake", since=t0, operator_timeout=0)
finally:
    LIVE.session_state = _real_state
check("orphaned → 立即回收（rc=124 并带原因）",
      rc == 124 and "持有进程已死" in out, f"rc={rc} out={out[:120]}")

t0 = time.time()
_fake({"phase": "ended", "end_reason": "agent_close",
       "reason": "会话已结束（测试）", "lease": {}})
try:
    rc, out = LIVE.wait_session(_sleep_cmd(30), _TMP_CWD,
                                profile="fake", since=t0, operator_timeout=0)
finally:
    LIVE.session_state = _real_state
check("ended → 立即清理残余进程组，不挂住 Unit",
      time.time() - t0 < 5 and rc == 0 and "会话已结束" in out,
      f"dt={time.time() - t0:.2f} rc={rc} out={out[:120]}")

t0 = time.time()
_fake({"phase": "ended", "end_reason": "upstream_error",
       "reason": "会话已结束（upstream_error）", "lease": {}})
try:
    rc, out = LIVE.wait_session(_sleep_cmd(30), _TMP_CWD,
                                profile="fake", since=t0, operator_timeout=0)
finally:
    LIVE.session_state = _real_state
check("ended 但 end_reason 是错误 → rc=1（不伪装成功）",
      rc == 1 and "upstream_error" in out, f"rc={rc} out={out[:120]}")

t0 = time.time()
rc, out = LIVE.wait_session(_sleep_cmd(30), _TMP_CWD,
                            profile="", since=t0, operator_timeout=0.5)
check("显式运维上限 → 杀并写明是运维指定",
      rc == 124 and "来源=caller" in out, f"rc={rc} out={out[:120]}")

# ── [5] 事件风暴下的重读节奏 ────────────────────────────────
# 这一节测的是**烧核**：推进器等会话结束时用 inotify 当唤醒源，而 worker
# 会话写 state.db-wal 是连续的（实测 2026-11-04 Pi 5：mtime 每 ~0.1s 前进
# 一次）。原来"读到事件就 continue"，于是循环以磁盘事件的速度全价重读状态
# （单次 40ms），agent-flow 稳定吃掉一个整核（/proc/<pid>/stat 的 utime+stime
# 在 3s 内涨 300 tick，HZ=100）。
# 修法不是"改成轮询"——pidfd 叫醒进程退出的能力必须保留——而是给重读加下限。
print("\n[5] inotify 事件风暴不能变成重读风暴")
if not sys.platform.startswith("linux"):
    print("  - 跳过：需要 inotify / libc（非 Linux）")
else:
    _r, _w = os.pipe()
    os.set_blocking(_r, False)

    class _FloodingInotify:
        """假装每一轮都有一条 state.db 事件（真实 worker 就是这个节奏）。"""

        def __init__(self) -> None:
            self.fd = _r

        def watch(self, path: Path) -> bool:
            return True

        def read(self) -> list[tuple[Path, str, int]]:
            try:
                os.read(self.fd, 64 * 1024)
            except (BlockingIOError, OSError):
                return []
            return [(Path("/tmp"), "state.db-wal", 2)]

        def close(self) -> None:
            pass

    _real_ino, _real_state2 = LIVE.Inotify, LIVE.session_state
    _reads = {"n": 0}

    def _counting_state(*a, **k):
        _reads["n"] += 1
        return {"phase": "active", "reason": "桩",
                "lease": {"expires_at": time.time() + 300}}

    def _flood(seconds: float) -> None:
        end = time.time() + seconds
        while time.time() < end:
            try:
                os.write(_w, b"x")
            except OSError:
                return
            time.sleep(0.001)

    try:
        LIVE.Inotify = _FloodingInotify  # type: ignore[assignment]
        LIVE.session_state = _counting_state  # type: ignore[attr-defined]
        _reads["n"] = 0
        _dur = 1.0
        _th = __import__("threading").Thread(target=_flood, args=(_dur + 0.5,))
        _th.start()
        _t0 = time.time()
        _rc, _ = LIVE.wait_session(_sleep_cmd(_dur),
                                   _TMP_CWD, profile="flood", since=_t0,
                                   operator_timeout=0)
        _n_floor = _reads["n"]
        check("下限在起作用：1 秒事件风暴里的重读次数被压到个位数",
              _rc == 0 and 1 <= _n_floor <= 6, f"reads={_n_floor} rc={_rc}")
        _th.join(timeout=3)

        # 对照：把下限归零，同样的事件量必须变成成百次重读——
        # 证明被压住的是重读次数，不是桩自己没被叫醒。
        _old_min = LIVE.STATE_POLL_MIN_S
        try:
            LIVE.STATE_POLL_MIN_S = 0.0
            _reads["n"] = 0
            _th2 = __import__("threading").Thread(target=_flood, args=(_dur + 0.5,))
            _th2.start()
            _rc2, _ = LIVE.wait_session(_sleep_cmd(_dur),
                                        _TMP_CWD, profile="flood",
                                        since=time.time(), operator_timeout=0)
            _n_raw = _reads["n"]
            LIVE.STATE_POLL_MIN_S = _old_min
        finally:
            LIVE.STATE_POLL_MIN_S = _old_min
        _th2.join(timeout=3)
        check("对照（下限=0）确实是重读风暴", _n_raw > 20 and _rc2 == 0,
              f"reads={_n_raw} rc={_rc2}")
    finally:
        LIVE.Inotify = _real_ino  # type: ignore[assignment]
        LIVE.session_state = _real_state2  # type: ignore[attr-defined]
        os.close(_r)
        os.close(_w)

# ── [6] 死 holder 的 /proc 扫描必须有同命名空间快速通道 ─────
# `resolve_holder` 的注释原本写着"不是热路径"，但每轮 `session_state` 都会
# 走到它：state.db 里会留下一批 holder 已死的历史租约（实测 worker 里 5 条
# 有 4 条是死的），每条付一次全 /proc 扫描（225 个进程 ×~9.5ms）→ 单轮 38ms。
# 快速通道只在"记的 pidns 就是我们自己的命名空间"时生效：那时 holder 里的
# pid 就是宿主 pid，`pid_alive` 已经说它死了，扫描不可能找到别的结果。
print("\n[6] 同命名空间的死 holder 不必扫 /proc")
_ns = LIVE.self_pidns()
if not _ns:
    print("  - 跳过：没有 /proc/self/ns/pid（非 Linux）")
else:
    import pathlib
    from unittest import mock

    # 用一个**保证没被占用**的 pid：起一个子进程，等它退出并被本进程回收。
    # 拿 /proc 里最大 pid+1 不行——2026-11-04 在 Pi 上实测红了：算出 max+1
    # 到检查之间，系统里任何一次 fork 都可能正好取到那个号（内核的
    # pid_counter 就从 max 附近往上走）。而自己回收过的子进程 pid 落在
    # counter **身后**，要等整个 pid_max 绕一圈才可能被复用。
    # 写死 999999 也不行：那个号可能还在增长区间里被取走。
    _kid = subprocess.Popen([sys.executable, "-c", "pass"])
    _kid.wait()                     # 已回收：pid 确定不存在
    _dead = _kid.pid
    check("挑到的 pid 确实是死的（本进程起并回收过的子进程）",
          not LIVE.pid_alive(_dead), f"pid={_dead}")

    with mock.patch.object(pathlib.Path, "iterdir",
                           side_effect=RuntimeError("proc-scan")):
        try:
            _got = LIVE._ns_pid_lookup(_dead, _ns)
            check("同命名空间 + 死 pid → 直接判死，一次 /proc 都不扫",
                  _got == 0, f"返回 {_got}（扫了 /proc）")
        except RuntimeError:
            check("同命名空间 + 死 pid → 直接判死，一次 /proc 都不扫",
                  False, "走进 /proc 扫描了")
        try:
            LIVE._ns_pid_lookup(_dead, "4026539999")
            check("对照：外命名空间仍然扫 NSpid（bwrap 的映射能力没被砍）",
                  False, "没扫——bwrap 场景会被误判成死")
        except RuntimeError:
            check("对照：外命名空间仍然扫 NSpid（bwrap 的映射能力没被砍）",
                  True)

    # 快速通道不能把"死进程"变成"活进程"：判定结果必须还是 orphaned。
    _old2 = LIVE.PROFILES
    _root2 = Path(tempfile.mkdtemp(prefix="live-ns-"))
    try:
        LIVE.PROFILES = _root2
        _db(_root2, "p-dead-ns", holder=f"pid={_dead}:pidns={_ns}:turn=1",
            expires=time.time() + 300)
        _st = LIVE.session_state("p-dead-ns")
        check("带本命名空间 pidns 的死 holder 仍判 orphaned（可以回收）",
              _st["phase"] == "orphaned", str(_st))
    finally:
        LIVE.PROFILES = _old2
        import shutil
        shutil.rmtree(_root2, ignore_errors=True)

print("\n" + "=" * 50)
print(f"通过 {P} / 失败 {F}")
if F:
    print("失败项：" + ", ".join(FAILED))
    sys.exit(1)
print("全部通过")
