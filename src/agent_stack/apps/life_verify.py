"""冻结区判定、回归基线/金丝雀、成功回忆与产物验证（自 scripts/life.py 拆出）。"""

from __future__ import annotations

import argparse
import fnmatch
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, date
from pathlib import Path

from agent_stack.apps.life_runtime import host as _H


def _norm_rel(p: str) -> str:
    """仓库内相对路径归一。

    **只剥 `./` 前缀，不能写 `.lstrip("./")`**：lstrip 剥的是字符集合，
    会把开头的点一起吃掉，`./.git/hooks/pre-commit` → `git/hooks/pre-commit`，
    于是冻结区里的 `.git/hooks/**` 永远匹配不上。`flow/plan_check.norm_rel`
    是同一份逻辑（life 这里保留本地实现，避免模块级拉起 flow）。
    """
    s = str(p or "").strip().replace("\\", "/")
    while s.startswith("./"):
        s = s[2:]
    return s.lstrip("/")


def frozen_hit(targets: list[dict]) -> list[str]:
    """提案的目标是否触碰冻结区。返回命中的条目（空 = 可以动）。

    冻结区是"系统自证与自保的支点"：冻结清单本身、动作白名单、
    独立恢复路径、不变量测试、回归基线本体、git 钩子。
    允许自主循环改这些，等于让被审计者修改审计标准——I5/I11/I13 会同时失效。

    匹配用 fnmatch，支持 `tests/invariants-*.py` 这种通配。
    """
    try:
        d = json.loads(_H().FROZEN.read_text(encoding="utf-8"))
        pats = [str(x) for x in (d.get("frozen") or [])]
    except Exception:  # noqa: BLE001  # noqa: swallow（冻结清单读不到返回空清单不拦改动，回归门控仍在）
        return []          # 没有清单就不拦（宁可放行也不误伤，回归门控仍在）
    if not pats:
        return []
    hits: list[str] = []
    for t in targets or []:
        dest = _H()._norm_rel(t.get("dest") or "")
        if not dest:
            continue
        for pat in pats:
            if fnmatch.fnmatch(dest, pat) or dest == pat:
                hits.append(dest)
                break
    return hits


def canary_snapshot(out: Path | None = None) -> dict:
    """跑一遍金丝雀，返回 {id: ok}。给回归门控当"改动前"的对照。

    为什么要快照而不是用存好的基线：门控要回答的是**这次改动有没有弄坏东西**，
    也就是"改动前后有没有差别"。拿三天前存的基线比，等于把期间任何一次
    抖动都算到这次改动头上——实测 2026-11-02 06:17：一次 `verdict=pass
    conf=0.95` 的改动被判「金丝雀退化：invariants（rc=1）」回滚，而同一个
    文件放回去跑 `canary check` 是 8/8 全过。`invariants` 本来就依赖运行时
    状态（调度器/总线/委派文件），并发时偶尔会抖。

    读结果走 `JsonState`（`life` 的 JSON 读写有硬上限，
    见 test-layering L2）。
    """
    tgt = out or _H().PRE_CANARY
    try:
        _H().PEXEC.run([sys.executable, str(_H().STACK / "scripts" / "canary.py"),
                   "snapshot", "--out", str(tgt)],
                  capture_output=True, text=True, timeout=300, cwd=str(_H().STACK))
        rows = _H().PSTATE.JsonState(tgt.parent).read(tgt.name, [])
    except Exception:  # noqa: BLE001  # noqa: swallow（快照拿不到就走老路）
        return {}
    if not isinstance(rows, list):
        return {}
    return {str(r.get("id")): bool(r.get("ok")) for r in rows if isinstance(r, dict)}


