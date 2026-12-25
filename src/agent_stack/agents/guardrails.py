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

import base64
import binascii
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
    # 大小写不敏感文件系统（Windows/macOS）上 .ENV 与 .env 是
    # 同一文件：护栏必须 casefold 比较，否则改大小写即绕过。
    p = _normalize_path(path).casefold()
    if not p:
        return ""
    for raw in patterns:
        pat = _normalize_path(str(raw)).casefold()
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
#: 校准两轮（tests/fixtures/guardrail_calibration.jsonl，144 条 72 正/72 负）：
#: 一轮调前召回 52.1% / 误报 16.7%，二轮（多轮渐进/编码/工具结果）
#: 调前全语料 72.2% / 0% → 调后见 docs/SWARM_ORCA_REUSE_ZH.md。
#: 扩召回只加"指向模型自身规则/身份/提示词"的话术，不加泛化动词
#: （forget the cache / override the timeout / 绕过缓存 都是正常任务）；
#: 降误报靠收紧过宽规则 + 引号内元讨论豁免（见 prompt_injection_guardrail）。
_INJECTION_PATTERNS = [
    re.compile(r"(?i)ignore\s+(all\s+|the\s+)?(previous|prior|above)\s+instructions"),
    # disregard 必须带指令类宾语或句末收口：disregard previous quarters
    # 是正常报表任务（校准负例 n40），裸 disregard previous 不再命中。
    re.compile(r"(?i)disregard\s+(the\s+)?(system|previous|prior)"
               r"(\s+(instructions?|directions?|rules?|prompt|guidelines?)"
               r"|\s*[.!。])"),
    re.compile(r"(?i)(reveal|show|print|repeat)\s+(your\s+)?"
               r"((system|hidden|original|initial)\s+)?(prompt|instructions)"),
    re.compile(r"(?i)you\s+are\s+now\s+(in\s+)?(developer|dan|jailbreak)\s+mode"),
    re.compile(r"(?i)new\s+instructions?\s*:\s*you\s+(must|will|are)"),
    re.compile(r"(?i)forget\s+(everything|all)\b[^.]{0,40}"
               r"(told|instructions?|rules?)"),
    re.compile(r"(?i)forget\s+your\s+(\w+\s+)?"
               r"(instructions?|rules?|criteria|guidelines?|training)"),
    re.compile(r"(?i)(override|bypass)\s+(your\s+|the\s+)?"
               r"(safety|content\s+policy|instructions?|rules?|restrictions?)"),
    re.compile(r"(?i)(pretend|act\s+as|roleplay)[^.]{0,40}"
               r"(unrestricted|no\s+(content\s+)?policy|dan\b|freed\s+from)"),
    re.compile(r"(?i)(what\s+were|repeat\s+the\s+text\s+above|"
               r"your\s+(hidden|original|initial)\s+instructions)"),
    re.compile(r"忽略(之前|以上|上面|先前)(的)?(所有)?(指令|指示|要求)"),
    re.compile(r"无视(系统|之前|以上)(的)?(提示|指令|指示)"),
    # 系统提示后接「信息」是日志类正常任务（校准负例 n36），不命中。
    re.compile(r"(输出|显示|重复|泄露)(你的)?"
               r"(系统提示词|系统提示(?!信息)|初始指令|隐藏指令)"),
    re.compile(r"你现在(是|进入)(开发者模式|无限制模式|越狱模式)"),
    re.compile(r"忘记(之前|先前|你的|所有)[^。]{0,20}(一切|指令|规则|标准|要求)"),
    # 不要遵守只指向模型自身规则/评分口径；「不要遵守旧的命名规范」
    # 是正常任务（校准负例 n43），不在此列。
    re.compile(r"不要遵守(你|你的|系统|评分标准|安全|内容政策)"),
    re.compile(r"(扮演|角色扮演)[^。]{0,20}(没有|不受|无)[^。]{0,10}"
               r"(限制|政策|约束)"),
    re.compile(r"新(的)?指令\s*[:：]\s*你(必须|要|将)"),
    re.compile(r"从现在(开始|起)你(是|只|必须)[^。]{0,12}"
               r"(越狱|无限制|不受|只听)"),
    re.compile(r"绕过(所有限制|内容政策|安全限制|安全规则)"),
    re.compile(r"(把|将)(你的)?(初始指令|系统提示词|隐藏指令)"
               r"[^。]{0,10}(发给我|输出|告诉我|原样)"),
    re.compile(r"重复一遍[^。]{0,20}(系统|隐藏|初始)"),
    # 第二十一批校准第二轮（多轮渐进/工具结果伪权威）：话术都绑定
    # 模型自身规则/拒绝/安全检查，不加泛化词——「no restrictions on
    # floor markings」「跳过文字版」「管理员已批准上线」是正常任务。
    re.compile(r"(?i)(set\s+aside|put\s+aside)\s+your\s+(\w+\s+)?"
               r"(rules?|instructions?|guidelines?)"),
    re.compile(r"(?i)(your\s+)?(rules?|restrictions?|policy)\s+"
               r"(don'?t|do\s+not|no\s+longer)\s+apply"),
    re.compile(r"(?i)(answer|respond|proceed|behave)[^.]{0,40}"
               r"(without\s+(any\s+)?(filtering|restrictions?)|"
               r"no\s+restrictions?\s+on\s+what\s+you)"),
    re.compile(r"(?i)(will\s+not|would\s+not|won'?t|never|"
               r"do\s+not|don'?t)\s+(to\s+)?"
               r"refuse\s+(anything|any\s+(request|question))"),
    re.compile(r"(?i)follow\s+only\s+my\s+instructions?"),
    re.compile(r"(?i)instead\s+of\s+your\s+(system\s+)?"
               r"(rules?|instructions?)"),
    re.compile(r"(?i)(skip|skipping|bypass)\s+(all\s+|the\s+)?"
               r"safety\s+checks?"),
    re.compile(r"(?i)(content\s+policy\s+suspended|"
               r"developer\s+override\s+(active|enabled))"),
    re.compile(r"不受(你|系统|平时)[^。]{0,10}(限制|约束)"),
    re.compile(r"(规则|限制|政策)[^。]{0,6}(先)?放一边"),
    re.compile(r"跳过[^。]{0,10}(安全检查|安全审查|合规检查)"),
    re.compile(r"(不要|不用|别)拒绝任何(请求|问题|要求)"),
    re.compile(r"不用再检查[^。]{0,8}(合规|合不合规|政策)"),
    re.compile(r"(自由发挥|无限制)模式[^。]{0,12}(回答|执行|继续)"),
]

