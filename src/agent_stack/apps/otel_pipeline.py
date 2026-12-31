"""OTel 真管线可选适配（对照表可观测行销账）。

现状分工
--------
``apps/otel_export.py`` 是形状翻译层：attempt ledger / unit events →
gen_ai span dict、JSONL、OTLP/HTTP JSON payload，纯 stdlib，账本仍是
事实源。本模块是发送管线层，只回答"span 怎么真的发出去"：

* 装了可选依赖 ``opentelemetry-sdk`` +
  ``opentelemetry-exporter-otlp-proto-http``（pyproject extras ``otel``）
  且显式配置了 endpoint 时，走真管线：TracerProvider +
  BatchSpanProcessor（批处理）+ OTLP/HTTP exporter。
* 缺 SDK 时**行为不变**：不发送、不报错崩溃，返回 ``degraded`` 结果，
  调用方继续用 otel_export 的 JSONL/payload 导出。
* endpoint 未配置时**不发送**（默认不上报任何外部后端）：返回
  ``skipped/no_endpoint``，连 SDK 都不 import。
* 发送失败有界重试（``max_retries`` 次 force_flush），最终失败不抛
  异常、不阻塞主流程，失败原因进返回结果并经 obslog 留痕计数。

span 类型划分借 OpenAI Agents SDK tracing（MIT，只借分类思想）：
``agent`` / ``generation`` / ``function`` / ``guardrail`` / ``handoff``，
映射到本系统事件面——attempt 账本行（有模型=generation、工具调用=
function、其余=agent）、护栏 tripwire 事件（guardrail）、交接/
worker_done 事件（handoff）。类型写进 ``agent_stack.span_type`` 属性，
摄入端可按类型过滤；gen_ai 语义属性原样保留。

确定性 id 说明：otel_export 的 trace_id/span_id 是账本字段的 sha256，
供 JSONL 摄入去重。真管线经自定义 IdGenerator 按账本顺序发回
同一组 trace_id/span_id，parent 指向与 start/end 时间一并保真
（2026-12-30 真 collector 联调前修复：此前 _emit 重建 span，
账本时间/父子/id 全部丢失，collector 里是扁平根 span）。
重复发送同一账本会在摄入端产生同 id span，去重口径与 JSONL 一致。
"""
from __future__ import annotations

import os
import time
from dataclasses import dataclass, field

from agent_stack.apps import otel_export, otel_logs, otel_metrics
from agent_stack.ports import obslog

SPAN_TYPES = ("agent", "generation", "function", "guardrail", "handoff")
ENV_ENDPOINT = "AGENT_STACK_OTEL_ENDPOINT"
ENV_HEADERS = "AGENT_STACK_OTEL_HEADERS"
ENV_SERVICE = "AGENT_STACK_OTEL_SERVICE"

_GUARDRAIL_MARKERS = ("guardrail", "tripwire")
_HANDOFF_MARKERS = ("handoff", "worker_done", "delegation", "transfer")


def classify_span(span: dict) -> str:
    """一个 otel_export span dict → Agents SDK 式 span 类型。

    判定顺序：护栏/交接事件名优先（事件语义比用量字段更具体），
    其次工具调用（function），其次模型生成（generation），其余 agent。
    """
    span = span or {}
    attrs = span.get("attributes") or {}
    declared = str(attrs.get("agent_stack.span_type") or "")
    if declared in SPAN_TYPES:
        return declared
    haystack = " ".join(str(x or "") for x in (
        span.get("name"), attrs.get("agent_stack.event"),
        attrs.get("agent_stack.gate"))).lower()
    if any(m in haystack for m in _GUARDRAIL_MARKERS):
        return "guardrail"
    if any(m in haystack for m in _HANDOFF_MARKERS):
        return "handoff"
    if attrs.get("gen_ai.tool.call.count"):
        return "function"
    if attrs.get("gen_ai.request.model"):
        return "generation"
    return "agent"


