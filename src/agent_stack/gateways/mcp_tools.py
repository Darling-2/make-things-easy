"""MCP 工具面 —— 把发现的 MCP 工具注入 agent，并让每次调用过控制面审计。

分工（权责分明）：
- ``gateways/mcp.py`` 只说协议（stdio / Streamable HTTP JSON-RPC，
  本模块只认 discover/caller 接口，传输形态无感）；
- 本模块是**工具面**：从 agents 配置声明发现工具、命名空间化
  （``mcp__<server>__<tool>`` 防同名冲突）、有界缓存发现结果、
  调用统一走 :meth:`McpToolSurface.call` 并落审计账；
- agent 侧只看到工具清单与调用入口（api_agent 工具表 / CLI 提示
  清单 + ``agent-stack mcp call``），不直接握 server 进程。

审计是硬要求不是装饰：外部工具能读文件、查库、发请求，调用必须
可追溯到 server/tool/参数摘要/结果/耗时。审计写失败不阻断调用
（观测面），但返回里标注 ``audited=False``，不假装记上了。
参数只记键名与截断摘要，密钥形状的值脱敏（复用 transcript 脱敏）。
"""
from __future__ import annotations

import hashlib
import json
import os
import time
from datetime import datetime
from pathlib import Path

from agent_stack.gateways.mcp import McpError, call_tool, discover_tools
from agent_stack.gateways.mcp import load_mcp_servers

__all__ = ["McpToolSurface", "surface_from_config", "tool_prompt_block",
           "MAX_TOOLS", "MAX_RESULT_CHARS"]

MAX_TOOLS = 64
MAX_RESULT_CHARS = 8000
_DISCOVERY_TTL_S = 300.0
_cache: dict = {"at": 0.0, "key": "", "tools": [], "errors": []}


def _audit_path() -> Path:
    raw = os.environ.get("AGENT_STACK_MCP_AUDIT", "").strip()
    if raw:
        return Path(raw).expanduser()
    from agent_stack.runtime.paths import life_dir
    return life_dir() / "mcp-audit.jsonl"


_SECRET_RE = None


def _redact(value) -> str:
    """参数摘要脱敏：密钥形状的值打码，只留结构供审计追溯。"""
    global _SECRET_RE
    if _SECRET_RE is None:
        import re
        _SECRET_RE = re.compile(
            r"(sk-[A-Za-z0-9_-]{8,}|ghp_[A-Za-z0-9]{8,}|"
            r"github_pat_[A-Za-z0-9_]{8,}|AKIA[A-Z0-9]{12,}|"
            r"Bearer\s+\S+|-----BEGIN [^-]*PRIVATE KEY-----)")
    try:
        text = json.dumps(value, ensure_ascii=False, default=str)
    except (TypeError, ValueError):  # noqa: swallow（不可序列化参数只记类型，不泄露 repr）
        return type(value).__name__
    return _SECRET_RE.sub("[redacted]", text)[:400]


