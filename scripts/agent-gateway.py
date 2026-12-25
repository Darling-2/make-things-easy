#!/usr/bin/env python3
"""agent-gateway —— 任何系统 / 任何 agent 都能对接的 HTTP 接口。

定位
----
控制台（`agent-dashboard.py`，:9200）是给人看的；本服务是给**程序和
外部 agent** 用的：提交目标、看状态、读真实拓扑、读系统自己的转录账本、
取回执。只用标准库，Linux / macOS / Windows 都能起。

    python3 scripts/agent-gateway.py --port 9300 --token <TOKEN>

安全默认值
----------
  · 默认只绑 `127.0.0.1`；
  · 配置了 token（`--token` 或 `AGENT_STACK_GATEWAY_TOKEN`）就强制校验；
  · 角色化凭据：`AGENT_STACK_GATEWAY_TOKEN_READ/_OPERATE/_APPROVE`
    分级（GET 需 read、POST 需 operate）；旧单 token 兼容 = approve
    全权，想降权须改发分级令牌并撤旧令牌；
  · 没配 token 时只接受回环地址的请求，并在启动时明确警告——不静默裸奔。

路由
----
    GET  /.well-known/agent-card.json   A2A Agent Card（只读，同鉴权）
    GET  /v1/health
    GET  /v1/status
    GET  /v1/agents
    GET  /v1/tasks?phase=&limit=
    GET  /v1/tasks/<name>
    GET  /v1/tasks/<name>/transcripts[?key=&limit=&offset=]
    GET  /v1/deliveries?state=&reply_to=&limit=
    POST /v1/tasks              {"goal": "...", "request_id": "...", "reply_to": "..."}
    POST /v1/deliveries/<id>/ack {"by": "..."}
    POST /v1/triggers/<name>    webhook/github_issue 触发源喂事件
                                （同 token/回环鉴权 + 配置了 secret_env
                                时叠加 HMAC 验签；签名失败 401、
                                未知触发源 404、过滤受理 202）
"""
from __future__ import annotations

import argparse
import hmac
import ipaddress
import json
import os
import platform
import re
import sys
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8")

ROOT = Path(__file__).resolve().parents[1]
_SRC = ROOT / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

import agent_stack  # noqa: E402
from agent_stack.agents import drivers as DRIVERS  # noqa: E402
from agent_stack.gateways.external import api as EXT  # noqa: E402
from agent_stack.store import transcripts as TR  # noqa: E402
from agent_stack.store.topic import TopicStore  # noqa: E402

MAX_BODY = 1024 * 1024
ROLE_RANK = {"read": 1, "operate": 2, "approve": 3}
MAX_LIMIT = 500


def _limit(query: dict, default: int) -> int:
    """解析并夹紧 `limit`：下界 1、上界 MAX_LIMIT（单请求不许把全量账本拖进内存）。"""
    try:
        value = int((query.get("limit") or [str(default)])[0])
    except ValueError:
        value = default
    return min(MAX_LIMIT, max(1, value))


def _now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _loopback(host: str) -> bool:
    h = str(host or "")
    return h in ("127.0.0.1", "::1", "localhost") or h.startswith("127.")


def _json_bytes(obj) -> bytes:
    return json.dumps(obj, ensure_ascii=False, indent=1).encode("utf-8")


class GatewayServer(ThreadingHTTPServer):
    """把 token 与日志挂到 server 上，handler 只读。

    线程池上限是硬边界：`ThreadingHTTPServer` 默认每个连接一个线程，
    没有上限；对外接口被慢客户端/脚本打满时会拖垮整个进程。
    """

    daemon_threads = True
    allow_reuse_address = True
    max_workers = 32
    token = ""
    role_tokens: dict = {}
    verbose = True
    triggers_config = ""   # 空 = config/triggers.json（不存在=无触发源）

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._slots = threading.BoundedSemaphore(self.max_workers)
        # 认证失败限速状态挂在 server 实例上（不做模块全局）：重启即清、
        # 多实例互不串账，测试起新 server 也拿到干净窗口。
        self._auth_failures: dict[str, deque] = {}
        self._auth_lock = threading.Lock()

    def process_request(self, request, client_address) -> None:
        if not self._slots.acquire(blocking=False):
            body = b'{"ok": false, "error": "gateway busy"}'
            try:
                request.sendall(
                    b"HTTP/1.1 503 Service Unavailable\r\n"
                    b"Content-Type: application/json; charset=utf-8\r\n"
                    b"Content-Length: " + str(len(body)).encode() + b"\r\n"
                    b"Connection: close\r\n\r\n" + body)
            finally:
                self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self._slots.release()
            raise

    def process_request_thread(self, request, client_address) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()


