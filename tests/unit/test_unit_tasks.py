#!/usr/bin/env python3
"""C1 task DAG 契约：依赖、路径、可选并行及写集冲突。"""
from __future__ import annotations

import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from agent_stack.flow.unit_tasks import (TaskPlanError, normalize_plan,
                                         plan_parallelism, plan_verify_timeout,
                                         ready_wave, normalize_execution_mode)


def task(i, *, kind="executor", deps=None, writes=None, parallel=True):
    return {"id": i, "kind": kind, "goal": f"做{i}", "depends_on": deps or [],
            "write_set": writes or [], "parallel": parallel}


def plan(rows):
    # 每个 Unit 都必须有探索 + 执行两段；探索 task 不参与 executor wave。
    return {"tasks": [task("__research", kind="explorer", writes=["research.md"])]
            + list(rows)}


def test_plan_rejects_missing_dependency_and_cycle():
    for rows in ([task("a", deps=["missing"])],
                 [task("a", deps=["b"]), task("b", deps=["a"])]):
        try:
            normalize_plan(plan(rows))
        except TaskPlanError:
            continue
        raise AssertionError("invalid task DAG accepted")


def test_plan_rejects_unsafe_write_paths():
    try:
        normalize_plan(plan([task("a", writes=["../escape.py"])]))
    except TaskPlanError:
        return
    raise AssertionError("unsafe write path accepted")


def test_parallel_wave_obeys_switch_dependencies_and_write_conflicts():
    rows = normalize_plan(plan([task("a", writes=["a.py"]),
                                task("b", writes=["b.py"]),
                                task("c", deps=["a"], writes=["c.py"])]))
    wave = ready_wave(rows, kind="executor", completed=set(),
                      parallel_enabled=True, max_parallel=4)
    assert [x["id"] for x in wave] == ["a", "b"]
    serial = ready_wave(rows, kind="executor", completed=set(),
                        parallel_enabled=False, max_parallel=4)
    assert [x["id"] for x in serial] == ["a"]
    overlap = normalize_plan(plan([task("x", writes=["same.py"]),
                                   task("y", writes=["same.py"])]))
    assert [x["id"] for x in ready_wave(overlap, kind="executor", completed=set(),
                                        parallel_enabled=True, max_parallel=4)] == ["x"]


def _reject(plan):
    try:
        normalize_plan(plan)
    except TaskPlanError as exc:
        return str(exc)
    raise AssertionError("invalid plan accepted")


def test_plan_rejects_malformed_verify_deps_and_paths():
    import copy
    base = {"tasks": [task("__research", kind="explorer", writes=["research.md"]),
                      task("t", writes=["t.py"])]}
    for key, value, needle in (
            ("verify_commands", "test -s t.py", "verify_commands"),
            ("verify_commands", ["test -s t.py", 1], "必须是字符串"),
            ("depends_on", [{"x": 1}], "depends_on"),
            ("write_set", [{"x": 1}], "写集路径")):
        bad = copy.deepcopy(base)
        bad["tasks"][1][key] = value
        assert needle in _reject(bad), (key, value, _reject(bad))


def test_parallel_flag_accepts_string_false_and_normalizes():
    rows = normalize_plan({"tasks": [
        task("__research", kind="explorer", writes=["research.md"]),
        {"id": "a", "kind": "executor", "goal": "做a", "write_set": ["a.txt"],
         "parallel": "false"},
        {"id": "b", "kind": "executor", "goal": "做b", "write_set": ["b.txt"],
         "parallel": "true"},
    ]})
    assert rows[1]["parallel"] is False
    assert rows[2]["parallel"] is True
    assert plan_parallelism({"parallel_enabled": "false", "max_parallel": "2"}) == (False, 2)
    assert plan_parallelism({"parallel_enabled": "true", "max_parallel": "99"}) == (True, 8)
    assert plan_parallelism({"parallel_enabled": True, "max_parallel": "abc"}) == (True, 1)
    assert plan_parallelism({"parallel_enabled": True, "max_parallel": True}) == (True, 1)


def test_plan_rejects_too_many_tasks():
    rows = [task("__research", kind="explorer", writes=["research.md"])]
    rows += [task(f"t{i}", writes=[f"t{i}.txt"]) for i in range(33)]
    assert "最多" in _reject({"tasks": rows})


