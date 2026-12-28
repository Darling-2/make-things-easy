"""人工干预闭环 —— needs-human 清单与隔离区的一键处置。

现状（本模块之前）：`agent-stack needs-human` 只展示
`~/life/needs-human.jsonl` 未决项，处理靠控制台按 sig 标记或手删行；
quarantined topic 恢复要敲 `topic set-state <名> <task> <状态>` 这类
内部参数。清单是「该你来」的出口，却没有与之匹配的动作面。

本模块给每条未决项一个**稳定短编号**并提供四个动作：

  list              未决项（带编号与可执行动作）+ 隔离区列表
  resolve <编号>    人已处理：行内打 resolved 收据（不删行）
  snooze <编号> <时长>  挂起一段（24h / 3d / 90m；到期自动回屏）
  retry <编号>      条目关联的 topic 在隔离区时执行恢复并收口该条目；
                    映射不到恢复的明确报错，不假装
  recover <编号|topic名>  隔离区一键恢复（幂等：重复调用返回 already）

编号形状 `H<序号>-<短码>`（隔离区 `Q<序号>-<短码>`）：短码由
sig / dead_key / 内容哈希派生，**跨列表变化稳定**，动作按短码定位；
序号只是当前列表里的位置提示，单独敲序号按当前未决顺序定位。

账本兼容（读过全部写入方后的口径，一个字不改）：
  · needs-human 行不删——供应链扫描按 sig 全表去重、个人提案消费按
    sig 幂等，删行等于让它们重报。resolve/snooze 沿用控制台既有语义：
    行内 `resolved={at,by,note}` / `snooze_until="YYYY-MM-DD HH:MM"`，
    经 `ports.state.JsonState.update_lines` 的 flock 读改写落盘。
  · 未决判定与控制台/bin 旧口径一致：无 resolved 且 snooze_until 未到。
  · 所有动作（含失败与 already）走统一审计端口（ports/audit
    哈希链账 `~/life/audit.jsonl`）：**intent 行先落账才执行**
    （落不了账拒绝执行，fail-closed），执行后补 result 行；
    旧账 `human-actions.jsonl` 并行写 result 行保兼容读
    （_already_recovered 与既有读者口径不变，旧账不删不迁移）。
    任一审计写不进去时动作报失败——「做了但没留痕」不算闭环。
  · 所有动作（含失败与 already）另 append 审计账本
    `~/life/human-actions.jsonl`：{who, at, action, target, result, ...}。
    审计写不进去时动作报失败——「做了但没留痕」不算闭环。
    第三十九批审计账本接共用轮转（gateways/external/
    ledger_rotation，与 trigger/push/decision gate 另外三本账同一套
    开关/阈值/保留段 env）：只追加、写前到阈值归档现役段，
    轮转/配置失败不丢新行（新行写回现役段）；写后 fsync 沿用
    接入前 JsonState.append 的耐久口径。读面（recover 幂等
    already 判定）跨保留段拼读——归档段里的 recover 记录照常
    认得出；被清理段的记录读面不再覆盖（保留窗口即幂等判定
    窗口，超窗重复 recover 靠 topic phase CAS 兜底拒绝、不
    重复转移）。decision_gate 的 gate 动作审计走同一入口
    （append_audit_row），不另写一份。

隔离恢复走现有受控机制 `TopicStore.transition_topic`（CAS：锁内比对
phase==quarantined 才转移，rev+1），恢复后写 topic 事件
`topic.human_recovered` 并落审计。目标阶段只认账本记录
（failed_at_phase / paused_at_phase / resume_phase）或人显式 `--phase`，
不从中文原因里猜。两类明确拒绝（fail-closed，不假装恢复）：
  · 非 Quad 引擎的 topic：legacy 引擎已删除（`flow.intake.retry` 同口径
    拒绝），把 phase 改回去也没有推进器接它——请以 Quad 重新提交；
  · 账本没记恢复阶段且人没给 `--phase`。
"""

