#!/usr/bin/env python3
"""Magpie 供给适配（`gateways/model/magpie.py` + gateway/policy/session 接线）。

钉住七件事（全程离线：本机临时 HTTP 服务模拟 Magpie，不连外网、不花 token）：
  [A] 默认（无 capabilities.json）= 内置保底；绑定 prefer_external 探活通过
      才走 Magpie；探活失败回退内置并带 fallback 原因（不静默）；
  [B] 请求侧：走 Magpie 时 body.model 是我方选定的明确 id、带稳定的
      `X-Magpie-Session`（跨轮不变、不同角色不同）；响应 model 与请求
      不一致记 `model_mismatch`；`role_routed`/`auto:*` 伪模型在出口直接拒绝；
  [C] 429 在 Magpie 模式下不写本地冷却（判活归 Magpie 的真实 Rest）；
  [D] 状态侧：`rests()` 解析 `/api/providers` 的 KeyRest；`route()` 解析
      `/v1/magpie/route?session=`；`failure_verdict` 区分全员忙与真下线；
  [E] 外部供给模式下 `policy._dead` 不看本地 probe 快照/原 provider 凭据；
  [F] 降级：Magpie 探活失败 → gateway 回到直连路径（fallback 留痕）；
  [G] 会话层：外部供给判"全员忙"时不换家族、不记本地失败（保留上下文）。
"""
from __future__ import annotations

import http.server
import json
import os
import sys
import tempfile
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

os.environ["AGENT_STACK_SUPPLY_JITTER"] = "0"
os.environ["AGENT_STACK_MODEL_SOFT_AFFINITY"] = "0"
os.environ["AGENT_STACK_MODEL_RATE_WAIT_S"] = "0"

from _fixtures import offline_model_config  # noqa: E402

offline_model_config()

from agent_stack.gateways.model import gateway as GW  # noqa: E402
from agent_stack.gateways.model import magpie as M  # noqa: E402
from agent_stack.gateways.model import policy as P  # noqa: E402
from agent_stack.gateways.model import probe  # noqa: E402
from agent_stack.gateways.model import usage  # noqa: E402
from agent_stack.ports import JsonState  # noqa: E402
from agent_stack.runtime import capability_host as CH  # noqa: E402

_ok = 0
_bad: list[str] = []


def check(name, cond, detail=""):  # noqa: dup（Magpie 契约测试自包含断言计数器，独立直跑）
    global _ok
    if cond:
        _ok += 1
        print(f"  ✓ {name}")
    else:
        _bad.append(name)
        print(f"  ✗ {name}：{detail}")


