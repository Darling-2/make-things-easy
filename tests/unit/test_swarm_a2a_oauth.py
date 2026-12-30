#!/usr/bin/env python3
"""swarm 复用第二十一批：A2A OAuth2 client-credentials 客户端。

钉住的语义（每条对应一种"看起来没事"的失效）：
  * card 声明 oauth2 却匿名/静态 token 裸发 → 必须走 tokenUrl
    取 token，凭据只从环境变量读，缺失联网前拒绝（服务器零命中）。
  * 每次请求都打 token 端点 / token 过期还拿旧的 → 进程内缓存
    到过期前刷新（token 端点命中数作证）。
  * token 被资源端撤销（401）就整单失败或无限刷 → 失效缓存
    刷新一次重试一次，第二次仍 401 如实报错。
  * token 端点失败被读成"没鉴权也能发" → kind=oauth 明确报错，
    资源端零命中，错误消息不带 secret/token。
  * card 未声明 oauth2 却走 OAuth / 声明了不支持的 flow 假装
    支持 → 明确 unsupported，联网前拒绝。
  * tokenUrl 异 origin（真实 IdP 独立域名）：默认拒绝且 IdP 零
    命中；只有显式 allowlist 列名的 https origin（回环 http 供
    本机联调）放行，http 非回环/通配符/带路径条目一律拒绝。
本地假 token+资源服务器（随机端口），不连外网。假凭据动态拼装，
不写字面密钥形状（privacy-scan 口径）。
"""
from __future__ import annotations

import base64
import json
import os
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "src"))

from agent_stack.flow import a2a_delegate as DLG                    # noqa: E402
from agent_stack.gateways.external import a2a_client as A2A        # noqa: E402

_ok = 0
_bad: list[str] = []


def check(name: str, cond, detail: str = "") -> bool:
    global _ok
    if cond:
        _ok += 1
        print(f"  ✓ {name}")
    else:
        _bad.append(name)
        print(f"  ✗ {name}　{detail}")
    return bool(cond)


def _raises(fn):
    try:
        fn()
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（要的就是异常本身）
        return exc
    return None


os.environ.pop("AGENT_STACK_A2A_CLIENT", None)

# 假凭据动态拼装：字面量不构成密钥形状。
CLIENT_ID = "client-" + "abc123"
CLIENT_SECRET = "s3cr3t-" + "xyz789"
ID_ENV = "TEST_A2A_OAUTH_ID"
SECRET_ENV = "TEST_A2A_OAUTH_SECRET"

STATE: dict = {}


