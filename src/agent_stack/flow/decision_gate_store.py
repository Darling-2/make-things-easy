"""decision gate 账本存储原语：段路径/锁/跨段读/删段。

从 decision_gate.py 拆出（2026-12-30 结构收敛，1606 行回 1500
内）：只放不依赖 DecisionGate 状态机的段 IO——状态转移
（_mutate/轮转墓碑/创建）仍在 decision_gate.py，本模块被其
单向导入，不成环。语义见 decision_gate 模块头「账本」一节：
读持共享锁、写持独占锁，段读不出来抛错由调用方 fail-closed。
"""

from __future__ import annotations

import json
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from agent_stack.gateways.external import ledger_rotation as ROT
from agent_stack.ports import filelock as FILELOCK
from agent_stack.runtime.paths import life_dir


GATES_FILE = "decision-gates.jsonl"


def _fmt(now: datetime | None) -> str:
    return (now or datetime.now()).strftime("%Y-%m-%d %H:%M:%S")


def _gates_path(life: Path | None) -> Path:
    return (Path(life) if life else life_dir()) / GATES_FILE


@contextmanager
def _locked(life: Path | None, *, exclusive: bool):
    """账本临界区：与 ports.state.update_lines 同一把 .lock 文件。

    写（创建/改行/轮转改名/删段）持独占锁，读持共享锁——轮转
    改名与跨段读不交错，读不到「现役段刚被改名、新段还没写」
    的中间态。Windows 无共享锁退化独占（ports.filelock 口径）。
    """
    path = _gates_path(life)
    lock = path.with_suffix(path.suffix + ".lock")
    lock.parent.mkdir(parents=True, exist_ok=True)
    with lock.open("a+") as lf:
        FILELOCK.lock(lf, exclusive=exclusive)
        try:
            yield
        finally:
            FILELOCK.unlock(lf)


def _segment_rows(segment: Path) -> list:
    """一段的全部解析行（坏行跳过，同 ports.state.read_lines 口径）。

    段读不出来抛 OSError：调用方 fail-closed，不拿读到的部分
    冒充全量（pending 漏读 = 阻塞谓词误放行）。
    """
    rows = []
    for line in segment.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError:  # noqa: swallow（坏行跳过，不因一行丢整段）
            continue
    return rows


def _read_segments(life: Path | None) -> list[tuple[Path, list]]:
    """全部保留段（归档旧→新 + 现役在最后）及各段解析行。

    调用方须持锁（读共享/写独占）。现役段不存在但有归档段
    （轮转后新段还没写）照常读归档，不冒充账本为空。
    """
    path = _gates_path(life)
    segments = ROT.ledger_segments(path)
    return [(seg, _segment_rows(seg)) for seg in segments]


def _latest_rows(segments: list[tuple[Path, list]]) -> list[dict]:
    """跨段 gate 行：同 gate_id 最新段胜出，顺序按首次出现。

    墓碑行在现役段、原 pending 行可能还在删段失败的归档段里，
    最新段口径保证过期不复活。
    """
    order: list[str] = []
    latest: dict[str, dict] = {}
    for _seg, rows in segments:
        for r in rows:
            if isinstance(r, dict) and r.get("gate_id"):
                gid = str(r["gate_id"])
                if gid not in latest:
                    order.append(gid)
                latest[gid] = r
    return [latest[gid] for gid in order]


def _has_segments(life: Path | None) -> bool:
    path = _gates_path(life)
    return path.exists() or bool(ROT.archive_segments(path))


def _rows(life: Path | None) -> list[dict]:
    if not _has_segments(life):
        return []   # 空账本读面不落 lock 文件（只读纪律）
    with _locked(life, exclusive=False):
        return _latest_rows(_read_segments(life))


def _active_segment_rows(path, segments) -> list:
    for seg, rows in segments:
        if seg == path:
            return list(rows)
    return []


def _delete_excess_segments(excess: list, rotation: dict) -> None:
    for seg in excess:
        try:
            seg.unlink()
            rotation["pruned"] += 1
        except OSError as exc:  # noqa: swallow（墓碑已落盘胜出，删段失败明说）
            rotation["rotation_error"] = (
                (rotation["rotation_error"] + "；")
                if rotation["rotation_error"] else "") \
                + f"旧段 {seg.name} 删除失败：{exc}"

