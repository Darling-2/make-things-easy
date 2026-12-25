#!/usr/bin/env python3
"""swarm 第十二批：历史账本兼容模拟验证。

构造 v2/旧形状样本逐面跑 list()/load：有据的旧形状（无 phase、
phase=executing、workstream done/failed、rounds int/dict 双形、
各面无 _record_type 标记）必须不砖；坏账仍 fail-closed，批量面
隔离进清单（corrupt_topics/corrupt_rows/corrupt_count）不砖全表。
无据的旧值（phase=done、feature status=pending 等）不发明放松——
负向钉住它们仍被拒。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "src"))

from agent_stack.contracts import serde                     # noqa: E402
from agent_stack.store import delivery_outbox as DO         # noqa: E402
from agent_stack.store import external_requests as ER       # noqa: E402
from agent_stack.store import transcripts as TR             # noqa: E402
from agent_stack.store.topic import TopicStore              # noqa: E402

_ok = 0
_bad: list[str] = []


def check(name: str, cond, detail: str = "") -> bool:
    global _ok
    if cond:
        _ok += 1
    else:
        _bad.append(f"{name} {detail}")
        print(f"✗ {name} {detail}")
    return bool(cond)


def raises_serde(fn) -> bool:
    try:
        fn()
    except serde.SerdeError:
        return True
    return False


def write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


with tempfile.TemporaryDirectory() as td:
    base = Path(td)
    os.environ["AGENT_STACK_HOME"] = str(base)
    os.environ["AGENT_STACK_DELIVERY_OUTBOX"] = str(base / "dout")
    store = TopicStore(root=base / "topics")

    print("[A] topic meta 旧形状")
    write_json(store.dir("v2-nophase") / "meta.json",
               {"name": "v2-nophase", "goal": "旧目标",
                "created_at": "2026-10-01 10:00:00", "tag": {"priority": 2}})
    check("无 phase 归 legacy", store.load("v2-nophase").phase == "legacy")
    write_json(store.dir("v2-executing") / "meta.json",
               {"name": "v2-executing", "goal": "g", "phase": "executing",
                "rounds": {"running": 3}, "legacy_v2_field": {"x": 1}})
    check("phase=executing+未知字段兼容读",
          store.load("v2-executing").phase == "executing")
    write_json(store.dir("v2-closed") / "meta.json",
               {"name": "v2-closed", "goal": "g", "phase": "closed",
                "closed_reason": "done"})
    check("旧 closed 读", store.load("v2-closed").phase == "closed")
    write_json(store.dir("bad-phase") / "meta.json",
               {"name": "bad-phase", "goal": "g", "phase": "done"})
    check("无据 phase=done 直读仍拒（负向）",
          raises_serde(lambda: store.load("bad-phase")))
    (store.dir("bad-json") / "meta.json").parent.mkdir(parents=True,
                                                      exist_ok=True)
    (store.dir("bad-json") / "meta.json").write_text("{bad", encoding="utf-8")

    names = [t.name for t in store.list()]
    check("list 不被坏账砖、好账全在",
          set(names) == {"v2-nophase", "v2-executing", "v2-closed"}, str(names))
    corrupt = {c["name"] for c in store.corrupt_topics}
    check("坏账隔离进 corrupt_topics 清单",
          corrupt == {"bad-phase", "bad-json"}, str(store.corrupt_topics))
    check("open_topics 不砖且不含 legacy/closed",
          [t.name for t in store.open_topics()] == ["v2-executing"])

    print("[B] workstreams 旧形状")
    write_json(store.dir("v2-nophase") / "workstreams.json",
               {"version": 1, "workstreams": [
                   {"id": "a", "goal": "g", "state": "done", "rounds": 3},
                   {"id": "b", "goal": "g", "state": "failed",
                    "rounds": {"running": 2}},
                   {"id": "c", "goal": "g", "state": "succeeded"}]})
    ws = store.load_workstreams("v2-nophase")
    check("done/failed+rounds 双形兼容读",
          [x.state for x in ws] == ["done", "failed", "succeeded"], str(ws))
    write_json(store.dir("v2-closed") / "workstreams.json",
               {"workstreams": [{"id": "x", "goal": "g",
                                 "state": "completed"}]})
    check("无据 state=completed 仍拒（负向）",
          raises_serde(lambda: store.load_workstreams("v2-closed")))

    print("[C] feature-list 旧行")
    write_json(store.dir("v2-nophase") / "feature-list.json",
               {"features": [
                   {"id": "f1", "goal": "g", "status": "passing",
                    "verify_commands": ["true"], "rounds": 2},
                   {"id": "f2", "goal": "g", "status": "failing"}]})
    feats = store.load_feature_list("v2-nophase")["features"]
    check("旧 feature 行兼容读", len(feats) == 2)
    write_json(store.dir("v2-closed") / "feature-list.json",
               {"features": [{"id": "f", "goal": "g", "status": "pending"}]})
    check("无据 status=pending 仍拒（负向）",
          raises_serde(lambda: store.load_feature_list("v2-closed")))

    print("[D] delivery outbox 旧包")
    rows = base / "dout" / "rows"
    write_json(rows / "a.json",
               {"id": "a", "topic": "t", "state": "queued",
                "outcome": "succeeded", "attempts": 0})
    write_json(rows / "b.json",
               {"id": "b", "topic": "t", "state": "delivered",
                "outcome": "partial", "summary": "s"})
    write_json(rows / "c.json",
               {"id": "c", "topic": "t", "state": "sent", "outcome": "done"})
    listed = {r["id"] for r in DO.list()}
    check("旧回执兼容读", listed == {"a", "b"}, str(listed))
    check("坏回执隔离进 corrupt_rows",
          len(DO.corrupt_rows) == 1
          and DO.corrupt_rows[0]["path"].endswith("c.json"),
          str(DO.corrupt_rows))

    print("[E] transcripts 旧行")
    d = store.dir("v2-nophase") / "transcripts"
    d.mkdir(parents=True, exist_ok=True)
    (d / "s.jsonl").write_text("\n".join(json.dumps(x) for x in [
        {"at": "2026-10-01 10:00:00", "kind": "turn", "prompt": "hi",
         "output": "yo", "rc": 0},
        {"at": "2026-10-01 10:01:00", "role": "assistant",
         "output": "old", "elapsed": 3},
        {"prompt": "x", "rc": "0"},
    ]) + "\n{bad\n", encoding="utf-8")
    entries = TR.entries(base / "topics", "v2-nophase", "s")
    check("旧转录行兼容读、坏行隔离计数",
          len(entries) == 2 and TR.corrupt_count == 2,
          f"{len(entries)} corrupt={TR.corrupt_count}")

    print("[F] external_requests 旧索引")
    write_json(base / "topics" / "external-requests.json",
               {"requests": {"r1": {"topic": "v2-nophase",
                                    "reply_to": "x"}},
                "topics": {"v2-nophase": ["r1"]}})
    with ER.locked(store) as data:
        check("无 version/无标记旧索引兼容读",
              data["requests"]["r1"]["topic"] == "v2-nophase")
    write_json(base / "topics" / "external-requests.json",
               {"version": 1, "requests": {"r1": "v2-nophase"},
                "topics": {"v2-nophase": "r1"}})
    def _bad_index():
        with ER.locked(store):
            pass
    check("坏形状索引仍拒覆盖（负向）", raises_serde(_bad_index))

print(f"\n通过 {_ok} / 失败 {len(_bad)}")
if _bad:
    print("失败项：", _bad)
    sys.exit(1)
print("全部通过")