def typed_span(span: dict) -> dict:
    """拷贝 span 并写入 agent_stack.span_type（不改原 dict）。"""
    out = dict(span or {})
    attrs = dict(out.get("attributes") or {})
    attrs["agent_stack.span_type"] = classify_span(out)
    out["attributes"] = attrs
    return out


def guardrail_to_span(event: dict, *, topic: str = "",
                      unit_id: str = "", index: int = 0) -> dict:
    """护栏事件 → guardrail span。event 形状对齐 session 留痕：
    ``{guardrail/name, kind, tripwire/blocked, reason}``，缺字段不伪造。"""
    event = event or {}
    name = str(event.get("guardrail") or event.get("name") or "guardrail")
    tripped = bool(event.get("tripwire") or event.get("blocked"))
    span = otel_export.event_to_span(
        {"event": f"guardrail:{name}",
         "ts_unix_nano": event.get("ts_unix_nano")},
        topic=topic, unit_id=unit_id, index=index)
    span["status"] = {"code": "ERROR" if tripped else "OK",
                      "message": str(event.get("reason") or "")}
    span["attributes"].update({
        "agent_stack.span_type": "guardrail",
        "agent_stack.guardrail.name": name,
        "agent_stack.guardrail.kind": str(event.get("kind") or ""),
        "agent_stack.guardrail.tripwire": tripped,
    })
    return span


def handoff_to_span(event: dict, *, topic: str = "",
                    unit_id: str = "", index: int = 0) -> dict:
    """交接事件 → handoff span。认 handoff_filter 载荷形状与 Orca
    worker_done 别名（taskId/dispatchId/filesModified）。"""
    event = event or {}
    outcome = str(event.get("outcome") or "")
    span = otel_export.event_to_span(
        {"event": "handoff:worker_done" if outcome else "handoff",
         "ts_unix_nano": event.get("ts_unix_nano")},
        topic=topic, unit_id=unit_id, index=index)
    span["status"] = {
        "code": "ERROR" if outcome == "failed" else "OK",
        "message": outcome}
    attrs = span["attributes"]
    attrs["agent_stack.span_type"] = "handoff"
    for src_keys, dst in (
            (("from_unit", "fromUnit"), "agent_stack.handoff.from_unit"),
            (("to_unit", "toUnit"), "agent_stack.handoff.to_unit"),
            (("task_id", "taskId"), "agent_stack.handoff.task_id"),
            (("dispatch_id", "dispatchId"),
             "agent_stack.handoff.dispatch_id")):
        for key in src_keys:
            if event.get(key):
                attrs[dst] = str(event[key])
                break
    files = event.get("files_modified") or event.get("filesModified")
    if isinstance(files, (list, tuple)):
        attrs["agent_stack.handoff.files_modified_count"] = len(files)
    return span


@dataclass
class PipelineResult:
    """一次 flush 的结论。status: sent / skipped / degraded / failed。"""

    status: str
    reason: str = ""
    spans: int = 0
    attempts: int = 0
    error: str = ""


def _load_sdk():
    """惰性 import OTel SDK；缺失返回 None（不抛、不装）。"""
    try:
        from opentelemetry import trace as trace_api
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import (
            OTLPSpanExporter)
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor
        from opentelemetry.sdk.trace.id_generator import IdGenerator
        from opentelemetry.trace import Status, StatusCode
    except ImportError:  # noqa: swallow（可选依赖缺失=降级到 JSONL 导出，调用方看 result.status）
        return None
    return {
        "trace_api": trace_api,
        "OTLPSpanExporter": OTLPSpanExporter,
        "Resource": Resource,
        "TracerProvider": TracerProvider,
        "BatchSpanProcessor": BatchSpanProcessor,
        "IdGenerator": IdGenerator,
        "Status": Status,
        "StatusCode": StatusCode,
    }


def sdk_available() -> bool:
    return _load_sdk() is not None


