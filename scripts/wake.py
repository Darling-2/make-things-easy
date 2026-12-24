#!/usr/bin/env python3
"""wake.py — 叫醒空闲的推进器（事件驱动，不靠轮询）。

为什么需要
----------
conductor 空闲时会睡到"下一个已知状态转移"（冷却到期 / 退避解封），
实测经常是 30 分钟到 6 小时。这段时间里如果**来了新活**——用户跑了
`agent-stack task`、新建了一个 topic、恢复了某个项目——它根本不知道，
要等睡满才醒。那是拿时间当状态的替身：状态早就变了，它还在睡。

这里给一个**命名管道**（FIFO）当唤醒通道：
  · 谁有"新的活"就 `wake("原因")`，一个字节写进去
  · conductor 用 `select()` 同时等这个管道、等停止信号、等超时
  · 没有轮询、没有"每 5 秒醒一次看看"，纯事件

为什么用 FIFO 而不是 inotify
----------------------------
inotify 要装 `inotify_simple` 或者写 ctypes；而"有新活"这件事**我们自己
是知道的**（就是那些写任务的代码路径），主动喊一声比事后监视目录更直接。
FIFO + select 是纯标准库，不引依赖。

写端用 O_NONBLOCK：没有读者时（conductor 正在干活/没启动）写会返回 ENXIO，
**吞掉就行**——喊话没人听不是错误。
"""
from __future__ import annotations

import errno
import os
from pathlib import Path

FIFO = (Path(os.environ.get("AGENT_STACK_LIFE_DIR")
             or (Path(os.environ.get("AGENT_STACK_HOME") or Path.home())
                 .expanduser() / "life")) / "wake")


def ensure() -> Path:
    """确保 FIFO 存在。已存在但不是 FIFO（历史遗留的普通文件）就替换掉。"""
    try:
        st = FIFO.lstat()
        if not (st.st_mode & 0o170000) == 0o010000:   # S_IFIFO
            FIFO.unlink()
    except FileNotFoundError:  # noqa: swallow（第一次运行，FIFO 还不存在）
        pass
    except OSError:  # noqa: swallow（权限问题就让后面的 mkfifo 报错）
        pass
    if not FIFO.exists():
        FIFO.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.mkfifo(FIFO, 0o600)
        except FileExistsError:  # noqa: swallow（另一个进程抢先建好了同名 FIFO：要的通道已经存在，直接用它）
            pass
    return FIFO


def wake(reason: str = "") -> bool:
    """喊一声"有活"。**没有读者时静默失败**——那不是错误。"""
    try:
        ensure()
        fd = os.open(str(FIFO), os.O_WRONLY | os.O_NONBLOCK)
    except OSError as exc:
        # ENXIO = 没有读者（推进器在忙或没起）。**不是错误**，但也不该
        # 报告"已唤醒"——那会让调用方以为有人听见了。实测第一次就踩到：
        # 命令行打印"已唤醒"，其实一个读者都没有。
        return exc.errno != errno.ENXIO
    try:
        os.write(fd, (str(reason or "wake")[:120] + "\n").encode("utf-8", "replace"))
        return True
    except OSError:  # noqa: swallow（管道满了/对端关了，都无所谓）
        return False
    finally:
        os.close(fd)


def reader() -> int:
    """打开读端（非阻塞）。调用方负责 close。"""
    ensure()
    return os.open(str(FIFO), os.O_RDONLY | os.O_NONBLOCK)


def drain(fd: int) -> str:
    """把管道里积压的唤醒理由全读出来，返回最后一条。"""
    last = ""
    while True:
        try:
            chunk = os.read(fd, 4096)
        except (BlockingIOError, OSError):  # noqa: swallow（非阻塞读到这里已空：返回积压里的最后一条理由，本轮唤醒不受影响）
            break
        if not chunk:
            break
        for line in chunk.decode("utf-8", "replace").splitlines():
            if line.strip():
                last = line.strip()
    return last


if __name__ == "__main__":
    import sys
    print("已唤醒" if wake(" ".join(sys.argv[1:])) else "没有读者（推进器在忙或没起）")
