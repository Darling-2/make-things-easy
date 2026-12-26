#!/usr/bin/env python3
"""真 Magpie 联调测试（默认跳过，仅 `AGENT_STACK_TEST_REAL_MAGPIE=1` 时运行）。

隔离边界（不访问外网、不消耗任何真实模型额度）：
  · 本地起一个 fake OpenAI 兼容上游（模拟正常 / 429 Retry-After / 429 持久）；
  · 用真 Magpie 二进制（`MAGPIE_BIN` 或 macOS 应用路径 / PATH 里的 magpie）
    在临时 HOME/XDG_CONFIG_HOME + 随机端口上跑 `magpie serve --web=...`；
  · 验证：真 gateway 显式模型请求、`X-Magpie-Session` 与 route 证据、
    429 在 Magpie 内消化、持续 429 后 `/api/providers` 的 KeyRest 经
    Cookie 认证被 `magpie.rests()` 读到、`failure_verdict` 判 busy。
"""
from __future__ import annotations

import http.server
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.gateways.model import magpie as M  # noqa: E402
from agent_stack.runtime import capability_host as CH  # noqa: E402

_ENV_FLAG = "AGENT_STACK_TEST_REAL_MAGPIE"


def _magpie_bin() -> str:
    raw = os.environ.get("MAGPIE_BIN", "").strip()
    candidates = [raw] if raw else []
    candidates += [
        "/Applications/magpie.app/Contents/MacOS/magpie",
        shutil.which("magpie") or "",
    ]
    for cand in candidates:
        if cand and os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return ""


def _free_port() -> int:  # noqa: dup（测试自包含端口夹具，文件可独立直跑）
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


