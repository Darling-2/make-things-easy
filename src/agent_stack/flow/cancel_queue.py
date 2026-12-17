"""cancel-subtree 持久队列（B4-r2，规格 R12+R13）：CLI 只追加，单推进器消费。

B0a 实锤：取消整层缺失——无持久队列、无 per-target 取消、在飞收不到信号。
本模块补最小闭环：

- 请求 = 根 topic 黑板根 ``cancel-requests.jsonl``（append-only；单次 write
  原子追加；读取按 request_id 取最后一条状态、尾撕裂/坏行跳过）。
- 消费 = ``unit_runner.step`` 顶部（先于预算与控制态检查——**paused 的根也
  必须能消费取消**，控制面动作不依赖业务相位）。逐条「先落 verdict 再执行」：
  pending → accepted（落盘）→ 停止子树 → done（落盘）。任何一步崩溃，下一
  tick 从已落盘状态续做，动作全部幂等（重复 pause 无副作用）。
- 停止语义 = 安全停止：``paused_by=PausedBy.MANUAL``——人按下的停止不会
  自动醒（冷却集不含 manual），恢复只有显式 resume 一个入口（人取消是人的
  决定，解除也只归人）。在飞会话自然安全点结束（信号面归 B5）。

写者规则：CLI 只追加 pending，不发信号、不删 worktree、不获取编排锁；
状态推进只由单推进器（step 消费）写。
"""
from __future__ import annotations

import json
import uuid
from pathlib import Path

from agent_stack.contracts import PausedBy, TopicPhase
from agent_stack.store.topic import now as _now

QUEUE = "cancel-requests.jsonl"
CANCEL_EVENT = "unit.cancel.stopped"
_NOOP_PHASES = {TopicPhase.CLOSED.value, TopicPhase.FAILED.value,
                TopicPhase.QUARANTINED.value, TopicPhase.LEGACY.value}


def _read_rows(root: Path) -> list[dict]:
    """读队列：按 request_id 取最后一条状态（append-only 账本语义）。"""
    p = Path(root) / QUEUE
    if not p.is_file():
        return []
    latest: dict[str, dict] = {}
    for ln in p.read_text(encoding="utf-8", errors="replace").splitlines():
        ln = ln.strip()
        if not ln:
            continue
        try:
            row = json.loads(ln)
        except ValueError:  # noqa: swallow（尾撕裂/坏行：账本容忍尾部不完整行；坏行跳过不影响其余行，原样留盘供审计）
            continue
        if isinstance(row, dict) and row.get("request_id"):
            latest[str(row["request_id"])] = row
    return list(latest.values())


def _append(root: Path, row: dict) -> None:
    p = Path(root) / QUEUE
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("a", encoding="utf-8") as f:
        f.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")


def _verdict(req: dict, status: str, verdict: str) -> dict:
    return {"request_id": req.get("request_id"),
            "target_unit_id": req.get("target_unit_id"),
            "status": status, "verdict": str(verdict)[:160],
            "verdict_at": _now()}


def submit(root: Path, target_unit_id: str, reason: str = "",
           by: str = "") -> dict:
    """CLI 入口：只追加 pending。同目标已有 pending 请求 → 去重返回现状
    （幂等：重复点取消不重复排队）。"""
    for r in _read_rows(root):
        if str(r.get("target_unit_id") or "") == str(target_unit_id) \
                and str(r.get("status")) == "pending":
            return {"request_id": str(r["request_id"]), "deduped": True}
    req_id = uuid.uuid4().hex[:12]
    _append(root, {"request_id": req_id,
                   "target_unit_id": str(target_unit_id),
                   "requested_by": str(by or "cli"),
                   "reason": str(reason or "")[:200],
                   "status": "pending"})
    return {"request_id": req_id, "deduped": False}


def resolve_target(store, unit_id: str) -> str | None:
    """unit_id → 所属 topic 名（topic 自身或其任一 workstream 命中皆可）。"""
    target = str(unit_id or "").strip()
    if not target:
        return None
    for t in store.list():
        try:
            if str(getattr(t, "unit_id", "") or "") == target:
                return t.name
            for w in store.load_workstreams(t.name):
                if str(getattr(w, "unit_id", "") or "") == target:
                    return t.name
            if getattr(t, "engine_version", "") == "quad_step_v1":
                from agent_stack.store.quad import QuadStore
                if any(str(u.unit_id) == target
                       for u in QuadStore(store, t.name).list()):
                    return t.name
        except Exception:  # noqa: BLE001  # noqa: swallow（坏账本跳过：取消路由不该被一个坏 meta 卡死，其余 topic 继续找）
            continue
    return None


def resolve_root(store, owner: str) -> str:
    """沿 children 反链上溯到根容器（队列只挂根黑板）。"""
    parents: dict[str, str] = {}
    for t in store.list():
        for c in (t.children or []):
            parents[str(c)] = t.name
    root, seen = owner, set()
    while root in parents and root not in seen:
        seen.add(root)
        root = parents[root]
    return root


