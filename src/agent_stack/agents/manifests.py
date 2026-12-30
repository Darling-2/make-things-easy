"""CLI agent manifest —— 本机 CLI agent 的声明式启动描述（数据，不是代码）。

为什么存在
----------
此前 ``type: cli`` 驱动条目没有任何启动信息：声明了 claude 与 codex
两个驱动，``shell.resolve`` 对两者返回逐字段相同的决定，会话层随即走
全局唯一的 Hermes/argv 模板——per-Unit CLI 混用是假象，转录里却记着
各自的 agent 名（违反系统"降级显式标注"的不变量）。

manifest 把"这个 CLI 怎么启动"变成数据：

- 内置清单随仓分发（下表），新 CLI agent 不改核心代码：在
  ``config/agents.json`` 的驱动条目里写 ``command``/``argv_template``
  即可，或在 ``config/agents.d/<name>.json`` 丢一份 manifest 文件；
- 驱动条目字段覆盖内置清单（厂商改了 flag，用户改配置不等发版）；
- 内置模板标注 ``template_source="builtin-unverified"``：非交互形态
  按各工具公开的 headless 用法写，但未经真机逐家验证——探测
  （``registry.probe_cli``）只证明二进制在、版本可读，不证明 flag
  语义；``agent-stack agents`` 报告如实标注，不伪装已实连。

argv_template 占位变量与 ``core.execution`` 同口径：
``{prompt} {prompt_file} {model} {provider} {resume} {profile} {tools}``；
``{"when": "model", "argv": [...]}`` 为条件展开。模板必须含
``{prompt}``/``{prompt_file}`` 之一，否则校验拒绝（fail-closed，
不猜提示词怎么传）。

``json_output``（可选）：该 CLI 以 `--output-format json` 吐结果信封/事件流时，
声明字段路径（点号分隔）让会话层拆包——``text`` 是正文，其余可选
``session_id`` / ``input_tokens`` / ``output_tokens`` / ``model_name`` /
``model_provider``。支持单个 JSON 对象、JSON 数组（如 codebuddy）、JSONL
事件流（如 copilot）以及前后混有日志行的输出；解析失败不吞输出（原样当文本）。
"""
from __future__ import annotations

import json
from pathlib import Path

from agent_stack.runtime.paths import stack_root as _paths_stack_root

MANIFEST_SCHEMA = "cli_agent_manifest_v1"

