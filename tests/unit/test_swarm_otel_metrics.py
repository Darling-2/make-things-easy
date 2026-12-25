#!/usr/bin/env python3
"""OTel metrics 面（apps/otel_metrics.py，第二十七批）。

钉住的语义：
  * metrics endpoint 未配置 → 永不发送（连 SDK 都不碰），trace
    endpoint 不自动派生 metrics 面，默认零上报。
  * endpoint 配了但 SDK 缺失 → degraded 明确降级，不抛。
  * 有 SDK（假模块注入）→ MeterProvider + PeriodicExportingMetricReader
    + OTLP metric exporter，四类指标 instruments 形状与属性低基数
    （topic/unit_id 不进属性）。
  * 非法点（负耗时/分歧率越界/空 outcome）拒绝不伪造；发送失败
    有界重试后 failed 留痕不抛。
  * 关闭 hook：metrics 面独立 endpoint 随收口发送、marker 去重。
真 SDK + 真 collector 未联调（本环境未装 SDK），假模块只钉形状。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "src"))
os.environ.pop("AGENT_STACK_OTEL_ENDPOINT", None)
os.environ.pop("AGENT_STACK_OTEL_METRICS_ENDPOINT", None)

from agent_stack.apps import otel_metrics as M  # noqa: E402
from agent_stack.apps import otel_pipeline as P  # noqa: E402

_ok = 0
_bad: list[str] = []


def check(name: str, cond, detail: str = "") -> bool:
    global _ok
    if cond:
        _ok += 1
    else:
        _bad.append(f"{name} {detail}")
        print(f"  ✗ {name} {detail}")
    return bool(cond)


class _FakeInstrument:
    def __init__(self, sink, name, kind, unit, description):
        self.sink, self.name, self.kind = sink, name, kind
        self.unit, self.description = unit, description

    def add(self, value, attributes=None):
        self.sink.append((self.name, "add", value, dict(attributes or {})))

    def record(self, value, attributes=None):
        self.sink.append(
            (self.name, "record", value, dict(attributes or {})))


def fake_sdk(sink, *, flush_ok=True, built=None):
    class _Resource:
        @staticmethod
        def create(attrs):
            if built is not None:
                built["resource"] = attrs
            return attrs

    class _Exporter:
        def __init__(self, endpoint=None):
            if built is not None:
                built["exporter_endpoint"] = endpoint

    class _Reader:
        def __init__(self, exporter, export_interval_millis=None,
                     export_timeout_millis=None):
            if built is not None:
                built["reader"] = (export_interval_millis,
                                   export_timeout_millis)

    class _Meter:
        def create_counter(self, name, unit=None, description=None):
            return _FakeInstrument(sink, name, "counter", unit, description)

        def create_histogram(self, name, unit=None, description=None):
            return _FakeInstrument(
                sink, name, "histogram", unit, description)

    class _Provider:
        def __init__(self, resource=None, metric_readers=None):
            if built is not None:
                built["readers"] = len(metric_readers or [])

        def get_meter(self, name):
            if built is not None:
                built["meter"] = name
            return _Meter()

        def force_flush(self, timeout_millis=None):
            return flush_ok

        def shutdown(self):
            if built is not None:
                built["shutdown"] = True

    return {"OTLPMetricExporter": _Exporter, "MeterProvider": _Provider,
            "PeriodicExportingMetricReader": _Reader,
            "Resource": _Resource}


print("[A] 记录面形状与非法点拒绝")
m = M.OtelMetrics(sdk={"sentinel": True})
check("空 outcome 拒绝", m.record_unit_completed("") is False)
check("负耗时拒绝", m.record_duration(-1) is False)
check("非数耗时拒绝", m.record_duration("3") is False)
check("分歧率越界拒绝",
      m.record_checker_panel({"disagreement_rate": 1.5}) is False)
check("分歧率缺失拒绝（不拿 0 冒充）",
      m.record_checker_panel({"topology": "majority"}) is False)
check("verdict 缺失拒绝", m.record_checker_panel(None) is False)
check("拒绝计数留痕", m.dropped == 6, str(m.dropped))
check("0 耗时是真数照记", m.record_duration(0) is True)

print("\n[B] endpoint 未配置永不发送、trace 不派生")
m = M.OtelMetrics(sdk={"sentinel": True})
m.record_unit_completed("completed", duration_s=12.5,
                        execution_mode="direct")
m.record_guardrail_hit("secret_leak", kind="output", tripwire=True)
res = m.flush()
check("skipped/no_endpoint 且点数如实",
      res.status == "skipped" and res.reason == "no_endpoint"
      and res.points == 3 and not m.enabled)
os.environ["AGENT_STACK_OTEL_ENDPOINT"] = "http://127.0.0.1:4318/v1/traces"
try:
    check("只配 trace endpoint 不开启 metrics",
          M.OtelMetrics().enabled is False)
finally:
    os.environ.pop("AGENT_STACK_OTEL_ENDPOINT", None)
check("空队列 skipped", M.OtelMetrics().flush().reason == "empty_queue")

print("\n[C] 缺 SDK 降级不抛")
m = M.OtelMetrics(endpoint="http://127.0.0.1:4318/v1/metrics")
m.sdk = None
m._sdk_resolved = True  # 模拟惰性 import 已确认缺失
m.record_guardrail_hit("injection", kind="input")
res = m.flush()
check("degraded/sdk_missing",
      res.status == "degraded" and res.reason == "sdk_missing"
      and "otel" in res.error)

print("\n[D] 假 SDK 四类指标发送")
sink, built = [], {}
m = M.OtelMetrics(endpoint="http://127.0.0.1:4318/v1/metrics",
                  sdk=fake_sdk(sink, built=built), sleep=lambda s: None)
m.record_unit_completed("COMPLETED", duration_s=30.0,
                        execution_mode="standard")
m.record_unit_completed("failed")
m.record_unit_completed("weird_state")
m.record_guardrail_hit("secret_leak", kind="output", tripwire=True)
m.record_checker_panel({"disagreement_rate": 0.25,
                        "topology": "majority", "conclusion": "pass"})
m.record_checker_panel({"disagreement_rate": 0.0,
                        "topology": "debate", "conclusion": "reject"})
res = m.flush()
check("sent 且点数如实", res.status == "sent" and res.points == 10,
      f"{res} sink={sink}")
check("exporter/reader/meter 形状",
      built.get("exporter_endpoint", "").endswith("/v1/metrics")
      and built.get("readers") == 1
      and built.get("meter") == "agent_stack.otel_metrics", str(built))
by_name = {}
for name, op, value, attrs in sink:
    by_name.setdefault(name, []).append((op, value, attrs))
check("unit 完成计数 outcome 归一化",
      [a["outcome"] for _o, _v, a in by_name[M.METRIC_UNIT_COMPLETED]]
      == ["completed", "failed", "unknown"], str(by_name))
check("耗时直方图 record",
      by_name[M.METRIC_UNIT_DURATION][0][:2] == ("record", 30.0))
check("guardrail 命中属性",
      by_name[M.METRIC_GUARDRAIL_HITS][0][2]
      == {"guardrail": "secret_leak", "kind": "output",
          "tripwire": True})
check("checker 面板/分歧率/有分歧计数",
      len(by_name[M.METRIC_CHECKER_PANELS]) == 2
      and [v for _o, v, _a in
           by_name[M.METRIC_CHECKER_DISAGREEMENT_RATE]] == [0.25, 0.0]
      and len(by_name[M.METRIC_CHECKER_DISAGREEMENTS]) == 1)
check("属性低基数：无 topic/unit_id",
      all("topic" not in a and "unit_id" not in a
          for _n, _o, _v, a in sink))
res = m.shutdown()
check("shutdown 关 provider", built.get("shutdown") is True)

print("\n[E] span 派生只认明确形状")
sink = []
m = M.OtelMetrics(endpoint="http://127.0.0.1:4318/v1/metrics",
                  sdk=fake_sdk(sink), sleep=lambda s: None)
guard = P.guardrail_to_span(
    {"guardrail": "secret_leak", "kind": "output", "tripwire": True},
    topic="t", unit_id="u1")
attempt = {"name": "chat E1", "duration_s": 4.5,
           "attributes": {"agent_stack.gate": "E1",
                          "agent_stack.execution_mode": "direct",
                          "agent_stack.checker.disagreement_rate": 0.5,
                          "agent_stack.checker.topology": "majority",
                          "agent_stack.checker.conclusion": "pass"}}
done = {"name": "unit.completed", "duration_s": None,
        "attributes": {"agent_stack.event": "unit.completed"}}
mystery = {"name": "whatever", "duration_s": None, "attributes": {}}
n = m.record_spans([guard, attempt, done, mystery, "junk"])
res = m.flush()
names = [x[0] for x in sink]
check("派生点数（护栏1+耗时1+面板3+终态1）", n == 6 and res.points == 6,
      f"n={n} {names}")
check("认不出的 span 不派生", names.count(M.METRIC_UNIT_COMPLETED) == 1)

print("\n[F] 发送失败有界重试不抛")
sink = []
m = M.OtelMetrics(endpoint="http://127.0.0.1:4318/v1/metrics",
                  max_retries=1, sdk=fake_sdk(sink, flush_ok=False),
                  sleep=lambda s: None)
m.record_guardrail_hit("x")
res = m.flush()
check("failed 且尝试 2 次、点只写一次",
      res.status == "failed" and res.attempts == 2 and len(sink) == 1,
      f"{res} sink={sink}")

print("\n[G] 关闭 hook metrics 独立面 + marker 去重")
from agent_stack.contracts import TopicPhase  # noqa: E402
from agent_stack.store.topic import TopicStore, tag_for  # noqa: E402

with tempfile.TemporaryDirectory() as tmp:
    store = TopicStore(Path(tmp) / "topics")
    store.create("demo", "目标：demo",
                 tag_for("external", submitted_by="tester",
                         request_id="req-demo", reply_to="telegram:42"))
    store.set_phase("demo", TopicPhase.CLOSED.value,
                    terminal_outcome="succeeded",
                    closed_reason="demo closed")
    (store.dir("demo") / "attempts.jsonl").write_text(
        json.dumps({"unit_id": "u1", "gate": "E1", "model": "m",
                    "wall_s": 7.0}) + "\n", encoding="utf-8")
    sink = []
    met = M.OtelMetrics(endpoint="http://127.0.0.1:4318/v1/metrics",
                        sdk=fake_sdk(sink), sleep=lambda s: None)
    out = P.export_topic_on_close(
        store, "demo", pipeline=P.OtelPipeline(), metrics=met)
    check("只开 metrics 也随收口发送",
          out["status"] == "sent" and out["metrics"] == "sent"
          and out["metrics_points"] >= 1, str(out))
    n_sink = len(sink)
    out2 = P.export_topic_on_close(
        store, "demo", pipeline=P.OtelPipeline(), metrics=met)
    check("重复收口 metrics 不重复计数",
          out2["reason"] == "already_exported" and len(sink) == n_sink,
          str(out2))
    out3 = P.export_topic_on_close(
        store, "demo", pipeline=P.OtelPipeline(),
        metrics=M.OtelMetrics())
    check("两面都未配置 skipped/no_endpoint",
          out3["status"] == "skipped"
          and out3["reason"] == "no_endpoint", str(out3))

print(f"\n{'全部通过' if not _bad else '失败 ' + str(len(_bad))}"
      f"（{_ok} 项）")
sys.exit(1 if _bad else 0)
