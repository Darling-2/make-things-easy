#!/usr/bin/env python3
"""安装件与仓库**内容一致**这件事，是不是真被 install.sh --check 看着。

起因是一个已经踩到的坑，不是假想敌：2026-11-04 发现
`~/.hermes/plugins/agent_stack/__init__.py` 里整段 v3 外部工具
（stack_status / stack_topics / stack_workstreams / stack_handoff / stack_submit）
都不存在，而仓库副本里早就有。当时 `install.sh --check` 对这一处的原话是
`✓ 工具插件已在位`——它只 `[ -f …/__init__.py ]`，文件在就是绿灯。
更糟的是它**无论打印多少条 ✗ 都 exit 0**，于是「检查通过」四个字没有任何含义。

这个文件钉六组：
  1. 缺安装件 → ✗（不再是「没装也算过」）；
  2. 装了但内容分叉 → ✗ 且点名差异行数，光看输出就知道要重跑 install.sh；
  3. 有 ✗ 的时候退出码必须非 0（`--check` 的 0 从此等于「真的没有 ✗」），
     反过来：全都在位 ⇒ 退出码确实是 0（[F5] 的正对照，缺了它「非 0」没意义）；
  4. 只剩 `__pycache__` 差异时不算分叉，且安装分支仍然清掉它（旧字节码会让
     改过的插件继续跑改之前的逻辑，见 docs/RECURSION-GUARD.md 第七节）；
  5. `systemd/` 里的每个单元都要在临时安装目录里逐条比对：没装 → ✗、
     内容分叉 → ✗（这一段是 2026-11-04 补的，真机上 `agent-flow.service`
     就是这里第一次被抓出来的 MISSING）；
  6. `systemctl mask`（指向 /dev/null 的符号链接）算人为退役，不算失败。

全程只跑 `--check`：那是只读模式，唯一副作用是 `mkdir -p $STACK/config`（已存在）。
安装件一律落在临时 HERMES_HOME 里，绝不碰真机 `~/.hermes/plugins`；hermes 本体
用一个桩，免得测试依赖具体版本。
"""
from __future__ import annotations

import os
import shutil
import stat
import subprocess
import sys
import tempfile
from unittest import mock
from pathlib import Path

STACK = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(STACK / "src"))

P = F = 0
FAILED: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    global P, F
    if cond:
        P += 1
        print(f"  ✓ {name}")
    else:
        F += 1
        FAILED.append(name)
        print(f"  ✗ {name}　{detail}")


def run_check(env: dict) -> tuple[int, list[str]]:
    """跑 install.sh --check，返回 (rc, 全部输出行)。"""
    r = subprocess.run(["bash", str(STACK / "install.sh"), "--check"],
                       capture_output=True, text=True, timeout=180, env=env)
    out = (r.stdout or "") + (r.stderr or "")
    return r.returncode, out.splitlines()


def verdict(lines: list[str], needle: str) -> str:
    """取出某个插件检查项的那一行（含 ✓/✗ 前缀）。"""
    return next((ln.strip() for ln in lines if needle in ln), "")


