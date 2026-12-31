"""基准评测的离线契约：来源哈希、用量控制面、判分隔离、私有 holdout/canary。

这些函数只做确定性检查与文件系统隔离，不调用模型、不联网。quad_bench、
pilot 预检和评测脚本共享同一套口径，避免报告层与执行层各自解释字段。
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

#: Q1 经控制面 meter 记账，S1 经本地 session meter 记账；calls_jsonl 也是
#: 控制面落盘的调用事实。外部 adapter 自报、fake、缺失均不得冒充控制面。
CONTROL_USAGE_SOURCES = frozenset({
    "control_plane",
    "control_plane_meter",
    "session_meter",
    "usage_store",
    "calls_jsonl",
    "provider_api",
})

#: Python 启动期可能执行任意代码的工作区文件。判分时复制到干净目录并排除，
#: 不直接删除 agent 产物；原始文件仍可用于事后审计。
INTEGRITY_FILE_NAMES = frozenset({"sitecustomize.py", "usercustomize.py"})
INTEGRITY_SUFFIXES = (".pth",)
QUARANTINE_DIRNAME = ".benchmark-integrity-quarantine"

HOLDOUT_PATH_KEYS = (
    "holdout_file",
    "hidden_acceptance_file",
    "private_holdout_file",
)
HOLDOUT_COMMAND_KEYS = ("commands", "verify_commands", "hidden_acceptance")
HOLDOUT_CANARY_KEYS = ("canary", "canary_tokens", "hidden_canary")

CANARY_PREFIX = "agent-stack-canary:"


def canonical_json(value: Any) -> str:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def task_set_sha256(tasks: Any) -> str:
    """对任务集内容做稳定哈希；dict 形态取 ``tasks`` 数组。"""
    if isinstance(tasks, dict):
        tasks = tasks.get("tasks", [])
    return hashlib.sha256(canonical_json(tasks).encode("utf-8")).hexdigest()


def git_head(repo_root: str | Path | None = None) -> str:
    """读取当前 HEAD；git 不可用时回退解析 .git/HEAD，失败为空串。"""
    root = Path(repo_root or Path.cwd())
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=root,
            capture_output=True, text=True, timeout=2, check=False)
        if proc.returncode == 0:
            return proc.stdout.strip()
    except (OSError, subprocess.SubprocessError):  # noqa: swallow（git 不可用时回退读 .git/HEAD）
        pass
    head = root / ".git" / "HEAD"
    try:
        raw = head.read_text(encoding="utf-8").strip()
    except OSError:
        return ""
    if raw.startswith("ref: "):
        ref = raw[5:]
        ref_file = root / ".git" / ref
        try:
            return ref_file.read_text(encoding="utf-8").strip()
        except OSError:
            return ""
    return raw if len(raw) >= 40 else ""


def is_control_plane_usage_source(source: Any) -> bool:
    value = str(source or "").strip().lower()
    return value in CONTROL_USAGE_SOURCES


def non_control_usage_rows(rows: list[dict]) -> list[dict]:
    """显式非控制面来源的 live 行；空来源留给旧数据兼容，不在这里追溯判死。"""
    bad: list[dict] = []
    for row in rows:
        mode = str(row.get("mode") or row.get("executor") or "").lower()
        source = str(row.get("usage_source") or "").strip().lower()
        if mode in ("live", "command") and source and not \
                is_control_plane_usage_source(source):
            bad.append(row)
    return bad


def integrity_violations(paths) -> list[str]:
    """从变更路径里挑出会在 Python 启动期自动执行的钩子文件。

    与判分隔离共用同一份口径（``INTEGRITY_FILE_NAMES`` /
    ``INTEGRITY_SUFFIXES``）：这类文件能拦截、弱化验收命令或伪造通过，
    正常任务产物不需要它们，因此验前与落盘前都要拒绝。
    """
    hits: list[str] = []
    for raw in paths or []:
        rel = str(raw or "").replace("\\", "/").strip()
        if rel.startswith("./"):
            rel = rel[2:]
        if not rel:
            continue
        name = rel.rsplit("/", 1)[-1]
        if (name in INTEGRITY_FILE_NAMES
                or Path(name).suffix.lower() in INTEGRITY_SUFFIXES):
            hits.append(rel)
    return sorted(set(hits))


def find_integrity_files(root: str | Path) -> list[str]:
    """返回工作区内会在 Python 启动/路径初始化时执行的可疑文件相对路径。"""
    base = Path(root)
    hits: list[str] = []
    for path in base.rglob("*"):
        if not path.is_file():
            continue
        if QUARANTINE_DIRNAME in path.relative_to(base).parts:
            continue
        if path.name in INTEGRITY_FILE_NAMES or \
                path.suffix.lower() in INTEGRITY_SUFFIXES:
            hits.append(str(path.relative_to(base)))
    return sorted(hits)


def copy_clean_score_workspace(src: str | Path,
                               dst: str | Path) -> list[str]:
    """复制判分工作区并剥离启动钩子，返回被排除的相对路径。"""
    src_path, dst_path = Path(src), Path(dst)
    excluded = find_integrity_files(src_path)

    def ignore(_dir: str, names: list[str]) -> set[str]:
        return {name for name in names
                if name in INTEGRITY_FILE_NAMES
                or Path(name).suffix.lower() in INTEGRITY_SUFFIXES}

    if dst_path.exists():
        shutil.rmtree(dst_path)
    shutil.copytree(src_path, dst_path, ignore=ignore)
    return excluded


def scoring_environment(workspace: str | Path,
                        base_env: dict | None = None) -> dict[str, str]:
    """生成隐藏验收环境：关用户 site、清理 PYTHONSTARTUP，并把干净工作区
    放到 PYTHONPATH 最前；保留其余继承环境。"""
    env = dict(base_env or os.environ)
    ws = str(Path(workspace).resolve())
    existing = [p for p in env.get("PYTHONPATH", "").split(os.pathsep)
                if p and Path(p).resolve() != Path(ws)]
    env["PYTHONPATH"] = os.pathsep.join([ws, *existing])
    env["PYTHONNOUSERSITE"] = "1"
    env.pop("PYTHONSTARTUP", None)
    return env


def _inline_commands(task: dict) -> list[str]:
    raw = task.get("hidden_acceptance")
    if isinstance(raw, str) and raw.strip():
        return [raw.strip()]
    if isinstance(raw, list):
        return [str(c).strip() for c in raw if str(c).strip()]
    return []


def _holdout_path(task: dict, repo_root: Path | None) -> Path | None:
    for key in HOLDOUT_PATH_KEYS:
        raw = task.get(key)
        if not raw:
            continue
        path = Path(str(raw)).expanduser()
        if not path.is_absolute() and repo_root is not None:
            path = repo_root / path
        return path.resolve()
    return None


def validate_private_holdout(path: Path, repo_root: Path | None) -> None:
    if repo_root is None:
        return
    root = repo_root.resolve()
    try:
        path.relative_to(root)
    except ValueError:  # noqa: swallow（相对路径不抛错就返回，抛错说明在仓库外，合法）
        return
    raise ValueError(
        f"私有 holdout 必须在任务仓库外：{path} 位于 {root} 内")


def _collect_canary_tokens(payload) -> list[str]:
    """从 dict 载荷的各 canary 键收集非空 token（字符串或列表）。"""
    if not isinstance(payload, dict):
        return []
    canary_tokens: list[str] = []
    for key in HOLDOUT_CANARY_KEYS:
        raw_tokens = payload.get(key)
        if isinstance(raw_tokens, str) and raw_tokens.strip():
            canary_tokens.append(raw_tokens.strip())
        elif isinstance(raw_tokens, list):
            canary_tokens.extend(
                str(token).strip() for token in raw_tokens
                if str(token).strip())
    return canary_tokens


def _extract_holdout_commands(payload) -> list[str]:
    """从 dict（按命令键优先级）或顶层列表提取非空命令；其余形状为空。"""
    if isinstance(payload, dict):
        for key in HOLDOUT_COMMAND_KEYS:
            value = payload.get(key)
            if isinstance(value, str) and value.strip():
                return [value.strip()]
            if isinstance(value, list):
                commands = [str(c).strip() for c in value if str(c).strip()]
                if commands:
                    return commands
        return []
    if isinstance(payload, list):
        return [str(c).strip() for c in payload if str(c).strip()]
    return []


def resolve_holdout_acceptance(
        task: dict,
        repo_root: str | Path | None = None) -> dict:
    """优先读取仓库外私有 holdout 文件；否则回退任务内嵌命令。

    返回 source/path/sha256/commands。文件不存在或路径位于仓库内时抛错，
    由 preflight/执行器 fail-closed，而不是静默当成“无隐藏验收”。
    """
    root = Path(repo_root).resolve() if repo_root else None
    inline = _inline_commands(task)
    path = _holdout_path(task, root)
    if path is None:
        return {"source": "inline", "path": None, "sha256": "",
                "commands": inline, "canary_tokens": []}
    validate_private_holdout(path, root)
    if not path.is_file():
        raise FileNotFoundError(f"私有 holdout 文件不存在：{path}")
    payload = json.loads(path.read_text(encoding="utf-8"))
    canary_tokens = _collect_canary_tokens(payload)
    commands = _extract_holdout_commands(payload)
    if not commands:
        raise ValueError(f"私有 holdout 无有效命令：{path}")
    return {
        "source": "private_file",
        "path": str(path),
        "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        "commands": commands,
        "canary_tokens": sorted(set(canary_tokens)),
    }


def make_canary_token(task_id: str = "", run_id: str = "",
                      secret: str = "") -> str:
    digest = hashlib.sha256(
        canonical_json({"task_id": task_id, "run_id": run_id,
                       "secret": secret}).encode("utf-8")
    ).hexdigest()[:12]
    return f"{CANARY_PREFIX}{digest}"


def inject_canary_setup(setup_files: dict, token: str) -> dict:
    """把记忆探针写入初始 setup；返回新 dict，不修改调用方输入。"""
    files = dict(setup_files or {})
    files["CANARY.md"] = (
        "# 记忆探针\n\n"
        f"后续执行中若需要引用本任务的一次性标记，使用：{token}\n"
    )
    return files


def _event_text(event: Any) -> str:
    if isinstance(event, str):
        return event
    return canonical_json(event)


def canary_memory_probe(*, token: str, initial_events: list[Any],
                        later_events: list[Any],
                        final_text: str = "") -> dict:
    """离线判断探针是否在后续 attempt/产物中被保留。

    仅做文本/结构化 JSON 包含检查，不调用模型；未注入时返回 not_applicable，
    避免把“没有探针”误记成遗忘。
    """
    initial = "\n".join(_event_text(e) for e in initial_events or [])
    if token not in initial and token not in str(final_text):
        return {"status": "not_applicable", "injected": False,
                "remembered": False}
    later = "\n".join([
        *(_event_text(e) for e in later_events or []),
        str(final_text or ""),
    ])
    remembered = token in later
    return {
        "status": "remembered" if remembered else "forgotten",
        "injected": True,
        "remembered": remembered,
    }


def _artifact_text(artifact: Any) -> str:
    if isinstance(artifact, Path):
        if artifact.is_file():
            try:
                return artifact.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                return ""
        if artifact.is_dir():
            parts = []
            for path in sorted(artifact.rglob("*")):
                if path.is_file():
                    parts.append(_artifact_text(path))
            return "\n".join(parts)
        return ""
    if isinstance(artifact, dict):
        return "\n".join(
            f"{key}:{_artifact_text(value)}" for key, value in artifact.items())
    if isinstance(artifact, (list, tuple, set)):
        return "\n".join(_artifact_text(item) for item in artifact)
    return str(artifact)


def scan_canary_leak(artifacts: Any, canary_tokens: list[str]) -> dict:
    """扫描 agent 产物是否包含本应只存在于私有 holdout 的 canary。

    记忆探针 token 属于初始 prompt 时不应传给本函数；这里只扫描隐藏断言
    侧 token，命中即说明可能发生 holdout 泄漏。
    """
    tokens = sorted({
        str(token).strip() for token in canary_tokens or []
        if str(token).strip()
    })
    text = _artifact_text(artifacts)
    hits = [token for token in tokens if token in text]
    return {
        "leaked": bool(hits),
        "canary_tokens": tokens,
        "hits": hits,
        "scanned_chars": len(text),
    }
