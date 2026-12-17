#!/usr/bin/env python3
"""证据死端出口 + 事件去重单测 —— 2026-11-22 深检实锤缺口的钉面。

钉住的行为（判据=9 个僵尸容器必须得到出口，账本不再每 tick 刷洪峰）：
  [A] evidence_missing 首次留痕一次：同一缺失第二拍不再重发事件（原实现
      每 tick 一条，9 容器 × 2s 一拍 = 4.8 万条/天）。
  [B] 补探索 nudge：缺 digest 超过 EVIDENCE_NUDGE1_S → 回 EXPLORING +
      重派 _explore_one（supplement 同款），evidence.nudge 留痕。
  [C] 死线隔离：两次补探索后仍缺 → quarantined（degraded=contract_evidence）
      ——诚实终态，owner 可恢复，不再永久 STAY。
  [D] 契约违规回注：提案被确定性闸拒绝后，下一轮提示携带上一轮违规明细与
      方言示例（原实现每轮重发同一静态提示——E2E 实锤 3 轮同错→隔离）。
  [E] wait_children 去重：子容器集合不变不重发，集合变化才记 + 周期心跳。
  [F] resume.deferred 节流：冷却中 topic 30 分钟最多留痕一条（原实现
      4800+ 条/天）。

fresh tempfile + 显式 store root；全程零真模型调用。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "src"))

os.environ.setdefault("AGENT_STACK_TEST", "1")
_HOME = tempfile.mkdtemp(prefix="evx-home-")
os.environ["AGENT_STACK_HOME"] = _HOME
os.environ["AGENT_STACK_TOPICS"] = str(Path(_HOME) / "topics")

import agent_stack.flow.unit_runner as UR  # noqa: E402
from agent_stack.contracts import Workstream, WorkstreamState  # noqa: E402
from agent_stack.contracts.ag_contract import contract_key  # noqa: E402
from agent_stack.flow import intake  # noqa: E402
from agent_stack.flow.blackboard import Blackboard  # noqa: E402
from agent_stack.flow.unit_runner import UnitContext  # noqa: E402
from agent_stack.store.topic import TopicStore, tag_for  # noqa: E402

_ok = 0
_bad: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> bool:
    global _ok
    if cond:
        _ok += 1
        print(f"  ✓ {name}")
    else:
        _bad.append(name)
        print(f"  ✗ {name}　{detail}")
    return bool(cond)


def summary() -> int:
    print("\n" + "=" * 50)
    print(f"通过 {_ok} / 失败 {len(_bad)}")
    if _bad:
        print("失败项：" + ", ".join(_bad))
        return 1
    return 0


def events(store: TopicStore, name: str) -> list[dict]:
    p = Path(store.dir(name)) / "events.jsonl"
    if not p.is_file():
        return []
    out = []
    for ln in p.read_text(encoding="utf-8", errors="replace").splitlines():
        if ln.strip():
            try:
                out.append(json.loads(ln))
            except Exception:
                pass
    return out


class FakeLLM:
    """complete_json 替身：按脚本逐次返回，记录每次收到的提示词。"""

    def __init__(self, replies: list):
        self.replies = list(replies)
        self.prompts: list[str] = []

    def complete_json(self, prompt: str, **_k):
        self.prompts.append(str(prompt))
        return self.replies.pop(0) if self.replies else {}


def mk_container(store: TopicStore, name: str, *, plan: dict | None = None,
                 phase: str = "interface_refining") -> None:
    store.create(name, "证据死端出口测试目标",
                 tag_for("human", submitted_by="evx-test"))
    store.set_phase(name, phase, unit_id=f"uid-{name}", unit_kind="container",
                    depth=0, root_topic_id=name)
    if plan is not None:
        (Path(store.dir(name)) / "unit_plan.json").write_text(
            json.dumps(plan, ensure_ascii=False), encoding="utf-8")


def base_plan() -> dict:
    key = contract_key("u1", "u2", "iface_x")
    return {
        "version": 2, "skeleton_version": 2,
        "requirements": [], "explorers": [], "children": [],
        "units": [
            {"unit_kind": "workstream", "name": "p1", "goal": "提供数据",
             "unit_id": "u1", "write_set": ["a.md"], "acceptance": []},
            {"unit_kind": "workstream", "name": "c1", "goal": "消费数据",
             "unit_id": "u2", "write_set": ["b.md"], "acceptance": []},
        ],
        "edges": [{"key": key, "interface_name": "iface_x",
                   "provider": "p1", "provider_uid": "u1",
                   "consumer": "c1", "consumer_uid": "u2"}],
    }


def ctx_of(store: TopicStore, name: str, llm) -> UnitContext:
    return UnitContext(store=store, bb=Blackboard(store.dir(name)),
                       root=name, unit=name, depth=0, llm=llm, clock=None)


def put_watch(store: TopicStore, name: str, watch: dict) -> None:
    p = Path(store.dir(name)) / "unit_plan.json"
    plan = json.loads(p.read_text(encoding="utf-8"))
    plan["_evidence_watch"] = watch
    p.write_text(json.dumps(plan, ensure_ascii=False), encoding="utf-8")


def read_watch(store: TopicStore, name: str) -> dict:
    p = Path(store.dir(name)) / "unit_plan.json"
    return (json.loads(p.read_text(encoding="utf-8"))
            .get("_evidence_watch") or {})


# ── [A] 首次留痕一次 ─────────────────────────────────────────
def sect_a() -> None:
    print("\n[A] evidence_missing 首次留痕一次")
    store = TopicStore(root=os.environ["AGENT_STACK_TOPICS"])
    mk_container(store, "evx-a", plan=base_plan())
    ctx = ctx_of(store, "evx-a", llm=None)
    act1, msg1 = UR._h_interface_refining(ctx)
    n1 = [e for e in events(store, "evx-a")
          if e.get("event") == "unit.contract.evidence_missing"]
    act2, msg2 = UR._h_interface_refining(ctx)
    n2 = [e for e in events(store, "evx-a")
          if e.get("event") == "unit.contract.evidence_missing"]
    check("首拍双侧缺失各留痕 1 条（共 2）", len(n1) == 2, str(len(n1)))
    check("第二拍零重发（去重生效）", len(n2) == len(n1), str(len(n2)))
    check("两次都 STAY（fail-closed 保留）",
          act1 == "stay" and act2 == "stay", f"{act1}/{act2}")
    check("第二拍消息亮出补探索阶梯（非死等）", "阶梯" in msg2, msg2)
    w = read_watch(store, "evx-a")
    check("观察态记账（双侧，nudges=0）",
          set(w) == {"iface_x:u1->u2:provider", "iface_x:u1->u2:consumer"}
          and all(int(v["nudges"]) == 0 for v in w.values()), str(w))


# ── [B] 补探索 nudge ────────────────────────────────────────
def sect_b() -> None:
    print("\n[B] 超时补探索（supplement 同款回 explorer 会话）")
    store = TopicStore(root=os.environ["AGENT_STACK_TOPICS"])
    mk_container(store, "evx-b", plan=base_plan())
    wt = Path(tempfile.mkdtemp(prefix="evx-b-wt-"))
    store.save_workstreams("evx-b", [Workstream(
        id="ws1", topic="evx-b", part="p1", agent="explorer", goal="g",
        write_set=["a.md"], state=WorkstreamState.CANCELLED.value,
        worktree=str(wt), unit_id="u1")])
    put_watch(store, "evx-b", {"iface_x:u1->u2:provider": {
        "since": UR.PCLOCK.now().timestamp() - (UR.EVIDENCE_NUDGE1_S + 5),
        "nudges": 0}})
    dispatched: list[tuple] = []

    def fake_explore(ctx, name, uid, wid, root_goal):
        dispatched.append((name, uid, wid))

    saved = UR._explore_one
    UR._explore_one = fake_explore
    try:
        act, _msg = UR._h_interface_refining(ctx_of(store, "evx-b", llm=None))
    finally:
        UR._explore_one = saved
    evs = [e.get("event") for e in events(store, "evx-b")]
    check("STAY（nudge 派发后等 digest）", act == "stay", act)
    check("_explore_one 被重派（p1/u1/ws1）",
          dispatched == [("p1", "u1", "ws1")], str(dispatched))
    check("evidence.nudge 留痕 nudge=1",
          any(e.get("event") == "unit.evidence.nudge"
              and int(e.get("nudge") or 0) == 1 for e in events(store, "evx-b")),
          str(evs[-4:]))
    w = read_watch(store, "evx-b")
    check("观察态 nudges=1", int(w.get("iface_x:u1->u2:provider", {})
          .get("nudges") or 0) == 1, str(w))
    row = [x for x in store.load_workstreams("evx-b") if x.id == "ws1"][0]
    check("成员被拉回 EXPLORING",
          row.state == WorkstreamState.EXPLORING.value, row.state)


# ── [C] 死线隔离 ────────────────────────────────────────────
def sect_c() -> None:
    print("\n[C] 两次补探索仍缺 → 死线隔离（诚实终态）")
    store = TopicStore(root=os.environ["AGENT_STACK_TOPICS"])
    mk_container(store, "evx-c", plan=base_plan())
    put_watch(store, "evx-c", {"iface_x:u1->u2:provider": {
        "since": UR.PCLOCK.now().timestamp() - (UR.EVIDENCE_DEADLINE_S + 5),
        "nudges": 2}})
    act, _msg = UR._h_interface_refining(ctx_of(store, "evx-c", llm=None))
    t = store.load("evx-c")
    check("ABORT 返回", act == "abort", act)
    check("相位 quarantined", t.phase == "quarantined", t.phase)
    meta = json.loads((Path(store.dir("evx-c")) / "meta.json")
                      .read_text(encoding="utf-8"))
    check("degraded 含 contract_evidence",
          "contract_evidence" in (meta.get("degraded") or []),
          str(meta.get("degraded")))
    check("隔离原因点名两次补探索",
          "两次补探索" in str(meta.get("quarantine_reason") or ""),
          str(meta.get("quarantine_reason")))


# ── [D] 契约违规回注 ────────────────────────────────────────
GOOD = {"assumes": [{"name": "iface_x",
                     "params": [{"name": "topic", "type": "string",
                                 "required": True}],
                     "returns": "object"}],
        "guarantees": [{"name": "iface_x",
                        "params": [{"name": "topic", "type": "string",
                                    "required": True}],
                        "returns": "object"}],
        "checks": []}
BAD = {"assumes": [{"name": "iface_x", "params": "没有列表",
                    "returns": {"type": "array", "items": {}}}],
       "guarantees": [], "checks": []}


def sect_d() -> None:
    print("\n[D] 契约违规回注下一轮提示（方言示例+上一轮违规明细）")
    store = TopicStore(root=os.environ["AGENT_STACK_TOPICS"])
    mk_container(store, "evx-d", plan=base_plan())
    bb = Blackboard(store.dir("evx-d"))
    (bb.root / "digest").mkdir(parents=True, exist_ok=True)
    for uid in ("u1", "u2"):
        (bb.root / "digest" / f"{uid}.md").write_text(
            f"# {uid} digest\n", encoding="utf-8")
    llm = FakeLLM([BAD, GOOD])
    act1, _m1 = UR._h_interface_refining(ctx_of(store, "evx-d", llm))
    evs = [e.get("event") for e in events(store, "evx-d")]
    check("第一拍 STAY（提案被拒）", act1 == "stay", act1)
    check("contract.rejected 留痕",
          "unit.contract.rejected" in evs, str(evs[-4:]))
    check("首次提示带方言合法示例",
          '"returns":"object"' in llm.prompts[0]
          and "不是 JSON schema" in llm.prompts[0],
          llm.prompts[0][-200:])
    act2, _m2 = UR._h_interface_refining(ctx_of(store, "evx-d", llm))
    check("第二拍提示携带上一轮违规明细",
          "params_not_a_list" in llm.prompts[1]
          and "上一轮提案被确定性闸拒绝" in llm.prompts[1],
          llm.prompts[1][-260:])
    check("第二拍 ADVANCE（好提案过闸）", act2 == "advance", act2)
    check("contract.committed 落账",
          any(e.get("event") == "unit.contract.committed"
              for e in events(store, "evx-d")), "")
    t = store.load("evx-d")
    check("相位推进 execution_dispatching",
          t.phase == "execution_dispatching", t.phase)
    plan = json.loads((Path(store.dir("evx-d")) / "unit_plan.json")
                      .read_text(encoding="utf-8"))
    check("提交后违规反馈清账",
          not (plan.get("_contract_feedback") or {}), str(plan.keys()))


# ── [E] wait_children 去重 ──────────────────────────────────
def sect_e() -> None:
    print("\n[E] assembly.wait_children 集合不变不重发")
    store = TopicStore(root=os.environ["AGENT_STACK_TOPICS"])
    mk_container(store, "evx-e", plan={"version": 1, "units": [],
                                       "requirements": [], "edges": [],
                                       "explorers": [], "children": []},
                 phase="assembling")
    store.create("evx-e-child", "子容器目标",
                 tag_for("human", submitted_by="evx-test"))
    store.set_phase("evx-e-child", "running")
    store.set_phase("evx-e", "assembling", children=["evx-e-child"])
    ctx = ctx_of(store, "evx-e", llm=None)
    UR._h_assembling(ctx)
    UR._h_assembling(ctx)
    evs = [e.get("event") for e in events(store, "evx-e")]
    n1 = evs.count("unit.assembly.wait_children")
    check("同集合两拍只 1 条", n1 == 1, str(evs[-4:]))
    store.create("evx-e-child2", "子容器二",
                 tag_for("human", submitted_by="evx-test"))
    store.set_phase("evx-e-child2", "running")
    store.set_phase("evx-e", "assembling", children=["evx-e-child",
                                                     "evx-e-child2"])
    UR._h_assembling(ctx)
    evs = [e.get("event") for e in events(store, "evx-e")]
    check("集合变化立即再记一条",
          evs.count("unit.assembly.wait_children") == 2, str(evs[-4:]))


# ── [F] resume.deferred 节流 ────────────────────────────────
def sect_f() -> None:
    print("\n[F] resume.deferred 节流（30 分钟最多一条）")
    store = TopicStore(root=os.environ["AGENT_STACK_TOPICS"])
    store.create("evx-f", "冷却节流测试目标",
                 tag_for("human", submitted_by="evx-test"))
    store.set_phase("evx-f", "paused", paused_by="flow:upstream",
                    paused_at_phase="tagged")
    intake.resume_paused(store, cooldown_s=900)
    intake.resume_paused(store, cooldown_s=900)
    intake.resume_paused(store, cooldown_s=900)
    evs = [e.get("event") for e in events(store, "evx-f")]
    check("三连拍只 1 条 deferred", evs.count("resume.deferred") == 1,
          str(evs))
    check("仍未恢复（冷却中）", store.load("evx-f").phase == "paused",
          store.load("evx-f").phase)


# ── [G] 拒绝预算按接口计 ────────────────────────────────────
def _good_proposal(iface: str) -> dict:
    return {"assumes": [{"name": iface,
                         "params": [{"name": "topic", "type": "string",
                                     "required": True}],
                         "returns": "object"}],
            "guarantees": [{"name": iface,
                            "params": [{"name": "topic", "type": "string",
                                        "required": True}],
                            "returns": "object"}],
            "checks": []}


def _bad_proposal(iface: str) -> dict:
    return {"assumes": [{"name": iface, "params": "没有列表",
                         "returns": {"type": "array", "items": {}}}],
            "guarantees": [], "checks": []}


def sect_g() -> None:
    print("\n[G] 拒绝预算按接口计：3 接口各拒 1 次再收敛不隔离（"
          "repo-bootstrap 误杀回归钉）")
    store = TopicStore(root=os.environ["AGENT_STACK_TOPICS"])
    ifaces = ["iface_x", "iface_y", "iface_z"]
    plan = {
        "version": 2, "skeleton_version": 2,
        "requirements": [], "explorers": [], "children": [],
        "units": [
            {"unit_kind": "workstream", "name": f"m{i}", "goal": "g",
             "unit_id": f"u{i}", "write_set": [f"f{i}.md"],
             "acceptance": []}
            for i in range(1, 5)
        ],
        "edges": [{"key": contract_key(f"u{i}", f"u{i + 1}", ifaces[i - 1]),
                   "interface_name": ifaces[i - 1],
                   "provider": f"m{i}", "provider_uid": f"u{i}",
                   "consumer": f"m{i + 1}", "consumer_uid": f"u{i + 1}"}
                  for i in range(1, 4)],
    }
    mk_container(store, "evx-g", plan=plan)
    bb = Blackboard(store.dir("evx-g"))
    (bb.root / "digest").mkdir(parents=True, exist_ok=True)
    for i in range(1, 5):
        (bb.root / "digest" / f"u{i}.md").write_text(
            f"# u{i} digest\n", encoding="utf-8")
    llm = FakeLLM([_bad_proposal("iface_x"), _good_proposal("iface_x"), _bad_proposal("iface_y"),
                   _good_proposal("iface_y"), _bad_proposal("iface_z"), _good_proposal("iface_z")])
    ctx = ctx_of(store, "evx-g", llm)
    for _ in range(4):
        if store.load("evx-g").phase == "execution_dispatching":
            break
        UR._h_interface_refining(ctx)
    t = store.load("evx-g")
    check("三接口各拒 1 次后全部收敛（不隔离）",
          t.phase == "execution_dispatching", t.phase)
    r = t.rounds or {}
    check("拒绝预算按接口分账（各 1 次）",
          all(r.get(f"contract_rejections:{i}") == 1 for i in ifaces)
          and "contract_rejections" not in r, str(r))
    check("契约提交 3 份",
          sum(1 for e in events(store, "evx-g")
              if e.get("event") == "unit.contract.committed") == 3, "")


# ── [H] 同名接口多边：观测态按边隔离 ────────────────────────
def sect_h() -> None:
    print("\n[H] 双边同名接口：已提交边的观测态清理不波及未提交边"
          "（fallback-doc 每拍重建回归钉）")
    store = TopicStore(root=os.environ["AGENT_STACK_TOPICS"])
    plan = {
        "version": 2, "skeleton_version": 2,
        "requirements": [], "explorers": [], "children": [],
        "units": [
            {"unit_kind": "workstream", "name": f"m{i}", "goal": "g",
             "unit_id": f"u{i}", "write_set": [f"f{i}.md"],
             "acceptance": []}
            for i in range(1, 4)
        ],
        "edges": [
            {"key": contract_key("u1", "u2", "iface_dup"),
             "interface_name": "iface_dup",
             "provider": "m1", "provider_uid": "u1",
             "consumer": "m2", "consumer_uid": "u2"},
            {"key": contract_key("u1", "u3", "iface_dup"),
             "interface_name": "iface_dup",
             "provider": "m1", "provider_uid": "u1",
             "consumer": "m3", "consumer_uid": "u3"},
        ],
    }
    mk_container(store, "evx-h", plan=plan)
    bb = Blackboard(store.dir("evx-h"))
    (bb.root / "digest").mkdir(parents=True, exist_ok=True)
    for uid in ("u1", "u2"):  # u3 故意缺 digest：edge B 消费端缺失
        (bb.root / "digest" / f"{uid}.md").write_text(
            f"# {uid} digest\n", encoding="utf-8")
    # edge A 预提交：拍首 read_current 命中 → 走观测态清理分支
    good = _good_proposal("iface_dup")
    payload = {"proposal_owner_id": "u1", "provider_id": "u1",
               "consumer_id": "u2", "interface_name": "iface_dup",
               "version": "1", "layer": "interface",
               "assumes": good["assumes"], "guarantees": good["guarantees"],
               "checks": [], "status": "proposed", "supersedes": "",
               "changed_fields": [], "producer_model": "",
               "key": plan["edges"][0]["key"]}
    payload["evidence_sha256"] = UR.AG.compute_evidence_sha256(payload)
    bb.commit_contract(plan["edges"][0]["key"], payload)
    ctx = ctx_of(store, "evx-h", llm=None)
    UR._h_interface_refining(ctx)
    n1 = sum(1 for e in events(store, "evx-h")
             if e.get("event") == "unit.contract.evidence_missing")
    UR._h_interface_refining(ctx)
    n2 = sum(1 for e in events(store, "evx-h")
             if e.get("event") == "unit.contract.evidence_missing")
    check("首拍只给缺失边留 1 条", n1 == 1, str(n1))
    check("第二拍零重发（已提交边不弹掉未提交边的观测态）", n2 == n1,
          str(n2))


def main() -> int:
    sect_a()
    sect_b()
    sect_c()
    sect_d()
    sect_e()
    sect_f()
    sect_g()
    sect_h()
    return summary()


if __name__ == "__main__":
    sys.exit(main())
