"""ledger_rotate.py —— append-only jsonl 账本的大小轮转。

为什么需要：events.jsonl / attempts.jsonl / supervisor.jsonl 都是
只追加账，长跑无界增长是"慢慢涨满盘"的静默死法（审计确认）。轮转
口径统一一份：超过上限时在锁内 rename 成 `.1`，旧代依次后移，
保留 N 代，更老的删除；新行写进新建的当前文件。

不丢正在写的行：
- 调用方已有跨进程锁（如 attempts 的 `.lock` 文件）时传
  `already_locked=True`，轮转与 append 在同一临界区，写者串行；
- 无外锁时本助手自己 flock 当前文件再 rename。obslog 的写者是
  "open→flock→写→close"逐行模式：已 open 旧 inode、等锁的写者
  在轮转后会把那一行写进旧代 `.1`——行不丢，只是落在旧代，
  读取方按多代合并或尾部窗口聚合都能看见。
- Windows 例外：Python 打开的文件没有 FILE_SHARE_DELETE，自己
  open+锁住当前文件时 os.replace 必然失败（CI 实证）。Windows
  改锁 sidecar `<name>.rotate.lock` 再 rename；写者正 open 当前
  文件时 replace 仍会失败，短重试后返回 False 下一拍再试。

配置：`AGENT_STACK_LEDGER_MAX_MB`（缺省 32，<=0 关闭轮转）、
`AGENT_STACK_LEDGER_KEEP`（缺省 4 代）。坏值回退缺省，不崩调用方。
"""
from __future__ import annotations

import os
import time
from pathlib import Path

ENV_MAX_MB = "AGENT_STACK_LEDGER_MAX_MB"
ENV_KEEP = "AGENT_STACK_LEDGER_KEEP"
DEFAULT_MAX_BYTES = 32 * 1024 * 1024
DEFAULT_KEEP = 4


def max_bytes() -> int:
    raw = (os.environ.get(ENV_MAX_MB) or "").strip()
    if not raw:
        return DEFAULT_MAX_BYTES
    try:
        mb = float(raw)
    except ValueError:  # noqa: swallow（配置写错回退缺省，轮转不能拖垮写账）
        return DEFAULT_MAX_BYTES
    if mb <= 0:
        return 0  # 显式关闭
    return max(1024, int(mb * 1024 * 1024))


def keep_generations() -> int:
    raw = (os.environ.get(ENV_KEEP) or "").strip()
    if not raw:
        return DEFAULT_KEEP
    try:
        return max(0, int(raw))
    except ValueError:  # noqa: swallow（保留代数环境变量是坏值时退回缺省代数，轮转照常执行）
        return DEFAULT_KEEP


def generations(path: Path | str) -> list[Path]:
    """现有代文件（旧→新）：`.N` … `.1`、当前文件。不存在的跳过。"""
    p = Path(path)
    out = []
    for i in range(keep_generations(), 0, -1):
        gen = p.with_name(f"{p.name}.{i}")
        if gen.exists():
            out.append(gen)
    if p.exists():
        out.append(p)
    return out


def _replace_retry(src: Path, dst: Path) -> None:
    """os.replace + 短重试：Windows 上目标/源被写者短暂 open 时
    replace 抛 PermissionError，写者逐行 open→写→close 很快释放；
    重试耗尽仍抛，由 rotate_if_big 收成 False 下一拍再试。"""
    for attempt in range(6):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if attempt == 5:
                raise
            time.sleep(0.05 * (attempt + 1))


def _rotate_locked(p: Path, keep: int) -> bool:
    """已持锁时做 rename 链。返回是否真的轮转了。"""
    if keep <= 0:
        # 不保留旧代：截断当前文件（调用方显式配置 keep=0）。
        with open(p, "w", encoding="utf-8"):
            pass
        return True
    oldest = p.with_name(f"{p.name}.{keep}")
    try:
        oldest.unlink()
    except OSError:  # noqa: swallow（最老一代不存在是常态）
        pass
    for i in range(keep - 1, 0, -1):
        src = p.with_name(f"{p.name}.{i}")
        if src.exists():
            _replace_retry(src, p.with_name(f"{p.name}.{i + 1}"))
    _replace_retry(p, p.with_name(f"{p.name}.1"))
    # 新建空当前文件：后续 append 写新代；目录刷盘防掉电丢 rename。
    with open(p, "a", encoding="utf-8") as fh:
        fh.flush()
        os.fsync(fh.fileno())
    try:
        dfd = os.open(p.parent, os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    except OSError:  # noqa: swallow（Windows 等无目录 fsync，rename 本身已生效）
        pass
    return True


def rotate_if_big(path: Path | str, *, limit: int | None = None,
                  keep: int | None = None,
                  already_locked: bool = False) -> bool:
    """文件超过上限就轮转，返回是否轮转。失败返回 False 不抛——
    轮转是卫生动作，失败不能拖垮写账/监督主流程（下一拍重试）。
    """
    p = Path(path)
    cap = max_bytes() if limit is None else int(limit)
    if cap <= 0:
        return False
    try:
        if p.stat().st_size < cap:
            return False
    except OSError:  # noqa: swallow（文件不存在=没什么可轮转）
        return False
    gens = keep_generations() if keep is None else max(0, int(keep))
    try:
        if already_locked:
            return _rotate_locked(p, gens)
        from agent_stack.ports import filelock as FILELOCK
        # Windows 不能 rename 自己 open 着的文件，锁 sidecar 不锁本体；
        # POSIX 锁本体与 obslog 写者同锁，串行口径不变。
        lock_path = (p.with_name(f"{p.name}.rotate.lock")
                     if os.name == "nt" else p)
        with open(lock_path, "a+", encoding="utf-8") as fh:
            FILELOCK.lock(fh)
            try:
                # 锁内复核：等锁期间别人可能已轮转，当前文件已变小。
                if p.stat().st_size < cap:
                    return False
                return _rotate_locked(p, gens)
            finally:
                FILELOCK.unlock(fh)
    except OSError:  # noqa: swallow（轮转失败下一拍重试，不抛给调用方）
        return False


__all__ = ["DEFAULT_KEEP", "DEFAULT_MAX_BYTES", "generations",
           "keep_generations", "max_bytes", "rotate_if_big"]