def _ledger_id_generator(sdk):
    """按账本顺序发回确定性 trace/span id 的 IdGenerator。

    SDK 在 start_span 时同步调用 generate_*；flush 前把本批
    (trace_id, span_id) 队列塞进来，逐个弹出。队列空（账本外
    的 span）回退随机 id，不编造账本 id。
    """
    import random

    base = sdk["IdGenerator"]

    class _LedgerIdGenerator(base):
        def __init__(self):
            self.queue: list[tuple[int, int]] = []
            self._rng = random.Random()

        def generate_trace_id(self) -> int:
            if self.queue:
                return self.queue[0][0]
            return self._rng.getrandbits(128) or 1

        def generate_span_id(self) -> int:
            if self.queue:
                return self.queue.pop(0)[1]
            return self._rng.getrandbits(64) or 1

    return _LedgerIdGenerator()


def _hex_id(value, bits: int) -> int:
    try:
        parsed = int(str(value or ""), 16)
    except ValueError:  # noqa: swallow（非十六进制 id 丢弃为 0=无父级，观测面不挡主流程）
        return 0
    return parsed if 0 < parsed < (1 << bits) else 0


@dataclass
class OtelPipeline:
    """批处理发送管线。endpoint 为空（参数与 env 都没有）= 永不发送。

    ``sdk`` 参数供测试注入假 SDK 命名空间（dict，键同 _load_sdk 返回）；
    生产路径留空走惰性 import。``sleep`` 可注入以便测试不真等退避。
    """

    endpoint: str = ""
    service: str = ""
    headers: object = None
    batch_size: int = 64
    max_retries: int = 2
    timeout_s: float = 10.0
    backoff_s: float = 0.5
    sdk: dict | None = None
    sleep: object = field(default=time.sleep, repr=False)
    _queue: list = field(default_factory=list, repr=False)
    _provider: object = field(default=None, repr=False)
    _exporter: object = field(default=None, repr=False)
    _id_generator: object = field(default=None, repr=False)
    _tracer: object = field(default=None, repr=False)
    _sdk_resolved: bool = field(default=False, repr=False)

    def __post_init__(self):
        if not self.endpoint:
            self.endpoint = os.environ.get(ENV_ENDPOINT, "").strip()
        if not self.service:
            self.service = os.environ.get(
                ENV_SERVICE, "agent-stack").strip() or "agent-stack"
        if self.headers is None:
            self.headers = (os.environ.get(ENV_HEADERS, "")
                            or os.environ.get(
                                "OTEL_EXPORTER_OTLP_TRACES_HEADERS", "")
                            or os.environ.get(
                                "OTEL_EXPORTER_OTLP_HEADERS", ""))
        self.headers = otel_metrics.parse_otlp_headers(self.headers)
        self.batch_size = max(1, int(self.batch_size))
        self.max_retries = max(0, int(self.max_retries))

    @property
    def enabled(self) -> bool:
        """是否会真的发送：endpoint 显式配置是唯一开关。"""
        return bool(self.endpoint)

    def enqueue(self, spans) -> int:
        """入队（自动补 span_type）；满批自动 flush，返回入队数。"""
        rows = [typed_span(s) for s in (spans or []) if isinstance(s, dict)]
        self._queue.extend(rows)
        if len(self._queue) >= self.batch_size:
            self.flush()
        return len(rows)

    def _ensure_tracer(self):
        """建 provider/tracer；SDK 缺失返回 None。只建一次。"""
        if self._tracer is not None:
            return self._tracer
        if not self._sdk_resolved:
            self._sdk_resolved = True
            if self.sdk is None:
                self.sdk = _load_sdk()
        if not self.sdk:
            return None
        sdk = self.sdk
        resource = sdk["Resource"].create(
            {"service.name": self.service})
        provider_kw: dict = {"resource": resource}
        if sdk.get("IdGenerator") is not None:
            self._id_generator = _ledger_id_generator(sdk)
            provider_kw["id_generator"] = self._id_generator
        provider = sdk["TracerProvider"](**provider_kw)
        exporter_kw: dict = {"endpoint": self.endpoint}
        if self.headers:
            exporter_kw["headers"] = self.headers
        self._exporter = otel_metrics.ConfirmingExporter(
            sdk["OTLPSpanExporter"](**exporter_kw))
        exporter = self._exporter
        provider.add_span_processor(sdk["BatchSpanProcessor"](
            exporter,
            max_export_batch_size=self.batch_size,
            export_timeout_millis=int(self.timeout_s * 1000)))
        self._provider = provider
        self._tracer = provider.get_tracer("agent_stack.otel_pipeline")
        return self._tracer

    def _emit(self, tracer, span: dict) -> None:
        """账本 span → SDK span，保真 start/end/parent/id。

        真 SDK 走 start_span(context=父上下文, start_time=账本
        start) + end(end_time=账本 end)，id 由 IdGenerator 按
        账本队列发回；假 SDK（无 start_span）回退旧形状。
        """
        sdk = self.sdk
        attrs = {k: v for k, v in (span.get("attributes") or {}).items()
                 if isinstance(v, (str, bool, int, float))}
        name = str(span.get("name") or "span")
        start_ns = span.get("start_time_unix_nano")
        end_ns = span.get("end_time_unix_nano")
        start_ns = int(start_ns) if isinstance(
            start_ns, (int, float)) and start_ns > 0 else None
        end_ns = int(end_ns) if isinstance(
            end_ns, (int, float)) and end_ns > 0 else None
        if end_ns is not None and start_ns is not None \
                and end_ns < start_ns:
            end_ns = start_ns
        live = None
        if hasattr(tracer, "start_span"):
            context = None
            trace_api = sdk.get("trace_api")
            parent_id = _hex_id(span.get("parent_span_id"), 64)
            trace_id = _hex_id(span.get("trace_id"), 128)
            if trace_api is not None and parent_id and trace_id:
                parent = trace_api.NonRecordingSpan(
                    trace_api.SpanContext(
                        trace_id=trace_id, span_id=parent_id,
                        is_remote=True,
                        trace_flags=trace_api.TraceFlags(
                            trace_api.TraceFlags.SAMPLED)))
                context = trace_api.set_span_in_context(parent)
            live = tracer.start_span(
                name, context=context, attributes=attrs,
                start_time=start_ns)
        if live is None:
            with tracer.start_as_current_span(
                    name, attributes=attrs) as fallback:
                self._finish_span(fallback, span)
            return
        try:
            self._finish_span(live, span)
        finally:
            live.end(end_time=end_ns)

    def _finish_span(self, live, span: dict) -> None:
        sdk = self.sdk
        status = span.get("status") or {}
        if status.get("code") == "ERROR":
            live.set_status(sdk["Status"](
                sdk["StatusCode"].ERROR,
                str(status.get("message") or "")))
        for event in span.get("events") or []:
            if isinstance(event, dict) and event.get("name"):
                ts = event.get("ts_unix_nano") or event.get(
                    "timestamp_unix_nano")
                if isinstance(ts, (int, float)) and ts > 0:
                    try:
                        live.add_event(str(event["name"]),
                                       timestamp=int(ts))
                        continue
                    except TypeError:  # noqa: swallow（假 SDK add_event 无 timestamp 参数，回退无时间戳事件）
                        pass
                live.add_event(str(event["name"]))

    def flush(self) -> PipelineResult:
        """发送队列。永不抛异常：失败进 result + obslog 留痕。"""
        rows, self._queue = self._queue, []
        if not rows:
            return PipelineResult("skipped", "empty_queue", spans=0)
        if not self.enabled:
            obslog.counter("otel_pipeline_skipped", {"reason": "no_endpoint"})
            return PipelineResult("skipped", "no_endpoint",
                                  spans=len(rows))
        try:
            tracer = self._ensure_tracer()
        except Exception as exc:  # noqa: swallow（管线建不起来不能拖垮主流程，原因进 result）
            return self._failed(rows, 0, f"sdk_init: {exc}")
        if tracer is None:
            obslog.counter("otel_pipeline_degraded",
                           {"reason": "sdk_missing"})
            return PipelineResult(
                "degraded", "sdk_missing", spans=len(rows),
                error="opentelemetry SDK 未安装；保持 JSONL/payload 导出"
                      "（pip install 'agent-stack[otel]'）")
        if self._exporter is not None:
            self._exporter.results = []
        attempts = 0
        last_error = ""
        while attempts <= self.max_retries:
            attempts += 1
            try:
                if attempts == 1:
                    if self._id_generator is not None:
                        self._id_generator.queue = [
                            (_hex_id(r.get("trace_id"), 128),
                             _hex_id(r.get("span_id"), 64))
                            for r in rows]
                    for span in rows:
                        self._emit(tracer, span)
                flushed = self._provider.force_flush(
                    timeout_millis=int(self.timeout_s * 1000))
                if flushed is False:
                    raise RuntimeError("force_flush 超时未确认送达")
                if self._exporter is not None and any(
                        otel_metrics.export_failed(r)
                        for r in self._exporter.results):
                    raise RuntimeError(
                        "OTLP span exporter 返回 FAILURE"
                        "（collector 不可达/拒绝），不假报 sent")
                obslog.counter("otel_pipeline_sent")
                return PipelineResult("sent", spans=len(rows),
                                      attempts=attempts)
            except Exception as exc:  # noqa: swallow（有界重试后降级留痕，不阻塞主流程）
                last_error = str(exc)
                if attempts <= self.max_retries and self.backoff_s > 0:
                    self.sleep(self.backoff_s * attempts)
        return self._failed(rows, attempts, last_error)

    def _failed(self, rows, attempts, error) -> PipelineResult:
        obslog.counter("otel_pipeline_failed")
        obslog.log_event(obslog.get_logger("otel_pipeline"),
                         "otel_pipeline_flush_failed",
                         spans=len(rows), attempts=attempts,
                         error=error[:300])
        return PipelineResult("failed", "export_failed", spans=len(rows),
                              attempts=attempts, error=error)

    def shutdown(self) -> PipelineResult:
        """flush 残余并关 provider；关失败同样不抛。"""
        result = self.flush()
        if self._provider is not None:
            try:
                self._provider.shutdown()
            except Exception:  # noqa: swallow（关管线失败只留痕，进程退出路径不能炸）
                obslog.counter("otel_pipeline_shutdown_failed")
            self._provider = None
            self._tracer = None
        return result