def run_cross_platform_static_checks() -> int:
    """Non-Linux drift checks that do not execute install.sh.

    The full install.sh/systemd integration remains Linux-only because it
    exercises ``systemctl --user`` and the Linux installer's config rewrite.
    This branch still pins the cross-platform service contract so a macOS or
    Windows change cannot silently revert the launchd/Task Scheduler story.
    """
    print("[cross-platform] 服务抽象与安装文档静态漂移检查")
    from agent_stack.ops import services as S

    required = (
        "ServiceStatus", "label", "unit_file", "exec_start", "status",
        "is_active", "is_enabled", "main_pid", "pid_state", "install",
        "uninstall", "start", "stop", "restart", "reset_failed",
        "list_installed", "failed_units", "has_bus", "bus_env", "diagnose",
    )
    for name in required:
        check(f"services.{name} 存在", hasattr(S, name), name)

    readme = (STACK / "launchd" / "README.md").read_text(encoding="utf-8")
    check(
        "launchd README 说明由 services 自动生成",
        "agent_stack.ops.services" in readme
        and "install(" in readme
        and "plistlib" in readme,
    )
    check(
        "launchd README 不再宣称没有等价实现/只能手工 sed",
        "没有等价实现" not in readme
        and "唯一方式" not in readme
        and "只能手工" not in readme,
    )

    cli = (STACK / "bin" / "agent-stack").read_text(encoding="utf-8")
    check(
        "bin/agent-stack 通过 services 查询真实状态",
        "agent_stack.ops.services" in cli and "svc_state" in cli,
    )
    check(
        "bin/agent-stack 不再把 macOS supervisor 写成平台缺位",
        "macOS 无 agent-supervisor" not in cli
        and "macOS 无 supervisor" not in cli,
    )

    for unit in ("agent-flow.service", "agent-supervisor.service"):
        check(
            f"Linux 参考模板仍在 systemd/ 中：{unit}",
            (STACK / "systemd" / unit).is_file(),
        )

    tmp_home = Path(tempfile.mkdtemp(prefix="install-drift-home-"))
    # Windows 的服务目录优先读 LOCALAPPDATA（见 services._windows_state_root），
    # Linux 的 systemd 用户目录读 XDG_CONFIG_HOME；不隔离会落到真实机器目录。
    local_appdata = tmp_home / "AppData" / "Local"
    try:
        with mock.patch.object(S, "_home", return_value=tmp_home), \
                mock.patch.dict(os.environ, {
                    "LOCALAPPDATA": str(local_appdata),
                    "XDG_CONFIG_HOME": str(tmp_home / ".config"),
                }):
            path = S.unit_file("agent-flow")
            if sys.platform == "darwin":
                check(
                    "macOS unit_file 指向 LaunchAgents plist",
                    path is not None
                    and path.parent == tmp_home / "Library" / "LaunchAgents"
                    and path.name == "com.agent-stack.agent-flow.plist",
                    str(path),
                )
                status = S.status("agent-flow")
                check(
                    "未安装的 macOS 单元返回确定的 installed=False",
                    status.installed is False and status.backend == "launchd",
                    str(status),
                )
            elif sys.platform == "win32":
                check(
                    "Windows unit_file 指向 agent-stack/services/agent-flow.xml",
                    path is not None
                    and path.name == "agent-flow.xml"
                    and path.parent.name == "services"
                    and path.parent.parent.name == "agent-stack"
                    and str(path).endswith(
                        os.path.join("agent-stack", "services", "agent-flow.xml")),
                    str(path),
                )
                status = S.status("agent-flow")
                # installed 由隔离目录下的 XML 是否存在决定；schtasks 本机是否
                # 注册不影响这个文件侧判定。未安装时后端必须是 windows_task。
                check(
                    "未安装的 Windows 单元 backend=windows_task 且 installed=False",
                    status.backend == "windows_task"
                    and status.installed is False,
                    str(status),
                )
            else:
                # 本函数在 Linux 主流程不被调用（Linux 走完整 install.sh 集成），
                # 这里保留 systemd 路径契约，便于直接调用时不出现平台空洞。
                check(
                    "Linux unit_file 指向 systemd/user 下的 .service",
                    path is not None
                    and path.name == "agent-flow.service"
                    and path.parent.name == "user"
                    and path.parent.parent.name == "systemd",
                    str(path),
                )
    finally:
        shutil.rmtree(tmp_home, ignore_errors=True)

    return 1 if F else 0


