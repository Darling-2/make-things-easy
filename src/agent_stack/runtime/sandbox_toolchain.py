"""sandbox 工具链闭包：agent CLI 二进制的只读挂载候选解析。

从 sandbox.py 拆出（2026-12-30 结构收敛，sandbox 越 1500 行
阈值）：纯路径解析，不拼 bwrap argv；sandbox 再导出保面。
安全语义不变：点名才可见、解析不了明确降级（调用方处理）。
"""
from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path


_SANDBOX_MODULE = None


def _bind_sandbox(module) -> None:
    """Bind ``runtime.sandbox`` (called by sandbox.py to avoid import cycles)."""
    global _SANDBOX_MODULE
    _SANDBOX_MODULE = module


def _sandbox_module():
    global _SANDBOX_MODULE
    if _SANDBOX_MODULE is None:
        _SANDBOX_MODULE = sys.modules.get("agent_stack.runtime.sandbox")
    if _SANDBOX_MODULE is None:
        raise RuntimeError(
            "sandbox backend loaded before agent_stack.runtime.sandbox")
    return _SANDBOX_MODULE


#: strict 路径额外只读挂载的显式点名清单（os.pathsep 分隔）。
#: agent 工具链若不在二进制目录/Python 前缀/系统路径里（如 nvm 的
#: Node、~/.local/share 里的运行时），部署方在这里点名——点名才可见，
#: 不存在或写了根目录则明确降级（见 wrap_argv），不静默放宽。
TOOLCHAIN_RO_ENV = "AGENT_STACK_SANDBOX_RO_PATHS"

#: 最小可见时只读绑定的系统必需路径（存在才挂，--ro-bind-try）。
#: /usr 承载 python/git/sh 本体与库；/lib*/bin/sbin 是 usrmerge 前的
#: 布局与动态链接器入口；/etc 只给必需子集——ssl/ca-certificates
#: （TLS 校验）、resolv.conf/hosts/nsswitch.conf（名字解析）、
#: passwd/group（uid/gid 名字）、localtime（时区）、alternatives
#: （/usr/bin/awk 等符号链接的目标）。/etc 其余部分（sudoers、ssh
#: 配置等）与 /home、/opt、/root、/var 一律不进沙箱。
_SYSTEM_RO_PATHS = (
    "/usr", "/lib", "/lib64", "/bin", "/sbin",
    "/etc/ssl", "/etc/ca-certificates", "/etc/resolv.conf",
    "/etc/hosts", "/etc/nsswitch.conf", "/etc/passwd", "/etc/group",
    "/etc/localtime", "/etc/alternatives",
)



def _home_roots() -> tuple[Path, ...]:
    """宿主 HOME 的几种口径（env HOME / Path.home / AGENT_STACK_HOME）。"""
    roots: list[Path] = []
    for raw in (os.environ.get("HOME"), os.environ.get("AGENT_STACK_HOME")):
        if raw:
            p = Path(raw).expanduser()
            try:
                p = p.resolve()
            except OSError:  # noqa: swallow（解析失败按字面比对）
                pass
            if p not in roots:
                roots.append(p)
    try:
        p = Path.home().resolve()
    except (OSError, RuntimeError):  # noqa: swallow（无 HOME 时只用 env 口径）
        p = None
    if p is not None and p not in roots:
        roots.append(p)
    return tuple(roots)


#: 命名挂载永不接受的系统根（精确命中；其子路径如 /etc/ssl 仍可点名）。
_SYSTEM_SENSITIVE_ROOTS = ("/", "/etc", "/root", "/home", "/proc",
                           "/sys", "/dev")
#: 路径任一段命中即敏感分区（.ssh 本身及其内部都拒绝）。
_SENSITIVE_COMPONENTS = {".ssh", ".gnupg", ".aws", ".kube"}


