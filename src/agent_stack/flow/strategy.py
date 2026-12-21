"""战略提案 —— 让系统自己提出"值得做的下一件大事"。

为什么单独一条线
----------------
自主探索（`autonomy.discover_tick`）找的是"能用的小改进/外部工具"；
它不回答"这个项目下一步最值得做的大型复杂任务是什么"。用户要的是后者：
系统空闲时，基于当前项目状态、已交付/失败记录、外部同类产品，提出 1-3 个
**有真实世界结果、可验收、值得投入**的大型任务，放进待批准队列。

安全边界
--------
提案**不会自动开工**。它只写 `~/life/strategy.json`，由人/看板决定是否
`accept`。这样"自主提出"不会变成"自主花掉一晚上额度去做一个没人要的方向"。
外部联系类提案即使被立项，仍受 `external_contact` 审批闸门约束。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from datetime import datetime
from pathlib import Path

from agent_stack.core import token_budget as _TB
from agent_stack.ports.state import JsonState
from agent_stack.runtime.paths import home, life_dir
from agent_stack.store.topic import TopicStore, now, slug

STATE_NAME = "strategy.json"
LOG_NAME = "strategy.jsonl"
DEFAULTS = {"enabled": True, "every_s": 86400, "max_proposals": 3,
            "min_value": 3, "autostart": False}
_BAD_RE = re.compile(
    r"yourorg|your-org|your_org|example\.(com|org|net)|"
    r"github\.com/(user|your[-_]?name)/|ghcr\.io/your|"
    r"\{[A-Za-z_][A-Za-z0-9_]*\}|<[A-Za-z_][^>]{0,40}>|"
    r"\bTODO\b|\bPLACEHOLDER\b", re.I)


def _state() -> JsonState:
    return JsonState(life_dir())


def _limits() -> dict:
    out = dict(DEFAULTS)
    # 测试/离线回归里不要让 autonomy.tick 意外打真模型。
    if os.environ.get("AGENT_STACK_STRATEGY") == "0":
        out["enabled"] = False
    try:
        from agent_stack import limits as L
        for k in DEFAULTS:
            v = L.get(f"autonomy.strategy_{k}", None)
            if v is not None:
                out[k] = v
    except Exception:  # noqa: BLE001  # noqa: swallow（面板坏了用出厂值，自主线不停摆）
        pass
    return out


def _blank() -> dict:
    return {"last_at": "", "proposals": [], "last_error": ""}


def load_state() -> dict:
    d = _state().read(STATE_NAME, None)
    if not isinstance(d, dict):
        return _blank()
    out = _blank()
    out.update({k: d.get(k) for k in out})
    return out


def _save(st: dict) -> None:
    st["proposals"] = (st.get("proposals") or [])[-30:]
    _state().write(STATE_NAME, st)


def _log(row: dict) -> None:
    try:
        _state().append(LOG_NAME, {"ts": now(), **row})
    except Exception:  # noqa: BLE001  # noqa: swallow（流水写不进不影响提案本身）
        pass


def _norm_text(s: str, limit: int = 400) -> str:
    return re.sub(r"\s+", " ", str(s or "")).strip()[:limit]


def _existing_context(store: TopicStore) -> tuple[str, set[str]]:
    topics = []
    existing: set[str] = set()
    for t in store.list():
        if t.phase in ("legacy",):
            continue
        topics.append(f"- [{t.phase}] {t.goal[:180]}")
        existing.add(slug(t.goal, limit=40).lower())
    # epic 立项上下文已随 epic 退役（2026-11-19）：提案去重只看 topics。
    return "\n".join(topics[-30:]), existing


def _project_context() -> str:
    from agent_stack.runtime.paths import stack_root
    root = stack_root()
    lines = []
    try:
        from agent_stack.ports import exec as PEXEC
        r = PEXEC.run(["git", "-C", str(root), "remote", "-v"], timeout=8)
        if r.rc == 0 and r.out.strip():
            lines.append("# Git remote\n" + r.out.strip()[:500])
    except Exception:  # noqa: BLE001  # noqa: swallow（拿不到 remote 只少一段上下文）
        pass
    for name in ("README.md", "config/mission.md"):
        p = root / name
        try:
            lines.append(f"# {name}\n{p.read_text(encoding='utf-8', errors='replace')[:2500]}")
        except FileNotFoundError:
            lines.append(f"# {name}\n（文件不存在）")
        except OSError as exc:
            lines.append(f"# {name}\n（读取失败：{type(exc).__name__}）")
    return "\n\n".join(lines)


def _prompt(store: TopicStore) -> str:
    existing, _ = _existing_context(store)
    return f"""你是这个项目的战略规划者。基于下面的真实状态，提出 2-3 个
