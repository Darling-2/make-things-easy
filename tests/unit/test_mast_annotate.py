#!/usr/bin/env python3
"""mast_annotate 单测 —— MAST 十四模式标注辅助（零真额度，fake 注入）。

钉住的行为（模块 docstring 的承诺）：
  [A] 14 模式词表：编号连续（1.1–1.5 / 2.1–2.6 / 3.1–3.3）、类别归属
      （C1 五条 / C2 六条 / C3 三条）、每条带非空判定标准；build_prompt
      把 14 条全部带上（协议：14 模式全进提示词）
  [B] 输出校验：非 JSON / 越词表 / 缺 evidence 三态各自路径——不过重试
      一次（恰调 2 次模型），再不过标 failed；坏后转好 → 成功
  [C] 门面署名：每次调用 agent="mast_annotator"、kind=chat
  [D] kappa 计算：构造已知例（agreement=1/3、kappa=19/40）；全对 →
      1.0 且 rc=0；词表外/类别错配/单标注人 → rc=2；分歧 → rc=1 并列出
  [E] 材料组装截断：事件超量出省略标记、总预算硬截断、S0R 轨迹回退
  [F] cmd_annotate 端到端：只标注已交付行、CSV 列齐全、追加写

注入面：接管 gateways.model.complete_json（eval_paper 的注入缝同款）。
全程零真模型调用。
"""

from __future__ import annotations

import csv as _csv
import json
import os
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))
sys.path.insert(0, str(ROOT / "scripts"))

os.environ.setdefault("AGENT_STACK_TEST", "1")
for _k in ("AGENT_STACK_LESSONS", "AGENT_STACK_STRATEGY",
           "AGENT_STACK_SUPPLY_JITTER", "AGENT_STACK_VERIFY_FALSIFY"):
    os.environ[_k] = "0"

from _fixtures import Harness  # noqa: E402

import mast_annotate as MA  # noqa: E402

h = Harness("mast_annotate（MAST 十四模式标注辅助）")


class FakeGWJson:
    """接管门面 complete_json：按剧本应答并记录调用（agent/kind/prompt）。"""

    def __init__(self, script: list[object]):
        self.script = list(script)
        self.calls: list[dict] = []

    def complete_json(self, prompt, *, kind="chat", model="", agent="", **_kw):
        self.calls.append({"prompt": prompt, "kind": kind, "agent": agent})
        if not self.script:
            raise AssertionError("剧本耗尽（比预期多调了一次模型）")
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


@contextmanager
def fake_json(script: list[object]):
    from agent_stack.gateways import model as GWM
    gw = FakeGWJson(script)
    saved = GWM.complete_json
    GWM.complete_json = gw.complete_json
    try:
        yield gw
    finally:
        GWM.complete_json = saved


GOOD = {"annotations": [{"mode_id": "1.3", "category": "C1",
                         "evidence_span": "同一条 Thought 原样重复出现",
                         "confidence": 0.8}],
        "notes": "重复劳动"}
RUN = {"run_id": "r1", "task": "t1", "arm": "S0R", "phase": "closed"}


def make_topic_dir(events: int = 0, trajectory: bool = False) -> Path:
    """搭一个假 topic 目录：events.jsonl / react-trajectory.jsonl / workspace。"""
    td = Path(tempfile.mkdtemp(prefix="mast-topic-"))
    if events:
        with open(td / "events.jsonl", "w", encoding="utf-8") as f:
            for i in range(events):
                f.write(json.dumps({"event": f"e{i}", "ts": 1700000000 + i,
                                    "phase": "planning", "ok": 1},
                                   ensure_ascii=False) + "\n")
    if trajectory:
        with open(td / "react-trajectory.jsonl", "w", encoding="utf-8") as f:
            for i in range(1, 4):
                f.write(json.dumps({"run_id": "r1", "round": i,
                                    "thought": f"推理{i}",
                                    "action": f"echo step{i}",
                                    "observation": f"rc=0 step{i}"},
                                   ensure_ascii=False) + "\n")
    ws = td / "workspace"
    ws.mkdir(parents=True, exist_ok=True)
    (ws / "report.md").write_text("# 交付报告\n\n## 验证\n通过。\n",
                                  encoding="utf-8")
    return td


