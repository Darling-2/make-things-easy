"""Small value-coercion helpers shared by flow, ops, apps and stores.

The helpers here intentionally preserve the historical local semantics used
by duplicated call sites: booleans are not numbers, and a timestamp with
fractional seconds is truncated to the second before UTC conversion.  Keep
this module dependency-free and layer-0 so every upper layer can reuse it.
"""
from __future__ import annotations

import hashlib
from datetime import datetime, timezone
from typing import Any

__all__ = [
    "as_float",
    "config_entry",
    "goal_sha256",
    "is_real_number",
    "parse_naive_second_datetime",
    "parse_second_timestamp",
    "sha256_hex",
]


def is_real_number(value: Any) -> bool:
    """True for JSON numbers; ``bool`` is deliberately excluded."""
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def as_float(value: Any) -> float | None:
    """Coerce a numeric scalar to float, preserving historical None semantics."""
    if not is_real_number(value):
        return None
    return float(value)


def parse_second_timestamp(value: Any) -> float | None:
    """Parse the first 19 chars of an ISO timestamp as UTC seconds.

    This matches the former call sites that accepted strings such as
    ``2026-12-30T10:00:00.123Z`` while ignoring the fractional part.
    """
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value[:19])
    except ValueError:  # noqa: swallow（截断的非 ISO 时间戳按不可解析处理）
        return None
    return parsed.replace(tzinfo=timezone.utc).timestamp()


def parse_naive_second_datetime(value: Any) -> datetime | None:
    """Parse the historical ``YYYY-MM-DD HH:MM:SS`` view timestamp format."""
    if not isinstance(value, str):
        return None
    try:
        return datetime.strptime(value[:19], "%Y-%m-%d %H:%M:%S")
    except (ValueError, TypeError):  # noqa: swallow（坏视图时间格式按无时间处理）
        return None


def config_entry(raw: Any) -> dict[str, Any]:
    """Return a config mapping; strings are shorthand ``{"type": value}``."""
    if isinstance(raw, str):
        return {"type": raw}
    return dict(raw) if isinstance(raw, dict) else {}


def sha256_hex(text: str) -> str:
    """SHA-256 hex digest of UTF-8 text without trimming."""
    return hashlib.sha256(str(text).encode("utf-8")).hexdigest()


def goal_sha256(goal: Any) -> str:
    """Stable goal digest used by intake and external request indexes."""
    return sha256_hex(str(goal or "").strip())
