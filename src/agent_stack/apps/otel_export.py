"""OpenTelemetry gen_ai 语义观测导出（纯 stdlib，协议复用不引 SDK）。

attempt ledger / unit events 是本系统自己的账；Phoenix、Langfuse 与
OTLP collector 认的是 OpenTelemetry span 与 gen_ai 语义约定
（gen_ai.operation.name / gen_ai.request.model /
gen_ai.usage.input_tokens / gen_ai.usage.output_tokens）。
本模块只做形状翻译：账本仍是事实源，导出是只读投影，删掉它系统照常跑。

trace_id/span_id 由 topic/unit/gate 等稳定字段 sha256 确定性生成：
同一账本重复导出得到同一批 id，摄入端可去重，父子关系可重建。
账本没有时间戳时不伪造 start/end（写 null），只有 wall_s 时给 duration。
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

SCHEMA = "otel_gen_ai_span_v1"


def _hex(material: str, n: int) -> str:
    return hashlib.sha256(material.encode("utf-8")).hexdigest()[:n]


def trace_id(topic: str) -> str:
    """一个 Topic 一条 trace（32 hex，OTel 形状）。"""
    return _hex(f"trace|{topic}", 32)


def unit_span_id(topic: str, unit_id: str) -> str:
    return _hex(f"unit|{topic}|{unit_id}", 16)


def _num(value):
    return value if isinstance(value, (int, float)) and not isinstance(
        value, bool) else None


def attempt_to_span(row: dict, *, topic: str = "", index: int = 0) -> dict:
    """一条 attempt 账 → 一个 gen_ai span。未知/缺失字段不伪造。"""
    row = row or {}
    unit = str(row.get("unit_id") or "")
    parent = str(row.get("parent_id") or "")
    model = str(row.get("model") or "")
    gate = str(row.get("gate") or row.get("kind") or row.get("phase") or "")
    ok = bool(row.get("verify_ok")) or str(
        row.get("verdict") or "").lower() in {"pass", "accept"}
    failed = str(row.get("verdict") or "").lower() in {
        "fail", "reject", "error"} or row.get("verify_ok") is False
    attrs: dict = {
        "gen_ai.operation.name": "chat" if model else "invoke_agent",
        "agent_stack.topic": topic,
        "agent_stack.unit_id": unit,
        "agent_stack.gate": gate,
    }
    if model:
        attrs["gen_ai.request.model"] = model
        attrs["gen_ai.response.model"] = model
    if row.get("model_family"):
        attrs["gen_ai.provider.name"] = str(row["model_family"])
    tokens_in, tokens_out = _num(row.get("tokens_in")), _num(
        row.get("tokens_out"))
    if tokens_in is not None:
        attrs["gen_ai.usage.input_tokens"] = int(tokens_in)
    if tokens_out is not None:
        attrs["gen_ai.usage.output_tokens"] = int(tokens_out)
    for src, dst in (("arm", "agent_stack.arm"),
                     ("shape", "agent_stack.shape"),
                     ("execution_mode", "agent_stack.execution_mode"),
                     ("confidence", "agent_stack.checker.confidence"),
                     ("evidence_coverage",
                      "agent_stack.checker.evidence_coverage"),
                     ("defect_fingerprint",
                      "agent_stack.defect_fingerprint"),
                     ("calls", "agent_stack.calls"),
                     ("tool_calls", "gen_ai.tool.call.count")):
        if row.get(src) is not None:
            attrs[dst] = row[src]
    material = "|".join(str(row.get(k) or "") for k in (
        "unit_id", "task_id", "gate", "kind", "spec_sha256")) + f"|{index}"
    return {
        "schema": SCHEMA,
        "trace_id": trace_id(topic or unit),
        "span_id": _hex(f"attempt|{topic}|{material}", 16),
        "parent_span_id": unit_span_id(topic, parent) if parent else (
            unit_span_id(topic, unit) if unit else None),
        "name": f"{attrs['gen_ai.operation.name']} {gate or unit}".strip(),
        "kind": "INTERNAL",
        "status": {"code": "ERROR" if failed else "OK",
                   "message": str(row.get("verdict") or "")},
        "start_time_unix_nano": _num(row.get("ts_unix_nano")),
        "duration_s": _num(row.get("wall_s")),
        "attributes": attrs,
        "events": [],
    }


def event_to_span(event: dict, *, topic: str = "", unit_id: str = "",
                  index: int = 0) -> dict:
    """一条 unit event → span event 形状的独立 span（无模型用量）。"""
    event = event or {}
    name = str(event.get("event") or event.get("type") or "event")
    return {
        "schema": SCHEMA,
        "trace_id": trace_id(topic or unit_id),
        "span_id": _hex(f"event|{topic}|{unit_id}|{name}|{index}", 16),
        "parent_span_id": unit_span_id(topic, unit_id) if unit_id else None,
        "name": name,
        "kind": "INTERNAL",
        "status": {"code": "ERROR" if "fail" in name or "error" in name
                   else "OK", "message": ""},
        "start_time_unix_nano": _num(event.get("ts_unix_nano")),
        "duration_s": None,
        "attributes": {"gen_ai.operation.name": "invoke_agent",
                       "agent_stack.topic": topic,
                       "agent_stack.unit_id": unit_id,
                       "agent_stack.event": name},
        "events": [],
    }


def spans_from_topic(topic_dir: Path | str, *, topic: str = "") -> list[dict]:
    """读一个 Topic 的 attempts.jsonl + 各 Unit events.jsonl → spans。"""
    from agent_stack.flow.attempt_ledger import read_attempts
    root = Path(topic_dir)
    name = topic or root.name
    spans = [attempt_to_span(r, topic=name, index=i)
             for i, r in enumerate(read_attempts(root))]
    for events_path in sorted(root.glob("units/*/events.jsonl")):
        unit = events_path.parent.name
        try:
            lines = events_path.read_text(encoding="utf-8").splitlines()
        except OSError:  # noqa: swallow（坏/缺事件文件跳过，attempt span 仍导出）
            continue
        for i, line in enumerate(lines):
            try:
                event = json.loads(line)
            except ValueError:  # noqa: swallow（坏行跳过，保留其余事件）
                continue
            if isinstance(event, dict):
                spans.append(event_to_span(event, topic=name,
                                           unit_id=unit, index=i))
    return spans


def export_jsonl(spans: list[dict], out: Path | str) -> int:
    """写 JSONL（一行一 span），Phoenix/Langfuse/自建摄入可直接读。"""
    path = Path(out)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        for span in spans:
            fh.write(json.dumps(span, ensure_ascii=False,
                                sort_keys=True) + "\n")
    return len(spans)


def otlp_payload(spans: list[dict], *, service: str = "agent-stack") -> dict:
    """OTLP/HTTP JSON 形状（resourceSpans），可 POST 给 collector。"""
    def kv(attrs: dict) -> list[dict]:
        out = []
        for k, v in attrs.items():
            if isinstance(v, bool):
                val = {"boolValue": v}
            elif isinstance(v, int):
                val = {"intValue": str(v)}
            elif isinstance(v, float):
                val = {"doubleValue": v}
            else:
                val = {"stringValue": str(v)}
            out.append({"key": k, "value": val})
        return out
    return {"resourceSpans": [{
        "resource": {"attributes": kv({"service.name": service})},
        "scopeSpans": [{"scope": {"name": "agent_stack.otel_export"},
                        "spans": [{
                            "traceId": s["trace_id"],
                            "spanId": s["span_id"],
                            "parentSpanId": s.get("parent_span_id") or "",
                            "name": s["name"],
                            "kind": 1,
                            "status": {"code": 2 if s["status"]["code"]
                                       == "ERROR" else 1},
                            "attributes": kv(s.get("attributes") or {}),
                        } for s in spans]}]}]}
