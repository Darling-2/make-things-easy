"""agent-dashboard 的 HTTP 安全头与条件请求协商 helper。"""

from __future__ import annotations

import hashlib




HTML_CSP = ("default-src 'self'; script-src 'self' 'unsafe-inline'; "
            "style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
            "font-src 'self' data:; connect-src 'self'; manifest-src 'self'; "
            "object-src 'none'; base-uri 'none'; frame-ancestors 'none'; "
            "form-action 'self'")


def html_security_headers(ctype: str) -> list[tuple[str, str]]:
    """HTML 响应统一追加的安全头；非 HTML 为空。"""
    if not ctype.startswith("text/html"):
        return []
    return [
        ("Content-Security-Policy", HTML_CSP),
        ("X-Content-Type-Options", "nosniff"),
        ("X-Frame-Options", "DENY"),
        ("Referrer-Policy", "no-referrer"),
    ]


def etag_negotiation(handler, code: int, body: bytes,
                     ctype: str, headers: list[tuple[str, str]]):
    """条件 GET 的 ETag 协商。

    返回 (code, body, extra_headers)；命中 If-None-Match 时改判 304、
    body 置空，但 ETag/Cache-Control 头仍照常返回（304 也需要 ETag）。
    只在 code==200 后才读 handler.command/headers，保持原短路求值
    （错误响应的测试桩可能没有这些属性）。模块级函数而非 Handler 方法：
    测试会把 ``_send`` 单独拷到 FakeHandler，经 ``_send.__globals__``
    仍可解析到本函数。
    """
    if code != 200 or handler.command != "GET":
        return code, body, []
    if not (ctype.startswith("application/json")
            or ctype.startswith("text/plain; version=0.0.4")):
        return code, body, []
    if any(k.lower() == "etag" for k, _ in headers):
        return code, body, []
    etag = '"' + hashlib.sha1(body).hexdigest() + '"'
    extra = [("ETag", etag), ("Cache-Control", "no-cache")]
    req_headers = handler.headers
    inm = [x.strip() for x in
           (req_headers.get("If-None-Match") or "").split(",") if x.strip()]
    if "*" in inm or etag in inm or f"W/{etag}" in inm:
        return 304, b"", extra
    return code, body, extra
