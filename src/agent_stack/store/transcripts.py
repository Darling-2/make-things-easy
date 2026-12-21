"""transcripts —— 系统自己的会话转录账本（与 agent 运行时无关）。

为什么需要
----------
此前"对话记录"只存在于 Hermes 的 `state.db`：一旦执行引擎换成
claude / codex / 自研 CLI / HTTP agent / 系统外的人工 agent，系统就只剩
一个 rc 和一段 stdout，拓扑页点进去是空的。用户要求系统像接口/容器一样
把 agent 的**结果、文件、对话**留下来——那就必须有一个运行时中立的转录层。

落点（都在 topic 目录内，跟着项目走）：

    <topics>/<topic>/transcripts/<key>.jsonl        每轮一行，只追加
    <topics>/<topic>/captures/<key>/<stamp>/<file>  对方声明的产物副本

去重与边界：
  · 单段文本最多 64KB，超出截断并记 `*_truncated`（不丢"发生过"这件事）；
  · 单文件最多 32MB、单轮最多 100 个文件，超出记在 `skipped` 里；
  · 追加走跨平台文件锁（Windows 用 msvcrt），并发会话不会互相覆盖。
"""
from __future__ import annotations

import json
import os
import re
import shutil
from datetime import datetime
from pathlib import Path

from agent_stack.core.hash import sha256_file
from agent_stack.ports import filelock as FILELOCK
from agent_stack.ports import obslog as OBSLOG

MAX_TEXT = 64 * 1024
MAX_CAPTURE_BYTES = 32 * 1024 * 1024
MAX_CAPTURE_FILES = 100
TRANSCRIPT_DIR = "transcripts"
CAPTURE_DIR = "captures"


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _stamp() -> str:
    """captures 子目录名：带微秒，避免同槽位并发轮次撞在同一目录。"""
    return datetime.now().strftime("%Y%m%d-%H%M%S-%f")


def _safe_topic(name: str) -> str:
    s = "".join(c for c in str(name or "") if c.isalnum() or c in "-_.")
    return s.strip(".") or "_adhoc"


def _safe_key(key: str) -> str:
    """会话槽名 → 文件名。冒号是槽位分隔符，落盘时换成 `__`。"""
    s = str(key or "session")
    s = s.replace(":", "__").replace("/", "-").replace("\\", "-")
    s = "".join(c for c in s if c.isalnum() or c in "-_.")
    return s.strip(".") or "session"


def transcript_dir(root: Path | str, topic: str) -> Path:
    return Path(root) / _safe_topic(topic) / TRANSCRIPT_DIR


def transcript_path(root: Path | str, topic: str, key: str) -> Path:
    return transcript_dir(root, topic) / f"{_safe_key(key)}.jsonl"


_SECRET_KEY = (
    r"api[_-]?key|access[_-]?token|refresh[_-]?token|auth[_-]?token|"
    r"id[_-]?token|client[_-]?secret|private[_-]?key|password|passwd|"
    r"secret|token|x-api-key|x-auth-token")
# 脱敏口径单点化：先过 ports.obslog.redact（日志/审计同一地基），再补
# 转录里常见的 JSON/header/URL/DSN 形状。obslog 在 ports 层不能反向
# import store，所以扩展模式住在这里；两边共同的形状只维护一份地基，
# 本表只写增量，新增形状时先想它该不该进 obslog 地基。
_SECRET_PATTERNS: list[tuple[re.Pattern, str]] = [
    # 私钥块整段（含跨行）——必须最先，免得内部行被其它模式切碎。
    (re.compile(
        r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?"
        r"-----END [A-Z ]*PRIVATE KEY-----"), "[REDACTED]"),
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
    # JSON / 带引号键值："api_key": "…"、'password': '…'、x-api-key: "…"
    (re.compile(
        r"(?i)([\"']?(?:" + _SECRET_KEY + r")[\"']?\s*[:=]\s*[\"'])"
        r"[^\"']*([\"'])"), r"\1[REDACTED]\2"),
    # 无引号键值：api_key=… / password: …
    (re.compile(
        r"(?i)\b((?:" + _SECRET_KEY + r")\s*[:=]\s*)[^\s\"',;}\]]+"),
     r"\1[REDACTED]"),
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
    (re.compile(
        r"\b(?:sk-[A-Za-z0-9_-]{16,}|ghp_[A-Za-z0-9]{20,}|"
        r"github_pat_[A-Za-z0-9_]{20,}|AKIA[0-9A-Z]{16}|"
        r"xox[baprs]-[A-Za-z0-9-]{10,}|AIza[0-9A-Za-z_-]{20,}|"
        r"glpat-[A-Za-z0-9_-]{16,}|npm_[A-Za-z0-9]{20,})\b"),
     "[REDACTED]"),
]

