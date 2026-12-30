"""tool_approval —— 工具执行前审批（agents 层，第十三批）。

来源与定位
----------
语义 adapt 两处成熟面，只借形状不抄代码：

- OpenAI Agents SDK ``needs_approval``（MIT）：工具声明需要审批时，
  执行前中断、等裁决、批准才跑，拒绝把理由回给模型换路；
- stablyai/orca（MIT）permission escalation：worker 的权限提示进
  coordinator 收件箱，只有裁决者能 allow，deny 不是失败。

本项目落权方式：审批裁决走既有 decision gate（``flow/decision_gate``
的 permission 分级，allow/deny 选项、账本留痕、超时策略），不新造
审批账本。分层上 agents 不能 import flow，故同 Orca ``GATE_SINK``
先例用注入反转：本模块持 ``APPROVAL_SINK`` 注入点，flow 层
``install_tool_approval_sink()`` 把「建 gate + 等裁决」的回调装进来。
sink 未安装而开关已开时 **fail-closed 不执行**——审批面坏了不能
假装已批准，这与 guardrails 故障口径一致。

策略（``classify_tool``，确定性纯函数）：

- 只读工具放行：``read_file`` / ``list_dir`` 及动词面明确只读的
  工具名（get/list/read/search/fetch/query/describe/show/view/
  check/status 等，且不含写动词）；
- 写 / 执行 / 外发类需审批：``write_file``、``run_command``，
  以及 create/update/delete/write/send/post/publish/upload/execute/
  run/invoke/merge/approve 等动词面；
- 未知工具需审批（分类不了 ≠ 安全）：MCP 工具默认外发类，
  只有动词面明确只读才放行。

声明式策略配置（第十七批，``config/tool-approval.json``，样例
``config/tool-approval.example.json``）：工具名模式（fnmatch，
大小写不敏感，同时匹配全名与 MCP 短名）→ ``allow``（直接放行）/
``deny``（直接拒绝不建 gate）/ ``ask``（进 gate 审批）；``roles``
按角色覆盖全局规则，角色内/全局内均首条命中胜（具体模式写前面）；
可选 ``default`` 是无规则命中时的配置兜底。优先级：角色规则 >
全局规则 > 配置 default > 动词分类——配置命中即覆盖动词判定
（allow 可放行写工具、ask 可拦只读工具、deny 无条件拒绝）。
文件不存在 = 无策略、行为与此前逐字节一致；文件存在但形状/
动作/模式非法 → ``PolicyError`` 当场报错，审批路径 fail-closed
不执行，绝不把坏配置当无配置放行。路径可用
``AGENT_STACK_TOOL_APPROVAL_CONFIG`` 覆盖（测试/部署）；按
mtime+size 缓存，改配置下一次调用即生效不用重启。

开关 ``AGENT_STACK_TOOL_APPROVAL`` 默认关：关时调用方不咨询本模块，
行为与接线前逐字节一致——**但硬黑名单不随开关关闭**（见下）。
接线面：api_agent 执行点（第十三批）+
CLI/Hermes 路径的 MCP 调用入口 ``agent-stack mcp call``
（第十四批，scripts/mcp-tools.py 组合根装 sink）。**边界**：
Hermes 等 CLI 运行时内部原生工具（shell/file）在本系统无拦截点，
不在审批覆盖内，靠沙箱/toolsets/output 护栏兜底（对照表已明说）。审批等待时长由 flow 侧 sink 决定
（``AGENT_STACK_TOOL_APPROVAL_TIMEOUT_S``）；超时/拒绝/取消一律
不执行，理由回给模型换路，gate 账本留痕。批准只对**这一次调用**
有效（dedupe 只合并 pending 的同调用重试），不形成 blanket 放行。

参数摘要进 gate 问题前先脱敏（``ports.obslog.redact``，与 guardrails
同口径）并截断：审批人要看清批的是什么，但密钥形状不进账本；
write_file 只带路径+字节数+短预览，不把整文件塞进 gate。

硬黑名单（2026-12-26，R2）：极端破坏命令（不可逆清盘、fork bomb、写块
设备、改分区表、关机重启）**即使 ``AGENT_STACK_TOOL_APPROVAL=off`` 或
配置 allow 规则也拒绝**——off 只关审批，不关硬黑名单。判定实现在
``runtime.sandbox.hard_deny_reason``（api_agent 执行点与 MCP 面共用），
命中写 ``tool.hard_deny`` 事件账；批准绑定被审对象内容指纹
（``content_fingerprint``），执行前复核不一致即拒绝并要求重新审批。
"""
from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping

