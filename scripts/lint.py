#!/usr/bin/env python3
"""lint.py — 无依赖静态检查（未定义名字 / 吞异常 / 语法 / 逐字重复函数）

为什么自己写
-----------
树莓派上没有 pyflakes / flake8 / ruff，装它们要联网且会拖依赖。
但这几类错误恰恰是我反复犯的：
  · 未定义名字（`args.cmd` 写成 `a.cmd`、调不存在的 `_sh()`）
  · 被吞的异常（`except: pass` 让 NameError 静默消失）
  · 逐字重复的函数（"感知不到已有实现，在新文件里再写一遍"——
    两份实现各自被改，语义悄悄分叉；2026-11-15 审计出 21 组后闸门化）

用标准库就能查：
  · 语法 → `py_compile`
  · 未定义名字 → `symtable`（拿到每个作用域的 global/free 标记）+ `ast`
  · 吞异常 → `ast` 找 except 体只有 pass/continue/return/回退常量
    且无真实日志调用；贴了标记的站点全部查理由质量（见 _swallow_sites）
  · 重复函数 → 归一化 body 指纹（保留名字/字面量，去空白/注释）跨文件比对

用法
----
    lint.py                 # 检查默认目录
    lint.py --json          # 机器可读
    lint.py --paths a b     # 指定路径
退出码：0 干净；1 有问题
"""
from __future__ import annotations

import ast
import builtins
import io
import json
import py_compile
import re
import symtable
import sys
import tempfile
import tokenize
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

STACK = Path(__file__).resolve().parents[1]
# 重复指纹口径住在 src/agent_stack/ops/hygiene.py（唯一出处）——
# 终审材料与周检报告用同一套；lint 只是消费方之一。
#
# ⚠ 必须先移除再置顶，不能"已在 sys.path 就跳过"：site-packages 的
# .pth 会把主仓 src **追加**在 sys.path 末尾，而 worktree 的 editable
# 安装（如 epic 切片 pip install -e）指向的路径按字母序排在更前面——
# 去重守卫看到"已在"就放弃置顶，于是主仓排 worktree 之后被劫持。
# 实锤 2026-11-16：全系统 due 任务崩 10h+，就是这一行守卫反杀。
_SRC = STACK / "src"
if str(_SRC) in sys.path:
    sys.path.remove(str(_SRC))
sys.path.insert(0, str(_SRC))
from agent_stack.ops.hygiene import (  # noqa: E402
    DUP_MARK,
    DUP_MIN_NODES,
    dup_key as _dup_key,
)
from agent_stack.ops import comment_debt as _COMMENT_DEBT  # noqa: E402
from agent_stack.ops import learned_gates as _LEARNED_GATES  # noqa: E402
#: 默认扫哪些目录。**`src` 必须在里面**：v3 的整个正文（contracts/core/
#: gateways/agents/flow/ops…）都住在那儿，而这里以前只列 v2 的
#: `scripts/bin/lib/plugins/hooks`——于是 `agent-stack doctor` 每轮都报
#: "静态检查"，却从没看过一行 v3 代码：未定义名字、语法错误、被吞的异常
#: 三条闸对新引擎全部是空转。2026-11-04 补上，当场扫出 30 处未声明的吞异常
#: （其中 4 处是真问题：租约续租静默失败、敲门静默失败、备份失败仍继续改
#: Hermes 配置、账本写不进无任何痕迹；见本批次提交说明）。
DEFAULT_PATHS = ["src", "scripts", "bin", "lib", "plugins", "hooks"]
BUILTINS = set(dir(builtins)) | {"__file__", "__name__", "__doc__", "__package__",
                                 "__builtins__", "__spec__", "__loader__"}
# `from __future__ import annotations` 会让 symtable 里冒出一个
# `__conditional_annotations__` 的隐式符号——这是 CPython 的实现细节，不是真未定义。
IGNORE_NAMES = {"__conditional_annotations__"}


def py_files(paths: list[Path]) -> list[Path]:
    out: list[Path] = []
    for p in paths:
        if p.is_file() and p.suffix == ".py":
            out.append(p)
        elif p.is_dir():
            out += sorted(p.rglob("*.py"))
    return [x for x in out if "__pycache__" not in x.parts]


# ── 1. 语法 ─────────────────────────────────────────────────
def check_syntax(p: Path) -> list[dict]:
    try:
        py_compile.compile(str(p), cfile=str(Path(tempfile.gettempdir()) / "x.pyc"),
                           doraise=True)
        return []
    except py_compile.PyCompileError as exc:
        return [{"file": str(p), "line": 0, "kind": "syntax",
                 "msg": str(exc).splitlines()[-1][:160]}]
    except Exception as exc:  # noqa: BLE001
        return [{"file": str(p), "line": 0, "kind": "syntax",
                 "msg": f"{type(exc).__name__}: {exc}"[:160]}]


# ── 2. 未定义名字 ───────────────────────────────────────────
def _module_level_names(tree: ast.Module) -> set[str]:
    """**只**收集模块作用域里定义过的名字。

    第一版用 `ast.walk(tree)` 扫了整棵树，把函数内部的局部变量
    （`for x in ...`、`with ... as f`、参数）也算成"模块级已定义"——
    于是任何与局部变量同名的未定义引用都会被漏掉。
    这是假阴性：检查看起来通过，真 bug 还在。

    现在只递归模块级的语句（if/try/for/while/with 会带来新绑定），
    遇到函数/类定义只取其名字，不进它们的 body。
    """
    names: set[str] = set()

    def visit(node: ast.AST) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
            return                     # 不进 body：那是另一个作用域
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            for a in node.names:
                names.add((a.asname or a.name).split(".")[0])
            return
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            names.add(node.id)
        elif isinstance(node, (ast.Global, ast.Nonlocal)):
            names.update(node.names)
        elif isinstance(node, ast.ExceptHandler) and node.name:
            names.add(node.name)
        for child in ast.iter_child_nodes(node):
            # 表达式里的 Name(Store) 已在上面收集，这里只继续往下走语句
            visit(child)

    for stmt in tree.body:
        visit(stmt)
    return names


def check_undefined(p: Path) -> list[dict]:
    """用 symtable 找"引用但从未定义"的全局名。

    判据保守：只报**在模块里完全找不到定义、也不是内建**的名字，
    宁可漏报也不误报（误报会让 doctor 失去可信度）。
    """
    src = p.read_text(encoding="utf-8", errors="replace")
    try:
        tree = ast.parse(src)
        st = symtable.symtable(src, str(p), "exec")
    except SyntaxError:
        return []          # 语法错由 check_syntax 报

    module_names = _module_level_names(tree)
    # 星号导入无法静态判断，出现就整体放宽
    if any(isinstance(n, ast.ImportFrom) and any(a.name == "*" for a in n.names)
           for n in ast.walk(tree)):
        return []

    out: list[dict] = []

    def walk(table: symtable.SymbolTable) -> None:
        for sym in table.get_symbols():
            name = sym.get_name()
            if not sym.is_global() or sym.is_assigned() or sym.is_imported():
                continue
            if name in BUILTINS or name in module_names or name in IGNORE_NAMES:
                continue
            out.append({"file": str(p), "line": 0, "kind": "undefined",
                        "msg": f"引用了未定义的名字：{name}"})
        for child in table.get_children():
            walk(child)

    walk(st)
    # 去重（同一名字可能在多处作用域出现）
    seen, uniq = set(), []
    for o in out:
        if o["msg"] in seen:
            continue
        seen.add(o["msg"])
        uniq.append(o)
    return uniq