class McpToolSurface:
    """已声明 MCP server 的统一工具面。servers 为归一化声明 dict。"""

    def __init__(self, servers: dict, *, audit=None, discover=None,
                 caller=None, clock=time.time):
        self.servers = dict(servers or {})
        self._audit = audit
        self._discover = discover or discover_tools
        self._caller = caller or call_tool
        self._clock = clock
        self._tools: list[dict] | None = None
        self.errors: list[str] = []

    # ── 发现 ────────────────────────────────────────────────
    def tools(self, *, refresh: bool = False) -> list[dict]:
        """全部工具（命名空间化）。单 server 失败记 errors 不拖垮其余。"""
        if self._tools is not None and not refresh:
            return list(self._tools)
        out: list[dict] = []
        self.errors = []
        for name in sorted(self.servers):
            try:
                found = self._discover(self.servers[name])
            except McpError as exc:
                self.errors.append(f"{name}: {exc}")
                continue
            except Exception as exc:  # noqa: BLE001  # noqa: swallow（发现失败降级为无此 server 工具并留痕）
                self.errors.append(f"{name}: {type(exc).__name__}: {exc}")
                continue
            for tool in found or []:
                if not isinstance(tool, dict) or not tool.get("name"):
                    continue
                out.append({
                    "name": f"mcp__{name}__{tool['name']}",
                    "server": name,
                    "tool": str(tool["name"]),
                    "description": str(tool.get("description") or "")[:300],
                    "input_schema": tool.get("inputSchema")
                    if isinstance(tool.get("inputSchema"), dict) else {},
                })
                if len(out) >= MAX_TOOLS:
                    break
            if len(out) >= MAX_TOOLS:
                break
        self._tools = out
        return list(out)

    def names(self) -> set[str]:
        return {t["name"] for t in self.tools()}

    # ── 调用（控制面审计）────────────────────────────────────
    def call(self, namespaced: str, arguments: dict | None = None,
             *, actor: str = "") -> dict:
        """调用 ``mcp__<server>__<tool>``。未知工具 fail-closed。

        返回 {ok, result|error, audited, server, tool}；工具层
        isError 是结果不是异常，原样回给模型当反馈。
        """
        started = self._clock()
        parts = str(namespaced or "").split("__", 2)
        if len(parts) != 3 or parts[0] != "mcp" or not parts[1] \
                or not parts[2]:
            return {"ok": False, "audited": False,
                    "error": f"工具名不是 mcp__<server>__<tool>：{namespaced!r}"}
        server, tool = parts[1], parts[2]
        if server not in self.servers:
            return {"ok": False, "audited": False, "server": server,
                    "tool": tool,
                    "error": f"MCP server 未声明或未启用：{server}"}
        if arguments is not None and not isinstance(arguments, dict):
            return {"ok": False, "audited": False, "server": server,
                    "tool": tool, "error": "arguments 必须是对象"}
        record = {"ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                  "actor": str(actor or "")[:80], "server": server,
                  "tool": tool, "args": _redact(arguments or {})}
        try:
            result = self._caller(self.servers[server], tool,
                                  arguments or {})
            record.update({"ok": not bool(result.get("isError")),
                           "is_error": bool(result.get("isError"))})
            payload = {"ok": True, "server": server, "tool": tool,
                       "result": result}
        except McpError as exc:
            record.update({"ok": False, "error": str(exc)[:300]})
            payload = {"ok": False, "server": server, "tool": tool,
                       "error": str(exc), "kind": exc.kind}
        except Exception as exc:  # noqa: BLE001  # noqa: swallow（调用异常转结构化错误回模型并落审计）
            record.update({"ok": False,
                           "error": f"{type(exc).__name__}: {exc}"[:300]})
            payload = {"ok": False, "server": server, "tool": tool,
                       "error": f"{type(exc).__name__}: {exc}"}
        record["elapsed_s"] = round(self._clock() - started, 3)
        payload["audited"] = self._write_audit(record)
        return payload

    def _write_audit(self, record: dict) -> bool:
        try:
            if self._audit is not None:
                self._audit(record)
                return True
            path = _audit_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")
            return True
        except Exception:  # noqa: BLE001  # noqa: swallow（审计是观测面，写失败标注 audited=False 不阻断）
            return False

    def result_text(self, payload: dict) -> str:
        """调用结果 → 给模型看的有界文本。"""
        if not payload.get("ok"):
            return f"ERROR: MCP 调用失败：{payload.get('error')}"
        result = payload.get("result") or {}
        chunks = []
        for item in result.get("content") or []:
            if isinstance(item, dict) and item.get("type") == "text":
                chunks.append(str(item.get("text") or ""))
            elif isinstance(item, dict):
                chunks.append(json.dumps(item, ensure_ascii=False)[:1000])
        text = "\n".join(chunks) or json.dumps(
            result, ensure_ascii=False, default=str)
        prefix = "ERROR: " if result.get("isError") else ""
        return (prefix + text)[:MAX_RESULT_CHARS]


def surface_from_config(cfg: dict | None = None, *,
                        audit=None) -> McpToolSurface:
    """agents 配置 → 工具面。cfg=None 时读驱动配置（同一份 agents.json）。

    配置坏（load_mcp_servers 抛 config 错误）不静默：errors 里留痕，
    工具面为空——agent 照常跑，只是没有 MCP 工具，且看得见为什么。
    """
    if cfg is None:
        # 直接读 agents.json（gateways 不得反向依赖 agents 层）；
        # 缺失/坏文件 = 无声明，config validate 负责点名坏配置。
        from agent_stack.runtime.paths import stack_root
        try:
            cfg = json.loads((stack_root() / "config" / "agents.json")
                             .read_text(encoding="utf-8"))
        except (OSError, ValueError):  # noqa: swallow（无 agents.json 即无 MCP 声明，默认零工具）
            cfg = {}
    try:
        servers = load_mcp_servers(cfg or {})
    except McpError as exc:
        surface = McpToolSurface({}, audit=audit)
        surface.errors = [f"mcp 配置非法：{exc}"]
        surface._tools = []
        return surface
    return McpToolSurface(servers, audit=audit)