def reset(**over):
    STATE.clear()
    STATE.update({
        "token_hits": 0, "resource_hits": 0, "stream_hits": 0,
        "token_forms": [], "token_auth": [], "resource_auth": [],
        "expires_in": 3600, "token_status": 200, "token_body": None,
        "reject_first_resource": False, "always_401": False,
        "card_mode": "oauth",     # oauth / plain / authcode
        "token_url": "",          # 非空 → card 的 tokenUrl 改指异 origin
    })
    STATE.update(over)
    A2A.clear_oauth_token_cache()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):  # 静默
        pass

    def _send(self, code: int, body: bytes,
              ctype: str = "application/json"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _base(self) -> str:
        return f"http://127.0.0.1:{self.server.server_port}"

    def _card(self, url_path: str = "/a2a") -> dict:
        card = {
            "name": "oauth-scout",
            "description": "OAuth 保护的远端 agent",
            "url": self._base() + url_path,
            "capabilities": {"streaming": True},
            "skills": [{"id": "research", "name": "调研"}],
        }
        if STATE["card_mode"] == "oauth":
            card["securitySchemes"] = {"oauth": {
                "type": "oauth2",
                "flows": {"clientCredentials": {
                    "tokenUrl": STATE.get("token_url")
                    or self._base() + "/oauth/token",
                    "scopes": {"a2a.send": "发任务",
                               "a2a.admin": "管理"}}}}}
            card["security"] = [{"oauth": ["a2a.send"]}]
        elif STATE["card_mode"] == "authcode":
            card["securitySchemes"] = {"oauth": {
                "type": "oauth2",
                "flows": {"authorizationCode": {
                    "authorizationUrl": self._base() + "/oauth/authorize",
                    "tokenUrl": self._base() + "/oauth/token",
                    "scopes": {}}}}}
            card["security"] = [{"oauth": []}]
        return card

    def do_GET(self):
        if self.path == "/.well-known/agent-card.json":
            return self._send(200, json.dumps(self._card()).encode())
        return self._send(404, b"{}")

    def _authorized(self) -> bool:
        auth = self.headers.get("Authorization") or ""
        STATE["resource_auth"].append(auth)
        if STATE["always_401"]:
            return False
        if STATE["card_mode"] == "plain":
            return auth == ""   # 未声明鉴权：匿名且不带 Authorization
        if STATE["reject_first_resource"] and \
                STATE["resource_hits"] + STATE["stream_hits"] == 1:
            return False
        return auth.startswith("Bearer tok-")

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length)
        if self.path == "/oauth/token":
            STATE["token_hits"] += 1
            STATE["token_forms"].append(
                dict(urllib.parse.parse_qsl(raw.decode())))
            STATE["token_auth"].append(
                self.headers.get("Authorization") or "")
            if STATE["token_status"] != 200:
                return self._send(STATE["token_status"],
                                  b'{"error":"invalid_client"}')
            if STATE["token_body"] is not None:
                return self._send(
                    200, json.dumps(STATE["token_body"]).encode())
            body = {"access_token": f"tok-{STATE['token_hits']}",
                    "token_type": "Bearer",
                    "expires_in": STATE["expires_in"]}
            return self._send(200, json.dumps(body).encode())
        if self.path == "/a2a":
            STATE["resource_hits"] += 1
            if not self._authorized():
                return self._send(401, b'{"error":"unauthorized"}')
            req = json.loads(raw.decode())
            if req.get("method") == "tasks/get":
                result = {"kind": "task", "id": req["params"]["id"],
                          "status": {"state": "completed"},
                          "artifacts": [{"artifactId": "a1", "parts": [
                              {"kind": "text", "text": "轮询结果"}]}]}
            else:
                result = {"kind": "task", "id": "task-1",
                          "contextId": "ctx-1",
                          "status": {"state": "completed"},
                          "artifacts": [{"artifactId": "a1", "parts": [
                              {"kind": "text", "text": "OAuth 任务结果"}]}]}
            return self._send(200, json.dumps(
                {"jsonrpc": "2.0", "id": req.get("id"),
                 "result": result}).encode())
        if self.path == "/a2a-stream":
            STATE["stream_hits"] += 1
            if not self._authorized():
                return self._send(401, b'{"error":"unauthorized"}')
            events = [
                {"kind": "status-update", "taskId": "task-s",
                 "contextId": "ctx-s",
                 "status": {"state": "working"}, "final": False},
                {"kind": "status-update", "taskId": "task-s",
                 "contextId": "ctx-s",
                 "status": {"state": "completed",
                            "message": {"parts": [
                                {"kind": "text", "text": "流式结果"}]}},
                 "final": True},
            ]
            payload = "".join(
                "data: " + json.dumps(
                    {"jsonrpc": "2.0", "id": "x", "result": e}) + "\n\n"
                for e in events)
            return self._send(200, payload.encode(),
                              "text/event-stream")
        return self._send(404, b"{}")


SERVER = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
threading.Thread(target=SERVER.serve_forever, daemon=True).start()
BASE = f"http://127.0.0.1:{SERVER.server_port}"


def oauth_card(url_path: str = "/a2a"):
    raw = Handler._card(type("H", (), {
        "server": SERVER,
        "_base": lambda self: BASE})(), url_path)
    return A2A.validate_card(raw)


def set_creds():
    os.environ[ID_ENV] = CLIENT_ID
    os.environ[SECRET_ENV] = CLIENT_SECRET


KW = {"oauth_client_id_env": ID_ENV, "oauth_client_secret_env": SECRET_ENV}

# --- card 形状：securitySchemes/security 解析从严 ---
reset()
card = oauth_card()
check("card 解析 securitySchemes/security",
      card.declares_oauth
      and card.security == [{"oauth": ["a2a.send"]}]
      and "oauth" in card.security_schemes)
exc = _raises(lambda: A2A.validate_card({
    "name": "x", "securitySchemes": {"o": {"type": "oauth2", "flows": {
        "clientCredentials": {"scopes": {}}}}}}))
check("clientCredentials 缺 tokenUrl 拒绝采用",
      isinstance(exc, A2A.A2AClientError) and exc.kind == "bad_shape",
      repr(exc))
exc = _raises(lambda: A2A.validate_card({
    "name": "x", "securitySchemes": {"o": {"type": "http"}},
    "security": [{"nope": []}]}))
