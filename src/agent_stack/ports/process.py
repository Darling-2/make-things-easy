"""process —— 跨平台的进程判活 / 终止 / 主机负载原语。

为什么必须收口
--------------
1. `os.kill(pid, 0)` 在 POSIX 是"探活"，在 Windows 是 **TerminateProcess**——
   探活会把进程杀掉（退出码 0）。仓里曾有 6 处判活各自写 `os.kill(pid, 0)`，
   任何一处漏改都是事故，所以判活只从这一个实现出。
2. Windows 没有 `os.getloadavg` / `os.statvfs`。/ 负载不存在，磁盘要用
   `shutil.disk_usage`。取不到返回 `None`（未知），不伪造成 0。
3. Windows 没有 SIGTERM/SIGKILL：用 `taskkill /T [/F]`（与 ports.exec 的
   `_kill_tree` 同口径，子树一起收）。POSIX 行为不变。
"""
from __future__ import annotations

import errno
import os
import shutil
import signal
import sys

__all__ = ["alive", "terminate", "identity", "loadavg", "disk_free_mb", "parent_pid"]

_WIN_API = None
_DARWIN_LIBPROC = None
_DARWIN_LIBPROC_UNAVAILABLE = False


def _win_kernel32():
    global _WIN_API
    if _WIN_API is None:
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL,
                                    wintypes.DWORD]
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE,
                                           ctypes.POINTER(wintypes.DWORD)]
        k32.GetExitCodeProcess.restype = wintypes.BOOL
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.CloseHandle.restype = wintypes.BOOL

        class _FILETIME(ctypes.Structure):
            _fields_ = [("dwLowDateTime", wintypes.DWORD),
                        ("dwHighDateTime", wintypes.DWORD)]

        k32.GetProcessTimes.argtypes = [
            wintypes.HANDLE, ctypes.POINTER(_FILETIME),
            ctypes.POINTER(_FILETIME), ctypes.POINTER(_FILETIME),
            ctypes.POINTER(_FILETIME)]
        k32.GetProcessTimes.restype = wintypes.BOOL
        _WIN_API = (ctypes, wintypes, k32, _FILETIME)
    return _WIN_API


def _win_alive(pid: int) -> bool:
    ctypes, wintypes, k32, _filetime = _win_kernel32()
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    STILL_ACTIVE = 259
    ERROR_ACCESS_DENIED = 5
    handle = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        # 拒绝访问 = 进程存在但属于别的用户/更高级别；其余（无效参数）算不存在
        return ctypes.get_last_error() == ERROR_ACCESS_DENIED
    try:
        code = wintypes.DWORD(0)
        if not k32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return False
        return code.value == STILL_ACTIVE
    finally:
        k32.CloseHandle(handle)


