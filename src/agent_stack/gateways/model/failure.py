"""模型失败证据分类 —— 从上游的一句话里提取可执行事实。

为什么要有这个模块
------------------
2026-12-26 的排查里，同一个失败在三条路上被三套正则各判一次：
  · `policy.fail()` 认 `429` / `cool=N` / `resets in 6 min`；
  · `session.py` 认 `_UPSTREAM_MARKS`（不含 timeout / deadline）；
  · `gateway.py` 只看 HTTP 状态码。
结果是两种相反的错误同时存在：
  · 一个**临时 429** 被会话层当成"这家死了"：立刻 `exclude_family` 换模型、
    换供应商，上下文缓存全部重放；
  · 一个**真的没有响应**（挂起/超时）却没有任何一处认得出来，既不记失败，
    也不冷却，下一次继续撞。

这里只做一件事：把一次失败（状态码 + 文本）归成一个稳定类别，并解析出
上游自己说的时间。**判断只来自真实证据，不来自 pid、TTL 快照或猜测。**

边界
----
纯函数、零依赖、不读写磁盘、不发请求；可以被 policy / session / gateway
同时 import，不会成环。它不决定"要不要换模型"——那是调用方的预算与
会话规则；它只回答"这是哪一种失败、该等多久"。

坏了怎么办
----------
分类不出来一律 `UNKNOWN`（调用方按原有保守路径处理），绝不把普通任务
报错猜成上游故障（那会把健康的模型打进冷却）。
"""
from __future__ import annotations

import re
from dataclasses import dataclass

#: 限流：等一等通常就好；**不是模型死了**。
RATE_LIMITED = "rate_limited"
#: 额度/计费见底：换一家或等重置窗口；同一家立即重试没有意义。
QUOTA = "quota"
#: 凭据坏：401/403 且不含额度措辞。
AUTH = "auth"
#: 模型在下游不存在/已下线。
GONE = "gone"
#: 真没有响应：超时、连上不返回、无首 token。
UNRESPONSIVE = "unresponsive"
#: 上游忙/过载：503/529、"overloaded"、"high demand"。
OVERLOADED = "overloaded"
#: 传输层断连/DNS/502/5xx：可能换个通道就好。
TRANSPORT = "transport"
#: rc=0 但复述垃圾（整段音频标签/消费版推广文案）：由调用方显式传入。
GARBAGE = "garbage"
#: 上下文/请求体超长：应当压缩或裁剪输入，**不是模型故障**。
CONTEXT_OVERFLOW = "context_overflow"
#: 认不出来：可能是任务自身的失败，**不应当记到模型头上**。
UNKNOWN = "unknown"

#: 等一等可能自己好的类别（同模型重试/等待优先于换模型）。
TRANSIENT = frozenset({RATE_LIMITED, OVERLOADED, TRANSPORT, UNRESPONSIVE})
#: 换一家/换模型才可能好的硬证据。
HARD = frozenset({QUOTA, AUTH, GONE, GARBAGE})
#: 有资格作为"上游/供给失败"落账的类别；UNKNOWN 不算。
SUPPLY_KINDS = frozenset({RATE_LIMITED, QUOTA, AUTH, GONE, UNRESPONSIVE,
                          OVERLOADED, TRANSPORT, GARBAGE})

_MAX_RETRY_AFTER_S = 3600

_STATUS_RE = re.compile(
    r"(?:http(?:\s*status)?|status|code)\s*[:=]?\s*(\d{3})\b", re.I)
_BARE_STATUS_RE = re.compile(
    r"(?<![\w.])(429|401|402|403|404|408|500|502|503|504|529)(?![\w.])")
_COOL_RE = re.compile(r"\bcool\s*[=:]\s*(\d+)\b", re.I)
_RETRY_AFTER_RE = re.compile(
    r"retry[-_\s]?after\s*[:=]?\s*(\d+)\s*(s|sec|secs|seconds|m|min|minutes)?\b",
    re.I)
_RESETS_RE = re.compile(
    r"resets?\s+in\s+~?\s*(\d+)\s*(min|minute|minutes|s|sec|secs|seconds)\b",
    re.I)
_AGAIN_RE = re.compile(
    r"(?:try again|retry|available again|come back|back)\s+in\s+~?\s*"
    r"(\d+)\s*(s|sec|secs|seconds|m|min|minutes)\b", re.I)
