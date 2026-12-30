"""priv.py — 特权动作的唯一通路。

为什么需要这一层
----------------
2026-10-30 深查发现两条互相独立的提权路，且都绕开 bwrap 沙箱：

1. `/etc/sudoers.d/<user>-nopasswd` 里是 `<user> ALL=(ALL) NOPASSWD: ALL`
   —— `sudo -n <任何命令>` 直接就是 root。实测 `sudo -n id` → uid=0，
   能读 /etc/shadow。这条是 Oct 18 遗留下来的，比 priv-exec 还早。
2. 运行用户在 `docker` 组。docker socket 等价 root（`docker run -v /:/host`），
   而 no_new_privs 拦的是"提权"，不是"用别人的特权 socket"。

所以 `priv-exec` 的参数白名单在第 1 条面前是装饰品：拦得住脚本，拦不住
同一个用户直接 sudo。第 9 步要真的成立，这两条必须都断。

断掉之后，docker 相关动作只剩 priv-exec 一条通路。本模块负责把
`["docker", ...]` 翻译成 priv-exec 子命令。

关键设计：**未覆盖的写法直接抛 Unsupported，不静默退回直连 socket。**
如果这里悄悄 fallback，摘掉 docker 组这件事就会在某个角落静默失效——
那正是最难发现的一类退化（功能照常、边界没了）。
"""

from __future__ import annotations

import os
import shutil
import sys

DOCKER = "/usr/bin/docker"
PRIV_EXEC = "/usr/local/bin/priv-exec"

# 非 Linux 平台的能力边界说明。当前 priv-exec 是 **Linux 专用** 的 bash 受控
# helper（apt-get / docker / logger / systemd 语义），不能在 macOS/Windows
# 上伪装成可用；这些平台的特权动作必须由管理员通过各自原生机制（macOS
# sudoers 白名单或经签名的受控 helper、Windows UAC/受控任务/签名 helper）
# 显式安装后才会开放。agent 不会因为机器上恰好有 sudo/runas 就自行提权。
MACOS_UNSUPPORTED_REASON = (
    "macOS 未接入受控特权 helper：现有 priv-exec 是 Linux 专用"
    "（apt/docker 白名单）。需要管理员通过 sudoers 免密白名单或经签名的"
    " macOS helper 显式安装；agent 不会因存在 sudo 而自行提权。"
)
WINDOWS_UNSUPPORTED_REASON = (
    "Windows 未接入受控特权 helper：需要管理员通过 UAC 授权、受控计划任务"
    "或经签名的 Windows helper 显式安装；agent 不会因存在 runas/管理员账户"
    "而自行提权。"
)
OTHER_UNSUPPORTED_REASON = "当前平台没有已接入的受控特权 helper。"

# 与 priv-exec 里的 ALLOWED 必须一致。写在这里是为了让 recover/checkpoint
# 在**生成**快照时就过滤掉不在白名单的容器，而不是等到 inspect 被拒才发现。
ALLOWED_CONTAINERS = ("freellmapi", "g4f", "magpie", "omniroute", "omniroute-shim")

# priv-exec 的 docker-stats 输出格式（固定三列，见 priv-exec 注释）
STATS_FORMAT = "{{.Name}}\t{{.MemUsage}}\t{{.CPUPerc}}"


class Unsupported(RuntimeError):
    """调用方用了 priv-exec 没覆盖的 docker 写法。"""


class PrivilegeUnavailable(Unsupported):
    """当前平台/机器没有可用的受控特权通道（fail-closed）。

    它是 :class:`Unsupported` 的子类，因此既有 ``except Unsupported``
    兜底仍然生效；区别是原因明确指向“能力未安装/平台不支持”，而不是
    “docker 子命令不认识”。
    """


def _platform_name(platform: str | None = None) -> str:
    return platform or sys.platform


def _linux_ready() -> tuple[bool, str]:
    """Linux 受控通道的真实就绪条件：sudo 在 PATH 且 helper 是可执行文件。"""
    if shutil.which("sudo") is None:
        return False, "未找到 sudo（PATH 中无 sudo），无法以免密受控方式提权"
    if not os.path.isfile(PRIV_EXEC):
        return False, (f"受控特权 helper 不存在：{PRIV_EXEC}；"
                       "需由管理员安装并配置 sudoers 白名单")
    if not os.access(PRIV_EXEC, os.X_OK):
        return False, f"受控特权 helper 不可执行：{PRIV_EXEC}（检查权限位/属主）"
    return True, ""


def available(platform: str | None = None) -> bool:
    """受控特权通道是否就绪。

    三平台按真实机制判断：

    * Linux：``sudo`` 存在且 ``/usr/local/bin/priv-exec`` 是可执行文件；
    * macOS / Windows：**恒为 False**——没有接入原生受控 helper，不能因为
      ``sudo``/``runas`` 存在就误报可用（见 :func:`explain`）。

    注意：这是“能否经审计通道执行特权动作”的判断。:func:`sudo_priv` 与
    :func:`docker` 默认只构造 argv（不执行），历史调用方据此保持 list
    契约；需要在执行前硬拦截时用 ``enforce=True`` 或 :func:`require_available`。
    """
    name = _platform_name(platform)
    if name.startswith("linux"):
        ok, _reason = _linux_ready()
        return ok
    return False


