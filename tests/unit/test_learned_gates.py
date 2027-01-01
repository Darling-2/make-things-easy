"""声明式学习规则引擎、候选双盲验真与幂等挂载的单元测试（仅临时目录）。"""

from __future__ import annotations

import importlib.util
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src"
sys.path.insert(0, str(SRC))

from agent_stack.ops import learned_gates as LG  # noqa: E402
from agent_stack.flow import gate_candidates as GC  # noqa: E402
from agent_stack.flow import lessons as LS  # noqa: E402
from agent_stack.store.topic import TopicStore, tag_for  # noqa: E402

_LINT_SPEC = importlib.util.spec_from_file_location(
    "learned_gates_lint_under_test", ROOT / "scripts" / "lint.py")
LINT = importlib.util.module_from_spec(_LINT_SPEC)
_LINT_SPEC.loader.exec_module(LINT)


def make_rule(rid="r1", op="forbid_ast_call", params=None, guide="按指引修复"):
    if params is None:
        params = {"target": "eval"}
    return {"id": rid, "op": op, "params": params, "fix_guide": guide}


def write_config(directory, data):
    path = Path(directory) / "learned-gates.json"
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return path


class ValidateRuleTests(unittest.TestCase):
    def test_four_ops_valid(self):
        rules = [
            make_rule(op="forbid_ast_call",
                      params={"target": "os.system"}),
            make_rule(op="forbid_import_prefix",
                      params={"prefix": "requests", "paths": ["src"]}),
            make_rule(op="forbid_token_regex",
                      params={"pattern": r"eval\("}),
            make_rule(op="require_ast_call_with",
                      params={"call": "open", "paired_call": "close"}),
        ]
        for rule in rules:
            self.assertEqual(LG.validate_rule(rule), [], rule)

    def test_missing_and_empty_fields(self):
        errors = LG.validate_rule({"id": "x", "op": "forbid_ast_call"})
        self.assertTrue(any("params" in e for e in errors), errors)
        self.assertTrue(any("fix_guide" in e for e in errors), errors)
        self.assertTrue(any("id" in e for e in LG.validate_rule(
            {"id": "  ", "op": "x", "params": {}, "fix_guide": "g"})),
            "空白 id 应报错")
        self.assertTrue(LG.validate_rule({"id": "x", "op": "x",
                                          "params": {}, "fix_guide": "g"}))

    def test_bad_params(self):
        cases = [
            make_rule(op="forbid_ast_call", params={"target": ""}),
            make_rule(op="forbid_import_prefix",
                      params={"prefix": "requests"}),
            make_rule(op="forbid_import_prefix",
                      params={"prefix": "requests", "paths": []}),
            make_rule(op="forbid_token_regex",
                      params={"pattern": "("}),
            make_rule(op="require_ast_call_with",
                      params={"call": "open"}),
            make_rule(op="require_ast_call_with",
                      params={"call": "open", "protect": "nope"}),
            make_rule(op="require_ast_call_with",
                      params={"call": "open", "scope": "nope"}),
            make_rule(op="forbid_ast_call",
                      params={"target": "os.system", "allow_paths": "x"}),
        ]
        for rule in cases:
            self.assertTrue(LG.validate_rule(rule), rule)

    def test_validate_rules_index_and_config(self):
        errors = LG.validate_rules([{"id": "a", "op": "bad"}])
        self.assertTrue(any("rules[0]" in e for e in errors), errors)
        self.assertEqual(LG.validate_config({"version": 1, "rules": []}), [])
        self.assertTrue(LG.validate_config({"version": 2, "rules": []}))
        self.assertTrue(LG.validate_config({"rules": "nope"}))
        self.assertTrue(LG.validate_config("nope"))