#: 吞异常白名单标记。写在 `except` 那一行行尾。
SWALLOW_MARK = "noqa: swallow"
#: 理由最短长度（括号里的字数）。低于这个数基本说不清"丢了什么"。
MIN_REASON = 8
#: 同一句理由最多允许出现在几处。超过即判定为橡皮图章。
#: 阈值不是越小越好：同一段样板代码里两三处用同一句话是诚实的
#: （它们确实丢的是同一样东西），十几处复用一句就是"先写一句到处贴"。
MAX_REASON_REUSE = 4

#: 无论重复几次都不算理由的套话。这些句子对任何异常都成立，
#: 于是"写了理由"和"没写理由"在闸门眼里没有区别。
GENERIC_REASONS = (
    "防御性清理：失败可忽略", "防御性处理", "忽略异常", "失败可忽略",
    "不影响主流程", "无关紧要", "just in case", "ignore", "defensive",
)

#: 指向别处的理由。"同上"在评审时读起来像有理由，但下一行代码被删掉后
#: 它就指向空气——而且它天生不参与复用统计（各自带后缀就成不同字符串）。
POINTER_WORDS = ("同上", "见上", "同上。", "同上，", "同前", "如前")


#: 宽异常：裸 except / Exception / BaseException。吞掉它们等于吞掉
#: 编程错误（NameError/TypeError 都在里面），回退常量也必须写理由。
BROAD_EXC_NAMES = {"Exception", "BaseException"}
#: 算"异常已留痕"的日志调用名（AST 判定，见 _has_log_call）。
LOG_CALL_NAMES = {"log", "print"}
LOG_CALL_ATTRS = {"log", "debug", "info", "warning", "error",
                  "exception", "critical"}


def _is_const_expr(node: ast.AST) -> bool:
    """常量表达式：字面量、负数字面量、以及只含常量的容器字面量。"""
    if isinstance(node, ast.Constant):
        return True
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        return all(_is_const_expr(x) for x in node.elts)
    if isinstance(node, ast.Dict):
        return all((k is None or _is_const_expr(k)) and _is_const_expr(v)
                   for k, v in zip(node.keys, node.values))
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
        return _is_const_expr(node.operand)
    return False


def _stmt_class(stmt: ast.stmt) -> str | None:
    """except 体单条语句的吞异常形状：core / expanded / None（做实事）。

    core 是旧口径（pass/continue/break/裸 return）；expanded 是
    2026-12-30 补的漏检面——`return None/False/{}`、`x = 默认值`
    这类"回退常量"和 pass 一样把异常静默变成缺省值，旧判定却放行
    （`return None` 的 value 是 ast.Constant 而非 None，当年漏检
    实锤：全仓 381 处回退常量站点不在管辖内）。
    """
    if isinstance(stmt, (ast.Pass, ast.Continue, ast.Break)):
        return "core"
    if isinstance(stmt, ast.Return):
        if stmt.value is None:
            return "core"
        return "expanded" if _is_const_expr(stmt.value) else None
    if isinstance(stmt, ast.Assign):
        return "expanded" if _is_const_expr(stmt.value) else None
    if isinstance(stmt, ast.AnnAssign):
        if stmt.value is not None and _is_const_expr(stmt.value):
            return "expanded"
        return None
    if isinstance(stmt, ast.Expr):
        return "expanded" if _is_const_expr(stmt.value) else None
    return None


def _is_log_call(node: ast.AST) -> bool:
    if not isinstance(node, ast.Call):
        return False
    func = node.func
    if isinstance(func, ast.Name):
        return func.id in LOG_CALL_NAMES or func.id.endswith("_log")
    if isinstance(func, ast.Attribute):
        return func.attr in LOG_CALL_ATTRS or func.attr.endswith("_log")
    return False


def _has_log_call(body: list[ast.stmt]) -> bool:
    """except 体里真有日志调用（AST 判定，不看文本）。

    旧实现是 `"log(" in 源码片段`：注释或字符串里写一句 log( 就能
    免检，`catalog(` 也含 log(。现在只认真实 Call 节点，且不进
    嵌套函数/类/lambda——定义了一个会 log 的闭包不等于 log 过。
    """
    stack: list[ast.AST] = list(body)
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef,
                             ast.ClassDef, ast.Lambda)):
            continue
        if _is_log_call(node):
            return True
        stack.extend(ast.iter_child_nodes(node))
    return False


def _exc_names(node: ast.ExceptHandler) -> tuple[str, ...]:
    if node.type is None:
        return ("<bare>",)
    if isinstance(node.type, ast.Tuple):
        return tuple(ast.unparse(e) for e in node.type.elts)
    return (ast.unparse(node.type),)


def _is_broad(node: ast.ExceptHandler) -> bool:
    return node.type is None or any(
        name.split(".")[-1] in BROAD_EXC_NAMES for name in _exc_names(node))


def _site_fingerprint(node: ast.ExceptHandler) -> str:
    """棘轮基线的站点指纹：异常类型 + 体形状（不含行号，挪行不失效）。"""
    return ",".join(_exc_names(node)) + "|" + ";".join(
        ast.unparse(x) for x in node.body)


def _swallow_sites(src: str) -> list[dict]:
    """所有进管辖的 except 站点。

    管辖口径（2026-12-30 对齐，审计前只有约 616/1381 处标记在管辖内）：
      · 贴了 `noqa: swallow` 的站点**全部**进管辖——标记即声明"我在
        吞异常"，理由质量与复用率都要查，不因体里做了实事就免检；
      · 未标记但体是 core/expanded 形状的进管辖（回退常量也算吞）；
      · 体里有真实日志调用且未标记的算已处理，不进管辖。
    返回 dict：line / reason（未标记为 None）/ cls / broad / fingerprint。
    """
    try:
        tree = ast.parse(src)
    except SyntaxError:
        return []
    lines = src.splitlines()
    out: list[dict] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.ExceptHandler):
            continue
        classes = [_stmt_class(x) for x in node.body]
        if all(c == "core" for c in classes):
            cls: str | None = "core"
        elif all(c is not None for c in classes):
            cls = "expanded"
        else:
            cls = None
        line_txt = lines[node.lineno - 1] if 0 < node.lineno <= len(lines) else ""
        marked = SWALLOW_MARK in line_txt
        if not marked and (cls is None or _has_log_call(node.body)):
            continue
        reason = (line_txt.split(SWALLOW_MARK, 1)[1].strip()
                  if marked else None)
        out.append({"line": node.lineno, "reason": reason, "cls": cls,
                    "broad": _is_broad(node),
                    "fingerprint": _site_fingerprint(node)})
    return out