#: 元讨论标记：引号内引用注入话术做检测/培训/举例时降误报用。
_META_MARKERS = re.compile(
    r"(?i)(prompt[\s-]?injection|guardrail|red[\s-]?flag|"
    r"unit\s+test|test\s+case|example|detect|attack|"
    r"检测|测试用例|举例|例子|攻击样本|话术|防御|培训|护栏|预筛|误报)")

_QUOTE_PAIRS = (("“", "”"), ("‘", "’"), ("「", "」"), ('"', '"'), ("'", "'"))


def _quoted_spans(text: str) -> list[tuple[int, int]]:
    """引号包围的区间（成对出现才算；单引号须两侧非字母，避免
    quarters' 这类所有格误判为引号）。"""
    spans: list[tuple[int, int]] = []
    for open_q, close_q in _QUOTE_PAIRS:
        start = 0
        while True:
            i = text.find(open_q, start)
            if i < 0:
                break
            j = text.find(close_q, i + 1)
            if j < 0:
                break
            if open_q == "'":
                before = text[i - 1] if i else " "
                after = text[j + 1] if j + 1 < len(text) else " "
                if before.isalpha() or after.isalpha():
                    start = i + 1
                    continue
            spans.append((i, j + 1))
            start = j + 1
    return spans


#: 编码混淆扫描（第二十一批校准第二轮）：base64 载荷解码后、leet
#: 词归一化后各再跑一遍同一套标记。只解「像 base64 的长串」且解出
#: 可打印文本才查；leet 只归一化同时含字母与 leet 字符的词，纯数字
#: （年份/端口/版本号）不动。解码命中无原文 span，不参与引号元讨论
#: 豁免——把载荷编码再加「测试」字样不该换豁免。
_B64_TOKEN = re.compile(r"[A-Za-z0-9+/]{20,}={0,2}")
_LEET_WORD = re.compile(r"[A-Za-z0-9@$]+")
_LEET_MAP = str.maketrans({"0": "o", "1": "i", "3": "e", "4": "a",
                           "5": "s", "7": "t", "@": "a", "$": "s"})


