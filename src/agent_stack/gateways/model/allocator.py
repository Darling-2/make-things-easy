"""租约：同一时刻别让两个 agent 抢同一个模型的额度。

实现说明（诚实）
----------------
状态机仍然在 `scripts/model-allocator.py` 里——它有 pending/lease/health
三份状态和"background 让出链头"的策略，搬过来只会引入新的不一致。
所以这里**只提供接口**：读租约用文件（安全、快），写租约转调那个 CLI
（保持单一实现）。

这是有意的取舍：接口先统一，实现可以后搬。反过来的顺序（先搬实现再统一接口）
会让所有调用方在中间状态里同时踩两套逻辑。
"""

from __future__ import annotations

import json
import subprocess
import sys

from ... import config


def _cli() -> str:
    return str(config.STACK / "scripts" / "model-allocator.py")


def holders() -> list[dict]:
    """当前持有租约的 agent。只读，不会触发分配。"""
    out = []
    d = config.leases_dir()
    if not d.is_dir():
        return out
    for p in sorted(d.glob("*.json")):
        try:
            rec = json.loads(p.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001  # noqa: swallow（租约文件正被写或已损坏：这个 agent 本轮不算持有者，代价是它可能被重复分配一个模型）
            continue
        rec.setdefault("agent", p.stem)
        out.append(rec)
    return out


def lease(task_type: str = "auto", agent: str = "", priority: str = "agent",
          owner_pid: int = 0, timeout: int = 20) -> tuple[bool, str]:
    """申请租约。返回 (是否拿到, 说明)。"""
    if not agent:
        return False, "lease() 需要 agent 名"
    args = [sys.executable, _cli(), "alloc", task_type,
            "--agent", agent, "--priority", priority]
    if owner_pid:
        args += ["--owner-pid", str(owner_pid)]
    try:
        r = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
        return r.returncode == 0, ((r.stdout or "") + (r.stderr or "")).strip()[:200]
    except Exception as exc:  # noqa: BLE001
        return False, f"{type(exc).__name__}: {exc}"


def release(agent: str, timeout: int = 15) -> bool:
    if not agent:
        return False
    try:
        r = subprocess.run([sys.executable, _cli(), "release", agent],
                           capture_output=True, text=True, timeout=timeout)
        return r.returncode == 0
    except Exception:  # noqa: BLE001  # noqa: swallow（释放失败下一轮会过期回收）
        return False