def _path_reject_reason(resolved: Path, *, secret_files: bool = False,
                        ) -> str | None:
    """resolve 后的命名路径是否拆最小可见；None=可挂。

    拒绝：宿主根/系统敏感根、宿主 HOME 本身（HOME 下子树如
    ~/.hermes、profile、仓库仍可点名）、密钥分区本身及其内部
    （config/private、.ssh/.gnupg/.aws/.kube、config.private_dir）。
    `secret_files=True`（overlay 直接点名）额外拒绝 .env 类文件本身；
    wrap_quad 的 profile 只读文件含 .env 是既有设计，不在此拦。
    仓库树内含 config/private 不拒绝——那是 overlay+hide 的职责，
    拒绝祖先会把合法仓库挂载一并打死。
    """
    s = str(resolved)
    if s in _SYSTEM_SENSITIVE_ROOTS:
        return "根目录被拒绝" if s == "/" else f"系统敏感根被拒绝（{s}）"
    if resolved.parent == resolved:
        # Windows 盘符根（C:\\ / D:\\）没有父级，与 POSIX "/" 同罪：
        # 只比对字面 "/" 会让 Windows 上 cwd=根目录绕过拒绝。
        return f"根目录被拒绝（{s}）"
    if resolved in _home_roots():
        return "宿主 HOME 本身被拒绝"
    parts = resolved.parts
    if any(part in _SENSITIVE_COMPONENTS for part in parts):
        return "密钥分区被拒绝"
    if any(parts[i:i + 2] == ("config", "private")
           for i in range(len(parts) - 1)):
        return "密钥分区被拒绝（config/private）"
    try:
        from .. import config as _config
        private = _config.private_dir().expanduser().resolve()
    except Exception:  # noqa: swallow（配置读不到时上面模式仍拦 config/private）
        private = None
    if private is not None and (resolved == private
                                or private in resolved.parents):
        return "密钥分区被拒绝（private_dir）"
    if secret_files and resolved.name in (".env", "stack.env",
                                          "secrets.env"):
        return "密钥文件被拒绝"
    return None


def _covered_by_system_ro(path: str) -> bool:
    return any(path == sp or path.startswith(sp + "/")
               for sp in _SYSTEM_RO_PATHS)


def _node_lib_dirs(prefix: Path) -> list[Path]:
    """Node 布局的运行时 lib 目录（Homebrew 把 libnode 共享库放 lib）。"""
    lib = prefix / "lib"
    try:
        if not lib.is_dir():
            return []
        if (lib / "node_modules").is_dir():
            return [lib]
        if any(lib.glob("libnode*.dylib")) or any(lib.glob("libnode*.so*")):
            return [lib]
    except OSError:  # noqa: swallow（目录不可读=无法判定布局，不挂）
        return []
    return []


def _closure_dirs(exe: Path,
                  _seen: set[str] | None = None) -> list[tuple[Path, Path]]:
    """一个可执行文件的工具链闭包目录（只读挂载候选，(dst, src) 对）。

    - 二进制所在目录（按调用路径与符号链接目标各一份：`~/.local/bin/
      hermes` → 真身在别处时两边都要在，链接才解析得了）；
    - venv 根：目标在 `<venv>/bin/` 且 `<venv>/pyvenv.cfg` 存在时挂
      整个 venv（只挂 bin 会让解释器找不到 lib）；
    - Node 布局：`<prefix>/bin/node` 旁有 `<prefix>/lib/node_modules`
      或 `libnode*.dylib/.so`（Homebrew）时补挂 lib；
    - shebang 解释器：`#!/path/to/interp` 递归并入解释器闭包；
      `#!/usr/bin/env node` 解析 PATH 上的解释器并递归并入（Homebrew/
      nvm 的 node 不在系统路径，漏挂会让 CLI 在 strict 沙箱里起不来）。
    系统必需路径已覆盖的目录不重复挂；根目录、宿主 HOME 本身、
    密钥分区永不挂（agent 直接放在 ~/ 下时只挂其真身所在子目录，
    不把整个 HOME 只读放进来）。src 为 resolve 后路径，dst 保持
    调用路径形状，符号链接在沙箱内仍解析得通。
    """
    out: list[tuple[Path, Path]] = []
    seen = _seen if _seen is not None else set()
    key = str(exe)
    if key in seen:
        return out
    seen.add(key)

    def _add(p: Path) -> None:
        try:
            src = p.expanduser().resolve()
        except OSError:  # noqa: swallow（解析失败按字面判定）
            src = p
        if _covered_by_system_ro(str(src)) \
                or _path_reject_reason(src) is not None:
            return
        pair = (p, src)
        if pair not in out and all(dst != p for dst, _ in out):
            out.append(pair)

    candidates = [exe]
    try:
        resolved = exe.resolve()
    except OSError:  # noqa: swallow（解析失败只用调用路径本身的目录）
        resolved = exe
    if resolved != exe:
        candidates.append(resolved)
    for cand in candidates:
        _add(cand.parent)
        prefix = cand.parent.parent
        if cand.parent.name in ("bin", "sbin"):
            if (prefix / "pyvenv.cfg").is_file():
                _add(prefix)
            for libdir in _node_lib_dirs(prefix):
                _add(libdir)
    try:
        with open(resolved, "rb") as fh:
            head = fh.readline(256).decode("utf-8", "replace")
    except OSError:  # noqa: swallow（二进制读不了就没有 shebang 可解析）
        head = ""
    if head.startswith("#!"):
        interp = head[2:].strip().split()
        if interp:
            prog = interp[0]
            if Path(prog).name == "env":
                names = [p for p in interp[1:] if not p.startswith("-")]
                found = shutil.which(names[0]) if names else None
                if found:
                    out += _closure_dirs(Path(found), seen)
            elif prog.startswith("/"):
                out += _closure_dirs(Path(prog), seen)
    return out