check("security 引用未声明 scheme 拒绝采用",
      isinstance(exc, A2A.A2AClientError) and exc.kind == "bad_shape",
      repr(exc))
exc = _raises(lambda: A2A.validate_card({
    "name": "x", "securitySchemes": {"o": {"type": "oauth2", "flows": {
        "clientCredentials": {"tokenUrl": "ftp://example.invalid/t"}}}}}))
check("tokenUrl 非 http/https 拒绝采用",
      isinstance(exc, A2A.A2AClientError) and exc.kind == "bad_url",
      repr(exc))

# --- 快乐路径：取 token → Bearer 发任务；scope 取 card 要求 ---
reset()
set_creds()
card = A2A.fetch_card(BASE)
result = A2A.send_task(card, "调研一下", skill_id="research", **KW)
check("OAuth 发任务成功", result.completed
      and result.text == "OAuth 任务结果", repr(result))
check("token 端点只打一次", STATE["token_hits"] == 1,
      str(STATE["token_hits"]))
form = STATE["token_forms"][0]
check("grant_type/scope 按 card 要求",
      form.get("grant_type") == "client_credentials"
      and form.get("scope") == "a2a.send", repr(form))
expected_basic = "Basic " + base64.b64encode(
    f"{CLIENT_ID}:{CLIENT_SECRET}".encode()).decode()
check("client 凭据走 HTTP Basic、不进 form body",
      STATE["token_auth"] == [expected_basic]
      and CLIENT_SECRET not in json.dumps(form))
check("资源端收到 Bearer token",
      STATE["resource_auth"] == ["Bearer tok-1"],
      repr(STATE["resource_auth"]))

# --- 缓存：第二次 send + get_task 不再打 token 端点 ---
result2 = A2A.send_task(card, "再来一单", **KW)
polled = A2A.get_task(card, "task-1", **KW)
check("缓存命中：多次请求只取一次 token",
      STATE["token_hits"] == 1 and result2.completed
      and polled.text == "轮询结果", str(STATE["token_hits"]))

# --- scope 覆盖：显式 oauth_scope 优先于 card 要求 ---
reset()
set_creds()
A2A.send_task(oauth_card(), "活", oauth_scope="a2a.admin", **KW)
check("oauth_scope 覆盖 card 要求 scope",
      STATE["token_forms"][0].get("scope") == "a2a.admin",
      repr(STATE["token_forms"]))

# --- 缺省环境变量名 ---
reset()
os.environ[A2A.OAUTH_CLIENT_ID_ENV] = CLIENT_ID
os.environ[A2A.OAUTH_CLIENT_SECRET_ENV] = CLIENT_SECRET
try:
    r = A2A.send_task(oauth_card(), "活")
    check("缺省凭据环境变量名可用", r.completed
          and STATE["token_hits"] == 1)
finally:
    os.environ.pop(A2A.OAUTH_CLIENT_ID_ENV, None)
    os.environ.pop(A2A.OAUTH_CLIENT_SECRET_ENV, None)

# --- 过期前刷新：假 monotonic 时钟推进过有效期后重取 ---
# 不真睡：expires_in=1 时有效窗仅 0.9s，负载下第二单可能已过期
# 误判重取（flaky）。只换 a2a_client 模块的 time 引用，不动全局。
reset(expires_in=10)
set_creds()
card = oauth_card()
_clock = [1000.0]
_real_time = A2A.time
A2A.time = type("FakeTime", (), {
    "monotonic": staticmethod(lambda: _clock[0])})()
try:
    A2A.send_task(card, "第一单", **KW)
    A2A.send_task(card, "缓存内第二单", **KW)
    check("有效期内不重取", STATE["token_hits"] == 1,
          str(STATE["token_hits"]))
    _clock[0] += 20.0          # 越过 10s 有效期（含提前量）
    A2A.send_task(card, "过期后第三单", **KW)
finally:
    A2A.time = _real_time
check("过期后自动刷新 token", STATE["token_hits"] == 2
      and STATE["resource_auth"][-1] == "Bearer tok-2",
      f"hits={STATE['token_hits']} auth={STATE['resource_auth']}")