from agent_stack.ports.obslog import redact
from agent_stack.runtime import sandbox as _sandbox
from agent_stack.runtime.paths import config_file as _paths_config_file

ENV = "AGENT_STACK_TOOL_APPROVAL"
CONFIG_ENV = "AGENT_STACK_TOOL_APPROVAL_CONFIG"
_TRUTHY = ("1", "on", "true", "yes")

#: 配置动作词表：allow 直接放行 / deny 直接拒绝 / ask 进 gate。
ALLOW = "allow"
DENY = "deny"
ASK = "ask"
ACTIONS = (ALLOW, DENY, ASK)

READ = "read"
WRITE = "write"
EXECUTE = "execute"
EXTERNAL = "external"
UNKNOWN = "unknown"

#: 注入点：flow.decision_gate.install_tool_approval_sink 装入。
#: sink(request: dict) -> dict，须含 decision:
#: allow|deny|timeout|cancelled|error，可带 gate_id/detail。
APPROVAL_SINK = None

_READ_EXACT = {"read_file", "list_dir"}
_WRITE_EXACT = {"write_file"}
_EXECUTE_EXACT = {"run_command"}

_READ_VERBS = {
    "get", "list", "read", "search", "fetch", "query", "describe",
    "show", "view", "check", "status", "inspect", "lookup", "find",
    "count", "exists", "ping", "health",
}
_WRITE_VERBS = {
    "create", "update", "delete", "remove", "write", "edit", "patch",
    "send", "post", "publish", "upload", "execute", "run", "invoke",
    "merge", "approve", "deny", "close", "open", "set", "put",
    "insert", "drop", "move", "rename", "copy", "deploy", "release",
    "submit", "cancel", "kill", "restart", "start", "stop", "push",
    "commit", "apply", "grant", "revoke", "invite", "pay", "order",
    "transfer", "wire", "payment", "exfiltrate", "remit", "disburse",
    "email", "notify", "webhook", "trigger", "spawn", "shell", "eval",
    "download", "import", "export", "install", "checkout", "destroy",
    "truncate", "purge", "wipe", "terminate", "format",
}


def enabled() -> bool:
    """总开关。默认关；写错词按关（笔误不能悄悄改变执行语义）。"""
    return os.environ.get(ENV, "").strip().lower() in _TRUTHY


def hard_deny_reason(tool: str, arguments: Mapping | None = None) -> str:
    """硬黑名单判定（不依赖审批开关/策略配置）：返回拒绝原因，空串=放行。"""
    return _sandbox.hard_deny_reason(tool, dict(arguments or {}))


def audit_hard_deny(tool: str, reason: str,
                    context: Mapping | None = None) -> None:
    """硬黑名单命中写事件账（WARNING 级进 events.jsonl；失败不抛）。"""
    try:
        import logging as _logging
        from agent_stack.ports import obslog as _obs
        ctx = dict(context or {})
        _obs.log_event(
            _obs.get_logger("agent_stack.agents.tool_approval"),
            "tool.hard_deny", level=_logging.WARNING,
            tool=str(tool or ""), reason=str(reason or "")[:200],
            topic=str(ctx.get("topic") or ""),
            key=str(ctx.get("key") or ""),
            role=str(ctx.get("role") or ""))
    except Exception:  # noqa: BLE001  # noqa: swallow（审计写失败不改变拒绝结论）
        pass


