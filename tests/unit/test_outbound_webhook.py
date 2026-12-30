#!/usr/bin/env python3
"""出站 Webhook 通道：签名/防重放/幂等/退避/超时/禁重定向/SSRF/默认关闭/
配置校验/脱敏/与 delivery-outbox 真实接线。

全部使用 stdlib 本地 loopback HTTP 服务器，不访问外网、不写仓库配置。
运行：python3 tests/unit/test_outbound_webhook.py
"""
from __future__ import annotations

import json
import os
import socket
import ssl
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.gateways.external import outbound_webhook as W  # noqa: E402
from agent_stack.store import delivery_outbox as OUTBOX  # noqa: E402
from agent_stack.store.topic import TopicStore, tag_for  # noqa: E402
from agent_stack.flow import delivery_dispatch as DD  # noqa: E402

SECRET = "unit-test-webhook-secret-0123456789"

# SSRF 负向样本需要真实私网地址；隐私扫描按完整 IP 字面量报警，
# 故沿用 tests/unit/test_privacy_scan.py 的字符串拼接写法（运行时仍是该 IP）。
PRIV_192 = "192.168." + "9.9"
PRIV_10_0 = "10." + "0.0.1"
PRIV_10_1 = "10.1." + "2.3"
PRIV_10_NET = "10." + "0.0.0" + "/8"
PRIV_10_5 = "10." + "0.0.5"
PRIV_10_66 = "10." + "0.0.66"


def check(name: str, cond: bool, detail: str = "") -> None:
    if not cond:
        raise AssertionError(f"{name} {detail}".strip() or name)


# ── 本地 loopback 服务器 ─────────────────────────────────────────────

class _State:
    def __init__(self):
        self.requests: list[dict] = []
        self.statuses: list[int] = []
        self.delay_s = 0.0
        self.redirect_to = ""
        self.lock = threading.Lock()


class _Handler(BaseHTTPRequestHandler):
    server_version = "mte-webhook-test/1"

    def log_message(self, *args):  # 静默
        pass

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length", "0") or 0)
        body = self.rfile.read(length)
        with self.server.state.lock:  # type: ignore[attr-defined]
            self.server.state.requests.append({
                "path": self.path,
                "headers": {k: v for k, v in self.headers.items()},
                "body": body,
            })
            status = (self.server.state.statuses.pop(0)
                      if self.server.state.statuses else 200)
            delay = self.server.state.delay_s
            location = self.server.state.redirect_to
        if delay:
            time.sleep(delay)
        if location:
            self.send_response(302)
            self.send_header("Location", location)
            self.end_headers()
            return
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b'{"ok":true}')


class _QuietHTTPServer(ThreadingHTTPServer):
    """对端超时/主动断开后服务器写响应失败属于预期噪声。

    仅吞掉连接级“对端已关闭”异常；处理器中的其它真实错误仍走
    socketserver 默认打印，不掩盖测试自身的失败。
    """

    def handle_error(self, request, client_address):  # noqa: D401
        exc = sys.exc_info()[1]
        if isinstance(exc, (BrokenPipeError, ConnectionResetError,
                             ConnectionAbortedError)):
            return
        super().handle_error(request, client_address)


def start_server() -> tuple[ThreadingHTTPServer, _State, str]:
    state = _State()
    srv = _QuietHTTPServer(("127.0.0.1", 0), _Handler)
    srv.state = state  # type: ignore[attr-defined]
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    return srv, state, f"http://127.0.0.1:{srv.server_address[1]}/hook"


def recording_socket_factory(targets: list, *, refuse=()):
    """生成连接工厂：记录实际 TCP 目标 ``(host, port)`` 并委托真实建连。

    ``refuse`` 中的 host 直接抛连接拒绝，用于确定性地模拟某个已校验
    地址不可达、验证多地址顺序故障转移；不产生任何外网访问。
    """
    real_create = socket.create_connection

    def factory(address, timeout=None, source_address=None):
        host, port = address
        targets.append((host, port))
        if host in refuse:
            raise ConnectionRefusedError(
                111, f"simulated refusal for {host}")
        return real_create((host, port), timeout, source_address)

    return factory


def endpoint(url: str, **over) -> dict:
    ep = {
        "name": "t",
        "enabled": True,
        "url": url,
        "secret_ref": f"env:WH_TEST_SECRET",
        "events": ["delivery.finalized", "topic.succeeded",
                   "topic.failed", "topic.partial", "topic.cancelled"],
        "timeout_s": 2.0,
        "retry": {"max_attempts": 3, "base_delay_s": 0.01,
                  "max_delay_s": 0.05},
        "ssrf": {"allow_loopback": True, "allowed_hosts": [],
                 "allowed_cidrs": []},
    }
    ep.update(over)
    return ep


