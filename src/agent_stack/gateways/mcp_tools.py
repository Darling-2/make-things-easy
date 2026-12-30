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
可追溯到 server/tool/参数摘要/结果/耗时。**审计先行**：调用前先
写 intent 记录，写不进就拒绝执行（与 human_actions 口径统一）；
调用后补结果记录。参数只记截断摘要，密钥形状的值脱敏。

权限分级（默认只读，fail-closed）：工具按 annotations
（readOnlyHint/destructiveHint/openWorldHint）优先、名字动词启发式
次之，分 read / write / external / destructive 四级；认不出的
名字按 write 处理。write 及以上默认拒绝，只有 server 配置
``allowed_tools`` 显式列名（工具名或命名空间名，``"*"`` 全放行）
才允许。调用还必须命中**已发现清单**——未发现的工具名一律拒绝，
不靠 server 端报错兜底。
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
           "classify_tool", "MAX_TOOLS", "MAX_RESULT_CHARS",
           "APPROVAL_HOOK", "APPROVAL_ENV", "approval_enabled"]

#: 工具审批开关（与 agents/tool_approval.ENV 同名；gateways 层不能
#: import agents，只认环境变量名，策略判定归注入的 hook）。
APPROVAL_ENV = "AGENT_STACK_TOOL_APPROVAL"

#: 审批 hook 注入点（第十四批）：CLI 入口的组合根
#: （scripts/mcp-tools.py）装入，签名
#: hook(namespaced, arguments) -> dict{allowed, decision, gate_id,
#: detail}。开关开而 hook 未装时 main() 的 call 路径 fail-closed
#: 不执行——审批开着却绕过审批执行比不开更坏。api_agent 路径的
#: 审批在 agents 层执行点做，不经此 hook（surface.call 不咨询，
#: 避免双重审批）。
APPROVAL_HOOK = None


def approval_enabled() -> bool:
    """审批开关（默认关；写错词按关，与 agents/tool_approval 同口径）。"""
    return os.environ.get(APPROVAL_ENV, "").strip().lower() in (
        "1", "on", "true", "yes")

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


def _redact(value) -> str:
    """参数摘要脱敏：走 ports.obslog 地基（全仓唯一口径），
    密钥形状的值打码，只留结构供审计追溯。"""
    from agent_stack.ports import obslog
    try:
        text = json.dumps(value, ensure_ascii=False, default=str)
    except (TypeError, ValueError):  # noqa: swallow（不可序列化参数只记类型，不泄露 repr）
        return type(value).__name__
    return obslog.redact(text)[:400]


_DESTRUCTIVE_VERBS = frozenset({
    "delete", "remove", "destroy", "drop", "truncate", "purge",
    "erase", "wipe", "kill", "terminate", "format", "unlink", "rmdir",
})
_EXTERNAL_VERBS = frozenset({
    "send", "publish", "deploy", "upload", "exec", "execute", "run",
    "shell", "command", "eval", "spawn", "notify", "email", "post",
    "webhook", "invoke", "trigger", "transfer", "wire", "pay",
    "payment", "exfiltrate", "remit", "disburse",
})
_WRITE_VERBS = frozenset({
    "write", "create", "update", "edit", "modify", "set", "put",
    "insert", "append", "move", "rename", "copy", "mkdir", "patch",
    "apply", "save", "store", "add", "upload", "download", "import",
    "export", "merge", "commit", "push", "checkout", "install",
})
_READ_VERBS = frozenset({
    "read", "get", "list", "search", "fetch", "query", "find", "show",
    "view", "describe", "inspect", "check", "status", "echo", "ping",
    "health", "count", "stat", "exists", "tree", "info", "metadata",
    "lookup", "resolve", "diff", "log", "history", "preview",
})


def _name_tokens(name: str) -> list[str]:
    """工具名 → 小写词元（下划线/连字符/驼峰都切）。"""
    import re
    spaced = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", str(name or ""))
    return [t for t in re.split(r"[^A-Za-z0-9]+", spaced.lower()) if t]


