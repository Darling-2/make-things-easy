#!/usr/bin/env python3
"""explorer.py — 探索者：确定性规则集，只写 backlog，不改任何文件

为什么用规则而不是模型
--------------------
"哪里该改进"如果交给模型，它会挑**容易说的**（文档、措辞），
而不是**能测的**。所以这里全部是确定性检测：
AST 扫描、行块指纹、文件比对。模型只负责"把检测结果写成提案"，
而且提案必须带 evidence + metric + cost 三件套。

规则集（B 路线）
---------------
1. `untested`    纯逻辑函数没有对应测试（AST 提取 def，比对 tests/ 出现次数）
2. `swallowed`   异常被吞（`except: pass` / `except: continue` 且无 log）
3. `duplicate`   跨文件重复代码块（≥8 行规范化后指纹相同）
4. `docs-drift`  文档声称与代码不一致（复用 life.docs_mismatches）
5. `topic-retro` topic 有失败任务却没有对应改进提案
6. `reuse`       本机已有相似实现（调 reuse-search，先查再提）

输出 `~/life/backlog.jsonl`，字段固定：
  {id, rule, problem, evidence, metric, cost, reuse, at}
去重靠 id（rule + 规范化 problem 的哈希），12h 内不重复提。
"""
from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import sys
import time
from datetime import datetime
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agent_stack.ports import exec as PEXEC  # 唯一执行实现

HOME = Path(os.environ.get("AGENT_STACK_HOME") or Path.home())
# 仓库根：优先 env，否则按本文件定位。写死 `~/agent-stack` 会让"仓库不在
# 默认位置"的部署（开发机/测试夹具/迁移目录）扫不到任何脚本——体检规则
# 静默返回空池，看起来像"没问题"。
STACK = Path(os.environ.get("AGENT_STACK_ROOT")
             or Path(__file__).resolve().parents[1])
SCRIPTS = STACK / "scripts"
TESTS = STACK / "tests"
BACKLOG = HOME / "life" / "backlog.jsonl"


def max_per_day() -> int:
    """每天最多写几条候选。0 = 不限量（值在 config/limits.json）。

    原来这里是硬编码 `MAX_PER_DAY = 5`：观察阶段一天最多产 5 条候选，
    候选池被常量掐住，而它挡的不是坏候选，是**任何**候选。
    """
    try:
        from agent_stack import limits as _L
        return int(_L.get("explorer_backlog_per_day", 0) or 0)
    except Exception:  # noqa: BLE001  # noqa: swallow（面板不可用时不限量）
        return 0


def now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _py_files() -> list[Path]:
    return sorted(p for p in SCRIPTS.glob("*.py") if p.is_file())


def _test_text() -> str:
    out = []
    for p in TESTS.glob("*.py"):
        try:
            out.append(p.read_text(encoding="utf-8", errors="replace"))
        except OSError:  # noqa: swallow（单个测试文件读不到就少一份语料，检索照样出结果）
            pass
    return "\n".join(out)


