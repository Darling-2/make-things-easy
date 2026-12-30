"""Agent 注册表：任意设备、任意 agent 的发现、探测与每 Unit 路由。

设计目标（不锁死）：
- 本机装了什么 agent 就用什么：CLI agent 按 manifest 清单
  （``agents/manifests.py``，内置 + ``config/agents.d/`` 用户文件）
  在 PATH 上发现，不假设厂商、不假设设备、不假设操作系统；
- 每个 Unit 可指定 agent（spec.agent），优先级：Unit > 角色 > 默认；
  指定者不可用时按显式 fallback 链降级并记录，绝不静默换人；
- 能力分两层且不混：manifest 声明的能力（provenance 标注来源）与
  探测结果（``probe``：二进制在不在、版本读不读得到）。探测只证明
  "装了且能报版本"，不证明 flag 语义或登录态——报告如实分开；
- 描述符 schema 带版本、未知字段容忍：厂商升级加字段不破旧系统；
- 模型供应与 agent 解耦：供应走外部聚合网关（magpie/LiteLLM/任意
  OpenAI 兼容端点），本系统只认协议，不认厂商。

本模块是控制面的一部分：``shell.resolve`` 经 :func:`route` 做每
Unit 选人，``apps/discovery`` 经 :func:`build_registry` 出能力
矩阵。注册表不再只是展示层。
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

from agent_stack.agents import manifests as MANIFESTS

DESCRIPTOR_SCHEMA = "agent_descriptor_v2"

# 兼容旧引用：已知 CLI 清单的事实源已迁到 manifests.BUILTIN，
# 这里只做投影，避免两份清单分叉。
KNOWN_CLI_AGENTS: dict[str, dict] = {
    name: {"commands": list(m.get("commands") or [name]),
           "capabilities": list(m.get("capabilities") or [])}
    for name, m in MANIFESTS.BUILTIN.items()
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


def probe_cli(command: str, *, version_cmd=None, timeout: float = 2.0,
              runner=None) -> dict:
    """有界探测一个 CLI 二进制：版本读不读得到。

    只证明"装了且能报版本"；flag 语义、登录态、模型供给都不在
    探测结论里（``proves`` 字段写死口径，防报告夸大）。
    """
    argv = list(version_cmd or [command, "--version"])
    run = runner or subprocess.run
    try:
        proc = run(argv, capture_output=True, text=True,
                   timeout=timeout)
        out = (getattr(proc, "stdout", "") or
               getattr(proc, "stderr", "") or "").strip()
        first = out.splitlines()[0][:120] if out else ""
        return {"ok": getattr(proc, "returncode", 1) == 0,
                "version": first, "error": "",
                "proves": "binary+version only"}
    except Exception as exc:  # noqa: swallow（探测失败是结果不是异常）
        return {"ok": False, "version": "",
                "error": f"{type(exc).__name__}: {exc}",
                "proves": "binary+version only"}


# Alma 式发现：GUI/服务进程的 PATH 常缺用户 shell 的安装目录
# （nvm/asdf/mise/volta/homebrew/npm-global），只查进程 PATH 会把
# 已装 agent 误判未装。补查常见安装目录；不跑 login shell
# （执行 rc 文件的副作用与秘密面不值得），找不到仍如实 not_installed。
_AUGMENT_DIRS = (
    "~/.local/bin", "~/.npm-global/bin", "~/.volta/bin",
    "~/.local/share/mise/shims", "~/.asdf/shims",
    "/opt/homebrew/bin", "/usr/local/bin",
)


def augmented_which(cmd: str, *, home: str | None = None,
                    environ: dict | None = None) -> str | None:
    """PATH 优先，其次常见 agent 安装目录（含 Windows PATHEXT）。"""
    found = shutil.which(cmd)
    if found:
        return found
    if "/" in cmd or "\\" in cmd:
        return cmd if os.access(cmd, os.X_OK) else None
    env = os.environ if environ is None else environ
    exts = [""]
    if sys.platform == "win32":
        exts += [e for e in env.get("PATHEXT", ".EXE;.CMD;.BAT")
                 .split(";") if e]
    for raw in _AUGMENT_DIRS:
        if home and raw.startswith("~"):
            # Path 拼接会按当前平台归一化分隔符；不能只做字符串 replace，
            # 否则 Windows 下注入的 HOME 与后续 "/" 会混成
            # C:\...\.local/bin 形式（os.path.join 也不会规范化它）。
            base = Path(home) / raw[1:].lstrip("/\\")
        else:
            base = Path(raw).expanduser()
        for ext in exts:
            cand = base / f"{cmd}{ext}"
            if cand.is_file() and os.access(cand, os.X_OK):
                return str(cand)
    return None


def discover(which=None, *, probe: bool = False,
             root=None) -> list[dict]:
    """发现本机已安装的 CLI agent。which 可注入以便测试。

    ``probe=True`` 时逐个跑 ``--version``（有界 2s），结果进描述符
    ``probe`` 字段；默认不探（发现是热路径，不起子进程）。
    """
    which = which or augmented_which
    found = []
    for name in MANIFESTS.known_names(root):
        m = MANIFESTS.manifest_for(name, root=root) or {}
        for cmd in m.get("commands") or [name]:
            path = which(cmd)
            if path:
                protocols = ["cli"]
                acp_cmd = str(m.get("acp_command") or "")
                if acp_cmd and which(acp_cmd):
                    protocols.append("acp")
                d = descriptor(
                    name, command=path, available=True,
                    capabilities=m.get("capabilities") or [],
                    protocols=protocols,
                    discovery_state="installed",
                    family=str(m.get("family") or ""),
                    native=bool(m.get("native")),
                    template_source=str(m.get("template_source") or ""),
                    manifest=m)
                if probe:
                    d["probe"] = probe_cli(path)
                found.append(d)
                break
    return found


def _cli_available(opts: dict, which) -> tuple[bool, str]:
    cmd = str(opts.get("command") or "")
    if cmd:
        return bool(which(cmd)), "" if which(cmd) else f"二进制不在 PATH：{cmd}"
    return True, "未声明 command：按名字/manifest 解析"


def _orca_available(opts: dict, which) -> tuple[bool, str]:
    try:
        from agent_stack.agents.drivers.orca import resolve_command
        argv = resolve_command(opts)
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（解析失败=不可用并点名）
        return False, f"orca 命令解析失败：{type(exc).__name__}: {exc}"
    exe = str(argv[0] if argv else "")
    if not exe:
        return False, "orca 驱动没有可执行命令"
    if "/" in exe:
        import os
        from pathlib import Path
        ok = os.access(Path(exe).expanduser(), os.X_OK)
    else:
        ok = bool(which(exe))
    return ok, "" if ok else (
        f"Orca CLI 不在 PATH：{exe}（装 Orca，或设 opts.command / ORCA_CLI_COMMAND）")


def _scripted_available(opts: dict) -> tuple[bool, str]:
    script = opts.get("script")
    if isinstance(script, list) and script:
        return True, "确定性脚本驱动（不调模型，按 script 逐轮回复）"
    sf = str(opts.get("script_file") or "").strip()
    if sf:
        from pathlib import Path
        p = Path(sf).expanduser()
        if p.is_file():
            return True, "确定性脚本驱动（script_file 可读）"
        return False, f"script_file 读不到：{p}"
    return False, "scripted 驱动缺 script / script_file"


def _acp_available(name: str, opts: dict, which) -> tuple[bool, str]:
    """ACP 可用性：启动 argv 的可执行文件在不在（不证明登录态）。"""
    try:
        from agent_stack.agents.drivers.acp import resolve_argv
        argv = resolve_argv(name, opts)
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（解析失败=不可用并点名）
        return False, f"acp 命令解析失败：{exc}"
    exe = str(argv[0] if argv else "")
    if not exe:
        return False, "acp 驱动没有可执行命令"
    if "/" in exe:
        import os
        from pathlib import Path
        ok = os.access(Path(exe).expanduser(), os.X_OK)
    else:
        ok = bool(which(exe))
    return ok, "" if ok else f"ACP agent 命令不在 PATH：{exe}（装 adapter 或设 command）"


def _configured_available(kind: str, opts: dict, which,
                          name: str = "") -> tuple[bool, str]:
    """配置驱动的可用性廉价判定：声明了不等于可用。

    cli 看二进制在不在；api/http 看 endpoint；mailbox 看 root。
    判不了的（外部 worker 是否在监听）标 unverified 不假装。
    """
    if kind in ("cli", "hermes", "command"):
        return _cli_available(opts, which)
    if kind in ("api", "http"):
        ep = str(opts.get("endpoint") or "")
        return bool(ep), "" if ep else "未配置 endpoint"
    if kind == "mailbox":
        return bool(opts.get("root")), "外部 worker 是否在监听未验证"
    if kind == "orca":
        return _orca_available(opts, which)
    if kind == "acp":
        return _acp_available(name, opts, which)
    if kind == "scripted":
        return _scripted_available(opts)
    if kind in ("openai_agents", "agents_sdk"):
        import importlib.util
        if importlib.util.find_spec("agents") is None:
            return False, "未安装可选依赖 openai-agents（pip install openai-agents）"
        return True, "OpenAI Agents SDK 可 import（未探活）"
    if kind == "shell":
        return True, "壳：可用性由壳内 agent/api 决定"
    return False, f"未知驱动类型：{kind}"


def merge_configured(discovered: list[dict], drivers_cfg: dict,
                     *, which=None) -> list[dict]:
    """把 config/agents.json 声明的驱动并入注册表（配置优先于发现）。

    配置驱动不再无条件 ``available=True``：endpoint 没配、二进制
    不在 PATH 的条目如实标不可用并给原因，路由据此走 fallback。
    """
    which = which or augmented_which
    by_name = {d["name"]: d for d in discovered}
    for name, raw in (drivers_cfg or {}).items():
        opts = raw if isinstance(raw, dict) else {"type": raw}
        kind = str(opts.get("type") or "cli").lower()
        available, why = _configured_available(
            kind, opts, which, name=str(name))
        prev = by_name.get(str(name)) or {}
        manifest = None
        if kind in ("cli", "hermes", "command", "acp"):
            try:
                mopts = dict(opts)
                if isinstance(mopts.get("command"), list):
                    mopts.pop("command")  # ACP argv 数组不是 manifest 命令名
                manifest = MANIFESTS.manifest_for(str(name), mopts)
            except MANIFESTS.ManifestError as exc:
                available, why = False, str(exc)
        cmd = opts.get("command")
        cmd_text = " ".join(cmd) if isinstance(cmd, list) else str(
            cmd or prev.get("command") or "")
        by_name[str(name)] = descriptor(
            str(name), kind=kind, available=available,
            command=cmd_text,
            capabilities=opts.get("capabilities")
            or prev.get("capabilities") or [],
            protocols=[kind], configured=True,
            discovery_state=("installed" if available
                             else "not_installed"),
            family=str(opts.get("family") or prev.get("family") or ""),
            unavailable_why=why,
            manifest=manifest or prev.get("manifest"))
    return sorted(by_name.values(), key=lambda d: d["name"])


def build_registry(drivers_cfg: dict | None = None, *,
                   which=None, probe: bool = False,
                   root=None) -> list[dict]:
    """发现 + 配置合并的完整注册表（控制面与报告共用一份）。"""
    which = which or augmented_which
    return merge_configured(
        discover(which=which, probe=probe, root=root),
        drivers_cfg or {}, which=which)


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
        # 注册表为空（调用方没做发现）时不阻断：默认 cli 路径保持
        # 历史行为。注册表非空但无一可用 ≠ 未发现：照常走链，
        # 否则未知 agent 会被当成可用直接放行（Ubuntu CI 实测）。
        if not registry or name in available or source == "default":
            return {"agent": name, "source": source,
                    "degraded": bool(unit_agent) and name != str(unit_agent),
                    "tried": tried}
    return {"agent": str(default_agent or "cli"), "source": "default",
            "degraded": bool(unit_agent), "tried": tried}


__all__ = ["DESCRIPTOR_SCHEMA", "KNOWN_CLI_AGENTS", "build_registry",
           "descriptor", "discover", "merge_configured", "probe_cli",
           "route"]
