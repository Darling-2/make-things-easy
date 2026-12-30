"""出站 Webhook 通道 —— 终态交付事件的签名投递（默认关闭、纯 stdlib）。

设计目标（见 docs/OUTBOUND_WEBHOOK_ZH.md）：

* **默认关闭**：``config/webhooks.json`` 的 ``enabled=false`` 或文件缺失时，
  ``dispatch_for_row`` 直接返回 skipped，不产生任何网络请求；
  ``AGENT_STACK_WEBHOOK_DISABLE=1`` 是运行时紧急开关。
* **密钥不入配置明文**：``secret_ref`` 只接受 ``env:VAR`` /
  ``secret:NAME`` / ``$VAR`` / ``${VAR}`` 引用；运行时经
  ``agent_stack.config.secret`` 解析（进程 env → ``config/private/secrets.env``）。
* **HMAC-SHA256 签名 + 时间戳防重放**：签名串
  ``<timestamp>.<nonce>.<body>``，请求头 ``X-Webhook-Signature`` 为
  ``sha256=<hex>``；接收方用 :func:`verify_signature` 校验时间窗与摘要。
* **幂等**：每个交付行的 ``idempotency_key`` 原样进
  ``Idempotency-Key`` 头，重试不换键；body 为确定性 JSON（排序键、
  无墙钟字段），同一行每次重试字节一致。
* **有限重试 + 指数退避**：仅网络错误 / 5xx / 408/425/429 重试；
  429 优先尊重 ``Retry-After``；4xx（除 408/425/429）、3xx 重定向、
  SSRF 策略拒绝、配置/密钥错误为不可重试，交由 delivery-outbox 死信。
* **禁重定向、禁环境代理**：复用 :mod:`agent_stack.ports.httpguard`，
  3xx 不跟随，原样作为失败返回（urllib 默认会跟随且可能带走签名头）。
* **SSRF 防护**：仅 http/https；字面 IP 在配置校验期分类，运行时
  解析 DNS 后对回环/私网/链路本地/保留/组播地址拒绝，除非显式
  ``allow_loopback`` / ``allowed_hosts`` / ``allowed_cidrs`` 例外。
* **脱敏**：异常文本与审计证据经 ``ports.obslog.redact`` 清洗，
  不回显密钥、签名、Authorization 头或 URL query 凭据。

本模块只依赖标准库与同层/底层叶子（``ports.httpguard``、
``runtime.paths``、延迟导入的 ``config``），不 import flow/store，
分层方向 gateways(2) → ports/runtime/config(0) 合法。
"""
from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets as _secrets
import socket
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from agent_stack.ports import httpguard
from agent_stack.ports.obslog import redact

__all__ = [
    "KNOWN_EVENTS",
    "DEFAULT_CONFIG",
    "WebhookConfigError",
    "WebhookDeliveryError",
    "WebhookSSRFBlocked",
    "validate_config",
    "config_warnings",
    "load_config",
    "resolve_secret",
    "event_for_outcome",
    "select_event",
    "build_payload",
    "sign_body",
    "verify_signature",
    "check_url_allowed",
    "dispatch_for_row",
]

#: 允许订阅的事件。``delivery.finalized`` 是通用回执事件；
#: ``topic.<outcome>`` 是按终态拆分的事件；``*`` 订阅全部。
KNOWN_EVENTS = frozenset({
    "delivery.finalized",
    "topic.succeeded",
    "topic.partial",
    "topic.failed",
    "topic.cancelled",
})
WILDCARD_EVENT = "*"

#: 合法 outcome（与 delivery_outbox 枚举一致）。
_OUTCOMES = frozenset({"succeeded", "partial", "failed", "cancelled"})

#: 数值参数的硬边界（防越界配置把进程拖死或绕过重试上限）。
MIN_TIMEOUT_S = 0.01
MAX_TIMEOUT_S = 60.0
MIN_ATTEMPTS = 1
MAX_ATTEMPTS = 10
MAX_DELAY_S = 30.0

#: 配置文件相对仓库根的位置（可被 AGENT_STACK_WEBHOOK_CONFIG 覆盖）。
CONFIG_REL = Path("config") / "webhooks.json"

_DEFAULT_RETRY = {"max_attempts": 3, "base_delay_s": 0.2, "max_delay_s": 2.0}
_DEFAULT_SSRF = {
    "deny_private": True,
    "allow_loopback": False,
    "allowed_hosts": [],
    "allowed_cidrs": [],
}
DEFAULT_CONFIG: dict[str, Any] = {
    "schema_version": 1,
    "enabled": False,
    "timeout_s": 5.0,
    "retry": dict(_DEFAULT_RETRY),
    "ssrf": dict(_DEFAULT_SSRF),
    "endpoints": [],
}

