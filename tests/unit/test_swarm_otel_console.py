#!/usr/bin/env python3
"""第十一批：OTel hook 注册 console/dashboard 关闭路径。

钉住的语义（与 scripts/flow.py 同口径）：
  * endpoint 未配置 → dashboard 不注册 hook、行为不变。
  * endpoint 配置 → dashboard 组合根注册 hook，console 关单
    （action close → finalize_topic）时导出一次并留痕。
  * 注册失败只警告不挡看板启动；--once 快照路径不注册。
真 SDK + 真 collector 未联调，假 SDK 只钉接线形状。
"""
from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
os.environ.pop("AGENT_STACK_OTEL_ENDPOINT", None)

from agent_stack.apps import console as CONSOLE  # noqa: E402
from agent_stack.apps import otel_pipeline as P  # noqa: E402
from agent_stack.flow import delivery_dispatch as DD  # noqa: E402
from agent_stack.store.topic import TopicStore, tag_for  # noqa: E402

_spec = importlib.util.spec_from_file_location(
    "agent_dashboard_otel_test", ROOT / "scripts" / "agent-dashboard.py")
assert _spec is not None and _spec.loader is not None
DASH = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(DASH)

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


def fake_sdk(sent):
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
            class Tracer:
                def start_as_current_span(self, span_name, attributes=None):
                    sent.append(span_name)
                    return _Span(span_name, attributes)
            return Tracer()

        def force_flush(self, timeout_millis=None):
            return True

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


def reset_hooks():
    DD.clear_topic_closed_hooks()
    P._REGISTERED_HOOK = None


def run_main(*argv):
    created = []

    class FakeServer:
        def __init__(self, address, handler):
            self.address = address
            self.served = False
            created.append(self)

        def serve_forever(self):
            self.served = True

    stdout, stderr = io.StringIO(), io.StringIO()
    with patch.object(sys, "argv",
                      ["agent-dashboard.py", "--port", "0", *argv]), \
            patch.object(DASH, "DashboardHTTPServer", FakeServer), \
            contextlib.redirect_stdout(stdout), \
            contextlib.redirect_stderr(stderr):
        rc = DASH.main()
    return rc, created, stdout.getvalue(), stderr.getvalue()


print("[A] endpoint 未配置：不注册、行为不变")
reset_hooks()
os.environ.pop("AGENT_STACK_OTEL_ENDPOINT", None)
check("未配置 helper 返回 False", DASH._register_otel_export_hook() is False)
check("未配置注册表为空", DD._TOPIC_CLOSED_HOOKS == [])
rc, created, _out, _err = run_main()
check("未配置 main 照常启动", rc == 0 and created and created[0].served)
check("未配置 main 后注册表仍为空", DD._TOPIC_CLOSED_HOOKS == [])

print("[B] endpoint 配置：注册 + console 关单导出")
reset_hooks()
sent: list[str] = []
with tempfile.TemporaryDirectory() as tmp:
    home = Path(tmp)
    os.environ["AGENT_STACK_TOPICS"] = str(home / "topics")
    os.environ["AGENT_STACK_DELIVERABLES"] = str(home / "deliverables")
    os.environ["AGENT_STACK_DELIVERY_OUTBOX"] = str(home / "outbox")
    os.environ["AGENT_STACK_OTEL_ENDPOINT"] = \
        "http://127.0.0.1:4318/v1/traces"
    store = TopicStore(home / "topics")
    tag = tag_for("external", submitted_by="tester",
                  request_id="req-console-close", reply_to="telegram:42")
    store.create("console-close", "目标：console 关单导出", tag)
    (store.dir("console-close") / "attempts.jsonl").write_text(
        json.dumps({"unit_id": "u1", "gate": "E1", "model": "m",
                    "tokens_in": 3}) + "\n", encoding="utf-8")
    with patch.object(P, "_load_sdk", lambda: fake_sdk(sent)):
        check("配置后 helper 注册成功",
              DASH._register_otel_export_hook() is True)
        check("重复注册去重",
              DASH._register_otel_export_hook() is False)
        result = CONSOLE.action(
            {"action": "close", "topic": "console-close",
             "reason": "人工终止"})
    check("console 关单成功", result.get("ok") is True, str(result))
    check("关单时 span 已发送", len(sent) >= 1, str(sent))
    events = [json.loads(x) for x in
              (store.dir("console-close") / "events.jsonl")
              .read_text(encoding="utf-8").splitlines() if x.strip()]
    hook_events = [e for e in events
                   if e.get("event") == "delivery.topic_closed_hook"]
    check("hook 事件留痕 sent",
          hook_events and hook_events[-1]["status"] == "sent",
          str(hook_events))
    check("marker 已写",
          (store.dir("console-close") / P.EXPORT_MARKER).is_file())
    os.environ.pop("AGENT_STACK_OTEL_ENDPOINT", None)

print("[C] 注册失败只警告、不挡启动")
reset_hooks()
os.environ["AGENT_STACK_OTEL_ENDPOINT"] = "http://127.0.0.1:4318/v1/traces"


def boom():
    raise RuntimeError("register exploded")


stderr = io.StringIO()
with patch.object(P, "register_export_hook", boom), \
        contextlib.redirect_stderr(stderr):
    check("注册抛错 helper 返回 False",
          DASH._register_otel_export_hook() is False)
check("注册失败警告进 stderr",
      "OTel 导出 hook 注册失败" in stderr.getvalue(), stderr.getvalue())
with patch.object(P, "register_export_hook", boom):
    rc, created, _out, err = run_main()
check("注册失败 main 仍启动", rc == 0 and created and created[0].served)
check("main 路径警告留痕", "OTel 导出 hook 注册失败" in err, err)
os.environ.pop("AGENT_STACK_OTEL_ENDPOINT", None)

print("[D] --once 快照路径不注册")
reset_hooks()
calls = []
with patch.object(DASH, "_register_otel_export_hook",
                  lambda: calls.append(1)), \
        patch.object(DASH, "snapshot", lambda: {"ok": True}):
    rc, created, out, _err = run_main("--once")
check("--once 正常输出", rc == 0 and json.loads(out) == {"ok": True})
check("--once 不注册 hook", calls == [] and not created)

reset_hooks()
print(f"\n通过 {_ok} / 失败 {len(_bad)}")
if _bad:
    print("失败项：" + ", ".join(_bad))
    sys.exit(1)
print("全部通过")