from __future__ import annotations

import hashlib
import json
import re
import sys
from datetime import datetime, timedelta
from pathlib import Path

from agent_stack.contracts import TopicPhase
from agent_stack.flow.engine_router import engine_of
from agent_stack.gateways.external import ledger_rotation as ROT
from agent_stack.ports import audit as PAUDIT
from agent_stack.ports import state as PSTATE
from agent_stack.runtime.paths import life_dir
from agent_stack.store.topic import TopicStore

NEEDS_HUMAN_FILE = "needs-human.jsonl"
AUDIT_FILE = "human-actions.jsonl"
#: 哈希链审计账（ports/audit）：intent/result 两行一动作，防篡改。
AUDIT_CHAIN_FILE = "audit.jsonl"

#: 可恢复到的运行阶段（与 flow.intake.RETRY_PHASES 同集；不 import intake
#: 是为了不把入口层的重依赖拖进这个叶子动作面）。
RECOVER_PHASES = frozenset({
    TopicPhase.RECEIVED.value, TopicPhase.TAGGED.value,
    TopicPhase.DISCOVERING.value, TopicPhase.PLANNING.value,
    TopicPhase.DISPATCHED.value, TopicPhase.RUNNING.value,
    TopicPhase.ASSEMBLING.value, TopicPhase.MERGING.value,
    TopicPhase.FINAL_REVIEW.value,
})

_CODE_RE = re.compile(r"^[0-9a-f]{6}$")
_ID_RE = re.compile(r"^[HhQq]?(\d+)-([0-9a-f]{6})$")
_DURATION_RE = re.compile(r"^(\d+(?:\.\d+)?)\s*([mhd])?$", re.IGNORECASE)
_MAX_SNOOZE_H = 168.0  # 与控制台 nh_snooze 的钳制口径一致（最长挂一周）


# ── 编号 ─────────────────────────────────────────────────────────────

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


def item_id(row: dict, ordinal: int) -> str:
    """人可读编号：`H<当前序号>-<稳定短码>`。定位只认短码。"""
    return f"H{int(ordinal)}-{short_code(row)}"


def quarantine_code(topic: str) -> str:
    return hashlib.sha256(
        ("quarantine:" + str(topic)).encode("utf-8")).hexdigest()[:6]


def quarantine_id(topic: str, ordinal: int) -> str:
    return f"Q{int(ordinal)}-{quarantine_code(topic)}"


# ── 读账 ─────────────────────────────────────────────────────────────

def _state(life: Path | None) -> PSTATE.JsonState:
    return PSTATE.JsonState(Path(life) if life else life_dir())


def _rows(life: Path | None) -> list[dict]:
    return [r for r in _state(life).read_lines(NEEDS_HUMAN_FILE)
            if isinstance(r, dict)]


def _is_pending(row: dict, nowkey: str) -> bool:
    if row.get("resolved"):
        return False
    until = str(row.get("snooze_until") or "")
    return not (until and until > nowkey)


def _nowkey(now: datetime | None) -> str:
    return (now or datetime.now()).strftime("%Y-%m-%d %H:%M")


def _recover_target(t, phase: str = "") -> tuple[str, str]:
    """(目标阶段, 拒绝原因)。只认账本记录或人显式指定，不猜。"""
    if engine_of(t) != "quad":
        return "", ("该 topic 不是 Quad 引擎（legacy 引擎已删除，改回运行"
                    "阶段也没有推进器接它）；请以 Quad 重新提交目标")
    want = str(phase or "").strip()
    if want:
        if want not in RECOVER_PHASES:
            return "", (f"--phase {want!r} 不是可恢复阶段，可选："
                        f"{'、'.join(sorted(RECOVER_PHASES))}")
        return want, ""
    for field in ("failed_at_phase", "paused_at_phase", "resume_phase"):
        cand = str(getattr(t, field, "") or "").strip()
        if cand in RECOVER_PHASES:
            return cand, ""
    return "", ("账本没记隔离前阶段（failed_at_phase/paused_at_phase/"
                "resume_phase 皆空或非法）；请显式指定，如 "
                "recover <编号> --phase running")


