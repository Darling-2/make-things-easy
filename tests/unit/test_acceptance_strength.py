#!/usr/bin/env python3
"""验收强度分级单测 —— 分类器四态 + 检查者材料 + manifest/README
透出，零模型调用。

钉住的行为（2026-11-21 第一性审计："能用"必须被运行级判据验证——
test -f 类存在性判据只证明"文件在"，是交付可信度的洞）：
  [A] acceptance_strength 四态：全存在性 → existence；全运行类 →
      behavioral；混合 → mixed；空 → none。词表口径：test/[/ls/stat
      元查询=existence，其余一律 behavioral（宁可把内容检查高估成
      behavioral，不把运行类误标成"已验证存在"）。
  [B] 检查者材料弱验收提示：existence/none/mixed → ⚠ 验收强度块
      （逻辑正确性/可用性裁定责任交给检查者）；behavioral → 无提示。
  [C] manifest.verify.acceptance 随交付走（每叶强度 + Quad Unit 计划强度）
      + README ⚠ 行（叶树回收 + 弱验收单元清单）。
  [D] C1 通过后弱验收落 `unit.acceptance.strength` 事件（强验收不发）。

fresh tempfile + 显式 store root；全程零真模型调用。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "src"))

os.environ.setdefault("AGENT_STACK_TEST", "1")
_HOME = tempfile.mkdtemp(prefix="as-home-")
os.environ["AGENT_STACK_HOME"] = _HOME
os.environ["AGENT_STACK_TOPICS"] = str(Path(_HOME) / "topics")

from agent_stack.contracts import Workstream, WorkstreamState  # noqa: E402
from agent_stack.flow import deliverables as DLV  # noqa: E402
from agent_stack.flow import unit_acceptance as UA  # noqa: E402
from agent_stack.flow.quad_checker_material import (  # noqa: E402
    _checker_contract_text,
)
from agent_stack.flow.unit_acceptance import acceptance_strength  # noqa: E402
from agent_stack.store.quad import QuadStore  # noqa: E402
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


def summary() -> int:  # noqa: dup（验收强度断言格式与通用套件刻意不同形）
    verdict = "，".join(_bad) if _bad else "无"
    print("\n[验收强度] 通过 %d，失败 %d：%s" % (_ok, len(_bad), verdict))
    return 1 if _bad else 0


def sect_a() -> None:
    print("\n[A] 分类器四态")
    check("全存在性 → existence",
          acceptance_strength(["test -f x.py", "[ -d d ]", "ls x"]) ==
          "existence", "")
    check("全运行类 → behavioral",
          acceptance_strength(["pytest -v x_test.py", "curl -fsS http://x"]) ==
          "behavioral", "")
    check("混合 → mixed",
          acceptance_strength(["test -f x.py", "pytest -v t.py"]) == "mixed",
          "")
    check("空 → none", acceptance_strength([]) == "none"
          and acceptance_strength(None) == "none", "")
    check("grep -q 内容检查归 behavioral（不误标存在性）",
          acceptance_strength(["grep -q 'pattern' x.md"]) == "behavioral", "")
    check("纯文档单元 existence 合法（弱=知情不硬拒）",
          acceptance_strength(["test -f docs/deploy.md"]) == "existence", "")


class _StubCtx:
    """checker 合同材料只需要 topics/store 读出人工指令与根上下文。"""

    topic = "t"
    root_id = "u"

    class _Topics:
        @staticmethod
        def load(_name):
            return SimpleNamespace(human_feedback={})

    class _Store:
        @staticmethod
        def load(_uid):
            return SimpleNamespace(inherit_context={})

    topics = _Topics()
    store = _Store()


def sect_b() -> None:
    print("\n[B] 检查者材料弱验收提示")
    plan = {"tasks": [
        {"id": "build", "kind": "executor", "goal": "g",
         "verify_commands": ["test -f x.py"]},
        {"id": "study", "kind": "explorer", "goal": "r",
         "verify_commands": []},
    ]}
    summary = UA.plan_acceptance(plan)
    check("plan 汇总：最弱项决定 overall，explorer 不参与",
          summary["overall"] == "existence"
          and summary["weak"] == [{"task": "build", "strength": "existence"}],
          str(summary))
    mixed = UA.plan_acceptance({"tasks": [
        {"id": "a", "kind": "executor", "verify_commands": ["pytest -q"]},
        {"id": "b", "kind": "executor", "verify_commands": ["test -f b.py"]},
    ]})
    check("混合计划 overall=mixed 且只列弱项",
          mixed["overall"] == "mixed"
          and [w["task"] for w in mixed["weak"]] == ["b"], str(mixed))
    none = UA.plan_acceptance({"tasks": [
        {"id": "c", "kind": "executor", "verify_commands": [],
         "rubric": "按清单评分"}]})
    check("无命令 executor → none 且列弱项",
          none["overall"] == "none"
          and none["weak"] == [{"task": "c", "strength": "none"}], str(none))
    only_explorer = UA.plan_acceptance({"tasks": [
        {"id": "s", "kind": "explorer", "verify_commands": []}]})
    check("纯 explorer 计划 overall 为空（本阶段无可执行验收）",
          only_explorer["overall"] == "" and only_explorer["weak"] == [],
          str(only_explorer))

    unit = SimpleNamespace(unit_id="u", goal="g", spec={},
                           inherit_context={})
    weak_tasks = [{"id": "build", "kind": "executor", "goal": "g",
                   "verify_commands": ["test -f x.py"]}]
    material = _checker_contract_text(_StubCtx(), unit, weak_tasks,
                                      surface="execute")
    check("弱验收 → 检查者材料含 ⚠ 验收强度块",
          "⚠ 验收强度" in material and "build：existence" in material,
          material[-400:])
    strong_tasks = [{"id": "build", "kind": "executor", "goal": "g",
                     "verify_commands": ["python3 -m pytest -q"]}]
    material_ok = _checker_contract_text(_StubCtx(), unit, strong_tasks,
                                         surface="execute")
    check("强验收 → 无弱验收块", "验收强度" not in material_ok,
          material_ok[-400:])
    none_tasks = [{"id": "docs", "kind": "executor", "goal": "g",
                   "verify_commands": [], "rubric": "文档 rubric"}]
    material_none = _checker_contract_text(_StubCtx(), unit, none_tasks,
                                           surface="execute")
    check("missing 判据 → 同样 ⚠ 披露",
          "⚠ 验收强度" in material_none and "docs：none" in material_none,
          material_none[-400:])


class _EventStore:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict]] = []

    def append_event(self, uid: str, event: dict) -> None:
        self.events.append((uid, event))


def sect_d() -> None:
    print("\n[D] C1 通过事件")
    store = _EventStore()
    UA.record_strength(store, "u1", [
        {"id": "build", "kind": "executor", "verify_commands": ["test -f x"]}])
    check("弱验收 → 发 unit.acceptance.strength 事件",
          len(store.events) == 1
          and store.events[0][1].get("event") == "unit.acceptance.strength"
          and store.events[0][1].get("overall") == "existence",
          str(store.events))
    strong = _EventStore()
    UA.record_strength(strong, "u1", [
        {"id": "build", "kind": "executor",
         "verify_commands": ["python3 -m pytest -q"]}])
    check("强验收 → 不发事件（只挑信号）", strong.events == [],
          str(strong.events))


def sect_c() -> None:
    print("\n[C] manifest/README 透出")
    store = TopicStore()
    store.create("as-c", "透出测试", tag_for("human", submitted_by="as"))
    (store.dir("as-c") / "workspace").mkdir(parents=True, exist_ok=True)
    wt = Path(tempfile.mkdtemp(prefix="as-c-wt-"))
    (wt / "svc.py").write_text("print(1)\n", encoding="utf-8")
    store.save_workstreams("as-c", [Workstream(
        id="ws1", topic="as-c", part="svc", agent="executor", goal="g",
        write_set=["svc.py"], verify_commands=["test -f svc.py"],
        state=WorkstreamState.BLOCKED.value, worktree=str(wt), unit_id="u1")])
    m = DLV.collect(store, "as-c")
    acc = ((m or {}).get("verify") or {}).get("acceptance") or {}
    check("manifest.verify.acceptance 每叶强度",
          acc.get("ws1") == "existence", str(acc))
    readme = (DLV.delivery_dir("as-c") / "README.md").read_text(
        encoding="utf-8")
    check("README ⚠ 弱验收行", "验收强度" in readme
          and "existence" in readme, readme[-300:])
    check("README ⚠ 叶树回收行", "叶树回收" in readme
          and "merged=false" in readme, readme[-300:])

    # Quad 主题没有 workstream 行：强度必须从 Unit 计划读，否则弱验收披露恒为空。
    store.create("as-q", "Quad 弱验收透出", tag_for("human", submitted_by="as"))
    store.ensure_workspace("as-q")
    store.set_phase("as-q", "received", engine_version="quad_step_v1",
                    unit_id="root", root_topic_id="root")
    QuadStore(store, "as-q").init_root("root", "Quad 弱验收透出", {})
    node = store.dir("as-q") / "nodes" / "root"
    node.mkdir(parents=True, exist_ok=True)
    (node / "phase1_plan.json").write_text(json.dumps({
        "mode": "executing",
        "tasks": [{"id": "build", "kind": "executor", "purpose": "build",
                   "goal": "g", "deliverable": "svc.py",
                   "write_set": ["svc.py"],
                   "verify_commands": ["test -f svc.py"]}]}), encoding="utf-8")
    mq = DLV.collect(store, "as-q")
    accq = ((mq or {}).get("verify") or {}).get("acceptance") or {}
    check("Quad manifest.verify.acceptance 含 Unit 计划强度",
          accq.get("root") == "existence", str(accq))
    units = {u.get("unit_id"): u for u in (mq or {}).get("quad_units") or []}
    check("Quad unit 条目带 acceptance 字段",
          (units.get("root") or {}).get("acceptance") == "existence",
          str(units))
    readme_q = (DLV.delivery_dir("as-q") / "README.md").read_text(
        encoding="utf-8")
    check("Quad README ⚠ 弱验收行", "验收强度" in readme_q
          and "root（existence）" in readme_q, readme_q[-400:])


def main() -> int:
    sect_a()
    sect_b()
    sect_c()
    sect_d()
    return summary()


if __name__ == "__main__":
    sys.exit(main())
