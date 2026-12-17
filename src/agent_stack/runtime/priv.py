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

DOCKER = "/usr/bin/docker"
PRIV_EXEC = "/usr/local/bin/priv-exec"

# 与 priv-exec 里的 ALLOWED 必须一致。写在这里是为了让 recover/checkpoint
# 在**生成**快照时就过滤掉不在白名单的容器，而不是等到 inspect 被拒才发现。
ALLOWED_CONTAINERS = ("freellmapi", "g4f", "magpie", "omniroute", "omniroute-shim")

# priv-exec 的 docker-stats 输出格式（固定三列，见 priv-exec 注释）
STATS_FORMAT = "{{.Name}}\t{{.MemUsage}}\t{{.CPUPerc}}"


class Unsupported(RuntimeError):
    """调用方用了 priv-exec 没覆盖的 docker 写法。"""


def sudo_priv(*args: str) -> list[str]:
    """构造 `sudo -n priv-exec <子命令> ...` 的 argv。"""
    return ["sudo", "-n", PRIV_EXEC, *args]


def available() -> bool:
    """priv-exec 是否就位。缺了就让它响亮地失败，而不是静默返回空。"""
    return shutil.which("sudo") is not None and os.path.exists(PRIV_EXEC)


def docker(argv: list[str]) -> list[str]:
    """把 docker argv 翻译成 priv-exec argv。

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


def is_allowed_container(name: str) -> bool:
    return name in ALLOWED_CONTAINERS
