#!/usr/bin/env python3
"""交付收口单测 —— 叶树成果回收 + 验证证据 + 关单即收口，零模型调用。

钉住的行为（2026-11-21 第一性审计；判据=最终交付的成果和文件）：
  [A] 叶树成果回收：partial/failed 场景（聚合区没有叶子的活）→ collect
      从行里盖戳的 worktree 按 write_set 收进 files/leaf_output/<ws_id>/，
      manifest 标 source=leaf_worktree、merged=false；聚合区已有的同一
      rel 不重收（不同内容双份）；散件不捞（只收 write_set 声明过的）。
  [B] 验证证据随交付走：unit-acceptance.json 真账 → manifest.verify
      gates（gate/passed/pin/failures）；账本缺失 → verify=None 不编造。
  [C] 关单即收口：tail 关单拍调用 DLV.collect（deliverable.collected /
      collect_failed 事件）——收口是关单流程的一部分，不是维护任务的
      希望。经 _h_tail_planning 最小 ctx 直测。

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
_HOME = tempfile.mkdtemp(prefix="dc-home-")
os.environ["AGENT_STACK_HOME"] = _HOME
os.environ["AGENT_STACK_TOPICS"] = str(Path(_HOME) / "topics")
os.environ["AGENT_STACK_WORKTREES"] = str(Path(_HOME) / "worktrees")

from agent_stack.contracts import Workstream, WorkstreamState  # noqa: E402
from agent_stack.flow import deliverables as DLV  # noqa: E402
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
        sys.exit(1)
    print("全部通过")
    return 0


def mk_container(name: str):
    store = TopicStore()
    store.create(name, "交付收口测试目标",
                 tag_for("human", submitted_by="dc-test"))
    (store.dir(name) / "workspace").mkdir(parents=True, exist_ok=True)
    return store


def events(store, name: str) -> list[dict]:
    p = store.dir(name) / "events.jsonl"
    if not p.is_file():
        return []
    return [json.loads(ln) for ln in
            p.read_text(encoding="utf-8").splitlines() if ln.strip()]


# ── [A] 叶树成果回收 ────────────────────────────────────────
def sect_a() -> None:
    print("\n[A] 叶树成果回收（partial 场景）")
    store = mk_container("dc-a")
    wt = Path(tempfile.mkdtemp(prefix="dc-a-wt-"))
    # 叶子 blocked（真干了活但未交付）：write_set 文件在工作树里
    (wt / "services").mkdir(parents=True, exist_ok=True)
    (wt / "services" / "svc.py").write_text("print('真实现')\n",
                                            encoding="utf-8")
    (wt / "services" / "README.md").write_text("# 部署\n", encoding="utf-8")
    # 探索散件（不在 write_set）——不收
    (wt / "research.md").write_text("探索原文\n", encoding="utf-8")
    store.save_workstreams("dc-a", [Workstream(
        id="ws1", topic="dc-a", part="svc", agent="executor", goal="g",
        write_set=["services/svc.py", "services/README.md"],
        state=WorkstreamState.BLOCKED.value,
        worktree=str(wt), unit_id="u1")])
    m = DLV.collect(store, "dc-a")
    names = [f.get("path") for f in (m or {}).get("files") or []]
    leaf = [f for f in (m or {}).get("files") or []
            if f.get("source") == "leaf_worktree"]
    check("write_set 文件收进 leaf_output/<ws>/",
          any("leaf_output/ws1/services/svc.py" in str(p) for p in names),
          str(names))
    check("manifest 标 source=leaf_worktree + merged=false",
          leaf and all(f.get("merged") is False for f in leaf), str(leaf)[:160])
    check("散件（research.md）不捞", not any(
          "research.md" in str(p) for p in names), str(names))
    svc_files = list((DLV.delivery_dir("dc-a") / "files").rglob("svc.py"))
    check("包内文件真实可读", len(svc_files) == 1
          and "真实现" in svc_files[0].read_text(encoding="utf-8"),
          str(svc_files))
    check("README 生成", (DLV.delivery_dir("dc-a") / "README.md").is_file(), "")


def sect_b() -> None:
    print("\n[B] 验证证据随交付走")
    store = mk_container("dc-b")
    acc = {"assembly": {"pin": "a" * 64, "passed": True, "failures": []},
           "merged_verify": {"pin": "b" * 64, "passed": False,
                             "failures": [{"id": "u1", "note": "sha 不符"}]}}
    (store.dir("dc-b") / "unit-acceptance.json").write_text(
        json.dumps(acc), encoding="utf-8")
    m = DLV.collect(store, "dc-b")
    v = (m or {}).get("verify") or {}
    gates = {g.get("gate"): g for g in v.get("gates") or []}
    check("verify.gates 来自真账（两闸）",
          set(gates) == {"assembly", "merged_verify"}, str(v)[:160])
    check("passed/pin/failures 逐闸如实",
          gates.get("assembly", {}).get("passed") is True
          and gates.get("merged_verify", {}).get("passed") is False
          and gates.get("merged_verify", {}).get("failures") == 1,
          str(v)[:200])
    # 无账本 → verify=None（不编造）
    store2 = mk_container("dc-b2")
    m2 = DLV.collect(store2, "dc-b2")
    check("无验收账 → verify=None", (m2 or {}).get("verify") is None, "")


# ── [C] 关单即收口 ──────────────────────────────────────────
def sect_c() -> None:
    print("\n[C] 关单即收口（tail 关单拍）")
    from agent_stack.flow.unit_runner import _h_tail_planning
    store = mk_container("dc-c")
    wt = Path(tempfile.mkdtemp(prefix="dc-c-wt-"))
    (wt / "out.md").write_text("部分成果\n", encoding="utf-8")
    store.save_workstreams("dc-c", [Workstream(
        id="ws1", topic="dc-c", part="p", agent="executor", goal="g",
        write_set=["out.md"], state=WorkstreamState.BLOCKED.value,
        worktree=str(wt), unit_id="u1")])
    ctx = UnitContext(store=store, bb=Blackboard(store.dir("dc-c")),
                      root="dc-c", unit="dc-c", depth=0, llm=None, clock=None)
    # tail 处理器读验收快照（unit_plan/acceptance 账）——最小合法夹具
    (store.dir("dc-c") / "unit_plan.json").write_text(
        json.dumps({"version": 1, "units": [], "requirements": [],
                    "edges": [], "explorers": [], "children": []}),
        encoding="utf-8")
    store.set_phase("dc-c", "tail_planning")
    _h_tail_planning(ctx)
    t = store.load("dc-c")
    check("关单完成（terminal_outcome 记账）",
          t.phase == "closed" and str(t.terminal_outcome or "") != "",
          f"{t.phase}/{t.terminal_outcome}")
    evs = [e.get("event") for e in events(store, "dc-c")]
    check("unit.deliverable.collected 事件在关单拍落盘",
          "unit.deliverable.collected" in evs, str(evs[-6:]))
    d = DLV.delivery_dir("dc-c")
    check("交付包当场存在（不必等回填任务）",
          (d / "manifest.json").is_file()
          and any("out.md" in str(p) for p in (d / "files").rglob("*")),
          str(list((d / "files").rglob("*"))[:4]))
    leaf = [f for f in (DLV.load_manifest("dc-c") or {}).get("files") or []
            if f.get("source") == "leaf_worktree"]
    check("partial 关单也收到叶树真成果", bool(leaf), str(leaf)[:160])


def main() -> int:
    sect_a()
    sect_b()
    sect_c()
    return summary()


if __name__ == "__main__":
    sys.exit(main())
