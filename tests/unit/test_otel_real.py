#!/usr/bin/env python3
"""真 OTel collector 联调（默认跳过，`AGENT_STACK_TEST_REAL_OTEL=1`）。

真实证明线批次2（2026-12-30）：此前 OTel 只经假 SDK 注入。
本测试用真 opentelemetry-sdk + OTLP/HTTP exporter 打真
otelcol-contrib（file exporter 落盘），验证：
  · traces 真到达且账本 trace/span/parent id、start/end 时间保真；
  · metrics 真到达（unit.completed / guardrail.hits）；
  · collector 宕机时 flush 判 failed 不假报 sent（修复前
    BatchSpanProcessor 吞 exporter 失败、force_flush 返回
    True，会假报 sent 并写 marker 永不重发）；
  · collector 恢复后重发成功。

logs 面不依赖 opentelemetry-sdk：它由纯 stdlib 的
``otel_logs.OtelLogs`` 直接发 OTLP/HTTP JSON。独立用例验证真实
otelcol file exporter 落盘、resource/scope/logRecord 字段与账本
时间/trace/span 关联；collector 非 2xx 或宕机时关闭 hook 判失败且
不写成功 marker。

前置：traces/metrics 用例还要求当前 python 装了 .[otel]；logs
用例只要求 otelcol-contrib 二进制在 PATH 或
AGENT_STACK_OTELCOL_BIN 指向它。缺条件 skip 并说明。
"""
from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.apps import otel_export as E          # noqa: E402
from agent_stack.apps import otel_logs as L           # noqa: E402
from agent_stack.apps import otel_metrics as M       # noqa: E402
from agent_stack.apps import otel_pipeline as P      # noqa: E402

_ENV_FLAG = "AGENT_STACK_TEST_REAL_OTEL"
_BASE_NS = 1767225600_000_000_000


def _collector_bin() -> str:
    raw = os.environ.get("AGENT_STACK_OTELCOL_BIN", "").strip()
    if raw and os.path.isfile(raw) and os.access(raw, os.X_OK):
        return raw
    return shutil.which("otelcol-contrib") or ""


def _free_port() -> int:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


def _spans() -> list[dict]:
    return [
        {"name": "unit root", "trace_id": "aa" * 16,
         "span_id": "11" * 8, "parent_span_id": None,
         "start_time_unix_nano": _BASE_NS,
         "end_time_unix_nano": _BASE_NS + 5_000_000_000,
         "status": {"code": "OK"},
         "attributes": {"agent_stack.unit_id": "root"}, "events": []},
        {"name": "generation E1", "trace_id": "aa" * 16,
         "span_id": "22" * 8, "parent_span_id": "11" * 8,
         "start_time_unix_nano": _BASE_NS + 1_000_000_000,
         "end_time_unix_nano": _BASE_NS + 3_000_000_000,
         "status": {"code": "ERROR", "message": "reject"},
         "attributes": {"gen_ai.request.model": "m1"},
         "events": [{"name": "checker",
                     "ts_unix_nano": _BASE_NS + 2_000_000_000}]},
    ]


_LOG_TOPIC_TS = "2026-12-30T10:00:00Z"
_LOG_AUDIT_TS = "2026-12-30T10:00:02Z"
_LOG_CALL_TS = 1798624800


def _write_log_topic(root: Path, calls_path: Path) -> None:
    """写最小真实账本：attempt/unit event/audit/calls 都有时间字段。"""
    root.mkdir(parents=True, exist_ok=True)
    (root / "units" / "u1").mkdir(parents=True, exist_ok=True)
    (root / "transcripts").mkdir(parents=True, exist_ok=True)
    (root / "attempts.jsonl").write_text(json.dumps({
        "attempt_id": "a1",
        "unit_id": "u1",
        "ts_utc": _LOG_TOPIC_TS,
        "started_ts_utc": "2026-12-30T09:59:50Z",
        "wall_s": 10,
        "model": "test-model",
        "verdict": "fail",
        "tokens_in": 12,
        "tokens_out": 34,
    }) + "\n", encoding="utf-8")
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
        "at": _LOG_AUDIT_TS,
        "path": "artifacts/report.md",
    }) + "\n", encoding="utf-8")
    calls_path.write_text("\n".join([
        json.dumps({
            "ts": _LOG_CALL_TS,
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
            "ts": _LOG_CALL_TS + 60,
            "attempt_id": "missing-attempt",
            "model": "test-model",
            "ok": True,
            "local": 1,
        }),
    ]) + "\n", encoding="utf-8")


def _record_attr_map(record: dict) -> dict:
    return {
        attr.get("key"): attr.get("value", {})
        for attr in record.get("attributes", [])
        if isinstance(attr, dict)
    }


