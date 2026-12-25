#!/usr/bin/env python3
"""session_items / agent_card 生产接线测试。

真 HTTP 服务（随机端口）+ 真 sqlite + 真 scripted 驱动：
  · card 路由与全部路由同鉴权（无 token 回环可读、有 token 未授权 401）；
  · description/url 未配置回 503 明说缺什么，不编造；
  · session_items 包装默认关（build_named 不包装），opts 开启后
    第二轮同槽位回放历史、resume 时只记录不回放、篡改历史明确失败。
"""
from __future__ import annotations

import importlib.util
import json
import os
import sqlite3
import sys
import tempfile
import threading
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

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


def _load_gateway():
    spec = importlib.util.spec_from_file_location(
        "agent_gateway_wiring", ROOT / "scripts" / "agent-gateway.py")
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


def main() -> int:
    gw = _load_gateway()
    saved = {k: os.environ.get(k) for k in
             ("AGENT_STACK_CARD_DESCRIPTION", "AGENT_STACK_CARD_URL")}
    try:
        print("[A] agent card 路由")
        for k in saved:
            os.environ.pop(k, None)
        server = gw.create_server("127.0.0.1", 0, "tkn", verbose=False)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{server.server_address[1]}"
        code, body = _get(base + "/.well-known/agent-card.json")
        check("有 token 未授权 card 401（不弱于现有面）", code == 401, str(code))
        code, body = _get(base + "/.well-known/agent-card.json", "tkn")
        check("未配置 description/url 回 503 明说缺什么",
              code == 503 and set(body.get("missing") or [])
              == {"description", "url"}, f"{code} {body}")
        os.environ["AGENT_STACK_CARD_DESCRIPTION"] = "递归单元式多智能体交付系统"
        os.environ["AGENT_STACK_CARD_URL"] = "http://127.0.0.1:9300"
        code, body = _get(base + "/.well-known/agent-card.json", "tkn")
        check("配置完整回 card", code == 200
              and body.get("name") == "agent-stack"
              and body.get("url") == "http://127.0.0.1:9300"
              and "x-agent-stack" not in body, f"{code} {body}")
        server.shutdown()
        server.server_close()

        print("[B] session_items 驱动包装")
        from agent_stack.agents import drivers as DRIVERS
        from agent_stack.agents.drivers.base import RunRequest
        from agent_stack.agents.drivers.session_history import (
            SessionHistoryDriver)
        plain = DRIVERS.build_named(
            "s", {"type": "scripted", "script": ["一"]})
        check("默认关不包装", not isinstance(plain, SessionHistoryDriver))
        with tempfile.TemporaryDirectory() as td:
            db = str(Path(td) / "items.db")
            drv = DRIVERS.build_named("s", {
                "type": "scripted", "session_items": db,
                "script": ["第一轮回复", "第二轮回复", "第三轮回复"]})
            check("opts 开启后包装", isinstance(drv, SessionHistoryDriver))
            cwd = Path(td)
            r1 = drv.run(RunRequest(role="executor", prompt="做甲",
                                    cwd=cwd, topic="t1", key="k1"))
            check("第一轮成功且无回放", r1.ok
                  and r1.meta.get("session_items_replayed") == 0)
            r2 = drv.run(RunRequest(role="executor", prompt="做乙",
                                    cwd=cwd, topic="t1", key="k1"))
            check("第二轮同槽位回放 2 项", r2.ok
                  and r2.meta.get("session_items_replayed") == 2
                  and r2.meta.get("session_items_total") == 4,
                  str(r2.meta))
            r3 = drv.run(RunRequest(role="executor", prompt="做丙",
                                    cwd=cwd, topic="t1", key="k1",
                                    resume="ext-1"))
            check("resume 时只记录不回放", r3.ok
                  and r3.meta.get("session_items_replayed") == 0)
            # 篡改历史 → 明确失败、不调用驱动（脚本只剩 0 条也不该走到耗尽错误）
            conn = sqlite3.connect(db)
            conn.execute("UPDATE session_items SET payload=? "
                         "WHERE session_id LIKE 'slot:%'",
                         ('{"role":"user","content":"被改"}',))
            conn.commit()
            conn.close()
            r4 = drv.run(RunRequest(role="executor", prompt="做丁",
                                    cwd=cwd, topic="t1", key="k1"))
            check("篡改历史明确失败", not r4.ok
                  and "完整性" in r4.error, r4.error)
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    print(f"\n通过 {_ok} / 失败 {len(_bad)}")
    if _bad:
        print("失败项：", _bad)
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
