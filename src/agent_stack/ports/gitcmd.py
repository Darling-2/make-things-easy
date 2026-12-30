"""gitcmd —— 宿主 git 的唯一硬化入口。

workspace 是 agent 可写目录，.git/config 可能被预置 hooksPath /
fsmonitor / sshCommand / filter driver 等：控制面在宿主裸跑 git
等于把预置命令以控制面权限执行。全部宿主 git 调用只走 run()：
  ① -c 覆盖可覆盖的危险标量（hooks/fsmonitor/pager/editor/ssh/
     credential/diff.external/alternateRefsCommand/gpg/自动 gc），
     命令行 -c 优先级高于 local config，预置值不生效；
  ② env 关 system/global 配置（控制面提交身份一律 -c user.*
     显式给，不依赖全局配置，故关掉不破合法提交）并钉死
     pager/editor/ssh/askpass 与 GIT_CONFIG_COUNT（防 env 注入
     配置）；GIT_DIR 等定位变量无法经 exec 删除（env 只叠加），
     那是控制面自身环境、非 agent 可写面，不在此列；
  ③ -c 覆盖不了的通配族（filter.*/diff.*.command|textconv/
     merge.*.driver/include*/submodule.*.update）在 .git/config
     里出现即 fail-closed 拒绝执行（filter.lfs 例外：已知合法
     用途）。拒绝是 DoS 面不是 RCE 面，宁可停下让人清理。

只读命令（status/diff/log/show）同样走这里：fsmonitor、external
diff、textconv 都能在"只读"时执行预置命令。
"""

from __future__ import annotations

import os
from pathlib import Path

from agent_stack.ports import exec as PEXEC

HARDENING = (
    "-c", f"core.hooksPath={os.devnull}",
    "-c", "core.fsmonitor=",
    "-c", "core.pager=cat",
    "-c", "core.editor=true",
    "-c", "core.sshCommand=false",
    "-c", "core.gitProxy=",
    "-c", f"core.attributesFile={os.devnull}",
    "-c", "core.alternateRefsCommand=",
    "-c", "credential.helper=",
    "-c", "diff.external=",
    "-c", "protocol.ext.allow=never",
    "-c", "commit.gpgsign=false",
    "-c", "tag.gpgSign=false",
    "-c", "gc.auto=0",
    "-c", "maintenance.auto=false",
)


class GitConfigDanger(RuntimeError):
    """workspace .git/config 预置了命令型配置，拒绝跑 git。"""


def git_env() -> dict[str, str]:
    return {
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_COUNT": "0",
        "GIT_PAGER": "cat",
        "PAGER": "cat",
        "GIT_EDITOR": "true",
        "GIT_SEQUENCE_EDITOR": "true",
        "GIT_SSH_COMMAND": "false",
        "GIT_ASKPASS": "true",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_EXTERNAL_DIFF": "",
    }


def argv(args: list[str]) -> list[str]:
    """硬化后的完整 argv（args 为子命令起的参数，不含 "git"）。"""
    return ["git", *HARDENING, *args]


def config_path(cwd: Path) -> Path | None:
    """cwd 仓库的 config 路径（.git 目录 / worktree 的 gitdir 指针
    + commondir）。找不到返回 None（git 自己会报不是仓库）。"""
    dot = Path(cwd) / ".git"
    gitdir = None
    if dot.is_dir():
        gitdir = dot
    elif dot.is_file():
        try:
            for line in dot.read_text(encoding="utf-8",
                                      errors="replace").splitlines():
                if line.startswith("gitdir:"):
                    raw = line.split(":", 1)[1].strip()
                    gitdir = Path(raw) if os.path.isabs(raw) else (
                        Path(cwd) / raw)
                    break
        except OSError:  # noqa: swallow（读不了指针，git 本身会报错）
            return None
    if gitdir is None:
        return None
    common = gitdir / "commondir"
    if common.is_file():
        try:
            raw = common.read_text(encoding="utf-8",
                                   errors="replace").strip()
            base = Path(raw) if os.path.isabs(raw) else gitdir / raw
            return base / "config"
        except OSError:  # noqa: swallow（commondir文件读不到退回gitdir/config，git本身会对坏路径报错）
            return gitdir / "config"
    return gitdir / "config"


