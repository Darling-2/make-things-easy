"""sandbox 环境变量白名单、PATH 清洗与 pydeps bootstrap helper。"""

from __future__ import annotations

import os
import re




# 标记"当前进程已经在沙箱里"。父进程 bwrap 用 --setenv 传下来。
# 为什么需要：bwrap 不能套娃（非特权用户命名空间只能建一层），
# 而"验证命令里再跑一次本项目的验证/测试"是完全合法的用法。
SANDBOXED_ENV = "AGENT_STACK_SANDBOXED"


#: 沙箱默认带入的非密钥环境变量（从宿主 env 取值）。不在此表、且
#: 调用方没经 env= 显式声明的变量一律不进沙箱。
_SAFE_ENV_KEYS = ("PATH", "LANG", "LC_ALL", "LC_CTYPE", "TZ", "TERM",
                  "SHELL")
_ENV_KEY_OK = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _clean_path(value: str) -> str:
    """PATH 清洗：只留绝对条目，去空/相对/"."（防 cwd 同名文件劫持）。"""
    seen: list[str] = []
    for entry in (value or "").split(os.pathsep):
        entry = entry.strip()
        if entry.startswith("/") and entry not in seen:
            seen.append(entry)
    return os.pathsep.join(seen) or "/usr/local/bin:/usr/bin:/bin"


def safe_env_dict(env: dict[str, str] | None, *, home: str) -> dict[str, str]:
    """清洗后的白名单环境（dict 形态），三平台共用。

    顺序与 ``_env_args`` 的 ``--setenv`` 输出一致：SANDBOXED/HOME 在前，
    然后是 ``_SAFE_ENV_KEYS`` 中实际有值的键（PATH 经清洗），最后是
    调用方显式声明的其余键（字典序）。显式 env 里的
    HOME/SANDBOXED_ENV 被忽略（由沙箱层决定）。宿主其它密钥不进入。

    显式变量名非法直接报错（fail-closed，不拼半条 argv）。
    """
    declared: dict[str, str] = {}
    for key, value in (env or {}).items():
        key = str(key)
        if not _ENV_KEY_OK.match(key):
            raise ValueError(f"沙箱 env 变量名非法：{key!r}")
        if key in ("HOME", SANDBOXED_ENV):
            continue
        declared[key] = str(value)
    out: dict[str, str] = {SANDBOXED_ENV: "1", "HOME": home}
    for key in _SAFE_ENV_KEYS:
        value = declared.pop(key, None)
        if value is None:
            value = os.environ.get(key) or ""
        if not value:
            continue
        if key == "PATH":
            value = _clean_path(value)
        out[key] = value
    if "PATH" not in out:
        out["PATH"] = _clean_path("")
    for key in sorted(declared):
        out[key] = declared[key]
    return out


def _env_args(env: dict[str, str] | None, *, home: str) -> list[str]:
    """bwrap env 参数：--clearenv + 安全白名单 + 调用方显式声明。

    `home` 由沙箱语义决定（strict/overlay 保留宿主 HOME、非 strict
    /tmp/home），显式 env 里的 HOME/SANDBOXED_ENV 不得覆盖。
    显式变量名非法直接报错（fail-closed，不拼半条 argv）。
    """
    cleaned = safe_env_dict(env, home=home)
    out = ["--clearenv"]
    # 保持历史输出顺序：SANDBOXED/HOME 固定在最前，其余按插入顺序。
    for key in (SANDBOXED_ENV, "HOME"):
        out += ["--setenv", key, cleaned[key]]
    for key, value in cleaned.items():
        if key in (SANDBOXED_ENV, "HOME"):
            continue
        out += ["--setenv", key, value]
    return out


#: pydeps 隔离目录的环境指针。只由沙箱层 setenv 写入（后写覆盖
#: 调用方 env 声明），bootstrap 据此把隔离目录插到 stdlib 之后。
PYDEPS_ENV = "AGENT_STACK_PYDEPS"
_PYDEPS_BOOTSTRAP = "\n".join([
    "# Control-plane pydeps bootstrap (mounted read-only).",
    "# PYTHONPATH entries always precede the standard library, so a",
    "# writable package dir there lets a planted json.py shadow stdlib.",
    "# This sitecustomize inserts per-topic pydeps after stdlib entries:",
    "# workspace/PYTHONPATH and stdlib win; pydeps only supplies the rest.",
    "import os",
    "import sys",
    "import sysconfig",
    "",
    "_pydeps = os.environ.get('AGENT_STACK_PYDEPS') or ''",
    "if _pydeps and _pydeps not in sys.path:",
    "    _stdlib = set()",
    "    for _key in ('stdlib', 'platstdlib'):",
    "        try:",
    "            _stdlib.add(os.path.realpath(sysconfig.get_path(_key)))",
    "        except Exception:",
    "            pass",
    "    _idx = 0",
    "    for _i, _entry in enumerate(sys.path):",
    "        try:",
    "            _real = os.path.realpath(_entry or os.getcwd())",
    "        except Exception:",
    "            continue",
    "        if _real in _stdlib or any(",
    "                _real.startswith(_root + os.sep) for _root in _stdlib):",
    "            _idx = _i + 1",
    "    sys.path.insert(_idx, _pydeps)",
    "",
])


#: verify/acceptance 子进程的 env 白名单（模型产出的命令不拿宿主密钥）。
_VERIFY_ENV_KEYS = (
    "PATH", "HOME", "SHELL", "LANG", "LC_ALL", "LC_CTYPE", "TZ", "TERM",
    "USER", "LOGNAME", "TMPDIR", "TEMP", "TMP", "PYTHONPATH",
    "VIRTUAL_ENV", "PYTHONIOENCODING", "PYTHONUTF8", "SystemRoot", "WINDIR", "COMSPEC", "PATHEXT",
    "APPDATA", "LOCALAPPDATA", "USERPROFILE", "PROGRAMFILES",
    "PROGRAMDATA", "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE",
)


def verify_env() -> dict[str, str]:
    """模型产出命令（verify/acceptance）的精确环境：白名单，无宿主密钥。

    bwrap 内有 --clearenv 兜底，但非 Linux 裸跑时旧版继承全量
    os.environ，一条 ``env`` 验收命令即可读走全部密钥。
    """
    _keys = {k.lower() for k in _VERIFY_ENV_KEYS}
    out = {k: v for k, v in os.environ.items() if k.lower() in _keys}
    out["PYTHONUNBUFFERED"] = "1"
    out["PYTHONDONTWRITEBYTECODE"] = "1"
    return out
