#!/usr/bin/env python3
"""swarm doctor gateway/magpie 配置一致性面（第四十九批）。

钉住：providers/agents/life/GATEWAY_URL 四处声明互核、endpoint
只报形状摘要不回显原文、密钥只报设置与否与来源（provider 认
进程 env/private secrets/stack.env，agent 驱动只认进程 env）、
default/egress/fallback 引用与实际路由、magpie direct/dynamic
与同名 agent 驱动 endpoint/key env 一致性、明文凭据与重复键、
key_file 三段存在性、坏配置不冒充空配置、只读不落文件、不联网。
全程临时目录 + 注入 env，假密钥动态构造。
"""

from __future__ import annotations

import json
import socket
import sys
import tempfile
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.apps import swarm_doctor as SD              # noqa: E402
from agent_stack.store.topic import TopicStore               # noqa: E402

_ok = 0
_bad: list[str] = []
_FAKE = "x" * 24
_FAKE2 = "y" * 24


def check(name: str, cond, detail: str = "") -> bool:
    global _ok
    if cond:
        _ok += 1
        print(f"  ✓ {name}")
    else:
        _bad.append(name)
        print(f"  ✗ {name} {detail}")
    return bool(cond)


def _write(cfg: Path, name: str, data) -> None:
    cfg.mkdir(parents=True, exist_ok=True)
    text = data if isinstance(data, str) else json.dumps(data)
    (cfg / name).write_text(text, encoding="utf-8")


def _providers() -> dict:
    return {
        "default": "gateway", "egress": "gateway",
        "providers": {
            "gateway": {"kind": "openai",
                        "base_url": "http://127.0.0.1:3001/v1",
                        "key_env": "GATEWAY_KEY", "models": []},
            "magpie": {"kind": "openai", "role": "provider",
                       "direct": True, "dynamic": True,
                       "base_url": "http://127.0.0.1:3425/v1",
                       "key_env": "MAGPIE_KEY",
                       "models": [{"id": "auto:planner"}]},
            "openrouter": {"kind": "openai", "direct": True,
                           "base_url": "http://127.0.0.1:3425/v1",
                           "key_env": "MAGPIE_KEY", "models": []},
            "amd": {"kind": "openai",
                    "base_url": "https://amd.example.invalid/v1",
                    "key_env": "AMD_API_KEY", "models": []},
            "groq": {"kind": "openai", "direct": True,
                     "base_url": "https://groq.example.invalid/v1",
                     "key_env": "GROQ_API_KEY",
                     "fallback": "gateway", "models": []},
            "free": {"kind": "openai", "direct": True,
                     "dynamic": True, "keyless": True,
                     "base_url": "http://127.0.0.1:8080/v1",
                     "models": []},
        },
    }


def _agents() -> dict:
    return {
        "default": "cli",
        "roles": {"executor": "api-model"},
        "drivers": {
            "cli": {"type": "cli"},
            "api-model": {
                "type": "api", "mode": "openai",
                "endpoint":
                    "http://127.0.0.1:3001/v1/chat/completions",
                "api_key_env": "AGENT_API_KEY", "model": ""},
            "magpie": {
                "type": "api", "mode": "openai",
                "endpoint":
                    "http://127.0.0.1:3425/v1/chat/completions",
                "api_key_env": "MAGPIE_API_KEY", "model": ""},
        },
    }


def _codes(state: dict) -> set:
    return {i["code"] for i in state["issues"]}


def _row(state: dict, name: str) -> dict:
    return next(r for r in state["providers"] if r["name"] == name)


def _driver(state: dict, name: str) -> dict:
    return next(r for r in state["agents"]["drivers"]
                if r["name"] == name)


