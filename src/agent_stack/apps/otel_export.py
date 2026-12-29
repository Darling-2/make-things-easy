"""OpenTelemetry gen_ai 语义观测导出（纯 stdlib，协议复用不引 SDK）。

attempt ledger / unit events 是本系统自己的账；Phoenix、Langfuse 与
OTLP collector 认的是 OpenTelemetry span 与 gen_ai 语义约定
（gen_ai.operation.name / gen_ai.request.model /
gen_ai.usage.input_tokens / gen_ai.usage.output_tokens）。
本模块只做形状翻译：账本仍是事实源，导出是只读投影，删掉它系统照常跑。

trace_id/span_id 确定性生成：attempt span_id 由 attempt_id 派生
（无 id 的旧行回落稳定字段+行号，与旧导出兼容），其余由
topic/unit/gate 等稳定字段 sha256 生成；同一账本重复导出得到
同一批 id，摄入端可去重，父子关系可重建。时间用账面真实时间：
attempt 的 ts_utc 是记账（结束）时刻，start = started_ts_utc 或
ts_utc - wall_s；unit event 的 ts 字符串/数值同样解析。账本没有
时间戳时不伪造 start/end（写 null），只有 wall_s 时给 duration。
spans_from_topic 补 unit 容器 span，attempt/event 的 parent 不悬空；
checker 面板分歧率与 unit 终态的 span 生产面也在 spans_from_topic
（第二十八批）：只从账本已有数据派生，缺失不编造，metrics 面
（apps/otel_metrics.record_spans）据此真覆盖四类指标。容器与
普通 event span 的 duration_s 写 None——record_spans 对任何带
duration 的 span 记耗时，容器跨度/event 瞬时值混进去会污染
耗时指标；真实耗时只认 attempt wall 与终态 active_s。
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


def _verdict_flags(row: dict) -> tuple[bool, bool]:
    ok = bool(row.get("verify_ok")) or str(
        row.get("verdict") or "").lower() in {"pass", "accept"}
    failed = str(row.get("verdict") or "").lower() in {
        "fail", "reject", "error"} or row.get("verify_ok") is False
    return ok, failed


def _base_span_attrs(row: dict, topic: str, unit: str, gate: str,
                     model: str) -> dict:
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
    return attrs


def _token_attrs(row: dict, attrs: dict) -> None:
    tokens_in, tokens_out = _num(row.get("tokens_in")), _num(
        row.get("tokens_out"))
    if tokens_in is not None:
        attrs["gen_ai.usage.input_tokens"] = int(tokens_in)
    if tokens_out is not None:
        attrs["gen_ai.usage.output_tokens"] = int(tokens_out)


def _passthrough_attrs(row: dict, attrs: dict) -> None:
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


def _assign_span_id(attrs: dict, *, topic: str, unit: str,
                   attempt_id: str, row: dict, index: int) -> str:
    if attempt_id:
        # 身份派生：账本增删/重排不漂移，重复导出同 id。
        span_id = _hex(f"attempt|{topic}|{attempt_id}", 16)
        attrs["agent_stack.attempt_id"] = attempt_id
        return span_id
    material = "|".join(str(row.get(k) or "") for k in (
        "unit_id", "task_id", "gate", "kind", "spec_sha256")) + f"|{index}"
    return _hex(f"attempt|{topic}|{material}", 16)


def attempt_to_span(row: dict, *, topic: str = "", index: int = 0) -> dict:
    """一条 attempt 账 → 一个 gen_ai span。未知/缺失字段不伪造。"""
    row = row or {}
    unit = str(row.get("unit_id") or "")
    parent = str(row.get("parent_id") or "")
    model = str(row.get("model") or "")
    gate = str(row.get("gate") or row.get("kind") or row.get("phase") or "")
    ok, failed = _verdict_flags(row)
    attrs = _base_span_attrs(row, topic, unit, gate, model)
    _token_attrs(row, attrs)
    _passthrough_attrs(row, attrs)
    attempt_id = str(row.get("attempt_id") or "")
    span_id = _assign_span_id(
        attrs, topic=topic, unit=unit, attempt_id=attempt_id,
        row=row, index=index)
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


def _valid_rate(value):
    """checker 分歧率只认 0–1 的真数；缺失/越界/布尔一律 None 不编造。"""
    rate = _num(value)
    return float(rate) if rate is not None and 0.0 <= rate <= 1.0 else None


def _checker_attrs(event: dict) -> dict:
    """从两种真实账本形状提 checker 面板属性（第二十八批生产面）：

    * topic 事件账 ``*.review`` 的 ``panel`` dict（review_loop 落账，
      PanelVerdict.to_dict 形状：disagreement_rate/topology/conclusion）；
    * unit 事件 ``unit.checker.panel`` 的顶层 ``disagreement_rate``
      + ``mode``（quad_runner F1 面板落账，mode 即拓扑名，无结论词）。
    分歧率不合法时不写该属性——metrics 派生据此跳过，不拿 0 冒充无分歧。
    """
    panel = event.get("panel") if isinstance(
        event.get("panel"), dict) else {}
    attrs: dict = {}
    rate = _valid_rate(panel.get("disagreement_rate",
                                 event.get("disagreement_rate")))
    if rate is not None:
        attrs["agent_stack.checker.disagreement_rate"] = rate
    topology = str(panel.get("topology") or event.get("mode") or "")
    if topology:
        attrs["agent_stack.checker.topology"] = topology
    conclusion = str(panel.get("conclusion") or "")
    if conclusion:
        attrs["agent_stack.checker.conclusion"] = conclusion
    for src, dst in (("valid_votes", "agent_stack.checker.valid_votes"),
                     ("infra_votes", "agent_stack.checker.infra_votes")):
        if _num(panel.get(src)) is not None:
            attrs[dst] = int(panel[src])
    return attrs


def event_to_span(event: dict, *, topic: str = "", unit_id: str = "",
                  index: int = 0) -> dict:
    """一条 unit/topic event → span event 形状的独立 span（无模型用量）。

    checker 面板事件（panel dict 或 unit.checker.panel）额外带
    disagreement_rate/topology/conclusion 属性，供 metrics 派生；
    账本没有的字段不写（见 _checker_attrs）。
    """
    event = event or {}
    name = str(event.get("event") or event.get("type") or "event")
    start_ns = (_parse_ts_ns(event.get("ts_utc"))
                or _parse_ts_ns(event.get("ts"))
                or _parse_ts_ns(event.get("ts_unix_nano")))
    event_id = str(event.get("event_id") or event.get("id") or "")
    span_id = (_hex(f"event|{topic}|{unit_id}|{event_id}", 16)
               if event_id else
               _hex(f"event|{topic}|{unit_id}|{name}|{index}", 16))
    attrs = {"gen_ai.operation.name": "invoke_agent",
             "agent_stack.topic": topic,
             "agent_stack.unit_id": unit_id,
             "agent_stack.event": name}
    if event.get("gate"):
        attrs["agent_stack.gate"] = str(event["gate"])
    attrs.update(_checker_attrs(event))
    conclusion = attrs.get("agent_stack.checker.conclusion", "")
    failed = ("fail" in name or "error" in name
              or conclusion in ("reject", "infra"))
    return {
        "schema": SCHEMA,
        "trace_id": trace_id(topic or unit_id),
        "span_id": span_id,
        "parent_span_id": unit_span_id(topic, unit_id) if unit_id else None,
        "name": name,
        "kind": "INTERNAL",
        "status": {"code": "ERROR" if failed else "OK",
                   "message": conclusion},
        "start_time_unix_nano": start_ns,
        "end_time_unix_nano": start_ns,
        # 瞬时事件不写 duration：0 会被 metrics 当真耗时样本。
        # 终态事件的真耗时由 spans_from_topic 用 active_s 补。
        "duration_s": None,
        "attributes": attrs,
        "events": [],
    }


_TERMINAL_PHASES = {"COMPLETED": "completed", "FAILED": "failed"}


def _unit_records(root: Path) -> dict:
    """nodes/<unit>/unit.json → {unit_id: record}；坏文件跳过不编造。"""
    records: dict = {}
    for path in sorted(root.glob("nodes/*/unit.json")):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):  # noqa: swallow（坏 unit 记录跳过，终态不猜）
            continue
        if isinstance(record, dict):
            records[str(record.get("unit_id") or path.parent.name)] = record
    return records


def _terminal_span(record: dict, *, topic: str, outcome: str) -> dict:
    """unit 记录终态 → unit.completed/failed span（事件缺失时补产）。

    只在 phase 已是 COMPLETED/FAILED 时由调用方产出；execution_mode
    与 usage.active_s 只在账本真有值时带（active_s 为 0 多半是未记账，
    不写假耗时）。failure_reason 不进 span，避免把自由文本外发。
    """
    unit = str(record.get("unit_id") or "")
    name = f"unit.{outcome}"
    attrs = {"gen_ai.operation.name": "invoke_agent",
             "agent_stack.topic": topic,
             "agent_stack.unit_id": unit,
             "agent_stack.event": name,
             "agent_stack.terminal_source": "unit_record"}
    if record.get("execution_mode"):
        attrs["agent_stack.execution_mode"] = str(record["execution_mode"])
    active = _num((record.get("usage") or {}).get("active_s")
                  if isinstance(record.get("usage"), dict) else None)
    return {
        "schema": SCHEMA,
        "trace_id": trace_id(topic or unit),
        "span_id": _hex(f"terminal|{topic}|{unit}|{outcome}", 16),
        "parent_span_id": unit_span_id(topic, unit) if unit else None,
        "name": name,
        "kind": "INTERNAL",
        "status": {"code": "ERROR" if outcome == "failed" else "OK",
                   "message": outcome},
        "start_time_unix_nano": None,
        "end_time_unix_nano": None,
        "duration_s": float(active) if active and active > 0 else None,
        "attributes": attrs,
        "events": [],
    }


def _read_events(path: Path) -> list:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:  # noqa: swallow（坏/缺事件文件跳过，其余 span 仍导出）
        return []
    events = []
    for line in lines:
        try:
            event = json.loads(line)
        except ValueError:  # noqa: swallow（坏行跳过，保留其余事件）
            continue
        if isinstance(event, dict):
            events.append(event)
    return events


def _collect_unit_parents(attempts: list, records: dict) -> dict:
    unit_parents: dict[str, str] = {}
    for r in attempts:
        if r.get("unit_id"):
            unit_parents[str(r["unit_id"])] = str(r.get("parent_id") or "")
        if r.get("parent_id"):
            unit_parents.setdefault(str(r["parent_id"]), "")
    for unit, record in records.items():
        parent = str(record.get("parent_id") or "")
        if unit not in unit_parents or parent:
            unit_parents[unit] = parent
        if parent:
            unit_parents.setdefault(parent, "")
    return unit_parents


def _unit_event_spans(root: Path, name: str, records: dict,
                      unit_parents: dict) -> tuple:
    seen_terminal: set = set()
    spans: list[dict] = []
    event_paths = sorted(set(root.glob("nodes/*/events.jsonl"))
                         | set(root.glob("units/*/events.jsonl")))
    for events_path in event_paths:
        unit_parents.setdefault(events_path.parent.name, "")
        unit = events_path.parent.name
        for i, event in enumerate(_read_events(events_path)):
            span = event_to_span(event, topic=name, unit_id=unit, index=i)
            outcome = str(event.get("event") or "").rsplit(".", 1)[-1]
            if event.get("event") in ("unit.completed", "unit.failed"):
                seen_terminal.add((unit, outcome))
                record = records.get(unit) or {}
                if record.get("execution_mode"):
                    span["attributes"]["agent_stack.execution_mode"] = str(
                        record["execution_mode"])
                if _TERMINAL_PHASES.get(str(record.get("phase") or "")) \
                        == outcome:
                    active = _num((record.get("usage") or {}).get(
                        "active_s") if isinstance(
                            record.get("usage"), dict) else None)
                    if active and active > 0:
                        span["duration_s"] = float(active)
                span["attributes"]["agent_stack.terminal_source"] = "event"
            spans.append(span)
    return spans, seen_terminal


def _panel_event_spans(root: Path, name: str,
                       unit_parents: dict) -> list[dict]:
    spans: list[dict] = []
    for i, event in enumerate(_read_events(root / "events.jsonl")):
        if not isinstance(event.get("panel"), dict):
            continue
        target = str(event.get("target") or "")
        if target:
            unit_parents.setdefault(target, "")
        spans.append(event_to_span(
            event, topic=name, unit_id=target, index=i))
    return spans


def _unit_container_spans(name: str, unit_parents: dict,
                          spans: list[dict]) -> list[dict]:
    # 补 unit 容器 span：attempt/event/终态的 parent_span_id 指向
    # 这里，不悬空。时间取子 span 的真实 min/max，无子时间则
    # null 不伪造；duration_s 写 None 防 metrics 把容器跨度
    # 当耗时样本（见模块头）。
    containers = []
    for unit, parent in sorted(unit_parents.items()):
        sid = unit_span_id(name, unit)
        kids = [sp for sp in spans if sp.get("parent_span_id") == sid]
        starts = [sp["start_time_unix_nano"] for sp in kids
                  if sp.get("start_time_unix_nano") is not None]
        ends = [sp["end_time_unix_nano"] for sp in kids
                if sp.get("end_time_unix_nano") is not None]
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
            "start_time_unix_nano": min(starts) if starts else None,
            "end_time_unix_nano": max(ends) if ends else None,
            "duration_s": None,
            "attributes": {"gen_ai.operation.name": "invoke_agent",
                           "agent_stack.topic": name,
                           "agent_stack.unit_id": unit,
                           "agent_stack.unit_container": True},
            "events": [],
        })
    return containers


def spans_from_topic(topic_dir: Path | str, *, topic: str = "") -> list[dict]:
    """一个 Topic 的账本 → spans（attempt + 事件 + unit 终态）。

    来源（第二十八批补齐生产面，此前 metrics 派生认的形状账本不产）：
    * attempts.jsonl → attempt span；
    * nodes/<unit>/events.jsonl（QuadStore 真实目录；旧 units/ 兼容）
      → unit 事件 span，含 unit.completed/failed 与
      unit.checker.panel（带 disagreement_rate 属性）；
    * topic 根 events.jsonl 里带 panel 的审查事件 → checker span
      （其余 topic 事件不展开，避免 trace 面无界膨胀）；
    * nodes/<unit>/unit.json 终态补产：phase 已 COMPLETED/FAILED
      但事件账没有对应 unit.completed/failed 时补一条终态 span
      （失败路径不都落终态事件，记录才是终态权威）；按
      (unit, outcome) 去重，事件与记录不双计，事件 span 用记录
      补 execution_mode 与真耗时（phase 与事件结局一致时）。
    """
    from agent_stack.flow.attempt_ledger import read_attempts
    root = Path(topic_dir)
    name = topic or root.name
    attempts = read_attempts(root)
    spans = [attempt_to_span(r, topic=name, index=i)
             for i, r in enumerate(attempts)]
    records = _unit_records(root)
    unit_parents = _collect_unit_parents(attempts, records)
    event_spans, seen_terminal = _unit_event_spans(
        root, name, records, unit_parents)
    spans.extend(event_spans)
    spans.extend(_panel_event_spans(root, name, unit_parents))
    for unit, record in sorted(records.items()):
        outcome = _TERMINAL_PHASES.get(str(record.get("phase") or ""))
        if outcome and (unit, outcome) not in seen_terminal:
            spans.append(_terminal_span(record, topic=name,
                                        outcome=outcome))
    containers = _unit_container_spans(name, unit_parents, spans)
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