_TOP_KEYS = {
    "schema_version", "enabled", "timeout_s", "retry", "ssrf",
    "endpoints", "note", "_note",
}
_ENDPOINT_KEYS = {
    "name", "enabled", "url", "secret_ref", "secret_env", "events",
    "timeout_s", "retry", "ssrf", "note", "_note",
}
_RETRY_KEYS = {"max_attempts", "base_delay_s", "max_delay_s"}
_SSRF_KEYS = {
    "deny_private", "allow_loopback", "allowed_hosts", "allowed_cidrs",
}

#: 密钥类字段名（键名命中即要求引用形态）。
_SECRET_KEY_RE = re.compile(
    r"(?i)(secret|token|api[_-]?key|password|passwd|authorization|cookie|"
    r"signature)")
#: 常见明文密钥字面量（与 apps/config_cli 同口径的子集）。
_SECRET_LITERAL_RE = re.compile(
    r"(?i)(sk-[A-Za-z0-9_-]{16,}|ghp_[A-Za-z0-9]{20,}|"
    r"github_pat_[A-Za-z0-9_]{20,}|AKIA[0-9A-Z]{16}|"
    r"bearer\s+\S+|basic\s+[A-Za-z0-9+/=]{8,})")
_ENV_NAME_RE = re.compile(r"^[A-Z_][A-Z0-9_]*$")
_REF_PREFIX_RE = re.compile(r"^(env|secret):([A-Z_][A-Z0-9_]*)$")
_VAR_REF_RE = re.compile(r"^\$?\{?([A-Z_][A-Z0-9_]*)\}?$")

#: 可重试的 HTTP 状态（与 delivery_outbox 分类保持同一语义）。
_RETRYABLE_STATUS = frozenset({408, 409, 425, 429, 500, 502, 503, 504})
_NON_RETRYABLE_STATUS = frozenset({
    400, 401, 403, 404, 410, 415, 422,
})


class WebhookConfigError(RuntimeError):
    """配置非法或密钥无法解析；不可重试（改配置后人工重投）。"""

    def __init__(self, message: str):
        super().__init__(redact(str(message)))
        self.error_category = "non_retryable"
        self.status_code = 400


class WebhookSSRFBlocked(WebhookConfigError):
    """目标解析到被策略拒绝的地址（回环/私网/链路本地等）。"""

    def __init__(self, message: str):
        super().__init__(message)
        self.status_code = 403


class WebhookDeliveryError(RuntimeError):
    """单次投递最终失败；带状态码/Retry-After/错误分类供 outbox 记账。"""

    def __init__(self, message: str, *, status_code: int | None = None,
                 retry_after: float | None = None,
                 error_category: str | None = None,
                 endpoint: str = ""):
        super().__init__(redact(str(message))[:1000])
        self.status_code = status_code
        self.retry_after = retry_after
        self.error_category = error_category
        self.endpoint = endpoint


def _is_num(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) \
        and v == v and v not in (float("inf"), float("-inf"))


def _is_ref(value: str) -> bool:
    """是否为合法密钥引用：env:X / secret:X / $X / ${X} / 裸环境变量名。"""
    v = str(value or "").strip()
    if not v:
        return False
    if _REF_PREFIX_RE.match(v):
        return True
    if _VAR_REF_RE.match(v):
        return True
    if _ENV_NAME_RE.match(v):
        return True
    return False