class Handler(BaseHTTPRequestHandler):
    server_version = "agent-stack-gateway/" + str(agent_stack.__version__)
    # 读写超时：慢客户端不能长期占住线程（StreamRequestHandler 会用它）。
    timeout = 30

    # ── 基础设施 ──────────────────────────────────────────
    def log_message(self, fmt: str, *args) -> None:  # noqa: N802
        if not getattr(self.server, "verbose", True):
            return
        line = fmt % args
        # token 可能出现在 `?t=` 查询串里；访问日志不能把它写进磁盘。
        line = re.sub(r"(?i)([?&\s](?:t|token)=)[^&\s\"]+", r"\1***", line)
        sys.stderr.write("[gateway] %s - %s\n" % (self.client_address[0], line))

    def _send(self, code: int, obj,
              extra: list[tuple[str, str]] | None = None) -> None:
        body = _json_bytes(obj)
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for key, value in extra or []:
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def _request_guard_ok(self) -> bool:
        """Host/Origin 守卫，与 agent-dashboard.py 的 _host_ok/_origin_ok
        同口径、各自独立实现（两脚本独立运行，不共享模块）。

        Host 必须是 localhost 或 IP 字面量：配置了 token 且部署在非回环
        时也一样，避免 DNS rebinding 把攻击者域名伪装成本地服务。
        Origin 必须解析 URL 后与 Host 精确同源（scheme/host/port）——
        前缀匹配会被 http://127.0.0.1.evil.com 绕过，禁止再用。
        """
        host = str(self.headers.get("Host") or "").strip()
        if not host or any(c in host for c in " \t/@\\"):
            return False
        try:
            target = urlparse("//" + host)
            host_name = (target.hostname or "").lower()
            host_port = target.port
        except ValueError:
            return False
        if host_name != "localhost":
            try:
                ipaddress.ip_address(host_name)
            except ValueError:
                return False
        origin = str(self.headers.get("Origin") or "").strip()
        if origin:
            try:
                source = urlparse(origin)
                origin_name = (source.hostname or "").lower()
                origin_port = source.port or (
                    443 if source.scheme == "https" else 80)
            except ValueError:
                return False
            if source.scheme not in ("http", "https") \
                    or source.username or source.password \
                    or source.path not in ("", "/") \
                    or origin_name != host_name:
                return False
            # Host 未带端口时按 Origin scheme 的默认端口比对；带了就
            # 必须与 Origin 端口逐字相等。
            if host_port is not None and origin_port != host_port:
                return False
        fetch_site = str(self.headers.get("Sec-Fetch-Site") or "").lower()
        if fetch_site in {"cross-site", "same-site"}:
            return False
        return True

    # 认证失败限速：每 IP 10 次/5 分钟（与 dashboard 登录同口径）。
    _AUTH_FAIL_LIMIT = 10
    _AUTH_FAIL_WINDOW_S = 300.0

    def _auth_rate_limited(self) -> bool:
        """窗口内失败已达上限 → True（连正确 token 也先挡，防爆破）。"""
        if not self._role_tokens():
            return False
        now = time.monotonic()
        with self.server._auth_lock:
            window = self.server._auth_failures.get(
                self.client_address[0])
            if not window:
                return False
            while window and now - window[0] > self._AUTH_FAIL_WINDOW_S:
                window.popleft()
            return len(window) >= self._AUTH_FAIL_LIMIT

    def _record_auth_result(self, ok: bool) -> None:
        if not self._role_tokens():
            return
        ip = self.client_address[0]
        with self.server._auth_lock:
            if ok:
                self.server._auth_failures.pop(ip, None)
                return
            window = self.server._auth_failures.setdefault(ip, deque())
            now = time.monotonic()
            while window and now - window[0] > self._AUTH_FAIL_WINDOW_S:
                window.popleft()
            window.append(now)

    def _role_tokens(self) -> dict:
        out = {r: t for r, t in (getattr(self.server, "role_tokens", {})
                                 or {}).items() if t and r in ROLE_RANK}
        legacy = str(getattr(self.server, "token", "") or "")
        if legacy:
            out["approve"] = legacy
        return out

    def _auth_role(self) -> str | None:
        """请求角色；未配任何 token 时回环直连 = approve（旧口径）。"""
        tokens = self._role_tokens()
        if not tokens:
            if self.headers.get("X-Forwarded-For") or self.headers.get("X-Real-IP"):
                return None
            return "approve" if _loopback(self.client_address[0]) else None
        header = str(self.headers.get("Authorization") or "")
        given = header[7:].strip() if header.lower().startswith("bearer ") else ""
        if not given:
            given = (parse_qs(urlparse(self.path).query).get("t") or [""])[0]
        matched = None
        for role, cand in tokens.items():
            if given and hmac.compare_digest(given, cand):
                if matched is None or ROLE_RANK[role] > ROLE_RANK[matched]:
                    matched = role
        return matched

    def _authorized(self) -> bool:
        return self._auth_role() is not None

    def _authorized_or_reject(self, need: str = "read") -> bool:
        """限速 + 鉴权 + 角色一并判定并发出拒绝响应；通过返回 True。"""
        if self._auth_rate_limited():
            self._send(429, {"ok": False,
                             "error": "认证失败过于频繁，5 分钟后重试"},
                       [("Retry-After", "300")])
            return False
        role = self._auth_role()
        self._record_auth_result(role is not None)
        if role is None:
            self._send(401, {"ok": False, "error": "未授权：需要 token"})
            return False
        if ROLE_RANK[role] < ROLE_RANK[need]:
            self._send(403, {"ok": False,
                             "error": f"角色 {role} 不足（需 {need}）"})
            return False
        return True

    def _read_body(self) -> tuple[bytes, dict]:
        """读请求体：原始字节（webhook 验签要用原文）+ 解析后的 dict。"""
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0:
            return b"", {}
        if length > MAX_BODY:
            raise ValueError(f"请求体超过 {MAX_BODY} 字节上限")
        raw = self.rfile.read(length)
        data = json.loads(raw.decode("utf-8", "replace"))
        return raw, data if isinstance(data, dict) else {}

    def _read_json(self) -> dict:
        return self._read_body()[1]

    # ── 路由 ──────────────────────────────────────────────
    def do_GET(self) -> None:  # noqa: N802
        if not self._request_guard_ok():
            self._send(403, {"ok": False, "error": "请求来源不被允许"})
            return
        if not self._authorized_or_reject("read"):
            return
        url = urlparse(self.path)
        parts = [unquote(p) for p in url.path.strip("/").split("/") if p]
        query = parse_qs(url.query)
        try:
            self._route_get(parts, query)
        except Exception as exc:  # noqa: BLE001
            self._send(500, {"ok": False,
                             "error": f"{type(exc).__name__}: {exc}"})

    def do_POST(self) -> None:  # noqa: N802
        if not self._request_guard_ok():
            self._send(403, {"ok": False, "error": "请求来源不被允许"})
            return
        ctype = str(self.headers.get("Content-Type") or "").lower()
        if "application/json" not in ctype:
            self._send(415, {"ok": False, "error": "POST 必须使用 application/json"})
            return
        if not self._authorized_or_reject("operate"):
            return
        url = urlparse(self.path)
        parts = [unquote(p) for p in url.path.strip("/").split("/") if p]
        query = parse_qs(url.query)
        try:
            raw, payload = self._read_body()
            self._route_post(parts, query, payload, raw)
        except ValueError as exc:
            self._send(400, {"ok": False, "error": str(exc)})
        except Exception as exc:  # noqa: BLE001
            self._send(500, {"ok": False,
                             "error": f"{type(exc).__name__}: {exc}"})

    def _route_get(self, parts: list[str], query: dict) -> None:
        if not parts:
            self._send(200, {
                "ok": True, "service": "agent-stack-gateway",
                "version": agent_stack.__version__,
                "routes": ["/v1/health", "/v1/status", "/v1/agents",
                           "/v1/tasks", "/v1/tasks/<name>",
                           "/v1/tasks/<name>/transcripts",
                           "/v1/deliveries"],
            })
            return
        if parts == [".well-known", "agent-card.json"]:
            self._agent_card()
            return
        if parts == ["v1", "health"]:
            self._send(200, {"ok": True, "version": agent_stack.__version__,
                             "platform": platform.system(),
                             "python": platform.python_version(),
                             "at": _now()})
            return
        if parts == ["v1", "status"]:
            self._send(200, EXT.status())
            return
        if parts == ["v1", "agents"]:
            self._send(200, {"ok": True, **DRIVERS.describe()})
            return
        if parts == ["v1", "tasks"]:
            phase = (query.get("phase") or [""])[0]
            self._send(200, EXT.topics(phase=phase, limit=_limit(query, 30)))
            return
        if len(parts) >= 3 and parts[:2] == ["v1", "tasks"]:
            name = parts[2]
            if len(parts) == 3:
                body = EXT.tree(name)
                self._send(200 if body.get("ok") else 404, body)
                return
            if len(parts) == 4 and parts[3] == "transcripts":
                self._transcripts(name, query)
                return
        if parts == ["v1", "deliveries"]:
            state = (query.get("state") or [""])[0]
            reply_to = (query.get("reply_to") or [""])[0]
            self._send(200, EXT.deliveries(state=state, reply_to=reply_to,
                                           limit=_limit(query, 50)))
            return
        self._send(404, {"ok": False, "error": f"没有这个路由：{self.path}"})

    def _agent_card(self) -> None:
        """A2A Agent Card：registry 描述符投影，只读。

        鉴权与全部路由同一口径（do_GET 入口已过 Host/Origin 守卫 +
        token/回环校验），不为发现入口开免鉴权后门——本服务默认只绑
        回环、无 token 时只接受直连回环，不要把未配 token 的实例
        挂公网。description/url 须由部署方经环境变量
        AGENT_STACK_CARD_DESCRIPTION / AGENT_STACK_CARD_URL 提供，
        缺了回 503 明说缺什么，不编造介绍或地址冒充已接入 A2A
        （任务协议本体未实现，见 agent_card.py docstring）。
        """
        from agent_stack.agents import registry as REG
        from agent_stack.gateways.external import agent_card as CARD
        descriptors = REG.merge_configured(
            REG.discover(), DRIVERS.config().get("drivers") or {})
        card, missing = CARD.system_card(
            descriptors,
            name=os.environ.get("AGENT_STACK_CARD_NAME", "agent-stack"),
            description=os.environ.get("AGENT_STACK_CARD_DESCRIPTION", ""),
            url=os.environ.get("AGENT_STACK_CARD_URL", ""),
            version=str(agent_stack.__version__))
        if card is None:
            self._send(503, {"ok": False,
                             "error": "Agent Card 未配置完整，缺："
                                      + ", ".join(missing)
                                      + "（设 AGENT_STACK_CARD_DESCRIPTION /"
                                        " AGENT_STACK_CARD_URL）",
                             "missing": missing})
            return
        self._send(200, card)

    def _transcripts(self, name: str, query: dict) -> None:
        store = TopicStore()
        if not store.exists(name):
            self._send(404, {"ok": False, "error": f"没有 topic {name}"})
            return
        key = (query.get("key") or [""])[0]
        if not key:
            self._send(200, {"ok": True, "topic": name,
                             "keys": TR.keys(store.root, name)})
            return
        try:
            offset = int((query.get("offset") or ["0"])[0])
        except ValueError:
            offset = 0
        rows = TR.entries(store.root, name, key, limit=_limit(query, 200),
                          offset=max(0, offset))
        self._send(200, {"ok": True, "topic": name, "key": key,
                         "count": len(rows), "entries": rows})

    def _trigger(self, name: str, payload: dict, raw: bytes) -> None:
        """webhook/github_issue 触发源喂事件。

        鉴权不弱于现有面：do_POST 入口已过 Host/Origin 守卫 +
        token/回环校验，这里再叠 triggers 的 HMAC 验签（配置了
        secret_env 才验，验不过 401）。未知/非 HTTP 类触发源 404；
        事件被过滤（不受理的 issue action/label）202 明说；
        受理走 triggers.dispatch_event → 现有外部 intake 管线。
        无 config/triggers.json 时所有名字都是未知触发源，
        其余路由行为不变。
        """
        from agent_stack.gateways.external import triggers as TR
        cfg_path = str(getattr(self.server, "triggers_config", "") or "")
        try:
            configs = TR.load_triggers(cfg_path or None)
        except TR.TriggerError as exc:
            self._send(500, {"ok": False, "error": f"触发配置非法：{exc}"})
            return
        cfg = next((c for c in configs if c.name == name), None)
        if cfg is None or cfg.kind not in (TR.WEBHOOK, TR.GITHUB_ISSUE):
            self._send(404, {"ok": False,
                             "error": f"没有这个触发源：{name}"})
            return
        signature = ""
        for header in ("X-Hub-Signature-256", "X-Signature-256",
                       "X-Webhook-Signature", "X-Signature"):
            signature = str(self.headers.get(header) or "")
            if signature:
                break
        if cfg.secret_env and not TR.verify_webhook_signature(
                cfg, raw, signature):
            self._send(401, {"ok": False,
                             "error": "webhook 签名校验失败，拒绝受理"})
            return
        payload = dict(payload)
        delivery = str(self.headers.get("X-GitHub-Delivery") or "")
        if delivery and not payload.get("delivery_id"):
            payload["delivery_id"] = delivery
        event_id = str(self.headers.get("X-Event-Id") or "")
        if event_id and not (payload.get("id") or payload.get("event_id")):
            payload["event_id"] = event_id
        try:
            req, result = TR.dispatch_event(
                cfg, payload, body=raw, signature=signature)
        except TR.TriggerError as exc:
            self._send(400, {"ok": False, "error": str(exc)})
            return
        if req is None:
            self._send(202, {"ok": True, "filtered": True,
                             "trigger": cfg.name,
                             "note": "事件已收到但被触发源过滤规则排除，未建 topic"})
            return
        body = result.to_dict()
        body.update({"trigger": cfg.name, "request_id": req.request_id})
        self._send(200 if result.ok else 400, body)

    def _route_post(self, parts: list[str], query: dict,
                    payload: dict, raw: bytes = b"") -> None:
        if parts == ["v1", "tasks"]:
            from agent_stack.flow import delivery_dispatch as DD
            result = DD.submit_external(
                str(payload.get("goal") or ""),
                submitted_by=str(payload.get("submitted_by") or "agent-gateway"),
                note=str(payload.get("note") or ""),
                request_id=str(payload.get("request_id") or ""),
                reply_to=str(payload.get("reply_to") or ""))
            self._send(200 if result.ok else 400, result.to_dict())
            return
        if len(parts) == 3 and parts[:2] == ["v1", "triggers"]:
            self._trigger(parts[2], payload, raw)
            return
        if (len(parts) == 4 and parts[:2] == ["v1", "deliveries"]
                and parts[3] == "ack"):
            result = EXT.delivery_ack(
                parts[2], by=str(payload.get("by") or "agent-gateway"))
            self._send(200 if result.get("ok") else 400, result)
            return
        self._send(404, {"ok": False, "error": f"没有这个路由：{self.path}"})