def actions_for(row: dict, store: TopicStore | None) -> list[str]:
    acts = ["resolve", "snooze"]
    if str(row.get("gate_id") or "").strip():
        acts += ["allow", "deny"]  # gate 镜像行：裁决直达 gate
    topic = str(row.get("topic") or "").strip()
    if topic and store is not None and store.exists(topic):
        t = store.load(topic)
        if t.phase == TopicPhase.QUARANTINED.value \
                and not _recover_target(t)[1]:
            acts.append("retry")
    return acts


def list_pending(*, life: Path | None = None,
                 store: TopicStore | None = None,
                 now: datetime | None = None) -> dict:
    """未决项清单：编号 + 可执行动作。顺序 = 账本顺序（与旧 CLI 一致）。"""
    rows = _rows(life)
    nowkey = _nowkey(now)
    items = []
    for row in rows:
        if not _is_pending(row, nowkey):
            continue
        ordinal = len(items) + 1
        items.append({
            "id": item_id(row, ordinal),
            "code": short_code(row),
            "ordinal": ordinal,
            "at": row.get("at") or "",
            "first_seen": row.get("first_seen") or "",
            "problem": str(row.get("problem") or ""),
            "reason": str(row.get("reason") or ""),
            "needs": str(row.get("needs") or ""),
            "topic": str(row.get("topic") or ""),
            "kind": str(row.get("kind") or ""),
            "by": str(row.get("by") or ""),
            "sig": str(row.get("sig") or ""),
            # 与控制台 _needs_human 同字段集：blocked_by 是"卡在谁那"
            # 的唯一说明，dead_key/snooze_until 是定位与回屏依据，
            # CLI 清单以前把它们丢掉，两边看到的不是同一条待办。
            "blocked_by": str(row.get("blocked_by") or ""),
            "dead_key": str(row.get("dead_key") or ""),
            "snooze_until": str(row.get("snooze_until") or ""),
            "gate_id": str(row.get("gate_id") or ""),
            "actions": actions_for(row, store),
        })
    return {"count": len(items), "items": items,
            "settled": len(rows) - len(items)}


def list_quarantined(*, store: TopicStore | None = None) -> dict:
    """隔离区清单：编号 + 能否一键恢复（不能的把原因摆在明面）。"""
    store = store or TopicStore()
    topics = store.list(phase=TopicPhase.QUARANTINED.value)
    topics.sort(key=lambda t: str(t.updated_at or ""), reverse=True)
    items = []
    for t in topics:
        ordinal = len(items) + 1
        target, why_not = _recover_target(t)
        items.append({
            "id": quarantine_id(t.name, ordinal),
            "code": quarantine_code(t.name),
            "ordinal": ordinal,
            "topic": t.name,
            "goal": str(t.goal or "")[:120],
            "reason": str(t.quarantine_reason or ""),
            "updated_at": str(t.updated_at or ""),
            "engine_version": str(t.engine_version or ""),
            "recoverable": not why_not,
            "recover_to": target,
            "why_not": why_not,
            "actions": ["recover"] if not why_not else [],
        })
    return {"count": len(items), "items": items}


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
        ROT.append_ledger_line(
            audit_path(life),
            json.dumps(row, ensure_ascii=False), fsync=True)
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


# ── 编号定位 ─────────────────────────────────────────────────────────

