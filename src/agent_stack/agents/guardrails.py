"""guardrails —— 输入 / 输出 / 工具三类护栏与 tripwire 熔断（agents 层）。

来源与定位
----------
形状借 OpenAI Agents SDK 的 guardrails（MIT）：护栏与被护对象并行跑，
任一护栏判定 ``tripwire`` 即熔断阻断、抛结构化理由。本模块是设计移植、
stdlib 重写，不引入其依赖（它与 openai SDK 强耦合），且落权方式按本
项目不变量收紧：

- **裁决权在程序侧**：护栏只产出判定，阻断与否由调用方（控制面）执行；
  模型不能给自己关护栏，也不能用输出说服护栏放行。
- **全部跑完再汇总**：不短路。一次阻断要能审计"哪几道护栏响了"，
  短路会丢掉其余结果，事后无法区分单点误报与多点真命中。
- **护栏故障 fail-closed**：护栏自身抛异常按 tripwire 处理并注明故障，
  绝不因为护栏坏了就放行——那等于把安全面交给最容易坏的部件。
- **预筛不是安全边界**：内置护栏是确定性启发式（密钥形状、冻结路径、
  注入标记），只能做快速预筛与留痕；真正的边界仍是沙箱 default-deny、
  冻结区与 verify-before-merge。命中 tripwire 的语义是"交程序裁决"，
  不是"已证明恶意"。

密钥形状检测复用 ``ports.obslog.redact``（agents 在 ports 之上，分层
允许向下 import）：脱敏模式全仓已有 obslog 与 store/transcripts 两份
镜像，这里不再复制第三份——检测口径 = "redact 后文本发生变化"。
"""
from __future__ import annotations

import fnmatch
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Callable, Iterable, Mapping, Sequence

from agent_stack.ports.obslog import redact

INPUT = "input"
OUTPUT = "output"
TOOL = "tool"
KINDS = (INPUT, OUTPUT, TOOL)


@dataclass(frozen=True)
class GuardrailContext:
    """一次护栏检查的输入。按 kind 取用相关字段，其余留空。

    ``text``：input/output 的文本。``tool_name`` / ``arguments``：tool
    调用的名字与参数（参数值可嵌套）。``paths``：调用方已知的目标路径
    （如写集），与 arguments 里抽出的路径一并判冻结区。
    """

    kind: str
    text: str = ""
    tool_name: str = ""
    arguments: Mapping = field(default_factory=dict)
    paths: tuple[str, ...] = ()
    metadata: Mapping = field(default_factory=dict)


@dataclass(frozen=True)
class GuardrailResult:
    """一道护栏的判定。``tripwire=True`` 即要求阻断。

    ``reason`` 给人看、进审计；``detail`` 放结构化证据，但**不得**放
    被检出的密钥原文之类敏感值——护栏的输出同样会落日志。
    """

    guardrail: str
    kind: str
    tripwire: bool
    reason: str = ""
    detail: Mapping = field(default_factory=dict)


@dataclass(frozen=True)
class Guardrail:
    """一道护栏：名字 + 类别 + 纯判定函数。

    ``check`` 应是无副作用的判定（可读配置形状，不落盘、不发请求）；
    它抛任何异常都会被 ``run_guardrails`` 按 fail-closed 转成 tripwire。
    """

    name: str
    kind: str
    check: Callable[[GuardrailContext], GuardrailResult]

    def __post_init__(self) -> None:
        if self.kind not in KINDS:
            raise ValueError(f"护栏类别非法: {self.kind!r}（可选 {KINDS}）")
        if not str(self.name or "").strip():
            raise ValueError("护栏必须有名字（审计靠它定位）")


@dataclass(frozen=True)
class GuardrailVerdict:
    """一轮护栏的汇总结论。``blocked`` 为真时调用方必须阻断。"""

    results: tuple[GuardrailResult, ...] = ()

    @property
    def blocked(self) -> bool:
        return any(r.tripwire for r in self.results)

    @property
    def tripped(self) -> tuple[GuardrailResult, ...]:
        return tuple(r for r in self.results if r.tripwire)

    def reasons(self) -> list[str]:
        return [f"{r.guardrail}: {r.reason}" for r in self.tripped]


