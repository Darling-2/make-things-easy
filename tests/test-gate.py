#!/usr/bin/env python3
"""落地闸门（U5）：只看目标文件，不看整仓。

原来 `integrate()` 用 `git status --porcelain` 判整仓。后果：
  · 并行会话留下 10 个未提交文件 → 自主循环再也落不了地；
  · `scripts/conductor.py` 的 blob 和索引完全一致（纯 stat 变化）也报 M，
    于是一个**内容没变**的文件能把落地路径无限期堵死。

现在改成逐目标 `git diff HEAD --quiet -- <path>`：比内容不比 mtime，
未跟踪的新文件放行（新建是允许的），只拒绝「这次要写的文件本身有未提交
改动」——那才会覆盖别人的工作。
"""
from __future__ import annotations

import ast
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

STACK = Path(__file__).resolve().parent.parent  # 本测试所在的仓库根（worktree 也适用）
sys.path.insert(0, str(STACK / "scripts"))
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
        print(f"  ✗ {name}" + (f"\n      {detail}" if detail else ""))


import life as L  # noqa: E402


def _file_exists_cmd(path: str) -> str:
    """跨平台等价 ``test -f path``：用当前解释器断言常规文件存在。

    Windows cmd.exe 没有 ``test``；这里只做存在性断言（不要求非空，等价 -f），
    且命令内含真实 ``assert``，不会被恒真分类器剔掉。
    """
    return (f'"{sys.executable}" -c "from pathlib import Path; '
            f'assert Path({path!r}).is_file()"')


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(repo), *args],
                          capture_output=True, text=True)


print("\n[A] 目标文件判定（真实 git 仓库，不是模拟）")
with tempfile.TemporaryDirectory() as td:
    repo = Path(td)
    _git(repo, "init", "-q")
    (repo / "docs").mkdir()
    (repo / "docs" / "clean.md").write_text("原文\n", encoding="utf-8")
    (repo / "docs" / "edited.md").write_text("原文\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")

    L.STACK = repo

    check("内容没改 → 不算脏", L.target_modified("docs/clean.md") is False)
    check("未跟踪的新文件 → 放行（新建是允许的）",
          L.target_modified("docs/brand-new.md") is False)

    # 关键回归：只 touch 不改内容。旧实现（git status）会判脏，新实现不该。
    (repo / "docs" / "clean.md").touch()
    check("只改 mtime 不改内容 → 不算脏（旧实现会误判）",
          L.target_modified("docs/clean.md") is False)

    (repo / "docs" / "edited.md").write_text("被改过了\n", encoding="utf-8")
    check("内容真改了 → 算脏（不许覆盖别人的工作）",
          L.target_modified("docs/edited.md") is True)

    # 暂存但未提交也要拦住：否则 git add -A 会把别人的改动一起提交
    _git(repo, "add", "docs/edited.md")
    check("已暂存未提交 → 仍算脏", L.target_modified("docs/edited.md") is True)

print("\n[B] integrate 不再用整仓判定")
src = (STACK / "scripts" / "life.py").read_text(encoding="utf-8")
tree = ast.parse(src)
funcs = {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef)}
integ = ast.get_source_segment(src, funcs["integrate"]) or ""
check("integrate 里不再有 git status 整仓判定",
      "status\", \"--porcelain\"" not in integ and '"status"' not in integ,
      "仍在用整仓 status")
# 逐目标判定可能留在 integrate 里，也可能随重构下沉到
# `_integrate_dirty_targets`（如 apps/life_integrate.py）；integrate
# 委托给它、且它调用 target_modified 同样算通过。
_dirty_helper = "_integrate_dirty_targets"
_impl_src = ""
if _dirty_helper in funcs:
    _impl_src = ast.get_source_segment(src, funcs[_dirty_helper]) or ""
_apps_life = STACK / "src" / "agent_stack" / "apps" / "life_integrate.py"
if not _impl_src and _apps_life.exists():
    _apps_src = _apps_life.read_text(encoding="utf-8")
    _apps_funcs = {n.name: n for n in ast.parse(_apps_src).body
                   if isinstance(n, ast.FunctionDef)}
    if _dirty_helper in _apps_funcs:
        _impl_src = ast.get_source_segment(
            _apps_src, _apps_funcs[_dirty_helper]) or ""
check("integrate 用 target_modified 逐目标判",
      "target_modified(" in integ
      or (_dirty_helper + "(" in integ and "target_modified(" in _impl_src))
check("拒绝理由说清是「目标文件」而不是「仓库」",
      "目标文件有未提交改动" in integ)

