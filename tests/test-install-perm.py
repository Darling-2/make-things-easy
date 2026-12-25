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


def _mounts(argv: list[str], path: str) -> list[str]:
    """这个路径在 argv 里被以什么方式挂载（ro-bind / bind / 没有）。"""
    out = []
    for i, a in enumerate(argv):
        if a in ("--bind", "--ro-bind", "--ro-bind-try") and i + 1 < len(argv):
            if argv[i + 1] == path:
                out.append(a)
    return out


check("实现者那条路：pydeps 可写（--bind）",
      "--bind" in _mounts(_argv_rw, _pyd), str(_mounts(_argv_rw, _pyd)))
check("验证命令那条路：pydeps 只读（--ro-bind-try，没有 --bind）",
      _mounts(_argv_ro, _pyd) == ["--ro-bind-try"],
      str(_mounts(_argv_ro, _pyd)))
check("旧共享 pydeps 根目录不再挂入（跨 topic 投毒通道关闭）",
      _mounts(_argv_rw, _shared_pyd) == []
      and _mounts(_argv_ro, _shared_pyd) == [])
check("PIP_TARGET/AGENT_STACK_PYDEPS 指向隔离 pydeps（装完就能 import）",
      _pyd in _argv_rw and "AGENT_STACK_PYDEPS" in _argv_rw)
check("关掉 pip 缓存（否则会去写只读的 ~/.cache 而报错）",
      "PIP_NO_CACHE_DIR" in _argv_rw)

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
try:
    _a = L.sandboxed_cmd("life", "p", "m", _att)
    # life overlay 已切隔离 pydeps：旧共享根不挂入，挂的是按
    # workdir 派生的专属目录，PIP_TARGET 指向它。
    _iso = str(SB.pydeps_dir(_att / "artifact"))
    check("隔离 pydeps 以 --bind（可写）挂进实现者沙箱",
          "--bind" in _mounts(_a, _iso), str(_mounts(_a, _iso)))
    check("旧共享 pydeps 根不挂入实现者沙箱（投毒面关闭）",
          _mounts(_a, _shared_pyd) == [], str(_mounts(_a, _shared_pyd)))
    check("PIP_TARGET 指向隔离 pydeps",
          "PIP_TARGET" in _a and _iso in _a)
    check("PYTHONPATH 已配（bootstrap 在前，pydeps 不遮蔽 stdlib）",
          "PYTHONPATH" in _a)
    check("放开了 PEP 668（externally-managed 会拒绝一切安装，哪怕设了 target）",
          "PIP_BREAK_SYSTEM_PACKAGES" in _a,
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