_TIMEOUT_WORDS = (
    "deadline exceeded", "timed out", "timeout", "no response", "no first token",
    "did not respond", "didn't respond", "empty reply", "empty response",
    "未响应", "无响应", "超时", "context deadline",
)
#: 上下文/请求体超长（压缩或裁剪输入可解，不是模型坏了）。措辞要具体：
#: 不能拿泛化的 "context" 匹配，否则 "context deadline exceeded" 会被误判。
_CONTEXT_OVERFLOW_WORDS = (
    "context_length_exceeded", "context length", "maximum context",
    "context window", "context window exceeded", "too many tokens",
    "prompt is too long", "input is too long", "request too large",
    "payload too large", "reduce the length", "max_tokens is too large",
    "超出上下文", "上下文过长", "输入过长",
)
_RATE_WORDS = (
    "rate-limited", "rate limited", "rate_limit", "rate limit",
    "too many requests", "throttl", "rpm limit", "tpm limit",
    "requests per minute", "tokens per minute", "频率限制", "限频", "限流",
)
_QUOTA_WORDS = (
    "insufficient_quota", "quota exceeded", "quota exhausted", "out of quota",
    "usage limit", "usage_limit", "monthly limit", "weekly limit",
    "credit", "billing", "余额不足", "额度用尽", "额度不足", "超出限额",
)
_AUTH_WORDS = (
    "invalid api key", "invalid_api_key", "incorrect api key", "unauthorized",
    "authentication", "permission denied", "invalid token", "invalid key",
    "not authorized", "凭据无效", "鉴权失败",
)
_GONE_WORDS = (
    "model not found", "no such model", "does not exist", "not exist",
    "unknown model", "model_not_found", "model has been retired",
    "模型不存在", "模型已下线",
)
_OVERLOADED_WORDS = (
    "overloaded", "over capacity", "high demand", "service unavailable",
    "temporarily unavailable", "server is busy", "engine is currently overloaded",
    "过载", "服务繁忙", "繁忙",
)
_TRANSPORT_WORDS = (
    "connection refused", "connection reset", "connection closed",
    "connection aborted", "broken pipe", "network is unreachable",
    "no route to host", "name or service not known", "temporary failure in name",
    "eof", "bad gateway", "ssl", "tls handshake", "econnreset", "econnrefused",
    "enetunreach", "ehostunreach", "连接被重置", "连接失败", "网络不可达",
)


def _status_of(text: str, explicit: int = 0) -> int:
    if explicit:
        return int(explicit)
    m = _STATUS_RE.search(text) or _BARE_STATUS_RE.search(text)
    if m:
        return int(m.group(1))  # 正则分组限定 \d{3}/白名单数字，必可转 int
    return 0


def _seconds(n: int, unit: str) -> int:
    u = (unit or "s").lower()
    if u.startswith("m"):
        return int(n) * 60
    return int(n)


def _retry_after_s(text: str) -> int:
    """上游自己说的等待秒数；多条取第一条能解析的，夹在 [0, 3600]。"""
    for rx, has_unit in ((_COOL_RE, False), (_RESETS_RE, True),
                         (_AGAIN_RE, True), (_RETRY_AFTER_RE, True)):
        m = rx.search(text)
        if not m:
            continue
        unit = m.group(2) if has_unit and m.lastindex and m.lastindex >= 2 else "s"
        val = _seconds(int(m.group(1)), unit or "s")
        if val > 0:
            return max(1, min(val, _MAX_RETRY_AFTER_S))
    return 0


def has_any(text: str, words) -> str:
    t = (text or "").lower()
    for w in words:
        if w in t:
            return w
    return ""


