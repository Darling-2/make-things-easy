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
import shutil
from datetime import datetime
from pathlib import Path

from agent_stack.contracts import serde as SERDE
from agent_stack.core.hash import sha256_file
from agent_stack.ports import filelock as FILELOCK
from agent_stack.ports import obslog as OBSLOG

MAX_TEXT = 64 * 1024
MAX_CAPTURE_BYTES = 32 * 1024 * 1024
MAX_CAPTURE_FILES = 100
#: 记录类型标记（第九批 serde 逐面迁移）：每行转录带
#: ``_record_type``，旧行无标记兼容读但同样过校验。转录是审计
#: 旁路、永不抛：坏行（坏 JSON/类型漂移）跳过但计数进
#: corrupt_count，不静默当没发生，也不砖掉整槽其余轮次。
TRANSCRIPT_RECORD = "transcript.v1"

SERDE.register_record(TRANSCRIPT_RECORD, SERDE.field_validator(
    str_fields=("at", "kind", "role", "driver", "model", "session_id",
                "prompt", "output", "error", "note"),
    int_fields=("rc", "input_tokens", "output_tokens"),
    float_fields=("elapsed",),
    bool_fields=("prompt_truncated", "output_truncated"),
    dict_fields=("meta",),
    list_fields=("files", "conversation", "skipped_files")))

#: 最近一次 _rows 扫描跳过的坏行数（审计可见性，非状态）。
corrupt_count = 0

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


def redact(text: str) -> str:
    """转录落盘前脱敏：直接用 ports.obslog 地基（全仓唯一口径）。

    JSON 键值/header/URL query/DSN/JWT 等形状都在地基里维护，
    本模块不再留增量副本（副本必与地基漂移）。
    """
    return OBSLOG.redact(str(text or ""))


