#!/usr/bin/env python3
"""装包权限：**能装，但装不坏机器**。

用户 2026-11-02 明确要求"自主下载 pip / apt 安装的权限"。原来两道门都关着：

  · pip —— 沙箱 `--ro-bind / /` 让 `~` 只读，pip 连 target 都建不出来；
    提示词还写着"不要尝试 apt/pip 安装"。
  · apt —— 白名单只认 8 个预批准包，缺个库就只能判 manual 交给人。
    这不是安全，是把人变成了包管理器。

放开的方式不是"把闸拆了"，是换成**边界清楚、可逆**的两条路：
  · pip → `~/life/pydeps`（不需要 root，rm -rf 就退回去，不污染系统 python）
  · apt → `priv-exec apt-install`（唯一特权入口，包名形状 + 危险包 denylist
           + 动手前先记回滚命令）

这个测试**只走拒绝路径**，绝不真的装包：所有断言都要求 rc≠0 或在 dry-run 阶段
就被挡下。真装真卸的验证在实现时手工做过（tree / python3-pip）。
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

STACK = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(STACK / "src"))
sys.path.insert(0, str(STACK / "scripts"))

import sandbox as SB  # noqa: E402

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
        print(f"  ✗ {name}" + (f"\n      {detail}" if detail else ""))


print("\n[1] pip：沙箱里给一个专用可写目录")
_argv_rw, _ = SB.wrap("true", STACK, writable_wd=True)
_argv_ro, _ = SB.wrap("true", STACK, writable_wd=False)
# pydeps 已按 topic/workspace 隔离（防跨 topic 投毒遮蔽 stdlib）：
# 旧共享 ~/life/pydeps 本身不再挂入，挂的是本 workspace 专属子目录。
_pyd = str(SB.pydeps_dir(STACK))
_shared_pyd = str(Path.home() / "life" / "pydeps")

# 后端形态：Linux bwrap 用独立 token（--bind/--setenv），macOS Seatbelt 用
# 合并的 `K=V` env token + `-p <profile>` 文件规则；Windows AppContainer
# 的 spec 由 S2 后端另行断言。下面的 helper 同时解析两种 argv 形态。
_BACKEND = SB.backend_name()


def _mounts(argv: list[str], path: str) -> list[str]:
    """这个路径在 argv 里被以什么方式挂载（ro-bind / bind / 没有）。"""
    out = []
    for i, a in enumerate(argv):
        if a in ("--bind", "--ro-bind", "--ro-bind-try") and i + 1 < len(argv):
            if argv[i + 1] == path:
                out.append(a)
    return out


def _env_of(argv: list[str]) -> dict[str, str]:
    """解析沙箱 argv 的环境变量：bwrap 的 ``--setenv K V`` 与
    ``/usr/bin/env -i K=V`` 合并 token 都覆盖。"""
    env: dict[str, str] = {}
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == "--setenv" and i + 2 < len(argv):
            env[argv[i + 1]] = argv[i + 2]
            i += 3
            continue
        if isinstance(a, str) and "=" in a and not a.startswith(("-", "/")):
            k, v = a.split("=", 1)
            if k:
                env[k] = v
        i += 1
    return env


def _profile_of(argv: list[str]) -> str:
    """取 Seatbelt ``-p`` 后的 profile 文本（bwrap 无此参数）。"""
    for i, a in enumerate(argv):
        if a == "-p" and i + 1 < len(argv):
            return argv[i + 1]
    return ""


_RULE_RE = re.compile(
    r"^\((allow|deny)\s+([A-Za-z0-9_*\-]+)\s+"
    r"\((literal|subpath)\s+\"((?:\\.|[^\"\\])*)\"\)\)$")


def _unesc_path(s: str) -> str:
    return s.replace('\\"', '"').replace("\\\\", "\\")


def _file_rules(profile: str) -> list[tuple[str, str, str, str]]:
    out = []
    for line in profile.splitlines():
        m = _RULE_RE.match(line.strip())
        if m:
            effect, op, kind, path = m.groups()
            out.append((effect, op, kind, _unesc_path(path)))
    return out


def _write_verdict(profile: str, path: str):
    """按 SBPL 文本顺序返回精确匹配 path 的最后一条写规则（allow/deny）。

    Seatbelt 同操作后匹配生效；pydeps 可写时阶段 2 发 allow，只读时阶段 1
    发 deny-write，二者互斥。无写规则返回 None。
    """
    verdict = None
    for effect, op, _kind, p in _file_rules(profile):
        if p == path and op.startswith("file-write"):
            verdict = "allow" if effect == "allow" else "deny"
    return verdict


def _data_read_allowed(profile: str, path: str) -> bool:
    """精确 path 是否有数据级读 allow（file-read* / file-read-data）。

    仅 ``file-read-metadata``（祖先遍历用）不算"可读内容"。
    """
    last = None
    for effect, op, _kind, p in _file_rules(profile):
        if p == path and op.startswith("file-read") and op != "file-read-metadata":
            last = effect
    return last == "allow"


def _data_rule_on(profile: str, path: str) -> bool:
    """精确 path 是否存在数据级读/写 allow（metadata-only 遍历不算暴露）。"""
    for effect, op, _kind, p in _file_rules(profile):
        if p != path or effect != "allow":
            continue
        if op.startswith("file-write") or (
                op.startswith("file-read") and op != "file-read-metadata"):
            return True
    return False


_env_rw = _env_of(_argv_rw)
_env_ro = _env_of(_argv_ro)

if _BACKEND == "bwrap":
    # Linux 精确挂载形态（bwrap 真实 argv 构造，不弱化）。
    check("实现者那条路：pydeps 可写（--bind）",
          "--bind" in _mounts(_argv_rw, _pyd), str(_mounts(_argv_rw, _pyd)))
    check("验证命令那条路：pydeps 只读（--ro-bind-try，没有 --bind）",
          _mounts(_argv_ro, _pyd) == ["--ro-bind-try"],
          str(_mounts(_argv_ro, _pyd)))
    check("旧共享 pydeps 根目录不再挂入（跨 topic 投毒通道关闭）",
          _mounts(_argv_rw, _shared_pyd) == []
          and _mounts(_argv_ro, _shared_pyd) == [])
elif _BACKEND == "seatbelt":
    # macOS Seatbelt：pydeps 是 profile 里的可写/只读子树，不是 bind 挂载。
    _prof_rw = _profile_of(_argv_rw)
    _prof_ro = _profile_of(_argv_ro)
    check("实现者那条路：pydeps 可写（Seatbelt file-write allow）",
          _write_verdict(_prof_rw, _pyd) == "allow",
          f"verdict={_write_verdict(_prof_rw, _pyd)}")
    check("验证命令那条路：pydeps 只读（Seatbelt deny-write 且可读）",
          _write_verdict(_prof_ro, _pyd) == "deny"
          and _data_read_allowed(_prof_ro, _pyd),
          f"write={_write_verdict(_prof_ro, _pyd)} "
          f"read={_data_read_allowed(_prof_ro, _pyd)}")
    check("旧共享 pydeps 根目录不暴露数据（仅祖先 metadata 遍历，不读不写）",
          not _data_rule_on(_prof_rw, _shared_pyd)
          and not _data_rule_on(_prof_ro, _shared_pyd),
          f"shared={_shared_pyd}")
else:
    # Windows AppContainer 的目录授权/spec 由 S2 后端与专属测试覆盖；
    # 这里不伪造 bwrap/Seatbelt 断言。
    print(f"  （跳过挂载形态断言：后端 {_BACKEND} 的目录授权由 Windows 专属测试覆盖）")

# 环境变量在 bwrap（--setenv）与 Seatbelt（K=V）下都应可解析。
if _BACKEND in ("bwrap", "seatbelt"):
    check("PIP_TARGET/AGENT_STACK_PYDEPS 指向隔离 pydeps（装完就能 import）",
          _env_rw.get("PIP_TARGET") == _pyd
          and _env_rw.get("AGENT_STACK_PYDEPS") == _pyd,
          f"PIP_TARGET={_env_rw.get('PIP_TARGET')!r} "
          f"AGENT_STACK_PYDEPS={_env_rw.get('AGENT_STACK_PYDEPS')!r}")
    check("关掉 pip 缓存（否则会去写只读的 ~/.cache 而报错）",
          "PIP_NO_CACHE_DIR" in _env_rw, str(_env_rw.get("PIP_NO_CACHE_DIR")))

print("\n[2] apt：包名形状校验在动作白名单这一层")
def _dry(cmd: str) -> dict:
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False,
                                     encoding="utf-8") as f:
        json.dump({"commands": [cmd],
                   "verify_commands": ["/usr/local/bin/priv-exec apt-list"]}, f)
        p = f.name
    try:
        r = subprocess.run([sys.executable, str(STACK / "scripts" / "action-exec.py"),
                            "--dry-run", p], capture_output=True, text=True, timeout=60)
        return json.loads((r.stdout or "{}").strip().splitlines()[-1])
    finally:
        Path(p).unlink(missing_ok=True)


_ok = _dry("/usr/local/bin/priv-exec apt-install tree")
check("合法包名 → 白名单通过", _ok.get("ok") is True, str(_ok)[:160])
_bad1 = _dry("/usr/local/bin/priv-exec apt-install foo;rm -rf /")
check("带 shell 元字符 → 拒绝", _bad1.get("ok") is False, str(_bad1)[:160])
_bad2 = _dry("/usr/local/bin/priv-exec apt-install -o APT::Foo=1")
check("以 - 开头（会被 apt 当成选项）→ 拒绝", _bad2.get("ok") is False,
      str(_bad2)[:160])
_bad3 = _dry("/usr/local/bin/priv-exec apt-install Foo_Bar")
check("大写/下划线（不是合法 Debian 包名）→ 拒绝", _bad3.get("ok") is False,
      str(_bad3)[:160])

print("\n[3] apt：危险包在 priv-exec 这一层被拦（真跑，只走拒绝路径）")
_priv = Path("/usr/local/bin/priv-exec")
_can_sudo = False
if _priv.is_file() and shutil.which("sudo"):
    try:
        _can_sudo = subprocess.run(["sudo", "-n", "true"], capture_output=True,
                                   text=True, timeout=15).returncode == 0
    except Exception:  # noqa: BLE001（无 sudo / 超时 = 未部署环境，跳过真机集成项）
        _can_sudo = False
if _priv.is_file() and _can_sudo:
    _DANGER = ["linux-image-6.1.0", "systemd", "libc6", "sudo", "openssh-server",
               "docker-ce", "grub2-common", "init"]
    for _p in _DANGER:
        r = subprocess.run(["sudo", "-n", "/usr/local/bin/priv-exec", "apt-install", _p],
                           capture_output=True, text=True, timeout=30)
        _why = ((r.stdout or "") + (r.stderr or "")).strip().splitlines()
        check(f"拒绝 {_p}", r.returncode == 3 and "拒绝" in (_why[0] if _why else ""),
              f"rc={r.returncode} {_why[:1]}")

    r2 = subprocess.run(["sudo", "-n", "/usr/local/bin/priv-exec", "apt-install",
                         "foo;rm -rf /"], capture_output=True, text=True, timeout=30)
    check("非法包名在 priv-exec 里也拦（两层都拦，不是只有一层）",
          r2.returncode == 3, f"rc={r2.returncode}")

    print("\n[4] 回滚记录：动手之前就要写下来")
    r3 = subprocess.run(["sudo", "-n", "/usr/local/bin/priv-exec", "apt-list"],
                        capture_output=True, text=True, timeout=30)
    check("apt-list 可读（只读动作不需要额外权限）", r3.returncode == 0,
          f"rc={r3.returncode}")
    check("回滚日志文件存在（装过东西就一定有记录）",
          (Path.home() / "life" / "apt-rollback.log").exists(),
          "没有 ~/life/apt-rollback.log")
else:
    print("  （跳过：未安装 /usr/local/bin/priv-exec 或当前环境无免密 sudo——"
          "部署机/真机集成项）")

print("\n[5] 提示词里不能再写着「不要装包」")
_life = (STACK / "scripts" / "life.py").read_text(encoding="utf-8")
check("实现者提示词不再禁止 pip", "不要尝试 apt/pip 安装" not in _life)
check("实现者提示词说明了 pip 落到 pydeps", "pydeps" in _life)
check("提案提示词把 apt-install 列为可用动作", "apt-install" in _life)

print("\n[6] 实现者那条沙箱路径也要有 pydeps（它不走 sandbox.wrap）")
# 用户 2026-11-02 追问"为什么 pip 还没有权限"——因为 `sandbox.wrap` 加了，
# 但实现者用的是 `life.sandboxed_cmd()` 里另写的一份 bwrap 参数，那份没有。
import life as L  # noqa: E402

_att = Path(tempfile.mkdtemp(prefix="att-"))
(_att / "artifact").mkdir()
try:
    _a = L.sandboxed_cmd("life", "p", "m", _att)
    # life overlay 已切隔离 pydeps：旧共享根不挂入，挂的是按
    # workdir 派生的专属目录，PIP_TARGET 指向它。
    _iso = str(SB.pydeps_dir(_att / "artifact"))
    _a_env = _env_of(_a)
    if _BACKEND == "bwrap":
        check("隔离 pydeps 以 --bind（可写）挂进实现者沙箱",
              "--bind" in _mounts(_a, _iso), str(_mounts(_a, _iso)))
        check("旧共享 pydeps 根不挂入实现者沙箱（投毒面关闭）",
              _mounts(_a, _shared_pyd) == [], str(_mounts(_a, _shared_pyd)))
    elif _BACKEND == "seatbelt":
        _a_prof = _profile_of(_a)
        check("隔离 pydeps 在 Seatbelt 中可写（file-write allow）",
              _write_verdict(_a_prof, _iso) == "allow",
              f"verdict={_write_verdict(_a_prof, _iso)}")
        check("旧共享 pydeps 根不暴露数据（仅 metadata 遍历，投毒面关闭）",
              not _data_rule_on(_a_prof, _shared_pyd),
              f"shared={_shared_pyd}")
    else:
        print(f"  （跳过实现者挂载形态断言：后端 {_BACKEND} 由 Windows 专属测试覆盖）")
    if _BACKEND in ("bwrap", "seatbelt"):
        check("PIP_TARGET 指向隔离 pydeps",
              _a_env.get("PIP_TARGET") == _iso,
              f"PIP_TARGET={_a_env.get('PIP_TARGET')!r} iso={_iso!r}")
        check("PYTHONPATH 已配（bootstrap 在前，pydeps 不遮蔽 stdlib）",
              "PYTHONPATH" in _a_env and ".bootstrap" in _a_env["PYTHONPATH"],
              _a_env.get("PYTHONPATH", ""))
        check("放开了 PEP 668（externally-managed 会拒绝一切安装，哪怕设了 target）",
              _a_env.get("PIP_BREAK_SYSTEM_PACKAGES") == "1",
              "Debian 的 pip 会因为 externally-managed-environment 直接拒绝")
finally:
    import shutil
    shutil.rmtree(_att, ignore_errors=True)

print("\n[7] apt 走「申请文件」：沙箱里 sudo 装不了，外层代劳")
_req = Path(tempfile.mkdtemp(prefix="aptreq-"))
try:
    (_req / "apt-request.txt").write_text(
        "# 注释行\ntree\n\n  jq  \ntree\nbad name!\n-linux\n", encoding="utf-8")
    _got = L.read_apt_request(_req)
    check("读得出包名、去重、跳过注释和空行", _got == ["tree", "jq"], str(_got))
    check("非法包名被丢掉", "bad name!" not in _got and "-linux" not in _got, str(_got))
    (_req / "apt-request.txt").write_text("\n".join(f"pkg{i}" for i in range(30)),
                                         encoding="utf-8")
    check("最多 12 个（防跑飞）", len(L.read_apt_request(_req)) == 12)
    (_req / "apt-request.txt").unlink()
    check("没有请求文件 → 空列表，不崩", L.read_apt_request(_req) == [])
finally:
    import shutil
    shutil.rmtree(_req, ignore_errors=True)

# 危险包：走真实的 priv-exec，只走拒绝路径（不会真的装）
check("apt_install 对危险包返回空（denylist 生效）",
      L.apt_install(["systemd"]) == [], "systemd 不该被装上")

print("\n[8] 给实现者的任务书能拼出来（这一条是补一个真踩过的坑）")
# 2026-11-02 14:55：我在提示词里加了 `{attempt_dir}/apt-request.txt`，而
# `attempt_dir` 在 60 行之后才赋值 → `UnboundLocalError`，连撞三次三振。
# `py_compile` 和静态检查都看不见——它只在"真起会话"时求值。
# 所以把提示词抽成 `implement_prompt()`，让它能被直接调用。
_p = L.implement_prompt(
    {"action": "写个测试", "acceptance": ["python3 tests/x.py"],
     "targets": [{"dest": "tests/test-gen-x.py", "artifact": "tests/test-gen-x.py"}]},
    "20260101-000000")
check("拼得出来、不抛异常", isinstance(_p, str) and len(_p) > 200, str(len(_p)))
check("写了工作目录", "当前工作目录" in _p)
check("说了 pip 落在 pydeps", "pydeps" in _p)
check("说了 apt 走请求文件（带绝对路径）",
      "apt-request.txt" in _p and "20260101-000000" in _p)
check("写了路径对照表", "tests/test-gen-x.py" in _p)

print("\n[9] 用户级服务：从枚举改成模式（否则真阻塞永远修不掉）")
# 实测 2026-11-02：唯一那条**真的**需要人的待办是「2 个单元处于 failed 状态」，
# 而失败的是 `xdg-desktop-portal*` —— 重启它**不需要 root**（systemctl --user），
# 只是名字不在枚举里，于是被判成"需要 sudo 级权限"。枚举和现实一定会漂移。
def _act(cmd: str) -> bool:
    import importlib.util as _iu
    spec = _iu.spec_from_file_location("ae", STACK / "scripts" / "action-exec.py")
    _ae = _iu.module_from_spec(spec)
    spec.loader.exec_module(_ae)
    _rules = json.loads((STACK / "config" / "actions.json").read_text(encoding="utf-8"))["actions"]
    return _ae.validate(cmd, _rules)[0]


for _c, _want in (
        ("systemctl --user restart xdg-desktop-portal", True),
        ("systemctl --user restart xdg-desktop-portal-gtk.service", True),
        ("systemctl --user restart hermes-gateway", True),
        ("systemctl --user restart agent-dashboard", True),
        # 排除自己：重启 agent-conductor 等于把这一轮掐了，会变成自毁循环
        ("systemctl --user restart agent-conductor", False),
        # 会话底座：重启它们会掀掉整个会话
        ("systemctl --user restart dbus", False),
        ("systemctl --user restart systemd", False),
        ("systemctl --user restart evil; rm -rf /", False),
):
    check(f"{'放行' if _want else '拒绝'}：{_c[:44]}", _act(_c) is _want)

print("\n" + "=" * 50)
print(f"通过 {P} / 失败 {F}")
if F:
    print("失败项：" + ", ".join(FAILED))
    sys.exit(1)
print("全部通过")
