"""obslog —— 结构化日志与进程内计数器的 IO 边界（ports 层）。

为什么需要
----------
此前 src 里只有 runtime/capacity 一处 stdlib logging，其余约 100 处
print：人能看，机器不能聚合——阶段转移、检查判定、失败隔离这些关键
事实没有统一的事件形状，也没有计数。OTel 那条线只是把已有账本导出，
不是日志地基。本模块补地基，不替换 print（print 保留给人看的 CLI 面）。

形状
----
每条日志一行 JSON 统一信封：``{ts, ts_utc, pid, level, logger,
event, fields}``（ts 与 ts_utc 同值，ts 是旧读者的兼容键）。
``event`` 是稳定的点分事件名（如 ``quad.check.verdict``），可变信息
一律进 ``fields``——聚合靠 event+fields，不靠解析自然语言。

持久化事件总线（跨进程聚合）
------------------------------
计数器与关键事件同时落共享事件文件：``AGENT_STACK_EVENT_FILE``
显式指定 > ``AGENT_STACK_LOG_FILE`` > ``<life>/events.jsonl``
（life 根按 AGENT_STACK_LIFE_DIR / AGENT_STACK_HOME 推导，与
runtime/paths 同口径镜像——ports 不能反向 import runtime）。
设 ``AGENT_STACK_EVENT_FILE=off`` 关闭。snapshot()/counters()
聚合时合并事件文件里**其它进程**的 counter 行（本进程的已在内存，
按 pid 去重不双计），dashboard 因此能看到 flow/autonomy 进程的
事件与计数，不再只读自己进程的空计数器。聚合只读文件尾部
``_AGGREGATE_TAIL_BYTES``，大文件不拖垮 metrics 端点。

关键事件（verdict/intake/autonomy tick/sandbox degraded/隔离）
在默认 WARNING 下也落事件文件——stderr 安静程度不变，但事实不丢、
metrics 看得见，不靠改 systemd 单元设级别才可见。

配置（环境变量，进程内幂等；env 变了下一次 get_logger 会重配）
--------------------------------------------------------------
- ``AGENT_STACK_LOG_LEVEL``：默认 WARNING。默认只让失败/隔离类事件
  露头，与既有 capacity logger 的安静程度一致，不突然往 CLI 的
  stderr 灌 JSON；要全量事件流显式设 INFO/DEBUG。
- ``AGENT_STACK_LOG_FILE``：设了写文件（追加），没设写 stderr。
  文件打不开不抛：退回 stderr 并计数（见下）。

失败纪律
--------
日志绝不拖垮主流程：log_event / counter / 配置 / 写出任何一步失败
都不抛异常。但失败不静默——统一计入
``agent_stack_obslog_failures_total`` 计数器，snapshot() 里可见，
failures() 可直读。计数器本身是内存 dict，它再失败就无处可记，
只能吞（这是最后一道，不假装还有兜底）。

脱敏（单点地基）
----------------
字段落日志前脱敏。密钥形状模式只维护这一份：store/transcripts、
ports/audit、gateways/mcp_tools 都复用本模块 redact/clean_fields，
不再各镜像一份（镜像必漂移，JSON 形密钥曾只在转录侧被堵、日志侧
漏）。fields 里键名按词界命中 api_key/token/password/secret/
authorization/cookie 等的整值打码；``input_tokens`` 这类计数字段
不误伤（词界判定，token 后跟 s 不是敏感键）。

指标
----
counter(name, labels) 进程内聚合 + 落事件文件一行 counter 记录，
snapshot() 导出 Prometheus 文本并合并其它进程的记录（见上）。
命名复用 apps/console.metrics 的风格：``agent_stack_`` 前缀；
计数器按 Prometheus 惯例补 ``_total`` 后缀。计数双写两处：
持久化到 ``<life>/counters.json``（``AGENT_STACK_COUNTER_FILE``
可改路径，设 ``off`` 关闭；重启不清零，多进程增量在文件锁内
读-改-写守恒，snapshot 按 mtime 刷新他进程增量），同时落事件
文件一行 counter 记录（跨进程可见/可审计）。两处是同一增量的
两份拷贝，聚合取大不求和，防双计；counter 文件关闭时退回
事件文件聚合求和。仍不是账本——两文件都丢即从零计。
"""
from __future__ import annotations

import json
import logging
import os
import re
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path

DEBUG = logging.DEBUG
INFO = logging.INFO
WARNING = logging.WARNING
ERROR = logging.ERROR