def _section_parts(section: str) -> tuple[str, str]:
    """把 `filter "lfs"` 这类 section 拆成 (族名, 子段名)，引号剥掉。"""
    head = section.split()[0].strip('"') if section else ""
    sub = section[len(head):].strip().strip('"') if section else ""
    return head, sub


def _header_danger(head: str) -> str:
    """include/includeif 可引入外部配置，属于命令执行面。"""
    if head in ("include", "includeif"):
        return f".git/config 含 {head}（可引入外部命令型配置）"
    return ""


def _key_danger(head: str, sub: str, key: str, line: str) -> str:
    """识别 filter/diff/merge/submodule 下的命令执行型键；无危险返回空串。"""
    if head == "filter" and sub != "lfs" and key in ("clean", "smudge",
                                                     "process"):
        return f".git/config 含 filter.{sub}.{key}（add/checkout 时执行）"
    if head == "diff" and key in ("command", "textconv"):
        return f".git/config 含 diff.{sub}.{key}（diff 时执行）"
    if head == "merge" and key == "driver":
        return f".git/config 含 merge.{sub}.driver（merge 时执行）"
    if head == "submodule" and key == "update":
        value = line.split("=", 1)[1].strip() if "=" in line else ""
        if value.startswith("!"):
            return ".git/config 含 submodule update 自定义命令"
    return ""


def config_danger(cwd: Path) -> str:
    """-c 覆盖不了的命令执行型配置族，出现即返回拒绝理由。"""
    cfg = config_path(cwd)
    if cfg is None or not cfg.is_file():
        return ""
    try:
        text = cfg.read_text(encoding="utf-8", errors="replace")
    except OSError:  # noqa: swallow（读不了 config 时 git 也跑不起来）
        return ""
    section = ""
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith(("#", ";")):
            continue
        if line.startswith("["):
            section = line[1:].split("]")[0].strip().lower()
            head, _sub = _section_parts(section)
            danger = _header_danger(head)
            if danger:
                return danger
            continue
        key = line.split("=", 1)[0].strip().lower()
        head, sub = _section_parts(section)
        danger = _key_danger(head, sub, key, line)
        if danger:
            return danger
    return ""


def run(args: list[str], *, cwd: Path | str | None = None,
        config_root: Path | str | None = None, no_ascend: bool = False,
        **kwargs):
    """唯一的宿主 git 入口：硬化参数 + env + config 危险族拒绝。

    args 是子命令起的参数（不含 "git" 本身）；调用方原有的
    -c user.* / --literal-pathspecs 排在硬化串之后，照常生效。
    config_root 是要核查 .git/config 的仓库根（缺省 = cwd）；
    clone 这类 cwd 不是目标仓库的调用显式给源仓库。
    `no_ascend=True`（且给了 `cwd`）时设置 `GIT_CEILING_DIRECTORIES=cwd.parent`：
    git 只认 `cwd` 自身的 `.git`，不沿父目录向上找仓库——防止 workspace 的
    `.git` 缺失/为空/损坏时，commit/merge/reset 逃逸写进外层父仓库。
    调用方 env 与硬化 env 合并，硬化键优先（不被调用方冲掉）。
    """
    root = config_root if config_root is not None else cwd
    if root is not None:
        danger = config_danger(Path(root))
        if danger:
            raise GitConfigDanger(
                f"拒绝在预置了命令型 git 配置的 workspace 里跑 git：{danger}；"
                "清理 .git/config 后重试")
    caller_env = dict(kwargs.pop("env", None) or {})
    env = {**caller_env, **git_env()}
    if no_ascend and cwd is not None:
        ceil = str(Path(cwd).resolve().parent)
        prev = env.get("GIT_CEILING_DIRECTORIES") or caller_env.get(
            "GIT_CEILING_DIRECTORIES") or ""
        env["GIT_CEILING_DIRECTORIES"] = (
            f"{prev}{os.pathsep}{ceil}" if prev else ceil)
    return PEXEC.run(argv(args),
                     cwd=str(cwd) if cwd is not None else None,
                     env=env, **kwargs)
