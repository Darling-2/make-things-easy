"""项目工作区写集的安全相对路径与包含关系。

合法路径统一为不以 ``./`` 开头、使用 ``/`` 分隔的 POSIX 形状。绝对路径、
Windows 盘符/UNC 路径、空路径和任何 ``..`` 分量都直接拒绝；这里不做
realpath，也不根据磁盘上当前是文件还是目录改变语义。
"""
from __future__ import annotations

import re

_DRIVE_PREFIX = re.compile(r"^[A-Za-z]:")


def normalize_write_path(raw) -> str:
    """返回规范相对路径；不安全或为空时抛 ``ValueError``。"""
    s = str(raw if raw is not None else "").strip().replace("\\", "/")
    if not s:
        raise ValueError(f"写集路径为空：{raw!r}")
    if s.startswith("/") or _DRIVE_PREFIX.match(s):
        raise ValueError(f"写集必须是相对路径：{raw!r}")
    if "\x00" in s:
        raise ValueError(f"写集路径含 NUL：{raw!r}")
    parts = []
    for part in s.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            raise ValueError(f"写集路径不能包含 '..'：{raw!r}")
        parts.append(part)
    if not parts:
        raise ValueError(f"写集路径不能是工作区根目录：{raw!r}")
    return "/".join(parts)


def normalize_write_set(paths) -> list[str]:
    """按输入顺序去重并严格归一化；空列表仍返回空列表。"""
    out: list[str] = []
    for raw in paths or []:
        rel = normalize_write_path(raw)
        if rel not in out:
            out.append(rel)
    return out


def path_contains(parent: str, child: str) -> bool:
    """目录/文件声明 ``parent`` 是否覆盖 ``child``（相等也算覆盖）。"""
    left = normalize_write_path(parent)
    right = normalize_write_path(child)
    return left == right or right.startswith(left + "/")


def paths_overlap(left: str, right: str) -> bool:
    """两个路径是否相等或互为祖先；``docs`` 与 ``docs2`` 不相交。"""
    return path_contains(left, right) or path_contains(right, left)


def write_sets_overlap(left, right) -> bool:
    """两个写集是否存在任一路径包含冲突；非法路径抛 ValueError。"""
    a = normalize_write_set(left)
    b = normalize_write_set(right)
    return any(paths_overlap(x, y) for x in a for y in b)


EXECUTOR_JOURNAL = frozenset({"progress.jsonl"})


def within_write_set(rel: str, allowed: list[str]) -> bool:
    """相对路径是否落在已归一化写集的任一目录/文件条目内。"""
    return any(path_contains(root, rel) for root in allowed)


def path_in_other_sets(rel: str, own: list[str], others) -> bool:
    """Relative path covered by another unit/task write set but not own."""
    try:
        path = normalize_write_path(rel)
    except ValueError:  # noqa: swallow（非法路径交给后续校验拒绝）
        return False
    return (any(within_write_set(path, ps) for ps in others or [])
            and not within_write_set(path, own))


def write_scope_violations(changed: list[str], write_set: list[str], *,
                           sibling_write_sets: list[list[str]] | None = None,
                           locked_contract_paths: list[str] | None = None,
                           peer_write_sets: list[list[str]] | None = None,
                           protected_paths: list[str] | None = None,
                           strict: bool = False) -> list[str]:
    """三区写集硬门禁：contracts/ 只读、上游锁定契约、兄弟独占与严格越界。"""
    try:
        own = normalize_write_set(write_set)
        siblings = [normalize_write_set(paths)
                    for paths in (sibling_write_sets or [])]
        peers = [normalize_write_set(paths)
                 for paths in (peer_write_sets or [])]
        locked = normalize_write_set(locked_contract_paths or [])
        protected = normalize_write_set(protected_paths or [])
        files = [normalize_write_path(path) for path in changed]
    except ValueError as exc:
        return [f"写集硬门禁拒绝非法路径：{exc}"]
    out = []
    guidance = (
        " | 修复指引: 接口契约只读，请写 contract_cr.json 走契约变更流程")
    for path in files:
        if path == "contracts" or path.startswith("contracts/"):
            out.append(f"修改 contracts/ 只读区：{path}{guidance}")
            continue
        if any(within_write_set(path, [root]) for root in protected):
            out.append(f"修改已锁定地基基准：{path}")
            continue
        if any(within_write_set(path, paths)
               and not within_write_set(path, own) for paths in peers):
            continue
        if any(within_write_set(path, [root]) for root in locked):
            out.append(f"修改上游已锁定契约路径：{path}{guidance}")
            continue
        if any(within_write_set(path, paths) and not within_write_set(path, own)
               for paths in siblings):
            out.append(f"修改兄弟独占 write_set：{path}")
            continue
        if (strict and not within_write_set(path, own)
                and not within_write_set(path, ["tests"])
                and path not in EXECUTOR_JOURNAL):
            out.append(f"修改本节点 write_set/tests/ 外路径：{path}")
    return out


def stray_files(changed: list[str], write_set: list[str]) -> list[str]:
    """改动里不在写集内的越界路径，仅豁免 git 元数据与执行期流水。"""
    allowed = normalize_write_set(write_set)
    out: list[str] = []
    for path in changed:
        cc = normalize_write_path(path)
        if within_write_set(cc, allowed) or cc in EXECUTOR_JOURNAL:
            continue
        if cc == ".git" or cc.startswith(".git/"):
            continue
        if "__pycache__/" in cc or cc.endswith(".pyc"):
            continue
        out.append(path)
    return out


_TEST_JUDGMENT_RX = re.compile(
    r"(^|/)(tests?|__tests__|specs?)/"
    r"|(^|/)(conftest\.py|pytest\.ini|tox\.ini|jest\.config\.[^/]+|"
    r"vitest\.config\.[^/]+)$"
    r"|(^|/)test_[^/]+\.py$|(^|/)[^/]+_test\.py$"
    r"|\.(test|spec)\.[cm]?[jt]sx?$", re.IGNORECASE)


def is_judgment_path(rel: str) -> bool:
    """是否测试/判据类路径（归一化反斜杠与 ./ 前缀）。"""
    s = str(rel or "").replace("\\", "/").strip()
    while s.startswith("./"):
        s = s[2:]
    return bool(s and _TEST_JUDGMENT_RX.search(s))


def verify_edits_own_tests(cmds, changed_files) -> list[str]:
    """被本任务改动、且被验收命令引用的判据/测试文件（去重保序）。

    这是**软信号**，不改写 verify 结论：验收命令引用测试文件且同一任务
    改了它，通过可能来自判据被弱化（外部审计：大量"判正确"实际违反需求）。
    普通产物被 verify 引用属正常，不在这里报。
    """
    text = " ".join(str(c or "") for c in (cmds or []) if str(c or "").strip())
    if not text:
        return []
    out: list[str] = []
    for raw in changed_files or []:
        rel = str(raw or "").replace("\\", "/").strip()
        while rel.startswith("./"):
            rel = rel[2:]
        if not rel or rel in out or not is_judgment_path(rel):
            continue
        name = rel.rsplit("/", 1)[-1]
        if rel in text or (name and name in text):
            out.append(rel)
    return out


__all__ = ["normalize_write_path", "normalize_write_set", "path_contains",
           "paths_overlap", "write_sets_overlap", "within_write_set",
           "path_in_other_sets", "write_scope_violations",
           "stray_files", "EXECUTOR_JOURNAL",
           "is_judgment_path", "verify_edits_own_tests"]
