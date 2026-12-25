#!/usr/bin/env python3
"""metrics span 生产面（apps/otel_export.spans_from_topic，第二十八批）。

钉住的语义：checker 面板分歧率与 unit 终态的 span 只从账本已有
数据产出——nodes/<unit>/events.jsonl 的 unit.checker.panel 与
unit.completed/failed、topic 事件账 *.review 的 panel dict、
nodes/<unit>/unit.json 的终态 phase（事件缺失时补产）。缺失/
不合法不编造（分歧率越界不写属性、active_s=0 不写假耗时、
非终态 unit 不产终态 span），事件与记录按 (unit, outcome) 去重
不双计。metrics record_spans 据此真覆盖面板/终态/耗时三面，
关闭 hook 随收口真发送。真 SDK/collector 未联调，假模块钉形状。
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

from agent_stack.apps import otel_export as E  # noqa: E402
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


def write_json(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")


def write_jsonl(path: Path, rows) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(
        (r if isinstance(r, str) else json.dumps(r, ensure_ascii=False))
        + "\n" for r in rows), encoding="utf-8")


def build_topic(root: Path) -> None:
    """真实账本形状：F1 面板事件、终态事件、记录终态、topic panel。"""
    # u1：完成且有终态事件 + F1 面板事件（mode 即拓扑，无结论词）
    write_json(root / "nodes/u1/unit.json",
               {"unit_id": "u1", "phase": "COMPLETED",
                "execution_mode": "direct",
                "usage": {"calls": 3, "active_s": 12.5}})
    write_jsonl(root / "nodes/u1/events.jsonl", [
        {"event": "unit.checker.panel", "gate": "F1", "mode": "majority",
         "panel_calls": 3, "disagreement_rate": 0.3333},
        {"event": "unit.completed"},
        "not json at all",
    ])
    # u2：失败但没落终态事件（失败路径不都落事件），active_s 未记账
    write_json(root / "nodes/u2/unit.json",
               {"unit_id": "u2", "phase": "FAILED",
                "execution_mode": "standard",
                "failure_reason": "内部细节不外发",
                "usage": {"calls": 1, "active_s": 0}})
    # u3：非终态，不产终态 span
    write_json(root / "nodes/u3/unit.json",
               {"unit_id": "u3", "phase": "EXECUTING",
                "execution_mode": "standard", "usage": {"active_s": 5}})
    # u4：坏记录跳过
    (root / "nodes/u4").mkdir(parents=True, exist_ok=True)
    (root / "nodes/u4/unit.json").write_text("{broken", encoding="utf-8")
    # topic 事件账：审查 panel（一致 0 是真数）+ 坏分歧率 + 非 panel 事件
    write_jsonl(root / "events.jsonl", [
        {"event": "execute.review", "outcome": "pass", "target": "u1",
         "panel": {"conclusion": "pass", "topology": "mixture",
                   "disagreement_rate": 0.0, "valid_votes": 3,
                   "infra_votes": 0}},
        {"event": "plan.review", "outcome": "reject",
         "panel": {"conclusion": "reject", "topology": "majority",
                   "disagreement_rate": 1.7}},
        {"event": "topic.resumed"},
    ])


print("[A] spans_from_topic 生产面")
with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp) / "demo"
    build_topic(root)
    spans = E.spans_from_topic(root, topic="demo")
    by_event = {}
    for s in spans:
        by_event.setdefault(s["attributes"].get("agent_stack.event"),
                            []).append(s)
    check("F1 面板事件成 span 带分歧率/拓扑",
          len(by_event.get("unit.checker.panel", [])) == 1
          and by_event["unit.checker.panel"][0]["attributes"].get(
              "agent_stack.checker.disagreement_rate") == 0.3333
          and by_event["unit.checker.panel"][0]["attributes"].get(
              "agent_stack.checker.topology") == "majority",
          str(by_event.get("unit.checker.panel")))
    check("topic panel 事件成 span（0 分歧是真数）",
          len(by_event.get("execute.review", [])) == 1
          and by_event["execute.review"][0]["attributes"].get(
              "agent_stack.checker.disagreement_rate") == 0.0
          and by_event["execute.review"][0]["attributes"].get(
              "agent_stack.checker.conclusion") == "pass")
    bad = by_event.get("plan.review", [{}])[0]
    check("分歧率越界不写属性不编造",
          "agent_stack.checker.disagreement_rate"
          not in bad.get("attributes", {}), str(bad))
    check("非 panel topic 事件不展开", "topic.resumed" not in by_event)
    done = by_event.get("unit.completed", [])
    check("终态事件只产一条（记录不双计）", len(done) == 1, str(done))
    check("终态事件用记录补 mode 与真耗时",
          done and done[0]["attributes"].get(
              "agent_stack.execution_mode") == "direct"
          and done[0]["duration_s"] == 12.5
          and done[0]["attributes"].get(
              "agent_stack.terminal_source") == "event", str(done))
    failed = by_event.get("unit.failed", [])
    check("记录终态补产 failed span",
          len(failed) == 1
          and failed[0]["attributes"].get(
              "agent_stack.terminal_source") == "unit_record"
          and failed[0]["attributes"].get(
              "agent_stack.execution_mode") == "standard"
          and failed[0]["status"]["code"] == "ERROR", str(failed))
    check("active_s=0 不写假耗时、failure_reason 不外发",
          failed and failed[0]["duration_s"] is None
          and "内部细节" not in json.dumps(failed, ensure_ascii=False))
    check("非终态/坏记录不产终态 span",
          all(s["attributes"].get("agent_stack.unit_id") not in ("u3", "u4")
              for s in by_event.get("unit.completed", [])
              + by_event.get("unit.failed", [])))
    again = E.spans_from_topic(root, topic="demo")
    check("重复导出 span_id 确定性一致",
          [s["span_id"] for s in spans] == [s["span_id"] for s in again])

print("\n[B] metrics 派生真覆盖")
with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp) / "demo"
    build_topic(root)
    met = M.OtelMetrics()          # 无 endpoint：只验入队派生
    n = met.record_spans([P.typed_span(s)
                          for s in E.spans_from_topic(root, topic="demo")])
    queue = list(met._queue)
    by_name: dict = {}
    for name, value, attrs in queue:
        by_name.setdefault(name, []).append((value, attrs))
    check("面板计数 2（坏分歧率不计）",
          len(by_name.get(M.METRIC_CHECKER_PANELS, [])) == 2,
          str(by_name))
    check("分歧率直方图 [0.3333, 0.0]、有分歧 1",
          sorted(v for v, _a in
                 by_name.get(M.METRIC_CHECKER_DISAGREEMENT_RATE, []))
          == [0.0, 0.3333]
          and len(by_name.get(M.METRIC_CHECKER_DISAGREEMENTS, [])) == 1)
    outcomes = sorted(a.get("outcome") for _v, a in
                      by_name.get(M.METRIC_UNIT_COMPLETED, []))
    check("终态计数 completed+failed 各一", outcomes == ["completed",
          "failed"], str(outcomes))
    check("耗时直方图只记真耗时 12.5",
          [v for v, _a in by_name.get(M.METRIC_UNIT_DURATION, [])]
          == [12.5], str(by_name.get(M.METRIC_UNIT_DURATION)))
    check("派生点数与队列一致", n == len(queue) and n > 0, f"n={n}")

print("\n[C] 空账本不编造")
with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp) / "empty"
    root.mkdir()
    check("空 topic 零 span", E.spans_from_topic(root, topic="empty") == [])
    met = M.OtelMetrics()
    check("空 span 零派生点", met.record_spans([]) == 0)

print("\n[D] 关闭 hook 随收口真发送面板/终态点")
from agent_stack.contracts import TopicPhase  # noqa: E402
from agent_stack.store.topic import TopicStore, tag_for  # noqa: E402


def fake_metrics_sdk(sink):
    class _Resource:
        @staticmethod
        def create(attrs):
            return attrs

    class _Exporter:
        def __init__(self, endpoint=None):
            pass

    class _Reader:
        def __init__(self, exporter, export_interval_millis=None,
                     export_timeout_millis=None):
            pass

    class _Instrument:
        def __init__(self, name):
            self.name = name

        def add(self, value, attributes=None):
            sink.append((self.name, value, dict(attributes or {})))

        def record(self, value, attributes=None):
            sink.append((self.name, value, dict(attributes or {})))

    class _Meter:
        def create_counter(self, name, unit=None, description=None):
            return _Instrument(name)

        def create_histogram(self, name, unit=None, description=None):
            return _Instrument(name)

    class _Provider:
        def __init__(self, resource=None, metric_readers=None):
            pass

        def get_meter(self, name):
            return _Meter()

        def force_flush(self, timeout_millis=None):
            return True

        def shutdown(self):
            pass

    return {"OTLPMetricExporter": _Exporter,
            "MeterProvider": _Provider,
            "PeriodicExportingMetricReader": _Reader,
            "Resource": _Resource}


with tempfile.TemporaryDirectory() as tmp:
    store = TopicStore(Path(tmp) / "topics")
    store.create("demo", "目标：demo",
                 tag_for("external", submitted_by="tester",
                         request_id="req-mp", reply_to="telegram:42"))
    build_topic(store.dir("demo"))
    store.set_phase("demo", TopicPhase.CLOSED.value,
                    terminal_outcome="succeeded",
                    closed_reason="demo closed")
    sink: list = []
    met = M.OtelMetrics(endpoint="http://127.0.0.1:4318/v1/metrics",
                        sdk=fake_metrics_sdk(sink), sleep=lambda s: None)
    out = P.export_topic_on_close(
        store, "demo", pipeline=P.OtelPipeline(), metrics=met)
    names = [x[0] for x in sink]
    check("关闭 hook 发送成功且含面板/终态/耗时点",
          out["status"] == "sent"
          and names.count(M.METRIC_CHECKER_PANELS) == 2
          and names.count(M.METRIC_UNIT_COMPLETED) == 2
          and names.count(M.METRIC_UNIT_DURATION) == 1,
          f"out={out} names={names}")
    check("metrics 属性低基数（无 topic/unit_id）",
          all("topic" not in a and "unit_id" not in a
              for _n, _v, a in sink))

print(f"\n{'全部通过' if not _bad else '失败 ' + str(len(_bad))}"
      f"（{_ok} 项）")
sys.exit(1 if _bad else 0)
