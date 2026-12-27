#!/usr/bin/env python3
"""Agent HTTP 接口：任何系统/agent 的提交、拓扑、转录与回执。

用真实的 stdlib HTTP 服务（随机端口）验证三件事：
  · 有 token 时未授权请求被拒绝，授权后可读；
  · 提交目标落在真实 TopicStore 上，拓扑与转录路由可读；
  · 路由错误返回 JSON 而不是 HTML/堆栈。
"""
from __future__ import annotations

import importlib.util
import json
import os
import sys
import tempfile
import threading
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))
from _fixtures import isolated_agents_config              # noqa: E402


def check(name: str, cond: bool, detail: str = "") -> None:
    if not cond:
        raise AssertionError(f"{name} {detail}".strip() or name)


def _load_gateway():
    spec = importlib.util.spec_from_file_location(
        "agent_gateway", ROOT / "scripts" / "agent-gateway.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _call(url: str, *, token: str = "", method: str = "GET",
          payload: dict | None = None,
          extra: dict | None = None) -> tuple[int, dict]:
    data = None
    headers = {"Accept": "application/json", **(extra or {})}
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, data=data, headers=headers,
                                 method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return int(resp.status), json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        try:
            return int(exc.code), json.loads(raw)
        except ValueError:
            return int(exc.code), {"raw": raw}