ENV_LEVEL = "AGENT_STACK_LOG_LEVEL"
ENV_FILE = "AGENT_STACK_LOG_FILE"
ENV_COUNTER_FILE = "AGENT_STACK_COUNTER_FILE"
ENV_EVENT_FILE = "AGENT_STACK_EVENT_FILE"
_ROOT_NAME = "agent_stack"
_DEFAULT_LEVEL = "WARNING"
_MAX_FIELD_CHARS = 4000
#: snapshot 聚合事件文件时只读尾部这么多字节（防长跑大文件拖垮端点）。
_AGGREGATE_TAIL_BYTES = 8 * 1024 * 1024
#: 默认 WARNING 下也必须落事件文件的关键事件（前缀匹配）。
#: 这些是「一次运行能否还原」的骨架事实：判定、受理、自治节律、
#: 沙箱降级、隔离。stderr 是否打印仍由 level 配置决定。
KEY_EVENT_PREFIXES = (
    "quad.check.verdict", "quad.unit.isolated", "intake.",
    "autonomy.tick", "sandbox.",
)

# 密钥形状模式的唯一地基（transcripts/audit/mcp_tools/masking 共用，见
# 模块 docstring）。每条带替换串：保留键名/结构供复盘，只打码值。
# 键名按「段」判：OPENAI_API_KEY / DASH_TOKEN / AWS_SECRET_ACCESS_KEY /
# MY_PASSWORD 这类 env 名形的敏感段在中间或结尾，旧版只认键名恰好以
# 敏感词开头（\b 在下划线前不成立），env dump 全线漏打码。
# *_key 结尾默认敏感（GATEWAY_KEY），仅明确的非凭据键名豁免
# （sort_key/cache_key/public_key…）；monkey/keyboard 这类无分隔符的
# 普通词不命中（段必须被 [_-] 或键名边界界定）。
_BENIGN_KEY_PREFIX = (
    r"sort|cache|primary|foreign|public|partition|shard|row|column|"
    r"index|unique|composite|natural|surrogate|routing|lookup|dict|map|"
    r"hot|cold|group|order")
_SECRET_SEGMENT = (
    r"api[_-]?key|access[_-]?key|secret[_-]?key|private[_-]?key|"
    r"client[_-]?secret|access[_-]?token|refresh[_-]?token|"
    r"auth[_-]?token|id[_-]?token|password|passwd|secret|token|"
    r"credentials?|x-api-key|x-auth-token")
# 完整键名（可带任意前后段）：供 KV 模式与 masking 共用，单一来源。
SECRET_KEY_PATTERN = (
    r"(?:(?!(?:(?:" + _BENIGN_KEY_PREFIX + r")[_-]key)(?![A-Za-z0-9]))"
    r"(?:[A-Za-z0-9]+[_-])*(?:(?:" + _SECRET_SEGMENT + r")"
    r"(?:[_-][A-Za-z0-9]+)*|key))")
_SECRET_KEY = SECRET_KEY_PATTERN
# 已知厂商 token 前缀（单一来源，masking 共用）。
VENDOR_TOKEN_PATTERN = (
    r"(?:sk-[A-Za-z0-9_-]{8,}|gh[pousr]_[A-Za-z0-9]{8,}|"
    r"github_pat_[A-Za-z0-9_]{8,}|(?:AKIA|ASIA)[0-9A-Z]{12,}|"
    r"xox[baprs]-[A-Za-z0-9-]{10,}|AIza[0-9A-Za-z_-]{20,}|"
    r"glpat-[A-Za-z0-9_-]{16,}|npm_[A-Za-z0-9]{20,}|"
    r"gsk_[A-Za-z0-9]{16,}|hf_[A-Za-z0-9]{16,}|r8_[A-Za-z0-9]{16,}|"
    r"xai-[A-Za-z0-9]{16,}|pplx-[A-Za-z0-9]{16,}|"
    r"dop_v1_[A-Za-z0-9]{16,}|shpat_[A-Za-z0-9]{16,}|"
    r"ya29\.[A-Za-z0-9_-]{16,}|sq0atp-[A-Za-z0-9_-]{16,})")
