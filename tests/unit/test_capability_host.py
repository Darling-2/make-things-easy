#!/usr/bin/env python3
"""能力宿主（`runtime/capability_host.py`）的行为测试。

钉住五件事：
  [A] 缺省/缺文件 = 全内置保底，行为不变；坏配置抛错不猜；
  [B] prefer_external：探活通过才用外部；失败回内置并写明 fallback 原因；
  [C] external_only：探活失败 → unavailable，不偷偷用内置；
  [D] 不可信任务除非显式允许，否则拒绝外部；
  [E] CLI 探活看真实版本与 pin 状态（drift 是警告，不拦）。

全程离线：HTTP 探活只连本机临时端口；CLI 用当前 Python 解释器。
"""
from __future__ import annotations

import http.server
import json
import os
import platform
import sys
import tempfile
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.runtime import capability_host as CH  # noqa: E402

_ok = 0
_bad: list[str] = []


def check(name, cond, detail=""):  # noqa: dup（能力宿主测试自包含断言计数器，独立直跑）
    global _ok
    if cond:
        _ok += 1
        print(f"  ✓ {name}")
    else:
        _bad.append(name)
        print(f"  ✗ {name}：{detail}")


class _Handler(http.server.BaseHTTPRequestHandler):
    state = {"code": 200, "hits": 0}

    def do_GET(self):  # noqa: N802
        type(self).state["hits"] += 1
        code = int(type(self).state["code"])
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b'{"ok":true}' if code < 400 else b'{"error":"down"}')

    def log_message(self, *a):  # no noise
        return


srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
port = srv.server_address[1]
threading.Thread(target=srv.serve_forever, daemon=True).start()
URL = f"http://127.0.0.1:{port}/v1/models"


def http_binding(mode, **kw):
    b = {"mode": mode, "external": "magpie", "builtin": "direct",
         "probe": {"kind": "http", "url": URL, "timeout_s": 1.0}}
    b.update(kw)
    return b