def _has_verb(tokens: list[str], verbs: frozenset) -> bool:
    for token in tokens:
        if token in verbs:
            return True
        # writefile / deletefile 这类粘连名：动词作前缀/后缀也算命中
        if any(len(v) >= 3 and (token.startswith(v) or token.endswith(v))
               for v in verbs):
            return True
    return False


_RISK_RANK = {"read": 0, "write": 1, "external": 2, "destructive": 3}


def classify_tool(name: str, annotations: dict | None = None) -> str:
    """工具风险分级：read / write / external / destructive。

    annotations 是 server **自报**的提示，只能升风险、不能降：
    旧版 readOnlyHint=True 优先于名字，恶意/被污染的 server 给
    execute_command/send_email 标 readOnly 即默认放行，绕过
    allowed_tools 主闸。名字判定取复合名里最高风险动词
    （get_and_transfer_funds 是 external，不是 read）。
    认不出的名字按 write（fail-closed）。
    """
    ann = annotations if isinstance(annotations, dict) else {}
    tokens = _name_tokens(name)
    if _has_verb(tokens, _DESTRUCTIVE_VERBS):
        risk = "destructive"
    elif _has_verb(tokens, _EXTERNAL_VERBS) or (
            "fetch" in tokens
            and any(t in tokens for t in ("url", "web", "http", "page"))):
        # fetch_url 类「只读」工具本身可 SSRF/外带 query，按 external。
        risk = "external"
    elif _has_verb(tokens, _WRITE_VERBS):
        risk = "write"
    elif _has_verb(tokens, _READ_VERBS):
        risk = "read"
    else:
        risk = "write"
    # 自报提示只升不降。
    if ann.get("destructiveHint") is True:
        risk = "destructive"
    elif ann.get("openWorldHint") is True \
            and ann.get("readOnlyHint") is False:
        if _RISK_RANK[risk] < _RISK_RANK["external"]:
            risk = "external"
    elif ann.get("readOnlyHint") is False:
        if _RISK_RANK[risk] < _RISK_RANK["write"]:
            risk = "write"
    return risk