_SECRET_PATTERNS: list[tuple[re.Pattern, str]] = [
    # 私钥块整段（含跨行）——必须最先，免得内部行被其它模式切碎。
    # 截断块（无 END，日志截尾常见）同样整段打码到文末/空行。
    (re.compile(
        r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?"
        r"(?:-----END [A-Z ]*PRIVATE KEY-----|(?=\n[ \t]*\n)|$)"),
     "[REDACTED]"),
    # Authorization: Bearer/Basic/Token …（含 JSON 形 "Authorization": "…"）
    (re.compile(
        r"(?i)([\"']?authorization[\"']?\s*[:=]\s*[\"']?"
        r"(?:bearer|basic|token)\s+)[^\s\"',;]+"), r"\1[REDACTED]"),
    (re.compile(
        r"(?i)([\"']?authorization[\"']?\s*[:=]\s*[\"'])[^\"']*([\"'])"),
     r"\1[REDACTED]\2"),
    # Cookie / Set-Cookie 整行值（会话 cookie 等同凭据）。
    (re.compile(r"(?im)^([ \t]*[\"']?(?:set-)?cookie[\"']?\s*[:=]\s*)[^\r\n]+"),
     r"\1[REDACTED]"),
    (re.compile(
        r"(?i)([\"'](?:set-)?cookie[\"']\s*:\s*[\"'])[^\"']*([\"'])"),
     r"\1[REDACTED]\2"),
    # 裸 Bearer/Basic 凭据（无 Authorization 键名时）。
    (re.compile(
        r"(?i)(\b(?:bearer|basic)\s+)[A-Za-z0-9._~+/=-]{8,}"),
     r"\1[REDACTED]"),
    # JSON / 带引号键值："api_key": "…"、'OPENAI_API_KEY': '…'。
    # 键名左侧须是引号或非键名字符，防 xapi_key 这类粘连误判。
    (re.compile(
        r"(?i)([\"'](?:" + _SECRET_KEY + r")[\"']\s*[:=]\s*[\"'])"
        r"[^\"']*([\"'])"), r"\1[REDACTED]\2"),
    (re.compile(
        r"(?i)(?<![A-Za-z0-9_-])((?:" + _SECRET_KEY + r")\s*[:=]\s*[\"'])"
        r"[^\"']*([\"'])"), r"\1[REDACTED]\2"),
    # 无引号键值：OPENAI_API_KEY=… / DASH_TOKEN=… / password: …
    (re.compile(
        r"(?i)(?<![A-Za-z0-9_-])((?:" + _SECRET_KEY + r")\s*[:=]\s*)"
        r"[^\s\"',;}\]&]+"),
     r"\1[REDACTED]"),
    # home 路径用户名（结构保留）：C:\Users\<名>\…、/home/<名>/…、
    # /Users/<名>/…、UNC \\host\Users\<名>\…。用户名进转录/账本/交付
    # 即个人信息，且 doctor diff 旧版漏 Windows 形。
    (re.compile(r"(?i)([A-Za-z]:\\Users\\)[^\\/\s\"']+"), r"\1[REDACTED]"),
    (re.compile(r"(\\\\[^\\\s\"']+\\Users\\)[^\\/\s\"']+"),
     r"\1[REDACTED]"),
    (re.compile(r"(/(?:home|Users)/)[^/\s\"']+"), r"\1[REDACTED]"),
    # URL query 密钥：?key=…&token=…（保留参数名供复盘）
    (re.compile(
        r"(?i)([?&](?:api[_-]?key|access[_-]?token|auth[_-]?token|"
        r"token|key|secret|password|auth|signature|sig)=)[^&#\s\"']+"),
     r"\1[REDACTED]"),
    # DSN 口令：scheme://user:pass@host
    (re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://[^/\s:@\"']+:)[^@\s/\"']+@"),
     r"\1[REDACTED]@"),
    # JWT（三段 base64url，eyJ 开头）
    (re.compile(
        r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\."
        r"[A-Za-z0-9_-]{8,}\b"), "[REDACTED]"),
    # 已知厂商 token 前缀
    (re.compile(r"\b" + VENDOR_TOKEN_PATTERN + r"\b"), "[REDACTED]"),
]
# 敏感键名按段判：input_tokens/output_tokens 是计数不是凭据（tokens
# 复数段不算 token 段）；OPENAI_API_KEY/DASH_TOKEN/GATEWAY_KEY 整值
# 打码；sort_key/cache_key/public_key 等明确非凭据键名豁免。
_SENSITIVE_KEY = re.compile(
    r"(?i:^(?:" + SECRET_KEY_PATTERN + r")$|"
    r"(?:^|[_-])(?:authorization|cookie)(?:$|[_-]))")

_lock = threading.Lock()
_counters: dict[tuple[str, tuple[tuple[str, str], ...]], float] = {}
_failures = 0
_persist_path_loaded: str | None = None
_persist_mtime: float = 0.0
_configured_sig: tuple[str, str] | None = None
_handler: logging.Handler | None = None


