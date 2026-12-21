"""一键 bootstrap：新用户从 clone 到第一个任务的最短路径。

此前新用户只有 install.sh（硬依赖 Hermes + systemd），没装 Hermes
的人无路可走。本模块一条命令完成：

1. 探测能力矩阵（discovery.report：平台/agent/网关/MCP/配置）；
2. 生成 ``config/agents.json``：发现的 CLI agent 写 ``type: cli``
   条目，活着的网关写 api 驱动条目（model 留空标注待选），
   ``mcp_servers`` 空声明。文件已存在**绝不覆盖**；``--force``
   先备份 ``.bak-<时间戳>`` 再写；
3. ``config/private/secrets.env`` 只增不删合并模板键：已有行逐字
   保留，已有键永不丢，缺的键以空值追加；
4. 打印能力矩阵与第一个任务命令。

不自动装 Hermes、不 enable 自治、不假设 bash/systemd（Windows
同样可跑）。``--check`` 只读不写，先看清会发生什么再动手。
"""
from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path

from agent_stack.apps import discovery
from agent_stack.gateways.model import external_gateway

#: bootstrap 全探的网关预设（本地聚合三家；openrouter 是云端，
#: 要密钥才有意义，不默认探）。
BOOTSTRAP_GATEWAYS = ("magpie", "litellm", "ollama")

#: secrets.env 模板键的兜底清单（config/stack.env.example 缺失时用）。
_FALLBACK_SECRET_KEYS = ("GATEWAY_URL", "GATEWAY_KEY", "MAGPIE_KEY",
                         "LITELLM_API_KEY", "OPENROUTER_API_KEY",
                         "DASH_TOKEN")


def _root(root) -> Path:
    if root:
        return Path(root)
    from agent_stack.runtime.paths import stack_root
    return stack_root()


def build_agents_config(matrix: dict) -> dict:
    """能力矩阵 → agents.json 内容（纯函数，可测）。

    default 选第一个发现的 CLI agent；没有 CLI 但有活网关时选
    第一个活网关的 api 驱动；都没有时回落出厂 ``cli`` 并在
    _note 里如实标注无后端，不伪造可用。
    """
    drivers: dict[str, dict] = {"cli": {"type": "cli"}}
    cli_names = []
    for agent in matrix.get("agents") or []:
        name = str(agent.get("name") or "")
        if not name or name in drivers:
            continue
        entry = {"type": "cli",
                 "capabilities": list(agent.get("capabilities") or [])}
        if agent.get("command"):
            entry["command"] = str(agent["command"])
        drivers[name] = entry
        cli_names.append(name)
    live_gateways = []
    for gw in matrix.get("gateways") or []:
        name = str(gw.get("gateway") or "")
        if not gw.get("ok") or name not in external_gateway.PRESETS:
            continue
        drivers[name] = external_gateway.driver_entry(name)
        live_gateways.append(name)
    if cli_names:
        default, note = cli_names[0], ""
    elif live_gateways:
        default = live_gateways[0]
        note = ("无 CLI agent，默认走活网关 api 驱动；先给该驱动填 "
                "model（见条目 _note）再提交任务")
    else:
        default = "cli"
        note = ("未发现 CLI agent 且无活网关：装一个 CLI agent"
                "（claude/codex/hermes/gemini/opencode/aider…）或起"
                " magpie/LiteLLM/Ollama 后重跑 bootstrap")
    config = {
        "_note": "由 scripts/bootstrap.py 生成；可手改，重跑 bootstrap "
                 "不会覆盖（--force 先备份）。" + (f" {note}" if note else ""),
        "default": default,
        "roles": {},
        "drivers": drivers,
        "mcp_servers": {},
    }
    return config


def template_secret_keys(root: Path) -> list[str]:
    """模板键清单：只给新用户真正需要的网关/看板键。

    不把 stack.env.example 的全部厂商/消息平台键倒进新用户的
    secrets（那是老部署的完整清单，新用户看到 20 个空键只会
    不知所措）；需要直连某家时自己加，merge 只增不删不会冲掉。
    """
    keys: list[str] = list(_FALLBACK_SECRET_KEYS)
    for preset in external_gateway.PRESETS.values():
        key_env = str(preset.get("key_env") or "")
        if key_env and key_env not in keys:
            keys.append(key_env)
    return keys


def merge_secrets(existing_text: str, keys: list[str]) -> tuple[str, list[str]]:
    """只增不删合并：已有文本逐字保留，缺的键空值追加。返回 (新文本, 新增键)。"""
    present = set()
    for line in existing_text.splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        present.add(s.split("=", 1)[0].strip())
    added = [k for k in keys if k not in present]
    if not added:
        return existing_text, []
    text = existing_text
    if text and not text.endswith("\n"):
        text += "\n"
    text += ("\n# ── bootstrap 追加的模板键（填值后生效；空=未配置）──\n"
             + "".join(f"{k}=\n" for k in added))
    return text, added


def _chmod_quiet(path: Path, mode: int) -> None:
    try:
        os.chmod(path, mode)
    except OSError:  # noqa: swallow（Windows 等平台 chmod 语义不同，尽力而为）
        pass


