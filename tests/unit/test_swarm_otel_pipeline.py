#!/usr/bin/env python3
"""OTel 真管线可选适配（apps/otel_pipeline.py）。

钉住的语义：
  * endpoint 未配置 → 永不发送（连 SDK 都不碰），默认不上报外部后端。
  * endpoint 配了但 SDK 缺失 → degraded 明确降级，JSONL/payload
    导出行为不变，不抛异常。
  * 有 SDK（假模块注入验映射形状）→ BatchSpanProcessor 批处理、
    span 类型 agent/generation/function/guardrail/handoff 映射、
    ERROR 状态映射、force_flush 确认。
  * 发送失败有界重试后 failed 留痕，不阻塞、不抛。
真 SDK + 真 collector 未联调（本环境未装 SDK），假模块只钉映射形状。
"""
from __future__ import annotations

import contextlib
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "src"))
os.environ.pop("AGENT_STACK_OTEL_ENDPOINT", None)

from agent_stack.apps import otel_export, otel_pipeline as P  # noqa: E402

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


print("[A] span 类型映射（Agents SDK 五类）")
gen = otel_export.attempt_to_span(
    {"unit_id": "u1", "gate": "E1", "model": "m", "tokens_in": 3},
    topic="t")
check("有模型 attempt → generation", P.classify_span(gen) == "generation")
fn = otel_export.attempt_to_span(
    {"unit_id": "u1", "model": "m", "tool_calls": 2}, topic="t")
check("工具调用 → function", P.classify_span(fn) == "function")
plain = otel_export.attempt_to_span({"unit_id": "u1", "gate": "C4"},
                                    topic="t")
check("无模型无工具 → agent", P.classify_span(plain) == "agent")
guard = P.guardrail_to_span(
    {"guardrail": "secret_leak", "kind": "output", "tripwire": True,
     "reason": "密钥形状"}, topic="t", unit_id="u1")
check("护栏事件 → guardrail 且 ERROR",
      P.classify_span(guard) == "guardrail"
      and guard["status"]["code"] == "ERROR"
      and guard["attributes"]["agent_stack.guardrail.tripwire"] is True)
hand = P.handoff_to_span(
    {"taskId": "task_1", "dispatchId": "d1", "outcome": "failed",
     "filesModified": ["a.py", "b.py"]}, topic="t", unit_id="u1")
check("worker_done 别名 → handoff 且字段映射",
      P.classify_span(hand) == "handoff"
      and hand["status"]["code"] == "ERROR"
      and hand["attributes"]["agent_stack.handoff.task_id"] == "task_1"
      and hand["attributes"][
          "agent_stack.handoff.files_modified_count"] == 2)
typed = P.typed_span(gen)
check("typed_span 写类型且不改原 dict",
      typed["attributes"]["agent_stack.span_type"] == "generation"
      and "agent_stack.span_type" not in gen["attributes"])

print("\n[B] endpoint 未配置永不发送")
pipe = P.OtelPipeline(sdk={"sentinel": True})
pipe.enqueue([gen, guard])
res = pipe.flush()
check("skipped/no_endpoint 且计数如实",
      res.status == "skipped" and res.reason == "no_endpoint"
      and res.spans == 2 and not pipe.enabled)
check("空队列 skipped", P.OtelPipeline().flush().reason == "empty_queue")

print("\n[C] 缺 SDK 降级、导出行为不变")
pipe = P.OtelPipeline(endpoint="http://127.0.0.1:4318/v1/traces")
pipe.sdk = None
pipe._sdk_resolved = True  # 模拟惰性 import 已确认缺失
pipe.enqueue([gen])
res = pipe.flush()
check("degraded/sdk_missing 不抛",
      res.status == "degraded" and res.reason == "sdk_missing"
      and "otel" in res.error)
check("降级后 JSONL/payload 仍可导出",
      otel_export.otlp_payload([gen])["resourceSpans"]
      and P.sdk_available() in (True, False))


