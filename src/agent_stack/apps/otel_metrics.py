"""OTel metrics 面（第二十七批，对照表可观测行续）。

``apps/otel_pipeline.py`` 发 span（trace 面）；本模块发 metrics 面，
四类指标对应系统四类可聚合事实：

* ``agent_stack.unit.completed``（counter）：Unit 终态计数，
  属性 ``outcome``（completed/failed/…）+ 可选 ``execution_mode``。
* ``agent_stack.unit.duration``（histogram，秒）：Unit/attempt 耗时。
* ``agent_stack.guardrail.hits``（counter）：护栏命中，
  属性 ``guardrail``/``kind``/``tripwire``。
* ``agent_stack.checker.panels``（counter）+
  ``agent_stack.checker.disagreement_rate``（histogram，0–1）+
  ``agent_stack.checker.disagreements``（counter，分歧率>0 的面板）：
  属性 ``topology``/``conclusion``。

发送纪律与 trace 面同口径、互不拖累：

* endpoint 显式配置才发：``AGENT_STACK_OTEL_METRICS_ENDPOINT``
  （或构造参数）。未配置 → ``skipped/no_endpoint``，连 SDK 都不
  import，默认零上报。trace 的 ``AGENT_STACK_OTEL_ENDPOINT`` 不
  自动派生 metrics endpoint——两个面分别显式开，避免配了 trace
  就悄悄多发一面。
* 装了可选 extras ``otel`` 才走真管线：MeterProvider +
  PeriodicExportingMetricReader + OTLP/HTTP metric exporter；
  缺 SDK → ``degraded/sdk_missing``，不抛、不阻塞主流程。
* flush 失败有界重试（force_flush），最终失败进 result + obslog
  留痕，永不抛异常。
* 属性只放低基数字段：topic/unit_id 这类高基数标识**绝不**进
  metrics 属性（那是 span/账本的活），否则摄入端时序爆炸。
* 非法数据点（负耗时、分歧率越界、空 outcome）不入队、不伪造，
  record 返回 False 并计数留痕——读不到/不合法的数不写假值。
"""
from __future__ import annotations

import os
import time
from dataclasses import dataclass, field

from agent_stack.ports import obslog

ENV_METRICS_ENDPOINT = "AGENT_STACK_OTEL_METRICS_ENDPOINT"
ENV_METRICS_HEADERS = "AGENT_STACK_OTEL_METRICS_HEADERS"
ENV_SERVICE = "AGENT_STACK_OTEL_SERVICE"

METRIC_UNIT_COMPLETED = "agent_stack.unit.completed"
METRIC_UNIT_DURATION = "agent_stack.unit.duration"
METRIC_GUARDRAIL_HITS = "agent_stack.guardrail.hits"
METRIC_CHECKER_PANELS = "agent_stack.checker.panels"
METRIC_CHECKER_DISAGREEMENT_RATE = "agent_stack.checker.disagreement_rate"
METRIC_CHECKER_DISAGREEMENTS = "agent_stack.checker.disagreements"

# (name, kind, unit, description) —— kind: counter / histogram
INSTRUMENTS = (
    (METRIC_UNIT_COMPLETED, "counter", "{unit}", "Unit 终态计数"),
    (METRIC_UNIT_DURATION, "histogram", "s", "Unit/attempt 耗时"),
    (METRIC_GUARDRAIL_HITS, "counter", "{hit}", "护栏命中计数"),
    (METRIC_CHECKER_PANELS, "counter", "{panel}", "checker 面板计数"),
    (METRIC_CHECKER_DISAGREEMENT_RATE, "histogram", "1",
     "checker 面板分歧率"),
    (METRIC_CHECKER_DISAGREEMENTS, "counter", "{panel}",
     "有分歧的 checker 面板计数"),
)

_OUTCOMES = {"completed", "failed", "cancelled", "quarantined",
             "partial", "unknown"}