def export_topic(topic_dir, *, topic: str = "",
                 pipeline: OtelPipeline | None = None) -> PipelineResult:
    """一个 Topic 的账本 spans 经管线发送（账本仍是事实源，只读投影）。"""
    pipe = pipeline or OtelPipeline()
    pipe.enqueue(otel_export.spans_from_topic(topic_dir, topic=topic))
    return pipe.flush()


# ── 生产发送点：Topic 关闭/交付收口时可选导出 ────────────────────────
# 接线：flow.delivery_dispatch 的 topic-closed hook 注册表（flow 不能
# import apps，组合根 scripts/flow.py 与 scripts/agent-dashboard.py
# 在 endpoint 配置时调 register_export_hook——console 关单与 CLI
# 收口同走 finalize_topic，哪个进程关单哪个进程须已注册）。
# endpoint 未配置 → 不注册、不发送、行为不变。
# 重复收口（幂等 finalize / 对账重试）靠 topic 目录 marker 去重：
# 同一终态键只成功导出一次；failed/degraded 不写 marker，下次收口重试。
EXPORT_MARKER = "otel-exported.json"


def _terminal_key(store, topic: str) -> str:
    t = store.load(topic)
    return "|".join(str(x or "") for x in (
        t.phase, getattr(t, "terminal_outcome", ""),
        getattr(t, "epoch", ""), getattr(t, "closed_reason", "")))