def open_secure_append(path, *, binary: bool = False,
                       read_write: bool = False):
    """账本/事件文件安全追加打开：O_NOFOLLOW + 0600 + fchmod 收紧。

    旧版各账本默认 mode 打开，umask 022 即 0644——转录 0600 的
    口径没贯彻到账本面。已存在的宽权限文件也 fchmod 收紧。
    Windows 无 POSIX 位，fchmod 尽力而为（ACL 面另行明示）。
    """
    flags = ((os.O_RDWR if read_write else os.O_WRONLY)
             | os.O_CREAT | os.O_APPEND
             | getattr(os, "O_NOFOLLOW", 0))
    fd = os.open(path, flags, 0o600)
    try:
        os.fchmod(fd, 0o600)
    except (OSError, AttributeError):  # noqa: swallow（Windows 无 POSIX 位，尽力而为）
        pass
    if binary:
        return os.fdopen(fd, "a+b")
    return os.fdopen(fd, "a", encoding="utf-8")


def redact(text: str) -> str:
    """密钥形状打码（全仓唯一地基，结构保留供复盘）。"""
    out = str(text or "")
    for pat, repl in _SECRET_PATTERNS:
        out = pat.sub(repl, out)
    return out


# 仅 PII 的家目录路径模式（C:\Users\<名>、\\host\Users\<名>、/home|/Users/<名>）：
# redact 要打码它们，但交付密钥闸不该因此把整份正常脚本/调研文档拒之门外。
_PII_PATH_PATTERNS = frozenset({9, 10, 11})
_STRONG_KEY_WORDS = (
    "password", "passwd", "secret", "token", "credential", "api_key",
    "apikey", "access_key", "private_key", "auth_key", "secret_key",
    "master_key")


def _kv_looks_secret(hit: str) -> bool:
    """低置信 KV 命中（key=value / "api_key": "..."）是否真像凭据。"""
    sep = re.search(r"[:=]\s*", hit)
    if not sep:
        return False
    key = hit[:sep.start()].strip().strip("\"'").lower()
    val = hit[sep.end():].strip().strip("\"'")
    if len(val) < 8 or "(" in val or "lambda" in val:
        return False
    if any(word in key for word in _STRONG_KEY_WORDS):
        return True
    # 弱键名（裸 key/sort_key 等）只认含数字的值：否则 `key=value...` 这类
    # 文档占位/代码字面量会被误判成凭据。
    return any(c.isdigit() for c in val)


def _bare_auth_looks_secret(hit: str) -> bool:
    """裸 `Bearer/Basic <token>` 命中是否是凭据（排除 `Basic attributes`、
    `BASIC\\n self.layout_engine` 这类大写枚举/散文误伤）。"""
    parts = hit.split(None, 1)
    token = parts[1] if len(parts) > 1 else ""
    if len(token) < 8:
        return False
    return any(c.isdigit() or c.isupper() or c in "+/=" for c in token)


def secret_material_hit(text: str) -> bool:
    """文本是否含凭据形状（交付密钥闸专用；不计纯 PII 家目录路径）。

    与 ``redact()`` 的口径差异：redact 为日志脱敏会连带打码家目录用户名，且
    低置信 KV/裸 Basic 模式在代码/文档里易误伤（`key = (...)`、`key=lambda`、
    `brand_key = "mte"`、`Basic attributes`、`/Users/<name>/...`）。若直接用
    ``redact(text) != text`` 当密钥闸，正常脚本/调研文档会被整份拒绝进不了交付
    包（真实任务实测 80 个文件被误拒）。交付闸只拦真实凭据形状。
    """
    s = str(text or "")
    for i, (pat, _repl) in enumerate(_SECRET_PATTERNS):
        if i in _PII_PATH_PATTERNS:
            continue
        for m in pat.finditer(s):
            hit = m.group(0)
            if i == 5 and not _bare_auth_looks_secret(hit):
                continue
            if i in (6, 7, 8) and not _kv_looks_secret(hit):
                continue
            return True
    return False


def is_sensitive_key(key) -> bool:
    """键名是否敏感（词界判定，input_tokens 等计数不算）。"""
    return bool(_SENSITIVE_KEY.search(str(key)))


def _clean(value):
    """fields 值清洗：键名敏感整值打码，字符串过脱敏+限长，递归容器。"""
    if isinstance(value, dict):
        return {str(k): ("[REDACTED]" if is_sensitive_key(k)
                         else _clean(v))
                for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_clean(v) for v in value]
    if isinstance(value, str):
        out = redact(value)
        if len(out) > _MAX_FIELD_CHARS:
            out = out[:_MAX_FIELD_CHARS] + "…[truncated]"
        return out
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return redact(str(value))[:_MAX_FIELD_CHARS]


