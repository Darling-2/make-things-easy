#!/usr/bin/env python3
"""Batch 5 主线真接线审计：零豁免、提权记账、World Pool 拒止、L2 CoP 数据源、brief 分流与 rsi CLI。"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))


def _usable_bash() -> str | None:
    """Find usable bash; Windows PATH bash may be a WSL stub."""
    cands: list[str] = []
    if os.name == "nt":
        git = shutil.which("git")
        if git:
            root = Path(git).resolve().parent.parent
            cands += [str(root / "bin" / "bash.exe"),
                      str(root / "usr" / "bin" / "bash.exe")]
        cands += [r"C:\Program Files\Git\bin\bash.exe",
                  r"C:\Program Files\Git\usr\bin\bash.exe"]
    found = shutil.which("bash")
    if found:
        cands.append(found)
    for cand in cands:
        if cand and Path(cand).is_file() and (
                os.name != "nt" or "system32" not in cand.lower()):
            return cand
    return None

from agent_stack.contracts import brief as BR
from agent_stack.flow import autonomy as AU
from agent_stack.flow import autonomy_roles as AR
from agent_stack.flow import calibration as CAL
from agent_stack.flow import evolution_experiment as EX
from agent_stack.flow import quad_runner_final as QF
from agent_stack.flow import quad_runner_macro as QM
from agent_stack.flow import skill_curator as SC
from agent_stack.flow import spike_verify as SP
from agent_stack.flow.quad_context import QuadContext
from agent_stack.flow.quad_plan_views import _node_dir


class MainlineWiringAuditTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(prefix="mainline-wiring-")
        cls.home = Path(cls.tmp.name)
        cls.saved = {k: os.environ.get(k) for k in (
            "AGENT_STACK_HOME", "AGENT_STACK_TOPICS", "AGENT_STACK_LIFE_DIR",
            "AGENT_STACK_WORKTREES", "AGENT_STACK_TEST", "AGENT_STACK_LESSONS",
            "AGENT_STACK_GLOBAL_DAILY_MAX_CALLS",
            "AGENT_STACK_GLOBAL_DAILY_MAX_TOKENS")}
        os.environ["AGENT_STACK_HOME"] = str(cls.home)
        os.environ["AGENT_STACK_TOPICS"] = str(cls.home / "topics")
        os.environ["AGENT_STACK_LIFE_DIR"] = str(cls.home / "life")
        os.environ["AGENT_STACK_WORKTREES"] = str(cls.home / "worktrees")
        os.environ["AGENT_STACK_TEST"] = "1"
        os.environ["AGENT_STACK_LESSONS"] = "0"
        os.environ["AGENT_STACK_GLOBAL_DAILY_MAX_CALLS"] = "1000000000"
        os.environ["AGENT_STACK_GLOBAL_DAILY_MAX_TOKENS"] = "1000000000000"

    @classmethod
    def tearDownClass(cls):
        for key, value in cls.saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        cls.tmp.cleanup()

    def setUp(self):
        self.seq = 0

    def _topic(self, label="wiring"):
        from agent_stack.store.quad import QuadStore
        from agent_stack.store.topic import TopicStore, tag_for
        self.seq += 1
        name = f"{self._testMethodName[-40:]}-{label}-{self.seq}"
        store = TopicStore()
        store.create(name, "root", tag_for("human"))
        store.ensure_workspace(name)
        store.set_phase(name, "received", engine_version="quad_step_v1",
                        unit_id="root", root_topic_id="root")
        qs = QuadStore(store, name)
        qs.init_root("root", "root", {"root_goal": "root"})
        return store, qs, name

    def _policy_state(self):
        path = (Path(os.environ["AGENT_STACK_HOME"]) / ".hermes" / "state"
                / "model-policy.json")
        if not path.is_file():
            return {}
        return json.loads(path.read_text(encoding="utf-8"))

    def test_god_file_exemptions_empty_and_hygiene_zero_god_files(self):
        cfg = json.loads((ROOT / "config" / "god-file-exemptions.json")
                         .read_text(encoding="utf-8"))
        self.assertEqual(cfg, {})
        import hygiene as HYG
        self.assertEqual(HYG.god_file_violations(ROOT), [])

    def test_macro_and_final_trigger_claim_escalation_accounting(self):
        store, qs, name = self._topic("esc")
        captured = []

        def llm(prompt, **kw):
            captured.append(dict(kw))
            return {"subdivide": False, "reason": "leaf"}

        def checker(material, **kw):
            captured.append(dict(kw))
            return {"verdict": "pass", "reasons": [],
                    "confidence": 0.95, "evidence_coverage": 0.95}

        ctx = QuadContext(store, name, "root", llm,
                          lambda *a, **k: None, checker,
                          max_check_rounds=2, max_units=10)
        u = qs.load("root")
        node = _node_dir(ctx, "root")
        node.mkdir(parents=True, exist_ok=True)
        decision = QM._macro_decide(
            ctx, u, node, node / "phase4_subdivision.json",
            node / "macro_feedback.txt")
        self.assertFalse(decision["subdivide"])
        state = self._policy_state()
        row = (state.get("escalation_topics") or {}).get(name) or {}
        self.assertGreaterEqual(int(row.get("calls") or 0), 1, row)
        events_path = store.dir(name) / "nodes" / "root" / "events.jsonl"
        self.assertIn("topic.model.escalation",
                      events_path.read_text(encoding="utf-8"))
        u = qs.load("root")
        verdict, passed, infra = QF._final_run_check(
            ctx, u, producer_models=[], material="m",
            final_evidence="e", scorecard={}, units=[],
            changed_files=[], report_text="", brief_block="",
            scorecard_text="", final_verify_text="", human="",
            final_verify={"ok": True})
        self.assertTrue(passed and not infra, verdict)
        state = self._policy_state()
        row = (state.get("escalation_topics") or {}).get(name) or {}
        self.assertGreaterEqual(int(row.get("calls") or 0), 2, row)

    def _write_world_topic(self, topics_root: Path, name: str) -> None:
        nodes = topics_root / name / "nodes"
        root_dir = nodes / "root"
        c1 = nodes / "c1"
        c2 = nodes / "c2"
        for path in (root_dir, c1, c2):
            path.mkdir(parents=True, exist_ok=True)
        signals = {"independent_slices": 0.66, "coupling": 0.2,
                   "interface_clarity": 0.9, "shared_state": 0.2,
                   "context_load": 0.3, "uncertainty": 0.3,
                   "verifiability": 0.8, "risk": 0.2,
                   "latency_pressure": 0.3, "budget_pressure": 0.3}

        def unit(uid, parent, phase, children, tokens, share=None, sig=None):
            return {
                "unit_id": uid, "topic_id": name, "parent_id": parent,
                "goal": f"goal {uid}", "phase": phase,
                "schedule_state": "done", "control_state": "running",
                "children_ids": children,
                "spec": {"budget_share": share, "signals": sig or {}},
                "usage": {"calls": 3, "tokens_in": tokens // 2,
                          "tokens_out": tokens - tokens // 2, "active_s": 2.0},
                "rounds": {}, "checks": {},
            }

        (root_dir / "unit.json").write_text(json.dumps(unit(
            "root", None, "COMPLETED", ["c1", "c2"], 1200, 1.0, signals)),
            encoding="utf-8")
        for cid in ("c1", "c2"):
            (nodes / cid / "unit.json").write_text(json.dumps(unit(
                cid, "root", "COMPLETED", [], 500, 0.4)), encoding="utf-8")
        (root_dir / "phase1_plan.json").write_text(json.dumps(
            {"parallel_enabled": True, "max_parallel": 2}), encoding="utf-8")
        children = [
            {"name": "slice-a", "kind": "build", "goal": "实现切片 A",
             "deliverable": "a.py", "write_set": ["a.py"],
             "verify_commands": ["python3 -c 'assert True'"],
             "interface": "A 接口", "acceptance": "测试通过",
             "budget_share": 0.4, "estimates": {"tokens": 300}},
            {"name": "slice-b", "kind": "build", "goal": "实现切片 B",
             "deliverable": "b.py", "write_set": ["b.py"],
             "verify_commands": ["python3 -c 'assert True'"],
             "interface": "B 接口", "acceptance": "测试通过",
             "budget_share": 0.4, "estimates": {"tokens": 300}},
        ]
        aspects = [
            {"id": "a1", "kind": "situation", "question": "现状是什么",
             "status": "covered_by_child", "owner": "slice-a",
             "evidence": "slice-a 调研现状"},
            {"id": "a2", "kind": "verification", "question": "如何验收",
             "status": "covered_by_parent", "owner": "root",
             "evidence": "父级运行两个切片的 verify_commands 并汇总证据"},
        ]
        decision = {"schema": "decomposition_v2", "subdivide": True,
                    "reason": "两个切片独立可并行交付",
                    "parent_goal": "完成两个独立切片", "children": children,
                    "aspects": aspects,
                    "economics": {"grounded_signals": signals,
                                  "signals": signals}}
        (root_dir / "phase4_subdivision.json").write_text(
            json.dumps(decision), encoding="utf-8")

    def test_tune_rejected_by_world_pool_replay_on_miscut_branch(self):
        world_root = self.home / "world-topics"
        self._write_world_topic(world_root, "hist-ok")
        rows = (
            [{"shape": "solo", "topic": "t", "unit_id": f"solo-{i}",
              "verdict": "pass", "outcome": "completed",
              "tokens_in": 100, "tokens_out": 0, "ts": 100}
             for i in range(40)]
            + [{"shape": "fanout", "topic": "t", "unit_id": f"split-{i}",
                "verdict": "pass" if i < 8 else "rework",
                "outcome": "completed" if i < 8 else "failed",
                "tokens_in": 100, "tokens_out": 0, "ts": 100}
               for i in range(40)])
        cal_path = self.home / "calibration-replay.json"
        out = CAL.tune(rows, path=cal_path, now=1000,
                       world_pool_dirs=[world_root])
        self.assertFalse(out.get("changed"), out)
        self.assertIn("World Pool 树级重放拒止", out.get("reason", ""))
        self.assertFalse((out.get("replay") or {}).get("ok", True))
        self.assertEqual(CAL.current(cal_path), CAL.DEFAULTS)

    def test_collect_internal_metrics_cop_tokens_feeds_l2_lock(self):
        from agent_stack.store.topic import TopicStore, tag_for
        store = TopicStore()
        name = "cop-closed"
        store.create(name, "done", tag_for("human"))
        store.set_phase(name, "closed")
        attempts = store.dir(name) / "attempts.jsonl"
        attempts.write_text(
            json.dumps({"kind": "executor", "tokens_in": 100,
                        "tokens_out": 50, "verdict": "pass",
                        "ts": time.time()}) + "\n"
            + json.dumps({"record_kind": "reconciliation",
                          "outcome": "completed", "shape": "solo",
                          "actual_tokens": 150}) + "\n",
            encoding="utf-8")
        metrics = AR.collect_internal_metrics(store)
        self.assertEqual(metrics.get("cop_tokens"), 150.0, metrics)
        self.assertEqual(len(metrics.get("topic_rows") or []), 1)
        exp = EX.derive_experiment(
            {"theme": "reliability", "problem": "p", "proposal": "q"},
            metrics)
        self.assertEqual(exp.get("cop_baseline"), 150.0)
        breached = dict(metrics)
        breached["cop_tokens"] = 500.0
        breached["cop_window"] = {"cop_tokens": 500.0}
        breached["attempts"] = 50
        breached["window_recent"] = {"judged": 25, "success_rate": 0.9,
                                     "tokens_per_attempt": 100}
        verdict = EX.evaluate(
            {"metric": "success_rate", "baseline": 0.8, "target": 0.85,
             "window_days": 1, "min_samples": 1, "cop_baseline": 150.0},
            breached, elapsed_days=2)
        self.assertTrue(verdict.get("l2_breached"), verdict)
        self.assertEqual(verdict.get("verdict"), "regressed")
        self.assertIn("L2 购买力基线锁突破", verdict.get("detail", ""))

    def test_build_brief_build_tool_allows_external_sources(self):
        brief = BR.build_brief("开发一个跨平台命令行音视频转码工具",
                               now="2027-01-01")
        self.assertEqual(brief["task_type"], "build_tool")
        self.assertEqual(brief["source_policy"], "external_allowed")
        offline = BR.build_brief("开发一个仅限仓内离线使用的转码工具",
                                 now="2027-01-01")
        self.assertEqual(offline["source_policy"], "internal_only")

    def test_explorer_dom_capsule_requires_offline_spike(self):
        pure_text = AR.normalize_proposal({
            "problem": "外部纯文本方案", "proposal": "借鉴思路",
            "evidence": ["https://github.com/x/y"],
            "sources": [{"kind": "github",
                         "url": "https://github.com/x/y"}],
            "expected_benefit": "收益", "cost": "small", "risks": [],
            "theme": "tooling", "touched_paths": []},
            origin_kind="external", author="explorer")
        self.assertEqual(AU._draft_dom_capsules([pure_text],
                                                 lambda m: None), 0)
        executable = dict(
            pure_text, package="demo-pkg==1.2.3",
            snippet="import demo_pkg\nassert demo_pkg",
            source_url="https://pypi.org/project/demo-pkg/")
        calls = []

        def fake_spike(candidate, **kw):
            calls.append((candidate, kw))
            return {"ok": True, "status": "verified"}

        with mock.patch.object(SP, "run_spike", side_effect=fake_spike):
            count = AU._draft_dom_capsules([executable], lambda m: None)
        self.assertEqual(count, 1)
        self.assertEqual(calls[0][1].get("checker"), "autonomy-gate")
        self.assertEqual(calls[0][0]["package"], "demo-pkg==1.2.3")

    def test_curate_zero_hit_names_archive_young_skill(self):
        root = self.home / "skills-zero-hit"
        skill_dir = root / "young-skill"
        skill_dir.mkdir(parents=True, exist_ok=True)
        (skill_dir / "SKILL.md").write_text(
            "---\nname: young-skill\ndescription: \"young\"\n---\n# x\n",
            encoding="utf-8")
        now = time.time()
        self.assertEqual(SC.curate(skills_dir=root, now=now,
                                   stale_days=30), [])
        props = SC.curate(skills_dir=root, now=now, stale_days=30,
                          zero_hit_names={"young-skill"})
        self.assertEqual(len(props), 1)
        self.assertEqual(props[0]["name"], "young-skill")
        self.assertIn("zero-hit", props[0]["reason"])

    def test_root_observed_calls_unlocks_escalation_slot_and_model(self):
        from agent_stack.agents import drivers as DRV
        store, qs, name = self._topic("esc19")
        captured = []

        def llm(prompt, **kw):
            captured.append(dict(kw))
            return {"subdivide": False, "reason": "leaf"}

        def checker(material, **kw):
            captured.append(dict(kw))
            return {"verdict": "pass", "reasons": [],
                    "confidence": 0.95, "evidence_coverage": 0.95}

        cfg_path = self.home / "agents-escalation.json"
        cfg_path.write_text(
            json.dumps({"escalation": {"model": "strong-escalated"}}),
            encoding="utf-8")
        root = qs.load("root")
        usage = dict(root.usage or {})
        usage["calls"] = 19
        qs.update("root", expected_rev=root.rev, usage=usage)
        ctx = QuadContext(store, name, "root", llm,
                          lambda *a, **k: None, checker,
                          max_check_rounds=2, max_units=10)
        with mock.patch.object(DRV, "_config_path", lambda: cfg_path), \
                mock.patch.object(DRV, "_CACHE", None):
            verdict, passed, infra = QF._final_run_check(
                ctx, qs.load("root"), producer_models=[], material="m",
                final_evidence="e", scorecard={}, units=[],
                changed_files=[], report_text="", brief_block="",
                scorecard_text="", final_verify_text="", human="",
                final_verify={"ok": True})
        self.assertTrue(passed and not infra, verdict)
        self.assertTrue(captured)
        self.assertEqual(captured[-1].get("escalation_model"),
                         "strong-escalated")
        events_path = store.dir(name) / "nodes" / "root" / "events.jsonl"
        events = [json.loads(line) for line in
                  events_path.read_text(encoding="utf-8").splitlines()
                  if line.strip()]
        esc_events = [e for e in events
                      if e.get("event") == "topic.model.escalation"]
        self.assertTrue(esc_events, events)
        self.assertIs(esc_events[-1].get("allowed"), True)
        self.assertEqual(esc_events[-1].get("model"), "strong-escalated")

        store2, qs2, name2 = self._topic("esc19m")
        captured.clear()

        def checker2(material, **kw):
            return {"verdict": "pass", "reasons": [],
                    "confidence": 0.95, "evidence_coverage": 0.95}

        root2 = qs2.load("root")
        usage2 = dict(root2.usage or {})
        usage2["calls"] = 19
        qs2.update("root", expected_rev=root2.rev, usage=usage2)
        ctx2 = QuadContext(store2, name2, "root", llm,
                           lambda *a, **k: None, checker2,
                           max_check_rounds=2, max_units=10)
        node = _node_dir(ctx2, "root")
        node.mkdir(parents=True, exist_ok=True)
        with mock.patch.object(DRV, "_config_path", lambda: cfg_path), \
                mock.patch.object(DRV, "_CACHE", None):
            decision = QM._macro_decide(
                ctx2, qs2.load("root"), node,
                node / "phase4_subdivision.json",
                node / "macro_feedback.txt")
        self.assertFalse(decision["subdivide"])
        self.assertTrue(captured)
        self.assertEqual(captured[-1].get("model"), "strong-escalated")

    def test_dynamic_stage_escalation_consumes_slot_only_when_high_priority(self):
        from agent_stack.agents import model_tier as MT
        from agent_stack.flow import quad_context as QCX
        from agent_stack.gateways.model import policy as POL
        store, qs, name = self._topic("dynesc")
        root = qs.load("root")
        usage = dict(root.usage or {})
        usage["calls"] = 19
        qs.update("root", expected_rev=root.rev, usage=usage)
        ws = store.dir(name) / "workspace"
        (ws / ".foundation").mkdir(parents=True, exist_ok=True)
        (ws / ".foundation" / "INDEX.md").write_text("# map", encoding="utf-8")
        ctx = QuadContext(store, name, "root", lambda *a, **k: {},
                          lambda *a, **k: None, lambda *a, **k: {},
                          max_check_rounds=2, max_units=10)
        state_path = self.home / f"dynesc-{name}.json"
        with mock.patch.object(POL, "_state_path", lambda: state_path), \
                mock.patch.object(POL, "_lock_path",
                                  lambda: state_path.with_suffix(".lock")), \
                mock.patch.object(MT, "escalation_model",
                                  lambda *a, **k: "strong-dyn"):
            low = QCX._apply_stage_escalation(
                ctx, "c4_decompose", 0, unit_id="root", dynamic=True,
                leverage_score=0.1, uncertainty_score=0.1,
                foundation_support=1.0)
            self.assertFalse(low["allowed"])
            self.assertFalse(low["consume_slot"])
            self.assertEqual(low["model"], "")
            row = json.loads(state_path.read_text())[
                "escalation_topics"][name]
            self.assertEqual(row["escalated"], 0)
            high = QCX._apply_stage_escalation(
                ctx, "f1_final", 0, unit_id="root", dynamic=True)
            self.assertTrue(high["allowed"])
            self.assertTrue(high["consume_slot"])
            self.assertEqual(high["model"], "strong-dyn")
            row = json.loads(state_path.read_text())[
                "escalation_topics"][name]
            self.assertEqual(row["escalated"], 1)
        events_path = store.dir(name) / "nodes" / "root" / "events.jsonl"
        events = [json.loads(line) for line in
                  events_path.read_text(encoding="utf-8").splitlines()
                  if line.strip()]
        esc = [e for e in events
               if e.get("event") == "topic.model.escalation"]
        self.assertTrue(esc[-1]["consume_slot"])
        self.assertEqual(esc[-1]["route"], "frontier")

    def test_explorer_tick_model_proposal_reaches_spike_verify(self):
        from agent_stack.store.topic import TopicStore
        store = TopicStore()

        class FakeFetcher:
            def fetch(self, kind, query):
                return [{"kind": kind,
                         "url": f"https://example.org/{kind}/doc",
                         "title": "demo package",
                         "summary": "offline testable demo",
                         "fetched_at": "2027-01-01T00:00:00Z"}]

        payload = json.dumps([{
            "problem": "缺少可离线实测的外部工具样例",
            "proposal": "引入 demo-pkg 的最小离线冒烟样例",
            "reuse_mode": "adapt",
            "diff_vs_self": "外部提供现成包规格与冒烟代码",
            "evidence": ["[1] MIT 许可证与最小示例"],
            "source_indexes": [1],
            "expected_benefit": "可离线验证外部包用法",
            "cost": "small",
            "risks": ["依赖规模"],
            "package": "demo-pkg==1.2.3",
            "snippet": "import demo_pkg\nassert demo_pkg",
            "source_url": "https://pypi.org/project/demo-pkg/",
            "experiment": {"hypothesis": "降低工具接入失败率",
                           "metric": "success_rate", "window_days": 7},
        }], ensure_ascii=False)

        def fake_runner(prompt):
            return payload

        analyzer = AR.make_model_analyzer(
            runner=fake_runner, log=lambda m: None)
        calls = []

        def fake_spike(candidate, **kw):
            calls.append((candidate, kw))
            return {"ok": True, "status": "verified"}

        with mock.patch.object(SP, "run_spike", side_effect=fake_spike):
            res = AU.explorer_tick(store, fetcher=FakeFetcher(),
                                   analyzer=analyzer, log=lambda m: None)
        self.assertEqual(res.get("dom_drafts"), 1, res)
        self.assertTrue(calls, res)
        candidate, kw = calls[0]
        self.assertEqual(kw.get("checker"), "autonomy-gate")
        self.assertEqual(candidate.get("package"), "demo-pkg==1.2.3")
        self.assertIn("demo_pkg", candidate.get("snippet"))
        self.assertTrue(any(p.get("package") == "demo-pkg==1.2.3"
                            for p in (res.get("proposals") or [])))

    def test_distill_rejects_lint_candidate_with_live_false_positive(self):
        from agent_stack.flow import gate_candidates as GC
        from agent_stack.flow import lessons as LS
        from agent_stack.store.topic import TopicStore, tag_for
        store = TopicStore()
        name = "lint-reject"
        store.create(name, "g", tag_for("human"))
        life = self.home / "life-lint-reject"
        payload = json.dumps({
            "category": "verification",
            "action": "check",
            "principle": "验收命令必须能失败且不得误报现役代码",
            "why": "误报现役源码的静态规则会制造噪声",
            "compare": "旧做法只看规则能命中；新做法先扫存量确认零误报",
            "applies": ["新增静态检查规则时"],
            "avoid": ["一次性排查脚本"],
            "evidence": ["存量代码中存在同名模式"],
            "same_as": "",
            "check": {"kind": "lint", "target": "def ",
                      "description": "校验 lint 规则对存量源码零误报"},
        }, ensure_ascii=False)

        def llm(prompt, **kw):
            return payload

        res = LS.distill(store, name, kind="landed", life_dir=life, llm=llm)
        self.assertFalse(res.get("ok"), res)
        self.assertEqual(res.get("why"), "lint 候选误报存量源码，已拒止")
        self.assertTrue((res.get("verified") or {}).get("false_positives"))
        self.assertFalse(GC.queue_path(life).exists())

    def test_bin_agent_stack_rsi_status_exits_zero_without_legacy_loop(self):
        bash = _usable_bash()
        if not bash:
            self.skipTest("无可用 bash")
        env = dict(os.environ)
        env["AGENT_STACK_HOME"] = str(self.home)
        env["AGENT_STACK_TOPICS"] = str(self.home / "topics")
        env["AGENT_STACK_LIFE_DIR"] = str(self.home / "life")
        res = subprocess.run(
            [bash, str(ROOT / "bin" / "agent-stack"), "rsi", "status"],
            cwd=str(ROOT), env=env, capture_output=True, text=True,
            timeout=60)
        self.assertEqual(res.returncode, 0, res.stderr or res.stdout)
        combined = (res.stdout or "") + (res.stderr or "")
        self.assertIn("RSI 状态", combined)
        self.assertNotIn("rsi_loop.py", combined)


if __name__ == "__main__":
    unittest.main(verbosity=2)