print("\n[A] 14 模式词表完整性")
ids = sorted(MA.MAST_PATTERNS)
h.check("恰 14 个模式", len(ids) == 14, str(len(ids)))
h.check("编号连续（1.1–1.5 / 2.1–2.6 / 3.1–3.3）",
        ids == [f"1.{i}" for i in range(1, 6)]
        + [f"2.{i}" for i in range(1, 7)]
        + [f"3.{i}" for i in range(1, 4)], str(ids))
cats = {v[0] for v in MA.MAST_PATTERNS.values()}
h.check("类别只有 C1/C2/C3", cats == {"C1", "C2", "C3"}, str(cats))
counts = {c: sum(1 for v in MA.MAST_PATTERNS.values() if v[0] == c)
          for c in ("C1", "C2", "C3")}
h.check("类别条数 5/6/3", counts == {"C1": 5, "C2": 6, "C3": 3},
        str(counts))
h.check("每条带非空判定标准", all(v[2].strip() for v in
                                 MA.MAST_PATTERNS.values()))
h.check("每条带官方英文模式名", all(v[1].strip() for v in
                                   MA.MAST_PATTERNS.values()))
prompt = MA.build_prompt("材料样例")
h.check("14 个编号全进 prompt", all(pid in prompt for pid in ids))
h.check("14 个模式名全进 prompt",
        all(v[1] in prompt for v in MA.MAST_PATTERNS.values()))
h.check("prompt 带输出格式样例", '"annotations"' in prompt
        and "evidence_span" in prompt and "confidence" in prompt)

print("\n[B] 输出校验三态（坏 → 重试一次 → 再坏 = failed）")
BAD_TEXT = "这不是 JSON，我是一段话"
BAD_VOCAB = {"annotations": [{"mode_id": "9.9", "category": "C1",
                              "evidence_span": "x", "confidence": 0.5}]}
BAD_EVIDENCE = {"annotations": [{"mode_id": "1.3", "category": "C1",
                                 "confidence": 0.5}]}
tdir = make_topic_dir(trajectory=True)
for label, bad in (("非 JSON", BAD_TEXT), ("越词表", BAD_VOCAB),
                   ("缺 evidence", BAD_EVIDENCE)):
    with fake_json([bad, GOOD]) as gw:
        rows = MA.annotate_run(RUN, tdir, annotator="A")
    h.check(f"{label}：坏后转好 → 恰调 2 次", len(gw.calls) == 2,
            str(len(gw.calls)))
    h.check(f"{label}：第二次成功 → status=ok 且带模式",
            rows[0]["status"] == "ok" and rows[0]["mast_pattern"] == "1.3",
            str(rows[0]))
with fake_json([BAD_VOCAB, BAD_VOCAB]) as gw:
    rows = MA.annotate_run(RUN, tdir, annotator="A")
h.check("两次都坏 → status=failed 且只 1 行", len(rows) == 1
        and rows[0]["status"] == "failed", str(rows))
h.check("failed 行 notes 带两次失败原因", "两次校验都不过" in
        rows[0]["notes"], rows[0]["notes"])

print("\n[B2] validate_output 逐路径")
ann, fail = MA.validate_output(BAD_TEXT)
h.check("非 dict → 拒", fail != "" and not ann, fail)
ann, fail = MA.validate_output({"annotations": "x"})
h.check("缺 annotations[] → 拒", fail != "", fail)
ann, fail = MA.validate_output({"annotations": [
    {"mode_id": "1.3", "category": "C2", "evidence_span": "x",
     "confidence": 0.5}]})
h.check("category 归属不一致 → 拒", "不一致" in fail, fail)
ann, fail = MA.validate_output({"annotations": [
    {"mode_id": "1.3", "category": "C1", "evidence_span": "x",
     "confidence": 1.5}]})