# ── 规则 1：没有测试的纯逻辑函数 ────────────────────────────
_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _import_recipe(fname: str, fn: str) -> tuple[str, str]:
    """给 `scripts/` 下的文件名 + 函数名，返回 (测试文件名, 可直接粘的导入代码)。

    为什么必须由规则给出导入写法，而不是让实现者自己想：
    `scripts/` 里大量文件名带连字符（`action-exec.py`、`model-allocator.py`），
    而 `import action-exec` / `from scripts.action_exec import` **都是错的**
    ——前者语法错误，后者模块根本不存在。实测 2026-11-02 02:34：
    问题描述只写了「action-exec.py::load_rules 没有测试覆盖」，实现者就
    自己编了个 `from scripts.action_exec import load_rules`，pytest 直接
    ModuleNotFoundError，审计驳回，还记了一条「编造依赖」的缺陷。

    问题描述里不带导入写法，实现者就只能猜；而这种文件名下猜错的概率接近 1。
    仓库里两种写法都已经有先例（`tests/test-explorer.py` 用 sys.path，
    `tests/test-action-exec.py` 用 importlib），照着给就行。

    测试文件名带 `test-gen-` 前缀且**按函数名唯一**，这是判据的一部分：
    沿用已有文件（比如把 load_rules 的测试塞进 test-action-exec.py）时，
    "跑一下这个文件退出码 0"在**动手之前**就是成立的——等于判据恒真。
    一个必然还不存在的文件名，才让"命令跑通了"等价于"测试真的写出来了"。

    **仓库根要能兜底**：实现者在 `~/life/attempts/<id>/artifact/tests/` 下跑
    自测，那里 `Path(__file__).parent.parent` 是 `artifact/`，不是仓库——
    于是 `import curiosity` 直接 ModuleNotFoundError。实测 2026-11-02 05:11：
    测试本身是对的，自测输出写着导入失败，审计据此驳回。
    所以先按"本文件的上一级"找仓库，找不到就回退到真实仓库路径
    （沙箱里仓库是只读挂载，能读、能导入）。
    """
    stem = Path(fname).stem
    test_name = f"test-gen-{fn}.py"
    root = (
        "# 仓库根：正常情况是本文件的上一级；在实现沙箱里跑自测时上一级不是仓库，\n"
        "# 回退到生成这份配方时的真实仓库（沙箱里仓库只读挂载，能读能导入）。\n"
        "ROOT = Path(__file__).resolve().parent.parent\n"
        "if not (ROOT / \"scripts\").is_dir():\n"
        f"    ROOT = Path({str(STACK)!r})\n"
    )
    if _IDENT_RE.match(stem):
        code = (
            "import sys\n"
            "from pathlib import Path\n\n"
            + root
            + 'sys.path.insert(0, str(ROOT / "scripts"))\n'
            f"import {stem} as M  # noqa: E402\n"
        )
    else:
        mod = re.sub(r"[^0-9A-Za-z_]", "_", stem)
        code = (
            "import importlib.util\n"
            "from pathlib import Path\n\n"
            + root
            + f'_p = ROOT / "scripts" / "{fname}"\n'
            f'_spec = importlib.util.spec_from_file_location("{mod}", _p)\n'
            "M = importlib.util.module_from_spec(_spec)\n"
            "_spec.loader.exec_module(M)\n"
        )
    return test_name, code


# 判定"这个函数能不能用纯逻辑测试覆盖"的 I/O 关键字。
#
# 原来只查 `open(` / `subprocess` / `urllib`，漏了 `read_text(` 这一族
# ——于是 `load_rules()`（读 `RULES.read_text()`）被当成"纯逻辑"提了出来。
# 给它写测试必须先替换模块级路径常量，而实现者按"调用一下断言一下"的思路
# 写出来的测试必然读真文件、必然随环境飘。实测 2026-11-02 02:34 就是
# 这类候选 → pytest 导入/运行失败 → 审计驳回。
# 宁可少提一条，也不要提一条"注定过不了"的。
_IO_HINTS = ("open(", "read_text(", "read_bytes(", "write_text(", "write_bytes(",
             "subprocess", "urllib", "socket", "shutil", "requests", "os.environ")


def rule_untested(limit: int = 3) -> list[dict]:
    txt = _test_text()
    found = []
    for p in _py_files():
        try:
            src = p.read_text(encoding="utf-8", errors="replace")
            tree = ast.parse(src)
        except SyntaxError:  # noqa: swallow（解析不了的文件跳过：这条规则只数能解析的函数，语法错由 lint 单独报）
            continue
        for node in tree.body:
            if not isinstance(node, ast.FunctionDef):
                continue
            name = node.name
            if name.startswith("_") or name in ("main", "log", "now"):
                continue
            # 只关心"纯逻辑"：不含 I/O 关键字
            body = ast.get_source_segment(src, node) or ""
            if any(h in body for h in _IO_HINTS):
                continue
            if txt.count(name) >= 2:
                continue
            test_name, recipe = _import_recipe(p.name, name)
            found.append({
                "rule": "untested",
                "problem": f"{p.name}::{name} 没有测试覆盖",
                "evidence": (f"{p.name}:{node.lineno} 定义了 {name}，"
                             f"tests/ 里出现 {txt.count(name)} 次。\n"
                             f"**新建 tests/{test_name}，导入写法照抄，"
                             f"不要自己编模块名**：\n"
                             f"```python\n{recipe}```\n"
                             f"被测函数：`M.{name}`"),
                "metric": (f"`python3 tests/{test_name}` 退出码 0"
                           f"（至少 3 条断言，失败时 sys.exit(1)）"),
                "test_file": test_name,
                "cost": "约 3k token / 5 分钟",
            })
            if len(found) >= limit:
                return found
    return found


