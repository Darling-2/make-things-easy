"""Agent 注册表：任意设备、任意 agent 的发现与每 Unit 路由。

设计目标（不锁死）：
- 本机装了什么 agent 就用什么：claude/codex/hermes/gemini/opencode/aider…
  按 PATH 发现，不假设厂商、不假设设备、不假设操作系统。
- 每个 Unit 可指定 agent（spec.agent），优先级：Unit > 角色 > 默认；
  指定者不可用时按显式 fallback 链降级并记录，绝不静默换人。
- 描述符 schema 带版本、未知字段容忍：厂商升级加字段不破旧系统，
  新 agent 只要能被描述（cli/http/mailbox/api 四类）就能接入。
- 模型供应与 agent 解耦：供应走外部聚合网关（magpie/LiteLLM/任意
  OpenAI 兼容端点），本系统只认协议，不认厂商。
"""
from __future__ import annotations

import shutil

DESCRIPTOR_SCHEMA = "agent_descriptor_v1"

# 已知 CLI agent 的发现表：名字 → (可执行名候选, 能力)。
# 新 agent 不必改代码：在 config/agents.json 里声明 drivers 即可；
# 此表只是零配置发现的便利层。
KNOWN_CLI_AGENTS: dict[str, dict] = {
    "claude": {"commands": ["claude"], "capabilities": ["code", "write", "search", "tools"]},
    "codex": {"commands": ["codex"], "capabilities": ["code", "write", "search", "tools"]},
    "hermes": {"commands": ["hermes"], "capabilities": ["code", "write", "search", "tools"]},
    "gemini": {"commands": ["gemini"], "capabilities": ["code", "write", "search", "tools"]},
    "opencode": {"commands": ["opencode"], "capabilities": ["code", "write", "tools"]},
    "aider": {"commands": ["aider"], "capabilities": ["code", "write"]},
    "goose": {"commands": ["goose"], "capabilities": ["code", "write", "tools"]},
    "crush": {"commands": ["crush"], "capabilities": ["code", "write", "tools"]},
    "qwen": {"commands": ["qwen"], "capabilities": ["code", "write", "tools"]},
    "kimi": {"commands": ["kimi"], "capabilities": ["code", "write", "tools"]},
}


def descriptor(name: str, *, kind: str = "cli", command: str = "",
               available: bool = False, capabilities=(),
               protocols=(), **extra) -> dict:
    """构造描述符；extra 未知字段原样保留（前向兼容）。"""
    d = {"schema": DESCRIPTOR_SCHEMA, "name": str(name), "kind": str(kind),
         "command": str(command), "available": bool(available),
         "capabilities": [str(c) for c in capabilities],
         "protocols": [str(p) for p in protocols]}
    d.update(extra)
    return d


def discover(which=shutil.which) -> list[dict]:
    """发现本机已安装的 CLI agent。which 可注入以便测试。"""
    found = []
    for name, info in KNOWN_CLI_AGENTS.items():
        for cmd in info["commands"]:
            path = which(cmd)
            if path:
                found.append(descriptor(
                    name, command=path, available=True,
                    capabilities=info["capabilities"],
                    protocols=["cli"]))
                break
    return found


def merge_configured(discovered: list[dict], drivers_cfg: dict) -> list[dict]:
    """把 config/agents.json 声明的驱动并入注册表（配置优先于发现）。"""
    by_name = {d["name"]: d for d in discovered}
    for name, raw in (drivers_cfg or {}).items():
        opts = raw if isinstance(raw, dict) else {"type": raw}
        kind = str(opts.get("type") or "cli").lower()
        by_name[str(name)] = descriptor(
            str(name), kind=kind, available=True,
            capabilities=opts.get("capabilities") or [],
            protocols=[kind], configured=True)
    return sorted(by_name.values(), key=lambda d: d["name"])


def route(*, unit_agent: str = "", role_agent: str = "",
          default_agent: str = "cli", registry: list[dict] | None = None,
          fallbacks: list[str] | None = None) -> dict:
    """每 Unit 路由：Unit 指定 > 角色 > 默认；不可用走显式 fallback 链。

    返回 {agent, source, degraded, tried}；degraded=True 表示发生了降级，
    调用方必须把这一事实写进转录/事件，不许静默换人。
    """
    available = {d["name"] for d in (registry or []) if d.get("available")}
    chain: list[tuple[str, str]] = []
    if unit_agent:
        chain.append((str(unit_agent), "unit"))
    if role_agent:
        chain.append((str(role_agent), "role"))
    for fb in fallbacks or []:
        chain.append((str(fb), "fallback"))
    chain.append((str(default_agent or "cli"), "default"))
    tried: list[str] = []
    for name, source in chain:
        tried.append(name)
        # 注册表为空（未发现）时不阻断：默认 cli 路径保持历史行为。
        if not available or name in available or source == "default":
            return {"agent": name, "source": source,
                    "degraded": bool(unit_agent) and name != str(unit_agent),
                    "tried": tried}
    return {"agent": str(default_agent or "cli"), "source": "default",
            "degraded": bool(unit_agent), "tried": tried}