h.check("confidence 越界 → 拒", "越界" in fail, fail)
ann, fail = MA.validate_output({"annotations": [
    {"mode_id": "1.3", "category": "C1", "evidence_span": "   ",
     "confidence": 0.5}]})
h.check("evidence 空白 → 拒", "为空" in fail, fail)
ann, fail = MA.validate_output({"annotations": []})
h.check("空标注合法（材料干净）", fail == "" and ann == [], fail)
ann, fail = MA.validate_output(GOOD)
h.check("合法输出通过", fail == "" and len(ann) == 1, fail)

print("\n[C] 门面署名与 kind")
with fake_json([GOOD]) as gw:
    MA.annotate_run(RUN, tdir, annotator="A")
h.check("agent=mast_annotator", all(c["agent"] == MA.AGENT
                                    for c in gw.calls),
        str([c["agent"] for c in gw.calls]))
h.check("kind=chat", all(c["kind"] == "chat" for c in gw.calls))

print("\n[D] kappa 与 check 一致性")
def write_ann_csv(path: Path, rows: list[dict]) -> None:
    with open(path, "w", encoding="utf-8", newline="") as f:
        w = _csv.writer(f)
        w.writerow(MA.CSV_FIELDS)
        for r in rows:
            w.writerow([r.get(c, "") for c in MA.CSV_FIELDS])


def mk(annotator, run_id, ref, pid, cat="C1"):
    return {"run_id": run_id, "task": "t", "arm": "S0R", "defect_ref": ref,
            "mast_category": cat, "mast_pattern": pid, "mode_name": "",
            "evidence_span": "e", "confidence": 0.9, "annotator": annotator,
            "status": "ok", "notes": ""}


# 已知例：组 g1..g3；A={g1:1.3, g2:1.3, g3:空}，B={g1:1.3, g2:空, g3:2.3}
# → 一致组 1/3；展平 42 格，分歧 2 格 → po=40/42, pe=401/441, kappa=19/40
known = [mk("A", "g1", "-", "1.3"), mk("A", "g2", "-", "1.3"),
         mk("B", "g1", "-", "1.3"), mk("B", "g3", "-", "2.3", "C2")]
with tempfile.TemporaryDirectory() as td:
    p = Path(td) / "known.csv"
    write_ann_csv(p, known)
    rc = MA.cmd_check(type("A", (), {"csv": str(p)})())
    h.check("已知例 rc=1（有分歧）", rc == 1, str(rc))
h.check("kappa=19/40（构造例）",
        abs(MA.cohen_kappa([(1, 1), (1, 0), (0, 1)] + [(0, 0)] * 39)
            - 19 / 40) < 1e-9,
        str(MA.cohen_kappa([(1, 1), (1, 0), (0, 1)] + [(0, 0)] * 39)))
h.check("全对 → kappa=1.0", MA.cohen_kappa([(1, 1), (0, 0)]) == 1.0)
h.check("边际退化 → None", MA.cohen_kappa([(0, 0), (0, 0)]) is None)
h.check("空表 → None", MA.cohen_kappa([]) is None)

with tempfile.TemporaryDirectory() as td:
    p = Path(td) / "perfect.csv"
    write_ann_csv(p, [mk("A", "g1", "-", "1.3"), mk("B", "g1", "-", "1.3"),
                      mk("A", "g2", "-", "2.3", "C2"),
                      mk("B", "g2", "-", "2.3", "C2")])
    rc = MA.cmd_check(type("A", (), {"csv": str(p)})())
    h.check("全对 → rc=0", rc == 0, str(rc))
with tempfile.TemporaryDirectory() as td:
    p = Path(td) / "vocab.csv"
    write_ann_csv(p, [mk("A", "g1", "-", "9.9"), mk("B", "g1", "-", "1.3")])
    rc = MA.cmd_check(type("A", (), {"csv": str(p)})())
    h.check("词表外模式 → rc=2", rc == 2, str(rc))
