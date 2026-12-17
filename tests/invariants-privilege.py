#!/usr/bin/env python3
"""权限边界不变量（P1–P6）。

为什么要单独一组
----------------
2026-10-30 深查发现第 9 步**根本没成立**，两条提权路都绕开 bwrap：

  1. /etc/sudoers.d/<user>-nopasswd 里是 `<user> ALL=(ALL) NOPASSWD: ALL`
     → `sudo -n id` 直接 uid=0（Oct 18 遗留，比 priv-exec 还早）
  2. 运行用户在 docker 组 → socket 等价 root，而 no_new_privs 拦的是提权，
     不是"用别人的特权 socket"

更糟的是 pipeline.verify() 用 `shell=True` 执行**规划者模型**给的
verify_commands。实测一条 `sudo -n id > /tmp/pwn.txt` 就把 root 拿到手
——完整链路是"模型 → 任意 shell → root"。

修完之后，这些属性必须被锁住，否则下次谁顺手改回去都不会有人发现。
本文件只做**确定性断言**，不调模型、不改系统、不需要 root。
"""
from __future__ import annotations

import ast
import re
import sys
from pathlib import Path

STACK = Path(__file__).resolve().parent.parent  # 本测试所在的仓库根（worktree 也适用）
sys.path.insert(0, str(STACK / "scripts"))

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


# ── P1 词表拦截 ────────────────────────────────────────────────
import sandbox as SBX  # noqa: E402

MUST_REFUSE = [
    "sudo -n id",
    "/usr/bin/sudo -n id",
    "echo user | sudo -S id",
    "$(which sudo) -n id",
    "docker ps",
    "/usr/bin/docker run -v /:/host alpine",
    "systemctl restart hermes-gateway",
    "mount --bind / /mnt",
    "nsenter -t 1 -m",
]
MUST_ALLOW = [
    "cat urgent.txt | grep -qx urgent",
    "test -f notes.md",
    "python3 -m py_compile a.py",
    "grep -c TODO src/x.py",
]

for c in MUST_REFUSE:
    check(f"P1 拦截：{c[:38]}", SBX.refuse_reason(c) is not None)
for c in MUST_ALLOW:
    check(f"P1 放行：{c[:38]}", SBX.refuse_reason(c) is None)


# ── P2 沙箱 argv 结构 ──────────────────────────────────────────
argv, _note = SBX.wrap("echo hi", STACK, writable_wd=False)
if SBX.BWRAP:
    check("P2 bwrap 生效时 argv 以 bwrap 开头", Path(argv[0]).name == "bwrap")
    check("P2 根目录只读绑定", "--ro-bind" in argv and "/" in argv)
    check("P2 有 no_new_privs（bwrap 恒设）",
          "--unshare-pid" in argv and "--die-with-parent" in argv)
    check("P2 只读模式下不 bind 工作目录", "--bind" not in argv)
else:
    check("P2 未装 bwrap 时明确降级（不静默）", "未隔离" in _note)


# ── P3 pipeline.verify 与 life.run_checks 都经过沙箱 ───────────
# v3 起 `verify()` 的实现在 `src/agent_stack/flow/workspace.py`，
# `scripts/pipeline.py` 只剩一行转发。**不变量不变**（模型命令必须进沙箱），
# 但检查点必须跟着代码走——继续 grep pipeline.py 会得到"通过"，
# 而那个"通过"什么也没证明。
src_pipe = (STACK / "scripts" / "pipeline.py").read_text(encoding="utf-8")
src_life = (STACK / "scripts" / "life.py").read_text(encoding="utf-8")
_ws_path = STACK / "src" / "agent_stack" / "flow" / "workspace.py"
src_ws = _ws_path.read_text(encoding="utf-8") if _ws_path.exists() else ""
check("P3 verify 实现文件存在", bool(src_ws), str(_ws_path))
check("P3 verify 用 SANDBOX.wrap", "SANDBOX.wrap(" in src_ws)
check("P3 verify 先过 refuse_reason", "SANDBOX.refuse_reason(" in src_ws)
check("P3 pipeline 确实转发了 verify（不是自己另写一份）",
      "_WS.verify(" in src_pipe)
check("P3 life.run_checks 用 SANDBOX.wrap", "SANDBOX.wrap(" in src_life)
check("P3 life.run_checks 先过 refuse_reason", "SANDBOX.refuse_reason(" in src_life)


def shell_true_calls(path: Path, func: str) -> list[int]:
    """某个函数体里所有 `shell=True` 的调用行号。

    用 AST 而不是文本匹配：第一版用 `"subprocess.run(c, shell=True" in src`
    检查，结果被我**自己写在 docstring 里的反例**判成失败——
    注释里提一句旧写法，检查就红了。文本匹配分不清"代码"和"说到代码"。
    """
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except SyntaxError:
        return [-1]
    hits: list[int] = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == func:
            for sub in ast.walk(node):
                if isinstance(sub, ast.Call):
                    for kw in sub.keywords or []:
                        if kw.arg == "shell" and isinstance(kw.value, ast.Constant) \
                                and kw.value.value is True:
                            hits.append(sub.lineno)
    return hits


