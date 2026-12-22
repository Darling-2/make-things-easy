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

__all__ = ["alive", "terminate", "identity", "loadavg", "disk_free_mb"]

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
        return True
    except OSError as exc:
        return getattr(exc, "errno", None) == errno.EPERM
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


def _ps_identity(pid: int) -> str | None:
    """无 /proc 的 POSIX（macOS/BSD）指纹：`ps -o lstart=` 的启动时刻。
    秒级分辨率——同秒内 pid 复用理论上撞指纹，概率远低于无校验；
    LC_ALL/TZ 钉死，免得记录与复核时 locale/时区不同把同一进程
    读成两个指纹（误拒方向安全，但会让合法 terminate 失败）。"""
    from . import exec as _PEXEC
    result = _PEXEC.run(["ps", "-o", "lstart=", "-p", str(pid)],
                        timeout=10, env={"LC_ALL": "C", "TZ": "UTC0"})
    text = " ".join((result.out or "").split())
    if not result.ok or not text or not any(c.isdigit() for c in text):
        return None
    return f"ps-lstart:{text}"


def identity(pid: int) -> str | None:
    """进程身份指纹——pid 会被复用，(pid, 启动时刻) 不会。记下 pid 时
    同时记 identity，terminate 前传回校验，防误杀复用者。

    Linux 读 /proc/<pid>/stat 的 starttime（第 22 字段，自开机以来的
    时钟滴答）；macOS/BSD 无 /proc，走 `ps -o lstart=`；Windows 走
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
    except OSError:  # noqa: swallow（无 /proc 走 ps；进程已不在 ps 也读不到）
        return _ps_identity(pid)
    # comm 字段在括号内且可含空格/括号，从最后一个 ')' 后切分：
    # 其后字段依次是 state(3) ppid(4) ... starttime(22)，下标 19。
    try:
        fields = raw.rsplit(")", 1)[1].split()
        return f"starttime:{fields[19]}"
    except (IndexError, ValueError):  # noqa: swallow（stat 形状异常：身份未知）
        return None


def terminate(pid: int, *, force: bool = False,
              expect_identity: str | None = None) -> bool:
    """要求进程退出。返回 True = 信号/终止请求已送达；False = 进程已不在。

    `expect_identity`：记录 pid 时用 `identity(pid)` 取得的指纹。
    给了就必须在发信号前复核：指纹不符 = pid 已被复用成别的进程，
    拒绝发信号并抛 OSError（误杀无关进程比没杀掉更糟）。取不到
    指纹（进程无权查询/已不在）时校验降级为只看 pid——降级是明示的，
    不是假装验过。没给 expect_identity 时行为与旧版一致（只看 pid），
    新调用方应传。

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