**大型复杂、真实世界结果型**的下一步任务。不要提小的代码清理/文档润色。

要求：
- 每个任务必须有可验收的**现实结果**（发布/上线/外部联系/真实数据/可运行系统），
  不是"写一个文件/报告"。
- 优先复用现有开源产品、标准、API；说明可复用点，不要纯手搓。
- 避免与下面已有 topic/epic 重复。
- 明确是否需要外部授权/凭证（账号、邮件、发布权限）。
- 不要使用 `yourorg`/`your-org`/`example.com`/`github.com/user/repo`
  这类占位符；不知道的仓库/域名/账号写「需用户提供」。
- 给出价值分 1-5、规模 S/M/L、主要风险。
- 只输出 JSON：{{"proposals":[{{"title":"...","goal":"完整可提交的目标",
  "why":"为什么现在值得做","outcome":"现实世界可验收结果",
  "evidence":"验收证据/命令/外部凭证","approval_needed":"无|邮件/发布/账号/付费",
  "risks":"主要风险","size":"S|M|L","value":4}}]}}

# 当前项目资料
{_project_context()}

# 已有 topic / epic（不要重复）
{existing or "（空）"}
"""


def _parse(raw) -> list[dict]:
    if isinstance(raw, str):
        from agent_stack.core.jsonx import extract_json
        raw = extract_json(raw)
        try:
            raw = json.loads(raw) if isinstance(raw, str) else raw
        except ValueError:
            raw = {}
    items = raw.get("proposals") if isinstance(raw, dict) else raw
    out = []
    for p in (items or []):
        if not isinstance(p, dict):
            continue
        title = _norm_text(p.get("title"), 120)
        goal = _norm_text(p.get("goal"), 1200)
        outcome = _norm_text(p.get("outcome"), 600)
        evidence = _norm_text(p.get("evidence"), 600)
        why = _norm_text(p.get("why"), 600)
        if not (title and goal and outcome and evidence):
            continue
        if _BAD_RE.search(" ".join((title, goal, outcome, evidence, why))):
            continue
        try:
            value = int(p.get("value") or 0)
        except (TypeError, ValueError):
            value = 0
        size = str(p.get("size") or "M").upper()
        if size not in ("S", "M", "L"):
            size = "M"
        pid = hashlib.sha256((title + "|" + goal).encode("utf-8")).hexdigest()[:12]
        out.append({
            "id": pid, "created_at": now(), "title": title, "goal": goal,
            "why": why, "outcome": outcome, "evidence": evidence,
            "approval_needed": _norm_text(p.get("approval_needed"), 80) or "无",
            "risks": _norm_text(p.get("risks"), 400), "size": size,
            "value": value, "status": "proposed", "source": "strategy",
        })
    return out


def _dedupe(items: list[dict], existing: set[str]) -> list[dict]:
    out = []
    seen = set(existing)
    for p in items:
        key = slug(p["goal"], limit=40).lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(p)
    return out


def propose(store: TopicStore | None = None, *, llm=None, log=None) -> dict:
    """生成并保存战略提案。不会自动提交。"""
    store = store or TopicStore()
    log = log or (lambda m: None)
    cfg = _limits()
    if not cfg.get("enabled"):
        return {"skipped": "战略提案已关闭"}
    if llm is None:
        from agent_stack.gateways import model as LLM
        llm = LLM
    prompt = _prompt(store)
    raw = llm.complete_json(prompt, kind="plan", agent="manager",
                            max_tokens=_TB.STRATEGY_TOKENS, timeout=240)
    if isinstance(raw, dict) and str(raw.get("verdict") or "") == "error":
        why = str((raw.get("reasons") or [""])[0])[:200]
        st = load_state()
        st["last_error"] = why
        _save(st)
        return {"error": why}
    items = _parse(raw)
    _, existing = _existing_context(store)
    items = [p for p in _dedupe(items, existing)
             if p["value"] >= int(cfg.get("min_value") or 3)]
    items = sorted(items, key=lambda p: (-p["value"], p["title"]))[
        :int(cfg.get("max_proposals") or 3)]
    st = load_state()
    have = {p.get("id") for p in st.get("proposals") or []}
    added = [p for p in items if p["id"] not in have]
    st["proposals"] = (st.get("proposals") or []) + added
    st["last_at"] = now()
    st["last_error"] = ""
    _save(st)
    _log({"kind": "strategy_proposed", "added": len(added),
          "ids": [p["id"] for p in added]})
    log(f"  · 战略提案：新增 {len(added)} 条（共 {len(st['proposals'])}）")
    return {"proposed": len(added), "items": added}


def tick(store: TopicStore | None = None, *, force: bool = False,
         log=None) -> dict:
    """到期才生成。返回 `{"proposed": n}` 或跳过原因。"""
    cfg = _limits()
    if not cfg.get("enabled"):
        return {"skipped": "战略提案已关闭"}
    st = load_state()
    last = st.get("last_at") or ""
    if last and not force:
        try:
            age = time.time() - datetime.strptime(
                last, "%Y-%m-%d %H:%M:%S").timestamp()
        except ValueError:
            age = 1e9
        if age < int(cfg.get("every_s") or 86400):
            return {"skipped": f"距上次 {int(age)}s < {cfg.get('every_s')}s"}
    try:
        return propose(store, log=log)
    except Exception as exc:  # noqa: BLE001
        st = load_state()
        st["last_error"] = f"{type(exc).__name__}: {exc}"
        _save(st)
        return {"error": st["last_error"]}


def status() -> dict:
    st = load_state()
    items = [p for p in (st.get("proposals") or [])
             if p.get("status") == "proposed"]
    items.sort(key=lambda p: (-int(p.get("value") or 0), p.get("created_at") or ""))
    return {"count": len(items), "items": items[:12],
            "last_at": st.get("last_at") or "",
            "last_error": st.get("last_error") or ""}


def _hold_age_s(stamp: str) -> float:
    """占位已持续秒数；时间戳解析不了按很老处理（宁可回滚放行也不锁死）。"""
    try:
        return time.time() - datetime.strptime(stamp, "%Y-%m-%d %H:%M:%S").timestamp()
    except ValueError:  # noqa: swallow（时间戳坏=无法信任占位新鲜度，当超时放行重试）
        return 1e9


def accept(store: TopicStore, proposal_id: str, *, who: str = "human") -> dict:
    """把提案变成真正的 topic（复杂目标会走 Epic 切片）。

    先占位再慢提交（2026-11-15）：受理含 epic 切片的模型调用（十几秒），
    此前"提交完才标记"——连点/并发各自全量重跑（otel 20261114 实弹：
    同一提案 16 秒被 web 受理 4 次 → epic 重切 3 遍、requirements 5→17
    行）。现在先标 accepted 占住提案（再点直接"受理中"），提交失败回滚；
    占位超 30 分钟仍无 topic 视为受理进程半路崩了，回滚放行重试。
    """
    from agent_stack.flow import intake as INTAKE
    st = load_state()
    p = next((x for x in st.get("proposals") or []
              if x.get("id") == proposal_id and x.get("status") == "proposed"), None)
    if p is None:
        taken = next((x for x in st.get("proposals") or []
                      if x.get("id") == proposal_id and x.get("status") == "accepted"
                      and not x.get("topic")), None)
        if taken is None:
            return {"ok": False, "why": "提案不存在或已处理"}
        if _hold_age_s(taken.get("accepted_at") or "") < 1800:
            return {"ok": False, "why": "受理中，请稍候"}
        taken["status"] = "proposed"  # 占位超时=上次受理崩在半路，回滚放行
        taken.pop("accepted_at", None)
        taken.pop("accepted_by", None)
        _save(st)
        p = taken
    goal = (f"{p['goal']}\n\n现实世界验收：{p['outcome']}\n"
            f"验收证据：{p['evidence']}\n主要风险：{p['risks']}")
    p["status"] = "accepted"  # 先占位：并发/连点在这里就被挡住
    p["accepted_at"] = now()
    p["accepted_by"] = who
    _save(st)
    try:
        ir = INTAKE.submit(goal, origin="human", submitted_by=who,
                           channel="strategy", note=f"strategy:{p['id']}",
                           store=store)
    except Exception as exc:  # noqa: BLE001
        p["status"] = "proposed"  # 提交失败回滚，允许重试
        p.pop("accepted_at", None)
        p.pop("accepted_by", None)
        _save(st)
        return {"ok": False, "why": f"{type(exc).__name__}: {exc}"}
    p["topic"] = ir.topic.name
    _save(st)
    _log({"kind": "strategy_accepted", "id": p["id"],
          "topic": ir.topic.name, "by": who})
    return {"ok": True, "topic": ir.topic.name, "phase": ir.topic.phase}


def dismiss(proposal_id: str, *, who: str = "human") -> dict:
    st = load_state()
    p = next((x for x in st.get("proposals") or []
              if x.get("id") == proposal_id), None)
    if p is None:
        return {"ok": False, "why": "提案不存在"}
    p["status"] = "dismissed"
    p["dismissed_at"] = now()
    _save(st)
    _log({"kind": "strategy_dismissed", "id": proposal_id, "by": who})
    return {"ok": True}


__all__ = ["DEFAULTS", "propose", "tick", "status", "accept", "dismiss",
           "load_state", "_parse"]