def _resolve_toolchain_exe(raw0: str, wd: Path):
    """把 argv[0] 解析成可执行 Path；不存在/不在 PATH 时返回警告文案。

    返回 `(exe, warning)`，exe 为 None 且 warning 为 "" 表示未给 argv[0]。
    """
    if "/" in raw0 or "\\" in raw0 or Path(raw0).is_absolute():
        cand = Path(raw0).expanduser()
        if not cand.is_absolute():
            cand = wd / cand
        if cand.exists():
            return cand, ""
        return None, f"agent 可执行文件不存在：{raw0}，未挂其工具链目录"
    if raw0:
        found = shutil.which(raw0)
        if found:
            return Path(found), ""
        return None, f"agent 可执行文件不在 PATH：{raw0}，未挂其工具链目录"
    return None, ""


def _toolchain_env_mounts(warnings: list[str]
                          ) -> list[tuple[Path, Path]]:
    """解析 TOOLCHAIN_RO_ENV 点名的只读路径；非法/不存在项只记警告跳过。"""
    mounts: list[tuple[Path, Path]] = []
    for entry in (os.environ.get(TOOLCHAIN_RO_ENV) or "").split(os.pathsep):
        entry = entry.strip()
        if not entry:
            continue
        p = Path(entry).expanduser()
        if not p.exists():
            warnings.append(f"{TOOLCHAIN_RO_ENV} 点名路径不存在：{entry}")
            continue
        try:
            src = p.resolve()
        except OSError:  # noqa: swallow（解析失败按字面判定）
            src = p
        reason = _path_reject_reason(src)
        if reason is not None:
            warnings.append(f"{TOOLCHAIN_RO_ENV} 点名{reason}：{entry}")
        elif not _covered_by_system_ro(str(src)):
            mounts.append((p, src))
    return mounts


def _dedupe_covered_mounts(paths: list[tuple[Path, Path]]
                           ) -> list[tuple[Path, Path]]:
    """去重并剔除已被先挂目录覆盖的目标（后挂覆盖先挂，同内容无意义）。"""
    deduped: list[tuple[Path, Path]] = []
    for dst, src in paths:
        covered = False
        for root, _ in deduped:
            if dst == root:
                covered = True
                break
            try:
                covered = dst.is_relative_to(root)
            except ValueError:  # noqa: swallow（跨盘符无法比较时回退分隔符前缀，避免误删后挂挂载）
                prefix = str(root) + os.sep
                covered = str(dst).startswith(prefix)
                if os.altsep:
                    covered = covered or str(dst).startswith(
                        str(root) + os.altsep)
            if covered:
                break
        if not covered:
            deduped.append((dst, src))
    return deduped


