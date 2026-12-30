#!/usr/bin/env python3
"""诊断数据层 —— 每条结论都必须能回到真实账本，读不到不能装成正常。

为什么测这个文件
----------------
"诊断"最容易变成另一种装饰：一页全绿，看起来很好，实际什么都没检查。
这个文件钉住四件事：

  [A] 形状与纪律：检查项只允许 ok/warn/error/unknown；会红的项必须带
      remedy；计数与列表一致；读不到的字段是 null / unknown，不是 0。
  [B] 坏数据真的能被看见：坏 meta、坏事件行、坏工作流账、坏转录行、
      陈旧 .tmp 都会变成对应检查项的证据。
  [C] 依赖树：未知依赖、缺失子节点、显式环、隐式父等子死锁、不可达 Unit。
  [D] 交付与回执：manifest 哈希/字节校验、死信回执。
  [E] 深度追踪：主题/Unit/会话/介入/转录/回执合并成升序时间轴。
  [F] 只读：跑一次诊断不能在数据目录里新建任何文件或目录。

全程临时目录，不启 HTTP、不调模型、不碰真 ~/topics。
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "src"))

_ok = 0
_bad: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    global _ok
    if cond:
        _ok += 1
        print(f"  ✓ {name}")
    else:
        _bad.append(name)
        print(f"  ✗ {name}　{detail}")


tmp = tempfile.mkdtemp(prefix="diagnostics-")
os.environ["AGENT_STACK_HOME"] = tmp
os.environ["AGENT_STACK_TOPICS"] = str(Path(tmp) / "topics")
os.environ["AGENT_STACK_LIFE_DIR"] = str(Path(tmp) / "life")
os.environ["AGENT_STACK_DELIVERABLES"] = str(Path(tmp) / "deliverables")
os.environ["AGENT_STACK_DELIVERY_OUTBOX"] = str(Path(tmp) / "delivery-outbox")
for _sub in ("topics", "life"):
    (Path(tmp) / _sub).mkdir(parents=True, exist_ok=True)

if sys.platform == "win32":
    # 显式把 LOCALAPPDATA 指到隔离临时目录，避免直接跑脚本时读到真实机器的
    # 服务状态/缓存（run-local 也会隔离，这里让单文件直跑同样确定）。
    # 只读 status 不应创建服务目录（src 已在 5b638a8 改为 create=False），
    # 因此这里不再预热 mkdir；只读基线断言仍严格比较整个临时 HOME。
    os.environ["LOCALAPPDATA"] = str(Path(tmp) / "AppData" / "Local")

try:
    from agent_stack.apps import console as C
    from agent_stack.apps import diagnostics as D
    from agent_stack.ops import engine as EN
    from agent_stack.store import delivery_outbox as OUT
    from agent_stack.store.quad import QuadStore
    from agent_stack.store.topic import TopicStore, tag_for

    st = TopicStore(Path(tmp) / "topics")

    # ── [A] 形状与纪律 ──────────────────────────────────────
    print("\n[A] 形状与纪律")
    st.create("healthy", "一个健康的主题", tag_for("human"))
    st.set_phase("healthy", "running")
    (st.dir("healthy") / "events.jsonl").write_text(
        json.dumps({"event": "topic.step"}, ensure_ascii=False) + "\n", encoding="utf-8")
    before = {p.as_posix() for p in Path(tmp).rglob("*")}
    snap = D.snapshot(st)
    after = {p.as_posix() for p in Path(tmp).rglob("*")}
    check("[A] 返回 ok/verdict/counts/checks/topics",
          snap.get("ok") is True and snap.get("verdict") in D.LEVELS
          and isinstance(snap.get("checks"), list) and isinstance(snap.get("topics"), list),
          str(snap.keys()))
    levels = {c.get("level") for c in snap["checks"]}
    check("[A] 检查等级只在四态内", levels <= set(D.LEVELS), str(levels))
    check("[A] 会红的检查都写了 remedy",
          all(c.get("remedy") for c in snap["checks"] if c["level"] in ("warn", "error")),
          str([c["id"] for c in snap["checks"]
               if c["level"] in ("warn", "error") and not c.get("remedy")]))
    check("[A] 每项都有来源与标题",
          all(c.get("source") and c.get("title") for c in snap["checks"]), "")
    counted = sum(snap["counts"].values())
    check("[A] counts 合计 == 检查项数", counted == len(snap["checks"]),
          f"{counted} != {len(snap['checks'])}")
    check("[A] 资源读不到时是 null 而不是 0",
          snap["resources"].get("mem_avail_mb") is None
          or isinstance(snap["resources"]["mem_avail_mb"], int),
          str(snap["resources"].get("mem_avail_mb")))
    check("[A] 只读：诊断没有新建任何文件/目录", before == after,
          str(sorted(after - before))[:200])
    ids = {c.get("id") for c in snap["checks"]}
    check("[A] 备份/待人工/模型调用三项都在",
          {"store.backup", "state.needs_human", "capacity.model"} <= ids,
          str(sorted(ids)))

    with patch.object(EN, "resolve", return_value={
            "engine": "flow", "unit": "agent-flow.service", "running": True,
            "degraded": False, "why": ""}), \
            patch.object(EN, "holder", return_value={
                "loop": "flow", "pid": os.getpid(), "at": "now"}):
        lease_snap = D.snapshot(st)
    lease_check = next(c for c in lease_snap["checks"]
                       if c["id"] == "engine.lease")
    check("[A] 匹配的 lease 文件记录不会伪装成内核锁已持有",
          lease_check["level"] == "unknown"
          and "flock" in lease_check["summary"],
          str(lease_check))

    # ── [B] 坏数据真的能被看见 ───────────────────────────────
    print("\n[B] 坏数据被发现")
    st.create("broken", "坏账本主题", tag_for("human"))
    st.set_phase("broken", "running")
    (st.dir("broken") / "meta.json").write_text("{not json", encoding="utf-8")
    st.create("badlines", "坏行主题", tag_for("human"))
    st.set_phase("badlines", "running")
    (st.dir("badlines") / "events.jsonl").write_text(
        '{"event":"a"}\n{broken\n', encoding="utf-8")
    (st.dir("badlines") / "workstreams.json").write_text("{broken", encoding="utf-8")
    tr = st.dir("badlines") / "transcripts"
    tr.mkdir(parents=True, exist_ok=True)
    (tr / "x.jsonl").write_text('{"at":"2026-12-12 00:00:00","kind":"session",'
                                '"role":"executor"}\nnot-json\n', encoding="utf-8")
    (tr / "y.jsonl").write_text('{"at":"2026-12-12 00:00:01","prompt":"p"}\n',
                                encoding="utf-8")
    stale_tmp = st.dir("badlines") / "meta.json.tmp"
    stale_tmp.write_text("leftover", encoding="utf-8")
    old = time.time() - 3600
    os.utime(stale_tmp, (old, old))
    snap = D.snapshot(st)
    by_id = {c["id"]: c for c in snap["checks"]}
    check("[B] 坏 meta.json → store.meta 报错",
          by_id["store.meta"]["level"] == "error"
          and any("broken" in str(x) for x in by_id["store.meta"]["evidence"]),
          str(by_id["store.meta"]))
    check("[B] 坏事件行被计数",
          by_id["store.events"]["level"] == "warn"
          and "badlines" in json.dumps(by_id["store.events"], ensure_ascii=False), "")
    check("[B] 坏工作流账被计数", by_id["store.files"]["level"] == "warn",
          str(by_id["store.files"]))
    check("[B] 坏转录行 + 结构漂移被计数",
          by_id["transcripts.integrity"]["level"] == "warn"
          and "badlines" in json.dumps(by_id["transcripts.integrity"], ensure_ascii=False), "")
    check("[B] 陈旧 .tmp 被列出", by_id["store.tmp"]["level"] == "warn"
          and "meta.json.tmp" in json.dumps(by_id["store.tmp"], ensure_ascii=False), "")
    check("[B] 主题行带 meta_error", any(t["name"] == "broken" and t.get("meta_error")
                                         for t in snap["topics"]), "")
    check("[B] 有错误时总判定为 error", snap["verdict"] == "error", snap["verdict"])

    # ── [C] 依赖树 ─────────────────────────────────────────
    print("\n[C] 依赖树：未知依赖、缺子节点、环、不可达")
    st.create("dag-t", "依赖树主题", tag_for("human"))
    st.set_phase("dag-t", "running", engine_version="quad_step_v1", unit_id="root")
    qs = QuadStore(st, "dag-t")
    qs.init_root("root", "依赖树主题")
    qs.create_children("root", [
        {"unit_id": "a", "name": "A", "goal": "A"},
        {"unit_id": "b", "name": "B", "goal": "B"},
    ])
    root_p = qs.root / "root" / "unit.json"
    root_d = json.loads(root_p.read_text(encoding="utf-8"))
    root_d["children_ids"] = ["a", "b", "ghost-child"]
    root_p.write_text(json.dumps(root_d, ensure_ascii=False), encoding="utf-8")
    a_p = qs.root / "a" / "unit.json"
    a_d = json.loads(a_p.read_text(encoding="utf-8"))
    a_d["depends_on"] = ["ghost-dep"]
    a_p.write_text(json.dumps(a_d, ensure_ascii=False), encoding="utf-8")
    snap = D.snapshot(st)
    by_id = {c["id"]: c for c in snap["checks"]}
    check("[C] 未知依赖被报（error）", by_id["dag.dependencies"]["level"] == "error"
          and "ghost-dep" in json.dumps(by_id["dag.dependencies"], ensure_ascii=False), "")
    check("[C] 缺失子节点被报（error）", by_id["dag.tree"]["level"] == "error"
          and "ghost-child" in json.dumps(by_id["dag.tree"], ensure_ascii=False), "")

    st.create("cycle-t", "显式环", tag_for("human"))
    st.set_phase("cycle-t", "running", engine_version="quad_step_v1", unit_id="root")
    qc = QuadStore(st, "cycle-t")
    qc.init_root("root", "显式环")
    qc.create_children("root", [
        {"unit_id": "x", "name": "X", "goal": "X"},
        {"unit_id": "y", "name": "Y", "goal": "Y"},
    ])
    for uid, dep in (("x", "y"), ("y", "x")):
        p = qc.root / uid / "unit.json"
        d = json.loads(p.read_text(encoding="utf-8"))
        d["depends_on"] = [dep]
        p.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
    snap = D.snapshot(st)
    by_id = {c["id"]: c for c in snap["checks"]}
    check("[C] 显式依赖环被报（error）", by_id["dag.cycles"]["level"] == "error"
          and "cycle-t" in json.dumps(by_id["dag.cycles"], ensure_ascii=False), "")

    st.create("implicit-t", "隐式死锁", tag_for("human"))
    st.set_phase("implicit-t", "running", engine_version="quad_step_v1", unit_id="root")
    qi = QuadStore(st, "implicit-t")
    qi.init_root("root", "隐式死锁")
    qi.create_children("root", [{"unit_id": "kid", "name": "K", "goal": "K"}])
    kp = qi.root / "kid" / "unit.json"
    kd = json.loads(kp.read_text(encoding="utf-8"))
    kd["depends_on"] = ["root"]
    kp.write_text(json.dumps(kd, ensure_ascii=False), encoding="utf-8")
    snap = D.snapshot(st)
    by_id = {c["id"]: c for c in snap["checks"]}
    check("[C] 隐式父等子死锁被报（error）",
          by_id["dag.cycles"]["level"] == "error"
          and "implicit-t" in json.dumps(by_id["dag.cycles"], ensure_ascii=False), "")

    # ── [D] 交付与回执 ──────────────────────────────────────
    print("\n[D] 交付包哈希与死信回执")
    st.create("done-t", "已交付主题", tag_for("human"))
    st.set_phase("done-t", "closed")
    dlv = Path(tmp) / "deliverables" / "done-t"
    (dlv / "files").mkdir(parents=True, exist_ok=True)
    body = b"# report\nok\n"
    (dlv / "files" / "report.md").write_bytes(body)
    (dlv / "manifest.json").write_text(json.dumps({
        "topic": "done-t", "files": [{
            "path": "files/report.md", "bytes": len(body),
            "sha256": hashlib.sha256(body).hexdigest()}]}, ensure_ascii=False),
        encoding="utf-8")
    snap = D.snapshot(st)
    by_id = {c["id"]: c for c in snap["checks"]}
    check("[D] 完整交付包校验通过", by_id["delivery.files"]["level"] == "ok",
          str(by_id["delivery.files"]))
    (dlv / "files" / "report.md").write_bytes(b"# tampered\n")   # 字节与哈希都不符
    snap = D.snapshot(st)
    by_id = {c["id"]: c for c in snap["checks"]}
    check("[D] 篡改后的交付文件被抓（error）",
          by_id["delivery.files"]["level"] == "error"
          and "done-t" in json.dumps(by_id["delivery.files"], ensure_ascii=False), "")
    OUT.enqueue("done-t", outcome="succeeded", request_id="r1", reply_to="demo")
    row = OUT.list(state=OUT.QUEUED, limit=1)[0]
    _claimed = OUT.claim(row["id"], owner="diagnostics-test")
    OUT.mark_dead(row["id"], "reply_to unreachable",
                  lease_token=_claimed["delivery_lease"]["token"])
    snap = D.snapshot(st)
    by_id = {c["id"]: c for c in snap["checks"]}
    check("[D] 死信回执被抓（error）", by_id["delivery.outbox"]["level"] == "error"
          and "reply_to unreachable" in json.dumps(by_id["delivery.outbox"],
                                                   ensure_ascii=False), "")

    # ── [E] 深度追踪 ───────────────────────────────────────
    print("\n[E] 深度追踪：六路账本合并")
    st.create("trace-t", "追踪主题", tag_for("human"))
    st.set_phase("trace-t", "running", engine_version="quad_step_v1", unit_id="root")
    qt = QuadStore(st, "trace-t")
    qt.init_root("root", "追踪主题")
    qt.create_children("root", [{"unit_id": "u1", "name": "U1", "goal": "U1"}])
    qt.append_event("root", {"event": "unit.phase", "to": "MICRO_PLANNING"})
    qt.append_event("u1", {"event": "unit.task.completed", "task_id": "t1"})
    st.append_event("trace-t", {"event": "topic.step"})
    (st.dir("trace-t") / "sessions.json").write_text(json.dumps({"sessions": {
        "root:u1:e0:executor": [{"id": "s1", "model": "m1", "note": "new",
                                 "at": "2026-12-12 00:00:01"}]}}), encoding="utf-8")
    iv = st.dir("trace-t") / "interventions"
    iv.mkdir(parents=True, exist_ok=True)
    (iv / "iv1.json").write_text(json.dumps({
        "scope": "plan", "prompt": "补充证据", "created_at": "2026-12-12 00:00:02"}),
        encoding="utf-8")
    tr2 = st.dir("trace-t") / "transcripts"
    tr2.mkdir(parents=True, exist_ok=True)
    (tr2 / "root__u1__e0__executor.jsonl").write_text(json.dumps({
        "at": "2026-12-12 00:00:03", "kind": "session", "role": "executor",
        "model": "m1", "rc": 0}, ensure_ascii=False) + "\n", encoding="utf-8")
    OUT.enqueue("trace-t", outcome="succeeded", request_id="tr", reply_to="x")
    trace = C.topic_trace(st, "trace-t")
    srcs = set((trace.get("sources") or {}).keys())
    check("[E] 追踪返回 ok 且六路来源齐全",
          trace.get("ok") is True
          and {"topic", "unit", "session", "human", "transcript", "delivery"} <= srcs,
          str(srcs))
    rows = trace.get("rows") or []
    check("[E] 没有时间戳的行不出现",
          rows and all(r.get("ts") for r in rows), str(rows[:2]))
    check("[E] 行按时间升序", [r["ts"] for r in rows] == sorted(r["ts"] for r in rows), "")
    check("[E] Unit 事件带 unit_id",
          any(r["source"] == "unit" and r["unit_id"] in ("root", "u1") for r in rows), "")
    check("[E] 不存在的主题诚实报错",
          C.topic_trace(st, "no-such-topic").get("ok") is False, "")

    # ── [F] 准入快照 ───────────────────────────────────────
    print("\n[F] 准入快照（只读）")
    from agent_stack.runtime import capacity as CAP
    adm = CAP.admission_snapshot()
    check("[F] 准入快照包含活跃/槽总量/等待者",
          all(k in adm for k in ("active", "budget", "waiters",
                                 "design_budget_mb", "session_mb", "api")), str(adm))
    check("[F] 计数都是非负整数",
          all(isinstance(adm[k], int) and adm[k] >= 0
              for k in ("active", "budget", "waiters")), str(adm))
finally:
    for _k in ("AGENT_STACK_HOME", "AGENT_STACK_TOPICS", "AGENT_STACK_LIFE_DIR",
               "AGENT_STACK_DELIVERABLES", "AGENT_STACK_DELIVERY_OUTBOX"):
        os.environ.pop(_k, None)
    shutil.rmtree(tmp, ignore_errors=True)

print("\n" + "=" * 60)
print(f"通过 {_ok} / 失败 {len(_bad)}")
if _bad:
    print("失败项：" + "、".join(_bad))
    sys.exit(1)
print("全部通过")