def alive(pid: int) -> bool:
    """进程是否还在。pid <= 0 一律 False（0/-1 不是可探的进程号）。"""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    if os.name == "nt":
        return _win_alive(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        # 无权限探测：进程确实存在（EPERM），且无法读状态判僵尸，按活处理。
        return True
    except OverflowError:  # noqa: swallow（pid 超出 C int 范围不可能是真实进程，按已退出处理）
        # pid 超出 C int 表示范围（损坏/伪造的大数字）：不可能是真实进程。
        return False
    except OSError as exc:
        return getattr(exc, "errno", None) == errno.EPERM
    # kill(pid,0) 成功只说明进程条目还在；僵尸（已退出未回收）也会成功。
    # 僵尸不能再收信号、不会继续干活，判活口径与 liveness 一致：不是"在跑"。
    if _is_zombie(pid) is True:
        return False
    return True


def _win_identity(pid: int) -> str | None:
    """Windows 指纹：GetProcessTimes 的创建时间（FILETIME 100ns 滴答）。
    进程不存在/无权查询 → None（未知，不伪造）。"""
    ctypes, wintypes, k32, filetime = _win_kernel32()
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    handle = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return None
    try:
        code = wintypes.DWORD(0)
        if not k32.GetExitCodeProcess(handle, ctypes.byref(code)) or code.value != 259:
            return None
        created, exited, kernel, user = (filetime(), filetime(),
                                         filetime(), filetime())
        if not k32.GetProcessTimes(handle, ctypes.byref(created),
                                   ctypes.byref(exited),
                                   ctypes.byref(kernel),
                                   ctypes.byref(user)):
            return None
        ticks = (created.dwHighDateTime << 32) | created.dwLowDateTime
        return f"win-create:{ticks}" if ticks else None
    finally:
        k32.CloseHandle(handle)


#: macOS `struct proc` 的进程状态：僵尸（已退出、父进程尚未 wait 回收）。
#: 见 sys/proc.h 的 SZOMB；实测活进程 pbi_status=2（SRUN），僵尸时
#: proc_pidinfo 直接返回 0（拿不到 bsdinfo），需 ps 兜底。
_DARWIN_SZOMB = 5


def _darwin_bsdinfo(pid: int):
    """取 macOS ``proc_bsdinfo``；进程已退出/僵尸/无权限/库缺失时返回 None。

    抽出为独立函数，供启动令牌（``identity``）与僵尸判定（``alive``）共用，
    避免两处各写一份结构体偏移。
    """
    global _DARWIN_LIBPROC, _DARWIN_LIBPROC_UNAVAILABLE
    if sys.platform != "darwin" or _DARWIN_LIBPROC_UNAVAILABLE:
        return None
    try:
        import ctypes
        import ctypes.util

        if _DARWIN_LIBPROC is None:
            lib_name = ctypes.util.find_library("proc") or "/usr/lib/libproc.dylib"
            lib = ctypes.CDLL(lib_name)
            lib.proc_pidinfo.argtypes = [
                ctypes.c_int, ctypes.c_int, ctypes.c_uint64,
                ctypes.c_void_p, ctypes.c_int]
            lib.proc_pidinfo.restype = ctypes.c_int
            _DARWIN_LIBPROC = lib

        # sys/proc_info.h::struct proc_bsdinfo（PROC_PIDTBSDINFO = 3）
        class _ProcBsdInfo(ctypes.Structure):
            _fields_ = [
                ("pbi_flags", ctypes.c_uint32),
                ("pbi_status", ctypes.c_uint32),
                ("pbi_xstatus", ctypes.c_uint32),
                ("pbi_pid", ctypes.c_uint32),
                ("pbi_ppid", ctypes.c_uint32),
                ("pbi_uid", ctypes.c_uint32),
                ("pbi_gid", ctypes.c_uint32),
                ("pbi_ruid", ctypes.c_uint32),
                ("pbi_rgid", ctypes.c_uint32),
                ("pbi_svuid", ctypes.c_uint32),
                ("pbi_svgid", ctypes.c_uint32),
                ("rfu_1", ctypes.c_uint32),
                ("pbi_comm", ctypes.c_char * 16),
                ("pbi_name", ctypes.c_char * 32),
                ("pbi_nfiles", ctypes.c_uint32),
                ("pbi_pgid", ctypes.c_uint32),
                ("pbi_pjobc", ctypes.c_uint32),
                ("e_tdev", ctypes.c_uint32),
                ("e_tpgid", ctypes.c_uint32),
                ("pbi_nice", ctypes.c_int32),
                ("pbi_start_tvsec", ctypes.c_uint64),
                ("pbi_start_tvusec", ctypes.c_uint64),
            ]

        info = _ProcBsdInfo()
        size = ctypes.sizeof(info)
        n = _DARWIN_LIBPROC.proc_pidinfo(pid, 3, 0, ctypes.byref(info), size)
        if n != size or info.pbi_pid != pid:
            return None
        return info
    except Exception:  # noqa: BLE001,S110  # noqa: swallow（libproc 缺失或目标进程刚退出时放弃原生通道，交由 ps 回落，不伪造指纹）
        _DARWIN_LIBPROC_UNAVAILABLE = True
        return None


def _darwin_libproc_identity(pid: int) -> str | None:
    """macOS 原生指纹：libproc `proc_pidinfo(PROC_PIDTBSDINFO)` 的
    `pbi_start_tvsec` / `pbi_start_tvusec`（微秒级进程启动时刻）。

    相比外部 `ps` 命令：不启子进程（快、无进程数/沙箱拦截风险）、
    微秒分辨率消除同秒 pid 复用撞指纹、不受 locale/TZ 影响。
    受限沙箱或最小镜像里 `ps` 被拦/缺失时，这一条是主通道；
    读不到返回 None，由 `identity()` 回落到 `_ps_identity()`。
    """
    info = _darwin_bsdinfo(pid)
    if info is None:
        return None
    sec, usec = int(info.pbi_start_tvsec), int(info.pbi_start_tvusec)
    if not sec and not usec:
        return None
    return f"proc-start:{sec}:{usec}"


def _darwin_is_zombie(pid: int) -> bool | None:
    """macOS 僵尸判定。

    僵尸（已退出、父进程尚未 wait）时 ``proc_pidinfo`` 拿不到 bsdinfo，
    用 ``ps -o stat=`` 的首字符 ``Z`` 兜底；ps 也读不到（权限/已回收/
    命令缺失）返回 None 表示未知，由调用方按"进程条目仍在"保守处理，
    不把未知误判成已死。
    """
    info = _darwin_bsdinfo(pid)
    if info is not None:
        return int(info.pbi_status) == _DARWIN_SZOMB
    try:
        from . import exec as _PEXEC
        result = _PEXEC.run(
            ["ps", "-o", "stat=", "-p", str(pid)], timeout=5)
    except Exception:  # noqa: BLE001  # noqa: swallow（ps 不可用：僵尸状态未知，不伪造结论）
        return None
    text = " ".join((getattr(result, "out", "") or "").split())
    if not text:
        return None
    return text[:1] == "Z"


def _linux_is_zombie(pid: int) -> bool | None:
    """Linux 僵尸判定：/proc/<pid>/stat 状态字段为 Z。

    读不到（无权限/进程刚退出）返回 None（未知）。
    """
    try:
        with open(f"/proc/{pid}/stat", "rb") as fh:
            raw = fh.read()
    except OSError:  # noqa: swallow（无权限/已退出：交由 kill0 结论）
        return None
    try:
        # comm 可能含空格/括号，最后一个 ')' 之后第一个字段才是 state。
        state = raw[raw.rfind(b")") + 2:].split()[0]
    except (IndexError, ValueError):  # noqa: swallow（stat 形状异常：未知）
        return None
    return state == b"Z"


def _is_zombie(pid: int) -> bool | None:
    """当前平台能否确认 pid 是僵尸；确认是→True，确认不是→False，
    读不到→None（未知）。"""
    if sys.platform.startswith("linux"):
        return _linux_is_zombie(pid)
    if sys.platform == "darwin":
        return _darwin_is_zombie(pid)
    return None


def _ps_identity(pid: int) -> str | None:
    """无 /proc 的 POSIX（BSD / macOS 原生通道不可用时的兜底）指纹：
    `ps -o lstart=` 的启动时刻。秒级分辨率——同秒内 pid 复用理论上
    撞指纹；LC_ALL/TZ 钉死，免得记录与复核时 locale/时区不同把同一
    进程读成两个指纹（误拒方向安全，但会让合法 terminate 失败）。"""
    from . import exec as _PEXEC
    result = _PEXEC.run(["ps", "-o", "lstart=", "-p", str(pid)],
                        timeout=10, env={"LC_ALL": "C", "TZ": "UTC0"})
    text = " ".join((result.out or "").split())
    if not result.ok or not text or not any(c.isdigit() for c in text):
        return None
    return f"ps-lstart:{text}"


def _win_parent_pid(pid: int) -> int:
    """Windows 进程父 PID：Toolhelp32 快照遍历 PROCESSENTRY32W。"""
    import ctypes
    from ctypes import wintypes

    class _PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", ctypes.c_long),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * 260),
        ]

    try:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
        k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
        k32.Process32FirstW.argtypes = [wintypes.HANDLE,
                                        ctypes.POINTER(_PROCESSENTRY32W)]
        k32.Process32FirstW.restype = wintypes.BOOL
        k32.Process32NextW.argtypes = [wintypes.HANDLE,
                                       ctypes.POINTER(_PROCESSENTRY32W)]
        k32.Process32NextW.restype = wintypes.BOOL
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.CloseHandle.restype = wintypes.BOOL
        snap = k32.CreateToolhelp32Snapshot(0x2, 0)
    except (OSError, AttributeError):  # noqa: swallow（kernel32 不可用时读不到父 PID，按 0 处理）
        return 0
    if not snap or snap == ctypes.c_void_p(-1).value:
        return 0
    try:
        entry = _PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
        ok = k32.Process32FirstW(snap, ctypes.byref(entry))
        while ok:
            if int(entry.th32ProcessID) == pid:
                return int(entry.th32ParentProcessID)
            ok = k32.Process32NextW(snap, ctypes.byref(entry))
        return 0
    finally:
        k32.CloseHandle(snap)