_SENSITIVE_META_KEY = re.compile(
    r"(?i)(?:^|[_-])(?:api[_-]?key|access[_-]?token|refresh[_-]?token|"
    r"auth[_-]?token|id[_-]?token|client[_-]?secret|private[_-]?key|"
    r"password|passwd|secret|token|authorization|cookie|x-api-key)"
    r"(?:$|[_-])")


def redact(text: str) -> str:
    """转录落盘前脱敏：密钥形态不进账本，结构保留供复盘。

    先过 obslog 地基（与日志/审计同口径），再过本表增量形状
    （JSON 键值、header、URL query、DSN、JWT）。
    """
    out = OBSLOG.redact(str(text or ""))
    for pat, repl in _SECRET_PATTERNS:
        out = pat.sub(repl, out)
    return out


def _clean_meta(value, _depth: int = 0):
    """meta 递归脱敏：敏感键整值打码，字符串过 redact，容器限深限宽。

    不直接用 obslog.clean_fields：它的敏感键是子串匹配，
    ``input_tokens`` 这类计数字段会被误打码；这里按词界判键。
    """
    if _depth > 8:
        return "[TRUNCATED]"
    if isinstance(value, dict):
        out = {}
        for k, v in list(value.items())[:200]:
            key = redact(str(k))[:200]
            out[key] = ("[REDACTED]" if _SENSITIVE_META_KEY.search(str(k))
                        else _clean_meta(v, _depth + 1))
        return out
    if isinstance(value, (list, tuple, set)):
        return [_clean_meta(v, _depth + 1) for v in list(value)[:200]]
    if isinstance(value, str):
        return redact(value)[:MAX_TEXT]
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return redact(str(value))[:MAX_TEXT]


def _clip(text: str) -> tuple[str, bool]:
    raw = str(text or "")
    if len(raw) <= MAX_TEXT:
        return raw, False
    return raw[:MAX_TEXT], True


def _hash(path: Path) -> str:
    return sha256_file(path)


_SENSITIVE_PARTS = {".ssh", ".aws", ".gnupg", ".kube", ".config"}
_SENSITIVE_NAMES = {".env", "id_rsa", "id_ed25519", "credentials",
                    ".netrc", ".npmrc", ".pypirc", "secrets.env",
                    "stack.env", "auth.json"}
_SENSITIVE_SUFFIXES = {".pem", ".key", ".p12", ".pfx", ".keystore"}


def _sensitive_path(src: Path) -> bool:
    parts = [part.lower() for part in src.parts]
    name = src.name.lower()
    in_private = any(a == "config" and b == "private"
                     for a, b in zip(parts, parts[1:]))
    return bool(in_private or set(parts) & _SENSITIVE_PARTS
                or name in _SENSITIVE_NAMES
                or src.suffix.lower() in _SENSITIVE_SUFFIXES
                or "secret" in name or "token" in name
                or name.startswith(".env."))


