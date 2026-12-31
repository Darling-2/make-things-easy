"""控制台「agent 卡片」投影：把每个会话槽压成一句人话（只读派生）。

任务详情 / 项目抽屉 / 拓扑页要回答「这个 agent 在做什么、做到哪一步」。
`sessions.json` 里只有裸 key（一长串哈希）、会话 id 与时间，直接摆给用户看
既难读又占地方。本模块从同一主题的**只读**账本派生卡片字段，不写文件、不造状态：

  · title    清晰短名：planner 的 title 或按目标/写集推的动宾短语（「实现 alpha
             模块」「整合核对」）；没有任务的角色会话用角色动作（「汇总交付」）
  · unit     所在单元（根单元 / spec 名 / 短 id），由界面单独展示，不拼进标题
  · status   started（已开始）/ done（已完成）/ failed（失败）/ pending（待开始），
             判定来自该会话最后一轮转录的 rc / error
  · summary  最近进展：末轮输出首行；失败取 error；还没跑取任务目标摘要
  · elapsed / tokens / model / agent / turns / at

`decorate_sessions(store, name, rows)` 给 sessions 行补 `card` 字段，原字段原样
保留；账本缺项时退回角色动作标题（不抛错、不伪造完成态）。
`live_agents(store, name)` 只读派生 running/paused 主题里「已开始」的 agent 卡
（未结算预留 + 已派发未完成任务），结算即消失、超时效视为残留。
"""
from __future__ import annotations

import json
import re
from typing import Any

from agent_stack.flow import agent_brief as AB
from agent_stack.store import session_live as SLIVE
from agent_stack.store import transcripts as TR
from agent_stack.store.jsonio import read_json

#: 单元名常见英文 slug 词 → 界面人话（仅呈现层，不改存储值与接口契约）。
_UNIT_SLUG_WORDS = {
    "impl": "实现", "implementation": "实现", "integration": "整合",
    "root": "根", "fix": "修复", "review": "审查", "verify": "验证",
    "research": "调研", "docs": "文档", "build": "构建", "test": "测试",
    "tests": "测试", "setup": "准备",
}


def human_unit_name(name: Any) -> str:
    """把 planner 生成的英文单元 slug 变成可读短名（root-integration → 根整合）。"""
    raw = str(name or "").strip()
    if not raw:
        return ""
    if raw.lower() == "root":
        return "根单元"
    if not re.fullmatch(r"[A-Za-z0-9_-]+", raw):
        return raw
    parts = [p for p in re.split(r"[-_]+", raw) if p]
    if len(parts) <= 1:
        return raw
    lowered = [p.lower() for p in parts]
    if not any(p in _UNIT_SLUG_WORDS for p in lowered):
        return raw
    words = [_UNIT_SLUG_WORDS.get(low, p) for p, low in zip(parts, lowered)]
    if words and words[0] == "根":
        return "根" + "".join(words[1:])
    return " ".join(words)


ROLE_LABEL = {
    "executor": "执行者", "explorer": "探索者", "planner": "规划者",
    "assembler": "汇总者", "checker": "检查者", "manager": "管理者",
    "scribe": "记录者",
}
ROLE_ACTION = {
    "executor": "执行任务", "explorer": "探索调查", "planner": "制定计划",
    "assembler": "汇总交付", "checker": "检查评审", "manager": "巡检",
    "scribe": "整理记录",
}
STATUS_LABEL = {
    "started": "已开始", "done": "已完成",
    "failed": "失败", "pending": "待开始",
}
STATUS_TONE = {
    "started": "accent", "done": "ok", "failed": "bad", "pending": "muted",
}

#: 任务书里常见的“空工作区”开场白：不是任务本身，做标题时先剥掉。
_BOILERPLATE_PREFIXES = (
    "工作区当前为空，直接实现即可，无需探索。",
    "工作区当前为空，直接实现即可，无需探索",
    "工作区当前为空。",
    "当前工作区为空。",
    "工作区为空。",
)
_TITLE_CLAUSE_SEPS = "：:，,；;"


def clip_text(text: Any, limit: int = 80) -> str:
    """压成单行并按字符上限截断（加省略号）。"""
    s = " ".join(str(text or "").split())
    if limit <= 0 or len(s) <= limit:
        return s
    return s[: max(0, limit - 1)].rstrip() + "…"