def main() -> int:
    # install.sh 的 systemd/配置改写集成只在 Linux 真机跑；其它平台仍执行
    # 上面的跨平台静态漂移检查，而不是整文件跳过。
    if sys.platform != "linux":
        return run_cross_platform_static_checks()
    src = STACK / "plugins" / "agent_stack"
    check("A0 源插件在仓库里（否则下面全是空断言）", (src / "__init__.py").is_file(), str(src))

    tmp = Path(tempfile.mkdtemp(prefix="install-drift-"))
    hh = tmp / "hermes"
    home = tmp / "home"
    (hh / "hermes-agent" / "plugins" / "web").mkdir(parents=True, exist_ok=True)
    home.mkdir(parents=True, exist_ok=True)
    # hermes 桩：install.sh 第 1 节只要求它能执行并回一行版本号。
    stub = tmp / "hermes-stub"
    stub.write_text("#!/usr/bin/env bash\necho 'hermes-stub for tests'\n", encoding="utf-8")
    stub.chmod(stub.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP)

    env = {**os.environ,
           "HOME": str(home),
           "HERMES_HOME": str(hh),
           "HERMES_BIN": str(stub),
           "GATEWAY_KEY": "test-key-not-secret"}

    print("[A-key] 环境变量缺省时回读 stack.env")
    fallback = tmp / "fallback"
    (fallback / "config").mkdir(parents=True)
    shutil.copy2(STACK / "install.sh", fallback / "install.sh")
    (fallback / "config" / "stack.env").write_text(
        "GATEWAY_KEY=fallback-test-key\\n", encoding="utf-8")
    env_fallback = dict(env)
    env_fallback.pop("GATEWAY_KEY", None)
    r = subprocess.run(["bash", str(fallback / "install.sh"), "--check"],
                       capture_output=True, text=True, timeout=180, env=env_fallback)
    out = (r.stdout or "") + (r.stderr or "")
    check("G1 无环境密钥时从 stack.env 读到网关密钥",
          "网关密钥已读取" in out, out[-400:])
    check("G2 输出不泄露密钥原文", "fallback-test-key" not in out)

    print("[A] 什么都没装")
    rc, lines = run_check(env)
    v = verdict(lines, "工具插件")
    check("A1 工具插件缺失被点名（不再是「文件在就算在位」）", v.startswith("✗"), f"该行：{v!r}")
    check("A2 抓取插件缺失同样被点名", verdict(lines, "抓取插件").startswith("✗"), str(lines))
    check("A3 有 ✗ ⇒ 退出码非 0（--check 的 0 从此等于真的没有 ✗）", rc != 0, f"rc={rc}")

    print("[B] 装上且内容一致")
    dst_dir = hh / "plugins" / "agent_stack"
    dst_dir.mkdir(parents=True, exist_ok=True)
    good_src = (src / "__init__.py").read_bytes()
    (dst_dir / "__init__.py").write_bytes(good_src)
    (dst_dir / "plugin.yaml").write_bytes((src / "plugin.yaml").read_bytes())
    rc, lines = run_check(env)
    v = verdict(lines, "工具插件")
    check("B1 内容一致时报 ✓", v.startswith("✓"), f"该行：{v!r}")

    print("[C] 装上但分叉（真机踩过的就是这一格）")
    (dst_dir / "__init__.py").write_bytes(good_src + "\n# 安装件被单独改过\n".encode("utf-8"))
    rc, lines = run_check(env)
    v = verdict(lines, "工具插件")
    check("C1 分叉被报成 ✗", v.startswith("✗"), v)
    check("C2 差异量化到行（看得见差几行，而不是只说「不一样」）", "行差异" in v, v)
    check("C3 分叉时退出码非 0", rc != 0, f"rc={rc}")

    print("[D] 复原，且 __pycache__ 不算分叉")
    (dst_dir / "__init__.py").write_bytes(good_src)
    pc = dst_dir / "__pycache__"
    pc.mkdir(exist_ok=True)
    (pc / "__init__.cpython-314.pyc").write_bytes(b"\x00 stale bytecode")
    rc, lines = run_check(env)
    v = verdict(lines, "工具插件")
    check("D1 只有 __pycache__ 差异时仍算一致（否则每条 ✗ 都是噪声）", v.startswith("✓"), f"该行：{v!r}")

    print("[E] 安装分支的写法")
    # E1/E2 是静态盯：真的跑安装分支会重写 ~/.hermes/config.yaml、把单元 cp 进
    # $HOME 并 daemon-reload，那不是测试该碰的东西（单元内容的**判定**由 [F]
    # 在临时 HOME 里真跑，被改坏的只有临时目录）。E1/E2 一旦被改回去，
    # 上面四条就会重新变成谎话。
    sh = (STACK / "install.sh").read_text(encoding="utf-8")
    check("E1 装完清掉两处 __pycache__（旧字节码 = 改过的插件继续跑旧逻辑）",
          'rm -rf "$PLUGIN_DST/__pycache__"' in sh and 'rm -rf "$TOOLS_DST/__pycache__"' in sh)
    check("E2 检查比的是内容不是文件存在",
          "diff -r -x '__pycache__'" in sh and '[ -f "$TOOLS_DST/__init__.py" ]' not in sh)
    check("E3 打 ✗ 会记进退出码", "FAILED=1" in sh and 'if [ "$FAILED" = 1 ]' in sh)

    print("[F] systemd 单元：仓库有 ≠ 机器上有")
    # 这一节是 2026-11-04 补的，起因就是当场抓到的一格：`agent-stack switch flow`
    # 要求 ~/.config/systemd/user/agent-flow.service 存在，而真机上它**根本没装**
    # ——仓库里加了新单元，安装目录没跟上，全量测试 78 绿、一句都没说。
    # 原因写在旧代码里：单元只在安装分支顺手 cp，`--check` 那一路整段打印"跳过"，
    # 而且第 4 节一 ✗ 就 exit，后面的段根本没跑到。
    units = sorted([*(STACK / "systemd").glob("*.service"),
                    *(STACK / "systemd").glob("*.timer"),
                    *(STACK / "systemd").glob("*.path")])
    check("F0 仓库里有待安装的单元（没有的话下面全是空断言）", bool(units),
          str(STACK / "systemd"))
    udir = home / ".config" / "systemd" / "user"
    flow_unit = STACK / "systemd" / "agent-flow.service"

    def unit_lines(lines: list[str]) -> list[str]:
        return [ln for ln in lines if "单元" in ln]

    def other_fail(lines: list[str]) -> list[str]:
        return [ln for ln in lines
                if ln.strip().startswith("✗") and "单元" not in ln]

    # 把"除单元以外"的安装件都摆平：skill、hook、config.yaml。
    # 不这么做，[F] 的退出码里就混着别的 ✗，"装齐 ⇒ 0"这条正对照根本没法判。
    # config.yaml 要先存在——apply-config 只往已有文件里打补丁，不创建，
    # 这本身也是新机器上 `--check` 一路红的原因，但那属于 hermes 的 bootstrap。
    for d in sorted((STACK / "skills").glob("*/")):
        dst = hh / "skills" / d.name
        dst.mkdir(parents=True, exist_ok=True)
        if (d / "SKILL.md").is_file():
            (dst / "SKILL.md").write_bytes((d / "SKILL.md").read_bytes())
    hk = hh / "agent-hooks"
    hk.mkdir(parents=True, exist_ok=True)
    for hn in ("reuse-gate.sh", "skill-gate.sh", "topic-nudge.sh"):
        p = hk / hn
        p.write_bytes((STACK / "hooks" / hn).read_bytes())
        p.chmod(p.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP)
    grab = STACK / "plugins" / "web" / "local_http"
    if grab.is_dir():
        shutil.copytree(grab, hh / "hermes-agent" / "plugins" / "web" / "local_http",
                        dirs_exist_ok=True)
    (home / ".hermes").mkdir(parents=True, exist_ok=True)
    cfg = home / ".hermes" / "config.yaml"
    cfg.touch()
    ap = subprocess.run([sys.executable, str(STACK / "lib" / "apply-config.py"),
                         "--target", str(cfg)],
                        capture_output=True, text=True, timeout=180, env=env)
    check("F1 夹具自己先站住：skill/hook/config 在临时沙箱里装好了",
          ap.returncode == 0 and (home / ".hermes" / "config.yaml").stat().st_size > 0,
          f"rc={ap.returncode} out={(ap.stdout or ap.stderr)[-200:]}")

    rc, lines = run_check(env)          # 此刻临时 HOME 里没有安装目录
    check("F2 沙箱里除单元以外没有别的 ✗（否则下面判的不是单元）",
          not other_fail(lines), str(other_fail(lines))[:400])
    miss = [ln for ln in unit_lines(lines) if "没装" in ln]
    check("F3 一个都没装 ⇒ 逐条点名「单元没装」（不再是一句「跳过」）",
          len(miss) == len(units), f"点名 {len(miss)}／仓库 {len(units)}")
    check("F4 「没装」是 ✗ 且落进退出码", bool(miss) and rc != 0, f"rc={rc}")

    udir.mkdir(parents=True, exist_ok=True)
    for u in units:
        (udir / u.name).write_bytes(u.read_bytes())
    rc, lines = run_check(env)
    check("F5 装齐且内容一致 ⇒ 报 ✓、无「没装」，且退出码真的是 0（正对照）",
          any("个单元与仓库内容一致" in ln for ln in unit_lines(lines))
          and not any("没装" in ln for ln in unit_lines(lines)) and rc == 0,
          f"rc={rc}｜{other_fail(lines) + unit_lines(lines)}")
    check("F6 切引擎依赖的那个单元在判定范围内（仓库有、沙箱也有）",
          (udir / "agent-flow.service").is_file() and flow_unit.is_file(),
          "agent-flow.service 不在仓库或不在安装目录")

    (udir / "agent-flow.service").write_text("# 被单独改过\n", encoding="utf-8")
    rc, lines = run_check(env)
    forked = [ln for ln in unit_lines(lines) if "分叉" in ln]
    check("F7 装了但内容分叉 ⇒ ✗ 点名是哪个单元，且退出码非 0",
          any("agent-flow.service" in ln for ln in forked) and rc != 0,
          f"{forked}｜rc={rc}")

    (udir / "agent-flow.service").write_bytes(flow_unit.read_bytes())
    (udir / "agent-flow.service").unlink()
    rc, lines = run_check(env)
    check("F8 少装一个 ⇒ ✗ 点名它，且退出码非 0（切引擎会当场拒绝，这里提前说）",
          any("agent-flow.service" in ln and "没装" in ln for ln in unit_lines(lines))
          and rc != 0, str(unit_lines(lines)))

    # systemctl mask 把单元换成指向 /dev/null 的符号链接。那是人为退役，
    # 不是分叉——把它算成 ✗，等于让每次退役都要来改测试。
    (udir / "agent-flow.service").symlink_to(Path("/dev/null"))
    rc, lines = run_check(env)
    masked = [ln for ln in unit_lines(lines) if "agent-flow.service" in ln]
    check("F9 mask（→/dev/null）报成退役：不出现 ✗，退出码回到 0",
          any("mask" in ln for ln in masked)
          and not any(ln.strip().startswith("✗") for ln in masked) and rc == 0,
          f"{masked}｜rc={rc}")

    print(f"\n合计 {P} 条通过，{F} 条失败")
    if FAILED:
        for n in FAILED:
            print(f"  - {n}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