def _find_row(ref: str, rows: list[dict],
              nowkey: str) -> tuple[dict | None, str]:
    """按编号/短码/序号/sig 定位一行。找不到或歧义 → (None, 原因)。

    fail-closed：格式非法、短码撞车（多条未决同码）一律拒绝动作，
    绝不猜人指的是哪一条。
    """
    ref = str(ref or "").strip()
    if not ref:
        return None, "缺编号（先 agent-stack needs-human list 看编号）"
    m = _ID_RE.match(ref)
    code = m.group(2) if m else (ref if _CODE_RE.match(ref) else "")
    if code:
        hits = [r for r in rows if short_code(r) == code]
        pending = [r for r in hits if _is_pending(r, nowkey)]
        if len(pending) > 1:
            return None, f"短码 {code} 撞车（{len(pending)} 条未决同码），拒绝猜测"
        if pending:
            return pending[0], ""
        if len(hits) == 1:
            return hits[0], ""  # 已处置行：交给动作层回 already/报错
        if hits:
            return None, f"短码 {code} 对应多条已处置行，拒绝猜测"
        return None, f"没有编号 {ref} 的待办（短码查无此行）"
    if ref.isdigit():
        pending = [r for r in rows if _is_pending(r, nowkey)]
        n = int(ref)
        if 1 <= n <= len(pending):
            return pending[n - 1], ""
        return None, f"序号 {n} 超出未决范围（共 {len(pending)} 条）"
    hits = [r for r in rows if str(r.get("sig") or "") == ref]
    if len(hits) == 1:
        return hits[0], ""
    if len(hits) > 1:
        return None, f"sig {ref} 对应多行，拒绝猜测"
    return None, (f"编号 {ref!r} 无效：用 list 里的 H<序号>-<短码>、"
                  "短码、序号或完整 sig")


def _mutate_row(life: Path | None, code: str, nowkey: str,
                apply) -> tuple[str, dict | None]:
    """锁内按短码重定位未决行并改它。返回 (状态, 行)。

    状态：done=已改 / already=锁内发现已 resolved / missing=行没了或
    已挂起中（snooze 目标在锁外看是未决、锁内可能已被别人处置）。
    """
    state = _state(life)
    outcome: dict = {"status": "missing", "row": None}

    def mut(rows):
        hits = [r for r in rows if isinstance(r, dict)
                and short_code(r) == code]
        pending = [r for r in hits if _is_pending(r, nowkey)]
        if len(pending) == 1:
            apply(pending[0])
            outcome.update(status="done", row=dict(pending[0]))
            return rows
        if hits and all(r.get("resolved") for r in hits):
            outcome.update(status="already", row=dict(hits[0]))
        return None  # 不写：没改动就不整表重写

    state.update_lines(NEEDS_HUMAN_FILE, mut)
    return outcome["status"], outcome["row"]


# ── 动作 ─────────────────────────────────────────────────────────────

