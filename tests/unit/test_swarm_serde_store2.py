#!/usr/bin/env python3
"""swarm 复用第九批：serde 记录白名单迁移剩余 store 面。

迁移面：delivery_outbox 行 / external_requests 索引（含行）/
handoff 包 / feature-list（含行）/ transcripts 行。
钉住的语义（新闸门配负向测试，AGENTS.md §7.4）：
  * 新写带 ``_record_type`` 标记；旧格式无标记兼容读过校验。
  * 坏 JSON / 坏字段 / 标记串文件明确 SerdeError，不静默当空账、
    写路径拒绝覆盖坏账（损坏证据不被抹掉）。
  * 既有韧性契约保留但留清单：delivery list 坏 hex 行移
    rows/quarantine/ + 墓碑并记 corrupt_rows、queued 坏行
    enqueue 隔离重建、state 不可读（bogus）enqueue 抛错拒绝
    复活、handoff load 坏包回 None、transcripts 坏行跳过计数。
  * session_items 不迁：条目是任意消息形状且已有 sha256 完整性，
    标记会污染回放历史（见报告）。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "src"))

from agent_stack.contracts import HandoffPackage            # noqa: E402
from agent_stack.contracts import serde                     # noqa: E402
from agent_stack.store import delivery_outbox as OUTBOX     # noqa: E402
from agent_stack.store import external_requests as REQ      # noqa: E402
from agent_stack.store import handoff as HF                 # noqa: E402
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
    os.environ["AGENT_STACK_DELIVERY_OUTBOX"] = str(base / "outbox")
    store = TopicStore(root=base / "topics")

    print("[A] delivery_outbox：标记 / 旧格式 / 坏行")
    row = OUTBOX.enqueue("alpha", outcome="succeeded", request_id="r1",
                         reply_to="tg:1", summary="done")
    rid = row["id"]
    raw = json.loads((OUTBOX.root() / "rows" / f"{rid}.json")
                     .read_text("utf-8"))
    check("新写行带 delivery.v1 标记",
          raw.get("_record_type") == "delivery.v1", str(raw)[:120])
    check("enqueue 返回落盘形状（含标记）",
          row.get("_record_type") == "delivery.v1")
    check("load 往返", OUTBOX.load(rid)["summary"] == "done")
    legacy = dict(raw)
    legacy.pop("_record_type")
    write_json(OUTBOX.root() / "rows" / f"{rid}.json", legacy)
    check("旧格式行兼容读", OUTBOX.load(rid)["state"] == "queued")
    claimed = OUTBOX.claim(rid, owner="t")
    raw = json.loads((OUTBOX.root() / "rows" / f"{rid}.json")
                     .read_text("utf-8"))
    check("触写补标记", raw.get("_record_type") == "delivery.v1"
          and claimed is not None)
    write_json(OUTBOX.root() / "rows" / f"{rid}.json",
               {**legacy, "attempts": "3"})
    check("attempts 类型非法抛 SerdeError",
          raises_serde(lambda: OUTBOX.load(rid)))
    write_json(OUTBOX.root() / "rows" / f"{rid}.json",
               {**legacy, "state": "bogus"})
    check("state 值非法抛 SerdeError",
          raises_serde(lambda: OUTBOX.load(rid)))
    # state 不可读 → 墓碑记 unknown：enqueue 抛错拒绝按新行
    # 复活（可能已投递过），坏行隔离证据保留在 quarantine。
    try:
        OUTBOX.enqueue("alpha", outcome="succeeded", request_id="r1",
                       reply_to="tg:1", summary="done")
        bogus_refused = False
    except ValueError:
        bogus_refused = True
    qdir = OUTBOX.root() / "rows" / "quarantine"
    check("state=bogus enqueue 抛错拒绝复活",
          bogus_refused
          and not (OUTBOX.root() / "rows" / f"{rid}.json").exists()
          and list(qdir.glob(f"{rid}.corrupt-*.json"))
          and json.loads((qdir / f"{rid}.tombstone.json")
                         .read_text("utf-8"))["state"] == "unknown")
    write_json(OUTBOX.root() / "rows" / f"{rid}.json",
               {**legacy, "_record_type": "topic.v1"})
    check("标记串文件抛 SerdeError",
          raises_serde(lambda: OUTBOX.load(rid)))
    rows = OUTBOX.list()
    check("list 坏行隔离进 corrupt_rows 不砖全箱",
          rows == [] and len(OUTBOX.corrupt_rows) == 1,
          str(OUTBOX.corrupt_rows))
    # list 已把坏 hex 行移 rows/quarantine/ + 墓碑（原 state
    # queued 可读）；prune 不删隔离证据/墓碑。
    check("list 坏行移 quarantine 并留墓碑",
          not (OUTBOX.root() / "rows" / f"{rid}.json").exists()
          and list(qdir.glob(f"{rid}.corrupt-*.json"))
          and json.loads((qdir / f"{rid}.tombstone.json")
                         .read_text("utf-8"))["state"] == "queued")
    check("prune 不删隔离证据", OUTBOX.prune(days=1) == 0
          and list(qdir.glob(f"{rid}.corrupt-*.json"))
          and (qdir / f"{rid}.tombstone.json").exists())
    row2 = OUTBOX.enqueue("alpha", outcome="succeeded", request_id="r1")
    check("enqueue queued 坏行隔离重建（证据保留）",
          row2["state"] == "queued"
          and list(qdir.glob("*.corrupt-*.json")))
    sent = OUTBOX.save_sent(row2)
    check("sent 副本带标记",
          json.loads(sent.read_text("utf-8")).get("_record_type")
          == "delivery.v1")

    print("[B] external_requests：索引+行标记 / 坏账拒覆盖")
    with REQ.locked(store) as data:
        REQ.add(data, request_id="req-1", topic="alpha", goal="目标",
                reply_to="tg:1", submitted_by="test")
    idx_path = store.root / REQ.INDEX_FILE
    raw = json.loads(idx_path.read_text("utf-8"))
    check("索引带 external_requests.v1 标记",
          raw.get("_record_type") == "external_requests.v1")
    check("请求行带 external_request.v1 标记",
          raw["requests"]["req-1"].get("_record_type")
          == "external_request.v1")
    check("find 往返", REQ.find(store, "req-1")["topic"] == "alpha")
    legacy_idx = {"version": 1, "requests": {
        "old-1": {"request_id": "old-1", "request_key": "old-1",
                  "topic": "beta", "goal_sha256": "x",
                  "reply_to": "", "submitted_by": ""}},
        "topics": {"beta": ["old-1"]}}
    write_json(idx_path, legacy_idx)
    check("旧格式索引兼容读", REQ.find(store, "old-1")["topic"] == "beta")
    with REQ.locked(store) as data:
        REQ.add(data, request_id="req-2", topic="beta", goal="g")
    raw = json.loads(idx_path.read_text("utf-8"))
    check("触写旧行补标记",
          raw["requests"]["old-1"].get("_record_type")
          == "external_request.v1")
    bad_idx = {"version": 1, "requests": {
        "x": {"request_id": "x", "topic": 123}}, "topics": {}}
    write_json(idx_path, bad_idx)
    check("行字段类型非法抛 SerdeError",
          raises_serde(lambda: REQ.find(store, "x")))
    before = idx_path.read_text("utf-8")
    def _locked_write():
        with REQ.locked(store) as data:
            REQ.add(data, request_id="y", topic="t", goal="g")
    check("坏索引 locked 拒绝覆盖",
          raises_serde(_locked_write)
          and idx_path.read_text("utf-8") == before)
    idx_path.write_text("{bad json", encoding="utf-8")
    check("坏 JSON 抛 SerdeError 不当空索引",
          raises_serde(lambda: REQ.for_topic(store, "beta")))

    print("[C] handoff：标记 / 旧格式 / 坏包回 None")
    pkg = HandoffPackage(task_id="task-a", seq=1, role="executor",
                         goal="做完", pending=["下一步"])
    p = HF.save(pkg, base=base / "handoffs")
    raw = json.loads(p.read_text("utf-8"))
    check("新写包带 handoff.v1 标记",
          raw.get("_record_type") == "handoff.v1")
    check("load 往返", HF.load("task-a", base=base / "handoffs").goal
          == "做完")
    legacy_pkg = dict(raw)
    legacy_pkg.pop("_record_type")
    write_json(p, legacy_pkg)
    check("旧格式包兼容读",
          HF.load("task-a", base=base / "handoffs") is not None)
    write_json(p, {**legacy_pkg, "pending": "不是 list"})
    check("pending 类型漂移回 None 不喂坏包",
          HF.load("task-a", base=base / "handoffs") is None)
    write_json(p, {**legacy_pkg, "_record_type": "delivery.v1"})
    check("标记串文件回 None",
          HF.load("task-a", base=base / "handoffs") is None)

    print("[D] feature-list：标记 / 坏账不抹 passing")
    check("缺失仍空账本",
          store.load_feature_list("alpha")
          == {"version": 1, "features": []})
    store.save_feature_list("alpha", {"version": 1, "features": [
        {"id": "f1", "part": "p", "goal": "g", "status": "passing",
         "evidence": "ok", "rounds": 1, "model": "m",
         "verify_commands": [], "requirement_ids": []}]})
    raw = json.loads((store.dir("alpha") / "feature-list.json")
                     .read_text("utf-8"))
    check("账本带 feature_list.v1 标记",
          raw.get("_record_type") == "feature_list.v1")
    check("功能行带 feature.v1 标记",
          raw["features"][0].get("_record_type") == "feature.v1")
    check("load 往返 passing 保留",
          store.load_feature_list("alpha")["features"][0]["status"]
          == "passing")
    write_json(store.dir("alpha") / "feature-list.json",
               {"version": 1, "features": [
                   {"id": "old", "status": "failing"}]})
    check("旧格式账本兼容读",
          store.load_feature_list("alpha")["features"][0]["id"] == "old")
    write_json(store.dir("alpha") / "feature-list.json",
               {"version": 1, "features": [
                   {"id": "x", "status": "done-ish"}]})
    check("status 值非法抛 SerdeError",
          raises_serde(lambda: store.load_feature_list("alpha")))
    before = (store.dir("alpha") / "feature-list.json").read_text("utf-8")
    check("坏账 save 拒绝覆盖",
          raises_serde(lambda: store.save_feature_list(
              "alpha", {"version": 1, "features": []}))
          and (store.dir("alpha") / "feature-list.json")
          .read_text("utf-8") == before)
    (store.dir("alpha") / "feature-list.json").write_text(
        "[1,2", encoding="utf-8")
    check("坏 JSON 抛 SerdeError 不当空账本",
          raises_serde(lambda: store.load_feature_list("alpha")))

    print("[E] transcripts：行标记 / 坏行跳过计数")
    entry = TR.record(base / "topics", "alpha", "slot1", role="executor",
                      driver="cli", prompt="p", output="o", rc=0)
    check("record 返回带 transcript.v1 标记",
          entry.get("_record_type") == "transcript.v1")
    path = TR.transcript_path(base / "topics", "alpha", "slot1")
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"at": "t", "role": "executor",
                             "prompt": "old", "output": "row"}) + "\n")
        fh.write("{bad json\n")
        fh.write(json.dumps({"at": "t", "rc": "zero"}) + "\n")
    rows = TR.entries(base / "topics", "alpha", "slot1")
    check("旧行兼容读、坏行跳过", len(rows) == 2, str(rows))
    check("坏行计数可见", TR.corrupt_count == 2, str(TR.corrupt_count))

    print("[F] 注册表")
    check("注册表含本批六类记录",
          set(serde.registered_records()) >=
          {"delivery.v1", "external_request.v1", "external_requests.v1",
           "handoff.v1", "feature.v1", "feature_list.v1",
           "transcript.v1"},
          str(serde.registered_records()))

print(f"\n通过 {_ok} / 失败 {len(_bad)}")
if _bad:
    print("失败项：" + ", ".join(_bad))
    sys.exit(1)
print("全部通过")
