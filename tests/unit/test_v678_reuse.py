"""v6.78 成熟协议复用：OTel gen_ai 导出 + registry/probe 生产接线。"""
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from agent_stack.apps import discovery, otel_export  # noqa: E402


class OtelExportTests(unittest.TestCase):
    def test_attempt_span_gen_ai_shape_and_deterministic_ids(self):
        row = {"unit_id": "u1", "parent_id": "root", "gate": "E1",
               "model": "some-model", "model_family": "fam",
               "tokens_in": 120, "tokens_out": 45, "wall_s": 3.5,
               "verify_ok": True, "confidence": 0.9}
        a = otel_export.attempt_to_span(row, topic="t1", index=0)
        b = otel_export.attempt_to_span(row, topic="t1", index=0)
        self.assertEqual(a, b)  # 确定性：重复导出同 id
        self.assertEqual(len(a["trace_id"]), 32)
        self.assertEqual(len(a["span_id"]), 16)
        self.assertEqual(a["parent_span_id"],
                         otel_export.unit_span_id("t1", "root"))
        attrs = a["attributes"]
        self.assertEqual(attrs["gen_ai.operation.name"], "chat")
        self.assertEqual(attrs["gen_ai.request.model"], "some-model")
        self.assertEqual(attrs["gen_ai.usage.input_tokens"], 120)
        self.assertEqual(attrs["gen_ai.usage.output_tokens"], 45)
        self.assertEqual(a["status"]["code"], "OK")
        self.assertIsNone(a["start_time_unix_nano"])  # 无时间戳不伪造

    def test_failed_attempt_is_error_and_missing_tokens_absent(self):
        span = otel_export.attempt_to_span(
            {"unit_id": "u2", "gate": "C4", "verify_ok": False},
            topic="t1")
        self.assertEqual(span["status"]["code"], "ERROR")
        self.assertNotIn("gen_ai.usage.input_tokens", span["attributes"])
        self.assertEqual(span["attributes"]["gen_ai.operation.name"],
                         "invoke_agent")

    def test_jsonl_and_otlp_payload(self):
        spans = [otel_export.attempt_to_span(
            {"unit_id": "u1", "model": "m", "tokens_in": 1,
             "verify_ok": True}, topic="t")]
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "spans.jsonl"
            self.assertEqual(otel_export.export_jsonl(spans, out), 1)
            row = json.loads(out.read_text(encoding="utf-8").strip())
            self.assertEqual(row["trace_id"], spans[0]["trace_id"])
        payload = otel_export.otlp_payload(spans)
        otlp_span = payload["resourceSpans"][0]["scopeSpans"][0]["spans"][0]
        self.assertEqual(otlp_span["traceId"], spans[0]["trace_id"])
        keys = {kv["key"] for kv in otlp_span["attributes"]}
        self.assertIn("gen_ai.usage.input_tokens", keys)


class OtelTimeAndParentTests(unittest.TestCase):
    def test_attempt_span_real_times_and_stable_id(self):
        row = {"unit_id": "u1", "parent_id": "root", "gate": "E1",
               "model": "m", "wall_s": 3.5, "verify_ok": True,
               "attempt_id": "att-1",
               "ts_utc": "2026-12-21T10:00:10+00:00"}
        a = otel_export.attempt_to_span(row, topic="t", index=0)
        b = otel_export.attempt_to_span(row, topic="t", index=99)
        self.assertEqual(a["span_id"], b["span_id"])  # 身份派生不靠行号
        self.assertIsNotNone(a["start_time_unix_nano"])
        self.assertEqual(
            a["end_time_unix_nano"] - a["start_time_unix_nano"],
            3_500_000_000)
        payload = otel_export.otlp_payload([a])
        span = payload["resourceSpans"][0]["scopeSpans"][0]["spans"][0]
        self.assertEqual(span["startTimeUnixNano"],
                         str(a["start_time_unix_nano"]))
        self.assertEqual(span["endTimeUnixNano"],
                         str(a["end_time_unix_nano"]))
        self.assertEqual(span["parentSpanId"], a["parent_span_id"])

    def test_spans_from_topic_parent_not_dangling(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "attempts.jsonl").write_text(json.dumps({
                "unit_id": "u1", "parent_id": "root", "gate": "E1",
                "attempt_id": "att-1", "wall_s": 1.0, "verify_ok": True,
                "ts_utc": "2026-12-21T10:00:10+00:00"}) + "\n",
                encoding="utf-8")
            events = root / "units" / "u1"
            events.mkdir(parents=True)
            (events / "events.jsonl").write_text(json.dumps(
                {"event": "unit.step", "ts": "2026-12-21 10:00:09"}) + "\n",
                encoding="utf-8")
            spans = otel_export.spans_from_topic(root, topic="t")
            ids = {sp["span_id"] for sp in spans}
            for sp in spans:
                if sp["parent_span_id"]:
                    self.assertIn(sp["parent_span_id"], ids)  # 不悬空
            unit = [sp for sp in spans
                    if sp["attributes"].get("agent_stack.unit_container")
                    and sp["attributes"]["agent_stack.unit_id"] == "u1"]
            self.assertEqual(len(unit), 1)
            self.assertIsNotNone(unit[0]["start_time_unix_nano"])


class DiscoveryWiringTests(unittest.TestCase):
    def test_report_discovers_agents_and_probes_gateways(self):
        def fake_which(cmd):
            return f"/usr/bin/{cmd}" if cmd in ("claude", "codex") else None

        def fake_opener(req, timeout=None):
            body = json.dumps({"data": [{"id": "m1"}, {"id": "m2"}]})
            return io.BytesIO(body.encode())

        rep = discovery.report(which=fake_which, opener=fake_opener)
        self.assertEqual([a["name"] for a in rep["agents"]],
                         ["claude", "codex"])
        self.assertEqual([g["gateway"] for g in rep["gateways"]],
                         ["magpie", "litellm"])
        self.assertTrue(all(g["ok"] for g in rep["gateways"]))
        self.assertEqual(rep["gateways"][0]["models"], ["m1", "m2"])
        text = discovery.render(rep)
        self.assertIn("claude", text)
        self.assertIn("magpie", text)

    def test_gateway_down_is_reported_not_raised(self):
        def dead_opener(req, timeout=None):
            raise OSError("connection refused")
        rep = discovery.report(which=lambda c: None, opener=dead_opener)
        self.assertEqual(rep["agents"], [])
        self.assertTrue(all(not g["ok"] for g in rep["gateways"]))
        self.assertIn("未响应", discovery.render(rep))

    def test_agents_command_wired_in_bin(self):
        # Python CLI 收敛第一批后，`agents` 在 stack_cli 内调用 discovery，
        # bin/agent-stack 仅保留 `-m agent_stack.apps.stack_cli agents` 薄壳。
        root = Path(__file__).resolve().parents[2]
        bin_text = (root / "bin" / "agent-stack").read_text(encoding="utf-8")
        cli_text = (root / "src" / "agent_stack" / "apps" / "stack_cli.py").read_text(
            encoding="utf-8")
        self.assertIn("agent_stack.apps.stack_cli agents", bin_text)
        self.assertIn("agent_stack.apps.discovery", cli_text)


if __name__ == "__main__":
    unittest.main()