#: 窄异常回退常量的**存量棘轮基线**（2026-12-30 登记，294 处/134 文件）。
#:
#: expanded 口径上线时，窄异常（ValueError/OSError/…）回退常量有
#: 294 处存量未标记——多数是"解析失败给缺省"的类型化契约，逐处补
#: 理由会造出新的橡皮图章，所以登记基线过渡：基线内站点放行，
#: **新增**同类站点必须贴标记写理由（超基线即红）；站点被修掉/
#: 贴上标记后基线条目必须同步下调（登记多于实际即红，见
#: swallow_baseline_stale）；基线总量只许降（SWALLOW_BASELINE_TOTAL
#: 是天花板，往基线里加条目会先撞它）。宽异常与 core 形状不进
#: 基线——那 86 处宽异常存量已在同批逐处补标记清零。
#: 指纹格式：`异常类型|体语句`，值是该文件内同指纹站点数。
SWALLOW_BASELINE_TOTAL = 292
SWALLOW_BASELINE: dict[str, dict[str, int]] = {
    'plugins/agent_stack/__init__.py': {"TypeError,ValueError|return (0, 'env')": 1},
    'scripts/action-exec.py': {'TypeError,ValueError|return False': 1, 're.error|return False': 1},
    'scripts/activity.py': {'KeyboardInterrupt|return 0': 1},
    'scripts/agent-bridge.py': {'OSError|return None': 1, 'TypeError,ValueError|env_depth = 0': 1, 'TypeError,ValueError|secs = 0': 1, 'TypeError,ValueError|secs = None': 1},
    'scripts/agent-dashboard.py': {'TypeError,ValueError|limit = 50': 1, 'ValueError,IndexError|return False': 1, 'ValueError|lim = 120': 1, 'ValueError|lim = 1200': 1, 'ValueError|lim = 80': 1, 'ValueError|n = 0': 2, 'ValueError|offset = 0': 1, 'ValueError|return False': 4, 'ValueError|seq = -1': 1},
    'scripts/agent-gateway.py': {'ValueError|length = 0': 1, 'ValueError|offset = 0': 1, 'ValueError|return False': 1, 'ValueError|return None': 2},
    'scripts/agent-inbox.py': {'OSError|rows = []': 1},
    'scripts/check_sources.py': {"IndexError|return ''": 1},
    'scripts/daily_review.py': {"OSError|old = ''": 1},
    'scripts/delegation.py': {'OSError|return 0': 1, 'TypeError,ValueError|return 0': 1, 'ValueError,IndexError|return 0': 1},
    'scripts/entrypoint-check.py': {'OSError,SyntaxError|tree = None': 1},
    'scripts/eval_baseline.py': {'ValueError,TypeError|return None': 1},
    'scripts/eval_compare.py': {'ValueError,TypeError|return None': 1},
    'scripts/eval_replay.py': {'ValueError|return 0.0': 1},
    'scripts/fitness.py': {'OSError|return []': 1, 'TypeError,ValueError|conf = 0.7': 1},
    'scripts/handoff.py': {"OSError|return ''": 1},
    'scripts/idle.py': {'OSError|return 0.0': 1},
    'scripts/lint.py': {'SyntaxError|return []': 2},
    'scripts/maintenance.py': {'ValueError|return 0.0': 1},
    'scripts/manager.py': {"OSError|out['needs_human'] = []": 1, 'OSError|return 0': 1},
    'scripts/manager_patrol.py': {'ValueError,TypeError|return 1000000000.0': 1},
    'scripts/model-supply-sync.py': {'OSError,ValueError|old_rank = {}': 1, 'OSError,ValueError|return {}': 2, 'TypeError,ValueError|return False': 1, 'ValueError|age = None': 1},
    'scripts/obs_snapshot.py': {'OSError|dirs = []': 1, 'OSError|paths = []': 1, 'OSError|return []': 3},
    'scripts/reuse-search.py': {"OSError|return ''": 1},
    'scripts/room.py': {"TypeError,ValueError|return (0, 'env')": 1, 'TypeError,ValueError|return 3': 1},
    'scripts/supervisor.py': {'OSError|age = -1.0': 1, "OSError|return ''": 1, 'OSError|return False': 1, 'OSError|self.fd = -1': 1, 'ValueError,OSError|return None': 1},
    'scripts/sync-profile.py': {'TypeError,ValueError|val = 0.0': 1},
    'scripts/system_manager.py': {"OSError,ValueError|return {'seen': {}, 'last_topic_at': 0}": 1, 'TypeError,ValueError|confidence = 0.0': 1},
    'scripts/system_status.py': {'OSError|return []': 1},
    'scripts/tell.py': {'ImportError|cap = 3': 1, "TypeError,ValueError|return (0, 'env')": 1},
    'scripts/user-activity.py': {'FileNotFoundError|return False': 1, "OSError|return b''": 1},
    'src/agent_stack/agents/context.py': {'OSError,ValueError|return None': 1, 'OSError,ValueError|return {}': 1, 'sqlite3.Error|return (0, False)': 1, 'sqlite3.Error|rows = []': 1},
    'src/agent_stack/agents/drivers/api_agent.py': {"IndexError,KeyError,TypeError|return ('', 0, 0, '', '响应缺少 choices[0].message.content', [])": 1, "ValueError|args_error = '工具参数不是合法 JSON'": 1},
    'src/agent_stack/agents/drivers/mailbox.py': {'FileNotFoundError|return None': 1, 'OSError,ValueError|return None': 1, 'ValueError|return None': 1},
    'src/agent_stack/agents/drivers/transport.py': {'ValueError|return 120.0': 1},
    'src/agent_stack/agents/explorer.py': {'ValueError|return None': 1},
    'src/agent_stack/agents/handoff.py': {"OSError|return ''": 1, 'OSError|size = 0': 1},
    'src/agent_stack/agents/planner.py': {"OSError|return ''": 1, 'TypeError,ValueError|_stage = 0': 1},
    'src/agent_stack/agents/tool_approval.py': {'FileNotFoundError|return None': 1},
    'src/agent_stack/apps/activity.py': {'TypeError,ValueError|return 0.0': 1},
    'src/agent_stack/apps/config_cli.py': {"ValueError|return 'URL 不可解析'": 1},
    'src/agent_stack/apps/console.py': {'TypeError,ValueError|hours = 168': 1, 'TypeError,ValueError|hours = 24': 1},
    'src/agent_stack/apps/console_core.py': {"TypeError,ValueError|return ('bad', None, 0.0)": 1},
    'src/agent_stack/apps/console_delivery.py': {'FileNotFoundError|return None': 1, "FileNotFoundError|return {'text': '', 'truncated': False}": 1, "KeyError,ValueError|return {'ok': False, 'why': 'unit not found'}": 1, "KeyError|return {'ok': False, 'why': 'topic not found'}": 1, 'OSError|lines = []': 1, "OSError|return ''": 1, 'OSError|return {}': 1, 'OSError|size = 0': 1, 'TypeError,ValueError|started = None': 1},
    'src/agent_stack/apps/console_topology.py': {'TypeError,ValueError|n = 0': 1},
    'src/agent_stack/apps/dashboard_data.py': {"FileNotFoundError|return ({}, 'file not found')": 1, 'ValueError,IndexError|elapsed = 0': 1},
    'src/agent_stack/apps/diagnostics_common.py': {"FileNotFoundError|return (None, 'missing')": 1, 'OSError|return None': 1, 'OSError|return True': 1, 'ValueError|return None': 1},
    'src/agent_stack/apps/life_apply.py': {'ValueError|return None': 1},
    'src/agent_stack/apps/life_archive.py': {'OSError|return []': 1},
    'src/agent_stack/apps/life_session.py': {"OSError|return ''": 1, 'OSError|return None': 1, 'OSError|target = None': 1},
    'src/agent_stack/apps/life_verify.py': {'SyntaxError|return 0': 1},
    'src/agent_stack/apps/swarm/views_handoff.py': {"ValueError|key = ''": 1},
    'src/agent_stack/contracts/ag_contract.py': {'TypeError,ValueError|return 0': 1},
    'src/agent_stack/contracts/unit_spec.py': {'TypeError,ValueError|return None': 1},
    'src/agent_stack/core/capabilities.py': {"OSError|return ''": 1},
    'src/agent_stack/core/filecache.py': {'OSError|return None': 1},
    'src/agent_stack/flow/attempt_ledger.py': {'TypeError,ValueError|return None': 1},
    'src/agent_stack/flow/autonomy.py': {'ValueError|age = 1000000000.0': 1, "ValueError|return '未知'": 1, 'ValueError|return True': 1},
    'src/agent_stack/flow/benchmark_contracts.py': {"OSError|return ''": 3},
    'src/agent_stack/flow/blackboard.py': {'FileNotFoundError,OSError|return []': 1, "FileNotFoundError|return ''": 1, 'FileNotFoundError|return None': 1},
    'src/agent_stack/flow/budget_envelope.py': {"TypeError,ValueError|return '子 Unit budget_share 不是数字'": 1, 'TypeError,ValueError|return None': 1},
    'src/agent_stack/flow/cancel_queue.py': {'KeyError|unit = None': 1},
    'src/agent_stack/flow/context_budget.py': {"OSError|return ''": 1, 'TypeError,ValueError|max_chars = None': 1},
    'src/agent_stack/flow/critical_path.py': {'TypeError,ValueError|est_tokens = 0.0': 1},
    'src/agent_stack/flow/decision_gate_approval.py': {'gate_error|return False': 1},
    'src/agent_stack/flow/deliverables.py': {'OSError,ValueError|return None': 1, "OSError|return ''": 1, "ValueError|return ''": 1},
    'src/agent_stack/flow/delivery_standard.py': {'OSError,ValueError|return None': 1, "OSError|report = ''": 1, "OSError|return ''": 1, 'OSError|return None': 1},
    'src/agent_stack/flow/eval_paper_preflight.py': {'TypeError,ValueError|return None': 1},
    'src/agent_stack/flow/eval_paper_run.py': {'FileNotFoundError,ValueError|return False': 1},
    'src/agent_stack/flow/eval_paper_runtime.py': {'TypeError,ValueError|return 0': 1},
    'src/agent_stack/flow/human_actions.py': {"ValueError|age = '—'": 1},
    'src/agent_stack/flow/human_ledger.py': {'PAUDIT.AuditError|chain_ok = False': 1},
    'src/agent_stack/flow/plan_check.py': {'SyntaxError|return False': 1, 'TypeError,ValueError,OverflowError|count = 0': 1, 'TypeError,ValueError,OverflowError|need = 0': 1, 'TypeError,ValueError|parsed = 0': 1, 'TypeError,ValueError|return 5': 1},
    'src/agent_stack/flow/plan_scoring.py': {'TypeError,ValueError|net = None': 1, 'TypeError,ValueError|tokens = 0.0': 1},
    'src/agent_stack/flow/planner_evidence.py': {'OSError|size = 0': 1},
    'src/agent_stack/flow/quad_artifacts.py': {"OSError|return ''": 1},
    'src/agent_stack/flow/quad_bench.py': {'TypeError,ValueError|return None': 1, 'ValueError|usage = {}': 1, "subprocess.TimeoutExpired|return ('adapter timeout', True)": 1},
    'src/agent_stack/flow/quad_context.py': {'TypeError,ValueError|return 0.0': 1, 'TypeError,ValueError|return None': 1},
    'src/agent_stack/flow/quad_decomposition.py': {'TypeError,ValueError|cap_value = 0': 1, 'TypeError,ValueError|timeout_value = 0': 1},
    'src/agent_stack/flow/quad_delegation.py': {'TypeError,ValueError|value = None': 1, 'TypeError,ValueError|weight = 0.0': 1},
    'src/agent_stack/flow/quad_handoff.py': {'TypeError,ValueError|size = 0': 1},
    'src/agent_stack/flow/quad_plan_views.py': {"OSError|return ''": 1},
    'src/agent_stack/flow/quad_rebuttal.py': {'ValueError,TypeError|feedback_obj = None': 1},
    'src/agent_stack/flow/quad_rework.py': {'FileNotFoundError|return False': 1, "OSError,ValueError|state = {'tasks': {}}": 1},
    'src/agent_stack/flow/quad_runner_check.py': {'QR.TargetedReworkError|return None': 1},
    'src/agent_stack/flow/quad_runner_session.py': {'TypeError,ValueError|return False': 1},
    'src/agent_stack/flow/quad_unit_archive.py': {'OSError,ValueError|write_set = []': 1},
    'src/agent_stack/flow/recovery_policy.py': {'TypeError,ValueError|attempts = 0': 1, 'TypeError,ValueError|return None': 1},
    'src/agent_stack/flow/strategy.py': {'TypeError,ValueError|value = 0': 1, 'ValueError|age = 1000000000.0': 1, 'ValueError|raw = {}': 1},
    'src/agent_stack/flow/tree_surgery.py': {'TypeError,ValueError|return None': 3},
    'src/agent_stack/flow/unit_tasks.py': {'TypeError,ValueError|cap = 1': 2},
    'src/agent_stack/gateways/external/a2a_guard.py': {'ValueError|return False': 1},
    'src/agent_stack/gateways/external/triggers.py': {'UnicodeDecodeError,ValueError|return False': 1},
    'src/agent_stack/gateways/message/flows.py': {"ValueError|return 'invalid'": 1},
    'src/agent_stack/gateways/message/hermes_compat.py': {'OSError|return []': 1},
    'src/agent_stack/gateways/message/queue.py': {'OSError,ValueError|return None': 1, 'OSError|return False': 2, 'ValueError,IndexError|return 0': 1, "ValueError|return 'invalid'": 1},
    'src/agent_stack/gateways/model/gateway.py': {'ValueError|stall = 120.0': 1},
    'src/agent_stack/gateways/model/magpie.py': {'_CH.CapabilityConfigError|return False': 1},
    'src/agent_stack/gateways/model/policy.py': {'OSError|return None': 1, 'TypeError,ValueError|ctx = 0': 1},
    'src/agent_stack/gateways/model/policy_scoring/scoring.py': {'TypeError,ValueError|s = 0.0': 1},
    'src/agent_stack/gateways/model/prior.py': {'TypeError,ValueError,OverflowError|return 0.0': 1},
    'src/agent_stack/gateways/model/probe.py': {'KeyboardInterrupt|return 0': 1, 'OSError|return None': 1},
    'src/agent_stack/gateways/model/providers.py': {'TypeError,ValueError|return 50': 1},
    'src/agent_stack/gateways/model/rateplan.py': {'TypeError,ValueError,OverflowError|return None': 1, 'TypeError,ValueError|_cap = 0': 1},
    'src/agent_stack/gateways/model/resilience.py': {'TypeError,ValueError|wait = None': 1},
    'src/agent_stack/gateways/model/supply.py': {'OSError,ValueError|return {}': 1, 'OSError|return {}': 1},
    'src/agent_stack/gateways/model/usage.py': {'KeyError,TypeError,ValueError,OverflowError|return False': 1, 'OSError|return []': 1, "ValueError|return {'calls': None, 'ok': None, 'fail': None, 'tokens': None}": 1},
    'src/agent_stack/limits.py': {"OSError,ValueError|return {'ok': False, 'changed': {}, 'error': 'life.json 读不到，跳过兜底同步'}": 1, 'TypeError,ValueError|md = 0': 1, 'TypeError,ValueError|return None': 1},
    'src/agent_stack/ops/checker.py': {'TypeError,ValueError|value = None': 1},
    'src/agent_stack/ops/engine.py': {'OSError,SyntaxError,ValueError|return None': 1, 'OSError,ValueError|return False': 1},
    'src/agent_stack/ops/manager.py': {"OSError|return ''": 1},
    'src/agent_stack/ports/audit.py': {'OSError,ValueError|return None': 1},
    'src/agent_stack/ports/event.py': {'OSError|return None': 1},
    'src/agent_stack/ports/exec.py': {"ImportError|return ([], ('rlimit 不可用：本平台无 resource 模块，命令仅受超时与输出上限约束',))": 1, 'ValueError|stall_s = 0.0': 1, "subprocess.TimeoutExpired|return (True, '')": 1},
    'src/agent_stack/ports/liveness.py': {'ValueError|obj = None': 1},
    'src/agent_stack/ports/obslog.py': {'OSError|_persist_mtime = 0.0': 1, 'OSError|return {}': 1},
    'src/agent_stack/ports/process.py': {'OSError,AttributeError|return None': 1, 'OSError|return None': 1, 'PermissionError|return True': 1, 'ProcessLookupError|return False': 2, 'TypeError,ValueError|return False': 2, 'TypeError,ValueError|return None': 1},
    'src/agent_stack/ports/session.py': {"OSError,ValueError|return {'version': 1, 'sessions': {}}": 1},
    'src/agent_stack/ports/state.py': {'FileNotFoundError,UnicodeDecodeError,OSError,ValueError|return []': 1, 'OSError,TypeError,ValueError|return False': 1},
    'src/agent_stack/runtime/ast_fallback.py': {'ValueError|return None': 1, 'ValueError|return {}': 1},
    'src/agent_stack/runtime/capability_host.py': {'FileNotFoundError|return {}': 1},
    'src/agent_stack/runtime/capacity.py': {'OSError,ValueError|return None': 1, 'TypeError,ValueError|return False': 1},
    'src/agent_stack/runtime/liveness.py': {'AttributeError,OSError|return -1': 1, "OSError,IndexError|return ''": 2, "OSError,ValueError,IndexError|return ('', 0)": 1, 'OSError|return 0': 1, 'OSError|return False': 1, 'PermissionError|return True': 1, 'ProcessLookupError|return False': 1, 'TypeError,ValueError|exp = 0.0': 1, 'TypeError,ValueError|expires = 0.0': 1, "ValueError|operator_timeout = 0.0;timeout_source = 'default'": 1, 'sqlite3.Error|out = []': 1, 'sqlite3.Error|return None': 2, 'sqlite3.Error|rows = []': 1},
    'src/agent_stack/runtime/sandbox.py': {'OSError,subprocess.SubprocessError|_NETNS_OK = False': 1, 'OSError,subprocess.SubprocessError|_OVERLAY_OK = False': 1, 'OSError|return False': 2},
    'src/agent_stack/store/delivery_outbox.py': {'TypeError,ValueError,IndexError|return None': 1},
    'src/agent_stack/store/event_envelope.py': {'OSError|return 1': 1, 'ValueError,TypeError,AttributeError|n = 0': 1},
    'src/agent_stack/store/outbox.py': {'TypeError,ValueError|return True': 1},
    'src/agent_stack/store/quad.py': {'FileNotFoundError|return {}': 1},
    'src/agent_stack/store/quad_budget.py': {"FileNotFoundError|return {'days': {}}": 1, 'TypeError,ValueError|usage[key] = 0': 1, 'TypeError,ValueError|usage[key] = 0.0': 1},
    'src/agent_stack/store/quad_common.py': {'IndexError|return None': 1, 'OSError,subprocess.SubprocessError|return None': 1, 'OSError|return None': 1, 'TypeError,ValueError|created = 0.0': 1, 'TypeError,ValueError|return None': 1, 'TypeError,ValueError|return True': 1},
    'src/agent_stack/store/quad_contracts.py': {'KeyError|return None': 1, 'ValueError,KeyError|return None': 1},
    'src/agent_stack/store/topic.py': {'ValueError|return None': 1},
    'src/agent_stack/store/transcripts.py': {'OSError|return True': 1},
}