def regression_gate(applied: list[str], pre: dict | None = None) -> tuple[bool, str]:
    """held-out gate：核心测试必须 0 失败，且通过数不低于基线。

    为什么是 test-core 而不是随便跑点什么：它是**独立于被改代码**的确定性
    断言集（107 条），同一输入永远同一结果。这正是 RSI 综述说的"外部可验证
    信号"，比模型自评可靠一个量级。

    只对代码类改动生效——改文档跑测试没有意义，只会拖慢。
    """
    if not any(str(a).startswith(_H().CODE_PATHS) for a in applied):
        return True, "只改文档/配置段，跳过回归"

    # 防递归：test-core 里有测 regression_gate 的用例，如果它真的去跑
    # test-core，就是无限自我调用（实测过一次：几十个 python 进程把负载顶到 2+）。
    # 用环境变量标出"我是被门控拉起的"，内层直接跳过。
    if os.environ.get("LIFE_IN_REGRESSION") == "1":
        return True, "嵌套调用，跳过（防递归）"

    t = _H().STACK / "tests" / "test-core.py"
    if not t.exists():
        return True, "没有 test-core，跳过回归"
    ok, why, passed = _H().LIFEREG.run_test_core(_H().STACK, t)
    if not ok:
        return False, why

    # **特权不变量进合并前的门**，不能只在 functest 里事后跑。
    #
    # 这套系统会自己改自己：如果某轮把 priv-exec / 沙箱 / 白名单的**行为**改松了，
    # 而这条只在事后测试里才发现，那中间这些改动已经**自主合并**进主线了。
    # 冻结区（frozen.json）挡得住"直接改那几个文件"，挡不住"改了别的文件
    # 之后特权路径的行为变了"——只有行为断言挡得住。所以它和 test-core 同级。
    ok, why = _H().LIFEREG.check_privilege_invariants(
        _H().STACK, _H().STACK / "tests" / "invariants-privilege.py")
    if not ok:
        return False, why

    base = int((_H().load_state().get(_H().BASELINE_KEY) or 0))
    ok, why = _H().baseline_ok(passed, base)
    if not ok:
        return False, why

    # 金丝雀：test-core 只测纯逻辑，覆盖不到"命令还能不能跑"。
    #
    # **退化 = 改动前通过、改动后失败**，不是"改动后 vs 存好的基线"。
    # 前者是"这次改动弄坏了什么"，后者是"现在和三天前不一样"——后者会把
    # 期间任何一次抖动都记在这次改动头上，而这条链路本来就窄，被抖掉一次
    # 就等于一整轮白跑。
    post = _H().canary_snapshot()
    return _H().LIFEREG.canary_gate(pre, post, passed, base, stack=_H().STACK)


def baseline_ok(passed: int, base: int) -> tuple[bool, str]:
    """通过数是否可接受。抽成纯函数是为了能在 test-core 里测它——
    直接在 test-core 里调 regression_gate 会触发"测试跑测试"的递归。

    **为什么要容差**：test-core 的通过数不是常数。`test_diagnosis` 测的是
    `docs_mismatches()`，它会扫 `docs/*.md`，加/删文档会改变条目数。
    实测：加 4 篇文档后 147 → 149，连续三次稳定在 149，即漂移量 ≈ 2。
    没有容差的话，基线一旦更新到当前值，改一次文档就会造成假失败。

    容差只放宽"少了几条"，**不放宽"有失败"**——失败数由调用方硬性要求为 0。
    少 6 条以上仍然报错：那更可能是测试被删掉，而不是文档漂移。
    """
    TOLERANCE = 5
    if not base:
        return True, ""
    if passed < base - TOLERANCE:
        return False, (f"通过数从 {base} 降到 {passed}（少 {base - passed} 条，"
                       f"超过容差 {TOLERANCE}，疑似测试被删）")
    if passed < base:
        return True, f"通过数 {passed} 略低于基线 {base}（在容差 {TOLERANCE} 内，按文档漂移处理）"
    return True, ""


def record_baseline() -> None:
    """落地成功后更新回归基线。"""
    if os.environ.get("LIFE_IN_REGRESSION") == "1":
        return
    t = _H().STACK / "tests" / "test-core.py"
    if not t.exists():
        return
    try:
        r = _H().PEXEC.run([sys.executable, str(t)], capture_output=True,
                           text=True, timeout=300, cwd=str(_H().STACK),
                           env={**os.environ, "LIFE_IN_REGRESSION": "1"})
        m = re.search(r"通过 (\d+) / 失败 (\d+)", (r.stdout or "") + (r.stderr or ""))
        if m and int(m.group(2)) == 0:
            st = _H().load_state()
            st[_H().BASELINE_KEY] = int(m.group(1))
            _H().save_state(st)
    except Exception:  # noqa: BLE001  # noqa: swallow（基线数字抓不到就这一轮不更新，下一轮再写）
        pass


def remember_success(prop: dict, applied: list[str], aid: str) -> None:
    try:
        _H().MEMORY.mkdir(parents=True, exist_ok=True)
        rec = {
            "at": _H().now(), "attempt": aid,
            "problem": (prop.get("problem") or "")[:200],
            "action": (prop.get("action") or "")[:600],
            "verify_commands": prop.get("verify_commands") or [],
            "files": applied,
        }
        f = _H().MEMORY / "procedural.jsonl"
        with f.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        # 只留最近 200 条：记忆也要有界，否则检索会退化成噪声
        lines = f.read_text(encoding="utf-8").splitlines()[-200:]
        f.write_text("\n".join(lines) + "\n", encoding="utf-8")
    except Exception:  # noqa: BLE001  # noqa: swallow（经验记不上就少一条记忆，不影响本轮结论）
        pass