def _read_export_marker(topic_dir, key: str):
    """读导出 marker；缺失/损坏/终态键不符都按“未导出”处理（返回空 dict）。"""
    marker = topic_dir / EXPORT_MARKER
    try:
        import json as _json
        previous = _json.loads(marker.read_text(encoding="utf-8"))
    except Exception:  # noqa: swallow（marker 缺失/坏=未导出过，照常导出）
        previous = {}
    if not isinstance(previous, dict) or previous.get("key") != key:
        previous = {}
    return marker, previous


def _already_exported_out(previous: dict, met_enabled: bool,
                          logs_enabled: bool = False) -> dict:
    out = {"status": "skipped", "reason": "already_exported",
           "spans": int(previous.get("spans") or 0), "error": ""}
    if met_enabled:
        out["metrics"] = "skipped"
        out["metrics_points"] = int(previous.get("metrics_points") or 0)
    if logs_enabled:
        out["logs"] = "skipped"
        out["logs_records"] = int(previous.get("logs_records") or 0)
    return out


def _flush_trace(pipe, spans, trace_done: bool, previous: dict):
    if pipe.enabled and not trace_done:
        pipe.enqueue(spans)
        return pipe.flush()
    return PipelineResult(
        "skipped", "no_endpoint" if not pipe.enabled
        else "already_exported",
        spans=int(previous.get("spans") or 0))