def _contains_secret(path: Path) -> bool:
    """捕获内容扫描：文本里命中密钥形状即拒绝（不打码复制）。

    产物副本的价值是原样复盘，打码后哈希/内容都对不上声明；
    含密钥的文件整份拒绝并记 skipped，比复制一份打码版更诚实。
    二进制按 utf-8 宽容解码扫描，私钥块/JWT 等 ASCII 形状仍可命中。
    """
    try:
        data = path.read_bytes()
    except OSError:
        return True  # 读不了就当不安全，fail-closed
    text = data.decode("utf-8", "ignore")
    return redact(text) != text


def capture_files(root: Path | str, topic: str, key: str,
                  files: list[str], *, cwd: str | Path = "",
                  stamp: str = "",
                  allowed_roots: list[str | Path] | tuple[str | Path, ...] | None = None,
                  ) -> tuple[list[dict], list[dict]]:
    """把驱动声明的产物复制进 topic 的 captures 目录。

    返回 `(captured, skipped)`。`captured` 每项带 name/path/bytes/sha256，
    写进转录行；`skipped` 记录原因（不存在/超限/超数量），不静默丢。

    包含性（fail-closed）：源文件 resolve 后必须落在允许根内——
    显式 ``allowed_roots`` > ``cwd``（会话工作区）+ 本 topic 目录；
    两者都没有时只认 topic 目录。驱动声明任意绝对路径
    （改名的私钥、别的项目文件）不再能借捕获通道复制进来。
    内容再过一遍密钥形状扫描，命中整份拒绝。
    """
    root = Path(root)
    safe_topic = _safe_topic(topic)
    target_root = (root / safe_topic / CAPTURE_DIR / _safe_key(key)
                   / (stamp or _stamp()))
    if allowed_roots is not None:
        roots = [Path(os.path.expanduser(str(r))) for r in allowed_roots]
    else:
        roots = [root / safe_topic]
        if cwd:
            roots.append(Path(os.path.expanduser(str(cwd))))
    resolved_roots: list[Path] = []
    for r in roots:
        try:
            resolved_roots.append(r.resolve())
        except OSError:  # noqa: swallow（允许根解析不了就不放行它名下的文件）
            continue
    captured: list[dict] = []
    skipped: list[dict] = []
    for raw in (files or [])[:MAX_CAPTURE_FILES]:
        src = Path(os.path.expanduser(str(raw)))
        if not src.is_absolute() and cwd:
            src = Path(cwd) / src
        try:
            src = src.resolve()
        except OSError:  # noqa: swallow（路径解析失败按"不存在"处理，原因写进 skipped）
            skipped.append({"source": str(raw), "why": "路径不可解析"})
            continue
        if _sensitive_path(src):
            skipped.append({"source": str(raw), "why": "敏感路径拒绝捕获"})
            continue
        if not any(src == r or r in src.parents for r in resolved_roots):
            skipped.append({"source": str(raw),
                            "why": "越出允许根（工作区/topic）拒绝捕获"})
            continue
        if not src.is_file():
            skipped.append({"source": str(raw), "why": "不是文件或不存在"})
            continue
        if target_root.resolve() in src.parents:
            skipped.append({"source": str(raw), "why": "已在 captures 内，不重复复制"})
            continue
        try:
            size = src.stat().st_size
        except OSError as exc:  # noqa: BLE001
            skipped.append({"source": str(raw),
                            "why": f"stat 失败：{type(exc).__name__}"})
            continue
        if size > MAX_CAPTURE_BYTES:
            skipped.append({"source": str(raw),
                            "why": f"超过单文件上限 {MAX_CAPTURE_BYTES} 字节"})
            continue
        if _contains_secret(src):
            skipped.append({"source": str(raw),
                            "why": "内容含密钥形状拒绝捕获"})
            continue
        target_root.mkdir(parents=True, exist_ok=True)
        try:
            target_root.chmod(0o700)
        except OSError:  # noqa: swallow（Windows ACL 不认 POSIX 位，副本 0600 仍在下面设）
            pass
        dest = target_root / src.name
        n = 2
        while dest.exists():
            dest = target_root / f"{src.stem}-{n}{src.suffix}"
            n += 1
        try:
            shutil.copy2(src, dest)
            dest.chmod(0o600)
            # 源在扫描与复制之间被换内容（TOCTOU）：以副本为准复扫，
            # 命中就删副本拒绝，绝不留一份含密钥的捕获。
            if _contains_secret(dest):
                dest.unlink(missing_ok=True)
                skipped.append({"source": str(raw),
                                "why": "内容含密钥形状拒绝捕获"})
                continue
            captured.append({"name": dest.name, "path": str(dest),
                             "source": str(src), "bytes": size,
                             "sha256": _hash(dest)})
        except OSError as exc:  # noqa: BLE001
            skipped.append({"source": str(raw),
                            "why": f"复制失败：{type(exc).__name__}: {exc}"})
    for raw in (files or [])[MAX_CAPTURE_FILES:]:
        skipped.append({"source": str(raw),
                        "why": f"超过单轮 {MAX_CAPTURE_FILES} 个文件上限"})
    return captured, skipped