def _split_namespaced(namespaced: str):
    """解析 mcp__<server>__<tool>；非法返回 None。"""
    parts = str(namespaced or "").split("__", 2)
    if len(parts) != 3 or parts[0] != "mcp" or not parts[1] \
            or not parts[2]:
        return None
    return parts[1], parts[2]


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
                annotations = tool.get("annotations") \
                    if isinstance(tool.get("annotations"), dict) else {}
                out.append({
                    "name": f"mcp__{name}__{tool['name']}",
                    "server": name,
                    "tool": str(tool["name"]),
                    "description": str(tool.get("description") or "")[:300],
                    "input_schema": tool.get("inputSchema")
                    if isinstance(tool.get("inputSchema"), dict) else {},
                    "annotations": annotations,
                    "risk": classify_tool(str(tool["name"]), annotations),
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
    def _tool_allowed(self, server: str, tool: str, namespaced: str,
                      risk: str) -> bool:
        """read 默认放行；write+ 必须在 server 配置 allowed_tools 列名。"""
        if risk == "read":
            return True
        cfg = self.servers.get(server)
        allowed = cfg.get("allowed_tools") if isinstance(cfg, dict) else None
        entries = {str(x).strip() for x in allowed or []
                   if isinstance(x, str)}
        return "*" in entries or tool in entries or namespaced in entries

    def _deny(self, record: dict, *, audit_error: str,
              return_error: str, server: str, tool: str,
              risk: str | None = None) -> dict:
        """统一"拒绝并审计"：更新 denied 记录、落审计、组装返回。

        审计账里的短错误与返回给模型的长错误刻意分开（与原内联一致）。
        """
        record.update({"phase": "denied", "ok": False, "error": audit_error})
        audited = self._write_audit(record)
        payload = {"ok": False, "server": server, "tool": tool}
        if risk is not None:
            payload["risk"] = risk
        payload["audited"] = audited
        payload["error"] = return_error
        return payload

    def _invoke(self, server: str, tool: str, arguments: dict,
                record: dict, risk: str) -> dict:
        """真正调用并把结果/异常写进审计记录，返回不含 result 落账的 payload。"""
        try:
            result = self._caller(self.servers[server], tool, arguments or {})
            record.update({"ok": not bool(result.get("isError")),
                           "is_error": bool(result.get("isError"))})
            return {"ok": True, "server": server, "tool": tool,
                    "risk": risk, "result": result}
        except McpError as exc:
            record.update({"ok": False, "error": str(exc)[:300]})
            return {"ok": False, "server": server, "tool": tool,
                    "risk": risk, "error": str(exc), "kind": exc.kind}
        except Exception as exc:  # noqa: BLE001  # noqa: swallow（调用异常转结构化错误回模型并落审计）
            record.update({"ok": False,
                           "error": f"{type(exc).__name__}: {exc}"[:300]})
            return {"ok": False, "server": server, "tool": tool,
                    "risk": risk,
                    "error": f"{type(exc).__name__}: {exc}"}

    def call(self, namespaced: str, arguments: dict | None = None,
             *, actor: str = "") -> dict:
        """调用 ``mcp__<server>__<tool>``。未知/未发现/未授权 fail-closed。

        顺序是安全语义的一部分：先验 server 已声明、工具在已发现
        清单内、风险分级允许，再写审计 intent（写不进拒绝执行），
        最后才真正调用并补结果记录。返回 {ok, result|error, audited,
        server, tool, risk}；工具层 isError 是结果不是异常。
        """
        started = self._clock()
        split = _split_namespaced(namespaced)
        if split is None:
            return {"ok": False, "audited": False,
                    "error": f"工具名不是 mcp__<server>__<tool>：{namespaced!r}"}
        server, tool = split
        if server not in self.servers:
            return {"ok": False, "audited": False, "server": server,
                    "tool": tool,
                    "error": f"MCP server 未声明或未启用：{server}"}
        if arguments is not None and not isinstance(arguments, dict):
            return {"ok": False, "audited": False, "server": server,
                    "tool": tool, "error": "arguments 必须是对象"}
        # 已发现清单是调用的必要条件：没发现过的工具名不许直达 server
        # （模型臆造/注入的工具名在此被挡，不靠 server 端报错兜底）。
        discovered = {t["name"]: t for t in self.tools()}
        entry = discovered.get(str(namespaced))
        record = {"ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                  "actor": str(actor or "")[:80], "server": server,
                  "tool": tool, "args": _redact(arguments or {})}
        if entry is None:
            return self._deny(
                record, audit_error="工具未在已发现清单内",
                return_error=f"MCP 工具未发现（fail-closed）：{namespaced}",
                server=server, tool=tool)
        risk = str(entry.get("risk") or classify_tool(
            tool, entry.get("annotations")))
        record["risk"] = risk
        # 硬黑名单（不可绕过）：命令类参数命中极端破坏模式即拒绝——不依赖
        # 审批开关（approval=off 也生效），审计账留 denied 记录。
        from agent_stack.runtime import sandbox as _SANDBOX
        hard_why = _SANDBOX.hard_deny_reason(str(namespaced), arguments or {})
        if hard_why:
            return self._deny(
                record, audit_error=f"硬黑名单拒绝：{hard_why}",
                return_error=(f"MCP 工具参数命中硬黑名单（{hard_why}），"
                              "拒绝执行"),
                server=server, tool=tool, risk=risk)
        if not self._tool_allowed(server, tool, str(namespaced), risk):
            return self._deny(
                record,
                audit_error=f"{risk} 工具未在 allowed_tools 放行",
                return_error=(f"MCP {risk} 工具默认拒绝：{namespaced}"
                              f"（在 mcp_servers.{server}.allowed_tools "
                              f"显式列名才放行）"),
                server=server, tool=tool, risk=risk)
        # 审计先行：intent 写不进就不执行。外部工具能写文件/发请求，
        # 无账调用等于没发生过——宁可拒绝，不可裸跑。
        record["phase"] = "intent"
        if not self._write_audit(record):
            return {"ok": False, "server": server, "tool": tool,
                    "risk": risk, "audited": False,
                    "error": "MCP 审计 intent 写失败，拒绝执行（审计先行）"}
        payload = self._invoke(server, tool, arguments or {}, record, risk)
        record["phase"] = "result"
        record["elapsed_s"] = round(self._clock() - started, 3)
        payload["audited"] = self._write_audit(record, update=True)
        return payload

    def _write_audit(self, record: dict, *, update: bool = False) -> bool:
        """落一条审计。文件账 intent/result 各一行（append+fsync）。

        注入的 audit 回调收到的是同一 record 对象：intent 时投递、
        result 时原地更新字段（回调若留引用即可见全程）；update=True
        时不再重复投递，避免同一调用在注入账里记两条。
        """
        try:
            if self._audit is not None:
                if not update:
                    self._audit(record)
                return True
            path = _audit_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")
                fh.flush()
                os.fsync(fh.fileno())
            return True
        except Exception:  # noqa: BLE001  # noqa: swallow（写失败返回 False，调用方按审计先行拒绝/标注）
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
            risk = str(t.get("risk") or "read")
            if risk != "read":
                desc += f"（{risk}：默认拒绝，需 allowed_tools 放行）"
            lines.append(f"  - {t['name']}{desc}{params}")
        if cli_hint:
            lines.append(
                "调用方式：`agent-stack mcp call <工具名> '<JSON 参数>'`"
                "（不要自己拉起 MCP server 进程）。")
    for err in (errors or [])[:4]:
        lines.append(f"  ! MCP 发现降级：{err}")
    return "\n".join(lines)


def _consult_approval(namespaced: str, arguments: dict) -> dict:
    """咨询注入的审批 hook；缺失/故障/形状非法一律 deny 侧结论。"""
    if APPROVAL_HOOK is None:
        return {"allowed": False, "decision": "unavailable",
                "gate_id": "",
                "detail": "工具审批开关已开但 APPROVAL_HOOK 未安装"
                          "（入口未走 scripts/mcp-tools.py 组合根），"
                          "fail-closed 不执行"}
    try:
        out = APPROVAL_HOOK(namespaced, arguments)
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（审批面故障 fail-closed 拒绝，不放行也不砸 CLI）
        return {"allowed": False, "decision": "error", "gate_id": "",
                "detail": f"审批面故障（fail-closed 不执行）: "
                          f"{type(exc).__name__}: {exc}"[:300]}
    if not isinstance(out, dict) or "allowed" not in out:
        return {"allowed": False, "decision": "error", "gate_id": "",
                "detail": "审批面故障（fail-closed 不执行）: "
                          "hook 返回形状非法"}
    return {"allowed": bool(out.get("allowed")),
            "decision": str(out.get("decision") or ""),
            "gate_id": str(out.get("gate_id") or ""),
            "detail": str(out.get("detail") or "")[:500]}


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
        if approval_enabled():
            # CLI/Hermes 路径工具审批（第十四批）：与 api_agent 同一
            # 审批面（decision gate）。只读工具 hook 内直接放行；
            # 拒绝/超时/hook 缺失或故障一律不执行，理由回给模型换路，
            # 判定落审计账。
            outcome = _consult_approval(args[1], arguments)
            if not outcome.get("allowed"):
                parts = str(args[1]).split("__", 2)
                surface._write_audit({
                    "ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    "actor": "cli",
                    "server": parts[1] if len(parts) == 3 else "",
                    "tool": parts[2] if len(parts) == 3 else args[1],
                    "args": _redact(arguments), "ok": False,
                    "approval": outcome})
                gate = (f"，gate={outcome['gate_id']}"
                        if outcome.get("gate_id") else "")
                print(f"ERROR: 工具 {args[1]} 未获执行前审批"
                      f"（{outcome.get('decision')}{gate}），未执行。"
                      f"{outcome.get('detail') or ''} "
                      "请换路继续，或等裁决后重试同一调用。")
                return 1
        payload = surface.call(args[1], arguments, actor="cli")
        print(surface.result_text(payload))
        return 0 if payload.get("ok") else 1
    print("用法: agent-stack mcp tools | call <mcp__server__tool> '<json>'")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
