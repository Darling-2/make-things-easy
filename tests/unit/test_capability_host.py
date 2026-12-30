#!/usr/bin/env python3
"""能力宿主（`runtime/capability_host.py`）的行为测试。

钉住五件事：
  [A] 缺省/缺文件 = 全内置保底，行为不变；坏配置抛错不猜；
  [B] prefer_external：探活通过才用外部；失败回内置并写明 fallback 原因；
  [C] external_only：探活失败 → unavailable，不偷偷用内置；
  [D] 不可信任务除非显式允许，否则拒绝外部；
  [E] CLI 探活看真实版本与 pin 状态（drift 是警告，不拦）；
  [F] HTTP 探活鉴权：绑定 key_env 已配置时带 Bearer（env 与
      secrets.env 两条既有密钥面）、无密钥不带头、带密钥不跟随
      重定向、密钥不进结果/缓存键、配上密钥能翻出 401 冷却。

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
    # require_auth: 期望的完整 Authorization 头；非空且不匹配 → 401
    # （模拟开鉴权的 magpie）。redirect_to: 非空 → 302 到该地址。
    state = {"code": 200, "hits": 0, "auths": [],
             "require_auth": "", "redirect_to": ""}

    def do_GET(self):  # noqa: N802
        st = type(self).state
        st["hits"] += 1
        st["auths"].append(self.headers.get("Authorization") or "")
        if st["redirect_to"]:
            self.send_response(302)
            self.send_header("Location", st["redirect_to"])
            self.end_headers()
            return
        if st["require_auth"] and st["auths"][-1] != st["require_auth"]:
            code = 401
        else:
            code = int(st["code"])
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

    print("\n[F] HTTP 探活鉴权（magpie 开鉴权不恒 401）")
    # 假密钥动态拼装，不写字面密钥形状。
    probe_key = "probe-" + "key-" + "0123456789abcdef"
    key_env_name = "TEST_CAPABILITY_PROBE_KEY"
    saved_env = {k: os.environ.get(k) for k in
                 (key_env_name, "MAGPIE_KEY", "AGENT_STACK_PRIVATE_DIR")}

    def _restore_env():
        for k, v in saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    try:
        # [F1] key_env 已配置（进程环境）→ 探活带 Bearer，开鉴权网关放行
        os.environ[key_env_name] = probe_key
        _Handler.state.update(code=200, hits=0, auths=[],
                              require_auth=f"Bearer {probe_key}",
                              redirect_to="")
        bf = {"model.supply": http_binding(
            "prefer_external", key_env=key_env_name)}
        CH.clear_cache()
        r = CH.resolve("model.supply", bindings=bf)
        check("带 key 探活通过 → external（不再恒 401 fallback）",
              r["kind"] == "external" and not r["fallback"], r)
        check("探活请求带 Authorization: Bearer",
              _Handler.state["auths"] == [f"Bearer {probe_key}"],
              _Handler.state["auths"])
        check("密钥不进 resolve 结果/provenance",
              probe_key not in json.dumps(r, ensure_ascii=False)
              and probe_key not in json.dumps(CH.provenance(r)))

        # [F2] 无密钥配置 → 不带鉴权头（行为不变）；网关要鉴权则 401 降级
        os.environ.pop(key_env_name, None)
        os.environ["AGENT_STACK_PRIVATE_DIR"] = tempfile.mkdtemp()
        _Handler.state.update(hits=0, auths=[])
        CH.clear_cache()
        r = CH.resolve("model.supply", bindings=bf)
        check("无密钥配置探活不带 Authorization 头",
              _Handler.state["auths"] == [""], _Handler.state["auths"])
        check("开鉴权网关 + 无密钥 → 401 如实 fallback",
              r["kind"] == "builtin" and r["fallback"]
              and (r.get("probe") or {}).get("status") == 401, r)

        # [F3] 配上密钥后不被 401 缓存/冷却继续误杀（不 clear_cache）
        os.environ[key_env_name] = probe_key
        r = CH.resolve("model.supply", bindings=bf)
        check("配上密钥后探活翻出 401 冷却 → external",
              r["kind"] == "external", r)

        # [F4] secrets.env 既有密钥面：env 无值、私有分区文件有值
        os.environ.pop(key_env_name, None)
        with tempfile.TemporaryDirectory() as td:
            Path(td, "secrets.env").write_text(
                f"{key_env_name}={probe_key}\n", encoding="utf-8")
            os.environ["AGENT_STACK_PRIVATE_DIR"] = td
            _Handler.state.update(hits=0, auths=[])
            CH.clear_cache()
            r = CH.resolve("model.supply", bindings=bf)
            check("secrets.env 里的密钥同样带上探活",
                  r["kind"] == "external"
                  and _Handler.state["auths"] == [f"Bearer {probe_key}"],
                  f"{r} / {_Handler.state['auths']}")
        os.environ.pop("AGENT_STACK_PRIVATE_DIR", None)

        # [F5] external=magpie 未声明 key_env → 默认 MAGPIE_KEY
        # （与 magpie.credentials() 同口径）
        os.environ["MAGPIE_KEY"] = probe_key
        _Handler.state.update(hits=0, auths=[])
        CH.clear_cache()
        r = CH.resolve("model.supply",
                       bindings={"model.supply": http_binding(
                           "prefer_external")})
        check("magpie 未声明 key_env 时默认读 MAGPIE_KEY 探活",
              r["kind"] == "external"
              and _Handler.state["auths"] == [f"Bearer {probe_key}"],
              f"{r} / {_Handler.state['auths']}")
        os.environ.pop("MAGPIE_KEY", None)

        # [F6] 带密钥不跟随重定向：302 判失败，异 origin 零命中
        class _Sink(http.server.BaseHTTPRequestHandler):
            hits = []

            def do_GET(self):  # noqa: N802
                type(self).hits.append(
                    self.headers.get("Authorization") or "")
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"{}")

            def log_message(self, *a):
                return

        sink = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Sink)
        threading.Thread(target=sink.serve_forever, daemon=True).start()
        try:
            os.environ[key_env_name] = probe_key
            _Handler.state.update(
                hits=0, auths=[], require_auth="",
                redirect_to=f"http://127.0.0.1:{sink.server_address[1]}/x")
            CH.clear_cache()
            r = CH.resolve("model.supply", bindings=bf)
            check("带密钥探活遇 302 不跟随、判 http_error 降级",
                  r["kind"] == "builtin" and r["fallback"]
                  and (r.get("probe") or {}).get("status") == 302, r)
            check("重定向目标零命中（密钥未被转发）",
                  _Sink.hits == [], _Sink.hits)
        finally:
            sink.shutdown()
            sink.server_close()
            _Handler.state["redirect_to"] = ""

        # [F7] key_env 误填密钥值本身（非法变量名）→ 不读不发不泄
        literal = "literal-" + "secret-value"
        _Handler.state.update(code=503, hits=0, auths=[], require_auth="")
        CH.clear_cache()
        r = CH.resolve("model.supply", bindings={"model.supply": http_binding(
            "prefer_external", key_env=literal)})
        check("key_env 误填字面值时不带鉴权头",
              _Handler.state["auths"] == [""], _Handler.state["auths"])
        check("字面值不进结果/冷却快照（缓存键）",
              literal not in json.dumps(r, ensure_ascii=False)
              and literal not in json.dumps(CH.health_state(),
                                            ensure_ascii=False),
              CH.health_state())
        _Handler.state["code"] = 200
    finally:
        _restore_env()
        CH.clear_cache()

finally:
    srv.shutdown()
    srv.server_close()

print("\n" + "=" * 55)
print(f"通过 {_ok} / 失败 {len(_bad)}")
if _bad:
    print("失败项：" + "、".join(_bad))
    sys.exit(1)
print("全部通过")