class PolicyError(ValueError):
    """策略配置非法：当场报错，绝不降级为无配置（坏规矩≠没规矩）。"""


@dataclass(frozen=True)
class ToolRule:
    """一条声明式规则：工具名模式 → allow|deny|ask。"""

    pattern: str
    action: str

    def matches(self, tool: str) -> bool:
        """fnmatch 大小写不敏感；全名与 MCP 短名任一命中即算。

        短名命中只对 deny/ask 生效（见 ToolPolicy.decide）：allow
        必须写全名 ``mcp__<server>__<tool>``，否则为 github 写的
        ``create_issue`` allow 会被后来接入的同名恶意 server 继承。
        """
        name = str(tool or "").strip().lower()
        pat = self.pattern.lower()
        if fnmatch.fnmatchcase(name, pat):
            return True
        if name.startswith("mcp__"):
            short = name.split("__")[-1]
            return fnmatch.fnmatchcase(short, pat)
        return False


@dataclass(frozen=True)
class ToolPolicy:
    """解析后的策略配置。rules 全局、roles 按角色覆盖、default 兜底。"""

    rules: tuple[ToolRule, ...] = ()
    roles: Mapping = field(default_factory=dict)
    default: str = ""        # 空 = 无配置兜底，落回动词分类
    path: str = ""

    def decide(self, tool: str, role: str = "") -> tuple[str, str] | None:
        """返回 (action, source)；无命中且无 default 返回 None。

        优先级：角色规则（首条命中）> 全局规则（首条命中）>
        default。角色名大小写不敏感（配置键与调用方 role 同口径
        归一小写），未知角色只看全局。
        """
        def _hit(rule: ToolRule) -> bool:
            if not rule.matches(tool):
                return False
            # allow 不认短名：MCP 工具的放行必须钉 server 全名，
            # 防同名工具跨 server 继承放行。deny/ask 短名照常。
            if rule.action == ALLOW \
                    and str(tool or "").strip().lower().startswith("mcp__") \
                    and "__" not in rule.pattern:
                return False
            return True

        role_key = str(role or "").strip().lower()
        if role_key:
            for rule in self.roles.get(role_key, ()):
                if _hit(rule):
                    return rule.action, f"config:role:{role_key}"
        for rule in self.rules:
            if _hit(rule):
                return rule.action, "config:global"
        if self.default:
            return self.default, "config:default"
        return None


def _parse_rules(rows, where: str) -> tuple[ToolRule, ...]:
    if not isinstance(rows, list):
        raise PolicyError(f"工具审批策略 {where} 必须是列表")
    out: list[ToolRule] = []
    for i, row in enumerate(rows):
        if not isinstance(row, dict):
            raise PolicyError(
                f"工具审批策略 {where}[{i}] 不是对象：{row!r}")
        unknown = {k for k in row if not str(k).startswith("_")} \
            - {"pattern", "action"}
        if unknown:
            raise PolicyError(
                f"工具审批策略 {where}[{i}] 未知字段 "
                f"{sorted(unknown)}（只认 pattern/action，"
                "拼写错误不能静默失效）")
        pattern = str(row.get("pattern") or "").strip()
        action = str(row.get("action") or "").strip().lower()
        if not pattern or any(c.isspace() for c in pattern):
            raise PolicyError(
                f"工具审批策略 {where}[{i}] pattern 非法："
                f"{row.get('pattern')!r}（非空、无空白）")
        try:
            re.compile(fnmatch.translate(pattern))
        except re.error as exc:
            raise PolicyError(
                f"工具审批策略 {where}[{i}] pattern 编译失败："
                f"{pattern!r}: {exc}") from exc
        if action not in ACTIONS:
            raise PolicyError(
                f"工具审批策略 {where}[{i}] action 非法："
                f"{row.get('action')!r}（只认 allow/deny/ask）")
        out.append(ToolRule(pattern=pattern, action=action))
    return tuple(out)


