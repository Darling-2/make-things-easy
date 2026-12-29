"""跨平台文件锁：POSIX 用 flock，Windows 用 LockFileEx 字节范围锁。

语义
----
- ``exclusive=False``：共享锁（POSIX ``LOCK_SH``；Windows 不加
  ``LOCKFILE_EXCLUSIVE_LOCK``）。多个进程/句柄可同时持共享锁；共享锁与
  独占锁互斥。
- ``exclusive=True``：独占锁（POSIX ``LOCK_EX``；Windows 置
  ``LOCKFILE_EXCLUSIVE_LOCK``），与任何其它锁互斥。
- ``blocking=False``：拿不到立即失败（POSIX ``LOCK_NB``；Windows 加
  ``LOCKFILE_FAIL_IMMEDIATELY``），抛 ``OSError``（POSIX 通常是
  ``EAGAIN/EWOULDBLOCK``，Windows 是 error 33 ``ERROR_LOCK_VIOLATION``）。
  阻塞模式下由内核排队等待，不在 Python 层轮询。

Windows 注意
------------
1. 锁区域固定为文件第 0 字节起的 1 字节（``OVERLAPPED`` 偏移 0、长度 1）。
   Windows 允许锁定超出 EOF 的区间，因此**绝不预写任何字节**：早先实现在
   空文件上 ``ftruncate`` 补 1 字节 0x00，会让追加式 JSONL（首个 append 打开
   时 size=0）的首行变成 ``\x00{...}``，Windows 上第一条事件/记录被静默
   损坏（demo 的 INIT→MICRO_PLANNING 事件就是这样丢的）。
2. Windows 字节范围锁是**强制锁**：另一进程持锁时，对该区间的读写也会
   失败。因此锁文件的业务内容不要在持锁期间被其它进程按字节改写。
3. Windows 的锁归属是**进程级**：同一进程内用第二个句柄锁同一区域，
   不会与本进程已有的锁互斥（这与 POSIX flock 跨独立 open 描述符的行为
   不同）。跨进程互斥是本模块的主要保证；同进程多句柄场景不要依赖它做
   线程间互斥（用 threading.Lock）。
4. 句柄关闭或显式 ``unlock`` 都会释放；进程异常退出时由内核回收。
"""
from __future__ import annotations

import errno
from typing import IO

__all__ = ["lock", "unlock"]

#: Windows 错误码：区域已被其它进程锁定（非阻塞立即返回）。
_ERROR_LOCK_VIOLATION = 33
#: LockFileEx 标志：独占锁（不置位即为共享锁）。
_LOCKFILE_EXCLUSIVE_LOCK = 0x00000002
#: LockFileEx 标志：锁不可用时立即失败，而不是阻塞等待。
_LOCKFILE_FAIL_IMMEDIATELY = 0x00000001
#: 锁区域长度：1 字节。
_LOCK_REGION_LEN = 1

try:  # POSIX
    import fcntl

    def lock(fh: IO, *, exclusive: bool = True, blocking: bool = True) -> None:
        op = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
        if not blocking:
            op |= fcntl.LOCK_NB
        fcntl.flock(fh.fileno(), op)

    def unlock(fh: IO) -> None:
        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)

except ImportError:  # Windows
    import ctypes
    import msvcrt
    from ctypes import wintypes

    class _OVERLAPPED(ctypes.Structure):
        # 同步文件句柄（未带 FILE_FLAG_OVERLAPPED）下 hEvent 可空，
        # 偏移通过 Offset/OffsetHigh 显式给出，不依赖文件当前指针。
        _fields_ = [
            ("Internal", ctypes.c_void_p),
            ("InternalHigh", ctypes.c_void_p),
            ("Offset", wintypes.DWORD),
            ("OffsetHigh", wintypes.DWORD),
            ("hEvent", wintypes.HANDLE),
        ]

    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    # LockFileEx(HANDLE, DWORD flags, DWORD reserved,
    #            DWORD bytes_low, DWORD bytes_high, LPOVERLAPPED)
    _k32.LockFileEx.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD,
        wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(_OVERLAPPED)]
    _k32.LockFileEx.restype = wintypes.BOOL
    _k32.UnlockFileEx.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD,
        wintypes.DWORD, ctypes.POINTER(_OVERLAPPED)]
    _k32.UnlockFileEx.restype = wintypes.BOOL

    def _os_handle(fh: IO) -> int:
        """CRT 文件描述符 → Win32 HANDLE（LockFileEx 需要 HANDLE 而非 fd）。"""
        handle = msvcrt.get_osfhandle(fh.fileno())
        if handle == -1:
            raise OSError("无法取得文件句柄（get_osfhandle 失败）")
        return handle

    def lock(fh: IO, *, exclusive: bool = True, blocking: bool = True) -> None:
        op = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
        if not blocking:
            op |= fcntl.LOCK_NB
        fcntl.flock(fh.fileno(), op)

    def unlock(fh: IO) -> None:
        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)

