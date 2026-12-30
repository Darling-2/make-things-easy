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

另两个生态动作：``--upgrade`` 把现有 agents.json 迁移到当前
schema 版本（备份后写、幂等）；``--import-mcp <path>`` 把生态
标准 .mcp.json 的 server 声明合并进来，一律 disabled 待人工
启用——导入外部代码声明不等于授权运行它。

设备迁移：``--export <path>`` 把可移植配置（agents.json、
config/agents.d/、secrets.env 键名清单、能力矩阵摘要）打包
单个 JSON；密钥**值**绝不导出、绝对路径脱敏、不含
topics/life 运行数据（那是数据迁移，不在本面）。新设备
``--import <path>`` 落盘（已有文件不覆盖、冲突逐项跳过，
``--force`` 先备份再覆盖）、secrets 只补空键、导入后与本机
能力矩阵对比点名缺失 agent。
"""
from __future__ import annotations

import copy
import json
import os
import platform
import re
from datetime import datetime, timezone
from pathlib import Path

from agent_stack.agents.shell import AGENTS_SCHEMA_VERSION
from agent_stack.apps import discovery
from agent_stack.gateways.model import external_gateway

#: bootstrap 全探的网关预设（本地聚合三家；openrouter 是云端，
#: 要密钥才有意义，不默认探）。
BOOTSTRAP_GATEWAYS = ("magpie", "litellm", "ollama")

#: secrets.env 模板键的兜底清单（config/stack.env.example 缺失时用）。
_FALLBACK_SECRET_KEYS = ("GATEWAY_URL", "GATEWAY_KEY", "MAGPIE_KEY",
                         "LITELLM_API_KEY", "OPENROUTER_API_KEY",
                         "DASH_TOKEN")


def _root(root, environ=None) -> tuple[Path, str]:
    """配置根双路解析：仓库布局优先，包安装形态落用户配置目录
    （~/.config/agent-stack 或平台等价），形态随结果明说。"""
    return discovery.resolve_root(root, environ)


def materialize_resources(base: Path, *, check: bool = False) -> list[dict]:
    """把出厂资源补齐到配置根（只补缺失，绝不覆盖用户改动）。

    仓库布局下资源根就是配置根，天然齐全、零动作；包安装形态
    资源在 share/agent-stack，物化到用户配置根后其余模块按
    <root>/config、<root>/roles、<root>/dashboard 的老路径即可读。
    资源根找不到时如实报一条 missing，不伪造齐全。
    """
    res = discovery.resource_root()
    if res is None:
        return [{"path": str(base), "action": "resources_missing",
                 "detail": "未找到出厂资源（仓库布局与 share/agent-stack "
                           "均无 config/frozen.json）；pip 安装形态请确认"
                           " data-files 已随包安装"}]
    if res.resolve() == base.resolve():
        return []
    missing = [rel for rel in discovery.REQUIRED_RESOURCES
               if not (base / rel).is_file()]
    if not missing:
        return [{"path": str(base), "action": "exists",
                 "detail": f"出厂资源已齐全（{len(discovery.REQUIRED_RESOURCES)} 项）"}]
    if check:
        return [{"path": str(base), "action": "would_materialize",
                 "detail": f"将从 {res} 补齐 {len(missing)} 项出厂资源"
                           "（只补缺失，不覆盖）"}]
    copied = []
    for rel in missing:
        src = res / rel
        if not src.is_file():
            continue
        dst = base / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(src.read_bytes())
        copied.append(rel)
    return [{"path": str(base), "action": "materialized",
             "detail": f"从 {res} 补齐 {len(copied)}/"
                       f"{len(discovery.REQUIRED_RESOURCES)} 项出厂资源"
                       "（只补缺失，不覆盖）"}]


def build_agents_config(matrix: dict, *,
                        generated_by: str = "scripts/bootstrap.py") -> dict:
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
        # provider 引用形态：endpoint/密钥名运行时从预设补，
        # 生成的配置里不硬编码 endpoint（预设改端口只改一处）。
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
        "schema_version": AGENTS_SCHEMA_VERSION,
        "_note": f"由 {generated_by} 生成；可手改，重跑 bootstrap "
                 "不会覆盖（--force 先备份）。" + (f" {note}" if note else ""),
        "default": default,
        "roles": {},
        "drivers": drivers,
        "mcp_servers": {},
    }
    return config


#: 旧密钥名别名（与 external_gateway.KEY_ENV_ALIASES 同口径，
#: 迁移时归一；写死一份避免迁移纯函数依赖网关预设表形状）。
_KEY_ENV_MIGRATIONS = {"MAGPIE_API_KEY": "MAGPIE_KEY"}


def migrate_agents_config(cfg: dict) -> tuple[dict, list[str]]:
    """agents.json 迁移到当前 schema（纯函数，不改入参）。

    做三件事：补 ``schema_version``、旧密钥名别名归一
    （MAGPIE_API_KEY → MAGPIE_KEY）、``opts.mcp`` 误放上提驱动
    条目顶层（顶层已有 mcp 时以顶层为准，嵌套的删掉并点名）。
    返回 (新配置, 变更清单)；已最新时变更为空（幂等）。
    版本高于当前 = 未来格式，拒绝降级猜测，抛 ValueError。
    """
    if not isinstance(cfg, dict):
        raise ValueError("agents 配置必须是对象")
    new = copy.deepcopy(cfg)
    changes: list[str] = []
    version = new.get("schema_version")
    if version is None:
        new["schema_version"] = AGENTS_SCHEMA_VERSION
        changes.append(f"补 schema_version={AGENTS_SCHEMA_VERSION}"
                       "（旧格式无版本字段）")
    elif isinstance(version, bool) or not isinstance(version, int) \
            or version < 1:
        raise ValueError(f"schema_version 非法：{version!r}"
                         f"（应为正整数，当前 {AGENTS_SCHEMA_VERSION}）")
    elif version > AGENTS_SCHEMA_VERSION:
        raise ValueError(
            f"schema_version={version} 高于本版支持的 "
            f"{AGENTS_SCHEMA_VERSION}：拒绝降级迁移，请升级 agent-stack")
    elif version < AGENTS_SCHEMA_VERSION:
        new["schema_version"] = AGENTS_SCHEMA_VERSION
        changes.append(f"schema_version {version} → "
                       f"{AGENTS_SCHEMA_VERSION}")
    for section in ("drivers", "roles"):
        entries = new.get(section)
        if not isinstance(entries, dict):
            continue
        for name in sorted(entries):
            entry = entries[name]
            if not isinstance(entry, dict):
                continue
            alias = str(entry.get("api_key_env") or "")
            if alias in _KEY_ENV_MIGRATIONS:
                entry["api_key_env"] = _KEY_ENV_MIGRATIONS[alias]
                changes.append(
                    f"{section}.{name}.api_key_env {alias} → "
                    f"{_KEY_ENV_MIGRATIONS[alias]}（统一密钥名）")
            if section != "drivers":
                continue
            opts = entry.get("opts")
            if isinstance(opts, dict) and "mcp" in opts:
                nested = opts.pop("mcp")
                if "mcp" in entry:
                    changes.append(
                        f"drivers.{name}.opts.mcp 删除（顶层 mcp="
                        f"{entry['mcp']!r} 为准，嵌套值 {nested!r} "
                        "此前不生效）")
                else:
                    entry["mcp"] = nested
                    changes.append(
                        f"drivers.{name}.opts.mcp 上提顶层"
                        "（ApiAgent 读顶层，嵌套此前不生效）")
                if not opts:
                    del entry["opts"]
    return new, changes


#: .mcp.json 声明里保留的字段（其余生态字段如 alwaysAllow 不
#: 认识就丢弃并警告，不假装支持）。
_MCP_IMPORT_FIELDS = ("command", "args", "env", "cwd", "url",
                      "headers", "timeout_s")
_SECRET_NAME_RE = re.compile(
    r"(key|token|secret|password|passwd|auth|credential)", re.I)
_SECRET_VALUE_RE = re.compile(
    r"^(sk-|sk-ant-|ghp_|gho_|github_pat_|xox[baprs]-|AKIA|AIza|"
    r"Bearer\s+\S+)", re.I)
_VAR_REF_RE = re.compile(r"\$\{[A-Za-z_][A-Za-z0-9_]*\}")


def _plaintext_secret_warnings(name: str, decl: dict) -> list[str]:
    """env/headers 里像明文密钥的值点名警告（只报字段，不报值）。

    ``${VAR}`` 引用是正道不警告；字段名像密钥或值像已知密钥
    前缀、且不是引用时警告。宁可多报：导入后是 disabled，
    人工启用前正好改成引用。
    """
    out = []
    for section in ("env", "headers"):
        values = decl.get(section)
        if not isinstance(values, dict):
            continue
        for key in sorted(values):
            value = str(values[key])
            if not value or _VAR_REF_RE.search(value):
                continue
            if _SECRET_NAME_RE.search(str(key)) \
                    or _SECRET_VALUE_RE.search(value):
                out.append(
                    f"mcp {name}.{section}.{key} 像明文密钥"
                    "（非 ${VAR} 引用）：已导入为 disabled，"
                    "启用前改成 ${VAR} 引用并轮换该密钥")
    return out


def parse_mcp_import(text: str) -> tuple[dict, list[str]]:
    """生态 .mcp.json 文本 → ({name: 声明}, 警告清单)。

    声明经 gateways.mcp 归一化校验（坏声明整批拒绝点名，
    不导入一半）；存回的是原声明的已知字段 + ``enabled: False``
    ——导入不等于授权运行外部代码，启用必须人工改。
    """
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise ValueError(f".mcp.json 不是合法 JSON：{exc}") from exc
    if not isinstance(data, dict) \
            or not isinstance(data.get("mcpServers"), dict):
        raise ValueError('.mcp.json 形状应为 {"mcpServers": {name: '
                         "{command/args/env 或 url/headers}}}")
    from agent_stack.gateways.mcp import McpError, load_mcp_servers
    decls: dict[str, dict] = {}
    warnings: list[str] = []
    for name in sorted(data["mcpServers"]):
        raw = data["mcpServers"][name]
        if not isinstance(raw, dict):
            raise ValueError(f"mcpServers.{name} 必须是对象")
        typ = str(raw.get("type") or "").strip().lower()
        if typ in ("sse",):
            raise ValueError(
                f"mcpServers.{name} type=sse 本版不支持"
                "（stdio 或 Streamable HTTP url）")
        if typ and typ not in ("stdio", "http", "streamable-http"):
            raise ValueError(f"mcpServers.{name} type={typ!r} 未知")
        if typ == "stdio" and not raw.get("command"):
            raise ValueError(f"mcpServers.{name} type=stdio 但无 command")
        if typ in ("http", "streamable-http") and not raw.get("url"):
            raise ValueError(f"mcpServers.{name} type={typ} 但无 url")
        decl = {k: copy.deepcopy(raw[k]) for k in _MCP_IMPORT_FIELDS
                if k in raw}
        dropped = sorted(set(raw) - set(_MCP_IMPORT_FIELDS)
                         - {"type", "enabled", "disabled"})
        if dropped:
            warnings.append(f"mcp {name} 未知字段 {dropped} 已丢弃"
                            "（本版不认识，不假装支持）")
        try:
            # enabled=True 强制走归一化校验；存回仍是 disabled。
            load_mcp_servers({"mcp_servers": {name: {**decl,
                                                     "enabled": True}}})
        except McpError as exc:
            raise ValueError(f"mcpServers.{name} 声明非法：{exc}") \
                from exc
        decl["enabled"] = False
        decls[str(name)] = decl
        warnings.extend(_plaintext_secret_warnings(str(name), decl))
    return decls, warnings


def merge_mcp_import(cfg: dict, decls: dict) -> tuple[dict, list, list]:
    """导入声明合并进配置（纯函数）。同名冲突跳过不覆盖。

    返回 (新配置, 已导入名, 跳过名)。
    """
    new = copy.deepcopy(cfg)
    servers = new.get("mcp_servers")
    if servers is None:
        servers = {}
        new["mcp_servers"] = servers
    if not isinstance(servers, dict):
        raise ValueError("现有 agents.json mcp_servers 不是对象，"
                         "拒绝合并导入")
    imported, skipped = [], []
    for name in sorted(decls):
        if name in servers:
            skipped.append(name)
            continue
        servers[name] = copy.deepcopy(decls[name])
        imported.append(name)
    return new, imported, skipped


#: 设备迁移包版本（与 agents schema_version 独立演进）。
EXPORT_VERSION = 1

#: 导出时按字段名判定明文密钥（api_key_env 是键**名**不是值，
#: 不在此列；env/headers 里的同类字段名同样适用）。
_SECRET_FIELD_RE = re.compile(
    r"^(api[_-]?key|access[_-]?token|refresh[_-]?token|token|"
    r"secret|password|passwd|authorization|credential)s?$", re.I)


def _secret_key_names(text: str) -> list[str]:
    """secrets.env 文本 → 键名清单（只取名字，值永不离开本机）。"""
    keys: list[str] = []
    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        key = s.split("=", 1)[0].strip()
        if key and key not in keys:
            keys.append(key)
    return keys


def _sanitize_export(obj, *, base: Path, path: str,
                     redactions: list[str]):
    """导出脱敏（递归纯函数）：明文密钥值抹掉、绝对路径脱敏。

    - 字段名像密钥（api_key/token/secret/password/authorization
      等）且值不是 ``${VAR}`` 引用的，值替换为空串并点名记录；
      值像已知密钥前缀（sk-/ghp_ 等）的同样抹掉；
    - 字符串里的配置根绝对路径 → ``<config-root>``，家目录
      → ``~``，导出包不带用户名/机器路径。
    """
    if isinstance(obj, dict):
        out = {}
        for key, value in obj.items():
            child = f"{path}.{key}" if path else str(key)
            if isinstance(value, str) and value \
                    and not _VAR_REF_RE.search(value) \
                    and (_SECRET_FIELD_RE.match(str(key))
                         or _SECRET_VALUE_RE.search(value)):
                redactions.append(child)
                out[key] = ""
            else:
                out[key] = _sanitize_export(
                    value, base=base, path=child,
                    redactions=redactions)
        return out
    if isinstance(obj, list):
        return [_sanitize_export(v, base=base, path=f"{path}[]",
                                 redactions=redactions)
                for v in obj]
    if isinstance(obj, str):
        text = obj
        for raw, token in ((str(base), "<config-root>"),
                           (str(Path.home()), "~")):
            if raw and raw != "/":
                text = text.replace(raw, token)
        if os.name == "nt":
            # Windows 导出：`~\work` / `<config-root>\config` 统一成正斜杠，
            # 跨平台导入与测试按 `~/work` 解析（Path/expanduser 不认反斜杠）。
            text = re.sub(r"(~|<config-root>)\\([^\s\"']*)",
                          lambda m: m.group(1) + "/"
                          + m.group(2).replace("\\", "/"), text)
        return text
    return obj


def _capability_summary(matrix: dict) -> dict:
    """能力矩阵摘要（只留名字/能力/活状态，不留路径与密钥状态）。"""
    plat = matrix.get("platform") or {}
    return {
        "platform": {k: plat.get(k) for k in
                     ("os", "arch", "python") if plat.get(k)},
        "agents": [{"name": str(a.get("name") or ""),
                    "capabilities": list(a.get("capabilities") or [])}
                   for a in matrix.get("agents") or []
                   if a.get("name")],
        "gateways": [{"gateway": str(g.get("gateway") or ""),
                      "ok": bool(g.get("ok")),
                      "models": list(g.get("models") or [])}
                     for g in matrix.get("gateways") or []
                     if g.get("gateway")],
    }


def build_export(base: Path, matrix: dict) -> tuple[dict, list[str]]:
    """组装设备迁移包（读配置根，不写）。返回 (包, 脱敏点名)。

    agents.json 不存在 = 还没 bootstrap 过，拒绝导出空包误导
    新设备；agents.d/ 坏 JSON 点名拒绝，不导出一半。
    """
    agents_path = base / "config" / "agents.json"
    if not agents_path.is_file():
        raise ValueError(
            f"无 {agents_path} 可导出：先跑 bootstrap 生成配置再迁移")
    try:
        agents_cfg = json.loads(agents_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"agents.json 不可解析，拒绝导出：{exc}") from exc
    if not isinstance(agents_cfg, dict):
        raise ValueError("agents.json 顶层必须是对象，拒绝导出")
    manifests: dict[str, dict] = {}
    agents_d = base / "config" / "agents.d"
    if agents_d.is_dir():
        for path in sorted(agents_d.glob("*.json")):
            try:
                doc = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise ValueError(
                    f"config/agents.d/{path.name} 不可解析，"
                    f"拒绝导出：{exc}") from exc
            if not isinstance(doc, dict):
                raise ValueError(
                    f"config/agents.d/{path.name} 顶层必须是对象，"
                    "拒绝导出")
            manifests[path.name] = doc
    secrets_path = base / "config" / "private" / "secrets.env"
    try:
        secret_keys = _secret_key_names(
            secrets_path.read_text(encoding="utf-8"))
    except OSError:  # noqa: swallow（无 secrets.env=键清单为空，导入时只补模板键）
        secret_keys = []
    redactions: list[str] = []
    bundle = {
        "export_version": EXPORT_VERSION,
        "exported_at": datetime.now(timezone.utc).isoformat(),
        "source_platform": {
            "os": platform.system(), "arch": platform.machine(),
            "python": platform.python_version()},
        "agents_config": _sanitize_export(
            agents_cfg, base=base, path="agents_config",
            redactions=redactions),
        "agent_manifests": _sanitize_export(
            manifests, base=base, path="agent_manifests",
            redactions=redactions),
        "secret_keys": secret_keys,
        "capability": _capability_summary(matrix),
        "_note": "密钥值未导出（secret_keys 只有键名）；新设备导入后"
                 "在 config/private/secrets.env 重填。"
                 "不含 topics/life 运行数据。",
    }
    return bundle, redactions


def _parse_export_json(text: str) -> dict:
    """导入文本解析为顶层对象；坏 JSON/非对象一律 ValueError。"""
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise ValueError(f"导入文件不是合法 JSON：{exc}") from exc
    if not isinstance(data, dict):
        raise ValueError("导入文件顶层必须是对象（bootstrap --export "
                         "生成的迁移包）")
    return data


def _require_export_version(data: dict) -> int:
    """校验 export_version 存在、为正整数且不高于本版，返回版本号。"""
    version = data.get("export_version")
    if version is None:
        raise ValueError("导入文件缺 export_version：不是 bootstrap "
                         "迁移包，拒绝猜测格式")
    if isinstance(version, bool) or not isinstance(version, int) \
            or version < 1:
        raise ValueError(f"export_version 非法：{version!r}"
                         f"（应为正整数，当前 {EXPORT_VERSION}）")
    if version > EXPORT_VERSION:
        raise ValueError(
            f"export_version={version} 高于本版支持的 "
            f"{EXPORT_VERSION}：拒绝降级导入，请升级 agent-stack")
    return version


def _validate_agent_manifests(manifests) -> None:
    """agent_manifests 须为 {文件名.json: 对象}，键不得路径穿越。"""
    if not isinstance(manifests, dict) or not all(
            isinstance(v, dict) and k.endswith(".json")
            and "/" not in k and "\\" not in k
            for k, v in manifests.items()):
        raise ValueError("导入文件 agent_manifests 应为 "
                         "{文件名.json: 对象}（不许路径穿越）")


def _validate_secret_keys(secret_keys) -> None:
    """secret_keys 须为合法环境变量名的字符串清单（不含值）。"""
    if not isinstance(secret_keys, list) or not all(
            isinstance(k, str) and re.fullmatch(
                r"[A-Za-z_][A-Za-z0-9_]*", k) for k in secret_keys):
        raise ValueError("导入文件 secret_keys 应为键名清单"
                         "（合法环境变量名，不含值）")


def _validate_imported_schema(data: dict) -> None:
    """拒绝高于本版支持的 agents_config schema_version。"""
    schema = data["agents_config"].get("schema_version")
    if isinstance(schema, int) and not isinstance(schema, bool) \
            and schema > AGENTS_SCHEMA_VERSION:
        raise ValueError(
            f"导入的 agents_config schema_version={schema} 高于本版"
            f"支持的 {AGENTS_SCHEMA_VERSION}，拒绝导入")


def parse_export(text: str) -> dict:
    """迁移包文本 → 校验后的包。坏 JSON/缺字段/未来版本点名拒绝。"""
    data = _parse_export_json(text)
    _require_export_version(data)
    if not isinstance(data.get("agents_config"), dict):
        raise ValueError("导入文件缺 agents_config 对象")
    _validate_agent_manifests(data.get("agent_manifests") or {})
    _validate_secret_keys(data.get("secret_keys") or [])
    _validate_imported_schema(data)
    return data


def _declared_agent_names(bundle: dict) -> list[str]:
    """导出包声明的 agent 名；capability 缺省回退到 cli drivers 名。"""
    declared = [str(a.get("name") or "")
                for a in (bundle.get("capability") or {})
                .get("agents") or [] if a.get("name")]
    if not declared:
        drivers = (bundle.get("agents_config") or {}).get("drivers")
        if isinstance(drivers, dict):
            declared = sorted(
                name for name, entry in drivers.items()
                if isinstance(entry, dict)
                and entry.get("type") == "cli" and name != "cli")
    return declared


def _local_agent_names(matrix: dict) -> list[str]:
    return sorted(str(a.get("name") or "")
                  for a in matrix.get("agents") or []
                  if a.get("name"))


def _live_gateway_names(gateways) -> list[str]:
    return sorted(str(g.get("gateway") or "")
                  for g in gateways or []
                  if g.get("ok"))


def _missing_agent_suggestions(missing_agents: list[str],
                              local_agents: list[str],
                              local_live: list[str]) -> list[str]:
    suggestions: list[str] = []
    for name in missing_agents:
        if local_agents:
            suggestions.append(
                f"agent {name} 本机未发现：装它，或在 agents.json "
                f"fallbacks 里加本机已有的 {local_agents} 显式降级")
        elif local_live:
            suggestions.append(
                f"agent {name} 本机未发现且无本地 CLI：可先用活网关 "
                f"{local_live} 的 api 驱动，或装该 CLI")
        else:
            suggestions.append(
                f"agent {name} 本机未发现且无任何后端：先装 CLI "
                "agent 或起 magpie/LiteLLM/Ollama")
    return suggestions


def _missing_gateway_suggestions(missing_gateways: list[str]) -> list[str]:
    suggestions: list[str] = []
    for name in missing_gateways:
        suggestions.append(
            f"网关 {name} 导出时活着、本机未响应：起该网关并在 "
            "secrets.env 重填其密钥，或改 default 到本机可用后端")
    return suggestions


def compare_capability(bundle: dict, matrix: dict) -> dict:
    """导出时声明 vs 本机能力：缺失 agent/网关点名 + fallback 建议。"""
    declared = _declared_agent_names(bundle)
    local_agents = _local_agent_names(matrix)
    missing_agents = [n for n in declared if n not in local_agents]
    declared_gw = _live_gateway_names(
        (bundle.get("capability") or {}).get("gateways"))
    local_live = _live_gateway_names(matrix.get("gateways"))
    missing_gateways = [n for n in declared_gw if n not in local_live]
    suggestions = _missing_agent_suggestions(
        missing_agents, local_agents, local_live)
    suggestions += _missing_gateway_suggestions(missing_gateways)
    return {"declared_agents": declared,
            "local_agents": local_agents,
            "missing_agents": missing_agents,
            "missing_gateways": missing_gateways,
            "suggestions": suggestions}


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


def _bootstrap_validate_modes(force, upgrade, import_mcp, export,
                               import_bundle) -> None:
    if force and (upgrade or import_mcp or export):
        raise ValueError("--force 与 --upgrade/--import-mcp/--export "
                         "互斥（重生成会冲掉迁移/导入结果，导出是只读）")
    if export and (upgrade or import_mcp or import_bundle):
        raise ValueError("--export 与 --upgrade/--import-mcp/--import "
                         "互斥（先完成迁移/导入，再单独导出）")
    if import_bundle and (upgrade or import_mcp):
        raise ValueError("--import 与 --upgrade/--import-mcp 互斥"
                         "（导入落盘后再单独迁移/合并）")


def _bootstrap_export_action(base, export, export_bundle, export_redactions,
                             actions: list, check: bool):
    """导出只读：不生成/不改本机配置，只落迁移包文件本身。"""
    export_path = Path(export).expanduser()
    detail = (f"export_version={EXPORT_VERSION}，agents.json + "
              f"agents.d {len(export_bundle['agent_manifests'])} 份"
              f" + 密钥键名 {export_bundle['secret_keys']}"
              "（密钥值未导出，新设备重填）"
              + (f"；明文密钥已抹掉 {export_redactions}"
                 if export_redactions else ""))
    if check:
        actions.append({"path": str(export_path),
                        "action": "would_export", "detail": detail})
    else:
        export_path.parent.mkdir(parents=True, exist_ok=True)
        export_path.write_text(
            json.dumps(export_bundle, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8")
        actions.append({"path": str(export_path),
                        "action": "exported", "detail": detail})
    return export_bundle["agents_config"]


def _bootstrap_import_target(base, target, doc, actions: list, *,
                             force: bool, check: bool):
    rel = target.relative_to(base).as_posix()
    if target.is_file() and not force:
        actions.append({
            "path": str(target), "action": "skipped_conflict",
            "detail": "已有文件不覆盖（--force 先备份再覆盖）"})
        return rel, "skipped"
    if check:
        actions.append({
            "path": str(target),
            "action": ("would_backup_and_write"
                       if target.is_file() else "would_create"),
            "detail": "导入迁移包"})
        return rel, "written"
    detail = "导入迁移包"
    if target.is_file():
        stamp = datetime.now().strftime("%Y%m%d%H%M%S")
        backup = target.with_name(f"{target.name}.bak-{stamp}")
        backup.write_bytes(target.read_bytes())
        detail += f"；旧文件备份 {backup.name}"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        json.dumps(doc, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8")
    actions.append({"path": str(target), "action": "written", "detail": detail})
    return rel, "written"


def _bootstrap_import_bundle(base, agents_path, import_data, capability_compare,
                             import_bundle, actions: list, *, force: bool,
                             check: bool):
    targets = [(agents_path, import_data["agents_config"])]
    for name in sorted(import_data.get("agent_manifests") or {}):
        targets.append((base / "config" / "agents.d" / name,
                        import_data["agent_manifests"][name]))
    written: list[str] = []
    skipped_conflicts: list[str] = []
    for target, doc in targets:
        rel, outcome = _bootstrap_import_target(
            base, target, doc, actions, force=force, check=check)
        if outcome == "skipped":
            skipped_conflicts.append(rel)
        else:
            written.append(rel)
    bundle_import = {"source": str(import_bundle), "written": written,
                     "skipped_conflicts": skipped_conflicts,
                     "capability_compare": capability_compare}
    return import_data["agents_config"], bundle_import


def _bootstrap_load_agents_plan(agents_path, agents_config):
    if not agents_path.is_file():
        return agents_config
    try:
        existing_cfg = json.loads(agents_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(
            f"现有 agents.json 不可解析，拒绝迁移/导入：{exc}") from exc
    if not isinstance(existing_cfg, dict):
        raise ValueError("现有 agents.json 顶层必须是对象，拒绝迁移/导入")
    return existing_cfg


def _bootstrap_merge_upgrade(planned, *, upgrade: bool, import_mcp):
    upgrade_changes: list[str] = []
    import_warnings: list[str] = []
    mcp_import: dict = {}
    if upgrade:
        planned, upgrade_changes = migrate_agents_config(planned)
    elif isinstance(planned.get("schema_version"), int) \
            and planned["schema_version"] > AGENTS_SCHEMA_VERSION:
        raise ValueError(
            f"现有 agents.json schema_version="
            f"{planned['schema_version']} 高于本版支持的 "
            f"{AGENTS_SCHEMA_VERSION}，拒绝导入合并")
    imported: list[str] = []
    skipped: list[str] = []
    if import_mcp:
        import_path = Path(import_mcp).expanduser()
        try:
            import_text = import_path.read_text(encoding="utf-8")
        except OSError as exc:
            raise ValueError(f"--import-mcp 读不到 {import_path}：{exc}") \
                from exc
        decls, import_warnings = parse_mcp_import(import_text)
        planned, imported, skipped = merge_mcp_import(planned, decls)
        mcp_import = {"source": str(import_path),
                      "imported": imported, "skipped": skipped}
    return (planned, upgrade_changes, mcp_import, import_warnings,
            imported, skipped)


def _bootstrap_write_upgrade_action(agents_path, planned, actions: list, *,
                                    check: bool, upgrade: bool,
                                    upgrade_changes, mcp_import: dict,
                                    imported, skipped) -> None:
    write_needed = (not agents_path.is_file()
                    or bool(upgrade_changes) or bool(imported))
    detail_parts = []
    if upgrade:
        detail_parts.append(
            "迁移：" + ("；".join(upgrade_changes)
                       if upgrade_changes else "已是当前格式，无事可做"))
    if mcp_import:
        detail_parts.append(
            f"导入 MCP {imported or '（无新增）'}（一律 disabled，"
            "人工改 enabled:true 才启用）"
            + (f"；同名跳过不覆盖 {skipped}" if skipped else ""))
    detail = "；".join(detail_parts)
    if check:
        actions.append({
            "path": str(agents_path),
            "action": ("would_create" if not agents_path.is_file()
                       else "would_backup_and_write"
                       if write_needed else "exists"),
            "detail": detail})
    elif write_needed:
        if agents_path.is_file():
            stamp = datetime.now().strftime("%Y%m%d%H%M%S")
            backup = agents_path.with_name(f"{agents_path.name}.bak-{stamp}")
            backup.write_bytes(agents_path.read_bytes())
            detail += f"；旧文件备份 {backup.name}"
        agents_path.parent.mkdir(parents=True, exist_ok=True)
        agents_path.write_text(
            json.dumps(planned, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8")
        actions.append({"path": str(agents_path),
                        "action": "written", "detail": detail})
    else:
        actions.append({"path": str(agents_path), "action": "exists",
                        "detail": detail + "；未写文件"})


def _bootstrap_default_agents(agents_path, agents_config, actions: list, *,
                               check: bool, force: bool) -> None:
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
            backup = agents_path.with_name(f"{agents_path.name}.bak-{stamp}")
            backup.write_bytes(agents_path.read_bytes())
            detail += f"，旧文件备份 {backup.name}"
        agents_path.parent.mkdir(parents=True, exist_ok=True)
        agents_path.write_text(
            json.dumps(agents_config, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8")
        actions.append({"path": str(agents_path), "action": "written",
                        "detail": detail})


def _bootstrap_secrets(base, import_data, actions: list, *,
                       check: bool) -> None:
    """secrets.env：只增不删（导出只读，跳过）。"""
    secrets_path = base / "config" / "private" / "secrets.env"
    try:
        existing = secrets_path.read_text(encoding="utf-8")
    except OSError:  # noqa: swallow（不存在=新建，读失败按空处理并在动作里标注）
        existing = ""
    secret_keys = template_secret_keys(base)
    for key in import_data.get("secret_keys") or []:
        if key not in secret_keys:
            secret_keys.append(key)
    merged, added = merge_secrets(existing, secret_keys)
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


def _bootstrap_next_steps(base, mode: str) -> list[str]:
    if mode == "repo":
        return [
            'python3 scripts/flow.py submit "你的第一个目标" '
            "--origin human --name my-task",
            "python3 scripts/flow.py run --topic my-task",
            "python3 scripts/flow.py result my-task",
        ]
    return [
        f"export AGENT_STACK_ROOT={base}  # 其余入口靠它定位配置根"
        "（Windows: set AGENT_STACK_ROOT=…）",
        "flow 推进器（scripts/flow.py）尚未入包：当前包形态可完成"
        "探测+配置生成，跑任务需 clone 仓库或等 flow console "
        "entry point 入包",
    ]


def _bootstrap_smoke_action(matrix, smoke_out, actions: list, *,
                            check: bool) -> None:
    if check:
        actions.append({"path": str(smoke_out),
                        "action": "would_write_smoke_out",
                        "detail": "--check 只读预演，冒烟留证不落盘"})
    else:
        written = discovery.write_smoke_out(matrix, smoke_out)
        actions.append({"path": written, "action": "smoke_out",
                        "detail": "冒烟留证 JSON（无密钥/完整输出）"})


def _bootstrap_warnings(import_warnings, *, export, export_redactions,
                         bundle_import: dict, capability_compare: dict,
                         import_data: dict, mcp_import: dict,
                         has_backend: bool, live: list) -> list:
    warnings = list(import_warnings)
    if export:
        warnings.append(
            "迁移包不含密钥值：新设备 --import 后在 "
            "config/private/secrets.env 按键名重填；"
            "不含 topics/life 运行数据")
        if export_redactions:
            warnings.append(
                f"导出已抹掉明文密钥字段 {export_redactions}："
                "改成 ${VAR} 引用 + secrets.env 是正道")
    if bundle_import:
        warnings.extend(capability_compare.get("suggestions") or [])
        if bundle_import["skipped_conflicts"]:
            warnings.append(
                "导入冲突跳过（已有文件未覆盖）："
                f"{bundle_import['skipped_conflicts']}；"
                "确认要覆盖加 --force（先备份）")
        if import_data.get("secret_keys"):
            warnings.append(
                f"secrets.env 已按导出键名补空键 "
                f"{import_data['secret_keys']}：逐个重填密钥值")
    if mcp_import.get("imported"):
        warnings.append(
            f"导入的 MCP server {mcp_import['imported']} 均为 "
            "disabled：审查声明后人工改 enabled:true 才启用")
    if not has_backend:
        warnings.append("无可用后端：未发现 CLI agent 且无活网关，"
                        "先装 agent 或起网关再提交任务")
    if live:
        warnings.append(f"活网关 {live} 的 api 驱动 model 待选："
                        "填 config/agents.json 对应驱动的 model 后可用")
    return warnings


def run(*, root=None, check: bool = False, force: bool = False,
        upgrade: bool = False, import_mcp=None,
        export=None, import_bundle=None,
        which=None, opener=None, environ=None,
        timeout: float = 2.0, smoke: bool = False,
        smoke_timeout: float = 60.0, smoke_out=None) -> dict:
    """执行（或 --check 预演）bootstrap。返回结构化结果供 render/--json。

    ``upgrade`` 迁移现有 agents.json 到当前 schema；``import_mcp``
    是 .mcp.json 路径，声明合并为 disabled。两者可同用（一次
    备份一次写）；与 ``force``（整份重生成）互斥。``export`` 把
    可移植配置打包到路径（只读，不改配置）；``import_bundle``
    在新设备落盘迁移包（已有文件不覆盖，``force`` 先备份再
    覆盖）。坏输入抛 ValueError 点名，不写一半。
    """
    _bootstrap_validate_modes(force, upgrade, import_mcp, export, import_bundle)
    base, mode = _root(root, environ)
    matrix = discovery.report(which=which, opener=opener,
                              gateways=BOOTSTRAP_GATEWAYS,
                              timeout=timeout, root=root,
                              environ=environ,
                              smoke=smoke or bool(smoke_out),
                              smoke_timeout=smoke_timeout)
    export_bundle: dict = {}
    export_redactions: list[str] = []
    import_data: dict = {}
    capability_compare: dict = {}
    if export:
        export_bundle, export_redactions = build_export(base, matrix)
    if import_bundle:
        import_path = Path(import_bundle).expanduser()
        try:
            import_text = import_path.read_text(encoding="utf-8")
        except OSError as exc:
            raise ValueError(f"--import 读不到 {import_path}：{exc}") from exc
        import_data = parse_export(import_text)
        capability_compare = compare_capability(import_data, matrix)
    actions: list[dict] = materialize_resources(base, check=check)

    agents_path = base / "config" / "agents.json"
    agents_config = build_agents_config(matrix)
    upgrade_changes: list[str] = []
    mcp_import: dict = {}
    import_warnings: list[str] = []
    bundle_import: dict = {}
    if export:
        agents_config = _bootstrap_export_action(
            base, export, export_bundle, export_redactions, actions, check)
    elif import_bundle:
        agents_config, bundle_import = _bootstrap_import_bundle(
            base, agents_path, import_data, capability_compare,
            import_bundle, actions, force=force, check=check)
    elif upgrade or import_mcp:
        planned = _bootstrap_load_agents_plan(agents_path, agents_config)
        (planned, upgrade_changes, mcp_import, import_warnings,
         imported, skipped) = _bootstrap_merge_upgrade(
            planned, upgrade=upgrade, import_mcp=import_mcp)
        agents_config = planned
        _bootstrap_write_upgrade_action(
            agents_path, planned, actions, check=check, upgrade=upgrade,
            upgrade_changes=upgrade_changes, mcp_import=mcp_import,
            imported=imported, skipped=skipped)
    else:
        _bootstrap_default_agents(
            agents_path, agents_config, actions, check=check, force=force)

    if not export:
        _bootstrap_secrets(base, import_data, actions, check=check)

    live = [g["gateway"] for g in matrix.get("gateways") or []
            if g.get("ok")]
    has_backend = bool(matrix.get("agents")) or bool(live)
    next_steps = _bootstrap_next_steps(base, mode)
    if smoke_out:
        _bootstrap_smoke_action(matrix, smoke_out, actions, check=check)
    warnings = _bootstrap_warnings(
        import_warnings, export=export, export_redactions=export_redactions,
        bundle_import=bundle_import, capability_compare=capability_compare,
        import_data=import_data, mcp_import=mcp_import,
        has_backend=has_backend, live=live)
    return {"root": str(base), "install_mode": mode,
            "check": bool(check),
            "upgrade_changes": upgrade_changes,
            "mcp_import": mcp_import,
            "export": ({"path": str(export),
                        "redactions": export_redactions,
                        "secret_keys": export_bundle.get("secret_keys")
                        or []} if export else {}),
            "bundle_import": bundle_import,
            "matrix": matrix, "actions": actions,
            "agents_config": agents_config,
            "has_backend": has_backend, "warnings": warnings,
            "next_steps": next_steps}


def render(result: dict) -> str:
    lines = [discovery.render(result.get("matrix") or {}), "",
             f"配置根：{result.get('root')}（形态 "
             f"{result.get('install_mode')}）",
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
        prog="agent-stack-bootstrap",
        description="一键 bootstrap：能力矩阵 → 生成 agents.json → "
                    "合并 secrets.env 模板键 → 第一个任务命令")
    parser.add_argument("--check", action="store_true",
                        help="只读预演，不写任何文件")
    parser.add_argument("--force", action="store_true",
                        help="agents.json 已存在时先备份 .bak-<时间戳> 再生成")
    parser.add_argument("--upgrade", action="store_true",
                        help="迁移现有 agents.json 到当前 schema"
                             "（补 schema_version、密钥名归一、"
                             "opts.mcp 上提；先备份，幂等）")
    parser.add_argument("--import-mcp", default="", metavar="PATH",
                        help="导入生态 .mcp.json 的 server 声明"
                             "（一律 disabled，同名跳过不覆盖）")
    parser.add_argument("--export", default="", metavar="PATH",
                        help="导出设备迁移包到 PATH（agents.json + "
                             "agents.d + 密钥键名 + 能力摘要；"
                             "密钥值绝不导出）")
    parser.add_argument("--import", dest="import_bundle", default="",
                        metavar="PATH",
                        help="导入设备迁移包（已有文件不覆盖、冲突"
                             "跳过，--force 先备份再覆盖；secrets "
                             "只补空键，导入后对比本机能力）")
    parser.add_argument("--smoke", action="store_true",
                        help="opt-in 真机冒烟（转发 discovery：CLI 模板"
                             "最小提示 + 活网关最小 chat + MCP 数工具；"
                             "费 token/起进程，默认不跑）")
    parser.add_argument("--smoke-timeout", type=float, default=60.0,
                        metavar="秒", help="冒烟单项超时（默认 60）")
    parser.add_argument("--smoke-out", default="", metavar="PATH",
                        help="冒烟留证 JSON 写到 PATH（给了即隐含 "
                             "--smoke；--check 时不落盘）")
    parser.add_argument("--json", action="store_true", help="机器可读输出")
    parser.add_argument("--root", default="",
                        help="配置根（默认：仓库布局优先，包安装形态落 "
                             "~/.config/agent-stack 或平台等价目录）")
    args = parser.parse_args(argv)
    try:
        result = run(root=args.root or None, check=args.check,
                     force=args.force, upgrade=args.upgrade,
                     import_mcp=args.import_mcp or None,
                     export=args.export or None,
                     import_bundle=args.import_bundle or None,
                     smoke=args.smoke,
                     smoke_timeout=args.smoke_timeout,
                     smoke_out=args.smoke_out or None)
    except ValueError as exc:
        print(f"✗ {exc}")
        return 2
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2,
                         default=str))
    else:
        print(render(result))
    smoke = (result.get("matrix") or {}).get("smoke") or {}
    if smoke.get("ran") and (smoke.get("summary") or {}).get("failed"):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