def resolve(ref: str, *, note: str = "", who: str = "human",
            option: str = "",
            life: Path | None = None,
            now: datetime | None = None) -> dict:
    """人已处理：行内打 resolved 收据（不删行，sig 去重语义不破）。

    gate 镜像行（gate_id 且 gate pending）必须带 option 直达
    decision_gate 裁决，只打收据不放行是此前断链；gate 已裁决
    时（DG 回调同步收口）只补收据不递归。
    """
    refused = _begin(life, who=who, action="resolve", target=str(ref))
    if refused is not None:
        return refused
    nowkey = _nowkey(now)
    row, why = _find_row(ref, _rows(life), nowkey)
    if row is None:
        return _finish(life, {"ok": False, "why": why}, who=who,
                       action="resolve", target=str(ref), now=now)
    code = short_code(row)
    gate_id = str(row.get("gate_id") or "").strip()
    if gate_id and not row.get("resolved"):
        from agent_stack.flow import decision_gate as DG
        gate = DG.get_gate(gate_id, life=life)
        if gate is not None and gate.get("status") == "pending":
            opt = str(option or "").strip()
            if not opt:
                opts = "/".join(str(o.get("id") or "")
                                for o in gate.get("options") or []
                                if isinstance(o, dict))
                return _finish(life, {"ok": False, "gate_id": gate_id,
                    "why": (f"该条目是 decision gate {gate_id} 镜像行，"
                            f"必须带裁决选项（{opts}）：resolve <编号> "
                            "allow|deny；只打收据不会放行")},
                    who=who, action="resolve", target=code, now=now)
            out_gate = DG.resolve_gate(gate_id, opt, by=who,
                                       note=note, life=life, now=now)
            if not out_gate.get("ok"):
                return _finish(life, {"ok": False, "gate_id": gate_id,
                    "why": str(out_gate.get("why") or "gate 裁决失败")},
                    who=who, action="resolve", target=code, now=now)
            return _finish(life, {"ok": True, "result": "ok",
                "id": code, "gate_id": gate_id, "option": opt,
                "detail": f"decision gate {gate_id} 已裁决 {opt}，阻塞解除"},
                who=who, action="resolve", target=code, now=now)
    if row.get("resolved"):
        return _finish(life, {"ok": True, "result": "already", "id": code,
                              "detail": "该条目此前已 resolved"},
                       who=who, action="resolve", target=code, now=now)
    at = (now or datetime.now()).strftime("%Y-%m-%d %H:%M:%S")

    def apply(r: dict) -> None:
        r["resolved"] = {"at": at, "by": who or "human",
                         "note": str(note or "")[:800]}

    status, _ = _mutate_row(life, code, nowkey, apply)
    if status == "already":
        out = {"ok": True, "result": "already", "id": code,
               "detail": "该条目此前已 resolved"}
    elif status == "done":
        out = {"ok": True, "result": "ok", "id": code,
               "problem": str(row.get("problem") or "")[:160],
               "detail": f"已标记 resolved（note={str(note or '')[:80]}）"}
    else:
        out = {"ok": False, "why": "条目状态已变化（被挂起或移除），未标记"}
    return _finish(life, out, who=who, action="resolve", target=code, now=now)


def parse_duration(text: str) -> timedelta:
    """`90m` / `24h` / `3d` / 纯数字=小时。非法 → ValueError。"""
    m = _DURATION_RE.match(str(text or "").strip())
    if not m:
        raise ValueError(f"时长 {text!r} 无效：用 90m / 24h / 3d（纯数字=小时）")
    value = float(m.group(1))
    unit = (m.group(2) or "h").lower()
    hours = value * {"m": 1 / 60, "h": 1.0, "d": 24.0}[unit]
    if hours <= 0:
        raise ValueError(f"时长 {text!r} 必须为正")
    return timedelta(hours=min(hours, _MAX_SNOOZE_H))


def snooze(ref: str, duration: str, *, who: str = "human",
           life: Path | None = None,
           now: datetime | None = None) -> dict:
    """挂起一段：行内 snooze_until（与控制台同语义，到期自动回屏）。"""
    refused = _begin(life, who=who, action="snooze", target=str(ref))
    if refused is not None:
        return refused
    try:
        delta = parse_duration(duration)
    except ValueError as exc:
        return _finish(life, {"ok": False, "why": str(exc)}, who=who,
                       action="snooze", target=str(ref), now=now)
    nowkey = _nowkey(now)
    row, why = _find_row(ref, _rows(life), nowkey)
    if row is None:
        return _finish(life, {"ok": False, "why": why}, who=who,
                       action="snooze", target=str(ref), now=now)
    code = short_code(row)
    if row.get("resolved"):
        return _finish(life, {"ok": False, "why": "该条目已 resolved，挂起无意义"},
                       who=who, action="snooze", target=code, now=now)
    base = now or datetime.now()
    until = (base + delta).strftime("%Y-%m-%d %H:%M")

    def apply(r: dict) -> None:
        r["snooze_until"] = until

    status, _ = _mutate_row(life, code, nowkey, apply)
    if status == "done":
        out = {"ok": True, "result": "ok", "id": code,
               "snooze_until": until,
               "detail": f"已挂起至 {until}（到期自动回屏）"}
    elif status == "already":
        out = {"ok": False, "why": "该条目已 resolved，挂起无意义"}
    else:
        out = {"ok": False, "why": "条目状态已变化，未挂起"}
    return _finish(life, out, who=who, action="snooze", target=code, now=now)