try:
    print("\n[A] 缺省与配置校验")
    CH.clear_cache()
    old_override = CH.CAPABILITIES_FILE
    with tempfile.TemporaryDirectory() as td:
        CH.CAPABILITIES_FILE = Path(td) / "missing.json"
        r = CH.resolve("model.supply")
        check("缺文件 → 内置保底", r["kind"] == "builtin" and not r["fallback"], r)
        check("缺文件原因=unconfigured", r["reason"] == "unconfigured", r)

        bad = Path(td) / "bad.json"
        bad.write_text('{"bindings":{"model.supply":{"mode":"weird"}}}',
                       encoding="utf-8")
        CH.CAPABILITIES_FILE = bad
        try:
            CH.load_bindings()
            check("未知 mode 抛错", False, "没抛")
        except CH.CapabilityConfigError as exc:
            check("未知 mode 抛错", "mode" in str(exc), str(exc))

        bad.write_text('{"bindings":{"model.supply":{"mode":"prefer_external"}}}',
                       encoding="utf-8")
        try:
            CH.load_bindings()
            check("prefer_external 缺 external 抛错", False, "没抛")
        except CH.CapabilityConfigError as exc:
            check("prefer_external 缺 external 抛错", "external" in str(exc),
                  str(exc))

        good = Path(td) / "good.json"
        good.write_text(json.dumps({"bindings": {
            "model.supply": http_binding("prefer_external")}}), encoding="utf-8")
        CH.CAPABILITIES_FILE = good
        CH.clear_cache()
        _Handler.state["code"] = 200
        r = CH.resolve("model.supply")
        check("从文件读取并解析成功", r["kind"] == "external"
              and r["provider"] == "magpie", r)
    CH.CAPABILITIES_FILE = old_override
    CH.clear_cache()

    print("\n[B] prefer_external 与降级")
    b = {"model.supply": http_binding("prefer_external")}
    _Handler.state.update(code=200, hits=0)
    CH.clear_cache()
    r = CH.resolve("model.supply", bindings=b)
    check("探活通过 → 外部", r["kind"] == "external" and r["provider"] == "magpie"
          and not r["fallback"] and r["reason"] == "probe_ok", r)
    hits1 = _Handler.state["hits"]
    CH.resolve("model.supply", bindings=b)
    check("缓存命中不重复探活", _Handler.state["hits"] == hits1,
          f"{hits1}→{_Handler.state['hits']}")

    _Handler.state["code"] = 503
    CH.clear_cache()
    r = CH.resolve("model.supply", bindings=b)
    check("探活失败（503）→ 内置保底", r["kind"] == "builtin"
          and r["provider"] == "direct", r)
    check("降级写明 fallback=True", r["fallback"] is True, r)
    check("降级原因含 probe_failed", "probe_failed" in r["reason"], r["reason"])
    check("probe 明细保留 503", (r.get("probe") or {}).get("status") == 503,
          r.get("probe"))
    prov = CH.provenance(r)
    check("provenance 带 provider/kind/fallback/reason",
          prov["provider"] == "direct" and prov["kind"] == "builtin"
          and prov["fallback"] is True and "probe_failed" in prov["reason"],
          prov)

    # 不可达端口
    dead = {"model.supply": http_binding(
        "prefer_external", probe={"kind": "http",
                                  "url": "http://127.0.0.1:1/v1/models",
                                  "timeout_s": 0.3})}
    CH.clear_cache()
    r = CH.resolve("model.supply", bindings=dead)
    check("连不上 → 内置保底", r["kind"] == "builtin" and r["fallback"] is True, r)

    print("\n[C] external_only 不偷偷保底")
    b2 = {"model.supply": http_binding("external_only")}
    _Handler.state["code"] = 503
    CH.clear_cache()
    r = CH.resolve("model.supply", bindings=b2)
    check("external_only 探活失败 → unavailable", r["kind"] == "unavailable"
          and r["provider"] == "" and r["fallback"] is False, r)
    check("unavailable 原因可审计", r["reason"].startswith("probe_failed"), r)
    _Handler.state["code"] = 200
    CH.clear_cache()
    r = CH.resolve("model.supply", bindings=b2)
    check("external_only 恢复后回到外部", r["kind"] == "external", r)

    print("\n[D] builtin_only 与信任门槛")
    b3 = {"model.supply": http_binding("builtin_only")}
    _Handler.state["code"] = 200
    CH.clear_cache()
    r = CH.resolve("model.supply", bindings=b3)
    check("builtin_only 永远内置", r["kind"] == "builtin"
          and r["reason"] == "mode=builtin_only", r)
    rows = CH.matrix(bindings=b3, force_probe=True)
    check("matrix 附带外部探活诊断", rows and (rows[0].get("probe") or {}).get("ok"),
          rows)

    b4 = {"model.supply": http_binding("prefer_external",
                                       untrusted_allowed=False)}
    CH.clear_cache()
    r = CH.resolve("model.supply", trust="untrusted", bindings=b4)
    check("不可信任务拒绝低信任外部 → 内置", r["kind"] == "builtin"
          and r["fallback"] and r["reason"] == "trust_refused", r)
    b5 = {"model.supply": http_binding("prefer_external",
                                       untrusted_allowed=True)}
    CH.clear_cache()
    r = CH.resolve("model.supply", trust="untrusted", bindings=b5)
    check("显式允许时不可信任务可用外部", r["kind"] == "external", r)
    b6 = {"model.supply": http_binding("external_only",
                                       untrusted_allowed=False)}
    CH.clear_cache()
    r = CH.resolve("model.supply", trust="untrusted", bindings=b6)
    check("external_only + 不可信 → unavailable 不降级",
          r["kind"] == "unavailable" and r["reason"] == "trust_refused", r)

    print("\n[E] CLI 探活与版本 pin")
    py = sys.executable
    cli = {"kind": "cli", "command": py, "version_args": ["--version"],
           "timeout_s": 5.0}
    b7 = {"agent.execution": {"mode": "prefer_external", "external": "orca",
                              "builtin": "shell", "probe": cli,
                              "pinned_version": platform.python_version()}}
    CH.clear_cache()
    r = CH.resolve("agent.execution", bindings=b7)
    check("CLI 探活通过 → 外部", r["kind"] == "external", r)
    check("pin 一致 → pin_state=match",
          (r.get("probe") or {}).get("pin_state") == "match", r.get("probe"))
    check("无 pin drift 警告", r["warning"] == "", r)

    b8 = {"agent.execution": {"mode": "prefer_external", "external": "orca",
                              "builtin": "shell", "probe": cli,
                              "pinned_version": "0.0.0"}}
    CH.clear_cache()
    r = CH.resolve("agent.execution", bindings=b8)
    check("pin 不一致仍可用但带 drift 警告", r["kind"] == "external"
          and r["warning"] == "pin_drift"
          and (r.get("probe") or {}).get("pin_state") == "drift", r)

    b9 = {"agent.execution": {"mode": "prefer_external", "external": "orca",
                              "builtin": "shell",
                              "probe": {"kind": "cli",
                                        "command": "no-such-cli-xyz-31f",
                                        "timeout_s": 1.0}}}
    CH.clear_cache()
    r = CH.resolve("agent.execution", bindings=b9)
    check("命令不存在 → 内置保底", r["kind"] == "builtin" and r["fallback"]
          and "command_not_found" in r["reason"], r)
    check("probe 标 unavailable",
          (r.get("probe") or {}).get("state") == "unavailable", r.get("probe"))

finally:
    srv.shutdown()
    srv.server_close()

print("\n" + "=" * 55)
print(f"通过 {_ok} / 失败 {len(_bad)}")
if _bad:
    print("失败项：" + "、".join(_bad))
    sys.exit(1)
print("全部通过")
