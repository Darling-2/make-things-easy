import contextlib
import importlib
import os
import pathlib
import subprocess
import sys
import unittest
from types import SimpleNamespace
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[2]
SRC = ROOT / "src"
sys.path.insert(0, str(SRC))

BRIEF = importlib.import_module("agent_stack.contracts.brief")
QD = importlib.import_module("agent_stack.flow.quad_decomposition")
QDF = importlib.import_module("agent_stack.flow.quad_delegation_flow")
WS = importlib.import_module("agent_stack.flow.workspace")
BRIEF_SCHEMA = BRIEF.BRIEF_SCHEMA
brief_prompt_text = BRIEF.brief_prompt_text
brief_to_markdown = BRIEF.brief_to_markdown
build_brief = BRIEF.build_brief
validate_brief = BRIEF.validate_brief


def _coupled_decision(include_contract_node):
    children = []
    if include_contract_node:
        children.append({
            "name": "u0_contracts", "goal": "Design the shared interface",
            "kind": "design", "deliverable": "interface contract",
            "acceptance": "Provider and consumer shapes are explicit",
            "write_set": ["src/interface.md"],
        })
    contract_dep = ["u0_contracts"] if include_contract_node else []
    children.extend([
        {"name": "u1", "goal": "Build the provider", "kind": "build",
         "unit_id": "unit-u1",
         "deliverable": "src/provider.py", "acceptance": "Provider passes tests",
         "write_set": ["src/provider.py"], "depends_on": contract_dep},
        {"name": "u2", "goal": "Build the consumer", "kind": "build",
         "unit_id": "unit-u2",
         "deliverable": "src/consumer.py", "acceptance": "Consumer passes tests",
         "write_set": ["src/consumer.py"],
         "depends_on": [*contract_dep, "u1"]},
    ])
    return {
        "schema": QD.TREE_SCHEMA,
        "subdivide": True,
        "reason": "Separate coupled provider and consumer implementation",
        "children": children,
        "contracts": [{"provider_id": "u1", "consumer_id": "u2",
                       "interface_name": "provider-api"}],
        "aspects": [
            {"id": "situation", "kind": "situation",
             "question": "What existing interface must be preserved?",
             "status": "covered_by_child", "owner": "u1", "evidence": ""},
            {"id": "verification", "kind": "verification",
             "question": "How is the integrated interface checked?",
             "status": "covered_by_parent", "evidence": "Parent runs integration checks"},
        ],
    }