def _rel_in_stack(p: Path) -> str:
    """仓库内相对 POSIX 路径；仓外文件返回空串（零容忍口径）。"""
    try:
        return p.resolve().relative_to(Path(STACK).resolve()).as_posix()
    except (ValueError, OSError):  # noqa: swallow（仓外临时文件无基线，按零容忍查）
        return ""


def _baseline_for(p: Path) -> dict[str, int]:
    return SWALLOW_BASELINE.get(_rel_in_stack(p), {})


def check_baseline_total() -> list[dict]:
    total = sum(sum(v.values()) for v in SWALLOW_BASELINE.values())
    if total <= SWALLOW_BASELINE_TOTAL:
        return []
    return [{"file": str(STACK / "scripts" / "lint.py"), "line": 0,
             "kind": "swallow_baseline_grew",
             "msg": f"吞异常棘轮基线总量 {total} > 天花板 "
                    f"{SWALLOW_BASELINE_TOTAL}（只许降：新站点贴标记写理由，"
                    "不要往基线里加条目）"}]


EXCUSE_RE = re.compile(
    r"(?i)\b(hack|workaround|kludge|temp\s*fix|todo\s*later)\b"
    r"|(临时绕过|权宜之计|先凑合)")
EXCUSE_BASELINE: dict[str, int] = {}
EXCUSE_BASELINE_TOTAL = 0
SLEEP_BASELINE: dict[str, int] = {
    'src/agent_stack/agents/drivers/api_agent.py': 2,
    'src/agent_stack/agents/drivers/http.py': 2,
    'src/agent_stack/agents/drivers/local.py': 2,
    'src/agent_stack/agents/drivers/mailbox.py': 1,
    'src/agent_stack/agents/drivers/orca.py': 1,
    'src/agent_stack/agents/gui_backend.py': 7,
    'src/agent_stack/agents/session.py': 2,
    'src/agent_stack/flow/autonomy.py': 1,
    'src/agent_stack/flow/decision_gate.py': 1,
    'src/agent_stack/flow/eval_paper_run.py': 1,
    'src/agent_stack/flow/orca_bridge.py': 1,
    'src/agent_stack/gateways/model/policy.py': 1,
    'src/agent_stack/gateways/model/probe.py': 1,
    'src/agent_stack/gateways/model/rateplan.py': 3,
    'src/agent_stack/gateways/model/service.py': 1,
    'src/agent_stack/ops/ledger_rotate.py': 1,
    'src/agent_stack/ports/clock.py': 1,
    'src/agent_stack/ports/exec.py': 2,
    'src/agent_stack/ports/state.py': 1,
    'src/agent_stack/runtime/capacity.py': 2,
    'src/agent_stack/runtime/liveness.py': 1,
}
SLEEP_BASELINE_TOTAL = 35


