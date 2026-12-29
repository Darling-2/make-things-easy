"""trajectory_row_v1：Q1 attempt ledger/events 与 S1 session/usage 同构导出。

导出器只做离线归一化，不调用模型、不补造缺失字段。Q1 与 S1 行都有相同的
顶层字段和 ``events``/``usage`` 结构，论文分析可按 run_id/task_id/arm 对齐。
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

TRAJECTORY_SCHEMA = "trajectory_row_v1"

_EVENT_KEYS = (
    "seq", "index", "type", "event", "role", "tool_name", "name",
    "status", "ts", "timestamp", "time", "content", "text", "summary",
    "error", "attempt_id", "run_id",
)
_USAGE_KEYS = (
    "tokens", "total_tokens", "input_tokens", "in_tok", "prompt_tokens",
    "output_tokens", "out_tok", "completion_tokens", "calls", "tool_calls",
    "duration_s", "wall_s", "active_s", "usage_source", "model",
    "supply_snapshot",
)


def _first(source: dict, keys: tuple[str, ...], default: Any = None) -> Any:
    for key in keys:
        value = source.get(key)
        if value not in (None, ""):
            return value
    return default


def _first_of(sources: list[dict], keys: tuple[str, ...],
              default: Any = None) -> Any:
    for source in sources:
        value = _first(source or {}, keys)
        if value not in (None, ""):
            return value
    return default


def _text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def normalize_event(event: Any, seq: int | None = None) -> dict:
    """把一条 Q1/S1 事件压成稳定事件 schema；未知字段不进入论文轨迹。"""
    if isinstance(event, str):
        return {"seq": seq, "type": "text", "text": event}
    if not isinstance(event, dict):
        return {"seq": seq, "type": "raw", "text": str(event)}
    out: dict[str, Any] = {"seq": event.get("seq", event.get("index", seq))}
    for key in _EVENT_KEYS:
        if key in event and event[key] is not None:
            out[key] = event[key]
    if "content" not in out and "message" in event:
        out["content"] = _text(event.get("message"))
    if "type" not in out and "event" in event:
        out["type"] = event["event"]
    return out


def normalize_usage(source: dict | None, *, fallback: dict | None = None) -> dict:
    merged = {**(fallback or {}), **(source or {})}
    usage: dict[str, Any] = {}
    for key in _USAGE_KEYS:
        if key in merged and merged[key] is not None:
            usage[key] = merged[key]
    tokens = _first(merged, ("tokens", "total_tokens"))
    input_tokens = _first(merged, ("input_tokens", "in_tok", "prompt_tokens"))
    output_tokens = _first(merged, ("output_tokens", "out_tok",
                                    "completion_tokens"))
    if tokens is None and input_tokens is not None and output_tokens is not None:
        tokens = int(input_tokens) + int(output_tokens)
    if tokens is not None:
        usage["tokens"] = tokens
    if input_tokens is not None:
        usage["input_tokens"] = input_tokens
    if output_tokens is not None:
        usage["output_tokens"] = output_tokens
    return usage


def _events_from(source: dict) -> list[dict]:
    raw = source.get("events") or source.get("messages") or source.get("steps")
    if isinstance(raw, dict):
        raw = raw.get("events") or raw.get("items") or []
    if not isinstance(raw, list):
        return []
    return [normalize_event(item, i) for i, item in enumerate(raw)]


def _base_row(*, arm: str, source_kind: str, task_id: str, run_id: str,
              attempt_id: str, sequence: int, source: dict,
              usage: dict, events: list[dict], result: dict | None) -> dict:
    result = result or {}
    metadata_keys = (
        "family", "difficulty", "k", "rep", "task_set_sha256", "git_head",
        "config_sha", "model_id", "model_version", "outcome",
    )
    metadata = {
        key: _first_of([source, result], (key,))
        for key in metadata_keys
    }
    return {
        "schema": TRAJECTORY_SCHEMA,
        "arm": arm,
        "source_kind": source_kind,
        "task_id": task_id,
        "run_id": run_id,
        "attempt_id": attempt_id,
        "sequence": sequence,
        "phase": _first(source, ("phase", "status", "terminal_phase"),
                        result.get("phase")),
        "status": _first(source, ("status", "outcome", "terminal_outcome"),
                         result.get("outcome")),
        **{key: value for key, value in metadata.items()
           if value not in (None, "")},
        "started_at": _first(source, ("started_at", "start_ts", "run_ts")),
        "ended_at": _first(source, ("ended_at", "end_ts", "finished_at")),
        "model": _first_of(
            [usage, source, result], ("model",)),
        "usage": usage,
        "events": events,
        "artifact_paths": source.get("artifact_paths")
        or result.get("artifact_paths") or [],
        "hidden_acceptance_passed": result.get(
            "hidden_acceptance_passed", source.get("hidden_acceptance_passed")),
        "passed": result.get("passed", source.get("passed")),
        "failure_reason": result.get("failure_reason",
                                     source.get("failure_reason", "")),
        "source_refs": source.get("source_refs") or [],
    }


def _attempts(ledger: Any) -> list[dict]:
    if isinstance(ledger, dict):
        ledger = ledger.get("attempts") or ledger.get("items") or []
    if not isinstance(ledger, list):
        return []
    return [item for item in ledger if isinstance(item, dict)]


def _scoped_attempt_events(all_events: list, attempt_id: str) -> list:
    """属于该 attempt 的事件；无 attempt_id 的事件视为全局事件保留。"""
    return [e for e in all_events
            if not isinstance(e, dict)
            or not e.get("attempt_id")
            or str(e.get("attempt_id")) == attempt_id]


def _q1_attempt_row(*, index: int, total: int, attempt: dict,
                    all_events: list, task_id: str, run_id: str,
                    usage: dict | None, result: dict | None) -> dict:
    """构造单个 Q1 attempt 轨迹行；非末轮剥离最终验收结论字段。"""
    attempt_id = str(_first(attempt, ("attempt_id", "id", "number"),
                            f"attempt-{index}"))
    scoped = _scoped_attempt_events(all_events, attempt_id)
    raw_usage = attempt.get("usage")
    attempt_usage = normalize_usage(
        raw_usage if isinstance(raw_usage, dict) else {}, fallback=usage)
    merged_result = dict(result or {})
    if index != total:
        merged_result.pop("hidden_acceptance_passed", None)
        merged_result.pop("passed", None)
    return _base_row(
        arm="Q1", source_kind="q1_attempt_ledger",
        task_id=str(task_id or attempt.get("task_id") or ""),
        run_id=str(run_id or attempt.get("run_id") or ""),
        attempt_id=attempt_id,
        sequence=int(attempt.get("sequence") or index),
        source={**attempt, **{k: v for k, v in (result or {}).items()
                              if k not in ("events", "usage")}},
        usage=attempt_usage, events=_events_from(
            {"events": scoped} if scoped else attempt),
        result=merged_result)


def q1_trajectory_rows(*, task_id: str = "", run_id: str = "",
                       attempt_ledger: Any = None, events: Any = None,
                       usage: dict | None = None,
                       result: dict | None = None) -> list[dict]:
    """Q1：每个 attempt 一行；无 ledger 时把 events/result 合成单行。"""
    ledger = _attempts(attempt_ledger)
    all_events = events if isinstance(events, list) else []
    if not ledger:
        ledger = [{"attempt_id": "attempt-1", "sequence": 1}]
    total = len(ledger)
    return [
        _q1_attempt_row(index=index, total=total, attempt=attempt,
                        all_events=all_events, task_id=task_id,
                        run_id=run_id, usage=usage, result=result)
        for index, attempt in enumerate(ledger, start=1)]


def s1_trajectory_rows(*, task_id: str = "", run_id: str = "",
                       session: dict | list | None = None,
                       usage: dict | None = None,
                       result: dict | None = None) -> list[dict]:
    """S1：一个会话一行；session 为列表时逐会话导出。"""
    sessions = session if isinstance(session, list) else [session or {}]
    rows: list[dict] = []
    for index, item in enumerate(sessions, start=1):
        if not isinstance(item, dict):
            item = {"messages": item}
        session_usage = normalize_usage(
            item.get("usage") if isinstance(item.get("usage"), dict) else {},
            fallback=usage)
        rows.append(_base_row(
            arm="S1", source_kind="s1_session_usage",
            task_id=str(task_id or item.get("task_id") or ""),
            run_id=str(run_id or item.get("run_id") or ""),
            attempt_id=str(item.get("session_id")
                           or item.get("id") or f"session-{index}"),
            sequence=int(item.get("sequence") or index),
            source=item, usage=session_usage,
            events=_events_from(item), result=result))
    return rows


def _record_task_id(record: dict) -> str:
    task = record.get("task")
    if isinstance(task, dict):
        return str(task.get("id") or task.get("task_id") or "")
    return str(record.get("task_id") or task or "")


def trajectory_rows_from_record(record: dict) -> list[dict]:
    """从 eval runs.jsonl 的一条 run/格记录导出；Q1/S1 自动分流。"""
    arm = str(record.get("arm") or "").upper()
    task_id = _record_task_id(record)
    if arm == "Q1" or record.get("attempt_ledger") is not None:
        return q1_trajectory_rows(
            task_id=task_id,
            run_id=str(record.get("run_id") or ""),
            attempt_ledger=record.get("attempt_ledger"),
            events=record.get("events"), usage=record, result=record)
    if arm == "S1" or record.get("session") is not None:
        return s1_trajectory_rows(
            task_id=task_id,
            run_id=str(record.get("run_id") or ""),
            session=record.get("session"), usage=record, result=record)
    return [_base_row(
        arm=arm or "unknown", source_kind="generic_run_record",
        task_id=task_id,
        run_id=str(record.get("run_id") or ""),
        attempt_id=str(record.get("attempt_id") or "attempt-1"),
        sequence=1, source=record, usage=normalize_usage(record),
        events=_events_from(record), result=record)]


def export_jsonl(records: list[dict], out_path: str | Path) -> int:
    path = Path(out_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    count = 0
    with path.open("w", encoding="utf-8") as handle:
        for record in records:
            for row in trajectory_rows_from_record(record):
                handle.write(json.dumps(row, ensure_ascii=False) + "\n")
                count += 1
    return count