def _linux_parent_pid(pid: int) -> int:
    """Linux /proc/<pid>/stat 第 4 字段（ppid）；读不到返回 0。"""
    try:
        with open(f"/proc/{pid}/stat", encoding="utf-8", errors="replace") as fh:
            raw = fh.read()
        tail = raw[raw.rindex(")") + 2:]
        return int(tail.split()[1])
    except (OSError, ValueError, IndexError):  # noqa: swallow（进程退出/无权读 /proc 时按 0 处理）
        return 0


def parent_pid(pid: int) -> int:
    """跨平台读取指定进程的父 PID；读不到或非法 pid 返回 0。"""
    try:
        pid = int(pid)
    except (TypeError, ValueError):  # noqa: swallow（非法 pid 按 0 处理）
        return 0
    if pid <= 0:
        return 0
    if os.name == "nt":
        return _win_parent_pid(pid)
    if sys.platform.startswith("linux"):
        ppid = _linux_parent_pid(pid)
        if ppid:
            return ppid
    if sys.platform == "darwin":
        info = _darwin_bsdinfo(pid)
        if info is not None and info.pbi_pid == pid:
            return int(info.pbi_ppid)
    try:
        from . import exec as _PEXEC
        result = _PEXEC.run(["ps", "-o", "ppid=", "-p", str(pid)], timeout=5)
        text = (result.out or "").strip()
        return int(text.splitlines()[0]) if text else 0
    except (OSError, TypeError, ValueError, IndexError):  # noqa: swallow（ps 不可用或输出异常时按无父进程返回 0）
        return 0