# --- 401 刷新一次重试 ---
reset(reject_first_resource=True)
set_creds()
r = A2A.send_task(oauth_card(), "活", **KW)
check("401 后刷新 token 重试成功", r.completed
      and STATE["token_hits"] == 2 and STATE["resource_hits"] == 2
      and STATE["resource_auth"] == ["Bearer tok-1", "Bearer tok-2"],
      f"token={STATE['token_hits']} res={STATE['resource_hits']} "
      f"auth={STATE['resource_auth']}")

reset(always_401=True)
set_creds()
exc = _raises(lambda: A2A.send_task(oauth_card(), "活", **KW))
check("第二次仍 401 如实报 http、不无限刷",
      isinstance(exc, A2A.A2AClientError) and exc.kind == "http"
      and exc.status == 401 and STATE["token_hits"] == 2
      and STATE["resource_hits"] == 2,
      f"{exc!r} token={STATE['token_hits']} res={STATE['resource_hits']}")

# --- 凭据缺失：联网前拒绝，零命中 ---
reset()
os.environ.pop(ID_ENV, None)
os.environ.pop(SECRET_ENV, None)
exc = _raises(lambda: A2A.send_task(oauth_card(), "活", **KW))
check("凭据环境变量缺失联网前拒绝",
      isinstance(exc, A2A.A2AClientError)
      and exc.kind == "missing_token"
      and STATE["token_hits"] == 0 and STATE["resource_hits"] == 0,
      repr(exc))

# --- token 端点失败：明确报错、不降级匿名、消息不带 secret ---
reset(token_status=400)
set_creds()
exc = _raises(lambda: A2A.send_task(oauth_card(), "活", **KW))
check("token 端点 400 → kind=oauth 且资源端零命中",
      isinstance(exc, A2A.A2AClientError) and exc.kind == "oauth"
      and exc.status == 400 and STATE["resource_hits"] == 0, repr(exc))
check("错误消息不带 secret/token",
      CLIENT_SECRET not in str(exc) and "tok-" not in str(exc), str(exc))

reset(token_body={"token_type": "Bearer", "expires_in": 60})
set_creds()
exc = _raises(lambda: A2A.send_task(oauth_card(), "活", **KW))
check("token 响应缺 access_token → oauth 报错不匿名",
      isinstance(exc, A2A.A2AClientError) and exc.kind == "oauth"
      and STATE["resource_hits"] == 0, repr(exc))

reset(token_body={"access_token": "tok-x", "token_type": "MAC",
                  "expires_in": 60})
set_creds()
exc = _raises(lambda: A2A.send_task(oauth_card(), "活", **KW))
check("token_type 非 Bearer → oauth 报错",
      isinstance(exc, A2A.A2AClientError) and exc.kind == "oauth"
      and STATE["resource_hits"] == 0, repr(exc))

# --- 未声明 oauth2：不走 OAuth；显式传 oauth 参数明确报错 ---
reset(card_mode="plain")
set_creds()
plain = A2A.fetch_card(BASE)
check("未声明 oauth2 的 card declares_oauth=False",
      not plain.declares_oauth)
r = A2A.send_task(plain, "活")
check("未声明不走 OAuth（token 端点零命中）",
      r.completed and STATE["token_hits"] == 0
      and STATE["resource_auth"] == [""],
      f"token={STATE['token_hits']} auth={STATE['resource_auth']}")
exc = _raises(lambda: A2A.send_task(plain, "活", **KW))
check("未声明却传 oauth 参数 → unsupported 明确报错",
      isinstance(exc, A2A.A2AClientError)
      and exc.kind == "unsupported"
      and STATE["token_hits"] == 0, repr(exc))

# --- 声明 oauth2 + 静态 token_env：口径冲突 ---
reset()
set_creds()
os.environ["TEST_A2A_STATIC"] = "static-" + "token"
exc = _raises(lambda: A2A.send_task(
    oauth_card(), "活", token_env="TEST_A2A_STATIC"))
check("oauth card + token_env 口径冲突拒绝",
      isinstance(exc, A2A.A2AClientError)
      and exc.kind == "unsupported"
      and STATE["token_hits"] == 0 and STATE["resource_hits"] == 0,
      repr(exc))
os.environ.pop("TEST_A2A_STATIC", None)

# --- 只声明 authorizationCode：不支持就明说，不降级匿名 ---
reset(card_mode="authcode")
set_creds()
authcode_card = A2A.fetch_card(BASE)
exc = _raises(lambda: A2A.send_task(authcode_card, "活", **KW))
check("authorizationCode-only → unsupported、零命中",
      isinstance(exc, A2A.A2AClientError)
      and exc.kind == "unsupported"
      and STATE["token_hits"] == 0 and STATE["resource_hits"] == 0,
      repr(exc))