def _tokens_loose(text: str) -> set[str]:
    """宽分词：中文按 2 字切片，英文按单词。只给"检索过往经验"用。

    和 `_tokens` 分开是因为两者最优阈值不同：
      · `drifted()` 要**准**——误判"跑偏"会让模型白跑一轮；
      · `recall_similar()` 要**全**——漏掉有用经验要重新设计一遍，比多给一条
        无关建议贵得多。
    """
    t = str(text or "").lower()
    words = set(re.findall(r"[a-z][a-z0-9_-]{2,}", t))
    zh = re.sub(r"[^\u4e00-\u9fff]", "", t)
    grams = {zh[i:i + 2] for i in range(max(0, len(zh) - 1))}
    return words | grams


def recall_similar(problem: str, k: int = 3) -> str:
    """两路检索：成功过的方法（procedural）+ 历史会话原文（FTS5）。

    原来只有第一路，它只回答"以前怎么做的"；回答不了"上次怎么失败的、
    报了什么错、试过哪几条路"——而后者对写提案更有用。
    第二路直接走 Hermes 已建好的 `messages_fts` / `messages_fts_trigram`
    （跨所有 profile，因为任务线执行者跑在 worker 下），只读、失败即降级。
    """
    parts: list[str] = []
    try:
        parts.append(_H()._recall_procedural(problem, k))
    except Exception:  # noqa: BLE001  # noqa: swallow（一路失败不影响另一路）
        pass
    try:
        import recall_fts
        parts.append(recall_fts.as_context(problem, k=k))
    except Exception:  # noqa: BLE001  # noqa: swallow（FTS 不可用就只用第一路）
        pass
    return "".join(p for p in parts if p)


def _recall_procedural(problem: str, k: int = 3) -> str:
    """检索过去做成的类似改动。没有就返回空串。

    用**更宽的分词**（2 字切片）而不是 `_tokens` 的 3 字切片。
    原因：3 字切片的严格度是为 `drifted()` 服务的——那里误判"跑偏"会让模型
    白跑一轮，代价高。而这里是**给建议**，多给一条无关经验的代价只是多几十个
    token，漏掉一条有用经验的代价是重新设计一遍。两个场景的最优阈值不同，
    所以分成两套，不要为了"统一"把召回率压死。
    """
    f = _H().MEMORY / "procedural.jsonl"
    if not f.exists():
        return ""
    want = _H()._tokens_loose(problem)
    if not want:
        return ""
    scored = []
    try:
        for line in f.read_text(encoding="utf-8").splitlines():
            try:
                r = json.loads(line)
            except Exception:  # noqa: BLE001  # noqa: swallow（经验库里的坏行跳过，其余照样参与打分）
                continue
            have = _H()._tokens_loose((r.get("problem") or "") + " " + (r.get("action") or ""))
            overlap = len(want & have)
            if overlap >= 2:
                scored.append((overlap, r))
    except Exception:  # noqa: BLE001  # noqa: swallow（经验库整体读坏返回空串，本轮不注入历史经验）
        return ""
    if not scored:
        return ""
    scored.sort(key=lambda x: -x[0])
    out = ["## 过去做成的类似改动（照这个思路，不要重新设计）"]
    for _, r in scored[:k]:
        out.append(f"- 问题：{(r.get('problem') or '')[:90]}")
        out.append(f"  做法：{(r.get('action') or '')[:160]}")
        vc = r.get("verify_commands") or []
        if vc:
            out.append(f"  当时用它验证：{str(vc[0])[:100]}")
    return "\n".join(out) + "\n"


def count_asserts(src: str) -> int:
    """数一个 Python 测试里有多少个"**能让它失败**"的构造。

    为什么需要：`python3 tests/x.py` 的退出码只反映"有没有抛异常"。一个
    只有 `print()` 的文件永远返回 0——它能通过任何"跑一下这个文件"的验证，
    却什么都没证明。实测 2026-11-02 06:47：落地了一个 `test-gen-hops_of.py`，
    内容是「调用一次、打印结果」，零断言，而验收命令正是 `python3 它`，
    于是 rc=0、"验证通过"。

    数的四类（仓库里实际用到的写法都在内）：
      · `assert x`                     —— 最直接
      · `raise ...`                    —— 显式失败
      · `sys.exit(n)` / `exit(n)`      —— 手写退出码（仓库惯例）
      · 调 `check(...)` / `expect(...)`——仓库测试的通用断言助手

    用 AST 数，不数文本：注释里写个 `assert` 不该算。
    """
    import ast as _ast
    try:
        tree = _ast.parse(src)
    except SyntaxError:
        return 0
    n = 0
    for node in _ast.walk(tree):
        if isinstance(node, (_ast.Assert, _ast.Raise)):
            n += 1
            continue
        if not isinstance(node, _ast.Call):
            continue
        f = node.func
        name = getattr(f, "attr", None) or getattr(f, "id", None) or ""
        if name in ("check", "expect", "require", "fail"):
            n += 1
        elif name in ("exit", "_exit"):
            n += 1
    return n