def _servers_key(servers: dict) -> str:
    """server 声明内容哈希：改 command/args/env/cwd/url/headers
    立即失效。

    只存哈希不存原文——声明 env/headers 可能带字面密钥，缓存键
    没理由把它们再抄一份进进程状态。
    """
    raw = json.dumps(servers or {}, sort_keys=True, ensure_ascii=False,
                     default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def cached_surface() -> McpToolSurface:
    """进程内有界缓存的工具面（CLI 提示注入用，避免每会话全量发现）。

    发现结果缓存 5 分钟；server 声明内容变化（哈希变）立即失效，
    不等 TTL——换了 command 还拿旧工具清单是最难查的那种陈旧。
    """
    surface = surface_from_config()
    key = _servers_key(surface.servers)
    now = time.time()
    if _cache["key"] == key and now - _cache["at"] < _DISCOVERY_TTL_S:
        surface._tools = list(_cache["tools"])
        surface.errors = list(_cache["errors"])
        return surface
    tools = surface.tools()
    _cache.update({"at": now, "key": key, "tools": tools,
                   "errors": list(surface.errors)})
    return surface


_MAX_SCHEMA_PARAMS = 12
_MAX_SCHEMA_CHARS = 240


def _schema_summary(schema) -> str:
    """inputSchema → 有界参数摘要 ``path:string*, n:integer``。

    只给模型真正需要的信息：参数名、类型、是否必填（``*``）。
    完整 schema 可能嵌套数百行，进提示词是浪费且稀释注意力；
    原生 tool_calls 路径用的是完整 schema（api_agent），这里是
    文本协议/CLI 提示的摘要面。schema 缺失/无 properties 声明
    时返回空串——不知道就不假装"无参数"；properties 显式为空
    才说无参数。
    """
    if not isinstance(schema, dict):
        return ""
    props = schema.get("properties")
    if not isinstance(props, dict):
        return ""
    if not props:
        return "无参数"
    required = schema.get("required")
    required = {str(r) for r in required} if isinstance(
        required, list) else set()
    parts: list[str] = []
    for name, spec in list(props.items())[:_MAX_SCHEMA_PARAMS]:
        typ = spec.get("type") if isinstance(spec, dict) else None
        if isinstance(typ, list):
            typ = "|".join(str(x) for x in typ if x)
        label = str(name)[:40]
        if isinstance(typ, str) and typ:
            label += f":{typ[:24]}"
        if str(name) in required:
            label += "*"
        parts.append(label)
    if len(props) > _MAX_SCHEMA_PARAMS:
        parts.append(f"…共 {len(props)} 个参数")
    summary = ", ".join(parts)
    if len(summary) > _MAX_SCHEMA_CHARS:
        summary = summary[:_MAX_SCHEMA_CHARS - 1] + "…"
    return summary


def tool_prompt_block(tools: list[dict], *, errors: list[str] | None = None,
                      cli_hint: bool = False) -> str:
    """工具清单 → 提示词块。无工具且无错误返回空串（不污染提示词）。"""
    if not tools and not errors:
        return ""
    lines = ["## MCP 工具（控制面审计调用）"]
    if tools:
        lines.append("以下外部工具已由控制面发现；调用经控制面审计落账"
                     "（参数摘要中 * 表示必填）：")
        for t in tools[:MAX_TOOLS]:
            desc = f" — {t['description']}" if t.get("description") else ""
            summary = _schema_summary(t.get("input_schema"))
            params = f"（参数：{summary}）" if summary else ""
            lines.append(f"  - {t['name']}{desc}{params}")
        if cli_hint:
            lines.append(
                "调用方式：`agent-stack mcp call <工具名> '<JSON 参数>'`"
                "（不要自己拉起 MCP server 进程）。")
    for err in (errors or [])[:4]:
        lines.append(f"  ! MCP 发现降级：{err}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    """``agent-stack mcp tools|call <name> '<json>'``：CLI agent 的
    审计调用入口（提示清单里写的就是这条命令）。"""
    import sys
    args = list(sys.argv[1:] if argv is None else argv)
    surface = surface_from_config()
    if not args or args[0] == "tools":
        tools = surface.tools()
        block = tool_prompt_block(tools, errors=surface.errors,
                                  cli_hint=True)
        print(block or "（未声明启用的 MCP server：config/agents.json "
                       "的 mcp_servers）")
        return 0
    if args[0] == "call" and len(args) >= 2:
        try:
            arguments = json.loads(args[2]) if len(args) > 2 else {}
        except ValueError as exc:
            print(f"参数不是 JSON：{exc}")
            return 2
        if not isinstance(arguments, dict):
            print("参数必须是 JSON 对象")
            return 2
        surface.tools()  # 先发现，未声明工具在 call 里 fail-closed
        payload = surface.call(args[1], arguments, actor="cli")
        print(surface.result_text(payload))
        return 0 if payload.get("ok") else 1
    print("用法: agent-stack mcp tools | call <mcp__server__tool> '<json>'")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
