#!/usr/bin/env python3
"""agent card securitySchemes 声明测试（第二十二批）。

  · 未声明鉴权时 card 不出现 securitySchemes/security（形状不变）；
  · 声明 bearer / oauth2（两种流）/ 两者时投影发射 OpenAPI/A2A 形状；
  · 声明写错（未知方式、oauth2 缺 token_url、非 http(s) URL）
    当场报错，不猜形状；
  · 一致性：声明了却无 token 校验（gateway 未配 token 且未声明
    前置层终止）→ 路由拒绝发射 503 并留痕 security_problems；
    配 token 或显式声明前置层终止后正常发射。
真 HTTP 服务（随机端口）验路由面。
"""
from __future__ import annotations

import importlib.util
import json
import os
import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.gateways.external import agent_card as AC  # noqa: E402

_ok = 0
_bad: list[str] = []


def check(name: str, cond, detail: str = "") -> bool:
    global _ok
    if cond:
        _ok += 1
    else:
        _bad.append(f"{name} {detail}".strip())
        print(f"  ✗ {name} {detail}")
    return bool(cond)


def _raises(fn) -> bool:
    try:
        fn()
    except ValueError:
        return True
    return False


def _load_gateway():
    spec = importlib.util.spec_from_file_location(
        "agent_gateway_card_security", ROOT / "scripts" / "agent-gateway.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _get(url: str, token: str = "") -> tuple[int, dict]:
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return int(resp.status), json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return int(exc.code), json.loads(exc.read().decode("utf-8"))


_ENV_KEYS = (
    "AGENT_STACK_CARD_DESCRIPTION", "AGENT_STACK_CARD_URL",
    "AGENT_STACK_CARD_SECURITY", "AGENT_STACK_CARD_SECURITY_EXTERNAL",
    "AGENT_STACK_CARD_OAUTH_TOKEN_URL",
    "AGENT_STACK_CARD_OAUTH_AUTHORIZATION_URL",
    "AGENT_STACK_CARD_OAUTH_SCOPES",
)


def main() -> int:
    print("[A] 投影：未声明不发射，声明才发射")
    plain = AC.descriptor_to_card({"name": "a", "capabilities": ["x"]})
    check("未声明无 security 两字段",
          "securitySchemes" not in plain and "security" not in plain)
    bearer = AC.descriptor_to_card({"name": "a"}, security={"bearer": True})
    check("bearer 形状",
          bearer.get("securitySchemes")
          == {"bearer": {"type": "http", "scheme": "bearer"}}
          and bearer.get("security") == [{"bearer": []}], str(bearer))
    cc = AC.descriptor_to_card({"name": "a"}, security={"oauth2": {
        "token_url": "https://idp.example/token",
        "scopes": ["tasks:read", "tasks:write"]}})
    flow = (cc.get("securitySchemes") or {}).get("oauth2", {}) \
        .get("flows", {}).get("clientCredentials", {})
    check("oauth2 无授权端点走 clientCredentials",
          flow.get("tokenUrl") == "https://idp.example/token"
          and set(flow.get("scopes") or {})
          == {"tasks:read", "tasks:write"}
          and cc.get("security")
          == [{"oauth2": ["tasks:read", "tasks:write"]}], str(cc))
    ac = AC.descriptor_to_card({"name": "a"}, security={
        "bearer": True,
        "oauth2": {"token_url": "https://idp.example/token",
                   "authorization_url": "https://idp.example/authorize"}})
    flows = (ac.get("securitySchemes") or {}).get("oauth2", {}) \
        .get("flows", {})
    check("oauth2 有授权端点走 authorizationCode 且可与 bearer 并存",
          flows.get("authorizationCode", {}).get("authorizationUrl")
          == "https://idp.example/authorize"
          and set(ac.get("securitySchemes") or {}) == {"bearer", "oauth2"}
          and ac.get("security") == [{"bearer": []}, {"oauth2": []}],
          str(ac))
    card, missing = AC.system_card(
        [{"name": "d", "available": True, "capabilities": ["x"]}],
        description="d", url="http://127.0.0.1:9300",
        security={"bearer": True})
    check("system_card 透传声明", not missing and card is not None
          and "bearer" in (card.get("securitySchemes") or {}), str(card))

    print("[B] 声明写错当场报错")
    check("未知方式报错", _raises(
        lambda: AC.build_security_schemes({"api_key": True})))
    check("oauth2 缺 token_url 报错", _raises(
        lambda: AC.build_security_schemes({"oauth2": {"scopes": []}})))
    check("oauth2 非 http(s) URL 报错", _raises(
        lambda: AC.build_security_schemes(
            {"oauth2": {"token_url": "ftp://idp/token"}})))
    check("env 未声明返回 None",
          AC.security_declaration_from_env({}) is None)
    check("env 拼写错误报错不静默",
          _raises(lambda: AC.security_declaration_from_env(
              {"AGENT_STACK_CARD_SECURITY": "bearerr"})))
    decl = AC.security_declaration_from_env({
        "AGENT_STACK_CARD_SECURITY": "bearer, oauth2",
        "AGENT_STACK_CARD_OAUTH_TOKEN_URL": "https://idp.example/token",
        "AGENT_STACK_CARD_OAUTH_SCOPES": "a, b"})
    check("env 解析两者+scopes",
          decl is not None and decl.get("bearer") is True
          and decl["oauth2"]["scopes"] == ["a", "b"], str(decl))

    print("[C] 一致性口径")
    check("未声明无问题", AC.security_consistency_problems(
        None, gateway_token_configured=False) == [])
    check("声明 bearer 无 token 有问题", bool(
        AC.security_consistency_problems(
            {"bearer": True}, gateway_token_configured=False)))
    check("声明 oauth2 无 token 有问题", bool(
        AC.security_consistency_problems(
            {"oauth2": {"token_url": "https://idp/token"}},
            gateway_token_configured=False)))
    check("配 token 一致", AC.security_consistency_problems(
        {"bearer": True}, gateway_token_configured=True) == [])
    check("前置层终止声明一致", AC.security_consistency_problems(
        {"oauth2": {"token_url": "https://idp/token"}},
        gateway_token_configured=False, external_auth=True) == [])

    print("[D] 路由：不一致拒绝发射，一致正常发射")
    gw = _load_gateway()
    saved = {k: os.environ.get(k) for k in _ENV_KEYS}
    servers = []
    try:
        for k in _ENV_KEYS:
            os.environ.pop(k, None)
        os.environ["AGENT_STACK_CARD_DESCRIPTION"] = "递归单元式多智能体交付系统"
        os.environ["AGENT_STACK_CARD_URL"] = "http://127.0.0.1:9300"

        def serve(token: str) -> str:
            server = gw.create_server("127.0.0.1", 0, token, verbose=False)
            threading.Thread(target=server.serve_forever,
                             daemon=True).start()
            servers.append(server)
            return f"http://127.0.0.1:{server.server_address[1]}"

        # 未声明：形状不变（无 token 回环可读、无 security 字段）。
        base = serve("")
        code, body = _get(base + "/.well-known/agent-card.json")
        check("路由未声明形状不变", code == 200
              and "securitySchemes" not in body
              and "security" not in body, f"{code} {body}")

        # 声明 oauth2 但 gateway 无 token：拒绝发射 503 + 留痕。
        os.environ["AGENT_STACK_CARD_SECURITY"] = "oauth2"
        os.environ["AGENT_STACK_CARD_OAUTH_TOKEN_URL"] = \
            "https://idp.example/token"
        code, body = _get(base + "/.well-known/agent-card.json")
        check("声明 oauth2 无 token 拒绝发射",
              code == 503 and bool(body.get("security_problems"))
              and "securitySchemes" not in body, f"{code} {body}")

        # 显式声明前置层终止：正常发射。
        os.environ["AGENT_STACK_CARD_SECURITY_EXTERNAL"] = "1"
        code, body = _get(base + "/.well-known/agent-card.json")
        check("前置层终止声明后发射 oauth2",
              code == 200
              and "oauth2" in (body.get("securitySchemes") or {}),
              f"{code} {body}")
        os.environ.pop("AGENT_STACK_CARD_SECURITY_EXTERNAL", None)

        # gateway 配 token：bearer 声明正常发射（同鉴权面）。
        os.environ["AGENT_STACK_CARD_SECURITY"] = "bearer"
        base_tok = serve("tkn")
        code, body = _get(base_tok + "/.well-known/agent-card.json", "tkn")
        check("配 token 发射 bearer",
              code == 200
              and body.get("securitySchemes")
              == {"bearer": {"type": "http", "scheme": "bearer"}}
              and body.get("security") == [{"bearer": []}],
              f"{code} {body}")

        # 声明形状无效（oauth2 缺 token_url）：503 留痕不猜。
        os.environ["AGENT_STACK_CARD_SECURITY"] = "oauth2"
        os.environ.pop("AGENT_STACK_CARD_OAUTH_TOKEN_URL", None)
        code, body = _get(base_tok + "/.well-known/agent-card.json", "tkn")
        check("oauth2 缺 token_url 路由 503",
              code == 503 and bool(body.get("security_problems")),
              f"{code} {body}")
    finally:
        for server in servers:
            server.shutdown()
            server.server_close()
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    print(f"\n通过 {_ok} / 失败 {len(_bad)}")
    if _bad:
        print("失败项：" + ", ".join(_bad))
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