# ── 规则 2：异常被吞 ────────────────────────────────────────
def rule_swallowed(limit: int = 3) -> list[dict]:
    found = []
    for p in _py_files():
        src = p.read_text(encoding="utf-8", errors="replace")
        try:
            tree = ast.parse(src)
        except SyntaxError:  # noqa: swallow（解析不了的文件跳过：吞异常规则只看能解析的文件，坏文件由 lint 单独报）
            continue
        for node in ast.walk(tree):
            if not isinstance(node, ast.ExceptHandler):
                continue
            body = node.body or []
            # 只有 pass / continue / return 且没有 log/print → 视为吞掉
            trivial = all(
                isinstance(s, (ast.Pass, ast.Continue, ast.Break)) or
                (isinstance(s, ast.Return) and s.value is None)
                for s in body
            )
            if not trivial:
                continue
            seg = ast.get_source_segment(src, node) or ""
            if "log(" in seg or "print(" in seg:
                continue
            found.append({
                "rule": "swallowed",
                "problem": f"{p.name}:{node.lineno} 的 except 把异常吞掉了",
                "evidence": seg.strip().replace("\n", " ")[:120],
                "metric": "该分支至少记录一行日志（可 grep 到）",
                "cost": "约 2k token / 3 分钟",
            })
            if len(found) >= limit:
                return found
    return found


# ── 规则 3：跨文件重复代码块 ────────────────────────────────
def rule_duplicate(limit: int = 2, min_lines: int = 8) -> list[dict]:
    seen: dict[str, tuple[str, int]] = {}
    found = []
    for p in _py_files():
        lines = [ln.strip() for ln in
                 p.read_text(encoding="utf-8", errors="replace").splitlines()]
        for i in range(len(lines) - min_lines):
            block = lines[i:i + min_lines]
            if sum(1 for x in block if x) < min_lines - 2:
                continue
            key = hashlib.sha1("\n".join(block).encode()).hexdigest()[:12]
            if key in seen:
                other, oline = seen[key]
                if other != p.name:
                    found.append({
                        "rule": "duplicate",
                        "problem": f"{p.name} 与 {other} 有 {min_lines} 行重复代码",
                        "evidence": f"{p.name}:{i+1} ≈ {other}:{oline+1}",
                        "metric": "抽成一个函数后两处行数合计下降 ≥10 行",
                        "cost": "约 4k token / 8 分钟",
                    })
                    if len(found) >= limit:
                        return found
            else:
                seen[key] = (p.name, i)
    return found


# ── 规则 5：topic 复盘 ─────────────────────────────────────
def rule_topic_retro(limit: int = 2) -> list[dict]:
    found = []
    base = HOME / "topics"
    if not base.is_dir():
        return found
    for d in sorted(base.iterdir()):
        led = d / "ledger.json"
        if not led.exists():
            continue
        try:
            tasks = (json.loads(led.read_text(encoding="utf-8")).get("tasks") or {})
        except Exception:  # noqa: BLE001  # noqa: swallow（账本读不出就跳过这个 topic，其余 topic 照样查僵尸任务）
            continue
        bad = [k for k, v in tasks.items()
               if v.get("state") in ("failed_retryable", "failed_terminal")]
        if bad:
            found.append({
                "rule": "topic-retro",
                "problem": f"topic {d.name} 有 {len(bad)} 个失败任务没有复盘",
                "evidence": f"{d.name}/ledger.json 失败任务：{', '.join(bad[:3])}",
                "metric": "每个失败任务有一条根因记录（backlog 或 progress）",
                "cost": "约 2k token / 4 分钟",
            })
            if len(found) >= limit:
                break
    return found