def _check_python_artifact(src: Path, name: str, dest: str, probs: list[str]) -> None:
    r = _H().PEXEC.run([sys.executable, "-m", "py_compile", str(src)],
                  capture_output=True, text=True, timeout=30)
    if r.returncode != 0:
        probs.append(f"{name}: Python 语法错误 → {(r.stderr or '')[:120]}")
    elif dest.replace("\\", "/").startswith("tests/") or "/tests/" in dest:
        # **测试文件必须真能失败。**
        # 语法过了不代表它是测试：只有 print 的文件永远返回 0，
        # 能通过任何"跑一下这个文件"的验证，却什么都没证明。
        # 实测 2026-11-02 06:47 落地过一份零断言的 test-gen-*.py。
        _n = _H().count_asserts(src.read_text(encoding="utf-8", errors="replace"))
        if _n < _H().MIN_ASSERTS:
            probs.append(
                f"{name}: 测试里只有 {_n} 处断言（至少要 {_H().MIN_ASSERTS} 处）。"
                f"`python3 它` 只反映有没有抛异常——只有 print 的文件永远返回 0，"
                f"什么都没证明。用 assert / sys.exit(1) / check(...) 写真实断言。")


def _verify_artifact_ext(src: Path, name: str, dest: str, probs: list[str]) -> None:
    ext = src.suffix.lower()
    try:
        if ext == ".py":
            _H()._check_python_artifact(src, name, dest, probs)
        elif ext == ".sh":
            r = _H().PEXEC.run(["bash", "-n", str(src)],
                          capture_output=True, text=True, timeout=30)
            if r.returncode != 0:
                probs.append(f"{name}: Shell 语法错误 → {(r.stderr or '')[:120]}")
        elif ext == ".json":
            json.loads(src.read_text(encoding="utf-8"))
        elif ext in (".yaml", ".yml"):
            import yaml as _yaml
            _yaml.safe_load(src.read_text(encoding="utf-8"))
        elif ext in (".md", ".txt"):
            if src.stat().st_size == 0:
                probs.append(f"{name}: 空文件")
        else:
            probs.append(f"{name}: 未预期的文件类型 {ext}，拒绝自动集成")
    except Exception as exc:  # noqa: BLE001
        probs.append(f"{name}: 解析失败 → {type(exc).__name__}: {str(exc)[:100]}")


def _verify_dest_safety(dest: str, probs: list[str]) -> None:
    # 路径安全检查：解析后的真实路径必须在白名单里（防 ../ 穿越）
    try:
        target = _H().resolve_dest(dest)
        if target is None:
            probs.append(f"{dest}: 目标路径不在允许范围（可能路径穿越或未授权）")
        elif dest.startswith("~/"):
            if not str(target.resolve()).startswith(str(_H().HERMES.resolve())):
                probs.append(f"{dest}: 绝对目标越界")
        else:
            base = target.resolve()
            if not any(str(base).startswith(str((_H().STACK / p).resolve()))
                       for p in _H().cfg()["allowed_paths"]):
                probs.append(f"{dest}: 解析后路径不在白名单（可能路径穿越）")
    except Exception:  # noqa: BLE001
        probs.append(f"{dest}: 路径解析失败")


def verify_artifacts(proposal: dict, aid: str) -> tuple[bool, list[str]]:
    """确定性检查：语法/格式/类型。过不了就不许集成。

    为什么不能只靠模型审计：实测过一份"关键词齐全但内容全错"的产物拿到
    pass 1.0。模型审计适合判断"意思对不对"，不适合证明"能不能跑"。
    语法和格式这类事必须用编译器/解析器，不能用模型。
    """
    probs: list[str] = []
    art = _H().ATTEMPTS / aid / "artifact"
    for t in proposal.get("targets") or []:
        name = t.get("artifact") or ""
        dest = t.get("dest") or ""
        src = art / name
        if not src.is_file():
            probs.append(f"{name}: 产物不存在")
            continue
        if src.is_symlink():
            probs.append(f"{name}: 产物是符号链接，拒绝")
            continue
        try:
            head = src.read_bytes()[:4096]
            if b"\x00" in head:
                probs.append(f"{name}: 疑似二进制文件，拒绝")
                continue
        except Exception:  # noqa: BLE001
            probs.append(f"{name}: 读不出来")
            continue

        _H()._verify_artifact_ext(src, name, dest, probs)
        _H()._verify_dest_safety(dest, probs)
    return (not probs), probs
