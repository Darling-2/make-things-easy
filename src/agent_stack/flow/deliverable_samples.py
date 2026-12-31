"""F1 终审的主交付物正文采样：让终审看到真实产物，而不只是生产者的报告转述。

真实任务试跑的 F1 材料里，主交付物（视频、README/promo/storyboard 等）只以
报告摘要与文件哈希/metadata 出现；终审只能核对“生产者如何描述自己”，
看不到正文是否偏题、空泛、AI 味或与任务书相矛盾。本模块从项目工作区
按浅层/文档优先选少量文本产物摘录前部（有界、只读、路径限制在工作区内），
并把非文本产物以路径+大小列出；F1 材料里作为独立章节呈现。

不是特判某种文件类型：任何项目都按同样的确定性规则取“最可能是主要交付物”
的文本样本；没有可读文本时返回空串，对既有流程零影响。
"""
from __future__ import annotations

import json
from pathlib import Path

MAX_FILES = 4
MAX_CHARS = 1300
MAX_FILE_BYTES = 2 * 1024 * 1024
_TEXT_SUFFIX_PRIORITY = {
    ".md": 0, ".markdown": 0, ".txt": 0, ".rst": 0, ".srt": 0, ".vtt": 0,
    ".py": 1, ".js": 1, ".ts": 1, ".tsx": 1, ".jsx": 1, ".go": 1,
    ".rs": 1, ".java": 1, ".sh": 1, ".html": 1, ".css": 1,
    ".yaml": 1, ".yml": 1, ".toml": 1,
}
_BINARY_SUFFIXES = {
    ".mp4", ".mov", ".mkv", ".webm", ".avi", ".wav", ".mp3", ".aac", ".flac",
    ".ogg", ".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".pdf",
    ".zip", ".tar", ".gz", ".onnx", ".bin", ".exe", ".dll", ".dylib",
}
_SKIP_PARTS = {
    "__pycache__", ".git", "node_modules", "vendor", ".venv", "venv",
    "site-packages", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".cache",
}
_SKIP_NAMES = {
    "report.md", "assembly-report.md", "result.md", "brief.md",
    "evidence.json", "manifest.json", "manifest.md", "result.json",
}


def _human_size(n: int) -> str:
    size = float(max(0, int(n or 0)))
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{int(size)} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{int(n)} B"


def _skippable(rel: str) -> bool:
    parts = [p for p in str(rel).replace("\\", "/").split("/") if p]
    if not parts:
        return True
    if parts[0] == ".git":
        return True
    for part in parts:
        if part in _SKIP_PARTS or part.startswith(".tmp"):
            return True
        if part.startswith("."):
            return True
    name = parts[-1]
    if name.lower() in _SKIP_NAMES:
        return True
    return False


def _resolve(base: Path, rel: str, *,
             max_bytes: int | None = MAX_FILE_BYTES) -> Path | None:
    raw = str(rel or "").strip().replace("\\", "/")
    while raw.startswith("./"):
        raw = raw[2:]
    if not raw or raw.startswith("/") or ":" in raw:
        return None
    if any(p == ".." for p in raw.split("/")):
        return None
    try:
        base_r = base.resolve()
        p = (base_r / raw).resolve()
    except (OSError, ValueError):  # noqa: swallow（路径解析失败按缺失处理）
        return None
    if p != base_r and base_r not in p.parents:
        return None
    try:
        if not p.is_file() or p.is_symlink():
            return None
        if max_bytes is not None and p.stat().st_size > max_bytes:
            return None
    except OSError:  # noqa: swallow（stat 失败按缺失处理）
        return None
    return p


def _manifest_rows(manifest_path: Path | None) -> list[str]:
    if manifest_path is None:
        return []
    try:
        data = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
    except (OSError, ValueError):  # noqa: swallow（坏清单退回目录扫描）
        return []
    rows = data.get("files") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        return []
    out: list[str] = []
    for row in rows:
        if isinstance(row, dict):
            path = str(row.get("path") or "").strip()
            if path:
                out.append(path)
    return out