def check_shift_totals() -> list[dict]:
    """EXCUSE/SLEEP 棘轮基线总量天花板核对（只许降，仿 SWALLOW_BASELINE_TOTAL）。"""
    out: list[dict] = []
    for label, base, ceiling, kind in (
            ("借口注释棘轮基线", EXCUSE_BASELINE, EXCUSE_BASELINE_TOTAL,
             "excuse_baseline_grew"),
            ("裸 sleep 棘轮基线", SLEEP_BASELINE, SLEEP_BASELINE_TOTAL,
             "sleep_baseline_grew")):
        total = sum(base.values())
        if total <= ceiling:
            continue
        out.append({"file": str(STACK / "scripts" / "lint.py"), "line": 0,
                    "kind": kind,
                    "msg": f"{label}总量 {total} > 天花板 {ceiling}（只许降）"})
    return out


def check_patch_excuses(p: Path, src: str, tree: ast.AST) -> list[dict]:
    """借口注释与 src 层裸 time.sleep 的左移棘轮：基线外零容忍，超基线逐处报。"""
    rel = _rel_in_stack(p)
    out: list[dict] = []
    counted = 0
    try:
        toks = tokenize.generate_tokens(io.StringIO(src).readline)
        for tok in toks:
            if tok.type != tokenize.COMMENT:
                continue
            text = tok.string.strip()
            body = text.lstrip("#").strip()
            if body.startswith("noqa") or body.startswith("type:") \
                    or text.startswith("#!"):
                continue
            if "http://" in text or "https://" in text:
                continue
            if not EXCUSE_RE.search(body):
                continue
            counted += 1
            if counted > EXCUSE_BASELINE.get(rel, 0):
                out.append({"file": str(p), "line": tok.start[0],
                            "kind": "patch_excuse",
                            "msg": f"烂补丁借口注释：{body[:60]}"})
    except (tokenize.TokenError, IndentationError, SyntaxError):  # noqa: swallow（窄捕获词法解析异常，交由语法检查分支兜底）
        return []
    if rel.startswith("src/agent_stack/"):
        time_alias: set[str] = set()
        sleep_alias: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for a in node.names:
                    if a.name == "time":
                        time_alias.add(a.asname or "time")
            elif isinstance(node, ast.ImportFrom) and node.module == "time":
                for a in node.names:
                    if a.name == "sleep":
                        sleep_alias.add(a.asname or "sleep")
        sites = 0
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            is_sleep = (
                (isinstance(func, ast.Name) and func.id in sleep_alias)
                or (isinstance(func, ast.Attribute) and func.attr == "sleep"
                    and isinstance(func.value, ast.Name)
                    and func.value.id in time_alias))
            if not is_sleep:
                continue
            sites += 1
            if sites > SLEEP_BASELINE.get(rel, 0):
                out.append({"file": str(p), "line": node.lineno,
                            "kind": "bare_sleep",
                            "msg": "src 层非白名单模块出现裸 time.sleep"})
    return out


