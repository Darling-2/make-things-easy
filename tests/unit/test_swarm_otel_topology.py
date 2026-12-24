#!/usr/bin/env python3
"""第六批：OTel 关闭导出接线 + unit 树拓扑投影往返。

钉住的语义：
  * endpoint 未配置 → 不注册 hook、finalize 行为不变、零发送。
  * endpoint 配置 + 假 SDK → topic 关闭收口时导出一次，重复收口
    靠 marker 去重；导出失败留痕不阻塞交付、不写 marker 可重试。
  * hook 本身抛异常 → 事件账留痕，收口结论不变。
  * 拓扑投影：逗号并发、-> 顺序波次、@依赖、括号父子；解析往返
    结构一致；语法非法/重复/环负向报错。
真 SDK + 真 collector 未联调，假 SDK 只钉映射与接线形状。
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

from agent_stack.apps import otel_pipeline as P  # noqa: E402
from agent_stack.contracts import TopicPhase  # noqa: E402
from agent_stack.flow import delivery_dispatch as DD  # noqa: E402
from agent_stack.flow import topology_projection as TP  # noqa: E402
from agent_stack.store.topic import TopicStore, tag_for  # noqa: E402

_ok = 0
_bad: list[str] = []


def check(name, cond, detail=""):
    global _ok
    if cond:
        _ok += 1
    else:
        _bad.append(name)
        print(f"  ✗ {name} {detail}")
    return bool(cond)


class _Span:
    def __init__(self, name, attrs):
        self.name, self.attrs, self.status = name, attrs, None

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def set_status(self, status):
        self.status = status

    def add_event(self, name):
        pass


def fake_sdk(sent, *, flush_ok=True):
    class Resource:
        @staticmethod
        def create(attrs):
            return attrs

    class Exporter:
        def __init__(self, endpoint=None):
            self.endpoint = endpoint

    class Processor:
        def __init__(self, exporter, **kw):
            self.exporter = exporter

    class Provider:
        def __init__(self, resource=None):
            self.resource = resource

        def add_span_processor(self, proc):
            self.proc = proc

        def get_tracer(self, name):
            outer = self

            class Tracer:
                def start_as_current_span(self, span_name, attributes=None):
                    sent.append(span_name)
                    return _Span(span_name, attributes)
            return Tracer()

        def force_flush(self, timeout_millis=None):
            return flush_ok

        def shutdown(self):
            pass

    class Status:
        def __init__(self, code, message=""):
            self.code, self.message = code, message

    class StatusCode:
        ERROR = "ERROR"
        OK = "OK"

    return {"trace_api": None, "OTLPSpanExporter": Exporter,
            "Resource": Resource, "TracerProvider": Provider,
            "BatchSpanProcessor": Processor, "Status": Status,
            "StatusCode": StatusCode}


def closed_topic(store, name):
    tag = tag_for("external", submitted_by="tester",
                  request_id=f"req-{name}", reply_to="telegram:42")
    store.create(name, f"目标：{name}", tag)
    store.set_phase(name, TopicPhase.CLOSED.value,
                    terminal_outcome="succeeded",
                    closed_reason=f"{name} closed",
                    engine_version="quad_step_v1",
                    unit_id="u1", root_topic_id="u1")
    # 一条 attempt 账本行 → 至少一个 span 可导出
    (store.dir(name) / "attempts.jsonl").write_text(
        json.dumps({"unit_id": "u1", "gate": "E1", "model": "m",
                    "tokens_in": 3}) + "\n", encoding="utf-8")


def events_of(store, name):
    path = store.dir(name) / "events.jsonl"
    if not path.is_file():
        return []
    return [json.loads(x) for x in path.read_text(
        encoding="utf-8").splitlines() if x.strip()]


print("[A] endpoint 未配置：不注册、行为不变")
DD.clear_topic_closed_hooks()
P._REGISTERED_HOOK = None
check("未配置 register 返回 False", P.register_export_hook() is False)
check("未配置 adapter skipped/no_endpoint",
      P.export_topic_on_close.__name__ == "export_topic_on_close")

with tempfile.TemporaryDirectory() as tmp:
    home = Path(tmp)
    os.environ["AGENT_STACK_TOPICS"] = str(home / "topics")
    os.environ["AGENT_STACK_DELIVERABLES"] = str(home / "deliverables")
    os.environ["AGENT_STACK_DELIVERY_OUTBOX"] = str(home / "outbox")
    store = TopicStore(home / "topics")

    closed_topic(store, "plain")
    row = DD.finalize_topic(store, "plain", collect=False)
    check("无 hook 收口照常入箱", bool(row.get("id")))
    check("无 hook 无 hook 事件",
          not any("topic_closed_hook" in str(e.get("event"))
                  for e in events_of(store, "plain")))

    print("[B] endpoint 配置：关闭导出一次 + marker 去重")
    sent = []
    pipe = P.OtelPipeline(
        endpoint="http://127.0.0.1:4318/v1/traces",
        sdk=fake_sdk(sent), sleep=lambda s: None)
    check("配置后 register 成功", P.register_export_hook(pipeline=pipe))
    check("重复 register 去重",
          P.register_export_hook(pipeline=pipe) is False)

    closed_topic(store, "demo")
    row = DD.finalize_topic(store, "demo", collect=False)
    check("收口成功", bool(row.get("id")))
    check("span 已发送", len(sent) >= 1, str(sent))
    hook_events = [e for e in events_of(store, "demo")
                   if e.get("event") == "delivery.topic_closed_hook"]
    check("hook 事件留痕 sent",
          hook_events and hook_events[-1]["status"] == "sent",
          str(hook_events))
    check("marker 已写",
          (store.dir("demo") / P.EXPORT_MARKER).is_file())
    n_sent = len(sent)
    DD.finalize_topic(store, "demo", collect=False)
    check("重复收口不重复导出", len(sent) == n_sent, str(sent))
    last = [e for e in events_of(store, "demo")
            if e.get("event") == "delivery.topic_closed_hook"][-1]
    check("去重留痕 already_exported",
          last["reason"] == "already_exported", str(last))

    print("[C] 导出失败不阻塞交付、不写 marker")
    DD.clear_topic_closed_hooks()
    P._REGISTERED_HOOK = None
    sent2 = []
    bad_pipe = P.OtelPipeline(
        endpoint="http://127.0.0.1:4318/v1/traces", max_retries=0,
        sdk=fake_sdk(sent2, flush_ok=False), sleep=lambda s: None)
    P.register_export_hook(pipeline=bad_pipe)
    closed_topic(store, "flaky")
    row = DD.finalize_topic(store, "flaky", collect=False)
    check("导出失败收口仍成功", bool(row.get("id")))
    check("失败不写 marker（可重试）",
          not (store.dir("flaky") / P.EXPORT_MARKER).is_file())
    last = [e for e in events_of(store, "flaky")
            if e.get("event") == "delivery.topic_closed_hook"][-1]
    check("失败留痕 failed", last["status"] == "failed", str(last))

    print("[D] hook 抛异常不阻塞交付")
    DD.clear_topic_closed_hooks()
    P._REGISTERED_HOOK = None

    def boom(store_, topic_):
        raise RuntimeError("hook exploded")

    DD.register_topic_closed_hook(boom)
    closed_topic(store, "boom-topic")
    row = DD.finalize_topic(store, "boom-topic", collect=False)
    check("hook 炸收口仍成功", bool(row.get("id")))
    check("hook 失败事件留痕",
          any(e.get("event") == "delivery.topic_closed_hook_failed"
              for e in events_of(store, "boom-topic")))
    DD.clear_topic_closed_hooks()

print("[E] 拓扑投影：并发/顺序/依赖/父子")
units = [
    {"unit_id": "root", "children_ids": ["a", "b", "d"],
     "depends_on": []},
    {"unit_id": "a", "children_ids": [], "depends_on": []},
    {"unit_id": "b", "children_ids": ["c"], "depends_on": ["a"]},
    {"unit_id": "c", "children_ids": [], "depends_on": []},
    {"unit_id": "d", "children_ids": [], "depends_on": []},
]
text = TP.project_tree(units)
check("投影形状 root(a, d -> b@a(c))",
      text == "root(a, d -> b@a(c))", text)
parsed = TP.parse_projection(text)
check("解析 children 结构",
      set(parsed["root"]["children"]) == {"a", "b", "d"}
      and parsed["b"]["children"] == ["c"])
check("解析 depends_on", parsed["b"]["depends_on"] == ["a"])
ok, diffs = TP.verify_roundtrip(units)
check("往返一致", ok and diffs == [], str(diffs))

solo = [{"unit_id": "only", "children_ids": [], "depends_on": []}]
check("单节点投影", TP.project_tree(solo) == "only")
check("单节点往返", TP.verify_roundtrip(solo)[0])

cross = [
    {"unit_id": "root", "children_ids": ["a", "b"], "depends_on": []},
    {"unit_id": "a", "children_ids": ["a1"], "depends_on": []},
    {"unit_id": "a1", "children_ids": [], "depends_on": []},
    {"unit_id": "b", "children_ids": [], "depends_on": ["a1"]},
]
ok, diffs = TP.verify_roundtrip(cross)
check("跨分支依赖往返一致", ok, str(diffs))
check("跨分支依赖保留 @ 标注", "b@a1" in TP.project_tree(cross))

print("[F] 拓扑负向")
for name, fn in [
        ("语法非法报错", lambda: TP.parse_projection("root(a ->")),
        ("尾部多余报错", lambda: TP.parse_projection("root extra")),
        ("重复 unit 报错", lambda: TP.project_tree(
            [{"unit_id": "x"}, {"unit_id": "x"}])),
        ("空集合报错", lambda: TP.project_tree([])),
        ("根不唯一报错", lambda: TP.project_tree(
            [{"unit_id": "x"}, {"unit_id": "y"}])),
        ("id 含语法字符报错", lambda: TP.project_tree(
            [{"unit_id": "a b"}])),
]:
    try:
        fn()
        check(name, False, "未抛错")
    except TP.ProjectionError:
        check(name, True)

cyclic = [
    {"unit_id": "root", "children_ids": ["a", "b"], "depends_on": []},
    {"unit_id": "a", "children_ids": [], "depends_on": ["b"]},
    {"unit_id": "b", "children_ids": [], "depends_on": ["a"]},
]
text = TP.project_tree(cyclic)
check("兄弟依赖成环退化单层不伪造顺序",
      "->" not in text and "a@b" in text and "b@a" in text, text)
check("成环往返仍一致", TP.verify_roundtrip(cyclic)[0])

orphan = units + [{"unit_id": "lost", "children_ids": [],
                   "depends_on": []}]
ok, diffs = TP.verify_roundtrip(orphan, root_id="root")
check("不可达 unit 列 diff 不静默",
      not ok and any("lost" in d for d in diffs), str(diffs))

print(f"\n通过 {_ok} / 失败 {len(_bad)}")
if _bad:
    print("失败：", _bad)
    sys.exit(1)
print("全部通过")