def _candidates(workspace: Path, manifest_path: Path | None
                ) -> tuple[list[tuple[str, Path]], list[tuple[str, int]]]:
    rels = _manifest_rows(manifest_path)
    try:
        for p in sorted(workspace.iterdir()):
            if p.is_file():
                rels.append(p.name)
    except OSError:  # noqa: swallow（工作区不存在返回空）
        pass
    seen: set[str] = set()
    text_rows: list[tuple[str, Path]] = []
    binary_rows: list[tuple[str, int]] = []
    for rel in rels:
        norm = str(rel or "").strip().replace("\\", "/")
        if not norm or norm in seen or _skippable(norm):
            continue
        path = _resolve(workspace, norm, max_bytes=None)
        if path is None:
            continue
        suffix = path.suffix.lower()
        try:
            size = int(path.stat().st_size)
        except OSError:  # noqa: swallow（读不到该候选文件大小则跳过，不影响其他产物摘录）
            continue
        if suffix in _TEXT_SUFFIX_PRIORITY:
            if size > MAX_FILE_BYTES:
                continue
            seen.add(norm)
            text_rows.append((norm, path))
        elif suffix in _BINARY_SUFFIXES:
            seen.add(norm)
            binary_rows.append((norm, size))
    return text_rows, binary_rows


def _excerpt(path: Path, limit: int) -> str:
    try:
        raw = path.read_text(encoding="utf-8", errors="replace")
    except OSError:  # noqa: swallow（单文件读失败跳过）
        return ""
    lines: list[str] = []
    used = 0
    truncated = False
    for line in raw.splitlines():
        clean = line.rstrip()
        stripped = clean.strip()
        if not stripped or stripped.startswith("<!--"):
            continue
        if stripped.startswith("```"):
            continue
        # 文档首行 H1 通常只是标题，省略它把预算留给正文。
        if not lines and stripped.startswith("# ") and not stripped.startswith("## "):
            continue
        if len(stripped) > 220:
            stripped = stripped[:219].rstrip() + "…"
            truncated = True
        add = len(stripped) + (1 if lines else 0)
        if used + add > limit:
            truncated = True
            left = limit - used - (1 if lines else 0)
            if left >= 24:
                lines.append(stripped[: left - 1].rstrip() + "…")
            break
        lines.append(stripped)
        used += add
    text = "\n".join(lines).rstrip()
    if text and truncated:
        text += "\n…（摘录截断）"
    return text


def samples(workspace: Path | str | None, *,
            manifest_path: Path | str | None = None,
            max_chars: int = MAX_CHARS) -> str:
    """生成主交付物正文摘录块；无可用产物返回空串。"""
    raw_ws = str(workspace or "").strip()
    if not raw_ws:
        return ""
    try:
        ws = Path(raw_ws)
        if not ws.is_dir():
            return ""
    except (OSError, ValueError):  # noqa: swallow（路径异常按无产物处理）
        return ""
    mp = Path(manifest_path) if manifest_path else None
    text_rows, binary_rows = _candidates(ws, mp)
    if not text_rows and not binary_rows:
        return ""
    text_rows.sort(key=lambda item: (
        len(item[0].split("/")),
        _TEXT_SUFFIX_PRIORITY.get(item[1].suffix.lower(), 9),
        item[0]))
    selected = text_rows[:MAX_FILES]
    budget = max(300, int(max_chars))
    head = "## 主交付物正文摘录（控制面直读产物，不依赖报告转述）"
    lines = [head,
             "> 按浅层/文档优先选主交付文本前部；完整文件见工作区与交付包。"]
    binary_rows.sort(key=lambda item: (len(item[0].split("/")), item[0]))
    if binary_rows:
        shown = [f"`{path}`（{_human_size(size)}）"
                 for path, size in binary_rows[:4]]
        lines.append("- 非文本产物：" + "、".join(shown))
    used = sum(len(x) + 1 for x in lines)
    if selected:
        per_file = max(160, min(360, (budget - used - len(selected) * 40)
                                // len(selected)))
        for rel, path in selected:
            try:
                size = path.stat().st_size
            except OSError:  # noqa: swallow（读不到大小按0显示）
                size = 0
            title = f"### `{rel}`（{_human_size(size)}）"
            body = _excerpt(path, per_file)
            if not body:
                continue
            block = title + "\n" + body
            if used + len(block) + 2 > budget:
                remaining = budget - used - len(title) - 2
                if remaining < 100:
                    break
                block = title + "\n" + _excerpt(path, remaining)
            lines.append(block)
            used += len(block) + 2
    if len(lines) <= 2:
        return ""
    return "\n\n".join(lines)


__all__ = ["MAX_CHARS", "MAX_FILES", "samples"]
