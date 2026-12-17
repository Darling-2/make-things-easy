"""会话内存的自学习准入（V5-D6）—— 用实测 RSS 取代写死的常量。

会话占用是动态的（上下文、工具进程、模型回包都可能让它上下浮动），
所以这里**不预设每会话多少 MB**，只记录真实测到的峰值：

  · `observe(role, rss_mb)`：`session.py` 在会话结束时把子进程的 VmHWM
    喂进来，按角色存 EMA（α=0.3，约 10 次收敛）；结束/超时/被杀都算样本。
  · `typical_mb()`：所有角色里已实测的最大会话峰值 EMA 与样本总数。
    取最大而不是均值——并发里可能同时跑最重的角色，按最重的算才不会超卖。
  · 没有任何有效样本时返回 0；`capacity` 据此先跑 1 路取样，不拿常量
    冒充真实占用。

样本来源见 `agents/session.py` 的 finally 块（VmHWM 读 /proc/<pid>/status，
进程还在/刚退都读得到）。VmHWM 是会话根进程的峰值；它派生的工具子进程不
单独计入每会话值，但硬件额度按真实 MemAvailable 收紧，会兜住系统总量。
stdlib-only。
"""

from __future__ import annotations

import json
import os
import tempfile
import time
from pathlib import Path

from agent_stack.ports import filelock as FILELOCK

# 数据有效性边界：只防 /proc 读坏/单位错，不是容量假设。
FLOOR_MB = 64
MAX_PLAUSIBLE_MB = 16384   # 单会话峰值超过 16GB 视为读数异常
EMA_ALPHA = 0.3
STORE_NAME = "session-rss.json"


def _store_root() -> Path:
    from agent_stack.config import HERMES
    return Path(HERMES) / "state" / "llm"


_LAST: dict = {}   # 最后一次成功读到/写下的真实样本（读盘抖动时不至于退回 0）


def _read() -> dict:
    global _LAST
    p = _store_root() / STORE_NAME
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
    except FileNotFoundError:  # noqa: swallow（还没跑过会话 = 真没有样本）
        return {}
    except (OSError, ValueError):  # noqa: swallow（读盘抖动/文件损坏 = 用上次真实值）
        return _LAST or {}
    if not isinstance(d, dict):
        return _LAST or {}
    _LAST = d
    return d


def _write(d: dict) -> None:
    global _LAST
    _LAST = d
    p = _store_root() / STORE_NAME
    tmp = ""
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        # 唯一临时文件：固定名 `.tmp` 在两个会话同时收尾时会互相覆盖，
        # 后一个 os.replace 可能把前一个写了一半的内容换成正式文件。
        fd, tmp = tempfile.mkstemp(dir=str(p.parent), prefix=p.name + ".",
                                   suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(json.dumps(d, ensure_ascii=False, indent=1))
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, p)
        tmp = ""
    except OSError:  # noqa: swallow（写不进 = 本轮样本丢；内存里 _LAST 仍然有效）
        pass
    finally:
        if tmp:
            try:
                os.unlink(tmp)
            except OSError:  # noqa: swallow（临时文件删不掉：正式文件未被污染，只是留一个孤儿文件）
                pass


def observe(role: str, rss_mb: float) -> float:
    """喂一条实测峰值内存，返回更新后的 EMA。"""
    role = str(role or "?")
    if rss_mb <= 0 or rss_mb > MAX_PLAUSIBLE_MB:   # 荒谬值不采（/proc 读坏、容器口径）
        return ema_for(role)
    # 读-改-写是跨线程/跨进程共享的一份账本：并发会话同时收尾时，无锁的
    # 读改写会丢样本（A 读旧值、B 读旧值，后写者覆盖前写者）。用伴生
    # .lock 把三步圈进临界区；锁文件建不出来（只读目录）时退回无锁更新。
    lock_path = _store_root() / (STORE_NAME + ".lock")
    lf = None
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        lf = open(lock_path, "a+", encoding="utf-8")
        FILELOCK.lock(lf)
    except OSError:  # noqa: swallow（锁文件不可用：退回无锁更新，样本可能并发覆盖但不崩）
        if lf is not None:
            try:
                lf.close()
            except OSError:  # noqa: swallow（关闭失败的锁句柄：进程退出时由内核回收）
                pass
            lf = None
    try:
        d = _read()
        e = d.get(role) or {"ema": 0.0, "n": 0, "last_at": ""}
        old = float(e.get("ema") or 0)
        n = int(e.get("n") or 0)
        new = old if old <= 0 else round(old + (rss_mb - old) * EMA_ALPHA, 1)
        if old <= 0:
            new = round(rss_mb, 1)
        e.update({"ema": new, "n": n + 1,
                  "last_at": time.strftime("%Y-%m-%d %H:%M:%S")})
        d[role] = e
        _write(d)
        return new
    finally:
        if lf is not None:
            try:
                FILELOCK.unlock(lf)
            except OSError:  # noqa: swallow（解锁失败的句柄：随后 close 连带释放内核锁）
                pass
            try:
                lf.close()
            except OSError:  # noqa: swallow（关闭锁句柄失败：本次样本已写完，句柄交给进程回收）
                pass


def ema_for(role: str) -> float:
    """这个角色的实测 EMA；没有有效样本返回 0（0 = 还没有真实数据）。"""
    e = _read().get(str(role or "?")) or {}
    n = int(e.get("n") or 0)
    v = float(e.get("ema") or 0)
    if n < 1 or v < FLOOR_MB:
        return 0.0
    return v


def typical_mb() -> tuple[float, int]:
    """所有角色里已实测的最大会话峰值 EMA 与样本总数。

    返回 `(0.0, 0)` = 还没有任何真实样本。调用方（capacity）此时先跑
    1 路取样，而不是拿一个默认 MB 值冒充实测。
    """
    best, total = 0.0, 0
    for e in _read().values():
        if not isinstance(e, dict):
            continue
        n = int(e.get("n") or 0)
        v = float(e.get("ema") or 0)
        total += max(0, n)
        if n >= 1 and v >= FLOOR_MB and v > best:
            best = v
    return best, total


def peak_of(pid: int) -> float:
    """进程峰值常驻内存（MB）；跨平台（Linux VmHWM / Windows
    PeakWorkingSetSize / macOS proc_pid_rusage），读不到返回 0.0。"""
    from agent_stack.runtime.platform_resources import process_peak_mb
    return process_peak_mb(pid)


__all__ = ["observe", "ema_for", "typical_mb", "peak_of"]
