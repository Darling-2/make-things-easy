"""控制面经由壳调用本机 CLI agent：planner JSON 决策 + checker 闸门判定。

为什么需要这一层
----------------
Quad 控制面里有两类调用原本直连模型网关（``gateways.model.complete_json``，
需要 API key）：``ctx.llm``（C1/C4 planner 的 JSON 决策、holdout 生成）与
``ctx.checker``（C1/C2/E1/C3/C4/F1 闸门判定）。壳（``agents/shell.py``）只被
会话层（explorer/executor/assembler 等）用到。于是只配了本机 CLI agent
（mcode/claude/…，自带账号供给、没有模型网关密钥）时，角色会话能跑，
但每一步规划/闸门都会因"没有可用模型候选"判 infra，流程走不完。

这一层在**壳把这个角色解析为本机 CLI manifest agent**（manifest 带
``argv_template`` 且非 ``native``）时，把这两类调用也改走同一条壳会话：
控制面新起一个隔离会话（空临时 cwd、无续会话、不拼角色说明书），把
提示词交给 CLI agent，从输出里解析 JSON。没有这样配置时逐参数转回原
网关调用——对既有部署（默认 Hermes / 模型网关）零行为变化。

判断与生产的分离没有被破坏：checker 仍由控制面调用、是独立的新会话
（不共享生产者上下文、cwd 为空临时目录），只是执行者从"模型网关一次
补全"换成"壳里的 CLI agent 会话"。

单家族说明：这些调用与生产者同一 CLI agent family 时，
``flow/quad_runner._available_model_families`` 只返回该 family，
``_check`` 走既有单家族降级（``family_degraded`` + 阈值 0.75），不伪装跨家族。
"""
from __future__ import annotations

import os
import tempfile

_JSON_SYS = "只输出 JSON 对象，不要任何其他内容。"
_JSON_RETRY = ("上一次的输出不是合法 JSON。现在只输出一个 JSON 对象，"
               "第一个字符必须是 {，最后一个必须是 }，不要解释，不要改文件。")
# 第 3+ 次重问：真机实测（2026-12-27 e2e-smoke）copilot 这类 thinking CLI 偶发
# 整段输出成散文思考、连一个 `{` 都没有（rc=0，35–138s）。只重问 1 次时两轮都
# 落空就计 checker infra、空烧轮次并累积 infra_streak；第 3 次把"只能输出 JSON、
# 不要思考过程"压到最短，给它一次明确的格式纠偏机会。
_JSON_RETRY_FINAL = ("你上一条回复里没有任何 JSON。请只输出一个 JSON 对象："
                     "从 { 开始到 } 结束，不要 markdown 代码块，不要思考过程，"
                     "不要任何解释文字。")
_JSON_MAX_ATTEMPTS = 3
# CLI agent（thinking 模型）单次调用含启动+推理，真机实测同一 checker 材料
# 在 64–150 秒间波动；模型网关口径的 150/180 秒超时对 CLI 太短，会偶发
# rc=124 被记成 checker infra。用 env 可调的下限兜底，不影响未走壳的原路径。
_CLI_TIMEOUT_DEFAULT = 420


def _cli_timeout(timeout: int) -> int:
    """本机 CLI 调用的有效超时：调用方给的值与 CLI 下限取较大者。"""
    raw = str(os.environ.get("AGENT_STACK_SHELL_CLI_TIMEOUT", "") or "").strip()
    try:
        floor = int(raw) if raw else _CLI_TIMEOUT_DEFAULT
    except ValueError:  # noqa: swallow（坏 env 回落默认下限）
        floor = _CLI_TIMEOUT_DEFAULT
    return max(int(timeout or 0), max(0, floor))


def local_cli(role: str) -> tuple[bool, dict]:
    """壳是否把 ``role`` 交给本机 CLI manifest agent；是则返回其 manifest。"""
    try:
        from agent_stack.agents import shell as SHELL
        decision = SHELL.resolve(role)
    except Exception:  # noqa: BLE001  # noqa: swallow（配置坏按"不是本机 CLI"处理，原路径照走）
        return False, {}
    if getattr(decision, "kind", "") != "cli":
        return False, {}
    manifest = dict((getattr(decision, "meta", None) or {}).get("manifest") or {})
    if not manifest.get("argv_template") or manifest.get("native"):
        return False, {}
    return True, manifest


