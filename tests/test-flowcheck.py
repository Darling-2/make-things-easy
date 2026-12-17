#!/usr/bin/env python3
"""flow-check：**哪一阶段的哪条契约破了**，要能指出来。

为什么单独测：这个脚本的用途就是"不信日志，只看磁盘证据"。它自己错了，
比没有它更糟——你会拿着错的结论去修一个没坏的地方。

两条断言是核心：
  · 一次完整的尝试 → 全绿；
  · 一次缺产物/缺裁决/缺档案的尝试 → 恰好那几条红，别的不能跟着红
    （误报会让人把注意力花在没坏的地方）。
"""
from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

STACK = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(STACK / "src"))
sys.path.insert(0, str(STACK / "scripts"))

# `flow-check.py` 带连字符，**不能** `import flow_check`——这正是
# `explorer._import_recipe()` 里那件事的另一面：脚本名不等于模块名。
import importlib.util  # noqa: E402

_spec = importlib.util.spec_from_file_location(
    "flow_check", STACK / "scripts" / "flow-check.py")
FC = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(FC)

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


def w(p: Path, obj) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")


tmp = Path(tempfile.mkdtemp(prefix="flowchk-"))
_real = (FC.ATTEMPTS, FC.ARCHIVE, FC.LIFE)
FC.ATTEMPTS, FC.ARCHIVE, FC.LIFE = tmp / "attempts", tmp / "archive", tmp
try:
    # ── 一次完整、成功的尝试 ──
    good = FC.ATTEMPTS / "20260101-000000"
    w(good / "proposal.json", {"kind": "code", "targets": [
        {"dest": "tests/t.py", "artifact": "t.py"}]})
    (good / "impl_output.txt").write_text("rc=0\nmodel=m\n\n做完了\n", encoding="utf-8")
    (good / "model.txt").write_text("impl-model", encoding="utf-8")
    (good / "artifact").mkdir(parents=True, exist_ok=True)
    (good / "artifact" / "t.py").write_text("print(1)\n", encoding="utf-8")
    w(good / "verdict.json", {"verdict": "pass", "auditor_family": "qwen"})
    w(FC.LIFE / "canary-last.json",
      [{"id": "core", "ok": True}, {"id": "invariants", "ok": True}])

    # ── 一次断在实现阶段的尝试：产物没出现、没有裁决、档案里也没记 ──
    bad = FC.ATTEMPTS / "20260101-000001"
    w(bad / "proposal.json", {"kind": "code", "targets": [
        {"dest": "tests/x.py", "artifact": "test-gen-x.py"}]})
    (bad / "impl_output.txt").write_text("rc=124\nmodel=m\n\n超时\n", encoding="utf-8")

    # ── 档案：好的那条记全，坏的那条不记 ──
    arc = FC.ARCHIVE / "2026-01-01.jsonl"
    arc.parent.mkdir(parents=True, exist_ok=True)
    arc.write_text(json.dumps({
        "attempt": "20260101-000000", "kind": "code", "verdict": "pass",
        "integrated": True, "finding": "untested-abc",
        "finding_title": "x 没有测试覆盖", "why_not": None,
    }, ensure_ascii=False) + "\n", encoding="utf-8")

    rows_good = FC.check_attempt("20260101-000000", {"attempt": "20260101-000000",
                                                    "kind": "code",
                                                    "verdict": "pass",
                                                    "integrated": True,
                                                    "finding": "untested-abc",
                                                    "finding_title": "x 没有测试覆盖"})
    check("完整的一次 → 全绿", all(ok for _, ok, _ in rows_good),
          str([(s, w_) for s, ok, w_ in rows_good if not ok]))

    rows_bad = FC.check_attempt("20260101-000001", {})
    bads = {s for s, ok, _ in rows_bad if not ok}
    check("缺产物被指出来", "② implement" in bads, str(bads))
    check("缺裁决被指出来", "③ audit" in bads, str(bads))
    check("缺档案被指出来", "④ integrate" in bads, str(bads))
    check("propose 阶段不该跟着红（它其实好好的）",
          "① propose" not in bads, str(bads))
    check("超时（rc=124）在说明里可见",
          any("rc=124" in w_ for _, ok, w_ in rows_bad if not ok),
          str([w_ for _, ok, w_ in rows_bad if not ok]))

    # ── 档案读取：坏行不能让整个脚本崩 ──
    arc.write_text(arc.read_text(encoding="utf-8") + "{坏 JSON\n", encoding="utf-8")
    got = FC._archive_rows()
    check("档案里有坏行也不崩，好的那条仍然读得到",
          "20260101-000000" in got, str(list(got)[:3]))
finally:
    FC.ATTEMPTS, FC.ARCHIVE, FC.LIFE = _real
    import shutil
    shutil.rmtree(tmp, ignore_errors=True)

print("\n" + "=" * 50)
print(f"通过 {P} / 失败 {F}")
if F:
    print("失败项：" + ", ".join(FAILED))
    sys.exit(1)
print("全部通过")
