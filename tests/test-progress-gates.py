#!/usr/bin/env python3
"""进度账本与变异验收（2026-11-14 报告采纳项）的单元测试。

  [G1] _falsify_probe：弱判据（test -s）破坏后仍过 → True；强判据
       （grep 内容）破坏后被抓 → False；字节级还原；空写集不探；
       kill-switch 生效
  [G2] _progress_fingerprint：同终态同指纹；证据/轮数变 → 指纹变
  [G3] _last_retry_fp：账本倒序取最近一条 auto_retry 的 fp
全程离线：tmp home + 本地 shell，零真模型调用。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

if not sys.platform.startswith("linux"):
    print("跳过 test-progress-gates：需要 fcntl.flock（store 层）。"
          "真判定在设备上跑。")
    sys.exit(0)

sys.path.insert(0, str(ROOT / "tests"))
from _fixtures import offline_model_config  # noqa: E402

offline_model_config()

tmp = Path(tempfile.mkdtemp(prefix="progress-gates-"))
os.environ["HOME"] = str(tmp)
os.environ["AGENT_STACK_HOME"] = str(tmp)
os.environ["AGENT_STACK_TOPICS"] = str(tmp / "topics")
os.environ["AGENT_STACK_LIFE_DIR"] = str(tmp / "life")
(tmp / "topics").mkdir()
(tmp / "life").mkdir()
os.environ.pop("AGENT_STACK_VERIFY_FALSIFY", None)

from agent_stack.flow import workstream as WSM             # noqa: E402
from agent_stack.flow.autonomy import (                    # noqa: E402
    _last_retry_fp, _progress_fingerprint)
from agent_stack.contracts import Workstream               # noqa: E402
from agent_stack.store.topic import TopicStore, tag_for    # noqa: E402

_ok = 0
_bad: list[str] = []


def check(name, cond, detail=""):
    global _ok
    if cond:
        _ok += 1
        print(f"  ✓ {name}")
    else:
        _bad.append(name)
        print(f"  ✗ {name}：{detail}")


print("\n[G1] 变异验收（falsify probe）")
wt = tmp / "wt"
(wt / "pkg").mkdir(parents=True)
art = wt / "pkg" / "a.txt"
art.write_text("hello world\n", encoding="utf-8")

weak, why = WSM._falsify_probe(
    {"write_set": ["pkg/a.txt"],
     "verify_commands": ["grep -q 'hello world' pkg/a.txt"]},
    wt, timeout=60)
check("强判据（grep 内容）：破坏被抓 → 不算弱", weak is False, why)
check("强判据探针后字节级还原",
      art.read_bytes() == b"hello world\n",
      repr(art.read_bytes()[:40]))

os.environ["AGENT_STACK_VERIFY_FALSIFY"] = "1"   # 默认已关（不主动创造失败），实验显式开
weak2, why2 = WSM._falsify_probe(
    {"write_set": ["pkg/a.txt"], "verify_commands": ["test -s pkg/a.txt"]},
    wt, timeout=60)
check("弱判据（test -s）：破坏后仍过 → 判弱", weak2 is True, why2)
check("弱判据原因带文件名", "a.txt" in why2, why2)
check("弱判据探针后同样还原",
      art.read_bytes() == b"hello world\n", repr(art.read_bytes()[:40]))

weak3, _ = WSM._falsify_probe({"write_set": [], "verify_commands": []},
                              wt, timeout=5)
check("空写集不探", weak3 is False)

os.environ["AGENT_STACK_VERIFY_FALSIFY"] = "0"
weak4, _ = WSM._falsify_probe(
    {"write_set": ["pkg/a.txt"], "verify_commands": ["test -s pkg/a.txt"]},
    wt, timeout=60)
os.environ.pop("AGENT_STACK_VERIFY_FALSIFY", None)
check("kill-switch 生效（关闭后不探）", weak4 is False)

print("\n[G2] 进度指纹：同终态同指纹，有进展则变")
st = TopicStore(tmp / "topics")
st.create("t-fp", "指纹测试", tag_for("human"))
st.set_phase("t-fp", "running")
st.save_workstreams("t-fp", [
    Workstream(id="w1", topic="t-fp", part="做一半", agent="executor",
               write_set=["a"], state="failed", rounds={"r": 2},
               evidence="缺陷A"),
])
st.set_round("t-fp", "running", 2)
t = st.load("t-fp")
fp1 = _progress_fingerprint(st, t)
fp2 = _progress_fingerprint(st, st.load("t-fp"))
check("同终态 → 同指纹", fp1 == fp2 and bool(fp1), f"{fp1} vs {fp2}")
st.save_workstreams("t-fp", [
    Workstream(id="w1", topic="t-fp", part="做一半", agent="executor",
               write_set=["a"], state="failed", rounds={"r": 2},
               evidence="缺陷A（已修一半）"),
])
check("证据变化 → 指纹变", _progress_fingerprint(st, st.load("t-fp")) != fp1)

print("\n[G3] _last_retry_fp：账本倒序取最近一条")
life = Path(os.environ["AGENT_STACK_LIFE_DIR"])
rows = [
    {"kind": "auto_retry", "topic": "t-fp", "fp": "BBB-old", "attempt": 1},
    {"kind": "discover", "source": "personal"},
    {"kind": "auto_retry", "topic": "other", "fp": "CCC-other", "attempt": 1},
    {"kind": "auto_retry", "topic": "t-fp", "fp": "AAA-new", "attempt": 2},
]
life.joinpath("autonomy.jsonl").write_text(
    "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n",
    encoding="utf-8")
check("取最近一条同 topic 指纹", _last_retry_fp("t-fp") == "AAA-new",
      _last_retry_fp("t-fp"))
check("无记录的 topic → 空串", _last_retry_fp("no-such") == "")


print("\n[G4] 重启 triage：孤儿 running 拨回 pending（checkpoint 最小版）")
from agent_stack.flow import runner as RUN  # noqa: E402
st2 = TopicStore(tmp / "topics")
st2.create("t-orph", "重启孤儿测试", tag_for("human"))
st2.set_phase("t-orph", "running")
st2.save_workstreams("t-orph", [
    Workstream(id="o1", topic="t-orph", part="中断", agent="executor",
               write_set=["a"], state="running", rounds={"r": 1}),
])
triaged = RUN.triage_orphans(st2, log=lambda m: None)
w = st2.load_workstreams("t-orph")[0]
check("running → pending", w.state == "pending", w.state)
check("轮数账不动（中断那轮已花）", w.rounds == {"r": 1}, str(w.rounds))
check("evidence 带 checkpoint 标记", "checkpoint" in str(w.evidence))
evs = [json.loads(x) for x in (tmp / "topics" / "t-orph" / "events.jsonl")
       .read_text(encoding="utf-8").splitlines() if x.strip()]
check("账本留痕 checkpoint.triaged",
      any(e.get("event") == "checkpoint.triaged" for e in evs))
check("再跑一次 → 0（pending 不再动）", RUN.triage_orphans(st2) == 0)
check("计数正确", triaged == 1, str(triaged))

print("\n" + "=" * 52)
print(f"通过 {_ok} / 失败 {len(_bad)}")
if _bad:
    print("失败项：" + "、".join(_bad))
    sys.exit(1)
print("test-progress-gates 通过")
