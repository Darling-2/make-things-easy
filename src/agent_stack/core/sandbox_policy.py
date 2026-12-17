"""sandbox_policy —— 沙箱策略的唯一判定：平台 + 配置 → 开 / 必须 / 关。

为什么要有它
------------
Quad 链在 `flow/quad_runner.py` 里要求"必须有 OS 隔离"，检查者在
`agents/checker.py` 里固定 `sandbox=True`。两处都把"Linux + bwrap"
写成了默认前提，于是系统在 Windows / macOS 上不是"能力弱"，而是
**根本起不了会话**。跨平台运行要求把"沙箱是一个可按平台降级的能力"
显式化，而不是散落在每个调用点各判一次。

策略来源：`config/runtime.json` 的 `"sandbox"`（字符串，或 `{"mode": ...}`）：

    "auto"（默认）  Linux → 必须隔离（fail-closed）；其他平台 → 显式降级
    "required"      任何平台都要求 bwrap，缺了就拒绝起会话
    "off"           明确关闭（自担风险，日志与转录里必须留痕）

降级不是静默的：调用方拿到 `reason` 要写日志，转录账本会把本次会话的
`sandbox` 记成 `off`。Linux 上的默认行为与引入本模块之前逐字节等价。
"""
from __future__ import annotations

import sys

_VALID = ("auto", "required", "off")


def _raw() -> str:
    """读配置里的 sandbox 值。坏档/缺键都当 auto（热路径，不能抛）。"""
    from agent_stack.core import execution as EXEC
    try:
        cfg = EXEC.config()
        value = cfg.get("sandbox")
        if isinstance(value, dict):
            value = value.get("mode")
        return str(value or "auto").strip().lower()
    except Exception:  # noqa: BLE001  # noqa: swallow（配置层坏了按出厂 auto：Linux 上仍 fail-closed）
        return "auto"


def mode() -> str:
    """当前策略名。非法值按 auto 处理，不抛。"""
    value = _raw()
    return value if value in _VALID else "auto"


def decision(platform: str | None = None) -> tuple[bool, bool, str]:
    """返回 `(是否启用沙箱, 是否缺了就拒绝, 原因)`。

    调用方的用法只有两种：
      · 把 enabled 传给会话（False = 不套 bwrap）；
      · 在 required 时调用 `runtime.sandbox.require_quad_sandbox()`，
        失败就拒绝起会话（fail-closed）。
    """
    plat = platform or sys.platform
    m = mode()
    if m == "required":
        return True, True, "required：任何平台都要求 OS 隔离"
    if m == "off":
        return False, False, "off：配置显式关闭沙箱（自担风险）"
    if plat.startswith("linux"):
        return True, True, "auto：Linux 默认要求 bwrap 隔离"
    return (False, False,
            f"auto：{plat} 没有 bwrap，显式降级为无沙箱（sandbox=off）")


__all__ = ["decision", "mode"]