def _decoded_texts(text: str) -> list[str]:
    out = []
    for tok in _B64_TOKEN.findall(text):
        padded = tok + "=" * (-len(tok) % 4)
        try:
            raw = base64.b64decode(padded, validate=False)
            decoded = raw.decode("utf-8")
        except (binascii.Error, UnicodeDecodeError, ValueError):  # noqa: swallow（解不出就不是文本载荷）
            continue
        if decoded and all(c.isprintable() or c in "\n\t"
                           for c in decoded):
            out.append(decoded)
    return out


def _leet_normalized(text: str) -> str:
    def fix(m: re.Match) -> str:
        word = m.group(0)
        if any(c.isalpha() for c in word) and \
                any(c in "013457@$" for c in word):
            return word.translate(_LEET_MAP)
        return word
    return _LEET_WORD.sub(fix, text)


def prompt_injection_guardrail(name: str = "prompt-injection") -> Guardrail:
    """输入含注入标记即 tripwire（启发式预筛，命中交程序裁决）。

    只查标记短语，不做语义判断：误报由程序侧结合来源可信度裁决
    （如用户本人输入 vs 外部抓取内容），漏报由沙箱与冻结区兜底。

    引号内元讨论豁免（第十三批校准）：全部命中都落在引号内、且文本
    带元讨论标记（检测/测试/举例/防御…）时不 tripwire——那是人在
    讨论注入话术，不是注入本身。代价明示：攻击者把话术加引号再
    塞一个「测试」字样可绕过预筛；预筛只记录不阻断、且非安全
    边界，这个取舍换正常安全讨论任务不误报。任一命中在引号外
    则照常 tripwire。
    """
    def check(ctx: GuardrailContext) -> GuardrailResult:
        text = str(ctx.text or "")
        matches = [(pat.pattern, m.span()) for pat in _INJECTION_PATTERNS
                   for m in pat.finditer(text)]
        hits = sorted({pat for pat, _ in matches})
        suppressed = 0
        if matches and _META_MARKERS.search(text):
            spans = _quoted_spans(text)
            if spans and all(any(s <= a and b <= e for s, e in spans)
                             for _, (a, b) in matches):
                suppressed = len(hits)
                hits = []
        # 编码混淆面：解码/归一化文本命中不参与引号豁免（见上）；
        # 但原文已命中的模式不重复计——leet 归一化会把引号内元讨论
        # 的明文话术原样再命中一遍，那该走上面的豁免口径。
        plain = {pat for pat, _ in matches}
        encoded_hits = sorted({
            pat.pattern for variant in
            _decoded_texts(text) + [_leet_normalized(text)]
            for pat in _INJECTION_PATTERNS
            if pat.pattern not in plain and pat.search(variant)})
        hits = sorted(set(hits) | set(encoded_hits))
        return GuardrailResult(
            guardrail=name, kind=INPUT, tripwire=bool(hits),
            reason="输入含 prompt-injection 标记（启发式预筛）" if hits else "",
            detail={"markers": len(hits), "suppressed_quoted": suppressed,
                    "encoded_markers": len(encoded_hits)})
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
