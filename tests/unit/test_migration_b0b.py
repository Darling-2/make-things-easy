#!/usr/bin/env python3
"""B0b 契约层字段迁移（W2）—— 旧 shape 兼容 + round-trip + 可重入 + downgrade。

这个文件钉的是迁移语义：
  [A] 旧 shape fixture（不含任何新字段的 v6.24 形状）经 store 创建/加载
      路径读回 → 新字段全部为默认值、既有字段保真。
  [B] round-trip：带新字段的 Topic/Workstream → to_dict → from_dict → 相等。
  [C] 迁移可重入：save→load→save ×3 后 canonical JSON 逐字节稳定
      （FakeClock 固定时钟，排除 updated_at 的正常刷新干扰）。
  [D] downgrade 模拟：带新字段的 dict 删掉全部新键 → from_dict →
      既有字段保真、不炸（contracts/base.py 的只取认识字段机制）。

全程临时目录，零模型调用。机制依据 contracts/base.py：`_from_dict` 只取
自己认识的字段、缺的用默认值——这就是"只增不改"能向后兼容的全部理由。
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
from datetime import datetime
from pathlib import Path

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


tmp = tempfile.mkdtemp(prefix="migration-b0b-")
os.environ["AGENT_STACK_HOME"] = tmp
os.environ["AGENT_STACK_TOPICS"] = os.path.join(tmp, "topics")
os.environ["AGENT_STACK_TEST"] = "1"
os.makedirs(os.environ["AGENT_STACK_TOPICS"], exist_ok=True)

from agent_stack.contracts.topic import Topic, TopicTag  # noqa: E402
from agent_stack.contracts.workstream import Workstream  # noqa: E402
from agent_stack.ports import clock as CLOCK  # noqa: E402
from agent_stack.store.topic import TopicStore  # noqa: E402

FIXTURE = ROOT / "tests" / "fixtures" / "old-topic"

#: B0b 新字段清单（任务书 §3）。测试用它删键（downgrade）与验默认值。
TOPIC_NEW_FIELDS = [
    "unit_id", "root_topic_id", "unit_kind", "depth", "control_state",
    "resume_phase", "terminal_outcome", "rev", "children", "blackboard",
    "epoch", "escalation_round", "repair_round", "plan_fp",
    "plan_fp_history", "planner_phase", "degraded", "budget",
    "budget_state", "suspend_ts", "total_units", "skeleton_version",
    "skeleton_hash", "roster",
]
WORKSTREAM_NEW_FIELDS = [
    "unit_id", "role_phase", "control_state", "resume_phase",
    "terminal_outcome", "rev", "dispatch_id", "dispatch_pins",
    "digest_ref", "contract_pins", "supplement_rounds", "rework_round",
    "promoted_to_topic_id",
]


def canonical(obj) -> bytes:
    """canonical 序列化：sorted keys、定长分隔符。逐字节对比用。"""
    return json.dumps(obj, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":")).encode("utf-8")


try:
    # ── [A] 旧 shape fixture 经 store 路径读回 ─────────────────
    print("\n[A] 旧 shape fixture（无任何新字段）经 store 创建/加载读回")

    # fixture 自身不许含新键（fixture 腐化会让 [A] 变成假绿）
    meta_raw = json.loads((FIXTURE / "meta.json").read_text(encoding="utf-8"))
    ws_raw = json.loads((FIXTURE / "workstreams.json").read_text(encoding="utf-8"))
    check("fixture meta 不含任何 B0b 新字段",
          not (set(meta_raw) & set(TOPIC_NEW_FIELDS)),
          str(set(meta_raw) & set(TOPIC_NEW_FIELDS)))
    check("fixture workstream 行不含任何 B0b 新字段",
          not (set(ws_raw["workstreams"][0]) & set(WORKSTREAM_NEW_FIELDS)),
          str(set(ws_raw["workstreams"][0]) & set(WORKSTREAM_NEW_FIELDS)))

    # 把旧 shape 文件放进 store 目录，走 store.load / load_workstreams
    tdir = Path(os.environ["AGENT_STACK_TOPICS"]) / "old-shape-topic"
    tdir.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(FIXTURE / "meta.json", tdir / "meta.json")
    shutil.copyfile(FIXTURE / "workstreams.json", tdir / "workstreams.json")

    store = TopicStore()
    t_old = store.load("old-shape-topic")
    expected_meta = dict(Topic().to_dict())
    expected_meta.update(meta_raw)
    # tag 是嵌套契约：旧 shape 的 tag 没有 request_id/reply_to，
    # 读回时由 TopicTag.from_dict 补默认；期望值也要走同一条归一。
    expected_meta["tag"] = TopicTag.from_dict(expected_meta["tag"]).to_dict()
    check("旧 shape meta 读回：既有字段保真 + 新字段补默认（整体相等）",
          t_old.to_dict() == expected_meta,
          f"diff={ {k: (t_old.to_dict().get(k), expected_meta.get(k)) for k in set(t_old.to_dict()) | set(expected_meta) if t_old.to_dict().get(k) != expected_meta.get(k)} }")
    check("Topic 新字段默认值逐项核对",
          all(getattr(t_old, f) == getattr(Topic(), f) for f in TOPIC_NEW_FIELDS))
    check("既有字段保真抽查（phase/closed_reason/rounds/auto_retries）",
          t_old.phase == "closed" and t_old.closed_reason == "终审通过"
          and t_old.rounds == {"planning": 2, "executing": 3, "final_review": 1}
          and t_old.auto_retries == 0)
    check("tag 形状保真（origin/submitted_by/channel）",
          t_old.tag == TopicTag(origin="human", submitted_by="local-user",
                                channel="cli", note=""))

    wss_old = store.load_workstreams("old-shape-topic")
    check("旧 shape workstreams 读回：恰好 1 行", len(wss_old) == 1,
          f"got {len(wss_old)}")
    ws_old = wss_old[0]
    expected_row = dict(Workstream().to_dict())
    expected_row.update(ws_raw["workstreams"][0])
    check("旧 shape workstream 读回：既有字段保真 + 新字段补默认（整体相等）",
          ws_old.to_dict() == expected_row)
    check("Workstream 新字段默认值逐项核对",
          all(getattr(ws_old, f) == getattr(Workstream(), f)
              for f in WORKSTREAM_NEW_FIELDS))
    check("既有 workstream 字段保真抽查（state/rounds/write_set）",
          ws_old.state == "done" and ws_old.rounds == 2
          and ws_old.write_set == ["docs/notes.md"])

    # 另一条 store 创建路径：create() → load() 新字段也全是默认值
    t_new = store.create("fresh-via-create", "验证 create 路径补默认", TopicTag())
    check("store.create() → load() 新字段全默认",
          all(getattr(t_new, f) == getattr(Topic(), f)
              for f in TOPIC_NEW_FIELDS))
    check("store.create() 既有行为不变（phase=received）",
          t_new.phase == "received" and t_new.goal == "验证 create 路径补默认")

    # ── [B] round-trip：带新字段 → to_dict → from_dict → 相等 ──
    print("\n[B] round-trip（dataclass == 语义，含 dict/list 字段）")
    t_full = Topic(
        name="rt-topic", goal="往返测试", phase="executing",
        tag=TopicTag(origin="autonomous", submitted_by="w2", channel="conductor"),
        rounds={"executing": 2},
        parent="p-root", finding_id="f-1", closed_reason="",
        # B0b 新字段：全部给非默认值
        unit_id="u-topic-0001", root_topic_id="u-root-1",
        unit_kind="container", depth=2, control_state="paused",
        resume_phase="executing", terminal_outcome="partial", rev=3,
        children=["child-a", "child-b"], blackboard="bb-ref",
        epoch=2, escalation_round=1, repair_round=1,
        plan_fp="fp-123", plan_fp_history=["fp-120", "fp-121"],
        planner_phase="head", degraded=["checker"],
        budget={"max_calls": 10, "max_tokens": 50000,
                "max_active_wall_h": 4.0, "max_total_units": 8},
        budget_state="soft", suspend_ts=1731849600.0,
        total_units=5, skeleton_version=1, skeleton_hash="abc123",
        roster=[{"unit_id": "u-2", "role": "executor"}],
    )
    t_back = Topic.from_dict(t_full.to_dict())
    check("Topic round-trip 相等（frozen dataclass ==，含 dict/list）",
          t_back == t_full)
    check("Topic to_dict 含全部新键",
          set(TOPIC_NEW_FIELDS) <= set(t_full.to_dict()))

    ws_full = Workstream(
        id="p1", topic="rt-topic", part="往返部分", agent="executor",
        write_set=["docs/a.md"], state="reviewing", rounds=1,
        # B0b 新字段：全部给非默认值
        unit_id="u-ws-0001", role_phase="executor",
        control_state="active", resume_phase="reviewing",
        terminal_outcome="succeeded", rev=1,
        dispatch_id="d-0001", dispatch_pins={"path": "docs/a.md"},
        digest_ref="digest-0001", contract_pins={"r1": "p1"},
        supplement_rounds=1, rework_round=1,
        promoted_to_topic_id="t-promoted",
    )
    ws_back = Workstream.from_dict(ws_full.to_dict())
    check("Workstream round-trip 相等（含 dict/list 字段）",
          ws_back == ws_full)
    check("Workstream to_dict 含全部新键",
          set(WORKSTREAM_NEW_FIELDS) <= set(ws_full.to_dict()))

    # ── [C] 迁移可重入：save→load→save ×3 逐字节稳定 ───────────
    print("\n[C] 迁移可重入（×3 幂等，canonical dumps 对比）")
    # 固定时钟：set_phase/save_workstreams 都会刷 updated_at，不钉时钟
    # 字节稳定会被"正常的账本刷新"污染。FakeClock 是任务书 W1 同款手法。
    CLOCK.set_default(CLOCK.FakeClock(datetime(2026, 11, 17, 12, 0, 0)))
    try:
        # Topic：先走 store.create() 建账，再用 store.set_phase(**extra) 把
        # 新字段值写进 meta.json（store 写路径；本批新字段没有专门写入口）
        store.create("rt-topic", "往返测试", t_full.tag)
        rt_dir = Path(os.environ["AGENT_STACK_TOPICS"]) / "rt-topic"
        t_vals = {f: getattr(t_full, f) for f in TOPIC_NEW_FIELDS}
        digests: list[bytes] = []
        raw_digests: list[bytes] = []
        for i in range(3):
            store.set_phase("rt-topic", t_full.phase, **t_vals)
            t_c = store.load("rt-topic")
            digests.append(canonical(t_c.to_dict()))
            raw_digests.append((rt_dir / "meta.json").read_bytes())
        check("meta.json canonical ×3 逐字节稳定",
              digests[0] == digests[1] == digests[2])
        check("meta.json 原始文件 ×3 逐字节稳定",
              raw_digests[0] == raw_digests[1] == raw_digests[2])
        check("×3 后新字段值不漂移（rev/depth/children 原值）",
              t_c.rev == 3 and t_c.depth == 2
              and t_c.children == ["child-a", "child-b"]
              and t_c.budget.get("max_tokens") == 50000
              and isinstance(t_c.budget, dict))

        # Workstream：save_workstreams 走 to_dict 全量落盘
        ws_vals = dict(ws_full.to_dict())
        ws_digests: list[bytes] = []
        ws_raw_digests: list[bytes] = []
        for i in range(3):
            store.save_workstreams("rt-topic",
                                   [Workstream.from_dict(ws_vals)])
            rows = store.load_workstreams("rt-topic")
            ws_digests.append(canonical([r.to_dict() for r in rows]))
            ws_raw_digests.append((rt_dir / "workstreams.json").read_bytes())
        check("workstreams.json canonical ×3 逐字节稳定",
              ws_digests[0] == ws_digests[1] == ws_digests[2])
        check("workstreams.json 原始文件 ×3 逐字节稳定",
              ws_raw_digests[0] == ws_raw_digests[1] == ws_raw_digests[2])
        check("×3 后 workstream 新字段值不漂移（rev/dispatch_pins/roster 型）",
              rows[0].rev == 1 and rows[0].dispatch_pins == {"path": "docs/a.md"}
              and isinstance(rows[0].contract_pins, dict))
    finally:
        from agent_stack.ports.clock import SystemClock
        CLOCK.set_default(SystemClock())

    # ── [D] downgrade 模拟：删掉全部新键再读 ───────────────────
    print("\n[D] downgrade 模拟（带新字段的 dict 删全部新键 → from_dict）")
    d_meta = t_full.to_dict()
    for f in TOPIC_NEW_FIELDS:
        d_meta.pop(f, None)
    t_down = Topic.from_dict(d_meta)
    check("downgrade Topic：不炸且既有字段保真",
          t_down == Topic(
              name="rt-topic", goal="往返测试", phase="executing",
              tag=TopicTag(origin="autonomous", submitted_by="w2",
                           channel="conductor"),
              rounds={"executing": 2}, parent="p-root", finding_id="f-1"))
    check("downgrade Topic：新字段回落默认值",
          all(getattr(t_down, f) == getattr(Topic(), f)
              for f in TOPIC_NEW_FIELDS))

    d_row = ws_full.to_dict()
    for f in WORKSTREAM_NEW_FIELDS:
        d_row.pop(f, None)
    ws_down = Workstream.from_dict(d_row)
    check("downgrade Workstream：不炸且既有字段保真",
          ws_down == Workstream(
              id="p1", topic="rt-topic", part="往返部分", agent="executor",
              write_set=["docs/a.md"], state="reviewing", rounds=1))
    check("downgrade Workstream：新字段回落默认值",
          all(getattr(ws_down, f) == getattr(Workstream(), f)
              for f in WORKSTREAM_NEW_FIELDS))

    # fixture 整个走一遍 downgrade：旧文件删键后照读
    d_fix = dict(meta_raw)
    for f in TOPIC_NEW_FIELDS:
        d_fix.pop(f, None)
    t_fix = Topic.from_dict(d_fix)
    check("旧 shape fixture 直读 from_dict：不炸、字段保真",
          t_fix.name == "old-shape-topic" and t_fix.phase == "closed"
          and all(getattr(t_fix, f) == getattr(Topic(), f)
                  for f in TOPIC_NEW_FIELDS))
except Exception as _e:
    import traceback as _tb
    check("[全节] 跑崩", False,
          f"{type(_e).__name__}: {_e} || {_tb.format_exc()[-400:]}")

# [E] 未知字段保真：新版字段被旧版读—改—写不丢（前向兼容）
try:
    from agent_stack.contracts.records import Event
    from agent_stack.contracts.topic import Topic as _Topic
    from agent_stack.contracts.unit import QuadUnit
    from agent_stack.contracts.workstream import Workstream as _Ws
    _t = _Topic.from_dict({"name": "x", "future_field": {"a": 1},
                           "tag": {"origin": "human",
                                   "future_tag": "y"}})
    check("[E] Topic 未知字段（含嵌套 tag）to_dict 写回",
          _t.to_dict()["future_field"] == {"a": 1}
          and _t.to_dict()["tag"]["future_tag"] == "y")
    _w = _Ws.from_dict({"id": "p1", "future_ws": 3})
    check("[E] Workstream 未知字段 to_dict 写回",
          _w.to_dict()["future_ws"] == 3)
    _u = QuadUnit("u", "t", None, "g", extra={"phase": "FAILED",
                                              "future": 1})
    check("[E] QuadUnit extra 不冒充已知字段",
          _u.to_dict()["phase"] == "INIT"
          and _u.to_dict()["future"] == 1)
    _e = Event.from_dict({"event": "x", "payload": {"a": 1}, "rc": 2})
    check("[E] Event 嵌套 payload 与扁平键并存保真",
          _e.payload == {"a": 1, "rc": 2}, str(_e.payload))
except Exception as _e:
    import traceback as _tb
    check("[E] 跑崩", False,
          f"{type(_e).__name__}: {_e} || {_tb.format_exc()[-400:]}")

print("\n" + "=" * 60)
print(f"通过 {_ok} / 失败 {len(_bad)}")
if _bad:
    print("失败项：" + "、".join(_bad))
    sys.exit(1)
print("全部通过")
