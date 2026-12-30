"""出站脱敏 —— 发给模型上游前把敏感值换成稳定占位符，回包/工具参数再还原。

为什么要有它
------------
`ports.obslog.redact` 与 `policy.fail` 只在**落盘**时脱敏：发往上游的请求体
本身仍带密钥/token/私钥/邮箱/卡号。参考 Magpie 的 outbound redact 设计
（2026-12-26 R2）：

- **窄而保守**：只替换高置信模式（私钥块、Authorization/Bearer、api_key/
  token/password/secret 键值、URL query 密钥、DSN 口令、JWT、已知厂商
  token 前缀、邮箱、Luhn 合法的卡号）。普通代码/日志/`user@host` 不误伤。
- **同值同占位符**：`{{SECRET_<KIND>_<10位hash>}}` 由 keyed hash 决定，
  跨请求稳定 —— 保护 prompt prefix cache（同一段前缀不会因每次换号而失效）。
- **可逆**：mask 时返回 `占位符 -> 原值` 映射（只在内存，不落盘、不进转录、
  不写账本）；unmask 只还原本映射里的占位符，其余原样保留。
- **流式安全**：`StreamUnmasker` 对分片缓冲可能跨片的占位符前缀，完整后
  还原；flush 时把未完成片段原样吐出，不丢字。
- **默认关**：`AGENT_STACK_OUTBOUND_MASK` 为真才启用；关闭时调用方零行为
  变化。脱敏失败由调用方 fail-closed（拒绝发送，不把原文发出去）。

分层：ports 层（纯 stdlib，零业务依赖），gateways/agents 都可向下 import。
"""
from __future__ import annotations

import hashlib
import hmac
import os
import re

ENV_ENABLE = "AGENT_STACK_OUTBOUND_MASK"
ENV_KEY = "AGENT_STACK_OUTBOUND_MASK_KEY"
_TRUTHY = ("1", "on", "true", "yes")
_DEFAULT_KEY = b"agent-stack-outbound-mask-v1"

_PLACEHOLDER_RE = re.compile(r"\{\{SECRET_[A-Z_]+_[0-9a-f]{10}\}\}")
# 可能是占位符前缀（流式分片尚未收全）：{{SECRET_ + 大写/下划线 + 0-10 hex + 可选 }}
_PARTIAL_RE = re.compile(r"^\{\{S?E?C?R?E?T?(?:_[A-Z_]*[0-9a-f]{0,10}\}?)?$")


def enabled() -> bool:
    """出站脱敏开关（默认关；写错词按关）。"""
    return os.environ.get(ENV_ENABLE, "").strip().lower() in _TRUTHY


def default_key() -> bytes:
    """keyed hash 的密钥：env 可覆盖；默认固定串只为跨进程稳定（不是机密）。"""
    raw = os.environ.get(ENV_KEY, "").strip()
    return raw.encode("utf-8") if raw else _DEFAULT_KEY


# ── 高置信模式 ────────────────────────────────────────────────
# 键名/厂商前缀形状与 obslog.redact 单一来源（曾各维护一份、env 名形
# 两边同漏 OPENAI_API_KEY/DASH_TOKEN/GATEWAY_KEY）。
from agent_stack.ports.obslog import SECRET_KEY_PATTERN, VENDOR_TOKEN_PATTERN

_PEM_RE = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?"
    r"(?:-----END [A-Z ]*PRIVATE KEY-----|(?=\n[ \t]*\n)|$)")
_AUTH_RE = re.compile(
    r"(?i)(\bauthorization\s*[:=]\s*[\"']?(?:bearer|basic|token)\s+)([^\s\"',;]+)")
_BEARER_RE = re.compile(
    r"(?i)(\b(?:bearer|basic)\s+)([A-Za-z0-9._~+/=-]{8,})")
_COOKIE_RE = re.compile(
    r"(?im)^([ \t]*[\"']?(?:set-)?cookie[\"']?\s*[:=]\s*)([^\r\n]+)")