def identity(pid: int) -> str | None:
    """进程身份指纹——pid 会被复用，(pid, 启动时刻) 不会。记下 pid 时
    同时记 identity，terminate 前传回校验，防误杀复用者。

    Linux 读 /proc/<pid>/stat 的 starttime（第 22 字段，自开机以来的
    时钟滴答）；macOS 先走 libproc 的 proc_pidinfo（微秒级、不启子进程），
    失败才回落 `ps -o lstart=`；BSD 走 `ps -o lstart=`；Windows 走
    GetProcessTimes 创建时间。读不到 → None（未知，不伪造）；调用方
    拿到 None 时 terminate 的身份校验降级为只看 pid，这一点在
    terminate 文档明示。
    """
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return None
    if pid <= 0:
        return None
    if os.name == "nt":
        return _win_identity(pid)
    try:
        raw = open(f"/proc/{pid}/stat", "rb").read().decode(
            "utf-8", "replace")
    except OSError:  # noqa: swallow（无 /proc 走 macOS libproc / ps；进程已不在也读不到）
        return _darwin_libproc_identity(pid) or _ps_identity(pid)
    # comm 字段在括号内且可含空格/括号，从最后一个 ')' 后切分：
    # 其后字段依次是 state(3) ppid(4) ... starttime(22)，下标 19。
    try:
        fields = raw.rsplit(")", 1)[1].split()
        return f"starttime:{fields[19]}"
    except (IndexError, ValueError):  # noqa: swallow（stat 形状异常：身份未知）
        return None