def _is_filler(sentence: str) -> bool:
    t = sentence.strip()
    if not t:
        return True
    if len(t) <= 40 and "为空" in t and ("工作区" in t or "仓库" in t):
        return True
    return t in ("直接实现即可", "无需探索")


def headline(text: Any, limit: int = 28) -> str:
    """把一段目标/任务文字压成一句话标题（取第一个实义分句）。

    「工作区当前为空，直接实现即可，无需探索。在当前工作区实现 Python 模块
    strutil.py：提供 reverse_words…」→「在当前工作区实现 Python 模块 strutil.py」。
    """
    raw = " ".join(str(text or "").split())
    if not raw:
        return ""
    for pre in _BOILERPLATE_PREFIXES:
        if raw.startswith(pre):
            raw = raw[len(pre):].lstrip(" ，,。")
            break
    sentences = [s.strip() for s in re.split(r"(?<=[。！？!?；;])", raw) if s.strip()]
    pick = next((s for s in sentences if not _is_filler(s)), raw)
    pick = pick.rstrip("。！？!?；; ")
    if len(pick) <= limit:
        return pick
    # 优先在分句符（：，；）处收口；允许略微超过上限，保住一个完整分句。
    cut = -1
    for i, ch in enumerate(pick[: limit + 12]):
        if ch in _TITLE_CLAUSE_SEPS and i >= max(8, int(limit * 0.4)):
            cut = i
    if cut > 0:
        return pick[:cut].rstrip(" ，,、；;：:") + "…"
    cut = pick[:limit]
    # 英文/路径场景回退到最近的空白或斜杠，避免把词切断。
    for k in range(len(cut) - 1, max(0, int(limit * 0.55)), -1):
        if cut[k] in " /、·":
            cut = cut[:k]
            break
    return cut.rstrip(" ，,、；;：:") + "…"


def parse_key(key: Any) -> dict:
    """会话槽键 → `{root, unit, role, task_id}`。

    兼容 Quad 新键 `<root>:<unit>:<role>[:task:<id>]`、历史键
    `<root>:<unit>:e<N>:<role>[:task:<id>]` 与旧引擎键 `<role>[:<target>]`。
    """
    parts = str(key or "").split(":")
    if len(parts) >= 3:
        idx = 2
        if parts[idx].startswith("e") and parts[idx][1:].isdigit():
            idx += 1
        if idx < len(parts):
            rest = parts[idx + 1:]
            task_id = ":".join(rest[1:]) if len(rest) >= 2 and rest[0] == "task" else ""
            return {"root": parts[0], "unit": parts[1],
                    "role": parts[idx], "task_id": task_id}
    role = parts[0] if parts else ""
    rest = parts[1:]
    task_id = ":".join(rest[1:]) if len(rest) >= 2 and rest[0] == "task" else ""
    return {"root": "", "unit": "", "role": role, "task_id": task_id}


def _as_float(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):  # noqa: swallow（坏数值字段返回 None：展示层不因脏数据崩溃）
        return None


def _as_int(value: Any) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):  # noqa: swallow（坏整数字段按 0 缺省：展示层容错）
        return 0


def _first_line(text: Any, limit: int = 90) -> str:
    """末轮输出/错误的首个非空行（去掉 Markdown 修饰符）。"""
    for line in str(text or "").splitlines():
        cleaned = line.strip().lstrip("#>*-+ ").strip()
        if cleaned:
            return clip_text(cleaned, limit)
    return ""