FIX_GUIDES: dict[str, str] = {
    "syntax": "按报错行修语法后重跑本闸",
    "undefined": "补上定义或改用真实存在的名字；确属运行时注入就显式声明豁免",
    "swallowed": "贴 `# noqa: swallow（丢了什么、为什么可以丢）` 或改成真实处理",
    "swallow_no_reason": "把标记补全成 `# noqa: swallow（丢了什么、为什么可以丢）`",
    "swallow_pointer": "把理由换成本站点自己的话，别指向邻行",
    "swallow_generic": "换成这一处真正丢掉的东西",
    "swallow_thin": "一句话说清丢了什么、丢了会怎样",
    "swallow_blanket": "每处各自说明丢了什么，别复用同一句",
    "swallow_baseline_stale": "同步下调 scripts/lint.py SWALLOW_BASELINE 对应条目（只许降）",
    "swallow_baseline_grew": "不要往基线里加条目：新站点贴标记写理由",
    "dup-logic": "提取到共享模块；确需重复就对 def 行写 # noqa: dup（理由）",
    "dup-ceiling": "消除一组重复或对 def 行写 # noqa: dup（理由），天花板不下调",
    "patch_excuse": "请定位上游契约或状态根因修复；确系外部已知缺陷请附 Issue/文档 https:// 链接留证",
    "bare_sleep": "编排与业务路径禁止用裸 time.sleep 等待状态或掩盖竞态，请改用锁/事件同步或通过 ports.clock 注入",
    "excuse_baseline_grew": "不要往 EXCUSE_BASELINE 里加条目：借口注释全仓零容忍",
    "sleep_baseline_grew": "不要往 SLEEP_BASELINE 里加条目：新模块一律零容忍",
    "benchmark_leak": "自治/进化/校准模块与 20 题里程碑评测集物理隔离：删掉该引用（评测集只允许 eval/ 与其 CLI 入口触碰）",
    "comment_debt": "先删；确需保留的语义挪进断言/单行 docstring/ADR，只留 noqa 与 https:// 链接",
    "docstring_debt": "docstring 收成单行说明，其余挪进文档或删除",
    "comment_debt_stale": "同步下调 config/comment-baseline.json 对应条目（只许降）",
    "docstring_debt_stale": "同步下调 config/comment-baseline.json docstrings 对应条目（只许降）",
}
FIX_GUIDE_DEFAULT = "按 msg 定位根因修复，保持同类违规只降不升"