_KV_QUOTED_RES = (
    re.compile(
        r"(?i)([\"'](?:" + SECRET_KEY_PATTERN + r")[\"']\s*[:=]\s*[\"'])"
        r"([^\"']*)([\"'])"),
    re.compile(
        r"(?i)(?<![A-Za-z0-9_-])((?:" + SECRET_KEY_PATTERN
        + r")\s*[:=]\s*[\"'])([^\"']*)([\"'])"),
)
_KV_BARE_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9_-])((?:" + SECRET_KEY_PATTERN
    + r")\s*[:=]\s*)([^\s\"',;}\]&]+)")
_QUERY_RE = re.compile(
    r"(?i)([?&](?:api[_-]?key|access[_-]?token|auth[_-]?token|token|key|"
    r"secret|password|auth|signature|sig)=)([^&#\s\"']+)")
_DSN_RE = re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://[^/\s:@\"']+:)([^@\s/\"']+)(@)")
_JWT_RE = re.compile(
    r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b")
_VENDOR_RE = re.compile(r"\b" + VENDOR_TOKEN_PATTERN + r"\b")
_EMAIL_RE = re.compile(
    r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}\b")
_CARD_RE = re.compile(r"(?<!\d)(?:\d[ -]?){12,18}\d(?!\d)")

_REF_WORDS = frozenset({
    "true", "false", "null", "none", "undefined", "redacted", "***",
    "...", "…",
})


def _looks_like_ref(value: str) -> bool:
    """键值里的"值"像引用/变量/占位符而不是真实凭据 → 不打码（防误伤代码）。"""
    s = str(value or "").strip()
    if len(s) < 6:
        return True
    if "{{SECRET_" in s:
        return True
    if s.startswith(("$", "%", "<")):
        return True
    if any(c in s for c in "()[]{}"):
        return True
    if s.lower() in _REF_WORDS:
        return True
    return False


def _luhn_ok(digits: str) -> bool:
    total = 0
    for i, ch in enumerate(reversed(digits)):
        n = ord(ch) - 48
        if i % 2 == 1:
            n *= 2
            if n > 9:
                n -= 9
        total += n
    return total % 10 == 0


def _card_ok(raw: str) -> bool:
    digits = re.sub(r"\D", "", raw or "")
    if not (13 <= len(digits) <= 19):
        return False
    if not _luhn_ok(digits):
        return False
    has_sep = any(c in raw for c in " -")
    return has_sep or len(digits) in (15, 16)


class Masker:
    """单次出站请求的脱敏器：稳定占位符 + 内存反向映射。"""

    def __init__(self, key: bytes | None = None) -> None:
        self.key = key if key is not None else default_key()
        self.mapping: dict[str, str] = {}   # placeholder -> original

    def _placeholder(self, kind: str, value: str) -> str:
        digest = hmac.new(
            self.key, f"{kind}\x00{value}".encode("utf-8"),
            hashlib.sha256).hexdigest()[:10]
        ph = f"{{{{SECRET_{kind}_{digest}}}}}"
        self.mapping.setdefault(ph, value)
        return ph

    def _sub_value(self, kind: str, value: str) -> str:
        return self._placeholder(kind, value)

    def mask_text(self, text: str) -> str:
        """把文本里的高置信敏感值替换成稳定占位符。"""
        out = str(text or "")
        if not out:
            return out
        out = _PEM_RE.sub(
            lambda m: self._sub_value("PRIVATE_KEY", m.group(0)), out)

        def _already(v: str) -> bool:
            return "{{SECRET_" in str(v or "")

        def _auth(m):
            val = m.group(2)
            if _already(val):
                return m.group(0)
            return m.group(1) + self._sub_value("BEARER", val)

        def _cookie(m):
            val = m.group(2)
            if _already(val):
                return m.group(0)
            return m.group(1) + self._sub_value("COOKIE", val)

        out = _AUTH_RE.sub(_auth, out)
        out = _BEARER_RE.sub(_auth, out)
        out = _COOKIE_RE.sub(_cookie, out)

        def _kv_quoted(m):
            val = m.group(2)
            if _already(val) or _looks_like_ref(val):
                return m.group(0)
            return m.group(1) + self._sub_value("SECRET", val) + m.group(3)

        def _kv_bare(m):
            val = m.group(2)
            if _already(val) or _looks_like_ref(val):
                return m.group(0)
            return m.group(1) + self._sub_value("SECRET", val)

        def _query(m):
            val = m.group(2)
            if _already(val):
                return m.group(0)
            return m.group(1) + self._sub_value("SECRET", val)

        def _dsn(m):
            val = m.group(2)
            if _already(val):
                return m.group(0)
            return m.group(1) + self._sub_value("PASSWORD", val) + m.group(3)

        for _pat in _KV_QUOTED_RES:
            out = _pat.sub(_kv_quoted, out)
        out = _KV_BARE_RE.sub(_kv_bare, out)
        out = _QUERY_RE.sub(_query, out)
        out = _DSN_RE.sub(_dsn, out)
        out = _JWT_RE.sub(
            lambda m: self._sub_value("TOKEN", m.group(0)), out)
        out = _VENDOR_RE.sub(
            lambda m: self._sub_value("API_KEY", m.group(0)), out)
        out = _EMAIL_RE.sub(
            lambda m: self._sub_value("EMAIL", m.group(0)), out)
        out = _CARD_RE.sub(
            lambda m: (self._sub_value("CARD", m.group(0))
                       if _card_ok(m.group(0)) else m.group(0)), out)
        return out

    def mask_obj(self, value):
        """递归 mask dict/list/str（消息数组、请求体）。返回新对象。"""
        if isinstance(value, str):
            return self.mask_text(value)
        if isinstance(value, dict):
            return {k: self.mask_obj(v) for k, v in value.items()}
        if isinstance(value, list):
            return [self.mask_obj(v) for v in value]
        if isinstance(value, tuple):
            return [self.mask_obj(v) for v in value]
        return value

    def unmask_text(self, text: str) -> str:
        """只还原本映射里的占位符，其余原样保留。"""
        out = str(text or "")
        if not out or not self.mapping:
            return out
        return _PLACEHOLDER_RE.sub(
            lambda m: self.mapping.get(m.group(0), m.group(0)), out)

    def unmask_obj(self, value):
        if isinstance(value, str):
            return self.unmask_text(value)
        if isinstance(value, dict):
            return {k: self.unmask_obj(v) for k, v in value.items()}
        if isinstance(value, list):
            return [self.unmask_obj(v) for v in value]
        return value


class StreamUnmasker:
    """流式分片还原：跨 chunk 的占位符先缓冲，完整后替换；flush 吐出余量。"""

    def __init__(self, mapping: dict[str, str] | None = None) -> None:
        self.mapping = dict(mapping or {})
        self._buf = ""

    def feed(self, chunk: str) -> str:
        self._buf += str(chunk or "")
        out: list[str] = []
        while True:
            buf = self._buf
            i = buf.find("{{")
            if i < 0:
                if buf.endswith("{"):
                    out.append(buf[:-1])
                    self._buf = "{"
                else:
                    out.append(buf)
                    self._buf = ""
                break
            if i > 0:
                out.append(buf[:i])
                buf = buf[i:]
            m = _PLACEHOLDER_RE.match(buf)
            if m:
                ph = m.group(0)
                out.append(self.mapping.get(ph, ph))
                self._buf = buf[m.end():]
                continue
            if len(buf) < 64 and _PARTIAL_RE.match(buf):
                self._buf = buf
                break
            out.append(buf[0])
            self._buf = buf[1:]
        return "".join(out)

    def flush(self) -> str:
        rest = self._buf
        self._buf = ""
        if not rest:
            return ""
        return _PLACEHOLDER_RE.sub(
            lambda m: self.mapping.get(m.group(0), m.group(0)), rest)


def mask(text: str, *, key: bytes | None = None) -> tuple[str, dict[str, str]]:
    """纯函数入口：`mask(text) -> (masked, mapping)`。"""
    m = Masker(key=key)
    out = m.mask_text(text)
    return out, dict(m.mapping)


def unmask(text: str, mapping: dict[str, str] | None = None) -> str:
    """纯函数入口：按映射还原占位符。"""
    out = str(text or "")
    mp = mapping or {}
    if not out or not mp:
        return out
    return _PLACEHOLDER_RE.sub(
        lambda m: mp.get(m.group(0), m.group(0)), out)


def mask_obj(value, *, key: bytes | None = None):
    m = Masker(key=key)
    out = m.mask_obj(value)
    return out, dict(m.mapping)


def unmask_obj(value, mapping: dict[str, str] | None = None):
    mp = dict(mapping or {})
    if isinstance(value, str):
        return _PLACEHOLDER_RE.sub(
            lambda m: mp.get(m.group(0), m.group(0)), value)
    if isinstance(value, dict):
        return {k: unmask_obj(v, mp) for k, v in value.items()}
    if isinstance(value, list):
        return [unmask_obj(v, mp) for v in value]
    return value


__all__ = [
    "ENV_ENABLE", "ENV_KEY", "enabled", "default_key", "Masker",
    "StreamUnmasker", "mask", "unmask", "mask_obj", "unmask_obj",
]
