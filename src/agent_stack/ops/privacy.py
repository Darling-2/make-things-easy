"""privacy — 发布前密钥与个人信息扫描（确定性、零依赖、零网络）。

为什么要有它：`docs/SECURITY_AND_GITHUB_ZH.md` 的「上传前检查」一直只是
一份给人和模型看的清单，靠记忆去 grep；没有一条能重复执行、能变红、
能进 CI 的闸门。2026-12 发布复检时把清单落成代码：`scripts/privacy-scan.py`
扫 Git 跟踪的文件，命中私钥块 / 常见 token 前缀 / 个人 home 路径 /
私网 IP / 真实邮箱 / 不该进版本库的敏感文件名，退出码 1。

口径三条：
- 只做确定性正则匹配，不调用模型、不联网；宁可漏报，也不要把示例值
  和注册表里的占位符当成泄漏（误报会让闸门失去可信度）。
- 证据里**不回显完整敏感值**：token 只留前 4 位，邮箱抹掉本地部分，
  home 路径抹掉用户名，私网 IP 抹掉后两段——CI 日志本身就是公开的。
- 白名单只放行通用占位符（`example.com` / `ci@example.invalid` /
  `/home/user`），规则收窄，而不是把整类文件静默跳过。
"""
from __future__ import annotations

import os
import re
from pathlib import Path

from agent_stack.ports import gitcmd as GITCMD

#: 不扫的二进制/媒体后缀（读出来是乱码，正则只会误报）。
SKIP_SUFFIXES = (".png", ".jpg", ".jpeg", ".gif", ".ico", ".webp",
                 ".woff", ".woff2", ".ttf", ".pdf", ".zip", ".gz", ".pyc")

#: 被 git 跟踪就说明敏感文件进了版本库：文件名/目录命中即报。
#: 顺序即优先级，同一文件只报第一条命中的规则。
_SENSITIVE_PATHS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(^|/)\.env$"), "env 文件（密钥环境变量）"),
    (re.compile(r"(^|/)\.env\.(?!example$|sample$|template$)[A-Za-z0-9_.-]+$"),
     "env 文件（密钥环境变量）"),
    (re.compile(r"^config/private/"), "密钥/个人信息分区 config/private/"),
    (re.compile(r"^config/stack\.env$"), "旧版密钥文件 config/stack.env"),
    (re.compile(r"^secrets/"), "密钥目录 secrets/"),
    (re.compile(r"(^|/)id_(rsa|ed25519|ecdsa)(\.pub)?$"), "SSH 密钥文件"),
    (re.compile(r"\.(pem|key|p12|pfx|token|cookie)$"), "凭据/证书文件后缀"),
    (re.compile(r"^(topics|life|deliverables|state|logs)/"), "运行期/用户数据目录"),
    (re.compile(r"\.(db|sqlite|sqlite3|log|bak|backup)$"), "运行期产物（数据库/日志/备份）"),
)

#: 文本规则：kind → 正则。只认形状明确、误报极低的写法。
_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("private-key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("token", re.compile(
        r"\b(?:sk-[A-Za-z0-9_\-]{16,}|sk-ant-[A-Za-z0-9_\-]{16,}"
        r"|sk-or-[A-Za-z0-9_\-]{16,}|gsk_[A-Za-z0-9]{20,}"
        r"|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}"
        r"|glpat-[A-Za-z0-9_\-]{16,}|AIza[0-9A-Za-z_\-]{30,}"
        r"|xox[baprs]-[A-Za-z0-9\-]{12,}|AKIA[0-9A-Z]{16})")),
    ("bearer-token", re.compile(r"Bearer\s+[A-Za-z0-9._\-]{24,}")),
    ("home-path", re.compile(
        r"(?:/home/|/Users/)([A-Za-z0-9_.-]+)|[A-Za-z]:\\+Users\\+([A-Za-z0-9_.-]+)")),
    ("private-ip", re.compile(
        r"\b(?:10\.\d{1,3}\.\d{1,3}\.\d{1,3}|192\.168\.\d{1,3}\.\d{1,3}"
        r"|172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3})\b")),
    ("email", re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")),
)

#: 允许出现的占位用户名（`/home/<name>` 的 name 段）。
#: `...` 是文档里常见的省略写法（`C:/Users/...`），不是真实用户名。
_PLACEHOLDER_USERS = {"x", "user", "username", "you", "runner", "example",
                      "name", "..."}

#: 允许的示例邮箱域名/本地部分后缀。
_PLACEHOLDER_MAIL_DOMAINS = {"example.com", "example.org", "example.net",
                             "example.invalid", "localhost"}

#: 本机回环不是内网地址：127.0.0.0/8 不在 private-ip 规则里，无需放行。

