#!/usr/bin/env python3
"""swarm 复用第八批：serde 记录白名单迁移 store 读面。

迁移面：topic meta.json / quad unit.json / workstreams.json（含行）。
钉住的语义（新闸门配负向测试，AGENTS.md §7.4）：
  * 新写带 ``_record_type`` 标记；旧格式无标记兼容读。
  * 坏 JSON / 坏字段 / 标记不符明确 SerdeError，不静默当空账、
    不静默丢行；写路径遇坏账拒绝覆盖（损坏证据不被抹掉）。
  * 未迁移面（feature-list）行为不变。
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
from agent_stack.contracts.topic import TopicTag            # noqa: E402
from agent_stack.contracts.workstream import Workstream     # noqa: E402
from agent_stack.store.quad import QuadStore                # noqa: E402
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
    store = TopicStore(root=Path(td) / "topics")

    print("[A] topic meta：新写标记 / 旧格式读 / 往返")
    store.create("alpha", "目标", TopicTag())
    meta = json.loads((store.dir("alpha") / "meta.json").read_text("utf-8"))
    check("新写 meta 带 topic.v1 标记", meta.get("_record_type") == "topic.v1",
          str(meta.get("_record_type")))
    check("标记后 load 往返", store.load("alpha").goal == "目标")
    store.set_phase("alpha", "planning")
    check("set_phase 后标记保留",
          json.loads((store.dir("alpha") / "meta.json").read_text("utf-8"))
          .get("_record_type") == "topic.v1")

    write_json(store.dir("legacy") / "meta.json",
               {"name": "legacy", "goal": "旧账", "phase": "running",
                "v2_extra_field": {"keep": True}})
    check("旧格式无标记兼容读", store.load("legacy").phase == "running")
    store.set_phase("legacy", "paused")
    meta = json.loads((store.dir("legacy") / "meta.json").read_text("utf-8"))
    check("旧账触写后补标记且未知字段保留",
          meta.get("_record_type") == "topic.v1"
          and meta.get("v2_extra_field") == {"keep": True}, str(meta))

    print("[B] topic meta：坏账明确报错不吞不覆盖")
    bad = store.dir("broken") / "meta.json"
    bad.parent.mkdir(parents=True, exist_ok=True)
    bad.write_text("{not json", encoding="utf-8")
    check("坏 JSON load 抛 SerdeError",
          raises_serde(lambda: store.load("broken")))
    check("坏 JSON 写路径拒绝覆盖",
          raises_serde(lambda: store.set_phase("broken", "running"))
          and bad.read_text("utf-8") == "{not json")
    write_json(store.dir("badphase") / "meta.json",
               {"name": "badphase", "phase": "totally-bogus"})
    check("phase 值非法抛 SerdeError",
          raises_serde(lambda: store.load("badphase")))
    write_json(store.dir("badtype") / "meta.json",
               {"name": "badtype", "phase": "running", "rev": "3"})
    check("rev 类型非法抛 SerdeError",
          raises_serde(lambda: store.load("badtype")))
    write_json(store.dir("badbool") / "meta.json",
               {"name": "badbool", "phase": "running", "rev": True})
    check("rev=True 不算 int", raises_serde(lambda: store.load("badbool")))
    write_json(store.dir("mismatch") / "meta.json",
               {"name": "mismatch", "phase": "running",
                "_record_type": "quad_unit.v1"})
    check("标记串文件抛 SerdeError",
          raises_serde(lambda: store.load("mismatch")))
    check("不存在 topic 仍旧口径（legacy 占位）",
          store.load("nope").phase == "legacy")

    print("[C] workstreams：行标记 / 坏行不丢")
    store.save_workstreams("alpha", [Workstream(id="w1", topic="alpha"),
                                     Workstream(id="w2", topic="alpha")])
    raw = json.loads((store.dir("alpha") / "workstreams.json")
                     .read_text("utf-8"))
    check("文件带 workstreams.v1 标记",
          raw.get("_record_type") == "workstreams.v1")
    check("每行带 workstream.v1 标记",
          all(r.get("_record_type") == "workstream.v1"
              for r in raw["workstreams"]))
    check("往返读回两行",
          [w.id for w in store.load_workstreams("alpha")] == ["w1", "w2"])
    write_json(store.dir("alpha") / "workstreams.json",
               {"version": 1, "workstreams": [
                   {"id": "old", "topic": "alpha", "state": "pending"}]})
    check("旧格式行兼容读",
          [w.id for w in store.load_workstreams("alpha")] == ["old"])
    write_json(store.dir("alpha") / "workstreams.json",
               {"version": 1, "workstreams": [
                   {"id": "ok", "state": "pending"}, "not-a-row"]})
    check("非 dict 行明确报错不静默丢",
          raises_serde(lambda: store.load_workstreams("alpha")))
    write_json(store.dir("alpha") / "workstreams.json",
               {"version": 1, "workstreams": [
                   {"id": "x", "state": "bogus-state"}]})
    check("state 值非法明确报错",
          raises_serde(lambda: store.load_workstreams("alpha")))

    print("[D] quad unit：标记 / 旧格式 / 坏类型")
    quad = QuadStore(store, "alpha")
    quad.init_root("root", "根目标")
    unit_path = store.dir("alpha") / "nodes" / "root" / "unit.json"
    raw = json.loads(unit_path.read_text("utf-8"))
    check("新写 unit 带 quad_unit.v1 标记",
          raw.get("_record_type") == "quad_unit.v1")
    check("标记后 load 往返", quad.load("root").goal == "根目标")
    quad.update("root", goal="新目标")
    raw = json.loads(unit_path.read_text("utf-8"))
    check("update 后标记保留且 rev 推进",
          raw.get("_record_type") == "quad_unit.v1" and raw["rev"] == 1)
    legacy_unit = dict(raw)
    legacy_unit.pop("_record_type")
    write_json(unit_path, legacy_unit)
    check("旧格式 unit 兼容读", quad.load("root").goal == "新目标")
    write_json(unit_path, {**legacy_unit, "rev": "1"})
    check("unit rev 类型非法抛 SerdeError",
          raises_serde(lambda: quad.load("root")))
    write_json(unit_path, {**legacy_unit, "_record_type": "topic.v1"})
    check("unit 标记串文件抛 SerdeError",
          raises_serde(lambda: quad.load("root")))
    unit_path.write_text("[1,2", encoding="utf-8")
    check("unit 坏 JSON 抛 SerdeError",
          raises_serde(lambda: quad.load("root")))
    listed = quad.list()
    check("list 坏 unit 隔离进 corrupt_units 不砖全树",
          listed == [] and len(quad.corrupt_units) == 1,
          str(getattr(quad, "corrupt_units", None)))

    print("[E] 未迁移面行为不变")
    check("feature-list 缺失仍空账本",
          store.load_feature_list("alpha") == {"version": 1, "features": []})
    check("注册表含四类记录",
          set(serde.registered_records()) >=
          {"topic.v1", "workstream.v1", "workstreams.v1", "quad_unit.v1"},
          str(serde.registered_records()))

print(f"\n通过 {_ok} / 失败 {len(_bad)}")
if _bad:
    print("失败项：" + ", ".join(_bad))
    sys.exit(1)
print("全部通过")
