#!/usr/bin/env python3
"""arch-map —— 把"架构"变成一条命令，而不是一段会漂移的文档。

    arch-map                人看的树
    arch-map --json         机器读（控制台/测试用）
    arch-map --check        只判定：分层方向、角色覆盖、入口存在。退出码即结论

为什么要有它
------------
文档会漂移。2026-11-01 实测：README 说 scripts/ 有 39 个 Python，实际 50 个；
说 11 个单元全 active，实际两个 disabled。要判断"文档说的对不对"，只能回到
代码本身。这个脚本读 AST 与目录，不读文档——它输出的就是"现在的架构"。

四条判据（`--check`）
--------------------
1. **分层方向**：contracts → ports → runtime → gateways → agents → flow →
   apps，任何一条反向 import 都算失败。
2. **角色覆盖**：`contracts.AgentRole` 里的每个角色，`roles/` 下都有同名
   提示词；需要模块的角色（可派工作流角色 + 控制面岗位）在 `agents/` 下
   有同名模块。`scribe` 是历史词表（职责已并入 assembler），只保留提示词
   存档，不再要求一个永远不会被派发的模块。
3. **入口存在**：控制台列出的入口文件必须真的在仓库里。
4. **隔离面（B7）**：
   · swarm 面（`apps/swarm/**`，兼容壳 `apps/swarm_views.py` /
     `apps/swarm_doctor.py`）只能被 `scripts/agent-dashboard.py`、
     `scripts/swarm-doctor.py` 与包内互引；核心层/控制台数据层 import 它
     即失败（防止 swarm 复用线长回主干）。
   · 已退役的 legacy 引擎模块（`flow/unit_runner.py`、`flow/decompose.py`、
     `flow/microfix.py`、`flow/turnaround.py`）不得再被任何 src/scripts
     文件 import（旧分支/旧文档复制回来即红）。
5. **未用 import 棘轮**：顶层未用别名（noqa F401 再导出块除外）按
   `UNUSED_IMPORT_BASELINE` 冻结存量只许降，复制文件头拆分不再
   能让行数降了耦合没降。

它不判断"设计好不好"——那需要人。它只回答"代码是不是还长成我们以为的样子"。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT / "src"))

LAYER_RANK = {
    "contracts": 0, "ports": 0, "core": 0, "runtime": 0,
    "store": 1, "gateways": 2, "llm": 3, "ops": 4,
    "agents": 5, "flow": 6, "apps": 7,
}
TOP_MODULE_RANK = {"config": 0, "limits": 0, "limits_schema": 0,
                   "dep_parser": 0, "wiring": 7}
LAYER_EXCEPTIONS = {
    ("limits.py", "store"): "limits 落盘只用 store.jsonio.atomic_json 叶子工具；"
                            "runtime 反过来 import limits，秩上只能同为基础面",
}
LAYERS = sorted(LAYER_RANK, key=lambda n: (LAYER_RANK[n], n))
RANK = LAYER_RANK


def _src() -> Path:
    return _ROOT / "src" / "agent_stack"


def _imports(path: Path) -> set[str]:
    import ast
    try:
        tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, SyntaxError):
        return set()
    out: set[str] = set()
    pkg = ["agent_stack", *path.relative_to(_src()).parts[:-1]] \
        if _src() in path.parents else ["agent_stack"]
    for n in ast.walk(tree):
        mods: list[str] = []
        if isinstance(n, ast.ImportFrom):
            if n.level:
                base = pkg[:len(pkg) - (n.level - 1)]
                if n.module:
                    mods = [".".join(base + n.module.split("."))]
                else:
                    mods = [".".join(base + [a.name]) for a in n.names
                            if a.name != "*"]
            elif n.module:
                mods = [n.module]
                if n.module == "agent_stack":
                    mods += [f"agent_stack.{a.name}" for a in n.names]
        elif isinstance(n, ast.Import):
            mods = [a.name for a in n.names]
        for mod in mods:
            if mod.startswith("agent_stack."):
                out.add(mod.split(".")[1])
    return out


SWARM_SCRIPTS_ALLOWED = {"scripts/agent-dashboard.py", "scripts/swarm-doctor.py"}
SWARM_SHIM_MODULES = {"agent_stack.apps.swarm_views",
                      "agent_stack.apps.swarm_doctor"}
RETIRED_LEGACY_MODULES = {
    "agent_stack.flow.unit_runner",
    "agent_stack.flow.decompose",
    "agent_stack.flow.microfix",
    "agent_stack.flow.turnaround",
    "agent_stack.flow.budget",
    "agent_stack.flow.assembly",
    "agent_stack.flow.delivery_gate",
    "agent_stack.flow.escalation",
    "agent_stack.flow.slots",
    "agent_stack.flow.workstream",
}


def _register_from_import(out: set, pkg: list, node) -> None:
    """登记一条 `from X import y`（y → X.y 全名；星号跳过）。

    `from .. import apps` 这类相对导入且无 module 时，names 本身是
    子模块，逐个登记全名、不登记基名（历史口径，避免给自身包造多余图边）。
    """
    if node.level:
        base_parts = pkg[:len(pkg) - (node.level - 1)]
        if node.module:
            base_parts = base_parts + node.module.split(".")
        base = ".".join(base_parts)
        if not node.module:
            for a in node.names:
                if a.name and a.name != "*":
                    out.add(f"{base}.{a.name}")
            return
    else:
        base = node.module or ""
    if base.startswith("agent_stack"):
        out.add(base)
        for a in node.names:
            if a.name and a.name != "*":
                out.add(f"{base}.{a.name}")


def _imports_full(path: Path) -> set[str]:
    """文件的全部 agent_stack 绝对 import（含 `from X import y` 的 y → X.y）。"""
    import ast
    try:
        tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, SyntaxError):
        return set()
    out: set[str] = set()
    pkg = ["agent_stack", *path.relative_to(_src()).parts[:-1]] \
        if _src() in path.parents else ["agent_stack"]
    for n in ast.walk(tree):
        if isinstance(n, ast.ImportFrom) and (n.module or n.level):
            _register_from_import(out, pkg, n)
        elif isinstance(n, ast.Import):
            for a in n.names:
                if a.name and a.name.startswith("agent_stack"):
                    out.add(a.name)
    return out


def _is_swarm_module(mod: str) -> bool:
    return (mod in SWARM_SHIM_MODULES
            or mod == "agent_stack.apps.swarm"
            or mod.startswith("agent_stack.apps.swarm."))


def _is_retired_legacy(mod: str) -> bool:
    return any(mod == r or mod.startswith(r + ".") for r in RETIRED_LEGACY_MODULES)


def scan_isolation() -> list[dict]:
    """B7 隔离面：返回违反「swarm/legacy 物理隔离」的 import 清单。"""
    bad: list[dict] = []
    files: list[tuple[Path, str]] = []
    for p in _src().rglob("*.py"):
        if "__pycache__" in p.parts:
            continue
        files.append((p, p.relative_to(_src()).as_posix()))
    for p in sorted((_ROOT / "scripts").glob("*.py")):
        files.append((p, "scripts/" + p.name))
    for p, rel in files:
        in_swarm_pkg = rel.startswith("apps/swarm/")
        for mod in sorted(_imports_full(p)):
            if _is_swarm_module(mod):
                if in_swarm_pkg or rel in SWARM_SCRIPTS_ALLOWED \
                        or rel in {"apps/swarm_views.py", "apps/swarm_doctor.py"}:
                    continue
                bad.append({"file": rel, "import": mod, "rule": "swarm_isolation",
                            "why": "核心层/控制台数据层不得 import swarm 隔离面"
                                   "（只有 agent-dashboard.py / swarm-doctor.py 入口与兼容壳可以）"})
            if _is_retired_legacy(mod):
                bad.append({"file": rel, "import": mod, "rule": "legacy_retired",
                            "why": "legacy 引擎已删除，禁止再 import 退役模块"})
    return bad


#: 剪头后实测）：文件 -> 顶层未用别名数（noqa: F401 再导出块与
UNUSED_IMPORT_BASELINE = {
    "agents/drivers/desktop.py": 4,
    "agents/gui_backend.py": 2,
    "agents/session.py": 25,
    "apps/amendment.py": 1,
    "apps/console.py": 20,
    "apps/console_core.py": 4,
    "apps/diagnostics.py": 7,
    "apps/diagnostics_checks.py": 9,
    "apps/life_apply.py": 12,
    "apps/life_archive.py": 6,
    "apps/life_audit.py": 13,
    "apps/life_cli.py": 13,
    "apps/life_integrate.py": 14,
    "apps/life_observe.py": 9,
    "apps/life_propose.py": 11,
    "apps/life_run.py": 12,
    "apps/life_session.py": 10,
    "apps/life_stages.py": 14,
    "apps/life_verify.py": 9,
    "apps/swarm/views.py": 3,
    "apps/swarm/views_common.py": 8,
    "flow/autonomy.py": 1,
    "flow/autonomy_roles.py": 1,
    "flow/decision_gate.py": 2,
    "flow/deliverables.py": 2,
    "flow/eval_annotation.py": 2,
    "flow/eval_paper_metrics.py": 12,
    "flow/eval_paper_pilot.py": 12,
    "flow/eval_paper_preflight.py": 14,
    "flow/eval_paper_report.py": 13,
    "flow/eval_paper_run.py": 8,
    "flow/eval_paper_runtime.py": 7,
    "flow/final_verify.py": 2,
    "flow/human_actions.py": 10,
    "flow/plan_check.py": 19,
    "flow/quad_delegation_flow.py": 1,
    "flow/quad_governance.py": 1,
    "flow/quad_intervention.py": 6,
    "flow/quad_step_flow.py": 1,
    "flow/workspace.py": 5,
    "gateways/external/a2a_client.py": 10,
    "gateways/external/triggers.py": 1,
    "gateways/model/policy.py": 13,
    "gateways/model/probe.py": 4,
    "runtime/ast_executor.py": 24,
    "runtime/sandbox.py": 3,
    "store/quad.py": 10,
    "store/quad_escalation.py": 1,
}


def _unused_imports(path: Path) -> list[str]:
    """顶层 import 别名中未被任何 Load 引用的（再导出面除外）。"""
    import ast
    src = path.read_text(encoding="utf-8", errors="replace")
    lines = src.splitlines()
    try:
        tree = ast.parse(src)
    except SyntaxError:  # noqa: swallow（语法坏文件丢弃未用判定，lint 编译闸另行报红）
        return []
    used = {n.id for n in ast.walk(tree)
             if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load)}
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
                isinstance(t, ast.Name) and t.id == "__all__"
                for t in node.targets):
            used |= {e.value for e in ast.walk(node)
                      if isinstance(e, ast.Constant)
                      and isinstance(e.value, str)}
    unused = []
    for node in tree.body:
        if not isinstance(node, (ast.Import, ast.ImportFrom)):
            continue
        if isinstance(node, ast.ImportFrom) and node.module == "__future__":
            continue
        if "noqa: F401" in lines[node.lineno - 1]:
            continue  # 具名再导出面：引用面在模块外，剪它要先迁调用方
        for a in node.names:
            if a.name == "*":
                continue
            alias = a.asname or (a.name.split(".")[0]
                                 if isinstance(node, ast.Import) else a.name)
            if alias not in used:
                unused.append(alias)
    return unused


def scan_unused_imports(src_root: Path | None = None) -> list[dict]:
    root = Path(src_root) if src_root is not None else _src()
    actual: dict[str, int] = {}
    samples: dict[str, list[str]] = {}
    for p in sorted(root.rglob("*.py")):
        if "__pycache__" in p.parts:
            continue
        unused = _unused_imports(p)
        if unused:
            rel = p.relative_to(root).as_posix()
            actual[rel] = len(unused)
            samples[rel] = unused[:5]
    out = []
    for rel, count in sorted(actual.items()):
        base = UNUSED_IMPORT_BASELINE.get(rel)
        if base is None:
            out.append({"file": rel, "why":
                        f"未用 import {count} 处未登记基线"
                        f"（{', '.join(samples[rel])}…）：剪掉或具名登记"})
        elif count > base:
            out.append({"file": rel, "why":
                        f"未用 import {count} 处超棘轮基线 {base}"
                        f"（{', '.join(samples[rel])}…）"})
    for rel, base in sorted(UNUSED_IMPORT_BASELINE.items()):
        if actual.get(rel, 0) < base:
            out.append({"file": rel, "why":
                        f"未用 import 基线 {base} 高于实际 "
                        f"{actual.get(rel, 0)}：剪后同步调低/删条目（棘轮只许降）"})
    return out


def scan() -> dict:
    from agent_stack.apps import console as C
    data = C.architecture()
    bad: list[dict] = []
    for p in _src().rglob("*.py"):
        if "__pycache__" in p.parts:
            continue
        rel = p.relative_to(_src())
        if len(rel.parts) == 1:  # 顶层单文件模块
            me = rel.stem
            if me == "__init__":
                continue
            my_rank = TOP_MODULE_RANK.get(me)
            if my_rank is None:
                bad.append({"file": rel.as_posix(), "from": me, "to": "?",
                            "why": f"顶层模块 {me} 未登记 TOP_MODULE_RANK"
                                   "（fail-closed：先登记层归属再入仓）"})
                continue
        else:
            me = rel.parts[0]
            my_rank = RANK.get(me)
            if my_rank is None:
                bad.append({"file": rel.as_posix(), "from": me, "to": "?",
                            "why": f"未知层 {me} 未登记 LAYER_RANK"
                                   "（fail-closed：新层先登记秩再入仓）"})
                continue
        for other in _imports(p):
            if other == me:
                continue
            if other.startswith("__"):
                continue  # from agent_stack import __version__ 等包属性
            other_rank = RANK.get(other, TOP_MODULE_RANK.get(other))
            if other_rank is None:
                bad.append({"file": rel.as_posix(), "from": me, "to": other,
                            "why": f"import 未登记层/顶层模块 {other}"
                                   "（fail-closed）"})
                continue
            if (rel.as_posix(), other) in LAYER_EXCEPTIONS:
                continue
            if other_rank > my_rank:
                bad.append({"file": rel.as_posix(),
                            "from": me, "to": other,
                            "why": f"{me}({my_rank}) → {other}({other_rank}) 向上"})
    data["violations"] = bad
    data["isolation"] = scan_isolation()
    data["cycles"] = scan_cycles()
    data["unused_imports"] = scan_unused_imports()
    return data


CYCLE_ALLOW = {
    frozenset({"agent_stack.ports", "agent_stack.ports.gitcmd",
               "agent_stack.ports.state"}):
        "ports 门面 re-export + 子模块回引父包",
    frozenset({"agent_stack.gateways.message",
               "agent_stack.gateways.message.queue"}):
        "message 门面 re-export + queue 回引父包",
}


def _cycle_mod_inventory() -> dict[str, Path]:
    """src/ 下全部模块 → 路径（agent_stack 顶层包口径）。"""
    mods: dict[str, Path] = {}
    for p in _src().rglob("*.py"):
        if "__pycache__" in p.parts:
            continue
        parts = list(p.relative_to(_src()).parts)
        parts[-1] = parts[-1][:-3]
        if parts[-1] == "__init__":
            parts = parts[:-1]
        mods["agent_stack" + ("." + ".".join(parts) if parts else "")] = p
    return mods


def _top_import_targets(tree, pkg: list) -> list[str]:
    """顶层 import 语句解析出的候选模块名（逐条累积，等价原逐条消费）。"""
    import ast
    names: list[str] = []
    for n in tree.body:  # 只看顶层：延迟 import 是既定模式
        if isinstance(n, ast.Import):
            names += [a.name for a in n.names]
        elif isinstance(n, ast.ImportFrom):
            if n.level:
                base = pkg[:len(pkg) - (n.level - 1)]
                if n.module:
                    names += [".".join(base + n.module.split("."))]
                else:
                    names += [".".join(base + [a.name])
                              for a in n.names]
            elif n.module:
                names += [n.module] + [f"{n.module}.{a.name}"
                                       for a in n.names]
    return names


def _cycle_graph(mods: dict[str, Path]) -> dict[str, set]:
    """模块依赖图：顶层 import 解析到已登记模块名（逐级剥后缀）。"""
    import ast
    graph: dict[str, set[str]] = {m: set() for m in mods}
    for mod, p in mods.items():
        try:
            tree = ast.parse(p.read_text(encoding="utf-8",
                                         errors="replace"))
        except (OSError, SyntaxError):  # noqa: swallow（读不了/语法错的文件无 AST，lint 独立报）
            continue
        pkg = mod.split(".") if p.name == "__init__.py" \
            else mod.split(".")[:-1]
        for imp in _top_import_targets(tree, pkg):
            cand = imp
            while cand and cand not in mods:
                cand = cand.rpartition(".")[0]
            if cand and cand != mod:
                graph[mod].add(cand)
    return graph


def _tarjan_sccs(graph: dict[str, set]) -> list[list[str]]:
    """Tarjan（迭代版，避免深链撞递归上限）；返回 size>1 的 SCC。"""
    index: dict[str, int] = {}
    low: dict[str, int] = {}
    on_stack: set[str] = set()
    stack: list[str] = []
    sccs: list[list[str]] = []
    counter = 0
    for root in graph:
        if root in index:
            continue
        work = [(root, iter(sorted(graph[root])))]
        index[root] = low[root] = counter
        counter += 1
        stack.append(root)
        on_stack.add(root)
        while work:
            v, it = work[-1]
            advanced = False
            for w in it:
                if w not in index:
                    index[w] = low[w] = counter
                    counter += 1
                    stack.append(w)
                    on_stack.add(w)
                    work.append((w, iter(sorted(graph[w]))))
                    advanced = True
                    break
                if w in on_stack:
                    low[v] = min(low[v], index[w])
            if advanced:
                continue
            work.pop()
            if work:
                parent = work[-1][0]
                low[parent] = min(low[parent], low[v])
            if low[v] == index[v]:
                comp = []
                while True:
                    w = stack.pop()
                    on_stack.discard(w)
                    comp.append(w)
                    if w == v:
                        break
                if len(comp) > 1:
                    sccs.append(sorted(comp))
    return sccs


def scan_cycles() -> list[dict]:
    """顶层 import 图的强连通分量（SCC>1）：真循环依赖闸。"""
    mods = _cycle_mod_inventory()
    graph = _cycle_graph(mods)
    sccs = _tarjan_sccs(graph)
    return [{"modules": comp,
             "why": "顶层 import 循环（新 SCC 未登记 CYCLE_ALLOW）"}
            for comp in sccs if frozenset(comp) not in CYCLE_ALLOW]


def check(data: dict) -> list[str]:
    from agent_stack.contracts import AgentRole

    fails: list[str] = []
    for v in data.get("violations") or []:
        fails.append(f"分层反向：{v['file']} {v['why']}")
    for v in data.get("isolation") or []:
        fails.append(f"隔离面（{v['rule']}）：{v['file']} import {v['import']}"
                     f" —— {v['why']}")
    for v in data.get("cycles") or []:
        fails.append(f"循环依赖：{' ↔ '.join(v['modules'])} —— {v['why']}")
    for v in data.get("unused_imports") or []:
        fails.append(f"未用 import：{v['file']} —— {v['why']}")
    for r in AgentRole:
        name = r.value
        if name not in {"scribe"} and not (_src() / "agents" / f"{name}.py").exists():
            fails.append(f"角色缺模块：agents/{name}.py")
        if not (_ROOT / "roles" / f"{name}.md").exists():
            fails.append(f"角色缺提示词：roles/{name}.md")
    for e in data.get("entrypoints") or []:
        if not (_ROOT / e["path"]).exists():
            fails.append(f"入口不存在：{e['path']}")
    for must in ("src/agent_stack/flow/intervention.py",
                 "src/agent_stack/flow/autonomy.py",
                 "src/agent_stack/apps/console.py",
                 "dashboard/console.html"):
        if not (_ROOT / must).exists():
            fails.append(f"v4 组件缺失：{must}")
    return fails


def show(data: dict) -> None:
    print("agent-stack · 模块图（读代码，不读文档）\n")
    for l in data["layers"]:
        print(f"  {l['name']:<11} {l['files']:>3} 文件 {l['lines']:>6} 行  {l['desc']}")
        mods = ", ".join(f"{m['name']}({m['lines']})" for m in l["modules"][:8])
        if mods:
            print(f"              {mods}")
    print("\n  层间依赖：")
    for k, v in sorted((data.get("edges") or {}).items(), key=lambda x: -x[1]):
        print(f"    {k} × {v}")
    print("\n  角色：")
    for r in data.get("roles") or []:
        print(f"    {r['role']:<10} {r['desc']}")
    print("\n  入口：")
    for e in data.get("entrypoints") or []:
        print(f"    {e['path']:<28} {e['desc']}")
    if data.get("violations"):
        print("\n  ✗ 分层反向：")
        for v in data["violations"]:
            print(f"    {v['file']}  {v['why']}")
    else:
        print("\n  ✓ 没有反向依赖")
    if data.get("isolation"):
        print("\n  ✗ 隔离面违反（swarm/legacy）：")
        for v in data["isolation"]:
            print(f"    {v['file']}  {v['why']}  [{v['import']}]")
    else:
        print("  ✓ 隔离面（swarm/legacy）干净")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="arch-map")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--check", action="store_true")
    args = ap.parse_args(argv)
    data = scan()
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=1))
        return 0
    if args.check:
        fails = check(data)          # 只算一次：判定与退出码必须来自同一份结果
        for f in fails:
            print("  ✗ " + f)
        print(f"\n{'通过' if not fails else '失败'}：{len(fails)} 项失败")
        return 0 if not fails else 1
    show(data)
    return 0


if __name__ == "__main__":
    sys.exit(main())