def parse_otlp_headers(raw) -> dict:
    """OTLP headers 配置 → dict。认 dict 或 ``k=v,k2=v2`` 字符串
    （OTel 标准 OTEL_EXPORTER_OTLP_HEADERS 形状）。坏条目丢弃
    不猜；值可含 ``=``（如 Bearer token 的 padding）。"""
    if isinstance(raw, dict):
        return {str(k).strip(): str(v) for k, v in raw.items()
                if str(k).strip()}
    out: dict = {}
    for part in str(raw or "").split(","):
        key, sep, value = part.partition("=")
        if sep and key.strip():
            out[key.strip()] = value.strip()
    return out


def export_failed(result) -> bool:
    """exporter 返回值是否明确失败（Span/MetricExportResult.FAILURE）。

    BatchSpanProcessor/PeriodicExportingMetricReader 内部吞掉
    exporter 失败只打日志，force_flush 照样返回 True——不查
    exporter 自己的结果就会假报 sent 并写 marker 永不重发。
    """
    name = str(getattr(result, "name", "") or "").upper()
    if name:
        return name == "FAILURE"
    return result == 1 and not isinstance(result, bool)


class ConfirmingExporter:
    """包住真 exporter 记录每次 export 结果，供 flush 确认送达。"""

    def __init__(self, inner):
        self.inner = inner
        self.results: list = []

    def __getattr__(self, name):
        # PeriodicExportingMetricReader 读 exporter 的
        # _preferred_temporality/_preferred_aggregation 等内部
        # 属性；透传给真 exporter，wrapper 只拦截 export 结果。
        return getattr(self.__dict__["inner"], name)

    def export(self, *args, **kwargs):
        result = self.inner.export(*args, **kwargs)
        self.results.append(result)
        return result

    def shutdown(self, *args, **kwargs):
        shutdown = getattr(self.inner, "shutdown", None)
        if shutdown is not None:
            return shutdown(*args, **kwargs)
        return None

    def force_flush(self, *args, **kwargs):
        flush = getattr(self.inner, "force_flush", None)
        if flush is not None:
            return flush(*args, **kwargs)
        return True


def _clean_label(value, *, limit: int = 64) -> str:
    return str(value or "").strip()[:limit]


@dataclass
class MetricsResult:
    """一次 flush 的结论。status: sent / skipped / degraded / failed。"""

    status: str
    reason: str = ""
    points: int = 0
    attempts: int = 0
    error: str = ""


def _load_sdk():
    """惰性 import OTel metrics SDK；缺失返回 None（不抛、不装）。"""
    try:
        from opentelemetry.exporter.otlp.proto.http.metric_exporter import (
            OTLPMetricExporter)
        from opentelemetry.sdk.metrics import MeterProvider
        from opentelemetry.sdk.metrics.export import (
            PeriodicExportingMetricReader)
        from opentelemetry.sdk.resources import Resource
    except ImportError:  # noqa: swallow（可选依赖缺失=降级，调用方看 result.status）
        return None
    return {
        "OTLPMetricExporter": OTLPMetricExporter,
        "MeterProvider": MeterProvider,
        "PeriodicExportingMetricReader": PeriodicExportingMetricReader,
        "Resource": Resource,
    }


def sdk_available() -> bool:
    return _load_sdk() is not None


