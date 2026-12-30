"""Generated model-table provenance checks.

This is the shared implementation behind ``scripts/model-provenance.py`` and
``config_cli.validate``.  The manifest records byte size and SHA-256 for each
generated JSON table; a missing file, malformed entry, byte drift or hash
drift is a validation failure rather than a warning.
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

__all__ = [
    "FILES",
    "MANIFEST_NAME",
    "check_manifest",
    "current_manifest",
    "manifest_path",
    "sha256_file",
    "write_manifest",
]

MANIFEST_NAME = "model-provenance.json"
FILES = (
    "model-rank.json",
    "model-rank-kind.json",
    "model-limits.json",
)


def manifest_path(config_dir: Path | str) -> Path:
    return Path(config_dir) / MANIFEST_NAME


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def current_manifest(config_dir: Path | str,
                     files: tuple[str, ...] = FILES) -> dict[str, Any]:
    """Build the current manifest. Missing generated files are omitted."""
    cfg = Path(config_dir)
    entries: dict[str, dict[str, Any]] = {}
    for name in files:
        path = cfg / name
        if path.is_file():
            raw = path.read_bytes()
            entries[name] = {
                "sha256": hashlib.sha256(raw).hexdigest(),
                "bytes": len(raw),
            }
    return {
        "schema": "model_provenance_v1",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "generator": "scripts/model-provenance.py",
        "files": entries,
    }


def _entry_problem(name: str, entry: Any) -> str | None:
    if not isinstance(entry, dict):
        return f"{name}: manifest 条目不是对象"
    digest = entry.get("sha256")
    size = entry.get("bytes")
    if not isinstance(digest, str) or len(digest) != 64 \
            or any(c not in "0123456789abcdef" for c in digest.lower()):
        return f"{name}: manifest sha256 非法"
    if isinstance(size, bool) or not isinstance(size, int) or size < 0:
        return f"{name}: manifest bytes 非法"
    return None


def check_manifest(config_dir: Path | str,
                   files: tuple[str, ...] = FILES) -> list[str]:
    """Return human-readable provenance problems; empty means consistent."""
    cfg = Path(config_dir)
    path = manifest_path(cfg)
    if not path.is_file():
        return [f"config/{MANIFEST_NAME}: 缺失（生成模型表缺少哈希清单）"]
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return [f"config/{MANIFEST_NAME}: 不可解析：{exc}"]
    if not isinstance(manifest, dict):
        return [f"config/{MANIFEST_NAME}: 顶层必须是对象"]
    if manifest.get("schema") != "model_provenance_v1":
        return [f"config/{MANIFEST_NAME}: schema 不是 model_provenance_v1"]
    recorded = manifest.get("files")
    if not isinstance(recorded, dict):
        return [f"config/{MANIFEST_NAME}: files 必须是对象"]

    problems: list[str] = []
    for name in files:
        expected = recorded.get(name)
        if expected is None:
            problems.append(
                f"config/{MANIFEST_NAME}: 缺少 {name} 哈希条目")
            continue
        entry_error = _entry_problem(name, expected)
        if entry_error:
            problems.append(f"config/{MANIFEST_NAME}: {entry_error}")
            continue
        actual_path = cfg / name
        if not actual_path.is_file():
            problems.append(f"config/{name}: 已登记但文件缺失")
            continue
        raw = actual_path.read_bytes()
        actual_hash = hashlib.sha256(raw).hexdigest()
        actual_size = len(raw)
        if actual_hash != expected["sha256"]:
            problems.append(
                f"config/{name}: 哈希漂移 "
                f"（manifest={expected['sha256'][:12]}…, "
                f"actual={actual_hash[:12]}…）；"
                "重新运行 scripts/model-provenance.py --write 或核对生成源")
        if actual_size != expected["bytes"]:
            problems.append(
                f"config/{name}: 字节数漂移 "
                f"（manifest={expected['bytes']}, actual={actual_size}）")

    for name in sorted(set(recorded) - set(files)):
        problems.append(
            f"config/{MANIFEST_NAME}: 含未知生成表 {name!r}")
    return problems


def write_manifest(config_dir: Path | str,
                   files: tuple[str, ...] = FILES) -> dict[str, Any]:
    """Write the current manifest atomically enough for the CLI use case."""
    cfg = Path(config_dir)
    manifest = current_manifest(cfg, files)
    path = manifest_path(cfg)
    path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8")
    return manifest