# 内置清单：名字 → manifest。capabilities 是声明值（provenance 标注
# 来源），不是探测结果；路由只用它做粗筛，探测结果在 registry 里
# 以 probe 字段单独记录，两者不混。
BUILTIN: dict[str, dict] = {
    "claude": {
        "commands": ["claude"],
        "argv_template": ["claude", "-p", "{prompt}",
                          {"when": "model",
                           "argv": ["--model", "{model}"]}],
        "capabilities": ["code", "write", "search", "tools"],
        "family": "claude", "resume": True,
        "acp_command": "acp-extension-claude", "acp_args": [],
    },
    "codex": {
        "commands": ["codex"],
        "argv_template": ["codex", "exec", "--skip-git-repo-check", "{prompt}",
                          {"when": "model",
                           "argv": ["-m", "{model}"]}],
        "capabilities": ["code", "write", "search", "tools"],
        "family": "gpt", "resume": True,
        "acp_command": "codex-acp", "acp_args": [],
    },
    "gemini": {
        "commands": ["gemini"],
        "argv_template": ["gemini", "-p", "{prompt}",
                          {"when": "model",
                           "argv": ["-m", "{model}"]}],
        "capabilities": ["code", "write", "search", "tools"],
        "family": "gemini", "resume": False,
        "acp_command": "gemini", "acp_args": ["--experimental-acp"],
    },
    "opencode": {
        "commands": ["opencode"],
        "argv_template": ["opencode", "run", "{prompt}",
                          {"when": "model",
                           "argv": ["-m", "{model}"]}],
        "capabilities": ["code", "write", "tools"],
        "family": "", "resume": True,
        "acp_command": "opencode", "acp_args": ["acp"],
    },
    "aider": {
        "commands": ["aider"],
        "argv_template": ["aider", "--yes-always",
                          "--message", "{prompt}",
                          {"when": "model",
                           "argv": ["--model", "{model}"]}],
        "capabilities": ["code", "write"],
        "family": "", "resume": False,
    },
    "goose": {
        "commands": ["goose"],
        "argv_template": ["goose", "run", "-t", "{prompt}"],
        "capabilities": ["code", "write", "tools"],
        "family": "", "resume": False,
        "acp_command": "goose", "acp_args": ["acp"],
    },
    "crush": {
        "commands": ["crush"],
        "argv_template": ["crush", "run", "{prompt}"],
        "capabilities": ["code", "write", "tools"],
        "family": "", "resume": False,
    },
    "qwen": {
        "commands": ["qwen"],
        "argv_template": ["qwen", "-p", "{prompt}",
                          {"when": "model",
                           "argv": ["-m", "{model}"]}],
        "capabilities": ["code", "write", "tools"],
        "family": "qwen", "resume": False,
        "acp_command": "qwen", "acp_args": ["--acp"],
    },
    "kimi": {
        "commands": ["kimi"],
        "argv_template": ["kimi", "--print", "-p", "{prompt}"],
        "capabilities": ["code", "write", "tools"],
        "family": "kimi", "resume": False,
        "acp_command": "kimi", "acp_args": ["acp"],
    },
    # MiniMax Code 的官方终端 CLI（npm 包 @minimax-ai/code，二进制 mcode）。
    # 无头形态是 `mcode exec --output-format json -- <prompt>`：stdout 是单条
    # ExecResult JSON（output/sessionId/usage/model），由 session 层按
    # `json_output` 拆出正文与会话 id（真机验证 2026-12-27 macOS + 桌面端同账号）。
    # 模板不带 --model：显式 model 是厂商/模型名，传错会被 CLI 拒绝；用其默认。
    "minimax": {
        "commands": ["mcode"],
        "argv_template": ["mcode", "exec", "--output-format", "json",
                          {"when": "resume",
                           "argv": ["--session", "{resume}"]},
                          "--", "{prompt}"],
        "capabilities": ["code", "write", "search", "tools"],
        "family": "minimax", "resume": True,
        "json_output": {
            "text": "output",
            "session_id": "sessionId",
            "input_tokens": "usage.inputTokens",
            "output_tokens": "usage.outputTokens",
            "model_name": "model.modelId",
            "model_provider": "model.providerId",
        },
    },
    # WorkBuddy / CodeBuddy 官方 CLI（二进制 codebuddy）。无头形态
    # `codebuddy -p <prompt> --output-format json -y` 在 stdout 输出 JSON
    # 数组，末尾的 `type=result` 对象带 result/session_id/usage，模型名在
    # assistant 消息的 providerData.model；`-y` 是无人值守执行工具所需
    # （真机验证 2026-12-27 macOS，2.192.0，官方账号）。
    "codebuddy": {
        "commands": ["codebuddy"],
        "argv_template": ["codebuddy", "-p", "{prompt}",
                          "--output-format", "json", "-y",
                          {"when": "resume",
                           "argv": ["--resume", "{resume}"]}],
        "capabilities": ["code", "write", "search", "tools"],
        "family": "codebuddy", "resume": True,
        # 标准 hook 的每轮注入开关：session.py 用这个 flag 传 inline JSON
        # （--settings 合并用户设置，实测 -p 模式会触发 SessionStart 等事件）。
        "hook_settings_flag": "--settings",
        "json_output": {
            "text": "result",
            "session_id": "session_id",
            "input_tokens": "usage.input_tokens",
            "output_tokens": "usage.output_tokens",
            "model_name": "providerData.model",
        },
    },
    # GitHub Copilot 官方 CLI（二进制 copilot）。`--output-format json` 是
    # JSONL 事件流（不是单条 JSON）：正文在最后一个 assistant.message 的
    # data.content（assistant.reasoning 也带 data.content，故按事件类型过滤），
    # sessionId 在 result 事件顶层，模型名在 data.model；`--allow-all` 让
    # 无人值守会话可读写/访问 URL（真机验证 2026-12-27 macOS，1.0.129，官方登录）。
    "copilot": {
        "commands": ["copilot"],
        "argv_template": ["copilot", "-p", "{prompt}",
                          "--output-format", "json", "--allow-all",
                          {"when": "resume",
                           "argv": ["--resume", "{resume}"]}],
        "capabilities": ["code", "write", "search", "tools"],
        "family": "copilot", "resume": True,
        "acp_command": "copilot", "acp_args": ["--acp", "--stdio"],
        "json_output": {
            "text": "data.content",
            "event_type": "type",
            "event_types": ["assistant.message"],
            "session_id": "sessionId",
            "model_name": "data.model",
        },
    },
    # 豆包官方 CLI（二进制 doubao）。`-p <prompt> --output-format json`
    # 只输出单条 result JSON：正文在 result.content，会话 id 在 session_id；
    # 无 token/模型字段不猜。`--permission-mode always_allow` 对应无人值守
    # 执行；`--resume` 必须放在 -p 前（真机验证 2026-12-27 macOS，2.42.1）。
    "doubao": {
        "commands": ["doubao"],
        "argv_template": ["doubao",
                          {"when": "resume",
                           "argv": ["--resume", "{resume}"]},
                          "-p", "{prompt}", "--output-format", "stream-json",
                          "--permission-mode", "always_allow"],
        "capabilities": ["code", "write", "search", "tools"],
        "family": "doubao", "resume": True,
        "json_output": {
            "text": "result.content",
            "session_id": "session_id",
        },
    },
    # Antigravity CLI（agy）：ACP 入口 `agy acp`（Alma 预设表同口径）；
    # 无头 argv 模板未真机验证，只登记 ACP 形状与身份。
    "agy": {
        "commands": ["agy"],
        "argv_template": ["agy", "-p", "{prompt}"],
        "capabilities": ["code", "write", "search", "tools"],
        "family": "gemini", "resume": True,
        "acp_command": "agy", "acp_args": ["acp"],
    },
    # hermes 是原生路径（模型层/租约/profile 语义齐全），manifest 只
    # 登记身份与能力，不给 argv_template：会话层见 native=True 走
    # 原有 Hermes 形状，行为逐字节不变。
    "hermes": {
        "commands": ["hermes"],
        "argv_template": [],
        "capabilities": ["code", "write", "search", "tools"],
        "family": "", "resume": True, "native": True,
    },
}


