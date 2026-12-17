#!/usr/bin/env python3
"""交付物集中地的回归：每项目一个文件夹（README/报告/产物/manifest）。

钉住的四件事
------------
A collect：产物副本 + 报告副本 + manifest（字节数/sha256）+ README
B 目录写集、流水文件、越界路径：目录递归收；progress.jsonl/.gitkeep 不收；
  绝对/越界路径不收且不写到目录外
C 幂等：重复 collect 不炸；不再交付的旧副本会被清掉
D 索引与回填：INDEX.md 的表格不被换行/竖线打断；backfill 只补缺；审计入账

全程临时目录 + 真 git workspace + 不调模型。
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

_tmp = Path(tempfile.mkdtemp(prefix="dlv-"))
os.environ["AGENT_STACK_HOME"] = str(_tmp / "home")
os.environ["AGENT_STACK_TOPICS"] = str(_tmp / "topics")
os.environ["AGENT_STACK_DELIVERABLES"] = str(_tmp / "deliverables")

from agent_stack.contracts import TopicTag, Workstream, WorkstreamState  # noqa: E402
from agent_stack.flow import deliverables as DLV  # noqa: E402
from agent_stack.flow import workspace as WS  # noqa: E402
from agent_stack.store.topic import TopicStore  # noqa: E402

_ok = 0
_bad: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    global _ok
    if cond:
        _ok += 1
        print(f"  ✓ {name}")
    else:
        _bad.append(name)
        print(f"  ✗ {name}　{detail}")


store = TopicStore(root=_tmp / "topics")
store.create("tp1", "做一个演示工具\n第二行带 | 竖线", TopicTag())
wsdir = store.dir("tp1") / "workspace"
wsdir.mkdir(parents=True)
WS.ensure_git(wsdir)
(wsdir / "ASSEMBLY-REPORT.md").write_text("# 报告\n测试通过\n", encoding="utf-8")
(wsdir / "scripts").mkdir(exist_ok=True)
(wsdir / "scripts" / "demo.py").write_text("print('hi')\n", encoding="utf-8")
(wsdir / "docs" / "sub").mkdir(parents=True)
(wsdir / "docs" / "a.md").write_text("# A\n", encoding="utf-8")
(wsdir / "docs" / "sub" / "b.md").write_text("# B\n", encoding="utf-8")
(wsdir / "progress.jsonl").write_text('{"step":1}\n', encoding="utf-8")
(wsdir / ".gitkeep").write_text("", encoding="utf-8")
(store.dir("tp1") / "report.md").write_text(
    "# 汇总\n已完成 3 项\n", encoding="utf-8")
store.save_workstreams("tp1", [
    Workstream(id="p1", topic="tp1", goal="写 demo", agent="executor",
               write_set=["scripts/demo.py", "docs/"],
               state=WorkstreamState.SUCCEEDED.value),
    Workstream(id="p2", topic="tp1", goal="流水与坏路径", agent="executor",
               write_set=["progress.jsonl", "../evil.txt", "missing.md"],
               state=WorkstreamState.BLOCKED.value),
])
store.set_phase("tp1", "closed", closed_reason="终审通过")
audit = {"verdict": "pass", "auditor_model": "m-audit",
         "cross_family": True, "confidence": 0.91}
m = DLV.collect(store, "tp1", audit=audit)
dest = _tmp / "deliverables" / "tp1"

print("\n[A] 交付包：产物 / 报告 / 清单 / 说明")
check("manifest 生成", m is not None and (dest / "manifest.json").is_file())
check("manifest 版本 2", m.get("version") == 2, str(m.get("version")))
by_src = {f["source"]: f for f in m["files"]}
check("write_set 文件被复制", (dest / "files" / "scripts" / "demo.py").is_file())
check("目录写集递归复制",
      (dest / "files" / "docs" / "a.md").is_file()
      and (dest / "files" / "docs" / "sub" / "b.md").is_file(),
      str(list((dest / "files").rglob("*"))))
check("报告类文件被复制",
      (dest / "files" / "ASSEMBLY-REPORT.md").is_file())
check("汇总报告副本在顶层", (dest / "report.md").is_file()
      and "已完成 3 项" in (dest / "report.md").read_text(encoding="utf-8"))
check("人读说明 README.md 生成",
      (dest / "README.md").is_file()
      and "交付包" in (dest / "README.md").read_text(encoding="utf-8"))
check("每个文件有字节数与 sha256",
      all(isinstance(f.get("bytes"), int) and len(f.get("sha256") or "") == 64
          for f in m["files"]), str(m["files"])[:200])
check("两份报告都在（files/ 与顶层 report.md）",
      "ASSEMBLY-REPORT.md" in by_src and m.get("report", {}).get("path") == "report.md")
check("终审结论入 manifest", (m.get("audit") or {}).get("auditor_model") == "m-audit"
      and (m.get("audit") or {}).get("cross_family") is True, str(m.get("audit")))
check("目标与结局入账", "演示工具" in m.get("goal", "")
      and m.get("closed_reason") == "终审通过")

print("\n[B] 不该收的东西")
check("执行者流水 progress.jsonl 不收（不是交付物）",
      not (dest / "files" / "progress.jsonl").exists()
      and "progress.jsonl" not in by_src)
check(".gitkeep 不收", not (dest / "files" / ".gitkeep").exists())
check("越界路径没有写出交付目录",
      not (_tmp / "deliverables" / "evil.txt").exists()
      and not (dest.parent / "evil.txt").exists())
check("缺失/越界条目进 missing", any(
      (x.get("path") if isinstance(x, dict) else x) == "missing.md"
      for x in m.get("missing") or []), str(m.get("missing"))[:200])
check("路径越界读取返回 None",
      DLV.resolve_file("tp1", "../../../etc/passwd") is None
      and DLV.resolve_file("tp1", "/etc/passwd") is None)
check("正常文件可解析", DLV.resolve_file("tp1", "README.md") is not None)

print("\n[C] 幂等与旧副本清理")
store.save_workstreams("tp1", [
    Workstream(id="p1", topic="tp1", goal="只留 demo", agent="executor",
               write_set=["scripts/demo.py"],
               state=WorkstreamState.SUCCEEDED.value),
])
m2 = DLV.collect(store, "tp1")
check("重复 collect 覆盖不炸", m2 is not None and m2["topic"] == "tp1")
check("不再交付的旧副本被清掉",
      not (dest / "files" / "docs" / "a.md").exists()
      and (dest / "files" / "scripts" / "demo.py").is_file(),
      str(list((dest / "files").rglob("*"))))
check("报告仍在（与 write_set 无关）", (dest / "report.md").is_file())

print("\n[D] 索引与回填")
idx = DLV.rebuild_index()
check("index.json 计数", idx["count"] == 1, str(idx["count"]))
index_md = (dest.parent / "INDEX.md").read_text(encoding="utf-8")
row = next((ln for ln in index_md.splitlines()
            if ln.startswith("| ") and "tp1" in ln), "")
check("INDEX.md 有本项目行", bool(row), index_md[:400])
check("INDEX 表格行不含裸换行（目标里的换行被压平）", "\n" not in row)
check("INDEX 表格转义竖线", "\\|" in row, row[:200])
store.create("tp2", "没有 workspace", TopicTag())
store.set_phase("tp2", "closed", closed_reason="跳过续做")
check("无 workspace 的 closed collect 返回 None",
      DLV.collect(store, "tp2") is None)
n = DLV.backfill(store)
check("backfill 不重复收已有项目", n == 0, str(n))
check("不存在的 topic 返回 None", DLV.collect(store, "tp-none") is None)
check("load_manifest 可读回", (DLV.load_manifest("tp1") or {}).get("topic") == "tp1")

print("\n" + "=" * 60)
print(f"通过 {_ok} / 失败 {len(_bad)}")
if _bad:
    print("失败项：" + "、".join(_bad))
    sys.exit(1)
print("全部通过")
sys.exit(0)
