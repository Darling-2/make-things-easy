#!/usr/bin/env python3
"""工作区卫生档案与终审注入的正反用例。

为什么单独测：五类长期失控的第二道防线（2026-11-15）是"系统自己建的
每个项目，终审前都拿到机器扫出的确定性卫生档案"。闸门必须自带负向
测试——喂干净工作区必须零发现（误报会毁掉档案的可信度），喂病灶必须
逐项点名（漏报 = 终审在不知情时替重复实现背书）。
"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path

STACK = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(STACK / "src"))
sys.path.insert(0, str(STACK / "scripts"))

from agent_stack.flow import final_review as FIN  # noqa: E402
from agent_stack.ops import hygiene as OH  # noqa: E402
import docscheck  # noqa: E402  兼容薄壳（STACK 指向断言在 test-autonomy-hardening）
import hygiene  # noqa: E402  仓库级周检（css_overlap 等）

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


def _dup_body(tag: str) -> str:
    # ≥40 节点的真实逻辑；tag 只进函数名（名字不是指纹的一部分）
    return f'''
def worker_{tag}(items, cfg):
    total = 0
    for it in items:
        if it.get("kind") == cfg["kind"]:
            total += it["weight"] * cfg["factor"]
        elif it.get("kind") == "skip":
            continue
        else:
            total += 1
    if total > cfg["cap"]:
        total = cfg["cap"]
    for extra in cfg.get("extras", []):
        total += extra
    if not items:
        total = -1
    return {{"total": total, "kind": cfg["kind"], "cap": cfg["cap"],
            "n": len(items)}}
'''


# ── 1. 干净工作区 → 零发现 ──────────────────────────────────
with tempfile.TemporaryDirectory() as td:
    ws = Path(td)
    (ws / "app.py").write_text("def run():\n    return 1\n", encoding="utf-8")
    rep = OH.scan_workspace(ws)
    check("干净工作区 → 无重复/零引用/文档失效",
          not (rep["dup_groups"] or rep["dead_candidates"]
               or rep["stale_doc_paths"]), str(rep))
    check("干净工作区 → 档案节为空串（材料不掺噪音）",
          OH.workspace_section(ws) == "")

# ── 2. 病灶工作区 → 逐项点名 ────────────────────────────────
with tempfile.TemporaryDirectory() as td:
    ws = Path(td)
    (ws / "pkg_a.py").write_text(_dup_body("a"), encoding="utf-8")
    (ws / "pkg_b.py").write_text(_dup_body("b"), encoding="utf-8")
    (ws / "orphan.py").write_text(
        "def orphan_helper(x):\n    return x * 2\n", encoding="utf-8")
    (ws / "docs").mkdir()
    (ws / "docs" / "guide.md").write_text(
        "用法见：`scripts/missing_tool.py`\n", encoding="utf-8")

    rep = OH.scan_workspace(ws)
    check("逐字重复被点名（跨文件一组）",
          len(rep["dup_groups"]) == 1 and rep["dup_groups"][0]["count"] == 2,
          str(rep["dup_groups"]))
    check("零引用候选被点名（orphan_helper）",
          any(d["name"] == "orphan_helper" for d in rep["dead_candidates"]),
          str(rep["dead_candidates"]))
    check("文档失效被点名（scripts/missing_tool.py）",
          len(rep["stale_doc_paths"]) == 1, str(rep["stale_doc_paths"]))

    sec = OH.workspace_section(ws)
    check("档案节带标题与 duplication 口径",
          "确定性卫生扫描" in sec and "duplication" in sec, sec[:200])
    check("档案节教终审怎么对待发现（放行要说明）",
          "reasons" in sec, sec[-200:])

    # ── 3. 终审材料真的拿到档案 + 判据同步 ──────────────────
    material = FIN.build_material(topic="t-hygiene", goal="验证卫生档案注入",
                                  workspace=ws, merged=["pkg_a.py"])
    check("终审材料含确定性卫生档案节", "确定性卫生扫描" in material)
    check("终审判据已是六件事（含卫生事项）",
          "终审要回答的六件事" in material and "duplication" in material)
    # 干净工作区的终审材料不带这一节（省预算、不掺噪音）
    with tempfile.TemporaryDirectory() as td2:
        clean = Path(td2)
        (clean / "app.py").write_text("x = 1\n", encoding="utf-8")
        m2 = FIN.build_material(topic="t-clean", goal="g", workspace=clean)
        # 干净工作区没有档案节的**正文**（标题带统计数字）；判据文字里
        # 会提到"确定性卫生扫描"四个字（引导终审关注该节），所以这里
        # 断言的是带数字的标题，不是短语本身。
        check("干净工作区 → 终审材料无档案节正文（但判据仍是六件事）",
              "确定性卫生扫描（机器扫出来的" not in m2
              and "终审要回答的六件事" in m2)

# ── 4. docscheck 兼容薄壳转发旧名（旧导入方一行不用改）──────
check("薄壳 STACK 指向仓库根", docscheck.STACK.resolve() == STACK.resolve())
check("薄壳转发 docs_mismatches / stale_doc_paths / stale_source_docs / "
      "orphan_docs / main",
      all(callable(getattr(docscheck, n, None))
          for n in ("docs_mismatches", "stale_doc_paths",
                    "stale_source_docs", "orphan_docs", "main")))
check("核心模块在 src 层（src 不反向 import scripts 的前提）",
      (STACK / "src" / "agent_stack" / "ops" / "docscheck.py").is_file()
      and (STACK / "src" / "agent_stack" / "ops" / "hygiene.py").is_file())

# ── 4b. gitignored 本机配置的文档引用不误报（干净 checkout 必过）──
with tempfile.TemporaryDirectory() as td:
    ws = Path(td)
    (ws / "config").mkdir()
    (ws / "config" / "agents.example.json").write_text("{}\n", encoding="utf-8")
    (ws / "docs").mkdir()
    (ws / "docs" / "setup.md").write_text(
        "复制 `config/agents.example.json` 为 `config/agents.json`；"
        "另见 `config/ghost.json`\n",
        encoding="utf-8")
    found = docscheck.stale_doc_paths(20, stack=ws)
    titles = [r["title"] for r in found]
    check("有 example 模板的本机配置不算失效引用",
          not any("config/agents.json" in t for t in titles), str(titles))
    check("无 example 模板的 config 引用仍被点名",
          any("config/ghost.json" in t for t in titles), str(titles))

# ── 4c. Windows 控制台编码下入口闸门不因中文输出崩溃 ─────────
_cp = {**os.environ, "PYTHONIOENCODING": "cp1252", "PYTHONUTF8": "0"}
_r = subprocess.run(
    [sys.executable, str(STACK / "scripts" / "entrypoint-check.py")],
    capture_output=True, text=True, timeout=60, env=_cp)
check("PYTHONIOENCODING=cp1252 时 entrypoint-check 仍通过（不 UnicodeEncodeError）",
      _r.returncode == 0 and "入口清单一致" in _r.stdout,
      f"rc={_r.returncode} err={_r.stderr[-200:]}")

# ── 5. 测试目录豁免零引用提名（runner 按约定发现它们）────────
with tempfile.TemporaryDirectory() as td:
    ws = Path(td)
    tdir = ws / "tests"
    tdir.mkdir()
    (tdir / "test_thing.py").write_text(
        "class ThingTest:\n"
        "    def test_never_referenced_by_name(self):\n"
        "        assert 1 == 1\n",
        encoding="utf-8")
    (ws / "app.py").write_text("x = 1\n", encoding="utf-8")
    rep = OH.scan_workspace(ws)
    check("tests/ 下的类不被零引用提名", not rep["dead_candidates"],
          str(rep["dead_candidates"]))

# ── 6. scripts/hygiene.py 仓库级 css_overlap：空变量页不得除零 ─────
with tempfile.TemporaryDirectory() as td:
    dash = Path(td) / "dashboard"
    dash.mkdir()
    (dash / "a.html").write_text(
        "<style>:root{--a:1;--b:2;--c:3;}</style>", encoding="utf-8")
    (dash / "b.html").write_text(
        "<div>uses shared stylesheet</div>", encoding="utf-8")
    check("空 CSS 变量页不触发 ZeroDivisionError",
          hygiene.css_overlap(Path(td)) == [])
    (dash / "c.html").write_text(
        "<style>:root{--a:1;--b:2;}</style>", encoding="utf-8")
    check("非空页面重合度仍按较小集合计算",
          any("a.html" in r["pair"] and "c.html" in r["pair"]
              for r in hygiene.css_overlap(Path(td))))
    (dash / "d.html").write_text(
        "<style>:root{--a:9;--b:9;--c:9;}</style>", encoding="utf-8")
    pairs = [r["pair"] for r in hygiene.css_overlap(Path(td))]
    check("同名不同值不算重合（各页主题差异不是抄袭）",
          not any("d.html" in p for p in pairs), str(pairs))

print("\n" + "=" * 50)
print(f"通过 {P} / 失败 {F}")
if F:
    print("失败项：" + ", ".join(FAILED))
    sys.exit(1)
print("全部通过")