except ImportError:  # Windows
    import ctypes
    import msvcrt
    from ctypes import wintypes

    class _OVERLAPPED(ctypes.Structure):
        # 同步文件句柄（未带 FILE_FLAG_OVERLAPPED）下 hEvent 可空，
        # 偏移通过 Offset/OffsetHigh 显式给出，不依赖文件当前指针。
        _fields_ = [
            ("Internal", ctypes.c_void_p),
            ("InternalHigh", ctypes.c_void_p),
            ("Offset", wintypes.DWORD),
            ("OffsetHigh", wintypes.DWORD),
            ("hEvent", wintypes.HANDLE),
        ]

    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    # LockFileEx(HANDLE, DWORD flags, DWORD reserved,
    #            DWORD bytes_low, DWORD bytes_high, LPOVERLAPPED)
    _k32.LockFileEx.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD,
        wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(_OVERLAPPED)]
    _k32.LockFileEx.restype = wintypes.BOOL
    _k32.UnlockFileEx.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD,
        wintypes.DWORD, ctypes.POINTER(_OVERLAPPED)]
    _k32.UnlockFileEx.restype = wintypes.BOOL

    def _os_handle(fh: IO) -> int:
        """CRT 文件描述符 → Win32 HANDLE（LockFileEx 需要 HANDLE 而非 fd）。"""
        handle = msvcrt.get_osfhandle(fh.fileno())
        if handle == -1:
            raise OSError("无法取得文件句柄（get_osfhandle 失败）")
        return handle

    def _ensure_one_byte(fh: IO) -> None:
        """空文件补到 1 字节（只追加零填充，不改写已有内容）。

        只读句柄（如 ``r+`` 但无写权限）扩展会失败：此时不阻断加锁，
        LockFileEx 允许锁定 EOF 之外的区域；若系统真的不接受，错误由
        LockFileEx 原样抛出。
        """
        try:
            if os.fstat(fh.fileno()).st_size < _LOCK_REGION_LEN:
                os.ftruncate(fh.fileno(), _LOCK_REGION_LEN)
        except OSError:  # noqa: swallow（只读/不支持截断：交给 LockFileEx）
            pass

    def lock(fh: IO, *, exclusive: bool = True, blocking: bool = True) -> None:
        flags = 0
        if exclusive:
            flags |= _LOCKFILE_EXCLUSIVE_LOCK
        if not blocking:
            flags |= _LOCKFILE_FAIL_IMMEDIATELY
        overlapped = _OVERLAPPED()
        overlapped.Offset = 0
        overlapped.OffsetHigh = 0
        overlapped.hEvent = None
        ok = _k32.LockFileEx(
            _os_handle(fh), flags, 0,
            _LOCK_REGION_LEN, 0, ctypes.byref(overlapped))
        if ok:
            return
        win_err = ctypes.get_last_error()
        if not blocking and win_err == _ERROR_LOCK_VIOLATION:
            # 与 POSIX EAGAIN/EWOULDBLOCK 对齐：非阻塞抢锁失败。
            raise BlockingIOError(
                errno.EWOULDBLOCK,
                f"文件已被其它进程锁定（Windows error {win_err}）")
        raise ctypes.WinError(win_err)

    def unlock(fh: IO) -> None:
        overlapped = _OVERLAPPED()
        overlapped.Offset = 0
        overlapped.OffsetHigh = 0
        overlapped.hEvent = None
        # UnlockFileEx 只解锁与加锁时相同的区域（0 偏移、1 字节）。
        ok = _k32.UnlockFileEx(
            _os_handle(fh), 0, _LOCK_REGION_LEN, 0, ctypes.byref(overlapped))
        if not ok:
            win_err = ctypes.get_last_error()
            # 重复解锁/锁已随句柄释放：收尾路径幂等，不掩盖真实错误。
            if win_err == 158:  # ERROR_NOT_LOCKED
                return
            raise ctypes.WinError(win_err)
