"""跨平台文件锁：POSIX 用 flock，Windows 用 msvcrt。

生产环境是 Linux，flock 的行为不变；Windows 只用于本地开发与单测，
让 store/quad 这类数据层模块可以被直接 import 和验证。Windows 没有
共享锁，exclusive=False 退化为独占锁——锁得更粗，但不会更不安全。
"""
from __future__ import annotations

import errno
import time
from typing import IO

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
    import msvcrt

    def lock(fh: IO, *, exclusive: bool = True, blocking: bool = True) -> None:
        # 不做"文件为空就写一个哨兵字节"：Windows 的 byte-range 锁是**强制**的，
        # 另一个进程已锁住第 0 字节时，这里写哨兵会抛 PermissionError
        # （探活锁因此直接崩溃）。msvcrt 允许锁定超出 EOF 的区间，所以
        # 只要 seek(0) 再锁 1 字节即可，文件有没有内容都可以。
        fh.seek(0)
        while True:
            try:
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                return
            except OSError as exc:
                # 只有"锁被别人占着"才继续等；句柄无效等错误要 fail-fast，
                # 否则会在这里无限循环。
                if (not blocking
                        or exc.errno not in (errno.EACCES, errno.EDEADLK,
                                             getattr(errno, "EDEADLOCK", None))):
                    raise
                time.sleep(0.05)

    def unlock(fh: IO) -> None:
        fh.seek(0)
        msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)


__all__ = ["lock", "unlock"]