class ManifestError(ValueError):
    """manifest 声明非法：点名拒绝，不猜、不静默丢字段。"""


def _validate(name: str, m: dict) -> dict:
    tmpl = m.get("argv_template") or []
    if not isinstance(tmpl, list) or not all(
            isinstance(e, (str, dict)) for e in tmpl):
        raise ManifestError(
            f"agent {name!r} 的 argv_template 必须是字符串/条件对象数组")
    if tmpl and not m.get("native"):
        flat = json.dumps(tmpl)
        if "{prompt}" not in flat and "{prompt_file}" not in flat:
            raise ManifestError(
                f"agent {name!r} 的 argv_template 缺 {{prompt}} 占位符："
                "拒绝猜提示词传递方式")
    env = m.get("env") or {}
    if not isinstance(env, dict):
        raise ManifestError(f"agent {name!r} 的 env 必须是对象")
    acp_command = m.get("acp_command") or ""
    if not isinstance(acp_command, str):
        raise ManifestError(f"agent {name!r} 的 acp_command 必须是字符串")
    acp_args = m.get("acp_args") or []
    if not isinstance(acp_args, list) or not all(
            isinstance(a, str) for a in acp_args):
        raise ManifestError(f"agent {name!r} 的 acp_args 必须是字符串数组")
    return m


def _user_manifests(root: Path | None = None) -> dict[str, dict]:
    """config/agents.d/*.json 用户 manifest（文件名即 agent 名）。

    坏文件点名报错而不是静默跳过——用户写了 manifest 却不生效，
    比报错更糟。目录不存在 = 没声明，返回 {}。
    """
    base = root or _paths_stack_root()
    d = base / "config" / "agents.d"
    out: dict[str, dict] = {}
    if not d.is_dir():
        return out
    for p in sorted(d.glob("*.json")):
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except Exception as exc:
            raise ManifestError(
                f"manifest 文件 {p.name} 解析失败：{exc}") from exc
        if not isinstance(data, dict):
            raise ManifestError(f"manifest 文件 {p.name} 必须是 JSON 对象")
        out[p.stem] = data
    return out


def manifest_for(name: str, opts: dict | None = None,
                 *, root: Path | None = None) -> dict | None:
    """名字 + 驱动条目 → 合并后的 manifest；未知且无声明返回 None。

    优先级：驱动条目字段 > config/agents.d/<name>.json > 内置清单。
    条目里 ``command`` 是 ``commands[0]`` 的简写；``argv_template``
    整体替换不拼接（拼接会产生没人声明过的命令形状）。
    """
    key = str(name or "").strip().lower()
    if not key:
        return None
    merged: dict = {}
    source = ""
    if key in BUILTIN:
        merged.update(BUILTIN[key])
        source = "builtin-unverified"
    user = _user_manifests(root).get(key)
    if user:
        merged.update(user)
        source = "user-manifest"
    opts = dict(opts or {})
    declared = {k: opts[k] for k in
                ("argv_template", "env", "capabilities", "family",
                 "resume", "session_id_regex", "version_cmd", "native",
                 "json_output", "acp_command", "acp_args")
                if k in opts}
    if opts.get("command"):
        declared["commands"] = [str(opts["command"])]
    if declared:
        merged.update(declared)
        source = "configured" if source != "user-manifest" else source
        # 只覆盖 command 没覆盖模板时，模板头同步换成新命令——
        # 否则可用性查的是新二进制、实际启动的还是旧名字。
        if opts.get("command") and "argv_template" not in opts:
            tmpl = list(merged.get("argv_template") or [])
            if tmpl and isinstance(tmpl[0], str):
                tmpl[0] = str(opts["command"])
                merged["argv_template"] = tmpl
    if not merged:
        return None
    merged.setdefault("commands", [key])
    merged.setdefault("argv_template", [])
    merged.setdefault("capabilities", [])
    merged.setdefault("env", {})
    merged.setdefault("acp_command", "")
    merged.setdefault("acp_args", [])
    merged["name"] = key
    merged["schema"] = MANIFEST_SCHEMA
    merged["template_source"] = source or "configured"
    return _validate(key, merged)


def known_names(root: Path | None = None) -> list[str]:
    return sorted(set(BUILTIN) | set(_user_manifests(root)))


__all__ = ["BUILTIN", "MANIFEST_SCHEMA", "ManifestError",
           "known_names", "manifest_for"]