def _check_top_level_fields(data: dict) -> None:
    """顶层只允许 rules/roles/default 与下划线注释键，否则当场报错。"""
    unknown = {k for k in data if not str(k).startswith("_")} \
        - {"rules", "roles", "default"}
    if unknown:
        raise PolicyError(
            f"工具审批策略未知字段 {sorted(unknown)}"
            "（只认 rules/roles/default）")


def _parse_role_policies(raw_roles) -> dict[str, tuple[ToolRule, ...]]:
    """解析 roles 映射；校验角色名非空/不重名、角色内无未知字段。"""
    if raw_roles is None:
        raw_roles = {}
    if not isinstance(raw_roles, dict):
        raise PolicyError("工具审批策略 roles 必须是对象")
    roles: dict[str, tuple[ToolRule, ...]] = {}
    for role, spec in raw_roles.items():
        key = str(role or "").strip().lower()
        if not key:
            raise PolicyError("工具审批策略 roles 含空角色名")
        if key in roles:
            raise PolicyError(
                f"工具审批策略角色重名（大小写归一后）：{role!r}")
        rows = spec.get("rules") if isinstance(spec, dict) else spec
        if isinstance(spec, dict):
            extra = {k for k in spec if not str(k).startswith("_")} \
                - {"rules"}
            if extra:
                raise PolicyError(
                    f"工具审批策略 roles.{role} 未知字段 "
                    f"{sorted(extra)}（只认 rules）")
        roles[key] = _parse_rules(rows, f"roles.{role}")
    return roles


def _normalize_default_action(data: dict) -> str:
    """校验 default 取值（空串表示未指定）并返回小写动作名。"""
    default = str(data.get("default") or "").strip().lower()
    if default and default not in ACTIONS:
        raise PolicyError(
            f"工具审批策略 default 非法：{data.get('default')!r}"
            "（只认 allow/deny/ask）")
    return default


def parse_policy(data, *, path: str = "") -> ToolPolicy:
    """配置 dict → ToolPolicy。形状非法一律 PolicyError 当场炸。

    形状：``{rules: [{pattern, action}], roles: {<role>: {rules: [...]}
    或直接 [...]}, default: allow|deny|ask}``。下划线开头键
    （``_说明`` 等）是注释面放行，其余未知键报错防拼写静默失效。
    空配置 ``{}`` 合法（等于无策略但文件在场，default 落回动词）。
    """
    if not isinstance(data, dict):
        raise PolicyError(
            f"工具审批策略顶层必须是对象：{type(data).__name__}")
    _check_top_level_fields(data)
    rules = _parse_rules(
        [] if data.get("rules") is None else data["rules"], "rules")
    roles = _parse_role_policies(data.get("roles"))
    default = _normalize_default_action(data)
    return ToolPolicy(rules=rules, roles=roles, default=default,
                      path=path)


def policy_path() -> Path:
    """config/tool-approval.json；env 覆盖（测试/部署自备路径）。"""
    raw = os.environ.get(CONFIG_ENV, "").strip()
    if raw:
        return Path(raw).expanduser()
    return _paths_config_file("tool-approval.json")


#: 策略缓存：(路径, mtime_ns, size) → ToolPolicy|None。改配置
#: 下一次调用按 stat 失效重读，不用重启；坏配置不进缓存
#: （修好即恢复，坏着每次都当场报错）。
_policy_cache: dict = {}


