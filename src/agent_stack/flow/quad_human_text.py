"""人工指令 / 治理硬约束的可见面与拼装（F1 从 quad_runner 小步拆出的子域 2）。

从 flow/quad_runner.py 原样搬出（逐字未改逻辑）：
  `_HUMAN_SCOPE_SURFACES` / `_HUMAN_BLOCKS_MAX` / `_HUMAN_BLOCK_CHARS` /
  `_HUMAN_TEXT_CHARS` / `_human_key_scope` / `_human_scopes_for_surface` /
  `_human_text` / `_governance_text`
——回答「哪条人工意见/治理约束该出现在哪个面的 prompt 里、超长怎么截」。

`quad_runner.py` 文件头 re-export 这些名字（`QR._human_text(...)` 等既有引用面不变）。
依赖方向：flow(6) → flow（quad_verify_view._cap）/ contracts（仅注解，未来注解不求值）。
"""

from __future__ import annotations

from agent_stack.flow.quad_verify_view import _cap


#: 人工意见 scope → 能看到它的面（surface）。topic 是全 Topic 常驻约束，
#: 每个面都可见；plan 只给规划者（Micro/Macro Planner）；assembly/final
#: 给汇总者与终审（与经典流"final 打回汇总者"同口径：终审只看不改，
#: 真正消费意见的生产者是汇总者）。
_HUMAN_SCOPE_SURFACES = {
    "topic": frozenset({"task", "plan", "execute", "assembly", "final"}),
    "plan": frozenset({"plan"}),
    "assembly": frozenset({"assembly", "final"}),
    "final": frozenset({"assembly", "final"}),
}
#: 每次注入的上限：最多 8 条、单条 800 字、总长 2400 字；超限时保留
#: 最近的意见（人刚说的一句优先级最高）。防止台账越积越长把 prompt 撑爆。
_HUMAN_BLOCKS_MAX = 8
_HUMAN_BLOCK_CHARS = 800
_HUMAN_TEXT_CHARS = 2400


def _human_key_scope(key: str) -> str:
    """`human:<scope>:<id>` → scope；旧格式 `human:<id>` 无 scope 段按 topic。"""
    parts = str(key or "").split(":")
    if len(parts) >= 3 and parts[0] == "human":
        scope = parts[1].strip().lower()
        if scope in _HUMAN_SCOPE_SURFACES:
            return scope
    return "topic"


def _human_scopes_for_surface(surface: str) -> set[str]:
    """哪个面通过后该回执哪些 scope（不含全 Topic 常驻的 topic）。"""
    return {scope for scope, surfaces in _HUMAN_SCOPE_SURFACES.items()
            if surface in surfaces and scope != "topic"}


def _human_text(ctx: QuadContext, surface: str = "") -> str:
    """人工指令：Topic 台账 + 原生 resume 带进来的重规划 steer。

    前者是 `apply_pending_human` 存的 `human:<scope>:<id>` 槽；后者在
    `quad_intervention._resume` 走 discard 重规划时写入根 Unit 的
    `inherit_context["human_interventions"]`，子 Unit/汇总/终审的
    inherit_context 里没有拷贝，所以这里从根统一取。
    `surface` 非空时按 scope 过滤，只给该面该看的意见；空 = 全部
    （审计/测试用）。超限时保留最近的条目，不让 prompt 无限膨胀。
    """
    fb = ctx.topics.load(ctx.topic).human_feedback or {}
    parts: list[str] = []
    for k, v in fb.items():
        key = str(k)
        if not key.startswith("human:") or not str(v).strip():
            continue
        if surface and surface not in _HUMAN_SCOPE_SURFACES.get(
                _human_key_scope(key), ()):
            continue
        parts.append(str(v))
    try:
        root = ctx.store.load(ctx.root_id)
        history = list((root.inherit_context or {}).get("human_interventions") or [])
    except Exception:  # noqa: BLE001  # noqa: swallow（根上下文读不到：仍返回台账里已有的人工指令）
        history = []
    for item in history[-8:]:
        if not isinstance(item, dict):
            continue
        text = str(item.get("instruction") or "").strip()
        if not text:
            continue
        who = str(item.get("who") or "human")
        rid = str(item.get("request_id") or "")
        tag = f"{who}，{rid}" if rid else who
        parts.append(f"人工重规划指令（{tag}）：{text[:500]}")
    kept: list[str] = []
    used = 0
    for block in reversed(parts[-_HUMAN_BLOCKS_MAX:]):
        piece = (block if len(block) <= _HUMAN_BLOCK_CHARS
                 else block[:_HUMAN_BLOCK_CHARS] + "…")
        if kept and used + len(piece) > _HUMAN_TEXT_CHARS:
            break
        kept.append(piece)
        used += len(piece)
    return "\n".join(reversed(kept))


def _governance_text(u: QuadUnit, limit: int = 1600) -> str:
    """Topic Manager 注入的治理硬约束：独立高亮区块，不埋在原始 JSON 里。"""
    rows = list((u.inherit_context or {}).get("governance_directives") or [])
    if not rows:
        return ""
    lines = ["【治理硬约束 · Topic Manager 注入（最高优先级，必须遵守）】"]
    for row in rows[-8:]:
        if not isinstance(row, dict):
            continue
        text = str(row.get("instruction") or "").strip()
        if not text:
            continue
        who = str(row.get("who") or "topic-manager")
        rid = str(row.get("request_id") or "")
        tag = f"{who}，{rid}" if rid else who
        lines.append(f"- （{tag}）{text[:500]}")
    if len(lines) == 1:
        return ""
    return _cap("\n".join(lines), limit)