class LoadAndUpsertTests(unittest.TestCase):
    def test_missing_file_returns_empty(self):
        with tempfile.TemporaryDirectory() as td:
            self.assertEqual(LG.load_rules(Path(td) / "absent.json"), [])

    def test_bad_json_raises_deterministic(self):
        with tempfile.TemporaryDirectory() as td:
            path = write_config(td, {"version": 1, "rules": []})
            path.write_text("{not json", encoding="utf-8")
            with self.assertRaises(LG.LearnedGateConfigError):
                LG.load_rules(path)

    def test_invalid_rule_raises_and_does_not_overwrite(self):
        with tempfile.TemporaryDirectory() as td:
            path = write_config(td, {"version": 1, "rules": []})
            before = path.read_text(encoding="utf-8")
            with self.assertRaises(LG.LearnedGateConfigError):
                LG.upsert_rule(path, {"id": "x", "op": "nope"})
            self.assertEqual(path.read_text(encoding="utf-8"), before)

    def test_upsert_idempotent_overwrite(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "learned-gates.json"
            first = make_rule("dup", "forbid_ast_call",
                              {"target": "os.system"}, "旧指引")
            result = LG.upsert_rule(path, first)
            self.assertTrue(result["created"])
            self.assertEqual(result["total"], 1)
            second = make_rule("dup", "forbid_ast_call",
                               {"target": "subprocess.run"}, "新指引")
            again = LG.upsert_rule(path, second)
            self.assertFalse(again["created"])
            self.assertEqual(again["total"], 1)
            data = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(len(data["rules"]), 1)
            self.assertEqual(data["rules"][0]["params"]["target"],
                             "subprocess.run")
            self.assertEqual(data["rules"][0]["fix_guide"], "新指引")

    def test_upsert_writes_new_id_and_nested_dir(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "nested" / "deep" / "learned-gates.json"
            result = LG.upsert_rule(path, make_rule("a"))
            self.assertTrue(result["created"])
            self.assertEqual(LG.load_rules(path)[0]["id"], "a")

    def test_upsert_write_failure_is_os_error(self):
        with tempfile.TemporaryDirectory() as td:
            blocker = Path(td) / "blocker"
            blocker.write_text("x", encoding="utf-8")
            bad_path = blocker / "learned-gates.json"
            with self.assertRaises(OSError):
                LG.upsert_rule(bad_path, make_rule("a"))


class OperatorTests(unittest.TestCase):
    def _kinds(self, text, path, rule):
        return LG.check_source(text, path, [rule])

    def test_forbid_ast_call_exact_and_alias(self):
        rule = make_rule("ban", "forbid_ast_call",
                         {"target": "os.system"})
        hit = self._kinds("import os\nos.system('x')\n",
                          "src/a.py", rule)
        self.assertEqual(len(hit), 1)
        self.assertEqual(hit[0]["line"], 2)
        self.assertEqual(hit[0]["kind"], "learned:ban")
        self.assertIn("修复指引", hit[0]["msg"])
        alias = self._kinds(
            "from os import system\nsystem('x')\n", "src/a.py", rule)
        self.assertEqual(len(alias), 1)
        self.assertEqual(self._kinds("x = 'os.system'\n", "src/a.py", rule), [])

    def test_forbid_ast_call_allow_paths(self):
        rule = make_rule("ban", "forbid_ast_call",
                         {"target": "os.system",
                          "allow_paths": ["src/ops/"]})
        self.assertEqual(
            self._kinds("import os\nos.system('x')\n",
                        "src/ops/keep.py", rule), [])
        self.assertEqual(
            len(self._kinds("import os\nos.system('x')\n",
                            "src/flow/a.py", rule)), 1)

    def test_forbid_import_prefix_scope_and_boundary(self):
        rule = make_rule("no-req", "forbid_import_prefix",
                         {"prefix": "requests", "paths": ["src"]})
        self.assertEqual(len(self._kinds(
            "import requests\n", "src/agent_stack/x.py", rule)), 1)
        self.assertEqual(self._kinds(
            "import requests\n", "tests/x.py", rule), [])
        from_import = self._kinds(
            "from requests import sessions\n", "src/x.py", rule)
        self.assertEqual(len(from_import), 1)
        boundary = self._kinds(
            "import requests_plus\n", "src/x.py", rule)
        self.assertEqual(boundary, [])

    def test_token_regex_ignores_comments_and_strings(self):
        rule = make_rule("no-eval", "forbid_token_regex",
                         {"pattern": r"eval\("})
        self.assertEqual(self._kinds("x = 1  # eval(\n", "a.py", rule), [])
        self.assertEqual(self._kinds('s = "eval("\n', "a.py", rule), [])
        self.assertEqual(len(self._kinds("eval('x')\n", "a.py", rule)), 1)

    def test_require_paired_call_missing_and_present(self):
        rule = make_rule("close", "require_ast_call_with",
                         {"call": "open", "paired_call": "close"})
        missing = "def f():\n    fh = open('a')\n    return fh\n"
        self.assertEqual(len(self._kinds(missing, "a.py", rule)), 1)
        present = ("def f():\n    fh = open('a')\n"
                   "    fh.close()\n")
        self.assertEqual(self._kinds(present, "a.py", rule), [])

    def test_require_try_finally_and_with(self):
        finally_rule = make_rule(
            "close-finally", "require_ast_call_with",
            {"call": "open", "paired_call": "close",
             "protect": "try_finally"})
        good = ("def f():\n    fh = open('a')\n"
                "    try:\n        return fh\n"
                "    finally:\n        fh.close()\n")
        self.assertEqual(self._kinds(good, "a.py", finally_rule), [])
        bare_finally = make_rule(
            "fin", "require_ast_call_with",
            {"call": "open", "protect": "try_finally"})
        self.assertEqual(self._kinds(
            "def f():\n    fh = open('a')\n"
            "    try:\n        pass\n    finally:\n        pass\n",
            "a.py", bare_finally), [])
        with_rule = make_rule(
            "withopen", "require_ast_call_with",
            {"call": "open", "protect": "with"})
        self.assertEqual(self._kinds(
            "with open('a') as fh:\n    pass\n", "a.py", with_rule), [])
        self.assertEqual(len(self._kinds(
            "def f():\n    open('a')\n", "a.py", with_rule)), 1)

    def test_require_does_not_count_nested_function(self):
        rule = make_rule("close", "require_ast_call_with",
                         {"call": "open", "paired_call": "close"})
        text = ("def outer():\n    fh = open('a')\n"
                "    def inner():\n        fh.close()\n")
        hits = self._kinds(text, "a.py", rule)
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["line"], 2)

    def test_require_file_scope(self):
        rule = make_rule("close-file", "require_ast_call_with",
                         {"call": "open", "paired_call": "close",
                          "scope": "file"})
        text = ("def a():\n    open('x')\n"
                "def b():\n    fh = open('y')\n    fh.close()\n")
        self.assertEqual(self._kinds(text, "a.py", rule), [])

    def test_invalid_rule_does_not_raise(self):
        violations = LG.check_source(
            "x = 1\n", "a.py", [{"id": "bad", "op": "nope",
                                 "params": {}, "fix_guide": ""}])
        self.assertEqual(len(violations), 1)
        self.assertEqual(violations[0]["kind"], "learned:bad")


class ScanTreeTests(unittest.TestCase):
    def test_scan_tree_finds_files_and_skips_cache(self):
        rule = make_rule("ban", "forbid_ast_call", {"target": "eval"})
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "a.py").write_text("eval('x')\n", encoding="utf-8")
            (root / "clean.py").write_text("x = 1\n", encoding="utf-8")
            cache = root / "__pycache__"
            cache.mkdir()
            (cache / "c.py").write_text("eval('y')\n", encoding="utf-8")
            found = LG.scan_tree(root, [rule])
            self.assertEqual(len(found), 1)
            self.assertEqual(found[0]["file"], str(root / "a.py"))


