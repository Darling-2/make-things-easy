"""sandbox_policy —— 沙箱策略的唯一判定：平台 + 配置 → 开 / 必须 / 关。

为什么要有它
------------
Quad 链在 `flow/quad_runner.py` 里要求"必须有 OS 隔离"，检查者在
`agents/checker.py` 里固定 `sandbox=True`。历史上只有 Linux+bwrap 是
真隔离，于是 macOS/Windows 的 auto 被显式判成 off（"没有 bwrap 就裸跑"）。
跨平台改造后三平台都有**原生**后端：

    Linux   → bubblewrap（``runtime/sandbox.py`` 的 bwrap 实现）
    macOS   → Seatbelt / sandbox-exec（``runtime/sandbox_seatbelt.py``）
    Windows → AppContainer + Job Object（``runtime/sandbox_windows.py``，
              由 S2 提供，延迟导入）

策略来源：`config/runtime.json` 的 `"sandbox"`（字符串，或 `{"mode": ...}`）：

    "auto"（默认）  三平台都要求原生 OS 沙箱；后端不可用 / profile 建不
                    起来时，调用方 `require_quad_sandbox()` 抛
                    `SandboxUnavailable`，会话 fail-closed 拒绝，**不返回
                    off、不静默裸跑**。
    "required"      任何平台都要求 OS 隔离，缺了就拒绝起会话（语义不变）。
    "off"           显式关闭（自担风险，日志与转录里必须留痕）。

未知平台（非 linux/darwin/win32）按 fail-closed 处理：auto 也返回
"要求沙箱"，由后端 probe 拒绝，而不是当成"无沙箱降级"。

降级不是静默的：调用方拿到 `reason` 要写日志，转录账本会把本次会话的
`sandbox` 记成 `off`（仅在显式 `off` 或后端明确的只读/降级分支）。
"""
from __future__ import annotations

import sys

_VALID = ("auto", "required", "off")

#: 已接入原生沙箱后端的平台。
_NATIVE_PLATFORMS = ("linux", "darwin", "win32")


def _raw() -> str:
    """读配置里的 sandbox 值。坏档/缺键都当 auto（热路径，不能抛）。"""
    from agent_stack.core import execution as EXEC
    try:
        cfg = EXEC.config()
        value = cfg.get("sandbox")
        if isinstance(value, dict):
            value = value.get("mode")
        return str(value or "auto").strip().lower()
    except Exception:  # noqa: BLE001  # noqa: swallow（配置层坏了按出厂 auto：fail-closed）
        return "auto"


def mode() -> str:
    """当前策略名。非法值按 auto 处理，不抛。"""
    value = _raw()
    return value if value in _VALID else "auto"


def decision(platform: str | None = None) -> tuple[bool, bool, str]:
    """返回 `(是否启用沙箱, 是否缺了就拒绝, 原因)`。

    调用方的用法只有两种：
      · 把 enabled 传给会话（False = 不套沙箱）；
      · 在 required/auto 且后端不可用时调用
        `runtime.sandbox.require_quad_sandbox()`，失败就拒绝起会话
        （fail-closed）。

    注意：auto 现在在三平台都返回 `required=True`。是否真能起沙箱由
    后端 `probe()` / `require_quad_sandbox()` 决定；策略层不替后端
    假装可用。
    """
    plat = platform or sys.platform
    m = mode()
    if m == "required":
        return True, True, "required：任何平台都要求 OS 隔离"
    if m == "off":
        return False, False, "off：配置显式关闭沙箱（自担风险）"
    # auto：已知三平台都要求各自的原生沙箱；未知平台同样 fail-closed。
    if plat.startswith("linux"):
        backend = "bwrap"
    elif plat == "darwin":
        backend = "macOS Seatbelt"
    elif plat == "win32":
        backend = "Windows AppContainer"
    else:
        backend = "未知平台无原生后端"
    if plat in _NATIVE_PLATFORMS or plat.startswith("linux"):
        return (True, True,
                f"auto：{plat} 要求原生 OS 沙箱（{backend}），"
                "不可用即拒绝（不降级为 off）")
    return (True, True,
            f"auto：未知平台 {plat} 无沙箱后端，fail-closed 要求隔离")


__all__ = ["decision", "mode"]
