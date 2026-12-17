"""v3 角色槽位（B5a，规格 §5.9 role_caps）。

``concurrency.role_caps``（planner 4 / executor 8 / explorer 8，limits
面板）的 **v3 消费方**：unit_runner 派发会话前 acquire、会话结束 release。
WSR.run / SESS.run 是同步执行（会话生命周期 = 一次 acquire/release），
所以进程内计数就是真并发——turnaround.switch_role 的「先释放 explorer
再取 executor」在同步模型下自然成立（explorer 会话在切换前已结束），
B2 的诚实 TODO 至此兑现：取/放都在派发点，本模块就是那个点。

进程内注册表：agent-flow 是单推进器进程，跨进程并发由 capacity 闸管
（另一层），本模块只管「同一进程内同角色同时在飞会话数」。caps 读
limits 面板实时值（get_nested，字典型旋钮不走 _floor）——面板改了下一
轮派发生效。满槽 = acquire False，派发点据此 STAY 等下一 tick（不阻塞
不排队，留事件观测）。
"""
from __future__ import annotations

import threading

_HELD: dict[str, int] = {}
_LOCK = threading.Lock()

_ROLE_SEGMENT_FAILCLOSED = 1  # 坏 cap 读数时按 1 处理：宁可慢行不可超发


def cap_of(role: str) -> int:
    """角色并发上限（面板实时）。读数坏/缺 → 1（fail-closed 慢行）。"""
    try:
        from agent_stack.limits import get_nested
        caps = get_nested("concurrency.role_caps") or {}
        v = int(caps.get(str(role), _ROLE_SEGMENT_FAILCLOSED))
        return v if v >= 1 else _ROLE_SEGMENT_FAILCLOSED
    except Exception:  # noqa: BLE001  # noqa: swallow（面板坏回退 1：槽位是安全闸，坏读数宁紧勿松）
        return _ROLE_SEGMENT_FAILCLOSED


def held(role: str) -> int:
    """当前在飞会话数（观测用）。"""
    with _LOCK:
        return _HELD.get(str(role), 0)


def acquire(role: str) -> bool:
    """拿一个角色槽。满 → False。"""
    r = str(role)
    with _LOCK:
        cur = _HELD.get(r, 0)
        if cur >= cap_of(r):
            return False
        _HELD[r] = cur + 1
        return True


def release(role: str) -> None:
    """还槽。多还无害（下限 0）——会话异常路径不因账目卡死推进器。"""
    r = str(role)
    with _LOCK:
        _HELD[r] = max(0, _HELD.get(r, 0) - 1)


def reset() -> None:
    """清账（测试专用）。"""
    with _LOCK:
        _HELD.clear()