def clean_fields(value):
    """公开的脱敏清洗（audit 等同层模块共用同一口径，不再镜像一份）。"""
    return _clean(value)


def _note_failure() -> None:
    global _failures
    try:
        with _lock:
            _failures += 1
            key = ("agent_stack_obslog_failures_total", ())
            _counters[key] = _counters.get(key, 0) + 1
    except Exception:  # noqa: BLE001  # noqa: swallow（计数器是最后一道兜底，它失败无处可记）
        pass


def failures() -> int:
    """本进程累计的日志/指标失败数（配置失败、写出失败、事件构造失败）。"""
    return _failures


def _envelope(*, event: str, level_name: str, logger_name: str,
              fields: dict, created: float | None = None) -> dict:
    """统一事件信封。ts 保留给旧读者，ts_utc/pid 是跨进程聚合的键。"""
    ts = datetime.fromtimestamp(
        created if created is not None else datetime.now(timezone.utc).timestamp(),
        tz=timezone.utc).isoformat()
    return {
        "ts": ts,
        "ts_utc": ts,
        "pid": os.getpid(),
        "level": level_name,
        "logger": logger_name,
        "event": redact(str(event)),
        "fields": _clean(fields),
    }


class _JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        event = getattr(record, "obs_event", "") or record.getMessage()
        fields = getattr(record, "obs_fields", None) or {}
        row = _envelope(event=str(event), level_name=record.levelname,
                        logger_name=record.name, fields=fields,
                        created=record.created)
        return json.dumps(row, ensure_ascii=False, default=str)


class _SafeStreamHandler(logging.StreamHandler):
    """写出失败只计数、不抛、不往 stderr 喷 logging 内部 traceback。"""

    def handleError(self, record):  # noqa: ARG002  签名由 logging 定
        _note_failure()


class _SafeFileHandler(logging.FileHandler):
    def handleError(self, record):  # noqa: ARG002  签名由 logging 定
        _note_failure()


def _make_handler(target: str) -> logging.Handler:
    if target:
        path = Path(os.path.expanduser(target))
        path.parent.mkdir(parents=True, exist_ok=True)
        handler: logging.Handler = _SafeFileHandler(
            path, mode="a", encoding="utf-8")
    else:
        handler = _SafeStreamHandler(sys.stderr)
    handler.setFormatter(_JsonFormatter())
    return handler


def _configure() -> None:
    """按当前 env 配置 agent_stack 根 logger；签名未变则幂等跳过。"""
    global _configured_sig, _handler
    level_name = (os.environ.get(ENV_LEVEL) or _DEFAULT_LEVEL).strip().upper()
    target = (os.environ.get(ENV_FILE) or "").strip()
    sig = (level_name, target)
    with _lock:
        if sig == _configured_sig:
            return
        # Python 3.11+ 才有 getLevelNamesMapping；3.10 用 getLevelName 兜底
        # （已知名字返回 int，未知返回字符串 → 按非法 level 处理）。
        mapping_fn = getattr(logging, "getLevelNamesMapping", None)
        level = (mapping_fn().get(level_name) if callable(mapping_fn)
                 else logging.getLevelName(level_name))
        if not isinstance(level, int):
            level = logging.WARNING
            _note_failure_locked()
        try:
            handler = _make_handler(target)
        except Exception:  # noqa: BLE001  日志目标不可写：退 stderr 并计数
            _note_failure_locked()
            handler = _make_handler("")
        root = logging.getLogger(_ROOT_NAME)
        if _handler is not None:
            root.removeHandler(_handler)
            try:
                _handler.close()
            except Exception:  # noqa: BLE001  # noqa: swallow（旧 handler 关不掉不挡新配置）
                pass
        root.addHandler(handler)
        root.setLevel(level)
        root.propagate = False
        _handler = handler
        _configured_sig = sig


def _note_failure_locked() -> None:
    """已持 _lock 时的失败计数（_note_failure 会重复取锁）。"""
    global _failures
    _failures += 1
    key = ("agent_stack_obslog_failures_total", ())
    _counters[key] = _counters.get(key, 0) + 1