class _Magpie(http.server.BaseHTTPRequestHandler):
    state = {
        "probe_code": 200,
        "chat_replies": [],
        "chat_hits": [],
        "providers": [],
        "route": None,
        "hits": [],
    }

    def _send(self, code, payload, headers=None):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):  # noqa: N802
        path = self.path.split("?", 1)[0]
        type(self).state["hits"].append(("GET", self.path))
        if path == "/v1/models":
            code = int(type(self).state["probe_code"])
            if code >= 400:
                self._send(code, {"error": "down"})
            else:
                self._send(200, {"data": [{"id": "model-a"}]})
            return
        if path == "/api/providers":
            self._send(200, type(self).state["providers"])
            return
        if path == "/v1/magpie/route":
            self._send(200, type(self).state["route"] or {
                "session": "", "seq": 0, "route": None})
            return
        self._send(404, {"error": "not found"})

    def do_POST(self):  # noqa: N802
        path = self.path.split("?", 1)[0]
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n).decode("utf-8") or "{}")
        type(self).state["chat_hits"].append({
            "path": path, "body": body,
            "session": self.headers.get("X-Magpie-Session") or "",
            "auth": self.headers.get("Authorization") or "",
        })
        if path != "/v1/chat/completions":
            self._send(404, {"error": "not found"})
            return
        replies = type(self).state["chat_replies"]
        rep = replies.pop(0) if replies else {}
        code = int(rep.get("code") or 200)
        if code >= 400:
            self._send(code, rep.get("payload") or {"error": "err"},
                       rep.get("headers"))
            return
        served = rep.get("served", body.get("model", ""))
        self._send(200, {
            "model": served,
            "choices": [{"message": {"content": rep.get("content", "pong")},
                         "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 3, "completion_tokens": 2},
        })

    def log_message(self, *a):
        return


srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Magpie)
port = srv.server_address[1]
threading.Thread(target=srv.serve_forever, daemon=True).start()
BASE = f"http://127.0.0.1:{port}"

tmp = Path(tempfile.mkdtemp(prefix="magpie-supply-"))
P._state_path = lambda: tmp / "model-policy.json"
P._lock_path = lambda: tmp / "model-policy.lock"
_usage_store = JsonState(tmp / "usage")
usage._store = lambda: _usage_store
_probe_store = JsonState(tmp / "probe")
probe._store = lambda: _probe_store
probe._CACHE = None

CAPS = tmp / "capabilities.json"


def _set_caps(mode="prefer_external"):
    CAPS.write_text(json.dumps({
        "version": 1,
        "bindings": {
            "model.supply": {
                "mode": mode, "external": "magpie", "builtin": "direct",
                "base_url": BASE + "/v1", "key_env": "MAGPIE_KEY",
                "probe": {"kind": "http", "url": BASE + "/v1/models",
                          "timeout_s": 1.0},
                "untrusted_allowed": False,
            }
        },
    }), encoding="utf-8")
    CH.clear_cache()


def _reset_state():
    _Magpie.state.update({"probe_code": 200, "chat_replies": [],
                          "chat_hits": [], "providers": [], "route": None,
                          "hits": []})
    CH.clear_cache()


os.environ.pop("AGENT_STACK_CAPABILITIES_FILE", None)
print("\n[A] 默认内置；prefer_external 探活通过才走外部；探活失败带 fallback 原因")
check("无 capabilities.json → 内置保底（kind=builtin）",
      M.resolve().get("kind") == "builtin" and M.active() is False,
      str(M.resolve()))
os.environ["AGENT_STACK_CAPABILITIES_FILE"] = str(CAPS)
_set_caps()
r = M.resolve()
check("prefer_external + 探活通过 → external / magpie",
      r.get("kind") == "external" and r.get("provider") == "magpie"
      and r.get("fallback") is False, str(r))
check("provenance 记 provider/kind/fallback/reason",
      M.provenance(r).get("provider") == "magpie"
      and M.provenance(r).get("fallback") is False, str(M.provenance(r)))

print("\n[B] 请求侧：明确模型 + 稳定会话头 + 串模型检测 + 伪模型拒绝")
_reset_state()
g = GW.Gateway(default_timeout=10)
out = g.chat("model-a", "hello", agent="reviewer", kind="review", timeout=10)
check("走 Magpie 返回正常正文", out == "pong", str(out))
hit = _Magpie.state["chat_hits"][-1] if _Magpie.state["chat_hits"] else {}
check("请求发到 Magpie /v1/chat/completions",
      hit.get("path") == "/v1/chat/completions", str(hit.get("path")))
check("body.model 是我方选定的明确 id",
      (hit.get("body") or {}).get("model") == "model-a", str(hit.get("body")))
expect_sid = M.session_id("reviewer", "review")
check("带 X-Magpie-Session（按 agent+kind 稳定派生）",
      hit.get("session") == expect_sid and expect_sid.startswith("as-"),
      f"{hit.get('session')} vs {expect_sid}")
g.chat("model-a", "hello again", agent="reviewer", kind="review", timeout=10)
check("同一 agent+kind 两轮会话头不变（亲和可命中）",
      _Magpie.state["chat_hits"][-1].get("session") == expect_sid,
      str(_Magpie.state["chat_hits"][-1].get("session")))
g.chat("model-a", "other", agent="planner", kind="plan", timeout=10)
check("不同角色/任务类型会话头不同（子会话分开）",
      _Magpie.state["chat_hits"][-1].get("session") != expect_sid,
      str(_Magpie.state["chat_hits"][-1].get("session")))
g.chat("model-a", "explicit", agent="reviewer", kind="review", timeout=10,
       session_id="as-explicit-123")
check("显式 session_id 优先", _Magpie.state["chat_hits"][-1].get("session")
      == "as-explicit-123", str(_Magpie.state["chat_hits"][-1].get("session")))

# 串模型：响应 model 与请求不一致 → 账本标 model_mismatch + supply
_reset_state()
_Magpie.state["chat_replies"] = [{"served": "other-model", "content": "pong"}]
g.chat("model-a", "mismatch", agent="reviewer", kind="review", timeout=10)
rows = _usage_store.read_lines(usage.LEDGER)
last = rows[-1] if rows else {}
check("串模型写 model_mismatch=1 且 supply=magpie",
      last.get("model_mismatch") == 1 and last.get("supply") == "magpie"
      and last.get("served_model") == "other-model", str(last))

# 角色路由伪模型：出口拒绝，不发请求
_reset_state()
out = g.chat("freellmapi/auto:executor", "hi", agent="executor", timeout=10)
check("auto:* 路由伪模型被出口拒绝（ROLE_ROUTED_BLOCKED）",
      str(out).startswith(GW.ERR) and "ROLE_ROUTED_BLOCKED" in str(out),
      str(out))
check("被拒绝的伪模型没有发出 HTTP 请求",
      _Magpie.state["chat_hits"] == [], str(_Magpie.state["chat_hits"]))
check("policy.is_role_routed 识别 auto:*，不误伤正常模型",
      P.is_role_routed("freellmapi/auto:executor") is True
      and P.is_role_routed("openai/gpt-5.6-luna") is False)
check("_eligible 直接排除 role_routed 条目",
      P._eligible({"model": "x/auto:executor", "role_routed": True,
                   "score": 99, "alive": True}, None, "", "") is False)

print("\n[C] 429：Magpie 模式不写本地冷却")
_reset_state()
_Magpie.state["chat_replies"] = [{
    "code": 429, "payload": {"error": "rate limited"},
    "headers": {"Retry-After": "7"}}]
out = g.chat("model-a", "hi", agent="reviewer", timeout=10)
check("429 错误串带 cool=7 返回给调用方",
      str(out).startswith(GW.ERR) and "429" in str(out) and "cool=7" in str(out),
      str(out))
w = P.fail("model-a", "custom", "HTTP 429 cool=7: too many requests")
check("外部供给模式下 policy.fail 返回 0 且不落本地冷却",
      w == 0 and P.cooling_left("model-a", "custom") == 0,
      f"w={w} left={P.cooling_left('model-a', 'custom')}")

print("\n[D] 状态侧：rests / route / failure_verdict")
_reset_state()
_Magpie.state["providers"] = [{
    "id": "prov-x", "name": "Prov X",
    "keyList": [
        {"key": "k1", "rest": {"why": "failRate", "status": 429,
                               "until": "2026-12-26T12:00:00Z", "by": "retry-after",
                               "model": "model-a", "rate": "rpm", "probed": True}},
        {"key": "k2", "rest": None},
    ],
    "accountRests": {"acct-1": [
        {"why": "failCredit", "status": 402, "until": "2026-12-26T13:00:00Z",
         "by": "credit", "error": "no credit"}]},
}]
rs = M.rests()
check("rests() 读到 /api/providers 的 KeyRest（keyList + accountRests）",
      rs.get("ok") is True and rs.get("count") == 2, str(rs))
whys = sorted(x.get("why") for x in rs.get("rests") or [])
check("rest 保留 why/status/model/until 证据",
      whys == ["failCredit", "failRate"]
      and any(x.get("model") == "model-a" and x.get("status") == 429
              for x in rs.get("rests") or []), str(rs.get("rests")))

sid = M.session_id("topic-1", "executor:1", "executor")
_Magpie.state["route"] = {
    "session": sid, "seq": 3,
    "route": {"asked": "model-a", "served": "model-a", "status": 0,
              "tries": [{"model": "p/model-a", "status": 429,
                         "fail": "busy"}]}}
rt = M.route(sid)
check("route() 按 ?session= 解析该会话最近一轮路由",
      rt.get("ok") is True and rt.get("seq") == 3
      and (rt.get("route") or {}).get("served") == "model-a", str(rt))
v = M.failure_verdict("429 rate-limited every attempt", sid)
check("failure_verdict：429 + route 全忙 → busy",
      v.get("verdict") == "busy" and v.get("route") is not None, str(v))
_Magpie.state["route"] = {
    "session": sid, "seq": 4,
    "route": {"tries": [{"model": "p/model-a", "status": 404,
                         "fail": "gone"}]}}
v = M.failure_verdict("HTTP 404 model not found", sid)
check("failure_verdict：404 → gone（允许换家族）",
      v.get("verdict") == "gone", str(v))

print("\n[E] 外部供给模式下 _dead 不看本地 probe 快照与原 provider 凭据")
now = __import__("time").time()
_probe_store.write(probe.SNAPSHOT, {"results": {
    "custom::model-a": {"state": "gone", "at": now},
}, "updated": int(now)})
probe._CACHE = None
entry = {"model": "model-a", "provider": "custom", "alive": True,
         "score": 45.0, "ctx": 131072}
check("内置模式：probe 快照 gone → _dead 判死（对照）",
      P._dead(entry, external_supply=False) is True)
check("外部供给模式：忽略本地 probe 快照 → 不判死",
      P._dead(entry, external_supply=True) is False)

print("\n[F] Magpie 探活失败 → 回退直连并带 fallback 原因")
_reset_state()
_Magpie.state["probe_code"] = 503
CH.clear_cache()
r = M.resolve(force_probe=True)
check("探活 503 → kind=builtin / fallback=True",
      r.get("kind") == "builtin" and r.get("fallback") is True
      and str(r.get("reason") or "").startswith("probe_failed"), str(r))
prov = M.provenance(r)
check("provenance 写明 fallback 原因（不静默降级）",
      prov.get("fallback") is True and "probe_failed" in str(prov.get("reason")),
      str(prov))

calls = []
_real_client_for = GW.client_for


class _FakeDirect:
    def __init__(self):
        self.seen = []

    def post(self, model, msgs, *a, **kw):
        self.seen.append((model, kw))
        return "direct-pong"


fake = _FakeDirect()
GW.client_for = lambda model, provider="": (calls.append((model, provider)), fake)[1]
try:
    out = g.chat("model-a", "hello", agent="reviewer", timeout=10)
finally:
    GW.client_for = _real_client_for
check("探活失败时请求落回直连路径（client_for）",
      out == "direct-pong" and len(calls) == 1, f"{out} / {calls}")
check("回退时不带 Magpie 会话头/不走 Magpie 服务器",
      fake.seen and not _Magpie.state["chat_hits"],
      f"{fake.seen} / {_Magpie.state['chat_hits']}")

print("\n[G] 会话层：Magpie 报全员忙 → 不换家族、不记本地失败")
_reset_state()
os.environ["AGENT_STACK_MODEL_RATE_RETRIES"] = "0"
from agent_stack.agents import session as S  # noqa: E402


class _FakeProvs:
    def hermes_provider_of(self, model):
        return {"model-a": "prov-a", "model-b": "prov-b"}.get(model, "")

    def family(self, model):
        return {"model-a": "fam-a", "model-b": "fam-b"}.get(model, "")

    def hermes_env(self):
        return {}


class _FakeLLM:
    def __init__(self):
        self.acquired = []
        self.failures = []

    def acquire(self, key, *, difficulty="", affinity="", hermes_only=False,
                exclude_family="", **kw):
        self.acquired.append({"exclude": exclude_family})
        if exclude_family == "fam-a":
            return {"model": "model-b"}
        return {"model": "model-a"}

    def report_failure(self, model, kind, why):
        self.failures.append(model)

    def release(self, key):
        pass

    def renew(self, key):
        return True

    class policy:
        HOLD_HEARTBEAT = 30


_runs = []


def _runner(cmd, cwd, env, timeout=0, since=None, session_id=""):
    _runs.append(list(cmd))
    return (2, "429 rate-limited: all accounts resting")


llm = _FakeLLM()
S.set_llm(llm, _FakeProvs())
S.set_runner(_runner)
try:
    # 出厂默认配置（本机 agents.json 会把默认壳换成外部 CLI、绕过模型层与
    # 本进程 runner；本用例要验证的正是模型层 429 的重试/不换人语义）。
    from _fixtures import isolated_agents_config
    with isolated_agents_config():
        res = S.run("executor", "做一件事", ROOT, timeout=120,
                    difficulty="normal", session=None)
finally:
    S.set_runner(None)
    S.set_llm(None)
check("外部供给全员忙：只调用一次、不换模型",
      len(_runs) == 1 and len(llm.acquired) == 1, f"{len(_runs)}/{len(llm.acquired)}")
check("外部供给全员忙：不记本地模型失败",
      llm.failures == [], str(llm.failures))
check("如实返回失败（不伪装成功）", res.rc != 0, str(res.rc))

print("\n" + "=" * 50)
print(f"通过 {_ok} / 失败 {len(_bad)}")
if _bad:
    print("失败项：" + "、".join(_bad))
    sys.exit(1)
print("全部通过")