def _log_body(record: dict) -> str:
    body = record.get("body")
    return body.get("stringValue", "") if isinstance(body, dict) else ""


def _log_entries(out: Path) -> list[tuple[dict, dict, dict]]:
    if not out.is_file():
        return []
    entries = []
    for line in out.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            payload = json.loads(line)
        except json.JSONDecodeError:
            # file exporter 可能正好在轮询时写半行；下一轮再解析。
            continue
        for resource_log in payload.get("resourceLogs", []):
            resource = resource_log.get("resource") or {}
            for scope_log in resource_log.get("scopeLogs", []):
                scope = scope_log.get("scope") or {}
                for record in scope_log.get("logRecords", []):
                    entries.append((resource, scope, record))
    return entries


def _wait_for_log_entry(out: Path, predicate, timeout_s: float = 20.0):
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        for resource, scope, record in _log_entries(out):
            if predicate(record):
                return resource, scope, record
        time.sleep(0.25)
    actual = out.read_text(encoding="utf-8") if out.is_file() else "<missing>"
    raise AssertionError(
        f"timeout waiting for real collector log record in {out}: "
        f"{actual[:2000]}")


@unittest.skipUnless(
    os.environ.get(_ENV_FLAG) == "1" and _collector_bin()
    and P.sdk_available(),
    "真 OTel 联调默认跳过（设 AGENT_STACK_TEST_REAL_OTEL=1、装 .[otel]、"
    "且有 otelcol-contrib）")
class RealOtelCollectorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="otel-real-test-"))
        cls.out = cls.tmp / "out.json"
        cls.port = _free_port()
        config = cls.tmp / "config.yaml"
        config.write_text(
            "receivers:\n  otlp:\n    protocols:\n      http:\n"
            f"        endpoint: 127.0.0.1:{cls.port}\n"
            "exporters:\n  file:\n"
            f"    path: {cls.out}\n    append: true\n"
            "service:\n  pipelines:\n"
            "    traces: {receivers: [otlp], exporters: [file]}\n"
            "    metrics: {receivers: [otlp], exporters: [file]}\n",
            encoding="utf-8")
        cls.config = config
        cls.proc = None
        cls._start_collector()

    @classmethod
    def _start_collector(cls):
        cls.proc = subprocess.Popen(
            [_collector_bin(), "--config", str(cls.config)],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        deadline = time.time() + 30
        while time.time() < deadline:
            try:
                with socket.create_connection(
                        ("127.0.0.1", cls.port), timeout=1):
                    return
            except OSError:
                time.sleep(0.2)
        raise unittest.SkipTest("otelcol-contrib 30s 内未就绪")

    @classmethod
    def _stop_collector(cls):
        if cls.proc is not None:
            cls.proc.terminate()
            try:
                cls.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                cls.proc.kill()
            cls.proc = None

    @classmethod
    def tearDownClass(cls):
        cls._stop_collector()

    def _payloads(self) -> list[dict]:
        if not self.out.is_file():
            return []
        return [json.loads(line) for line in
                self.out.read_text(encoding="utf-8").splitlines()
                if line.strip()]

    def test_traces_metrics_fidelity_and_down_recovery(self):
        pipe = P.OtelPipeline(
            endpoint=f"http://127.0.0.1:{self.port}/v1/traces",
            service="mte-live-proof", timeout_s=5,
            headers={"x-live-proof": "1"})
        pipe.enqueue(_spans())
        result = pipe.flush()
        self.assertEqual(result.status, "sent", result)
        pipe.shutdown()

        met = M.OtelMetrics(
            endpoint=f"http://127.0.0.1:{self.port}/v1/metrics",
            service="mte-live-proof", timeout_s=5)
        met.record_unit_completed("completed", duration_s=2.5)
        met.record_guardrail_hit("secret_leak", tripwire=True)
        mresult = met.flush()
        self.assertEqual(mresult.status, "sent", mresult)
        met.shutdown()
        time.sleep(0.5)

        spans = []
        metric_names = set()
        for payload in self._payloads():
            for rs in payload.get("resourceSpans", []):
                for ss in rs.get("scopeSpans", []):
                    spans.extend(ss.get("spans", []))
            for rm in payload.get("resourceMetrics", []):
                for sm in rm.get("scopeMetrics", []):
                    metric_names.update(
                        m["name"] for m in sm.get("metrics", []))
        by_id = {s["spanId"]: s for s in spans}
        self.assertIn("1111111111111111", by_id)
        child = by_id["2222222222222222"]
        self.assertEqual(child["traceId"], "aa" * 16)
        self.assertEqual(child["parentSpanId"], "1111111111111111")
        self.assertEqual(int(child["startTimeUnixNano"]),
                         _BASE_NS + 1_000_000_000)
        self.assertEqual(int(child["endTimeUnixNano"]),
                         _BASE_NS + 3_000_000_000)
        self.assertIn("agent_stack.unit.completed", metric_names)
        self.assertIn("agent_stack.guardrail.hits", metric_names)

        # collector 宕机：必须判 failed，不假报 sent
        self._stop_collector()
        down = P.OtelPipeline(
            endpoint=f"http://127.0.0.1:{self.port}/v1/traces",
            timeout_s=3, max_retries=0, backoff_s=0)
        down.enqueue(_spans()[:1])
        dresult = down.flush()
        self.assertEqual(dresult.status, "failed", dresult)
        down.shutdown()

        # 恢复后重发成功
        self._start_collector()
        again = P.OtelPipeline(
            endpoint=f"http://127.0.0.1:{self.port}/v1/traces",
            timeout_s=5)
        again.enqueue(_spans()[:1])
        self.assertEqual(again.flush().status, "sent")
        again.shutdown()


@unittest.skipUnless(
    os.environ.get(_ENV_FLAG) == "1" and _collector_bin(),
    "真 OTel logs 联调默认跳过（设 AGENT_STACK_TEST_REAL_OTEL=1 且有 "
    "otelcol-contrib；logs 面本身不需要 opentelemetry-sdk）")
class RealOtelLogsCollectorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="otel-real-logs-test-"))
        cls.out = cls.tmp / "logs.json"
        cls.port = _free_port()
        cls.collector_log = cls.tmp / "otelcol.log"
        cls._log_fh = None
        config = cls.tmp / "config.yaml"
        config.write_text(
            "receivers:\n  otlp:\n    protocols:\n      http:\n"
            f"        endpoint: 127.0.0.1:{cls.port}\n"
            "exporters:\n  file:\n"
            f"    path: {cls.out}\n    append: true\n"
            "service:\n  pipelines:\n"
            "    logs: {receivers: [otlp], exporters: [file]}\n",
            encoding="utf-8")
        cls.config = config
        cls.proc = None
        cls._start_collector()

    @classmethod
    def _start_collector(cls):
        cls._log_fh = cls.collector_log.open("wb")
        cls.proc = subprocess.Popen(
            [_collector_bin(), "--config", str(cls.config)],
            stdout=cls._log_fh, stderr=subprocess.STDOUT)
        deadline = time.time() + 30
        while time.time() < deadline:
            if cls.proc.poll() is not None:
                cls._log_fh.flush()
                detail = cls.collector_log.read_text(
                    encoding="utf-8", errors="replace")[-2000:]
                raise unittest.SkipTest(
                    f"otelcol-contrib 提前退出：{detail}")
            try:
                with socket.create_connection(
                        ("127.0.0.1", cls.port), timeout=1):
                    return
            except OSError:
                time.sleep(0.2)
        raise unittest.SkipTest("otelcol-contrib 30s 内未就绪")

    @classmethod
    def _stop_collector(cls):
        if cls.proc is not None:
            cls.proc.terminate()
            try:
                cls.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                cls.proc.kill()
            cls.proc = None
        if cls._log_fh is not None:
            cls._log_fh.close()
            cls._log_fh = None

    @classmethod
    def tearDownClass(cls):
        cls._stop_collector()

    def _clean_otel_env(self):
        return {
            key: value for key, value in os.environ.items()
            if not key.startswith(("AGENT_STACK_OTEL",
                                   "OTEL_EXPORTER_OTLP"))
        }

    def test_logs_reach_file_exporter_and_failed_close_does_not_marker(self):
        topic = self.tmp / "topic-real-logs"
        calls_path = self.tmp / "calls.jsonl"
        _write_log_topic(topic, calls_path)
        records = L.logs_from_topic(
            topic, topic=topic.name, calls_paths=[calls_path])
        self.assertTrue(records)

        expected_span = E.attempt_to_span({
            "attempt_id": "a1",
            "unit_id": "u1",
            "ts_utc": _LOG_TOPIC_TS,
            "started_ts_utc": "2026-12-30T09:59:50Z",
            "wall_s": 10,
            "model": "test-model",
            "verdict": "fail",
            "tokens_in": 12,
            "tokens_out": 34,
        }, topic=topic.name)

        endpoint = f"http://127.0.0.1:{self.port}/v1/logs"
        sender = L.OtelLogs(
            endpoint=endpoint, service="mte-real-logs",
            timeout_s=5, max_retries=0, backoff_s=0,
            sleep=lambda _seconds: None)
        result = sender.export(records)
        self.assertEqual(result.status, "sent", result)
        self.assertEqual(result.http_status, 200)

        resource, scope, call = _wait_for_log_entry(
            self.out,
            lambda record: "llm chat test-model failed" in _log_body(record))
        self.assertEqual(
            {attr["key"]: attr["value"] for attr in resource["attributes"]}
            ["service.name"]["stringValue"],
            "mte-real-logs")
        self.assertEqual(scope["name"], L.SCOPE_NAME)
        self.assertEqual(scope["version"], L.SCOPE_VERSION)
        self.assertEqual(call["severityNumber"], 17)
        self.assertEqual(call["severityText"], "ERROR")
        self.assertEqual(
            int(call["timeUnixNano"]),
            E._parse_ts_ns(_LOG_CALL_TS))  # noqa: SLF001
        self.assertEqual(call["traceId"], expected_span["trace_id"])
        self.assertEqual(call["spanId"], expected_span["span_id"])
        call_attrs = _record_attr_map(call)
        self.assertEqual(
            call_attrs["agent_stack.log_source"]["stringValue"],
            "llm_calls")
        self.assertEqual(
            call_attrs["agent_stack.attempt_id"]["stringValue"], "a1")

        _, _, audit = _wait_for_log_entry(
            self.out,
            lambda record: _log_body(record).startswith(
                "artifact.inspect"))
        self.assertEqual(
            int(audit["timeUnixNano"]),
            E._parse_ts_ns(_LOG_AUDIT_TS))  # noqa: SLF001
        self.assertEqual(audit["traceId"], expected_span["trace_id"])
        self.assertEqual(audit["spanId"], expected_span["span_id"])

        _, _, blocked = _wait_for_log_entry(
            self.out, lambda record: "blocked" in _log_body(record))
        self.assertNotIn("traceId", blocked)
        self.assertNotIn("spanId", blocked)

        # 真实 collector 对非 logs OTLP 路径返回非 2xx；关闭 hook 不得写 marker。
        bad_endpoint = f"http://127.0.0.1:{self.port}/v1/otlp-not-logs"
        bad_sender = L.OtelLogs(
            endpoint=bad_endpoint, timeout_s=3, max_retries=0,
            backoff_s=0, sleep=lambda _seconds: None)
        bad_result = bad_sender.export(records)
        self.assertEqual(bad_result.status, "failed", bad_result)
        self.assertIsNotNone(bad_result.http_status)
        self.assertGreaterEqual(bad_result.http_status, 400)

        marker = topic / P.EXPORT_MARKER
        store = SimpleNamespace(
            dir=lambda _topic: topic,
            load=lambda _topic: SimpleNamespace(
                phase="completed", terminal_outcome="succeeded",
                epoch="real-logs-e1", closed_reason="done"))
        with mock.patch.dict(os.environ, self._clean_otel_env(), clear=True):
            hook_result = P.export_topic_on_close(
                store, topic.name,
                pipeline=P.OtelPipeline(endpoint=""),
                metrics=M.OtelMetrics(endpoint=""),
                logs=bad_sender, calls_path=calls_path)
        self.assertEqual(hook_result["logs"], "failed", hook_result)
        self.assertFalse(marker.exists())

        # collector 真的关闭后，连接失败也必须是 failed，且仍无成功 marker。
        self._stop_collector()
        dead_sender = L.OtelLogs(
            endpoint=endpoint, timeout_s=1, max_retries=0,
            backoff_s=0, sleep=lambda _seconds: None)
        dead_result = dead_sender.export(records)
        self.assertEqual(dead_result.status, "failed", dead_result)
        self.assertIsNone(dead_result.http_status)

        with mock.patch.dict(os.environ, self._clean_otel_env(), clear=True):
            down_hook = P.export_topic_on_close(
                store, topic.name,
                pipeline=P.OtelPipeline(endpoint=""),
                metrics=M.OtelMetrics(endpoint=""),
                logs=dead_sender, calls_path=calls_path)
        self.assertEqual(down_hook["logs"], "failed", down_hook)
        self.assertFalse(marker.exists())

        print(
            "[real-otel-logs] "
            f"bin={_collector_bin()} file={self.out} "
            f"entries={len(_log_entries(self.out))} "
            f"call_body={_log_body(call)!r} "
            f"call_time={call['timeUnixNano']} "
            f"trace={call['traceId']} span={call['spanId']} "
            f"audit_time={audit['timeUnixNano']} "
            f"blocked_without_ids={('traceId' not in blocked)} "
            f"non2xx_http={bad_result.http_status} "
            f"down_status={dead_result.status} "
            f"marker_exists={marker.exists()}")


if __name__ == "__main__":
    unittest.main()