print("\n[恒真的验证命令：自主循环这条路上也要剔掉]")
# 2026-11-02 新增。`toothless_verify()` 原来只接在 pipeline 上，而自主循环
# 走的是 `life.run_checks()`——**这条路完全没有这道判定**。于是提案模型
# 给自己的验收标准可以是一条永远通过的命令，实测就是：
#     python3 -c "import yaml; c=yaml.safe_load(open('config/sections/agent.yaml'));
#                 print(c.get('implementation_timeout','NOT_SET'))"
# 那个键根本没写进去，它也打印 NOT_SET 然后返回 0 —— "验证通过"。
import life as L  # noqa: E402

# **必须把 STACK 换回来**：上面 [A] 那段为了跑真实 git 仓库，把 `L.STACK`
# 指到了一个临时目录，而那个目录已经随 with 结束被删了。`run_checks()`
# 用 `cwd=str(STACK)` 起沙箱，指向不存在的目录会 rc=127
# （报「命令不存在：/usr/bin/bwrap」——一个和真实原因毫无关系的错误）。
_REAL_STACK = STACK
L.STACK = _REAL_STACK

ok0, det0 = L.run_checks([])
check("没声明验证命令 → 仍然放行（这是「确实不需要」的口子）", ok0 is True, str(det0))

ok1, det1 = L.run_checks(["true", 'python3 -c "print(1)"'])
check("全是恒真 → 判不通过（不是「没验证所以通过」）", ok1 is False, str(det1))
check("不通过的理由写明了是「恒真」",
      any("恒真" in d for d in det1), str(det1))

ok2, det2 = L.run_checks(["true", _file_exists_cmd("config/limits.json")])
check("混着给 → 只跑能失败的那条，且通过", ok2 is True, str(det2))
check("被剔掉的那条也留痕（审计能看到证据被削过）",
      any("恒真" in d for d in det2), str(det2))

print("\n[目标路径归一：一个字符串写错就白费一整轮]")
# 实测 2026-11-02 05:02：提案给的 target 是
#     dest="agent-stack"   artifact="tests/test-gen-kind_of.py"
# 那一轮实现 rc=0、审计 pass conf=0.95、测试真写出来了，
# 最后死在「C 类：目标不在任何白名单」——因为 `agent-stack` 不在任何白名单
# 前缀里。6 分钟和 4 万 token 全白费在一个字符串上。
for _s, _want in (("agent-stack", False), ("tests/a.py", True), ("", False),
                  ("x/", False), ("a.md", True), ("config/sections/a.yaml", True)):
    check(f"looks_like_file({_s!r}) == {_want}", L.looks_like_file(_s) is _want)

_p1 = {"targets": [{"dest": "agent-stack", "artifact": "tests/t.py"}]}
L.normalize_targets(_p1)
check("dest 是仓库名 → 用 artifact 顶替",
      _p1["targets"][0]["dest"] == "tests/t.py", str(_p1))

_p2 = {"targets": [{"dest": "t.py", "artifact": "sub/t.py"}]}
L.normalize_targets(_p2)
check("dest 只有文件名、artifact 带目录 → 用 artifact",
      _p2["targets"][0]["dest"] == "sub/t.py", str(_p2))

_p3 = {"targets": [{"dest": "tests/t.py", "artifact": "t.py"}]}
_f3 = L.normalize_targets(_p3)
check("已经是对的 → 不动", _p3["targets"][0]["dest"] == "tests/t.py" and not _f3,
      str((_p3, _f3)))

_orig_cfg = L.cfg
L.cfg = lambda: {"risk_policy": {"auto": ["docs/"],
                                 "guarded": ["tests/", "scripts/"],
                                 "defer": ["*"]}}
try:
    check("归一之后 classify_risk 认得出来（tests/ 是 guarded 不是 defer）",
          L.classify_risk({"targets": [{"dest": "tests/t.py"}]}) == "guarded")
finally:
    L.cfg = _orig_cfg

print("\n[实现者的 cwd 必须和提示词说的一致]")
# 实测 2026-11-02 05:51：提示词写「当前工作目录：<attempt>/artifact」，
# 而 bwrap 的 `--chdir` 指到了 <attempt>。实现者按提示词在"当前目录"建了
# `tests/test-gen-gc.py`，实际落到 <attempt>/tests/，收集产物只看
# <attempt>/artifact/，于是 `rc=0 产物=[]` —— 活干完了被判成没产出。
_tmp_att = Path(tempfile.mkdtemp(prefix="att-"))
try:
    # 这两条断言针对 Linux bwrap 的 --chdir/--bind argv 形态；macOS 上
    # Seatbelt 用 `cd "$1"` 包装且无 --chdir。构造逻辑已与平台分发解耦，
    # 这里强制走 bwrap 纯构造（BWRAP/_overlay_ok 由 mock 提供），真实
    # bwrap 执行不在本脚本覆盖。
    from agent_stack.runtime import sandbox as _SB
    with patch.object(_SB, "backend_name", return_value="bwrap"), \
            patch.object(_SB, "BWRAP", "/usr/bin/bwrap"), \
            patch.object(_SB, "_overlay_ok", return_value=True):
        _argv = L.sandboxed_cmd("life", "p", "m", _tmp_att)
    _i = _argv.index("--chdir") if "--chdir" in _argv else -1
    _cwd = _argv[_i + 1] if _i >= 0 else ""
    check("--chdir 指向 <attempt>/artifact（和提示词一致）",
          _cwd == str(_tmp_att / "artifact"), _cwd)
    # 比较时对 argv 路径做 realpath 归一（macOS /var -> /private/var）。
    _att_real = str(_tmp_att.resolve())
    check("artifact 目录不会被 bwrap 挡在可写范围外",
          any(_att_real in str(Path(a).resolve()) for a in _argv
              if isinstance(a, str) and Path(a).is_absolute()),
          "没有 --bind <attempt>")
