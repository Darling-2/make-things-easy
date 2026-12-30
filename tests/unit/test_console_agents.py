#!/usr/bin/env python3
"""控制台「执行者」数据层 —— 本机能干活的是谁、怎么路由、沙箱与 MCP 怎么声明。

这个文件钉：
  [A] 无配置/空 PATH：不伪造任何可用 agent；sandbox 给原因；engine 标出 bin 在不在
  [B] 配置声明：cli / http / mailbox / 壳 合并进注册表，可用性如实标不可用与原因；
      roles / fallbacks / route 预览来自同一份配置；mcp_servers 只出名字与目标，
      绝不回显 headers / env / api_key 等密钥面
  [C] 本机发现 + probe：PATH 上的 CLI 进注册表，probe=True 才起 --version，
      proves 口径写死 binary+version only；probe 开关原样进 config.probed
  [D] 坏配置：坏 JSON / 非对象 / 未来 schema_version / 坏 agents.d manifest
      —— ok=False 且 errors 点名，绝不抛异常、不把坏档画成空配置
  [E] 引擎 command 模式：显示 argv_template 与是否可用；缺失时回落 hermes
  [F] runtime() 带 quad_budget 面板值；_device() 带 platform/machine
  [G] 角色名册 / 后端类型目录 / 默认后端判定 / 上手判定 / 系统机制 / 24h 画像：
      6 个内建角色可派性如实区分，可派判定来自 shell.backend_status；
      目录 == DRIVERS.build_named 真实支持的 kind；未知类型单列不消失；
      注册表按前置条件判 orca/scripted/openai_agents（不再说"未知驱动类型"）
全程临时目录 + 空 PATH，不启 HTTP、不碰真实主机配置。
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.agents import drivers as DRIVERS
from agent_stack.agents import manifests as MANIFESTS
from agent_stack.agents import registry as REGISTRY
from agent_stack.apps import console as C

_ok = 0


def kinds_match_code() -> bool:
    """目录里每个 kind 都必须真能被 DRIVERS.build_named 接受（shell 走壳拒绝路径）。"""
    for spec in C.DRIVER_KINDS:
        k = spec["kind"]
        try:
            DRIVERS.build_named(
                "probe-" + k, {"type": k, **spec.get("probe_opts", {})})
        except DRIVERS.DriverConfigError as exc:
            if k != "shell" or "壳" not in str(exc):
                return False
    return True
_bad: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    global _ok
    if cond:
        _ok += 1
        print(f"  ✓ {name}")
    else:
        _bad.append(name)
        print(f"  ✗ {name}　{detail}")


BASE = tempfile.mkdtemp(prefix="console-agents-")
home = Path(BASE) / "home"
root = Path(BASE) / "root"
empty_bin = Path(BASE) / "empty-bin"
shim_bin = Path(BASE) / "shim-bin"
for _d in (home / "life", home / "topics", root / "config", empty_bin,
           shim_bin):
    _d.mkdir(parents=True, exist_ok=True)


def _shim(name: str, body: str) -> None:
    """在临时 PATH 目录放一个当前平台可执行的假 CLI。

    Windows 不认无扩展名的 `#!/bin/sh`（shutil.which 按 PATHEXT 找
    .exe/.cmd），必须写 .cmd 批处理，否则发现逻辑永远看不到它。
    """
    if os.name == "nt":
        lines = []
        for part in body.split(";"):
            token = part.strip()
            if not token:
                continue
            if token.startswith("exit "):
                lines.append(f"exit /b {token.split(None, 1)[1]}")
            elif token.startswith("echo "):
                lines.append("echo " + token[5:].strip().replace('"', ""))
            else:
                lines.append(token)
        (shim_bin / f"{name}.cmd").write_text(
            "@echo off\r\n" + "\r\n".join(lines) + "\r\n", encoding="utf-8")
        return
    p = shim_bin / name
    p.write_text("#!/bin/sh\n" + body + "\n", encoding="utf-8")
    p.chmod(p.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


ENV_BASE = {
    "AGENT_STACK_ROOT": str(root),
    "AGENT_STACK_HOME": str(home),
    "AGENT_STACK_TOPICS": str(home / "topics"),
    "AGENT_STACK_LIFE_DIR": str(home / "life"),
    "AGENT_STACK_DELIVERABLES": str(home / "deliverables"),
    "PATH": str(empty_bin),
}


def _call(**kw) -> dict:
    # augmented_which 会补查 /opt/homebrew/bin 等常见目录（Alma 式发现）：
    # 本文件断言"空 PATH 不发现任何 agent"，开发机上这些目录里真装了
    # codebuddy/copilot/doubao 就会误报；这里把补查目录钉成空，等价于
    # 干净 CI 容器里的空 PATH 环境。
    with patch.dict(os.environ, ENV_BASE, clear=False), \
            patch.object(REGISTRY, "_AUGMENT_DIRS", ()):
        return C.agents_overview(**kw)


def _agents_json(obj: dict) -> None:
    (root / "config" / "agents.json").write_text(
        json.dumps(obj, ensure_ascii=False), encoding="utf-8")


try:
    # ── [A] 空配置 ─────────────────────────────────────────────
    print("[A] 无配置 + 空 PATH")
    d = _call()
    check("[A] 空配置不报错，config.exists=False",
          d["ok"] and d["config"]["exists"] is False and d["errors"] == [],
          str(d["errors"]))
    check("[A] 空 PATH 不发现任何 agent，不伪造可用",
          d["agents"] == [] and d["summary"]["total"] == 0
          and d["summary"]["available"] == 0, str(d["agents"]))
    check("[A] 默认 cli 标为已知但未验证可用（available=None）",
          d["default"] == "cli" and d["default_state"]["known"] is True
          and d["default_state"]["available"] is None
          and bool(d["default_state"]["why"]), str(d["default_state"]))
    check("[A] 种子 CLI 清单与 MANIFESTS.BUILTIN 一致（当前 %d 个）"
          % len(MANIFESTS.BUILTIN),
          d["summary"]["builtin_known"] == len(MANIFESTS.BUILTIN)
          and d["known_manifests"] == sorted(MANIFESTS.BUILTIN)
          and "claude" in d["known_manifests"]
          and "codex" in d["known_manifests"], str(d["known_manifests"]))
    check("[A] 无 agent 时 route 预览为 null（不编路由）",
          d["route"] is None, str(d["route"]))
    sb = d["sandbox"]
    check("[A] 沙箱给出 mode/enabled/required/why/platform",
          isinstance(sb["mode"], str) and sb["enabled"] in (True, False, None)
          and sb["required"] in (True, False, None)
          and bool(sb["why"]) and bool(sb["platform"]), str(sb))
    eng = d["engine"]
    check("[A] 引擎给出 bin 与 bin_exists（路径存在性如实标）",
          eng["engine"] == "hermes" and isinstance(eng["bin"], str)
          and eng["bin_exists"] in (True, False), str(eng))
    check("[A] 缺省路径的 hermes 不存在时 bin_exists=False（不假装已装）",
          bool(eng["bin"]) and eng["bin_exists"] is False, str(eng))

    # ── [B] 配置声明 ────────────────────────────────────────────
    print("[B] agents.json 声明：驱动 / 角色 / 回退 / MCP")
    _agents_json({
        "schema_version": 1,
        "default": "local-codex",
        "fallbacks": ["backup-claude", "ghost", "remote-http"],
        "roles": {
            "executor": {"driver": "local-codex"},
            "checker": {"driver": "remote-http"},
            "planner": {"driver": "api-secret"},
            "assembler": {"driver": "no-such-driver"},
        },
        "drivers": {
            "local-codex": {
                "type": "cli", "command": "/nonexistent/codex",
                "family": "openai", "capabilities": ["code", "tools"],
                "argv_template": ["{command}", "exec", "{prompt}"],
                "resume": True,
            },
            "backup-claude": {
                "type": "cli", "command": "/nonexistent/claude",
                "family": "anthropic",
            },
            "remote-http": {
                "type": "http", "endpoint": "http://127.0.0.1:9999/agent",
                "protocols": ["envelope"],
            },
            "api-secret": {
                "type": "api",
                "endpoint": "http://user:pw@127.0.0.1:9998/v1?token=qsecret",
                "api_key_env": "MY_SECRET_KEY",
            },
            "box-mail": {
                "type": "mailbox", "root": "~/mailbox", "channel": "worker",
            },
            "shell-in-box": {"type": "shell", "agent": "local-codex"},
        },
        "mcp_servers": {
            "docs": {"enabled": True, "url": "http://127.0.0.1:7777/mcp",
                     "headers": {"Authorization": "Bearer SUPER-SECRET"}},
            "local-fs": {"enabled": False, "command": "npx",
                         "args": ["-y", "server-fs", "."],
                         "env": {"TOKEN": "hidden-value"}},
            "weird": "not-an-object",
        },
    })
    d = _call()
    check("[B] 读到配置：exists=True, schema_version=1, default 对应条目",
          d["ok"] and d["config"]["exists"] is True
          and d["config"]["schema_version"] == 1
          and d["default"] == "local-codex"
          and d["default_state"]["available"] is False
          and bool(d["default_state"]["why"]), str(d["default_state"]))
    names = {a["name"]: a for a in d["agents"]}
    check("[B] 6 个声明驱动全部进注册表且 configured=True",
          set(names) == {"local-codex", "backup-claude", "remote-http",
                         "api-secret", "box-mail", "shell-in-box"}
          and all(a["configured"] for a in d["agents"]),
          str(sorted(names)))
    lc = names["local-codex"]
    check("[B] 缺二进制的 cli 明说不可用与原因",
          lc["available"] is False and "不在 PATH" in lc["why"],
          str(lc))
    check("[B] 模板/家族/能力/续会话从声明带入",
          lc["family"] == "openai" and lc["capabilities"] == ["code", "tools"]
          and lc["argv_template"] == ["{command}", "exec", "{prompt}"]
          and lc["resume"] is True and lc["template_source"] == "configured",
          str(lc))
    check("[B] http 驱动：endpoint 配了即可用，kind/protocols 如实",
          names["remote-http"]["available"] is True
          and names["remote-http"]["kind"] == "http"
          and names["remote-http"]["command"] == "",
          str(names["remote-http"]))
    check("[B] mailbox 可用但注明外部 worker 未验证",
          names["box-mail"]["available"] is True
          and "未验证" in names["box-mail"]["why"],
          str(names["box-mail"]))
    check("[B] 壳驱动可用性由壳内决定",
          names["shell-in-box"]["available"] is True
          and names["shell-in-box"]["kind"] == "shell",
          str(names["shell-in-box"]))
    roles = {r["role"]: r for r in d["roles"]}
    check("[B] 角色表按角色名排序并带 driver/type/available",
          [r["role"] for r in d["roles"]] == sorted(roles)
          and roles["executor"]["driver"] == "local-codex"
          and roles["executor"]["type"] == "cli"
          and roles["executor"]["available"] is False
          and roles["checker"]["driver"] == "remote-http"
          and roles["checker"]["available"] is True
          and roles["planner"]["driver"] == "api-secret"
          and roles["planner"]["type"] == "api", str(d["roles"]))
    check("[B] 角色指向未声明驱动时 available=None 且说明 fail-closed",
          roles["assembler"]["available"] is None
          and "fail-closed" in roles["assembler"]["why"],
          str(roles["assembler"]))
    rt = d["route"]
    check("[B] 路由预览：默认不可用 → 沿 fallback 链落到 remote-http",
          rt and rt["agent"] == "remote-http"
          and rt["tried"] == ["backup-claude", "ghost", "remote-http"]
          and rt["source"] == "fallback", str(rt))
    check("[B] summary 计数与列表一致",
          d["summary"]["total"] == 6 and d["summary"]["configured"] == 6
          and d["summary"]["available"] ==
          sum(1 for a in d["agents"] if a["available"]),
          str(d["summary"]))
    mcp = {m["name"]: m for m in d["mcp_servers"]}
    check("[B] MCP：http/stdio/未知三种传输识别，target 只给 url 或 command",
          mcp["docs"]["transport"] == "http"
          and mcp["docs"]["target"] == "http://127.0.0.1:7777/mcp"
          and mcp["docs"]["enabled"] is True
          and mcp["local-fs"]["transport"] == "stdio"
          and mcp["local-fs"]["target"] == "npx"
          and mcp["weird"]["transport"] == "unknown"
          and mcp["weird"]["target"] == "", str(mcp))
    blob = json.dumps(d, ensure_ascii=False)
    check("[B] 密钥面绝不回显（headers/env/api_key_env/URL 凭据与查询串都不出现）",
          "SUPER-SECRET" not in blob and "hidden-value" not in blob
          and "MY_SECRET_KEY" not in blob and "Authorization" not in blob
          and "pw@" not in blob and "qsecret" not in blob
          and "token=" not in blob, "leaked secret material")
    check("[B] 端点脱敏后只留 scheme://host:port/path",
          names["api-secret"].get("endpoint") == "http://127.0.0.1:9998/v1",
          str(names["api-secret"].get("endpoint")))
    check("[B] http/api 驱动无 command（前端按 kind 改显端点）",
          names["remote-http"]["command"] == ""
          and names["api-secret"]["command"] == ""
          and names["api-secret"]["endpoint"] == "http://127.0.0.1:9998/v1",
          str(names["api-secret"]))
    check("[B] 未探测时不带 probe 字段",
          all("probe" not in a for a in d["agents"]), str(d["agents"]))

    # ── [C] 发现 + probe ────────────────────────────────────────
    print("[C] PATH 发现 + probe")
    _shim("claude", 'echo "9.9.9 (Claude Code)"')
    _shim("codex", 'echo "codex 1.2.3"; exit 0')
    _shim("custom-cli", 'echo "custom 0.1"')
    (root / "config" / "agents.d").mkdir(exist_ok=True)
    (root / "config" / "agents.d" / "custom-cli.json").write_text(
        json.dumps({"commands": ["custom-cli"],
                    "argv_template": ["custom-cli", "{prompt}"],
                    "resume": True, "session_id_regex": "sess-[0-9]+"}),
        encoding="utf-8")
    env_path = dict(ENV_BASE, PATH=str(shim_bin) + os.pathsep + str(empty_bin))
    with patch.dict(os.environ, env_path, clear=False):
        d0 = C.agents_overview()
        d1 = C.agents_overview(probe=True)
    by0 = {a["name"]: a for a in d0["agents"]}
    check("[C] 发现的 cli 进注册表：claude/codex/custom-cli 可用",
          all(n in by0 and by0[n]["available"] is True
              for n in ("claude", "codex", "custom-cli"))
          and by0["claude"]["configured"] is False
          and by0["claude"]["kind"] == "cli", str(sorted(by0)))
    check("[C] 内置清单条目 template_source=builtin-unverified",
          by0["claude"]["template_source"] == "builtin-unverified",
          str(by0["claude"]))
    check("[C] agents.d 用户 manifest：template_source=user-manifest 且字段带入",
          by0["custom-cli"]["template_source"] == "user-manifest"
          and by0["custom-cli"]["resume"] is True
          and by0["custom-cli"]["session_id_regex"] is True
          and by0["custom-cli"]["argv_template"] == ["custom-cli", "{prompt}"],
          str(by0["custom-cli"]))
    check("[C] probe=False 不探测：probed 标记为 False",
          d0["config"]["probed"] is False
          and all("probe" not in a for a in d0["agents"]),
          str(d0["config"]))
    by1 = {a["name"]: a for a in d1["agents"]}
    p = by1.get("claude", {}).get("probe") or {}
    check("[C] probe=True：config.probed=True 且 claude 拿到版本",
          d1["config"]["probed"] is True and p.get("ok") is True
          and "9.9.9" in p.get("version", ""), str(p))
    check("[C] probe 口径写死 binary+version only（不冒充登录态）",
          p.get("proves") == "binary+version only", str(p))
    check("[C] probe 不改可用性结论（失败只影响 probe.ok）",
          {n: a["available"] for n, a in by0.items()}
          == {n: a["available"] for n, a in by1.items()}, "availability drift")
    # 默认 driver 也跑一次，覆盖配置驱动与发现并存
    _agents_json({"default": "claude", "fallbacks": ["codex"],
                  "roles": {"executor": {"driver": "claude"}},
                  "drivers": {"claude": {"type": "cli"}}})
    with patch.dict(os.environ, env_path, clear=False):
        d2 = C.agents_overview(probe=True)
    check("[C] 配置覆盖发现：claude configured=True 且可用、路由命中默认",
          d2["ok"] and d2["default_state"]["available"] is True
          and d2["route"]["agent"] == "claude"
          and d2["roles"][0]["available"] is True
          and any(a["name"] == "claude" and a["configured"] for a in d2["agents"]),
          str(d2["route"]))
    check("[C] 默认执行者可用时不被回退链抢走（fallbacks 含 codex 仍命中默认）",
          d2["route"]["agent"] == "claude"
          and d2["route"]["source"] == "default"
          and d2["route"]["tried"] == ["claude"], str(d2["route"]))
    check("[C] 配置覆盖后不重复列出同名 agent",
          len({a["name"] for a in d2["agents"]}) == len(d2["agents"]),
          str([a["name"] for a in d2["agents"]]))
    cl2 = next(a for a in d2["agents"] if a["name"] == "claude")
    cp2 = cl2.get("probe") or {}
    check("[C] 配置声明的可用 CLI 在 probe=True 时也探测版本（口径同 discovered）",
          cp2.get("ok") is True and "9.9.9" in cp2.get("version", "")
          and cp2.get("proves") == "binary+version only", str(cp2))
    check("[C] probe=True 不下结论证明登录态（version 文本不冒充可用性）",
          all(a.get("probe", {}).get("proves") == "binary+version only"
              for a in d2["agents"] if a.get("probe")), str(d2["agents"]))

    # ── [D] 坏配置 ──────────────────────────────────────────────
    print("[D] 坏配置 / 未来版本 / 坏 manifest")
    (root / "config" / "agents.json").write_text("{not json", encoding="utf-8")
    d = _call()
    check("[D] 坏 JSON：存在但解析失败被点名，ok=False",
          d["ok"] is False and d["config"]["exists"] is True
          and any("解析失败" in e for e in d["errors"]), str(d["errors"]))
    (root / "config" / "agents.json").write_text("[1,2,3]", encoding="utf-8")
    d = _call()
    check("[D] 非对象 JSON：明说必须是对象，ok=False 不抛异常",
          d["ok"] is False
          and any("必须是 JSON 对象" in e for e in d["errors"]),
          str(d["errors"]))
    (root / "config" / "agents.json").write_text(
        json.dumps({"schema_version": True, "default": "x"}),
        encoding="utf-8")
    d = _call()
    check("[D] schema_version 为布尔/非法：errors 点名且 schema_version=None",
          d["ok"] is False and d["config"]["schema_version"] is None
          and any("schema_version" in e for e in d["errors"]),
          str(d["errors"]))
    _agents_json({"schema_version": 99, "default": "remote",
                  "roles": {}, "drivers": {"remote": {"type": "http",
                                                      "endpoint": "http://x"}}})
    d = _call()
    check("[D] 未来 schema_version=99：拒绝按旧语义猜，仍展示可读字段",
          d["ok"] is False and d["config"]["schema_version"] == 99
          and any("schema_version=99" in e for e in d["errors"])
          and any(a["name"] == "remote" for a in d["agents"]),
          str(d["errors"]))
    _agents_json({"default": "cli", "roles": "not-a-dict",
                  "drivers": {"remote": {"type": "http",
                                         "endpoint": "http://x"}}})
    d = _call()
    check("[D] roles 非对象不炸：按空角色表展示",
          d["ok"] is True and d["roles"] == []
          and any(a["name"] == "remote" for a in d["agents"]),
          str(d["errors"]))
    (root / "config" / "agents.d" / "broken.json").write_text(
        "{oops", encoding="utf-8")
    _agents_json({"default": "cli", "roles": {}, "drivers": {}})
    d = _call()
    check("[D] agents.d 坏 manifest：errors 点名且 known_manifests 置空",
          d["ok"] is False and d["known_manifests"] == []
          and any("已知 CLI 清单读取失败" in e for e in d["errors"]),
          str(d["errors"]))
    (root / "config" / "agents.d" / "broken.json").unlink()
    (root / "config" / "agents.d" / "custom-cli.json").unlink()
    d = _call()
    check("[D] 清掉坏 manifest 后恢复 ok",
          d["ok"] is True and d["errors"] == []
          and "claude" in d["known_manifests"], str(d["errors"]))

    # ── [E] 引擎 command 模式 ───────────────────────────────────
    print("[E] 执行引擎配置")
    (root / "config" / "runtime.json").write_text(json.dumps({
        "engine": "command",
        "argv_template": ["my-runner", "--prompt", "{prompt}"],
    }), encoding="utf-8")
    d = _call()
    eg = d["engine"]
    check("[E] engine=command：显示 argv 模板并标可用",
          eg["engine"] == "command"
          and eg["argv_template"] == ["my-runner", "--prompt", "{prompt}"]
          and eg["argv_template_ok"] is True and eg["bin_exists"] is None,
          str(eg))
    (root / "config" / "runtime.json").write_text(json.dumps({
        "engine": "command", "argv_template": "not-a-list"}),
        encoding="utf-8")
    d = _call()
    check("[E] engine=command 但模板非法：argv_template_ok=False（不假装可用）",
          d["engine"]["argv_template"] == []
          and d["engine"]["argv_template_ok"] is False, str(d["engine"]))
    _claude_bin = shim_bin / ("claude.cmd" if os.name == "nt" else "claude")
    (root / "config" / "runtime.json").write_text(
        json.dumps({"engine": "hermes", "bin": str(_claude_bin)}),
        encoding="utf-8")
    d = _call()
    check("[E] 配置 bin 指向存在的文件时 bin_exists=True",
          d["engine"]["engine"] == "hermes"
          and d["engine"]["bin"] == str(_claude_bin)
          and d["engine"]["bin_exists"] is True, str(d["engine"]))
    (root / "config" / "runtime.json").unlink()

    # ── [F] runtime() / _device() ───────────────────────────────
    print("[F] runtime() quad_budget 与 _device() 平台字段")
    with patch.dict(os.environ, ENV_BASE, clear=False):
        rt = C.runtime()
        dev = C._device()
    qb = rt.get("quad_budget")
    want_qb = ("wave_concurrency", "max_total_units", "max_depth",
               "dynamic_budget", "topic_max_calls", "topic_max_tokens",
               "max_repair", "max_supplement", "contract_revision_cap",
               "max_rework", "max_replan", "max_handoffs",
               "max_concurrent", "auto_retry_max")
    check("[F] runtime() 带 quad_budget 且键齐全（读自 limits.json）",
          isinstance(qb, dict) and "error" not in qb
          and all(k in qb for k in want_qb),
          str(qb)[:300])
    check("[F] _device() 带 platform/machine 且值非空",
          isinstance(dev.get("platform"), str) and bool(dev["platform"])
          and isinstance(dev.get("machine"), str) and bool(dev["machine"]),
          str({k: dev.get(k) for k in ("platform", "machine")}))
    check("[F] quad_budget 读不到的数值写 null 不写 0",
          all(v is not None for v in qb.values()) if isinstance(qb, dict) and qb
          else False, str(qb))
    # ── [G] 角色名册 / 后端目录 / 默认后端 / 上手判定 / 机制 / 画像 ──
    print("[G] 角色名册、后端类型目录与可运行判定")
    _agents_json({"default": "cli", "roles": {}, "drivers": {}})
    d = _call()
    rb = {r["role"]: r for r in d["rolebook"]}
    check("[G] 名册含 6 个内建角色，可派/控制面/治理如实区分",
          set(rb) >= {"explorer", "planner", "executor", "assembler",
                      "checker", "manager"}
          and all(rb[k]["runnable"] is True
                  for k in ("explorer", "planner", "executor", "assembler"))
          and rb["checker"]["runnable"] is False
          and rb["manager"]["runnable"] is False
          and all(rb[k]["builtin"] is True and rb[k]["desc"]
                  for k in ("explorer", "checker", "manager")),
          str({k: v["runnable"] for k, v in rb.items()}))
    check("[G] 无 roles/ 目录时提示词如实标缺失，不编行数与任务类型",
          all(r["prompt_exists"] is False and r["prompt_lines"] is None
              and r["task_type"] == "" for r in d["rolebook"]),
          str(d["rolebook"][:1]))
    (root / "roles").mkdir(exist_ok=True)
    (root / "roles" / "executor.md").write_text(
        "# 执行者\n\n模型任务类型：**code**\n", encoding="utf-8")
    (root / "roles" / "checker.md").write_text(
        "# 检查者\n\n无任务类型行\n", encoding="utf-8")
    d = _call()
    rbm = {r["role"]: r for r in d["rolebook"]}
    check("[G] roles/<role>.md 解析行数与任务类型；未写则留空",
          rbm["executor"]["prompt_exists"] is True
          and rbm["executor"]["prompt_lines"] == 4
          and rbm["executor"]["prompt_file"] == "roles/executor.md"
          and rbm["executor"]["task_type"] == "code"
          and rbm["checker"]["prompt_exists"] is True
          and rbm["checker"]["task_type"] == "",
          str(rbm["executor"]) + str(rbm["checker"]))
    check("[G] 空配置下所有角色都不可派发并给修法（不假绿）",
          all(r["can_dispatch"] is False and bool(r["why"]) and bool(r["hint"])
              for r in d["rolebook"]), str(d["rolebook"][:1]))
    be0 = d["backend"]
    ob0 = d["onboarding"]
    check("[G] 空 PATH 默认后端判不可派发，上手判定同口径且阻塞项带修法",
          be0["ok"] is False and bool(be0["why"]) and bool(be0["hint"])
          and ob0["ready"] is False and bool(ob0["verdict"])
          and [c["id"] for c in ob0["checks"]] == ["python", "backend", "data_dir"]
          and next(c for c in ob0["checks"] if c["id"] == "backend")["status"] == "blocked"
          and bool((ob0.get("next_step") or {}).get("cmd")),
          str(be0) + str(ob0)[:200])

    _agents_json({
        "default": "local-codex",
        "roles": {
            "executor": {"driver": "local-codex"},
            "checker": {"driver": "remote-http"},
            "planner": {"driver": "api-secret"},
            "assembler": {"driver": "no-such-driver"},
        },
        "drivers": {
            "local-codex": {"type": "cli", "command": "/nonexistent/codex"},
            "remote-http": {"type": "http", "endpoint": "http://127.0.0.1:9999/agent"},
            "api-secret": {"type": "api", "endpoint": "http://127.0.0.1:9998/v1"},
            "box-mail": {"type": "mailbox", "root": "~/mailbox"},
            "shell-in-box": {"type": "shell", "agent": "remote-http"},
            "my-orca": {"type": "orca", "command": "orca-not-installed-xyz"},
            "my-script": {"type": "scripted", "script": ["ok"]},
            "bad-script": {"type": "scripted"},
            "my-oa": {"type": "openai_agents", "model": "m"},
            "weird-kind": {"type": "weird"},
        },
    })
    d = _call()
    rbm = {r["role"]: r for r in d["rolebook"]}
    check("[G] 名册带声明路由与生效后端：http/api 角色可派发、缺二进制的 cli 不可派发",
          rbm["executor"]["declared"] is True
          and rbm["executor"]["declared_driver"] == "local-codex"
          and rbm["executor"]["effective_agent"] == "local-codex"
          and rbm["executor"]["can_dispatch"] is False
          and rbm["checker"]["effective_agent"] == "remote-http"
          and rbm["checker"]["effective_type"] == "http"
          and rbm["checker"]["can_dispatch"] is True
          and rbm["checker"]["backend"] == "http"
          and rbm["planner"]["effective_type"] == "api"
          and rbm["planner"]["can_dispatch"] is True
          and rbm["explorer"]["declared"] is False
          and rbm["explorer"]["effective_agent"] == "local-codex"
          and rbm["explorer"]["can_dispatch"] is False,
          str({k: (v["declared"], v["effective_agent"], v["can_dispatch"])
               for k, v in rbm.items()}))
    check("[G] 声明了不存在的驱动：不能派发并在 why 里点名",
          rbm["assembler"]["declared"] is True
          and rbm["assembler"]["can_dispatch"] is False
          and "no-such-driver" in rbm["assembler"]["why"]
          and bool(rbm["assembler"]["hint"]), str(rbm["assembler"]))

    kinds = {k["kind"]: k for k in d["kinds"]}
    check("[G] 后端类型目录齐 8 种且标注别名、用途与已声明驱动",
          set(kinds) >= {"cli", "http", "api", "mailbox", "orca", "scripted",
                         "openai_agents", "shell"}
          and kinds["cli"]["aliases"] == ["hermes", "command"]
          and kinds["openai_agents"]["aliases"] == ["agents_sdk"]
          and kinds["orca"]["used_by"] == ["my-orca"]
          and kinds["scripted"]["used_by"] == ["bad-script", "my-script"]
          and kinds["http"]["used_by"] == ["remote-http"]
          and kinds["api"]["used_by"] == ["api-secret"]
          and kinds["mailbox"]["used_by"] == ["box-mail"]
          and kinds["shell"]["used_by"] == ["shell-in-box"]
          and kinds["openai_agents"]["used_by"] == ["my-oa"]
          and all(k.get("label") and k.get("desc") and k.get("needs")
                  and k.get("label_en") and k.get("desc_en") and k.get("needs_en")
                  for k in d["kinds"]),
          str({k: v.get("used_by") for k, v in kinds.items()}))
    check("[G] 配置里的未知类型单独列出并标 unknown（不悄悄消失）",
          kinds.get("weird", {}).get("unknown") is True
          and kinds["weird"]["used_by"] == ["weird-kind"]
          and kinds["weird"].get("label_en"),
          str(kinds.get("weird")))
    check("[G] 目录里每个 kind 都被 DRIVERS.build_named 接受（目录 == 代码支持）",
          kinds_match_code(), "catalog drifted from build_named")
    reg = {a["name"]: a for a in d["agents"]}
    check("[G] 注册表按真实前置条件判 orca/scripted/openai_agents（不再说未知驱动类型）",
          reg["my-orca"]["available"] is False
          and "Orca CLI 不在 PATH" in reg["my-orca"]["why"]
          and reg["my-script"]["available"] is True
          and reg["bad-script"]["available"] is False
          and "script" in reg["bad-script"]["why"]
          and all("未知驱动类型" not in reg[n]["why"]
                  for n in ("my-orca", "my-script", "bad-script", "my-oa"))
          and reg["weird-kind"]["available"] is False
          and "未知驱动类型" in reg["weird-kind"]["why"],
          str({n: (reg[n]["available"], reg[n]["why"])
               for n in ("my-orca", "my-script", "bad-script", "my-oa", "weird-kind")}))
    check("[G] 系统机制单列：handoff / scribe 不算可派 agent",
          {m["role"] for m in d["mechanisms"]} == {"handoff", "scribe"}
          and all(m["desc"] for m in d["mechanisms"]), str(d["mechanisms"]))
    check("[G] 24h 调用画像随视图返回（读不到也不抛）",
          isinstance(d["usage"], dict)
          and isinstance(d["usage"].get("hermes"), list)
          and "hermes_ok" in d["usage"] and "gateway_ok" in d["usage"]
          and all(r0["role"] not in ("handoff", "scribe") for r0 in d["rolebook"]),
          str(d["usage"])[:200])

    with patch.dict(os.environ, env_path, clear=False):
        _agents_json({"default": "claude", "roles": {},
                      "drivers": {"claude": {"type": "cli"}}})
        d2 = C.agents_overview()
    check("[G] 后端可执行时：角色全部可派发、上手 ready 并给示例任务命令",
          d2["backend"]["ok"] is True
          and "CLI agent 可执行" in d2["backend"]["why"]
          and d2["onboarding"]["ready"] is True
          and all(r["can_dispatch"] is True for r in d2["rolebook"])
          and "scripts/flow.py submit" in (
              (d2["onboarding"].get("next_step") or {}).get("cmd") or ""),
          str(d2["backend"]) + str(d2["onboarding"].get("verdict")))
    check("[G] 注册表认可 orca 可执行（which 命中时 available=True）",
          REGISTRY.merge_configured(
              [], {"o": {"type": "orca", "command": "orca-x"}},
              which=lambda c: "/bin/orca-x")[0]["available"] is True,
          "orca availability")

finally:
    shutil.rmtree(BASE, ignore_errors=True)


print("\n" + "=" * 60)
print(f"通过 {_ok} / 失败 {len(_bad)}")
if _bad:
    print("失败项：" + "、".join(_bad))
    sys.exit(1)
print("全部通过")