# ── 规则 4：文档与代码不一致（复用 docscheck 的实现）──────────────
def rule_docs_drift(limit: int = 2) -> list[dict]:
    """复用 `docscheck.docs_mismatches()`，不重写一套文档比对。

    2026-11-01 改：原来这里 `import life as LIFE`。那让 explorer 依赖了
    3000 行的 life 模块，而 `idle.explore_report()` 又要 import explorer——
    于是 `life → idle → explorer → life` 成了导入环
    （`tests/test-architecture.py` 的「导入图无环」当场变红）。

    根因是 explorer 本该是**叶子**（规则引擎只读仓库、不编排流程）。
    所以把 `docs_mismatches` 抽到 `scripts/docscheck.py`（只依赖标准库 + ports），
    explorer 和 life 都从那里取。
    """
    found = []
    try:
        sys.path.insert(0, str(SCRIPTS))
        import docscheck
        ms = docscheck.docs_mismatches(limit=limit)
    except Exception:  # noqa: BLE001
        return found
    for m in ms[:limit]:
        found.append({
            "rule": "docs-drift",
            "problem": str(m.get("title") or m.get("problem") or "文档与代码不一致"),
            "evidence": str(m.get("evidence") or "")[:160],
            "metric": str(m.get("measurable") or "文档与代码一致（可 grep 验证）"),
            "cost": "约 3k token / 5 分钟",
        })
    return found


# ── 规则 6：先查现成实现 ───────────────────────────────────
def reuse_lookup(keywords: str) -> str | None:
    """先查本机有没有现成实现。查到就返回路径摘要，否则 None。"""
    rs = SCRIPTS / "reuse-search.py"
    if not rs.exists() or not keywords.strip():
        return None
    try:
        r = PEXEC.run([sys.executable, str(rs), keywords],
                           capture_output=True, text=True, timeout=30)
        out = r.stdout or ""
        for line in out.splitlines():
            if "·" in line and ("scripts/" in line or ".md" in line):
                return line.strip(" ·")[:120]
    except Exception:  # noqa: BLE001  # noqa: swallow（ripgrep 跑不起来就返回 None：这一格没有复用线索，不编一条）
        pass
    return None


# ── 汇总 ───────────────────────────────────────────────────
def make_id(rule: str, problem: str) -> str:
    norm = re.sub(r"\d+", "#", problem)[:80]
    return f"{rule}-{hashlib.sha1(norm.encode()).hexdigest()[:8]}"


def _caps() -> tuple[int, int]:
    """每轮「转正几条 / 采集几条」——来自限额面板。

    原来这两个数写成函数默认参数（promote=1、collect=8）。「每天候选写入上限」
    放开之后每轮还是只放行 1 条，池子再大也是排队：限的不再是额度，是吞吐。
    """
    try:
        from agent_stack import limits as _L
        o = _L.overlay_explorer()
        return (int(o.get("promote_per_round") or 1),
                int(o.get("collect_per_round") or 8))
    except Exception:  # noqa: BLE001  # noqa: swallow（面板读不到退回旧常量）
        return 1, 8