def model_id(role: str) -> str:
    """壳 CLI agent 的占位模型标识（只用于家族/生产者记账，不是实际模型名）。

    family 缺失时退回 agent 名，避免空 family 被算成"家族未知"而跳过降级。
    """
    ok, manifest = local_cli(role)
    if not ok:
        return ""
    fam = str(manifest.get("family") or manifest.get("name") or "").strip()
    return f"{fam}/cli" if fam else ""


def _run_json(role: str, prompt: str, *, timeout: int) -> tuple[dict | None, str, dict]:
    """在隔离临时目录里起一次壳会话，取它输出里的第一个 JSON 对象。

    返回 (data, why, meta)。rc≠0 → 立刻返回失败原因；输出不是 JSON →
    带提醒重问（与 LLM.complete_json 的"格式不对原地重试"同口径，最多
    ``_JSON_MAX_ATTEMPTS`` 次：原样 → 通用格式提醒 → 最短 JSON-only 纠偏）。
    """
    import json as _json

    from agent_stack.agents import session as SESSION
    from agent_stack.core.jsonx import find_json_object

    text = prompt
    why = ""
    for attempt in range(_JSON_MAX_ATTEMPTS):
        if attempt == 1:
            text = prompt + "\n\n" + _JSON_RETRY
        elif attempt >= 2:
            text = prompt + "\n\n" + _JSON_RETRY_FINAL
        with tempfile.TemporaryDirectory(prefix="agent-stack-shell-") as td:
            res = SESSION.run(role, text, td, timeout=int(timeout or 180),
                              fresh=True, role_prompt=False)
        if res.rc != 0:
            tail = " ".join(str(res.error or res.out or "").split())[:300]
            return None, f"壳 {role} 会话失败 rc={res.rc}: {tail}", {}
        raw = find_json_object(str(res.out or ""))
        if raw:
            try:
                data = _json.loads(raw)
            except Exception:  # noqa: swallow（抠出来但不是合法 JSON：按格式失败重试）
                data = None
            if isinstance(data, dict):
                return data, "", {
                    "model": str(res.model or ""),
                    "session_id": str(res.session_id or ""),
                }
        why = (f"壳 {role} CLI agent 没输出可解析的 JSON："
               + " ".join(str(res.out or "").split())[-200:])
    return None, why, {}


def llm_complete(prompt: str, *, kind: str = "chat", agent: str = "",
                 timeout: int = 180, **kw) -> dict:
    """``ctx.llm`` 的壳感知版本。签名/返回与 ``LLM.complete_json`` 同口径。"""
    role = str(agent or "planner")
    ok, _manifest = local_cli(role)
    if not ok:
        from agent_stack.gateways import model as LLM
        return LLM.complete_json(prompt, kind=kind, agent=agent,
                                 timeout=timeout, **kw)
    system = str(kw.get("system") or "").strip() or _JSON_SYS
    timeout = _cli_timeout(timeout)
    data, why, _meta = _run_json(role, f"{system}\n\n{prompt}", timeout=timeout)
    if data is None:
        # 最后兜底（不假绿）：CLI 连续 _JSON_MAX_ATTEMPTS 次只吐散文/非 JSON →
        # 同一请求改走非 CLI 的模型网关（未配本机 CLI 时本来就走这条），并在
        # 结果里明说走过兜底与 CLI 失败原因——不把失败伪装成成功，也不空烧轮次。
        from agent_stack.gateways import model as LLM
        res = LLM.complete_json(prompt, kind=kind, agent=agent,
                                timeout=timeout, **kw)
        if isinstance(res, dict):
            res = dict(res)
            res["shell_cli_fallback"] = {
                "role": role, "error": why or "壳 CLI agent 没给出 JSON"}
        return res
    return data


def _cli_checker_family_conflict(manifest: dict, producer_model: str,
                                 kw: dict):
    """CLI checker 不满足独立性要求时返回 (冲突原因参数, 冲突布尔)。

    仅在调用方显式 require_independent 时检查：同家族/被排除家族/家族不明/
    调用方要求避开某家族，都算冲突。返回 `(fam, producer_fam, excluded,
    conflict)`。
    """
    fam = str(manifest.get("family") or manifest.get("name") or "").strip()
    excluded = {x.strip() for x in str(
        kw.get("exclude_family_extra") or "").split(",") if x.strip()}
    producer_fam = str(producer_model or "").split("/")[0].strip()
    conflict = (bool(kw.get("avoid_family")) or not fam
                or fam in excluded
                or (producer_fam and fam == producer_fam))
    return fam, producer_fam, excluded, conflict