# --- 流式路径同口径：OAuth + 401 刷新重连 ---
reset(reject_first_resource=True)
set_creds()
events = []
r = A2A.send_task_stream(oauth_card("/a2a-stream"), "活",
                         on_event=events.append, **KW)
check("流式 OAuth 401 刷新重连成功",
      r.completed and r.text == "流式结果" and len(events) == 2
      and STATE["token_hits"] == 2 and STATE["stream_hits"] == 2,
      f"{r!r} events={len(events)} token={STATE['token_hits']} "
      f"stream={STATE['stream_hits']}")

# --- delegate 配置面：oauth 环境变量名可声明 ---
import tempfile                                            # noqa: E402
from pathlib import Path                                   # noqa: E402
with tempfile.TemporaryDirectory() as td:
    cfg_path = Path(td) / "a2a-delegates.json"
    cfg_path.write_text(json.dumps({"delegates": [{
        "name": "remote", "card_url": BASE,
        "goal_contains": ["调研"],
        "oauth_client_id_env": ID_ENV,
        "oauth_client_secret_env": SECRET_ENV,
        "oauth_scope": "a2a.send"}]}), encoding="utf-8")
    cfgs = DLG.load_delegates(cfg_path)
check("delegate 配置解析 oauth 环境变量名",
      len(cfgs) == 1 and cfgs[0].oauth_client_id_env == ID_ENV
      and cfgs[0].oauth_client_secret_env == SECRET_ENV
      and cfgs[0].oauth_scope == "a2a.send", repr(cfgs))

# --- tokenUrl 异 origin：allowlist 放宽（双 loopback origin 全链） ---
ALLOW_ENV = A2A.OAUTH_TOKEN_ORIGIN_ALLOWLIST_ENV