def main() -> int:
    try:
        # 本机 config/agents.json（不入库）会把 /v1/agents 的 default 换掉；
        # 本用例校验的是出厂默认（default=cli）的清单形状。
        with isolated_agents_config(), tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            os.environ["AGENT_STACK_HOME"] = str(tmp / "home")
            os.environ["AGENT_STACK_TOPICS"] = str(tmp / "topics")
            os.environ["AGENT_STACK_EXTERNAL_SUBMIT"] = "1"
            gw = _load_gateway()
            server = gw.create_server("127.0.0.1", 0, "tkn", verbose=False)
            port = server.server_address[1]
            url = f"http://127.0.0.1:{port}"
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                code, body = _call(url + "/v1/health")
                check("无 token 401", code == 401, f"{code} {body}")

                code, body = _call(url + "/v1/health", token="tkn")
                check("健康检查", code == 200 and body.get("ok"), str(body))
                check("版本存在", bool(body.get("version")), str(body))

                code, body = _call(url + "/v1/agents", token="tkn")
                check("驱动清单", code == 200 and body.get("default") == "cli",
                      str(body))

                check("limit 上有界：超大 limit 夹到 MAX_LIMIT，非法值回退默认",
                      gw._limit({"limit": ["999999"]}, 30) == gw.MAX_LIMIT
                      and gw._limit({"limit": ["0"]}, 30) == 1
                      and gw._limit({"limit": ["x"]}, 30) == 30
                      and gw._limit({}, 30) == 30,
                      str((gw._limit({"limit": ["999999"]}, 30),
                           gw.MAX_LIMIT)))

                code, body = _call(url + "/v1/tasks", token="tkn",
                                   method="POST",
                                   payload={"goal": "写一份网关接入测试报告",
                                            "request_id": "req-1",
                                            "reply_to": "agent:demo"})
                check("提交成功", code == 200 and body.get("ok"), str(body))
                topic = str(body.get("topic") or "")
                check("返回 topic", bool(topic), str(body))
                post_submit_keys = sorted(body.keys()) if isinstance(body, dict) else []

                code, body = _call(url + "/v1/tasks", token="tkn")
                names = [t.get("name") for t in body.get("topics") or []]
                check("列表包含新 topic", topic in names, str(names))

                code, body = _call(url + "/v1/tasks?limit=999999", token="tkn")
                check("超大 limit 请求正常返回（被夹紧而非全量扫账）",
                      code == 200 and isinstance(body.get("topics"), list),
                      str(body)[:200])

                quoted = urllib.parse.quote(topic, safe="")
                code, body = _call(url + f"/v1/tasks/{quoted}", token="tkn")
                check("拓扑可读", code == 200 and body.get("topic") == topic,
                      str(body))

                code, body = _call(url + f"/v1/tasks/{quoted}/transcripts",
                                   token="tkn")
                check("转录槽清单", code == 200 and body.get("ok"), str(body))

                code, body = _call(url + "/v1/tasks/no-such-topic", token="tkn")
                check("未知 topic 404", code == 404, f"{code} {body}")

                code, body = _call(url + "/v1/does-not-exist", token="tkn")
                check("未知路由 404 JSON",
                      code == 404 and body.get("ok") is False, str(body))

                code, body = _call(url + "/v1/deliveries/nope/ack",
                                   token="tkn", method="POST", payload={})
                check("未知回执 400", code == 400, f"{code} {body}")

                # Origin 前缀绕过：127.0.0.1.evil.com 不是回环同源
                code, body = _call(
                    url + "/v1/health", token="tkn",
                    extra={"Origin": "http://127.0.0.1.evil.com"})
                check("Origin 前缀绕过被拒", code == 403, f"{code} {body}")
                code, body = _call(
                    url + "/v1/health", token="tkn",
                    extra={"Origin": f"http://127.0.0.1:{port}"})
                check("真同源 Origin 放行",
                      code == 200 and body.get("ok"), f"{code} {body}")
                code, body = _call(
                    url + "/v1/health", token="tkn",
                    extra={"Origin": f"http://127.0.0.1:{port + 1}"})
                check("Origin 端口不一致被拒", code == 403, f"{code} {body}")
                code, body = _call(
                    url + "/v1/health", token="tkn",
                    extra={"Host": "evil.example.com"})
                check("伪造 Host 被拒（DNS rebinding）",
                      code == 403, f"{code} {body}")

                # ── B8：外部 API schema 快照 + schema_version ─────────────
                # 1) 每个 JSON 响应（成功/错误/POST）都要带整数 schema_version，
                #    值与 api.SCHEMA_VERSION 单一事实源一致；
                # 2) 各路由顶层字段集合与 tests/fixtures/external_api_schema.json
                #    快照一一相等——字段增删/改名会让本断言变红，迫使改代码的人
                #    bump SCHEMA_VERSION 并刷新快照（刷新：AGENT_STACK_UPDATE_SCHEMA_SNAPSHOT=1）。
                from agent_stack.gateways.external import api as EXT_API
                schema_probe = {
                    "GET /": url + "/",
                    "GET /v1/health": url + "/v1/health",
                    "GET /v1/status": url + "/v1/status",
                    "GET /v1/agents": url + "/v1/agents",
                    "GET /v1/tasks": url + "/v1/tasks",
                    "GET /v1/tasks/<name>": url + f"/v1/tasks/{quoted}",
                    "GET /v1/tasks/<name>/transcripts": url + f"/v1/tasks/{quoted}/transcripts",
                    "GET /v1/deliveries": url + "/v1/deliveries",
                    "GET /v1/missing": url + "/v1/does-not-exist",
                }
                shapes = {"POST /v1/tasks": post_submit_keys}
                for label, u in schema_probe.items():
                    _c, _b = _call(u, token="tkn")
                    check(f"响应带 schema_version（{label}）",
                          isinstance(_b, dict)
                          and _b.get("schema_version") == EXT_API.SCHEMA_VERSION,
                          str(_b)[:160])
                    shapes[label] = sorted(_b.keys()) if isinstance(_b, dict) else []
                snap_path = ROOT / "tests" / "fixtures" / "external_api_schema.json"
                snap = {"schema_version": EXT_API.SCHEMA_VERSION, "routes": shapes}
                if os.environ.get("AGENT_STACK_UPDATE_SCHEMA_SNAPSHOT") == "1":
                    snap_path.write_text(
                        json.dumps(snap, ensure_ascii=False, indent=1, sort_keys=True) + "\n",
                        encoding="utf-8")
                golden = json.loads(snap_path.read_text(encoding="utf-8"))
                check("schema 快照版本与 SCHEMA_VERSION 一致（bump 后须刷新快照）",
                      golden.get("schema_version") == EXT_API.SCHEMA_VERSION,
                      f"snapshot={golden.get('schema_version')} code={EXT_API.SCHEMA_VERSION}")
                drift = {}
                for label in sorted(set(shapes) | set(golden.get("routes") or {})):
                    got = shapes.get(label)
                    want = (golden.get("routes") or {}).get(label)
                    if got != want:
                        drift[label] = {
                            "missing_in_response": sorted(set(want or []) - set(got or [])),
                            "new_in_response": sorted(set(got or []) - set(want or [])),
                        }
                check("外部 API 响应字段与快照一致（漂移须 bump SCHEMA_VERSION 并刷新快照）",
                      not drift, str(drift)[:400])
            finally:
                server.shutdown()
                server.server_close()

            # 无 token：直连回环可读；带代理转发头则必须拒绝（不能把
            # 反代后面的匿名请求当成回环）。
            open_server = gw.create_server("127.0.0.1", 0, "", verbose=False)
            open_port = open_server.server_address[1]
            open_url = f"http://127.0.0.1:{open_port}"
            open_thread = threading.Thread(target=open_server.serve_forever,
                                           daemon=True)
            open_thread.start()
            try:
                code, body = _call(open_url + "/v1/health")
                check("无 token 直连回环放行",
                      code == 200 and body.get("ok"), f"{code} {body}")
                code, body = _call(open_url + "/v1/health",
                                   extra={"X-Forwarded-For": "203.0.113.9"})
                check("经反代的匿名请求被拒", code == 401, f"{code} {body}")
            finally:
                open_server.shutdown()
                open_server.server_close()

            # 角色化凭据：read 可 GET 不可 POST，operate 可 POST，
            # 旧单 token 全权（上面 tkn 服务器已覆盖 GET+POST）。
            role_server = gw.create_server(
                "127.0.0.1", 0, "", verbose=False,
                role_tokens={"read": "r-tok", "operate": "o-tok"})
            role_url = f"http://127.0.0.1:{role_server.server_address[1]}"
            role_thread = threading.Thread(
                target=role_server.serve_forever, daemon=True)
            role_thread.start()
            try:
                code, body = _call(role_url + "/v1/health", token="r-tok")
                check("gateway read 令牌可读", code == 200, f"{code} {body}")
                code, body = _call(role_url + "/v1/tasks", token="r-tok",
                                   method="POST", payload={"goal": "x"})
                check("gateway read 令牌 POST 被拒 403", code == 403,
                      f"{code} {body}")
                code, body = _call(role_url + "/v1/tasks", token="o-tok",
                                   method="POST", payload={"goal": ""})
                check("gateway operate 令牌可达 POST（业务层拒绝）",
                      code != 403, f"{code} {body}")
            finally:
                role_server.shutdown()
                role_server.server_close()

            # 认证失败限速：每 IP 10 次/5 分钟，超限 429（正确 token
            # 也先挡）；新 server 实例窗口干净，不串账。
            rate_server = gw.create_server("127.0.0.1", 0, "tkn",
                                           verbose=False)
            rate_url = f"http://127.0.0.1:{rate_server.server_address[1]}"
            rate_thread = threading.Thread(
                target=rate_server.serve_forever, daemon=True)
            rate_thread.start()
            try:
                codes = [_call(rate_url + "/v1/health",
                               token="wrong")[0] for _ in range(10)]
                check("前 10 次认证失败 401", codes == [401] * 10,
                      str(codes))
                code, body = _call(rate_url + "/v1/health", token="wrong")
                check("第 11 次认证失败 429 限速", code == 429,
                      f"{code} {body}")
                code, body = _call(rate_url + "/v1/health", token="tkn")
                check("限速窗口内正确 token 也 429", code == 429,
                      f"{code} {body}")
            finally:
                rate_server.shutdown()
                rate_server.server_close()
        print("全部通过")
        return 0
    except AssertionError as exc:
        print(f"✗ {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