def main() -> int:
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        cfg = tmp / "config"
        cfg.mkdir()

        # ── 全缺失：隐式 fallback 明示，不冒充已配置 ──
        before = sorted(p.relative_to(tmp).as_posix()
                        for p in tmp.rglob("*"))
        state = SD.gateway_states({}, cfg)
        check("providers 缺失走隐式 gateway fallback",
              state["registry"]["source"] == "implicit_fallback"
              and state["gateway"]["provider_source"]
              == "implicit_fallback"
              and "providers_registry_fallback" in _codes(state),
              str(state["registry"]))
        check("fallback gateway 缺密钥 warn 且不可用",
              _row(state, "gateway")["credential"]["set"] is False
              and state["gateway"]["usable"] is False
              and state["gateway"]["consistent"] is False)
        check("magpie 双缺一致性 null 不冒充一致",
              state["magpie"]["consistent"] is None
              and state["magpie"]["provider_declared"] is False)
        check("全缺失只读不落文件",
              before == sorted(p.relative_to(tmp).as_posix()
                               for p in tmp.rglob("*")))

        # ── 正常 gateway+magpie：密钥来源分开报 ──
        _write(cfg, "providers.json", _providers())
        _write(cfg, "agents.json", _agents())
        _write(cfg, "life.json",
               {"gateway_url": "http://127.0.0.1:3001/v1"})
        (cfg / "private").mkdir()
        (cfg / "private" / "secrets.env").write_text(
            "GATEWAY_URL=http://127.0.0.1:3001/v1\n"
            f"GATEWAY_KEY={_FAKE}\n", encoding="utf-8")
        (cfg / "stack.env").write_text(
            f"MAGPIE_KEY={_FAKE2}\n", encoding="utf-8")
        env = {"AGENT_API_KEY": _FAKE}
        state = SD.gateway_states(env, cfg)
        check("gateway 密钥来源 private secrets",
              _row(state, "gateway")["credential"]["source"]
              == "private_secrets"
              and state["gateway"]["usable"] is True)
        check("magpie 密钥来源 stack.env 且 direct/dynamic",
              _row(state, "magpie")["credential"]["source"]
              == "stack_env"
              and state["magpie"]["direct"] is True
              and state["magpie"]["dynamic"] is True
              and state["magpie"]["provider_preset_match"] is True)
        check("egress 路由：非 direct 改走 gateway",
              _row(state, "amd")["route"]["endpoint_provider"]
              == "gateway"
              and _row(state, "amd")["route"]["via"] == ["egress"]
              and _row(state, "amd")["route"]["usable"] is True)
        check("direct 缺密钥沿 fallback 走 gateway",
              _row(state, "groq")["route"]["endpoint_provider"]
              == "gateway"
              and _row(state, "groq")["route"]["via"]
              == ["fallback"])
        check("keyless 免密钥可用且不报缺密钥",
              _row(state, "free")["route"]["usable"] is True
              and _row(state, "free")["credential"]["source"]
              == "keyless")
        check("openrouter 经 magpie 同 endpoint/key 不误报",
              not [i for i in _row(state, "openrouter")["issues"]
                   if i["level"] in ("warn", "error")],
              str(_row(state, "openrouter")["issues"]))
        check("life/GATEWAY_URL 与 provider 一致",
              state["gateway"]["life_gateway_url"]
              ["matches_provider"] is True
              and state["gateway"]["gateway_url"]
              ["matches_provider"] is True
              and state["gateway"]["gateway_url"]["source"]
              == "private_secrets")
        check("api-model endpoint 一致、key env 名不同只记 info",
              _driver(state, "api-model")
              ["endpoint_matches_provider"] is True
              and _driver(state, "api-model")
              ["key_env_matches_provider"] is False
              and state["gateway"]["consistent"] is True,
              str(state["issues"]))
        check("magpie agent key env 名不同且未设置 warn",
              state["magpie"]["endpoint_match"] is True
              and state["magpie"]["key_env_match"] is False
              and "agent_provider_key_env_mismatch"
              in _codes(state)
              and state["magpie"]["consistent"] is False)
        blob = json.dumps(state, ensure_ascii=False)
        check("密钥值永不进报告",
              _FAKE not in blob and _FAKE2 not in blob
              and "MAGPIE_KEY" in blob)
        state2 = SD.gateway_states(
            {**env, "MAGPIE_API_KEY": _FAKE2}, cfg)
        check("magpie 两侧 key env 都设置后只记 info 一致",
              state2["magpie"]["consistent"] is True
              and all(i["level"] == "info"
                      for i in state2["issues"]
                      if i["code"]
                      == "agent_provider_key_env_mismatch"),
              str(state2["issues"]))

        # ── 同名 key 只在密钥文件：agent 驱动读不到 ──
        agents = _agents()
        agents["drivers"]["api-model"]["api_key_env"] = \
            "GATEWAY_KEY"
        _write(cfg, "agents.json", agents)
        state = SD.gateway_states({}, cfg)
        check("同名 key 只在 secrets 文件 agent 面 warn",
              "agent_key_only_in_secret_file" in _codes(state)
              and state["gateway"]["consistent"] is False)
        _write(cfg, "agents.json", _agents())

        # ── endpoint 形状与凭据泄漏面 ──
        providers = _providers()
        providers["providers"]["gateway"]["base_url"] = (
            f"http://user:{_FAKE}@127.0.0.1:3001/v1"
            f"?token={_FAKE2}#frag")
        providers["providers"]["magpie"]["base_url"] = (
            "http://127.0.0.1:3425/v1/chat/completions")
        providers["providers"]["amd"]["base_url"] = (
            "http://amd.example.invalid/v1")
        _write(cfg, "providers.json", providers)
        agents = _agents()
        agents["drivers"]["magpie"]["endpoint"] = (
            "http://127.0.0.1:3425/v1")
        _write(cfg, "agents.json", agents)
        state = SD.gateway_states(
            {"AGENT_API_KEY": _FAKE, "MAGPIE_API_KEY": _FAKE2},
            cfg)
        codes = _codes(state)
        check("endpoint userinfo/query/fragment 逐项报",
              {"endpoint_userinfo", "endpoint_query",
               "endpoint_fragment"} <= codes, str(codes))
        check("provider base 写完整路径 error",
              "provider_base_is_full_endpoint" in codes
              and _row(state, "magpie")["endpoint"]["valid"]
              is False)
        check("agent openai endpoint 缺 chat/completions warn",
              "agent_endpoint_not_chat_completions" in codes)
        check("非回环 http 明文 warn",
              "provider_endpoint_plain_http" in codes)
        blob = json.dumps(state, ensure_ascii=False)
        check("endpoint 内嵌凭据不回显",
              _FAKE not in blob and _FAKE2 not in blob
              and "user:" not in blob)
        _write(cfg, "providers.json", _providers())
        _write(cfg, "agents.json", _agents())

        # ── 引用与 fallback 环 ──
        providers = _providers()
        providers["default"] = "missing-default"
        providers["egress"] = "missing-egress"
        providers["providers"]["groq"]["fallback"] = "nope"
        providers["providers"]["amd"]["fallback"] = "free"
        providers["providers"]["free"]["fallback"] = "amd"
        providers["providers"]["openrouter"]["fallback"] = \
            "openrouter"
        _write(cfg, "providers.json", providers)
        state = SD.gateway_states({}, cfg)
        codes = _codes(state)
        check("default/egress/fallback 指向未声明逐项报",
              {"providers_default_missing",
               "providers_egress_missing",
               "provider_fallback_missing",
               "provider_fallback_self",
               "provider_fallback_cycle"} <= codes, str(codes))
        check("egress 指向未声明时路由不走 egress 明示",
              state["registry"]["egress"] is None
              and "egress" not in _row(state, "amd")["route"]["via"])
        _write(cfg, "providers.json", _providers())

        # ── keyless 冲突 / 明文凭据 / 重复键 ──
        providers = _providers()
        providers["providers"]["free"]["key_env"] = "FREE_KEY"
        providers["providers"]["gateway"]["api_key"] = _FAKE
        _write(cfg, "providers.json", providers)
        agents = _agents()
        agents["drivers"]["magpie"]["headers"] = {
            "Authorization": "Bearer " + _FAKE2}
        _write(cfg, "agents.json", agents)
        state = SD.gateway_states({}, cfg)
        codes = _codes(state)
        check("keyless 与 key_env 冲突 warn",
              "provider_keyless_conflict" in codes)
        check("明文 api_key/Authorization error 且不回显",
              codes >= {"plaintext_secret_in_config"}
              and _FAKE not in json.dumps(state)
              and _FAKE2 not in json.dumps(state))
        _write(cfg, "providers.json",
               '{"default": "gateway", "default": "magpie",'
               ' "providers": {"gateway": {"kind": "openai",'
               ' "base_url": "http://127.0.0.1:3001/v1",'
               ' "keyless": true, "models": []}}}')
        state = SD.gateway_states({}, cfg)
        check("重复键检出不静默吞一份",
              "config_duplicate_keys" in _codes(state)
              and state["config"]["providers"]["duplicate_keys"]
              == ["default"])
        _write(cfg, "providers.json", _providers())
        _write(cfg, "agents.json", _agents())

        # ── key_file 三段存在性 ──
        providers = _providers()
        token_path = tmp / "nous.json"
        providers["providers"]["nous"] = {
            "kind": "openai", "direct": True,
            "base_url": "https://nous.example.invalid/v1",
            "key_env": "NOUS_KEY",
            "key_file": {"path": str(token_path),
                         "field": "access_token"},
            "models": []}
        _write(cfg, "providers.json", providers)
        state = SD.gateway_states({"NOUS_KEY": _FAKE}, cfg)
        check("key_file 缺失遮蔽 key_env 不冒充有凭据",
              _row(state, "nous")["credential"]["set"] is False
              and "key_file_missing" in _codes(state)
              and "provider_key_file_shadows_key_env"
              in _codes(state))
        token_path.write_text("{bad", encoding="utf-8")
        state = SD.gateway_states({}, cfg)
        check("key_file 坏 JSON 报类别不报内容",
              "key_file_unreadable" in _codes(state)
              and _row(state, "nous")["credential"]["set"]
              is False)
        token_path.write_text(json.dumps({"other": _FAKE}),
                              encoding="utf-8")
        state = SD.gateway_states({}, cfg)
        check("key_file 字段缺失 warn",
              "key_file_field_missing" in _codes(state))
        token_path.write_text(
            json.dumps({"access_token": _FAKE}), encoding="utf-8")
        state = SD.gateway_states({}, cfg)
        check("key_file 字段在场只报设置不回显 token",
              _row(state, "nous")["credential"]["set"] is True
              and _row(state, "nous")["credential"]["source"]
              == "key_file"
              and _FAKE not in json.dumps(state))
        _write(cfg, "providers.json", _providers())

        # ── life/GATEWAY_URL 不一致 ──
        _write(cfg, "life.json",
               {"gateway_url": "http://127.0.0.1:3999/v1"})
        state = SD.gateway_states(
            {"GATEWAY_URL": "http://127.0.0.1:3888/v1"}, cfg)
        codes = _codes(state)
        check("life 与 GATEWAY_URL 不一致逐项 warn",
              {"life_gateway_url_mismatch",
               "gateway_url_env_mismatch"} <= codes, str(codes))
        check("不一致时 gateway consistent False",
              state["gateway"]["consistent"] is False)
        _write(cfg, "life.json",
               {"gateway_url": "http://127.0.0.1:3001/v1"})

        # ── 坏配置不冒充空配置 ──
        _write(cfg, "providers.json", "{bad json")
        _write(cfg, "agents.json", "{bad json")
        _write(cfg, "life.json", "{bad json")
        state = SD.gateway_states({}, cfg)
        codes = _codes(state)
        check("三份坏 JSON 逐项报且 providers 回落明示",
              {"providers_config_unreadable",
               "agents_config_unreadable",
               "life_config_unreadable"} <= codes
              and state["registry"]["source"]
              == "implicit_fallback", str(codes))
        _write(cfg, "providers.json", {"default": "gateway"})
        state = SD.gateway_states({}, cfg)
        check("providers 顶层非空但表为空 error 不回落",
              state["registry"]["source"] == "invalid"
              and "providers_registry_empty" in _codes(state))
        _write(cfg, "providers.json", _providers())
        _write(cfg, "life.json",
               {"gateway_url": "http://127.0.0.1:3001/v1"})

        # ── agents 引用/类型/mode/selected ──
        _write(cfg, "agents.json", {
            "default": "missing-default",
            "roles": {"executor": "shell-x",
                      "checker": "missing-role"},
            "drivers": {
                "shell-x": {"type": "shell", "agent": "shell-y"},
                "shell-y": {"type": "shell"},
                "weird": {"type": "carrier-pigeon"},
                "api-model": {"type": "api", "mode": "smoke-signal",
                              "api_key_env": "AGENT_API_KEY"},
            }})
        state = SD.gateway_states({}, cfg)
        codes = _codes(state)
        check("agents default/roles/shell 引用逐项报",
              {"agents_default_missing", "agents_role_missing",
               "shell_nested", "shell_empty"} <= codes,
              str(codes))
        check("未知 driver type/mode 与 selected 缺 endpoint",
              {"agent_driver_type_unknown", "agent_mode_unknown",
               "agent_endpoint_missing"} <= codes, str(codes))
        _write(cfg, "agents.json", _agents())

        # ── private 目录改址 + 注入 HOME 展开 key_file ──
        private = tmp / "elsewhere"
        private.mkdir()
        (private / "secrets.env").write_text(
            f"GATEWAY_KEY={_FAKE}\nMAGPIE_KEY={_FAKE2}\n",
            encoding="utf-8")
        (cfg / "private" / "secrets.env").unlink()
        (cfg / "stack.env").unlink()
        state = SD.gateway_states(
            {"AGENT_STACK_PRIVATE_DIR": str(private),
             "AGENT_API_KEY": _FAKE, "MAGPIE_API_KEY": _FAKE2},
            cfg)
        check("AGENT_STACK_PRIVATE_DIR 改址后凭据齐",
              state["gateway"]["usable"] is True
              and state["magpie"]["consistent"] is True,
              str(state["issues"]))
        home = tmp / "home"
        home.mkdir()
        (home / "token.json").write_text(
            json.dumps({"access_token": _FAKE}), encoding="utf-8")
        providers = _providers()
        providers["providers"]["nous"] = {
            "kind": "openai", "direct": True,
            "base_url": "https://nous.example.invalid/v1",
            "key_file": {"path": "~/token.json"},
            "models": []}
        _write(cfg, "providers.json", providers)
        state = SD.gateway_states({"HOME": str(home)}, cfg)
        check("key_file ~ 按注入 HOME 展开",
              _row(state, "nous")["credential"]["set"] is True)
        state = SD.gateway_states({}, cfg)
        check("注入 env 无 HOME 时 key_file 存在性未知不偷读",
              _row(state, "nous")["credential"]["set"] is None)
        _write(cfg, "providers.json", _providers())

        # ── 密钥文件读不出：存在性未知不冒充缺失 ──
        (cfg / "private" / "secrets.env").mkdir()
        state = SD.gateway_states({}, cfg)
        check("secrets.env 读不出凭据 set null usable null",
              _row(state, "gateway")["credential"]["set"] is None
              and state["gateway"]["usable"] is None
              and "secret_file_unreadable" in _codes(state),
              str(_row(state, "gateway")["credential"]))
        (cfg / "private" / "secrets.env").rmdir()
        (cfg / "private" / "secrets.env").write_text(
            "GATEWAY_URL=http://127.0.0.1:3001/v1\n"
            f"GATEWAY_KEY={_FAKE}\n", encoding="utf-8")
        (cfg / "stack.env").write_text(
            f"MAGPIE_KEY={_FAKE2}\n", encoding="utf-8")

        # ── snapshot/render 集成 + 不联网 + 只读 ──
        (tmp / "topics").mkdir()
        store = TopicStore(tmp / "topics")
        env = {"HOME": str(tmp / "home"),
               "AGENT_STACK_TRIGGER_LEDGER": str(tmp / "trig.jsonl"),
               "AGENT_STACK_A2A_PUSH_LEDGER": str(tmp / "push.jsonl"),
               "AGENT_STACK_LIFE_DIR": str(tmp / "life"),
               "AGENT_API_KEY": _FAKE}
        before = sorted(p.relative_to(cfg).as_posix()
                        for p in cfg.rglob("*"))
        with mock.patch.object(
                socket, "create_connection",
                side_effect=AssertionError("doctor 不许联网")):
            snap = SD.snapshot(store=store, env=env, config_dir=cfg)
        check("snapshot 含 model_gateway 面且可序列化",
              "model_gateway" in snap
              and bool(json.dumps(snap, ensure_ascii=False)))
        codes = {w["code"] for w in snap["warnings"]}
        check("magpie key env 不一致进 warnings",
              any(c.startswith(
                  "model_gateway_agent_provider_key_env_mismatch")
                  for c in codes), str(codes))
        text = SD.render_text(snap)
        check("render 含 gateway/magpie 面与不联网明说",
              "模型 gateway/magpie" in text
              and "不联网" in text and "magpie:" in text
              and _FAKE not in text and _FAKE2 not in text)
        check("snapshot 只读不改 config",
              before == sorted(p.relative_to(cfg).as_posix()
                               for p in cfg.rglob("*")))

    print(f"\n通过 {_ok} / 失败 {len(_bad)}")
    if _bad:
        print("失败项:", ", ".join(_bad))
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