class _FakeSpan:
    def __init__(self, sink, name, attributes):
        self.sink, self.name, self.attributes = sink, name, attributes
        self.status = None
        self.events = []

    def __enter__(self):
        self.sink.append(self)
        return self

    def __exit__(self, *exc):
        return False

    def set_status(self, status):
        self.status = status

    def add_event(self, name):
        self.events.append(name)


class _FakeTracer:
    def __init__(self, sink):
        self.sink = sink

    def start_as_current_span(self, name, attributes=None):
        return _FakeSpan(self.sink, name, attributes or {})


def fake_sdk(sink, *, flush_results=(True,), record=None):
    record = record if record is not None else {}

    class Resource:
        @staticmethod
        def create(attrs):
            record["resource"] = attrs
            return attrs

    class Exporter:
        def __init__(self, endpoint=None):
            record["endpoint"] = endpoint

    class Processor:
        def __init__(self, exporter, **kw):
            record["processor_kw"] = kw

    class Provider:
        def __init__(self, resource=None):
            self.calls = 0

        def add_span_processor(self, processor):
            record["processor"] = processor

        def get_tracer(self, name):
            record["tracer_name"] = name
            return _FakeTracer(sink)

        def force_flush(self, timeout_millis=None):
            record["flush_timeout"] = timeout_millis
            idx = min(self.calls, len(flush_results) - 1)
            self.calls += 1
            outcome = flush_results[idx]
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        def shutdown(self):
            record["shutdown"] = True

    class StatusCode:
        ERROR = "ERROR"
        OK = "OK"

    class Status:
        def __init__(self, code, message=""):
            self.code, self.message = code, message

    return {"trace_api": None, "OTLPSpanExporter": Exporter,
            "Resource": Resource, "TracerProvider": Provider,
            "BatchSpanProcessor": Processor, "Status": Status,
            "StatusCode": StatusCode}


print("\n[D] 假 SDK 真管线映射")
sink, record = [], {}
pipe = P.OtelPipeline(endpoint="http://collector:4318/v1/traces",
                      service="agent-stack-test", batch_size=2,
                      sdk=fake_sdk(sink, record=record),
                      sleep=lambda s: None)
pipe.enqueue([gen, guard])  # 满批自动 flush
check("满批自动发送", len(sink) == 2)
check("exporter 收到显式 endpoint",
      record.get("endpoint") == "http://collector:4318/v1/traces")
check("resource service.name 映射",
      record.get("resource") == {"service.name": "agent-stack-test"})
check("BatchSpanProcessor 批大小映射",
      record.get("processor_kw", {}).get("max_export_batch_size") == 2)
check("span 类型属性随发送",
      sink[0].attributes.get("agent_stack.span_type") == "generation"
      and sink[1].attributes.get("agent_stack.span_type") == "guardrail")
check("ERROR 状态映射", sink[1].status is not None
      and sink[1].status.code == "ERROR")
pipe.enqueue([hand])
res = pipe.shutdown()
check("shutdown flush 残余并关 provider",
      res.status == "sent" and record.get("shutdown") is True
      and len(sink) == 3)

print("\n[E] 发送失败有界重试不阻塞")
sink2, sleeps = [], []
pipe = P.OtelPipeline(
    endpoint="http://collector:4318/v1/traces", max_retries=2,
    backoff_s=0.5,
    sdk=fake_sdk(sink2, flush_results=(RuntimeError("collector down"),)),
    sleep=sleeps.append)
pipe.enqueue([gen])
res = pipe.flush()
check("重试耗尽 failed 且不抛",
      res.status == "failed" and res.attempts == 3
      and "collector down" in res.error)
check("退避有界且递增", sleeps == [0.5, 1.0])
sink3 = []
pipe = P.OtelPipeline(
    endpoint="http://collector:4318/v1/traces", max_retries=2,
    sdk=fake_sdk(sink3, flush_results=(False, True)),
    sleep=lambda s: None)
pipe.enqueue([gen])
res = pipe.flush()
check("flush 未确认重试后成功、不重复 emit",
      res.status == "sent" and res.attempts == 2 and len(sink3) == 1)

print(f"\n通过 {_ok} / 失败 {len(_bad)}")
if _bad:
    print("失败项:", _bad)
    sys.exit(1)
print("全部通过")
