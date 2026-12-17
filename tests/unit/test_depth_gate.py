#!/usr/bin/env python3
"""树深闸单测 —— 结构闸 depth_exceeded + 具象化保险带，零模型调用。

钉住的行为（2026-11-21 实弹审计修复；GitProfile 子树 25h 内 95 个子容器
深 6 层、根已隔离仍继续孵化——unit.max_depth=2 的拍板此前只在 promotion
一条路生效，expanding 具象化路径无闸）：
  [A] gate_skeleton 树深闸：topic 类单元 depth+1 > cap →
      skeleton.depth_exceeded.<child_depth>.<cap>；深度未超/纯 workstream/
      depth_cap=0（老调用）→ 不产生该码。违规码数字口径钉死。
  [B] 具象化保险带（_create_children）：超深 topic 单元被就地过滤（不入册
      不建 topic）+ expand.depth_capped 事件（带 child_depth/cap/names）+
      workstream 单元照常落地；入参列表被就地过滤（plan 写回同一对象，
      账实一致）。正常深度下 topic 子容器照常具象化（received 盖章：
      parent/depth=+1/unit_kind/root_topic_id 全对）。

fresh tempfile；全程零真模型调用（UnitContext.llm=None）。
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
_HOME = tempfile.mkdtemp(prefix="dg-home-")
os.environ["AGENT_STACK_HOME"] = _HOME
os.environ["AGENT_STACK_TOPICS"] = str(Path(_HOME) / "topics")

from agent_stack.contracts import Workstream  # noqa: E402
from agent_stack.flow.blackboard import Blackboard  # noqa: E402
import agent_stack.flow.unit_runner as UR  # noqa: E402
from agent_stack.flow.unit_runner import (  # noqa: E402
    UnitContext, gate_skeleton, _create_children)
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
        sys.exit(1)
    print("全部通过")
    return 0


def uni(name, ws, kind="workstream", uid=""):
    d = {"name": name, "goal": "g", "contract_key": "k",
         "acceptance": ["acctest --version"], "write_set": list(ws),
         "irreducible_reason": "r"}
    if kind:
        d["unit_kind"] = kind
    if uid:
        d["unit_id"] = uid
    return d


def art(aid, prod, ws=(), sat=()):
    return {"id": aid, "producer": prod, "kind": "data",
            "depends_on": [], "write_set": list(ws),
            "satisfies": list(sat), "scope": "internal"}


def plan_of(arts, units, reqs=()):
    return {"skeleton": {"artifacts": list(arts)}, "units": list(units),
            "requirements": list(reqs)}


def events(store, name: str) -> list[dict]:
    p = store.dir(name) / "events.jsonl"
    if not p.is_file():
        return []
    return [json.loads(ln) for ln in
            p.read_text(encoding="utf-8").splitlines() if ln.strip()]


# ── [A] gate_skeleton 树深闸 ────────────────────────────────
def sect_a() -> None:
    print("\n[A] gate_skeleton 树深闸")
    topic_u = uni("sub-svc", [], kind="topic")
    ws_u = uni("leaf", ["src/a.py"])

    bad = gate_skeleton(
        plan_of([art("a1", "leaf", ws=["src/a.py"], sat=["r1"])],
                [topic_u, ws_u], reqs=["r1"]),
        40, depth=2, depth_cap=2)
    check("depth=2 cap=2 topic 子容器 → depth_exceeded.3.2",
          "skeleton.depth_exceeded.3.2" in bad, str(bad))

    bad1 = gate_skeleton(
        plan_of([art("a1", "leaf", ws=["src/a.py"], sat=["r1"])],
                [topic_u, ws_u], reqs=["r1"]),
        40, depth=1, depth_cap=2)
    check("depth=1 cap=2 → 不拦（还在护栏内）",
          not any("depth_exceeded" in v for v in bad1), str(bad1))

    bad5 = gate_skeleton(
        plan_of([art("a1", "leaf", ws=["src/a.py"], sat=["r1"])],
                [ws_u], reqs=["r1"]),
        40, depth=5, depth_cap=2)
    check("纯 workstream 单元深度 5 → 不拦（叶不具象化子容器）",
          not any("depth_exceeded" in v for v in bad5), str(bad5))

    bad0 = gate_skeleton(
        plan_of([art("a1", "leaf", ws=["src/a.py"], sat=["r1"])],
                [topic_u, ws_u], reqs=["r1"]),
        40)
    check("depth_cap 缺省（老调用面）→ 不产生树深码",
          not any("depth_exceeded" in v for v in bad0), str(bad0))

    bad_neg = gate_skeleton(
        plan_of([art("a1", "leaf", ws=["src/a.py"], sat=["r1"])],
                [topic_u, ws_u], reqs=["r1"]),
        40, depth=9, depth_cap=0)
    check("depth_cap=0 显式关闭 → 不拦", not any("depth_exceeded" in v
                                                 for v in bad_neg), str(bad_neg))


# ── [B] 具象化保险带 ────────────────────────────────────────
def mk_ctx(name: str, depth: int = 0):
    store = TopicStore()
    store.create(name, "树深闸测试目标",
                 tag_for("human", submitted_by="depth-gate-test"))
    # 生产上容器根的 unit_id 由 intake.cutover 盖章（_submit_container）；
    # 夹具同口径补齐，否则子容器 root_topic_id 落空串。
    store.set_phase(name, "received", unit_id="root0" + "0" * 28)
    ctx = UnitContext(store=store, bb=Blackboard(store.dir(name)),
                      root=name, unit=name, depth=depth, llm=None, clock=None)
    return store, ctx


def sect_b() -> None:
    print("\n[B] _create_children 保险带")
    store, ctx = mk_ctx("dg-b", depth=2)
    topic_u = uni("sub-svc", [], kind="topic", uid="aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa")
    ws_u = uni("leaf", ["src/a.py"], uid="bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb")
    units = [topic_u, ws_u]
    made = _create_children(ctx, units, [])
    names = [t.name for t in made["children"]] if made.get("children") else []
    check("topic 子容器未具象化", not store.exists("sub-svc")
          and "sub-svc" not in names, str(names))  # children=[名字串]
    check("unit.expand.depth_capped 事件（child_depth=3 cap=2 带 names）",
          any(str(e.get("event")) == "unit.expand.depth_capped"
              and e.get("child_depth") == 3 and e.get("cap") == 2
              and "sub-svc" in (e.get("names") or [])
              for e in events(store, "dg-b")),
          str([e for e in events(store, "dg-b")
               if "depth_capped" in str(e.get("event"))]))
    check("入参就地过滤（plan 写回同一对象）",
          all(str(u.get("unit_kind") or "") != "topic" for u in units)
          and len(units) == 1, str(units))
    rows = store.load_workstreams("dg-b")
    check("workstream 叶照常落地", len(rows) == 1 and rows[0].part == "leaf",
          str([(w.part, w.state) for w in rows]))
    roster = store.roster_join_set("dg-b")
    check("超深 topic 单元不入册（required_for_join 不悬空）",
          all(str(r.get("unit_id")) != "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
              for r in roster) if roster else True, str(roster)[:120])

    # 正常深度：topic 子容器照常具象化（设计语义不动）
    store2, ctx2 = mk_ctx("dg-b2", depth=0)
    topic_u2 = uni("child-svc", [], kind="topic", uid="cccccccccccccccccccccccccccccccc")
    units2 = [topic_u2]
    made2 = _create_children(ctx2, units2, [])
    check("depth=0 → topic 子容器照常建", store2.exists("child-svc")
          and list(made2.get("children") or []) == ["child-svc"],
          str(made2.get("children")))
    child = store2.load("child-svc")
    check("子容器盖章：depth=1/parent/unit_kind/root_topic_id",
          int(child.depth or -1) == 1 and str(child.parent or "") == "dg-b2"
          and str(child.unit_kind or "") == "topic"
          and str(child.phase) == "received"
          and str(child.unit_id or "") == "cccccccccccccccccccccccccccccccc"
          and str(child.root_topic_id or "") != "",
          str({"depth": child.depth, "parent": child.parent,
               "unit_kind": child.unit_kind, "phase": child.phase}))
    check("无 depth_capped 事件（正常路径零噪音）",
          not any("depth_capped" in str(e.get("event"))
                  for e in events(store2, "dg-b2")), "")


def sect_zero_cap() -> None:
    """max_depth=0 与 Quad 同口径：不设固定树深，而不是被 or 1 吃成 1 层。"""
    print("\n[C] max_depth=0 = 动态口径")
    store, ctx = mk_ctx("dg-c", depth=5)
    topic_u = uni("deep-svc", [], kind="topic", uid="d" * 32)
    made = _create_children(ctx, [topic_u], [])
    check("depth=5 + max_depth=0 → topic 子容器照常建",
          store.exists("deep-svc")
          and list(made.get("children") or []) == ["deep-svc"],
          str(made.get("children")))
    check("max_depth=0 → 无 depth_capped 事件",
          not any("depth_capped" in str(e.get("event"))
                  for e in events(store, "dg-c")), "")


def main() -> int:
    sect_a()
    original = UR.unit_limits
    try:
        # 测试注入拍板值，不依赖本机 config/limits.json 当前值；
        # 这样配置从 2 调到 0（动态口径）不会让行为契约测试误红。
        UR.unit_limits = lambda: {"max_depth": 2}
        sect_b()
        UR.unit_limits = lambda: {"max_depth": 0}
        sect_zero_cap()
    finally:
        UR.unit_limits = original
    return summary()


if __name__ == "__main__":
    sys.exit(main())