finally:
    import shutil
    shutil.rmtree(_tmp_att, ignore_errors=True)

print("\n[测试文件必须真能失败：零断言 = 什么都没证明]")
# 实测 2026-11-02 06:47：自主循环落地了一个 `tests/test-gen-hops_of.py`，
# 内容是「调用一次、打印结果」——零断言。而验收命令正是 `python3 它`，
# 于是 rc=0、"验证通过"。`python3 x.py` 的退出码只反映"有没有抛异常"，
# 一个只有 print 的文件永远返回 0。
_零 = "import sys\nprint(1)\n"
_asserts = "assert 1 == 1\nassert 2 == 2\nassert 3 == 3\n"
_raise = "if True:\n    raise SystemExit(1)\n"
_check = "check('a', True)\ncheck('b', True)\ncheck('c', True)\n"
check("纯 print → 0 条", L.count_asserts(_零) == 0)
check("三条 assert → 3 条", L.count_asserts(_asserts) == 3)
check("raise 算断言", L.count_asserts(_raise) >= 1)
check("check(...) 算断言（仓库惯例）", L.count_asserts(_check) == 3)
check("注释里的 assert 不算（按 AST 数，不按文本）",
      L.count_asserts("# assert 1\nprint(1)\n") == 0)
check("语法错误的文件不崩，按 0 算", L.count_asserts("def (") == 0)
check("真实仓库测试够门槛",
      L.count_asserts((STACK / "tests" / "test-obs.py")
                      .read_text(encoding="utf-8")) >= L.MIN_ASSERTS)

print("\n[别把「我没工具」当成「需要人决定」]")
# 实测 2026-11-02：`needs-human.jsonl` 8 条**全是**假的——提案模型拿
# "我在这个会话里没法执行命令"或"已有 skill 能管这事"把活推给人。
# 提案阶段本来就是一次纯模型调用、没有工具；证据里的行号/出现次数是机器核过的。
# 用户每看到一条就得判断一次，而它其实只是没干活。
_SK = L.skills_inventory()
for _reason, _want in (
        ("无法在当前会话中执行文件系统检查或运行脚本以确认 curiosity.py 是否存在", "excuse"),
        ("需要先运行 ./bin/agent-stack activity --minutes 60 确认现象", "excuse"),
        ("当前没有实际命令输出作为依据，无法安全制定可验证的改动方案", "excuse"),
        ("在提交方案前需要先执行 grep -R params_b scripts/ 确认", "excuse"),
        ("已有 skill `agent-ops` 专门用于管理长时间运行的操作，可直接复用", "skill-punt"),
        ("已有 codex/claude-code skill 能完成此类代码生成任务", "skill-punt"),
        # 这些是**真的**需要人
        ("需要人决定：两个方案都改对外接口，选哪个由用户拍板", "ok"),
        ("目标触碰冻结区：config/actions.json 不许自主改", "ok"),
        ("这个问题不存在：已经解决了", "ok"),
):
    _cat, _ = L.manual_verdict({"kind": "manual", "reason": _reason}, _SK)
    check(f"{_want:<11}{_reason[:34]}", _cat == _want, f"got={_cat}")

check("非 manual 的提案一律 ok（不误伤）",
      L.manual_verdict({"kind": "code", "reason": "无法执行命令"}, _SK)[0] == "ok")
check("manual 但没写理由 → no-reason",
      L.manual_verdict({"kind": "manual", "reason": ""}, _SK)[0] == "no-reason")
check("空提案不崩", L.manual_verdict({}, _SK)[0] == "ok")

# 真需要人时，理由里也可能出现"无法"字样——不能被 excuse 吞掉
check("「需要你授权，否则无法继续」仍算真需要人",
      L.manual_verdict({"kind": "manual",
                        "reason": "需要用户授权 sudo 权限，否则无法继续"}, _SK)[0] == "ok")

print("\n" + "=" * 50)
print(f"通过 {P} / 失败 {F}")
if F:
    print("失败项：" + ", ".join(FAILED))
    sys.exit(1)
print("全部通过")
