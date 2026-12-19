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
        root = Path(__file__).resolve().parents[2]
        text = (root / "bin" / "agent-stack").read_text(encoding="utf-8")
        self.assertIn("agent_stack.apps.discovery", text)


if __name__ == "__main__":
    unittest.main()