h1 = shell_true_calls(STACK / "scripts" / "pipeline.py", "verify")
h2 = shell_true_calls(STACK / "scripts" / "life.py", "run_checks")
check("P3 verify 里没有 shell=True 直跑模型命令", h1 == [], f"行 {h1}")
check("P3 run_checks 里没有 shell=True 直跑模型命令", h2 == [], f"行 {h2}")


# ── P4 没有绕过 priv 的 docker 直连 ────────────────────────────
# 注意：`PRIV.docker(["docker", "stats"])` 里的列表字面量是**合法**的——
# 它是翻译层的输入，不是直连。所以要区分"作为参数传给翻译层"和"直接执行"。
offenders = []
for f in sorted((STACK / "scripts").glob("*.py")):
    if f.name == "priv.py":
        continue
    try:
        tree = ast.parse(f.read_text(encoding="utf-8"))
    except SyntaxError:
        continue
    parents: dict[int, ast.AST] = {}
    for node in ast.walk(tree):
        for child in ast.iter_child_nodes(node):
            parents[id(child)] = node
    for node in ast.walk(tree):
        if not (isinstance(node, ast.List) and node.elts
                and isinstance(node.elts[0], ast.Constant)
                and node.elts[0].value == "docker"):
            continue
        par = parents.get(id(node))
        # 父节点是 PRIV.docker(...) / priv.docker(...) 这种翻译调用 → 放行
        if isinstance(par, ast.Call):
            fn = par.func
            if isinstance(fn, ast.Attribute) and fn.attr == "docker":
                continue
        offenders.append(f"{f.name}:{node.lineno}")
check("P4 scripts/ 里没有直连 docker 的调用", not offenders,
      "发现：" + ", ".join(offenders[:5]))


# ── P5 priv 翻译层拒绝未覆盖写法 ───────────────────────────────
import priv as PRV  # noqa: E402

for bad in (["docker", "run", "alpine"], ["docker", "exec", "x"],
            ["docker", "update", "--cpus", "1", "x"],
            ["docker", "restart", "a", "b"]):
    try:
        PRV.docker(bad)
        check(f"P5 拒绝未覆盖写法：{bad[:2]}", False)
    except PRV.Unsupported:
        check(f"P5 拒绝未覆盖写法：{bad[1]}", True)

check("P5 翻译 stats 走 priv-exec",
      PRV.docker(["docker", "stats"])[-1] == "docker-stats")
check("P5 翻译 inspect 带容器名",
      PRV.docker(["docker", "inspect", "freellmapi"])[-1] == "freellmapi")


# ── P6 sudoers 里没有 NOPASSWD: ALL ────────────────────────────
# 只读检查，不需要 root：`sudo -n -l` 对自己列白名单无需认证。
import subprocess  # noqa: E402

try:
    r = subprocess.run(["sudo", "-n", "-l"], capture_output=True, text=True,
                       timeout=10)
    listing = (r.stdout or "") + (r.stderr or "")
except Exception as exc:  # noqa: BLE001
    listing = ""
    print(f"      （跳过 P6：{type(exc).__name__}）")

if listing.strip() and Path("/usr/local/bin/priv-exec").exists():
    check("P6 没有 NOPASSWD: ALL", "NOPASSWD: ALL" not in listing)
    check("P6 priv-exec 在免密白名单里", "priv-exec" in listing)
elif listing.strip():
    print("  – 跳过 P6：本机未安装 /usr/local/bin/priv-exec（非部署环境/CI）")



# ── P7 消息类型口径一致 ────────────────────────────────────────
# 2026-10-30 实测：两条 `response` 回执躺在 queue/human/ 里，p0_pending
# 把**所有**队列文件都算成"P0 在排队"→ 调度器永久不开工，打印的理由还是
# "1 条 P0 排队：user-demo/resp-179"（看着像真有人在等）。
# 而 health.py 另有一份 {request,broadcast,task}，数不到真实的
# task_assignment → 积压恒为 0。同一个判断，三份实现，全不一致。
import ast as _ast  # noqa: E402

import msgtypes as MT  # noqa: E402

src_bridge = (STACK / "scripts" / "agent-bridge.py").read_text(encoding="utf-8")
src_sched = (STACK / "scripts" / "scheduler.py").read_text(encoding="utf-8")
src_health = (STACK / "scripts" / "health.py").read_text(encoding="utf-8")