class VerifyCandidateTests(unittest.TestCase):
    def _candidate(self, rule):
        return GC.make_candidate(
            kind="lint", target="defect:x", description="d",
            fingerprint="fp-x", rule_spec=rule)

    def test_rule_spec_double_blind(self):
        rule = make_rule("ban-eval", "forbid_ast_call",
                         {"target": "eval"})
        cand = self._candidate(rule)
        ok = GC.verify_candidate(
            cand, fault_samples=["eval('1')"], live_samples=["x = 1\n"])
        self.assertTrue(ok["ok"], ok)
        self.assertEqual(ok["rule_id"], "ban-eval")
        self.assertTrue(ok["rule_valid"])
        missed = GC.verify_candidate(
            cand, fault_samples=["x = 1\n"], live_samples=[])
        self.assertFalse(missed["ok"])
        self.assertTrue(missed["missed"])
        fp = GC.verify_candidate(
            cand, fault_samples=["eval('1')"],
            live_samples=["eval('accidental')\n"])
        self.assertFalse(fp["ok"])
        self.assertTrue(fp["false_positives"])

    def test_invalid_spec_marks_verify_failed(self):
        cand = self._candidate({"id": "broken", "op": "nope",
                                "params": {}, "fix_guide": "g"})
        result = GC.verify_candidate(
            cand, fault_samples=["eval('1')"], live_samples=[])
        self.assertFalse(result["ok"])
        self.assertFalse(result["rule_valid"])
        self.assertTrue(result["rule_errors"])

    def test_without_rule_spec_keeps_token_detector(self):
        cand = GC.make_candidate(
            kind="test", target="fp-x", description="d",
            fingerprint="fp-x")
        ok = GC.verify_candidate(
            cand, fault_samples=["contains fp-x"],
            live_samples=["clean"])
        self.assertTrue(ok["ok"], ok)
        self.assertNotIn("rule_id", ok)