def get_logger(name: str) -> logging.Logger:
    """取（并按 env 幂等配置）一个 agent_stack 命名空间下的 logger。

    传 __name__ 即可；不在 agent_stack.* 下的名字自动挂到命名空间内，
    保证都走同一 handler/level。配置失败不抛（见模块 docstring）。
    """
    try:
        _configure()
    except Exception:  # noqa: BLE001  配置兜底失败也不能拖垮调用方
        _note_failure()
    full = str(name or _ROOT_NAME)
    if full != _ROOT_NAME and not full.startswith(_ROOT_NAME + "."):
        full = f"{_ROOT_NAME}.{full}"
    return logging.getLogger(full)


def event_file() -> Path | None:
    """共享事件文件路径。off 关闭；显式 env > LOG_FILE > <life>/events.jsonl。

    life 根推导与 runtime/paths.life_dir 同口径镜像（ports 不能 import
    runtime）：AGENT_STACK_LIFE_DIR > AGENT_STACK_HOME/life > ~/life。
    """
    explicit = (os.environ.get(ENV_EVENT_FILE) or "").strip()
    if explicit.lower() in ("off", "none", "0"):
        return None
    if explicit:
        return Path(os.path.expanduser(explicit))
    log_file = (os.environ.get(ENV_FILE) or "").strip()
    if log_file:
        return Path(os.path.expanduser(log_file))
    life = os.environ.get("AGENT_STACK_LIFE_DIR") or str(
        Path(os.environ.get("AGENT_STACK_HOME") or Path.home()) / "life")
    return Path(life) / "events.jsonl"


def _is_key_event(event: str) -> bool:
    return str(event).startswith(KEY_EVENT_PREFIXES)


def _persist_row(row: dict) -> None:
    """把一行信封追加进共享事件文件（跨进程 flock + fsync）。失败只计数。"""
    path = event_file()
    if path is None:
        return
    try:
        from agent_stack.ports import filelock as _fl
        path.parent.mkdir(parents=True, exist_ok=True)
        with open_secure_append(path) as fh:
            _fl.lock(fh)
            try:
                fh.write(json.dumps(row, ensure_ascii=False, default=str)
                         + "\n")
                fh.flush()
                os.fsync(fh.fileno())
            finally:
                _fl.unlock(fh)
    except Exception:  # noqa: BLE001  事件总线写失败不拖垮主流程，计数留痕
        _note_failure()


def log_event(logger: logging.Logger, event: str, *,
              level: int = logging.INFO, **fields) -> None:
    """发一条结构化事件。永不抛；失败计数可见。

    关键事件（KEY_EVENT_PREFIXES）与 WARNING+ 事件另落共享事件文件，
    默认 WARNING 下 INFO 级判定/受理/tick 也不丢（见模块 docstring）。
    LOG_FILE 已配置且 handler 会写出时不重复落（同一文件只写一行）。
    """
    try:
        logger.log(level, "%s", event,
                   extra={"obs_event": str(event), "obs_fields": fields})
    except Exception:  # noqa: BLE001  日志失败不拖垮主流程，计数留痕
        _note_failure()
    try:
        if not (_is_key_event(event) or level >= logging.WARNING):
            return
        log_file = (os.environ.get(ENV_FILE) or "").strip()
        if log_file and not (os.environ.get(ENV_EVENT_FILE) or "").strip():
            # handler 就是事件文件的写者，level 过滤是运维对该文件的
            # 选择，不绕过它另写一行；关键事件默认可见走默认事件文件。
            return
        _persist_row(_envelope(
            event=str(event),
            level_name=logging.getLevelName(level),
            logger_name=logger.name, fields=fields))
    except Exception:  # noqa: BLE001  持久化失败不拖垮主流程，计数留痕
        _note_failure()


def _metric_name(name: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_]", "_", str(name or "unnamed")).lower()
    if not cleaned.startswith("agent_stack_"):
        cleaned = "agent_stack_" + cleaned
    if not cleaned.endswith("_total"):
        cleaned += "_total"
    return cleaned


def _counter_file() -> Path | None:
    """计数持久化文件：env 指定 > life/counters.json；off 关闭。

    life 推导与 ports/state、ports/event 同一契约（分层原因见彼处注释）。
    """
    raw = (os.environ.get(ENV_COUNTER_FILE) or "").strip()
    if raw.lower() == "off":
        return None
    if raw:
        return Path(os.path.expanduser(raw))
    life = Path(os.environ.get("AGENT_STACK_LIFE_DIR")
                or (Path(os.environ.get("AGENT_STACK_HOME") or Path.home())
                    / "life")).expanduser()
    return life / "counters.json"


