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

__all__ = ["alive", "terminate", "loadavg", "disk_free_mb"]

_WIN_API = None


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
        _WIN_API = (ctypes, wintypes, k32)
    return _WIN_API


def _win_alive(pid: int) -> bool:
    ctypes, wintypes, k32 = _win_kernel32()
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
        return True
    except OSError as exc:
        return getattr(exc, "errno", None) == errno.EPERM
    return True


def terminate(pid: int, *, force: bool = False) -> bool:
    """要求进程退出。返回 True = 信号/终止请求已送达；False = 进程已不在。

    权限不足等其它失败抛 OSError（不伪装成"已退出"）。`force=False` 在
    POSIX 发 SIGTERM；Windows 上没有对等信号，`taskkill` 优雅关闭只对
    窗口进程有效，控制台进程会失败，由调用方宽限期后的 `force=True`
    （`taskkill /T /F`）收尾——与 scheduler 的两段式抢占同构。
    """
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    if os.name == "nt":
        from . import exec as _PEXEC
        argv = ["taskkill", "/PID", str(pid), "/T"]
        if force:
            argv.append("/F")
        result = _PEXEC.run(argv, timeout=15)
        if result.ok:
            return True
        if not alive(pid):
            return False
        raise OSError(result.rc, f"taskkill 失败：{result.tail(200)}")
    sig = signal.SIGKILL if force else signal.SIGTERM
    try:
        os.kill(pid, sig)
        return True
    except ProcessLookupError:
        return False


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