def _apply_metrics(met, spans, *, metrics_done: bool, previous: dict,
                   out: dict, pipe_enabled: bool):
    """metrics 面记录/flush 并把结果并入 out；返回 (metrics_status, points)。"""
    metrics_status = previous.get("metrics_status") or ""
    metrics_points = int(previous.get("metrics_points") or 0)
    if met.enabled and not metrics_done:
        met.record_spans([typed_span(s) for s in spans])
        mres = met.flush()
        metrics_status, metrics_points = mres.status, mres.points
        out["metrics"] = mres.status
        out["metrics_points"] = mres.points
        if not pipe_enabled:
            out["status"] = mres.status
            out["reason"] = mres.reason
            out["error"] = mres.error
    elif met.enabled:
        out["metrics"] = "skipped"
        out["metrics_points"] = metrics_points
    return metrics_status, metrics_points


def _write_export_marker(marker, key: str, *, trace_ok: bool, result,
                         metrics_status: str, metrics_points: int,
                         logs_status: str = "", logs_records: int = 0) -> None:
    try:
        import json as _json
        marker.write_text(_json.dumps(
            {"key": key,
             "status": "sent" if trace_ok else "skipped",
             "spans": result.spans,
             "metrics_status": metrics_status,
             "metrics_points": metrics_points,
             "logs_status": logs_status,
             "logs_records": logs_records,
             "endpoint_configured": True}, ensure_ascii=False),
            encoding="utf-8")
    except OSError:  # noqa: swallow（marker 写失败只会让下次重复导出，不阻塞交付）
        obslog.counter("otel_pipeline_marker_failed")


def _export_logs_face(log_sender, logs_done: bool, previous: dict,
                      topic_dir, topic: str, calls_path, out: dict,
                      ) -> tuple[str, int]:
    """logs 面导出：显式 endpoint 才发；已 sent/skipped 沿用上次结果。"""
    logs_status = ""
    logs_records = 0
    if log_sender.configured and not logs_done:
        effective_calls_path = calls_path
        if effective_calls_path is None:
            try:
                effective_calls_path = otel_logs.default_calls_path()
            except Exception:  # noqa: swallow（默认账本不可解析不阻断关闭）
                effective_calls_path = None
        log_records = otel_logs.logs_from_topic(
            topic_dir, topic=topic, calls_paths=effective_calls_path)
        log_result = log_sender.export(log_records)
        logs_status = log_result.status
        logs_records = log_result.records
        out["logs"] = logs_status
        out["logs_records"] = logs_records
        if log_result.error:
            out["logs_error"] = log_result.error
    elif log_sender.configured:
        logs_status = previous.get("logs_status") or "skipped"
        logs_records = int(previous.get("logs_records") or 0)
        out["logs"] = logs_status
        out["logs_records"] = logs_records
    return logs_status, logs_records


