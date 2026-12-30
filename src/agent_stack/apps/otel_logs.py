"""OTel logs 导出面（纯 stdlib OTLP/HTTP JSON）。

账本仍是事实源：本模块只把 llm calls、topic 事件、topic 审计等已有记录
翻译成 OTLP ``resourceLogs/scopeLogs/logRecords``。它不写账本、不补造
时间戳，也不伪造 trace/span 关联：

* attempt 行通过 ``otel_export.attempt_to_span`` 得到的确定性
  trace_id/span_id 关联；
* 事件行通过 ``otel_export.event_to_span`` 得到同一套 ID；
* 审计行只有在能匹配 attempt，或其 unit 容器 span 确实由
  ``spans_from_topic`` 生成时才写 span_id；只能确定 topic trace 时
  只写 trace_id；两者都不确定就省略字段。

发送纪律与 metrics/traces 一致：logs endpoint 显式配置才启用；未配置、
空队列都不发请求。collector 不可达、超时、非 2xx 或 OTLP partialSuccess
明确拒绝时，结果是 ``failed``，不写 sent。失败有界重试，恢复后由关闭
hook 的 marker 去重/下次收口重发。
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass, field
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from agent_stack.apps import otel_export
from agent_stack.apps.otel_metrics import parse_otlp_headers
from agent_stack.ports import obslog

ENV_LOGS_ENDPOINT = "AGENT_STACK_OTEL_LOGS_ENDPOINT"
ENV_LOGS_HEADERS = "AGENT_STACK_OTEL_LOGS_HEADERS"
ENV_SERVICE = "AGENT_STACK_OTEL_SERVICE"
ENV_AGENT_HEADERS = "AGENT_STACK_OTEL_HEADERS"
ENV_STANDARD_LOGS_ENDPOINT = "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT"
ENV_STANDARD_LOGS_HEADERS = "OTEL_EXPORTER_OTLP_LOGS_HEADERS"
ENV_STANDARD_GENERIC_ENDPOINT = "OTEL_EXPORTER_OTLP_ENDPOINT"
ENV_STANDARD_GENERIC_HEADERS = "OTEL_EXPORTER_OTLP_HEADERS"

SCOPE_NAME = "agent_stack.otel_logs"
SCOPE_VERSION = "1.0"

_TRACE_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_SPAN_ID_RE = re.compile(r"^[0-9a-f]{16}$")

_SEVERITIES = {
    "TRACE": (1, "TRACE"),
    "DEBUG": (5, "DEBUG"),
    "INFO": (9, "INFO"),
    "WARN": (13, "WARN"),
    "ERROR": (17, "ERROR"),
    "FATAL": (21, "FATAL"),
}

_ERROR_WORDS = ("fail", "error", "fatal", "exception", "reject", "denied")
_WARN_WORDS = ("warn", "block", "deny", "denied", "reject", "throttle",
               "rate_limit", "local_intercept")


def _clean_str(value, limit: int = 1024) -> str:
    if value is None:
        return ""
    return str(value).strip()[:limit]


def _int(value):
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, (int, float)) and math.isfinite(float(value)):
        return int(value)
    text = _clean_str(value, 64)
    if not text:
        return None
    try:
        return int(float(text))
    except (TypeError, ValueError):  # noqa: swallow（非数字属性不伪造）
        return None


def _number(value):
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, (int, float)) and math.isfinite(float(value)):
        return value
    return None


def _timestamp_ns(row: dict, keys: tuple[str, ...]) -> int | None:
    for key in keys:
        value = row.get(key)
        if value is not None:
            ns = otel_export._parse_ts_ns(value)  # noqa: SLF001（同包时间口径）
            if ns is not None:
                return ns
    return None


def _valid_hex_id(value: str, pattern: re.Pattern) -> str:
    text = str(value or "").strip().lower()
    return text if pattern.fullmatch(text) else ""


def severity_for(*, name: str = "", status: str = "", result: str = "",
                 ok=None, local: bool = False,
                 error_present: bool = False) -> tuple[int, str]:
    """按真实账本状态映射 OTLP severity；不因为有日志就一律 ERROR。"""
    haystack = " ".join((name, status, result)).lower()
    if ok is False or error_present or any(
            word in haystack for word in ("fail", "error", "fatal",
                                          "exception")):
        return _SEVERITIES["ERROR"]
    if local or any(word in haystack for word in _WARN_WORDS):
        return _SEVERITIES["WARN"]
    return _SEVERITIES["INFO"]


def _attributes(attrs: dict) -> dict:
    """只保留 OTLP 标量属性；嵌套 dict/list 不做自由文本序列化。"""
    out: dict = {}
    for key, value in (attrs or {}).items():
        key = str(key or "").strip()
        if not key or value is None:
            continue
        if isinstance(value, bool):
            out[key] = value
        elif isinstance(value, int):
            out[key] = value
        elif isinstance(value, float) and math.isfinite(value):
            out[key] = value
        elif isinstance(value, str):
            text = value.strip()
            if text:
                out[key] = text[:1024]
    return out


def _kv(attrs: dict) -> list[dict]:
    result = []
    for key, value in _attributes(attrs).items():
        if isinstance(value, bool):
            val = {"boolValue": value}
        elif isinstance(value, int):
            val = {"intValue": str(value)}
        elif isinstance(value, float):
            val = {"doubleValue": value}
        else:
            val = {"stringValue": value}
        result.append({"key": key, "value": val})
    return result


def build_log_record(*, body: str, timestamp_ns: int | None,
                     severity: tuple[int, str], attributes: dict,
                     trace_id: str = "", span_id: str = "") -> dict:
    record: dict = {
        "severityNumber": int(severity[0]),
        "severityText": severity[1],
        "body": {"stringValue": _clean_str(body, 4096) or severity[1]},
        "attributes": _kv(attributes),
    }
    if timestamp_ns is not None:
        record["timeUnixNano"] = str(int(timestamp_ns))
    trace = _valid_hex_id(trace_id, _TRACE_ID_RE)
    span = _valid_hex_id(span_id, _SPAN_ID_RE)
    if trace:
        record["traceId"] = trace
    if span:
        record["spanId"] = span
    return record


def log_from_span(span: dict) -> dict | None:
    """把已有 attempt/event span 投影成一条 log。

    容器 span 是为 trace 父子关系补的结构，不是一次真实事件；调用方应先
    过滤 ``agent_stack.unit_container``。时间优先结束时间（attempt 记账
    时刻），缺失时退回开始时间；两者都没有就不写时间字段。
    """
    if not isinstance(span, dict):
        return None
    attrs = dict(span.get("attributes") or {})
    attrs.setdefault("agent_stack.log_source", "topic_span")
    timestamp_ns = span.get("end_time_unix_nano") or \
        span.get("start_time_unix_nano")
    status = span.get("status") if isinstance(span.get("status"), dict) else {}
    name = _clean_str(span.get("name"), 256) or "event"
    message = _clean_str(status.get("message"), 512)
    body = f"{name}: {message}" if message else name
    severity = severity_for(
        name=name,
        status=_clean_str(status.get("code"), 32),
        result=message,
        ok=status.get("code") != "ERROR" if status.get("code") else None)
    trace_id = str(span.get("trace_id") or "")
    span_id = str(span.get("span_id") or "")
    return build_log_record(
        body=body,
        timestamp_ns=timestamp_ns,
        severity=severity,
        attributes=attrs,
        trace_id=trace_id,
        span_id=span_id)


def _call_ok(row: dict):
    ok = row.get("ok")
    if ok is None:
        return None
    if isinstance(ok, bool):
        return ok
    if isinstance(ok, (int, float)) and not isinstance(ok, bool):
        return ok != 0
    return str(ok).strip().lower() not in {"0", "false", "no", "error",
                                           "failed"}


def _error_class(err) -> str:
    text = _clean_str(err, 256)
    if text.startswith("__ERROR__"):
        text = text[len("__ERROR__"):].strip()
    if not text:
        return ""
    return text.split(":", 1)[0].split()[0][:32]


def logs_from_call_rows(rows, *, topic: str = "",
                        attempt_spans: dict | None = None,
                        source_file: str = "") -> list[dict]:
    """llm calls.jsonl 行 → logRecords。

    全局 calls 账本本身不带 topic；只有 attempt_id 能匹配当前 topic 的
    attempt span，或行内显式 topic 与调用上下文一致时才带 trace。匹配不到
    时不按导出目录猜 trace/span。错误原文不进属性（可能带 URL/密钥片段），
    只保留错误类别首 token。
    """
    attempt_spans = attempt_spans or {}
    records = []
    for index, row in enumerate(rows or []):
        if not isinstance(row, dict):
            continue
        aid = _clean_str(row.get("attempt_id"), 128)
        matched = attempt_spans.get(aid) if aid else None
        trace_id = str((matched or {}).get("trace_id") or "")
        span_id = str((matched or {}).get("span_id") or "")
        if not trace_id and topic:
            row_topic = _clean_str(
                row.get("topic") or row.get("topic_id"), 128)
            if row_topic == topic:
                trace_id = otel_export.trace_id(topic)
        model = _clean_str(row.get("served_model") or row.get("model"), 128)
        kind = _clean_str(row.get("kind"), 64) or "chat"
        error_class = _error_class(row.get("err"))
        ok = _call_ok(row)
        local = bool(row.get("local"))
        attrs = {
            "gen_ai.operation.name": "chat" if kind == "chat"
            else "invoke_agent",
            "gen_ai.request.model": model,
            "gen_ai.response.model": model,
            "gen_ai.provider.name": _clean_str(row.get("prov"), 64),
            "agent_stack.agent": _clean_str(row.get("agent"), 128),
            "agent_stack.call.kind": kind,
            "agent_stack.attempt_id": aid,
            "agent_stack.operation_id": _clean_str(
                row.get("operation_id"), 128),
            "agent_stack.operation_attempt": _int(
                row.get("operation_attempt")),
            "agent_stack.duration_ms": _number(row.get("ms")),
            "gen_ai.usage.input_tokens": _int(row.get("in_tok")),
            "gen_ai.usage.output_tokens": _int(row.get("out_tok")),
            "agent_stack.local_intercept": local,
            "agent_stack.probe": bool(row.get("probe")),
            "agent_stack.error_class": error_class,
            "agent_stack.log_source": "llm_calls",
            "agent_stack.source_file": Path(source_file).name
            if source_file else "",
        }
        if error_class:
            attrs["agent_stack.error_class"] = error_class
        status = "blocked" if local else (
            "failed" if ok is False else "succeeded" if ok is True
            else "completed")
        body = f"llm {kind} {model or 'unknown'} {status}".strip()
        if error_class:
            body = f"{body} ({error_class})"
        severity = severity_for(
            name="llm.call", result=error_class, ok=ok, local=local,
            error_present=bool(error_class))
        records.append(build_log_record(
            body=body,
            timestamp_ns=_timestamp_ns(row, ("ts", "ts_utc",
                                             "timestamp", "time")),
            severity=severity,
            attributes=attrs,
            trace_id=trace_id,
            span_id=span_id))
    return records


def _safe_relative_path(value) -> str:
    text = _clean_str(value, 512)
    if not text:
        return ""
    path = Path(text)
    if path.is_absolute() or ".." in path.parts:
        return ""
    return text


def _audit_name(row: dict, source_file: str) -> str:
    event = _clean_str(row.get("event"), 128)
    if event:
        return event
    action = _clean_str(row.get("action"), 128)
    if action:
        return f"audit.{action}"
    stem = Path(source_file).stem if source_file else "audit"
    return f"audit.{stem}"


def logs_from_audit_rows(rows, *, topic: str = "",
                         source_file: str = "",
                         attempt_spans: dict | None = None,
                         unit_span_ids: dict | None = None,
                         topic_scoped: bool = False) -> list[dict]:
    """transcripts/*.jsonl、human audit 等审计行 → logRecords。

    审计行的 ``at`` 等真实时间字段参与解析；没有时间就省略
    ``timeUnixNano``。自由文本 detail/reason 不进 OTLP 属性，避免把用户
    输入或可能的密钥/绝对路径外发。
    """
    attempt_spans = attempt_spans or {}
    unit_span_ids = unit_span_ids or {}
    records = []
    for index, row in enumerate(rows or []):
        if not isinstance(row, dict):
            continue
        name = _audit_name(row, source_file)
        unit_id = _clean_str(row.get("unit_id"), 128)
        aid = _clean_str(row.get("attempt_id"), 128)
        matched = attempt_spans.get(aid) if aid else None
        trace_id = str((matched or {}).get("trace_id") or "")
        span_id = str((matched or {}).get("span_id") or "")
        if not span_id and unit_id:
            span_id = str(unit_span_ids.get(unit_id) or "")
        if not trace_id and topic and topic_scoped:
            trace_id = otel_export.trace_id(topic)
        result = _clean_str(row.get("result"), 128)
        action = _clean_str(row.get("action"), 128)
        target = _clean_str(row.get("target"), 512)
        if Path(target).is_absolute():
            target = ""
        relative_path = _safe_relative_path(row.get("path"))
        attrs = {
            "agent_stack.log_source": "audit",
            "agent_stack.audit.event": name,
            "agent_stack.audit.action": action,
            "agent_stack.audit.result": result,
            "agent_stack.audit.target": target,
            "agent_stack.audit.path": relative_path,
            "agent_stack.audit.source_file": Path(source_file).name
            if source_file else "",
            "agent_stack.unit_id": unit_id,
            "agent_stack.attempt_id": aid,
        }
        body = " ".join(part for part in (name, result) if part).strip()
        severity = severity_for(name=name, result=result)
        records.append(build_log_record(
            body=body or name,
            timestamp_ns=_timestamp_ns(
                row, ("ts_utc", "ts", "timestamp", "at", "time")),
            severity=severity,
            attributes=attrs,
            trace_id=trace_id,
            span_id=span_id))
    return records


def _read_jsonl(path) -> list[dict]:
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError:  # noqa: swallow（缺文件由调用方按空来源处理）
        return []
    rows = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:  # noqa: swallow（坏行跳过，不丢整份日志）
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def _as_paths(value) -> list[Path]:
    if value is None:
        return []
    if isinstance(value, (str, Path)):
        values = [value]
    else:
        values = list(value)
    return [Path(v) for v in values if str(v or "").strip()]


def default_calls_path() -> Path:
    """默认 llm 账本；调用时解析 AGENT_STACK_HOME，不冻结在 import 期。"""
    from agent_stack.runtime.paths import hermes_dir
    return hermes_dir() / "state" / "llm" / "calls.jsonl"


def logs_from_topic(topic_dir, *, topic: str = "",
                    calls_paths=None, include_audit: bool = True,
                    audit_dirs=None) -> list[dict]:
    """一个 topic 的 span 事件 + 审计 + 可选 llm calls 派生日志。

    ``calls_paths`` 显式给文件时才读全局 llm 账本；topic 关闭 hook 仅在
    logs endpoint 已启用时解析默认路径。审计默认读
    ``<topic>/transcripts/*.jsonl``，也可追加其他审计目录。
    """
    root = Path(topic_dir)
    name = topic or root.name
    spans = otel_export.spans_from_topic(root, topic=name)

    attempt_spans: dict[str, dict] = {}
    unit_span_ids: dict[str, str] = {}
    for span in spans:
        attrs = span.get("attributes") if isinstance(
            span.get("attributes"), dict) else {}
        aid = _clean_str(attrs.get("agent_stack.attempt_id"), 128)
        if aid:
            attempt_spans[aid] = span
        unit_id = _clean_str(attrs.get("agent_stack.unit_id"), 128)
        if unit_id and attrs.get("agent_stack.unit_container") is True:
            unit_span_ids[unit_id] = str(span.get("span_id") or "")

    records = []
    for span in spans:
        attrs = span.get("attributes") if isinstance(
            span.get("attributes"), dict) else {}
        if attrs.get("agent_stack.unit_container") is True:
            continue
        record = log_from_span(span)
        if record is not None:
            records.append(record)

    if include_audit:
        audit_dirs = list(audit_dirs or []) + [root / "transcripts"]
        seen_files = set()
        for directory in audit_dirs:
            directory = Path(directory)
            if not directory.is_dir():
                continue
            for path in sorted(directory.glob("*.jsonl")):
                if path in seen_files:
                    continue
                seen_files.add(path)
                records.extend(logs_from_audit_rows(
                    _read_jsonl(path), topic=name, source_file=str(path),
                    attempt_spans=attempt_spans,
                    unit_span_ids=unit_span_ids, topic_scoped=True))

    for calls_path in _as_paths(calls_paths):
        records.extend(logs_from_call_rows(
            _read_jsonl(calls_path), topic=name,
            attempt_spans=attempt_spans, source_file=str(calls_path)))
    return records


def otlp_logs_payload(records, *, service: str = "agent-stack") -> dict:
    return {
        "resourceLogs": [{
            "resource": {
                "attributes": _kv({"service.name": service})},
            "scopeLogs": [{
                "scope": {"name": SCOPE_NAME, "version": SCOPE_VERSION},
                "logRecords": list(records or [])}],
        }],
    }


def normalize_logs_endpoint(raw: str) -> str:
    """校验并补齐 OTLP logs 路径。

    空串表示未配置；非 http(s) 或无 host 是配置错误。已显式给
    ``/v1/logs``、自定义 collector 路径或带 query 的 URL 不擅自改写。
    """
    value = _clean_str(raw, 2048)
    if not value:
        return ""
    parts = urlsplit(value)
    if parts.scheme not in {"http", "https"} or not parts.netloc:
        raise ValueError(f"logs endpoint 必须是 http(s) URL：{value!r}")
    path = parts.path or ""
    if path in {"", "/"}:
        path = "/v1/logs"
    elif path.endswith("/v1"):
        path = f"{path}/logs"
    return urlunsplit((parts.scheme, parts.netloc, path,
                       parts.query, ""))


def _env_first(*names: str) -> str:
    for name in names:
        value = os.environ.get(name, "")
        if value.strip():
            return value.strip()
    return ""


def endpoint_from_env() -> str:
    return _env_first(ENV_LOGS_ENDPOINT, ENV_STANDARD_LOGS_ENDPOINT,
                      ENV_STANDARD_GENERIC_ENDPOINT)


def headers_from_env() -> dict:
    raw = _env_first(ENV_LOGS_HEADERS, ENV_STANDARD_LOGS_HEADERS,
                     ENV_AGENT_HEADERS, ENV_STANDARD_GENERIC_HEADERS)
    return parse_otlp_headers(raw)


@dataclass
class LogExportResult:
    status: str
    reason: str = ""
    records: int = 0
    attempts: int = 0
    http_status: int | None = None
    error: str = ""


@dataclass
class OtelLogs:
    """纯 stdlib OTLP logs 发送器。

    endpoint 为空且无配置错误时 ``enabled=False``；配置非法时保留
    ``config_error``，export 不发请求并返回 failed/config_invalid。
    """

    endpoint: str = ""
    service: str = ""
    headers: object = None
    timeout_s: float = 10.0
    max_retries: int = 2
    backoff_s: float = 0.5
    sleep: object = field(default=time.sleep, repr=False)
    config_error: str = field(default="", repr=False)

    def __post_init__(self):
        if not self.endpoint:
            self.endpoint = endpoint_from_env()
        if not self.service:
            self.service = os.environ.get(
                ENV_SERVICE, "agent-stack").strip() or "agent-stack"
        if self.headers is None:
            self.headers = headers_from_env()
        self.headers = parse_otlp_headers(self.headers)
        try:
            self.timeout_s = float(self.timeout_s)
            if self.timeout_s <= 0:
                raise ValueError("timeout_s must be positive")
        except (TypeError, ValueError):  # noqa: swallow（坏超时转配置失败）
            self.config_error = "timeout_s 必须是正数"
            self.timeout_s = 10.0
        try:
            self.max_retries = max(0, int(self.max_retries))
        except (TypeError, ValueError):  # noqa: swallow（坏重试次数转配置失败）
            self.config_error = "max_retries 必须是非负整数"
            self.max_retries = 2
        if not self.config_error:
            try:
                self.endpoint = normalize_logs_endpoint(self.endpoint)
            except ValueError as exc:
                self.config_error = str(exc)

    @property
    def configured(self) -> bool:
        """是否存在显式配置（含非法配置）；非法配置也要在 hook 中可见。"""
        return bool(self.endpoint) or bool(self.config_error)

    @property
    def enabled(self) -> bool:
        return self.configured and not self.config_error

    def _ack(self, body: bytes) -> None:
        if not body:
            return
        try:
            data = json.loads(body.decode("utf-8", "replace"))
        except (UnicodeDecodeError, json.JSONDecodeError):  # noqa: swallow（2xx 但响应非 JSON：OTLP 空 ack 可接受）
            return
        if not isinstance(data, dict):
            return
        partial = data.get("partialSuccess")
        if not isinstance(partial, dict):
            return
        rejected = partial.get("rejectedLogRecords")
        message = _clean_str(partial.get("errorMessage"), 512)
        try:
            rejected_count = int(rejected or 0)
        except (TypeError, ValueError):  # noqa: swallow（坏 rejected 计数按 0，errorMessage 仍可判定）
            rejected_count = 0
        if rejected_count > 0 or message:
            raise RuntimeError(
                f"OTLP logs partialSuccess rejected={rejected_count}: "
                f"{message or 'unknown'}")

    def _post_once(self, payload: dict) -> int:
        data = json.dumps(
            payload, ensure_ascii=False, separators=(",", ":")).encode(
                "utf-8")
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        headers.update(self.headers)
        request = urllib.request.Request(
            self.endpoint, data=data, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(
                    request, timeout=self.timeout_s) as response:
                status = int(getattr(response, "status", None)
                             or response.getcode())
                if not 200 <= status < 300:
                    raise OSError(f"HTTP {status}")
                self._ack(response.read())
                return status
        except urllib.error.HTTPError as exc:
            try:
                with exc:
                    exc.read()
            except Exception:  # noqa: swallow（错误体读取失败不改变状态码）
                pass
            error = OSError(f"HTTP {exc.code}")
            error.http_status = exc.code  # type: ignore[attr-defined]
            raise error from exc

    def _failed(self, records: int, attempts: int, error: str,
                http_status: int | None = None) -> LogExportResult:
        obslog.counter("otel_logs_failed")
        obslog.log_event(
            obslog.get_logger("otel_logs"),
            "otel_logs_export_failed",
            records=records, attempts=attempts, error=error[:300])
        return LogExportResult(
            "failed", "export_failed", records=records,
            attempts=attempts, http_status=http_status,
            error=error[:300])

    def export(self, records) -> LogExportResult:
        """发送一批 log records；永不抛异常。

        空队列与未配置都是 skipped，不产生网络请求；最终失败返回
        failed，调用方不应写成功 marker。
        """
        rows = list(records or [])
        if self.config_error:
            return LogExportResult(
                "failed", "config_invalid", records=len(rows),
                error=self.config_error)
        if not rows:
            return LogExportResult("skipped", "empty_queue", records=0)
        if not self.endpoint:
            obslog.counter("otel_logs_skipped", {"reason": "no_endpoint"})
            return LogExportResult(
                "skipped", "no_endpoint", records=len(rows))
        payload = otlp_logs_payload(rows, service=self.service)
        attempts = 0
        last_error = ""
        last_http_status: int | None = None
        while attempts <= self.max_retries:
            attempts += 1
            try:
                status = self._post_once(payload)
                obslog.counter("otel_logs_sent",
                              {"records": len(rows)})
                return LogExportResult(
                    "sent", records=len(rows), attempts=attempts,
                    http_status=status)
            except Exception as exc:  # noqa: swallow（有界重试后失败留痕）
                last_error = str(exc)
                last_http_status = getattr(exc, "http_status", None)
                if attempts <= self.max_retries and self.backoff_s > 0:
                    self.sleep(self.backoff_s * attempts)
        return self._failed(len(rows), attempts, last_error,
                           last_http_status)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="把 topic/llm calls/审计账本派生为 OTLP logs 并导出")
    parser.add_argument("topic_dir", nargs="?", default="",
                        help="Topic 目录（含 attempts/events/transcripts）")
    parser.add_argument("--topic", default="", help="topic 名（默认目录名）")
    parser.add_argument("--calls-jsonl", action="append", default=[],
                        help="llm calls.jsonl 路径，可重复")
    parser.add_argument("--audit-jsonl", action="append", default=[],
                        help="额外审计 JSONL 路径，可重复")
    parser.add_argument("--include-default-calls", action="store_true",
                        help="读取当前 AGENT_STACK_HOME 下默认 calls.jsonl")
    parser.add_argument("--endpoint", default="",
                        help="OTLP logs endpoint；也可由 "
                             "AGENT_STACK_OTEL_LOGS_ENDPOINT 配置")
    parser.add_argument("--service", default="")
    parser.add_argument("--timeout-s", type=float, default=10.0)
    parser.add_argument("--max-retries", type=int, default=2)
    parser.add_argument("--dry-run", action="store_true",
                        help="只输出 payload，不发网络请求")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        calls_paths = list(args.calls_jsonl)
        if args.include_default_calls:
            calls_paths.append(str(default_calls_path()))
        audit_paths = list(args.audit_jsonl)
        topic_dir = Path(args.topic_dir) if args.topic_dir else None
        topic = args.topic or (topic_dir.name if topic_dir else "")

        records = []
        if topic_dir is not None:
            records.extend(logs_from_topic(
                topic_dir, topic=topic, calls_paths=calls_paths))
        else:
            for calls_path in calls_paths:
                records.extend(logs_from_call_rows(
                    _read_jsonl(calls_path), topic=topic,
                    source_file=calls_path))
            for audit_path in audit_paths:
                records.extend(logs_from_audit_rows(
                    _read_jsonl(audit_path), topic=topic,
                    source_file=audit_path))

        sender = OtelLogs(
            endpoint=args.endpoint, service=args.service,
            timeout_s=args.timeout_s, max_retries=args.max_retries)
        if args.dry_run:
            print(json.dumps(
                otlp_logs_payload(records, service=sender.service),
                ensure_ascii=False, indent=2))
            return 0
        result = sender.export(records)
        print(json.dumps(asdict(result), ensure_ascii=False))
        return 0 if result.status in {"sent", "skipped"} else 1
    except OSError as exc:
        print(json.dumps({
            "status": "failed", "reason": "input_file_missing",
            "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2


__all__ = [
    "ENV_LOGS_ENDPOINT", "ENV_LOGS_HEADERS", "ENV_SERVICE",
    "LogExportResult", "OtelLogs", "build_log_record",
    "default_calls_path", "endpoint_from_env", "headers_from_env",
    "logs_from_audit_rows", "logs_from_call_rows", "logs_from_topic",
    "log_from_span", "main", "normalize_logs_endpoint",
    "otlp_logs_payload", "severity_for",
]


if __name__ == "__main__":
    raise SystemExit(main())