@dataclass
class OtelMetrics:
    """metrics 记录+发送。endpoint 为空（参数与 env 都没有）= 永不发送。

    ``sdk`` 参数供测试注入假 SDK 命名空间（dict，键同 _load_sdk 返回）；
    生产路径留空走惰性 import。record 只入队（满批自动 flush），
    真正发送在 flush/shutdown；队列里是 (instrument, value, attributes)。
    """

    endpoint: str = ""
    service: str = ""
    headers: object = None
    batch_size: int = 256
    max_retries: int = 2
    timeout_s: float = 10.0
    backoff_s: float = 0.5
    export_interval_ms: int = 60_000
    sdk: dict | None = None
    sleep: object = field(default=time.sleep, repr=False)
    _queue: list = field(default_factory=list, repr=False)
    _provider: object = field(default=None, repr=False)
    _exporter: object = field(default=None, repr=False)
    _instruments: dict = field(default_factory=dict, repr=False)
    _sdk_resolved: bool = field(default=False, repr=False)
    dropped: int = field(default=0, repr=False)

    def __post_init__(self):
        if not self.endpoint:
            self.endpoint = os.environ.get(
                ENV_METRICS_ENDPOINT, "").strip()
        if not self.service:
            self.service = os.environ.get(
                ENV_SERVICE, "agent-stack").strip() or "agent-stack"
        if self.headers is None:
            self.headers = (os.environ.get(ENV_METRICS_HEADERS, "")
                            or os.environ.get(
                                "OTEL_EXPORTER_OTLP_METRICS_HEADERS", "")
                            or os.environ.get(
                                "OTEL_EXPORTER_OTLP_HEADERS", ""))
        self.headers = parse_otlp_headers(self.headers)
        self.batch_size = max(1, int(self.batch_size))
        self.max_retries = max(0, int(self.max_retries))

    @property
    def enabled(self) -> bool:
        """是否会真的发送：metrics endpoint 显式配置是唯一开关。"""
        return bool(self.endpoint)

    # ── 记录面（只入队；非法点拒绝并留痕，不伪造）──────────────────
    def _enqueue(self, name: str, value, attributes: dict) -> bool:
        attrs = {k: v for k, v in attributes.items()
                 if v not in ("", None)
                 and isinstance(v, (str, bool, int, float))}
        self._queue.append((name, value, attrs))
        if len(self._queue) >= self.batch_size:
            self.flush()
        return True

    def _reject(self, what: str) -> bool:
        self.dropped += 1
        obslog.counter("otel_metrics_dropped", {"what": what})
        return False

    def record_unit_completed(self, outcome: str, *,
                              duration_s=None,
                              execution_mode: str = "") -> bool:
        """Unit 终态计数（+可选耗时直方图）。outcome 归一化小写，
        词表外写 unknown 不丢计数；空 outcome 拒绝（不编造终态）。"""
        outcome = _clean_label(outcome).lower()
        if not outcome:
            return self._reject("unit_outcome_empty")
        if outcome not in _OUTCOMES:
            outcome = "unknown"
        mode = _clean_label(execution_mode).lower()
        ok = self._enqueue(METRIC_UNIT_COMPLETED, 1,
                           {"outcome": outcome,
                            "execution_mode": mode})
        if duration_s is not None:
            ok = self.record_duration(duration_s,
                                      execution_mode=mode) and ok
        return ok

    def record_duration(self, duration_s, *,
                        execution_mode: str = "",
                        gate: str = "") -> bool:
        """耗时直方图。负数/非数拒绝；0 是真数照记。"""
        if isinstance(duration_s, bool) or not isinstance(
                duration_s, (int, float)) or duration_s < 0:
            return self._reject("duration_invalid")
        return self._enqueue(
            METRIC_UNIT_DURATION, float(duration_s),
            {"execution_mode": _clean_label(execution_mode).lower(),
             "gate": _clean_label(gate)})

    def record_guardrail_hit(self, name: str = "", *, kind: str = "",
                             tripwire: bool = False) -> bool:
        """护栏命中计数。name 缺失写 guardrail（事件本身是事实）。"""
        return self._enqueue(
            METRIC_GUARDRAIL_HITS, 1,
            {"guardrail": _clean_label(name) or "guardrail",
             "kind": _clean_label(kind).lower(),
             "tripwire": bool(tripwire)})

    def record_checker_panel(self, verdict) -> bool:
        """checker 面板：计数 + 分歧率直方图 + 有分歧计数。

        verdict 认 PanelVerdict 对象或其 to_dict() 形状
        （disagreement_rate/topology/conclusion）。分歧率缺失/
        越界（不在 0–1）整点拒绝——不拿 0 冒充无分歧。
        """
        if verdict is None:
            return self._reject("checker_verdict_missing")
        get = (verdict.get if isinstance(verdict, dict)
               else lambda k, d=None: getattr(verdict, k, d))
        rate = get("disagreement_rate")
        if isinstance(rate, bool) or not isinstance(rate, (int, float)) \
                or not 0.0 <= float(rate) <= 1.0:
            return self._reject("checker_rate_invalid")
        attrs = {"topology": _clean_label(get("topology")).lower(),
                 "conclusion": _clean_label(get("conclusion")).lower()}
        ok = self._enqueue(METRIC_CHECKER_PANELS, 1, attrs)
        ok = self._enqueue(METRIC_CHECKER_DISAGREEMENT_RATE,
                           float(rate), attrs) and ok
        if float(rate) > 0:
            ok = self._enqueue(METRIC_CHECKER_DISAGREEMENTS, 1,
                               attrs) and ok
        return ok

    def record_spans(self, spans) -> int:
        """从 otel span dict 派生指标（关闭导出时与 trace 同批）。

        只认明确形状：guardrail span → 命中；带 duration_s 的
        attempt span → 耗时（gate 属性）；事件名 unit.completed/
        unit.failed → 终态计数；带 checker 分歧率属性 → 面板点。
        认不出的 span 不派生，不猜。返回入队点数。
        """
        before = len(self._queue)
        for span in spans or []:
            if not isinstance(span, dict):
                continue
            attrs = span.get("attributes") or {}
            span_type = str(attrs.get("agent_stack.span_type") or "")
            event = str(attrs.get("agent_stack.event") or "")
            if span_type == "guardrail" or event.startswith("guardrail"):
                self.record_guardrail_hit(
                    str(attrs.get("agent_stack.guardrail.name") or ""),
                    kind=str(attrs.get("agent_stack.guardrail.kind")
                             or ""),
                    tripwire=bool(attrs.get(
                        "agent_stack.guardrail.tripwire")))
            if event in ("unit.completed", "unit.failed"):
                self.record_unit_completed(
                    event.rsplit(".", 1)[-1],
                    execution_mode=str(
                        attrs.get("agent_stack.execution_mode") or ""))
            duration = span.get("duration_s")
            if duration is not None:
                self.record_duration(
                    duration,
                    execution_mode=str(
                        attrs.get("agent_stack.execution_mode") or ""),
                    gate=str(attrs.get("agent_stack.gate") or ""))
            rate = attrs.get("agent_stack.checker.disagreement_rate")
            if rate is not None:
                self.record_checker_panel({
                    "disagreement_rate": rate,
                    "topology": attrs.get(
                        "agent_stack.checker.topology", ""),
                    "conclusion": attrs.get(
                        "agent_stack.checker.conclusion", "")})
        return len(self._queue) - before

    # ── 发送面 ──────────────────────────────────────────────────────
    def _ensure_instruments(self):
        """建 provider/meter/instruments；SDK 缺失返回 None。只建一次。"""
        if self._instruments:
            return self._instruments
        if not self._sdk_resolved:
            self._sdk_resolved = True
            if self.sdk is None:
                self.sdk = _load_sdk()
        if not self.sdk:
            return None
        sdk = self.sdk
        resource = sdk["Resource"].create({"service.name": self.service})
        exporter_kw = {"endpoint": self.endpoint}
        if self.headers:
            exporter_kw["headers"] = self.headers
        self._exporter = ConfirmingExporter(
            sdk["OTLPMetricExporter"](**exporter_kw))
        exporter = self._exporter
        reader = sdk["PeriodicExportingMetricReader"](
            exporter,
            export_interval_millis=int(self.export_interval_ms),
            export_timeout_millis=int(self.timeout_s * 1000))
        provider = sdk["MeterProvider"](resource=resource,
                                        metric_readers=[reader])
        meter = provider.get_meter("agent_stack.otel_metrics")
        instruments = {}
        for name, kind, unit, description in INSTRUMENTS:
            create = (meter.create_counter if kind == "counter"
                      else meter.create_histogram)
            instruments[name] = create(name, unit=unit,
                                       description=description)
        self._provider = provider
        self._instruments = instruments
        return instruments

    def flush(self) -> MetricsResult:
        """发送队列。永不抛异常：失败进 result + obslog 留痕。"""
        rows, self._queue = self._queue, []
        if not rows:
            return MetricsResult("skipped", "empty_queue", points=0)
        if not self.enabled:
            obslog.counter("otel_metrics_skipped",
                           {"reason": "no_endpoint"})
            return MetricsResult("skipped", "no_endpoint",
                                 points=len(rows))
        try:
            instruments = self._ensure_instruments()
        except Exception as exc:  # noqa: swallow（管线建不起来不能拖垮主流程，原因进 result）
            return self._failed(rows, 0, f"sdk_init: {exc}")
        if instruments is None:
            obslog.counter("otel_metrics_degraded",
                           {"reason": "sdk_missing"})
            return MetricsResult(
                "degraded", "sdk_missing", points=len(rows),
                error="opentelemetry SDK 未安装；metrics 未发送"
                      "（pip install 'agent-stack[otel]'）")
        kinds = {name: kind for name, kind, _u, _d in INSTRUMENTS}
        if self._exporter is not None:
            self._exporter.results = []
        attempts = 0
        last_error = ""
        while attempts <= self.max_retries:
            attempts += 1
            try:
                if attempts == 1:
                    for name, value, attrs in rows:
                        instrument = instruments[name]
                        if kinds[name] == "counter":
                            instrument.add(value, attrs)
                        else:
                            instrument.record(value, attrs)
                flushed = self._provider.force_flush(
                    timeout_millis=int(self.timeout_s * 1000))
                if flushed is False:
                    raise RuntimeError("force_flush 超时未确认送达")
                if self._exporter is not None and any(
                        export_failed(r)
                        for r in self._exporter.results):
                    raise RuntimeError(
                        "OTLP metric exporter 返回 FAILURE"
                        "（collector 不可达/拒绝），不假报 sent")
                obslog.counter("otel_metrics_sent")
                return MetricsResult("sent", points=len(rows),
                                     attempts=attempts)
            except Exception as exc:  # noqa: swallow（有界重试后降级留痕，不阻塞主流程）
                last_error = str(exc)
                if attempts <= self.max_retries and self.backoff_s > 0:
                    self.sleep(self.backoff_s * attempts)
        return self._failed(rows, attempts, last_error)

    def _failed(self, rows, attempts, error) -> MetricsResult:
        obslog.counter("otel_metrics_failed")
        obslog.log_event(obslog.get_logger("otel_metrics"),
                         "otel_metrics_flush_failed",
                         points=len(rows), attempts=attempts,
                         error=error[:300])
        return MetricsResult("failed", "export_failed",
                             points=len(rows), attempts=attempts,
                             error=error)

    def shutdown(self) -> MetricsResult:
        """flush 残余并关 provider；关失败同样不抛。"""
        result = self.flush()
        if self._provider is not None:
            try:
                self._provider.shutdown()
            except Exception:  # noqa: swallow（关管线失败只留痕，进程退出路径不能炸）
                obslog.counter("otel_metrics_shutdown_failed")
            self._provider = None
            self._instruments = {}
        return result


__all__ = [
    "ENV_METRICS_ENDPOINT", "ENV_METRICS_HEADERS", "ENV_SERVICE",
    "INSTRUMENTS", "ConfirmingExporter", "export_failed",
    "parse_otlp_headers",
    "METRIC_CHECKER_DISAGREEMENT_RATE", "METRIC_CHECKER_DISAGREEMENTS",
    "METRIC_CHECKER_PANELS", "METRIC_GUARDRAIL_HITS",
    "METRIC_UNIT_COMPLETED", "METRIC_UNIT_DURATION",
    "MetricsResult", "OtelMetrics", "sdk_available",
]
