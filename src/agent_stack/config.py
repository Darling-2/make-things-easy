"""配置读取——整个包唯一的配置入口。

为什么集中到一处
----------------
改一个网关地址，原来要动三个地方（`config/life.json` 的 gateway_url、
`lib/apply-config.py` 写进 hermes 的那份、`model-allocator.py` 自己的
CONFIG），而且没人确定还有没有第四处。密钥在 `config/private/secrets.env`（或旧版 `config/stack.env`），
模型健康在 `~/.hermes/state/model-health.json`，token 在三个 state.db 里。

这不是"代码风格"问题：**配置分散意味着改一处就会有一处没改到**，
而没改到的那处通常只在故障时才暴露。

对外只有这几个函数，其他模块不再自己 open 配置文件。
"""

from __future__ import annotations

import json
import os
from pathlib import Path

# 允许测试把整棵树指向临时目录（不污染生产数据）
HOME = Path(os.environ.get("AGENT_STACK_HOME") or Path.home())


def _stack() -> Path:
    """仓库根：显式 env > 测试 HOME 隔离 > 文件位置推导（runtime.paths）。

    不再写死 ~/agent-stack：克隆到任意目录、任意设备都成立。
    """
    if os.environ.get("AGENT_STACK_ROOT"):
        return Path(os.environ["AGENT_STACK_ROOT"])
    if os.environ.get("AGENT_STACK_HOME"):
        return HOME / "agent-stack"
    from agent_stack.runtime.paths import stack_root
    return stack_root()


STACK = _stack()
TOPICS = HOME / "topics"
LIFE = HOME / "life"
HERMES = HOME / ".hermes"
CONFIG = STACK / "config"


class ConfigError(RuntimeError):
    """配置文件存在但不可用（坏 JSON / 顶层非对象 / 读不了）。

    缺文件是合法的"用默认"，坏文件不是：静默回落默认会让生效配置
    与文件内容长期不一致，人改了配置以为生效、系统其实在跑出厂值。
    fail-closed 抛错，调用方要么修文件，要么删掉它明确用默认。
    """


def _read_json(p: Path, default: dict) -> dict:
    if not p.is_file():
        return dict(default)
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ConfigError(
            f"配置文件存在但不可解析：{p}（{exc}）；"
            f"修复它或删除它用默认值，不静默回落") from exc
    if not isinstance(data, dict):
        raise ConfigError(
            f"配置文件顶层必须是对象：{p}（实际 {type(data).__name__}）")
    return data


def life_cfg() -> dict:
    """自主循环配置（含 gateway_url / proposer_model / 各种上限）。"""
    return _read_json(CONFIG / "life.json", {})


def models_cfg() -> dict:
    """模型分配表：task_types.<kind>.chain 是候选模型列表。"""
    return _read_json(CONFIG / "models.json", {})


def gateway_url() -> str:
    return str(life_cfg().get("gateway_url") or "http://127.0.0.1:3001/v1")


def private_dir() -> Path:
    """敏感文件分区：密钥、令牌、个人信息只放这里（默认 `<config>/private/`）。

    `.gitignore` 已排除它；沙箱默认拒绝最小可见，没点名的路径不存在，
    仓库被显式挂入时它经 `sandbox.secret_partition_paths` 在树内遮掉，
    模型写出来的命令读不到。AGENT_STACK_PRIVATE_DIR 可把分区挪出配置目录。
    """
    raw = os.environ.get("AGENT_STACK_PRIVATE_DIR", "").strip()
    if raw:
        return Path(raw).expanduser()
    return CONFIG / "private"


def secret_files() -> list[Path]:
    """密钥文件，按优先级：私有分区 secrets.env → 旧版 stack.env。"""
    return [private_dir() / "secrets.env", CONFIG / "stack.env"]


def _secret_from_files(name: str) -> str:
    from .core import filecache
    for p in secret_files():
        for line in filecache.text_view(p).splitlines():
            s = line.strip()
            if not s or s.startswith("#") or "=" not in s:
                continue
            k, v = s.split("=", 1)
            if k.strip() != name:
                continue
            v = v.strip()
            if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
                v = v[1:-1]
            if v:
                return v
    return ""


def secret(name: str, default: str = "") -> str:
    """读一个密钥/敏感项：进程环境变量 → private/secrets.env → stack.env。

    空值视为未设置（模板里留空的 `GATEWAY_KEY=` 不该盖掉后面的值）。
    走 `core.filecache.text_view`：选路时每个候选都会问凭据（实测一次
    `choose_auditor` 读 4000+ 次），直接 read_text 会把同一份文件重读数遍。
    **不打印、不写日志**；所有模块读密钥只走这一个入口。
    """
    key = str(name or "").strip()
    if not key:
        return default
    v = os.environ.get(key, "").strip()
    if v:
        return v
    return _secret_from_files(key) or default


def gateway_endpoint() -> tuple[str, str]:
    """网关 (url, key)：GATEWAY_URL 走密钥分区（缺省本机回环），密钥经 `secret()`。"""
    url = (secret("GATEWAY_URL") or "http://127.0.0.1:3001/v1").rstrip("/")
    return url, secret("GATEWAY_KEY")


def secret_permission_issues(root: Path | None = None) -> list[str]:
    """POSIX 敏感文件权限体检：group/other 不该有权限位。只报告，不改权限。

    Windows 用 ACL 管权限，st_mode 的 0o077 位不适用 → 直接返回空表。
    返回的是问题与修复命令，不含任何密钥内容。
    """
    if os.name == "nt":
        return []
    issues: list[str] = []

    def _check(p: Path, want: str) -> None:
        try:
            m = p.stat().st_mode & 0o777
        except OSError:  # noqa: swallow（文件刚被删/读不到元数据：跳过这一项）
            return
        if m & 0o077:
            issues.append(f"{p} 权限 {m:o} 过宽（建议 {want}）：chmod {want} {p}")

    # root 给定时查该树下的 config/private（config validate --root 口径），
    # 不给时查生效分区（含 AGENT_STACK_PRIVATE_DIR 挪位）。
    pdir = (Path(root) / "config" / "private") if root is not None \
        else private_dir()
    if pdir.is_dir():
        _check(pdir, "700")
        try:
            children = sorted(pdir.iterdir())
        except OSError:  # noqa: swallow（目录读不了就只查目录本身）
            children = []
        for child in children:
            if child.is_file() and not child.is_symlink():
                _check(child, "600")
    files = ([pdir / "secrets.env", Path(root) / "config" / "stack.env"]
             if root is not None else secret_files())
    for p in files:
        if p.is_file():
            _check(p, "600")
    return issues


def gateway_key() -> str:
    """网关密钥。经 `secret()` 读，**不打印、不写日志**。"""
    return secret("GATEWAY_KEY")


def leases_dir() -> Path:
    return HERMES / "state" / "model-leases"



def state_dbs() -> list[Path]:
    """所有可能记会话的 state.db。

    **必须包含 profile 的库**：用 `--profile worker` 起的会话记在
    `~/.hermes/profiles/worker/state.db`，不在主库里。
    实测踩过：只读主库时 token 恒为 0。
    """
    out = [HERMES / "state.db"]
    prof = HERMES / "profiles"
    if prof.is_dir():
        out += sorted(p / "state.db" for p in prof.iterdir()
                      if (p / "state.db").exists())
    return [p for p in out if p.exists()]
