"""Declarative external CLI runtime footprint validation for sandboxes."""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

from agent_stack.runtime.paths import home as _home_path
from agent_stack.runtime.sandbox_toolchain import (
    _closure_dirs,
    _path_reject_reason,
)

DRIVER_PROFILE_ENVS = (
    "AGENT_STACK_SANDBOX_DRIVER_PROFILE",
    "AGENT_STACK_DRIVER_PROFILE",
)
CACHE_ROOT_NAMES = {".cache", "cache", "tmp", "temp"}
SECRET_FILE_NAMES = {".env", "stack.env", "secrets.env", "credentials.env"}
PROFILE_FIELD_ALIASES = {
    "read_only_libexec": (
        "read_only_libexec", "libexec", "read_only_dirs", "read_only_paths",
        "ro_paths", "readonly_libexec"),
    "dynamic_libraries": (
        "dynamic_libraries", "libraries", "shared_libraries", "lib_dirs",
        "dynamic_libs"),
    "scoped_cache_dirs": (
        "scoped_cache_dirs", "cache_dirs", "caches", "cache_paths",
        "writable_cache_dirs"),
}


class DriverProfileError(ValueError):
    """Declared driver profile is malformed."""


class DriverSandboxProfile:
    """Normalized external CLI footprint declaration."""

    def __init__(self, name: str = "", *,
                 read_only_libexec: list | None = None,
                 dynamic_libraries: list | None = None,
                 scoped_cache_dirs: list | None = None,
                 **extra):
        self.name = str(name or "")
        self.read_only_libexec = list(read_only_libexec or [])
        self.dynamic_libraries = list(dynamic_libraries or [])
        self.scoped_cache_dirs = list(scoped_cache_dirs or [])
        self.extra = dict(extra)

    @classmethod
    def from_dict(cls, data: dict) -> "DriverSandboxProfile":
        if isinstance(data, DriverSandboxProfile):
            return data
        if not isinstance(data, dict):
            raise DriverProfileError("driver profile must be an object")
        values = {}
        for target, aliases in PROFILE_FIELD_ALIASES.items():
            for alias in aliases:
                if alias in data and data[alias] is not None:
                    values[target] = data[alias]
                    break
        known = {"name", *[alias for aliases in PROFILE_FIELD_ALIASES.values()
                           for alias in aliases]}
        extra = {key: value for key, value in data.items() if key not in known}
        return cls(str(data.get("name") or ""), **values, **extra)

    def to_dict(self) -> dict:
        result = {
            "name": self.name,
            "read_only_libexec": list(self.read_only_libexec),
            "dynamic_libraries": list(self.dynamic_libraries),
            "scoped_cache_dirs": list(self.scoped_cache_dirs),
        }
        result.update(self.extra)
        return result

    def validate(self, wd: Path | str | None = None, *,
                 allowed_cache_roots: list | tuple = (),
                 executable: Path | str | None = None,
                 auto_closure: bool = True) -> dict:
        return validate_driver_profile(
            self.to_dict(), wd=wd, allowed_cache_roots=allowed_cache_roots,
            executable=executable, auto_closure=auto_closure)


def _secret_suffix_reason(path: Path) -> str | None:
    name = path.name.lower()
    if name in SECRET_FILE_NAMES or name.startswith(".env."):
        return "密钥文件被拒绝"
    return None


def _expand_path(value: object, wd: Path | None):
    if not isinstance(value, (str, Path)) or not str(value).strip():
        return None
    raw = Path(os.path.expanduser(os.path.expandvars(str(value))))
    if not raw.is_absolute() and wd is not None:
        raw = Path(wd) / raw
    try:
        resolved = raw.resolve(strict=False)
    except OSError:
        resolved = raw.absolute()
    return raw, resolved


def _is_within(path: Path, root: Path) -> bool:
    try:
        return path.is_relative_to(root)
    except ValueError:  # noqa: swallow（跨平台路径比较失败时按不在根内处理）
        return False