class QuadKernelV2Tests(unittest.TestCase):
    def test_quad_modules_import_in_independent_processes(self):
        flow = SRC / "agent_stack" / "flow"
        modules = sorted(path.stem for path in flow.glob("quad_*.py"))
        env = dict(os.environ)
        env["PYTHONPATH"] = os.pathsep.join(
            [str(SRC), env.get("PYTHONPATH", "")]).strip(os.pathsep)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        for module in modules:
            with self.subTest(module=module):
                proc = subprocess.run(
                    [sys.executable, "-c", f"import agent_stack.flow.{module}"],
                    cwd=ROOT, env=env, capture_output=True, text=True)
                self.assertEqual(proc.returncode, 0,
                                 (proc.stdout or "") + (proc.stderr or ""))

    def _commit_with(self, changed, scope, write_set):
        with mock.patch.object(WS, "changed_files", return_value=changed), \
             mock.patch.object(WS, "_changed_since_base", return_value=([], "")), \
             mock.patch.object(WS, "frozen_hit", return_value=[]), \
             mock.patch.object(WS.BC, "integrity_violations", return_value=[]), \
             mock.patch.object(WS, "_stage_and_commit",
                               return_value=(True, "committed", changed)):
            return WS.commit_optimistic(
                ROOT, {"write_set": write_set, "_write_scope": scope})

    def test_three_zone_write_scope_blocks_contract_and_sibling_writes(self):
        scope = {"strict": True,
                 "sibling_write_sets": [["src/shared.py"]],
                 "locked_contract_paths": ["src/api.py"]}
        ok, detail, _ = self._commit_with(
            ["contracts/current.json"], scope, ["src/app.py"])
        self.assertFalse(ok)
        self.assertIn(
            " | 修复指引: 接口契约只读，请写 contract_cr.json 走契约变更流程",
            detail)
        ok, detail, _ = self._commit_with(
            ["src/shared.py"], scope, ["src/app.py"])
        self.assertFalse(ok)
        self.assertIn("兄弟独占 write_set", detail)
        ok, detail, _ = self._commit_with(
            ["src/api.py"], scope, ["src/app.py"])
        self.assertFalse(ok)
        self.assertIn("contract_cr.json", detail)

    def test_three_zone_write_scope_allows_owned_write_set_and_tests(self):
        scope = {"strict": True,
                 "sibling_write_sets": [["src/shared.py"]],
                 "locked_contract_paths": []}
        ok, detail, changed = self._commit_with(
            ["src/app.py", "tests/test_app.py"], scope, ["src/app.py"])
        self.assertTrue(ok, detail)
        self.assertEqual(changed, ["src/app.py", "tests/test_app.py"])

    def test_peer_write_sets_ignore_concurrent_unit_files(self):
        scope = {"strict": True,
                 "sibling_write_sets": [],
                 "locked_contract_paths": [],
                 "peer_write_sets": [["src/peer.py"]]}
        ok, detail, _ = self._commit_with(
            ["src/app.py", "src/peer.py"], scope, ["src/app.py"])
        self.assertTrue(ok, detail)

    def test_coupled_builds_require_u0_contracts_unless_ready(self):
        decision = _coupled_decision(False)
        problems = QD.tree_problems(
            decision, parent_goal="Ship the integrated feature",
            parent_write_set=["src"])
        self.assertTrue(any("u0_contracts" in problem for problem in problems))
        ready_problems = QD.tree_problems(
            decision, parent_goal="Ship the integrated feature",
            parent_write_set=["src"], ready_contracts=[{"key": "provider-api"}])
        self.assertFalse(any("u0_contracts" in problem
                             for problem in ready_problems))
        planned = _coupled_decision(True)
        self.assertEqual(QD.tree_problems(
            planned, parent_goal="Ship the integrated feature",
            parent_write_set=["src"]), [])

    def test_plain_dependency_chain_without_contract_needs_passes(self):
        children = [
            {"name": "u1", "goal": "Build the base module", "kind": "build",
             "unit_id": "unit-u1", "deliverable": "src/base.py",
             "acceptance": "Base passes tests", "write_set": ["src/base.py"],
             "exports": [{"key": "base-api"}]},
            {"name": "u2", "goal": "Build the app on top", "kind": "build",
             "unit_id": "unit-u2", "deliverable": "src/app.py",
             "acceptance": "App passes tests", "write_set": ["src/app.py"],
             "depends_on": ["u1"]},
        ]
        decision = {
            "schema": QD.TREE_SCHEMA,
            "subdivide": True,
            "reason": "Ordered build steps with no shared interface coupling",
            "children": children,
            "aspects": [
                {"id": "situation", "kind": "situation",
                 "question": "What existing interface must be preserved?",
                 "status": "covered_by_child", "owner": "u1", "evidence": ""},
                {"id": "verification", "kind": "verification",
                 "question": "How is the integrated result checked?",
                 "status": "covered_by_parent",
                 "evidence": "Parent runs integration checks"},
            ],
        }
        self.assertEqual(QD.tree_problems(
            decision, parent_goal="Ship the feature",
            parent_write_set=["src"]), [])

    def test_build_child_write_set_must_strictly_shrink(self):
        decision = _coupled_decision(True)
        decision["children"][1]["write_set"] = ["src"]
        problems = QD.tree_problems(
            decision, parent_goal="Ship the integrated feature",
            parent_write_set=["src"])
        self.assertTrue(any("空套娃" in problem for problem in problems))

    def test_second_same_failure_appends_children_in_place(self):
        retry = {"status": "needs_review", "verify_ok": False,
                 "attempt_level": 1, "attempt_fingerprints": ["same-defect"]}
        self.assertTrue(QDF._retry_fission_eligible(retry))
        self.assertFalse(QDF._retry_fission_eligible(
            {**retry, "status": "completed", "verify_ok": True}))

        class Store:
            def __init__(self):
                self.parent = SimpleNamespace(
                    unit_id="root", children_ids=["old-child"],
                    control_state="running", inherit_context={}, rev=0)
                self.append_used = None

            def intervention_control_locked(self):
                return contextlib.nullcontext()

            def load(self, unit_id):
                return self.parent

            def create_children(self, parent_id, specs, *, max_units=0,
                                append=False):
                self.append_used = append
                children = [SimpleNamespace(unit_id=spec["unit_id"])
                            for spec in specs]
                if append:
                    self.parent.children_ids.extend(
                        child.unit_id for child in children)
                return children

            def update(self, unit_id, expected_rev, **fields):
                for key, value in fields.items():
                    setattr(self.parent, key, value)
                self.parent.rev += 1
                return self.parent

            def wait_for_children(self, unit_id, expected_rev):
                self.parent.rev += 1
                return self.parent

            def append_event(self, unit_id, event):
                return None

        store = Store()
        ctx = SimpleNamespace(store=store, topic="topic", root_id="root")
        specs = [{"unit_id": "dyn-atomic", "name": "atomic-fix"}]
        requests = [({"id": "task-1"}, {"children": specs})]
        with mock.patch.object(QDF._Q_quad_context, "_unit_total_budget",
                               return_value=10), \
             mock.patch("agent_stack.flow.quad_contracts.finalize_contracts",
                        return_value={}):
            QDF._commit_delegation_wave(ctx, store.parent, specs,
                                        requests, wave=1)
        self.assertIs(store.append_used, True)
        self.assertIn("dyn-atomic", store.parent.children_ids)

    def test_brief_source_policy_boundaries_and_perf_measurement(self):
        brief = build_brief("Measure performance before and after",
                            task_type="perf", now="2027-01-01")
        self.assertEqual(brief["schema"], BRIEF_SCHEMA)
        self.assertEqual(brief["source_policy"], "internal_only")
        self.assertTrue(any("reuse-search.py" in item and "global_index" in item
                            for item in brief["constraints"]))
        self.assertTrue(any("acceptance" in item and "write_set" in item
                            for item in brief["constraints"]))
        joined = " ".join(row["acceptance"]
                           for row in brief["deliverables"])
        self.assertIn("before/after", joined)
        self.assertIn("inconclusive", joined)
        self.assertEqual(validate_brief(brief), [])
        prompt = brief_prompt_text(brief)
        self.assertIn("reuse-search.py", prompt)
        self.assertIn("internal_only", brief_to_markdown(brief))
        external = build_brief(
            "Compare external references", delivery={
                "source_policy": "external_allowed"}, now="2027-01-01")
        self.assertEqual(external["source_policy"], "external_allowed")
        self.assertEqual(validate_brief(external), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
