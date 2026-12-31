#!/usr/bin/env python3
"""Quad 拆分契约：C1 族内 task 分解、C4 族间 Unit 树覆盖的确定性闸。"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from agent_stack.flow import quad_decomposition as QD


def child(name, *, kind="build", deliverable="", acceptance=""):
    return {"name": name, "goal": name + " 目标", "kind": kind,
            "deliverable": deliverable or name + " 产物",
            "acceptance": acceptance or name + " 验收", "depends_on": []}


def aspect(aid, kind, status, *, owner="", evidence="", question="要回答什么"):
    return {"id": aid, "kind": kind, "question": question,
            "status": status, "owner": owner, "evidence": evidence}


def tree(children, aspects, *, schema=True, reason="拆分"):
    d = {"subdivide": True, "reason": reason, "children": children,
         "aspects": aspects}
    if schema:
        d["schema"] = QD.TREE_SCHEMA
    return d


def task(tid, kind, *, writes=(), deps=(), parallel=False, purpose="",
         deliverable="d", verify=None):
    return {"id": tid, "kind": kind, "goal": tid,
            "purpose": purpose or ("discover" if kind == "explorer" else "build"),
            "deliverable": deliverable, "write_set": list(writes),
            "verify_commands": list(verify) if verify is not None else
            ([] if kind == "explorer" else ["check " + tid]),
            "depends_on": list(deps), "parallel": parallel}


def valid_aspects(children):
    rows = [aspect(f"a{i}", "implementation", "covered_by_child",
                   owner=c["name"]) for i, c in enumerate(children, 1)]
    rows.append(aspect("ctx", "situation", "resolved",
                       evidence="父级 C2/C3 汇总已确认现状"))
    rows.append(aspect("v", "verification", "covered_by_parent",
                       evidence="父级 E1/C3 集成验收"))
    return rows


def test_tree_accepts_complete_wbs():
    kids = [child("frontend"), child("backend")]
    assert QD.tree_problems(tree(kids, valid_aspects(kids))) == []


def test_tree_requires_work_package_contract():
    kids = [child("frontend"), child("backend")]
    kids[0].pop("kind")
    kids[1]["deliverable"] = ""
    kids[1]["acceptance"] = " "
    problems = QD.tree_problems(tree(kids, valid_aspects(kids)))
    assert any("kind" in x for x in problems), problems
    assert any("deliverable" in x for x in problems), problems
    assert any("acceptance" in x for x in problems), problems


def test_tree_orphan_child_and_bad_owner_are_warnings():
    # 仪式拆除：孤儿/坏 owner 是填表质量，只 warn 交 Checker，不打回计划。
    kids = [child("frontend"), child("backend"), child("docs")]
    aspects = valid_aspects(kids[:2])
    aspects.append(aspect("bad", "delivery", "covered_by_child", owner="ghost"))
    warnings = []
    assert QD.tree_problems(tree(kids, aspects), warnings=warnings) == []
    assert any("ghost" in x for x in warnings), warnings
    assert any("没有 aspect 认领" in x and "docs" in x for x in warnings), warnings


def test_tree_missing_aspects_warns_but_build_gate_stays_hard():
    # aspects 缺失本身只 warn；构建类树缺 context/verification 仍硬拒。
    kids = [child("frontend"), child("backend")]
    warnings = []
    problems = QD.tree_problems(tree(kids, []), warnings=warnings)
    assert any("aspects" in x for x in warnings), warnings
    assert any("context 面" in x for x in problems), problems
    assert any("verification" in x for x in problems), problems
    # 非构建类树无 aspects 可直接通过（只留 warning）。
    research = [child("survey", kind="discover"), child("compare", kind="discover")]
    warnings2 = []
    assert QD.tree_problems(tree(research, []), warnings=warnings2) == []
    assert any("aspects" in x for x in warnings2), warnings2
    # aspect 词表/重复 id/evidence 过短同样只 warn。
    aspects = valid_aspects(kids) + [
        aspect("ctx", "bogus-kind", "bogus-status"),
        aspect("r", "situation", "resolved", evidence="短"),
    ]
    warnings3 = []
    assert QD.tree_problems(tree(kids, aspects), warnings=warnings3) == []
    assert any("重复" in x for x in warnings3), warnings3
    assert any("词表" in x for x in warnings3), warnings3


def test_tree_build_requires_context_and_verification():
    kids = [child("frontend"), child("backend")]
    problems = QD.tree_problems(tree(kids, [
        aspect("a1", "implementation", "covered_by_child", owner="frontend"),
        aspect("a2", "implementation", "covered_by_child", owner="backend"),
    ]))
    assert any("context 面" in x for x in problems), problems
    assert any("verification" in x for x in problems), problems
    # 显式写“不适用”也不行：构建类树必须有验收责任方。
    aspects = valid_aspects(kids)
    aspects[-1] = aspect("v", "verification", "not_applicable", evidence="暂时不验收")
    assert any("verification" in x for x in QD.tree_problems(tree(kids, aspects)))


def test_tree_legacy_decision_without_schema_is_untouched():
    assert QD.tree_problems({"subdivide": True, "children": [{"name": "a"}]}) == []


def test_micro_restate_is_soft_warning():
    tasks = [task("a", "executor", writes=["a.txt"])]
    plan = {"schema": QD.MICRO_SCHEMA, "tasks": []}
    warnings = []
    assert QD.micro_problems(plan, tasks, warnings=warnings) == []
    assert any("restate" in x for x in warnings), warnings
    plan["restate"] = {"goal": "产出可验收的 a.txt 交付物", "success": "check a 通过",
                       "gaps": ["是否需要兼容旧格式"]}
    warnings2 = []
    assert QD.micro_problems(plan, tasks, warnings=warnings2) == []
    assert not any("restate" in x for x in warnings2), warnings2
    plan["restate"] = {"goal": "短", "success": "", "gaps": "not-a-list"}
    warnings3 = []
    QD.micro_problems(plan, tasks, warnings=warnings3)
    assert any("restate.goal" in x for x in warnings3), warnings3
    assert any("restate.success" in x for x in warnings3), warnings3
    assert any("restate.gaps" in x for x in warnings3), warnings3


def test_micro_unexplained_serialization_is_warning_only():
    tasks = [task("a", "executor", writes=["a.txt"]),
             task("b", "executor", writes=["b.txt"])]
    plan = {"schema": QD.MICRO_SCHEMA, "tasks": []}
    warnings = []
    assert QD.micro_problems(plan, tasks, warnings=warnings) == []
    assert any("serial_reason" in x for x in warnings), warnings
    plan["serial_reason"] = "两者都要写同一个外部服务，必须串行"
    warnings2 = []
    assert QD.micro_problems(plan, tasks, warnings=warnings2) == []
    assert not any("serial_reason" in x for x in warnings2), warnings2


def test_micro_dependency_and_write_conflict_allow_serial():
    dependent = [task("a", "executor", writes=["same.txt"]),
                 task("b", "executor", writes=["same.txt"], deps=["a"])]
    plan = {"schema": QD.MICRO_SCHEMA, "tasks": []}
    assert QD.micro_problems(plan, dependent) == []
    chained = [task("a", "executor", writes=["a.txt"]),
               task("b", "executor", writes=["b.txt"], deps=["a"])]
    assert QD.micro_problems(plan, chained) == []


def test_micro_parallel_claim_needs_real_pair():
    tasks = [task("a", "executor", writes=["a.txt"], parallel=True),
             task("b", "executor", writes=["b.txt"], parallel=True)]
    plan = {"schema": QD.MICRO_SCHEMA, "parallel_enabled": True,
            "max_parallel": 2, "parallel_reason": "写集不相交"}
    assert QD.micro_problems(plan, tasks) == []
    tasks[1]["parallel"] = False
    # 声明并行但无独立对只 warn（调度自然串行），不打回；max_parallel 范围仍硬。
    warnings = []
    assert QD.micro_problems(plan, tasks, warnings=warnings) == []
    assert any("标记 parallel" in x for x in warnings), warnings
    plan["max_parallel"] = 1
    tasks[1]["parallel"] = True
    assert any("max_parallel" in x for x in QD.micro_problems(plan, tasks))


def test_micro_unknown_claimed_by_any_task_or_assumption():
    tasks = [task("probe", "explorer", writes=["notes.md"]),
             task("build", "executor", writes=["out.txt"])]
    plan = {"schema": QD.MICRO_SCHEMA,
            "unknowns": [{"id": "u1", "area": "environment",
                          "question": "目标机有没有可用的隔离环境？",
                          "resolved_by": "probe"}]}
    assert QD.micro_problems(plan, tasks) == []
    # executor 认领同样成立，不再强制 explorer。
    plan["unknowns"][0]["resolved_by"] = "build"
    assert QD.micro_problems(plan, tasks) == []
    # 指向不存在的 task 是引用错误，仍硬拒。
    plan["unknowns"][0]["resolved_by"] = "ghost"
    assert any("ghost" in x for x in QD.micro_problems(plan, tasks))
    # 无认领但标 assumption 可开工（warn）；两者皆无仍硬拒。
    plan["unknowns"][0]["resolved_by"] = ""
    plan["unknowns"][0]["assumption"] = "假设目标机有隔离环境，失败则降级串行"
    warnings = []
    assert QD.micro_problems(plan, tasks, warnings=warnings) == []
    assert any("assumption" in x for x in warnings), warnings
    del plan["unknowns"][0]["assumption"]
    assert any("没有 task 认领" in x for x in QD.micro_problems(plan, tasks))


def test_micro_executor_needs_deliverable_purpose_is_warning():
    tasks = [task("probe", "explorer"), task("build", "executor", deliverable="")]
    plan = {"schema": QD.MICRO_SCHEMA}
    problems = QD.micro_problems(plan, tasks)
    assert any("deliverable" in x for x in problems), problems
    # purpose 是路由提示：错配/缺失只 warn，不打回整份计划。
    tasks[1]["deliverable"] = "out.txt"
    tasks[1]["purpose"] = "discover"
    warnings = []
    assert QD.micro_problems(plan, tasks, warnings=warnings) == []
    assert any("不匹配" in x for x in warnings), warnings
    tasks[1]["purpose"] = ""
    warnings2 = []
    assert QD.micro_problems(plan, tasks, warnings=warnings2) == []
    assert any("purpose" in x for x in warnings2), warnings2


def test_micro_missing_write_set_is_soft_guidance():
    tasks = [task("probe", "explorer", writes=[]),
             task("build", "executor", writes=["out.txt"])]
    warnings = []
    assert QD.micro_problems({"schema": QD.MICRO_SCHEMA}, tasks,
                             warnings=warnings) == []
    assert any("probe" in x and "write_set" in x for x in warnings), warnings


def test_micro_executor_requires_verify_commands():
    tasks = [task("probe", "explorer", writes=["notes.md"]),
             task("build", "executor", writes=["out.txt"], verify=[])]
    plan = {"schema": QD.MICRO_SCHEMA}
    problems = QD.micro_problems(plan, tasks)
    assert any("verify_commands" in x and "build" in x for x in problems), problems
    # explorer 的空验收命令仍是允许的（探索靠 C2 审材料，不跑命令）。
    assert not any("probe" in x and "verify_commands" in x for x in problems)
    tasks[1]["verify_commands"] = ["test -s out.txt"]
    assert QD.micro_problems(plan, tasks) == []
    # 旧版本计划（无 schema）不追溯强制，仍可调度。
    assert QD.micro_problems({"tasks": []}, tasks[:1] + [{**tasks[1],
                                                         "verify_commands": []}]) == []


def test_micro_executor_rejects_toothless_placeholder_malformed_verify():
    tasks = [task("probe", "explorer", writes=["notes.md"]),
             task("build", "executor", writes=["out.txt"],
                  verify=["echo ok"])]
    plan = {"schema": QD.MICRO_SCHEMA}
    problems = QD.micro_problems(plan, tasks)
    assert any("build" in x and "无效命令" in x for x in problems), problems
    tasks[1]["verify_commands"] = ["test -s out.txt || true"]
    assert any("无效命令" in x for x in QD.micro_problems(plan, tasks))
    tasks[1]["verify_commands"] = ["curl -f https://example.com/out.txt"]
    assert any("无效命令" in x for x in QD.micro_problems(plan, tasks))
    tasks[1]["verify_commands"] = ["python3 -c \"print('ok')\""]
    assert any("无效命令" in x for x in QD.micro_problems(plan, tasks))
    tasks[1]["verify_commands"] = ["test -s out.txt && grep -q ok out.txt"]
    assert QD.micro_problems(plan, tasks) == []


def test_micro_legacy_plan_without_schema_is_untouched():
    tasks = [task("a", "executor", writes=["a"]), task("b", "executor", writes=["b"])]
    assert QD.micro_problems({"tasks": []}, tasks) == []


def test_tree_rejects_unknown_and_self_dependency():
    kids = [child("frontend"), child("backend")]
    kids[0]["depends_on"] = ["ghost"]
    kids[1]["depends_on"] = ["backend"]
    problems = QD.tree_problems(tree(kids, valid_aspects(kids)),
                                allowed_unit_ids=set())
    assert any("ghost" in x for x in problems), problems
    assert any("自依赖" in x for x in problems), problems


def test_tree_rejects_sibling_dependency_cycle():
    kids = [child("frontend"), child("backend")]
    kids[0]["depends_on"] = ["backend"]
    kids[1]["depends_on"] = ["frontend"]
    problems = QD.tree_problems(tree(kids, valid_aspects(kids)),
                                allowed_unit_ids=set())
    assert any("成环" in x for x in problems), problems


def test_tree_rejects_existing_name_collision():
    kids = [child("frontend"), child("backend")]
    problems = QD.tree_problems(tree(kids, valid_aspects(kids)),
                                existing_unit_ids={"frontend"})
    assert any("重名" in x for x in problems), problems


def test_tree_caps_children_and_aspects():
    kids = [child(f"c{i}") for i in range(QD.MAX_CHILDREN + 1)]
    problems = QD.tree_problems(tree(kids, valid_aspects(kids)))
    assert any("最多" in x for x in problems), problems
    kids = [child("frontend"), child("backend")]
    aspects = valid_aspects(kids) + [
        aspect(f"x{i}", "implementation", "not_applicable", evidence="与目标无关")
        for i in range(QD.MAX_ASPECTS)]
    assert any("aspects 最多" in x for x in QD.tree_problems(tree(kids, aspects)))


def test_tree_overlong_fields_are_warnings():
    kids = [child("frontend"), child("backend")]
    kids[0]["goal"] = "x" * (QD.MAX_GOAL + 1)
    warnings = []
    assert QD.tree_problems(tree(kids, valid_aspects(kids)), warnings=warnings) == []
    assert any("goal 超过" in x for x in warnings), warnings


def test_micro_overlong_reason_is_warning_but_parallelism_contract_hard():
    tasks = [task("a", "executor", writes=["a.txt"]),
             task("b", "executor", writes=["b.txt"])]
    plan = {"schema": QD.MICRO_SCHEMA,
            "serial_reason": "x" * (QD.MAX_PARALLEL_REASON + 1)}
    warnings = []
    assert QD.micro_problems(plan, tasks, warnings=warnings) == []
    assert any("serial_reason 超过" in x for x in warnings), warnings
    plan = {"schema": QD.MICRO_SCHEMA, "parallel_enabled": True,
            "max_parallel": "abc", "parallel_reason": "独立"}
    parallel = [task("a", "executor", writes=["a"], parallel=True),
                task("b", "executor", writes=["b"], parallel=True)]
    assert any("1..8" in x for x in QD.micro_problems(plan, parallel))


def test_plan_and_tree_size_caps_are_warnings():
    tasks = [task("a", "executor", writes=["a"]),
             task("b", "executor", writes=["b"])]
    plan = {"schema": QD.MICRO_SCHEMA, "serial_reason": "两者共享外部服务",
            "padding": "x" * QD.MAX_PLAN_JSON}
    warnings = []
    assert QD.micro_problems(plan, tasks, warnings=warnings) == []
    assert any("JSON 超过" in x for x in warnings), warnings
    kids = [child("frontend"), child("backend")]
    decision = tree(kids, valid_aspects(kids))
    decision["padding"] = "x" * QD.MAX_TREE_JSON
    tree_warnings = []
    assert QD.tree_problems(decision, warnings=tree_warnings) == []
    assert any("JSON 超过" in x for x in tree_warnings), tree_warnings


def test_micro_rejects_invalid_verify_timeout():
    tasks = [task("a", "executor", writes=["a"]),
             task("b", "executor", writes=["b"])]
    plan = {"schema": QD.MICRO_SCHEMA, "serial_reason": "共享外部服务",
            "verify_timeout_s": 10}
    assert any("verify_timeout_s" in x for x in QD.micro_problems(plan, tasks))
    plan["verify_timeout_s"] = 600
    assert QD.micro_problems(plan, tasks) == []


def main():
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
    print("quad decomposition contract tests passed")


if __name__ == "__main__":
    main()