#: worktree 模式跳过的目录（与 .gitignore 的运行时目录对齐）。
_WALK_SKIP_DIRS = {".git", "__pycache__", ".venv", "venv", "node_modules",
                   ".localtest", ".pytest_cache", ".mypy_cache", ".ruff_cache"}


def sensitive_path(rel: str) -> str | None:
    """路径本身是否属于「绝不该进版本库」的敏感文件；命中返回原因。"""
    norm = rel.replace("\\", "/")
    if norm.startswith("./"):
        norm = norm[2:]
    for rx, why in _SENSITIVE_PATHS:
        if rx.search(norm):
            return why
    return None


def _placeholder_email(value: str) -> bool:
    local, _, domain = value.partition("@")
    low = domain.lower()
    if low in _PLACEHOLDER_MAIL_DOMAINS or low.endswith((".example", ".invalid")):
        return True
    if "noreply" in local.lower() or "no-reply" in local.lower():
        return True
    return False


def _mask(kind: str, raw: str, match: re.Match[str]) -> str:
    """证据脱敏：扫描报告会进 CI 公开日志，不能回显完整敏感值。"""
    if kind in ("token", "bearer-token"):
        return f"{raw[:4]}…（共 {len(raw)} 字符）"
    if kind == "email":
        local, _, domain = raw.partition("@")
        return f"{(local[:1] or '*')}***@{domain}"
    if kind == "home-path":
        name = match.group(1) or match.group(2) or ""
        return raw.replace(name, "***", 1) if name else raw
    if kind == "private-ip":
        parts = raw.split(".")
        return ".".join(parts[:2] + ["*", "*"])
    return raw[:12] + "…"


def scan_text(rel: str, text: str) -> list[dict]:
    """扫描单个文件的文本内容，返回命中列表（不读盘、不抛异常）。

    每条命中：`{kind, file, line, evidence}`。同一行同一规则只报一次。
    """
    out: list[dict] = []
    bad = sensitive_path(rel)
    if bad:
        out.append({"kind": "sensitive-file", "file": rel, "line": 0,
                    "evidence": f"敏感文件/目录不应进入版本库：{bad}"})
    seen: set[tuple[str, int, str]] = set()
    for kind, rx in _RULES:
        for m in rx.finditer(text):
            raw = m.group(0)
            if kind == "home-path":
                name = m.group(1) or m.group(2) or ""
                if name in _PLACEHOLDER_USERS:
                    continue
            if kind == "email" and _placeholder_email(raw):
                continue
            line = text.count("\n", 0, m.start()) + 1
            key = (kind, line, raw)
            if key in seen:
                continue
            seen.add(key)
            out.append({"kind": kind, "file": rel, "line": line,
                        "evidence": _mask(kind, raw, m)})
    return out


def _git(stack: Path, args: list[str]) -> list[str] | None:
    """跑一条 git 查询；没有 git 或不是仓库时返回 None（调用方退回全目录）。"""
    try:
        r = GITCMD.run(list(args), cwd=str(stack),
                       capture_output=True, text=True, encoding="utf-8",
                       errors="replace", timeout=30)
    except (OSError, GITCMD.GitConfigDanger):  # noqa: swallow（本机没有 git/超时/危险配置，退回 worktree 全目录扫描）
        return None
    if r.returncode != 0:
        return None
    return [x for x in (r.stdout or "").split("\0") if x]


def tracked_files(stack: Path) -> list[str] | None:
    """Git 跟踪的文件（GitHub 上真正会被人看到的那一份）。"""
    return _git(stack, ["ls-files", "-z"])


def staged_files(stack: Path) -> list[str] | None:
    """暂存区里新增/修改/改名的文件（pre-commit 用）。"""
    return _git(stack, ["diff", "--cached", "--name-only",
                        "--diff-filter=ACMR", "-z"])


def worktree_files(stack: Path) -> list[str]:
    """工作目录下全部文件（无 git 时的退路；跳过缓存/运行期目录）。"""
    out: list[str] = []
    root = Path(stack)
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in _WALK_SKIP_DIRS)
        for name in sorted(filenames):
            out.append(Path(dirpath, name).relative_to(root).as_posix())
    return out


def scan(stack: Path, rels: list[str] | None = None) -> list[dict]:
    """扫描 `stack` 下一批相对路径；`rels=None` 时自动选 Git 跟踪文件。

    自动选择顺序：`git ls-files` → 失败则退回 `worktree_files`。
    """
    base = Path(stack)
    if rels is None:
        rels = tracked_files(base)
        if rels is None:
            rels = worktree_files(base)
    findings: list[dict] = []
    for rel in rels:
        if rel.lower().endswith(SKIP_SUFFIXES):
            continue
        p = base / rel
        if not p.is_file():
            continue
        try:
            text = p.read_text(encoding="utf-8", errors="ignore")
        except OSError:  # noqa: swallow（单个文件读不到就跳过，其余文件照常扫描）
            continue
        findings.extend(scan_text(rel, text))
    return findings