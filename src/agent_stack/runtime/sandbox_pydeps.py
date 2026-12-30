"""sandbox pydeps：每 topic / workspace 隔离依赖目录与 env 参数构造。

从 ``runtime/sandbox.py`` 拆出（2026-12-30 深度合并后 sandbox.py 回落到
1500 行上帝文件闸以内）。公开面仍由 sandbox.py 再导出（``pydeps_dir`` /
``_prepare_pydeps`` / ``_pydeps_env_args`` 等，不迁调用方）。
"""

from __future__ import annotations

import hashlib
import os
import re
from pathlib import Path

from agent_stack.runtime import paths as PATHS

from .sandbox_env import PYDEPS_ENV, _PYDEPS_BOOTSTRAP
from .sandbox_toolchain import _SYSTEM_RO_PATHS


def _pydeps_root() -> Path:
    return PATHS.life_dir() / "pydeps"


def _pydeps_identity(wd: Path, pydeps_key: str = "") -> tuple[str, str]:
    """(类别, 隔离键)：显式 topic 优先，其次 wd 里的 topics/<name>。

    键只进哈希/清洗后的目录名，调用方给什么都不能路径穿越到别的
    topic 的目录。没有 topic 身份时按 canonical wd 哈希隔离——
    不同 workspace 互不可见，同一 workspace 的 verify/实现者共享。
    """
    key = str(pydeps_key or "").strip()
    if key:
        return "by-topic", f"topic:{key}"
    resolved = Path(wd).expanduser().resolve()
    parts = resolved.parts
    for i, part in enumerate(parts[:-1]):
        if part == "topics" and parts[i + 1]:
            return "by-topic", f"topic:{parts[i + 1]}"
    return "by-workspace", f"wd:{resolved}"


def pydeps_dir(wd: Path, pydeps_key: str = "") -> Path:
    """本 topic/workspace 专属的 pydeps 目录（不创建）。

    旧共享 ``~/life/pydeps`` 本身不再挂入沙箱：任一 topic 在里面
    放一个 ``json.py``，之后所有 topic 的 verify/agent 都会先
    import 到投毒版。旧包不迁移、不只读兼容挂载——兼容挂载等于
    继续跨 topic 读投毒面；需要时在隔离目录里重装（pip 习惯不变，
    PIP_TARGET 自动指向隔离目录）。
    """
    category, identity = _pydeps_identity(Path(wd), pydeps_key)
    digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:16]
    slug = re.sub(r"[^A-Za-z0-9_.-]+", "-", identity.split(":", 1)[-1])
    slug = slug.strip(".-")[:40] or "workspace"
    return _pydeps_root() / category / f"{slug}-{digest}"


def _pydeps_bootstrap_dir() -> Path | None:
    """只读 bootstrap 目录（sitecustomize.py），控制面生成并校验内容。

    内容被改过就重写；建不出来返回 None，调用方不挂 pydeps 也不
    把它塞回 PYTHONPATH 前段（宁可包不可见，不可遮蔽 stdlib）。
    """
    root = _pydeps_root() / ".bootstrap"
    target = root / "sitecustomize.py"
    try:
        root.mkdir(parents=True, exist_ok=True)
        try:
            current = target.read_text(encoding="utf-8")
        except OSError:  # noqa: swallow（sitecustomize.py 不存在或读不了按空内容处理，下面会重写生成）
            current = ""
        if current != _PYDEPS_BOOTSTRAP:
            tmp = root / f".sitecustomize.{os.getpid()}.tmp"
            tmp.write_text(_PYDEPS_BOOTSTRAP, encoding="utf-8")
            os.replace(tmp, target)
    except OSError:  # noqa: swallow（bootstrap 建不出来就不挂 pydeps）
        return None
    return root


def _prepare_pydeps(wd: Path, pydeps_key: str = "", *,
                    create: bool) -> tuple[Path, Path] | None:
    """(隔离 pydeps, bootstrap)；create=False 且目录不存在时返回 None。"""
    bootstrap = _pydeps_bootstrap_dir()
    if bootstrap is None:
        return None
    pydeps = pydeps_dir(Path(wd), pydeps_key)
    if create:
        try:
            pydeps.mkdir(parents=True, exist_ok=True)
        except OSError:  # noqa: swallow（建不出来就不挂，pip 自然装不了）
            return None
    elif not pydeps.is_dir():
        return None
    return pydeps, bootstrap


def _pydeps_env_args(pydeps: Path, bootstrap: Path, wd: Path,
                     existing_pythonpath: str = "",
                     visible_roots: tuple[Path, ...] = (),
                     writable: bool = False) -> list[str]:
    """pydeps env：bootstrap > wd > 可见 PYTHONPATH；pydeps 本身不进
    PYTHONPATH（bootstrap 把它插到 stdlib 之后）。"""
    roots = [str(wd), str(bootstrap), *_SYSTEM_RO_PATHS,
             *(str(p) for p in visible_roots)]
    keep: list[str] = []
    for entry in (existing_pythonpath or "").split(os.pathsep):
        if not entry or entry in (str(pydeps), str(bootstrap), str(wd)):
            continue
        if entry.startswith("/") and not any(
                entry == r or entry.startswith(r.rstrip("/") + "/")
                for r in roots):
            continue
        if entry not in keep:
            keep.append(entry)
    pythonpath = os.pathsep.join([str(bootstrap), str(wd), *keep])
    out = ["--setenv", "PYTHONPATH", pythonpath,
           "--setenv", PYDEPS_ENV, str(pydeps),
           "--setenv", "PIP_NO_CACHE_DIR", "1",
           "--setenv", "PIP_DISABLE_PIP_VERSION_CHECK", "1"]
    if writable:
        out += ["--setenv", "PIP_TARGET", str(pydeps)]
    return out