def create_server(host: str = "127.0.0.1", port: int = 9300,
                  token: str = "", *, verbose: bool = True,
                  triggers_config: str = "",
                  role_tokens: dict | None = None) -> GatewayServer:
    """建一个可测试的服务器（测试传 port=0 拿随机端口）。"""
    server = GatewayServer((host, int(port)), Handler)
    server.token = str(token or "")
    server.role_tokens = {r: str(t or "") for r, t in
                          (role_tokens or {}).items() if t}
    server.verbose = verbose
    server.triggers_config = str(
        triggers_config
        or os.environ.get("AGENT_STACK_TRIGGERS_CONFIG", "") or "")
    return server


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="agent-gateway",
        description="agent-stack HTTP 接口：提交任务、看拓扑、读转录与回执")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=9300)
    ap.add_argument("--token", default="")
    ap.add_argument("--quiet", action="store_true", help="不打印访问日志")
    args = ap.parse_args(argv)
    token = (args.token or os.environ.get("AGENT_STACK_GATEWAY_TOKEN") or "").strip()
    role_tokens = {r: os.environ.get(
        f"AGENT_STACK_GATEWAY_TOKEN_{r.upper()}", "").strip()
        for r in ROLE_RANK}
    server = create_server(args.host, args.port, token, verbose=not args.quiet,
                           role_tokens=role_tokens)
    host, port = server.server_address[:2]
    print(f"agent-stack gateway {agent_stack.__version__} 监听 http://{host}:{port}")
    if token or any(role_tokens.values()):
        print("鉴权：已启用（Authorization: Bearer <token> 或 ?t=<token>；"
              "分级令牌 GET=read/POST=operate，旧单 token=approve 全权）")
    else:
        print("鉴权：未配置 token，仅接受回环地址请求"
              "（设置 --token 或 AGENT_STACK_GATEWAY_TOKEN 对外开放）")
    try:
        server.serve_forever()
    except KeyboardInterrupt:  # noqa: swallow（Ctrl-C 是操作者主动停止服务：正常退出路径，不需要报错）
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