def _stop_subtree(store, target: str, req: dict) -> int:
    """目标子树安全停止：transition 到 PAUSED（已 paused 的跳过 CAS 只留痕），
    活跃 workstream 置 paused。幂等：重复调用无副作用。"""
    n = 0
    stack = [target]
    stamp = _now()
    while stack:
        name = str(stack.pop())
        if not store.exists(name):
            continue
        t = store.load(name)
        if t.phase not in {TopicPhase.PAUSED.value, *_NOOP_PHASES}:
            try:
                store.transition_topic(name, t.phase, TopicPhase.PAUSED.value,
                                       paused_by=PausedBy.MANUAL.value,
                                       paused_at_phase=t.phase,
                                       paused_at=stamp)
                n += 1
            except Exception:  # noqa: BLE001  # noqa: swallow（CAS 冲突：下轮 tick 重放续做，本轮不丢整树停止）
                continue
        store.append_event(name, {"event": CANCEL_EVENT,
                                  "request_id": str(req.get("request_id") or ""),
                                  "reason": str(req.get("reason") or "")[:120]})
        for ws in store.load_workstreams(name):
            if str(getattr(ws, "control_state", "") or "") == "active":
                store.update_workstream(name, ws.id, control_state="paused")
        stack.extend(str(c) for c in (t.children or []))
    return n


def consume_quad(ctx) -> int:
    """Quad 根取消队列：最小安全语义=整根 Topic 暂停，Unit 账本不改相位。"""
    store, topic = ctx.topics, ctx.topic
    root = store.dir(topic) / "blackboard"
    pending = 0
    for req in _read_rows(root):
        status = str(req.get("status") or "pending")
        if status in ("done", "rejected"):
            continue
        pending += 1
        target_id = str(req.get("target_unit_id") or "")
        target = resolve_target(store, target_id)
        if target != topic:
            if status == "pending":
                _append(root, _verdict(req, "rejected", "target_not_found"))
            continue
        from agent_stack.store.quad import QuadStore
        try:
            unit = QuadStore(store, topic).load(target_id)
        except KeyError:
            unit = None
        if unit is not None and unit.terminal:
            _append(root, _verdict(req, "done", "no-op：Unit 已终态"))
            continue
        if status == "pending":
            _append(root, _verdict(req, "accepted", ""))
        t = store.load(topic)
        if t.phase not in {TopicPhase.PAUSED.value, *_NOOP_PHASES}:
            store.transition_topic(topic, t.phase, TopicPhase.PAUSED.value,
                                   paused_by=PausedBy.MANUAL.value,
                                   paused_at_phase=t.phase)
        store.append_event(topic, {"event": CANCEL_EVENT,
                                   "request_id": str(req.get("request_id") or ""),
                                   "target": target_id,
                                   "reason": str(req.get("reason") or "")[:120]})
        _append(root, _verdict(req, "done", f"paused {topic}"))
    return pending


def consume(ctx) -> int:
    """单推进器消费本容器黑板根队列；返回检视的未决请求数。

    先落 verdict 再执行；``accepted`` 无 ``done`` = 动作未完成，重放续做。
    """
    store, unit = ctx.store, ctx.unit
    root = Path(ctx.bb.root)
    n = 0
    for req in _read_rows(root):
        st = str(req.get("status") or "pending")
        if st in ("done", "rejected"):
            continue
        n += 1
        target = resolve_target(store, str(req.get("target_unit_id") or ""))
        if target is None:
            if st == "pending":
                _append(root, _verdict(req, "rejected", "target_not_found"))
                store.append_event(unit, {
                    "event": "cancel.rejected",
                    "request_id": str(req.get("request_id") or ""),
                    "target": str(req.get("target_unit_id") or "")[:40]})
            continue
        t = store.load(target)
        if t.phase in _NOOP_PHASES:
            _append(root, _verdict(req, "done",
                                   f"no-op：目标已 {t.phase}"))
            store.append_event(unit, {
                "event": "cancel.noop",
                "request_id": str(req.get("request_id") or ""),
                "target": target})
            continue
        if st == "pending":
            _append(root, _verdict(req, "accepted", ""))
        _stop_subtree(store, target, req)
        _append(root, _verdict(req, "done", f"stopped {target}"))
        store.append_event(unit, {
            "event": "cancel.accepted",
            "request_id": str(req.get("request_id") or ""),
            "target": target,
            "reason": str(req.get("reason") or "")[:120]})
    return n


def view(root: Path) -> list[dict]:
    """队列现状（flow tree/观测用）：每请求最后一条状态。"""
    return sorted(_read_rows(root),
                  key=lambda r: str(r.get("request_id") or ""))