def _recover_topic(store: TopicStore, name: str, *, phase: str,
                   who: str, via: str) -> dict:
    """隔离恢复核心（不落审计，调用方落）。CAS 转移 + topic 事件。"""
    t = store.load(name)
    if t.phase != TopicPhase.QUARANTINED.value:
        return {"ok": False,
                "why": f"{name} 现在是 {t.phase}，不在隔离区，不做恢复"}
    target, why = _recover_target(t, phase)
    if why:
        return {"ok": False, "why": why}
    degraded = [d for d in (t.degraded or []) if d != "budget"]
    try:
        store.transition_topic(
            name, TopicPhase.QUARANTINED.value, target,
            quarantine_reason="", terminal_outcome="",
            budget_state="ok", suspend_ts=0.0, degraded=degraded,
            control_state="active", paused_by="", paused_at_phase="",
            failed_at_phase="")
    except Exception as exc:  # noqa: BLE001（CAS 冲突/账本拒绝原样给人）
        return {"ok": False,
                "why": f"恢复转移被拒：{type(exc).__name__}: {exc}"[:300]}
    store.append_event(name, {
        "event": "topic.human_recovered", "who": who or "human",
        "by": "human", "via": via, "from": TopicPhase.QUARANTINED.value,
        "to": target})
    return {"ok": True, "result": "ok", "topic": name, "phase": target,
            "detail": f"{name} 已从隔离区恢复到 {target}"}


def _already_recovered(life: Path | None, topic: str) -> bool:
    for r in read_audit_rows(life):
        if r.get("result") == "ok" \
                and r.get("action") in ("recover", "retry") \
                and str(r.get("target") or "") == topic:
            return True
    return False


def recover(ref: str, *, phase: str = "", who: str = "human",
            life: Path | None = None,
            store: TopicStore | None = None,
            now: datetime | None = None) -> dict:
    """隔离区一键恢复：编号（Q<序号>-<短码>/短码/序号）或 topic 名。

    幂等：已恢复过的 topic 重复调用返回 result=already，不重复转移；
    从未隔离过的 topic 明确报错，不把「本来就没事」冒充「恢复成功」。
    """
    refused = _begin(life, who=who, action="recover", target=str(ref))
    if refused is not None:
        return refused
    store = store or TopicStore()
    ref = str(ref or "").strip()
    name = ""
    if ref and store.exists(ref):
        name = ref
    else:
        items = list_quarantined(store=store)["items"]
        m = _ID_RE.match(ref)
        code = m.group(2) if m else (ref if _CODE_RE.match(ref) else "")
        if code:
            hits = [i for i in items if i["code"] == code]
            if len(hits) == 1:
                name = hits[0]["topic"]
            elif not hits:
                # 已恢复的 topic 不在隔离列表里，但短码由 topic 名派生、
                # 仍然可反查——幂等 already 靠这条路认出「就是它」。
                named = [t.name for t in store.list()
                         if quarantine_code(t.name) == code]
                if len(named) == 1:
                    name = named[0]
                elif len(named) > 1:
                    out = {"ok": False, "why": f"短码 {code} 撞车，拒绝猜测"}
                    return _finish(life, out, who=who, action="recover",
                                   target=ref, now=now)
            elif len(hits) > 1:
                out = {"ok": False, "why": f"短码 {code} 撞车，拒绝猜测"}
                return _finish(life, out, who=who, action="recover",
                               target=ref, now=now)
        elif ref.isdigit() and 1 <= int(ref) <= len(items):
            name = items[int(ref) - 1]["topic"]
    if not name:
        out = {"ok": False,
               "why": (f"没有编号/topic {ref!r} 的隔离项"
                       "（先 agent-stack needs-human list 看隔离区）")}
        return _finish(life, out, who=who, action="recover",
                       target=ref, now=now)
    t = store.load(name)
    if t.phase != TopicPhase.QUARANTINED.value \
            and _already_recovered(life, name):
        out = {"ok": True, "result": "already", "topic": name,
               "phase": t.phase,
               "detail": f"{name} 此前已恢复（现 phase={t.phase}），不重复动作"}
        return _finish(life, out, who=who, action="recover",
                       target=name, now=now)
    out = _recover_topic(store, name, phase=phase, who=who, via="recover")
    return _finish(life, out, who=who, action="recover",
                   target=name, now=now)