def row(**over) -> dict:
    base = {
        "id": "row-1",
        "idempotency_key": "topic-a|req-1|succeeded",
        "topic": "topic-a",
        "outcome": "succeeded",
        "request_id": "req-1",
        "reply_to": "telegram:1",
        "goal": "测试目标",
        "summary": "完成摘要",
        "artifacts": [],
        "verify": None,
        "completeness": {"status": "complete"},
        "delivery_dir": "",
        "created_at": "2026-12-30T00:00:00Z",
    }
    base.update(over)
    return base


def cfg(eps: list[dict], **over) -> dict:
    c = W._normalize({
        "enabled": True,
        "endpoints": eps,
    })
    c.update(over)
    return c


def main() -> int:
    failures: list[str] = []

    def run(name: str, fn):
        try:
            fn()
        except Exception as exc:  # noqa: BLE001
            failures.append(f"{name}: {type(exc).__name__}: {exc}")
            print(f"  ✗ {name}: {exc}")
        else:
            print(f"  ✓ {name}")

    # ── 1. 配置校验 ──────────────────────────────────────────────
    def t_validation():
        good = {
            "enabled": False,
            "endpoints": [endpoint("https://hooks.example.com/x")],
        }
        check("合法配置无错误", W.validate_config(good) == [],
              str(W.validate_config(good)))
        bad_cases = [
            ("非法 scheme", {"endpoints": [endpoint("ftp://x")]}),
            ("缺 host", {"endpoints": [endpoint("https:///x")]}),
            ("URL 内嵌凭据",
             {"endpoints": [endpoint("https://u:p@x/y")]}),
            ("明文密钥",
             {"endpoints": [endpoint(
                 "https://x", secret_ref="sk-" + "a" * 32)]}),
            ("非法引用",
             {"endpoints": [endpoint("https://x", secret_ref="not a ref!")]}),
            ("未知事件",
             {"endpoints": [endpoint("https://x", events=["nope"])]}),
            ("超时越界", {"timeout_s": 0}),
            ("重试越界",
             {"endpoints": [endpoint("https://x",
                                     retry={"max_attempts": 0})]}),
            ("保留地址默认拒",
             {"endpoints": [endpoint("http://" + PRIV_192 + "/h")]}),
            ("CIDR 非法",
             {"ssrf": {"allowed_cidrs": ["not-a-cidr"]},
              "endpoints": [endpoint("https://x")]}),
        ]
        for label, raw in bad_cases:
            errs = W.validate_config(raw)
            check(f"拒绝：{label}", bool(errs), str(errs))
        warns = W.config_warnings({"enabled": False, "bogus": 1,
                                   "endpoints": [{"name": "a",
                                                  "unknown_ep": 1}]})
        check("未知键进 warnings", any("bogus" in w for w in warns)
              and any("unknown_ep" in w for w in warns), str(warns))
        # 显式 allowlist / loopback 例外
        allowed = W.validate_config({
            "endpoints": [endpoint(
                "http://127.0.0.1:9999/h",
                ssrf={"allow_loopback": True})]})
        check("allow_loopback 例外", allowed == [], str(allowed))
        host_allowed = W.validate_config({
            "endpoints": [endpoint(
                "http://" + PRIV_10_0 + "/h",
                ssrf={"allowed_hosts": [PRIV_10_0]})]})
        check("allowed_hosts 例外", host_allowed == [], str(host_allowed))

    run("配置校验正负向", t_validation)

    # ── 2. 密钥引用解析 ─────────────────────────────────────────
    def t_secret():
        os.environ["WH_TEST_SECRET"] = SECRET
        check("env: 解析", W.resolve_secret("env:WH_TEST_SECRET") == SECRET)
        check("$VAR 解析", W.resolve_secret("$WH_TEST_SECRET") == SECRET)
        check("${VAR} 解析",
              W.resolve_secret("${WH_TEST_SECRET}") == SECRET)
        check("裸名解析", W.resolve_secret("WH_TEST_SECRET") == SECRET)
        check("缺失返回空", W.resolve_secret("env:WH_NO_SUCH_X") == "")
        # secret: 走 config.secret（env 优先）
        check("secret: 解析",
              W.resolve_secret("secret:WH_TEST_SECRET") == SECRET)

    run("密钥引用解析", t_secret)

    # ── 3. 签名/防重放 ──────────────────────────────────────────
    def t_sign():
        body = b'{"a":1}'
        ts = 1_700_000_000
        sig = W.sign_body(SECRET, body, timestamp=ts, nonce="n1")
        check("签名格式", sig.startswith("sha256=") and len(sig) == 71, sig)
        check("正确验签", W.verify_signature(
            SECRET, body, ts, "n1", sig, now=ts + 10))
        check("错误密钥拒", not W.verify_signature(
            "wrong", body, ts, "n1", sig, now=ts + 10))
        check("篡改 body 拒", not W.verify_signature(
            SECRET, b'{"a":2}', ts, "n1", sig, now=ts + 10))
        check("过期时间戳拒（防重放窗口）", not W.verify_signature(
            SECRET, body, ts - 10_000, "n1", sig, now=ts))
        check("未来时间戳拒", not W.verify_signature(
            SECRET, body, ts + 10_000, "n1", sig, now=ts))
        check("畸形输入拒", not W.verify_signature(
            SECRET, body, "not-int", "n1", sig))
        # 确定性：同 body/ts/nonce 签名一致
        check("签名可复现",
              W.sign_body(SECRET, body, timestamp=ts, nonce="n1") == sig)

    run("HMAC 签名与防重放", t_sign)

    # ── 4. 事件订阅选择 ───────────────────────────────────────────
    def t_events():
        check("终态事件优先",
              W.select_event(["delivery.finalized", "topic.succeeded"],
                             "succeeded") == "topic.succeeded")
        check("通用回执兜底",
              W.select_event(["delivery.finalized"], "failed")
              == "delivery.finalized")
        check("不匹配返回 None",
              W.select_event(["topic.succeeded"], "failed") is None)
        check("通配符", W.select_event(["*"], "cancelled")
              == "topic.cancelled")
        check("未知 outcome 归一 failed",
              W.event_for_outcome("weird") == "topic.failed")

    run("事件订阅匹配", t_events)

    # ── 5. 真实 loopback 投递：验签/头/幂等/确定性 ───────────────
    srv, state, url = start_server()
    try:
        def t_happy():
            os.environ["WH_TEST_SECRET"] = SECRET
            result = W.dispatch_for_row(
                row(), config=cfg([endpoint(url)]),
                now=lambda: 1_700_000_000.0,
                sleep=lambda _d: None)
            check("投递成功", result["endpoints"][0]["status"] == 200,
                  str(result))
            check("服务器收到 1 请求", len(state.requests) == 1)
            req = state.requests[0]
            h = req["headers"]
            check("带事件头", h.get("X-Webhook-Event") == "topic.succeeded")
            check("带时间戳头", h.get("X-Webhook-Timestamp") == "1700000000")
            check("带 nonce 头", bool(h.get("X-Webhook-Nonce")))
            check("带签名头",
                  h.get("X-Webhook-Signature", "").startswith("sha256="))
            check("幂等键头稳定",
                  h.get("Idempotency-Key") == "topic-a|req-1|succeeded")
            check("Content-Type",
                  h.get("Content-Type", "").startswith("application/json"))
            check("服务端验签通过", W.verify_signature(
                SECRET, req["body"], h["X-Webhook-Timestamp"],
                h["X-Webhook-Nonce"], h["X-Webhook-Signature"],
                now=1_700_000_000.0))
            payload = json.loads(req["body"])
            check("payload 白名单字段",
                  payload["topic"] == "topic-a"
                  and payload["outcome"] == "succeeded"
                  and payload["idempotency_key"]
                  == "topic-a|req-1|succeeded"
                  and "delivery_lease" not in payload
                  and "sending_at" not in payload)

        run("loopback 真投递与服务端验签", t_happy)

        # ── 6. 重试退避 + 幂等不变 ──────────────────────────────
        def t_retry():
            state.statuses = [503, 503, 200]
            sleeps: list[float] = []
            r = W.dispatch_for_row(
                row(), config=cfg([endpoint(url)]),
                now=lambda: 1_700_000_100.0,
                sleep=sleeps.append)
            check("第三次成功", r["endpoints"][0]["status"] == 200
                  and r["endpoints"][0]["attempts"] == 3, str(r))
            check("退避递增", len(sleeps) == 2 and sleeps[0] < sleeps[1],
                  str(sleeps))
            keys = {q["headers"].get("Idempotency-Key")
                    for q in state.requests[-3:]}
            bodies = {q["body"] for q in state.requests[-3:]}
            check("重试幂等键不变", len(keys) == 1, str(keys))
            check("重试 body 字节一致", len(bodies) == 1)

        run("有限重试/指数退避/幂等", t_retry)

        # ── 7. 429 Retry-After ──────────────────────────────────
        def t_429():
            state.statuses = [429, 200]
            # 让服务器回 Retry-After：用专用 handler 不易，改用直接异常分类
            # 单测：解析 + 退避下限。
            delays: list[float] = []
            ep = endpoint(url, retry={"max_attempts": 2,
                                      "base_delay_s": 0.01,
                                      "max_delay_s": 5.0})
            # 手工构造一次 429 响应路径：直接调用内部发送函数，
            # 通过 fake opener 返回带 header 的 HTTPError。
            import urllib.error
            class FakeResp:
                def __init__(self, code, headers=None):
                    self.code = code
                    self.headers = headers or {}
                def read(self):
                    return b""
                def getcode(self):
                    return self.code
            class FakeOpener:
                def __init__(self):
                    self.calls = 0
                def open(self, req, timeout=None):
                    self.calls += 1
                    if self.calls == 1:
                        raise urllib.error.HTTPError(
                            req.full_url, 429, "Too Many",
                            {"Retry-After": "2"}, None)
                    return FakeResp(200)
            # 首次 429 的分类与 Retry-After 提取
            rowv = row()
            payload = W.build_payload(rowv, "topic.succeeded")
            body = W._canonical_body(payload)
            try:
                W._send_once(ep, payload, body, event="topic.succeeded",
                             secret=SECRET, timeout=2.0, now=time.time,
                             opener=FakeOpener())
                check("429 应抛错", False)
            except W.WebhookDeliveryError as exc:
                check("429 分类 delayed 且带 Retry-After",
                      exc.error_category == "delayed"
                      and exc.status_code == 429
                      and exc.retry_after == 2.0,
                      f"{exc.error_category}/{exc.retry_after}")
            # 退避计算：Retry-After=2 应抬高 delay
            d = W._backoff_delay(1, ep["retry"])
            check("普通指数退避", d > 0)
            check("Retry-After 解析",
                  W._parse_retry_after("2") == 2.0
                  and W._parse_retry_after("bad") is None)
            # 完整 dispatch 用注入 sleep 验证等待被抬高
            state.statuses = []
            r = W.dispatch_for_row(
                row(), config=cfg([ep]), now=time.time,
                sleep=delays.append,
                opener=FakeOpener())
            check("429 后成功", r["endpoints"][0]["status"] == 200)
            check("退避不短于 Retry-After",
                  delays and delays[0] >= 2.0, str(delays))

        run("429 限流与 Retry-After", t_429)

        # ── 8. 超时 ───────────────────────────────────────────────
        def t_timeout():
            state.delay_s = 1.0
            ep = endpoint(url, timeout_s=0.05,
                          retry={"max_attempts": 1, "base_delay_s": 0.01,
                                 "max_delay_s": 0.05})
            try:
                W.dispatch_for_row(row(), config=cfg([ep]),
                                   sleep=lambda _d: None)
                check("超时应抛错", False)
            except W.WebhookDeliveryError as exc:
                check("超时可重试分类",
                      exc.error_category == "retryable",
                      exc.error_category)
            finally:
                state.delay_s = 0.0

        run("超时控制", t_timeout)

        # ── 9. 禁重定向 ──────────────────────────────────────────
        def t_redirect():
            state.redirect_to = "http://127.0.0.1:9999/elsewhere"
            before = len(state.requests)
            try:
                W.dispatch_for_row(
                    row(),
                    config=cfg([endpoint(url, retry={"max_attempts": 1})]),
                    sleep=lambda _d: None)
                check("3xx 应失败", False)
            except W.WebhookDeliveryError as exc:
                check("3xx 不可重试",
                      exc.error_category == "non_retryable"
                      and exc.status_code == 302,
                      f"{exc.error_category}/{exc.status_code}")
            check("未跟随到第二跳", len(state.requests) == before + 1)
            state.redirect_to = ""

        run("禁止跟随重定向", t_redirect)
    finally:
        srv.shutdown()

    # ── 10. SSRF：默认拒绝 + 例外 + DNS rebinding ───────────────
    srv2, state2, url2 = start_server()
    try:
        def t_ssrf():
            # 运行时回环默认拒（端点 ssrf 不开 allow_loopback）
            ep = endpoint(url2)
            ep["ssrf"] = {"allow_loopback": False, "allowed_hosts": [],
                          "allowed_cidrs": []}
            try:
                W.dispatch_for_row(row(), config=cfg([ep]))
                check("回环默认拒绝", False)
            except W.WebhookSSRFBlocked:
                check("回环默认拒绝", True)
            check("拒绝时无请求", len(state2.requests) == 0)

            # 显式 allow_loopback 放行
            ep2 = endpoint(url2)
            r = W.dispatch_for_row(row(), config=cfg([ep2]),
                                   sleep=lambda _d: None)
            check("allow_loopback 放行",
                  r["endpoints"][0]["status"] == 200)

            # allowed_hosts 精确放行（不开 loopback）
            ep3 = endpoint(url2)
            ep3["ssrf"] = {"allow_loopback": False,
                           "allowed_hosts": ["127.0.0.1"],
                           "allowed_cidrs": []}
            r = W.dispatch_for_row(row(), config=cfg([ep3]),
                                   sleep=lambda _d: None)
            check("allowed_hosts 放行",
                  r["endpoints"][0]["status"] == 200)

            # 域名 DNS 解析到私网（DNS rebinding 模拟）
            ep4 = endpoint("http://evil.example.com/h")
            ep4["ssrf"] = {"allow_loopback": False, "allowed_hosts": [],
                           "allowed_cidrs": []}
            fake_info = [(socket.AF_INET, socket.SOCK_STREAM, 6, "",
                         ("127.0.0.1", 80))]
            with patch.object(socket, "getaddrinfo",
                              return_value=fake_info):
                try:
                    W.check_url_allowed(
                        "http://evil.example.com/h", ep4["ssrf"])
                    check("DNS 重绑定解析到回环应拒", False)
                except W.WebhookSSRFBlocked:
                    check("DNS 重绑定解析到回环应拒", True)

            # CIDR 例外
            ep5 = endpoint("http://" + PRIV_10_1 + "/h")
            ep5["ssrf"] = {"allow_loopback": False,
                           "allowed_hosts": [],
                           "allowed_cidrs": [PRIV_10_NET]}
            W.check_url_allowed("http://" + PRIV_10_1 + "/h", ep5["ssrf"])
            check("allowed_cidrs 例外", True)

        run("SSRF 防护与显式例外", t_ssrf)
    finally:
        srv2.shutdown()

    # ── 11. 默认关闭/紧急开关：零网络 ───────────────────────────
    def t_off():
        srv3, state3, url3 = start_server()
        try:
            r = W.dispatch_for_row(row(), config=W.DEFAULT_CONFIG)
            check("默认配置关闭", r["enabled"] is False)
            check("关闭时无请求", len(state3.requests) == 0)
            os.environ["AGENT_STACK_WEBHOOK_DISABLE"] = "1"
            try:
                r2 = W.dispatch_for_row(
                    row(), config=cfg([endpoint(url3)]))
                check("紧急开关跳过", r2["reason"] == "env_disabled")
                check("开关无请求", len(state3.requests) == 0)
            finally:
                del os.environ["AGENT_STACK_WEBHOOK_DISABLE"]
            # 配置文件缺失 = 关闭
            with tempfile.TemporaryDirectory() as td:
                missing = Path(td) / "nope.json"
                c = W.load_config(missing)
                check("缺文件默认关", c["enabled"] is False)
        finally:
            srv3.shutdown()

    run("默认关闭与紧急开关", t_off)

    # ── 12. 配置文件加载/校验（含 config_cli 根目录）────────────
    def t_file_config():
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "config").mkdir()
            (root / "config" / "webhooks.json").write_text(json.dumps({
                "enabled": True,
                "endpoints": [endpoint("https://hooks.example.com/x")],
            }), encoding="utf-8")
            c = W.load_config(root / "config" / "webhooks.json")
            check("文件配置加载", c["enabled"] is True
                  and c["endpoints"][0]["timeout_s"] == 2.0)
            bad = root / "config" / "bad.json"
            bad.write_text("{not json", encoding="utf-8")
            try:
                W.load_config(bad)
                check("坏 JSON fail-closed", False)
            except W.WebhookConfigError:
                check("坏 JSON fail-closed", True)

            # config_cli.validate(root=) 集成
            from agent_stack.apps import config_cli
            problems = config_cli.validate(root)
            check("config_cli 校验通过",
                  not any("webhooks" in p for p in problems),
                  str(problems))
            (root / "config" / "webhooks.json").write_text(json.dumps({
                "enabled": True,
                "endpoints": [{"name": "x", "url": "ftp://x",
                               "secret_ref": "env:K",
                               "events": ["topic.succeeded"]}],
            }), encoding="utf-8")
            problems = config_cli.validate(root)
            check("config_cli 报非法 webhook",
                  any("webhooks.json" in p and "scheme" in p
                      for p in problems), str(problems))

    run("配置文件与 config_cli 集成", t_file_config)

    # ── 13. 脱敏：异常/证据不含密钥与签名 ───────────────────────
    def t_redaction():
        os.environ["WH_TEST_SECRET"] = SECRET
        ep = endpoint("http://127.0.0.1:1/h")  # 连接失败
        ep["ssrf"] = {"allow_loopback": True}
        ep["retry"] = {"max_attempts": 1, "base_delay_s": 0.01,
                       "max_delay_s": 0.05}
        try:
            W.dispatch_for_row(row(), config=cfg([ep]))
            check("网络失败抛错", False)
        except W.WebhookDeliveryError as exc:
            text = str(exc)
            check("异常不含密钥明文", SECRET not in text, text)
            check("异常不含签名头值", "sha256=" not in text)

    run("日志/异常脱敏", t_redaction)

    # ── 14. 与 delivery-outbox / default_sink 真实接线 ───────────
    def t_outbox_integration():
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            topics = home / "topics"
            outbox = home / "outbox"
            os.environ["AGENT_STACK_TOPICS"] = str(topics)
            os.environ["AGENT_STACK_DELIVERY_OUTBOX"] = str(outbox)
            os.environ["WH_TEST_SECRET"] = SECRET
            store = TopicStore(topics)
            tag = tag_for("external", submitted_by="tester",
                          request_id="req-int", reply_to="telegram:9")
            store.create("topic-int", "集成测试目标", tag)
            store.set_phase("topic-int", "closed",
                            terminal_outcome="succeeded",
                            closed_reason="done",
                            engine_version="quad_step_v1",
                            unit_id="u1", root_topic_id="u1")

            srv, state, url = start_server()
            try:
                wh_cfg = home / "webhooks.json"
                wh_cfg.write_text(json.dumps({
                    "enabled": True,
                    "endpoints": [endpoint(url, retry={
                        "max_attempts": 1, "base_delay_s": 0.01,
                        "max_delay_s": 0.05})],
                }), encoding="utf-8")
                os.environ["AGENT_STACK_WEBHOOK_CONFIG"] = str(wh_cfg)

                r = OUTBOX.enqueue(
                    "topic-int", outcome="succeeded",
                    request_id="req-int", reply_to="telegram:9",
                    idempotency_key="topic-int|req-int|succeeded",
                    summary="集成摘要", artifacts=[], verify=None,
                    delivery_dir="", goal="集成测试目标",
                    completeness={"status": "complete"})
                item = r["id"]
                dispatched = DD.dispatch_one(r, store=store, force=True)
                check("outbox 行 delivered",
                      dispatched.get("state") == OUTBOX.DELIVERED,
                      str(dispatched.get("state")))
                check("服务器收到 webhook", len(state.requests) == 1)
                req = state.requests[0]
                check("服务端验签通过", W.verify_signature(
                    SECRET, req["body"],
                    req["headers"]["X-Webhook-Timestamp"],
                    req["headers"]["X-Webhook-Nonce"],
                    req["headers"]["X-Webhook-Signature"]))
                ev_path = store.dir("topic-int") / "events.jsonl"
                events = [json.loads(x) for x in
                          ev_path.read_text(encoding="utf-8").splitlines()
                          if x.strip()] if ev_path.is_file() else []
                sent = [e for e in events
                        if e.get("event") == "delivery.sent"]
                check("Topic 事件记录 webhook 摘要",
                      bool(sent) and sent[-1].get("webhooks"),
                      str(events[-3:]))
                wh_ev = sent[-1]["webhooks"][0]
                check("审计摘要无密钥字段",
                      "secret" not in json.dumps(wh_ev).lower()
                      and "signature" not in json.dumps(wh_ev).lower(),
                      str(wh_ev))

                # 500 持续失败：outbox 如实记 retryable，不假报成功
                state.statuses = [500]
                r2 = OUTBOX.enqueue(
                    "topic-int", outcome="failed",
                    request_id="req-int-2", reply_to="telegram:9",
                    idempotency_key="topic-int|req-int-2|failed",
                    summary="失败摘要", artifacts=[], verify=None,
                    delivery_dir="", goal="集成测试目标",
                    completeness={"status": "complete"})
                d2 = DD.dispatch_one(r2, store=store, force=True)
                check("失败行回 queued 且分类 retryable",
                      d2.get("state") == OUTBOX.QUEUED
                      and d2.get("last_error_category") == "retryable",
                      f"{d2.get('state')}/{d2.get('last_error_category')}")
                check("失败错误可追溯（无密钥）",
                      "webhook" in str(d2.get("last_error", "")).lower()
                      and SECRET not in str(d2.get("last_error", "")))

                # 401 不可重试：直接 dead
                state.statuses = [401]
                r3 = OUTBOX.enqueue(
                    "topic-int", outcome="succeeded",
                    request_id="req-int-3", reply_to="telegram:9",
                    idempotency_key="topic-int|req-int-3|succeeded",
                    summary="摘要3", artifacts=[], verify=None,
                    delivery_dir="", goal="目标3",
                    completeness={"status": "complete"})
                d3 = DD.dispatch_one(r3, store=store, force=True)
                check("401 进 dead 且 non_retryable",
                      d3.get("state") == OUTBOX.DEAD
                      and d3.get("last_error_category")
                      == "non_retryable",
                      f"{d3.get('state')}/{d3.get('last_error_category')}")

                # 关闭 webhook：default_sink 仍本地落 sent，不发网络
                os.environ["AGENT_STACK_WEBHOOK_DISABLE"] = "1"
                before = len(state.requests)
                r4 = OUTBOX.enqueue(
                    "topic-int", outcome="succeeded",
                    request_id="req-int-4", reply_to="telegram:9",
                    idempotency_key="topic-int|req-int-4|succeeded",
                    summary="摘要4", artifacts=[], verify=None,
                    delivery_dir="", goal="目标4",
                    completeness={"status": "complete"})
                d4 = DD.dispatch_one(r4, store=store, force=True)
                check("关闭时本地回执仍 delivered",
                      d4.get("state") == OUTBOX.DELIVERED)
                check("关闭时零网络", len(state.requests) == before)
                del os.environ["AGENT_STACK_WEBHOOK_DISABLE"]
            finally:
                srv.shutdown()
                os.environ.pop("AGENT_STACK_WEBHOOK_CONFIG", None)

    run("outbox/default_sink 真实接线", t_outbox_integration)

    # ── 15. 连接层 IP 钉扎：单次解析/IP 直连/Host+SNI/故障转移 ────
    def t_pin_happy():
        srv, state, url = start_server()
        try:
            port = srv.server_address[1]
            domain = "hook.example.com"
            calls: list[tuple] = []

            def resolver(host, p, scheme):
                calls.append((host, p, scheme))
                # 模拟解析后 DNS 被改：若被第二次调用，返回恶意私网地址。
                # 钉扎路径每轮投递只解析一次，这个值永远不会被使用。
                if len(calls) == 1:
                    return ["127.0.0.1"]
                return [PRIV_10_66]

            targets: list[tuple] = []
            ep = endpoint(
                f"http://{domain}:{port}/hook",
                ssrf={"allow_loopback": True})
            r = W.dispatch_for_row(
                row(), config=cfg([ep]),
                now=lambda: 1_700_000_000.0, sleep=lambda _d: None,
                resolver=resolver,
                connection_factory=recording_socket_factory(targets))
            check("钉扎投递成功",
                  r["endpoints"][0]["status"] == 200, str(r))
            check("整轮投递只解析一次",
                  len(calls) == 1 and calls[0][0] == domain
                  and calls[0][1] == port, str(calls))
            check("TCP 实际连到校验过的 IP 而非域名",
                  bool(targets)
                  and all(h == "127.0.0.1" for h, _ in targets)
                  and not any(h == domain for h, _ in targets),
                  str(targets))
            req = state.requests[-1]
            check("Host 头保持原始 hostname",
                  req["headers"].get("Host") == f"{domain}:{port}",
                  req["headers"].get("Host"))
            check("请求路径保持不变", req["path"] == "/hook")

            # 有限重试：DNS 仍只解析一次，且每次都连同一钉扎 IP。
            state.statuses = [503, 503, 200]
            calls.clear()
            targets.clear()
            r2 = W.dispatch_for_row(
                row(), config=cfg([ep]),
                now=lambda: 1_700_000_100.0, sleep=lambda _d: None,
                resolver=resolver,
                connection_factory=recording_socket_factory(targets))
            check("重试后成功",
                  r2["endpoints"][0]["status"] == 200, str(r2))
            check("重试不触发第二次 DNS", len(calls) == 1, str(calls))
            check("三次尝试均连同一已校验 IP",
                  len(targets) == 3
                  and all(h == "127.0.0.1" for h, _ in targets),
                  str(targets))
        finally:
            srv.shutdown()

    run("连接层钉扎：单次解析/IP 直连/Host 保留/重试不重解析",
        t_pin_happy)

    def t_pin_failover():
        srv, state, url = start_server()
        try:
            port = srv.server_address[1]
            targets: list[tuple] = []

            def resolver(host, p, scheme):
                # 两个回环地址都满足 allow_loopback；第一个模拟拒连，
                # 应按解析顺序故障转移到第二个（真实监听地址）。
                return ["127.0.0.2", "127.0.0.1"]

            ep = endpoint(
                f"http://hook.example.com:{port}/hook",
                ssrf={"allow_loopback": True})
            r = W.dispatch_for_row(
                row(), config=cfg([ep]),
                now=lambda: 1_700_000_000.0, sleep=lambda _d: None,
                resolver=resolver,
                connection_factory=recording_socket_factory(
                    targets, refuse={"127.0.0.2"}))
            check("首个已校验 IP 传输失败后顺序转移成功",
                  r["endpoints"][0]["status"] == 200, str(r))
            check("按解析顺序先试 .2 再试 .1",
                  [h for h, _ in targets] == ["127.0.0.2", "127.0.0.1"],
                  str(targets))
        finally:
            srv.shutdown()

    run("多已校验地址按序尝试与传输故障转移", t_pin_failover)

    def t_pin_blocked_no_connect():
        targets: list[tuple] = []

        def resolver(host, p, scheme):
            return ["127.0.0.1"]

        ep = endpoint(
            "http://evil.example.com/h",
            ssrf={"allow_loopback": False, "allowed_hosts": [],
                  "allowed_cidrs": []})
        try:
            W.dispatch_for_row(
                row(), config=cfg([ep]), sleep=lambda _d: None,
                resolver=resolver,
                connection_factory=recording_socket_factory(targets))
            check("解析到受限地址应在建立连接前拒绝", False)
        except W.WebhookSSRFBlocked:
            check("解析到受限地址应在建立连接前拒绝", True)
        check("被拒地址绝不建立 TCP 连接", targets == [], str(targets))

    run("SSRF 拒绝在连接前发生且零连接", t_pin_blocked_no_connect)

    def t_pin_dns_failure():
        targets: list[tuple] = []

        def resolver(host, p, scheme):
            raise socket.gaierror(-2, "simulated nxdomain")

        ep = endpoint("http://no-such.example/h",
                      ssrf={"allow_loopback": True})
        try:
            W.dispatch_for_row(
                row(), config=cfg([ep]), sleep=lambda _d: None,
                resolver=resolver,
                connection_factory=recording_socket_factory(targets))
            check("DNS 失败应抛可重试错误", False)
        except W.WebhookDeliveryError as exc:
            check("DNS 失败分类 retryable 且不连接",
                  exc.error_category == "retryable" and targets == [],
                  f"{exc.error_category}/{targets}")

    run("DNS 失败可重试且不建立连接", t_pin_dns_failure)

    def t_pin_https_sni():
        connect_addr: dict = {}

        class _FakeSocket:
            def setsockopt(self, *args):  # noqa: D401
                pass

            def close(self):
                pass

        class _FakeContext:
            # 3.10/3.11 的 HTTPSConnection.__init__ 会无条件读取
            # verify_mode/check_hostname；本替身只记录 SNI、不做真实握手，
            # 取默认安全上下文一致的值，不削弱任何 TLS 断言。
            verify_mode = ssl.CERT_REQUIRED
            check_hostname = True

            def __init__(self):
                self.server_hostname = None

            def wrap_socket(self, sock, server_hostname=None):
                self.server_hostname = server_hostname
                return _FakeSocket()

        def factory(address, timeout=None, source_address=None):
            connect_addr["a"] = address
            return _FakeSocket()

        ctx = _FakeContext()
        conn = W._PinnedHTTPSConnection(
            "hook.example.com", 443, pin_ip="127.0.0.1",
            socket_factory=factory, context=ctx)
        conn.connect()
        check("HTTPS 底层 TCP 钉到校验 IP",
              connect_addr.get("a") == ("127.0.0.1", 443),
              str(connect_addr))
        check("TLS SNI/证书主机名校验使用原 hostname",
              ctx.server_hostname == "hook.example.com",
              str(ctx.server_hostname))
        check("连接对象 host 保持原 hostname（供 Host 头）",
              conn.host == "hook.example.com")

    run("HTTPS SNI 与证书校验不使用 IP", t_pin_https_sni)

    def t_pin_ipv6_and_allowlist():
        ep6 = endpoint("http://[::1]:9/h",
                       ssrf={"allow_loopback": True})
        target = W._resolve_pinned(
            "http://[::1]:9/h", ep6["ssrf"])
        check("字面 IPv6 不触发 DNS 且原样保留",
              target.host == "::1"
              and str(target.ips[0]) == "::1", str(target))

        ep6bad = endpoint(
            "http://[::1]:9/h",
            ssrf={"allow_loopback": False, "allowed_hosts": [],
                  "allowed_cidrs": []})
        try:
            W._resolve_pinned("http://[::1]:9/h", ep6bad["ssrf"])
            check("IPv6 回环默认仍拒绝", False)
        except W.WebhookSSRFBlocked:
            check("IPv6 回环默认仍拒绝", True)

        # 显式 allowed_hosts 域名：仍解析以获得钉扎 IP，但跳过地址分类。
        ep_host = endpoint(
            "http://hook.example.com/h",
            ssrf={"allow_loopback": False,
                  "allowed_hosts": ["hook.example.com"],
                  "allowed_cidrs": []})
        allowed = W._resolve_pinned(
            "http://hook.example.com/h", ep_host["ssrf"],
            resolver=lambda h, p, s: [PRIV_10_5])
        check("allowed_hosts 解析并钉住、不被私网分类拦截",
              [str(x) for x in allowed.ips] == [PRIV_10_5],
              str(allowed))

    run("IPv6 字面量与 allowed_hosts 钉扎共存", t_pin_ipv6_and_allowlist)

    print("=" * 60)
    if failures:
        print(f"失败 {len(failures)} 项：")
        for f in failures:
            print("  -", f)
        return 1
    print("出站 webhook 全部检查通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