@dataclass(frozen=True)
class Evidence:
    """一次失败/异常的证据；调用方按 `kind` 决定等、重试还是换。"""

    kind: str = UNKNOWN
    status: int = 0
    retry_after_s: int = 0
    matched: str = ""

    @property
    def known(self) -> bool:
        return self.kind != UNKNOWN

    @property
    def supply_failure(self) -> bool:
        """是否够格记到模型/供给头上（普通任务报错不算）。"""
        return self.kind in SUPPLY_KINDS

    @property
    def transient(self) -> bool:
        return self.kind in TRANSIENT

    @property
    def hard(self) -> bool:
        return self.kind in HARD

    # ── 四动作恢复提示（Hermes ClassifiedError 语义；只用于本地直连保底）──
    @property
    def retryable(self) -> bool:
        """同一模型等一等/重试可能成功（429/过载/传输/无响应）。"""
        return self.kind in TRANSIENT

    @property
    def should_compress(self) -> bool:
        """上下文/请求体超长：压缩或裁剪输入可解，不应冷却模型。"""
        return self.kind == CONTEXT_OVERFLOW

    @property
    def should_rotate_credential(self) -> bool:
        """换一个 key/账号可能有效（鉴权坏/额度尽）。

        仅作分类提示：多 key 凭证池归 Magpie，本地直连保底路径不另造池，
        调用方按 should_fallback 处理即可。
        """
        return self.kind in (AUTH, QUOTA)

    @property
    def should_fallback(self) -> bool:
        """换模型/供应商才可能好（额度/鉴权/下线/垃圾回答）。"""
        return self.kind in (QUOTA, AUTH, GONE, GARBAGE)

    @property
    def recovery(self) -> dict:
        return {"retryable": self.retryable,
                "should_compress": self.should_compress,
                "should_rotate_credential": self.should_rotate_credential,
                "should_fallback": self.should_fallback}

    def as_meta(self) -> dict:
        return {"kind": self.kind, "status": self.status,
                "retry_after_s": self.retry_after_s, **self.recovery}


def classify(text: str, *, status: int = 0, garbage: bool = False) -> Evidence:
    """把失败文本归到稳定类别。

    判定顺序：显式 garbage > 限流 > 额度 > 鉴权 > 下线 > 无响应 >
    过载 > 传输 > 未知。先字面词（更贴近厂商真实语义），后兜底状态码。
    """
    raw = str(text or "")
    t = raw.lower()
    code = _status_of(t, status)
    ra = _retry_after_s(t)

    if garbage:
        return Evidence(GARBAGE, code, ra, "garbage")
    if not t and not code:
        return Evidence(UNKNOWN, 0, 0, "")

    hit = has_any(t, _RATE_WORDS)
    if hit or code == 429:
        return Evidence(RATE_LIMITED, code or 429, ra, hit or "429")

    hit = has_any(t, _QUOTA_WORDS)
    if code == 402 or hit:
        return Evidence(QUOTA, code or 402, ra, hit or "402")

    hit = has_any(t, _AUTH_WORDS)
    if code in (401, 403) or hit:
        return Evidence(AUTH, code or (401 if hit else 0), ra, hit or str(code))

    hit = has_any(t, _GONE_WORDS)
    if code == 404 or hit:
        return Evidence(GONE, code or 404, ra, hit or "404")

    hit = has_any(t, _CONTEXT_OVERFLOW_WORDS)
    if code == 413 or hit:
        return Evidence(CONTEXT_OVERFLOW, code or (413 if hit else 0), ra,
                        hit or "413")

    hit = has_any(t, _TIMEOUT_WORDS)
    if code in (408, 504) or hit:
        return Evidence(UNRESPONSIVE, code or (408 if hit else 0), ra,
                        hit or str(code))

    hit = has_any(t, _OVERLOADED_WORDS)
    if code in (503, 529) or hit:
        return Evidence(OVERLOADED, code or 503, ra, hit or str(code))

    hit = has_any(t, _TRANSPORT_WORDS)
    if code in (500, 502) or hit:
        return Evidence(TRANSPORT, code or 502, ra, hit or str(code))

    return Evidence(UNKNOWN, code, ra, "")


def is_rate_limited(text: str, *, status: int = 0) -> bool:
    return classify(text, status=status).kind == RATE_LIMITED


def looks_like_supply(text: str) -> bool:
    """文本是否足够像供给失败（给需要保守门控的调用方用）。"""
    return classify(text).supply_failure


__all__ = [
    "RATE_LIMITED", "QUOTA", "AUTH", "GONE", "UNRESPONSIVE", "OVERLOADED",
    "TRANSPORT", "GARBAGE", "CONTEXT_OVERFLOW", "UNKNOWN", "TRANSIENT",
    "HARD", "SUPPLY_KINDS", "Evidence", "classify", "is_rate_limited",
    "looks_like_supply", "has_any",
]
