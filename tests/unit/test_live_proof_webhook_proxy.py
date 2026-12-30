#!/usr/bin/env python3
"""webhook 反代形态真 HTTP 测试（真实证明线批次3-C）。

钉住的语义：公网平台回调经反代改写（Host=localhost + 注入
operate token）后的请求形态被 gateway 受理，且四签名变体
（github/slack v0/linear/generic）验签从严不变——正签 200、
错签 401、slack/linear 过期窗 401；直连形态仍被拒：公网 Host
403（带 token 也拒）、localhost 无 token 401、read 角色 403、
未剥 Origin 403。反代样例文件（nginx/caddy）含 Host 改写与
env 占位符、只开 triggers 路径、无 token 真值形状。

真 gateway 随机端口 + 真 HTTP（http.client 手工控 Host 头）；
真平台公网回调未联调，本测试只证明反代改写后形态。
"""

from __future__ import annotations

import hashlib
import hmac
import http.client
import importlib.util
import json
import os
import re
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from agent_stack import limits as LIM                              # noqa: E402

_ok = 0
_bad: list[str] = []

SECRET_ENV = "LIVE_PROOF_PROXY_TEST_SECRET"
SECRET = "live-proof-proxy-test-secret"
OPERATE = "live-proof-operate-token"
READ = "live-proof-read-token"


def check(name: str, cond, detail: str = "") -> bool:
    global _ok
    if cond:
        _ok += 1
        print(f"  ✓ {name}")
    else:
        _bad.append(name)
        print(f"  ✗ {name}　{detail}")
    return bool(cond)


def _digest(data: bytes) -> str:
    return hmac.new(SECRET.encode(), data, hashlib.sha256).hexdigest()


