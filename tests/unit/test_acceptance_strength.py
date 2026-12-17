#!/usr/bin/env python3
"""验收强度分级单测 —— 分类器四态 + 检查者材料弱验收提示 + manifest/README
透出，零模型调用。

钉住的行为（2026-11-21 第一性审计："能用"必须被运行级判据验证——
test -f 类存在性判据只证明"文件在"，是交付可信度的洞）：
  [A] acceptance_strength 四态：全存在性 → existence；全运行类 →
      behavioral；混合 → mixed；空 → none。词表口径：test/[/ls/stat
      元查询=existence，其余一律 behavioral（宁可把内容检查高估成
      behavioral，不把运行类误标成"已验证存在"）。
  [B] 检查者材料弱验收提示：existence/none/mixed → ⚠ 验收强度块
      （逻辑正确性/可用性裁定责任交给检查者）；behavioral → 无提示。
  [C] manifest.verify.acceptance 随交付走（每叶强度）+ README ⚠ 行
      （叶树回收 + 弱验收单元清单）。

fresh tempfile + 显式 store root；全程零真模型调用。
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "src"))

os.environ.setdefault("AGENT_STACK_TEST", "1")
_HOME = tempfile.mkdtemp(prefix="as-home-")
os.environ["AGENT_STACK_HOME"] = _HOME
os.environ["AGENT_STACK_TOPICS"] = str(Path(_HOME) / "topics")

from agent_stack.contracts import Workstream, WorkstreamState  # noqa: E402
from agent_stack.flow import deliverables as DLV  # noqa: E402
from agent_stack.flow.unit_acceptance import acceptance_strength  # noqa: E402
from agent_stack.flow.unit_runner import UnitContext  # noqa: E402
from agent_stack.flow.workstream import WorkUnit  # noqa: E402
from agent_stack.store.topic import TopicStore, tag_for  # noqa: E402

_ok = 0
_bad: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> bool:
    global _ok
    if cond:
        _ok += 1
        print(f"  ✓ {name}")
    else:
        _bad.append(name)
        print(f"  ✗ {name}　{detail}")
    return bool(cond)


def summary() -> int:  # noqa: dup（验收强度断言格式与通用套件刻意不同形）
    verdict = "，".join(_bad) if _bad else "无"
    print("\n[验收强度] 通过 %d，失败 %d：%s" % (_ok, len(_bad), verdict))
    return 1 if _bad else 0


def sect_a() -> None:
    print("\n[A] 分类器四态")
    check("全存在性 → existence",
          acceptance_strength(["test -f x.py", "[ -d d ]", "ls x"]) ==
          "existence", "")
    check("全运行类 → behavioral",
          acceptance_strength(["pytest -v x_test.py", "curl -fsS http://x"]) ==
          "behavioral", "")
    check("混合 → mixed",
          acceptance_strength(["test -f x.py", "pytest -v t.py"]) == "mixed",
          "")
    check("空 → none", acceptance_strength([]) == "none"
          and acceptance_strength(None) == "none", "")
    check("grep -q 内容检查归 behavioral（不误标存在性）",
          acceptance_strength(["grep -q 'pattern' x.md"]) == "behavioral", "")
    check("纯文档单元 existence 合法（弱=知情不硬拒）",
          acceptance_strength(["test -f docs/deploy.md"]) == "existence", "")


def sect_b() -> None:
    print("\n[B] 检查者材料弱验收提示")
    store = TopicStore()
    store.create("as-b", "验收强度测试", tag_for("human", submitted_by="as"))
    wt = Path(tempfile.mkdtemp(prefix="as-b-wt-"))
    (wt / "x.py").write_text("print(1)\n", encoding="utf-8")

    def material_for(verify):
        ws = Workstream(id="", topic="as-b", part="p", agent="executor",
                        goal="g", write_set=["x.py"], verify_commands=list(verify))
        return WorkUnit(ws=ws, agent=None, store=store, worktree=wt,
                        topic="as-b").material()

    weak = material_for(["test -f x.py"])
    check("existence → ⚠ 验收强度块（裁定责任交给检查者）",
          "验收强度" in weak and "存在性" in weak
          and "不构成放行理由" in weak, weak[-260:])
    none_m = material_for([])
    check("none → 提示（无验收命令）",
          "验收强度" in none_m and "无验收命令" in none_m, none_m[-200:])
    strong = material_for(["pytest -v t.py"])
    check("behavioral → 无提示（零噪音）",
          "验收强度" not in strong, strong[-200:])


def sect_c() -> None:
    print("\n[C] manifest/README 透出")
    store = TopicStore()
    store.create("as-c", "透出测试", tag_for("human", submitted_by="as"))
    (store.dir("as-c") / "workspace").mkdir(parents=True, exist_ok=True)
    wt = Path(tempfile.mkdtemp(prefix="as-c-wt-"))
    (wt / "svc.py").write_text("print(1)\n", encoding="utf-8")
    store.save_workstreams("as-c", [Workstream(
        id="ws1", topic="as-c", part="svc", agent="executor", goal="g",
        write_set=["svc.py"], verify_commands=["test -f svc.py"],
        state=WorkstreamState.BLOCKED.value, worktree=str(wt), unit_id="u1")])
    m = DLV.collect(store, "as-c")
    acc = ((m or {}).get("verify") or {}).get("acceptance") or {}
    check("manifest.verify.acceptance 每叶强度",
          acc.get("ws1") == "existence", str(acc))
    readme = (DLV.delivery_dir("as-c") / "README.md").read_text(
        encoding="utf-8")
    check("README ⚠ 弱验收行", "验收强度" in readme
          and "existence" in readme, readme[-300:])
    check("README ⚠ 叶树回收行", "叶树回收" in readme
          and "merged=false" in readme, readme[-300:])


def main() -> int:
    sect_a()
    sect_b()
    sect_c()
    return summary()


if __name__ == "__main__":
    sys.exit(main())