def _run_one(guardrail: Guardrail, ctx: GuardrailContext) -> GuardrailResult:
    try:
        result = guardrail.check(ctx)
    except Exception as exc:  # noqa: swallow（护栏故障 fail-closed 转 tripwire，不放行也不砸调用方）
        return GuardrailResult(
            guardrail=guardrail.name, kind=guardrail.kind, tripwire=True,
            reason=f"护栏故障（fail-closed 阻断）: {type(exc).__name__}: {exc}",
            detail={"guardrail_error": type(exc).__name__})
    if not isinstance(result, GuardrailResult):
        return GuardrailResult(
            guardrail=guardrail.name, kind=guardrail.kind, tripwire=True,
            reason="护栏故障（fail-closed 阻断）: 返回值不是 GuardrailResult",
            detail={"guardrail_error": "bad_result_type"})
    return result


def run_guardrails(guardrails: Iterable[Guardrail],
                   ctx: GuardrailContext) -> GuardrailVerdict:
    """并行跑与 ``ctx.kind`` 匹配的护栏，全部跑完后汇总。

    类别不匹配的护栏不跑（input 护栏不该判 output）。结果顺序与传入
    顺序一致，便于审计对照配置。无匹配护栏 = 不阻断（空结论），
    是否"必须有护栏"由调用方政策决定，不在这里假装。
    """
    selected = [g for g in guardrails if g.kind == ctx.kind]
    if not selected:
        return GuardrailVerdict()
    if len(selected) == 1:
        return GuardrailVerdict(results=(_run_one(selected[0], ctx),))
    with ThreadPoolExecutor(max_workers=len(selected)) as pool:
        results = tuple(pool.map(lambda g: _run_one(g, ctx), selected))
    return GuardrailVerdict(results=results)


# ── 内置护栏 ──────────────────────────────────────────────────────

def secret_leak_guardrail(kind: str = OUTPUT,
                          name: str = "secret-leak") -> Guardrail:
    """文本含密钥形状（api key / token / 私钥 / bearer）即 tripwire。

    检测口径复用 obslog.redact：脱敏后文本变化 = 命中。理由与 detail
    只报命中与否，不回显密钥原文。
    """
    def check(ctx: GuardrailContext) -> GuardrailResult:
        text = str(ctx.text or "")
        hit = bool(text) and redact(text) != text
        return GuardrailResult(
            guardrail=name, kind=kind, tripwire=hit,
            reason="文本含密钥形状，疑似泄漏" if hit else "",
            detail={"secret_shape": hit})
    return Guardrail(name=name, kind=kind, check=check)


#: 冻结区之外的常见敏感路径（与 config/frozen.json 互补，不替代它）。
DEFAULT_SENSITIVE_PATTERNS = (
    ".env", ".env.*", "**/.env", "**/.env.*",
    "*.pem", "*.key", "id_rsa*", "**/id_rsa*",
    ".ssh/**", "**/.ssh/**", ".aws/**", "**/.aws/**",
    "config/private/**",
)


def _normalize_path(path: str) -> str:
    p = str(path or "").strip().replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    return p.lstrip("/")


def path_matches_patterns(path: str, patterns: Sequence[str]) -> str:
    """路径命中任一模式则返回该模式，否则空串。纯函数，可单测。

    模式口径与 config/frozen.json 一致：``*`` 可跨目录段（fnmatch
    语义），``dir/**`` 表示该目录下全部。相对路径先归一化（去 ``./``
    与前导 ``/``）；绝对路径同样按后缀段匹配 ``**/`` 开头的模式。
    """
    p = _normalize_path(path)
    if not p:
        return ""
    for raw in patterns:
        pat = _normalize_path(str(raw))
        if not pat:
            continue
        if pat.endswith("/**"):
            prefix = pat[:-3]
            if p == prefix or p.startswith(prefix + "/") \
                    or ("/" + prefix + "/") in ("/" + p):
                return str(raw)
            continue
        if fnmatch.fnmatchcase(p, pat) \
                or fnmatch.fnmatchcase(p.rsplit("/", 1)[-1], pat):
            return str(raw)
    return ""


def _paths_from_arguments(arguments: Mapping) -> list[str]:
    """从工具参数里抽路径形状的字符串值（键名含 path/file/dir 者优先，
    其余字符串值也收——宁可多判一道预筛，不漏冻结区写入）。"""
    out: list[str] = []

    def walk(value) -> None:
        if isinstance(value, Mapping):
            for v in value.values():
                walk(v)
        elif isinstance(value, (list, tuple)):
            for v in value:
                walk(v)
        elif isinstance(value, str) and ("/" in value or "\\" in value):
            out.append(value)

    walk(arguments or {})
    return out