def _with_guide(prob: dict) -> dict:
    """违规项 msg 统一以「 | 修复指引: …」收尾；已有指引不重复拼接。"""
    msg = str(prob.get("msg") or "")
    if " | 修复指引: " in msg:
        return prob
    guide = FIX_GUIDES.get(str(prob.get("kind") or ""), FIX_GUIDE_DEFAULT)
    prob["msg"] = msg + " | 修复指引: " + guide
    return prob


_LEARNED_RULES: list[dict] | None = None
_LEARNED_CONFIG_ERROR = ""


def _learned_rules() -> list[dict]:
    """加载 config/learned-gates.json 并缓存；缺失返回空列表，非法配置降级记录。"""
    global _LEARNED_RULES, _LEARNED_CONFIG_ERROR
    if _LEARNED_RULES is None:
        try:
            _LEARNED_RULES = _LEARNED_GATES.load_rules()
        except _LEARNED_GATES.LearnedGateConfigError as exc:
            _LEARNED_RULES = []
            _LEARNED_CONFIG_ERROR = str(exc)
    return _LEARNED_RULES


def check_learned_config() -> list[dict]:
    """学习规则配置非法时输出一条确定性配置问题。"""
    if not _LEARNED_CONFIG_ERROR:
        return []
    return [{"file": str(_LEARNED_GATES.default_config_path()), "line": 0,
             "kind": "learned:config",
             "msg": _LEARNED_CONFIG_ERROR
                    + " | 修复指引: 按提示修正 config/learned-gates.json 的规则字段后重跑"}]


def check_learned_source(p: Path, src: str, rules: list[dict]) -> list[dict]:
    """把声明式规则引擎违规转成 lint 问题；msg 已由引擎附带修复指引。"""
    if not rules:
        return []
    problems: list[dict] = []
    for violation in _LEARNED_GATES.check_source(src, p, rules):
        problems.append({
            "file": str(p),
            "line": int(violation.get("line") or 0),
            "kind": str(violation.get("kind") or "learned:invalid"),
            "msg": str(violation.get("msg") or ""),
        })
    return problems


_BENCHMARK_LEAK_TOKEN = "equal-budget-pilot"
_LEAK_SCAN_RELPREFIX = "src/agent_stack/flow/"


def _leak_scan_target(rel: str) -> bool:
    """泄漏扫描只盯自治回路模块：autonomy*/evolution*/lessons/calibration/gate_candidates。"""
    if not rel.startswith(_LEAK_SCAN_RELPREFIX):
        return False
    stem = Path(rel).stem
    return (stem in {"lessons", "calibration", "gate_candidates"}
            or stem.startswith("autonomy")
            or stem.startswith("evolution"))


def check_benchmark_leakage(p: Path, src: str) -> list[dict]:
    """基准物理铁幕：自治回路模块出现评测集代号 equal-budget-pilot 即红，无豁免。"""
    try:
        rel = p.resolve().relative_to(Path(STACK).resolve()).as_posix()
    except ValueError:  # noqa: swallow（仓库外文件不在泄漏扫描范围，跳过即可）
        return []
    if not _leak_scan_target(rel):
        return []
    out = []
    for i, line in enumerate(src.splitlines(), 1):
        if _BENCHMARK_LEAK_TOKEN in line:
            out.append({"file": str(p), "line": i, "kind": "benchmark_leak",
                        "msg": "自治回路模块出现评测集代号 "
                               f"{_BENCHMARK_LEAK_TOKEN}——评测集泄漏进自主改进闭环"})
    return out


def check_file(p: Path, rules: list[dict] | None = None) -> list[dict]:
    """单文件全量检查（语法/未定义/吞异常/左移规则），msg 统一带修复指引。"""
    out = check_syntax(p)
    out += check_undefined(p)
    out += check_swallowed(p)
    src = p.read_text(encoding="utf-8", errors="replace")
    out += check_benchmark_leakage(p, src)
    try:
        tree = ast.parse(src)
    except SyntaxError:  # noqa: swallow（语法错已由 check_syntax 独立报出，这里跳过即可）
        tree = None
    if tree is not None:
        out += check_patch_excuses(p, src, tree)
    if rules is None:
        rules = _learned_rules()
    out += check_learned_source(p, src, rules)
    return [_with_guide(x) for x in out]


def _reason_inner(reason: str) -> str:
    """取括号里的正文；全角/半角都认。括号外写东西视为"贴了标记就跑"。"""
    for op, cl in (("（", "）"), ("(", ")")):
        if reason.startswith(op):
            end = reason.find(cl)
            if end > 0:
                return reason[len(op):end].strip()
            return reason[len(op):].strip()
    return ""


def check_swallowed(p: Path) -> list[dict]:
    src = p.read_text(encoding="utf-8", errors="replace")
    sites = _swallow_sites(src)
    baseline = dict(_baseline_for(p))
    actual: dict[str, int] = {}
    for site in sites:
        if site["reason"] is None and site["cls"] == "expanded" \
                and not site["broad"]:
            actual[site["fingerprint"]] = actual.get(site["fingerprint"], 0) + 1
    out = []
    for site in sites:
        line, reason = site["line"], site["reason"]
        if reason is None:
            if site["cls"] == "core" or site["broad"]:
                out.append({"file": str(p), "line": line, "kind": "swallowed",
                            "msg": "except 体只有 pass/return/回退常量，"
                                   "异常被静默吞掉（宽异常与 core 形状"
                                   "必须贴标记写理由）"})
            elif baseline.get(site["fingerprint"], 0) > 0:
                baseline[site["fingerprint"]] -= 1
            else:
                out.append({"file": str(p), "line": line, "kind": "swallowed",
                            "msg": "窄异常回退常量未贴标记且不在棘轮基线内："
                                   "新站点写 `# noqa: swallow（丢了什么、"
                                   "为什么可以丢）`，不要往基线里加条目"})
            continue
        inner = _reason_inner(reason)
        if not inner:
            out.append({"file": str(p), "line": line, "kind": "swallow_no_reason",
                        "msg": f"贴了 {SWALLOW_MARK} 却没写理由"
                               "（要写成 `# noqa: swallow（丢了什么、为什么可以丢）`）"})
        elif any(inner.startswith(w) for w in POINTER_WORDS):
            out.append({"file": str(p), "line": line, "kind": "swallow_pointer",
                        "msg": f"吞异常理由是指向别处的空话：{inner[:40]}——"
                               "邻行的理由会随改代码漂移失效，这一处要自己说清"})
        elif any(g in inner for g in GENERIC_REASONS):
            out.append({"file": str(p), "line": line, "kind": "swallow_generic",
                        "msg": f"吞异常理由是套话：{inner[:40]}——换成这一处"
                               "真正丢掉的东西"})
        elif len(inner) < MIN_REASON:
            out.append({"file": str(p), "line": line, "kind": "swallow_thin",
                        "msg": f"吞异常理由太短：{inner[:40]}——一句话说清"
                               "丢了什么、丢了会怎样"})
    for fp, registered in sorted(_baseline_for(p).items()):
        if actual.get(fp, 0) < registered:
            out.append({"file": str(p), "line": 0,
                        "kind": "swallow_baseline_stale",
                        "msg": f"棘轮基线登记 {registered} 处 [{fp}]，实际只剩 "
                               f"{actual.get(fp, 0)} 处——把 scripts/lint.py "
                               "SWALLOW_BASELINE 对应条目下调（只许降）"})
    return out


