#!/usr/bin/env python3
"""多轮迭代矩阵单测 —— 加叶/删叶/退役/多轮/新颖闸/质量驱动，零模型调用。

钉住的行为（2026-11-21 用户口径："系统要能多次前向和反向，不是只有一次；
根到叶、叶子到根可以好多次；同时可以产出新的子节点和删除过时废弃旧节点；
一次不一定能做到最好，可能要反复调整"）：
  [A] replan 退役：新计划省略旧叶 → 旧行 CAS CANCELLED（superseded by
      replan；终态行不复活=正确语义，故夹具用非终态叶）+ 名册 retired +
      join 集不再等它；新叶照建。
  [B] 多轮：两次不同构计划连续被接受（escalation_round=2）。
  [C] 新颖闸：同指纹计划 → no_strategy_change 拒。
  [D] 质量驱动迭代：真全成功（叶 succeeded+合法交付包+三闸真账）+
      pending 人工介入（scope=topic）→ tail 关单拍不关单、触发 replan
      （unit.iteration.directed 事件 + 介入 applied_at 落账 + 人工意见进
      replan 提示词）；同构第二轮被新颖闸拒 → 如实关单。

fresh tempfile + 显式 store root；全程零真模型调用（ScriptLLM 剧本）。
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "src"))

os.environ.setdefault("AGENT_STACK_TEST", "1")
_HOME = tempfile.mkdtemp(prefix="im-home-")
os.environ["AGENT_STACK_HOME"] = _HOME
os.environ["AGENT_STACK_TOPICS"] = str(Path(_HOME) / "topics")
os.environ["AGENT_STACK_WORKTREES"] = str(Path(_HOME) / "worktrees")

from agent_stack.contracts import Workstream, WorkstreamState  # noqa: E402
from agent_stack.flow.blackboard import Blackboard  # noqa: E402
from agent_stack.flow import intervention as IV  # noqa: E402
from agent_stack.flow import unit_acceptance as UA  # noqa: E402
from agent_stack.flow.unit_runner import (  # noqa: E402
    UnitContext, _tail_replan, _h_tail_planning)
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


def summary() -> int:  # noqa: dup（矩阵断言格式与通用套件刻意不同形）
    verdict = "，".join(_bad) if _bad else "无"
    print("\n[迭代矩阵] 通过 %d，失败 %d：%s" % (_ok, len(_bad), verdict))
    return 1 if _bad else 0


def mk_container(name: str, leaves: int = 0, first_pending: bool = False):
    """容器 + tail 相位 + 最小 plan + n 片叶（leaf_a 可控态，余 succeeded）。"""
    store = TopicStore()
    store.create(name, "多轮迭代测试目标",
                 tag_for("human", submitted_by="im-test"))
    store.set_phase(name, "tail_planning")
    (store.dir(name) / "workspace").mkdir(parents=True, exist_ok=True)
    (store.dir(name) / "unit_plan.json").write_text(
        json.dumps({"version": 1, "units": [], "requirements": [],
                    "edges": [], "explorers": [], "children": []}),
        encoding="utf-8")
    rows = []
    for i in range(leaves):
        uid = f"{i:032d}"
        store.roster_add(name, {"unit_id": uid, "unit_kind": "workstream",
                                "required_for_join": True,
                                "order_key": f"w{i:02d}", "created_seq": i})
        if i == 0 and first_pending:
            state = WorkstreamState.PENDING.value
        else:
            state = WorkstreamState.SUCCEEDED.value
        rows.append(Workstream(
            id=f"leaf_{chr(97 + i)}", topic=name, part=f"leaf_{chr(97 + i)}",
            agent="executor", goal=f"叶子{i}", write_set=[f"out{i}.md"],
            state=state, unit_id=uid))
    if rows:
        store.save_workstreams(name, rows)
    ctx = UnitContext(store=store, bb=Blackboard(store.dir(name)),
                      root=name, unit=name, depth=0, llm=None, clock=None)
    return store, ctx


def plan_json(names, mark=""):
    """最小合法重拆计划（workstream 叶，无 topic 子容器）。"""
    arts, units = [], []
    for nm in names:
        units.append({"unit_kind": "workstream", "name": nm,
                      "goal": f"重拆目标 {nm} {mark}",
                      "contract_key": f"k-{nm}",
                      "acceptance": [f"test -f {nm}.md"],
                      "write_set": [f"{nm}.md"],
                      "irreducible_reason": "单文档",
                      "depends_on": [], "unit_id": ""})
        arts.append({"id": f"a-{nm}", "producer": nm, "kind": "doc",
                     "depends_on": [], "write_set": [f"{nm}.md"],
                     "satisfies": [f"req-{nm}"], "scope": "internal"})
    return {"skeleton": {"artifacts": arts}, "units": units,
            "requirements": [f"req-{nm}" for nm in names]}


class ScriptLLM:
    """按调用序返回剧本计划的替身（计数与提示词可断言）。"""

    def __init__(self, plans):
        self.plans = list(plans)
        self.calls = 0
        self.last_prompt = ""

    def complete_json(self, prompt, **kw):
        self.last_prompt = prompt
        self.calls += 1
        if not self.plans:
            raise RuntimeError("剧本耗尽")
        item = self.plans.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def events(store, name: str) -> list[dict]:
    p = store.dir(name) / "events.jsonl"
    if not p.is_file():
        return []
    return [json.loads(ln) for ln in
            p.read_text(encoding="utf-8").splitlines() if ln.strip()]


# ── [A] replan 退役：删旧叶+建新叶+join 退役 ─────────────────
def sect_a() -> None:
    print("\n[A] replan 退役（删除过时废弃旧节点）")
    store, ctx = mk_container("im-a", leaves=1, first_pending=True)
    llm = ScriptLLM([plan_json(["leaf_new"], mark="v2")])
    ctx.llm = llm
    ok, note = _tail_replan(ctx, [{"id": "leaf_a", "note": "验收不过"}])
    check("replan 接受", ok is True, note)
    rows = {w.part: w for w in store.load_workstreams("im-a")}
    check("旧叶 CAS 退役（superseded by replan）",
          rows["leaf_a"].state == WorkstreamState.CANCELLED.value
          and "superseded" in str(rows["leaf_a"].evidence or ""),
          f"state={rows['leaf_a'].state} ev={str(rows['leaf_a'].evidence)[:60]}")
    check("新叶已落册", "leaf_new" in rows
          and rows["leaf_new"].state == WorkstreamState.PENDING.value,
          str(list(rows)))
    roster = store.roster_join_set("im-a")
    check("join 集不再等退役叶（只等新叶）", len(roster) == 1, str(roster)[:120])
    evs = [e.get("event") for e in events(store, "im-a")]
    check("replan.accepted 事件", "unit.replan.accepted" in evs, str(evs[-6:]))
    check("escalation_round 已 +1",
          int(store.load("im-a").escalation_round or 0) == 1, "")


# ── [B] 多轮 ────────────────────────────────────────────────
def sect_b() -> None:
    print("\n[B] 多轮（不同构连续接受）")
    store, ctx = mk_container("im-b", leaves=0)
    llm = ScriptLLM([plan_json(["r1"], mark="c1"),
                     plan_json(["r2"], mark="c2")])
    ctx.llm = llm
    ok1, n1 = _tail_replan(ctx, [{"id": "x", "note": "f1"}])
    store.set_phase("im-b", "tail_planning")
    ok2, n2 = _tail_replan(ctx, [{"id": "x", "note": "f2"}])
    check("两轮连续接受（不同构）", ok1 and ok2, f"{n1}/{n2}")
    check("escalation_round=2",
          int(store.load("im-b").escalation_round or 0) == 2, "")
    from agent_stack.limits import get as LGET
    mr = int(LGET("pipeline.max_replan") or 0)
    check(f"max_replan 档位={mr}（owner 口径多次迭代，≥4）", mr >= 4, str(mr))


# ── [C] 新颖闸 ──────────────────────────────────────────────
def sect_c() -> None:
    print("\n[C] 新颖闸（防 A→B→A）")
    store, ctx = mk_container("im-c", leaves=1)
    same = plan_json(["leaf_same"], mark="v1")
    llm = ScriptLLM([same, same])
    ctx.llm = llm
    ok1, _ = _tail_replan(ctx, [{"id": "leaf_a", "note": "f"}])
    store.set_phase("im-c", "tail_planning")
    ok2, n2 = _tail_replan(ctx, [{"id": "leaf_a", "note": "f"}])
    check("第一轮接受", ok1 is True, "")
    check("同构第二轮被新颖闸拒", ok2 is False
          and "no_strategy_change" in n2, n2)


# ── [D] 质量驱动迭代（人工要求再调一轮） ────────────────────
def sect_d() -> None:
    print("\n[D] 质量驱动迭代入口")
    store, ctx = mk_container("im-d", leaves=1)  # 真"全成功"
    rows = store.load_workstreams("im-d")
    ws_dir = store.dir("im-d") / "workspace"
    body = "# 成品\n真交付内容。\n"
    (ws_dir / "out0.md").write_bytes(body.encode("utf-8"))
    env = {"unit_id": rows[0].unit_id, "unit_kind": "workstream",
           "summary": "## 结论\nok\n## 变更\nout0.md\n## 验证\npass\n## 限制\n无",
           "files": [{"path": "out0.md",
                      "sha256": hashlib.sha256(
                          body.encode("utf-8")).hexdigest(),
                      "bytes": len(body.encode("utf-8")), "role": "doc"}],
           "artifacts": [], "evidence": [], "tests": [],
           "notes": [{"rework_round": 0}]}
    ctx.bb.write_delivery(env, base_dir=ws_dir)
    for gate in ("assembly", "merged_verify", "final_review"):
        UA.record(ctx, gate, True)
    IV.submit(store, "im-d", scope="topic",
              prompt="管理面板的交互再打磨一轮：加暗色模式支持",
              author="human")
    llm = ScriptLLM([plan_json(["polish"], mark="iter2")])
    ctx.llm = llm
    _h_tail_planning(ctx)
    t = store.load("im-d")
    check("全成功也不关单（人工迭代指令触发再调一轮）",
          t.phase == "expanding", f"phase={t.phase}")
    evs = [e.get("event") for e in events(store, "im-d")]
    check("unit.iteration.directed 事件", "unit.iteration.directed" in evs,
          str(evs[-8:]))
    ivs = IV.list_all(store, "im-d")
    check("人工介入已标记 applied（applied_at 落账）", all(
          iv.applied_at for iv in ivs if iv.scope == "topic"), str(ivs)[:140])
    check("人工意见进了 replan 提示词",
          "暗色模式" in llm.last_prompt, llm.last_prompt[-220:])
    # 同构第二轮：新颖闸拒 → 如实关单（迭代有界）
    store.set_phase("im-d", "tail_planning")
    ctx2 = UnitContext(store=store, bb=Blackboard(store.dir("im-d")),
                       root="im-d", unit="im-d", depth=0, llm=None, clock=None)
    ctx2.llm = ScriptLLM([plan_json(["polish"], mark="iter2")])
    _h_tail_planning(ctx2)
    t2 = store.load("im-d")
    check("同构再调被新颖闸拒 → 如实关单",
          t2.phase == "closed", f"phase={t2.phase}")


def main() -> int:
    sect_a()
    sect_b()
    sect_c()
    sect_d()
    return summary()


if __name__ == "__main__":
    sys.exit(main())
