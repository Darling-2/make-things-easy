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
    GET  /.well-known/agent-card.json   A2A Agent Card（只读，同鉴权；
                                AGENT_STACK_CARD_SECURITY 声明
                                bearer/oauth2 时发射 securitySchemes，
                                与实际鉴权不一致拒绝发射 503）
    GET  /v1/health
    GET  /v1/status
    GET  /v1/agents
    GET  /v1/tasks?phase=&limit=
    GET  /v1/tasks/<name>
    GET  /v1/tasks/<name>/transcripts[?key=&limit=&offset=]
    GET  /v1/deliveries?state=&reply_to=&limit=
    POST /v1/tasks              {"goal": "...", "request_id": "...", "reply_to": "..."}
    POST /v1/deliveries/<id>/ack {"by": "..."}
    POST /v1/a2a                A2A JSON-RPC 任务入口（SendMessage/GetTask/
                                CancelTask/ListTasks；兼容旧 message/send、
                                tasks/get、tasks/cancel 与根路径 POST；
                                同 token/回环鉴权，响应不盖 schema_version）
    POST /v1/a2a/push           A2A push notification 回调接收
                                （同 token/回环鉴权；归一化进
                                a2a-push-events 账本，形状非法 400，
                                重放同事件 duplicate 不重复落账）
    POST /v1/triggers/<name>    webhook/github_issue 触发源喂事件
                                （同 token/回环鉴权 + 配置了 secret_env
                                时叠加 HMAC 验签；签名失败 401、
                                未知触发源 404、过滤受理 202；
                                Slack slash command 走
                                application/x-www-form-urlencoded，
                                仅 slack 源 + slack_slash_commands
                                白名单受理，应答 ephemeral 明说，
                                response_url 不回发）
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
from urllib.parse import parse_qs, parse_qsl, unquote, urlparse

for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8")

ROOT = Path(__file__).resolve().parents[1]
_SRC = ROOT / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

