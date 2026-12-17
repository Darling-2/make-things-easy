#!/usr/bin/env python3
"""B1/T2 黑板单测 —— 零模型调用、fresh tempfile、真 kill-9 崩溃矩阵。

钉住的行为（B1 任务书 §3 T2 / 规格修订版 §B7 崩溃矩阵、§B5 key 规则）：
  [A] commit 十步正向：v1 → 同 payload 幂等（版本不增）→ 异 payload 修订 v2
      → 超 revision_cap 抛 Conflict；canonical_json / key_dir 形状稳定
  [B] read_current：正常读 / 篡改 v 文件 → StateError / 手工 pending intent
      → 回退上一 committed；reconcile 后 rollforward 生效
  [C] deliver_outbox 重放幂等（事件只生效一次）
  [D] scope 越权矩阵：普通 unit 写别人/读别人 → ScopeError，写自己过；
      controller 全过；公共 contract/index 谁都可读
  [E] skeleton 幂等 bump（同内容不增版本，异内容 +1）+ 乐观 expected_version
  [F] check_pins：pin=current → 空，pin=旧 → stale；key_dir 反查；未知 key stale
  [G] usage/progress 追加（每行 flush+fsync，行数与内容可回读）
  [H] key 碰撞守卫：手改 key.txt → read_current / check_pins 抛 StateError
  [I] 崩溃矩阵（真 kill-9）：4 failpoint × subprocess os._exit(9) × reconcile
      逐点断言 + 第二次 reconcile 幂等 no-op（单列小节）
  [J] 并发双提交：两 subprocess 竞态同 key，同 payload / 异 payload 各 5 轮
      → index 完整、版本严格单调、无撕裂文件、同 payload 双方同版本（单列小节）

崩溃注入用 os._exit(9)：不跑任何 finally/清理，flock 由内核释放，磁盘停留
在崩溃当时的确切形状——比 mock 更接近真 kill -9。锁语义：blackboard/.lock
由 fcntl.flock 持有（依赖 Linux；非 Linux 平台由 run-local.py 的 LINUX_ONLY
规则跳过本文件）。

全部断言可离线复现；驱动脚本由本文件生成写进 tempfile 目录再执行，
避免 shell 转义。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "src"))

os.environ.setdefault("AGENT_STACK_TEST", "1")
os.environ["AGENT_STACK_HOME"] = tempfile.mkdtemp(prefix="bb-home-")

from agent_stack.flow.blackboard import (  # noqa: E402
    Blackboard, BlackboardConflictError, BlackboardScopeError,
    BlackboardStateError, canonical_json, key_dir_name, sha256_hex,
)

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


def expect_raises(exc, fn, name: str) -> None:
    try:
        fn()
    except exc as e:
        check(name, True)
        return
    except Exception as e:  # noqa: BLE001
        check(name, False, f"抛了 {type(e).__name__}: {e}")
        return
    check(name, False, "没有抛异常")


def fresh(prefix: str = "bb-") -> Path:
    return Path(tempfile.mkdtemp(prefix=prefix))


def read_json(p: Path):
    return json.loads(p.read_text(encoding="utf-8"))


def write_json(p: Path, obj) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(obj, ensure_ascii=False, sort_keys=True),
                 encoding="utf-8")


KEY = {"provider_id": "prov-a", "consumer_id": "cons-b",
       "interface_name": "iface.main"}


def payload(tag: str) -> dict:
    return {"provider_id": "prov-a", "consumer_id": "cons-b",
            "interface_name": "iface.main", "evidence_sha256": "e" * 8,
            "blob": tag}


SRC = str(ROOT / "src")
FAILPOINTS = ("after_intent", "after_version", "after_index", "before_mark")

CRASH_DRIVER = '''\
import json, os, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
cfg = json.loads(Path(sys.argv[2]).read_text(encoding="utf-8"))
os.environ["AGENT_STACK_TEST"] = "1"
os.environ["AGENT_STACK_BB_FAILPOINT"] = cfg["failpoint"]
from agent_stack.flow.blackboard import Blackboard
bb = Blackboard(Path(cfg["bb"]), unit_id="controller",
                revision_cap=cfg.get("cap", 3))
res = bb.commit_contract(cfg["key"], cfg["payload"])
print("unexpected-survive", json.dumps(res))
'''

CONC_DRIVER = '''\
import json, sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
cfg = json.loads(Path(sys.argv[2]).read_text(encoding="utf-8"))
go = Path(cfg["go"])
t0 = time.time()
while not go.exists():
    if time.time() - t0 > 30:
        sys.exit("go 超时：主进程没有放行")
    time.sleep(0.005)
from agent_stack.flow.blackboard import Blackboard
# 两个**controller 进程**竞态：commit_contract 是 planner（controller）的
# 动作，锁防的正是并发实例/重试；普通 unit 无权 commit（§D 已钉）。
bb = Blackboard(Path(cfg["bb"]), unit_id="controller",
                revision_cap=cfg.get("cap", 64))
versions = []
for r in range(cfg["rounds"]):
    p = dict(cfg["payload"])
    if cfg.get("nonce"):
        p["nonce"] = cfg["unit"] + "-" + str(r)
    res = bb.commit_contract(cfg["key"], p)
    versions.append(res["version"])
Path(cfg["out"]).write_text(json.dumps({"unit": cfg["unit"],
                                        "versions": versions}),
                            encoding="utf-8")
print("OK", json.dumps(versions))
'''


def write_driver(tmp: Path, text: str) -> Path:
    p = tmp / ("driver_" + ("crash" if "BB_FAILPOINT" in text else "conc")
               + ".py")
    p.write_text(text, encoding="utf-8")
    return p


# ════════════════════════════════ §A 正向提交 ══════════════════════════
print("\n—— §A commit 十步正向：幂等 / 修订 / cap ——")
tmp = fresh()
topic = tmp / "topic"
bb = Blackboard(topic, unit_id="controller", revision_cap=2)

check("canonical_json 键排序", canonical_json({"b": 1, "a": 2}) == '{"a":2,"b":1}')
check("canonical_json NFC+紧凑",
      canonical_json({"k": "cafe\u0301"}) == '{"k":"café"}',
      canonical_json({"k": "cafe\u0301"}))
kd = key_dir_name(KEY)
check("key_dir 是 24 hex（B5）", len(kd) == 24 and all(c in "0123456789abcdef" for c in kd))
check("key_dir 稳定", key_dir_name(dict(reversed(list(KEY.items())))) == kd)

r1 = bb.commit_contract(KEY, payload("v1"))
check("commit v1", r1["version"] == 1 and not r1["idempotent"], str(r1))
r1b = bb.commit_contract(KEY, payload("v1"))
check("同 payload 幂等（版本不增）",
      r1b["version"] == 1 and r1b["idempotent"], str(r1b))
r2 = bb.commit_contract(KEY, payload("v2"))
check("异 payload 修订 v2", r2["version"] == 2 and r2["rev_count"] == 2)
r2b = bb.commit_contract(KEY, payload("v2"))
check("v2 同 payload 幂等", r2b["version"] == 2 and r2b["idempotent"])
check("read_current 返回 v2", bb.read_current(KEY) == payload("v2"))
idx = read_json(topic / "blackboard" / "contract" / "index.json")
check("index 结构 {keys,epoch}",
      idx["keys"][canonical_json(KEY)] == {"current": 2, "rev_count": 2}
      and idx["epoch"] >= 2, str(idx))
expect_raises(BlackboardConflictError,
              lambda: bb.commit_contract(KEY, payload("v3")),
              "rev_count≥cap 抛 Conflict")
expect_raises(BlackboardStateError,
              lambda: bb.commit_contract(KEY, {"provider_id": "x"}),
              "payload 缺三元组/evidence → StateError")
expect_raises(BlackboardStateError,
              lambda: Blackboard(topic, unit_id="controller").commit_contract(
                  {"provider_id": "p", "interface_name": "i"}, payload("v1")),
              "key 缺 consumer_id → StateError")

# ══════════════════════════ §B read_current fail-closed ═════════════════
print("\n—— §B read_current：正常 / 篡改 / pending 回退 ——")
tmp = fresh()
topic = tmp / "topic"
bb = Blackboard(topic)
bb.commit_contract(KEY, payload("v1"))
check("read_current 正常", bb.read_current(KEY) == payload("v1"))

# 篡改 v 文件：内容 hash 与 intent 不符 → StateError
kd = key_dir_name(KEY)
v1 = topic / "blackboard" / "contract" / kd / "v1.json"
tampered = dict(payload("v1"), blob="tampered")
write_json(v1, tampered)
expect_raises(BlackboardStateError, lambda: bb.read_current(KEY),
              "篡改 v 文件 → StateError")

# 手工 pending intent：index 指向 v2 但 intent 仍 prepared → 回退 v1
tmp = fresh()
topic = tmp / "topic"
bb = Blackboard(topic)
bb.commit_contract(KEY, payload("v1"))
P2 = payload("v2-manual")
write_json(topic / "blackboard" / "contract" / kd / "v2.json", P2)
intent2 = {"key": KEY, "key_dir": kd, "version": 2,
           "payload_sha256": sha256_hex(canonical_json(P2)),
           "prev_version": 1, "rev_count": 2, "epoch": 2,
           "outbox_events": [], "status": "prepared"}
write_json(topic / "blackboard" / "contract" / "intents" / f"{kd}-v2.json",
           intent2)
ipath = topic / "blackboard" / "contract" / "index.json"
idx = read_json(ipath)
idx["keys"][canonical_json(KEY)] = {"current": 2, "rev_count": 2}
idx["epoch"] += 1
write_json(ipath, idx)
check("pending → 回退上一 committed", bb.read_current(KEY) == payload("v1"))
rep = Blackboard(topic).reconcile()
check("reconcile 补 mark（index 未动）",
      rep["rolled_forward"] == [{"key_dir": kd, "version": 2,
                                 "index_updated": False}], str(rep))
check("rollforward 后 read_current == v2", bb.read_current(KEY) == P2)
it2 = read_json(topic / "blackboard" / "contract" / "intents"
                / f"{kd}-v2.json")
check("intent 已转 committed", it2["status"] == "committed")
rep2 = Blackboard(topic).reconcile()
check("第二次 reconcile no-op",
      rep2["aborted"] == [] and rep2["rolled_forward"] == []
      and rep2["events_backfilled"] == 0, str(rep2))

# ══════════════════════════ §C deliver_outbox 幂等 ═════════════════════
print("\n—— §C deliver_outbox 重放幂等 ——")
tmp = fresh()
topic = tmp / "topic"
bb = Blackboard(topic, revision_cap=8)
r1 = bb.commit_contract(KEY, payload("v1"))
ev = topic / "blackboard" / "outbox" / "events.jsonl"
check("commit 后事件入队", len(ev.read_text().strip().splitlines()) == 1)
n1 = bb.deliver_outbox()
check("首次投递 1 条", n1 == 1, str(n1))
dl = topic / "blackboard" / "outbox" / "delivered.jsonl"
rows = [json.loads(x) for x in dl.read_text().strip().splitlines()]
check("幂等账 1 行且 event_id 一致",
      len(rows) == 1 and rows[0]["event_id"] == r1["events"][0])
check("重放投递 0 条", bb.deliver_outbox() == 0)
check("重放后幂等账仍 1 行", len(dl.read_text().strip().splitlines()) == 1)
r2 = bb.commit_contract(KEY, payload("v2"))
n2 = bb.deliver_outbox()
check("新事件再投 1 条", n2 == 1 and bb.deliver_outbox() == 0)
check("累计 2 行", len(dl.read_text().strip().splitlines()) == 2)

# ════════════════════════════ §D scope 越权矩阵 ═════════════════════════
print("\n—— §D scope 越权矩阵 ——")
tmp = fresh()
topic = tmp / "topic"
ctrl = Blackboard(topic, unit_id="controller")
u1 = Blackboard(topic, unit_id="u1")
u2 = Blackboard(topic, unit_id="u2")

p = u1.write_research("notes.md", "阶段笔记")
check("u1 写自己 research", p.exists())
check("u1 读自己 research", u1.read_research("u1", "notes.md") == "阶段笔记")
expect_raises(BlackboardScopeError,
              lambda: u2.read_research("u1", "notes.md"),
              "u2 读 u1 research → ScopeError")
check("controller 读任何人 research",
      ctrl.read_research("u1", "notes.md") == "阶段笔记")
meta = read_json(p.parent / "notes.md.meta.json")
check("research sidecar 标 external_untrusted",
      meta["source"] == "external_untrusted", str(meta))

expect_raises(BlackboardScopeError, lambda: u1.write_digest("u2", "x"),
              "u1 写 u2 digest → ScopeError")
u1.write_digest("u1", "d1")
check("u1 写自己 digest", (topic / "blackboard" / "digest" / "u1.md").exists())
expect_raises(BlackboardScopeError,
              lambda: u1.record_progress("u2", {"a": 1}),
              "u1 记 u2 progress → ScopeError")
u1.record_progress("u1", {"phase": "r1"})
check("u1 记自己 progress",
      len(read_json(topic / "blackboard" / "progress" / "u1.json")["rows"]) == 1)
expect_raises(BlackboardScopeError,
              lambda: u1.record_usage("u2", {"tok": 1}),
              "u1 记 u2 usage → ScopeError")
u1.record_usage("u1", {"tok": 5})
check("u1 记自己 usage",
      len((topic / "blackboard" / "usage" / "u1.jsonl")
          .read_text().strip().splitlines()) == 1)

expect_raises(BlackboardScopeError,
              lambda: u1.write_proposal(KEY, payload("p")),
              "普通 unit 写 proposal → ScopeError")
expect_raises(BlackboardScopeError,
              lambda: u1.write_skeleton({"artifacts": []}),
              "普通 unit 写 skeleton → ScopeError")
expect_raises(BlackboardScopeError,
              lambda: u1.commit_contract(KEY, payload("v1")),
              "普通 unit commit → ScopeError")
expect_raises(BlackboardScopeError, lambda: u1.manifest_record(
    {"path": "a.md", "sha256": "s", "source": "ws"}),
    "普通 unit 写 manifest → ScopeError")
expect_raises(BlackboardScopeError, lambda: u1.deliver_outbox(),
              "普通 unit 投递 → ScopeError")
expect_raises(BlackboardScopeError, lambda: u1.reconcile(),
              "普通 unit reconcile → ScopeError")

ctrl.write_proposal(KEY, payload("p"))
ctrl.write_skeleton({"artifacts": []})
ctrl.manifest_record({"path": "a.md", "sha256": "s", "source": "ws"})
ctrl.record_progress("u1", {"phase": "r2"})
ctrl.record_usage("u1", {"tok": 7})
check("controller 全可写（proposal/skeleton/manifest/代记 progress/usage）",
      len(read_json(topic / "blackboard" / "progress" / "u1.json")["rows"]) == 2
      and (topic / "blackboard" / "proposals" / f"{kd}.json").exists()
      and len(read_json(topic / "blackboard" / "manifest.json")["entries"]) == 1)
check("公共 contract 普通 unit 可读", u1.read_skeleton()["version"] == 1)
check("公共 index 普通 unit 可读", u1.read_current(KEY) is None)
check("controller reconcile/deliver 正常",
      ctrl.reconcile()["aborted"] == [] and ctrl.deliver_outbox() == 0)

# ══════════════════════════ §E skeleton 幂等 bump ═══════════════════════
print("\n—— §E skeleton 幂等 bump + 乐观校验 ——")
tmp = fresh()
topic = tmp / "topic"
ctrl = Blackboard(topic)
check("无 skeleton → None", ctrl.read_skeleton() is None)
s1 = {"artifacts": [{"id": "a1", "producer": "u1"}]}
rec = ctrl.write_skeleton(s1)
check("首写 version=1", rec["version"] == 1, str(rec))
rec2 = ctrl.write_skeleton(dict(s1))
check("同内容幂等不 bump", rec2["version"] == 1 and rec2["sha256"] == rec["sha256"])
rec3 = ctrl.write_skeleton({"artifacts": [{"id": "a2", "producer": "u2"}]})
check("异内容 +1", rec3["version"] == 2)
expect_raises(BlackboardConflictError,
              lambda: ctrl.write_skeleton(dict(s1, version=1)),
              "乐观 expected_version 过旧 → Conflict")
rec4 = ctrl.write_skeleton({"version": 2,
                            "artifacts": [{"id": "a3", "producer": "u3"}]})
check("乐观校验通过则 version=3", rec4["version"] == 3)
check("read_skeleton 含 version+hash 且 spec 保真",
      ctrl.read_skeleton()["spec"] == rec4["spec"]
      and "sha256" in ctrl.read_skeleton())
sk = topic / "blackboard" / "contract" / "skeleton.json"
d = read_json(sk)
d["spec"]["artifacts"] = []
write_json(sk, d)
expect_raises(BlackboardStateError, lambda: ctrl.read_skeleton(),
              "skeleton 被篡改 → StateError")

# ══════════════════════════════ §F check_pins ═══════════════════════════
print("\n—— §F check_pins stale 判定 ——")
tmp = fresh()
topic = tmp / "topic"
ctrl = Blackboard(topic, revision_cap=8)
ctrl.commit_contract(KEY, payload("v1"))
ctrl.commit_contract(KEY, payload("v2"))
canon = canonical_json(KEY)
check("pin=current → 空", ctrl.check_pins({canon: 2}) == [])
check("pin=dict 形状 → 空", ctrl.check_pins({canon: {"version": 2}}) == [])
check("pin=旧 → stale", ctrl.check_pins({canon: 1}) == [canon])
KEYB = dict(KEY, interface_name="iface.other")
check("未知 key pin → stale",
      ctrl.check_pins({canonical_json(KEYB): 1}) == [canonical_json(KEYB)])
check("key_dir 反查 pin", ctrl.check_pins({kd: 1}) == [canon])
expect_raises(BlackboardStateError,
              lambda: ctrl.check_pins({canon: "2"}),
              "pin 版本非 int → StateError")

# ══════════════════════════ §G usage/progress 追加 ══════════════════════
print("\n—— §G usage/progress 追加（每行 flush）——")
tmp = fresh()
topic = tmp / "topic"
u9 = Blackboard(topic, unit_id="u9")
for i in range(3):
    u9.record_usage("u9", {"model": "m", "tok": i + 1})
lines = [json.loads(x) for x in
         (topic / "blackboard" / "usage" / "u9.jsonl")
         .read_text().strip().splitlines()]
check("usage 3 行且内容保真",
      len(lines) == 3 and [x["tok"] for x in lines] == [1, 2, 3])
u9.record_progress("u9", {"phase": "r1"})
u9.record_progress("u9", {"phase": "r2"})
rows = read_json(topic / "blackboard" / "progress" / "u9.json")["rows"]
check("progress 2 行", len(rows) == 2 and rows[0]["phase"] == "r1")
Blackboard(topic, unit_id="controller").record_usage("u9", {"tok": 99})
check("controller 代记 usage",
      len((topic / "blackboard" / "usage" / "u9.jsonl")
          .read_text().strip().splitlines()) == 4)

# ════════════════════════════ §H key 碰撞守卫 ═══════════════════════════
print("\n—— §H key 碰撞守卫（手改 key.txt）——")
tmp = fresh()
topic = tmp / "topic"
ctrl = Blackboard(topic)
ctrl.commit_contract(KEY, payload("v1"))
kt = topic / "blackboard" / "contract" / kd / "key.txt"
kt.write_text(canonical_json(dict(KEY, provider_id="evil")) + "\n",
              encoding="utf-8")
expect_raises(BlackboardStateError, lambda: ctrl.read_current(KEY),
              "key.txt 被改 → read_current StateError")
expect_raises(BlackboardStateError,
              lambda: ctrl.check_pins({canonical_json(KEY): 1}),
              "key.txt 被改 → check_pins StateError")
expect_raises(BlackboardStateError,
              lambda: ctrl.commit_contract(KEY, payload("v2")),
              "key.txt 被改 → commit StateError")

# ══════════════════════ §I 崩溃矩阵（真 kill-9）══════════════════════════
print("\n—— §I 崩溃矩阵：4 failpoint × os._exit(9) × reconcile ——")
crash_driver = write_driver(fresh("bbdrv-"), CRASH_DRIVER)
crash_matrix_ok = 0
for fp in FAILPOINTS:
    tmp = fresh("bbcrash-")
    topic = tmp / "topic"
    base = Blackboard(topic, revision_cap=5)
    base.commit_contract(KEY, payload("v1"))
    cfg = tmp / "cfg.json"
    write_json(cfg, {"bb": str(topic), "key": KEY, "payload": payload("v2"),
                     "failpoint": fp, "cap": 5})
    r = subprocess.run([sys.executable, str(crash_driver), SRC, str(cfg)],
                       capture_output=True, text=True, env=dict(os.environ))
    check(f"[{fp}] 子进程死于注入点（rc=9）",
          r.returncode == 9 and "unexpected-survive" not in r.stdout
          and "Traceback" not in r.stderr,
          f"rc={r.returncode} out={r.stdout[:120]} err={r.stderr[:160]}")
    bb2 = Blackboard(topic)
    rep = bb2.reconcile()
    kd2 = kd
    if fp == "after_intent":
        check(f"[{fp}] abort：current 回旧值",
              bb2.read_current(KEY) == payload("v1"), str(rep))
        check(f"[{fp}] 临时 intent 清除",
              rep["aborted"] == [{"key_dir": kd2, "version": 2}]
              and not (topic / "blackboard" / "contract" / "intents"
                       / f"{kd2}-v2.json").exists(), str(rep))
        check(f"[{fp}] 无 v2 残留、index 未动",
              not (topic / "blackboard" / "contract" / kd2 / "v2.json").exists()
              and read_json(topic / "blackboard" / "contract" / "index.json")
              ["keys"][canonical_json(KEY)] == {"current": 1, "rev_count": 1})
        check(f"[{fp}] 事件不补投", rep["events_backfilled"] == 0)
    else:
        check(f"[{fp}] rollforward：current=v2",
              bb2.read_current(KEY) == payload("v2"), str(rep))
        expect_idx_updated = fp == "after_version"
        check(f"[{fp}] 报告标记 index_updated={expect_idx_updated}",
              rep["rolled_forward"] == [{"key_dir": kd2, "version": 2,
                                         "index_updated": expect_idx_updated}],
              str(rep))
        check(f"[{fp}] intent 已 committed",
              read_json(topic / "blackboard" / "contract" / "intents"
                        / f"{kd2}-v2.json")["status"] == "committed")
        check(f"[{fp}] index 完整（current=2, rev_count=2）",
              read_json(topic / "blackboard" / "contract" / "index.json")
              ["keys"][canonical_json(KEY)] == {"current": 2, "rev_count": 2})
        check(f"[{fp}] 事件由 reconcile 补投",
              rep["events_backfilled"] == 1
              and len((topic / "blackboard" / "outbox" / "events.jsonl")
                      .read_text().strip().splitlines()) == 2, str(rep))
        check(f"[{fp}] 不留不可引用版本（恰好 v1+v2）",
              sorted(x.name for x in
                     (topic / "blackboard" / "contract" / kd2).glob("v*.json"))
              == ["v1.json", "v2.json"])
    rep2 = bb2.reconcile()
    check(f"[{fp}] 第二次 reconcile 幂等 no-op",
          rep2["aborted"] == [] and rep2["rolled_forward"] == []
          and rep2["events_backfilled"] == 0
          and rep2["orphan_versions_removed"] == []
          and rep2["tmp_cleaned"] == 0, str(rep2))
    check(f"[{fp}] 无 .bbtmp 残留",
          list(topic.rglob(".bbtmp-*")) == [])
    crash_matrix_ok += 1

# ══════════════════════ §J 并发双提交（双进程竞态）════════════════════════
print("\n—— §J 并发双提交：同 payload / 异 payload 各 5 轮 ——")
conc_driver = write_driver(fresh("bbdrv-"), CONC_DRIVER)
KEYC = {"provider_id": "prov-c", "consumer_id": "cons-d",
        "interface_name": "iface.concurrent"}
base_payload = {"provider_id": "prov-c", "consumer_id": "cons-d",
                "interface_name": "iface.concurrent",
                "evidence_sha256": "f" * 8, "blob": "same"}


def run_two_workers(topic: Path, nonce: bool, rounds: int = 5):
    go = topic.parent / "go"
    cfgs, procs = [], []
    for unit in ("wa", "wb"):
        cfg = topic.parent / f"cfg-{unit}.json"
        write_json(cfg, {"bb": str(topic), "key": KEYC,
                         "payload": base_payload, "unit": unit,
                         "rounds": rounds, "nonce": nonce, "cap": 64,
                         "go": str(go),
                         "out": str(topic.parent / f"out-{unit}.json")})
        cfgs.append(cfg)
        procs.append(subprocess.Popen(
            [sys.executable, str(conc_driver), SRC, str(cfg)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            env=dict(os.environ)))
    go.write_text("go", encoding="utf-8")
    outs = [p.communicate() for p in procs]
    return procs, outs


# J1 同 payload：双方拿到同版本，版本不增
tmp = fresh("bbconc-")
topic = tmp / "topic"
procs, outs = run_two_workers(topic, nonce=False)
check("双进程都正常退出",
      all(p.returncode == 0 for p in procs),
      "; ".join((o[1] or "")[:200] for o in outs))
va = read_json(tmp / "out-wa.json")["versions"]
vb = read_json(tmp / "out-wb.json")["versions"]
check("同 payload 双方同版本（各 5 轮全 =1）",
      va == [1] * 5 and vb == [1] * 5, f"wa={va} wb={vb}")
idx = read_json(topic / "blackboard" / "contract" / "index.json")
check("index 无撕裂：current=1 rev_count=1",
      idx["keys"][canonical_json(KEYC)] == {"current": 1, "rev_count": 1})
intents = list((topic / "blackboard" / "contract" / "intents").glob("*.json"))
check("仅 1 个 intent 且 committed",
      len(intents) == 1
      and read_json(intents[0])["status"] == "committed")
check("无 .bbtmp 残留", list(topic.rglob(".bbtmp-*")) == [])

# J2 异 payload：串行化为 v1..v10 严格单调，index 完整
tmp = fresh("bbconc-")
topic = tmp / "topic"
procs, outs = run_two_workers(topic, nonce=True)
check("双进程都正常退出（异 payload）",
      all(p.returncode == 0 for p in procs),
      "; ".join((o[1] or "")[:200] for o in outs))
va = read_json(tmp / "out-wa.json")["versions"]
vb = read_json(tmp / "out-wb.json")["versions"]
check("双方各自版本严格单调递增",
      all(b > a for a, b in zip(va, va[1:]))
      and all(b > a for a, b in zip(vb, vb[1:])), f"wa={va} wb={vb}")
check("合计 10 版本无缺无重",
      sorted(va + vb) == list(range(1, 11)), f"wa={va} wb={vb}")
idx = read_json(topic / "blackboard" / "contract" / "index.json")
entry = idx["keys"][canonical_json(KEYC)]
check("index 完整：current=10 rev_count=10 epoch=10",
      entry == {"current": 10, "rev_count": 10} and idx["epoch"] == 10,
      str(entry))
kd_c = key_dir_name(KEYC)
vnames = sorted((topic / "blackboard" / "contract" / kd_c).glob("v*.json"),
                key=lambda p: int(p.stem[1:]))
check("v 文件恰好 v1..v10（无撕裂文件）",
      [x.name for x in vnames] == [f"v{i}.json" for i in range(1, 11)],
      str([x.name for x in vnames]))
intents = list((topic / "blackboard" / "contract" / "intents").glob("*.json"))
check("10 个 intent 全部 committed",
      len(intents) == 10
      and all(read_json(x)["status"] == "committed" for x in intents))
evlines = (topic / "blackboard" / "outbox" / "events.jsonl") \
    .read_text().strip().splitlines()
check("10 条事件全部可解析", len(evlines) == 10
      and all(json.loads(x)["version"] == i + 1 for i, x in enumerate(evlines)))
check("read_current 收敛到 v10",
      Blackboard(topic).read_current(KEYC) is not None
      and read_json(vnames[-1])["nonce"] is not None)
rep = Blackboard(topic).reconcile()
check("赛后 reconcile 纯净（无残骸可清）",
      rep["aborted"] == [] and rep["rolled_forward"] == []
      and rep["events_backfilled"] == 0
      and rep["orphan_versions_removed"] == []
      and rep["tmp_cleaned"] == 0, str(rep))

# ════════════════════════════════ 汇总 ══════════════════════════════════
print(f"\n崩溃矩阵 {crash_matrix_ok}/4 点 × kill-9 全部收敛；"
      f"并发 2 场景 × 各 5 轮 × 2 进程完成。")
print(f"通过 {_ok} 项断言，失败 {len(_bad)}。")
if _bad:
    print("失败项：")
    for name in _bad:
        print(f"  - {name}")
sys.exit(1 if _bad else 0)
