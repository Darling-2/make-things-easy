#!/usr/bin/env python3
"""swarm doctor A2A/OAuth 面（apps/swarm_doctor.a2a_states）测试。

钉住：delegate oauth 字段与凭据 env 只报存在性不回显值、显式
声明缺凭据进 warnings、半点名/双声明只记 info 不误报、本机
card 用 client 校验器验 security 声明一致性（无声明 vs gateway
同鉴权、明文 http、坏 URL）、push 账本计数（有效/坏行/终态/
task 数/截断/不存在写 0 与读不到写 null 的区别）、注入 env
不偷读真账本、snapshot/render 集成、只读不落文件。
全程临时目录 + 注入 env，不联网不碰真配置。
"""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.apps import swarm_doctor as SD              # noqa: E402
from agent_stack.store.topic import TopicStore               # noqa: E402

_ok = 0
_bad: list[str] = []


def check(name: str, cond, detail: str = "") -> bool:
    global _ok
    if cond:
        _ok += 1
        print(f"  ✓ {name}")
    else:
        _bad.append(name)
        print(f"  ✗ {name} {detail}")
    return bool(cond)


def _write_delegates(cfg_dir: Path, rows: list[dict]) -> None:
    (cfg_dir / "a2a-delegates.json").write_text(
        json.dumps({"delegates": rows}), encoding="utf-8")


def _codes(snap: dict) -> set:
    return {w["code"] for w in snap["warnings"]}