def collect(limit: int = 0, with_reuse: bool = True) -> list[dict]:
    """跑一遍规则，返回候选。

    `with_reuse=False` 跳过 `reuse_lookup()`：它对每一条都起一个子进程
    （`reuse-search.py`，30s timeout）。接进主循环时这个成本不可接受——
    一次 `explore()` 只有 52ms 的预算，而 8 条 × 子进程是秒级。
    手工排查（`explorer.py --dry-run`）仍然默认开着。

    每条会带 `actionable`：有没有**可执行**的验证命令。没有的条目
    （`swallowed`/`duplicate`/`docs-drift`/`topic-retro` 的 `verify_for()` 是空）
    **不该进 Quad 落地**——进去了就是一次无法判定的改动。把这件事显式标出来，
    比假装"发现→落地"通着要诚实。
    """
    items: list[dict] = []
    # **每条规则也要吃 limit。** 原来这里 `fn()` 不带参数，于是每条规则都用
    # 自己的默认值（untested 3 / duplicate 2 …），合计最多 15 条，去重后
    # 只剩 5 条。而 `rule_untested` 单独跑有 **115** 条候选——`items[:limit]`
    # 截的是"已经只剩 5 条"的列表，把 limit 调大没有任何用。
    #
    # 后果实测（2026-11-02）：前 6 条（全是 action-exec.py / agent-bridge.py
    # 开头的函数）试过之后，2 小时退避把它们全挡住，日志就变成
    # 「候选池见底」——而真实情况是还有 100 多条没被看过。
    # 这就是"看起来枯竭，其实是取数窗口太小"。
    per = max(3, int(limit))
    for fn in (rule_untested, rule_swallowed, rule_duplicate,
               rule_docs_drift, rule_topic_retro):
        try:
            items += fn(limit=per)
        except Exception:  # noqa: BLE001  # noqa: swallow（一条规则抛了就少这批候选，其余规则照出——不让探索空手）
            continue
    # 去重 + 补 id / 时间 / 复用线索
    out, seen = [], set()
    for it in items[:limit]:
        iid = make_id(it["rule"], it["problem"])
        if iid in seen:
            continue
        seen.add(iid)
        it["id"] = iid
        it["at"] = now()
        it["reuse"] = reuse_lookup(it["problem"][:40]) if with_reuse else None
        it["actionable"] = bool(verify_for(it))
        out.append(it)
    return out


def verify_for(item: dict) -> list[str]:
    """把 backlog 条目的 metric 翻译成**可执行**的验证命令。

    没有这一步，"落地"就没有判据——落地路径要求 verify_commands 非空。
    按规则类型给最小可执行的检查：
      untested  → 函数名必须出现在 tests/ 里
      swallowed → 该文件该行附近必须有 log/print
      duplicate → 两处行数合计下降（用行数粗判）
      docs-drift→ 文档里出现对应关键词

    2026-11-01：原来后三条返回 `["true"]`——一条**永远通过**的命令。
    `promote()` 里有一句 `if not vc or vc == ["true"]: continue` 把它们挡掉了，
    所以"落地"其实一直是断的，只是断在一个不显眼的地方。
    现在直接返回 `[]`（"没有判据"），让 `collect()` 能标 `actionable=False`，
    断点从隐式变成显式。补判据是 C 的活（verify/audit），不是这里。
    """
    prob = item.get("problem") or ""
    if item["rule"] == "untested" and "::" in prob:
        fn = prob.split("::")[1].split(" ")[0]
        # 目标文件由规则给出（`_import_recipe`），**不再固定写 test-extra.py**：
        # 所有 untested 候选挤进同一个文件，第二个候选就会撞上
        # 「目标文件有未提交改动」这条落地闸门，而且 `grep` 会被上一个
        # 候选留下的内容误判为通过。
        tf = str(item.get("test_file") or "test-extra.py")
        return [
            # ① 便宜的前置检查：至少写出了东西，且引用的是真函数名
            f"grep -q '{fn}' tests/{tf}",
            # ② 真正跑一遍。**这才是判据。**
            #
            # 原来只有 ①。`grep -q '<函数名>'` 是个**恒真式**级别的检查：
            # 把函数名写在注释里也能过。实测后果（2026-11-02 02:34）：
            # 实现者按"验收标准"自己补了一条 `pytest -q tests/test-extra.py`，
            # 而仓库里根本没有 pytest 约定，测试自己 import 失败 →
            # 审计驳回 → 这一轮白跑。判据必须和仓库惯例一致：
            # 这里的测试都是 `python3 tests/test-x.py`，失败时 sys.exit(1)。
            f"python3 tests/{tf}",
        ]
    return []


