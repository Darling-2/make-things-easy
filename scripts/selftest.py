#!/usr/bin/env python3
"""selftest.py — 网关与档位自检（合并了原来的 probe / tier-test / burst-test）

设计要点
--------
* **不硬编码密钥**：统一从敏感文件分区 `config/private/secrets.env`（兼容旧版 `config/stack.env`，经 `agent_stack.config.secret`）读，和 install.sh 同一来源。
  旧版三个脚本把 `freellmapi-...` 写死在源码里并提交进了 git，与本项目
  "密钥不进模型可见文件" 的原则冲突，已全部改掉。
* **模型列表不写死**：先问网关 `/v1/models`，探活只针对真实存在的模型。
  旧版 probe.py 还硬编码着早已移除的 Nous 模型，探测结果没有意义。

用法
    python3 selftest.py              # 全部跑：模型探活 → 三档路由 → 连打压测
    python3 selftest.py models       # 只探活
    python3 selftest.py tiers        # 只测三个档位
    python3 selftest.py burst        # 只做连打（默认 8 次）
    python3 selftest.py burst -n 12
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

STACK = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(STACK / "src"))
from agent_stack import config as STACKCONF  # noqa: E402  密钥/敏感分区唯一入口
from agent_stack.core import token_budget as _TB

TIERS = ["auto:planner", "auto:executor", "auto:reviewer"]
TOOLS = [{
    "type": "function",
    "function": {
        "name": "get_weather",
        "description": "get weather for a city",
        "parameters": {
            "type": "object",
            "properties": {"city": {"type": "string"}},
            "required": ["city"],
        },
    },
}]


def env(key: str, default: str = "") -> str:
    try:
        return STACKCONF.secret(key, default)
    except Exception:  # noqa: BLE001  # noqa: swallow（读不到就返回 default：自检按出厂值跑，缺配置由那一项自己报红）
        return default


GW = env("GATEWAY_URL", "http://127.0.0.1:3001/v1").rstrip("/")
KEY = env("GATEWAY_KEY")


def post(path: str, body: dict, timeout: int = 60) -> tuple[int, dict | str, str]:
    """返回 (状态码, 解析后的 body, X-Routed-Via)"""
    req = urllib.request.Request(
        f"{GW}/{path}", data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json",
                 "Authorization": f"Bearer {KEY}"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            via = r.headers.get("X-Routed-Via", "?")
            return r.status, json.loads(r.read().decode()), via
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()[:200], "?"
    except Exception as exc:  # noqa: BLE001
        return 0, f"{type(exc).__name__}: {exc}", "?"


def get_models() -> list[str]:
    try:
        req = urllib.request.Request(
            f"{GW}/models", headers={"Authorization": f"Bearer {KEY}"}
        )
        with urllib.request.urlopen(req, timeout=10) as r:
            d = json.loads(r.read().decode())
        return [m.get("id", "") for m in d.get("data", []) if m.get("id")]
    except Exception:  # noqa: BLE001  # noqa: swallow（网关模型列表探不到返回空列表，自检把该项报为无模型）
        return []


# ── 1. 模型探活 ───────────────────────────────────────────────
def cmd_models(_args) -> int:
    if not KEY:
        print("✗ 密钥分区里没有 GATEWAY_KEY（config/private/secrets.env 或 config/stack.env），先跑 ./install.sh")
        return 1

    models = get_models()
    if not models:
        print("✗ 网关没返回模型列表")
        return 1

    # 网关把上游模型归一化成不带 provider 前缀的别名，其中混着组合别名
    # （auto / fusion / free-router）和我们的档位（auto:*）。
    # 这些不是真实模型，探活没意义，排除掉。
    skip = {"auto", "fusion", "free-router"} | set(TIERS)
    targets = [m for m in models if m not in skip][:8]
    print(f"\n网关共 {len(models)} 个名字，其中 {len(models) - len(skip)} 个可探；探前 {len(targets)} 个：\n")
    ok = 0
    for m in targets:
        t0 = time.time()
        code, body, via = post("chat/completions", {
            "model": m,
            "messages": [{"role": "user", "content": "say ok"}],
            "max_tokens": _TB.PROBE_TOKENS,
        }, timeout=45)
        dt = time.time() - t0
        if code == 200 and isinstance(body, dict) and body.get("choices"):
            ok += 1
            print(f"  ✓ {m[:44]:<46}{dt:5.1f}s  via {via}")
        else:
            msg = body.get("error", "") if isinstance(body, dict) else str(body)[:60]
            print(f"  ✗ {m[:44]:<46}{dt:5.1f}s  {str(msg)[:50]}")
    print(f"\n  {ok}/{len(targets)} 可用\n")
    return 0 if ok else 1


# ── 2. 三档路由 ───────────────────────────────────────────────
def cmd_tiers(_args) -> int:
    if not KEY:
        print("✗ 密钥分区里没有 GATEWAY_KEY（config/private/secrets.env 或 config/stack.env）")
        return 1
    print()
    all_ok = True
    for tier in TIERS:
        print(f"── {tier} ──")
        for label, tools in (("纯文本", False), ("带工具", True)):
            body = {"model": tier,
                    "messages": [{"role": "user", "content": "What is the weather in Beijing? Use the tool."}],
                    "max_tokens": _TB.SMOKE_TOKENS}
            if tools:
                body["tools"] = TOOLS
            t0 = time.time()
            code, resp, via = post("chat/completions", body)
            dt = time.time() - t0
            if code != 200 or not isinstance(resp, dict):
                print(f"  {label:<6} {dt:5.1f}s  ✗ HTTP {code}")
                all_ok = False
                continue
            msg = (resp.get("choices") or [{}])[0].get("message") or {}
            if msg.get("tool_calls"):
                verdict = f"TOOLCALL ✓ ({(msg['tool_calls'][0].get('function') or {}).get('name')})"
            else:
                verdict = f"text: {str(msg.get('content'))[:34]}"
            print(f"  {label:<6} {dt:5.1f}s  via {via:<30} {verdict}")
        print()
    return 0 if all_ok else 1


# ── 3. 连打压测 ───────────────────────────────────────────────
def cmd_burst(args) -> int:
    if not KEY:
        print("✗ 密钥分区里没有 GATEWAY_KEY（config/private/secrets.env 或 config/stack.env）")
        return 1
    n = args.n
    print(f"\n连打 {n} 次 auto:executor，看限流时是否自动换模型：\n")
    ok = 0
    via_count: dict[str, int] = {}
    for i in range(1, n + 1):
        t0 = time.time()
        code, resp, via = post("chat/completions", {
            "model": "auto:executor",
            "messages": [{"role": "user", "content": f"第{i}次：用一个词回答"}],
            "max_tokens": _TB.SMOKE_TOKENS,
            "tools": TOOLS,
        })
        dt = time.time() - t0
        if code == 200:
            ok += 1
            via_count[via] = via_count.get(via, 0) + 1
            print(f"  #{i:<2} ✓ {dt:5.1f}s  {via}")
        else:
            print(f"  #{i:<2} ✗ {dt:5.1f}s  HTTP {code}")
    print(f"\n成功 {ok}/{n}")
    if via_count:
        print("落点分布：")
        for k, v in sorted(via_count.items(), key=lambda x: -x[1]):
            print(f"  {v:>2} 次  {k}")
    print()
    return 0 if ok == n else 1


def main() -> int:
    ap = argparse.ArgumentParser(description="网关与档位自检")
    sub = ap.add_subparsers(dest="cmd")

    sub.add_parser("models", help="逐个探活已注册模型")
    sub.add_parser("tiers", help="测试三个档位的落点与工具调用")
    b = sub.add_parser("burst", help="连打压测，验证限流换模型")
    b.add_argument("-n", type=int, default=8)

    args = ap.parse_args()

    if args.cmd == "models":
        return cmd_models(args)
    if args.cmd == "tiers":
        return cmd_tiers(args)
    if args.cmd == "burst":
        return cmd_burst(args)

    # 无参数：全跑
    rc = cmd_models(args)
    rc |= cmd_tiers(args)
    rc |= cmd_burst(argparse.Namespace(n=8))
    return rc


if __name__ == "__main__":
    sys.exit(main())
