#!/usr/bin/env python3
"""控制台 swarm 面投影（apps/swarm/views.py，B7 起）只读数据层测试。

钉住：拓扑投影字符串与结构一致、投影失败降级不抛、gate 等待时长
算不出写 null 不写 0、面板分歧无样本均值 null/坏行计数、触发源
配置坏时清单 null 不冒充空表、只读不落副作用文件。
全程临时目录 + 真文件 IO，不启 HTTP、不调模型。
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.apps import swarm_views as SV              # noqa: E402
from agent_stack.contracts.unit import QuadUnit             # noqa: E402
from agent_stack.flow import decision_gate as DG            # noqa: E402
from agent_stack.store.quad import QuadStore                # noqa: E402
from agent_stack.store.topic import TopicStore, tag_for     # noqa: E402

_ok = 0
_bad: list[str] = []


def check(name: str, cond, detail: str = "") -> bool:
    global _ok
    if cond:
        _ok += 1
        print(f"  ✓ {name}")
    else:
        _bad.append(name)
        print(f"  ✗ {name} {detail}")
    return bool(cond)


tmp = tempfile.mkdtemp(prefix="swarm-views-")
store = TopicStore(Path(tmp) / "topics")
life = Path(tmp) / "life"
life.mkdir()

print("[A] unit 树拓扑投影")
store.create("quad1", "root goal", tag_for("human"))
store.set_phase("quad1", "received", engine_version="quad_step_v1",
                unit_id="root", root_topic_id="root")
qs = QuadStore(store, "quad1")
qs.init_root("root", "root goal", {"root_goal": "root goal"})
for uid, parent, children, deps in (
        ("a", "root", [], []), ("b", "root", [], ["a"])):
    p = qs.root / uid
    p.mkdir(parents=True, exist_ok=True)
    (p / "unit.json").write_text(json.dumps(QuadUnit(
        unit_id=uid, topic_id="quad1", parent_id=parent, goal=uid,
        children_ids=children, depends_on=deps).to_dict()),
        encoding="utf-8")
root_d = qs.load("root").to_dict()
root_d["children_ids"] = ["a", "b"]
(qs.root / "root" / "unit.json").write_text(
    json.dumps(root_d), encoding="utf-8")
topo = SV.unit_topology(store, "quad1")
check("拓扑 ok 且投影含依赖标注",
      topo["ok"] and topo["projection"] and "b@a" in topo["projection"],
      str(topo))
check("结构节点/边/阶段计数",
      topo["unit_count"] == 3 and len(topo["nodes"]) == 3
      and topo["edges"] == [{"src": "a", "dst": "b"}]
      and sum(topo["phases"].values()) == 3)
check("不存在 topic 明确 why",
      SV.unit_topology(store, "nope")["ok"] is False)
store.create("plain", "g", tag_for("human"))
check("非 Quad topic 明确 why",
      "not a Quad" in SV.unit_topology(store, "plain")["why"])

print("[B] pending decision gates")
now = datetime(2026, 12, 22, 12, 0, 0)
DG.create_gate("用哪个方案？", options=[{"id": "x", "label": "方案X"},
                                        {"id": "y", "label": "方案Y"}],
               topic="quad1", unit_id="b", asked_by="coordinator",
               life=life, now=now - timedelta(hours=2))
DG.create_gate("新问题", options=["继续", "暂停"],
               topic="quad1", unit_id="a",
               life=life, now=now - timedelta(minutes=5))
gates = SV.pending_gates(life=life, now=now)
check("两条 pending、老的在前",
      gates["count"] == 2
      and gates["items"][0]["question"] == "用哪个方案？")
check("问题/选项/阻塞 unit 齐全",
      gates["items"][0]["options"][0] == {"id": "x", "label": "方案X"}
      and gates["items"][0]["unit_id"] == "b")
check("等待时长真实秒数", gates["items"][0]["wait_seconds"] == 7200,
      str(gates["items"][0]["wait_seconds"]))
empty = SV.pending_gates(life=Path(tmp) / "life-empty", now=now)
check("无账本 count 0（数过的结果）", empty["count"] == 0
      and empty["items"] == [])

print("[C] checker 面板分歧汇总")
check("无 panel 事件均值 null 不写 0",
      SV.panel_summary(store, "quad1")["avg_disagreement"] is None
      and SV.panel_summary(store, "quad1")["count"] == 0)
for rate, concl in ((0.0, "pass"), (0.5, "manual")):
    store.append_event("quad1", {
        "event": "execute.review", "outcome": concl, "ts": "2026-12-22",
        "panel": {"disagreement_rate": rate, "topology": "majority",
                  "valid_votes": 3, "conclusion": concl}})
store.append_event("quad1", {"event": "execute.review",
                             "panel": {"disagreement_rate": "bad"}})
panel = SV.panel_summary(store, "quad1")
check("样本/均值/峰值/一致数",
      panel["count"] == 2 and panel["avg_disagreement"] == 0.25
      and panel["max_disagreement"] == 0.5 and panel["unanimous"] == 1,
      str(panel))
check("坏行计数不静默当 0 分歧", panel["bad_rows"] == 1)
check("最近条带 conclusion",
      panel["recent"][-1]["conclusion"] == "manual")

print("[D] 触发源清单与最近派发")
cfg = Path(tmp) / "triggers.json"
cfg.write_text(json.dumps({"triggers": [
    {"name": "nightly", "kind": "schedule", "goal_template": "巡检",
     "interval_minutes": 60},
    {"name": "off-one", "kind": "webhook", "enabled": False},
]}), encoding="utf-8")
state = Path(tmp) / "pump-state.json"
state.write_text(json.dumps(
    {"last_run": {"nightly": "2026-12-22T11:00:00Z"}}), encoding="utf-8")
store.create("from-trigger", "巡检目标",
             tag_for("autonomous", submitted_by="trigger:nightly"))
trig = SV.triggers_view(store, config_path=cfg, state_path=state)
check("清单只含 enabled 且带 last_run",
      [s["name"] for s in trig["sources"]] == ["nightly"]
      and trig["sources"][0]["last_run_slot"] == "2026-12-22T11:00:00Z",
      str(trig))
check("最近派发从来源标签读",
      trig["dispatched_total"] == 1
      and trig["recent_dispatched"][0]["trigger"] == "nightly"
      and trig["recent_dispatched"][0]["topic"] == "from-trigger")
bad_cfg = Path(tmp) / "bad.json"
bad_cfg.write_text("{not json", encoding="utf-8")
bad = SV.triggers_view(store, config_path=bad_cfg, state_path=state)
check("配置坏清单 null + error 明说（不冒充空表）",
      bad["sources"] is None and bad["error"])
check("无配置文件清单为空表（行为不变口径）",
      SV.triggers_view(store, config_path=Path(tmp) / "none.json",
                       state_path=state)["sources"] == [])

print("[E] 汇总入口与只读纪律")
before = sorted(str(p.relative_to(tmp)) for p in Path(tmp).rglob("*"))
ov = SV.swarm_overview(store, "quad1", life=life,
                       a2a_push_path=Path(tmp) / "no-push.jsonl",
                       session_db_path=Path(tmp) / "no-session.db",
                       dependencies_env={
                           "ORCA_CLI_COMMAND": "definitely-not-orca"})
after = sorted(str(p.relative_to(tmp)) for p in Path(tmp).rglob("*"))
check("汇总各面齐全", set(ov) == {"gates", "tool_approvals", "panel",
      "triggers", "a2a", "a2a_push", "guardrails", "orca", "audit", "session",
      "dependencies", "gateway", "doctor_history", "handoff", "topology", "meta", "schema_version"}
      and ov["a2a_push"]["count"] == 0
      and ov["topology"]["ok"] and ov["gates"]["count"] == 2)
check("只读不落新文件", before == after,
      str(set(after) - set(before)))
check("无 name 时拓扑 null 不猜",
      SV.swarm_overview(store, "", life=life,
                        a2a_push_path=Path(tmp) / "no-push.jsonl",
                        session_db_path=Path(tmp) / "no-session.db",
                        dependencies_env={
                            "ORCA_CLI_COMMAND":
                            "definitely-not-orca"})["topology"] is None)

print(f"\n通过 {_ok} / 失败 {len(_bad)}")
if _bad:
    print("失败项:", _bad)
    sys.exit(1)
print("全部通过")