def record(root: Path | str, topic: str, key: str, *,
           role: str, driver: str, prompt: str, output: str,
           rc: int = 0, model: str = "", session_id: str = "",
           input_tokens: int = 0, output_tokens: int = 0,
           elapsed: float = 0.0, error: str = "", note: str = "",
           files: list[str] | None = None, cwd: str | Path = "",
           conversation: list[dict] | None = None,
           meta: dict | None = None,
           allowed_roots: list[str | Path] | tuple[str | Path, ...] | None = None,
           ) -> dict:
    """追加一轮转录。返回落盘的条目（含捕获结果）。**永不抛**。

    转录是旁路：写不进去只意味着"控制台少一段对话"，绝不能反过来
    让一次已经跑完的会话变成失败。
    """
    prompt_text, prompt_cut = _clip(redact(prompt))
    output_text, output_cut = _clip(redact(output))
    captured: list[dict] = []
    skipped: list[dict] = []
    if files:
        try:
            captured, skipped = capture_files(
                root, topic, key, files, cwd=cwd,
                allowed_roots=allowed_roots)
        except Exception as exc:  # noqa: BLE001  # noqa: swallow（捕获失败降级为"没有文件副本"，转录行照样写）
            skipped = [{"source": "<all>", "why": f"{type(exc).__name__}: {exc}"}]
    conv: list[dict] = []
    for item in (conversation or [])[:500]:
        if not isinstance(item, dict):
            continue
        content, cut = _clip(redact(str(item.get("content") or "")))
        row = {"role": redact(str(item.get("role") or "")),
               "content": content,
               "ts": redact(str(item.get("ts") or ""))}
        if cut:
            row["truncated"] = True
        conv.append(row)
    entry = {
        "at": _now(), "kind": "session",
        "role": redact(str(role or "")),
        "driver": redact(str(driver or "cli")),
        "model": redact(str(model or "")),
        "session_id": redact(str(session_id or "")), "rc": int(rc),
        "elapsed": float(elapsed or 0.0),
        "input_tokens": max(0, int(input_tokens or 0)),
        "output_tokens": max(0, int(output_tokens or 0)),
        "prompt": prompt_text, "output": output_text,
        "prompt_truncated": prompt_cut, "output_truncated": output_cut,
        "error": redact(str(error or "")), "note": redact(str(note or "")),
        "meta": _clean_meta(dict(meta or {})), "files": captured,
    }
    if conv:
        entry["conversation"] = conv
    if skipped:
        entry["skipped_files"] = skipped
    path = transcript_path(root, topic, key)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            path.parent.chmod(0o700)
        except OSError:  # noqa: swallow（Windows ACL 不认 POSIX 位，目录权限设不上不阻断转录追加）
            pass
        lock = path.with_suffix(path.suffix + ".lock")
        with open(lock, "a+") as fh:
            try:
                os.chmod(lock, 0o600)
            except OSError:  # noqa: swallow（Windows ACL 不认 POSIX 位，锁文件权限设不上不阻断转录追加）
                pass
            FILELOCK.lock(fh)
            try:
                # 转录含 prompt/输出原文：0600，只许属主读。
                fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND,
                             0o600)
                try:
                    os.chmod(path, 0o600)
                except OSError:  # noqa: swallow（Windows ACL 不认 POSIX 位，目录权限设不上不阻断转录追加）
                    pass
                with os.fdopen(fd, "a", encoding="utf-8") as out:
                    out.write(json.dumps(entry, ensure_ascii=False) + "\n")
                    out.flush()
                    os.fsync(out.fileno())
            finally:
                FILELOCK.unlock(fh)
    except OSError as exc:  # noqa: BLE001  # noqa: swallow（转录写不进=控制台少一段记录，不能把会话判失败）
        entry["_write_error"] = f"{type(exc).__name__}: {exc}"
    return entry