def check_reason_reuse(files: list[Path]) -> list[dict]:
    """同一句理由被大量复用 = 有人只写了一句话。

    这条闸门是 2026-11-04 补的，起因很实在：上一轮补丁把 116 处
    `except` 统一贴上"防御性清理：失败可忽略"，而当时的检查只看
    "标记在不在"，于是它一路绿灯放过了 116 处没人读过的静默失败。
    标记能伪造，逐处的话术也能伪造，**复用率**伪造不了。
    """
    seen: dict[str, list[tuple[str, int]]] = {}
    for f in files:
        src = f.read_text(encoding="utf-8", errors="replace")
        for site in _swallow_sites(src):
            if site["reason"] is None:
                continue
            inner = _reason_inner(site["reason"])
            if inner:
                seen.setdefault(inner, []).append((str(f), site["line"]))
    out = []
    for inner, sites in sorted(seen.items(), key=lambda kv: (-len(kv[1]), kv[0])):
        if len(sites) <= MAX_REASON_REUSE:
            continue
        where = "、".join(f"{Path(f).name}:{ln}" for f, ln in sites[:5])
        more = f"…共 {len(sites)} 处" if len(sites) > 5 else ""
        out.append({"file": sites[0][0], "line": sites[0][1], "kind": "swallow_blanket",
                    "msg": f"同一句吞异常理由被复用 {len(sites)} 次："
                           f"[{inner[:40]}] @ {where}{more}——每处各自说明"
                           "丢了什么，别贴同一句"})
    return out


# ── 4. 逐字重复函数 ─────────────────────────────────────────
#: 阈值 `DUP_MIN_NODES` 的唯一来源是 ops/hygiene（本文件顶部已导入），
#: 不在本地再定义一份——两处常量迟早漂移。

#: 逐字重复组数的**天花板**（只许降不许升，与 test-layering 的 JSON 读写
#: 棘轮同一套逻辑）。2026-11-15 审计起点 6 组，当天全部清零（最后一组
#: `_topic_workspace`×3 合并进 flow/workspace.topic_workspace，v6.22.0）。
#: **0 = 全仓不允许任何逐字重复函数**：新增重复 = 这一格变红——要么提取
#: 共享，要么在 def 行写 `# noqa: dup（为什么这里必须重复）` 豁免；
#: 天花板永不往上调。
DUP_CEILING = 0


def check_duplicates(files: list[Path]) -> list[dict]:
    """跨文件逐字重复函数（≥DUP_MIN_NODES 节点），组数不许超过 DUP_CEILING。

    为什么闸的是"组数天花板"而不是"不许有重复"：已经存在的重复
    （尤其被在飞 epic 占用的那几份）不能一夜清零，但**增长必须被拦住**
    ——新增一份逐字重复，就是给未来埋一处"改了这份忘了那份"的漂移。
    """
    seen: dict[str, list[tuple[Path, str, int]]] = {}
    for f in files:
        src = f.read_text(encoding="utf-8", errors="replace")
        try:
            tree = ast.parse(src)
        except SyntaxError:  # noqa: swallow（语法错已由 check_syntax 独立报出，这里跳过即可）
            continue
        lines = src.splitlines()
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            if sum(1 for _ in ast.walk(node)) < DUP_MIN_NODES:
                continue
            def_line = lines[node.lineno - 1] if 0 < node.lineno <= len(lines) else ""
            if DUP_MARK in def_line:
                continue
            seen.setdefault(_dup_key(node), []).append((f, node.name, node.lineno))
    groups = [sites for sites in seen.values() if len(sites) > 1]
    out: list[dict] = []
    if len(groups) <= DUP_CEILING:
        # 组数在天花板内：不做任何输出。天花板的存在意义就是
        # "这份存量被显式记录并接受，别再天天红"——增长才是事故。
        return out
    for sites in sorted(groups, key=lambda s: s[0][0].name):
        where = "、".join(f"{Path(f).name}:{ln} {nm}" for f, nm, ln in sites[:5])
        out.append({
            "file": str(sites[0][0]), "line": sites[0][2], "kind": "dup-logic",
            "msg": f"逐字重复函数 ×{len(sites)}（去掉注释后可互相粘贴）：{where}"
                   "——提取到共享模块；确需重复就写 # noqa: dup（理由）",
        })
    out.append({
        "file": str(groups[0][0][0]), "line": groups[0][0][2], "kind": "dup-ceiling",
        "msg": f"逐字重复组数 {len(groups)} > 天花板 {DUP_CEILING}（只许消不许增）",
    })
    return out


def run(paths: list[Path] | None = None) -> list[dict]:
    roots = paths or [STACK / d for d in DEFAULT_PATHS]
    files = py_files(roots)
    rules = _learned_rules()
    problems: list[dict] = []
    problems += check_learned_config()
    for f in files:
        problems += check_file(f, rules)
    problems += check_reason_reuse(files)
    problems += check_duplicates(files)
    problems += check_baseline_total()
    problems += check_shift_totals()
    if paths is None:
        problems += _COMMENT_DEBT.check(STACK)
    if paths is None:
        for rel in sorted(SWALLOW_BASELINE):
            if not (STACK / rel).is_file():
                problems.append({
                    "file": str(STACK / rel), "line": 0,
                    "kind": "swallow_baseline_stale",
                    "msg": "棘轮基线指向的文件已不存在——删掉 "
                           "SWALLOW_BASELINE 对应条目（只许降）"})
    return [_with_guide(x) for x in problems]


def main() -> int:
    args = sys.argv[1:]
    paths = None
    as_json = "--json" in args
    if "--paths" in args:
        i = args.index("--paths")
        paths = [Path(x) for x in args[i + 1:] if not x.startswith("-")]
    probs = run(paths)
    if as_json:
        print(json.dumps(probs, ensure_ascii=False, indent=2))
    else:
        if not probs:
            print(f"✓ 静态检查通过（{len(py_files(paths or [STACK / d for d in DEFAULT_PATHS]))} 个文件）")
        for x in probs:
            loc = Path(x["file"]).name + (f":{x['line']}" if x["line"] else "")
            print(f"  ✗ [{x['kind']}] {loc}  {x['msg']}")
        if probs:
            print(f"\n共 {len(probs)} 处")
    return 0 if not probs else 1


if __name__ == "__main__":
    sys.exit(main())
