"""human_actions / decision_gate 共用的 needs-human 审计与账本原语。

把哈希链审计（ports.audit）、旧账兼容（human-actions.jsonl 轮转）、
稳定短码与既有 needs-human 行收口下沉到叶子模块，供 human_actions 与
decision_gate 单向导入，避免两者形成模块初始化环。
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime
from pathlib import Path

from agent_stack.gateways.external import ledger_rotation as ROT
from agent_stack.ports import audit as PAUDIT
from agent_stack.ports import state as PSTATE
from agent_stack.runtime.paths import life_dir

NEEDS_HUMAN_FILE = "needs-human.jsonl"
AUDIT_FILE = "human-actions.jsonl"
#: 哈希链审计账（ports/audit）：intent/result 两行一动作，防篡改。
AUDIT_CHAIN_FILE = "audit.jsonl"


def _basis(row: dict) -> str:
    """编号的稳定输入：sig 优先，其次 dead_key，最后内容指纹。

    写入方形状不一（供应链/个人提案带 sig，outbox 带 dead_key，
    life.record_needs_human 两者都没有），所以逐级回落；内容指纹只取
    写入时就定死、处置动作不会改的字段，resolve/snooze 后编号不变。
    """
    sig = str(row.get("sig") or "").strip()
    if sig:
        return "sig:" + sig
    dead = str(row.get("dead_key") or "").strip()
    if dead:
        return "dead:" + dead
    body = {k: row.get(k) or "" for k in
            ("problem", "topic", "kind", "first_seen", "at")}
    return "row:" + json.dumps(body, ensure_ascii=False, sort_keys=True)


def short_code(row: dict) -> str:
    """条目的稳定短码（6 位 hex）。同一行永远同码，与列表顺序无关。"""
    return hashlib.sha256(
        ("nh:" + _basis(row)).encode("utf-8")).hexdigest()[:6]


# ── 审计 ─────────────────────────────────────────────────────────────

def audit_path(life: Path | None) -> Path:
    return (Path(life) if life else life_dir()) / AUDIT_FILE


def append_audit_row(life: Path | None, row: dict) -> bool:
    """审计账本唯一写入入口（human_actions 与 decision_gate 共用）。

    只追加 + 共用轮转（写前归档、保留段清理，轮转失败不丢
    新行）+ 写后 fsync。append/fsync 失败返回 False，调用方
    据此把动作报失败（做了没留痕不算闭环），不抛。
    """
    try:
        from agent_stack.ports.obslog import redact
        clean = {k: (redact(v) if isinstance(v, str) else v)
                 for k, v in row.items()}
        ROT.append_ledger_line(
            audit_path(life),
            json.dumps(clean, ensure_ascii=False), fsync=True)
    except OSError:  # noqa: swallow（审计写失败由调用方报动作失败）
        return False
    return True


def read_audit_rows(life: Path | None) -> list[dict]:
    """审计账本跨保留段读（归档旧→新 + 现役）。

    坏行跳过（与接入前 JsonState.read_lines 同口径，不因为
    一行坏掉丢整份历史）；段读不出来返回空表——幂等判定
    读不到记录时靠 topic phase CAS 兜底，不误报 already。
    """
    try:
        lines = ROT.read_ledger_lines(audit_path(life))["lines"]
    except OSError:  # noqa: swallow（读不出当无记录，CAS 兜底不误报）
        return []
    rows: list[dict] = []
    for line in lines:
        try:
            row = json.loads(line)
        except json.JSONDecodeError:  # noqa: swallow（坏行跳过：丢该行审计记录，整份历史与幂等判定不因此失效）
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def _audit(life: Path | None, *, who: str, action: str, target: str,
           result: str, detail: str = "", now: datetime | None = None) -> bool:
    at = (now or datetime.now()).strftime("%Y-%m-%d %H:%M:%S")
    return append_audit_row(life, {
        "who": who or "human", "at": at, "action": action,
        "target": target, "result": result, "detail": str(detail)[:500],
    })


def _chain(life: Path | None) -> PAUDIT.AuditLog:
    root = Path(life) if life else life_dir()
    return PAUDIT.AuditLog(root / AUDIT_CHAIN_FILE)


def audit_verify(life: Path | None = None) -> dict:
    """校验哈希链审计账完整性（ports/audit.verify 口径）。"""
    return _chain(life).verify()


def _begin(life: Path | None, *, who: str, action: str,
           target: str) -> dict | None:
    """审计先行：intent 行落链成功才放行执行。

    返回 None=放行；返回 dict=拒绝（动作未执行，fail-closed）。
    这是与旧口径的根本差别：旧版动作先做、审计后补，审计失败时
    动作已经生效无法回滚；现在落不了账就根本不做。
    """
    try:
        _chain(life).append(actor=who or "human", action=action,
                            target=target, detail={"phase": "intent"})
    except PAUDIT.AuditError as exc:
        return {"ok": False, "result": "error",
                "why": f"审计账本先行落账失败，动作未执行：{exc}"}
    return None


def _finish(life: Path | None, out: dict, *, who: str, action: str,
            target: str, now: datetime | None = None) -> dict:
    """补 result 审计（哈希链 + 旧账兼容行）并定稿。

    任一写不进去 → 报失败（做了没留痕不算闭环）；动作本身已执行，
    报错里明示原结果，不假装没发生。
    """
    result = str(out.get("result") or ("ok" if out.get("ok") else "error"))
    detail = str(out.get("why") or out.get("detail") or "")
    chain_ok = True
    try:
        _chain(life).append(
            actor=who or "human", action=action, target=target,
            detail={"phase": "result", "result": result,
                    "detail": detail[:500]})
    except PAUDIT.AuditError:
        chain_ok = False
    legacy_ok = _audit(life, who=who, action=action, target=target,
                       result=result, detail=detail, now=now)
    if not (chain_ok and legacy_ok):
        bad = AUDIT_CHAIN_FILE if not chain_ok else AUDIT_FILE
        out = {**out, "ok": False, "result": "error",
               "why": (f"审计账本 {bad} 写不进去，动作不算闭环"
                       + (f"（原结果：{detail}）" if detail else ""))}
    return out


def close_mirrored_row(life: Path | None, ref: str, *, note: str = "",
                      who: str = "human",
                      now: datetime | None = None) -> dict:
    """收口已裁决 gate 的 needs-human 镜像行（人类动作 resolve 口径）。

    decision_gate.resolve_gate 成功后调用。与 human_actions.resolve 共用
    同一账本落盘/审计格式，但不反向 import human_actions，避免模块环；
    gate 自身状态由调用方负责更新。
    """
    who = who or "human"
    refused = _begin(life, who=who, action="resolve", target=str(ref))
    if refused is not None:
        return refused
    state = PSTATE.JsonState(Path(life) if life else life_dir())
    rows = [r for r in state.read_lines(NEEDS_HUMAN_FILE)
            if isinstance(r, dict)]
    hits = [r for r in rows if str(r.get("sig") or "") == str(ref)]
    if len(hits) != 1:
        return _finish(life, {"ok": False,
                              "why": "镜像条目不存在或 sig 歧义，未收口"},
                       who=who, action="resolve", target=str(ref), now=now)
    row = hits[0]
    code = short_code(row)
    if row.get("resolved"):
        return _finish(life, {"ok": True, "result": "already", "id": code,
                              "detail": "该条目此前已 resolved"},
                       who=who, action="resolve", target=code, now=now)
    at = (now or datetime.now()).strftime("%Y-%m-%d %H:%M:%S")
    outcome = {"status": "missing"}

    def apply(r: dict) -> None:
        r["resolved"] = {"at": at, "by": who, "note": str(note or "")[:800]}
        outcome["status"] = "done"

    def mut(rows):
        targets = [r for r in rows if isinstance(r, dict)
                   and str(r.get("sig") or "") == str(ref)]
        if len(targets) == 1 and not targets[0].get("resolved"):
            apply(targets[0])
            return rows
        if len(targets) == 1 and targets[0].get("resolved"):
            outcome["status"] = "already"
        return None  # 不写：无改动不整表重写

    state.update_lines(NEEDS_HUMAN_FILE, mut)
    if outcome["status"] == "done":
        out = {"ok": True, "result": "ok", "id": code,
               "problem": str(row.get("problem") or "")[:160],
               "detail": f"已标记 resolved（note={str(note or '')[:80]}）"}
    elif outcome["status"] == "already":
        out = {"ok": True, "result": "already", "id": code,
               "detail": "该条目此前已 resolved"}
    else:
        out = {"ok": False, "why": "条目状态已变化（被挂起或移除），未标记"}
    return _finish(life, out, who=who, action="resolve", target=code, now=now)


