"""有界用户画像 / 长期记忆（`USER.md` ≤1375 字符、`MEMORY.md` ≤2200 字符）。

借 Hermes 记忆纪律，守本项目底线：
  · **有界且超限报错**：写入超过上限直接抛 `MemoryLimitError`，绝不静默
    截断/淘汰旧内容；上限是字符数（与上游口径一致）。
  · **人可读可编辑**：就是两个 Markdown 文件（`<home>/.agent-stack/profile/`），
    人改完下一次会话生效。
  · **冻结注入、默认关**：`AGENT_STACK_PROFILE_INJECT=on` 才在角色提示词里
    追加一份会话开始时的冻结快照（保 prefix cache）；关着时返回空串，行为
    与接线前一致。
  · **读不到写 unknown**：文件不存在/读不了返回 `status=unknown`，不编内容、
    不写 0。
"""
from __future__ import annotations

import hashlib
import os
from pathlib import Path

from agent_stack.runtime.paths import home
from agent_stack.store.jsonio import atomic_text

ENV_DIR = "AGENT_STACK_PROFILE_DIR"
ENV_INJECT = "AGENT_STACK_PROFILE_INJECT"
LIMITS = {"USER": 1375, "MEMORY": 2200}
_FILES = {"USER": "USER.md", "MEMORY": "MEMORY.md"}
UNKNOWN = "unknown"


class MemoryLimitError(ValueError):
    """超过有界上限：拒绝写入，不截断、不静默淘汰。"""

    code = "memory_limit"


def profile_dir() -> Path:
    raw = os.environ.get(ENV_DIR, "").strip()
    if raw:
        return Path(raw).expanduser()
    return home() / ".agent-stack" / "profile"


def _check_kind(kind: str) -> str:
    key = str(kind or "").strip().upper()
    if key not in LIMITS:
        raise ValueError(f"未知记忆类型：{kind!r}（只支持 USER / MEMORY）")
    return key


def path_for(kind: str) -> Path:
    return profile_dir() / _FILES[_check_kind(kind)]


def read(kind: str) -> dict:
    """读一份记忆：缺失/不可读写 unknown，超限如实标 over_limit。"""
    key = _check_kind(kind)
    path = path_for(key)
    limit = LIMITS[key]
    base = {"kind": key, "path": str(path), "limit": limit}
    try:
        if path.is_symlink() or not path.is_file():
            return {**base, "exists": False, "content": UNKNOWN, "chars": 0,
                    "sha256": "", "status": "unknown"}
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:  # noqa: swallow（读不到/坏编码：写 unknown 不编内容）
        return {**base, "exists": False, "content": UNKNOWN, "chars": 0,
                "sha256": "", "status": "unknown",
                "error": f"{type(exc).__name__}: {exc}"}
    chars = len(text)
    return {**base, "exists": True, "content": text, "chars": chars,
            "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
            "status": "ok" if chars <= limit else "over_limit"}


def write(kind: str, content: str) -> dict:
    """整份写入：超限抛 MemoryLimitError（报实际字符数/上限），不截断。"""
    key = _check_kind(kind)
    if not isinstance(content, str):
        raise ValueError(f"{key} 内容必须是字符串")
    if "\x00" in content:
        raise ValueError(f"{key} 内容不能包含 NUL 字节")
    limit = LIMITS[key]
    if len(content) > limit:
        raise MemoryLimitError(
            f"{key} 有 {len(content)} 字符，超过上限 {limit}：拒绝写入，"
            "请人工精简（不截断、不静默淘汰旧内容）")
    path = path_for(key)
    atomic_text(path, content)
    return {"kind": key, "path": str(path), "chars": len(content),
            "limit": limit, "status": "ok",
            "sha256": hashlib.sha256(content.encode("utf-8")).hexdigest()}


def snapshot() -> dict:
    """会话开始时的冻结快照（USER + MEMORY 各读一次）。"""
    return {"USER": read("USER"), "MEMORY": read("MEMORY")}


def inject_enabled() -> bool:
    return os.environ.get(ENV_INJECT, "").strip().lower() in (
        "1", "on", "true", "yes")


def _render_one(row: dict) -> str:
    content = str(row.get("content") or UNKNOWN)
    if row.get("status") == "over_limit":
        limit = int(row.get("limit") or 0)
        return (content[:limit]
                + f"\n…（超限：实际 {row.get('chars')} 字符 > 上限 {limit}，"
                  "仅展示前段，请人工精简）")
    return content


def prompt_block(snap: dict | None = None) -> str:
    """显式开关打开时渲染注入块；默认关返回空串（零副作用）。"""
    if not inject_enabled():
        return ""
    data = snap if isinstance(snap, dict) else snapshot()
    user_row = data.get("USER") or read("USER")
    mem_row = data.get("MEMORY") or read("MEMORY")
    return (
        "## 用户画像与长期记忆（会话开始冻结快照；仅作参考，"
        "不覆盖任务书、验收标准与权限边界）\n"
        f"### USER\n{_render_one(user_row)}\n\n"
        f"### MEMORY\n{_render_one(mem_row)}"
    )


def status() -> dict:
    """两份记忆的状态概览（含上限与字符数；读不到写 unknown）。"""
    rows = {key: read(key) for key in LIMITS}
    return {"dir": str(profile_dir()), "inject_enabled": inject_enabled(),
            "limits": dict(LIMITS),
            "items": {k: {"path": v["path"], "chars": v["chars"],
                          "limit": v["limit"], "status": v["status"]}
                      for k, v in rows.items()}}


__all__ = [
    "ENV_DIR", "ENV_INJECT", "LIMITS", "UNKNOWN", "MemoryLimitError",
    "profile_dir", "path_for", "read", "write", "snapshot",
    "inject_enabled", "prompt_block", "status",
]
