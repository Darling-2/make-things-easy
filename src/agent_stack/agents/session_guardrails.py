"""session_guardrails —— 会话护栏接线（input 预筛 + output 密钥泄漏），
自 agents/session.py 拆出以守住单文件行数闸（≥1500 行必须拆）。

`session.py` 显式 re-export 这四个名字，保持 `agent_stack.agents.session.<name>`
的导入与 monkeypatch 面不变；`session_dispatch.py` 经 session 模块的延迟代理
调用同一实现，口径单一事实源。
"""
from __future__ import annotations

import os
from typing import Callable

def _guardrail_modes(log: Callable[[str], None]) -> set[str]:
    raw = os.environ.get("AGENT_STACK_GUARDRAILS", "").strip().lower()
    if not raw:
        return {"output", "input"}
    if raw == "off":
        return set()
    modes = {s.strip() for s in raw.split(",") if s.strip()}
    unknown = modes - {"output", "input"}
    if unknown:
        log(f"  ! AGENT_STACK_GUARDRAILS 不认识 {sorted(unknown)}，"
            "按默认（output+input）处理")
        return {"output", "input"}
    return modes


def _input_prescreen(prompt: str, log: Callable[[str], None]) -> list[str]:
    """input 注入预筛：只记录命中理由，永不阻断。返回理由列表。"""
    from agent_stack.agents import guardrails as G
    verdict = G.run_guardrails(
        [G.prompt_injection_guardrail()],
        G.GuardrailContext(kind=G.INPUT, text=prompt))
    reasons = verdict.reasons()
    for r in reasons:
        log(f"  ! input 预筛命中（只记录不阻断）: {r}")
    return reasons


def _output_guardrail(out: str) -> list[str]:
    """output 密钥泄漏护栏：返回 tripwire 理由列表，空 = 放行。"""
    from agent_stack.agents import guardrails as G
    verdict = G.run_guardrails(
        [G.secret_leak_guardrail()],
        G.GuardrailContext(kind=G.OUTPUT, text=out))
    return verdict.reasons()


def _apply_output_guardrail(rc: int, out: str, error: str, *, role: str,
                            modes: set[str],
                            log: Callable[[str], None],
                            ) -> tuple[int, str, str, list[str]]:
    """两条路径共用的 output 护栏判定（口径单一事实源）。

    tripwire 时本轮判失败（原 rc=0 改 1，非零/负值保留）、输出脱敏、
    error 追加理由（不回显密钥）；干净输出或护栏关时逐字节不变。
    返回 `(rc, out, error, hits)`，hits 供调用方写 note/meta 留痕。
    """
    hits = _output_guardrail(out) if "output" in modes else []
    if not hits:
        return rc, out, error, hits
    from agent_stack.ports.obslog import redact
    out = redact(out or "")
    rc = rc or 1
    error = (f"{error}；" if error else "") + \
        "output 护栏 tripwire: " + "；".join(hits)
    log(f"  ! {role} output 护栏 tripwire，本轮判失败: {hits}")
    return rc, out, error, hits