def _clean_meta(value, _depth: int = 0):
    """meta 递归脱敏：敏感键整值打码，字符串过 redact，容器限深限宽。

    敏感键判定与 obslog.clean_fields 同一词界口径（input_tokens
    等计数不误伤）；不用 clean_fields 本身是因为转录的限长/限宽
    口径不同（64KB/200 项 vs 日志 4000 字）。
    """
    if _depth > 8:
        return "[TRUNCATED]"
    if isinstance(value, dict):
        out = {}
        for k, v in list(value.items())[:200]:
            key = redact(str(k))[:200]
            out[key] = ("[REDACTED]" if OBSLOG.is_sensitive_key(k)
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


def _capture_allowed_roots(root: Path, safe_topic: str,
                          cwd: str | Path,
                          allowed_roots: list[str | Path] | tuple[str | Path, ...] | None,
                          ) -> list[Path]:
    """允许根：显式 ``allowed_roots`` 优先；否则 topic 目录 + 可选 cwd。"""
    if allowed_roots is not None:
        return [Path(os.path.expanduser(str(r))) for r in allowed_roots]
    roots = [root / safe_topic]
    if cwd:
        roots.append(Path(os.path.expanduser(str(cwd))))
    return roots


def _resolve_allowed_roots(roots: list[Path]) -> list[Path]:
    """逐个 resolve 允许根；解析不了的根跳过（不影响其余根名下文件）。"""
    resolved_roots: list[Path] = []
    for r in roots:
        try:
            resolved_roots.append(r.resolve())
        except OSError:  # noqa: swallow（允许根解析不了就不放行它名下的文件）
            continue
    return resolved_roots


def _resolve_capture_source(raw: str, cwd: str | Path):
    """相对路径按 cwd 拼合后 resolve；失败返回 ``(None, 原因)``。"""
    src = Path(os.path.expanduser(str(raw)))
    if not src.is_absolute() and cwd:
        src = Path(cwd) / src
    try:
        return src.resolve(), None
    except OSError:  # noqa: swallow（路径解析失败按"不存在"处理，原因写进 skipped）
        return None, "路径不可解析"


def _capture_precheck(src: Path, target_root: Path,
                      resolved_roots: list[Path]) -> str | None:
    """路径层面的拒绝原因；全部通过返回 None。

    判定顺序与原内联实现一致：敏感路径 → 允许根 → 是否文件 → 已在 captures。
    """
    if _sensitive_path(src):
        return "敏感路径拒绝捕获"
    if not any(src == r or r in src.parents for r in resolved_roots):
        return "越出允许根（工作区/topic）拒绝捕获"
    if not src.is_file():
        return "不是文件或不存在"
    if target_root.resolve() in src.parents:
        return "已在 captures 内，不重复复制"
    return None


def _capture_stat_and_scan(src: Path):
    """stat 大小与源文件密钥扫描；返回 ``(size, 拒绝原因)``。"""
    try:
        size = src.stat().st_size
    except OSError as exc:  # noqa: BLE001
        return None, f"stat 失败：{type(exc).__name__}"
    if size > MAX_CAPTURE_BYTES:
        return None, f"超过单文件上限 {MAX_CAPTURE_BYTES} 字节"
    if _contains_secret(src):
        return None, "内容含密钥形状拒绝捕获"
    return size, None


def _copy_capture(src: Path, size: int, target_root: Path):
    """复制单个已过校验的文件；返回 ``(captured 条目, 拒绝原因)``。

    成功时原因为 None。复制后复扫命中密钥则删副本并返回拒绝原因；
    复制阶段 OSError 同样转成原因字符串，由调用方记 skipped。
    """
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
            return None, "内容含密钥形状拒绝捕获"
        return {"name": dest.name, "path": str(dest),
                "source": str(src), "bytes": size,
                "sha256": _hash(dest)}, None
    except OSError as exc:  # noqa: BLE001
        return None, f"复制失败：{type(exc).__name__}: {exc}"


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
    roots = _capture_allowed_roots(root, safe_topic, cwd, allowed_roots)
    resolved_roots = _resolve_allowed_roots(roots)
    captured: list[dict] = []
    skipped: list[dict] = []
    for raw in (files or [])[:MAX_CAPTURE_FILES]:
        src, why = _resolve_capture_source(raw, cwd)
        if why is not None:
            skipped.append({"source": str(raw), "why": why})
            continue
        why = _capture_precheck(src, target_root, resolved_roots)
        if why is not None:
            skipped.append({"source": str(raw), "why": why})
            continue
        size, why = _capture_stat_and_scan(src)
        if why is not None:
            skipped.append({"source": str(raw), "why": why})
            continue
        entry, why = _copy_capture(src, size, target_root)
        if entry is not None:
            captured.append(entry)
        else:
            skipped.append({"source": str(raw), "why": why})
    for raw in (files or [])[MAX_CAPTURE_FILES:]:
        skipped.append({"source": str(raw),
                        "why": f"超过单轮 {MAX_CAPTURE_FILES} 个文件上限"})
    return captured, skipped


def _normalize_conversation(conversation: list[dict] | None) -> list[dict]:
    """把外部 agent 交回的对话压成转录行（非 dict 项跳过，文本截断）。"""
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
    return conv


def _append_transcript(path: Path, entry: dict) -> str | None:
    """加锁追加一行 JSON；写不进时返回错误描述，成功返回 None。

    转录是旁路：目录/锁/权限的 OSError 都不向上抛，由调用方写进
    ``_write_error``，不能反过来让已跑完的会话判失败。
    """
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
        return f"{type(exc).__name__}: {exc}"
    return None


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
    conv = _normalize_conversation(conversation)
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
    entry = SERDE.stamp_record(TRANSCRIPT_RECORD, entry)
    path = transcript_path(root, topic, key)
    write_error = _append_transcript(path, entry)
    if write_error is not None:
        entry["_write_error"] = write_error
    return entry


def _rows(path: Path) -> list[dict]:
    global corrupt_count
    rows: list[dict] = []
    corrupt_count = 0
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return rows
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
            SERDE.check_record(TRANSCRIPT_RECORD, row, where=str(path))
        except ValueError:  # noqa: swallow（坏行跳过计数：同文件其余轮次照读）
            corrupt_count += 1
            continue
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


def _conversation_messages(conv: list, who: str, at: str) -> list[dict]:
    """外部 agent 交回完整对话时，逐项展开成控制台消息行。"""
    rows: list[dict] = []
    for item in conv:
        if not isinstance(item, dict):
            continue
        rows.append({
            "role": str(item.get("role") or "assistant"),
            "tool": who if str(item.get("role")) == "assistant" else "",
            "content": str(item.get("content") or ""),
            "ts": str(item.get("ts") or at),
        })
    return rows


def _entry_messages(entry: dict, at: str, role: str, who: str) -> list[dict]:
    """单轮转录展开：有完整对话以对话为准，否则用 prompt/output/error 拼。"""
    conv = entry.get("conversation")
    if isinstance(conv, list) and conv:
        # 外部 agent 交回了完整对话：以它为准（里面通常已含最终回答），
        # 不再用轮级 prompt/output 拼一份近似记录。
        return _conversation_messages(conv, who, at)
    rows: list[dict] = []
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


def messages(root: Path | str, topic: str, key: str, *,
             session_id: str | None = None) -> list[dict]:
    """把转录展开成控制台认识的 `{role, tool, content, ts}` 消息行。

    `session_id` 非空时只展开该会话的轮次：同一槽位可能发生过 fresh /
    handoff 换人，控制台按历史选中的那条会话必须精确对应到它自己的记录，
    不能把整个槽里所有会话混成一段"看起来连续的对话"。
    """
    rows: list[dict] = []
    want = str(session_id or "")
    for entry in _rows(transcript_path(root, topic, key)):
        if want and str(entry.get("session_id") or "") != want:
            continue
        at = str(entry.get("at") or "")
        role = str(entry.get("role") or "")
        who = str(entry.get("driver") or "cli")
        rows.extend(_entry_messages(entry, at, role, who))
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