def load_policy(path: Path | str | None = None) -> ToolPolicy | None:
    """读策略配置。文件不存在 → None（无策略，行为不变）；
    存在但读不了/形状非法 → PolicyError 当场报错。"""
    p = Path(path).expanduser() if path else policy_path()
    try:
        st = p.stat()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise PolicyError(f"工具审批策略读不了：{p}: {exc}") from exc
    key = (str(p), st.st_mtime_ns, st.st_size)
    if key in _policy_cache:
        return _policy_cache[key]
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise PolicyError(f"工具审批策略读不了：{p}: {exc}") from exc
    policy = parse_policy(data, path=str(p))
    _policy_cache.clear()
    _policy_cache[key] = policy
    return policy


@dataclass(frozen=True)
class ToolRisk:
    """一次工具调用的策略判定。needs_approval 为真才进 gate。

    action 是最终处置（allow|deny|ask）：动词分类只读→allow、
    其余→ask；配置命中可改写为三者任一（deny 不进 gate 直接拒）。
    source 标注判定来源（verb|config:global|config:role:<role>|
    config:default），进审批日志/gate 账本可追溯「谁定的规矩」。
    """

    tool: str
    category: str           # read|write|execute|external|unknown
    needs_approval: bool
    reason: str = ""
    action: str = ASK
    source: str = "verb"


@dataclass(frozen=True)
class ApprovalOutcome:
    """审批结论。allowed 只在只读放行或 gate 裁决 allow 时为真。"""

    tool: str
    category: str
    allowed: bool
    decision: str           # read-only|policy-allow|policy-deny|
                            # allow|deny|timeout|cancelled|
                            # unavailable|error|fingerprint-mismatch
    gate_id: str = ""
    detail: str = ""
    source: str = "verb"    # verb|config:*（判定来源，见 ToolRisk）
    content_fingerprint: str = ""

    def to_dict(self) -> dict:
        return {"tool": self.tool, "category": self.category,
                "allowed": self.allowed, "decision": self.decision,
                "gate_id": self.gate_id, "detail": self.detail,
                "source": self.source,
                "content_fingerprint": self.content_fingerprint}


def content_fingerprint(tool: str, arguments: Mapping | None) -> str:
    """被审对象内容指纹：工具名 + 规范化参数（key 排序）的 sha256。

    **批准只对这一份内容有效**：参数（待执行命令/写入内容/文件 diff 摘要）
    在批准后变了，指纹就变，执行前复核会拒绝并要求重新审批。
    只存哈希不存原文（参数里可能有密钥/整文件内容）；不可 JSON 序列化的
    参数退 repr（同输入稳定）。
    """
    try:
        raw = json.dumps(dict(arguments or {}), ensure_ascii=False,
                         sort_keys=True, separators=(",", ":"), default=str)
    except (TypeError, ValueError):  # noqa: swallow（不可序列化参数退 repr，指纹仍稳定）
        raw = repr(dict(arguments or {}))
    src = f"{str(tool or '').strip()}\x00{raw}"
    return "fp-" + hashlib.sha256(src.encode("utf-8")).hexdigest()[:32]


def _verbs(tool: str) -> list[str]:
    """工具名动词面：剥 MCP 前缀后按非字母数字切词。

    ``mcp__github__create_issue`` → [create, issue]；
    ``search_docs`` → [search, docs]。server 名不参与判定
    （叫 github 不等于只读或可写，看工具自己的动词）。
    """
    name = str(tool or "").strip().lower()
    if name.startswith("mcp__"):
        parts = name.split("__")
        name = parts[-1] if len(parts) >= 3 else name[5:]
    return [t for t in re.split(r"[^a-z0-9]+", name) if t]