def _default_cache_roots(wd: Path | None) -> list[Path]:
    roots = []
    if wd is not None:
        roots.append(Path(wd).resolve())
    home_cache = _home_path() / ".cache"
    roots.append(home_cache)
    roots.append(Path(tempfile.gettempdir()))
    stack_home = os.environ.get("AGENT_STACK_HOME")
    if stack_home:
        roots.append(Path(stack_home).expanduser().resolve())
    unique = []
    for root in roots:
        try:
            resolved = root.resolve(strict=False)
        except OSError:
            resolved = root
        if resolved not in unique:
            unique.append(resolved)
    return unique


def _cache_scope_reason(resolved: Path, wd: Path | None,
                        allowed_roots: list[Path]) -> str | None:
    roots = [*allowed_roots]
    if wd is not None:
        roots.append(Path(wd).resolve())
    roots.extend(_default_cache_roots(None))
    for root in roots:
        if _is_within(resolved, root) and resolved != root:
            return None
    return "缓存目录必须位于工作区或明确受限的缓存根下"


def _entries(value: object, field: str, wd: Path | None = None
             ) -> list[tuple[object, Path, dict]]:
    if value is None:
        return []
    if isinstance(value, (str, Path, dict)):
        items = [value]
    elif isinstance(value, (list, tuple)):
        items = list(value)
    else:
        raise DriverProfileError(f"{field} 必须是路径列表")
    entries = []
    for item in items:
        options = {}
        if isinstance(item, dict):
            raw = (item.get("path") or item.get("src") or item.get("source")
                   or item.get("dir") or item.get("directory")
                   or item.get("cache_dir"))
            options = {key: val for key, val in item.items()
                       if key not in {"path", "src", "source", "dir",
                                      "directory", "cache_dir"}}
        else:
            raw = item
        expanded = _expand_path(raw, wd)
        if expanded is None:
            continue
        entries.append((raw, expanded[1], options))
    return entries


def _add_issue(errors: list[str], issues: list[dict], *, field: str,
               path: Path, reason: str, severity: str = "error") -> None:
    message = f"{field} {path}: {reason}"
    issues.append({"field": field, "path": str(path), "reason": reason,
                   "severity": severity})
    if severity == "error":
        errors.append(message)


def validate_driver_profile(data: dict | DriverSandboxProfile, *,
                            wd: Path | str | None = None,
                            allowed_cache_roots: list | tuple = (),
                            executable: Path | str | None = None,
                            auto_closure: bool = True) -> dict:
    profile = DriverSandboxProfile.from_dict(data)
    root = Path(wd) if wd is not None else None
    errors: list[str] = []
    warnings: list[str] = []
    issues: list[dict] = []
    read_only_mounts: list[dict] = []
    cache_dirs: list[dict] = []
    dynamic_libraries: list[dict] = []
    libexec_dirs: list[dict] = []
    cache_roots = []
    for item in allowed_cache_roots:
        expanded = _expand_path(item, root)
        if expanded is not None:
            cache_roots.append(expanded[1])

    groups = (
        ("read_only_libexec", profile.read_only_libexec, "ro"),
        ("dynamic_libraries", profile.dynamic_libraries, "ro"),
        ("scoped_cache_dirs", profile.scoped_cache_dirs, "cache"),
    )
    for field, values, kind in groups:
        for raw, resolved, options in _entries(values, field, root):
            reason = _path_reject_reason(resolved, secret_files=True)
            if reason is None:
                reason = _secret_suffix_reason(resolved)
            if reason is not None:
                _add_issue(errors, issues, field=field, path=resolved,
                           reason=reason)
                continue
            if kind == "cache":
                scope_reason = _cache_scope_reason(
                    resolved, root, cache_roots)
                if scope_reason is not None:
                    _add_issue(errors, issues, field=field, path=resolved,
                               reason=scope_reason)
                    continue
                mode = str(options.get("mode") or "rw").lower()
                if mode not in {"rw", "ro", "tmpfs"}:
                    _add_issue(errors, issues, field=field, path=resolved,
                               reason=f"不支持的缓存模式：{mode}")
                    continue
                if not resolved.exists():
                    warnings.append(f"{field} 尚不存在，运行时按声明创建：{resolved}")
                entry = {"path": str(resolved), "dst": str(raw),
                         "src": str(resolved), "mode": mode, "options": options}
                cache_dirs.append(entry)
                continue
            if not resolved.exists():
                warnings.append(f"{field} 路径不存在：{resolved}")
            entry = {"path": str(resolved), "dst": str(raw),
                     "src": str(resolved), "options": options}
            if field == "read_only_libexec":
                libexec_dirs.append(entry)
            else:
                dynamic_libraries.append(entry)
            if not any(item["src"] == entry["src"] for item in read_only_mounts):
                read_only_mounts.append(entry)

    if auto_closure and executable is not None:
        exe = _expand_path(executable, root)
        if exe is not None:
            for dst, src in _closure_dirs(exe[1]):
                if any(item["src"] == str(src) for item in read_only_mounts):
                    continue
                entry = {"path": str(src), "dst": str(dst), "src": str(src),
                         "options": {"source": "executable_closure"}}
                read_only_mounts.append(entry)

    result = {
        "ok": not errors,
        "valid": not errors,
        "errors": errors,
        "warnings": warnings,
        "issues": issues,
        "read_only_mounts": read_only_mounts,
        "read_only_libexec": libexec_dirs,
        "dynamic_libraries": dynamic_libraries,
        "scoped_cache_dirs": cache_dirs,
        "cache_dirs": cache_dirs,
    }
    return result


