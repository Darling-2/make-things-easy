"""session_guardrails —— 会话护栏接线（input 预筛 + output 密钥泄漏），
自 agents/session.py 拆出以守住单文件行数闸（≥1500 行必须拆）。

`session.py` 显式 re-export 这四个名字，保持 `agent_stack.agents.session.<name>`
的导入与 monkeypatch 面不变；`session_dispatch.py` 经 session 模块的延迟代理
调用同一实现，口径单一事实源。
"""
from __future__ import annotations

import os
from typing import Callable

# ── guardrails 接线（swarm 复用第二批）────────────────────────────
# 默认政策：output 密钥泄漏护栏**开**（确定性、低误报，tripwire 即
# 本轮判失败且输出脱敏后才落转录/回调用方）；input 注入预筛**只记录
# 不阻断**（启发式预筛，误杀正常任务的代价高于漏报，见
# agents/guardrails.py 定位）。环境变量 AGENT_STACK_GUARDRAILS 可调：
#   off            全部关（行为与接线前一致）
#   output         只开 output 护栏
#   input          只开 input 预筛记录
#   output,input   两者都开（默认）
# 写了不认识的词：日志警告并按默认处理——配置笔误不能悄悄关掉护栏。
# 覆盖两条路径：外部驱动（_run_via_driver）与 CLI/Hermes（_run_inner
# 在完整输出组装后、落转录/回调用方之前的收口点判定；CLI 无流式
# 分段，_execute 返回的即完整输出）。input 预筛两条路径同口径：
# prompt 定稿后、执行前只记录命中（日志 + 转录 meta），永不阻断。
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