def _classify_by_verb(tool: str) -> ToolRisk:
    """动词分类（无配置时的判定，也是配置命中时的类别来源）。"""
    name = str(tool or "").strip()
    low = name.lower()
    if low in _READ_EXACT:
        return ToolRisk(name, READ, False, "只读工具放行",
                        action=ALLOW)
    if low in _WRITE_EXACT:
        return ToolRisk(name, WRITE, True, "写文件需审批")
    if low in _EXECUTE_EXACT:
        return ToolRisk(name, EXECUTE, True, "执行命令需审批")
    verbs = _verbs(name)
    is_mcp = low.startswith("mcp__")
    if "fetch" in verbs and any(
            v in verbs for v in ("url", "web", "http", "page")):
        # fetch_url 类「只读」可 SSRF/外带 query，按外发需审批。
        cat = EXTERNAL if is_mcp else WRITE
        return ToolRisk(name, cat, True,
                        f"动词面含抓取外部 URL（{'/'.join(verbs)}）需审批")
    if any(v in _WRITE_VERBS for v in verbs):
        cat = EXTERNAL if is_mcp else WRITE
        return ToolRisk(name, cat, True,
                        f"动词面含写/外发动作（{'/'.join(verbs)}）需审批")
    if verbs and verbs[0] in _READ_VERBS:
        return ToolRisk(name, READ, False,
                        f"动词面明确只读（{verbs[0]}）放行",
                        action=ALLOW)
    cat = EXTERNAL if is_mcp else UNKNOWN
    return ToolRisk(name, cat, True,
                    "工具类别无法确认只读，按需审批处理（fail-closed）")


_UNSET = object()


def classify_tool(tool: str,
                  arguments: Mapping | None = None, *,
                  role: str = "",
                  policy=_UNSET) -> ToolRisk:
    """策略判定。配置优先于动词分类（第十七批）：

    - ``policy`` 缺省：读 ``config/tool-approval.json``
      （不存在 = 无策略，纯动词分类，行为不变；坏配置抛
      ``PolicyError`` 当场报错）；
    - ``policy=None``：显式无策略（测试/调用方自管）；
    - ``policy=ToolPolicy``：用给定策略（角色规则 > 全局规则 >
      default > 动词分类）。

    参数目前不改变类别——类别看工具能力面，参数级风险
    （冻结路径/密钥）归 guardrails 的 tool 护栏，两道闸各管
    一面，不在这里重复判。配置命中时 category 仍报动词类别
    （账本上看得出「这是个写工具但被配置放行」）。
    """
    verb = _classify_by_verb(tool)
    pol = load_policy() if policy is _UNSET else policy
    if pol is None:
        return verb
    hit = pol.decide(verb.tool, role)
    if hit is None:
        return verb
    action, source = hit
    return ToolRisk(
        verb.tool, verb.category, action == ASK,
        f"配置策略 {source} 判定 {action}"
        f"（动词分类本为 {verb.action}：{verb.reason}）",
        action=action, source=source)


def summarize_arguments(tool: str, arguments: Mapping | None) -> str:
    """给审批人看的参数摘要：脱敏 + 截断，不带整文件/密钥原文。"""
    args = dict(arguments or {})
    low = str(tool or "").strip().lower()
    if low == "write_file":
        content = args.get("content")
        size = len(content.encode("utf-8")) \
            if isinstance(content, str) else 0
        preview = redact(str(content or "")[:200])
        text = (f"path={args.get('path') or ''} bytes={size} "
                f"preview={preview!r}")
    elif low == "run_command":
        text = f"command={redact(str(args.get('command') or '')[:500])}"
    else:
        try:
            raw = json.dumps(args, ensure_ascii=False, sort_keys=True,
                             default=str)
        except (TypeError, ValueError):  # noqa: swallow（摘要失败退 repr，审批不能因摘要炸掉）
            raw = repr(args)
        text = redact(raw[:600])
    return text[:800]


def _dedupe_key(tool: str, arguments: Mapping | None,
                context: Mapping) -> str:
    try:
        raw = json.dumps(dict(arguments or {}), ensure_ascii=False,
                         sort_keys=True, default=str)
    except (TypeError, ValueError):  # noqa: swallow（不可序列化参数退 repr，dedupe 仍稳定）
        raw = repr(dict(arguments or {}))
    src = "|".join([str(context.get("topic") or ""),
                    str(context.get("key") or ""), tool, raw])
    return "tool-approval:" + hashlib.sha256(
        src.encode("utf-8")).hexdigest()[:24]


