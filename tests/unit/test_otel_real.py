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

前置：当前 python 装了 .[otel]，且 otelcol-contrib 二进制在
PATH 或 AGENT_STACK_OTELCOL_BIN 指向它。缺条件 skip 并说明。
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

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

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


if __name__ == "__main__":
    unittest.main()