import agent_stack  # noqa: E402
from agent_stack.agents import drivers as DRIVERS  # noqa: E402
from agent_stack.apps import a2a_endpoint as A2AE  # noqa: E402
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
              extra: list[tuple[str, str]] | None = None, *,
              stamp: bool = True) -> None:
        # B8：外部 API 统一信封——每个 JSON 响应都带 schema_version
        # （单一事实源 gateways/external/api.py::SCHEMA_VERSION；
        # 字段漂移由 tests/unit/test_agent_gateway.py 的快照断言拦截）。
        # A2A JSON-RPC 响应传 stamp=False：协议信封不能夹带额外顶层字段。
        body = _json_bytes(EXT.stamp_schema(obj) if stamp else obj)
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for key, value in extra or []:
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    @staticmethod
    def _guard_host_parts(host: str):
        """校验 Host 字面量，返回 (小写主机名, 端口)；非法或非 IP/localhost 返回 None。"""
        if not host or any(c in host for c in " \t/@\\"):
            return None
        try:
            target = urlparse("//" + host)
            host_name = (target.hostname or "").lower()
            host_port = target.port
        except ValueError:
            return None
        if host_name != "localhost":
            try:
                ipaddress.ip_address(host_name)
            except ValueError:
                return None
        return host_name, host_port

    @staticmethod
    def _guard_origin_matches(origin: str, host_name: str, host_port) -> bool:
        """Origin 存在时必须与 Host 精确同源；空 Origin 放行（由调用方决定）。"""
        if not origin:
            return True
        try:
            source = urlparse(origin)
            origin_name = (source.hostname or "").lower()
            origin_port = source.port or (
                443 if source.scheme == "https" else 80)
        except ValueError:
            return False
        if (source.scheme not in ("http", "https")
                or source.username or source.password
                or source.path not in ("", "/")
                or origin_name != host_name):
            return False
        # Host 未带端口时按 Origin scheme 的默认端口比对；带了就
        # 必须与 Origin 端口逐字相等。
        if host_port is not None and origin_port != host_port:
            return False
        return True

    def _request_guard_ok(self) -> bool:
        """Host/Origin 守卫，与 agent-dashboard.py 的 _host_ok/_origin_ok
        同口径、各自独立实现（两脚本独立运行，不共享模块）。

        Host 必须是 localhost 或 IP 字面量：配置了 token 且部署在非回环
        时也一样，避免 DNS rebinding 把攻击者域名伪装成本地服务。
        Origin 必须解析 URL 后与 Host 精确同源（scheme/host/port）——
        前缀匹配会被 http://127.0.0.1.evil.com 绕过，禁止再用。
        """
        host = str(self.headers.get("Host") or "").strip()
        parts = self._guard_host_parts(host)
        if parts is None:
            return False
        host_name, host_port = parts
        origin = str(self.headers.get("Origin") or "").strip()
        if not self._guard_origin_matches(origin, host_name, host_port):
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

    def _given_token(self) -> str:
        header = str(self.headers.get("Authorization") or "")
        given = header[7:].strip() if header.lower().startswith("bearer ") else ""
        if not given:
            given = (parse_qs(urlparse(self.path).query).get("t") or [""])[0]
        return given

    def _push_token(self) -> str:
        return str(getattr(self.server, "push_token", "") or "")

    def _is_push_credential(self) -> bool:
        """push 专用凭据（AGENT_STACK_A2A_PUSH_TOKEN）。

        配了它之后，远端回调只认这把钥匙、且这把钥匙只能调
        /v1/a2a/push：旧版回调被迫共用 operate 令牌，远端被
        攻陷即可反向调 SendMessage/CancelTask 全部 POST。
        """
        cand = self._push_token()
        given = self._given_token()
        return bool(cand and given and hmac.compare_digest(
            given.encode("utf-8"), cand.encode("utf-8")))

    def _principal(self) -> tuple[str, bool]:
        """A2A 主体：token 指纹派生（不可伪造）+ 是否管理员。"""
        import hashlib
        role = self._auth_role()
        given = self._given_token()
        if given:
            fp = hashlib.sha256(given.encode("utf-8")).hexdigest()[:16]
            return f"a2a:{fp}", role == "approve"
        return "a2a:loopback", role == "approve"

    def _auth_role(self) -> str | None:
        """请求角色；未配任何 token 时回环直连 = approve（旧口径）。"""
        tokens = self._role_tokens()
        if not tokens:
            if self.headers.get("X-Forwarded-For") or self.headers.get("X-Real-IP"):
                return None
            return "approve" if _loopback(self.client_address[0]) else None
        given = self._given_token()
        matched = None
        for role, cand in tokens.items():
            # bytes 比较：非 ASCII token 旧版 compare_digest(str,str)
            # 抛 TypeError 断连（500 形状），应是干净的 401。
            if given and hmac.compare_digest(
                    given.encode("utf-8"), cand.encode("utf-8")):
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
    def _read_body(self, form_encoded: bool = False) -> tuple[bytes, dict]:
        """读请求体：原始字节（webhook 验签要用原文）+ 解析后的 dict。

        form_encoded（Slack slash command）按
        application/x-www-form-urlencoded 解字段，同名取首个；
        解码失败抛 ValueError（do_POST 400），不替换字符糊弄。
        """
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0:
            return b"", {}
        if length > MAX_BODY:
            raise ValueError(f"请求体超过 {MAX_BODY} 字节上限")
        raw = self.rfile.read(length)
        if form_encoded:
            form: dict[str, str] = {}
            for key, value in parse_qsl(raw.decode("utf-8"),
                                        keep_blank_values=True):
                form.setdefault(key, value)
            return raw, form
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
        url = urlparse(self.path)
        parts = [unquote(p) for p in url.path.strip("/").split("/") if p]
        query = parse_qs(url.query)
        ctype = str(self.headers.get("Content-Type") or "").lower()
        # form-encoded 只为 Slack slash command 开 triggers 路由
        # 一条缝，其余 POST 仍只认 JSON，不放宽全站形状。
        form_encoded = "application/x-www-form-urlencoded" in ctype
        if "application/json" not in ctype and not (
                form_encoded and len(parts) == 3
                and parts[:2] == ["v1", "triggers"]):
            self._send(415, {"ok": False,
                             "error": "POST 必须使用 application/json"
                                      "（Slack slash command 的 "
                                      "form-encoded 只认 "
                                      "/v1/triggers/<name>）"})
            return
        # 路由级 scope：push 专用凭据只能进 push 路由；配了 push
        # token 后 push 路由只认它（operate/approve 不再作回调凭据）。
        if parts == ["v1", "a2a", "push"] and self._push_token():
            if not self._is_push_credential():
                self._record_auth_result(False)
                self._send(401, {"ok": False,
                                 "error": "push 回调需要 push 专用凭据"})
                return
            self._record_auth_result(True)
        elif self._is_push_credential():
            self._send(403, {"ok": False,
                             "error": "push 凭据只能调用 /v1/a2a/push"})
            return
        elif not self._authorized_or_reject("operate"):
            return
        try:
            raw, payload = self._read_body(form_encoded=form_encoded)
            self._route_post(parts, query, payload, raw,
                             form_encoded=form_encoded)
        except ValueError as exc:
            if parts in ([], ["v1", "a2a"]):
                self._send(200, A2AE.parse_error_response(exc), stamp=False)
                return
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
        self._send(404, {"ok": False, "error": f"没有这个路由：{urlparse(self.path).path}"})

    def _agent_card(self) -> None:
        """A2A Agent Card：registry 描述符投影，只读。

        鉴权与全部路由同一口径（do_GET 入口已过 Host/Origin 守卫 +
        token/回环校验），不为发现入口开免鉴权后门——本服务默认只绑
        回环、无 token 时只接受直连回环，不要把未配 token 的实例
        挂公网。description/url 须由部署方经环境变量
        AGENT_STACK_CARD_DESCRIPTION / AGENT_STACK_CARD_URL 提供，
        缺了回 503 明说缺什么，不编造介绍或地址冒充已接入 A2A
        （任务协议本体 POST /v1/a2a 已挂载，见 a2a_server.py）。

        鉴权声明（AGENT_STACK_CARD_SECURITY=bearer/oauth2）只在
        显式配置时发射 securitySchemes+security；声明与本服务
        实际鉴权对不上（声明了却没配 token、也没声明前置层
        终止鉴权）时拒绝发射回 503 并留痕——不发一张没人
        执行的鉴权声明误导客户端（口径见 agent_card.py）。
        """
        from agent_stack.agents import registry as REG
        from agent_stack.gateways.external import agent_card as CARD
        try:
            security = CARD.security_declaration_from_env(os.environ)
            # 提前校验声明形状（oauth2 缺 token_url 等），
            # 与一致性问题走同一条 503 留痕路径。
            CARD.build_security_schemes(security)
        except ValueError as exc:
            print(f"agent-card 鉴权声明无效，拒绝发射：{exc}",
                  file=sys.stderr)
            self._send(503, {"ok": False,
                             "error": f"Agent Card 鉴权声明无效：{exc}",
                             "security_problems": [str(exc)]})
            return
        problems = CARD.security_consistency_problems(
            security,
            gateway_token_configured=bool(
                str(getattr(self.server, "token", "") or "")),
            external_auth=CARD.external_auth_attested(os.environ))
        if problems:
            for problem in problems:
                print(f"agent-card 鉴权声明不一致，拒绝发射：{problem}",
                      file=sys.stderr)
            self._send(503, {"ok": False,
                             "error": "Agent Card 鉴权声明与 gateway "
                                      "实际鉴权不一致，拒绝发射",
                             "security_problems": problems})
            return
        descriptors = REG.merge_configured(
            REG.discover(), DRIVERS.config().get("drivers") or {})
        card, missing = CARD.system_card(
            descriptors,
            name=os.environ.get("AGENT_STACK_CARD_NAME", "agent-stack"),
            description=os.environ.get("AGENT_STACK_CARD_DESCRIPTION", ""),
            url=os.environ.get("AGENT_STACK_CARD_URL", ""),
            version=str(agent_stack.__version__),
            security=security,
            rpc_url=A2AE.card_rpc_url(os.environ))
        if card is None:
            self._send(503, {"ok": False,
                             "error": "Agent Card 未配置完整，缺："
                                      + ", ".join(missing)
                                      + "（设 AGENT_STACK_CARD_DESCRIPTION /"
                                        " AGENT_STACK_CARD_URL）",
                             "missing": missing})
            return
        field_problems = CARD.card_field_consistency_problems(card)
        if field_problems:
            for problem in field_problems:
                print(f"agent-card 字段一致性检查失败：{problem}",
                      file=sys.stderr)
            self._send(503, {"ok": False,
                             "error": "Agent Card 字段一致性检查失败",
                             "field_problems": field_problems})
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

    def _trigger(self, name: str, payload: dict, raw: bytes,
                 form_encoded: bool = False) -> None:
        """webhook/github_issue 触发源喂事件。

        鉴权不弱于现有面：do_POST 入口已过 Host/Origin 守卫 +
        token/回环校验，这里再叠 triggers 的 HMAC 验签（配置了
        secret_env 才验，验不过 401）。未知/非 HTTP 类触发源 404；
        事件被过滤（不受理的 issue action/label）202 明说；
        受理走 triggers.dispatch_event → 现有外部 intake 管线。
        无 config/triggers.json 时所有名字都是未知触发源，
        其余路由行为不变。

        Slack slash command（form_encoded）：只认 slack 源，
        验签同 v0 口径（覆盖 form 原始字节）；受理/过滤/未开启
        一律 ephemeral 应答明说（Slack 只把这条给调用者看），
        response_url 不回发——只建 topic，交付取回走既有
        outbox/控制台。签名失败仍 401、形状坏掉仍 400，
        不用 ephemeral 糊弄非用户面错误。

        入口层结果进受理账本（第三十六批，开关同账本）：
        未知触发源/配置坏/challenge 应答用单独 outcome
        词表（unknown_trigger/config_error/challenge），
        脱敏不存正文、challenge 值不落账；form 喂非 slack
        源与 challenge 形状坏是已知源拒绝，记
        rejected/invalid。账本写失败一律 500 明说（与验签
        拒绝同口径），不假装已落账；账本关闭时响应不变。
        鉴权层（401/403/内容类型 415）与 body 解析失败在
        进本路由前，不进账本。
        """
        from agent_stack.gateways.external import triggers as TR
        cfg, ok = self._trigger_resolve(name)
        if not ok:
            return
        if form_encoded and cfg.signature_scheme != "slack":
            reason = ("form-encoded 只认 Slack slash command，"
                      f"触发源 {name} 不是 slack 源，拒绝受理")
            if not self._trigger_reject_invalid(cfg, payload, reason):
                return
            self._send(415, {"ok": False, "error": reason})
            return
        # 签名头按源声明的 scheme 选（triggers.SIGNATURE_HEADERS
        # 单一事实源）：声明了平台变体就只认该平台的头，不跨头兜底。
        signature, timestamp = self._trigger_signature(cfg)
        if (cfg.secret_env or cfg.signature_scheme) and \
                not TR.verify_webhook_signature(
                    cfg, raw, signature, timestamp=timestamp):
            # 已知源的验签拒绝进受理账本（第三十四批）：不进
            # dispatch_event 的拒绝也不能漏账；账本写失败回
            # 500 明说，不用 401 糊弄账本故障。
            if not self._trigger_signature_reject(cfg, payload):
                return
            self._send(401, {"ok": False,
                             "error": "webhook 签名校验失败，拒绝受理"})
            return
        if form_encoded:
            self._trigger_slack_form(cfg, payload, raw, signature, timestamp)
            return
        if self._trigger_challenge(cfg, payload, name):
            return
        payload = self._trigger_inject(payload)
        self._trigger_dispatch(cfg, payload, raw, signature, timestamp)

    def _trigger_entry(self, name: str, outcome: str, reason: str,
                       cfg=None) -> bool:
        """入口层落账；写失败回 500 并返回 False。"""
        from agent_stack.gateways.external import triggers as TR
        try:
            TR.record_entry_outcome(name, outcome=outcome,
                                    reason=reason, cfg=cfg)
        except OSError as exc:
            self._send(500, {"ok": False,
                             "error": f"受理账本写失败：{exc}"})
            return False
        return True

    def _trigger_reject_invalid(self, cfg, payload: dict, reason: str) -> bool:
        """已知源入口拒绝落账（rejected/invalid 既有词表）。"""
        from agent_stack.gateways.external import triggers as TR
        try:
            TR.record_ledger_outcome(
                cfg, outcome="rejected", reason_code="invalid",
                reason=reason, payload=payload)
        except OSError as exc:
            self._send(500, {"ok": False,
                             "error": f"受理账本写失败：{exc}"})
            return False
        return True

    def _trigger_resolve(self, name: str):
        """加载触发源配置并定位 name；返回 (cfg, ok)，ok=False 时已回包。"""
        from agent_stack.gateways.external import triggers as TR
        cfg_path = str(getattr(self.server, "triggers_config", "") or "")
        try:
            configs = TR.load_triggers(cfg_path or None)
        except TR.TriggerError as exc:
            if not self._trigger_entry(name, "config_error",
                                       f"触发配置非法：{exc}"):
                return None, False
            self._send(500, {"ok": False, "error": f"触发配置非法：{exc}"})
            return None, False
        cfg = next((c for c in configs if c.name == name), None)
        if cfg is None or cfg.kind not in (TR.WEBHOOK, TR.GITHUB_ISSUE):
            reason = (f"没有这个触发源：{name}" if cfg is None else
                      f"触发源 {name} 是 {cfg.kind} 类，"
                      "不认 HTTP 路由，拒绝受理")
            if not self._trigger_entry(name, "unknown_trigger", reason,
                                       cfg=cfg):
                return None, False
            self._send(404, {"ok": False,
                             "error": f"没有这个触发源：{name}"})
            return None, False
        return cfg, True

    def _trigger_signature(self, cfg) -> tuple[str, str]:
        from agent_stack.gateways.external import triggers as TR
        signature = ""
        for header in TR.SIGNATURE_HEADERS.get(cfg.signature_scheme, ()):
            signature = str(self.headers.get(header) or "")
            if signature:
                break
        timestamp = str(
            self.headers.get("X-Slack-Request-Timestamp") or "")
        return signature, timestamp

    def _trigger_signature_reject(self, cfg, payload: dict) -> bool:
        from agent_stack.gateways.external import triggers as TR
        try:
            TR.record_ledger_outcome(
                cfg, outcome="rejected", reason_code="signature",
                reason="webhook 签名校验失败，拒绝受理",
                payload=payload)
        except OSError as exc:
            self._send(500, {"ok": False,
                             "error": f"受理账本写失败：{exc}"})
            return False
        return True

    def _trigger_slack_form(self, cfg, payload: dict, raw: bytes,
                            signature: str, timestamp: str) -> None:
        from agent_stack.gateways.external import triggers as TR
        # slash 应答面：ephemeral 明说受理结果，不回发
        # response_url（归一化也不落账该字段）。
        try:
            req, result = TR.dispatch_event(
                cfg, payload, body=raw, signature=signature,
                timestamp=timestamp)
        except TR.TriggerError as exc:
            self._send(400, {"ok": False, "error": str(exc)})
            return
        except OSError as exc:
            # 受理账本写失败：500 明说让 Slack 重投，
            # 幂等键 trigger_id 兜底不重复建 topic。
            self._send(500, {"ok": False,
                             "error": f"受理账本写失败：{exc}"})
            return
        if req is None:
            self._send(200, {
                "response_type": "ephemeral",
                "text": TR.filter_reason(cfg, payload)
                or "该 slash command 已过滤，未建 topic"})
            return
        if not result.ok:
            self._send(200, {
                "response_type": "ephemeral",
                "text": f"未受理，未建 topic：{result.error}"})
            return
        state = "已受理并新建 topic" if result.created else \
            "已受理过（同一次调用重投），未重复建 topic"
        self._send(200, {
            "response_type": "ephemeral",
            "text": f"{state}：{result.topic}"
                    f"（request_id {req.request_id}）。"
                    "结果不会回发到 Slack，"
                    "请在控制台/交付 outbox 取回。"})

    def _trigger_challenge(self, cfg, payload: dict, name: str) -> bool:
        """Slack 端点验证：返回 True 表示已回包（含 challenge 应答/拒绝）。"""
        from agent_stack.gateways.external import triggers as TR
        # Slack 端点验证：验签通过后才应答 challenge，不建 topic；
        # 形状坏掉（缺 challenge）400 明说。
        try:
            challenge = TR.platform_challenge(cfg, payload)
        except TR.TriggerError as exc:
            if self._trigger_reject_invalid(cfg, payload, str(exc)):
                self._send(400, {"ok": False, "error": str(exc)})
            return True
        if challenge is not None:
            # 先落账再应答：账本故障回 500 让 Slack 重验，
            # 不应答了却没留痕。challenge 值本身不进账本。
            if not self._trigger_entry(
                    name, "challenge",
                    "Slack url_verification 验签通过，"
                    "已应答 challenge，未建 topic", cfg=cfg):
                return True
            self._send(200, {"challenge": challenge})
            return True
        return False

    def _trigger_inject(self, payload: dict) -> dict:
        payload = dict(payload)
        delivery = str(self.headers.get("X-GitHub-Delivery")
                       or self.headers.get("Linear-Delivery") or "")
        if delivery and not payload.get("delivery_id"):
            payload["delivery_id"] = delivery
        # GitHub 事件类型只在头里，注入 payload 供归一化选形状
        # （验签已在原始 body 上完成，注入不影响签名口径）。
        gh_event = str(self.headers.get("X-GitHub-Event") or "")
        if gh_event and not payload.get("github_event"):
            payload["github_event"] = gh_event
        event_id = str(self.headers.get("X-Event-Id") or delivery)
        if event_id and not (payload.get("id") or payload.get("event_id")):
            payload["event_id"] = event_id
        return payload

    def _trigger_dispatch(self, cfg, payload: dict, raw: bytes,
                          signature: str, timestamp: str) -> None:
        from agent_stack.gateways.external import triggers as TR
        try:
            req, result = TR.dispatch_event(
                cfg, payload, body=raw, signature=signature,
                timestamp=timestamp)
        except TR.TriggerError as exc:
            self._send(400, {"ok": False, "error": str(exc)})
            return
        except OSError as exc:
            # 受理账本写失败：500 让对面重试（受理已建 topic
            # 时幂等键落回同一 topic），不假装已落账。
            self._send(500, {"ok": False,
                             "error": f"受理账本写失败：{exc}"})
            return
        if req is None:
            self._send(202, {"ok": True, "filtered": True,
                             "trigger": cfg.name,
                             "note": TR.filter_reason(cfg, payload)
                             or "事件已收到但被触发源过滤规则排除，未建 topic"})
            return
        body = result.to_dict()
        body.update({"trigger": cfg.name, "request_id": req.request_id})
        self._send(200 if result.ok else 400, body)

    def _a2a_push(self, payload: dict) -> None:
        """A2A push 回调接收：归一化进账本，不驱动内部推进。

        鉴权不弱于现有面：do_POST 入口已过 Host/Origin 守卫 +
        token/回环校验，回调方带 Authorization: Bearer <token>
        （send_task push token_env 发的就是这个）。形状非法 400
        不落账；账本写失败 500 让对面重试，不假装已收。
        """
        from agent_stack.gateways.external import a2a_push as PUSH
        try:
            sent_tasks = PUSH.load_sent_tasks()
            expected_credentials = {
                task_id: {
                    "credential_sha256": entry.get("credential_sha256"),
                    "schemes": entry.get("authentication_schemes"),
                }
                for task_id, entry in sent_tasks.items()
                if isinstance(entry, dict)
            }
            row = PUSH.record_push_event(
                payload,
                allowed_task_ids=PUSH.allowed_task_ids(),
                expected_credentials=expected_credentials,
                auth_header=str(self.headers.get("Authorization") or ""))
        except PUSH.A2APushError as exc:
            self._send(getattr(exc, "status_code", 400),
                       {"ok": False, "error": str(exc)})
            return
        except OSError as exc:
            self._send(500, {"ok": False,
                             "error": f"push 账本写失败：{exc}"})
            return
        self._send(200, {"ok": True, "event_id": row["event_id"],
                         "task_id": row["task_id"], "kind": row["kind"],
                         "state": row["state"], "final": row["final"],
                         "duplicate": row["duplicate"]})

    def _route_post(self, parts: list[str], query: dict,
                    payload: dict, raw: bytes = b"",
                    form_encoded: bool = False) -> None:
        if parts in ([], ["v1", "a2a"]):
            principal, admin = self._principal()
            response, extra = A2AE.jsonrpc_response(
                payload, self.headers.get("A2A-Version", ""),
                principal=principal, admin=admin)
            self._send(200, response, extra, stamp=False)
            return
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
        if parts == ["v1", "a2a", "push"]:
            self._a2a_push(payload)
            return
        if len(parts) == 3 and parts[:2] == ["v1", "triggers"]:
            self._trigger(parts[2], payload, raw,
                          form_encoded=form_encoded)
            return
        if (len(parts) == 4 and parts[:2] == ["v1", "deliveries"]
                and parts[3] == "ack"):
            result = EXT.delivery_ack(
                parts[2], by=str(payload.get("by") or "agent-gateway"))
            self._send(200 if result.get("ok") else 400, result)
            return
        self._send(404, {"ok": False, "error": f"没有这个路由：{urlparse(self.path).path}"})