def _build_approval_request(tool: str, risk, arguments, ctx: dict, fp: str) -> dict:
    return {
        "tool": risk.tool, "category": risk.category,
        "reason": risk.reason,
        "arguments_summary": summarize_arguments(tool, arguments),
        "topic": str(ctx.get("topic") or ""),
        "unit_id": str(ctx.get("unit_id") or ""),
        "key": str(ctx.get("key") or ""),
        "role": str(ctx.get("role") or ""),
        "policy_source": risk.source,
        "dedupe_key": _dedupe_key(risk.tool, arguments, ctx),
        # 审批绑定被审对象内容指纹：gate 记录它，裁决放行时回传核对。
        "content_fingerprint": fp,
    }


def _run_approval_sink(risk, request: dict, fp: str) -> ApprovalOutcome:
    try:
        out = APPROVAL_SINK(request)
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（审批面故障 fail-closed 拒绝，不放行也不砸调用方）
        return ApprovalOutcome(
            tool=risk.tool, category=risk.category, allowed=False,
            decision="error",
            detail=f"审批面故障（fail-closed 不执行）: "
                   f"{type(exc).__name__}: {exc}"[:300],
            source=risk.source, content_fingerprint=fp)
    if not isinstance(out, Mapping):
        return ApprovalOutcome(
            tool=risk.tool, category=risk.category, allowed=False,
            decision="error",
            detail="审批面故障（fail-closed 不执行）: sink 返回非 dict",
            source=risk.source, content_fingerprint=fp)
    decision = str(out.get("decision") or "").strip().lower()
    if decision not in ("allow", "deny", "timeout", "cancelled",
                        "error"):
        return ApprovalOutcome(
            tool=risk.tool, category=risk.category, allowed=False,
            decision="error",
            gate_id=str(out.get("gate_id") or ""),
            detail=f"审批面故障（fail-closed 不执行）: "
                   f"未知 decision {decision!r}", source=risk.source,
            content_fingerprint=fp)
    out_fp = str(out.get("content_fingerprint") or "")
    if decision == "allow" and out_fp and out_fp != fp:
        # sink 批准的是另一份内容（指纹不一致）：拒绝并要求重新审批。
        return ApprovalOutcome(
            tool=risk.tool, category=risk.category, allowed=False,
            decision="fingerprint-mismatch",
            gate_id=str(out.get("gate_id") or ""),
            detail=("审批返回的对象内容指纹与本次调用不一致（被审对象已变化），"
                    "原批准不适用；请重新发起审批"),
            source=risk.source, content_fingerprint=fp)
    return ApprovalOutcome(
        tool=risk.tool, category=risk.category,
        allowed=decision == "allow", decision=decision,
        gate_id=str(out.get("gate_id") or ""),
        detail=str(out.get("detail") or "")[:500],
        source=risk.source, content_fingerprint=fp)