class _Upstream(http.server.BaseHTTPRequestHandler):
    state: dict = {"mode": "ok", "hits": []}

    def log_message(self, fmt, *args):  # noqa: N802
        return

    def _send(self, code: int, obj: dict, headers=None) -> None:
        raw = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):  # noqa: N802
        if self.path.rstrip("/") in ("/v1/models", "/models"):
            self._send(200, {"object": "list", "data": [
                {"id": "mock-model", "object": "model"}]})
        else:
            self._send(404, {"error": "not found"})

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
        state = type(self).state
        state["hits"].append(body.get("model"))
        if state["mode"] == "429once":
            state["mode"] = "ok"
            self._send(429, {"error": {"message": "rate limited"}},
                       {"Retry-After": "1"})
            return
        if state["mode"] == "429always":
            self._send(429, {"error": {"message": "rate limited"}},
                       {"Retry-After": "60"})
            return
        self._send(200, {
            "id": "chatcmpl-real-1", "object": "chat.completion",
            "model": "mock-model",
            "choices": [{"index": 0, "message": {
                "role": "assistant", "content": "HELLO-FROM-FAKE"},
                "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 5, "completion_tokens": 3,
                      "total_tokens": 8}})


@unittest.skipUnless(
    os.environ.get(_ENV_FLAG) == "1" and _magpie_bin(),
    "真 Magpie 联调默认跳过（设 AGENT_STACK_TEST_REAL_MAGPIE=1 且本机有 magpie）")
class RealMagpieTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.bin = _magpie_bin()
        cls.tmp = Path(tempfile.mkdtemp(prefix="magpie-real-test-"))
        cls.up_port = _free_port()
        cls.upstream = http.server.ThreadingHTTPServer(
            ("127.0.0.1", cls.up_port), _Upstream)
        threading.Thread(target=cls.upstream.serve_forever,
                         daemon=True).start()
        cls.gw_port, cls.web_port = _free_port(), _free_port()
        cfgdir = cls.tmp / ".config" / "magpie"
        cfgdir.mkdir(parents=True, exist_ok=True)
        (cfgdir / "providers.json").write_text(json.dumps({
            "providers": [
                {"id": "fake", "name": "Fake",
                 "chat": f"http://127.0.0.1:{cls.up_port}/v1",
                 "key": "sk-fake", "models": ["mock-model"],
                 "routing": "order"},
                # 第二个供给条目不重试：用来测持续 429 后 KeyRest 落盘。
                {"id": "fake2", "name": "FakeNoRetry",
                 "chat": f"http://127.0.0.1:{cls.up_port}/v1",
                 "key": "sk-fake2", "models": ["mock-model"],
                 "routing": "order", "retryCount": 0},
            ],
            "groups": [{
                "id": "demo", "name": "Demo",
                "members": ["fake/mock-model"], "routing": "order",
                "firstToken": 5, "patience": 5}],
        }), encoding="utf-8")
        env = dict(os.environ)
        env.update({
            "HOME": str(cls.tmp),
            "XDG_CONFIG_HOME": str(cls.tmp / ".config"),
            "XDG_CACHE_HOME": str(cls.tmp / ".cache"),
            "MAGPIE_ADDR": f"127.0.0.1:{cls.gw_port}",
            "MAGPIE_NO_ACCOUNTS": "1",
            "MAGPIE_NO_KEYCHAIN": "1",
            "MAGPIE_WEB_KEY": "testkey1234567890",
            "MAGPIE_TEST_SANDBOX": str(cls.tmp),
        })
        cls.proc = subprocess.Popen(
            [cls.bin, "serve", f"--web=127.0.0.1:{cls.web_port}"], env=env,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            start_new_session=True)
        ready = False
        for _ in range(80):
            try:
                with urllib.request.urlopen(
                        f"http://127.0.0.1:{cls.gw_port}/", timeout=1) as resp:
                    if resp.status == 200:
                        ready = True
                        break
            except Exception:  # noqa: BLE001（进程还在启动：继续等）
                time.sleep(0.25)
        if not ready:
            cls.tearDownClass()
            raise RuntimeError("真 Magpie 未能在超时内启动")
        cls.caps = cls.tmp / "capabilities.json"
        cls.caps.write_text(json.dumps({"version": 1, "bindings": {
            "model.supply": {
                "mode": "prefer_external", "external": "magpie",
                "builtin": "direct",
                "base_url": f"http://127.0.0.1:{cls.gw_port}/v1",
                "admin_url": f"http://127.0.0.1:{cls.web_port}",
                "key_env": "MAGPIE_KEY",
                "admin_key_env": "MAGPIE_WEB_KEY",
                "session_header": "X-Magpie-Session",
                "probe": {"kind": "http",
                          "url": f"http://127.0.0.1:{cls.gw_port}/v1/models",
                          "timeout_s": 2.0},
                "untrusted_allowed": False}}}), encoding="utf-8")
        cls.old_env = {k: os.environ.get(k) for k in (
            "AGENT_STACK_CAPABILITIES_FILE", "MAGPIE_KEY",
            "MAGPIE_WEB_KEY")}
        os.environ["AGENT_STACK_CAPABILITIES_FILE"] = str(cls.caps)
        os.environ["MAGPIE_KEY"] = "sk-gateway"
        os.environ["MAGPIE_WEB_KEY"] = "testkey1234567890"
        CH.clear_cache()

    @classmethod
    def tearDownClass(cls):
        try:
            if getattr(cls, "proc", None) is not None:
                os.killpg(cls.proc.pid, signal.SIGTERM)
                cls.proc.wait(timeout=6)
        except Exception:  # noqa: BLE001（清理尽力而为）
            try:
                os.killpg(cls.proc.pid,
                          getattr(signal, "SIGKILL", signal.SIGTERM))
            except Exception:  # noqa: BLE001  # noqa: swallow（清理收尾：进程可能已退出，不影响断言）
                pass
        try:
            cls.proc.communicate(timeout=2)
        except Exception:  # noqa: BLE001  # noqa: swallow（清理收尾：管道可能已关闭，不影响断言）
            pass
        try:
            cls.upstream.shutdown()
            cls.upstream.server_close()
        except Exception:  # noqa: BLE001  # noqa: swallow（清理收尾：假上游可能已停，不影响断言）
            pass
        for key, old in getattr(cls, "old_env", {}).items():
            if old is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = old
        CH.clear_cache()
        shutil.rmtree(getattr(cls, "tmp", ""), ignore_errors=True)

    def _chat(self, session: str, timeout: float = 20.0,
              model: str = "fake/mock-model"):
        body = json.dumps({
            "model": model,
            "messages": [{"role": "user", "content": "hi"}],
        }).encode("utf-8")
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.gw_port}/v1/chat/completions",
            data=body, method="POST",
            headers={"Content-Type": "application/json",
                     "X-Magpie-Session": session})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", "replace")
            try:
                return exc.code, json.loads(raw)
            except ValueError:
                return exc.code, {"raw": raw[:300]}

    def test_real_chat_route_429_absorption_and_rests(self):
        _Upstream.state = {"mode": "ok", "hits": []}
        status, payload = self._chat("as-real-normal")
        self.assertEqual(status, 200, payload)
        self.assertEqual(
            payload["choices"][0]["message"]["content"], "HELLO-FROM-FAKE")
        route = M.route("as-real-normal", timeout=3.0)
        self.assertTrue(route["ok"], route)
        rt = route.get("route") or {}
        self.assertEqual(rt.get("asked"), "fake/mock-model")
        tries = rt.get("tries") or []
        self.assertEqual(tries[0].get("status"), 200)
        self.assertEqual(rt.get("served"), "mock-model")

        # 429 一次 → Magpie 内部退避重试后对客户端返回 200。
        _Upstream.state = {"mode": "429once", "hits": []}
        started = time.time()
        status2, payload2 = self._chat("as-real-429once")
        self.assertEqual(status2, 200, payload2)
        self.assertGreaterEqual(time.time() - started, 0.8)
        route2 = M.route("as-real-429once", timeout=3.0)
        tries2 = (route2.get("route") or {}).get("tries") or []
        self.assertEqual(tries2[0].get("status"), 429)
        self.assertTrue(tries2[0].get("fail"))
        self.assertEqual(tries2[-1].get("status"), 200)

        # 429 持续（Retry-After 60）：KeyRest 落盘，rests() 经 web Cookie 读到。
        _Upstream.state = {"mode": "429always", "hits": []}
        status3, _payload3 = self._chat("as-real-429always",
                                        model="fake2/mock-model")
        self.assertEqual(status3, 429)
        verdict = M.failure_verdict(
            "HTTP 429 rate limited", session="as-real-429always",
            timeout=3.0)
        self.assertEqual(verdict["verdict"], "busy", verdict)
        self.assertEqual(verdict["kind"], "rate_limited", verdict)
        rests = M.rests(timeout=3.0)
        self.assertTrue(rests["ok"], rests)
        self.assertGreaterEqual(rests["count"], 1, rests)
        hit = [r for r in rests["rests"]
               if r.get("provider") == "fake2" and r.get("status") == 429]
        self.assertTrue(hit, rests)
        self.assertTrue(hit[0].get("until"), hit)
        self.assertTrue(hit[0].get("why"), hit)


if __name__ == "__main__":
    unittest.main()