class _TopicContext:
    """一次请求内的只读上下文：主题根、单元 goal / spec 名、微计划任务表。"""

    def __init__(self, store, name: str):
        self.topic = str(name or "")
        self.root = store.root
        self.dir = store.dir(name)
        meta = read_json(self.dir / "meta.json", {}) or {}
        self.root_unit = str(meta.get("unit_id") or "")
        self._units: dict[str, dict] = {}
        self._tasks: dict[str, dict[str, dict]] = {}

    def unit(self, unit_id: str) -> dict:
        if unit_id not in self._units:
            u = read_json(self.dir / "nodes" / unit_id / "unit.json", {}) or {}
            spec = u.get("spec") if isinstance(u.get("spec"), dict) else {}
            self._units[unit_id] = {
                "goal": str(u.get("goal") or ""),
                "name": str(spec.get("name") or ""),
                "phase": str(u.get("phase") or ""),
            }
        return self._units[unit_id]

    def task(self, unit_id: str, task_id: str) -> dict:
        if not unit_id or not task_id:
            return {}
        if unit_id not in self._tasks:
            plan = read_json(self.dir / "nodes" / unit_id
                             / "phase1_plan.json", {}) or {}
            tasks: dict[str, dict] = {}
            for t in (plan.get("tasks") or []):
                if isinstance(t, dict) and t.get("id"):
                    tasks[str(t["id"])] = t
            self._tasks[unit_id] = tasks
        return self._tasks[unit_id].get(str(task_id)) or {}

    def unit_hint(self, unit_id: str, unit: dict) -> str:
        if not unit_id:
            return ""
        if unit_id == self.root_unit:
            return "根单元"
        return human_unit_name(unit.get("name")) or unit_id[:8]


def _session_records(root, topic: str, key: str,
                     session_id: str) -> list[dict]:
    """该会话槽里属于这个会话 id 的转录记录（按写入顺序）。"""
    if not session_id:
        return []
    rows = TR.entries(root, topic, key, limit=200)
    out: list[dict] = []
    for rec in rows:
        if not isinstance(rec, dict):
            continue
        if str(rec.get("session_id") or "") != session_id:
            continue
        if rec.get("kind") != "session" and "rc" not in rec and "output" not in rec:
            continue
        out.append(rec)
    return out


def _status_of(record: dict | None) -> str:
    if record is None:
        return "started"
    rc = record.get("rc")
    rc_s = str(rc if rc is not None else "").strip()
    err = str(record.get("error") or "").strip()
    if err or (rc_s not in ("", "0")):
        return "failed"
    if rc_s == "0" or str(record.get("output") or "").strip():
        return "done"
    return "started"


def _summary_of(status: str, record: dict | None, goal: str) -> str:
    rec = record or {}
    if status == "failed":
        return (_first_line(rec.get("error"), 90)
                or _first_line(rec.get("output"), 90) or "执行失败")
    if status == "done":
        return _first_line(rec.get("output"), 90) or "已完成"
    return headline(goal, 48) or "等待转录写入"


def _agent_of(record: dict | None) -> str:
    rec = record or {}
    meta = rec.get("meta") if isinstance(rec.get("meta"), dict) else {}
    return str(meta.get("agent") or meta.get("driver")
               or rec.get("driver") or "")


def _card_identity(row: dict) -> tuple[list, dict, str]:
    """从行里取 history/current/sid；current 缺失时回退到最近一帧。"""
    history = row.get("history") if isinstance(row.get("history"), list) else []
    current = row.get("current") if isinstance(row.get("current"), dict) else {}
    if not current and history:
        current = history[-1] if isinstance(history[-1], dict) else {}
    sid = str(current.get("id") or "")
    return history, current, sid


def _card_title(task: dict, unit: dict, role: str, role_label: str) -> str:
    """卡片标题：任务短名 > 角色动作 > 单元目标短语。"""
    if task:
        # 任务短名（planner 的 title 或按目标/写集推的人话短名）；
        # 单元归属由卡片的 unit 字段单独展示，标题不再拼「· 根单元」。
        return AB.task_title(task, role=role) or ROLE_ACTION.get(role, role_label)
    if role in ROLE_ACTION:
        return ROLE_ACTION[role]
    return AB.action_phrase(unit.get("goal")) or headline(unit.get("goal")) or role_label


def _card_usage(records: list) -> tuple[list, int, int]:
    """记录序列的用时/用量合计（缺失记 None 的 elapsed 除外）。"""
    elapsed_vals = [v for v in (_as_float(r.get("elapsed")) for r in records)
                    if v is not None]
    tokens_in = sum(_as_int(r.get("input_tokens")) for r in records)
    tokens_out = sum(_as_int(r.get("output_tokens")) for r in records)
    return elapsed_vals, tokens_in, tokens_out