def create_server(host: str = "127.0.0.1", port: int = 9300,
                  token: str = "", *, verbose: bool = True,
                  triggers_config: str = "",
                  role_tokens: dict | None = None,
                  push_token: str = "") -> GatewayServer:
    """建一个可测试的服务器（测试传 port=0 拿随机端口）。"""
    server = GatewayServer((host, int(port)), Handler)
    server.token = str(token or "")
    server.role_tokens = {r: str(t or "") for r, t in
                          (role_tokens or {}).items() if t}
    server.push_token = str(
        push_token
        or os.environ.get("AGENT_STACK_A2A_PUSH_TOKEN", "") or "").strip()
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
    if not _loopback(args.host) and not token \
            and not any(role_tokens.values()):
        # 与 dashboard 同口径：非回环无 token 拒启，不靠每请求 401
        # 兜底（慢速连接照样占满槽位，且反代剥头即变回环全权）。
        print("拒绝启动：非回环绑定必须配置 token"
              "（--token 或 AGENT_STACK_GATEWAY_TOKEN_*）")
        return 2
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
    # doctor 式启动自检：card 鉴权声明与实际鉴权对不上时
    # 启动就明说（请求时还会拒绝发射 card 回 503 留痕）。
    from agent_stack.gateways.external import agent_card as CARD
    try:
        _security = CARD.security_declaration_from_env(os.environ)
        CARD.build_security_schemes(_security)
        for _problem in CARD.security_consistency_problems(
                _security, gateway_token_configured=bool(token),
                external_auth=CARD.external_auth_attested(os.environ)):
            print(f"警告：{_problem}（card 将拒绝发射）")
    except ValueError as exc:
        print(f"警告：Agent Card 鉴权声明无效：{exc}（card 将拒绝发射）")
    try:
        server.serve_forever()
    except KeyboardInterrupt:  # noqa: swallow（Ctrl-C 是操作者主动停止服务：正常退出路径，不需要报错）
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