class MountTests(unittest.TestCase):
    def _approved(self, rule, verified_ok=True):
        return {
            "id": "gc-x", "status": "approved", "rule_spec": rule,
            "verified": {"ok": verified_ok},
        }

    def test_guard_conditions(self):
        rule = make_rule("r")
        self.assertEqual(
            GC.mounted_on_approve({"status": "approved",
                                    "verified": {"ok": True}},
                                   config_path="x")["reason"],
            "no_rule_spec")
        self.assertEqual(
            GC.mounted_on_approve(
                {"rule_spec": rule, "status": "pending",
                 "verified": {"ok": True}}, config_path="x")["reason"],
            "not_approved")
        self.assertEqual(
            GC.mounted_on_approve(
                self._approved(rule, False), config_path="x")["reason"],
            "not_verified")

    def test_mount_idempotent(self):
        rule = make_rule("r1")
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / "learned-gates.json"
            first = GC.mounted_on_approve(
                self._approved(rule), config_path=cfg)
            self.assertTrue(first["mounted"])
            second = GC.mounted_on_approve(
                self._approved(rule), config_path=cfg)
            self.assertTrue(second["mounted"])
            self.assertFalse(second["created"])
            self.assertEqual(len(LG.load_rules(cfg)), 1)

    def test_mount_invalid_and_write_failure(self):
        with tempfile.TemporaryDirectory() as td:
            bad_rule = {"id": "x", "op": "nope", "params": {},
                        "fix_guide": "g"}
            result = GC.mounted_on_approve(
                self._approved(bad_rule),
                config_path=Path(td) / "cfg.json")
            self.assertFalse(result["mounted"])
            self.assertEqual(result["reason"], "invalid_rule")
            blocker = Path(td) / "blocker"
            blocker.write_text("x", encoding="utf-8")
            valid_rule = make_rule(
                "r", "forbid_ast_call", {"target": "eval"})
            failed = GC.mounted_on_approve(
                self._approved(valid_rule),
                config_path=blocker / "cfg.json")
            self.assertFalse(failed["mounted"])
            self.assertEqual(failed["reason"], "write_failed")

    def test_decide_approve_mounts_and_reject_does_not(self):
        rule = make_rule("r-decide", "forbid_ast_call",
                         {"target": "eval"})
        with tempfile.TemporaryDirectory() as td:
            life = Path(td) / "life"
            life.mkdir()
            cfg = Path(td) / "learned-gates.json"
            cand = GC.make_candidate(
                kind="lint", target="t", description="d",
                fingerprint="fp-decide", rule_spec=rule)
            verified = GC.verify_candidate(
                cand, fault_samples=["eval('1')"], live_samples=["x=1"])
            rec, _ = GC.record_candidate(
                {**cand, "verified": verified}, life_dir=str(life))
            done = GC.decide(rec["id"], "approved", life_dir=str(life),
                             config_path=str(cfg))
            self.assertEqual(done["status"], "approved")
            self.assertTrue(cfg.is_file())
            self.assertEqual(LG.load_rules(cfg)[0]["id"], "r-decide")
            GC.decide(rec["id"], "rejected", life_dir=str(life),
                      config_path=str(cfg))

    def test_decide_without_mount_keeps_config_absent(self):
        with tempfile.TemporaryDirectory() as td:
            life = Path(td) / "life"
            life.mkdir()
            cfg = Path(td) / "learned-gates.json"
            cand = GC.make_candidate(
                kind="test", target="t", description="d",
                fingerprint="fp-no-spec")
            rec, _ = GC.record_candidate(cand, life_dir=str(life))
            GC.decide(rec["id"], "approved", life_dir=str(life),
                      config_path=str(cfg))
            self.assertFalse(cfg.exists())

    def test_decide_mount_failure_does_not_break_queue(self):
        with tempfile.TemporaryDirectory() as td:
            life = Path(td) / "life"
            life.mkdir()
            blocker = Path(td) / "blocker"
            blocker.write_text("x", encoding="utf-8")
            rule = make_rule("r-bad-path", "forbid_ast_call",
                             {"target": "eval"})
            cand = GC.make_candidate(
                kind="lint", target="t", description="d",
                fingerprint="fp-bad-path", rule_spec=rule)
            verified = {"ok": True}
            rec, _ = GC.record_candidate(
                {**cand, "verified": verified}, life_dir=str(life))
            done = GC.decide(rec["id"], "approved", life_dir=str(life),
                             config_path=str(blocker / "cfg.json"))
            self.assertEqual(done["status"], "approved")
            self.assertEqual(
                GC.load_candidates(life_dir=str(life))[0]["status"],
                "approved")