def _card_context(status: str, current: dict, record: dict | None,
                  unit: dict, goal: str) -> dict:
    """卡片展示上下文：goal/detail、at、model、summary 的回退链。"""
    detail = goal or str(unit.get("goal") or "")
    summary_text = goal or str(unit.get("goal") or "")
    return {
        "detail": detail,
        "summary": _summary_of(status, record, summary_text),
        "at": str((record or {}).get("at") or current.get("at") or ""),
        "model": str(current.get("model") or (record or {}).get("model") or ""),
    }


def _build_card(ctx: _TopicContext, key: str, row: dict) -> dict:
    parsed = parse_key(key)
    role = parsed["role"] or str(row.get("role") or "")
    role_label = ROLE_LABEL.get(role, role or "会话")
    unit_id = parsed["unit"]
    task_id = parsed["task_id"] or str(row.get("task_id") or "")
    unit = ctx.unit(unit_id) if unit_id else {}
    task = ctx.task(unit_id, task_id) if task_id else {}
    goal = str(task.get("goal") or "") or str(task.get("deliverable") or "")
    unit_hint = ctx.unit_hint(unit_id, unit)

    history, current, sid = _card_identity(row)

    title = _card_title(task, unit, role, role_label)

    records = _session_records(ctx.root, ctx.topic, key, sid) if sid else []
    record = records[-1] if records else None
    if not sid and not history:
        status = "pending"
    else:
        status = _status_of(record)

    elapsed_vals, tokens_in, tokens_out = _card_usage(records)
    meta = _card_context(status, current, record, unit, goal)
    return {
        "role": role,
        "role_label": role_label,
        "unit": unit_hint,
        "task_id": task_id,
        "title": title,
        "status": status,
        "status_label": STATUS_LABEL.get(status, status),
        "tone": STATUS_TONE.get(status, "muted"),
        "summary": meta["summary"],
        "at": meta["at"],
        "turns": len(history),
        "elapsed": round(sum(elapsed_vals), 1) if elapsed_vals else None,
        "tokens_in": tokens_in,
        "tokens_out": tokens_out,
        "model": meta["model"],
        "agent": _agent_of(record),
        "goal": meta["detail"][:600],
    }


def decorate_sessions(store, name: str, rows: list[dict]) -> list[dict]:
    """给 sessions 行补 `card`（不丢原字段；单行派生失败只跳过该行的 card）。"""
    ctx = _TopicContext(store, name)
    out: list[dict] = []
    for row in rows or []:
        if not isinstance(row, dict) or not row.get("key"):
            out.append(row)
            continue
        try:
            card = _build_card(ctx, str(row["key"]), row)
        except Exception:  # noqa: BLE001  # noqa: swallow（单个会话卡派生失败：该行退回无 card，页面仍能用裸 key 展示）
            card = None
        out.append({**row, "card": card} if card else row)
    return out


def session_card(store, name: str, key: str, *,
                 session_id: str = "", row: dict | None = None) -> dict | None:
    """单个会话槽的卡片（会话消息接口用：选中哪条会话就按哪个 session_id 判状态）。"""
    ctx = _TopicContext(store, name)
    if row is None:
        all_rows = read_json(ctx.dir / "sessions.json", {}) or {}
        history = [x for x in ((all_rows.get("sessions") or {}).get(key) or [])
                   if isinstance(x, dict)]
        row = {"key": key, "history": history,
               "current": (history[-1] if history else {})}
    if session_id:
        current = dict(row.get("current") or {})
        current["id"] = session_id
        row = {**row, "current": current}
    return _build_card(ctx, str(key), row)


__all__ = ["ROLE_LABEL", "ROLE_ACTION", "STATUS_LABEL", "STATUS_TONE",
           "clip_text", "headline", "parse_key",
           "decorate_sessions", "session_card", "live_agents", "LIVE_MAX_AGE_S"]

# ── 正在进行（running topic 的未结算 agent 调用）────────────────────

GATE_TITLES = {
    "C1": "C1 计划检查", "C2": "C2 探索检查", "E1": "E1 执行检查",
    "C3": "C3 聚合检查", "C4": "C4 决策检查", "F1": "F1 终审",
}
_LIVE_SKIP_ROLES = {"llm"}
_LIVE_TOPIC_PHASES = {"running", "paused"}
#: 超过这个时长的未结算预留/未完成任务视为残留（崩溃或中断的旧运行），不再冒充「正在运行」。
LIVE_MAX_AGE_S = 6 * 3600