with tempfile.TemporaryDirectory() as td:
    p = Path(td) / "cat.csv"
    write_ann_csv(p, [mk("A", "g1", "-", "1.3", "C2"),
                      mk("B", "g1", "-", "1.3", "C1")])
    rc = MA.cmd_check(type("A", (), {"csv": str(p)})())
    h.check("类别错配 → rc=2", rc == 2, str(rc))
with tempfile.TemporaryDirectory() as td:
    p = Path(td) / "single.csv"
    write_ann_csv(p, [mk("A", "g1", "-", "1.3")])
    rc = MA.cmd_check(type("A", (), {"csv": str(p)})())
    h.check("单标注人 → rc=2", rc == 2, str(rc))

print("\n[E] 材料组装与截断")
td_many = make_topic_dir(events=200)
mats = MA.build_materials(RUN, td_many)
h.check("事件超量出省略标记", "省略" in mats)
h.check("头尾保留（20+60+标记）", mats.count("\n") > 60)
# 硬截断：200 条小事件凑不满 24000 预算（实测 ~5.5k），把预算临时调小
# 走同一条截断代码路径（脚本常量复位在 finally）。
saved_budget = MA.MATERIALS_MAX_CHARS
MA.MATERIALS_MAX_CHARS = 1000
try:
    mats_small = MA.build_materials(RUN, td_many)
finally:
    MA.MATERIALS_MAX_CHARS = saved_budget
h.check("总预算硬截断标记", "材料截断" in mats_small
        and len(mats_small) <= 1000 + 120, str(len(mats_small)))
h.check("正常预算下无截断标记", "材料截断" not in mats
        and len(mats) <= MA.MATERIALS_MAX_CHARS, str(len(mats)))
td_s0r = make_topic_dir(trajectory=True)
mats2 = MA.build_materials(RUN, td_s0r)
h.check("S0R 无 events → 回退 trajectory", "react-trajectory" in mats2
        and "轮1" in mats2)
h.check("交付物清单含 workspace 文件", "report.md" in mats2)
h.check("run 概要含 run_id", "r1" in mats2)

print("\n[F] cmd_annotate 端到端（只标注已交付）")
with tempfile.TemporaryDirectory() as td:
    runs_p = Path(td) / "runs.jsonl"
    runs_p.write_text(
        json.dumps(RUN, ensure_ascii=False) + "\n"
        + json.dumps(dict(RUN, run_id="r2", phase="failed"),
                     ensure_ascii=False) + "\n", encoding="utf-8")
    out_p = Path(td) / "ann.csv"
    args = type("A", (), {"run": str(runs_p), "materials": str(td_s0r),
                          "out": str(out_p), "annotator": "A"})()
    with fake_json([GOOD]) as gw:
        rc = MA.cmd_annotate(args)
    h.check("cmd_annotate rc=0", rc == 0, str(rc))
    h.check("只调 1 次模型（failed 行跳过）", len(gw.calls) == 1,
            str(len(gw.calls)))
    with open(out_p, encoding="utf-8", newline="") as f:
        rd = list(_csv.DictReader(f))
    h.check("CSV 1 行数据且列齐全", len(rd) == 1
            and set(rd[0]) == set(MA.CSV_FIELDS), str(rd[:1]))
    h.check("数据行 run_id=r1、pattern=1.3、annotator=A",
            rd[0]["run_id"] == "r1" and rd[0]["mast_pattern"] == "1.3"
            and rd[0]["annotator"] == "A", str(rd[0]))
    args2 = type("A", (), {"run": str(runs_p), "materials": str(td_s0r),
                           "out": str(out_p), "annotator": "B"})()
    with fake_json([GOOD]) as gw2:
        MA.cmd_annotate(args2)
    with open(out_p, encoding="utf-8", newline="") as f:
        rd2 = list(_csv.DictReader(f))
    h.check("双标注追加写（2 遍 → 2 行）", len(rd2) == 2, str(len(rd2)))
    rc3 = MA.cmd_check(type("A", (), {"csv": str(out_p)})())
    h.check("同材料双标注 → 无分歧 rc=0", rc3 == 0, str(rc3))

n = h.summary()
sys.exit(n)