def _rows(path: Path) -> list[dict]:
    rows: list[dict] = []
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return rows
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError:  # noqa: swallow（写了一半的坏行跳过：同文件其余轮次照读）
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def entries(root: Path | str, topic: str, key: str, *,
            limit: int = 200, offset: int = 0) -> list[dict]:
    """读一个会话槽的转录。offset 从**末尾**数（与控制台会话页一致）。"""
    rows = _rows(transcript_path(root, topic, key))
    if offset:
        rows = rows[:max(0, len(rows) - int(offset))]
    limit = max(1, int(limit or 200))
    return rows[-limit:]


def count(root: Path | str, topic: str, key: str) -> int:
    return len(_rows(transcript_path(root, topic, key)))


def messages(root: Path | str, topic: str, key: str) -> list[dict]:
    """把转录展开成控制台认识的 `{role, tool, content, ts}` 消息行。"""
    rows: list[dict] = []
    for entry in _rows(transcript_path(root, topic, key)):
        at = str(entry.get("at") or "")
        role = str(entry.get("role") or "")
        who = str(entry.get("driver") or "cli")
        conv = entry.get("conversation")
        if isinstance(conv, list) and conv:
            # 外部 agent 交回了完整对话：以它为准（里面通常已含最终回答），
            # 不再用轮级 prompt/output 拼一份近似记录。
            for item in conv:
                if not isinstance(item, dict):
                    continue
                rows.append({
                    "role": str(item.get("role") or "assistant"),
                    "tool": who if str(item.get("role")) == "assistant" else "",
                    "content": str(item.get("content") or ""),
                    "ts": str(item.get("ts") or at),
                })
            continue
        prompt = str(entry.get("prompt") or "")
        output = str(entry.get("output") or "")
        if prompt:
            rows.append({"role": "user", "tool": "",
                         "content": f"[{role}] {prompt}", "ts": at})
        tail = output
        err = str(entry.get("error") or "")
        if err and err not in output:
            tail = (tail + "\n\n" if tail else "") + f"ERROR: {err}"
        if tail:
            rows.append({"role": "assistant", "tool": who,
                         "content": tail, "ts": at})
    return rows


def keys(root: Path | str, topic: str) -> list[dict]:
    """某 topic 下已有的转录槽（控制台/网关列目录用）。"""
    d = transcript_dir(root, topic)
    out: list[dict] = []
    try:
        items = sorted(d.glob("*.jsonl"))
    except OSError:  # noqa: swallow（topic 还没转录：空列表不是错误）
        return out
    for path in items:
        try:
            size = path.stat().st_size
        except OSError:  # noqa: swallow（单个文件读不到规格就跳过它，其余照列）
            size = 0
        out.append({"key": path.stem, "bytes": size,
                    "entries": len(_rows(path))})
    return out


__all__ = ["MAX_CAPTURE_BYTES", "MAX_CAPTURE_FILES", "MAX_TEXT",
           "capture_files", "count", "entries", "keys", "messages",
           "record", "redact", "transcript_dir", "transcript_path"]