class IdPHandler(BaseHTTPRequestHandler):
    """假 IdP：独立 loopback origin（与 A2A 服务不同端口）。"""

    state = {"hits": 0, "auth": [], "forms": []}

    def log_message(self, *args):
        pass

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length)
        st = type(self).state
        st["hits"] += 1
        st["auth"].append(self.headers.get("Authorization") or "")
        st["forms"].append(dict(urllib.parse.parse_qsl(raw.decode())))
        body = json.dumps({"access_token": "tok-idp1",
                           "token_type": "Bearer",
                           "expires_in": 3600}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


IDP = ThreadingHTTPServer(("127.0.0.1", 0), IdPHandler)
threading.Thread(target=IDP.serve_forever, daemon=True).start()
IDP_BASE = f"http://127.0.0.1:{IDP.server_address[1]}"
check("假 IdP 与假 A2A 是两个不同 origin（端口不同）",
      IDP.server_address[1] != SERVER.server_port,
      f"{IDP_BASE} vs {BASE}")
_saved_allow = os.environ.get(ALLOW_ENV)
try:
    # 未列名异 origin：fetch_card 即拒绝，IdP 零命中，secret 不进错误
    reset(token_url=IDP_BASE + "/oauth/token")
    set_creds()
    os.environ.pop(ALLOW_ENV, None)
    IdPHandler.state.update(hits=0, auth=[], forms=[])
    exc = _raises(lambda: A2A.fetch_card(BASE))
    check("未列名异 origin tokenUrl 拒绝（默认同 origin 不放松）",
          isinstance(exc, A2A.A2AClientError) and exc.kind == "bad_url"
          and ALLOW_ENV in str(exc), repr(exc))
    check("被拒时 IdP 零命中、secret 不进错误消息",
          IdPHandler.state["hits"] == 0
          and CLIENT_SECRET not in str(exc), str(IdPHandler.state))

    # 列了别的 origin（端口不对）仍拒绝
    os.environ[ALLOW_ENV] = "http://127.0.0.1:9"
    exc = _raises(lambda: A2A.fetch_card(BASE))
    check("allowlist 列名但 origin 不精确匹配仍拒绝",
          isinstance(exc, A2A.A2AClientError) and exc.kind == "bad_url"
          and IdPHandler.state["hits"] == 0, repr(exc))

    # 列名正确 loopback origin：取 token（IdP）→ 带 token 打 A2A 全链
    os.environ[ALLOW_ENV] = IDP_BASE
    card = A2A.fetch_card(BASE)
    result = A2A.send_task(card, "异 origin IdP 调研",
                           skill_id="research", **KW)
    check("列名异 origin 全链跑通（IdP 取 token → A2A 完成）",
          result.completed and result.text == "OAuth 任务结果",
          repr(result))
    expected_basic = "Basic " + base64.b64encode(
        f"{CLIENT_ID}:{CLIENT_SECRET}".encode()).decode()
    check("client_secret 只发给列名 IdP（Basic）",
          IdPHandler.state["hits"] == 1
          and IdPHandler.state["auth"] == [expected_basic]
          and IdPHandler.state["forms"][0].get("grant_type")
          == "client_credentials", str(IdPHandler.state))
    check("A2A 端点收到 IdP 签发的 Bearer token",
          STATE["resource_auth"] == ["Bearer " + "tok-idp1"],
          str(STATE["resource_auth"]))

    # https 异 origin：列名放行（validate 层）、未列名拒绝
    raw_card = {
        "name": "remote", "url": "https://agent.example.invalid/a2a",
        "capabilities": {}, "skills": [{"id": "research", "name": "调研"}],
        "securitySchemes": {"oauth": {"type": "oauth2", "flows": {
            "clientCredentials": {
                "tokenUrl": "https://idp.example.invalid/oauth/token",
                "scopes": {}}}}},
        "security": [{"oauth": []}],
    }
    os.environ[ALLOW_ENV] = "https://idp.example.invalid"
    card = A2A.validate_card(
        raw_card, source_url="https://agent.example.invalid"
        "/.well-known/agent-card.json")
    check("列名 https 异 origin IdP 通过 card 校验",
          card.declares_oauth, repr(card))
    os.environ.pop(ALLOW_ENV, None)
    exc = _raises(lambda: A2A.validate_card(
        raw_card, source_url="https://agent.example.invalid"
        "/.well-known/agent-card.json"))
    check("未列名 https 异 origin 仍拒绝",
          isinstance(exc, A2A.A2AClientError) and exc.kind == "bad_url",
          repr(exc))

    # http 非回环：列了名也拒绝（明文不发 client_secret）
    raw_http = json.loads(json.dumps(raw_card))
    raw_http["securitySchemes"]["oauth"]["flows"]["clientCredentials"][
        "tokenUrl"] = "http://idp.example.invalid/oauth/token"
    os.environ[ALLOW_ENV] = "http://idp.example.invalid"
    exc = _raises(lambda: A2A.validate_card(
        raw_http, source_url="https://agent.example.invalid"
        "/.well-known/agent-card.json"))
    check("http 非回环异 origin 列名也拒绝",
          isinstance(exc, A2A.A2AClientError) and exc.kind == "bad_url",
          repr(exc))

    # 通配符 / 带路径条目：allowlist 形状非法 fail-closed
    for bad_entry in ("https://*.example.invalid",
                      "https://idp.example.invalid/realms/x"):
        os.environ[ALLOW_ENV] = bad_entry
        exc = _raises(lambda: A2A.validate_card(
            raw_card, source_url="https://agent.example.invalid"
            "/.well-known/agent-card.json"))
        check(f"allowlist 非法条目拒绝：{bad_entry}",
              isinstance(exc, A2A.A2AClientError)
              and exc.kind == "bad_url", repr(exc))

    # 云元数据 origin 列名也不能放行（SSRF 硬线优先）
    raw_meta = json.loads(json.dumps(raw_card))
    raw_meta["securitySchemes"]["oauth"]["flows"]["clientCredentials"][
        "tokenUrl"] = "https://169.254.169.254/latest/meta-data/"
    os.environ[ALLOW_ENV] = "https://169.254.169.254"
    exc = _raises(lambda: A2A.validate_card(
        raw_meta, source_url="https://agent.example.invalid"
        "/.well-known/agent-card.json"))
    check("元数据端点列名 allowlist 仍拒绝",
          isinstance(exc, A2A.A2AClientError) and exc.kind == "bad_url",
          repr(exc))
finally:
    if _saved_allow is None:
        os.environ.pop(ALLOW_ENV, None)
    else:
        os.environ[ALLOW_ENV] = _saved_allow
    reset()
    IDP.shutdown()
    IDP.server_close()

SERVER.shutdown()
print(f"\n通过 {_ok} / 失败 {len(_bad)}")
if _bad:
    print("失败项：" + ", ".join(_bad))
    sys.exit(1)
print("全部通过")