def retry(ref: str, *, phase: str = "", who: str = "human",
          life: Path | None = None,
          store: TopicStore | None = None,
          now: datetime | None = None) -> dict:
    """needs-human 条目的 retry：能映射到 topic 隔离恢复就执行并收口
    该条目；映射不到（无 topic / topic 不在隔离区 / 不可恢复）明确
    报错，条目保持未决，不假装重试过。"""
    refused = _begin(life, who=who, action="retry", target=str(ref))
    if refused is not None:
        return refused
    store = store or TopicStore()
    nowkey = _nowkey(now)
    row, why = _find_row(ref, _rows(life), nowkey)
    if row is None:
        return _finish(life, {"ok": False, "why": why}, who=who,
                       action="retry", target=str(ref), now=now)
    code = short_code(row)
    topic = str(row.get("topic") or "").strip()
    if row.get("resolved"):
        out = {"ok": True, "result": "already", "id": code,
               "detail": "该条目此前已 resolved"}
        return _finish(life, out, who=who, action="retry",
                       target=topic or code, now=now)
    if not topic:
        out = {"ok": False,
               "why": ("该条目没有关联 topic，映射不到恢复动作；"
                       "请 resolve/snooze，或按条目 needs 手动处理")}
        return _finish(life, out, who=who, action="retry",
                       target=code, now=now)
    if not store.exists(topic):
        out = {"ok": False, "why": f"关联 topic {topic} 不存在，无法恢复"}
        return _finish(life, out, who=who, action="retry",
                       target=topic, now=now)
    t = store.load(topic)
    if t.phase != TopicPhase.QUARANTINED.value:
        if _already_recovered(life, topic):
            out = {"ok": True, "result": "already", "id": code,
                   "topic": topic, "phase": t.phase,
                   "detail": f"{topic} 此前已恢复（现 phase={t.phase}）"}
        else:
            out = {"ok": False,
                   "why": (f"关联 topic {topic} 现在是 {t.phase}，不在隔离区，"
                           "没有可执行的恢复；条目保持未决")}
        return _finish(life, out, who=who, action="retry",
                       target=topic, now=now)
    out = _recover_topic(store, topic, phase=phase, who=who, via="retry")
    if out.get("ok"):
        at = (now or datetime.now()).strftime("%Y-%m-%d %H:%M:%S")

        def apply(r: dict) -> None:
            r["resolved"] = {
                "at": at, "by": who or "human",
                "note": f"retry：{topic} 已恢复到 {out.get('phase')}"}

        status, _ = _mutate_row(life, code, nowkey, apply)
        out = {**out, "id": code,
               "detail": (str(out.get("detail") or "")
                          + ("，条目已收口" if status == "done"
                             else "，但条目收口失败（状态已变化）"))}
        if status != "done":
            out = {**out, "ok": False,
                   "why": "topic 已恢复但条目未能收口，请手动 resolve 该编号"}
    return _finish(life, out, who=who, action="retry",
                   target=topic, now=now)


# ── CLI ──────────────────────────────────────────────────────────────

