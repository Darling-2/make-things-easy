#!/usr/bin/env python3
"""技能生命周期（`flow/skill_curator.py`）离线测试。

钉住：
  · 草稿校验：名字白名单（拒绝 ../x）、provenance 必需、frontmatter 合法；
  · 生产/判断分离：checker == author 拒绝；未审查/审查拒绝不能发布；
  · 指纹绑定：审查后改草稿 → publish/review 拒绝（必须重新起草/审查）；
  · 版本与撤销：旧版进 `.archive/`、回滚逐字节还原、回滚也可撤销；
  · pinned 保护（账本 pin 与 frontmatter pinned 都生效）；
  · 归档绝不删除、坏文件隔离不砖库；
  · 策展：stale → 提案（不自动归档）→ 独立审查 → apply；未批准/自审/指纹变拒绝；
  · 发布只写技能根内（不触碰 Topic 状态、拒绝符号链接目标）；混合存根 get。
"""
from __future__ import annotations

import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.flow import skill_curator as SC  # noqa: E402

V1 = """---
name: demo-skill
description: "演示技能：验证生命周期"
version: "0.1"
---

# Demo

步骤 A
"""

V2 = V1.replace("步骤 A", "步骤 A\n步骤 B")


class SkillCuratorTests(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory(prefix="skill-curator-")
        self.tmp = Path(self._td.name)
        self.root = self.tmp / "skills"

    def tearDown(self):
        self._td.cleanup()

    def _draft(self, content=V1, name="demo-skill", author="planner",
               topic="t-1", evidence="ev-1"):
        return SC.draft(
            name, content, author=author, topic=topic,
            provenance={"evidence": [evidence]} if evidence else None,
            skills_dir=self.root)

    def _approved(self, content=V1, name="demo-skill", author="planner",
                  checker="checker-2"):
        self._draft(content, name=name, author=author)
        SC.review(name, checker=checker, verdict="pass", skills_dir=self.root)

    def test_draft_validation_rejects_bad_inputs(self):
        with self.assertRaises(SC.CuratorError) as ctx:
            SC.draft("../evil", V1, author="a", topic="t", skills_dir=self.root)
        self.assertEqual(ctx.exception.code, "invalid_name")
        with self.assertRaises(SC.CuratorError) as ctx:
            SC.draft("demo-skill", V1, author="a", skills_dir=self.root)
        self.assertEqual(ctx.exception.code, "provenance_required")
        with self.assertRaises(SC.CuratorError) as ctx:
            SC.draft("demo-skill", "no frontmatter", author="a", topic="t",
                     skills_dir=self.root)
        self.assertEqual(ctx.exception.code, "frontmatter_required")
        with self.assertRaises(SC.CuratorError) as ctx:
            SC.draft("demo-skill", V1.replace("name: demo-skill",
                                              "name: other"),
                     author="a", topic="t", skills_dir=self.root)
        self.assertEqual(ctx.exception.code, "frontmatter_name_mismatch")
        with self.assertRaises(SC.CuratorError) as ctx:
            SC.draft("demo-skill", V1, author="", topic="t",
                     skills_dir=self.root)
        self.assertEqual(ctx.exception.code, "author_required")
        # 合法草稿落盘 + 事件账只追加。
        out = self._draft()
        self.assertEqual(out["status"], "open")
        self.assertTrue(SC.draft_path(self.root, "demo-skill").is_file())
        events = SC.ledger_path(self.root).read_text(encoding="utf-8")
        self.assertIn('"event": "draft"', events)
        with self.assertRaises(SC.CuratorError) as ctx:
            self._draft()
        self.assertEqual(ctx.exception.code, "draft_pending")

    def test_independent_review_and_fingerprint_binding(self):
        self._draft()
        with self.assertRaises(SC.CuratorError) as ctx:
            SC.review("demo-skill", checker="planner", verdict="pass",
                      skills_dir=self.root)
        self.assertEqual(ctx.exception.code, "self_review")
        with self.assertRaises(SC.CuratorError) as ctx:
            SC.publish("demo-skill", version="1.0.0", skills_dir=self.root)
        self.assertEqual(ctx.exception.code, "not_approved")
        # 审查前改草稿：review 必须拒绝（草稿指纹变了）。
        SC.review("demo-skill", checker="checker-2", verdict="reject",
                  note="缺验证", skills_dir=self.root)
        with self.assertRaises(SC.CuratorError) as ctx:
            SC.publish("demo-skill", version="1.0.0", skills_dir=self.root)
        self.assertEqual(ctx.exception.code, "draft_closed")
        # 拒绝后可重新起草。
        self._draft(V2)
        path = SC.draft_path(self.root, "demo-skill")
        path.write_text(V1, encoding="utf-8")
        with self.assertRaises(SC.CuratorError) as ctx:
            SC.review("demo-skill", checker="checker-2", verdict="pass",
                      skills_dir=self.root)
        self.assertEqual(ctx.exception.code, "draft_changed")
        # 重新起草并通过审查，但发布前又被改 → publish 指纹不一致。
        path.write_text(V2, encoding="utf-8")
        SC.review("demo-skill", checker="checker-2", verdict="pass",
                  skills_dir=self.root)
        path.write_text(V1, encoding="utf-8")
        with self.assertRaises(SC.CuratorError) as ctx:
            SC.publish("demo-skill", version="1.0.0", skills_dir=self.root)
        self.assertEqual(ctx.exception.code, "fingerprint_mismatch")
        self.assertFalse((self.root / "demo-skill" / "SKILL.md").exists())

    def test_publish_rollback_byte_identical_and_undoable(self):
        self._approved(V1)
        p1 = SC.publish("demo-skill", version="1.0.0", actor="human",
                        skills_dir=self.root)
        v1_bytes = Path(p1["path"]).read_bytes()
        self.assertIn('version: "1.0.0"', v1_bytes.decode("utf-8"))
        prov_path = self.root / "demo-skill" / "PROVENANCE.json"
        self.assertTrue(prov_path.is_file())
        self.assertIn('"checker": "checker-2"',
                      prov_path.read_text(encoding="utf-8"))
        # v2 发布：旧版先归档（绝不删除）。
        self._approved(V2)
        p2 = SC.publish("demo-skill", version="1.1.0", actor="human",
                        skills_dir=self.root)
        self.assertIsNotNone(p2["archived_previous"])
        archived = Path(p2["archived_previous"]["path"])
        self.assertTrue(archived.is_file())
        self.assertEqual(archived.read_bytes(), v1_bytes)
        v2_bytes = Path(p2["path"]).read_bytes()
        # 回滚到 v1：逐字节还原；当前 v2 也被归档（回滚可撤销）。
        rb = SC.rollback("demo-skill", to_version="1.0.0", actor="human",
                         skills_dir=self.root)
        self.assertTrue(rb["byte_identical"])
        self.assertEqual(Path(rb["path"]).read_bytes(), v1_bytes)
        self.assertIsNotNone(rb["archived_previous"])
        self.assertEqual(
            Path(rb["archived_previous"]["path"]).read_bytes(), v2_bytes)
        # 再回滚到 v2 仍可还原。
        rb2 = SC.rollback("demo-skill", to_version="1.1.0", actor="human",
                          skills_dir=self.root)
        self.assertEqual(Path(rb2["path"]).read_bytes(), v2_bytes)
        # 按版本取正文。
        got = SC.get("demo-skill", version="1.0.0", skills_dir=self.root)
        self.assertEqual(got["source"], "archive")
        self.assertEqual(got["sha256"], rb["sha256"])
        latest = SC.get("demo-skill", skills_dir=self.root)
        self.assertEqual(latest["version"], "1.1.0")
        self.assertEqual(latest["sha256"], rb2["sha256"])
        with self.assertRaises(SC.CuratorError) as ctx:
            SC.get("demo-skill", version="9.9.9", skills_dir=self.root)
        self.assertEqual(ctx.exception.code, "version_not_found")
        st = SC.status("demo-skill", skills_dir=self.root)
        # v1（publish v2 时归档）+ v2（rollback 到 v1 时归档）+ v1（rollback 到 v2 时归档）
        self.assertEqual(len(st["archives"]), 3)

    def test_pinned_protects_ledger_and_frontmatter(self):
        self._approved(V1)
        SC.publish("demo-skill", version="1.0.0", skills_dir=self.root)
        SC.pin("demo-skill", actor="human", reason="关键流程",
               skills_dir=self.root)
        self._approved(V2)
        for call in (
            lambda: SC.publish("demo-skill", version="1.1.0",
                               skills_dir=self.root),
            lambda: SC.rollback("demo-skill", skills_dir=self.root),
            lambda: SC.archive("demo-skill", actor="human", reason="x",
                               skills_dir=self.root),
        ):
            with self.assertRaises(SC.CuratorError) as ctx:
                call()
            self.assertEqual(ctx.exception.code, "pinned")
        # 账本 unpin 后 frontmatter pinned: true 仍保护。
        SC.unpin("demo-skill", actor="human", skills_dir=self.root)
        target = self.root / "demo-skill" / "SKILL.md"
        text = target.read_text(encoding="utf-8").replace(
            "---\n\n# Demo", "pinned: true\n---\n\n# Demo")
        target.write_text(text, encoding="utf-8")
        with self.assertRaises(SC.CuratorError) as ctx:
            SC.publish("demo-skill", version="1.1.0", skills_dir=self.root)
        self.assertEqual(ctx.exception.code, "pinned")
        with self.assertRaises(SC.CuratorError) as ctx:
            SC.archive("demo-skill", actor="human", skills_dir=self.root)
        self.assertEqual(ctx.exception.code, "pinned")
        # 未 pin 的普通技能可以归档，归档文件仍在（不删除）。
        SC.unpin("demo-skill", actor="human", skills_dir=self.root)
        target.write_text(text.replace("pinned: true\n", ""),
                          encoding="utf-8")
        out = SC.archive("demo-skill", actor="human", reason="替换",
                         skills_dir=self.root)
        self.assertTrue(out["archived"])
        self.assertTrue(Path(out["archive_path"]).is_file())
        self.assertFalse(target.exists())
        # 归档后可从归档回滚（恢复为活跃技能）。
        restored = SC.rollback("demo-skill", actor="human",
                               skills_dir=self.root)
        self.assertTrue(Path(restored["path"]).is_file())

    def test_curation_requires_independent_review_and_fingerprint(self):
        self._approved(V1)
        SC.publish("demo-skill", version="1.0.0", skills_dir=self.root)
        old = time.time() - 45 * 86400
        os.utime(self.root / "demo-skill" / "SKILL.md", (old, old))
        proposals = SC.curate(skills_dir=self.root, stale_days=30)
        self.assertEqual(len(proposals), 1)
        pid = proposals[0]["id"]
        # 不重复提议。
        self.assertEqual(SC.curate(skills_dir=self.root, stale_days=30), [])
        # 自动策展 actor 不能直接归档。
        with self.assertRaises(SC.CuratorError) as ctx:
            SC.archive("demo-skill", actor="curator",
                       skills_dir=self.root)
        self.assertEqual(ctx.exception.code, "proposal_required")
        with self.assertRaises(SC.CuratorError) as ctx:
            SC.apply_archive(pid, skills_dir=self.root)
        self.assertEqual(ctx.exception.code, "not_approved")
        with self.assertRaises(SC.CuratorError) as ctx:
            SC.review_archive(pid, checker="curator", verdict="pass",
                              skills_dir=self.root)
        self.assertEqual(ctx.exception.code, "self_review")
        SC.review_archive(pid, checker="human-2", verdict="pass",
                          skills_dir=self.root)
        # 提案后技能被改 → 指纹不一致，拒绝执行。
        target = self.root / "demo-skill" / "SKILL.md"
        target.write_text(target.read_text(encoding="utf-8") + "\n改动\n",
                          encoding="utf-8")
        os.utime(target, (old, old))
        with self.assertRaises(SC.CuratorError) as ctx:
            SC.apply_archive(pid, skills_dir=self.root)
        self.assertEqual(ctx.exception.code, "fingerprint_mismatch")
        # 重新 curate 生成新指纹提案并走完。
        new_props = SC.curate(skills_dir=self.root, stale_days=30)
        self.assertEqual(len(new_props), 1)
        new_pid = new_props[0]["id"]
        self.assertNotEqual(new_pid, pid)
        SC.review_archive(new_pid, checker="human-2", verdict="pass",
                          skills_dir=self.root)
        applied = SC.apply_archive(new_pid, skills_dir=self.root)
        self.assertTrue(applied["archived"])
        self.assertFalse(target.exists())
        # pinned 技能不进策展提案。
        other = self.tmp / "other-root"
        SC.draft("pinned-skill", V1.replace("demo-skill", "pinned-skill"),
                 author="planner", topic="t", skills_dir=other)
        SC.review("pinned-skill", checker="checker-2", verdict="pass",
                  skills_dir=other)
        SC.publish("pinned-skill", version="1.0.0", skills_dir=other)
        SC.pin("pinned-skill", actor="human", skills_dir=other)
        p = other / "pinned-skill" / "SKILL.md"
        os.utime(p, (old, old))
        self.assertEqual(SC.curate(skills_dir=other, stale_days=30), [])

    def test_bad_files_are_isolated_and_stub_get_works(self):
        self._approved(V1)
        SC.publish("demo-skill", version="1.0.0", skills_dir=self.root)
        # 坏文件：缺 frontmatter、非 UTF-8、符号链接。
        bad_dir = self.root / "broken-skill"
        bad_dir.mkdir(parents=True)
        (bad_dir / "SKILL.md").write_text("no frontmatter", encoding="utf-8")
        bin_dir = self.root / "binary-skill"
        bin_dir.mkdir(parents=True)
        (bin_dir / "SKILL.md").write_bytes(b"\xff\xfe\x00\x00")
        link_dir = self.root / "link-skill"
        link_dir.mkdir(parents=True)
        outside = self.tmp / "outside.md"
        outside.write_text(V1, encoding="utf-8")
        (link_dir / "SKILL.md").symlink_to(outside)
        out = SC.scan(skills_dir=self.root)
        names = {row["name"] for row in out["skills"] if row["source"] == "user"}
        self.assertIn("demo-skill", names)
        self.assertNotIn("broken-skill", names)
        reasons = {Path(e["path"]).parent.name for e in out["errors"]}
        self.assertTrue({"broken-skill", "binary-skill",
                         "link-skill"} <= reasons)
        # 内置混合存根：get 取 guide.md 权威正文而不是存根。
        got = SC.get("skill-capture", skills_dir=self.root)
        self.assertEqual(got["source"], "builtin")
        self.assertTrue(got["stub"])
        self.assertIn("沉淀（skill-capture）", got["content"])
        with self.assertRaises(SC.CuratorError) as ctx:
            SC.get("no-such-skill", skills_dir=self.root)
        self.assertEqual(ctx.exception.code, "not_found")

    def test_publish_stays_inside_skills_root_and_never_touches_topics(self):
        topics = self.tmp / "topics" / "t-1"
        topics.mkdir(parents=True)
        marker = topics / "state.json"
        marker.write_text('{"phase": "running"}', encoding="utf-8")
        self._approved(V1)
        # 目标目录是符号链接（指向技能根外）→ 拒绝发布。
        outside = self.tmp / "outside-dir"
        outside.mkdir()
        (self.root / "demo-skill").symlink_to(outside)
        with self.assertRaises(SC.CuratorError) as ctx:
            SC.publish("demo-skill", version="1.0.0", skills_dir=self.root)
        self.assertEqual(ctx.exception.code, "unsafe_target")
        self.assertFalse((outside / "SKILL.md").exists())
        # 移除链接后正常发布：技能根外的 Topic 状态一字不动。
        (self.root / "demo-skill").unlink()
        SC.publish("demo-skill", version="1.0.0", skills_dir=self.root)
        self.assertEqual(marker.read_text(encoding="utf-8"),
                         '{"phase": "running"}')
        self.assertTrue((self.root / "demo-skill" / "SKILL.md").is_file())


if __name__ == "__main__":
    unittest.main()