def run(*, root=None, check: bool = False, force: bool = False,
        which=None, opener=None, environ=None,
        timeout: float = 2.0) -> dict:
    """执行（或 --check 预演）bootstrap。返回结构化结果供 render/--json。"""
    base = _root(root)
    matrix = discovery.report(which=which, opener=opener,
                              gateways=BOOTSTRAP_GATEWAYS,
                              timeout=timeout, root=base,
                              environ=environ)
    actions: list[dict] = []

    # ── agents.json：存在绝不覆盖，--force 先备份 ──
    agents_path = base / "config" / "agents.json"
    agents_config = build_agents_config(matrix)
    if agents_path.is_file() and not force:
        actions.append({"path": str(agents_path), "action": "exists",
                        "detail": "已存在，不覆盖（--force 先备份再生成）"})
    elif check:
        actions.append({"path": str(agents_path),
                        "action": "would_backup_and_write"
                        if agents_path.is_file() else "would_create",
                        "detail": f"default={agents_config['default']}，"
                                  f"驱动 {sorted(agents_config['drivers'])}"})
    else:
        detail = f"default={agents_config['default']}"
        if agents_path.is_file():
            stamp = datetime.now().strftime("%Y%m%d%H%M%S")
            backup = agents_path.with_name(
                f"{agents_path.name}.bak-{stamp}")
            backup.write_bytes(agents_path.read_bytes())
            detail += f"，旧文件备份 {backup.name}"
        agents_path.parent.mkdir(parents=True, exist_ok=True)
        agents_path.write_text(
            json.dumps(agents_config, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8")
        actions.append({"path": str(agents_path), "action": "written",
                        "detail": detail})

    # ── secrets.env：只增不删 ──
    secrets_path = base / "config" / "private" / "secrets.env"
    try:
        existing = secrets_path.read_text(encoding="utf-8")
    except OSError:  # noqa: swallow（不存在=新建，读失败按空处理并在动作里标注）
        existing = ""
    merged, added = merge_secrets(existing, template_secret_keys(base))
    if check:
        actions.append({"path": str(secrets_path),
                        "action": "would_merge" if added else "exists",
                        "detail": (f"将追加键 {added}" if added
                                   else "模板键齐全，不动")})
    elif added or not secrets_path.is_file():
        secrets_path.parent.mkdir(parents=True, exist_ok=True)
        _chmod_quiet(secrets_path.parent, 0o700)
        secrets_path.write_text(merged, encoding="utf-8")
        _chmod_quiet(secrets_path, 0o600)
        actions.append({"path": str(secrets_path),
                        "action": "merged" if existing else "created",
                        "detail": f"追加键 {added}（已有键未动）"})
    else:
        actions.append({"path": str(secrets_path), "action": "exists",
                        "detail": "模板键齐全，不动"})

    live = [g["gateway"] for g in matrix.get("gateways") or []
            if g.get("ok")]
    has_backend = bool(matrix.get("agents")) or bool(live)
    next_steps = [
        'python3 scripts/flow.py submit "你的第一个目标" '
        "--origin human --name my-task",
        "python3 scripts/flow.py run --topic my-task",
        "python3 scripts/flow.py result my-task",
    ]
    warnings = []
    if not has_backend:
        warnings.append("无可用后端：未发现 CLI agent 且无活网关，"
                        "先装 agent 或起网关再提交任务")
    if live:
        warnings.append(f"活网关 {live} 的 api 驱动 model 待选："
                        "填 config/agents.json 对应驱动的 model 后可用")
    return {"root": str(base), "check": bool(check),
            "matrix": matrix, "actions": actions,
            "agents_config": agents_config,
            "has_backend": has_backend, "warnings": warnings,
            "next_steps": next_steps}


def render(result: dict) -> str:
    lines = [discovery.render(result.get("matrix") or {}), "",
             "bootstrap" + ("（--check 只读预演，未写任何文件）"
                            if result.get("check") else " 动作") + ":"]
    for action in result.get("actions") or []:
        lines.append(f"  [{action['action']}] {action['path']}"
                     f" — {action.get('detail', '')}")
    for warning in result.get("warnings") or []:
        lines.append(f"  ⚠ {warning}")
    lines.append("第一个任务:")
    for step in result.get("next_steps") or []:
        lines.append(f"  {step}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    import argparse
    parser = argparse.ArgumentParser(
        prog="bootstrap",
        description="一键 bootstrap：能力矩阵 → 生成 agents.json → "
                    "合并 secrets.env 模板键 → 第一个任务命令")
    parser.add_argument("--check", action="store_true",
                        help="只读预演，不写任何文件")
    parser.add_argument("--force", action="store_true",
                        help="agents.json 已存在时先备份 .bak-<时间戳> 再生成")
    parser.add_argument("--json", action="store_true", help="机器可读输出")
    parser.add_argument("--root", default="",
                        help="仓库根（默认文件位置推导；测试用）")
    args = parser.parse_args(argv)
    result = run(root=args.root or None, check=args.check,
                 force=args.force)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2,
                         default=str))
    else:
        print(render(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