def test_plan_rejects_overlong_verify_command_instead_of_truncating():
    rows = normalize_plan(plan([task("a", writes=["a.py"])]))
    assert rows[1]["verify_commands"][0].startswith("test -s")
    bad = plan([task("a", writes=["a.py"])])
    bad["tasks"][1]["verify_commands"] = ["true #" + "x" * 4100]
    msg = _reject(bad)
    assert "verify_commands" in msg and "4000" in msg, msg


def test_verify_timeout_normalization():
    assert plan_verify_timeout({}) == 120
    assert plan_verify_timeout({"verify_timeout_s": 600}) == 600
    assert plan_verify_timeout({"verify_timeout_s": 10}) == 60
    assert plan_verify_timeout({"verify_timeout_s": "9999"}) == 1200
    assert plan_verify_timeout({"verify_timeout_s": True}) == 120


def test_forward_only_plan_without_executor_is_allowed():
    rows = normalize_plan({"tasks": [
        task("probe", kind="explorer", writes=["notes.md"])]})
    assert [t["kind"] for t in rows] == ["explorer"]
    assert rows[0]["parallel"] is True


def test_explorer_without_write_set_gets_investigation_artifact():
    rows = normalize_plan({"tasks": [
        {"id": "probe", "kind": "explorer", "goal": "查清冲突", "write_set": []},
        {"id": "probe2", "kind": "explorer", "goal": "查清风险"},
    ]})
    assert rows[0]["write_set"] == ["INVESTIGATION-probe.md"], rows[0]
    assert rows[1]["write_set"] == ["INVESTIGATION-probe2.md"], rows[1]
    explicit = normalize_plan({"tasks": [
        {"id": "probe", "kind": "explorer", "goal": "查清冲突",
         "write_set": ["notes/findings.md"]}]})
    assert explicit[0]["write_set"] == ["notes/findings.md"]


def test_ready_wave_defaults_to_parallel_and_explorers_run_together():
    rows = normalize_plan({"tasks": [
        task("e1", kind="explorer", writes=["same.md"]),
        task("e2", kind="explorer", writes=["same.md"]),
        task("x", kind="executor", writes=["same.py"]),
        task("y", kind="executor", writes=["same.py"]),
    ]})
    enabled, cap = plan_parallelism({})
    assert enabled is True and cap >= 2
    assert [x["id"] for x in ready_wave(rows, kind="explorer", completed=set())] == ["e1", "e2"]
    # 写集重叠的执行任务仍按软分工串行提示（单 wave 先取一个）。
    assert [x["id"] for x in ready_wave(rows, kind="executor", completed=set(),
                                        parallel_enabled=True, max_parallel=4)] == ["x"]


def test_execution_mode_normalization_three_tiers():
    executor = [task("build", kind="executor", writes=["out.txt"])]
    explorer = [task("probe", kind="explorer", writes=["notes.md"])]
    assert normalize_execution_mode({"execution_mode": "full"}, executor) == "full"
    assert normalize_execution_mode({"fast_path": True}, executor) == "direct"
    assert normalize_execution_mode({}, executor) == "direct"
    assert normalize_execution_mode({"execution_mode": "direct"}, explorer) == "standard"
    assert normalize_execution_mode({}, explorer + executor) == "standard"


def test_advisory_fields_survive_normalize_plan():
    """五要素字段必须保留（plan_advisories 要读）；字符串写法规整成列表。"""
    build = task("build", kind="executor", writes=["out.txt"])
    build.update({
        "edge_cases": "空输入回退默认值",
        "human_decisions": ["是否启用实盘由人确认"],
        "docs_impact": "docs/README.md",
        "cleanup": "无（理由：不替换旧实现）",
        "shared_context": "接口与命名以 src 现有模块为准",
    })
    rows = normalize_plan({"tasks": [build]})
    row = rows[0]
    assert row["edge_cases"] == ["空输入回退默认值"], row
    assert row["human_decisions"] == ["是否启用实盘由人确认"], row
    assert row["docs_impact"] == "docs/README.md"
    assert row["cleanup"].startswith("无（理由")
    assert row["shared_context"].startswith("接口与命名")