def main() -> int:
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        cfg_dir = tmp / "config"
        cfg_dir.mkdir()
        store = TopicStore(tmp / "topics")

        # ── 无配置：delegates 空表、缺省 oauth env 存在性、card 未配 ──
        a2a = SD.a2a_states({}, cfg_dir)
        check("无 delegate 配置空表不报错",
              a2a["delegates"]["config_exists"] is False
              and a2a["delegates"]["delegates"] == []
              and a2a["delegates"]["error"] is None)
        check("缺省 oauth env 存在性如实报未设",
              a2a["delegates"]["default_oauth_env"]["client_id"]["set"]
              is False
              and a2a["delegates"]["default_oauth_env"]["client_secret"]
              ["env"] == "AGENT_STACK_A2A_OAUTH_CLIENT_SECRET")
        check("card 未配置 valid 写 null 不写假",
              a2a["own_card"]["configured"] is False
              and a2a["own_card"]["valid"] is None
              and a2a["own_card"]["security_schemes"] is None)
        check("注入 env 无 home 时 push 计数 null 不偷读真账本",
              a2a["push_ledger"]["path"] is None
              and a2a["push_ledger"]["valid_rows"] is None)

        # ── delegate oauth 声明 + 凭据齐：ready 且值不回显 ──
        _write_delegates(cfg_dir, [{
            "name": "remote", "card_url": "https://example.invalid/a",
            "goal_contains": ["调研"],
            "oauth_client_id_env": "MY_OAUTH_ID",
            "oauth_client_secret_env": "MY_OAUTH_SECRET",
            "oauth_scope": "read"}])
        env = {"MY_OAUTH_ID": "id-value-xyz",
               "MY_OAUTH_SECRET": "secret-value-xyz",
               "AGENT_STACK_A2A_DELEGATE": "on"}
        a2a = SD.a2a_states(env, cfg_dir)
        row = a2a["delegates"]["delegates"][0]
        check("oauth 已声明且凭据齐 ready",
              row["oauth_declared"] is True and row["oauth_ready"] is True
              and row["oauth_scope_set"] is True and not row["issues"])
        blob = json.dumps(a2a, ensure_ascii=False)
        check("凭据值永不回显",
              "id-value-xyz" not in blob
              and "secret-value-xyz" not in blob
              and "MY_OAUTH_SECRET" in blob)
        snap = SD.snapshot(store=store, env=env, config_dir=cfg_dir)
        check("凭据齐且开关开无 a2a 警告",
              not any(c.startswith("a2a_") for c in _codes(snap)),
              str(_codes(snap)))

        # ── 声明了 oauth 但凭据缺失 → warn 点名缺哪个 env ──
        env_missing = {"MY_OAUTH_ID": "id-value-xyz",
                       "AGENT_STACK_A2A_DELEGATE": "on"}
        a2a = SD.a2a_states(env_missing, cfg_dir)
        row = a2a["delegates"]["delegates"][0]
        check("缺 secret 不 ready 且 issue 点名 env 不回显值",
              row["oauth_ready"] is False
              and any(i["code"] == "oauth_env_missing"
                      and "MY_OAUTH_SECRET" in i["message"]
                      for i in row["issues"]))
        snap = SD.snapshot(store=store, env=env_missing,
                           config_dir=cfg_dir)
        check("缺凭据进 warnings 且 level warn",
              "a2a_oauth_env_missing:remote" in _codes(snap)
              and snap["level"] == "warn", str(_codes(snap)))

        # ── oauth 声明但委派开关关 / client 拉闸 ──
        snap = SD.snapshot(store=store, env={"MY_OAUTH_ID": "x",
                                             "MY_OAUTH_SECRET": "y"},
                           config_dir=cfg_dir)
        check("oauth 声明但委派关警告闲置",
              "a2a_oauth_declared_delegate_off" in _codes(snap))
        snap = SD.snapshot(
            store=store,
            env={"MY_OAUTH_ID": "x", "MY_OAUTH_SECRET": "y",
                 "AGENT_STACK_A2A_DELEGATE": "on",
                 "AGENT_STACK_A2A_CLIENT": "off"},
            config_dir=cfg_dir)
        check("client 硬拉闸但有 delegate 警告",
              "a2a_delegates_client_off" in _codes(snap))

        # ── 半点名 + token 双声明：info 不进 warnings ──
        _write_delegates(cfg_dir, [{
            "name": "half", "card_url": "https://example.invalid/a",
            "goal_contains": ["调研"], "token_env": "MY_TOKEN",
            "oauth_client_id_env": "MY_OAUTH_ID"}])
        env_half = {"MY_OAUTH_ID": "x", "MY_TOKEN": "t",
                    "AGENT_STACK_A2A_OAUTH_CLIENT_SECRET": "s",
                    "AGENT_STACK_A2A_DELEGATE": "on"}
        a2a = SD.a2a_states(env_half, cfg_dir)
        row = a2a["delegates"]["delegates"][0]
        codes = {i["code"] for i in row["issues"]}
        check("半点名走缺省 secret 且 ready",
              row["oauth_ready"] is True
              and row["oauth_client_secret"]["named_in_config"] is False
              and "oauth_half_named" in codes
              and "token_and_oauth" in codes, str(row))
        snap = SD.snapshot(store=store, env=env_half, config_dir=cfg_dir)
        check("info 级 issue 不进 warnings",
              not any("half" in c for c in _codes(snap)),
              str(_codes(snap)))

        # ── token_env 点名缺失 → warn ──
        snap = SD.snapshot(
            store=store,
            env={"MY_OAUTH_ID": "x",
                 "AGENT_STACK_A2A_OAUTH_CLIENT_SECRET": "s",
                 "AGENT_STACK_A2A_DELEGATE": "on"},
            config_dir=cfg_dir)
        check("token_env 缺失进 warnings",
              "a2a_token_env_missing:half" in _codes(snap))

        # ── 未声明 oauth 的 delegate：只报缺省存在性不判错 ──
        _write_delegates(cfg_dir, [{
            "name": "plain", "card_url": "https://example.invalid/a",
            "goal_contains": ["调研"]}])
        a2a = SD.a2a_states({"AGENT_STACK_A2A_DELEGATE": "on"}, cfg_dir)
        row = a2a["delegates"]["delegates"][0]
        check("未声明 oauth 不判错（远端是否声明不联网不知）",
              row["oauth_declared"] is False and not row["issues"]
              and "不联网" in a2a["delegates"]["note"])

        # ── 坏 delegate 配置：a2a 面报 error，warnings 不重复造 ──
        (cfg_dir / "a2a-delegates.json").write_text(
            "{bad json", encoding="utf-8")
        a2a = SD.a2a_states({}, cfg_dir)
        check("坏配置 delegates null + error 原话",
              a2a["delegates"]["delegates"] is None
              and bool(a2a["delegates"]["error"]))
        snap = SD.snapshot(store=store, env={}, config_dir=cfg_dir)
        check("坏配置只由 config 面报一次 error",
              "config_error:a2a_delegates" in _codes(snap)
              and snap["level"] == "error")

        # ── 本机 card security 一致性 ──
        (cfg_dir / "a2a-delegates.json").unlink()
        card_env = {"AGENT_STACK_CARD_DESCRIPTION": "test agent",
                    "AGENT_STACK_CARD_URL": "https://example.invalid/a2a"}
        a2a = SD.a2a_states(card_env, cfg_dir)
        card = a2a["own_card"]
        check("card 过自家校验器且 security 声明为空如实报",
              card["valid"] is True and card["security_schemes"] == []
              and card["declares_oauth"] is False
              and card["supports_push"] is False, str(card))
        snap = SD.snapshot(store=store, env=card_env, config_dir=cfg_dir)
        check("card 无 security 声明但 gateway 同鉴权 → 警告",
              "a2a_card_no_security_declaration" in _codes(snap))
        a2a = SD.a2a_states(
            {**card_env,
             "AGENT_STACK_CARD_URL": "http://203.0.113.9/a2a"}, cfg_dir)
        check("非回环明文 http card 地址警告",
              any(i["code"] == "card_url_plain_http"
                  for i in a2a["own_card"]["issues"]))
        a2a = SD.a2a_states(
            {**card_env,
             "AGENT_STACK_CARD_URL": "http://127.0.0.1:8765/a2a"}, cfg_dir)
        check("回环 http 不误报明文",
              not any(i["code"] == "card_url_plain_http"
                      for i in a2a["own_card"]["issues"]))
        a2a = SD.a2a_states(
            {**card_env, "AGENT_STACK_CARD_URL": "not a url"}, cfg_dir)
        check("坏 card URL 过不了校验器报 error issue",
              a2a["own_card"]["valid"] is False
              and any(i["code"] == "own_card_invalid"
                      and i["level"] == "error"
                      for i in a2a["own_card"]["issues"]))

        # ── card security 声明（与 gateway 同源 env）──
        a2a = SD.a2a_states(
            {**card_env, "AGENT_STACK_CARD_SECURITY": "bearer",
             "AGENT_STACK_GATEWAY_TOKEN": "gw-token-xyz"}, cfg_dir)
        card = a2a["own_card"]
        check("声明 bearer 且 gateway 有 token：schemes 落 card 无警告",
              card["valid"] is True
              and card["security_schemes"] == ["bearer"]
              and card["security_declared"] == ["bearer"]
              and not card["issues"], str(card))
        check("gateway token 值不回显",
              "gw-token-xyz" not in json.dumps(a2a))
        snap = SD.snapshot(
            store=store,
            env={**card_env, "AGENT_STACK_CARD_SECURITY": "bearer",
                 "AGENT_STACK_GATEWAY_TOKEN": "gw-token-xyz"},
            config_dir=cfg_dir)
        check("声明一致时无 card security 警告",
              "a2a_card_no_security_declaration" not in _codes(snap)
              and "a2a_card_security_inconsistent" not in _codes(snap))
        a2a = SD.a2a_states(
            {**card_env, "AGENT_STACK_CARD_SECURITY": "oauth2",
             "AGENT_STACK_CARD_OAUTH_TOKEN_URL":
             "https://example.invalid/oauth/token"}, cfg_dir)
        check("声明 oauth2 但无 token/前置层声明 → 一致性 error",
              a2a["own_card"]["declares_oauth"] is True
              and any(i["code"] == "card_security_inconsistent"
                      and i["level"] == "error"
                      for i in a2a["own_card"]["issues"]),
              str(a2a["own_card"]))
        a2a = SD.a2a_states(
            {**card_env, "AGENT_STACK_CARD_SECURITY": "oauth2"},
            cfg_dir)
        check("声明 oauth2 缺 token_url 当场报无效不装未声明",
              a2a["own_card"]["valid"] is False
              and any(i["code"] == "card_security_declaration_invalid"
                      for i in a2a["own_card"]["issues"]))
        a2a = SD.a2a_states(
            {**card_env, "AGENT_STACK_CARD_SECURITY": "banana"}, cfg_dir)
        check("security 声明写错词报无效",
              a2a["own_card"]["valid"] is False)

        # ── push 账本计数 ──
        ledger = tmp / "life" / "a2a-push-events.jsonl"
        push_env = {"AGENT_STACK_A2A_PUSH_LEDGER": str(ledger)}
        a2a = SD.a2a_states(push_env, cfg_dir)
        check("账本不存在计数写 0（数过的事实）",
              a2a["push_ledger"]["exists"] is False
              and a2a["push_ledger"]["valid_rows"] == 0
              and a2a["push_ledger"]["bad_rows"] == 0)
        snap = SD.snapshot(
            store=store,
            env={**push_env, "AGENT_STACK_A2A_PUSH_HINTS": "on"},
            config_dir=cfg_dir)
        check("hints 开但账本不存在警告永不命中",
              "a2a_push_hints_no_ledger" in _codes(snap))
        ledger.parent.mkdir(parents=True)
        ledger.write_text("\n".join([
            json.dumps({"task_id": "t1", "state": "working",
                        "final": False,
                        "received_at": "2026-12-22T00:00:00Z"}),
            "{broken",
            json.dumps({"task_id": "t1", "state": "completed",
                        "final": True,
                        "received_at": "2026-12-22T00:01:00Z"}),
            json.dumps({"task_id": "t2", "state": "failed",
                        "final": True,
                        "received_at": "2026-12-22T00:02:00Z"}),
            json.dumps({"no_task": True}),
        ]) + "\n", encoding="utf-8")
        a2a = SD.a2a_states(push_env, cfg_dir)
        push = a2a["push_ledger"]
        check("push 计数：有效/坏行/终态/task 数/最新状态",
              push["exists"] is True and push["total_lines"] == 5
              and push["valid_rows"] == 3 and push["bad_rows"] == 2
              and push["final_rows"] == 2
              and push["distinct_tasks"] == 2
              and push["latest_state"] == "failed", str(push))
        snap = SD.snapshot(
            store=store,
            env={**push_env, "AGENT_STACK_A2A_PUSH_HINTS": "on"},
            config_dir=cfg_dir)
        check("坏行进 warnings、hints 有账本不再报不存在",
              "a2a_push_ledger_bad_rows" in _codes(snap)
              and "a2a_push_hints_no_ledger" not in _codes(snap))
        check("push hints 开关进开关清单",
              {s["name"]: s for s in snap["switches"]}
              ["a2a_push_hints"]["effective"] is True)

        # ── HOME 口径定位账本 + render/snapshot 集成 + 只读 ──
        a2a = SD.a2a_states({"HOME": str(tmp)}, cfg_dir)
        check("HOME 口径定位 life 账本",
              a2a["push_ledger"]["path"] == str(ledger)
              and a2a["push_ledger"]["valid_rows"] == 3)
        before = sorted(p.relative_to(tmp).as_posix()
                        for p in tmp.rglob("*"))
        snap = SD.snapshot(store=store, env={**push_env, **card_env},
                           config_dir=cfg_dir)
        text = SD.render_text(snap)
        check("文本渲染含 A2A/OAuth 段",
              "A2A/OAuth:" in text and "push 账本" in text
              and "本机 card" in text, text)
        json.dumps(snap)
        check("snapshot 含 a2a 面且可 JSON 序列化", "a2a" in snap)
        after = sorted(p.relative_to(tmp).as_posix()
                       for p in tmp.rglob("*"))
        check("只读不落新文件", before == after)

    print(f"\n通过 {_ok} / 失败 {len(_bad)}")
    if _bad:
        print("失败项:", ", ".join(_bad))
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