def promote(topic: str = "_idle", limit: int = 0) -> tuple[int, str]:
    """把 backlog 里最靠前、未被准入过的条目推进流程。

    三步：① 管理者准入（预算/资源/去重/12h 退避）② 入 topic 账本
    ③ 写队列文件（交给 bridge 执行）。
    **没有这一步，"发现"和"落地"之间是断的**——探索者写进 backlog 的
    提案永远不会变成任务。
    """
    limit = int(limit or 0) or _caps()[0]
    if not BACKLOG.exists():
        return 1, "backlog 为空（先跑 explorer.py）"
    sys.path.insert(0, str(SCRIPTS))
    try:
        import scheduler as S
        import topic as TP
    except Exception as exc:  # noqa: BLE001
        return 1, f"依赖导入失败：{exc}"

    rows = []
    for line in BACKLOG.read_text(encoding="utf-8").splitlines():
        try:
            rows.append(json.loads(line))
        except Exception:  # noqa: BLE001  # noqa: swallow（backlog 里的坏行跳过，其余条目照样重放）
            continue
    done = 0
    for it in reversed(rows):
        if done >= limit:
            break
        vc = verify_for(it)
        if not vc or vc == ["true"]:
            continue          # 没有可执行判据的不推进（否则落地无法验证）
        ok, why = S.admit("P1", it["id"], 20000)
        if not ok:
            continue
        rc, msg = TP.enqueue(topic, "worker", it["problem"], vc)
        if rc == 0:
            S.record_result(it["id"], "enqueued")
            done += 1
            print(f"  → {it['id']} 已入账（{msg[:40]}）")
    return (0 if done else 2), f"推进 {done} 条到 topic {topic}"


def today_count() -> int:
    if not BACKLOG.exists():
        return 0
    cut = time.time() - 86400
    n = 0
    for line in BACKLOG.read_text(encoding="utf-8").splitlines():
        try:
            r = json.loads(line)
        except Exception:  # noqa: BLE001  # noqa: swallow（坏行跳过，其余条目照样按 24h 窗口计数）
            continue
        if float(r.get("ts") or 0) >= cut:
            n += 1
    return n


def write_backlog(items: list[dict]) -> tuple[int, str]:
    """写 backlog。只追加，不改任何代码文件。"""
    BACKLOG.parent.mkdir(parents=True, exist_ok=True)
    n = today_count()
    cap = max_per_day()
    written = 0
    for it in items:
        if cap and n + written >= cap:
            break
        rec = {**it, "ts": time.time(), "source": "explorer"}
        with BACKLOG.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        written += 1
    return written, f"写入 {written} 条（今日 {n + written}/{cap or '不限量'}）"


def main() -> int:
    import argparse
    ap = argparse.ArgumentParser(prog="explorer")
    ap.add_argument("--limit", type=int, default=0, help="0 = 用限额面板的值")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--rules", action="store_true", help="只列规则名")
    ap.add_argument("--promote", action="store_true", help="准入并入账")
    ap.add_argument("--write", action="store_true",
                    help="把结果写进 backlog.jsonl（默认不写）")
    ap.add_argument("--topic", default="_idle")
    a = ap.parse_args()
    if a.rules:
        print("untested / swallowed / duplicate / docs-drift / topic-retro / reuse")
        return 0
    if a.promote:
        rc, msg = promote(a.topic, 1)
        print(msg)
        return rc
    items = collect(a.limit)
    if a.dry_run:
        print(json.dumps(items, ensure_ascii=False, indent=2))
        return 0
    if not a.write:
        # 默认**不落盘**。backlog 是一个没有消费者的持久化队列：
        # 实测 2026-10-30 20:51:30 写入 5 条，到 2026-11-01 21:00（48 小时）零推进，
        # 而 `~/topics/*/queue/` 全空、没有任何 service 跑 `--promote`。
        # 「想了一堆然后堆积不动」就是它。
        #
        # 规则结果应该**当轮消费**（进 `idle.explore_report()` 的候选），
        # 而不是排队等一个不存在的消费者。真要留档，用 `--write` 显式写。
        print(f"找到 {len(items)} 条（默认不写 backlog，需要留档加 --write）")
        for it in items:
            mark = "" if it.get("actionable") else "  [无判据，不可落地]"
            print(f"  [{it['rule']}] {it['problem'][:60]}{mark}")
        return 0
    n, msg = write_backlog(items)
    print(msg)
    for it in items[:n]:
        print(f"  [{it['rule']}] {it['problem'][:60]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