def _read_event_rows(path) -> list[dict]:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:  # noqa: swallow（会话文件不存在/不可读：按无记录返回）
        return []
    out: list[dict] = []
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:  # noqa: swallow（事件文件尾可能有一行写了一半：跳过它，其余事件仍可读）
            continue
        if isinstance(row, dict):
            out.append(row)
    return out


def _fresh(elapsed: float | None) -> bool:
    return elapsed is None or elapsed <= LIVE_MAX_AGE_S


def _since(ts: str, now: float) -> float | None:
    from datetime import datetime

    try:
        dt = datetime.strptime(str(ts), "%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError):  # noqa: swallow（时间格式不符：不显示用时）
        return None
    return max(0.0, round(now - dt.timestamp(), 1))


def _live_card(role: str, unit_hint: str, *, title: str, task_id: str = "",
               summary: str = "", at: str = "", elapsed: float | None = None,
               goal: str = "") -> dict:
    role_label = ROLE_LABEL.get(role, "检查者" if role in GATE_TITLES else role)
    return {
        "role": role, "role_label": role_label, "unit": unit_hint,
        "task_id": task_id, "title": title,
        "status": "started", "status_label": "已开始",
        "tone": "accent", "summary": summary, "at": at, "turns": 0,
        "elapsed": elapsed, "tokens_in": 0, "tokens_out": 0,
        "model": "", "agent": "", "goal": goal, "live": True,
    }


_SETTLE_EVENTS = frozenset({
    "unit.budget.settle", "unit.budget.reservation_reclaimed",
    "unit.budget.global_reservation_reclaimed",
})


def _fold_unit_events(events: list[dict]) -> dict:
    """单 Unit 事件流 → 未结算预留 / 已派发未完成任务 / 已完成任务。"""
    open_res: dict[str, dict] = {}
    delivered: dict[str, str] = {}
    delivered_role: dict[str, str] = {}
    completed: dict[str, str] = {}
    for e in events:
        ev = e.get("event")
        ts = str(e.get("ts") or "")
        if ev == "unit.budget.reserve":
            rid = str(e.get("reservation_id") or "")
            role = str(e.get("role") or "")
            if rid and role not in _LIVE_SKIP_ROLES:
                open_res[rid] = {"role": role, "ts": ts}
        elif ev in _SETTLE_EVENTS:
            open_res.pop(str(e.get("reservation_id") or ""), None)
        elif ev == "unit.task_prompt.delivered":
            tid = str(e.get("task_id") or "")
            if tid:
                delivered[tid] = ts
                delivered_role[tid] = str(e.get("role") or "")
        elif ev == "unit.task.completed":
            tid = str(e.get("task_id") or "")
            if tid:
                completed[tid] = ts
    return {"open_res": open_res, "delivered": delivered,
            "delivered_role": delivered_role, "completed": completed}


def _inflight_tasks(folded: dict, now: float) -> list[tuple[str, str, str]]:
    """已派发且未完成、时间仍新鲜的任务：(task_id, 派发时间, 角色)。"""
    completed = folded["completed"]
    roles = folded["delivered_role"]
    out: list[tuple[str, str, str]] = []
    for tid, ts in folded["delivered"].items():
        if ts > completed.get(tid, "") and _fresh(_since(ts, now)):
            out.append((tid, ts, roles.get(tid) or "executor"))
    return out


def _task_live_cards(ctx: _TopicContext, unit_id: str, unit_hint: str,
                     folded: dict, now: float) -> list[dict]:
    cards: list[dict] = []
    for tid, ts, role in _inflight_tasks(folded, now):
        task = ctx.task(unit_id, tid)
        goal = str(task.get("goal") or "") or str(task.get("deliverable") or "")
        cards.append(_live_card(
            role, unit_hint,
            title=AB.task_title(task, role=role) or ROLE_ACTION.get(role, role),
            task_id=tid,
            summary=headline(goal, 48) or "已开始，等待首次输出",
            at=ts, elapsed=_since(ts, now), goal=goal[:600]))
    return cards


def _role_live_title(role: str) -> str:
    if role in GATE_TITLES:
        return GATE_TITLES[role]
    return ROLE_ACTION.get(role, role or "agent")


def _reservation_live_cards(unit: dict, unit_hint: str, folded: dict,
                            task_roles: set[str], now: float) -> list[dict]:
    cards: list[dict] = []
    for res in folded["open_res"].values():
        role = res["role"]
        elapsed = _since(res["ts"], now)
        if not _fresh(elapsed):
            continue
        # 已派发任务卡已经代表这个执行者，不再重复摆一张同角色的预留卡。
        if role in ("executor", "explorer") and task_roles & {role, "executor"}:
            continue
        title = _role_live_title(role)
        cards.append(_live_card(
            role, unit_hint, title=title,
            summary=f"已开始 · {title}", at=res["ts"],
            elapsed=elapsed, goal=str(unit.get("goal") or "")[:600]))
    return cards


def _ts_epoch(ts: object) -> float | None:
    from datetime import datetime

    try:
        return datetime.strptime(str(ts), "%Y-%m-%d %H:%M:%S").timestamp()
    except (TypeError, ValueError):  # noqa: swallow（时间戳解析失败：按无时间返回）
        return None


#: 检查闸门在预算预留卡上的 role 名；真正的模型会话槽 role 是 checker。
_CHECKER_GATE_ROLES = frozenset({"C1", "C2", "E1", "C3", "C4", "F1"})

def _match_live(live_map: dict, unit_id: str, role: str,
                task_id: str = "") -> tuple[str, dict] | None:
    """在实时账本里找与本卡片匹配的最新会话状态（按 key 解析出的槽位字段）。"""
    cands: list[tuple[str, dict]] = []
    want_role = str(role or "")
    for key, st in live_map.items():
        pk = parse_key(key)
        pk_unit = str(pk.get("unit") or "")
        if unit_id and pk_unit and pk_unit != unit_id:
            continue
        pk_role = str(pk.get("role") or "")
        if task_id:
            if str(pk.get("task_id") or "") != task_id:
                continue
            if pk_role and pk_role != want_role:
                continue
            cands.append((key, st))
        else:
            if str(pk.get("task_id") or ""):
                continue
            parts = str(key).split(":")
            gate_checker = (want_role in _CHECKER_GATE_ROLES
                            and pk_role == "checker"
                            and (not pk_unit or pk_unit == unit_id))
            if pk_role == want_role or want_role in parts \
                    or pk_role.upper() == want_role.upper() \
                    or gate_checker:
                cands.append((key, st))
    if not cands:
        return None
    return max(cands, key=lambda kv: float(kv[1].get("epoch") or 0))


def _apply_live(card: dict, st: dict) -> None:
    card["live"] = True
    card["live_state"] = st.get("state") or ""
    card["status_label"] = st.get("label") or card.get("status_label")
    card["tone"] = st.get("tone") or card.get("tone")
    detail = str(st.get("detail") or "")
    if detail and detail != st.get("label"):
        card["summary"] = detail
    if st.get("session_id"):
        card["session_id"] = st.get("session_id")
    if st.get("elapsed_s") is not None:
        card["elapsed"] = st.get("elapsed_s")
    card["last_event"] = st.get("event") or ""
    card["last_activity_at"] = st.get("at") or ""


def _apply_stale_live(card: dict, st: dict) -> None:
    """实时账本有会话但心跳断了：显示「状态未知」，不继续冒充已开始。"""
    card["live"] = True
    card["live_state"] = "stale"
    card["status_label"] = "状态未知"
    card["tone"] = "warn"
    card["summary"] = "心跳超时，可能已中断"
    if st.get("session_id"):
        card["session_id"] = st.get("session_id")
    if st.get("elapsed_s") is not None:
        card["elapsed"] = st.get("elapsed_s")
    card["last_event"] = st.get("event") or ""
    card["last_activity_at"] = st.get("at") or ""


def _live_topic_map(store, name: str, now: float) -> dict:
    try:
        return SLIVE.topic_status(store.root, name, now=now)
    except Exception:  # noqa: BLE001  # noqa: swallow（实时账本读不了 = 退回原派生口径）
        return {}


def _live_card_hit(card: dict, hit: tuple[str, dict] | None) -> dict | None:
    """实时账本命中后的卡片终态；返回 None 表示本卡不再展示。

    本卡派发之后会话已收口（terminal 且时间不早于派发）→ 撤卡；
    心跳超时/长时间无新帧 → 转「状态未知」，不冒充已开始。
    """
    if hit is None:
        return card
    _key, st = hit
    start_epoch = _ts_epoch(card.get("at"))
    if st.get("terminal"):
        # 本卡派发之后会话已经收口：不再冒充「正在运行」。
        if start_epoch is None or float(st.get("epoch") or 0) >= start_epoch:
            return None
        return card
    if st.get("alive"):
        _apply_live(card, st)
    elif start_epoch is None or float(st.get("epoch") or 0) >= start_epoch:
        # 非终态但不活跃（心跳超时/长时间无新帧）：不能继续挂「已开始」。
        _apply_stale_live(card, st)
    return card


def _missing_task_live_cards(ctx: "_TopicContext", unit_id: str,
                             unit_hint: str, live_map: dict,
                             matched: set) -> list[dict]:
    """账本里已有活动、但任务派发事件还没落到的任务会话：补一张卡，
    避免「刚起会话」到「事件写入」之间空窗。"""
    cards: list[dict] = []
    for key, st in live_map.items():
        if key in matched or not st.get("alive"):
            continue
        pk = parse_key(key)
        if str(pk.get("unit") or "") != unit_id:
            continue
        tid = str(pk.get("task_id") or "")
        if not tid:
            continue
        role = str(pk.get("role") or st.get("role") or "executor")
        task = ctx.task(unit_id, tid)
        goal = str(task.get("goal") or "") or str(task.get("deliverable") or "")
        card = _live_card(
            role, unit_hint,
            title=AB.task_title(task, role=role) or ROLE_ACTION.get(role, role),
            task_id=tid,
            summary=headline(goal, 48) or "已开始，等待首次输出",
            at=str(st.get("at") or ""), elapsed=st.get("elapsed_s"),
            goal=goal[:600])
        _apply_live(card, st)
        cards.append(card)
    return cards


def _unit_live_cards(ctx: "_TopicContext", unit_path, live_map: dict,
                     now: float) -> list[dict]:
    """一个 Unit 的进行中卡片：任务/预留派生 + 实时账本命中覆盖 + 补卡。"""
    events = _read_event_rows(unit_path / "events.jsonl")
    if not events:
        return []
    folded = _fold_unit_events(events)
    unit_id = unit_path.name
    unit = ctx.unit(unit_id)
    unit_hint = ctx.unit_hint(unit_id, unit)
    task_cards = _task_live_cards(ctx, unit_id, unit_hint, folded, now)
    task_roles = {c["role"] for c in task_cards}
    res_cards = _reservation_live_cards(unit, unit_hint, folded,
                                        task_roles, now)
    matched: set[str] = set()
    cards: list[dict] = []
    for card in task_cards + res_cards:
        hit = _match_live(live_map, unit_id, str(card.get("role") or ""),
                          str(card.get("task_id") or ""))
        if hit is not None:
            matched.add(hit[0])
        card = _live_card_hit(card, hit)
        if card is not None:
            cards.append(card)
    cards.extend(_missing_task_live_cards(ctx, unit_id, unit_hint,
                                          live_map, matched))
    return cards


def live_agents(store, name: str, *, now: float | None = None) -> list[dict]:
    """正在跑的 agent：任务/预算预占派生 + 实时账本（hook / 流式活跃度）覆盖。

    只读、只描述「正在进行」：结算后的事件立刻消失；主题已结束（closed /
    failed 等）直接返回 []。实时账本里有 `session.end` 终态记录且不早于本卡
    派发时间的，视为这一轮已收口，不再显示「已开始」残影。
    """
    import time as _time

    ctx = _TopicContext(store, name)
    meta = read_json(ctx.dir / "meta.json", {}) or {}
    if str(meta.get("phase") or "") not in _LIVE_TOPIC_PHASES:
        return []
    now = _time.time() if now is None else float(now)
    live_map = _live_topic_map(store, name, now)
    try:
        unit_dirs = [p for p in (ctx.dir / "nodes").iterdir() if p.is_dir()]
    except OSError:  # noqa: swallow（nodes 目录缺失/不可读：按空列表返回）
        return []
    out: list[dict] = []
    for unit_path in sorted(unit_dirs, key=lambda p: p.name):
        out.extend(_unit_live_cards(ctx, unit_path, live_map, now))
    return out