def _is_profile_path(value: object) -> bool:
    """判断字符串是否为可加载的单文件路径，兼容 Windows 盘符。"""
    if not isinstance(value, str):
        return False
    text = value.strip()
    if not text or "\n" in text:
        return False
    if Path(text).is_absolute():
        return True
    return (len(text) >= 3 and text[1] == ":"
            and text[2] in "/\\" and text[0].isalpha())


def parse_driver_profile(value: str | dict | DriverSandboxProfile | Path, *,
                         wd: Path | str | None = None
                         ) -> DriverSandboxProfile:
    if isinstance(value, DriverSandboxProfile):
        return value
    if isinstance(value, dict):
        return DriverSandboxProfile.from_dict(value)
    if isinstance(value, Path) or (isinstance(value, str)
                                   and _is_profile_path(value)):
        path = Path(str(value).strip()).expanduser()
        if path.is_file():
            return load_driver_profile(path)
    if isinstance(value, str):
        text = value.strip()
        if text.startswith("{"):
            try:
                return DriverSandboxProfile.from_dict(json.loads(text))
            except json.JSONDecodeError as exc:
                raise DriverProfileError(f"driver profile JSON 无效：{exc}") from exc
    raise DriverProfileError("driver profile 必须是 JSON 对象、JSON 字符串或文件路径")


def load_driver_profile(path: Path | str) -> DriverSandboxProfile:
    source = Path(path).expanduser()
    try:
        data = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise DriverProfileError(f"无法读取 driver profile {source}: {exc}") from exc
    return DriverSandboxProfile.from_dict(data)


def resolve_driver_profile(data: dict | str | Path | DriverSandboxProfile, *,
                           wd: Path | str | None = None,
                           allowed_cache_roots: list | tuple = (),
                           executable: Path | str | None = None,
                           auto_closure: bool = True) -> dict:
    profile = parse_driver_profile(data, wd=wd)
    return profile.validate(
        wd=wd, allowed_cache_roots=allowed_cache_roots,
        executable=executable, auto_closure=auto_closure)


def driver_profile_from_env(warnings: list[str] | None = None):
    collected = warnings if warnings is not None else []
    for name in DRIVER_PROFILE_ENVS:
        raw = os.environ.get(name)
        if not raw:
            continue
        try:
            return parse_driver_profile(raw)
        except Exception as exc:  # noqa: BLE001  # noqa: swallow（坏环境声明转为预检警告，不阻断默认工具链）
            collected.append(f"{name} 解析失败：{exc}")
    return None


parse_profile = parse_driver_profile
load_profile = load_driver_profile
validate_profile = validate_driver_profile
resolve_profile = resolve_driver_profile
resolve_sandbox_profile = resolve_driver_profile
build_driver_profile = parse_driver_profile
check_driver_profile = validate_driver_profile

__all__ = [
    "DriverSandboxProfile", "DriverProfileError",
    "validate_driver_profile", "parse_driver_profile",
    "load_driver_profile", "resolve_driver_profile",
    "driver_profile_from_env", "parse_profile", "load_profile",
    "validate_profile", "resolve_profile", "resolve_sandbox_profile",
    "build_driver_profile", "check_driver_profile",
]