def _read_counter_file(path: Path) -> dict:
    try:
        row = json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001  # noqa: swallow（坏/缺计数文件按空处理，计数从零重建不阻塞）
        return {}
    out = {}
    for item in row.get("counters") or [] if isinstance(row, dict) else []:
        try:
            lab = tuple(sorted((str(k), str(v))
                               for k, v in (item.get("labels") or {}).items()))
            out[(str(item["name"]), lab)] = float(item["value"])
        except Exception:  # noqa: BLE001  # noqa: swallow（坏行跳过，其余计数照常恢复）
            continue
    return out


def _ensure_loaded_locked() -> None:
    """持 _lock 调用：首次/路径变更/mtime 变更时从文件恢复计数。

    首次/路径变更/mtime 变更都与文件合并取大——计数只增不减，取大
    不丢增量也不回退（内存里未持久化的失败计数也保得住）。
    """
    global _persist_path_loaded, _persist_mtime
    path = _counter_file()
    key = str(path) if path else ""
    if key != _persist_path_loaded:
        _persist_path_loaded = key
        _persist_mtime = 0.0
        if path is not None:
            for k, v in _read_counter_file(path).items():
                if v > _counters.get(k, 0):
                    _counters[k] = v
            try:
                _persist_mtime = path.stat().st_mtime
            except OSError:
                _persist_mtime = 0.0
        return
    if path is None:
        return
    try:
        mtime = path.stat().st_mtime
    except OSError:  # noqa: swallow（计数文件暂不存在：无他进程增量可合并，内存值即现状）
        return
    if mtime > _persist_mtime:
        for k, v in _read_counter_file(path).items():
            if v > _counters.get(k, 0):
                _counters[k] = v
        _persist_mtime = mtime


def _persist_locked(delta_key, delta_value: float) -> None:
    """持 _lock 调用：文件锁内读-改-写，跨进程增量守恒；失败只计数。"""
    global _persist_mtime
    path = _counter_file()
    if path is None:
        return
    try:
        from agent_stack.ports import filelock
        path.parent.mkdir(parents=True, exist_ok=True)
        lock_path = path.with_suffix(path.suffix + ".lock")
        with open(lock_path, "a+", encoding="utf-8") as fh:
            filelock.lock(fh)
            try:
                disk = _read_counter_file(path)
                disk[delta_key] = disk.get(delta_key, 0) + float(delta_value)
                # 内存里他进程已持久化的值以磁盘为准，避免覆盖回退。
                for k, v in disk.items():
                    if v > _counters.get(k, 0):
                        _counters[k] = v
                rows = [{"name": name, "labels": dict(lab), "value": val}
                        for (name, lab), val in sorted(disk.items())]
                tmp = path.with_suffix(path.suffix + ".tmp")
                tmp.write_text(json.dumps(
                    {"version": 1, "counters": rows},
                    ensure_ascii=False, sort_keys=True), encoding="utf-8")
                os.replace(tmp, path)
                _persist_mtime = path.stat().st_mtime
            finally:
                filelock.unlock(fh)
    except Exception:  # noqa: BLE001  持久化失败不拖垮主流程，内存计数照常
        _note_failure_locked()


def counter(name: str, labels: dict | None = None,
            value: float = 1) -> None:
    """计数器 +value：进程内聚合 + counters.json 持久化（重启不清零）
    + 事件文件一行记录（跨进程可见）。labels 只放低基数枚举
    （phase/kind/verdict…），不要放 unit_id/topic 这类高基数字段——
    那是日志 fields 的活。永不抛。"""
    try:
        lab = tuple(sorted(
            (re.sub(r"[^a-zA-Z0-9_]", "_", str(k)),
             redact(str(v))[:128])
            for k, v in (labels or {}).items()))
        key = (_metric_name(name), lab)
        with _lock:
            _ensure_loaded_locked()
            _counters[key] = _counters.get(key, 0) + float(value)
            _persist_locked(key, float(value))
        _persist_row(_envelope(
            event="obslog.counter", level_name="INFO",
            logger_name=f"{_ROOT_NAME}.obslog",
            fields={"name": key[0], "labels": dict(lab),
                    "value": float(value)}))
    except Exception:  # noqa: BLE001  指标失败不拖垮主流程，计数留痕
        _note_failure()


