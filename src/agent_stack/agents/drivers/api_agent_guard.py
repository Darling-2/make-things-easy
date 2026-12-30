"""api_agent 护栏：Windows 命令白名单与敏感路径拒绝。

从 api_agent.py 拆出（2026-12-30 结构收敛，api_agent 越 1500 行
阈值）：纯判定函数，无状态；api_agent 再导出保面。
"""
from __future__ import annotations

import os
from pathlib import Path

#: 运维显式 opt-in 才允许模型命令无沙箱裸跑（见 api_agent docstring）。
ALLOW_UNSANDBOXED_ENV = "AGENT_STACK_ALLOW_UNSANDBOXED_SHELL"


# Windows 没有 bwrap 时 run_command 会退化为 cmd /c 无隔离执行；这里加一道
# 保守白名单：只放行工作区内的只读检查与测试类命令，拒绝破坏性/系统/越界/安装
# 类片段。Linux 上仍有 bwrap 默认拒绝最小可见沙箱，不受此白名单影响。
# 解释器（python/py/pytest）不在白名单：模型先 write_file 写脚本
# 再 `python evil.py` 即任意代码，白名单形同虚设。opt-in 裸跑时
# 才放行解释器（_win_command_allowed 的 allow_unsafe）。
_WIN_ALLOW_PREFIXES = (
    "dir", "type ", "findstr ", "where ", "echo ", "more ",
    "ls", "cat ", "head ", "tail ", "wc ", "grep ",
    "git status", "git diff", "git log", "git show", "git ls-files",
    "git rev-parse", "git branch", "git config --get", "git grep",
)
_WIN_DENY_TOKENS = (
    "del ", "erase ", "rmdir ", "rd /", "rm -", "format ", "shutdown",
    "taskkill", "reg add", "reg delete", "net user", "pip install",
    "curl ", "wget ", "powershell", "pwsh ", "certutil", "bitsadmin",
    "mshta", "os.system", "subprocess", "shutil.rmtree", "..",
    "c:\\", "d:\\", "e:\\", "%userprofile%",
)


_WIN_INTERPRETER_PREFIXES = (
    "python ", "python.exe ", "python3 ", "python3.exe ", "py ", "py.exe ",
    "pytest ", "python -m ", "py -m ",
)


def _win_command_allowed(command: str, *, allow_unsafe: bool = False) -> str:
    """Windows 命令护栏：返回拒绝原因（空串 = 放行）。

    破坏性片段永远拒绝；解释器类命令仅运维 opt-in 裸跑
    （allow_unsafe）时放行，默认拒绝。
    """
    low = str(command or "").strip().lower()
    if not low:
        return "空命令"
    if any(tok in low for tok in _WIN_DENY_TOKENS):
        return "包含被禁止的破坏性/系统/越界/安装片段"
    if low.startswith(_WIN_INTERPRETER_PREFIXES):
        if allow_unsafe:
            return ""
        return ("解释器命令默认拒绝（模型写文件再执行即任意代码）；"
                f"确需裸跑请设 {ALLOW_UNSANDBOXED_ENV}=1")
    if allow_unsafe:
        return ""
    if not low.startswith(_WIN_ALLOW_PREFIXES):
        return "不在 Windows 安全命令白名单内（只允许工作区内只读检查）"
    return ""


def _unsandboxed_opt_in() -> bool:
    return os.environ.get(ALLOW_UNSANDBOXED_ENV, "").strip() == "1"


# 与 store/transcripts、runtime/sandbox 同口径的敏感面：文件工具
# 读写都拒绝。.git 整体拒绝——写 .git/hooks/config 等于给宿主
# 下一次 git 埋裸跑代码，沙箱内 .git 只读防不住文件工具这条路。
_SENSITIVE_PARTS = {".git", ".ssh", ".aws", ".gnupg", ".kube"}
_SENSITIVE_NAMES = {".env", "id_rsa", "id_ed25519", "credentials",
                    "secrets.env", "stack.env"}
_SENSITIVE_SUFFIXES = {".pem", ".key", ".p12", ".pfx", ".keystore"}


def _is_link(path: Path) -> bool:
    """symlink 或 Windows junction/reparse point。

    旧版只查 is_symlink：Windows junction 指向 cwd 外时父链检查
    全过，且无 O_NOFOLLOW 兜底，读写可被引出工作区。
    """
    try:
        if path.is_symlink():
            return True
    except OSError:  # noqa: swallow（is_symlink 探测失败按链接处理，宁可误拒也不放行出界路径）
        return True
    is_junction = getattr(path, "is_junction", None)
    if callable(is_junction):
        try:
            return bool(is_junction())
        except OSError:  # noqa: swallow（junction 探测失败按链接处理，宁可误拒也不放行出界路径）
            return True
    return False


def _sensitive_reason(rel: Path) -> str:
    parts = [part.lower() for part in rel.parts]
    if any(part in _SENSITIVE_PARTS for part in parts):
        return "路径在 .git/密钥目录内，文件工具拒绝读写"
    if any(a == "config" and b == "private"
           for a, b in zip(parts, parts[1:])):
        return "路径在 config/private 密钥分区内，文件工具拒绝读写"
    name = parts[-1] if parts else ""
    if (name in _SENSITIVE_NAMES or name.startswith(".env.")
            or Path(name).suffix in _SENSITIVE_SUFFIXES):
        return "敏感文件名（凭据类），文件工具拒绝读写"
    return ""
