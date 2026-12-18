#!/usr/bin/env python3
"""omniroute-shim.py — 给 OmniRoute 补一个能通过健康检查的门面

问题
----
FreeLLMAPI 加自定义供应商时会调 `GET <base>/v1/models` 做校验。
OmniRoute 的 `/v1/models` 无论如何都返回 401（即使 REQUIRE_API_KEY=false，
它只对 `/v1/chat/completions` 放行）。校验失败 → key 被标 `invalid`
→ 它下面的模型全被排除在路由之外。

4 分钟后又重检一次，手工改回 healthy 也会被重新标掉。

解法
----
在 OmniRoute 前面放一个极薄的代理：
  * `GET /v1/models`  —— 直接返回静态模型清单（200），不转发
  * 其余路径          —— 原样转发给 OmniRoute

FreeLLMAPI 的 base_url 指向这个 shim，校验就能过。

跑法（作为 sidecar 容器，和 freellmapi 同一 docker 网络）
    docker run -d --name omniroute-shim --restart unless-stopped \
      --network llm-net \
      -v <this>:/app/shim.py:ro \
      -e UPSTREAM=http://omniroute:20128 \
      python:3-alpine python /app/shim.py
"""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

UPSTREAM = os.environ.get("UPSTREAM", "http://omniroute:20128").rstrip("/")
PORT = int(os.environ.get("PORT", "8000"))

# 只有这些模型能真正跑通（其余 provider 缺 CLI 或缺浏览器）
MODELS = [
    "ddgw/mistral-small-2603",
    "ddgw/gpt-5.6-luna",
    "ddgw/gpt-5.4-mini",
    "ddgw/tinfoil/gpt-oss-120b",
    "ddgw/claude-haiku-4-5",
]


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_a):  # 静音
        pass

    def _send(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except BrokenPipeError:  # noqa: swallow（客户端已经断开，响应体没人收了——这条连接本身已结束）
            pass

    def _proxy(self, method: str) -> None:
        """把请求原样转发给 OmniRoute，回传状态码与响应体。"""
        length = int(self.headers.get("Content-Length") or 0)
        payload = self.rfile.read(length) if length else None

        req = urllib.request.Request(
            f"{UPSTREAM}{self.path}",
            data=payload,
            method=method,
            headers={
                k: v for k, v in self.headers.items()
                if k.lower() not in ("host", "content-length", "connection")
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                body = r.read()
                ctype = r.headers.get("Content-Type", "application/json")
                self._send(r.status, body, ctype)
        except urllib.error.HTTPError as e:
            body = e.read()
            self._send(e.code, body, e.headers.get("Content-Type", "application/json"))
        except Exception as exc:  # noqa: BLE001
            msg = json.dumps({
                "error": {"message": f"shim upstream error: {type(exc).__name__}: {exc}"}
            }).encode()
            self._send(502, msg, "application/json")

    def do_GET(self) -> None:  # noqa: N802
        # 只拦模型清单；健康检查要的就是这个
        if self.path.split("?")[0].rstrip("/").endswith("/v1/models"):
            body = json.dumps({
                "object": "list",
                "data": [{"id": m, "object": "model", "owned_by": "omniroute"}
                         for m in MODELS],
            }).encode()
            self._send(200, body, "application/json")
            return
        self._proxy("GET")

    def do_POST(self) -> None:  # noqa: N802
        self._proxy("POST")

    def do_PUT(self) -> None:  # noqa: N802
        self._proxy("PUT")

    def do_DELETE(self) -> None:  # noqa: N802
        self._proxy("DELETE")


if __name__ == "__main__":
    print(f"omniroute-shim :{PORT} → {UPSTREAM}")
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