_USAGE = """用法: agent-stack needs-human [list]
      agent-stack needs-human resolve <编号> [allow|deny] [--note 说明]  （gate 镜像行必须带裁决选项）
      agent-stack needs-human snooze <编号> <时长>   （90m / 24h / 3d）
      agent-stack needs-human retry <编号> [--phase 阶段]
      agent-stack needs-human recover <Q编号|topic名> [--phase 阶段]
编号见 list：H<序号>-<短码>（待人工）/ Q<序号>-<短码>（隔离区），
短码跨列表变化稳定，单独敲短码或序号也可以。"""


def _print_list(store: TopicStore | None = None) -> int:
    store = store or TopicStore()
    pend = list_pending(store=store)
    print("待人工处理")
    if not pend["items"]:
        print("  （没有未决待办）"
              + (f"（已处理/挂起 {pend['settled']} 件留档在案）"
                 if pend["settled"] else ""))
    now = datetime.now()
    for it in pend["items"]:
        first = str(it["first_seen"] or it["at"] or "")
        try:
            days = (now - datetime.strptime(
                first[:19], "%Y-%m-%d %H:%M:%S")).days
            age = f"等了 {days} 天" if days > 0 else "今天"
        except ValueError:
            age = "—"
        print(f"  [{it['id']}] {it['problem'][:64] or '（未记录）'}")
        if it["reason"]:
            print(f"    为什么该你来：{it['reason'][:110]}")
        print(f"    {age} · 首次 {first[:16]}"
              + (f" · topic {it['topic']}" if it["topic"] else ""))
        if it.get("gate_id"):
            hints = [f"needs-human resolve {it['id']} allow",
                     f"needs-human resolve {it['id']} deny",
                     f"needs-human snooze {it['id']} 24h"]
        else:
            hints = [f"needs-human resolve {it['id']}",
                     f"needs-human snooze {it['id']} 24h"]
        if "retry" in it["actions"]:
            hints.append(f"needs-human retry {it['id']}")
        print("    可执行：" + "；".join(hints))
    if pend["items"]:
        print(f"  未决 {pend['count']} 件（已处理/挂起 {pend['settled']} "
              "件留档在案）。")
    quar = list_quarantined(store=store)
    if quar["items"]:
        print()
        print(f"隔离区 quarantined：{quar['count']} 个容器停在死端——这「该你来」")
        for it in quar["items"]:
            print(f"  [{it['id']}] {it['topic'][:56]}"
                  f"（{str(it['updated_at'])[:16]}）")
            print(f"    原因：{(it['reason'] or '（未记录原因）')[:100]}")
            if it["recoverable"]:
                print(f"    可执行：needs-human recover {it['id']}"
                      f"   （恢复到 {it['recover_to']}）")
            else:
                print(f"    不可一键恢复：{it['why_not']}")
    return 0


def _opt(args: list[str], name: str) -> tuple[str, list[str]]:
    if name in args:
        i = args.index(name)
        if i + 1 < len(args):
            return args[i + 1], args[:i] + args[i + 2:]
    return "", args


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    cmd = args[0] if args else "list"
    rest = args[1:] if args else []
    if cmd in ("list", "ls"):
        return _print_list()
    if cmd in ("-h", "--help", "help"):
        print(_USAGE)
        return 0
    note, rest = _opt(rest, "--note")
    phase, rest = _opt(rest, "--phase")
    option, rest = _opt(rest, "--option")
    if cmd == "resolve" and len(rest) == 2 and not option:
        option, rest = rest[1], rest[:1]
    if cmd == "resolve" and len(rest) == 1:
        out = resolve(rest[0], note=note, option=option)
    elif cmd == "snooze" and len(rest) == 2:
        out = snooze(rest[0], rest[1])
    elif cmd == "retry" and len(rest) == 1:
        out = retry(rest[0], phase=phase)
    elif cmd == "recover" and len(rest) == 1:
        out = recover(rest[0], phase=phase)
    else:
        print(_USAGE, file=sys.stderr)
        return 2
    if out.get("ok"):
        print("✓ " + str(out.get("detail") or out.get("result") or "ok"))
        return 0
    print("✗ " + str(out.get("why") or "失败"), file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
