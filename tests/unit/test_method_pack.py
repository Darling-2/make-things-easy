#!/usr/bin/env python3
"""方法包：同错成闸候选、决策账本、验证技能工件、技能引用闸（均为临时目录，不触网）。"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.contracts import TopicPhase  # noqa: E402
from agent_stack.flow import improvement as IMP  # noqa: E402
from agent_stack.flow import phase_cost as PC  # noqa: E402
from agent_stack.flow import decision_journal as DJ  # noqa: E402
from agent_stack.flow import gate_candidates as GC  # noqa: E402
from agent_stack.flow import lessons as LS  # noqa: E402
from agent_stack.flow import verify_skill as VS  # noqa: E402
from agent_stack.contracts import brief as BR  # noqa: E402
from agent_stack.agents import model_tier as MT  # noqa: E402
from agent_stack.ops import comment_debt as CD  # noqa: E402
from agent_stack.ops import docscheck as DC  # noqa: E402
from agent_stack.store.topic import TopicStore, tag_for  # noqa: E402


class GateCandidateTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.life = self.root / "life"

    def tearDown(self):
        self._tmp.cleanup()

    def test_make_record_dedupe_and_decide(self):
        cand = GC.make_candidate(
            kind="test", target="tests/test_x.py",
            description="同类缺陷转回归测试", topic="t1",
            evidence=["ev1"], source="test")
        self.assertEqual(cand["status"], "pending")
        rec, created = GC.record_candidate(cand, life_dir=self.life)
        self.assertTrue(created)
        self.assertEqual(rec["id"], cand["id"])
        rec2, created2 = GC.record_candidate(cand, life_dir=self.life)
        self.assertFalse(created2)
        self.assertEqual(rec2["id"], cand["id"])
        self.assertEqual(len(GC.load_candidates(life_dir=self.life)), 1)

        with open(GC.queue_path(self.life), "a", encoding="utf-8") as fh:
            fh.write("{坏行\n")
        rows = GC.load_candidates(life_dir=self.life)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], "pending")

        done = GC.decide(cand["id"], "approved", by="tester",
                         note="加测试", life_dir=self.life)
        self.assertIsNotNone(done)
        self.assertEqual(done["status"], "approved")
        self.assertEqual(GC.load_candidates(life_dir=self.life)[0]["status"],
                         "approved")
        self.assertIsNone(GC.decide(cand["id"], "rejected",
                                    life_dir=self.life))
        with self.assertRaises(ValueError):
            GC.decide(cand["id"], "pending", life_dir=self.life)
        self.assertIsNone(GC.decide("gc-nope", "approved",
                                    life_dir=self.life))
        self.assertIn(cand["id"], GC.format_table(rows))

    def test_make_validation(self):
        with self.assertRaises(ValueError):
            GC.make_candidate(kind="nope", target="x", description="y")
        with self.assertRaises(ValueError):
            GC.make_candidate(kind="test", target="", description="y")
        with self.assertRaises(ValueError):
            GC.make_candidate(kind="test", target="x", description="")

    def test_scan_repeated_defects_across_topics(self):
        topics = self.root / "topics"
        for name, fps in (("t1", ["fpA", "fpB"]),
                          ("t2", ["fpA"]),
                          ("t3", ["fpC"])):
            d = topics / name
            d.mkdir(parents=True)
            lines = [json.dumps({"defect_fingerprint": fp, "gate": "C4"})
                     for fp in fps]
            lines.append("bad json")
            (d / "attempts.jsonl").write_text("\n".join(lines) + "\n",
                                              encoding="utf-8")
        out = GC.scan_repeated_defects(topics, min_count=2,
                                       life_dir=self.life)
        by_fp = {row["fingerprint"]: row for row in out}
        self.assertEqual(set(by_fp), {"fpA"})
        self.assertEqual(by_fp["fpA"]["topic_count"], 2)
        self.assertTrue(by_fp["fpA"]["created"])
        again = GC.scan_repeated_defects(topics, min_count=2,
                                         life_dir=self.life)
        self.assertFalse({r["fingerprint"]: r for r in again}["fpA"]["created"])
        cands = GC.load_candidates(life_dir=self.life)
        self.assertEqual(len(cands), 1)
        self.assertEqual(cands[0]["fingerprint"], "fpA")
        self.assertEqual(cands[0]["status"], "pending")
        self.assertEqual(GC.scan_repeated_defects(self.root / "missing",
                                                  life_dir=self.life), [])


class LessonActionTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.life = self.root / "life"
        self.store = TopicStore(self.root / "topics")
        self.store.create("t1", "给项目加一个导出功能", tag_for("human"))
        self.store.set_phase("t1", TopicPhase.CLOSED.value)

    def tearDown(self):
        self._tmp.cleanup()

    def _payload(self, **extra):
        base = {
            "category": "verification",
            "principle": "验收前先证明检查能失败再相信它的通过结果",
            "why": "无法失败的检查无法区分通过与未执行",
            "compare": "旧做法只看绿；新做法先做坏版本证明检查会红",
            "applies": ["存在可执行验证时"],
            "avoid": ["纯主观评审"],
            "evidence": ["人工介入：上次验证是空跑"],
            "same_as": "",
        }
        base.update(extra)
        return json.dumps(base, ensure_ascii=False)

    def _distill(self, payload):
        calls = []

        def llm(prompt, **kw):
            calls.append(prompt)
            return payload
        res = LS.distill(self.store, "t1", kind="landed",
                         life_dir=self.life, llm=llm)
        return res, calls

    def test_action_check_writes_candidate_not_lesson(self):
        payload = self._payload(
            action="check",
            check={"kind": "test", "target": "tests/test_export.py",
                   "description": "导出空表必须报错而不是输出空文件"})
        res, _calls = self._distill(payload)
        self.assertTrue(res.get("ok"), res)
        self.assertEqual(res.get("action"), "check")
        self.assertTrue(res.get("candidate_id"))
        cands = GC.load_candidates(life_dir=self.life)
        self.assertEqual(len(cands), 1)
        self.assertEqual(cands[0]["kind"], "test")
        self.assertEqual(cands[0]["target"], "tests/test_export.py")
        self.assertFalse(list((self.life / "knowledge").glob("lesson-*.md"))
                         if (self.life / "knowledge").is_dir() else [])

    def test_action_drop_writes_nothing(self):
        res, _calls = self._distill(self._payload(action="drop"))
        self.assertFalse(res.get("ok"))
        self.assertEqual(res.get("why"), "action=drop")
        self.assertFalse((self.life / "knowledge").exists())
        self.assertEqual(GC.load_candidates(life_dir=self.life), [])

    def test_legacy_payload_without_action_still_writes_lesson(self):
        res, _calls = self._distill(self._payload())
        self.assertTrue(res.get("ok"), res)
        path = self.life / "knowledge" / "lesson-verification.md"
        self.assertTrue(path.is_file())
        self.assertIn("为什么", path.read_text(encoding="utf-8"))

    def test_check_missing_target_rejected(self):
        bad = self._payload(action="check",
                            check={"kind": "test", "target": "",
                                   "description": "x"})
        res, calls = self._distill(bad)
        self.assertFalse(res.get("ok"))
        self.assertEqual(len(calls), 2)
        self.assertEqual(GC.load_candidates(life_dir=self.life), [])


class DecisionJournalTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "topic"
        (self.root / "nodes" / "u1").mkdir(parents=True)

    def tearDown(self):
        self._tmp.cleanup()

    def _write_fixture(self):
        topic_lines = [
            json.dumps({"ts": "2026-12-31 10:00:00",
                        "event": "topic.brief.created",
                        "task_type": "build_tool", "deliverables": 4}),
            "{坏行",
            json.dumps({"ts": "2026-12-31 10:01:00",
                        "event": "topic.holdout.degraded", "count": 0,
                        "reason": "command_too_long"}),
            json.dumps({"ts": "2026-12-31 10:02:00",
                        "event": "topic.resumed", "from": "flow:infra",
                        "to": "running", "by": "human"}),
            json.dumps({"ts": "2026-12-31 10:03:00", "event": "unknown.x",
                        "prompt": "SECRET_PROMPT", "api_key": "SECRET_KEY"}),
        ]
        (self.root / "events.jsonl").write_text(
            "\n".join(topic_lines) + "\n", encoding="utf-8")
        unit_lines = [
            json.dumps({"ts": "2026-12-31 10:04:00", "event": "check.C4",
                        "passed": False, "infra": False,
                        "reasons": ["SECRET_REASON"]}),
            json.dumps({"ts": "2026-12-31 10:05:00",
                        "event": "unit.rework.scheduled", "targets": ["t1"]}),
            json.dumps({"ts": "2026-12-31 10:06:00",
                        "event": "unit.decomposition.shape", "shape": "solo",
                        "net_value": None}),
            json.dumps({"ts": "2026-12-31 10:07:00",
                        "event": "unit.delivery.final_verify", "ok": False,
                        "commands": 14, "holdout_count": 0,
                        "env_failure": True}),
        ]
        (self.root / "nodes" / "u1" / "events.jsonl").write_text(
            "\n".join(unit_lines) + "\n", encoding="utf-8")

    def test_collect_filters_and_keeps_evidence_refs(self):
        self._write_fixture()
        rows = DJ.collect_rows(self.root)
        refs = {r["evidence_ref"] for r in rows}
        self.assertIn("events.jsonl:1", refs)
        self.assertIn("events.jsonl:3", refs)
        self.assertIn("nodes/u1/events.jsonl:1", refs)
        self.assertEqual(len(rows), 7)
        self.assertNotIn("events.jsonl:2", refs)
        md = DJ.render_markdown(rows, topic="demo")
        tsv = DJ.render_tsv(rows)
        joined = md + tsv
        self.assertNotIn("SECRET", joined)
        for token in ("C4 不通过", "打回：targets=t1", "拆分形状：solo",
                      "F1 前复验", "holdout 降级"):
            self.assertIn(token, joined)
        self.assertTrue(tsv.startswith("time\tkind\tunit\tdecision\tevidence_ref\n"))

    def test_write_journal_idempotent_and_empty(self):
        self._write_fixture()
        res = DJ.write_journal(self.root, topic="demo")
        self.assertEqual(res["rows"], 7)
        md1 = Path(res["md"]).read_bytes()
        tsv1 = Path(res["tsv"]).read_bytes()
        DJ.write_journal(self.root, topic="demo")
        self.assertEqual(md1, Path(res["md"]).read_bytes())
        self.assertEqual(tsv1, Path(res["tsv"]).read_bytes())
        empty = Path(self._tmp.name) / "empty"
        empty.mkdir()
        self.assertEqual(DJ.collect_rows(empty), [])
        self.assertIn("（暂无记录）", DJ.render_markdown([], topic="x"))


class VerifySkillTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.ws = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def _fill_feature(self, path):
        path.write_text(
            "# 导出\n\n## 是什么\n导出当前视图为 CSV。\n\n"
            "## 怎么走到\n打开列表页，点导出按钮。\n\n"
            "## 怎么驱动\n`./control drive export` 退出码 0 且生成 csv。\n\n"
            "## 坑\n空列表导出应报错。\n", encoding="utf-8")

    def test_scaffold_is_draft_then_valid_after_fill(self):
        out = VS.scaffold(self.ws, "demo")
        self.assertEqual(out["status"], "draft")
        sdir = Path(out["dir"])
        self.assertTrue((sdir / "control").is_file())
        if os.name != "nt":
            self.assertTrue(os.access(sdir / "control", os.X_OK))
        res = VS.validate_skill(sdir)
        self.assertFalse(res["ok"])
        self.assertTrue(any("占位未填" in i for i in res["issues"]), res)
        self._fill_feature(sdir / "features" / "example.md")
        res2 = VS.validate_skill(sdir)
        self.assertTrue(res2["ok"], res2)
        self.assertEqual(res2["features"], ["example"])
        with self.assertRaises(FileExistsError):
            VS.scaffold(self.ws, "demo")
        with self.assertRaises(ValueError):
            VS.skill_dir(self.ws, "Bad Name")

    def test_missing_section_or_placeholder_fails(self):
        sdir = Path(VS.scaffold(self.ws, "demo")["dir"])
        self._fill_feature(sdir / "features" / "example.md")
        skill = (sdir / "SKILL.md").read_text(encoding="utf-8")
        (sdir / "SKILL.md").write_text(
            skill.replace("## Cleanup", "## CleanupX"), encoding="utf-8")
        res = VS.validate_skill(sdir)
        self.assertFalse(res["ok"])
        self.assertTrue(any("Cleanup" in i for i in res["issues"]), res)

    def test_validate_workspace(self):
        self.assertEqual(VS.validate_workspace(self.ws),
                         {"ok": True, "skills": [], "issues": []})
        VS.scaffold(self.ws, "demo")
        res = VS.validate_workspace(self.ws)
        self.assertFalse(res["ok"])
        self.assertEqual([s["name"] for s in res["skills"]], ["demo"])


class SkillRefGateTests(unittest.TestCase):
    def test_missing_and_existing_ref(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            skill = base / "skills" / "foo"
            skill.mkdir(parents=True)
            (skill / "guide.md").write_text(
                "运行 `scripts/nope.py` 即可。\n"
                "项目工件在 `.agent-stack/verify/x/`，与仓库路径无关。\n",
                encoding="utf-8")
            found = DC.skill_ref_mismatches(stack=base)
            self.assertEqual(len(found), 1, found)
            self.assertIn("scripts/nope.py", found[0]["title"])
            (base / "scripts").mkdir()
            (base / "scripts" / "nope.py").write_text("# x\n", encoding="utf-8")
            self.assertEqual(DC.skill_ref_mismatches(stack=base), [])


class ModelTierTests(unittest.TestCase):
    def test_role_model_reads_explicit_config_only(self):
        cfg = {"roles": {"executor": {"model": "cheap-a"},
                         "checker": {"model": "strong-b"},
                         "planner": {"driver": "cli"}}}
        self.assertEqual(MT.role_model("executor", cfg), "cheap-a")
        self.assertEqual(MT.role_model("checker", cfg), "strong-b")
        self.assertEqual(MT.role_model("planner", cfg), "")
        self.assertEqual(MT.role_model("unknown", cfg), "")
        self.assertEqual(MT.role_model("executor", {"roles": []}), "")
        self.assertEqual(MT.role_model("executor", "bad"), "")


class VerifyProofTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.ws = Path(self._tmp.name)
        self.sdir = Path(VS.scaffold(self.ws, "demo")["dir"])
        (self.sdir / "features" / "example.md").write_text(
            "# 导出\n\n## 是什么\n导出当前视图为 CSV。\n\n"
            "## 怎么走到\n打开列表页，点导出按钮。\n\n"
            "## 怎么驱动\n`./control drive export` 退出码 0 且生成 csv。\n\n"
            "## 坑\n空列表导出应报错。\n", encoding="utf-8")

    def tearDown(self):
        self._tmp.cleanup()

    @staticmethod
    def _proc(rc):
        from types import SimpleNamespace
        return SimpleNamespace(returncode=rc, stdout="", stderr="")

    def _runner(self, *, drop_on_cleanup=False, keep_broken_pass=False):
        def run(argv, cwd, timeout):
            base = Path(argv[0]).name
            cmd = argv[1] if base == "control" and len(argv) > 1 else argv[0]
            if base == "control" and cmd == "doctor":
                return self._proc(0)
            if base == "control" and cmd == "drive":
                broken = (cwd / "_broken").exists()
                if broken and not keep_broken_pass:
                    return self._proc(1)
                ev = cwd / "evidence"
                if not ev.is_dir():
                    ev.mkdir(parents=True, exist_ok=True)
                (ev / "out.txt").write_text("ok\n", encoding="utf-8")
                return self._proc(0)
            if base == "control" and cmd == "cleanup":
                if drop_on_cleanup:
                    (cwd / "evidence" / "out.txt").unlink(missing_ok=True)
                return self._proc(0)
            if cmd == "break":
                (cwd / "_broken").write_text("1", encoding="utf-8")
                return self._proc(0)
            if cmd == "restore":
                (cwd / "_broken").unlink(missing_ok=True)
                return self._proc(0)
            return self._proc(127)
        return run

    def test_baseline_proof_and_strict_requires_mutation(self):
        res = VS.prove_skill(self.sdir, runner=self._runner())
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["mutation"], "not_configured")
        self.assertEqual(res["evidence"], {"before": 1, "after": 1})
        strict = VS.prove_skill(self.sdir, runner=self._runner(), strict=True)
        self.assertFalse(strict["ok"])
        self.assertTrue(any("strict" in i for i in strict["issues"]), strict)

    def test_mutation_makes_check_red_then_restores(self):
        (self.sdir / "proof.json").write_text(json.dumps({
            "schema": "verify_proof_v1", "evidence_dir": "evidence",
            "mutation": {"break": ["break"], "restore": ["restore"]},
        }), encoding="utf-8")
        res = VS.prove_skill(self.sdir, runner=self._runner(), strict=True)
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["mutation"], "passed")
        self.assertFalse((self.sdir / "_broken").exists())

    def test_cleanup_losing_evidence_fails(self):
        res = VS.prove_skill(self.sdir, runner=self._runner(drop_on_cleanup=True))
        self.assertFalse(res["ok"])
        self.assertTrue(any("cleanup 后证据" in i for i in res["issues"]), res)

    def test_mutation_still_passing_fails(self):
        (self.sdir / "proof.json").write_text(json.dumps({
            "mutation": {"break": ["break"], "restore": ["restore"]},
        }), encoding="utf-8")
        res = VS.prove_skill(self.sdir, runner=self._runner(keep_broken_pass=True))
        self.assertFalse(res["ok"])
        self.assertEqual(res["mutation"], "failed")


class CommentDebtTests(unittest.TestCase):
    def test_count_allowlist(self):
        src = ('"""模块 docstring 不算注释。"""\n'
               "# 普通解释\n"
               "# noqa: F401\n"
               "# see https://example.com/x\n"
               "x = 1  # 行尾解释\n")
        self.assertEqual(CD.count_text(src), 2)
        self.assertTrue(CD.is_allowed_comment("# noqa: E402"))
        self.assertTrue(CD.is_allowed_comment("# https://example.com"))
        self.assertFalse(CD.is_allowed_comment("# 为什么必须这样做"))

    def test_docstring_essay_debt(self):
        self.assertEqual(CD.count_docstring_text('"""一句话。"""\nx = 1\n'), 0)
        src = '"""第一行\n第二行\n第三行"""\n\ndef f():\n    """契约。"""\n'
        self.assertEqual(CD.count_docstring_text(src), 2)

    def test_compare_ratchet_blocks_growth_and_stale(self):
        cur = {"a.py": 2, "b.py": 1}
        base = {"a.py": 1, "b.py": 1, "gone.py": 3}
        probs = CD.compare(cur, base)
        kinds = sorted(p["kind"] for p in probs)
        self.assertEqual(kinds, ["comment_debt", "comment_debt_stale"])
        self.assertEqual(CD.compare({"a.py": 1}, {"a.py": 2}), [])

    def test_check_with_temp_stack(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "src").mkdir()
            (root / "src" / "x.py").write_text("# 解释\n", encoding="utf-8")
            (root / "config").mkdir()
            (root / "config" / "comment-baseline.json").write_text(
                json.dumps({"files": {"src/x.py": 1}}), encoding="utf-8")
            self.assertEqual(CD.check(root), [])
            (root / "src" / "x.py").write_text("# 解释\n# 又一条\n",
                                               encoding="utf-8")
            self.assertTrue(CD.check(root))


class BriefGoalsTests(unittest.TestCase):
    def test_structured_success_metrics_and_priority(self):
        goal = ("做一个导出工具，必须跨平台。\n\n"
                "【成功指标】\n- 导出 1 万行 < 2s（实测脚本）\n- 退出码 0 且有证据\n\n"
                "【决策优先级】\n- 兼容优先\n- 健壮其次\n")
        b = BR.build_brief(goal, now="2026-12-31 00:00:00")
        self.assertEqual(BR.validate_brief(b), [])
        self.assertEqual(len(b["success_metrics"]), 2)
        self.assertEqual(b["decision_priority"], ["兼容优先", "健壮其次"])
        md = BR.brief_to_markdown(b)
        prompt = BR.brief_prompt_text(b)
        self.assertIn("成功指标", md)
        self.assertIn("决策优先级", md)
        self.assertIn("成功指标", prompt)
        self.assertIn("决策优先级", prompt)
        self.assertIn("兼容优先", prompt)

    def test_defaults_and_validation(self):
        b = BR.build_brief("写一份调研报告", now="2026-12-31 00:00:00")
        self.assertEqual(b["success_metrics"], [])
        self.assertEqual(b["decision_priority"],
                         list(BR._DEFAULT_DECISION_PRIORITY))
        self.assertIn("success_metrics.not_list",
                      BR.validate_brief({**b, "success_metrics": "x"}))
        self.assertIn("decision_priority.item_empty",
                      BR.validate_brief({**b, "decision_priority": [" "]}))

    def test_success_metrics_reach_prompt_under_budget(self):
        goal = "做工具\n\n【成功指标】\n- METRIC-MARKER 导出 <2s\n"
        b = BR.build_brief(goal, now="2026-12-31 00:00:00")
        self.assertIn("METRIC-MARKER", BR.brief_prompt_text(b, limit=1200))


class DocBudgetTests(unittest.TestCase):
    def test_over_budget_reports_without_exit_contract(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "AGENTS.md").write_bytes(b"x" * 17000)
            (root / "docs").mkdir()
            (root / "docs" / "README.md").write_text("ok", encoding="utf-8")
            warns = DC.doc_budget_warnings(root)
            self.assertTrue(any("AGENTS.md" in w["title"] for w in warns), warns)
            rows = {r["path"]: r for r in DC.agent_doc_budget(root)}
            self.assertTrue(rows["AGENTS.md"]["over"])
            self.assertFalse(rows["docs/README.md"]["over"])


class VerifyCoverageTests(unittest.TestCase):
    def test_coverage_count_only_valid_skills(self):
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            self.assertEqual(VS.coverage_count(ws), 0)
            out = VS.scaffold(ws, "demo")
            self.assertEqual(VS.coverage_count(ws), 0)
            f = Path(out["dir"]) / "features" / "example.md"
            f.write_text("# 导出\n\n## 是什么\nx\n\n## 怎么走到\ny\n\n"
                         "## 怎么驱动\nz\n\n## 坑\nw\n", encoding="utf-8")
            self.assertEqual(VS.coverage_count(ws), 1)

    def test_rsi_stops_on_verification_plateau(self):
        from unittest import mock
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            store = TopicStore(home / "topics")
            pdir = store.dir("proj2")
            pdir.mkdir(parents=True)
            ws = store.dir("proj2-v3") / "workspace"
            ws.mkdir(parents=True)
            (pdir / "project.json").write_text(json.dumps({
                "schema": "project.v1", "name": "proj2", "goal": "g",
                "tags": ["rsi"], "enabled": True, "max_iterations": 9,
                "iterations": [
                    {"index": 1, "topic": "proj2-v1", "verification_coverage": 0},
                    {"index": 2, "topic": "proj2-v2", "verification_coverage": 0},
                    {"index": 3, "topic": "proj2-v3", "verification_coverage": 0},
                ]}), encoding="utf-8")
            env = {"AGENT_STACK_HOME": str(home),
                   "AGENT_STACK_TOPICS": str(home / "topics"),
                   "AGENT_STACK_LIFE_DIR": str(home / "life")}
            with mock.patch.dict(os.environ, env, clear=False):
                res = IMP.schedule_next(store, "proj2", "proj2-v3")
            self.assertTrue(res.get("stopped"), res)
            self.assertEqual(res.get("why"), "verification_plateau")

    def test_rsi_blocks_when_verification_coverage_regresses(self):
        from unittest import mock
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            env = {"AGENT_STACK_HOME": str(home),
                   "AGENT_STACK_TOPICS": str(home / "topics"),
                   "AGENT_STACK_LIFE_DIR": str(home / "life")}
            store = TopicStore(home / "topics")
            pdir = store.dir("proj")
            pdir.mkdir(parents=True)
            ws = store.dir("proj-v2") / "workspace"
            ws.mkdir(parents=True)
            VS.scaffold(ws, "demo")
            f = ws / ".agent-stack" / "verify" / "demo" / "features" / "example.md"
            f.write_text("# 导出\n\n## 是什么\nx\n\n## 怎么走到\ny\n\n"
                         "## 怎么驱动\nz\n\n## 坑\nw\n", encoding="utf-8")
            (pdir / "project.json").write_text(json.dumps({
                "schema": "project.v1", "name": "proj", "goal": "g",
                "tags": ["rsi"], "enabled": True, "max_iterations": 5,
                "iterations": [
                    {"index": 1, "topic": "proj-v1", "verification_coverage": 2},
                    {"index": 2, "topic": "proj-v2", "verification_coverage": 2},
                ]}), encoding="utf-8")
            with mock.patch.dict(os.environ, env, clear=False):
                res = IMP.schedule_next(store, "proj", "proj-v2")
            self.assertIn("验证覆盖下降", res.get("skipped", ""), res)


class ProofReceiptTests(unittest.TestCase):
    def test_write_receipt_and_counts(self):
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            sdir = Path(VS.scaffold(ws, "demo")["dir"])
            (sdir / "features" / "example.md").write_text(
                "# 导出\n\n## 是什么\nx\n\n## 怎么走到\ny\n\n"
                "## 怎么驱动\nz\n\n## 坑\nw\n", encoding="utf-8")
            VS.write_proof_receipt(sdir, {"ok": True, "mutation": "passed",
                                          "feature": "example"})
            self.assertEqual(VS.proof_counts(ws),
                             {"proof_ok": 1, "mutation_pass": 1})
            VS.write_proof_receipt(sdir, {"ok": True, "mutation": "not_configured"})
            self.assertEqual(VS.proof_counts(ws),
                             {"proof_ok": 1, "mutation_pass": 0})


class PhaseCostTests(unittest.TestCase):
    def test_summarize_buckets_and_unmeasured(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            rows = [
                {"kind": "executor", "tokens_in": 60, "tokens_out": 40},
                {"kind": "checker", "tokens_in": 15, "tokens_out": 25},
                {"kind": "executor", "tokens_in": 50, "tokens_out": 10,
                 "rework": True},
                {"kind": "reconciliation", "tokens_in": 20,
                 "tokens_out": 0},
                {"kind": "checker", "tokens_in": 0, "tokens_out": 0},
                {"kind": "explorer"},
            ]
            (root / "attempts.jsonl").write_text(
                "\n".join(json.dumps(r) for r in rows) + "\n{bad\n",
                encoding="utf-8")
            rep = PC.summarize(root)
            self.assertEqual(rep["schema"], PC.SCHEMA)
            self.assertEqual(rep["buckets"]["generation"]["tokens"], 100)
            self.assertEqual(rep["buckets"]["verification"]["tokens"], 40)
            self.assertEqual(rep["buckets"]["rework"]["tokens"], 60)
            self.assertEqual(rep["buckets"]["other"]["tokens"], 20)
            self.assertEqual(rep["total_tokens"], 220)
            self.assertEqual(rep["bad_lines"], 1)
            self.assertEqual(rep["buckets"]["verification"]["rows"], 2)
            self.assertEqual(rep["buckets"]["verification"]["measured_rows"], 1)
            self.assertAlmostEqual(rep["verify_token_share"], 40 / 220, 6)
            self.assertIn("total_tokens=220", PC.format_report(rep))

    def test_missing_file_is_empty_not_crash(self):
        with tempfile.TemporaryDirectory() as td:
            rep = PC.summarize(Path(td))
            self.assertEqual(rep["rows"], 0)
            self.assertEqual(rep["total_tokens"], 0)
            self.assertIsNone(rep["verify_token_share"])
            self.assertIn("null", PC.format_report(rep))


if __name__ == "__main__":
    unittest.main(verbosity=2)