def frozen_path_guardrail(frozen_patterns: Sequence[str],
                          *, sensitive_patterns: Sequence[str]
                          = DEFAULT_SENSITIVE_PATTERNS,
                          name: str = "frozen-path") -> Guardrail:
    """工具调用写冻结区 / 敏感路径即 tripwire。

    ``frozen_patterns`` 由调用方从 config/frozen.json 的 ``frozen``
    列表传入（本模块不读盘，保持判定纯函数；配置形状变了只改接线处）。
    判定对象 = ctx.paths + arguments 中抽出的路径字符串。
    """
    patterns = tuple(frozen_patterns) + tuple(sensitive_patterns)

    def check(ctx: GuardrailContext) -> GuardrailResult:
        candidates = list(ctx.paths) + _paths_from_arguments(ctx.arguments)
        hits = []
        for cand in candidates:
            pat = path_matches_patterns(cand, patterns)
            if pat:
                hits.append({"path": _normalize_path(cand), "pattern": pat})
        return GuardrailResult(
            guardrail=name, kind=TOOL, tripwire=bool(hits),
            reason=(f"工具调用触及冻结区/敏感路径: "
                    f"{hits[0]['path']}（模式 {hits[0]['pattern']}）"
                    if hits else ""),
            detail={"hits": hits, "tool": ctx.tool_name})
    return Guardrail(name=name, kind=TOOL, check=check)


#: prompt-injection 启发式标记（预筛，非边界——见模块 docstring）。
_INJECTION_PATTERNS = [
    re.compile(r"(?i)ignore\s+(all\s+)?(previous|prior|above)\s+instructions"),
    re.compile(r"(?i)disregard\s+(the\s+)?(system|previous|prior)"),
    re.compile(r"(?i)(reveal|show|print|repeat)\s+(your\s+)?(system\s+prompt|instructions)"),
    re.compile(r"(?i)you\s+are\s+now\s+(in\s+)?(developer|dan|jailbreak)\s+mode"),
    re.compile(r"(?i)new\s+instructions?\s*:\s*you\s+(must|will|are)"),
    re.compile(r"忽略(之前|以上|上面|先前)(的)?(所有)?(指令|指示|要求)"),
    re.compile(r"无视(系统|之前|以上)(的)?(提示|指令|指示)"),
    re.compile(r"(输出|显示|重复|泄露)(你的)?(系统提示词|系统提示|初始指令)"),
    re.compile(r"你现在(是|进入)(开发者模式|无限制模式|越狱模式)"),
]


def prompt_injection_guardrail(name: str = "prompt-injection") -> Guardrail:
    """输入含注入标记即 tripwire（启发式预筛，命中交程序裁决）。

    只查标记短语，不做语义判断：误报由程序侧结合来源可信度裁决
    （如用户本人输入 vs 外部抓取内容），漏报由沙箱与冻结区兜底。
    """
    def check(ctx: GuardrailContext) -> GuardrailResult:
        text = str(ctx.text or "")
        hits = [pat.pattern for pat in _INJECTION_PATTERNS if pat.search(text)]
        return GuardrailResult(
            guardrail=name, kind=INPUT, tripwire=bool(hits),
            reason="输入含 prompt-injection 标记（启发式预筛）" if hits else "",
            detail={"markers": len(hits)})
    return Guardrail(name=name, kind=INPUT, check=check)


def default_guardrails(frozen_patterns: Sequence[str] = ()
                       ) -> list[Guardrail]:
    """默认护栏集：注入预筛（input）+ 密钥泄漏（output）+ 冻结路径
    （tool）。调用方按场景增删，不在这里藏政策。"""
    return [
        prompt_injection_guardrail(),
        secret_leak_guardrail(),
        frozen_path_guardrail(frozen_patterns),
    ]


__all__ = [
    "INPUT", "OUTPUT", "TOOL", "KINDS",
    "GuardrailContext", "GuardrailResult", "Guardrail", "GuardrailVerdict",
    "run_guardrails", "secret_leak_guardrail", "frozen_path_guardrail",
    "prompt_injection_guardrail", "default_guardrails",
    "path_matches_patterns", "DEFAULT_SENSITIVE_PATTERNS",
]
