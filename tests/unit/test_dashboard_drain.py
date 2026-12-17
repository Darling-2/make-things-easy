#!/usr/bin/env python3
"""超限请求体 drain 必须有总时限，不能被慢连接长期占用。"""
from __future__ import annotations

import socket
import sys
import time
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "src"))

import importlib.util  # noqa: E402

_spec = importlib.util.spec_from_file_location("agent_dashboard_drain_test",
                                               ROOT / "scripts" / "agent-dashboard.py")
DASH = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(DASH)


class SlowReader:
    """每次 read1 只给很少字节；模拟客户端长期不发完。"""
    def __init__(self):
        self.calls = 0

    def read1(self, n):
        self.calls += 1
        time.sleep(0.03)
        return b"x" * min(64, n)


class Writer:
    def __init__(self):
        self.body = b""

    def write(self, data):
        self.body += data


class FakeHandler:
    def __init__(self):
        self.rfile = SlowReader()
        self.connection = types.SimpleNamespace(sock=None)
        self.close_connection = False
        self.sent = []
        self.wfile = Writer()

    _reject_body_too_large = DASH.Handler._reject_body_too_large
    _drain_request_body = DASH.Handler._drain_request_body
    _reject_body = DASH.Handler._reject_body
    _handle_login = DASH.Handler._handle_login
    _origin_ok = DASH.Handler._origin_ok
    _send = DASH.Handler._send

    def send_response(self, code):
        self.sent.append(code)

    def send_header(self, *_args):
        pass

    def end_headers(self):
        pass


class SocketHandler(FakeHandler):
    """使用真实 socket 作为 connection，覆盖生产对象没有 .sock 的情况。"""
    def __init__(self, conn):
        super().__init__()
        self.connection = conn
        self.rfile = conn.makefile("rb")


def main() -> int:
    old = DASH.MAX_BODY_DRAIN_SECONDS
    DASH.MAX_BODY_DRAIN_SECONDS = 0.12
    try:
        h = FakeHandler()
        started = time.monotonic()
        h._reject_body_too_large(10 * 1024 * 1024)
        elapsed = time.monotonic() - started
    finally:
        DASH.MAX_BODY_DRAIN_SECONDS = old
    assert elapsed < 1.0, f"drain 超过总时限：{elapsed:.2f}s"
    assert h.close_connection is True
    assert h.sent == [413], h.sent
    assert h.rfile.calls < 20, f"读取次数未受 deadline 限制：{h.rfile.calls}"
    print(f"慢请求 drain 有界：{elapsed:.2f}s，{h.rfile.calls} 次读取，413 + close")

    # 真实 socket：对端不发请求体；旧实现会等待 socket timeout（0.3s）。
    DASH.MAX_BODY_DRAIN_SECONDS = 0.05
    left, right = socket.socketpair()
    try:
        left.settimeout(0.3)
        right.settimeout(0.3)
        sh = SocketHandler(left)
        started = time.monotonic()
        sh._reject_body_too_large(1024 * 1024)
        real_elapsed = time.monotonic() - started
        assert real_elapsed < 0.25, f"真实 socket drain 未受 deadline 约束：{real_elapsed:.2f}s"
        assert left.gettimeout() == 0.3, f"socket 原超时未恢复：{left.gettimeout()}"
        assert sh.close_connection is True and sh.sent == [413]
        print(f"真实 socket drain 有界：{real_elapsed:.2f}s，413 + close")
    finally:
        left.close(); right.close()

    # 小请求体的跨域/类型拒绝也必须先读完；读完则不必关闭连接。
    class FullReader:
        def __init__(self):
            self.data = b'{"action":"noop"}'
            self.calls = 0

        def read1(self, n):
            self.calls += 1
            out, self.data = self.data[:n], self.data[n:]
            return out

    small = FakeHandler()
    small.rfile = FullReader()
    assert small._reject_body(403, b"forbidden", 17) is True
    assert small.close_connection is False
    assert small.sent == [403] and small.rfile.calls == 1
    print("普通 403 拒绝先读完请求体，连接保持可复用")

    class Headers(dict):
        def get(self, key, default=None):
            return super().get(key, default)

    login = FakeHandler()
    login.client_address = ("127.0.0.1", 1234)
    login.command = "POST"
    login.path = "/api/console/login"
    login.headers = Headers({"Content-Length": "17",
                             "Content-Type": "application/json",
                             "Origin": "http://evil.example"})
    login._origin_ok = lambda: False
    login._handle_login()
    assert login.sent == [403], login.sent
    assert login.rfile.calls == 1, login.rfile.calls
    assert login.close_connection is False
    print("login 跨域拒绝同样先读完请求体")
    return 0


if __name__ == "__main__":
    sys.exit(main())