def _shell_cli_refused(fam: str, producer_fam: str,
                       excluded: set) -> dict:
    """独立性不满足时的 fail-closed infra 判定。"""
    return {
        "verdict": "error", "infra": True,
        "reasons": [
            "本机 CLI checker 无法满足 require_independent："
            f"checker_family={fam or '未知'}，"
            f"producer_family={producer_fam or '未知'}，"
            f"excluded={','.join(sorted(excluded)) or '无'}；"
            "独立家族不可用，fail-closed 判 infra"],
        "auditor_route": "shell-cli-refused"}


def _gate_judge_via_gateway(material: str, *, gate: str,
                            producer_model: str, evidence: str, goal: str,
                            history, memory, arbitration, timeout: int,
                            kw: dict, cli_error: str = "") -> dict:
    """CLI checker 失败后走网关 GATE.judge 兜底，并留下兜底标记。"""
    from agent_stack.ops import checker as GATE
    out = GATE.judge(material, gate=gate, producer_model=producer_model,
                     evidence=evidence, goal=goal, history=history,
                     memory=memory, arbitration=arbitration,
                     timeout=timeout, **kw)
    if isinstance(out, dict):
        out = dict(out)
        out["auditor_route"] = "shell-cli-fallback-gateway"
        out["shell_cli_error"] = cli_error or "壳 checker 会话没给出 JSON 判定"
    return out


def gate_judge(material: str, *, gate: str = "execute", producer_model: str = "",
               evidence: str = "", goal: str = "", history=None, memory=None,
               arbitration=None, timeout: int = 150, **kw) -> dict:
    """``ctx.checker`` 的壳感知版本。返回 ``ops.checker.normalize`` 形状。

    未配置本机 CLI checker 时原样转给 ``ops.checker.judge``（含全部 kwargs）。
    """
    from agent_stack.ops import checker as GATE

    ok, manifest = local_cli("checker")
    if not ok:
        return GATE.judge(material, gate=gate, producer_model=producer_model,
                          evidence=evidence, goal=goal, history=history,
                          memory=memory, arbitration=arbitration,
                          timeout=timeout, **kw)
    # CLI 路径不能静默吞掉独立性参数：调用方明确要求 require_independent
    # 时，本机 CLI checker 若与生产者同家族/在被排除家族内/家族不明，
    # fail-closed 判 infra，不伪装成独立裁判（网关路径由 GATE.judge 自己
    # 校验 avoid_family/exclude_family_extra）。
    if bool(kw.get("require_independent")):
        fam, producer_fam, excluded, conflict = \
            _cli_checker_family_conflict(manifest, producer_model, kw)
        if conflict:
            return _shell_cli_refused(fam, producer_fam, excluded)

    prompt = GATE.GATE_SYS + "\n\n" + GATE.gate_prompt(
        material, gate=gate, goal=goal, evidence=evidence,
        history=history, memory=memory, arbitration=arbitration)
    data, why, meta = _run_json("checker", prompt, timeout=_cli_timeout(timeout))
    if data is None:
        # 最后兜底（不假绿）：CLI checker 三次重问仍散文非 JSON → 换回非 CLI 的
        # 网关 checker 再判一次（与未配本机 CLI 时同一条 GATE.judge 路径，仍是
        # 控制面独立判，不是把散文当 accept）。结果里留下兜底标记与 CLI 失败
        # 原因；连网关也判不了时由 GATE.judge 自己给 error/infra，绝不假绿。
        return _gate_judge_via_gateway(
            material, gate=gate, producer_model=producer_model,
            evidence=evidence, goal=goal, history=history, memory=memory,
            arbitration=arbitration, timeout=timeout, kw=kw, cli_error=why)
    out = GATE.normalize(
        data, producer_model=producer_model,
        auditor=str(meta.get("model") or model_id("checker") or ""),
        evidence=evidence, gate=gate)
    out["auditor_route"] = "shell-cli"
    return out


__all__ = ["local_cli", "model_id", "llm_complete", "gate_judge"]