_m = re.search(r"TRIGGERING\s*=\s*(\{[^}]*\})", src_bridge)
bridge_set = set()
if _m:
    try:
        bridge_set = set(_ast.literal_eval(_m.group(1)))
    except (ValueError, SyntaxError):
        bridge_set = set()

check("P7 bridge 的 TRIGGERING 与 msgtypes 一致",
      bridge_set == set(MT.TRIGGERING),
      f"bridge={sorted(bridge_set)} msgtypes={sorted(MT.TRIGGERING)}")
check("P7 task_assignment 在触发集里", "task_assignment" in MT.TRIGGERING)
check("P7 response 不在触发集里", "response" not in MT.TRIGGERING)
check("P7 health 不再自定义口径",
      'TRIGGERING = {"request", "broadcast", "task"}' not in src_health)
check("P7 scheduler.p0_pending 按类型过滤",
      "MSGTYPES.TRIGGERING" in src_sched)



# ── P8 安全边界文件必须在冻结区 ────────────────────────────────
# 冻结区的意思是"自主循环不能自动落地对它的修改"。这三份是边界本身：
#   sandbox.py      模型命令的执行边界
#   priv.py         唯一特权通路
#   bin/agent-stack 自检报告（doctor）
# 不在冻结区，循环就能"顺手优化"掉边界，或者让 doctor 说假话。
import json as _json  # noqa: E402

_fz = _json.loads((STACK / "config" / "frozen.json").read_text(encoding="utf-8"))
_frozen = set(_fz.get("frozen") or [])
for _rel in ("scripts/sandbox.py", "scripts/priv.py", "bin/agent-stack"):
    check(f"P8 {_rel} 在冻结区", _rel in _frozen)



# ── P9 所有"执行模型命令"的位置都进沙箱 ────────────────────────
# 2026-10-30 的教训：先修了 pipeline.verify，漏了 agent-bridge 的预验证
# 和 handoff 的包校验——同一个模式，两处漏网。**边界只挡住一半的路等于没挡**。
# 所以这里不逐个函数断言，而是按"文件里不许有裸 shell"来扫。
MODEL_CMD_FILES = ["pipeline.py", "life.py", "agent-bridge.py", "handoff.py"]
for _name in MODEL_CMD_FILES:
    _p = STACK / "scripts" / _name
    _src = _p.read_text(encoding="utf-8")
    try:
        _tree = ast.parse(_src)
    except SyntaxError:
        check(f"P9 {_name} 可解析", False)
        continue
    _hits = []
    for _n in ast.walk(_tree):
        if isinstance(_n, ast.Call):
            for _kw in _n.keywords or []:
                if (_kw.arg == "shell" and isinstance(_kw.value, ast.Constant)
                        and _kw.value.value is True):
                    _hits.append(_n.lineno)
    check(f"P9 {_name} 无 shell=True（模型命令不走裸 shell）", not _hits, f"行 {_hits}")

# `pipeline.py` 的 verify 已搬到 `flow/workspace.py`，所以"走沙箱"这条
# 在那边断言（见 P3）。这里断言的是**它没有绕过转发自己跑命令**：
# 如果哪天有人在 pipeline 里重新写一段 `PEXEC.run(argv...)` 跑
# verify_commands，这条会红——那是把沙箱绕开的经典方式。
check("P9 pipeline.py 转发 verify 而不是自己跑",
      "_WS.verify(" in src_pipe)
check("P9 pipeline.py 里没有残留的 verify 执行体",
      "SANDBOX.wrap(c, wd)" not in src_pipe)

_bridge_tree = ast.parse(src_bridge)
_checked = set()
for _fn in _bridge_tree.body:
    if isinstance(_fn, ast.FunctionDef) and _fn.name in ("run_agent", "_pass", "_pass_topics", "_run_verifies"):
        _checked.add(_fn.name)
        _forbidden = [n for n in ast.walk(_fn) if isinstance(n, ast.Call)
                      and ((isinstance(n.func, ast.Attribute) and n.func.attr in
                            {"Popen", "run", "call", "check_call", "check_output"})
                           or (isinstance(n.func, ast.Name) and n.func.id == "_run_verifies"))]
        check(f"P9 bridge.{_fn.name} 没有执行或验收通道", not _forbidden)

check("P9 bridge 无执行入口检查覆盖完整", _checked == {"run_agent", "_pass", "_pass_topics", "_run_verifies"})

for _name in ("life.py", "handoff.py"):
    _src = (STACK / "scripts" / _name).read_text(encoding="utf-8")
    check(f"P9 {_name} 走 SANDBOX.wrap", "SANDBOX.wrap(" in _src)
    check(f"P9 {_name} 先过 refuse_reason", "SANDBOX.refuse_reason(" in _src)


print("\n" + "=" * 50)
print(f"最终：通过 {P} / 失败 {F}")
sys.exit(1 if F else 0)
