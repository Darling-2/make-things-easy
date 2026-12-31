#!/usr/bin/env python3
"""交付完整性：缺件/哈希失败/空包不能被包装成完整成功。"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.contracts import TopicPhase  # noqa: E402
from agent_stack.flow import deliverables as DLV  # noqa: E402
from agent_stack.flow import delivery_dispatch as DD  # noqa: E402
from agent_stack.store.quad import QuadStore  # noqa: E402
from agent_stack.store.topic import TopicStore, tag_for  # noqa: E402


def check(name: str, cond: bool, detail="") -> None:
    if not cond:
        raise AssertionError(f"{name}: {detail}")


def make_topic(store: TopicStore, name: str, *, phase=TopicPhase.CLOSED.value,
               outcome="succeeded") -> None:
    store.create(name, f"目标 {name}", tag_for("external", request_id=name,
                                               reply_to="chat:x"))
    store.ensure_workspace(name)
    uid = "root"
    store.set_phase(name, phase, terminal_outcome=outcome,
                    engine_version="quad_step_v1", unit_id=uid,
                    root_topic_id=uid)
    q = QuadStore(store, name)
    q.init_root(uid, f"目标 {name}", {})
    agg = store.dir(name) / "nodes" / uid / "phase3_aggregated"
    agg.mkdir(parents=True, exist_ok=True)


def write_manifest(store: TopicStore, name: str, entries: list[dict],
                   *, fill_bytes: bool = True, **extra) -> None:
    agg = store.dir(name) / "nodes" / "root" / "phase3_aggregated"
    rows = []
    for entry in entries:
        row = dict(entry)
        if fill_bytes and "bytes" not in row:
            source = agg / str(row.get("path") or "")
            if source.is_file():
                row["bytes"] = source.stat().st_size
        rows.append(row)
    (agg / "manifest.json").write_text(json.dumps({"files": rows, **extra}),
                                       encoding="utf-8")


def legacy_main() -> int:
    try:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            os.environ["AGENT_STACK_DELIVERABLES"] = str(home / "deliverables")
            os.environ["AGENT_STACK_DELIVERY_OUTBOX"] = str(home / "outbox")
            store = TopicStore(home / "topics")

            # 完整包
            make_topic(store, "complete")
            agg = store.dir("complete") / "nodes" / "root" / "phase3_aggregated"
            body = b"complete\n"
            (agg / "a.txt").write_bytes(body)
            write_manifest(store, "complete", [{
                "path": "a.txt", "sha256": hashlib.sha256(body).hexdigest()}])
            m = DLV.collect(store, "complete")
            check("完整包状态", m["completeness"]["status"] == "complete",
                  m["completeness"])
            p = DD.build_payload(store, "complete", manifest=m)
            check("完整成功不降级", p["outcome"] == "succeeded", p["outcome"])

            # 哈希不符
            make_topic(store, "bad-hash")
            agg = store.dir("bad-hash") / "nodes" / "root" / "phase3_aggregated"
            (agg / "a.txt").write_bytes(b"tampered\n")
            write_manifest(store, "bad-hash", [{
                "path": "a.txt", "sha256": "0" * 64}])
            m = DLV.collect(store, "bad-hash")
            check("哈希失败状态", m["completeness"]["status"] == "hash_failed",
                  m["completeness"])
            check("哈希失败计数",
                  m["completeness"]["counts"].get("hash_mismatch") == 1)
            p = DD.build_payload(store, "bad-hash", manifest=m)
            check("成功任务哈希失败降 partial", p["outcome"] == "partial")
            check("摘要含完整性警告", "哈希" in p["summary"]
                  or "hash_failed" in p["summary"], p["summary"])

            # 登记文件缺失
            make_topic(store, "missing-file")
            write_manifest(store, "missing-file", [{
                "path": "gone.txt", "sha256": "a" * 64}])
            m = DLV.collect(store, "missing-file")
            check("缺件状态", m["completeness"]["status"] == "incomplete",
                  m["completeness"])
            p = DD.build_payload(store, "missing-file", manifest=m)
            check("缺件成功任务降 partial", p["outcome"] == "partial")

            # 超限与复制失败分别计数
            make_topic(store, "too-large")
            agg = store.dir("too-large") / "nodes" / "root" / "phase3_aggregated"
            body = b"too large\n"
            (agg / "big.txt").write_bytes(body)
            write_manifest(store, "too-large", [{
                "path": "big.txt", "sha256": hashlib.sha256(body).hexdigest()}])
            old_limit = DLV.MAX_FILE_BYTES
            DLV.MAX_FILE_BYTES = 4
            try:
                m = DLV.collect(store, "too-large")
            finally:
                DLV.MAX_FILE_BYTES = old_limit
            check("超限分类", m["completeness"]["counts"].get("too_large") == 1,
                  m["completeness"])

            make_topic(store, "copy-failed")
            agg = store.dir("copy-failed") / "nodes" / "root" / "phase3_aggregated"
            body = b"copy me\n"
            (agg / "a.txt").write_bytes(body)
            write_manifest(store, "copy-failed", [{
                "path": "a.txt", "sha256": hashlib.sha256(body).hexdigest()}])
            original_entry = DLV._file_entry
            def broken_copy(*_a, **_kw):
                raise OSError("simulated disk failure")
            DLV._file_entry = broken_copy
            try:
                m = DLV.collect(store, "copy-failed")
            finally:
                DLV._file_entry = original_entry
            check("复制失败分类",
                  m["completeness"]["counts"].get("copy_failed") == 1,
                  m["completeness"])

            make_topic(store, "bad-manifest")
            agg = store.dir("bad-manifest") / "nodes" / "root" / "phase3_aggregated"
            agg.mkdir(parents=True, exist_ok=True)
            (agg / "manifest.json").write_text("{broken", encoding="utf-8")
            m = DLV.collect(store, "bad-manifest")
            check("清单损坏分类",
                  m["completeness"]["counts"].get("manifest_error") == 1,
                  m["completeness"])

            # 空包 + 失败任务保持 failed
            make_topic(store, "empty-failed", phase=TopicPhase.FAILED.value,
                       outcome="failed")
            write_manifest(store, "empty-failed", [])
            m = DLV.collect(store, "empty-failed")
            check("空包状态", m["completeness"]["status"] == "empty",
                  m["completeness"])
            p = DD.build_payload(store, "empty-failed", manifest=m)
            check("失败任务不被改成 partial", p["outcome"] == "failed")

            # 旧清单没有完整性字段：unknown，不冒充完整
            old = {"dir": str(home / "deliverables" / "complete"), "files": []}
            p = DD.build_payload(store, "complete", manifest=old)
            check("旧清单 unknown", p["completeness"]["status"] == "unknown")
            check("旧清单成功任务也降级", p["outcome"] == "partial")

            from agent_stack.apps import console as C
            d = C.delivery(store, "bad-hash")
            check("控制台读取完整性", d["completeness"]["status"] == "hash_failed")
            items = {x["topic"]: x for x in C.deliveries()["items"]}
            check("控制台列表读取完整性",
                  items["bad-hash"]["completeness"]["status"] == "hash_failed")
    except Exception as exc:  # noqa: BLE001
        print(f"✗ {type(exc).__name__}: {exc}")
        return 1
    print("全部通过")
    return 0


class DeliverySecurityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="dlv-security-")
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        self.env = patch.dict(os.environ, {
            "AGENT_STACK_HOME": str(self.home),
            "AGENT_STACK_TOPICS": str(self.home / "topics"),
            "AGENT_STACK_DELIVERABLES": str(self.home / "deliverables"),
            "AGENT_STACK_DELIVERY_OUTBOX": str(self.home / "outbox"),
        })
        self.env.start()
        self.addCleanup(self.env.stop)
        self.store = TopicStore(self.home / "topics")

    def quad(self, name: str = "quad") -> Path:
        make_topic(self.store, name)
        return self.store.dir(name) / "nodes" / "root" / "phase3_aggregated"

    def collect(self, name: str = "quad") -> dict:
        manifest = DLV.collect(self.store, name)
        self.assertIsNotNone(manifest)
        return manifest

    def assert_no_secret_copied(self, name: str, secret: bytes) -> None:
        dest = DLV.delivery_dir(name)
        self.assertFalse((dest / "files" / "units" / "root" / "secret.txt").exists())
        for path in (dest / "files").rglob("*"):
            if path.is_file() and not path.is_symlink():
                self.assertNotEqual(path.read_bytes(), secret, path)

    @staticmethod
    def link_directory(target: Path, link: Path) -> None:
        if os.name == "nt":
            import _winapi
            _winapi.CreateJunction(str(target), str(link))
        else:
            link.symlink_to(target, target_is_directory=True)

    def test_collect_rejects_symlink_source_without_copying_secret(self) -> None:
        name = "symlink"
        agg = self.quad(name)
        secret = b"HOST-SECRET-SYMLINK\n"
        outside = self.home / "outside-symlink.txt"
        outside.write_bytes(secret)
        target = agg / "secret.txt"
        try:
            target.symlink_to(outside)
        except (OSError, NotImplementedError) as exc:
            self.skipTest(f"当前环境不能创建文件 symlink：{exc}")
        write_manifest(self.store, name, [{
            "path": "secret.txt", "bytes": len(secret),
            "sha256": hashlib.sha256(secret).hexdigest()}], fill_bytes=False)

        manifest = self.collect(name)
        counts = manifest["completeness"]["counts"]
        self.assertNotEqual(manifest["completeness"]["status"], "complete")
        self.assertTrue(counts.get("copy_failed") or counts.get("manifest_error"), counts)
        self.assertEqual(manifest["completeness"]["file_count"], 0)
        self.assert_no_secret_copied(name, secret)

    def test_collect_rejects_hardlink_source_without_copying_secret(self) -> None:
        name = "hardlink"
        agg = self.quad(name)
        secret = b"HOST-SECRET-HARDLINK\n"
        outside = self.home / "outside-hardlink.txt"
        outside.write_bytes(secret)
        target = agg / "secret.txt"
        try:
            os.link(outside, target)
        except OSError as exc:
            self.skipTest(f"当前环境不能创建 hardlink：{exc}")
        write_manifest(self.store, name, [{
            "path": "secret.txt", "bytes": len(secret),
            "sha256": hashlib.sha256(secret).hexdigest()}], fill_bytes=False)

        manifest = self.collect(name)
        counts = manifest["completeness"]["counts"]
        self.assertNotEqual(manifest["completeness"]["status"], "complete")
        self.assertTrue(counts.get("copy_failed") or counts.get("manifest_error"), counts)
        self.assert_no_secret_copied(name, secret)

    def test_collect_rejects_directory_junction_or_symlink(self) -> None:
        name = "directory-link"
        agg = self.quad(name)
        secret = b"HOST-SECRET-DIRECTORY-LINK\n"
        outside = self.home / "outside-dir"
        outside.mkdir()
        (outside / "secret.txt").write_bytes(secret)
        try:
            self.link_directory(outside, agg / "linked")
        except (OSError, NotImplementedError) as exc:
            self.skipTest(f"当前环境不能创建目录链接/junction：{exc}")
        rel = "linked/secret.txt"
        write_manifest(self.store, name, [{
            "path": rel, "bytes": len(secret),
            "sha256": hashlib.sha256(secret).hexdigest()}], fill_bytes=False)

        manifest = self.collect(name)
        counts = manifest["completeness"]["counts"]
        self.assertNotEqual(manifest["completeness"]["status"], "complete")
        self.assertTrue(counts.get("copy_failed") or counts.get("manifest_error"), counts)
        self.assert_no_secret_copied(name, secret)

    def test_parent_directory_swapped_after_path_check_is_rejected(self) -> None:
        name = "parent-toctou"
        agg = self.quad(name)
        body = b"original safe file\n"
        (agg / "swap").mkdir()
        (agg / "swap" / "a.txt").write_bytes(body)
        write_manifest(self.store, name, [{
            "path": "swap/a.txt", "bytes": len(body),
            "sha256": hashlib.sha256(body).hexdigest()}], fill_bytes=False)
        outside = self.home / "outside-toctou"
        outside.mkdir()
        secret = b"HOST-SECRET-PARENT-SWAP\n"
        (outside / "a.txt").write_bytes(secret)

        from agent_stack.flow import unit_aggregation as UA
        original_path = UA._path
        swapped = False

        def path_then_swap(root, rel):
            nonlocal swapped
            checked = original_path(root, rel)
            if not swapped and str(rel).replace("\\", "/") == "swap/a.txt":
                swapped = True
                (agg / "swap" / "a.txt").unlink()
                (agg / "swap").rmdir()
                try:
                    self.link_directory(outside, agg / "swap")
                except (OSError, NotImplementedError) as exc:
                    raise unittest.SkipTest(f"不能替换目录链接：{exc}")
            return checked

        with patch.object(UA, "_path", side_effect=path_then_swap):
            manifest = self.collect(name)
        self.assertTrue(swapped)
        self.assertEqual(manifest["completeness"]["file_count"], 0)
        self.assertNotEqual(manifest["completeness"]["status"], "complete")
        self.assert_no_secret_copied(name, secret)

    def test_aggregator_records_missing_declarations_and_collect_is_incomplete(self) -> None:
        from agent_stack.contracts.unit import QuadPhase
        from agent_stack.flow import quad_runner as QR

        name = "declared-missing"
        self.store.create(name, "声明缺件", tag_for("human"))
        wt = self.store.ensure_workspace(name)
        self.store.set_phase(name, "received", engine_version="quad_step_v1",
                             unit_id="root", root_topic_id="root")
        qs = QuadStore(self.store, name)
        qs.init_root("root", "声明缺件", {})
        qs.transition("root", QuadPhase.MICRO_PLANNING.value)
        qs.transition("root", QuadPhase.EXECUTING.value)
        qs.transition("root", QuadPhase.AGGREGATING.value)
        node = self.store.dir(name) / "nodes" / "root"
        (node / "phase1_plan.json").write_text(json.dumps({
            "mode": "executing", "tasks": [
                {"id": "research", "kind": "explorer", "purpose": "discover",
                 "goal": "research", "deliverable": "research.md",
                 "write_set": ["research.md"], "verify_commands": []},
                {"id": "build", "kind": "executor", "purpose": "build",
                 "goal": "build", "deliverable": "present.txt",
                 "write_set": ["present.txt", "absent.txt", "empty-dir/"],
                 "verify_commands": []},
            ]}), encoding="utf-8")
        (wt / "research.md").write_text("research\n", encoding="utf-8")
        (wt / "present.txt").write_text("present\n", encoding="utf-8")
        (wt / "empty-dir").mkdir()
        ctx = QR.QuadContext(topics=self.store, topic=name, root_id="root",
                             llm=None, session=None, checker=None)
        with patch.object(QR, "_run_session", return_value=("draft", "m")), \
                patch.object(QR, "_check", return_value=({}, True, False)):
            QR._aggregating(ctx, qs.load("root"))

        agg = node / "phase3_aggregated"
        aggregation = json.loads((agg / "manifest.json").read_text(encoding="utf-8"))
        missing_paths = {str(x.get("path") or "") for x in aggregation.get("missing") or []
                         if isinstance(x, dict)}
        self.assertIn("absent.txt", missing_paths)
        self.assertIn("empty-dir", missing_paths)

        self.store.set_phase(name, TopicPhase.CLOSED.value, terminal_outcome="succeeded",
                             engine_version="quad_step_v1", unit_id="root",
                             root_topic_id="root")
        manifest = self.collect(name)
        completeness = manifest["completeness"]
        self.assertEqual(completeness["status"], "incomplete", completeness)
        self.assertGreaterEqual(completeness["counts"].get("missing", 0), 2,
                                completeness["counts"])
        self.assertTrue(any(str(f.get("source") or "").endswith("present.txt")
                            for f in manifest["files"]))
        payload = DD.build_payload(self.store, name, manifest=manifest)
        self.assertEqual(payload["outcome"], "partial")

    def test_collect_compares_declarations_even_if_missing_list_is_absent(self) -> None:
        name = "declaration-compare"
        agg = self.quad(name)
        body = b"present\n"
        (agg / "a.txt").write_bytes(body)
        write_manifest(self.store, name, [{
            "path": "a.txt", "bytes": len(body),
            "sha256": hashlib.sha256(body).hexdigest()}], fill_bytes=False,
            declared=["a.txt", "gone.txt", "empty-dir"])

        manifest = self.collect(name)
        completeness = manifest["completeness"]
        self.assertEqual(completeness["status"], "incomplete", completeness)
        self.assertGreaterEqual(completeness["counts"].get("missing", 0), 2,
                                completeness["counts"])
        paths = {str(x.get("path") or "") for x in manifest["missing"]}
        self.assertTrue(any(path.endswith("gone.txt") for path in paths), paths)
        self.assertTrue(any(path.endswith("empty-dir") for path in paths), paths)

    def test_skipped_declared_files_do_not_mark_delivery_incomplete(self) -> None:
        # 聚合器会把真实改动过的跳过文件（progress.jsonl 等）写进 declared；
        # 它们本就不进交付包，不得被当成缺件把完整交付标成 incomplete。
        name = "declared-skipped"
        agg = self.quad(name)
        body = b"present\n"
        (agg / "a.txt").write_bytes(body)
        (agg / "progress.jsonl").write_text("{}\n", encoding="utf-8")
        write_manifest(self.store, name, [{
            "path": "a.txt", "bytes": len(body),
            "sha256": hashlib.sha256(body).hexdigest()}], fill_bytes=False,
            declared=["a.txt", "progress.jsonl", ".gitkeep"])

        manifest = self.collect(name)
        completeness = manifest["completeness"]
        self.assertEqual(completeness["status"], "complete", completeness)
        self.assertEqual(completeness["file_count"], 1, completeness)

    def test_missing_or_invalid_hash_and_bytes_are_unverified(self) -> None:
        body = b"verify me\n"
        digest = hashlib.sha256(body).hexdigest()
        cases = {
            "missing-sha": {"path": "a.txt", "bytes": len(body)},
            "bad-sha": {"path": "a.txt", "sha256": "not-a-sha", "bytes": len(body)},
            "missing-bytes": {"path": "a.txt", "sha256": digest},
            "string-bytes": {"path": "a.txt", "sha256": digest, "bytes": str(len(body))},
            "wrong-bytes": {"path": "a.txt", "sha256": digest, "bytes": len(body) + 1},
        }
        for name, row in cases.items():
            with self.subTest(name=name):
                agg = self.quad(name)
                (agg / "a.txt").write_bytes(body)
                write_manifest(self.store, name, [row], fill_bytes=False)
                manifest = self.collect(name)
                completeness = manifest["completeness"]
                self.assertNotEqual(completeness["status"], "complete", completeness)
                self.assertGreaterEqual(completeness["counts"].get("unverified", 0), 1,
                                        completeness["counts"])
                payload = DD.build_payload(self.store, name, manifest=manifest)
                self.assertEqual(payload["outcome"], "partial")

    def test_report_only_quad_is_empty_but_real_file_and_report_are_counted(self) -> None:
        name = "report-only"
        agg = self.quad(name)
        (agg / "report.md").write_text(
            "# Unit Delivery Report\n\n## Files\n- (no files)\n", encoding="utf-8")
        write_manifest(self.store, name, [])
        manifest = self.collect(name)
        completeness = manifest["completeness"]
        self.assertEqual(completeness["status"], "empty", completeness)
        self.assertEqual(completeness["file_count"], 0)
        self.assertEqual(completeness["counts"].get("empty"), 1)
        self.assertTrue(manifest.get("report"))
        payload = DD.build_payload(self.store, name, manifest=manifest)
        self.assertEqual(payload["outcome"], "partial")

        name = "file-and-report"
        agg = self.quad(name)
        body = b"real artifact\n"
        (agg / "a.txt").write_bytes(body)
        (agg / "report.md").write_text("# report\n", encoding="utf-8")
        write_manifest(self.store, name, [{
            "path": "a.txt", "bytes": len(body),
            "sha256": hashlib.sha256(body).hexdigest()}], fill_bytes=False)
        manifest = self.collect(name)
        self.assertEqual(manifest["completeness"]["status"], "complete",
                         manifest["completeness"])
        self.assertEqual(manifest["completeness"]["file_count"], 1)
        self.assertTrue(manifest.get("report"))

    def test_legacy_workstream_directory_symlink_is_not_copied(self) -> None:
        name = "legacy-dir-link"
        self.store.create(name, "旧工作流目录链接", tag_for("external"))
        ws = self.store.ensure_workspace(name)
        self.store.set_phase(name, TopicPhase.CLOSED.value,
                             terminal_outcome="succeeded")
        outside = self.home / "outside-secret"
        outside.mkdir()
        (outside / "secret.txt").write_text("HOST-SECRET", encoding="utf-8")
        try:
            (ws / "linked").symlink_to(outside, target_is_directory=True)
        except (OSError, NotImplementedError) as exc:
            self.skipTest(f"当前平台不能创建目录 symlink：{exc}")
        from agent_stack.contracts import Workstream
        row = Workstream(id="w1", part="链接测试", agent="executor",
                         state="succeeded", write_set=["linked"])
        self.store.save_workstreams(name, [row])
        manifest = DLV.collect(self.store, name)
        copied = list((self.home / "deliverables" / name / "files").rglob("*"))
        self.assertFalse(any(p.is_file() and "secret" in p.name for p in copied), copied)
        self.assertNotEqual(manifest["completeness"]["status"], "complete",
                            manifest["completeness"])

    def test_legacy_report_only_topic_is_not_forced_empty(self) -> None:
        name = "legacy-report-only"
        self.store.create(name, "旧报告项目", tag_for("human"))
        self.store.ensure_workspace(name)
        self.store.set_phase(name, TopicPhase.CLOSED.value, terminal_outcome="succeeded")
        (self.store.dir(name) / "report.md").write_text("# 旧报告\n", encoding="utf-8")

        manifest = self.collect(name)
        self.assertEqual(manifest["completeness"]["file_count"], 0)
        self.assertNotIn("empty", manifest["completeness"]["counts"])

    def test_final_verify_snapshot_does_not_dereference_symlinks(self) -> None:
        # 快照复制必须保留 symlink 形态：否则工作区里的 symlink（venv/字体等）
        # 会被跟随复制目标内容，SIP 保护的 /System 字体触发 EPERM 让 F1 复验
        # 直接判"工作区不存在"env_failure 并三连暂停主题。
        from agent_stack.flow import final_verify as FV

        ws = self.home / "fv-symlink-ws"
        ws.mkdir()
        (ws / "real.txt").write_text("ok\n", encoding="utf-8")
        outside = self.home / "outside-target.txt"
        outside.write_text("outside\n", encoding="utf-8")
        try:
            (ws / "link.txt").symlink_to(outside)
        except OSError:
            self.skipTest("本平台无法创建符号链接")
        snap, degraded, detail, owned = FV._copy_snapshot(None, ws, "测试")
        try:
            self.assertIsNotNone(snap, detail)
            self.assertTrue(degraded)
            self.assertTrue((snap / "link.txt").is_symlink())
            self.assertEqual((snap / "real.txt").read_text(encoding="utf-8"),
                             "ok\n")
        finally:
            if snap is not None:
                shutil.rmtree(snap, ignore_errors=True)

    def test_final_verify_overlay_replaces_existing_symlink_without_error(self) -> None:
        # 干净 worktree 快照已含同名 symlink 时，叠加工作区形态不能因
        # FileExistsError 整次失败降级；应原位替换并保留 symlink 形态。
        from agent_stack.flow import final_verify as FV

        ws = self.home / "ov-src"
        snap = self.home / "ov-dst"
        (ws / "fonts").mkdir(parents=True)
        (snap / "fonts").mkdir(parents=True)
        target = self.home / "font.ttc"
        target.write_text("font\n", encoding="utf-8")
        try:
            (ws / "fonts" / "a.ttc").symlink_to(target)
            (snap / "fonts" / "a.ttc").symlink_to(target)
        except OSError:
            self.skipTest("本平台无法创建符号链接")
        (ws / "new.txt").write_text("new\n", encoding="utf-8")
        (snap / "old.txt").write_text("old\n", encoding="utf-8")
        FV._overlay_tree(ws, snap)
        self.assertTrue((snap / "fonts" / "a.ttc").is_symlink())
        self.assertEqual((snap / "new.txt").read_text(encoding="utf-8"),
                         "new\n")
        self.assertTrue((snap / "old.txt").is_file())

    def test_declared_dir_symlink_remains_fail_closed(self) -> None:
        # 安全语义不回退：声明目录里的 symlink 仍必须 fail-closed 拒绝
        # （静默跳过会让"已声明但未交付"不可见）；真实任务里的残留 symlink
        # 由操作员清理后恢复，问题记录见 docs/REAL_RUN_INTRO_VIDEO_2026-12-31.md。
        from agent_stack.flow import quad_runner as QR

        ws = self.home / "symlink-ws"
        (ws / "scripts" / "render" / "fonts").mkdir(parents=True)
        (ws / "scripts" / "render" / "render.py").write_text(
            "print(1)\n", encoding="utf-8")
        target = self.home / "system-font.ttc"
        target.write_text("font\n", encoding="utf-8")
        link = ws / "scripts" / "render" / "fonts" / "PingFang.ttc"
        try:
            link.symlink_to(target)
        except OSError:
            self.skipTest("本平台无法创建符号链接")
        with self.assertRaises(ValueError):
            list(QR._declared_files(ws, "scripts/render/"))

    def test_too_large_is_skipped_not_incomplete(self) -> None:
        name = "too-large-skip"
        agg = self.quad(name)
        body = b"too large\n"
        small = b"ok\n"
        (agg / "big.txt").write_bytes(body)
        (agg / "small.txt").write_bytes(small)
        write_manifest(self.store, name, [
            {"path": "big.txt", "bytes": len(body),
             "sha256": hashlib.sha256(body).hexdigest()},
            {"path": "small.txt", "bytes": len(small),
             "sha256": hashlib.sha256(small).hexdigest()}])
        old_limit = DLV.MAX_FILE_BYTES
        DLV.MAX_FILE_BYTES = 4
        try:
            manifest = self.collect(name)
        finally:
            DLV.MAX_FILE_BYTES = old_limit
        comp = manifest["completeness"]
        self.assertEqual(comp["status"], "complete", comp)
        self.assertTrue(comp["complete"], comp)
        self.assertEqual(comp["counts"].get("too_large"), 1, comp)
        self.assertEqual(comp["skipped_count"], 1, comp)
        self.assertEqual(manifest["skipped"][0]["kind"], "too_large")
        self.assertTrue(manifest["skipped"][0]["path"].endswith("big.txt"))
        readme = (DLV.delivery_dir(name) / "README.md").read_text(encoding="utf-8")
        self.assertIn("按策略未收集", readme)

    def test_vendor_and_tmp_artifacts_not_delivered(self) -> None:
        name = "vendor-skip"
        agg = self.quad(name)
        body = b"deliverable\n"
        (agg / "out.txt").write_bytes(body)
        for rel in ("scripts/render/vendor/py312/PIL/x.py",
                    "scripts/render/.tmp_build_1/enc.log", ".DS_Store"):
            p = agg / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(b"noise\n")
        rows = [{"path": "out.txt", "bytes": len(body),
                 "sha256": hashlib.sha256(body).hexdigest()}]
        for rel in ("scripts/render/vendor/py312/PIL/x.py",
                    "scripts/render/.tmp_build_1/enc.log"):
            p = agg / rel
            data = p.read_bytes()
            rows.append({"path": rel, "bytes": len(data),
                         "sha256": hashlib.sha256(data).hexdigest()})
        write_manifest(self.store, name, rows, declared=[
            "out.txt", "scripts/render/vendor", "scripts/render/.tmp_build_1"])
        manifest = self.collect(name)
        self.assertEqual(manifest["completeness"]["status"], "complete",
                         manifest["completeness"])
        self.assertEqual(manifest["completeness"]["file_count"], 1,
                         manifest["completeness"])
        dest = DLV.delivery_dir(name) / "files"
        copied = [p.relative_to(dest).as_posix()
                  for p in dest.rglob("*") if p.is_file()]
        self.assertEqual(copied, ["units/root/out.txt"])

    def test_manifest_with_explicit_missing_list_softens_stale_declared(self) -> None:
        name = "stale-declared"
        agg = self.quad(name)
        body = b"present\n"
        (agg / "a.txt").write_bytes(body)
        write_manifest(self.store, name, [{
            "path": "a.txt", "bytes": len(body),
            "sha256": hashlib.sha256(body).hexdigest()}],
            declared=["a.txt", "scripts/render/old_font.ttc"],
            missing=[])
        manifest = self.collect(name)
        comp = manifest["completeness"]
        self.assertEqual(comp["status"], "complete", comp)
        self.assertEqual(comp["counts"].get("stale_declared"), 1, comp)
        self.assertEqual(manifest["skipped"][0]["kind"], "stale_declared")

    def test_changed_files_not_treated_as_declared_missing(self) -> None:
        from agent_stack.flow import quad_aggregation_flow as QAF
        from agent_stack.flow import quad_runner as QR

        name = "changed-not-declared"
        agg = self.quad(name)
        ws = self.store.dir(name) / "workspace"
        (ws / "present.txt").write_text("present\n", encoding="utf-8")
        node = self.store.dir(name) / "nodes" / "root"
        (node / "phase3_aggregated").mkdir(parents=True, exist_ok=True)
        tasks = [{"id": "t1", "write_set": ["present.txt"]}]
        ctx = QR.QuadContext(topics=self.store, topic=name, root_id="root",
                             llm=None, session=None, checker=None)
        root = QuadStore(self.store, name).load("root")
        with patch.object(QR, "_load_task_runs", return_value={"tasks": {
                "t1": {"status": "completed",
                       "changed_files": ["present.txt", "gone_soft.txt"]}}}):
            QAF._collect_aggregation_manifest(ctx, root, tasks,
                                              node / "phase3_aggregated", ws)
        data = json.loads((node / "phase3_aggregated" / "manifest.json")
                          .read_text(encoding="utf-8"))
        self.assertEqual(data["declared"], ["present.txt"])
        self.assertEqual(data["missing"], [])
        paths = [x["path"] for x in data["files"]]
        self.assertIn("present.txt", paths)

    def test_project_layout_parallel_unit_folders_with_own_files(self) -> None:
        name = "layout-proj"
        agg = self.quad(name)
        body = b"root deliverable\n"
        (agg / "a.txt").write_bytes(body)
        write_manifest(self.store, name, [{
            "path": "a.txt", "bytes": len(body),
            "sha256": hashlib.sha256(body).hexdigest()}])
        qs = QuadStore(self.store, name)
        qs.create_children("root", [{
            "unit_id": "child1", "goal": "子目标",
            "constraints": {"child_contract": {
                "kind": "build", "deliverable": "b.txt",
                "acceptance": "ok", "interface": "", "independence": ""}}}])
        manifest = self.collect(name)
        self.assertEqual(manifest["completeness"]["status"], "complete",
                         manifest["completeness"])
        pdir = self.store.dir(name)
        root_unit = pdir / "units" / "root"
        child_unit = pdir / "units" / "child1"
        self.assertTrue((root_unit / "README.md").is_file())
        self.assertTrue((root_unit / "manifest.json").is_file())
        self.assertEqual((root_unit / "files" / "a.txt").read_bytes(), body)
        self.assertTrue((child_unit / "README.md").is_file())
        self.assertTrue((pdir / "PROJECT.md").is_file())
        # 布局决策：并行兄弟，不把子 Unit 文件夹塞进父 Unit 文件夹。
        self.assertFalse((root_unit / "child1").exists())
        tree = json.loads((pdir / "units" / "tree.json").read_text(encoding="utf-8"))
        self.assertEqual(tree["layout"], "parallel")
        by_id = {x["unit_id"]: x for x in tree["units"]}
        self.assertIn("root", by_id)
        self.assertIn("child1", by_id)
        self.assertEqual(by_id["child1"]["parent_id"], "root")
        self.assertIn("units/child1", by_id["child1"]["folder"])
        project_md = (pdir / "PROJECT.md").read_text(encoding="utf-8")
        self.assertIn("child1", project_md)
        self.assertIn("| v1 |", project_md)

    def test_improvement_tag_schedules_next_version_with_baseline(self) -> None:
        from agent_stack.flow import improvement as IMP

        name = "rsi-proj"
        agg = self.quad(name)
        body = b"v1\n"
        (agg / "a.txt").write_bytes(body)
        write_manifest(self.store, name, [{
            "path": "a.txt", "bytes": len(body),
            "sha256": hashlib.sha256(body).hexdigest()}])
        ws = self.store.dir(name) / "workspace"
        (ws / "src").mkdir(parents=True, exist_ok=True)
        (ws / "src" / "game.py").write_text("print('demo')\n", encoding="utf-8")
        self.collect(name)  # 生成 v1 交付包与 README
        data = IMP.configure_project(
            self.store, name, tags=["rsi"],
            target="从可玩 demo 逐渐提升到 AAA 成熟项目",
            max_iterations=2)
        self.assertTrue(data["enabled"])
        res = IMP.on_topic_finalized(self.store, name)
        self.assertTrue(res.get("scheduled"), res)
        v2 = res["topic"]
        self.assertEqual(v2, f"{name}-v2")
        self.assertTrue(self.store.exists(v2))
        link = json.loads((self.store.dir(v2) / "project-link.json")
                          .read_text(encoding="utf-8"))
        self.assertEqual(link["project"], name)
        self.assertEqual(link["iteration"], 2)
        self.assertIn("AAA", self.store.load(v2).goal)
        self.assertTrue((self.store.dir(v2) / "workspace" / "src" / "game.py").is_file())
        self.assertTrue((self.store.dir(v2) / "workspace" / "previous_delivery"
                         / "README.md").is_file())
        # 幂等：同一版重复收口不再派新版本；达到上限也不派
        again = IMP.on_topic_finalized(self.store, name)
        self.assertFalse(again.get("scheduled"))
        self.assertFalse(self.store.exists(f"{name}-v3"))
        self.store.set_phase(v2, TopicPhase.CLOSED.value,
                             terminal_outcome="succeeded")
        self.assertEqual(IMP.tick(self.store), [])
        self.assertFalse(self.store.exists(f"{name}-v3"))
        # 用户调高上限后可继续迭代
        IMP.configure_project(self.store, name, max_iterations=3)
        ticked = IMP.tick(self.store)
        self.assertTrue(ticked and ticked[0].get("scheduled"), ticked)
        self.assertTrue(self.store.exists(f"{name}-v3"))
        # 关闭标签后不再自动续版
        IMP.configure_project(self.store, name, enabled=False)
        self.assertFalse(IMP.load_project(self.store, name)["enabled"])

    def test_deliverable_samples_read_primary_text_and_metadata(self) -> None:
        from agent_stack.flow import deliverable_samples as DSL
        ws = self.store.dir("samples") / "workspace"
        ws.mkdir(parents=True)
        (ws / "README.md").write_text(
            "# 标题行\n\n**一句话**：SAMPLE-README-BODY 核心说明\n"
            + "正文" * 200 + "\n", encoding="utf-8")
        (ws / "promo.md").write_text(
            "# 文案\n\nSAMPLE-PROMO-BODY 发布说明\n", encoding="utf-8")
        (ws / "report.md").write_text(
            "INTERNAL-REPORT 不应进入摘录\n", encoding="utf-8")
        (ws / "evidence.json").write_text('{"secret": "no"}', encoding="utf-8")
        (ws / "main.mp4").write_bytes(b"video")
        (ws / "cover.png").write_bytes(b"image")
        (ws / "vendor").mkdir()
        (ws / "vendor" / "lib.md").write_text("VENDOR-NOISE", encoding="utf-8")
        outside = self.store.dir("samples") / "outside.md"
        outside.write_text("OUTSIDE-SECRET", encoding="utf-8")
        manifest = self.store.dir("samples") / "manifest.json"
        manifest.write_text(json.dumps({"files": [
            {"path": "README.md"}, {"path": "promo.md"},
            {"path": "report.md"}, {"path": "main.mp4"},
            {"path": "cover.png"}, {"path": "vendor/lib.md"},
            {"path": "../outside.md"}]}), encoding="utf-8")
        text = DSL.samples(ws, manifest_path=manifest, max_chars=800)
        self.assertTrue(text.startswith("## 主交付物正文摘录"), text[:80])
        self.assertLessEqual(len(text), 800)
        self.assertIn("SAMPLE-README-BODY", text)
        self.assertIn("SAMPLE-PROMO-BODY", text)
        self.assertIn("main.mp4", text)
        self.assertIn("cover.png", text)
        self.assertNotIn("INTERNAL-REPORT", text)
        self.assertNotIn("VENDOR-NOISE", text)
        self.assertNotIn("OUTSIDE-SECRET", text)
        self.assertNotIn("evidence.json", text)
        fallback = DSL.samples(ws, max_chars=500)
        self.assertIn("SAMPLE-README-BODY", fallback)

    def test_f1_material_includes_deliverable_excerpts(self) -> None:
        from agent_stack.contracts.unit import QuadUnit
        from agent_stack.flow import prompt_pack as PP
        from agent_stack.flow.quad_runner_final import _final_material
        ws = self.store.dir("f1-samples") / "workspace"
        ws.mkdir(parents=True)
        (ws / "README.md").write_text(
            "# 标题\n\nSAMPLE-F1-BODY 最终交付正文\n", encoding="utf-8")
        unit = QuadUnit(unit_id="root", topic_id="f1-samples",
                        parent_id=None, goal="目标", worktree=str(ws))
        material, _ev = _final_material(
            unit, human="", brief_block="任务书", scorecard_text="评分卡",
            final_verify_text="复验", report_text="报告", evidence_text="{}",
            units=[], PP=PP)
        self.assertIn("主交付物正文摘录", material)
        self.assertIn("SAMPLE-F1-BODY", material)

    def test_readme_is_summarized_for_large_file_lists(self) -> None:
        files = []
        for i in range(150):
            files.append({
                "path": f"files/units/u{i:02d}/scripts/deep/file_{i}.txt",
                "source": f"scripts/deep/file_{i}.txt",
                "bytes": 100 + i, "workstream": "unit:u"})
        files.append({"path": "files/units/u00/mte-intro-60s.mp4",
                      "source": "mte-intro-60s.mp4",
                      "bytes": 7_000_000, "workstream": "unit:u"})
        manifest = {
            "topic": "demo", "goal": "g", "closed_reason": "done",
            "closed_at": "now", "audit": {"verdict": "pass"},
            "files": files, "missing": [], "skipped": [],
            "completeness": {"status": "complete", "file_count": len(files)},
            "dir": "/tmp/demo", "collected_at": "now",
        }
        readme = DLV._render_readme(manifest)
        self.assertLess(len(readme), 20000)
        self.assertIn("产物总览", readme)
        self.assertIn("主要产物", readme)
        self.assertIn("mte-intro-60s.mp4", readme)
        self.assertIn("manifest.json", readme)
        self.assertNotIn("file_000.txt", readme)


def main() -> int:
    rc = legacy_main()
    if rc:
        return rc
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(DeliverySecurityTests)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    sys.exit(main())