def _profile_mount_pairs(validation: dict
                         ) -> tuple[list[tuple[Path, Path]],
                                    list[tuple[Path, Path]]]:
    """把已校验 profile 分成只读绑定和可写缓存绑定。"""
    read_only: list[tuple[Path, Path]] = []
    writable_cache: list[tuple[Path, Path]] = []
    for entry in validation.get("read_only_mounts") or []:
        pair = (Path(entry["dst"]), Path(entry["src"]))
        if pair not in read_only:
            read_only.append(pair)
    for entry in validation.get("scoped_cache_dirs") or []:
        pair = (Path(entry["dst"]), Path(entry["src"]))
        mode = str(entry.get("mode") or "rw").lower()
        target = read_only if mode == "ro" else writable_cache
        if pair not in target:
            target.append(pair)
    return read_only, writable_cache


def driver_profile_mounts(wd: Path, exe: Path | None,
                           warnings: list[str], driver_profile=None
                           ) -> tuple[list[tuple[Path, Path]],
                                      list[tuple[Path, Path]]]:
    """返回校验通过的只读挂载与可写缓存挂载；失败时两项均为空。"""
    from agent_stack.runtime import sandbox_profile as SP
    if driver_profile is None:
        driver_profile = SP.driver_profile_from_env(warnings)
    if driver_profile is None:
        return [], []
    validation = SP.resolve_driver_profile(
        driver_profile, wd=wd, executable=exe)
    warnings.extend(validation.get("warnings") or [])
    if not validation.get("ok"):
        warnings.extend(validation.get("errors") or [])
        return [], []
    return _profile_mount_pairs(validation)


_driver_profile_mounts = driver_profile_mounts


class ToolchainMountList(list):
    """工具链只读挂载列表，并携带 profile 可写缓存挂载。"""

    def __init__(self, mounts: list[tuple[Path, Path]],
                 writable_cache_mounts: list[tuple[Path, Path]]) -> None:
        """初始化只读挂载列表并保存缓存挂载副本。"""
        super().__init__(mounts)
        self.writable_cache_mounts = list(writable_cache_mounts)


def _toolchain_closure(argv: list[str], wd: Path,
                       driver_profile=None, *,
                       writable_cache_mounts: list[tuple[Path, Path]] | None = None
                       ) -> tuple[list[tuple[Path, Path]], list[str]]:
    """strict 路径的工具链闭包 + 降级警告。

    闭包 = argv[0] 的二进制目录闭包（见 `_closure_dirs`）+
    `TOOLCHAIN_RO_ENV` 显式点名的只读路径。解析不了/不存在/点名
    根目录都不放宽可见性：跳过该项并记一条降级警告，由调用方
    进 note 与 obslog 事件——agent 可能因此起不来，但失败是显式
    的，不静默回退全盘只读。
    """
    warnings: list[str] = []
    paths: list[tuple[Path, Path]] = []
    raw0 = str(argv[0]) if argv else ""
    exe, exe_warning = _resolve_toolchain_exe(raw0, wd)
    if exe_warning:
        warnings.append(exe_warning)
    if exe is not None:
        closure = _closure_dirs(exe)
        if not closure and not _covered_by_system_ro(
                str(exe.parent)):
            # 闭包为空且不在系统路径：多半是 agent 直接放在 HOME
            # 本身/敏感根下被硬边界挡下——明示降级，不静默裸奔。
            warnings.append(
                f"agent 工具链目录被沙箱硬边界拒绝，未挂载：{exe.parent}")
        paths += closure
    paths += _toolchain_env_mounts(warnings)
    profile_mounts, cache_mounts = driver_profile_mounts(
        wd, exe, warnings, driver_profile)
    paths += profile_mounts
    if writable_cache_mounts is not None:
        writable_cache_mounts.extend(cache_mounts)
    deduped = _dedupe_covered_mounts(paths)
    return ToolchainMountList(deduped, cache_mounts), warnings


