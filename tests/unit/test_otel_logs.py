#!/usr/bin/env python3
"""OTel logs 导出面测试：本地 fake HTTP、真实账本时间、trace 关联与失败语义。"""
from __future__ import annotations

import io
import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.apps import otel_export, otel_logs, otel_pipeline  # noqa: E402


class FakeCollector:
    def __init__(self, statuses=(200,), response=b"{}"):
        self.requests = []
        self.statuses = list(statuses)
        self.response = response
        collector = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length)
                try:
                    payload = json.loads(raw.decode("utf-8"))
                except json.JSONDecodeError:
                    payload = None
                collector.requests.append({
                    "path": self.path,
                    "headers": dict(self.headers),
                    "payload": payload,
                    "raw": raw,
                })
                status = collector.statuses.pop(0) if collector.statuses else 200
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length",
                                str(len(collector.response)))
                self.end_headers()
                self.wfile.write(collector.response)

            def log_message(self, *args):  # noqa: D401
                return

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(
            target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_address[1]}"

    def stop(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)


def write_topic(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / "units" / "u1").mkdir(parents=True)
    (root / "transcripts").mkdir(parents=True)
    (root / "attempts.jsonl").write_text("\n".join([
        json.dumps({
            "attempt_id": "a1",
            "unit_id": "u1",
            "ts_utc": "2026-12-30T10:00:00Z",
            "started_ts_utc": "2026-12-30T09:59:50Z",
            "wall_s": 10,
            "model": "test-model",
            "verdict": "fail",
            "tokens_in": 12,
            "tokens_out": 34,
        }),
        json.dumps({
            "attempt_id": "a2",
            "unit_id": "u1",
            "ts_utc": "2026-12-30T10:01:00Z",
            "wall_s": 1,
            "model": "test-model",
            "verdict": "pass",
        }),
    ]) + "\n", encoding="utf-8")
    (root / "units" / "u1" / "events.jsonl").write_text(json.dumps({
        "event": "unit.failed",
        "event_id": "e1",
        "ts_utc": "2026-12-30T10:00:01Z",
        "unit_id": "u1",
        "verdict": "fail",
    }) + "\n", encoding="utf-8")
    (root / "transcripts" / "inspect.jsonl").write_text(json.dumps({
        "event": "artifact.inspect",
        "action": "inspect",
        "result": "ok",
        "unit_id": "u1",
        "attempt_id": "a1",
        "at": "2026-12-30T10:00:02Z",
        "path": "artifacts/report.md",
        "detail": "should not be exported",
    }) + "\n", encoding="utf-8")
    (root / "transcripts" / "human.jsonl").write_text(json.dumps({
        "action": "human_approve",
        "result": "denied",
        "unit_id": "u1",
        "at": "2026-12-30T10:00:03Z",
        "target": "topic/u1",
        "reason": "secret-ish free text",
    }) + "\n", encoding="utf-8")


class OtelLogsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="mte-otel-logs-"))
        self.topic = self.tmp / "topic-alpha"
        write_topic(self.topic)
        self.calls = self.tmp / "calls.jsonl"
        self.calls.write_text("\n".join([
            json.dumps({
                "ts": 1798624800,  # 2026-12-30T10:00:00Z 附近的真实秒时间
                "attempt_id": "a1",
                "model": "test-model",
                "prov": "test-provider",
                "agent": "executor",
                "kind": "chat",
                "ok": False,
                "err": "HTTP 500 internal error",
                "ms": 1234,
                "in_tok": 10,
                "out_tok": 20,
            }),
            json.dumps({
                "ts": "2026-12-30T10:01:00Z",
                "attempt_id": "missing-attempt",
                "model": "test-model",
                "ok": True,
                "local": 1,
            }),
        ]) + "\n", encoding="utf-8")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _records(self, **kwargs):
        return otel_logs.logs_from_topic(
            self.topic, topic="topic-alpha", calls_paths=[self.calls],
            **kwargs)

    def test_payload_shape_trace_timestamp_and_attributes(self):
        records = self._records()
        self.assertTrue(records)
        payload = otel_logs.otlp_logs_payload(records)
        resource_logs = payload["resourceLogs"]
        self.assertEqual(len(resource_logs), 1)
        resource = resource_logs[0]["resource"]["attributes"]
        self.assertIn({"key": "service.name",
                       "value": {"stringValue": "agent-stack"}}, resource)
        scope = resource_logs[0]["scopeLogs"][0]["scope"]
        self.assertEqual(scope["name"], "agent_stack.otel_logs")
        self.assertEqual(scope["version"], "1.0")
        self.assertEqual(
            len(resource_logs[0]["scopeLogs"][0]["logRecords"]), len(records))

        by_body = {}
        for record in records:
            body = record["body"]["stringValue"]
            by_body.setdefault(body, record)

        attempt = next(r for r in records
                       if r["attributes"] and any(
                           a["key"] == "agent_stack.attempt_id"
                           and a["value"].get("stringValue") == "a1"
                           for a in r["attributes"]))
        expected_span = otel_export.attempt_to_span(
            {"attempt_id": "a1", "unit_id": "u1",
             "ts_utc": "2026-12-30T10:00:00Z", "verdict": "fail"},
            topic="topic-alpha")
        self.assertEqual(attempt["traceId"], expected_span["trace_id"])
        self.assertEqual(attempt["spanId"], expected_span["span_id"])
        self.assertEqual(attempt["severityNumber"], 17)
        self.assertEqual(attempt["severityText"], "ERROR")
        self.assertEqual(
            int(attempt["timeUnixNano"]),
            otel_export._parse_ts_ns("2026-12-30T10:00:00Z"))
        attr_map = {a["key"]: a["value"] for a in attempt["attributes"]}
        self.assertEqual(attr_map["agent_stack.unit_id"]["stringValue"], "u1")
        self.assertEqual(
            attr_map["gen_ai.request.model"]["stringValue"], "test-model")

        call = next(r for r in records
                    if "llm chat" in r["body"]["stringValue"]
                    and "failed" in r["body"]["stringValue"])
        self.assertEqual(call["traceId"], expected_span["trace_id"])
        self.assertEqual(call["spanId"], expected_span["span_id"])
        self.assertEqual(call["severityNumber"], 17)
        call_attrs = {a["key"]: a["value"] for a in call["attributes"]}
        self.assertEqual(call_attrs["gen_ai.usage.input_tokens"]["intValue"],
                         "10")
        self.assertEqual(call_attrs["agent_stack.duration_ms"]["intValue"],
                         "1234")
        self.assertNotIn("HTTP 500 internal error", json.dumps(call))
        self.assertEqual(
            call_attrs["agent_stack.error_class"]["stringValue"], "HTTP")

        unmatched = next(r for r in records
                         if "llm chat" in r["body"]["stringValue"]
                         and "blocked" in r["body"]["stringValue"])
        self.assertNotIn("traceId", unmatched)
        self.assertNotIn("spanId", unmatched)
        self.assertEqual(unmatched["severityNumber"], 13)

        audit = next(r for r in records
                     if r["body"]["stringValue"].startswith(
                         "artifact.inspect"))
        self.assertEqual(audit["traceId"], expected_span["trace_id"])
        self.assertEqual(audit["spanId"], expected_span["span_id"])
        audit_attrs = {a["key"]: a["value"] for a in audit["attributes"]}
        self.assertEqual(audit_attrs["agent_stack.audit.path"][
                             "stringValue"], "artifacts/report.md")
        self.assertNotIn("should not be exported", json.dumps(audit))

        denied = next(r for r in records
                      if r["body"]["stringValue"].startswith(
                          "audit.human_approve"))
        self.assertEqual(denied["severityNumber"], 13)
        self.assertEqual(denied["traceId"], expected_span["trace_id"])
        self.assertEqual(
            denied["spanId"],
            otel_export.unit_span_id("topic-alpha", "u1"))
        self.assertNotIn("reason", json.dumps(denied))

    def test_missing_time_and_uncorrelated_ids_are_omitted_not_faked(self):
        rows = [{
            "event": "local.only",
            "unit_id": "u9",
            "result": "ok",
        }]
        records = otel_logs.logs_from_audit_rows(
            rows, topic="topic-alpha", source_file="audit.jsonl",
            topic_scoped=True)
        self.assertEqual(len(records), 1)
        record = records[0]
        self.assertNotIn("timeUnixNano", record)
        self.assertNotIn("observedTimeUnixNano", record)
        self.assertEqual(record["traceId"],
                         otel_export.trace_id("topic-alpha"))
        self.assertNotIn("spanId", record)

        no_topic = otel_logs.logs_from_call_rows([{
            "ts": 1798624800, "model": "m", "ok": True}])
        self.assertNotIn("traceId", no_topic[0])
        self.assertNotIn("spanId", no_topic[0])

        global_audit = otel_logs.logs_from_audit_rows(
            [{"action": "audit", "result": "ok"}],
            topic="topic-alpha", source_file="global-audit.jsonl")
        self.assertNotIn("traceId", global_audit[0])
        self.assertNotIn("spanId", global_audit[0])

    def test_headers_timeout_ack_and_retry_recovery(self):
        collector = FakeCollector(statuses=[503, 200], response=b"{}")
        try:
            sender = otel_logs.OtelLogs(
                endpoint=collector.url,
                headers={"Authorization": "Bearer secret-token",
                         "X-Test": "ok"},
                timeout_s=2, max_retries=2, backoff_s=0,
                sleep=lambda _s: None)
            result = sender.export([{"body": {"stringValue": "hello"}}])
            self.assertEqual(result.status, "sent")
            self.assertEqual(result.attempts, 2)
            self.assertEqual(result.http_status, 200)
            self.assertEqual(len(collector.requests), 2)
            first = collector.requests[0]
            self.assertEqual(first["path"], "/v1/logs")
            self.assertEqual(first["headers"]["Authorization"],
                             "Bearer secret-token")
            self.assertEqual(first["headers"]["X-Test"], "ok")
            self.assertEqual(first["headers"]["Content-Type"],
                             "application/json")
            payload = first["payload"]
            self.assertIn("resourceLogs", payload)
        finally:
            collector.stop()

    def test_non_2xx_and_connection_failure_do_not_report_sent(self):
        collector = FakeCollector(statuses=[400], response=b"bad")
        try:
            sender = otel_logs.OtelLogs(
                endpoint=collector.url, max_retries=0, backoff_s=0,
                sleep=lambda _s: None)
            result = sender.export([{"body": {"stringValue": "x"}}])
            self.assertEqual(result.status, "failed")
            self.assertEqual(result.attempts, 1)
            self.assertEqual(result.http_status, 400)
            self.assertIn("HTTP 400", result.error)
            self.assertEqual(len(collector.requests), 1)
        finally:
            collector.stop()

        dead = otel_logs.OtelLogs(
            endpoint="http://127.0.0.1:1/v1/logs",
            timeout_s=0.2, max_retries=0, backoff_s=0)
        result = dead.export([{"body": {"stringValue": "x"}}])
        self.assertEqual(result.status, "failed")
        self.assertEqual(result.attempts, 1)
        self.assertIsNone(result.http_status)

    def test_partial_success_is_failure(self):
        collector = FakeCollector(
            statuses=[200],
            response=json.dumps({
                "partialSuccess": {
                    "rejectedLogRecords": 2,
                    "errorMessage": "bad attribute"}}).encode())
        try:
            sender = otel_logs.OtelLogs(
                endpoint=collector.url, max_retries=0, backoff_s=0)
            result = sender.export([{"body": {"stringValue": "x"}}])
            self.assertEqual(result.status, "failed")
            self.assertIn("partialSuccess", result.error)
        finally:
            collector.stop()

    def test_disabled_empty_and_invalid_config_never_send(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            for key in list(os.environ):
                if key.startswith(("AGENT_STACK_OTEL",
                                   "OTEL_EXPORTER_OTLP")):
                    del os.environ[key]
            sender = otel_logs.OtelLogs()
            self.assertFalse(sender.enabled)
            self.assertEqual(sender.endpoint, "")
            result = sender.export([{"body": {"stringValue": "x"}}])
            self.assertEqual(result.status, "skipped")
            self.assertEqual(result.reason, "no_endpoint")

            collector = FakeCollector()
            try:
                enabled = otel_logs.OtelLogs(endpoint=collector.url)
                empty = enabled.export([])
                self.assertEqual(empty.status, "skipped")
                self.assertEqual(empty.reason, "empty_queue")
                self.assertEqual(collector.requests, [])
            finally:
                collector.stop()

            bad = otel_logs.OtelLogs(endpoint="not-a-url")
            self.assertFalse(bad.enabled)
            bad_result = bad.export([{"body": {"stringValue": "x"}}])
            self.assertEqual(bad_result.status, "failed")
            self.assertEqual(bad_result.reason, "config_invalid")
            self.assertEqual(bad_result.attempts, 0)

            timeout_bad = otel_logs.OtelLogs(
                endpoint="http://127.0.0.1:1", timeout_s=0)
            self.assertFalse(timeout_bad.enabled)
            self.assertEqual(timeout_bad.config_error,
                             "timeout_s 必须是正数")

    def test_env_headers_and_standard_logs_endpoint(self):
        env = {
            "AGENT_STACK_OTEL_LOGS_ENDPOINT": "http://env-host:4318",
            "AGENT_STACK_OTEL_LOGS_HEADERS": "X-Log=one, Authorization=Bearer env",
            "AGENT_STACK_OTEL_HEADERS": "X-Generic=two",
            "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT": "http://standard:4318/v1/logs",
            "OTEL_EXPORTER_OTLP_HEADERS": "X-Standard=three",
        }
        with mock.patch.dict(os.environ, env, clear=False):
            sender = otel_logs.OtelLogs()
            self.assertEqual(sender.endpoint,
                             "http://env-host:4318/v1/logs")
            self.assertEqual(sender.headers["X-Log"], "one")
            self.assertEqual(sender.headers["Authorization"],
                             "Bearer env")
            self.assertNotIn("X-Generic", sender.headers)

        with mock.patch.dict(os.environ, {
                "OTEL_EXPORTER_OTLP_ENDPOINT": "http://generic:4318"},
                clear=False):
            sender = otel_logs.OtelLogs()
            self.assertEqual(sender.endpoint,
                             "http://generic:4318/v1/logs")

    def test_cli_dry_run_and_skip(self):
        stdout = io.StringIO()
        with mock.patch("sys.stdout", stdout):
            code = otel_logs.main([
                str(self.topic), "--topic", "topic-alpha",
                "--calls-jsonl", str(self.calls), "--dry-run"])
        self.assertEqual(code, 0)
        payload = json.loads(stdout.getvalue())
        self.assertTrue(payload["resourceLogs"][0]["scopeLogs"][0]
                        ["logRecords"])

        stdout = io.StringIO()
        with mock.patch.dict(os.environ, {}, clear=False), \
                mock.patch("sys.stdout", stdout):
            for key in list(os.environ):
                if key.startswith(("AGENT_STACK_OTEL",
                                   "OTEL_EXPORTER_OTLP")):
                    del os.environ[key]
            code = otel_logs.main([str(self.topic)])
        self.assertEqual(code, 0)
        result = json.loads(stdout.getvalue())
        self.assertEqual(result["status"], "skipped")
        self.assertEqual(result["reason"], "no_endpoint")

    def test_invalid_log_endpoint_is_visible_in_close_hook(self):
        store = SimpleNamespace(
            dir=lambda topic: self.topic,
            load=lambda topic: SimpleNamespace(
                phase="completed", terminal_outcome="succeeded",
                epoch="e-invalid", closed_reason="done"))
        sender = otel_logs.OtelLogs(endpoint="not-a-url")
        result = otel_pipeline.export_topic_on_close(
            store, "topic-alpha", pipeline=otel_pipeline.OtelPipeline(),
            metrics=otel_metrics_disabled(), logs=sender,
            calls_path=self.calls)
        self.assertEqual(result["logs"], "failed")
        self.assertEqual(result["logs_error"], sender.config_error)
        self.assertFalse(
            (self.topic / otel_pipeline.EXPORT_MARKER).exists())

    def test_close_hook_sends_once_marker_and_retries_after_failure(self):
        collector = FakeCollector(statuses=[500, 200], response=b"{}")
        store = SimpleNamespace(
            dir=lambda topic: self.topic,
            load=lambda topic: SimpleNamespace(
                phase="completed", terminal_outcome="succeeded",
                epoch="e1", closed_reason="done"))
        try:
            logs_sender = otel_logs.OtelLogs(
                endpoint=collector.url, max_retries=0, backoff_s=0,
                sleep=lambda _s: None)
            first = otel_pipeline.export_topic_on_close(
                store, "topic-alpha", pipeline=otel_pipeline.OtelPipeline(),
                metrics=otel_metrics_disabled(), logs=logs_sender,
                calls_path=self.calls)
            self.assertEqual(first["logs"], "failed")
            self.assertGreater(first["logs_records"], 0)
            self.assertEqual(len(collector.requests), 1)
            marker = self.topic / otel_pipeline.EXPORT_MARKER
            self.assertFalse(marker.exists())

            second = otel_pipeline.export_topic_on_close(
                store, "topic-alpha", pipeline=otel_pipeline.OtelPipeline(),
                metrics=otel_metrics_disabled(), logs=logs_sender,
                calls_path=self.calls)
            self.assertEqual(second["logs"], "sent")
            self.assertEqual(len(collector.requests), 2)
            marker_data = json.loads(marker.read_text(encoding="utf-8"))
            self.assertEqual(marker_data["logs_status"], "sent")
            self.assertGreater(marker_data["logs_records"], 0)

            third = otel_pipeline.export_topic_on_close(
                store, "topic-alpha", pipeline=otel_pipeline.OtelPipeline(),
                metrics=otel_metrics_disabled(), logs=logs_sender,
                calls_path=self.calls)
            self.assertEqual(third["logs"], "skipped")
            self.assertEqual(third["reason"], "already_exported")
            self.assertEqual(len(collector.requests), 2)
        finally:
            collector.stop()


def otel_metrics_disabled():
    from agent_stack.apps import otel_metrics
    return otel_metrics.OtelMetrics(endpoint="")


if __name__ == "__main__":
    unittest.main(verbosity=2)