def _secret_literal_problem(field: str, value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        return ""
    v = value.strip()
    if _SECRET_LITERAL_RE.search(v):
        return f"{field} 含明文密钥形状（只允许 env:/secret: 引用）"
    if _SECRET_KEY_RE.search(field) and not _is_ref(v):
        return (f"{field} 是明文密钥或非法引用（只允许 env:VAR、"
                "secret:NAME、$VAR、${VAR} 或大写环境变量名）")
    return ""


def _url_problem(url: Any) -> str:
    if not isinstance(url, str) or not url.strip():
        return "url 必须是非空字符串"
    try:
        from urllib.parse import urlparse
        u = urlparse(url.strip())
    except ValueError as exc:  # noqa: BLE001  # noqa: swallow（URL 解析失败本身就是校验结论）
        return f"url 不可解析：{exc}"
    if u.scheme not in ("http", "https"):
        return f"url scheme 只允许 http/https（实际 {u.scheme or '无'}）"
    if not u.netloc or not u.hostname:
        return "url 缺 host"
    if u.username or u.password:
        return "url 内嵌凭据（密钥只允许 env:/secret: 引用，不进 URL）"
    return ""


def _valid_cidr(value: str) -> bool:
    try:
        ipaddress.ip_network(value, strict=False)
    except ValueError:  # noqa: swallow（非法 CIDR 判定为不合法；校验阶段会转为配置错误）
        return False
    return True


def _literal_ip(host: str):
    """host 是字面 IP 时返回 ipaddress 对象，否则 None。"""
    try:
        return ipaddress.ip_address(host.strip("[]"))
    except ValueError:  # noqa: swallow（非字面 IP 交给 DNS 解析路径，返回 None）
        return None


def _ip_blocked(ip) -> bool:
    return bool(
        ip.is_loopback or ip.is_private or ip.is_link_local
        or ip.is_multicast or ip.is_reserved or ip.is_unspecified)


def _host_allowed(host: str, ssrf: dict) -> bool:
    """显式 host 白名单：精确匹配或 ``*.example.com`` 后缀匹配。"""
    allowed = ssrf.get("allowed_hosts") or []
    host_l = host.lower().rstrip(".")
    for pattern in allowed:
        p = str(pattern or "").strip().lower().rstrip(".")
        if not p:
            continue
        if p.startswith("*."):
            suffix = p[1:]  # .example.com
            if host_l.endswith(suffix) and host_l != suffix[1:]:
                return True
        elif host_l == p:
            return True
    return False


def _cidr_allowed(ip, ssrf: dict) -> bool:
    for cidr in ssrf.get("allowed_cidrs") or []:
        try:
            net = ipaddress.ip_network(str(cidr), strict=False)
        except ValueError:  # noqa: swallow（配置已在加载期校验；运行时遇坏条目跳过而非误放行）
            continue
        if ip.version == net.version and ip in net:
            return True
    return False


def _validate_ssrf(ssrf: Any, where: str, problems: list[str]) -> None:
    if ssrf is None:
        return  # 缺省继承顶层/出厂默认（_normalize 合并）
    if not isinstance(ssrf, dict):
        problems.append(f"{where}.ssrf 必须是对象")
        return
    for key in ("deny_private", "allow_loopback"):
        if key in ssrf and not isinstance(ssrf[key], bool):
            problems.append(f"{where}.ssrf.{key} 必须是布尔")
    for key in ("allowed_hosts", "allowed_cidrs"):
        val = ssrf.get(key)
        if val is not None and (not isinstance(val, list)
                                or not all(isinstance(x, str) for x in val)):
            problems.append(f"{where}.ssrf.{key} 必须是字符串数组")
    for cidr in ssrf.get("allowed_cidrs") or []:
        if not _valid_cidr(str(cidr)):
            problems.append(
                f"{where}.ssrf.allowed_cidrs 含非法 CIDR：{cidr!r}")
    # 注：端点 URL 的字面保留地址检查在 _validate_endpoint 中，
    # 且必须合并顶层 ssrf 默认值；域名 DNS 分类留到发送时。


def _validate_retry(retry: Any, where: str, problems: list[str],
                    *, prefix: str = "") -> None:
    if retry is None:
        return
    if not isinstance(retry, dict):
        problems.append(f"{where}.retry 必须是对象")
        return
    for key in _RETRY_KEYS:
        if key not in retry:
            continue
        val = retry[key]
        if not _is_num(val):
            problems.append(f"{where}.retry.{key} 必须是数字")
            continue
        if key == "max_attempts":
            if int(val) != val or not (MIN_ATTEMPTS <= val <= MAX_ATTEMPTS):
                problems.append(
                    f"{where}.retry.max_attempts 必须是 "
                    f"{MIN_ATTEMPTS}..{MAX_ATTEMPTS} 的整数（实际 {val!r}）")
        elif val < 0 or val > MAX_DELAY_S:
            problems.append(
                f"{where}.retry.{key} 必须在 0..{MAX_DELAY_S} 秒"
                f"（实际 {val!r}）")
    if "base_delay_s" in retry and "max_delay_s" in retry \
            and _is_num(retry["base_delay_s"]) \
            and _is_num(retry["max_delay_s"]) \
            and retry["base_delay_s"] > retry["max_delay_s"]:
        problems.append(
            f"{where}.retry.base_delay_s 不能大于 max_delay_s")


def _validate_endpoint(index: int, ep: Any, problems: list[str],
                       top_ssrf: dict | None = None) -> None:
    where = f"endpoints[{index}]"
    if not isinstance(ep, dict):
        problems.append(f"{where} 必须是对象")
        return
    if ep.get("enabled") is not None and not isinstance(ep["enabled"], bool):
        problems.append(f"{where}.enabled 必须是布尔")
    if not isinstance(ep.get("name"), str) or not ep["name"].strip():
        problems.append(f"{where}.name 必须是非空字符串")
    url_problem = _url_problem(ep.get("url"))
    if url_problem:
        problems.append(f"{where}.url {url_problem}")
    else:
        # 字面 IP 目标的配置期 SSRF 分类（域名留到运行时 DNS 解析）。
        from urllib.parse import urlparse
        host = (urlparse(str(ep["url"])).hostname or "").lower()
        effective_ssrf = _deep_merge(
            top_ssrf or _DEFAULT_SSRF,
            ep.get("ssrf") if isinstance(ep.get("ssrf"), dict) else {})
        ip = _literal_ip(host)
        if ip is not None and effective_ssrf.get("deny_private", True) \
                and not _host_allowed(host, effective_ssrf) \
                and not _cidr_allowed(ip, effective_ssrf) \
                and not (effective_ssrf.get("allow_loopback")
                         and ip.is_loopback) \
                and _ip_blocked(ip):
            problems.append(
                f"{where}.url 指向保留/内网地址 {host}，默认拒绝；"
                "请在该端点 ssrf.allowed_hosts/allowed_cidrs 显式放行，"
                "或设置 allow_loopback=true（仅本机测试）")
    for field in ("secret_ref", "secret_env", "secret", "token", "key"):
        if field in ep:
            problem = _secret_literal_problem(f"{where}.{field}", ep[field])
            if problem:
                problems.append(problem)
    if "secret_env" in ep and ep["secret_env"] and not _ENV_NAME_RE.match(
            str(ep["secret_env"]).strip()):
        problems.append(
            f"{where}.secret_env 必须是大写环境变量名（实际 "
            f"{ep['secret_env']!r}）")
    events = ep.get("events")
    if events is not None:
        if not isinstance(events, list) or not all(
                isinstance(e, str) for e in events):
            problems.append(f"{where}.events 必须是字符串数组")
        else:
            for event in events:
                if event not in KNOWN_EVENTS and event != WILDCARD_EVENT:
                    problems.append(
                        f"{where}.events 含未知事件 {event!r}（允许："
                        f"{sorted(KNOWN_EVENTS)} 或 {WILDCARD_EVENT!r}）")
    timeout = ep.get("timeout_s")
    if timeout is not None:
        if not _is_num(timeout) or not (
                MIN_TIMEOUT_S <= timeout <= MAX_TIMEOUT_S):
            problems.append(
                f"{where}.timeout_s 必须在 {MIN_TIMEOUT_S}..{MAX_TIMEOUT_S} "
                f"秒（实际 {timeout!r}）")
    _validate_retry(ep.get("retry"), where, problems)
    _validate_ssrf(ep.get("ssrf"), where, problems)


def validate_config(raw: Any) -> list[str]:
    """校验 webhooks 配置；返回可读错误列表（空=通过）。

    校验只做静态检查（URL 形状、字面 IP、密钥引用、事件枚举、数值边界），
    不做 DNS 解析、不发网络请求；运行时的 DNS 重绑定防护在
    :func:`check_url_allowed`。
    """
    problems: list[str] = []
    if not isinstance(raw, dict):
        return ["webhooks.json 顶层必须是对象"]
    if "schema_version" in raw and (
            not isinstance(raw["schema_version"], int)
            or isinstance(raw["schema_version"], bool)
            or raw["schema_version"] != 1):
        problems.append("schema_version 必须是 1")
    if "enabled" in raw and not isinstance(raw["enabled"], bool):
        problems.append("enabled 必须是布尔（默认 false）")
    timeout = raw.get("timeout_s")
    if timeout is not None and (
            not _is_num(timeout)
            or not (MIN_TIMEOUT_S <= timeout <= MAX_TIMEOUT_S)):
        problems.append(
            f"timeout_s 必须在 {MIN_TIMEOUT_S}..{MAX_TIMEOUT_S} 秒"
            f"（实际 {timeout!r}）")
    _validate_retry(raw.get("retry"), "retry", problems)
    top_ssrf = raw.get("ssrf") if isinstance(raw.get("ssrf"), dict) else None
    _validate_ssrf(raw.get("ssrf"), "ssrf", problems)
    endpoints = raw.get("endpoints")
    if endpoints is not None:
        if not isinstance(endpoints, list):
            problems.append("endpoints 必须是数组")
        else:
            names: set[str] = set()
            for i, ep in enumerate(endpoints):
                _validate_endpoint(i, ep, problems, top_ssrf)
                if isinstance(ep, dict) and ep.get("name"):
                    name = str(ep["name"])
                    if name in names:
                        problems.append(f"endpoints[{i}].name 重复：{name!r}")
                    names.add(name)
    if raw.get("enabled") is True and not endpoints:
        # 启用却没有任何端点：不报错（可能正在灰度），但运行时是 no-op。
        pass
    return problems


def config_warnings(raw: Any) -> list[str]:
    """未知字段等非致命拼写问题（不进 validate 退出语义，只打印）。"""
    warnings: list[str] = []
    if not isinstance(raw, dict):
        return warnings
    for key in sorted(set(raw) - _TOP_KEYS):
        warnings.append(f"未知顶层字段 {key!r}（没人读，大概率拼错）")
    for i, ep in enumerate(raw.get("endpoints") or []):
        if not isinstance(ep, dict):
            continue
        for key in sorted(set(ep) - _ENDPOINT_KEYS):
            warnings.append(f"endpoints[{i}] 未知字段 {key!r}")
        ssrf = ep.get("ssrf")
        if isinstance(ssrf, dict):
            for key in sorted(set(ssrf) - _SSRF_KEYS):
                warnings.append(f"endpoints[{i}].ssrf 未知字段 {key!r}")
        retry = ep.get("retry")
        if isinstance(retry, dict):
            for key in sorted(set(retry) - _RETRY_KEYS):
                warnings.append(f"endpoints[{i}].retry 未知字段 {key!r}")
    return warnings


def _deep_merge(base: dict, override: dict) -> dict:
    out = dict(base)
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = value
    return out


def _normalize(raw: dict) -> dict:
    """把顶层默认值合并进每个端点，运行时只读归一化后的结构。"""
    cfg = _deep_merge(DEFAULT_CONFIG, raw)
    cfg["retry"] = _deep_merge(_DEFAULT_RETRY, cfg.get("retry") or {})
    cfg["ssrf"] = _deep_merge(_DEFAULT_SSRF, cfg.get("ssrf") or {})
    endpoints = []
    for ep in cfg.get("endpoints") or []:
        if not isinstance(ep, dict):
            continue
        norm = dict(ep)
        norm["retry"] = _deep_merge(cfg["retry"], ep.get("retry") or {})
        norm["ssrf"] = _deep_merge(cfg["ssrf"], ep.get("ssrf") or {})
        norm.setdefault("enabled", True)
        endpoints.append(norm)
    cfg["endpoints"] = endpoints
    return cfg


def load_config(path: str | Path | None = None) -> dict:
    """读取并校验 webhooks 配置；缺失返回默认关闭配置。

    存在但非法（坏 JSON / 校验错误）抛 :class:`WebhookConfigError`，
    不静默回落成"看起来没启用"。
    """
    if path is None:
        env_path = os.environ.get("AGENT_STACK_WEBHOOK_CONFIG", "").strip()
        if env_path:
            path = Path(env_path)
        else:
            from agent_stack.runtime.paths import config_file
            path = config_file("webhooks.json")
    path = Path(path)
    if not path.is_file():
        return _deep_merge(DEFAULT_CONFIG, {})
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise WebhookConfigError(
            f"webhook 配置不可读/不可解析 {path}：{exc}") from exc
    problems = validate_config(raw)
    if problems:
        raise WebhookConfigError(
            f"webhook 配置 {path} 非法：" + "；".join(problems))
    return _normalize(raw)


def resolve_secret(ref: str) -> str:
    """把 ``env:X`` / ``secret:X`` / ``$X`` 解析成明文（仅运行时内存）。

    ``env:`` 只看进程环境；``secret:`` 与裸名走 ``config.secret()``
    （进程 env → ``config/private/secrets.env``）。解析不到返回空串，
    由调用方 fail-closed（不签名发送）。
    """
    value = str(ref or "").strip()
    if not value:
        return ""
    if value.startswith("env:"):
        name = value[4:].strip()
        return os.environ.get(name, "").strip()
    if value.startswith("secret:"):
        name = value[7:].strip()
    else:
        m = _VAR_REF_RE.match(value)
        name = m.group(1) if m else value
    try:
        from agent_stack.config import secret as _secret
        return _secret(name)
    except Exception:  # noqa: BLE001  # noqa: swallow（config 不可用时按未配置处理，由调用方 fail-closed）
        return os.environ.get(name, "").strip()


def event_for_outcome(outcome: str) -> str:
    """交付行 outcome → 终态事件名（未知 outcome 归一为 failed）。"""
    oc = str(outcome or "failed").lower()
    if oc not in _OUTCOMES:
        oc = "failed"
    return f"topic.{oc}"


def select_event(subscribed: list[str], outcome: str) -> str | None:
    """按订阅决定本次实际发送的事件；不匹配返回 None（不发请求）。

    优先级：通配/精确终态事件（更具体）> 通用 ``delivery.finalized``。
    """
    events = [str(e) for e in (subscribed or [])]
    outcome_event = event_for_outcome(outcome)
    if WILDCARD_EVENT in events or outcome_event in events:
        return outcome_event
    if "delivery.finalized" in events:
        return "delivery.finalized"
    return None


def _stable_idempotency_key(row: dict) -> str:
    key = str(row.get("idempotency_key") or row.get("id") or "").strip()
    if key:
        return key
    raw = "|".join(str(row.get(k) or "") for k in
                   ("topic", "request_id", "outcome", "delivery_dir"))
    return "wh-" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def build_payload(row: dict, event: str) -> dict:
    """从 delivery-outbox 行构造可审计的出站 JSON（白名单字段，无内部租约）。"""
    artifacts = row.get("artifacts") or []
    if not isinstance(artifacts, list):
        artifacts = []
    return {
        "event": event,
        "delivery_id": str(row.get("id") or ""),
        "idempotency_key": _stable_idempotency_key(row),
        "topic": str(row.get("topic") or ""),
        "outcome": str(row.get("outcome") or ""),
        "request_id": str(row.get("request_id") or ""),
        "reply_to": str(row.get("reply_to") or ""),
        "goal": str(row.get("goal") or "")[:2000],
        "summary": str(row.get("summary") or "")[:2400],
        "artifacts": artifacts[:24],
        "verify": row.get("verify"),
        "completeness": row.get("completeness"),
        "delivery_dir": str(row.get("delivery_dir") or ""),
        "created_at": str(row.get("created_at") or ""),
    }


def _canonical_body(payload: dict) -> bytes:
    return json.dumps(
        payload, ensure_ascii=False, sort_keys=True,
        separators=(",", ":")).encode("utf-8")


def sign_body(secret: str, body: bytes, *, timestamp: int | str,
              nonce: str) -> str:
    """生成 ``sha256=<hex>`` 签名；签名基串 ``ts.nonce.body``。"""
    body_text = body.decode("utf-8")
    base = f"{timestamp}.{nonce}.{body_text}".encode("utf-8")
    digest = hmac.new(secret.encode("utf-8"), base,
                      hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def verify_signature(secret: str, body: bytes | str, timestamp: str | int,
                     nonce: str, provided: str, *,
                     max_age_s: float = 300.0,
                     now: float | None = None) -> bool:
    """接收方验签：时间窗 + 常量时间比较。任何畸形输入都返回 False。

    防重放窗口只校验时间戳新鲜度；nonce 去重需接收方自行维护
    （窗口内同一 nonce 只接受一次），本函数不做服务端存储。
    """
    if not secret or not provided or not timestamp or not nonce:
        return False
    try:
        ts = int(str(timestamp))
    except (TypeError, ValueError):  # noqa: swallow（时间戳格式坏 = 签名不可信，按验签失败处理）
        return False
    current = time.time() if now is None else now
    if abs(current - ts) > max_age_s:
        return False
    if isinstance(body, str):
        body = body.encode("utf-8")
    expected = sign_body(secret, body, timestamp=ts, nonce=nonce)
    candidate = str(provided).strip()
    if not candidate.startswith("sha256="):
        candidate = "sha256=" + candidate
    return hmac.compare_digest(expected, candidate)


def check_url_allowed(url: str, ssrf: dict, *,
                      resolve: bool = True) -> None:
    """运行时 SSRF 守卫：scheme/host 形状 + DNS 解析后地址分类。

    解析到的任一地址命中回环/私网/链路本地/保留/组播即拒绝，除非
    host 命中 ``allowed_hosts`` 或地址命中 ``allowed_cidrs``，或
    ``allow_loopback=true`` 且全部为回环地址。

    注意：DNS 解析与实际连接之间存在 TOCTOU 窗口（DNS rebinding），
    本函数只做"解析时刻"防护；严格的连接 IP 钉扎（连接已校验 IP、
    TLS SNI/Host 仍用域名）需要自定义 http.client 连接层，留作后续
    硬化项。显式 allowlist 是运维确认过的例外，不与默认拒绝混用。
    """
    from urllib.parse import urlparse
    u = urlparse(url)
    host = (u.hostname or "").lower()
    if not host:
        raise WebhookSSRFBlocked(f"webhook url 缺 host：{url}")
    if _host_allowed(host, ssrf):
        return
    literal = _literal_ip(host)
    if literal is not None:
        ips = [literal]
    elif resolve:
        try:
            infos = socket.getaddrinfo(
                host, u.port or (443 if u.scheme == "https" else 80),
                type=socket.SOCK_STREAM)
        except socket.gaierror as exc:
            # DNS 解析失败是可重试的网络问题，不是策略拒绝。
            raise WebhookDeliveryError(
                f"webhook DNS 解析失败 {host}: {exc}",
                error_category="retryable") from exc
        ips = []
        for info in infos:
            try:
                ips.append(ipaddress.ip_address(info[4][0]))
            except ValueError:  # noqa: BLE001  # noqa: swallow（单个异常地址族跳过）
                continue
        if not ips:
            raise WebhookDeliveryError(
                f"webhook DNS 未返回可用地址：{host}",
                error_category="retryable")
    else:
        return  # 不解析时只做字面 IP 检查（配置校验路径）

    if ssrf.get("allow_loopback") and all(ip.is_loopback for ip in ips):
        return
    for ip in ips:
        if _cidr_allowed(ip, ssrf):
            continue
        if _ip_blocked(ip):
            raise WebhookSSRFBlocked(
                f"webhook 目标 {host} 解析到受限地址 {ip}（"
                "回环/私网/链路本地/保留）；如确需访问，请在该端点 "
                "ssrf.allowed_hosts/allowed_cidrs 显式放行或设置 "
                "allow_loopback=true")


def _parse_retry_after(value) -> float | None:
    if value is None:
        return None
    try:
        seconds = float(str(value).strip())
    except (TypeError, ValueError):  # noqa: swallow（非 delta-seconds 视为无延迟，HTTP-date 交外层解析）
        return None
    return max(0.0, seconds) if seconds >= 0 else None


def _backoff_delay(attempt: int, retry: dict) -> float:
    base = float(retry.get("base_delay_s", 0.2))
    cap = float(retry.get("max_delay_s", 2.0))
    delay = base * (2 ** max(0, attempt - 1))
    return min(cap, max(0.0, delay))


def _send_once(endpoint: dict, payload: dict, body: bytes, *,
               event: str, secret: str, timeout: float,
               now: float, opener):
    """单次 HTTP 发送；成功返回响应状态，失败抛 WebhookDeliveryError。"""
    url = str(endpoint["url"])
    key = str(payload["idempotency_key"])
    timestamp = str(int(now()))
    nonce = _secrets.token_hex(16)
    signature = sign_body(secret, body, timestamp=timestamp, nonce=nonce)
    headers = {
        "Content-Type": "application/json; charset=utf-8",
        "User-Agent": "agent-stack-outbound-webhook/1",
        "X-Webhook-Event": event,
        "X-Webhook-Timestamp": timestamp,
        "X-Webhook-Nonce": nonce,
        "X-Webhook-Signature": signature,
        "Idempotency-Key": key,
    }
    req = urllib.request.Request(url, data=body, headers=headers,
                                 method="POST")
    try:
        resp = opener.open(req, timeout=timeout)
    except urllib.error.HTTPError as exc:
        status = int(getattr(exc, "code", 0) or 0)
        retry_after = _parse_retry_after(
            exc.headers.get("Retry-After") if exc.headers else None)
        if 300 <= status < 400:
            raise WebhookDeliveryError(
                f"webhook 拒绝跟随重定向（HTTP {status}）：{url}",
                status_code=status, error_category="non_retryable",
                endpoint=str(endpoint.get("name") or "")) from exc
        if status == 429:
            raise WebhookDeliveryError(
                f"webhook 限流（HTTP 429）：{url}",
                status_code=429, retry_after=retry_after,
                error_category="delayed",
                endpoint=str(endpoint.get("name") or "")) from exc
        if status in _RETRYABLE_STATUS:
            raise WebhookDeliveryError(
                f"webhook 临时失败（HTTP {status}）：{url}",
                status_code=status, retry_after=retry_after,
                error_category="retryable",
                endpoint=str(endpoint.get("name") or "")) from exc
        raise WebhookDeliveryError(
            f"webhook 被拒绝（HTTP {status}）：{url}",
            status_code=status, error_category="non_retryable",
            endpoint=str(endpoint.get("name") or "")) from exc
    except (TimeoutError, socket.timeout) as exc:
        raise WebhookDeliveryError(
            f"webhook 请求超时（{timeout}s）：{url}",
            error_category="retryable",
            endpoint=str(endpoint.get("name") or "")) from exc
    except urllib.error.URLError as exc:
        reason = getattr(exc, "reason", exc)
        if isinstance(reason, (TimeoutError, socket.timeout)):
            raise WebhookDeliveryError(
                f"webhook 请求超时（{timeout}s）：{url}",
                error_category="retryable",
                endpoint=str(endpoint.get("name") or "")) from exc
        raise WebhookDeliveryError(
            f"webhook 网络错误：{redact(str(reason))}",
            error_category="retryable",
            endpoint=str(endpoint.get("name") or "")) from exc
    except OSError as exc:
        raise WebhookDeliveryError(
            f"webhook 连接错误：{redact(str(exc))}",
            error_category="retryable",
            endpoint=str(endpoint.get("name") or "")) from exc

    status = int(getattr(resp, "status", None)
                 or resp.getcode() or 200)
    try:
        resp.read()
    except OSError:  # noqa: BLE001  # noqa: swallow（读响应体失败不影响 2xx 判定）
        pass
    if not (200 <= status < 300):
        raise WebhookDeliveryError(
            f"webhook 非预期状态 HTTP {status}：{url}",
            status_code=status,
            error_category=("retryable" if status in _RETRYABLE_STATUS
                             else "non_retryable"),
            endpoint=str(endpoint.get("name") or ""))
    return status


def _send_to_endpoint(endpoint: dict, row: dict, cfg: dict, *,
                      now, sleep, opener) -> dict:
    name = str(endpoint.get("name") or "")
    outcome = str(row.get("outcome") or "failed")
    event = select_event(endpoint.get("events") or [], outcome)
    if event is None:
        return {"name": name, "skipped": "event_not_subscribed",
                "event": event}

    secret_ref = str(endpoint.get("secret_ref")
                     or endpoint.get("secret_env") or "")
    secret = resolve_secret(secret_ref)
    if not secret:
        raise WebhookConfigError(
            f"端点 {name!r} 已启用但密钥引用 {secret_ref!r} 解析为空；"
            "拒绝无签名发送（请配置 env:/secret: 引用）")

    ssrf = endpoint.get("ssrf") or {}
    check_url_allowed(str(endpoint["url"]), ssrf)

    payload = build_payload(row, event)
    body = _canonical_body(payload)
    timeout = float(endpoint.get("timeout_s")
                    or cfg.get("timeout_s") or 5.0)
    retry = endpoint.get("retry") or {}
    max_attempts = int(retry.get("max_attempts", 3))

    last_error: WebhookDeliveryError | None = None
    for attempt in range(1, max_attempts + 1):
        try:
            status = _send_once(
                endpoint, payload, body, event=event, secret=secret,
                timeout=timeout, now=now, opener=opener)
            return {"name": name, "event": event, "status": status,
                    "attempts": attempt,
                    "idempotency_key": payload["idempotency_key"]}
        except WebhookDeliveryError as exc:
            last_error = exc
            # 不可重试（4xx/3xx/SSRF/配置）立即停止本端点重试。
            if exc.error_category == "non_retryable" \
                    or exc.error_category == "delayed" and attempt >= max_attempts:
                break
            if attempt >= max_attempts:
                break
            delay = _backoff_delay(attempt, retry)
            if exc.retry_after is not None:
                delay = max(delay, exc.retry_after)
            if sleep is not None:
                sleep(delay)
    assert last_error is not None
    last_error.endpoint = name
    raise last_error


def dispatch_for_row(row: dict, *, config: dict | None = None,
                     config_path: str | Path | None = None,
                     now=None, sleep=None, opener=None) -> dict:
    """把一个 delivery-outbox 行按订阅投递给所有启用端点。

    返回 ``{"enabled": bool, "endpoints": [...]}`` 审计摘要（不含密钥）。
    默认关闭 / 紧急开关 / 无端点时不发任何网络请求。任一端点最终失败
    抛 :class:`WebhookDeliveryError`（带分类），由 delivery-outbox
    记录重试或死信；调用方不得把异常当成功。
    """
    if os.environ.get("AGENT_STACK_WEBHOOK_DISABLE", "").strip().lower() \
            in ("1", "true", "yes", "on"):
        return {"enabled": False, "reason": "env_disabled",
                "endpoints": []}
    cfg = config if config is not None else load_config(config_path)
    if not cfg.get("enabled"):
        return {"enabled": False, "reason": "disabled", "endpoints": []}
    endpoints = [e for e in cfg.get("endpoints") or []
                 if isinstance(e, dict) and e.get("enabled", True)]
    if not endpoints:
        return {"enabled": True, "reason": "no_endpoints",
                "endpoints": []}

    now_fn = now or time.time
    sleep_fn = sleep if sleep is not None else time.sleep
    opener_fn = opener or httpguard.no_redirect_opener()

    results: list[dict] = []
    errors: list[WebhookDeliveryError] = []
    for ep in endpoints:
        try:
            results.append(_send_to_endpoint(
                ep, row, cfg, now=now_fn, sleep=sleep_fn,
                opener=opener_fn))
        except WebhookDeliveryError as exc:
            errors.append(exc)
            results.append({"name": str(ep.get("name") or ""),
                            "error_category": exc.error_category,
                            "status_code": exc.status_code})
    if errors:
        # 任一失败：聚合抛出，分类取最保守（有不可重试即不可重试）。
        categories = {e.error_category for e in errors}
        category = ("non_retryable" if "non_retryable" in categories
                    else ("delayed" if "delayed" in categories
                          else "retryable"))
        status = next((e.status_code for e in errors
                       if e.status_code is not None), None)
        retry_after = next((e.retry_after for e in errors
                            if e.retry_after is not None), None)
        detail = "；".join(
            f"{e.endpoint or '?'}: {str(e)[:160]}" for e in errors)
        raise WebhookDeliveryError(
            f"{len(errors)} 个 webhook 端点投递失败：{detail}",
            status_code=status, retry_after=retry_after,
            error_category=category)
    return {"enabled": True, "endpoints": results}