def _load_gateway():
    spec = importlib.util.spec_from_file_location(
        "agent_gateway_proxy", ROOT / "scripts" / "agent-gateway.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _post(port: int, path: str, raw: bytes, headers: dict) -> tuple[int, dict]:
    """真 HTTP POST，Host 头手工给（模拟反代改写/直连两种形态）。"""
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        conn.putrequest("POST", path, skip_host=True,
                        skip_accept_encoding=True)
        for key, value in headers.items():
            conn.putheader(key, value)
        conn.putheader("Content-Type", "application/json")
        conn.putheader("Content-Length", str(len(raw)))
        conn.endheaders(raw)
        resp = conn.getresponse()
        body = resp.read().decode("utf-8", "replace")
        try:
            return int(resp.status), json.loads(body)
        except ValueError:
            return int(resp.status), {"raw": body}
    finally:
        conn.close()


def _proxy_headers(extra: dict | None = None) -> dict:
    """反代改写后形态：Host=localhost + 注入 operate token。"""
    return {"Host": "localhost",
            "Authorization": f"Bearer {OPERATE}", **(extra or {})}


def sample_file_checks() -> None:
    print("[A] 反代样例文件（占位符纪律 + 只开 triggers 路径）")
    nginx = (ROOT / "config" / "webhook-proxy.nginx.example.conf") \
        .read_text(encoding="utf-8")
    caddy = (ROOT / "config" / "webhook-proxy.caddy.example") \
        .read_text(encoding="utf-8")
    check("nginx 样例改写 Host=localhost",
          "proxy_set_header Host localhost;" in nginx)
    check("caddy 样例改写 Host=localhost",
          "header_up Host localhost" in caddy)
    check("两样例 token 只用 env 占位符",
          "${AGENT_STACK_GATEWAY_TOKEN_OPERATE}" in nginx
          and "{$AGENT_STACK_GATEWAY_TOKEN_OPERATE}" in caddy)
    hardcoded = re.compile(r"Bearer\s+(?!\$|\{\$)[A-Za-z0-9]")
    check("两样例无 token 真值形状",
          not hardcoded.search(nginx) and not hardcoded.search(caddy))
    check("两样例只转发 /v1/triggers/ 且剥转发头",
          "/v1/triggers/" in nginx and "/v1/triggers/*" in caddy
          and "X-Forwarded-For" in nginx and "-X-Forwarded-For" in caddy
          and "Origin" in nginx and "-Origin" in caddy)


def gateway_checks() -> None:
    print("[B] 反代改写后形态：四签名变体从严（真 HTTP）")
    with tempfile.TemporaryDirectory() as raw_tmp:
        tmp = Path(raw_tmp)
        os.environ["AGENT_STACK_HOME"] = str(tmp / "home")
        os.environ["AGENT_STACK_TOPICS"] = str(tmp / "topics")
        os.environ["AGENT_STACK_EXTERNAL_SUBMIT"] = "1"
        os.environ["AGENT_STACK_TRIGGER_LEDGER"] = str(tmp / "ledger.jsonl")
        os.environ[SECRET_ENV] = SECRET
        LIM.LIMITS_FILE = tmp / "limits.json"
        LIM.AUDIT_LOG = tmp / "limits-audit.jsonl"
        for attr in ("LIFE_CFG", "HERMES_CFG", "HERMES_LIFE",
                     "HERMES_WORKER", "HERMES_MANAGER"):
            setattr(LIM, attr, tmp / f"{attr}.absent")
        LIM.LIMITS_FILE.write_text(json.dumps(
            {"external": {}, "unit": {"intake_cutover": True},
             "__pad": "x" * 64}), encoding="utf-8")
        cfg_path = tmp / "triggers.json"
        cfg_path.write_text(json.dumps({"triggers": [
            {"name": "gh-hook", "kind": "webhook",
             "secret_env": SECRET_ENV, "signature_scheme": "github"},
            {"name": "slack-hook", "kind": "webhook",
             "secret_env": SECRET_ENV, "signature_scheme": "slack"},
            {"name": "linear-hook", "kind": "webhook",
             "secret_env": SECRET_ENV, "signature_scheme": "linear"},
            {"name": "generic-hook", "kind": "webhook",
             "secret_env": SECRET_ENV},
        ]}), encoding="utf-8")
        gw = _load_gateway()
        server = gw.create_server(
            "127.0.0.1", 0, "", verbose=False,
            triggers_config=str(cfg_path),
            role_tokens={"operate": OPERATE, "read": READ})
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            # github 变体
            gpayload = {"action": "opened",
                        "issue": {"number": 11, "title": "反代形态 GitHub 事件",
                                  "body": "定位并修复线上问题",
                                  "labels": [], "user": {"login": "dev"},
                                  "html_url": "https://example.invalid/i/11",
                                  "updated_at": "2026-12-30T00:00:00Z"},
                        "repository": {"full_name": "o/r"}}
            graw = json.dumps(gpayload, ensure_ascii=False).encode()
            code, _ = _post(port, "/v1/triggers/gh-hook", graw,
                            _proxy_headers(
                                {"X-Hub-Signature-256": "sha256=" + "0" * 64,
                                 "X-GitHub-Delivery": "lp-gh-1"}))
            check("github 错签 401", code == 401, f"{code}")
            code, body = _post(port, "/v1/triggers/gh-hook", graw,
                               _proxy_headers(
                                   {"X-Hub-Signature-256":
                                    f"sha256={_digest(graw)}",
                                    "X-GitHub-Delivery": "lp-gh-1"}))
            check("github 正签受理 200", code == 200 and body.get("ok"),
                  f"{code} {body}")

            # slack v0 变体（含过期窗）
            spayload = {"type": "event_callback", "event_id": "lp-sl-1",
                        "team_id": "T1",
                        "event": {"type": "app_mention", "user": "U1",
                                  "channel": "C1", "ts": "1700000000.1",
                                  "text": "<@UBOT> 处理 Slack 告警："
                                          "支付链路延迟升高，先定位再修复"}}
            sraw = json.dumps(spayload, ensure_ascii=False).encode()
            ts = str(int(time.time()))
            code, _ = _post(port, "/v1/triggers/slack-hook", sraw,
                            _proxy_headers(
                                {"X-Slack-Signature": "v0=" + "0" * 64,
                                 "X-Slack-Request-Timestamp": ts}))
            check("slack 错签 401", code == 401, f"{code}")
            old_ts = str(int(time.time()) - 3600)
            old_sig = "v0=" + _digest(f"v0:{old_ts}:".encode() + sraw)
            code, _ = _post(port, "/v1/triggers/slack-hook", sraw,
                            _proxy_headers(
                                {"X-Slack-Signature": old_sig,
                                 "X-Slack-Request-Timestamp": old_ts}))
            check("slack 过期窗（正签但超 300s）401", code == 401, f"{code}")
            sig = "v0=" + _digest(f"v0:{ts}:".encode() + sraw)
            code, body = _post(port, "/v1/triggers/slack-hook", sraw,
                               _proxy_headers(
                                   {"X-Slack-Signature": sig,
                                    "X-Slack-Request-Timestamp": ts}))
            check("slack 正签受理 200", code == 200 and body.get("ok"),
                  f"{code} {body}")

            # linear 变体（含过期窗）
            def linear_raw(ts_ms: int) -> bytes:
                return json.dumps(
                    {"action": "create", "type": "Issue",
                     "data": {"id": "lp-ln-1", "title": "反代形态 Linear 事件",
                              "description": "定位并修复线上问题",
                              "identifier": "ENG-9"},
                     "webhookTimestamp": ts_ms},
                    ensure_ascii=False).encode()

            lraw = linear_raw(int(time.time() * 1000))
            code, _ = _post(port, "/v1/triggers/linear-hook", lraw,
                            _proxy_headers(
                                {"Linear-Signature": "0" * 64,
                                 "Linear-Delivery": "lp-ln-1"}))
            check("linear 错签 401", code == 401, f"{code}")
            stale = linear_raw(int((time.time() - 3600) * 1000))
            code, _ = _post(port, "/v1/triggers/linear-hook", stale,
                            _proxy_headers(
                                {"Linear-Signature": _digest(stale),
                                 "Linear-Delivery": "lp-ln-stale"}))
            check("linear 过期窗（正签但超 60s）401", code == 401, f"{code}")
            code, body = _post(port, "/v1/triggers/linear-hook", lraw,
                               _proxy_headers(
                                   {"Linear-Signature": _digest(lraw),
                                    "Linear-Delivery": "lp-ln-1"}))
            check("linear 正签受理 200", code == 200 and body.get("ok"),
                  f"{code} {body}")

            # generic 变体
            xpayload = {"id": "lp-x-1", "title": "反代形态通用事件",
                        "body": "先定位再修复并汇总"}
            xraw = json.dumps(xpayload, ensure_ascii=False).encode()
            code, _ = _post(port, "/v1/triggers/generic-hook", xraw,
                            _proxy_headers({"X-Signature": "0" * 64}))
            check("generic 错签 401", code == 401, f"{code}")
            code, body = _post(port, "/v1/triggers/generic-hook", xraw,
                               _proxy_headers(
                                   {"X-Signature": _digest(xraw)}))
            check("generic 正签受理 200", code == 200 and body.get("ok"),
                  f"{code} {body}")

            print("[C] 直连形态仍被拒（守卫不因反代形态放宽）")
            code, _ = _post(port, "/v1/triggers/gh-hook", graw,
                            {"Host": "hooks.example.invalid",
                             "Authorization": f"Bearer {OPERATE}",
                             "X-Hub-Signature-256": f"sha256={_digest(graw)}",
                             "X-GitHub-Delivery": "lp-gh-direct"})
            check("公网 Host 直连（带 operate token+正签）403",
                  code == 403, f"{code}")
            code, _ = _post(port, "/v1/triggers/gh-hook", graw,
                            {"Host": "hooks.example.invalid",
                             "X-Hub-Signature-256": f"sha256={_digest(graw)}"})
            check("公网 Host 直连（无 token）403", code == 403, f"{code}")
            code, _ = _post(port, "/v1/triggers/gh-hook", graw,
                            {"Host": "localhost",
                             "X-Hub-Signature-256": f"sha256={_digest(graw)}"})
            check("localhost Host 无 token 401", code == 401, f"{code}")
            code, _ = _post(port, "/v1/triggers/gh-hook", graw,
                            {"Host": "localhost",
                             "Authorization": f"Bearer {READ}",
                             "X-Hub-Signature-256": f"sha256={_digest(graw)}"})
            check("read 角色 token 不够 operate 403", code == 403, f"{code}")
            code, _ = _post(port, "/v1/triggers/gh-hook", graw,
                            _proxy_headers(
                                {"Origin": "https://hooks.example.invalid",
                                 "X-Hub-Signature-256":
                                 f"sha256={_digest(graw)}",
                                 "X-GitHub-Delivery": "lp-gh-origin"}))
            check("未剥 Origin（与改写 Host 不同源）403",
                  code == 403, f"{code}")
        finally:
            server.shutdown()
            server.server_close()


def main() -> int:
    sample_file_checks()
    gateway_checks()
    print(f"\n{_ok} 通过 / {len(_bad)} 失败")
    if _bad:
        print("失败：", "、".join(_bad))
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