class LintWiringTests(unittest.TestCase):
    def test_check_file_adds_learned_kind_and_guide(self):
        rule = make_rule("ban-os", "forbid_ast_call",
                         {"target": "os.system"}, "改用安全执行接口")
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "x.py"
            path.write_text("import os\nos.system('x')\n",
                            encoding="utf-8")
            problems = LINT.check_file(path, [rule])
            learned = [p for p in problems
                       if str(p["kind"]).startswith("learned:")]
            self.assertEqual(len(learned), 1)
            self.assertEqual(learned[0]["kind"], "learned:ban-os")
            self.assertIn(" | 修复指引: ", learned[0]["msg"])
            self.assertIn("改用安全执行接口", learned[0]["msg"])

    def test_clean_file_has_no_learned_problems(self):
        rule = make_rule("ban-os", "forbid_ast_call",
                         {"target": "os.system"})
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "x.py"
            path.write_text("value = 1\n", encoding="utf-8")
            problems = LINT.check_file(path, [rule])
            self.assertEqual(
                [p for p in problems
                 if str(p["kind"]).startswith("learned:")], [])

    def test_empty_rules_short_circuits(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "x.py"
            path.write_text("eval('x')\n", encoding="utf-8")
            self.assertEqual(LINT.check_learned_source(path, "eval('x')\n",
                                                      []), [])

    def test_config_error_problem(self):
        old = LINT._LEARNED_CONFIG_ERROR
        try:
            LINT._LEARNED_CONFIG_ERROR = "rules 必须是列表"
            problems = LINT.check_learned_config()
            self.assertEqual(len(problems), 1)
            self.assertEqual(problems[0]["kind"], "learned:config")
            self.assertIn("修复指引", problems[0]["msg"])
        finally:
            LINT._LEARNED_CONFIG_ERROR = old


class AutoDoubleBlindRecordTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.life = self.root / "life"
        self.life.mkdir()
        self.live = self.root / "live"
        self.live.mkdir()

    def tearDown(self):
        self._tmp.cleanup()

    def _clean(self, name="clean.py", text="value = 1\n"):
        path = self.live / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def _candidate(self, rule, fingerprint="fp-auto-double-blind", **kw):
        return GC.make_candidate(
            kind="lint", target="defect:guard", description="禁止危险调用",
            fingerprint=fingerprint, rule_spec=rule, **kw)

    def test_pass_auto_verify_then_approve_mounts(self):
        self._clean()
        rule = make_rule("ban-eval", "forbid_ast_call", {"target": "eval"})
        cand = self._candidate(rule, fault_samples=["eval('1')\n"])
        rec, created = GC.record_candidate(
            cand, life_dir=str(self.life), live_root=str(self.live))
        self.assertTrue(created)
        self.assertFalse(rec.get("rejected"), rec)
        self.assertTrue(rec["verified"]["ok"], rec["verified"])
        self.assertEqual(rec["verified"]["rule_id"], "ban-eval")
        cfg = self.root / "learned-gates.json"
        done = GC.decide(rec["id"], "approved", life_dir=str(self.life),
                         config_path=str(cfg))
        self.assertEqual(done["status"], "approved")
        self.assertTrue(cfg.is_file())
        self.assertEqual(LG.load_rules(cfg)[0]["id"], "ban-eval")

    def test_false_positive_hard_rejected_without_queue_write(self):
        self._clean("accidental.py", "eval('already-used')\n")
        rule = make_rule("ban-eval", "forbid_ast_call", {"target": "eval"})
        cand = self._candidate(rule, fault_samples=["eval('1')\n"])
        rec, created = GC.record_candidate(
            cand, life_dir=str(self.life), live_root=str(self.live))
        self.assertFalse(created)
        self.assertTrue(rec.get("rejected"))
        self.assertEqual(rec["reason"], "false_positives")
        self.assertTrue(rec["verified"]["false_positives"])
        self.assertFalse(GC.queue_path(self.life).exists())
        self.assertEqual(GC.load_candidates(life_dir=str(self.life)), [])

    def test_missed_fault_sample_rejected(self):
        self._clean()
        rule = make_rule("ban-eval", "forbid_ast_call", {"target": "eval"})
        cand = self._candidate(rule, fault_samples=["x = 1\n"])
        rec, created = GC.record_candidate(
            cand, life_dir=str(self.life), live_root=str(self.live))
        self.assertFalse(created)
        self.assertEqual(rec["reason"], "missed_fault_samples")
        self.assertTrue(rec["verified"]["missed"])
        self.assertFalse(GC.queue_path(self.life).exists())

    def test_invalid_rule_spec_rejected(self):
        self._clean()
        bad = {"id": "broken", "op": "nope", "params": {}, "fix_guide": "g"}
        cand = self._candidate(bad, fault_samples=["eval('1')\n"])
        rec, created = GC.record_candidate(
            cand, life_dir=str(self.life), live_root=str(self.live))
        self.assertFalse(created)
        self.assertEqual(rec["reason"], "invalid_rule")
        self.assertFalse(rec["verified"]["rule_valid"])
        self.assertFalse(GC.queue_path(self.life).exists())

    def test_without_rule_spec_keeps_legacy_enqueue(self):
        cand = GC.make_candidate(
            kind="test", target="tests/x.py", description="回归测试",
            fingerprint="fp-no-spec-auto")
        rec, created = GC.record_candidate(cand, life_dir=str(self.life))
        self.assertTrue(created)
        self.assertEqual(rec["id"], cand["id"])
        self.assertEqual(len(GC.load_candidates(life_dir=str(self.life))), 1)

    def test_fault_samples_on_candidate_are_used(self):
        self._clean()
        rule = make_rule("ban-eval", "forbid_ast_call", {"target": "eval"})
        cand = self._candidate(rule)
        cand["fault_samples"] = ["eval('1')\n"]
        rec, created = GC.record_candidate(
            cand, life_dir=str(self.life), live_root=str(self.live))
        self.assertTrue(created, rec)
        self.assertTrue(rec["verified"]["ok"])

    def test_spec_embedded_positive_used_and_stripped_on_mount(self):
        self._clean()
        rule = make_rule("ban-eval", "forbid_ast_call", {"target": "eval"})
        rule["positive"] = ["eval('1')\n"]
        cand = self._candidate(rule)
        rec, created = GC.record_candidate(
            cand, life_dir=str(self.life), live_root=str(self.live))
        self.assertTrue(created, rec)
        cfg = self.root / "cfg.json"
        GC.decide(rec["id"], "approved", life_dir=str(self.life),
                  config_path=str(cfg))
        mounted = LG.load_rules(cfg)[0]
        self.assertEqual(mounted["id"], "ban-eval")
        self.assertNotIn("positive", mounted)
        self.assertNotIn("fault_samples", mounted)

    def test_explicit_live_samples_and_empty_live_scan(self):
        rule = make_rule("ban-eval", "forbid_ast_call", {"target": "eval"})
        cand = self._candidate(rule, fault_samples=["eval('1')\n"])
        rec, created = GC.record_candidate(
            cand, life_dir=str(self.life), live_samples=["clean = 1\n"])
        self.assertTrue(created, rec)
        self.assertTrue(rec["verified"]["ok"])
        empty = self._candidate(
            rule, fault_samples=["eval('1')\n"],
            fingerprint="fp-empty-live")
        rec2, created2 = GC.record_candidate(
            empty, life_dir=str(self.life), live_samples=[])
        self.assertTrue(created2, rec2)
        self.assertTrue(rec2["verified"]["ok"])

    def test_spec_without_samples_derives_fault_positive(self):
        self._clean()
        rule = make_rule("ban-eval", "forbid_ast_call", {"target": "eval"})
        self.assertTrue(GC.derive_fault_samples(rule))
        cand = self._candidate(rule, fingerprint="fp-derived-positive")
        rec, created = GC.record_candidate(
            cand, life_dir=str(self.life), live_root=str(self.live))
        self.assertTrue(created, rec)
        self.assertTrue(rec["verified"]["ok"], rec["verified"])
        self.assertEqual(rec["verified"]["fault_samples"], 1)
        self.assertTrue(rec["verified"].get("fault_samples_derived"))

    def test_undeducible_spec_without_samples_stays_unverified(self):
        self._clean()
        rule = make_rule("ban-token", "forbid_token_regex",
                         {"pattern": r"eval\("})
        self.assertEqual(GC.derive_fault_samples(rule), [])
        cand = self._candidate(rule, fingerprint="fp-no-positive")
        rec, created = GC.record_candidate(
            cand, life_dir=str(self.life), live_root=str(self.live))
        self.assertTrue(created, rec)
        self.assertFalse(rec["verified"]["ok"])
        self.assertIn("缺少故障正例样本", rec["verified"]["why"])
        cfg = self.root / "unverified.json"
        GC.decide(rec["id"], "approved", life_dir=str(self.life),
                  config_path=str(cfg))
        self.assertFalse(cfg.exists())


class SourceSampleTests(unittest.TestCase):
    def test_collect_skips_pycache_and_reads_py(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "a.py").write_text("x = 1\n", encoding="utf-8")
            cache = root / "__pycache__"
            cache.mkdir()
            (cache / "b.py").write_text("eval('x')\n", encoding="utf-8")
            items = GC.collect_source_samples([str(root)])
            self.assertEqual(len(items), 1)
            self.assertTrue(items[0][0].endswith("a.py"))
            self.assertEqual(items[0][1], "x = 1\n")


class SynthesizeRuleSpecTests(unittest.TestCase):
    def test_explicit_valid_fills_id_and_guide(self):
        spec, err = GC.synthesize_rule_spec(
            rule_spec={"op": "forbid_ast_call",
                       "params": {"target": "eval"}, "fix_guide": "g"})
        self.assertIsNone(err)
        self.assertTrue(spec["id"])
        self.assertEqual(spec["fix_guide"], "g")
        self.assertEqual(spec["params"]["target"], "eval")

    def test_explicit_invalid_returns_error(self):
        spec, err = GC.synthesize_rule_spec(
            rule_spec={"id": "x", "op": "bad", "params": {},
                       "fix_guide": "g"})
        self.assertIsNone(spec)
        self.assertIn("非法", err)

    def test_infer_forbid_ast_call(self):
        spec, err = GC.synthesize_rule_spec(
            target="os.system",
            description="禁止调用 os.system 执行外部命令")
        self.assertIsNone(err, err)
        self.assertEqual(spec["op"], "forbid_ast_call")
        self.assertEqual(spec["params"]["target"], "os.system")
        self.assertTrue(spec["id"])

    def test_infer_import_prefix_defaults_paths(self):
        spec, err = GC.synthesize_rule_spec(
            target="requests", description="禁止导入 requests 第三方库")
        self.assertIsNone(err, err)
        self.assertEqual(spec["op"], "forbid_import_prefix")
        self.assertEqual(spec["params"]["prefix"], "requests")
        self.assertTrue(spec["params"]["paths"])

    def test_infer_require_pair(self):
        spec, err = GC.synthesize_rule_spec(
            target="open", description="调用 open 必须配对 close 关闭")
        self.assertIsNone(err, err)
        self.assertEqual(spec["op"], "require_ast_call_with")
        self.assertEqual(spec["params"]["call"], "open")
        self.assertEqual(spec["params"]["paired_call"], "close")

    def test_infer_token_pattern_from_check(self):
        spec, err = GC.synthesize_rule_spec(
            check={"pattern": r"eval\("}, description="禁止正则匹配 eval 调用")
        self.assertIsNone(err, err)
        self.assertEqual(spec["op"], "forbid_token_regex")
        self.assertEqual(spec["params"]["pattern"], r"eval\(")

    def test_unreliable_lesson_returns_none_with_reason(self):
        spec, err = GC.synthesize_rule_spec(
            target="def ", description="校验 lint 规则对存量源码零误报")
        self.assertIsNone(spec)
        self.assertTrue(err)

    def test_python_keyword_is_not_a_call_target(self):
        spec, err = GC.synthesize_rule_spec(
            target="def", description="禁止 def 定义")
        self.assertIsNone(spec)
        self.assertTrue(err)


class LessonsRuleSpecWiringTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self._saved = {
            key: os.environ.get(key)
            for key in ("AGENT_STACK_TOPICS", "AGENT_STACK_HOME",
                        "AGENT_STACK_LESSONS")}
        os.environ["AGENT_STACK_TOPICS"] = str(self.home / "topics")
        os.environ["AGENT_STACK_HOME"] = str(self.home)
        os.environ["AGENT_STACK_LESSONS"] = "1"
        self.life = self.home / "life"
        self.store = TopicStore()
        self.name = "lint-spec-wired"
        self.store.create(self.name, "g", tag_for("human"))

    def tearDown(self):
        for key, value in self._saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        self._tmp.cleanup()

    def _payload(self, **check_extra):
        check = {"kind": "lint", "target": "os.system",
                 "description": "新增 lint 规则禁止调用 os.system 执行命令"}
        check.update(check_extra)
        return json.dumps({
            "category": "verification",
            "action": "check",
            "principle": "危险的进程调用必须替换为安全的执行接口",
            "why": "裸 shell 执行会放大注入与误操作风险",
            "compare": "旧做法只记录现象；新做法落成可执行静态规则",
            "applies": ["新增进程调用约束时"],
            "avoid": ["一次性排查脚本"],
            "evidence": ["教训材料中反复出现裸进程调用"],
            "same_as": "",
            "check": check,
        }, ensure_ascii=False)

    def test_distill_passes_spec_through_and_mounts_after_approve(self):
        def llm(prompt, **kw):
            return self._payload()

        with mock.patch.object(
                GC, "collect_source_samples",
                return_value=[("clean.py", "value = 1\n")]):
            res = LS.distill(self.store, self.name, kind="landed",
                             life_dir=self.life, llm=llm)
        self.assertTrue(res.get("ok"), res)
        cands = GC.load_candidates(life_dir=str(self.life))
        self.assertEqual(len(cands), 1)
        cand = cands[0]
        self.assertEqual(cand["rule_spec"]["op"], "forbid_ast_call")
        self.assertEqual(cand["rule_spec"]["params"]["target"], "os.system")
        self.assertTrue(cand["verified"]["ok"], cand["verified"])
        cfg = self.home / "learned-gates.json"
        GC.decide(cand["id"], "approved", life_dir=str(self.life),
                  config_path=str(cfg))
        mounted = LG.load_rules(cfg)
        self.assertEqual(len(mounted), 1)
        self.assertEqual(mounted[0]["id"], cand["rule_spec"]["id"])

    def test_distill_rejects_invalid_embedded_spec(self):
        bad_spec = {"id": "broken", "op": "nope", "params": {},
                    "fix_guide": "g"}

        def llm(prompt, **kw):
            return self._payload(rule_spec=bad_spec)

        res = LS.distill(self.store, self.name, kind="landed",
                         life_dir=self.life, llm=llm)
        self.assertFalse(res.get("ok"))
        self.assertIn("rule_spec 非法", res.get("why", ""))
        self.assertEqual(GC.load_candidates(life_dir=str(self.life)), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
