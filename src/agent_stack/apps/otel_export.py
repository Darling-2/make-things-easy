"""OpenTelemetry gen_ai 语义观测导出（纯 stdlib，协议复用不引 SDK）。

attempt ledger / unit events 是本系统自己的账；Phoenix、Langfuse 与
OTLP collector 认的是 OpenTelemetry span 与 gen_ai 语义约定
（gen_ai.operation.name / gen_ai.request.model /
gen_ai.usage.input_tokens / gen_ai.usage.output_tokens）。
本模块只做形状翻译：账本仍是事实源，导出是只读投影，删掉它系统照常跑。

trace_id/span_id 确定性生成：attempt span_id 由 attempt_id 派生
（无 id 的旧行回落稳定字段+行号，与旧导出兼容），同一账本重复
导出得到同一批 id，摄入端可去重。时间用账面真实时间：
attempt 的 ts_utc 是记账（结束）时刻，start = started_ts_utc 或
ts_utc - wall_s；unit event 的 ts 字符串/数值同样解析。账本没有
时间戳时不伪造 start/end（写 null），只有 wall_s 时给 duration。
spans_from_topic 补 unit 容器 span，attempt/event 的 parent 不悬空。
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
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


def _parse_ts_ns(value) -> int | None:
    """账面时间 → unix nano。认 ISO 字符串（带/不带时区，无时区按
    UTC——旧账 ts 多为本地 naive，偏差如实存在但不伪造）、epoch
    秒/毫秒/纳秒数值。解析不了返回 None。"""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        v = float(value)
        if v > 1e17:
            return int(v)
        if v > 1e14:
            return int(v * 1e3)
        if v > 1e11:
            return int(v * 1e6)
        return int(v * 1e9) if v > 0 else None
    if isinstance(value, str) and value.strip():
        text = value.strip().replace("Z", "+00:00")
        try:
            dt = datetime.fromisoformat(text)
        except ValueError:  # noqa: swallow（坏时间戳按缺失处理，不伪造）
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp() * 1e9)
    return None


def _times(row: dict) -> tuple[int | None, int | None, float | None]:
    """(start_ns, end_ns, duration_s)，只用账面真实时间推导。

    attempt：started_ts_utc 是开始；ts_utc 是记账（结束）时刻。
    两者都有用两者；只有结束+wall_s 时 start=end-wall；只有
    开始+wall_s 时 end=start+wall。旧字段 ts_unix_nano 视为开始。
    """
    wall = _num(row.get("wall_s"))
    start = _parse_ts_ns(row.get("started_ts_utc"))
    end = _parse_ts_ns(row.get("ts_utc"))
    if start is None and row.get("ts_unix_nano") is not None:
        start = _parse_ts_ns(row.get("ts_unix_nano"))
    if start is None and end is not None and wall is not None:
        start = end - int(wall * 1e9)
    if end is None and start is not None and wall is not None:
        end = start + int(wall * 1e9)
    duration = wall
    if duration is None and start is not None and end is not None:
        duration = max(0.0, (end - start) / 1e9)
    return start, end, duration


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
    attempt_id = str(row.get("attempt_id") or "")
    if attempt_id:
        # 身份派生：账本增删/重排不漂移，重复导出同 id。
        span_id = _hex(f"attempt|{topic}|{attempt_id}", 16)
        attrs["agent_stack.attempt_id"] = attempt_id
    else:
        material = "|".join(str(row.get(k) or "") for k in (
            "unit_id", "task_id", "gate", "kind", "spec_sha256")) + f"|{index}"
        span_id = _hex(f"attempt|{topic}|{material}", 16)
    start_ns, end_ns, duration = _times(row)
    return {
        "schema": SCHEMA,
        "trace_id": trace_id(topic or unit),
        "span_id": span_id,
        "parent_span_id": unit_span_id(topic, parent) if parent else (
            unit_span_id(topic, unit) if unit else None),
        "name": f"{attrs['gen_ai.operation.name']} {gate or unit}".strip(),
        "kind": "INTERNAL",
        "status": {"code": "ERROR" if failed else "OK",
                   "message": str(row.get("verdict") or "")},
        "start_time_unix_nano": start_ns,
        "end_time_unix_nano": end_ns,
        "duration_s": duration,
        "attributes": attrs,
        "events": [],
    }


def event_to_span(event: dict, *, topic: str = "", unit_id: str = "",
                  index: int = 0) -> dict:
    """一条 unit event → span event 形状的独立 span（无模型用量）。"""
    event = event or {}
    name = str(event.get("event") or event.get("type") or "event")
    start_ns = (_parse_ts_ns(event.get("ts_utc"))
                or _parse_ts_ns(event.get("ts"))
                or _parse_ts_ns(event.get("ts_unix_nano")))
    event_id = str(event.get("event_id") or event.get("id") or "")
    span_id = (_hex(f"event|{topic}|{unit_id}|{event_id}", 16)
               if event_id else
               _hex(f"event|{topic}|{unit_id}|{name}|{index}", 16))
    return {
        "schema": SCHEMA,
        "trace_id": trace_id(topic or unit_id),
        "span_id": span_id,
        "parent_span_id": unit_span_id(topic, unit_id) if unit_id else None,
        "name": name,
        "kind": "INTERNAL",
        "status": {"code": "ERROR" if "fail" in name or "error" in name
                   else "OK", "message": ""},
        "start_time_unix_nano": start_ns,
        "end_time_unix_nano": start_ns,
        "duration_s": 0.0 if start_ns is not None else None,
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
    attempts = read_attempts(root)
    spans = [attempt_to_span(r, topic=name, index=i)
             for i, r in enumerate(attempts)]
    unit_parents: dict[str, str] = {}
    for r in attempts:
        if r.get("unit_id"):
            unit_parents[str(r["unit_id"])] = str(r.get("parent_id") or "")
        if r.get("parent_id"):
            unit_parents.setdefault(str(r["parent_id"]), "")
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
                unit_parents.setdefault(unit, "")
    # 补 unit 容器 span：attempt/event 的 parent_span_id 指向这里，
    # 不悬空。时间取子 span 的真实 min/max，无子时间则 null 不伪造。
    containers = []
    for unit, parent in sorted(unit_parents.items()):
        sid = unit_span_id(name, unit)
        kids = [sp for sp in spans if sp.get("parent_span_id") == sid]
        starts = [sp["start_time_unix_nano"] for sp in kids
                  if sp.get("start_time_unix_nano") is not None]
        ends = [sp["end_time_unix_nano"] for sp in kids
                if sp.get("end_time_unix_nano") is not None]
        start_ns = min(starts) if starts else None
        end_ns = max(ends) if ends else None
        containers.append({
            "schema": SCHEMA,
            "trace_id": trace_id(name),
            "span_id": sid,
            "parent_span_id": (unit_span_id(name, parent)
                               if parent and parent in unit_parents
                               and parent != unit else None),
            "name": f"unit {unit}",
            "kind": "INTERNAL",
            "status": {"code": "ERROR" if any(
                sp["status"]["code"] == "ERROR" for sp in kids) else "OK",
                "message": ""},
            "start_time_unix_nano": start_ns,
            "end_time_unix_nano": end_ns,
            "duration_s": (max(0.0, (end_ns - start_ns) / 1e9)
                           if start_ns is not None and end_ns is not None
                           else None),
            "attributes": {"gen_ai.operation.name": "invoke_agent",
                           "agent_stack.topic": name,
                           "agent_stack.unit_id": unit,
                           "agent_stack.unit_container": True},
            "events": [],
        })
    return containers + spans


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
                        "spans": [_otlp_span(s, kv) for s in spans]}]}]}


def _otlp_span(s: dict, kv) -> dict:
    """单 span 的 OTLP 形状：时间/状态消息/父级有才写，不丢弃
    start/duration/status（旧版只留 trace/span/name/attrs）。"""
    out: dict = {
        "traceId": s["trace_id"],
        "spanId": s["span_id"],
        "name": s["name"],
        "kind": 1,
        "status": {"code": 2 if s["status"]["code"] == "ERROR" else 1},
        "attributes": kv(s.get("attributes") or {}),
    }
    if s.get("parent_span_id"):
        out["parentSpanId"] = s["parent_span_id"]
    if s.get("start_time_unix_nano") is not None:
        out["startTimeUnixNano"] = str(int(s["start_time_unix_nano"]))
    if s.get("end_time_unix_nano") is not None:
        out["endTimeUnixNano"] = str(int(s["end_time_unix_nano"]))
    elif (s.get("start_time_unix_nano") is not None
          and s.get("duration_s") is not None):
        out["endTimeUnixNano"] = str(
            int(s["start_time_unix_nano"] + s["duration_s"] * 1e9))
    message = (s.get("status") or {}).get("message")
    if message:
        out["status"]["message"] = str(message)
    return out