class DriverProbeReport(dict):
    """driver profile 预检的结构化结果，同时保留可读摘要。"""

    def __str__(self) -> str:
        """生成包含挂载数量和缺失路径的可读摘要。"""
        missing = "、".join(self.get("missing_paths") or []) or "无"
        return (
            f"driver profile 预检通过：只读挂载 "
            f"{self.get('read_only_mounts', 0)} 个，可写缓存挂载 "
            f"{self.get('writable_cache_mounts', 0)} 个，缺失路径：{missing}")


def probe_driver_profile(cmd, profile=None, wd=None
                         ) -> tuple[bool, DriverProbeReport | str]:
    """只读核验外部 CLI 可达性与 profile 挂载足迹，不执行 CLI。"""
    try:
        root = Path(wd) if wd is not None else Path.cwd()
        if isinstance(cmd, (list, tuple)):
            raw0 = str(cmd[0]) if cmd else ""
        else:
            raw0 = str(cmd or "")
        exe, warning = _resolve_toolchain_exe(raw0, root)
        if exe is None:
            return False, warning or "未指定可执行文件"
        from agent_stack.runtime import sandbox_profile as SP
        warnings: list[str] = []
        if profile is None:
            profile = SP.driver_profile_from_env(warnings)
        if profile is None:
            validation = {
                "ok": True,
                "warnings": warnings,
                "read_only_mounts": [],
                "scoped_cache_dirs": [],
            }
        else:
            validation = SP.resolve_driver_profile(
                profile, wd=root, executable=exe)
        if not validation.get("ok"):
            return False, "；".join(
                validation.get("errors") or ["driver profile 校验失败"])
        read_only, writable_cache = _profile_mount_pairs(validation)
        missing_paths = []
        for _dst, src in [*read_only, *writable_cache]:
            try:
                exists = src.exists()
            except OSError:  # noqa: swallow（路径状态不可读时按缺失上报，不阻断其余挂载核验）
                exists = False
            if not exists:
                missing_paths.append(str(src))
        report = DriverProbeReport(
            executable=str(exe),
            read_only_mounts=len(read_only),
            writable_cache_mounts=len(writable_cache),
            missing_paths=missing_paths,
            warnings=[*warnings, *(validation.get("warnings") or [])],
        )
        return True, report
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（预检本身异常转为明确失败，不向 setup 抛栈）
        return False, f"driver profile 预检异常：{type(exc).__name__}: {exc}"


def probe_quad_profile(profile: str = "worker", *,
                        driver_profile=None) -> tuple[bool, str]:
    """只读预检：严格 Quad 会话的沙箱后端 + execution profile 是否就绪。

    比 sandbox.probe() 多验证 execution profile 状态库（~/.hermes/profiles/
    <profile>/state.db 存在且非符号链接）——wrap_quad 的准入前提；缺它时真实
    会话第一拍就 fail-closed 被当 infra。只读，不创建任何文件。
    """
    from agent_stack.core import sandbox_policy as SPOLICY
    enabled, required, why = SPOLICY.decision()
    if not enabled and not required:
        return True, why
    SB = _sandbox_module()
    try:
        SB.require_quad_sandbox()
    except SB.SandboxUnavailable as exc:
        return False, str(exc)
    try:
        _home_dir, pdir, _db = SB._quad_validate_profile(profile)
    except SB.SandboxUnavailable as exc:
        return False, str(exc)
    from agent_stack.runtime import sandbox_profile as SP
    profile_warnings: list[str] = []
    if driver_profile is None:
        driver_profile = SP.driver_profile_from_env(profile_warnings)
    profile_note = ""
    if driver_profile is not None:
        validation = SP.resolve_driver_profile(driver_profile, wd=None)
        if not validation.get("ok"):
            return False, "driver sandbox profile 校验失败：" + "；".join(
                validation.get("errors") or [])
        profile_note = (
            f"；driver 足迹 ro={len(validation.get('read_only_mounts') or [])}"
            f" cache={len(validation.get('scoped_cache_dirs') or [])}")
    return True, (
        f"{SB.backend_name()} 可用；profile={pdir.name}，state.db 就绪"
        f"{profile_note}")