def terminate(pid: int, *, force: bool = False,
              expect_identity: str | None = None,
              timeout: float | None = None) -> bool:
    """要求进程退出。返回 True = 信号/终止请求已送达；False = 进程已不在。

    `timeout` 仅约束 Windows 上 taskkill 子进程本身的最长执行时间（秒）；
    不给则用默认 15s。调用方做两段式清理时，温和请求应传短超时，避免
    taskkill 阻塞住"立即收尸"的判定循环（超时后 exec 端口只杀 taskkill
    自身，不影响目标进程，调用方随后的强杀仍会兜底）。

    `expect_identity`：记录 pid 时用 `identity(pid)` 取得的指纹。
    给了就必须在发信号前复核：指纹不符 = pid 已被复用成别的进程，
    拒绝发信号并抛 OSError（误杀无关进程比没杀掉更糟）。取不到
    指纹（进程无权查询/已不在）时校验降级为只看 pid——降级是明示的，
    不是假装验过。没给 expect_identity 时行为与旧版一致（只看 pid），
    新调用方应传。

    权限不足等其它失败抛 OSError（不伪装成"已退出"）。`force=False` 在
    POSIX 发 SIGTERM（pid 为独立进程组组长时杀整个进程组）；Windows 上
    没有对等信号，`taskkill /T` 优雅关闭只对窗口进程有效，控制台进程会
    失败，由调用方宽限期后的 `force=True`（`taskkill /T /F`）收尾——与
    scheduler 的两段式抢占同构。非进程组组长的 pid 只杀其自身，不扩大
    到所在组。
    """
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    if expect_identity:
        current = identity(pid)
        if current is not None and current != expect_identity:
            raise OSError(
                f"拒绝终止 pid={pid}：身份指纹不符"
                f"（期望 {expect_identity}，当前 {current}），"
                "pid 疑已被复用")
        if current is None and not alive(pid):
            return False
    if os.name == "nt":
        from . import exec as _PEXEC
        # /T 连同子进程树一起结束；expect_identity 已在上方复核，
        # 身份不符时直接抛错，不拿 taskkill 去收一个可能被复用的 PID。
        argv = ["taskkill", "/PID", str(pid), "/T"]
        if force:
            argv.append("/F")
        result = _PEXEC.run(argv, timeout=15 if timeout is None else timeout)
        if result.ok:
            return True
        if not alive(pid):
            return False
        raise OSError(result.rc, f"taskkill 失败：{result.tail(200)}")
    sig = signal.SIGKILL if force else signal.SIGTERM
    # 只在 pid 是自己进程组组长（调用方以 start_new_session/setpgid 起的
    # 会话）时用 killpg 收整棵树；非组长（例如未独立成组的测试子进程）
    # 只给 pid 发信号，避免 killpg 误杀同组的无关进程。
    try:
        pgid = os.getpgid(pid)
    except ProcessLookupError:
        return False
    except OSError:
        pgid = pid
    if pgid == pid:
        try:
            os.killpg(pgid, sig)
        except ProcessLookupError:  # noqa: swallow（进程组已不存在说明整组已结束，按终止成功处理）
            return False
    else:
        try:
            os.kill(pid, sig)
        except ProcessLookupError:  # noqa: swallow（进程已不存在说明已退出，按终止成功处理）
            return False
    return True


def loadavg() -> tuple[float, float, float] | None:
    """1/5/15 分钟平均负载；该平台没有（Windows）或读不到 → None。"""
    getter = getattr(os, "getloadavg", None)
    if getter is None:
        return None
    try:
        a, b, c = getter()
    except (OSError, AttributeError):
        return None
    return float(a), float(b), float(c)


def disk_free_mb(path: str | os.PathLike = ".") -> int | None:
    """path 所在文件的可用空间（MB）；读不到 → None。"""
    try:
        usage = shutil.disk_usage(str(path))
    except OSError:
        return None
    return int(usage.free // (1024 * 1024))