def explain(platform: str | None = None) -> str:
    """返回特权能力**不可用**的原因；可用时返回空串。

    就绪描述见 :func:`capability` 的 ``detail`` 字段。
    """
    name = _platform_name(platform)
    if name.startswith("linux"):
        ok, reason = _linux_ready()
        return "" if ok else reason
    if name == "darwin":
        return MACOS_UNSUPPORTED_REASON
    if name == "win32":
        return WINDOWS_UNSUPPORTED_REASON
    return OTHER_UNSUPPORTED_REASON


def capability(platform: str | None = None) -> dict:
    """结构化能力描述：``{platform, available, helper, reason, detail, actions}``。

    ``helper`` 只在 Linux 就绪时给出实际路径；非 Linux 为 ``None``（没有
    可执行的受控 helper，而不是给一个注定跑不起来的 Linux 脚本路径）。
    ``reason`` 是不可用阻塞原因（可用时为 ``""``），``detail`` 是就绪时的
    人类可读说明（不可用时为 ``""``）。
    """
    name = _platform_name(platform)
    is_linux = name.startswith("linux")
    ok = available(name)
    helper = PRIV_EXEC if is_linux and ok else None
    detail = (
        f"Linux 受控特权通道就绪：{PRIV_EXEC}（经 sudo -n 调用）"
        if ok else ""
    )
    actions = (
        ["docker-stats", "docker-ps", "docker-inspect",
         "docker-update-memory", "docker-restart",
         "apt-install", "apt-remove", "apt-list"]
        if is_linux else []
    )
    return {
        "platform": name,
        "available": ok,
        "helper": helper,
        "reason": "" if ok else explain(name),
        "detail": detail,
        "actions": actions,
    }


def check(platform: str | None = None) -> tuple[bool, str]:
    """``(available, reason)`` 便捷元组；不可用时 reason 非空。"""
    name = _platform_name(platform)
    return available(name), explain(name)


def require_available(platform: str | None = None) -> None:
    """执行前硬闸门：不可用直接抛 :class:`PrivilegeUnavailable`。"""
    name = _platform_name(platform)
    if not available(name):
        raise PrivilegeUnavailable(explain(name))


def sudo_priv(*args: str, enforce: bool = False,
              platform: str | None = None) -> list[str]:
    """构造 ``sudo -n priv-exec <子命令> ...`` 的 argv。

    默认（``enforce=False``）保持历史纯构造行为：返回 list，不执行、不检查
    平台，便于静态策略校验与单测。``enforce=True`` 时在非 Linux 或 helper
    缺失的机器上抛 :class:`PrivilegeUnavailable`，且不产生任何特权 argv。
    """
    if enforce:
        require_available(platform)
    return ["sudo", "-n", PRIV_EXEC, *args]


def _translate_docker(argv: list[str]) -> list[str]:
    """把 docker argv 翻译成 priv-exec argv（纯构造，不做平台/helper 检查）。

    支持的形式（即仓库里实际用到的全部形式）：
        ["docker", "stats", ...]                    → docker-stats
        ["docker", "ps", ...]                       → docker-ps
        ["docker", "inspect", NAME]                 → docker-inspect NAME
        ["docker", "update", "--memory", N, NAME]   → docker-update-memory NAME N
        ["docker", "restart", NAME]                 → docker-restart NAME

    其它一律抛 Unsupported —— 宁可当场炸，也不要留下一条没被审计的通路。
    """
    if not argv or argv[0] != "docker":
        raise Unsupported(f"不是 docker 调用：{argv!r}")

    rest = argv[1:]
    if not rest:
        raise Unsupported("docker 后面没有子命令")

    sub, args = rest[0], rest[1:]

    if sub == "stats":
        # --no-stream / --format 由 priv-exec 内部固定，调用方传什么都不影响输出
        return sudo_priv("docker-stats")

    if sub == "ps":
        return sudo_priv("docker-ps")

    if sub == "inspect":
        if len(args) != 1:
            raise Unsupported(f"docker inspect 只支持单个容器名：{argv!r}")
        return sudo_priv("docker-inspect", args[0])

    if sub == "update":
        # 只支持 --memory，且顺序固定为 docker update --memory <值> <容器>
        if len(args) == 3 and args[0] == "--memory":
            value, name = args[1], args[2]
        else:
            raise Unsupported(f"docker update 只支持 --memory <值> <容器>：{argv!r}")
        if not value.isdigit():
            raise Unsupported(f"内存值必须是纯数字字节数：{value!r}")
        return sudo_priv("docker-update-memory", name, value)

    if sub == "restart":
        if len(args) != 1:
            raise Unsupported(f"docker restart 只支持单个容器名：{argv!r}")
        return sudo_priv("docker-restart", args[0])

    raise Unsupported(f"priv-exec 未覆盖的 docker 子命令：{sub!r}")


def docker(argv: list[str], *, enforce: bool = False,
           platform: str | None = None) -> list[str]:
    """把 docker argv 翻译成受控 helper argv。

    默认（``enforce=False``）保持历史契约：只做结构校验并返回 list，不执行、
    不因为当前平台没有 helper 而抛错——调用方（health/checkpoint 等）在
    非 Linux 上本就会因 helper 不存在而在执行层失败。

    ``enforce=True``（新的执行前闸门）时，先完成结构校验，再在非 Linux 或
    helper 缺失的机器上抛 :class:`PrivilegeUnavailable`，且不会返回可执行的
    特权 argv。非法 docker 写法仍先抛 :class:`Unsupported`。
    """
    translated = _translate_docker(argv)
    if enforce:
        require_available(platform)
    return translated


def is_allowed_container(name: str) -> bool:
    return name in ALLOWED_CONTAINERS