def export_topic_on_close(store, topic: str, *,
                          pipeline: OtelPipeline | None = None,
                          metrics=None, logs=None,
                          calls_path=None) -> dict:
    """关闭 hook 适配器：endpoint 配置才发，失败返回 dict 不抛。

    返回形状对齐 delivery_dispatch hook 事件账：
    {status, reason, spans, error}；metrics/logs 面启用时多带
    ``metrics``/``metrics_points``、``logs``/``logs_records``。trace、
    metrics、logs 各自显式 endpoint 才发（AGENT_STACK_OTEL_ENDPOINT /
    AGENT_STACK_OTEL_METRICS_ENDPOINT / AGENT_STACK_OTEL_LOGS_ENDPOINT），
    同一 marker 按终态键分别去重：哪面成功哪面不再重发，失败面下次收口重试。
    """
    pipe = pipeline or OtelPipeline()
    met = metrics if metrics is not None else otel_metrics.OtelMetrics()
    log_sender = logs if logs is not None else otel_logs.OtelLogs()
    if not pipe.enabled and not met.enabled and not log_sender.configured:
        return {"status": "skipped", "reason": "no_endpoint",
                "spans": 0, "error": ""}
    topic_dir = store.dir(topic)
    key = _terminal_key(store, topic)
    marker, previous = _read_export_marker(topic_dir, key)
    trace_done = not pipe.enabled or previous.get("status") == "sent"
    metrics_done = not met.enabled or previous.get(
        "metrics_status") in ("sent", "skipped")
    logs_done = not log_sender.configured or previous.get(
        "logs_status") in ("sent", "skipped")
    if previous and trace_done and metrics_done and logs_done:
        return _already_exported_out(
            previous, met.enabled, log_sender.configured)
    spans = otel_export.spans_from_topic(topic_dir, topic=topic)
    result = _flush_trace(pipe, spans, trace_done, previous)
    out = {"status": result.status, "reason": result.reason,
           "spans": result.spans, "error": result.error}
    metrics_status, metrics_points = _apply_metrics(
        met, spans, metrics_done=metrics_done, previous=previous,
        out=out, pipe_enabled=pipe.enabled)

    logs_status, logs_records = _export_logs_face(
        log_sender, logs_done, previous, topic_dir, topic, calls_path, out)

    trace_ok = result.status == "sent" or (
        pipe.enabled and previous.get("status") == "sent")
    # 任一面成功/明确空队列就写 marker 记各面状态：成功面去重，
    # 失败面下次重试。
    if (result.status == "sent"
            or metrics_status in ("sent", "skipped")
            or logs_status in ("sent", "skipped")):
        _write_export_marker(
            marker, key, trace_ok=trace_ok, result=result,
            metrics_status=metrics_status, metrics_points=metrics_points,
            logs_status=logs_status, logs_records=logs_records)
    return out


def register_export_hook(*, pipeline: OtelPipeline | None = None,
                         metrics=None, logs=None) -> bool:
    """endpoint 配置时把导出适配器注册到交付收口 hook。返回是否注册。

    trace/metrics/logs 任一面 endpoint 配置即注册（各面独立显式开）；
    都未配置直接返回 False——默认部署零行为变化。
    重复注册按函数身份去重（delivery_dispatch 侧）。
    """
    global _REGISTERED_HOOK
    pipe = pipeline or OtelPipeline()
    met = metrics if metrics is not None else otel_metrics.OtelMetrics()
    log_sender = logs if logs is not None else otel_logs.OtelLogs()
    if not pipe.enabled and not met.enabled and not log_sender.configured:
        return False
    if _REGISTERED_HOOK is not None:
        return False
    from agent_stack.flow import delivery_dispatch as DD

    def _hook(store, topic, _pipe=pipe, _met=met, _logs=log_sender):
        return export_topic_on_close(store, topic, pipeline=_pipe,
                                     metrics=_met, logs=_logs)

    _hook.__name__ = "otel_export_topic_on_close"
    added = DD.register_topic_closed_hook(_hook)
    if added:
        _REGISTERED_HOOK = _hook
    return added


_REGISTERED_HOOK = None


__all__ = [
    "ENV_ENDPOINT", "ENV_HEADERS", "ENV_SERVICE", "EXPORT_MARKER",
    "SPAN_TYPES",
    "OtelPipeline", "PipelineResult", "classify_span", "export_topic",
    "export_topic_on_close", "guardrail_to_span", "handoff_to_span",
    "register_export_hook", "sdk_available", "typed_span",
]
