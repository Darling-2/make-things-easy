"""proposal_lineage —— 提案→topic→交付 的全链血统账（v6.5）。

Darwin Gödel Machine 的教训（2026-11 业界调研）：自我改进系统最大的风险
不是不改进，而是**改进无法追溯**——DGM 观测到的 reward hacking（删掉
幻觉检测标记伪造成功）就是靠 lineage 才被发现的。栈的提案链此前只有
半程账：立项时往 autonomy.state 写 `used_at`/`outcome`（state 上限 20 条、
且只记"立项了没"不记"最终交付了没"）。

这个模块补上**持久**血统账：`<life>/proposals/lineage.jsonl`，JSONL 只
追加不修改，每行一个事件：
  {"event": "selected", "id": <提案id>, "topic": <立项topic>, "source": <来源>, "at": ...}
  {"event": "outcome",  "topic": ..., "closed_reason": ..., "ws_ok": .., "ws_total": .., "at": ...}

幂等：同一 (id, topic) 的 selected、同一 topic 的 outcome 各只落一次
（追加前全扫，账本小，毫秒级）。所有失败都降级为"少一行账"——血统账
是审计增强，不是流程依赖，绝不挡立项/关闭主流程。
"""
from __future__ import annotations

import json
import time
from pathlib import Path

from agent_stack.flow.engine_const import QUAD_ENGINE
from agent_stack.runtime.paths import life_dir as _paths_life_dir

LEDGER_NAME = "lineage.jsonl"


def _life_dir() -> Path:
    """life 根目录：runtime.paths 唯一推导（认 AGENT_STACK_LIFE_DIR /
    AGENT_STACK_HOME）。旧版先试 import 不存在的 autonomy._life、必落
    兜底，而兜底只认 LIFE_DIR 不认 HOME——隔离环境下血统账写进真 ~/life。"""
    return _paths_life_dir()


def _ledger_path() -> Path:
    """血统账位置（测试 monkeypatch 本函数指向临时目录）。"""
    return _life_dir() / "proposals" / LEDGER_NAME


def _read_rows() -> list[dict]:
    try:
        text = _ledger_path().read_text(encoding="utf-8")
    except OSError:  # noqa: swallow（账本不存在=还没有血统，返回空不是失败）
        return []
    rows: list[dict] = []
    for ln in text.splitlines():
        try:
            e = json.loads(ln)
        except ValueError:  # noqa: swallow（半截 JSON 行跳过：其余行照读，一行坏账不至于废整本账）
            continue
        if isinstance(e, dict):
            rows.append(e)
    return rows


def _append(row: dict) -> bool:
    try:
        p = _ledger_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
        return True
    except OSError:  # noqa: swallow（写不进去=少一行审计账，主流程照走）
        return False


def mark_selected(pid: str, topic: str, source: str, *, log=None) -> bool:
    """提案被选中立项 → 落 selected 行。幂等：同一 (pid, topic) 只落一次。"""
    pid = str(pid or "").strip()
    topic = str(topic or "").strip()
    if not pid or not topic:
        return False
    for r in _read_rows():
        if (r.get("event") == "selected"
                and str(r.get("id")) == pid and str(r.get("topic")) == topic):
            return False
    ok = _append({"event": "selected", "id": pid, "topic": topic,
                  "source": str(source or ""), "at": _now()})
    if ok and log:
        log(f"  · 提案血统：{pid} → {topic}")
    return ok


def _outcome_snapshot(topic: str, store) -> tuple[str, str, str]:
    closed_reason = ""
    ws_ok = ws_total = ""
    try:
        t = (store.load(topic)
             if store is not None and store.exists(topic) else None)
        if t is not None:
            closed_reason = str(t.closed_reason or "")
            if getattr(t, "engine_version", "") == QUAD_ENGINE:
                from agent_stack.store.quad import QuadStore
                units = [u for u in QuadStore(store, topic).list()
                         if u.control_state != "retired"
                         and not str(u.superseded_by or "")]
                ws_ok = str(sum(1 for u in units if u.phase == "COMPLETED"))
                ws_total = str(len(units))
            else:
                wss = store.load_workstreams(topic) or []
                ws_ok = str(sum(1 for w in wss if w.ok))
                ws_total = str(len(wss))
    except Exception:  # noqa: swallow（账本细节读不到就记最小行：审计增强不挡关闭收尾）
        pass
    return closed_reason, ws_ok, ws_total


def mark_outcome(topic: str, *, store=None, log=None) -> bool:
    """topic 关闭 → 把交付结局写回血统账（幂等：一 topic 一行）。

    读不到账本细节（store 不可用/topic 已不在）时记最小行——结局缺失
    好过整条血统断链。终审通过/跳过续做/取消全都如实记，不粉饰。
    """
    topic = str(topic or "").strip()
    if not topic:
        return False
    if any(r.get("event") == "outcome" and str(r.get("topic")) == topic
           for r in _read_rows()):
        return False
    closed_reason, ws_ok, ws_total = _outcome_snapshot(topic, store)
    ok = _append({"event": "outcome", "topic": topic,
                  "closed_reason": closed_reason[:200],
                  "ws_ok": ws_ok, "ws_total": ws_total, "at": _now()})
    if ok and log:
        log(f"  · 提案血统：{topic} 结局={closed_reason[:60] or '未知'}")
    return ok


def history(*, pid: str = "", topic: str = "") -> list[dict]:
    """按提案 id / topic 过滤血统行（控制台与审计用）。"""
    rows = _read_rows()
    if pid:
        rows = [r for r in rows if str(r.get("id")) == pid]
    if topic:
        rows = [r for r in rows if str(r.get("topic")) == topic]
    return rows


def _now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")