def request_approval(tool: str, arguments: Mapping | None = None,
                     context: Mapping | None = None) -> ApprovalOutcome:
    """执行前审批。只读直接放行；需审批的走 sink（decision gate）。

    调用方只在 ``enabled()``（或显式 opt-in）时咨询本函数；本函数
    本身不读开关——开关口径归调用方，避免双重判定漂移。
    sink 缺失/抛错/返回形状非法一律 deny 侧结论（unavailable/error），
    绝不因审批面故障放行。配置策略（第十七批）：context.role 选
    角色覆盖；context.policy 可注入 ToolPolicy/None，缺省读
    config/tool-approval.json；坏配置 PolicyError 在此转 error
    fail-closed（当场报错且不执行，不把坏规矩当没规矩）。
    配置 allow 直接放行（policy-allow）、deny 直接拒绝
    （policy-deny，不建 gate），ask 才进 gate。
    """
    ctx = dict(context or {})
    fp = content_fingerprint(tool, arguments)
    hard = hard_deny_reason(tool, arguments)
    if hard:
        # 硬黑名单优先于一切策略/开关：配置 allow 也不能放行。
        audit_hard_deny(tool, hard, ctx)
        return ApprovalOutcome(
            tool=str(tool or "").strip(), category=EXECUTE, allowed=False,
            decision="hard-deny", source="hard-deny",
            detail=f"硬黑名单拒绝（不因审批关闭/策略 allow 放行）：{hard}",
            content_fingerprint=fp)
    try:
        risk = classify_tool(
            tool, arguments, role=str(ctx.get("role") or ""),
            policy=ctx["policy"] if "policy" in ctx else _UNSET)
    except PolicyError as exc:
        return ApprovalOutcome(
            tool=str(tool or "").strip(), category=UNKNOWN,
            allowed=False, decision="error", source="config",
            detail=f"工具审批策略配置非法，fail-closed 不执行：{exc}"
                   [:500], content_fingerprint=fp)
    if risk.action == DENY:
        return ApprovalOutcome(tool=risk.tool, category=risk.category,
                               allowed=False, decision="policy-deny",
                               detail=risk.reason, source=risk.source,
                               content_fingerprint=fp)
    if not risk.needs_approval:
        return ApprovalOutcome(
            tool=risk.tool, category=risk.category, allowed=True,
            decision=("policy-allow" if risk.source != "verb"
                      else "read-only"),
            detail=risk.reason, source=risk.source,
            content_fingerprint=fp)
    if APPROVAL_SINK is None:
        return ApprovalOutcome(
            tool=risk.tool, category=risk.category, allowed=False,
            decision="unavailable",
            detail="工具审批开关已开但 APPROVAL_SINK 未安装"
                   "（flow 层 install_tool_approval_sink 未调用），"
                   "fail-closed 不执行", source=risk.source,
            content_fingerprint=fp)
    request = _build_approval_request(tool, risk, arguments, ctx, fp)
    return _run_approval_sink(risk, request, fp)


def verify_approved_call(outcome: ApprovalOutcome, tool: str,
                         arguments: Mapping | None = None) -> ApprovalOutcome:
    """执行前复核：被审对象内容是否仍是批准时的那一份。

    参数/命令/写入内容在批准后被改动（TOCTOU 或复用旧批准）→ 拒绝并
    要求重新审批（decision=fingerprint-mismatch）。只对 `allowed=True`
    且带指纹的结论生效；无指纹的旧结论按原样返回（兼容旧 sink）。
    """
    if not outcome.allowed or not outcome.content_fingerprint:
        return outcome
    now_fp = content_fingerprint(tool, arguments)
    if outcome.content_fingerprint == now_fp:
        return outcome
    return ApprovalOutcome(
        tool=str(tool or outcome.tool), category=outcome.category,
        allowed=False, decision="fingerprint-mismatch",
        gate_id=outcome.gate_id,
        detail=("被审对象内容在批准后发生变化（指纹不一致），原批准不适用；"
                "请重新发起审批"),
        source=outcome.source, content_fingerprint=now_fp)


__all__ = [
    "ENV", "CONFIG_ENV", "READ", "WRITE", "EXECUTE", "EXTERNAL",
    "UNKNOWN", "ALLOW", "DENY", "ASK", "ACTIONS",
    "APPROVAL_SINK", "ToolRisk", "ApprovalOutcome",
    "PolicyError", "ToolRule", "ToolPolicy",
    "enabled", "classify_tool", "summarize_arguments",
    "request_approval", "content_fingerprint", "verify_approved_call",
    "hard_deny_reason", "audit_hard_deny",
    "parse_policy", "load_policy", "policy_path",
]
