"""递归厚地基的物理布局、跨源归集、基准锁定与饱和信号。"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
from datetime import datetime, timezone
from pathlib import Path

SCHEMA_VERSION = 1
INDEX_NAME = "INDEX.md"
ARCHITECTURE_NAME = "ARCHITECTURE.md"
REFS_DIR = "refs"
BENCHMARKS_DIR = "benchmarks"
MANIFEST_NAME = "manifest.json"
INDEX_LIMIT = 2000
PERMISSIVE_LICENSE_TOKENS = (
    "mit", "apache-2.0", "bsd-2-clause", "bsd-3-clause", "isc", "0bsd",
    "unicode-dfs",
)
COPYLEFT_LICENSE_TOKENS = (
    "agpl", "gpl", "lgpl", "mpl-", "epl-", "cddl",
)


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _content_bytes(content: str | bytes) -> bytes:
    if isinstance(content, bytes):
        return content
    if isinstance(content, str):
        return content.encode("utf-8")
    raise TypeError("foundation content must be str or bytes")


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _safe_name(name: str) -> str:
    raw = str(name or "").strip().replace("\\", "/")
    if not raw or "/" in raw or raw in {".", ".."} or "\x00" in raw:
        raise ValueError(f"非法地基条目名称：{name!r}")
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", raw).strip(".-")
    if not cleaned:
        raise ValueError(f"非法地基条目名称：{name!r}")
    return cleaned


def _default_manifest() -> dict:
    now = _now()
    return {
        "schema_version": SCHEMA_VERSION,
        "created_at": now,
        "updated_at": now,
        "architecture": {"path": ARCHITECTURE_NAME, "sha256": None},
        "index": {"path": INDEX_NAME, "sha256": None},
        "refs": {},
        "benchmarks": {},
        "locked_benchmarks": False,
        "benchmark_lock": None,
        "saturation_waves": [],
        "merge_history": [],
    }


def _load_manifest(root: Path) -> dict:
    path = root / MANIFEST_NAME
    if not path.exists():
        return _default_manifest()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"地基清单无法读取：{path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"地基清单必须是 JSON 对象：{path}")
    base = _default_manifest()
    for key in ("refs", "benchmarks", "saturation_waves", "merge_history"):
        expected = dict if key in {"refs", "benchmarks"} else list
        if not isinstance(data.get(key), expected):
            data[key] = base[key]
    if not isinstance(data.get("architecture"), dict):
        data["architecture"] = base["architecture"]
    if not isinstance(data.get("index"), dict):
        data["index"] = base["index"]
    if not isinstance(data.get("benchmark_lock"), dict):
        data["benchmark_lock"] = None
    data["locked_benchmarks"] = data.get("locked_benchmarks") is True
    return data


def _save_manifest(root: Path, manifest: dict) -> Path:
    path = root / MANIFEST_NAME
    payload = json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    if path.exists():
        try:
            if path.read_text(encoding="utf-8") == payload:
                return path
        except OSError:  # noqa: swallow（无法读取旧清单时直接原子替换，避免只读旧文件阻断写入）
            pass
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(payload, encoding="utf-8")
    os.replace(temporary, path)
    return path


def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_bytes(data)
    os.replace(temporary, path)


def foundation_root(ws: Path | str) -> Path:
    return Path(ws) / ".foundation"


def ensure_foundation(ws: Path | str) -> Path:
    root = foundation_root(ws)
    (root / REFS_DIR).mkdir(parents=True, exist_ok=True)
    (root / BENCHMARKS_DIR).mkdir(parents=True, exist_ok=True)
    manifest = _load_manifest(root)
    if not (root / MANIFEST_NAME).exists():
        _save_manifest(root, manifest)
    if not (root / INDEX_NAME).exists():
        (root / INDEX_NAME).write_text(_render_index(root, manifest), encoding="utf-8")
    return root


def assess_license(license_name: str) -> dict:
    normalized = re.sub(r"[^a-z0-9.]+", "-", str(license_name or "").lower()).strip("-")
    if not normalized:
        return {
            "compatible": False,
            "status": "missing",
            "reason": "许可证缺失，需人工审查来源与复用条件",
        }
    if any(token in normalized for token in ("agpl", "gpl")):
        return {
            "compatible": False,
            "status": "copyleft_review_required",
            "reason": f"{license_name} 属于强 copyleft 许可，需人工确认分发与链接条件",
        }
    if any(token in normalized for token in ("lgpl", "mpl-", "epl-", "cddl")):
        return {
            "compatible": False,
            "status": "weak_copyleft_review_required",
            "reason": f"{license_name} 含 copyleft 义务，需人工确认模块隔离与源码披露要求",
        }
    if any(token in normalized for token in PERMISSIVE_LICENSE_TOKENS):
        return {
            "compatible": True,
            "status": "permissive",
            "reason": f"{license_name} 属于已识别的宽松许可",
        }
    return {
        "compatible": False,
        "status": "unknown_review_required",
        "reason": f"{license_name} 未在宽松许可白名单中，需人工审查",
    }


def _normalize_data_structures(value) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, (list, tuple)):
        return [str(item) for item in value]
    raise TypeError("data_structures 必须是字符串或字符串列表")


def _entry_key(kind: str, relative_path: str) -> str:
    path = Path(relative_path)
    try:
        return path.relative_to(kind).as_posix()
    except ValueError:
        return path.name


def _lookup_entry(manifest: dict, kind: str, relative_path: str) -> dict | None:
    entries = manifest.get(kind, {})
    path = Path(relative_path)
    candidates = [
        _entry_key(kind, relative_path),
        path.name,
        path.stem,
        relative_path,
    ]
    for candidate in candidates:
        entry = entries.get(candidate)
        if isinstance(entry, dict):
            return entry
    return None


def _merge_metadata(existing: dict | None, incoming: dict) -> dict:
    if not existing:
        return dict(incoming)
    merged = dict(existing)
    for field in ("source", "license", "module"):
        if not merged.get(field) and incoming.get(field):
            merged[field] = incoming[field]
    structures = list(merged.get("data_structures") or [])
    for item in incoming.get("data_structures") or []:
        if item not in structures:
            structures.append(item)
    merged["data_structures"] = structures
    sources = list(merged.get("merged_from") or [])
    for source in incoming.get("merged_from") or []:
        if source not in sources:
            sources.append(source)
    if sources:
        merged["merged_from"] = sources
    return merged


def _short(value, limit: int = 100) -> str:
    text = re.sub(r"\s+", " ", str(value or "")).strip()
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)] + "…"


def _benchmark_command(relative_path: str, entry: dict | None) -> str:
    if entry and entry.get("command"):
        return str(entry["command"])
    suffix = Path(relative_path).suffix.lower()
    if suffix == ".py":
        return f"python3 {relative_path}"
    if suffix == ".sh":
        return f"bash {relative_path}"
    if suffix in {".js", ".mjs", ".cjs"}:
        return f"node {relative_path}"
    return f"# 探针文件：{relative_path}"


def _index_line(relative_path: str, entry: dict | None, kind: str) -> str:
    if kind == REFS_DIR:
        fields = []
        if entry:
            if entry.get("source"):
                fields.append(f"source={_short(entry['source'])}")
            if entry.get("module"):
                fields.append(f"module={_short(entry['module'])}")
            structures = entry.get("data_structures") or []
            if structures:
                fields.append("structures=" + _short(", ".join(structures), 160))
            if entry.get("license"):
                fields.append(f"license={_short(entry['license'])}")
        suffix = "；".join(fields) or "来源元数据待补"
        return f"- `{relative_path}` — {suffix}"
    command = _benchmark_command(relative_path, entry)
    source = ""
    if entry and entry.get("source"):
        source = f"；source={_short(entry['source'])}"
    return f"- `{relative_path}` — 命令：`{command}`{source}"


def _render_index(root: Path, manifest: dict) -> str:
    lines = [
        "# Foundation Index",
        "",
        "## Architecture",
        "",
    ]
    architecture_path = root / ARCHITECTURE_NAME
    lines.append(
        f"- `{ARCHITECTURE_NAME}`"
        + ("" if architecture_path.is_file() else "（缺失）")
    )
    lines.extend(["", "## References", ""])
    ref_files = sorted(
        p for p in (root / REFS_DIR).rglob("*") if p.is_file()
    ) if (root / REFS_DIR).is_dir() else []
    if ref_files:
        for path in ref_files:
            relative = path.relative_to(root).as_posix()
            lines.append(_index_line(
                relative, _lookup_entry(manifest, REFS_DIR, relative), REFS_DIR))
    else:
        lines.append("- 暂无参考实现")
    lines.extend(["", "## Benchmarks", ""])
    benchmark_files = sorted(
        p for p in (root / BENCHMARKS_DIR).rglob("*") if p.is_file()
    ) if (root / BENCHMARKS_DIR).is_dir() else []
    if benchmark_files:
        for path in benchmark_files:
            relative = path.relative_to(root).as_posix()
            lines.append(_index_line(
                relative, _lookup_entry(manifest, BENCHMARKS_DIR, relative),
                BENCHMARKS_DIR))
    else:
        lines.append("- 暂无基准或探针")
    return _cap_index("\n".join(lines) + "\n")


def _cap_index(text: str) -> str:
    if len(text) <= INDEX_LIMIT:
        return text
    lines = text.splitlines()
    output: list[str] = []
    used = 0
    omitted = 0
    reserve = 120
    for line in lines:
        remaining = INDEX_LIMIT - used - reserve - 1
        if remaining <= 0:
            omitted += len(lines) - len(output) - omitted
            break
        if len(line) > remaining:
            line = line[: max(0, remaining - 1)] + "…"
        if used + len(line) + 1 > INDEX_LIMIT - reserve:
            omitted += len(lines) - len(output) - omitted
            break
        output.append(line)
        used += len(line) + 1
    if omitted:
        output.append(f"- …另有 {omitted} 个条目未展开，完整元数据见 manifest.json")
    capped = "\n".join(output) + "\n"
    return capped[:INDEX_LIMIT]


def _refresh_index_root(root: Path) -> Path:
    manifest = _load_manifest(root)
    text = _render_index(root, manifest)
    index_path = root / INDEX_NAME
    index_path.write_text(text, encoding="utf-8")
    manifest["index"] = {
        "path": INDEX_NAME,
        "sha256": _sha256(text.encode("utf-8")),
        "updated_at": _now(),
    }
    _save_manifest(root, manifest)
    return index_path


def refresh_index(ws: Path | str) -> Path:
    root = ensure_foundation(ws)
    return _refresh_index_root(root)


def render_index(ws: Path | str) -> str:
    root = foundation_root(ws)
    return _render_index(root, _load_manifest(root))


def write_architecture(ws: Path | str, markdown: str) -> Path:
    if not isinstance(markdown, str):
        raise TypeError("architecture markdown must be str")
    root = ensure_foundation(ws)
    path = root / ARCHITECTURE_NAME
    path.write_text(markdown, encoding="utf-8")
    manifest = _load_manifest(root)
    manifest["architecture"] = {
        "path": ARCHITECTURE_NAME,
        "sha256": _sha256(markdown.encode("utf-8")),
        "updated_at": _now(),
    }
    _save_manifest(root, manifest)
    _refresh_index_root(root)
    return path


def add_ref(
    ws: Path | str,
    slug: str,
    content: str | bytes,
    *,
    source: str = "",
    license: str = "",
    module: str = "",
    data_structures=None,
) -> Path:
    root = ensure_foundation(ws)
    name = _safe_name(slug)
    path = root / REFS_DIR / name
    data = _content_bytes(content)
    if path.exists() and path.read_bytes() != data:
        raise FileExistsError(f"参考实现已存在且内容不同，禁止静默覆盖：{path}")
    license_info = assess_license(license)
    manifest = _load_manifest(root)
    key = _entry_key(REFS_DIR, f"{REFS_DIR}/{name}")
    existing = manifest["refs"].get(key)
    entry = {
        "path": f"{REFS_DIR}/{name}",
        "slug": name,
        "source": str(source or ""),
        "license": str(license or ""),
        "license_compatible": license_info["compatible"],
        "license_status": license_info["status"],
        "license_reason": license_info["reason"],
        "module": str(module or ""),
        "data_structures": _normalize_data_structures(data_structures),
        "sha256": _sha256(data),
        "updated_at": _now(),
    }
    if existing and existing.get("created_at"):
        entry["created_at"] = existing["created_at"]
    else:
        entry["created_at"] = entry["updated_at"]
    manifest["refs"][key] = entry
    manifest["updated_at"] = _now()
    _atomic_write(path, data)
    _save_manifest(root, manifest)
    _refresh_index_root(root)
    return path


def add_benchmark(
    ws: Path | str,
    name: str,
    content: str | bytes,
    *,
    source: str = "",
    license: str = "",
) -> Path:
    root = ensure_foundation(ws)
    safe_name = _safe_name(name)
    path = root / BENCHMARKS_DIR / safe_name
    data = _content_bytes(content)
    if path.exists() and path.read_bytes() != data:
        raise FileExistsError(f"基准文件已存在且内容不同，禁止静默覆盖：{path}")
    license_info = assess_license(license)
    manifest = _load_manifest(root)
    key = _entry_key(BENCHMARKS_DIR, f"{BENCHMARKS_DIR}/{safe_name}")
    existing = manifest["benchmarks"].get(key)
    entry = {
        "path": f"{BENCHMARKS_DIR}/{safe_name}",
        "name": safe_name,
        "source": str(source or ""),
        "license": str(license or ""),
        "license_compatible": license_info["compatible"],
        "license_status": license_info["status"],
        "license_reason": license_info["reason"],
        "sha256": _sha256(data),
        "updated_at": _now(),
    }
    if existing and existing.get("created_at"):
        entry["created_at"] = existing["created_at"]
    else:
        entry["created_at"] = entry["updated_at"]
    manifest["benchmarks"][key] = entry
    manifest["updated_at"] = _now()
    _atomic_write(path, data)
    _save_manifest(root, manifest)
    _refresh_index_root(root)
    return path


def _resolve_child_foundation(child: Path | str) -> Path:
    candidate = Path(child)
    if candidate.name != ".foundation":
        nested = candidate / ".foundation"
        if nested.is_dir():
            candidate = nested
    if not candidate.is_dir():
        raise FileNotFoundError(f"子地基目录不存在：{child}")
    if not (candidate / MANIFEST_NAME).exists() and not (
        candidate / REFS_DIR
    ).is_dir() and not (candidate / BENCHMARKS_DIR).is_dir():
        raise FileNotFoundError(f"不是有效的 .foundation 目录：{candidate}")
    return candidate


def _conflict_relative_path(
    kind: str, relative_path: str, data: bytes, child_index: int, root: Path
) -> str:
    source = Path(relative_path)
    digest = _sha256(data)[:8]
    candidate = source.parent / f"{source.stem}.from-c{child_index}-{digest}{source.suffix}"
    counter = 1
    while (root / candidate).exists():
        if (root / candidate).read_bytes() == data:
            return candidate.as_posix()
        candidate = source.parent / (
            f"{source.stem}.from-c{child_index}-{digest}-{counter}{source.suffix}"
        )
        counter += 1
    return candidate.as_posix()


def _copy_child_kind(
    root: Path,
    child_root: Path,
    kind: str,
    child_index: int,
    manifest: dict,
    result: dict,
) -> None:
    source_base = child_root / kind
    if not source_base.is_dir():
        return
    child_manifest = _load_manifest(child_root)
    for source_path in sorted(p for p in source_base.rglob("*") if p.is_file()):
        relative = source_path.relative_to(child_root).as_posix()
        data = source_path.read_bytes()
        target = root / relative
        destination_relative = relative
        conflict = None
        if target.exists():
            if target.read_bytes() == data:
                result["skipped"].append(relative)
            else:
                destination_relative = _conflict_relative_path(
                    kind, relative, data, child_index, root)
                destination = root / destination_relative
                if destination.exists() and destination.read_bytes() == data:
                    result["skipped"].append(destination_relative)
                else:
                    _atomic_write(destination, data)
                    conflict = {
                        "source": str(child_root),
                        "path": relative,
                        "conflict_path": destination_relative,
                        "reason": "same-name-different-content",
                        "source_sha256": _sha256(data),
                        "target_sha256": _sha256(target.read_bytes()),
                    }
                    result["conflicts"].append(conflict)
                    result["merged"].append(destination_relative)
        else:
            _atomic_write(target, data)
            result["merged"].append(relative)
        destination = root / destination_relative
        child_entry = _lookup_entry(child_manifest, kind, relative) or {}
        license_info = assess_license(child_entry.get("license", ""))
        key = _entry_key(kind, destination_relative)
        incoming = {
            "path": destination_relative,
            "source": child_entry.get("source", ""),
            "license": child_entry.get("license", ""),
            "license_compatible": license_info["compatible"],
            "license_status": license_info["status"],
            "license_reason": license_info["reason"],
            "sha256": _sha256(data),
            "updated_at": _now(),
            "merged_from": [str(child_root)],
        }
        if kind == REFS_DIR:
            incoming["slug"] = Path(destination_relative).name
            incoming["module"] = child_entry.get("module", "")
            incoming["data_structures"] = _normalize_data_structures(
                child_entry.get("data_structures"))
        else:
            incoming["name"] = Path(destination_relative).name
        existing = manifest[kind].get(key)
        if existing and existing.get("created_at"):
            incoming["created_at"] = existing["created_at"]
        else:
            incoming["created_at"] = incoming["updated_at"]
        merged_entry = _merge_metadata(existing, incoming)
        for field in (
            "path", "sha256", "license_compatible", "license_status",
            "license_reason", "updated_at", "slug", "name",
        ):
            if incoming.get(field) is not None:
                merged_entry[field] = incoming[field]
        manifest[kind][key] = merged_entry
        if conflict:
            manifest.setdefault("merge_conflicts", []).append(conflict)


def _merge_synthesis(root: Path, manifest: dict, synthesis_md: str) -> bool:
    text = str(synthesis_md or "").strip()
    if not text:
        return False
    path = root / ARCHITECTURE_NAME
    current = path.read_text(encoding="utf-8") if path.exists() else ""
    if text in current:
        return False
    if current and not current.endswith("\n"):
        current += "\n"
    if current:
        current += "\n---\n\n"
    current += text + "\n"
    path.write_text(current, encoding="utf-8")
    manifest["architecture"] = {
        "path": ARCHITECTURE_NAME,
        "sha256": _sha256(current.encode("utf-8")),
        "updated_at": _now(),
    }
    return True


def merge_child_foundations(
    parent_ws: Path | str,
    child_foundations: list[Path | str],
    synthesis_md: str = "",
) -> dict:
    root = ensure_foundation(parent_ws)
    manifest = _load_manifest(root)
    result = {
        "merged": [],
        "skipped": [],
        "conflicts": [],
        "index_path": "",
    }
    changed = False
    for index, child in enumerate(child_foundations or []):
        child_root = _resolve_child_foundation(child)
        before = {
            "refs": dict(manifest["refs"]),
            "benchmarks": dict(manifest["benchmarks"]),
        }
        _copy_child_kind(root, child_root, REFS_DIR, index, manifest, result)
        _copy_child_kind(root, child_root, BENCHMARKS_DIR, index, manifest, result)
        if manifest["refs"] != before["refs"] or manifest["benchmarks"] != before["benchmarks"]:
            changed = True
    synthesis_changed = _merge_synthesis(root, manifest, synthesis_md)
    if synthesis_changed:
        changed = True
    if changed:
        manifest["updated_at"] = _now()
        manifest["merge_history"].append({
            "at": _now(),
            "children": [str(path) for path in child_foundations or []],
            "merged": len(result["merged"]),
            "skipped": len(result["skipped"]),
            "conflicts": len(result["conflicts"]),
            "synthesis_merged": synthesis_changed,
        })
        _save_manifest(root, manifest)
    result["index_path"] = str(_refresh_index_root(root))
    result["merged_count"] = len(result["merged"])
    result["skipped_count"] = len(result["skipped"])
    result["conflict_count"] = len(result["conflicts"])
    return result


def lock_foundation_benchmarks(ws: Path | str) -> dict:
    root = ensure_foundation(ws)
    manifest = _load_manifest(root)
    benchmark_root = root / BENCHMARKS_DIR
    files = []
    aggregate = hashlib.sha256()
    if benchmark_root.is_dir():
        for path in sorted(p for p in benchmark_root.rglob("*") if p.is_file()):
            relative = path.relative_to(Path(ws)).as_posix()
            digest = _sha256(path.read_bytes())
            files.append({"path": relative, "sha256": digest})
            aggregate.update(relative.encode("utf-8"))
            aggregate.update(b"\0")
            aggregate.update(bytes.fromhex(digest))
            aggregate.update(b"\0")
    aggregate_sha = aggregate.hexdigest()
    existing = manifest.get("benchmark_lock")
    if (
        manifest.get("locked_benchmarks") is True
        and isinstance(existing, dict)
        and existing.get("aggregate_sha256") == aggregate_sha
        and existing.get("files") == files
    ):
        return existing
    lock = {
        "files": files,
        "aggregate_sha256": aggregate_sha,
        "file_count": len(files),
        "locked_at": _now(),
    }
    manifest["locked_benchmarks"] = True
    manifest["benchmark_lock"] = lock
    manifest["updated_at"] = _now()
    _save_manifest(root, manifest)
    return lock


def foundation_locked(ws: Path | str) -> bool:
    try:
        manifest = _load_manifest(foundation_root(ws))
    except (OSError, ValueError):  # noqa: swallow（锁清单损坏或不可读时按未锁定处理，由提交门禁之外的审计发现）
        return False
    return manifest.get("locked_benchmarks") is True


def foundation_protected_paths(ws: Path | str) -> list[str]:
    if not foundation_locked(ws):
        return []
    return [
        f".foundation/{BENCHMARKS_DIR}",
        f".foundation/{MANIFEST_NAME}",
    ]


def _finite_ratio(value) -> float | None:
    if isinstance(value, bool):
        return None
    if not isinstance(value, (int, float)) or not math.isfinite(float(value)):
        return None
    number = float(value)
    if number < 0:
        return None
    return number


def _wave_ratios(history, manifest: dict) -> tuple[list[float], str, int]:
    invalid = 0
    if history is None:
        source = "manifest"
        raw_items = manifest.get("saturation_waves", [])
    elif isinstance(history, (list, tuple)):
        source = "argument"
        raw_items = history
    else:
        raise TypeError("history must be None, list[float], or list[dict]")
    ratios: list[float] = []
    for item in raw_items:
        ratio = None
        if isinstance(item, dict):
            ratio = _finite_ratio(item.get("marginal_gain_ratio"))
            if ratio is None:
                new_symbols = item.get("new_symbols")
                total_dimensions = item.get("total_dimensions")
                if (
                    isinstance(new_symbols, int)
                    and not isinstance(new_symbols, bool)
                    and isinstance(total_dimensions, int)
                    and not isinstance(total_dimensions, bool)
                    and total_dimensions > 0
                    and new_symbols >= 0
                ):
                    ratio = new_symbols / total_dimensions
        else:
            ratio = _finite_ratio(item)
        if ratio is None:
            invalid += 1
            continue
        ratios.append(ratio)
    return ratios, source, invalid


def _benchmark_probes(root: Path) -> list[dict]:
    benchmark_root = root / BENCHMARKS_DIR
    if not benchmark_root.is_dir():
        return []
    results = []
    for path in sorted(p for p in benchmark_root.rglob("*") if p.is_file()):
        relative = path.relative_to(root).as_posix()
        valid = False
        reason = "缺少可执行语法或探针标记"
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            reason = f"无法读取：{exc}"
        else:
            suffix = path.suffix.lower()
            if suffix == ".py":
                try:
                    compile(text, relative, "exec")
                except SyntaxError as exc:
                    reason = f"Python 语法错误：{exc.msg}"
                else:
                    valid = True
                    reason = "python_compile"
            elif (
                "foundation-benchmark" in text
                or "foundation_benchmark" in text
                or ("pragma" in text.lower()
                    and any(token in text.lower()
                            for token in ("benchmark", "probe", "executable")))
            ):
                valid = True
                reason = "pragma_probe"
            elif text.lstrip().startswith("#!") and path.stat().st_mode & 0o111:
                valid = True
                reason = "executable_shebang"
        results.append({"path": relative, "valid": valid, "reason": reason})
    return results


def assess_foundation_saturation(
    ws: Path | str,
    *,
    history=None,
    gain_threshold: float = 0.05,
    window: int = 2,
) -> dict:
    if (
        not isinstance(gain_threshold, (int, float))
        or isinstance(gain_threshold, bool)
        or not 0 <= float(gain_threshold) <= 1
    ):
        raise ValueError("gain_threshold 必须是 [0, 1] 内的数字")
    if not isinstance(window, int) or isinstance(window, bool) or window < 1:
        raise ValueError("window 必须是正整数")
    root = foundation_root(ws)
    try:
        manifest = _load_manifest(root)
    except (OSError, ValueError):
        manifest = _default_manifest()
    architecture_path = root / ARCHITECTURE_NAME
    has_architecture = (
        architecture_path.is_file()
        and bool(architecture_path.read_text(
            encoding="utf-8", errors="replace").strip())
    )
    probes = _benchmark_probes(root)
    has_benchmark = any(item["valid"] for item in probes)
    ratios, history_source, invalid_history = _wave_ratios(history, manifest)
    recent = ratios[-window:]
    enough_waves = len(ratios) >= window
    low_gain = enough_waves and all(
        ratio < float(gain_threshold) for ratio in recent
    )
    missing: list[str] = []
    if not has_architecture:
        missing.append("architecture")
    if not has_benchmark:
        missing.append("runnable_benchmark_or_spike")
    if not enough_waves:
        missing.append("marginal_gain_history")
    elif not low_gain:
        missing.append("marginal_gain_convergence")
    saturated = has_architecture and has_benchmark and low_gain
    return {
        "has_architecture": has_architecture,
        "has_runnable_benchmark_or_spike": has_benchmark,
        "marginal_gain_ratio": ratios[-1] if ratios else None,
        "recent_gain_ratios": recent,
        "all_gain_ratios": ratios,
        "converged": low_gain,
        "history_source": history_source,
        "invalid_history_entries": invalid_history,
        "benchmarks": probes,
        "missing": missing,
        "saturated": saturated,
        "gain_threshold": float(gain_threshold),
        "window": window,
    }


def record_saturation_wave(
    ws: Path | str,
    new_symbols: int,
    total_dimensions: int,
) -> dict:
    if (
        not isinstance(new_symbols, int)
        or isinstance(new_symbols, bool)
        or new_symbols < 0
    ):
        raise ValueError("new_symbols 必须是非负整数")
    if (
        not isinstance(total_dimensions, int)
        or isinstance(total_dimensions, bool)
        or total_dimensions <= 0
    ):
        raise ValueError("total_dimensions 必须是正整数")
    root = ensure_foundation(ws)
    manifest = _load_manifest(root)
    ratio = new_symbols / total_dimensions
    wave = {
        "wave": len(manifest["saturation_waves"]) + 1,
        "new_symbols": new_symbols,
        "total_dimensions": total_dimensions,
        "marginal_gain_ratio": ratio,
        "recorded_at": _now(),
    }
    manifest["saturation_waves"].append(wave)
    manifest["updated_at"] = _now()
    _save_manifest(root, manifest)
    return wave


__all__ = [
    "foundation_root",
    "ensure_foundation",
    "write_architecture",
    "add_ref",
    "add_benchmark",
    "refresh_index",
    "render_index",
    "merge_child_foundations",
    "lock_foundation_benchmarks",
    "foundation_locked",
    "foundation_protected_paths",
    "assess_foundation_saturation",
    "record_saturation_wave",
    "assess_license",
]
