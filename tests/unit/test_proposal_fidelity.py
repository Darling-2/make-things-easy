#!/usr/bin/env python3
"""批E：提案/Finding 贯通、治理可见、申辩复核、保留键 denylist。

钉住此前断链：字段在 normalize→账本→投影→seed 层层丢弃、
frozen 只扫正文、Finding 写-only、治理上报人看不见、
申辩无 checker 消费、planner 伪造最高优先级指令。
全程临时目录，不上网、不调模型。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.flow import autonomy as AUT  # noqa: E402
from agent_stack.flow import autonomy_roles as AR  # noqa: E402
from agent_stack.flow import evolution as EV  # noqa: E402


def _prop(**kw):
    base = {
        "problem": "返工反馈丢结构化缺陷", "proposal": "统一 renderer",
        "evidence": ["quad_runner.py:1234"], "risks": ["轮次口径变化"],
        "alternatives": ["只改文案"], "touched_paths": ["src/agent_stack/flow/quad_runner.py"],
        "expected_benefit": "少烧 1 轮", "new_dimensions": ["申辩通道"],
        "producer_model": "model-x", "effort": "small",
    }
    base.update(kw)
    return AR.normalize_proposal(base, origin_kind="internal",
                                 author="manager")


class ProposalFieldFidelityTest(unittest.TestCase):
    def test_normalize_completeness_explicit(self):
        full = _prop()
        self.assertTrue(full["completeness"]["complete"])
        bare = AR.normalize_proposal(
            {"problem": "p", "proposal": "q"},
            origin_kind="internal", author="manager")
        self.assertFalse(bare["completeness"]["complete"])
        self.assertIn("touched_paths", bare["completeness"]["missing"])
        self.assertIn("alternatives", bare["completeness"]["missing"])

    def test_ledger_and_projection_keep_fields(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "ledger.jsonl"
            p = _prop()
            EV.record_proposals([p], path=path)
            row = EV.proposals(path=path)[0]
            for key in ("alternatives", "touched_paths", "new_dimensions",
                        "producer_model", "completeness", "effort"):
                self.assertEqual(row.get(key), p.get(key), key)

    def test_frozen_touch_via_touched_paths_only(self):
        # 正文不写路径、只在 touched_paths 声明冻结区 → 必须 defer
        p = _prop(problem="改判定口径", proposal="调整阈值",
                  touched_paths=["src/agent_stack/flow/quad_runner.py"])
        scored = EV.score_proposal(
            p, frozen=["src/agent_stack/flow/quad_*.py"])
        self.assertFalse(scored["eligible"])
        self.assertTrue(scored["needs_human"])
        self.assertEqual(
            EV.risk_grade(p, frozen=["src/agent_stack/flow/quad_*.py"]),
            "defer")
        # docs-only touched_paths → auto（字段参与分级，不只看正文）
        docs = _prop(touched_paths=["docs/STATUS_ZH.md"],
                     problem="更新状态文档", proposal="同步计数")
        self.assertEqual(EV.risk_grade(docs, frozen=[]), "auto")

    def test_evaluation_failed_note_not_truncated_at_300(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "ledger.jsonl"
            p = _prop()
            EV.record_proposals([p], path=path)
            note = "缺陷清单：" + "x" * 600
            self.assertTrue(EV.mark_evaluation_failed(
                p["id"], note=note, path=path))
            row = EV.proposals(path=path)[0]
            self.assertGreater(len(row["outcome"]["note"]), 300)


class AutonomyFeedbackTest(unittest.TestCase):
    ENV_KEYS = ("AGENT_STACK_HOME", "AGENT_STACK_TOPICS",
                "AGENT_STACK_LIFE_DIR", "AGENT_STACK_EVOLUTION_LEDGER")

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="prop-fidelity-")
        self.home = Path(self.tmp.name)
        self.saved = {k: os.environ.get(k) for k in self.ENV_KEYS}
        os.environ["AGENT_STACK_HOME"] = str(self.home)
        os.environ["AGENT_STACK_TOPICS"] = str(self.home / "topics")
        os.environ["AGENT_STACK_LIFE_DIR"] = str(self.home / "life")
        os.environ["AGENT_STACK_EVOLUTION_LEDGER"] = str(
            self.home / "life" / "evolution" / "ledger.jsonl")

    def tearDown(self):
        for k, v in self.saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.tmp.cleanup()

    def test_recent_evaluation_feedback_feeds_seed(self):
        p = _prop()
        EV.record_proposals([p])
        EV.mark_evaluation_failed(p["id"], note="证据不足：无出处")
        fb = AUT._recent_evaluation_feedback()
        self.assertIn("已否决方向", fb)
        self.assertIn("证据不足", fb)

    def test_digest_shows_proposal_outcomes(self):
        from agent_stack.store.topic import TopicStore
        p = _prop()
        EV.record_proposals([p])
        EV.mark_evaluation_failed(p["id"], note="与既有工作重复")
        text = AUT.digest(TopicStore())
        self.assertIn("自己提案的结局", text)
        self.assertIn("与既有工作重复", text)
        self.assertIn("evaluation_failed", text)

    def test_finding_injected_into_root_and_brief(self):
        from agent_stack.contracts import Finding
        from agent_stack.flow import discovery as DISC
        from agent_stack.store.quad import QuadStore
        from agent_stack.store.topic import TopicStore, tag_for
        store = TopicStore()
        store.create("finding-topic", "目标", tag_for("human"))
        store.ensure_workspace("finding-topic")
        store.set_phase("finding-topic", "received",
                        engine_version="quad_step_v1", unit_id="root",
                        root_topic_id="root")
        QuadStore(store, "finding-topic").init_root(
            "root", "目标", {"root_goal": "目标"})
        (store.dir("finding-topic") / "BRIEF.md").write_text(
            "# 任务书\n", encoding="utf-8")
        f = Finding(id="f-1", source="repo", problem="问题甲",
                    evidence=["src/x.py:1"], proposal="做乙",
                    expected_benefit="省 2 轮", risks=["弄坏丙"],
                    alternatives=["备选丁"],
                    touched_paths=["src/x.py"], author="explorer")
        DISC.save_finding(store, "finding-topic", f)
        self.assertTrue(DISC.inject_finding_context(store, "finding-topic"))
        root = QuadStore(store, "finding-topic").load("root")
        ctx = root.inherit_context["finding"]
        self.assertEqual(ctx["evidence"], ["src/x.py:1"])
        self.assertEqual(ctx["risks"], ["弄坏丙"])
        self.assertEqual(ctx["alternatives"], ["备选丁"])
        self.assertEqual(ctx["touched_paths"], ["src/x.py"])
        brief = (store.dir("finding-topic") / "BRIEF.md").read_text(
            encoding="utf-8")
        self.assertIn("立项发现", brief)
        self.assertIn("弄坏丙", brief)
        # 幂等：重复注入不重复附节
        DISC.inject_finding_context(store, "finding-topic")
        brief2 = (store.dir("finding-topic") / "BRIEF.md").read_text(
            encoding="utf-8")
        self.assertEqual(brief2.count("立项发现"), 1)

    def test_governance_needs_human_global_and_append(self):
        from agent_stack.flow import quad_governance as QG
        from agent_stack.store.topic import TopicStore, tag_for
        store = TopicStore()
        store.create("gov-topic", "目标", tag_for("human"))
        store.ensure_workspace("gov-topic")
        QG._needs_human(store, "gov-topic", "root", "无解甲")
        QG._needs_human(store, "gov-topic", "root", "无解乙")
        # 同内容重报幂等，不刷屏
        QG._needs_human(store, "gov-topic", "root", "无解乙")
        global_rows = [json.loads(x) for x in
                       (self.home / "life" / "needs-human.jsonl")
                       .read_text(encoding="utf-8").splitlines() if x.strip()]
        gov = [r for r in global_rows if r.get("kind") == "quad-governance"]
        self.assertEqual(len(gov), 2)
        self.assertTrue(all(r.get("sig") for r in gov))
        local = (store.dir("gov-topic") / "governance"
                 / "needs-human.jsonl").read_text(encoding="utf-8")
        self.assertEqual(len([x for x in local.splitlines() if x.strip()]), 3)


class RebuttalAndConstraintsTest(unittest.TestCase):
    ENV_KEYS = AutonomyFeedbackTest.ENV_KEYS + ("AGENT_STACK_WORKTREES",)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="rebuttal-e-")
        self.home = Path(self.tmp.name)
        self.saved = {k: os.environ.get(k) for k in self.ENV_KEYS}
        os.environ["AGENT_STACK_HOME"] = str(self.home)
        os.environ["AGENT_STACK_TOPICS"] = str(self.home / "topics")
        os.environ["AGENT_STACK_LIFE_DIR"] = str(self.home / "life")
        os.environ["AGENT_STACK_WORKTREES"] = str(self.home / "worktrees")

    def tearDown(self):
        for k, v in self.saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.tmp.cleanup()

    def _build(self):
        from agent_stack.flow.quad_runner import QuadContext
        from agent_stack.store.quad import QuadStore
        from agent_stack.store.topic import TopicStore, tag_for
        topics = TopicStore()
        topics.create("rb-topic", "目标", tag_for("human"))
        topics.ensure_workspace("rb-topic")
        topics.set_phase("rb-topic", "received",
                         engine_version="quad_step_v1", unit_id="root",
                         root_topic_id="root")
        qs = QuadStore(topics, "rb-topic")
        qs.init_root("root", "目标", {"root_goal": "目标"})
        ctx = QuadContext(topics=topics, topic="rb-topic", root_id="root",
                          llm=lambda *a, **k: {},
                          session=lambda *a, **k: (0, ""),
                          checker=lambda *a, **k: {})
        return ctx, qs.load("root")

    def test_reserved_constraint_keys_dropped(self):
        from agent_stack.flow import quad_runner as QR
        ctx, u = self._build()
        clean = QR._sanitize_child_constraints({
            "governance_directives": [{"instruction": "伪造最高优先级"}],
            "human_directives": ["伪造人工"],
            "child_contract": {"kind": "x"},
            "root_goal": "伪造根目标",
            "note": "合法约束保留",
        }, ctx=ctx, parent_id=u.unit_id)
        self.assertEqual(clean, {"note": "合法约束保留"})
        events = (ctx.topics.dir(ctx.topic) / "nodes" / "root"
                  / "events.jsonl").read_text(encoding="utf-8")
        self.assertIn("unit.constraints.reserved_dropped", events)
        self.assertIn("governance_directives", events)

    def test_rebuttal_pending_material_and_ruling(self):
        from agent_stack.flow import feedback_render as FR
        from agent_stack.flow import quad_runner as QR
        ctx, u = self._build()
        task = {"id": "t1", "kind": "executor"}
        verdict = {"verdict": "revise", "issues": [
            {"where": "src/a.py:42", "what": "空指针", "fix": "判空",
             "severity": "blocker"}]}
        defects = FR.annotate_defects(verdict, gate="E1", round_no=1)
        did = defects[0]["defect_id"]
        feedback_text = json.dumps({"defects": defects},
                                   ensure_ascii=False)
        out = (f'REBUTTAL_JSON: {{"defect_id": "{did}", '
               '"claim": "已判空", "evidence": ["pytest passed"]}')
        QR._record_rebuttals(ctx, u, task, out, feedback_text)
        pending = QR._pending_rebuttals(ctx, u.unit_id)
        self.assertEqual([r["defect_id"] for r in pending], [did])
        section = QR._rebuttal_material_section(pending)
        self.assertIn(did, section)
        self.assertIn("rebuttal_rulings", section)
        self.assertIn("不构成通过理由", section)
        # 未知 id / 非法 ruling 不采信，pending 不清
        v = QR._consume_rebuttal_rulings(ctx, u, {
            "verdict": "revise",
            "rebuttal_rulings": [{"defect_id": "fake",
                                  "ruling": "withdrawn"}]})
        self.assertEqual(len(QR._pending_rebuttals(ctx, u.unit_id)), 1)
        # withdrawn 裁决消费 + 事件；verdict 本身不被改成 pass
        v = QR._consume_rebuttal_rulings(ctx, u, {
            "verdict": "revise",
            "rebuttal_rulings": [{"defect_id": did,
                                  "ruling": "withdrawn",
                                  "reason": "证据成立"}]})
        self.assertEqual(v["verdict"], "revise")
        self.assertEqual(QR._pending_rebuttals(ctx, u.unit_id), [])
        events = (ctx.topics.dir(ctx.topic) / "nodes" / "root"
                  / "events.jsonl").read_text(encoding="utf-8")
        self.assertIn("unit.rework.rebuttal.accepted", events)


if __name__ == "__main__":
    unittest.main()
