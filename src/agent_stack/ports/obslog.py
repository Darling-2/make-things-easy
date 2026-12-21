"""obslog —— 结构化日志与进程内计数器的 IO 边界（ports 层）。

为什么需要
----------
此前 src 里只有 runtime/capacity 一处 stdlib logging，其余约 100 处
print：人能看，机器不能聚合——阶段转移、检查判定、失败隔离这些关键
事实没有统一的事件形状，也没有计数。OTel 那条线只是把已有账本导出，
不是日志地基。本模块补地基，不替换 print（print 保留给人看的 CLI 面）。

形状
----
每条日志一行 JSON：``{ts, level, logger, event, fields}``。
``event`` 是稳定的点分事件名（如 ``quad.check.verdict``），可变信息
一律进 ``fields``——聚合靠 event+fields，不靠解析自然语言。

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

脱敏
----
字段落日志前脱敏。模式与 store/transcripts.redact 同源，但 ports
不能反向 import store（分层方向 contracts→ports→…→flow，store 在
ports 之上），所以这里镜像同一组密钥形状模式；改模式时两处一起改。
另外 fields 里键名命中 api_key/token/password/secret/authorization
的整值打码（transcript 是纯文本没有这一层，结构化字段有键可用）。

指标
----
counter(name, labels) 进程内聚合，snapshot() 导出 Prometheus 文本。
命名复用 apps/console.metrics 的风格：``agent_stack_`` 前缀；
计数器按 Prometheus 惯例补 ``_total`` 后缀。计数持久化到
``<life>/counters.json``（``AGENT_STACK_COUNTER_FILE`` 可改路径，
设 ``off`` 关闭）：重启不清零，多进程增量在文件锁内读-改-写守恒，
snapshot 按 mtime 刷新他进程的增量。仍不是账本——丢文件即从零计。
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
_ROOT_NAME = "agent_stack"
_DEFAULT_LEVEL = "WARNING"
_MAX_FIELD_CHARS = 4000

# 与 store/transcripts._SECRET_PATTERNS 同源镜像（分层原因见模块 docstring）。
_SECRET_PATTERNS = [
    re.compile(r"(?i)\b(api[_-]?key|access[_-]?token|auth[_-]?token|token|password|passwd|secret)\s*[:=]\s*[^\s\"']+"),
    re.compile(r"\b(sk-[A-Za-z0-9_-]{16,}|ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|AKIA[0-9A-Z]{16})\b"),
    re.compile(r"(?i)authorization:\s*bearer\s+[^\s]+"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"),
]
_SENSITIVE_KEY = re.compile(
    r"(?i)(api[_-]?key|access[_-]?token|auth[_-]?token|token|password|passwd|secret|authorization)")

_lock = threading.Lock()
_counters: dict[tuple[str, tuple[tuple[str, str], ...]], float] = {}
_failures = 0
_persist_path_loaded: str | None = None
_persist_mtime: float = 0.0
_configured_sig: tuple[str, str] | None = None
_handler: logging.Handler | None = None


def redact(text: str) -> str:
    """密钥形状打码（与 transcripts.redact 同一口径）。"""
    out = str(text or "")
    for pat in _SECRET_PATTERNS:
        out = pat.sub("[REDACTED]", out)
    return out


def _clean(value):
    """fields 值清洗：键名敏感整值打码，字符串过脱敏+限长，递归容器。"""
    if isinstance(value, dict):
        return {str(k): ("[REDACTED]" if _SENSITIVE_KEY.search(str(k))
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


class _JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        event = getattr(record, "obs_event", "") or record.getMessage()
        fields = getattr(record, "obs_fields", None) or {}
        row = {
            "ts": datetime.fromtimestamp(
                record.created, tz=timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "event": redact(str(event)),
            "fields": _clean(fields),
        }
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
        level = logging.getLevelNamesMapping().get(level_name)
        if level is None:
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


def log_event(logger: logging.Logger, event: str, *,
              level: int = logging.INFO, **fields) -> None:
    """发一条结构化事件。永不抛；失败计数可见。"""
    try:
        logger.log(level, "%s", event,
                   extra={"obs_event": str(event), "obs_fields": fields})
    except Exception:  # noqa: BLE001  日志失败不拖垮主流程，计数留痕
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
    """计数器 +value 并持久化。labels 只放低基数枚举（phase/kind/verdict…），
    不要放 unit_id/topic 这类高基数字段——那是日志 fields 的活。永不抛。"""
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
    except Exception:  # noqa: BLE001  指标失败不拖垮主流程，计数留痕
        _note_failure()


def counters() -> dict[str, float]:
    """计数器当前值（程序内读）：键为 ``name{k="v"}`` 形状。"""
    with _lock:
        _ensure_loaded_locked()
        items = sorted(_counters.items())
    out: dict[str, float] = {}
    for (name, lab), val in items:
        key = name + ("{" + ",".join(f'{k}="{v}"' for k, v in lab) + "}"
                      if lab else "")
        out[key] = val
    return out


def snapshot() -> str:
    """Prometheus 文本导出（与 console.metrics 同一命名/标签风格）。

    没有样本的计数器不出现（不编 0）；失败计数器一旦有失败就出现。
    """
    with _lock:
        _ensure_loaded_locked()
        items = sorted(_counters.items())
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


__all__ = ["counter", "counters", "failures", "get_logger", "log_event",
           "redact", "reset_for_tests", "snapshot"]