def _file_counters() -> dict[tuple[str, tuple[tuple[str, str], ...]], float]:
    """从事件文件尾部聚合其它进程的 counter 记录（本 pid 已在内存，不双计）。

    坏行跳过（半截行/旧格式事件行不是 counter 记录）；文件不存在或
    读不了返回空——metrics 少一节诚实缺失，不编 0、不抛。
    """
    path = event_file()
    if path is None:
        return {}
    try:
        size = path.stat().st_size
        with path.open("rb") as fh:
            if size > _AGGREGATE_TAIL_BYTES:
                fh.seek(size - _AGGREGATE_TAIL_BYTES)
                fh.readline()  # 丢弃可能被截断的首行
            raw = fh.read()
    except OSError:
        return {}
    out: dict[tuple[str, tuple[tuple[str, str], ...]], float] = {}
    for line in raw.decode("utf-8", "replace").splitlines():
        if '"obslog.counter"' not in line:
            continue
        try:
            row = json.loads(line)
            if row.get("event") != "obslog.counter" \
                    or int(row.get("pid") or 0) == os.getpid():
                continue
            fields = row.get("fields") or {}
            lab = tuple(sorted(
                (str(k), str(v))
                for k, v in (fields.get("labels") or {}).items()))
            key = (_metric_name(str(fields.get("name") or "")), lab)
            out[key] = out.get(key, 0) + float(fields.get("value") or 0)
        except (ValueError, TypeError, AttributeError):  # noqa: swallow（坏行只少一个样本，不挡其余聚合）
            continue
    return out


def _merged_counters() -> list[tuple[tuple[str, tuple], float]]:
    """内存（已合并 counters.json 的他进程增量/重启恢复）与事件文件
    他进程 counter 记录的合一视图。

    双写防双计：counters.json 累计值与事件文件增量行是同一批增量
    的两份拷贝，counter 文件启用时取大不求和（事件行只补 counters
    文件缺失/被删时仍在窗口内的量）；counter 文件关闭（off）时
    没有累计拷贝，退回事件聚合求和（本进程内存 + 他进程行）。
    """
    with _lock:
        _ensure_loaded_locked()
        merged = dict(_counters)
    file_counters = _file_counters()
    if _counter_file() is None:
        for key, val in file_counters.items():
            merged[key] = merged.get(key, 0) + val
    else:
        for key, val in file_counters.items():
            if val > merged.get(key, 0):
                merged[key] = val
    return sorted(merged.items())


def counters() -> dict[str, float]:
    """计数器当前值（程序内读）：键为 ``name{k="v"}`` 形状。

    含他进程计数（counters.json 合并 + 事件文件记录，见
    _merged_counters 防双计口径），dashboard 读得到 flow 的计数。
    """
    items = _merged_counters()
    out: dict[str, float] = {}
    for (name, lab), val in items:
        key = name + ("{" + ",".join(f'{k}="{v}"' for k, v in lab) + "}"
                      if lab else "")
        out[key] = val
    return out


def snapshot() -> str:
    """Prometheus 文本导出（与 console.metrics 同一命名/标签风格）。

    没有样本的计数器不出现（不编 0）；失败计数器一旦有失败就出现。
    合并事件文件中其它进程的 counter 记录（跨进程聚合）。
    """
    items = _merged_counters()
    out: list[str] = []
    current = ""
    for (name, lab), val in items:
        if name != current:
            out.append(f"# HELP {name} agent-stack process counter")
            out.append(f"# TYPE {name} counter")
            current = name
        lab_text = ",".join(
            f'{k}="{v.replace(chr(92), chr(92) * 2).replace(chr(34), chr(92) + chr(34))}"'
            for k, v in lab)
        num = int(val) if float(val).is_integer() else val
        out.append(f"{name}{{{lab_text}}} {num}" if lab_text
                   else f"{name} {num}")
    return "\n".join(out) + ("\n" if out else "")


def reset_for_tests() -> None:
    """清内存计数与配置签名（测试隔离用；持久化文件保留，下一次读按
    文件恢复——正好模拟进程重启）。"""
    global _failures, _configured_sig, _handler
    global _persist_path_loaded, _persist_mtime
    with _lock:
        _counters.clear()
        _persist_path_loaded = None
        _persist_mtime = 0.0
        _failures = 0
        _configured_sig = None
        if _handler is not None:
            logging.getLogger(_ROOT_NAME).removeHandler(_handler)
            try:
                _handler.close()
            except Exception:  # noqa: BLE001  # noqa: swallow（测试清理，关不掉不挡重置）
                pass
            _handler = None


__all__ = ["KEY_EVENT_PREFIXES", "clean_fields", "counter", "counters",
           "event_file", "failures", "get_logger", "is_sensitive_key",
           "log_event", "redact", "reset_for_tests", "snapshot"]