def test_advisory_alias_and_text_coercion():
    """shared_contract 别名接上；dict/list 形五要素规整成有界文本，
    不许以 repr 冒充"写了"。"""
    build = task("build", kind="executor", writes=["out.txt"])
    build.update({
        "shared_contract": "接口签名以现有模块为准",
        "docs_impact": ["docs/A.md", "docs/B.md"],
        "cleanup": {"unexpected": "shape"},
        "ui_impact": "x" * 9000,
    })
    row = normalize_plan({"tasks": [build]})[0]
    assert row["shared_context"].startswith("接口签名"), row
    assert row["docs_impact"] == "docs/A.md；docs/B.md", row
    assert row["cleanup"] == "", row
    assert len(row["ui_impact"]) == 4000, row


def test_field_contract_passthrough_and_unknown_extra():
    """planner 语义字段不静默丢；未知字段进 extra 有界透传。"""
    build = task("build", kind="executor", writes=["out.txt"])
    build.update({"read_set": ["src/a.py"], "inputs": ["in"],
                  "outputs": ["out"], "ports": [{"name": "api"}],
                  "approval": "external_contact",
                  "requirement_ids": ["r1"], "custom_semantic": "keep-me",
                  "huge": "x" * 9000})
    row = normalize_plan({"tasks": [build]})[0]
    assert row["read_set"] == ["src/a.py"], row
    assert row["inputs"] == ["in"] and row["outputs"] == ["out"], row
    assert row["ports"] and row["approval"] == "external_contact", row
    assert row["requirement_ids"] == ["r1"], row
    assert row["extra"]["custom_semantic"] == "keep-me", row
    assert len(row["extra"]["huge"]) <= 1000, row


def test_build_rubric_cannot_escape_verify_and_design_rubric_ok():
    from agent_stack.flow.plan_check import deterministic_plan_problems
    raw = task("build", kind="executor", writes=["out.txt"])
    raw.update({"purpose": "build", "rubric": ["看起来对"]})
    build = normalize_plan({"tasks": [raw]})[0]
    problems = deterministic_plan_problems([build], frozen=[])
    assert any("verify_commands" in p for p in problems["build"]), problems
    raw = task("design", kind="executor", writes=["design.md"])
    raw.update({"purpose": "design", "rubric": ["方案完整"]})
    design = normalize_plan({"tasks": [raw]})[0]
    assert deterministic_plan_problems([design], frozen=[]) == {}


def test_deterministic_subset_frozen_cross_slice_license_approval():
    from agent_stack.flow.plan_check import deterministic_plan_problems
    rows = []
    for tid, writes, verify in (
            ("a", ["src/agent_stack/flow/x.py"], ["true"]),
            ("b", ["b.txt"], ["cat src/agent_stack/flow/x.py"]),
            ("c", ["c.txt"], ["true"]),
            ("d", ["requirements.txt"], ["true"])):
        row = task(tid, kind="executor", writes=writes)
        row.update({"purpose": "build", "verify_commands": verify})
        rows.append(row)
    rows[2]["approval"] = "external_contact"
    bad = normalize_plan({"tasks": rows})
    problems = deterministic_plan_problems(
        bad, frozen=["src/agent_stack/flow/**"], stack=[])
    assert any("冻结" in p for p in problems["a"]), problems
    assert any("depends_on" in p for p in problems["b"]), problems
    assert any("external_contact" in p for p in problems["c"]), problems
    assert problems.get("__stack__"), problems


if __name__ == "__main__":
    test_field_contract_passthrough_and_unknown_extra()
    test_build_rubric_cannot_escape_verify_and_design_rubric_ok()
    test_deterministic_subset_frozen_cross_slice_license_approval()
    test_plan_rejects_missing_dependency_and_cycle()
    test_plan_rejects_unsafe_write_paths()
    test_parallel_wave_obeys_switch_dependencies_and_write_conflicts()
    test_plan_rejects_malformed_verify_deps_and_paths()
    test_parallel_flag_accepts_string_false_and_normalizes()
    test_plan_rejects_too_many_tasks()
    test_verify_timeout_normalization()
    test_explorer_without_write_set_gets_investigation_artifact()
    test_advisory_fields_survive_normalize_plan()
    test_advisory_alias_and_text_coercion()
    print("unit task DAG tests passed")
