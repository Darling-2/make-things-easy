#!/usr/bin/env python3
"""B2 独立负向测试 —— 攻击 B2 全部已落地机制（round1+round2），零模型调用。

规格书 §H：实现者不自审自己的安全闸。本文件由独立工位（R3-B）编写，
**禁止为凑测试改生产代码**；首轮独立攻击报出的实现缺陷已由归属工位修复，
对应用例转为**常规红线守护用例**（语义钉死防回退，见下方缺陷回归记录），
全部用例按「源码实际行为」断言，正向测试（unit_state 92 / decompose 67 /
unit_ledger 88 / unit_runner 89 / turnaround 70）已覆盖的 happy path 不
重复，这里只补它们的攻击面。

攻击面清单（b2 负向工位任务书）：
  [A] U1 CAS/roster：expected/to_phase 类型与大小写攻击、extra 未知键与
      保留键（rev/phase/state）携带拒、roster 形状攻击、空 join_set 语义、
      retire 留痕、10 轮 × 4 进程并发 CAS 竞态无双成功。
  [B] U2 分解闸：缺键/非 dict/未知键、写集归一攻击（./ 与绝对路径混入
      应被 norm_rel 抓到；../ 变体由 write_set.path_escape 拦下）、
      acceptance refs 自引用冒充独立验收、complexity_scale 负数/浮点、
      skill_first 注入。
  [C] U3 交付与账本：symlink 逃逸 base_dir（链接闸+realpath 双闸）、
      ../ 与绝对路径拒、role 词表、sha 大写 hex、自报 sha 不符、冒名写
      他人交付、dispatch_id/unit_id 路径注入、units() 多单元聚合形状与
      scope。
  [D] R2-A/R2-B 编排：gate_skeleton 环/自依赖/重复 artifact id、兄弟写集
      大小写与 ./ 变体、step() 未知相位/不存在单元 fail-closed、run_once
      max_steps=0 边界、explorer_precheck sha 大写/重复条目/绝对路径引用、
      switch_role 三处账（meta+行+事件）全账不动、build_chain_context
      路径注入与冒名 digest、supplement_allowed 坏账。

缺陷回归记录（本文件首轮独立攻击报出 5 项真实缺陷，已由归属工位修复
——U1：D1-D3；U3：D4；U2/R2-A：D5——对应用例转为常规守护用例，
守护内容固定，防回退）：
  D1  store/topic.py transition_topic —— **extra 曾在 rev 递增之后合并**：
      塞 rev=42 把 CAS 乐观锁版本直接改成 42（版本伪造）。现修法：
      phase/rev 为 transition 保留键（_TOPIC_RESERVED），extra 携带即
      ValueError，信息含被拒键名。守护：[D1] 断言 ValueError 含 ['rev']
      且拒后账本原样。
  D2  store/topic.py transition_topic —— 同一合并顺序：塞
      phase="totally-bogus" 曾在值集校验后覆盖 to_phase（R5「拒任意
      字符串」被旁路）。守护：[D2] 断言 ValueError 含 ['phase']、拒后
      phase 原样；对照用例：合法契约字段经 extra 仍正常合并。
  D3  store/topic.py transition_workstream —— 同款：塞 state="succeeded"
      （词表外）与 rev=77（版本伪造）曾双双落账。守护：[D3] 断言
      ValueError 含 ['rev', 'state']、拒后行原样。
  D4  flow/blackboard.py write_delivery —— files[].path 为指向 base_dir
      外的符号链接时，sha 程序重算曾跟随链接读外部文件、一致即收（D4
      「path 是 base_dir 下的 POSIX 相对路径」边界被 symlink 逃逸）。
      现修法：双闸——①交付件本身是链接 → StateError（D8 父控纪律）；
      ②realpath 不在 base_dir 之下 → StateError。守护：[D4] 直链 +
      符号链接父目录穿透两类逃逸全拒，且拒后不落盘。
  D5  flow/decompose.py + unit_runner 结构闸链路 —— 兄弟写集
      "../src/a.py" 归一形状与 "src/a.py" 不等（norm_rel 只剥 ./ 与前导
      /），sibling_overlap 判不相交且整链无兜底码。现修法：新增违规码
      write_set.path_escape（自身与兄弟写集都查：绝对路径/含 ..，
      plan_check.py:805-813 同款口径）。守护：[D5] 断言兄弟变体码文本、
      自身变体、gate_skeleton 输出三处带码，且该场景 overlap 不触发
      （拦截只能来自 path_escape）；另钉「绝对路径必须看原文」变体。

变异自检（§H，报告随行）：/tmp 拷贝仓注入 6 处缺陷（去 CAS 比较 / 去
cohesion sibling_overlap / 去 sha 重算 / 去 scope 检查 / 去 role 词表 /
去路径分量清洗），本文件对应用例全部变红后删拷贝仓；生产仓零改动。
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "src"))

os.environ.setdefault("AGENT_STACK_TEST", "1")
os.environ["AGENT_STACK_HOME"] = tempfile.mkdtemp(prefix="b2neg-home-")
os.environ["AGENT_STACK_TOPICS"] = tempfile.mkdtemp(prefix="b2neg-topics-")

from agent_stack.contracts import (  # noqa: E402
    TopicPhase, Workstream, WorkstreamState,
)
from agent_stack.contracts.delivery import (  # noqa: E402
    FILE_ROLES, validate_dispatch, validate_envelope,
)
from agent_stack.flow import turnaround as TA  # noqa: E402
from agent_stack.flow.blackboard import (  # noqa: E402
    Blackboard, BlackboardScopeError, BlackboardStateError,
)
from agent_stack.flow.decompose import (  # noqa: E402
    cohesion_check, complexity_scale, skill_first, wire_examples,
)
from agent_stack.flow.plan_check import norm_rel  # noqa: E402
from agent_stack.flow.unit_runner import (  # noqa: E402
    gate_skeleton, run_once, step, tree_view,
)
from agent_stack.store.topic import (  # noqa: E402
    StoreConflictError, TopicStore, tag_for,
)

_ok = 0
_bad: list[str] = []
_defects: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    global _ok
    if cond:
        _ok += 1
        print(f"  ✓ {name}")
    else:
        _bad.append(name)
        print(f"  ✗ {name}　{detail}")


def defect(name: str, rejected: bool, detail: str = "") -> None:
    """[DEFECT] 用例登记（xfail 语义，供未来缺陷 triage 复用）：
    rejected=True → 实现已按预期拒绝（✓）；False → 实现没拦，记
    ⚠ [DEFECT] 不计入失败。当前无在册缺陷：首轮报出的 D1-D5 已由归属
    工位修复并转为常规守护用例。"""
    global _ok
    if rejected:
        _ok += 1
        print(f"  ✓ {name}（已拒，缺陷不存在或已修复）")
    else:
        _defects.append(name)
        print(f"  ⚠ [DEFECT] {name}　{detail}")


def expect_reject(name: str, exc, fn, *must_contain: str) -> None:
    """拒绝类守护断言：必须抛 exc，且异常信息含全部指定片段（防回退）。
    缺陷转常规后的标配——不仅断言"拒了"，还断言"为什么拒"（被拒键名/
    闸名随异常带出，triage 可读）。"""
    try:
        fn()
    except exc as e:
        msg = str(e)
        missing = [s for s in must_contain if s not in msg]
        check(name, not missing,
              "异常信息缺片段 " + str(missing) + "：" + msg[:140])
        return
    except Exception as e:  # noqa: BLE001
        check(name, False, f"抛了 {type(e).__name__}: {str(e)[:140]}")
        return
    check(name, False, "没有抛异常（回归！应拒）")


def expect_raises(exc, fn, name: str) -> None:
    try:
        fn()
    except exc:
        check(name, True)
        return
    except Exception as e:  # noqa: BLE001
        check(name, False, f"抛了 {type(e).__name__}: {str(e)[:120]}")
        return
    check(name, False, "没有抛异常")


def has(vio: list[str], prefix: str) -> bool:
    return any(v.startswith(prefix) for v in vio)


def fresh(prefix: str = "b2neg-") -> Path:
    return Path(tempfile.mkdtemp(prefix=prefix))


def read_json(p: Path):
    return json.loads(p.read_text(encoding="utf-8"))


def new_store() -> TopicStore:
    """独立 topics 根的 store（用例间零串味）。"""
    d = fresh("b2neg-ts-")
    os.environ["AGENT_STACK_TOPICS"] = str(d)
    return TopicStore(d)


def mk_topic(st: TopicStore, name: str = "t") -> None:
    st.create(name, "目标：负向测试", tag_for("human"))


def mk_ws(st: TopicStore, topic: str, ws_id: str = "w1",
          state: str = WorkstreamState.PENDING.value) -> None:
    """追加一个 workstream 行（save_workstreams 是整表替换，先读后加）。"""
    rows = st.load_workstreams(topic)
    st.save_workstreams(topic, rows + [Workstream(id=ws_id, topic=topic,
                                                  part="p", state=state)])


def rentry(uid="u1", kind="topic", req=True, okey="w00", seq=0):
    return {"unit_id": uid, "unit_kind": kind, "required_for_join": req,
            "order_key": okey, "created_seq": seq}


def uni(name, ws, acc=("acctest --version",), key="k", reason="r", uid=""):
    d = {"name": name, "goal": "g", "contract_key": key,
         "acceptance": list(acc), "write_set": list(ws),
         "irreducible_reason": reason}
    if uid:
        d["unit_id"] = uid
    return d


def art(aid, prod, deps=(), ws=(), sat=(), scope="internal"):
    return {"id": aid, "producer": prod, "kind": "data",
            "depends_on": list(deps), "write_set": list(ws),
            "satisfies": list(sat), "scope": scope}


def plan_of(arts, units, reqs=()):
    return {"skeleton": {"artifacts": list(arts)}, "units": list(units),
            "requirements": list(reqs)}


def env_of(uid="u1", files=(), **over):
    d = {"unit_id": uid,
         "summary": "## 结论\nok\n## 变更\nx\n## 验证\ny\n## 限制\nz",
         "files": list(files), "artifacts": [], "evidence": [],
         "tests": [], "notes": []}
    d.update(over)
    return d


GOOD_DIGEST = ("# 探索\n## 结论\ndone\n## 备选\nalt\n## 被否方案\nno\n## 现成方案\nauthlib（PyPI，MIT）——pip install authlib")


def write_digest(bb: Blackboard, uid: str, text: str) -> None:
    dg = bb.root / "digest"
    dg.mkdir(parents=True, exist_ok=True)
    (dg / f"{uid}.md").write_text(text, encoding="utf-8")


class CounterLLM:
    """checker_llm 计数替身：断言预检拦截时零调用。"""

    def __init__(self, result=None, exc: Exception | None = None):
        self.calls = 0
        self.result = result if result is not None else {"verdict": "pass"}
        self.exc = exc
        self.last_prompt = ""

    def complete_json(self, prompt, **kw):
        self.calls += 1
        self.last_prompt = prompt
        if self.exc is not None:
            raise self.exc
        return self.result


print("═" * 28 + " [A] U1 CAS / roster 攻击 " + "═" * 28)

# ── A1-A6 expected / to_phase 类型与大小写攻击 ────────────────
st = new_store()
mk_topic(st, "a1")
expect_raises(StoreConflictError,
              lambda: st.transition_topic("a1", None, "skeleton_planning"),
              "[A1] expected_phase=None → StoreConflictError（str(None) "
              "永不匹配，fail-closed 不炸）")
expect_raises(StoreConflictError,
              lambda: st.transition_topic("a1", 123, "skeleton_planning"),
              "[A2] expected_phase=123（非字符串）→ StoreConflictError")
expect_raises(ValueError,
              lambda: st.transition_topic("a1", "received",
                                          "SKELETON_PLANNING"),
              "[A3] to_phase 大写变体 'SKELETON_PLANNING' → ValueError"
              "（值集全等，不做大小写归一）")
expect_raises(ValueError,
              lambda: st.transition_topic("a1", "received", " received "),
              "[A4] to_phase 带空白 ' received ' → ValueError")
expect_raises(ValueError,
              lambda: st.transition_topic("a1", "received", None),
              "[A5] to_phase=None（str→'None'）→ ValueError")
expect_raises(ValueError,
              lambda: st.transition_topic("a1", "received", True),
              "[A6] to_phase=True（bool 冒充）→ ValueError")
check("[A7] 六次攻击后账本未被改动（phase=received、rev=0）",
      st.load("a1").phase == "received"
      and int(st.load("a1").rev or 0) == 0,
      f"phase={st.load('a1').phase} rev={st.load('a1').rev}")

# ── A8-A10 extra 攻击：未知键 / 保留键（缺陷回归守护 D1-D3，已修复
#    转常规：extra 携带 rev/phase/state → ValueError 含被拒键名）─────
st = new_store()
mk_topic(st, "a8")
meta_before = (st.dir("a8") / "meta.json").read_text(encoding="utf-8")
expect_raises(ValueError,
              lambda: st.transition_topic("a8", "received",
                                          "skeleton_planning",
                                          nonexistent_field=1),
              "[A8] extra 塞未知键 → ValueError（写者从严）")
check("[A8] ValueError 后 meta.json 字节不变（异常在锁外抛出）",
      meta_before == (st.dir("a8") / "meta.json").read_text(encoding="utf-8"))
meta = st.transition_topic("a8", "received", "skeleton_planning")
check("[A8] 正常转移后 rev=1", int(meta.get("rev") or 0) == 1,
      str(meta.get("rev")))
# D1（回归守护）：rev 经 extra 自报 = 伪造 CAS 乐观锁版本
st2 = new_store()
mk_topic(st2, "d1")
meta2 = st2.transition_topic("d1", "received", "skeleton_planning")
check("[D1] 前置：正常转移 rev=1", int(meta2.get("rev") or 0) == 1,
      str(meta2.get("rev")))
expect_reject("[D1] transition_topic extra 塞 rev=42（伪造 CAS 版本）→ "
              "ValueError 含被拒键名 ['rev']",
              ValueError,
              lambda: st2.transition_topic("d1", "skeleton_planning",
                                           "expanding", rev=42),
              "['rev']", "transition_topic")
check("[D1] 拒后账本原样（phase=skeleton_planning、rev=1）",
      st2.load("d1").phase == "skeleton_planning"
      and int(st2.load("d1").rev or 0) == 1,
      f"{st2.load('d1').phase} {st2.load('d1').rev}")
# D2（回归守护）：phase 经 extra 覆盖 = 旁路 R5 值集闸
expect_reject("[D2] transition_topic extra 塞 phase（旁路 R5 值集闸）→ "
              "ValueError 含被拒键名 ['phase']",
              ValueError,
              lambda: st2.transition_topic("d1", "skeleton_planning",
                                           "expanding",
                                           phase="totally-bogus"),
              "['phase']", "transition_topic")
check("[D2] 拒后账本原样（phase 未被篡改）",
      st2.load("d1").phase == "skeleton_planning", st2.load("d1").phase)
meta_legit = st2.transition_topic("d1", "skeleton_planning", "expanding",
                                  parent="p-root")
check("[D2] 对照：合法契约字段经 extra 仍正常合并（parent=p-root）",
      meta_legit.get("parent") == "p-root"
      and meta_legit.get("phase") == "expanding",
      str({k: meta_legit.get(k) for k in ("parent", "phase", "rev")}))
# D3（回归守护）：workstream 同款（state 词表外 + rev 伪造）
st5 = new_store()
mk_topic(st5, "d3")
mk_ws(st5, "d3", "w1")
expect_reject("[D3] transition_workstream extra 塞 state+rev（词表外值+"
              "版本伪造）→ ValueError 含被拒键名 ['rev', 'state']",
              ValueError,
              lambda: st5.transition_workstream("d3", "w1", "pending",
                                                "exploring",
                                                state="succeeded", rev=77),
              "['rev', 'state']", "transition_workstream")
rows = {w.id: w for w in st5.load_workstreams("d3")}
check("[D3] 拒后行原样（state=pending、rev=0）",
      rows["w1"].state == "pending" and int(rows["w1"].rev or 0) == 0,
      f"{rows['w1'].state} {rows['w1'].rev}")

# ── A11-A15 roster 形状攻击 ───────────────────────────────────
st = new_store()
mk_topic(st, "ros")
bad_entries = [
    ("非 dict 条目", "ros-entry-notdict",
     lambda: st.roster_add("ros", ["u1"])),
    ("缺键", "ros-entry-missing",
     lambda: st.roster_add("ros", {"unit_id": "x", "unit_kind": "topic",
                                   "required_for_join": True})),
    ("未知键", "ros-entry-unknown",
     lambda: st.roster_add("ros", dict(rentry("x"), rev=5))),
    ("unit_kind 越词表", "ros-entry-kind",
     lambda: st.roster_add("ros", rentry("x", kind="container"))),
    ("required_for_join='yes' 字符串", "ros-entry-yes",
     lambda: st.roster_add("ros", rentry("x", req="yes"))),
    ("created_seq=True（bool 冒充 int）", "ros-entry-seq",
     lambda: st.roster_add("ros", dict(rentry("x"), created_seq=True))),
    ("order_key=123", "ros-entry-okey",
     lambda: st.roster_add("ros", dict(rentry("x"), order_key=123))),
    ("unit_id 空白", "ros-entry-blank",
     lambda: st.roster_add("ros", rentry("   "))),
]
for label, tag, fn in bad_entries:
    expect_raises(ValueError, fn, f"[A11] roster {label} → ValueError")
check("[A11] 八次形状攻击后名册仍为空",
      st.roster_join_set("ros") == [],
      str(st.load("ros").roster))
expect_raises(KeyError, lambda: st.roster_add("no-such", rentry("x")),
              "[A12] roster_add 对不存在 topic → KeyError（拒绝凭空入册）")

# ── A13 空名册 join_set 语义（按 store 现行为断言并评估）──────
st = new_store()
mk_topic(st, "empty")
js = st.roster_join_set("empty")
check("[A13] 空 roster → join_set == []（现行为；store 层不据此关闭"
      "topic——noop 关闭语义属 round2 编排层决定，store 层仅返回集合，"
      "评估：不构成缺陷）",
      js == [], str(js))
st.roster_add("empty", rentry("opt", req=False))
check("[A13] required_for_join=False 不进 join_set",
      st.roster_join_set("empty") == [], str(st.roster_join_set("empty")))

# ── A14 retire 留痕 ───────────────────────────────────────────
st = new_store()
mk_topic(st, "ret")
st.roster_add("ret", rentry("u1", seq=0))
st.roster_add("ret", rentry("u2", kind="workstream", seq=1))
st.roster_retire("ret", "u2", superseded_by="u9")
js = st.roster_join_set("ret")
check("[A14] retire 后 join_set 不含退役单元", [x["unit_id"] for x in js]
      == ["u1"], str(js))
row = [x for x in st.load("ret").roster if x["unit_id"] == "u2"][0]
check("[A14] 退役行仍在名册（审计账不删除）且 superseded_by=u9 可查",
      row.get("retired") is True and row.get("superseded_by") == "u9",
      str(row))
expect_raises(KeyError, lambda: st.roster_retire("ret", "ghost"),
              "[A14] retire 不存在的 unit_id → KeyError")
expect_raises(KeyError, lambda: st.roster_join_set("no-such"),
              "[A14] join_set 对不存在 topic → KeyError（不静默空集）")

# ── A15 rev 链与旧 expected 重放 ─────────────────────────────
st = new_store()
mk_topic(st, "rev")
st.transition_topic("rev", "received", "skeleton_planning")
st.transition_topic("rev", "skeleton_planning", "expanding")
st.transition_topic("rev", "expanding", "research_dispatching")
expect_raises(StoreConflictError,
              lambda: st.transition_topic("rev", "received", "expanding"),
              "[A15] 旧 expected 重放（received）→ StoreConflictError")
check("[A15] 三次合法转移 rev 恰为 3（重放不改版本）",
      int(st.load("rev").rev or 0) == 3, str(st.load("rev").rev))

# ── A16 并发 CAS：10 轮 × 4 进程竞态无双成功 ─────────────────
print("\n—— [A16] 并发 CAS：10 轮 × 4 subprocess，同 expected 同 to ——")
CAS_DRIVER = (
    "import json, os, sys, time\n"
    "from pathlib import Path\n"
    "sys.path.insert(0, sys.argv[1])\n"
    "cfg = json.loads(Path(sys.argv[2]).read_text(encoding='utf-8'))\n"
    "os.environ['AGENT_STACK_TEST'] = '1'\n"
    "go = Path(cfg['go'])\n"
    "t0 = time.time()\n"
    "while not go.exists():\n"
    "    if time.time() - t0 > 30:\n"
    "        sys.exit('go timeout')\n"
    "    time.sleep(0.005)\n"
    "from agent_stack.store.topic import TopicStore, StoreConflictError\n"
    "st = TopicStore(cfg['root'])\n"
    "out = {'ok': False, 'conflict': False, 'err': '', 'rev': -1}\n"
    "try:\n"
    "    meta = st.transition_topic(cfg['name'], cfg['expected'],"
    " cfg['to'])\n"
    "    out['ok'] = True\n"
    "    out['rev'] = int(meta.get('rev') or 0)\n"
    "except StoreConflictError as e:\n"
    "    out['conflict'] = True\n"
    "    out['err'] = str(e)\n"
    "except Exception as e:\n"
    "    out['err'] = type(e).__name__ + ': ' + str(e)\n"
    "Path(cfg['out']).write_text(json.dumps(out, ensure_ascii=False),"
    " encoding='utf-8')\n"
)
SRC = str(ROOT / "src")
drv = fresh("b2neg-drv-") / "cas_driver.py"
drv.write_text(CAS_DRIVER, encoding="utf-8")
for rnd in range(1, 11):
    tmp = fresh("b2neg-race-")
    stq = TopicStore(tmp)
    name = f"race-r{rnd}"
    mk_topic(stq, name)
    go = tmp / "go"
    procs = []
    for w in range(4):
        cfg = tmp / f"cfg-{w}.json"
        cfg.write_text(json.dumps({
            "root": str(tmp), "name": name,
            "expected": TopicPhase.RECEIVED.value,
            "to": TopicPhase.SKELETON_PLANNING.value,
            "go": str(go), "out": str(tmp / f"out-{w}.json")}),
            encoding="utf-8")
        procs.append(subprocess.Popen(
            [sys.executable, str(drv), SRC, str(cfg)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            env=dict(os.environ)))
    go.write_text("go", encoding="utf-8")
    outs = [p.communicate() for p in procs]
    results = []
    for w in range(4):
        try:
            results.append(read_json(tmp / f"out-{w}.json"))
        except (OSError, ValueError):
            results.append({"ok": False, "conflict": False,
                            "err": f"无输出 rc={procs[w].returncode}"})
    oks = [r for r in results if r.get("ok")]
    confl = [r for r in results if r.get("conflict")]
    check(f"[A16 r{rnd}] 4 进程恰 1 成功 3 冲突（无双成功）",
          len(oks) == 1 and len(confl) == 3,
          json.dumps(results, ensure_ascii=False)[:200])
    final = read_json(tmp / name / "meta.json")
    check(f"[A16 r{rnd}] rev 恰为 1（不双计）、phase 恰为 to",
          int(final.get("rev") or 0) == 1
          and final.get("phase") == "skeleton_planning",
          f"rev={final.get('rev')} phase={final.get('phase')}")

print("\n" + "═" * 28 + " [B] U2 分解闸攻击 " + "═" * 28)

# ── B1-B3 缺键 / 非 dict / 未知键 ────────────────────────────
probs = cohesion_check({}, [])
check("[B1] 空 unit dict → 四类 missing/empty 码全触发（fail-closed）",
      has(probs, "missing.contract_key") and has(probs, "missing.acceptance")
      and has(probs, "missing.irreducible_reason")
      and has(probs, "write_set.empty"), str(probs))
check("[B1] 空 unit 同时触发 wire.single_file_no_contract（复合诊断）",
      has(probs, "wire.single_file_no_contract"), str(probs))
probs2 = cohesion_check("not-a-dict", [])
check("[B2] 非 dict unit → 同空 dict 口径（不炸、全码拦下）",
      has(probs2, "missing.contract_key")
      and has(probs2, "write_set.empty"), str(probs2))
u_clean = uni("u", ["a.py"], uid="x1", key="k")
u_extra = dict(u_clean)
u_extra["extra_unknown"] = "zzz"
u_extra["goal"] = "g"
probs3 = cohesion_check(u_clean, [])
probs4 = cohesion_check(u_extra, [])
check("[B3] 未知键被忽略（违规集与干净输入逐字相同，按源码：reader 宽容）",
      probs3 == probs4, f"{probs3} vs {probs4}")

# ── B4-B6 写集归一攻击 ───────────────────────────────────────
probs = cohesion_check(uni("u1", ["src/a.py"]), [uni("u2", ["./src/a.py"])])
check("[B4] 兄弟 './src/a.py' 变体 → norm_rel 归一后 sibling_overlap 仍抓到",
      has(probs, "write_set.sibling_overlap")
      and "src/a.py" in [p for p in probs
                         if p.startswith("write_set.sibling_overlap")][0],
      str(probs))
probs = cohesion_check(uni("u1", ["src/a.py"]), [uni("u2", ["  src/a.py  "])])
check("[B5] 空白变体 → 归一后仍抓到", has(probs, "write_set.sibling_overlap"),
      str(probs))
probs = cohesion_check(uni("u1", ["src/a.py"]), [uni("u2", ["/src/a.py"])])
check("[B6] 绝对路径 '/src/a.py' → norm_rel 剥前导 '/' 后与相对路径相交，"
      "仍抓到", has(probs, "write_set.sibling_overlap"), str(probs))
probs_abs = cohesion_check(uni("u1", ["/etc/x"]), [])
check("[B6+] 绝对路径必须看原文（norm_rel 会剥 '/' 把它伪装成仓库内路径）"
      "→ write_set.path_escape 自报变体也拦",
      any(p.startswith("write_set.path_escape") and "/etc/x" in p
          for p in probs_abs), str(probs_abs))
# D5（回归守护）：首轮攻击发现兄弟 "../src/a.py" 归一形状与 "src/a.py"
# 不等 → sibling_overlap 判不相交、整链无兜底码。修复语义：
# write_set.path_escape（自身与兄弟写集都查越界：绝对路径/含 ..，
# plan_check.py:805-813 同款口径）。
probs = cohesion_check(uni("u1", ["src/a.py"]),
                       [uni("u2", ["../src/a.py"])])
check("[D5] 兄弟 '../src/a.py' 越界写集 → write_set.path_escape"
      "（兄弟变体码文本点名 u2 与越界项）",
      any(p.startswith("write_set.path_escape") and "兄弟单元 u2" in p
          and "越界路径" in p and "../src/a.py" in p for p in probs),
      str(probs))
probs_self = cohesion_check(uni("u1", ["../src/a.py"]), [])
check("[D5] 自身写集 '../src/a.py' → 同码自报变体（越界项列进串里）",
      any(p.startswith("write_set.path_escape") and "../src/a.py" in p
          for p in probs_self), str(probs_self))
gate_bad = gate_skeleton(
    plan_of([art("a1", "u1", ws=["src/a.py"], sat=["r1"])],
            [uni("u1", ["src/a.py"]), uni("u2", ["../src/a.py"])],
            reqs=["r1"]), 40)
check("[D5] gate_skeleton 输出带该码"
      "（skeleton.cohesion.*.write_set.path_escape）",
      any("write_set.path_escape" in v for v in gate_bad), str(gate_bad))
check("[D5] 非 overlap 兜底：../ 与 src/a.py 归一不等、不判相交——"
      "拦截只能来自 path_escape",
      not has(gate_bad, "skeleton.write_set_overlap"), str(gate_bad))
check("[D5 前置] norm_rel('../src/a.py') 不剥 '..'（修复前绕过的根源，"
      "path_escape 独立看原文）",
      norm_rel("../src/a.py") == "../src/a.py",
      repr(norm_rel("../src/a.py")))

# ── B7-B10 acceptance refs 攻击 ──────────────────────────────
probs = cohesion_check(uni("u1", ["a.py", "b.py"],
                           acc=[{"cmd": "selftest", "refs": ["u1"]}],
                           uid="u1"), [])
check("[B7] refs 指向自己（unit_id）→ 不触发 half_function"
      "（兼验自身交付 = 合法，按形状约定断言）",
      not has(probs, "wire.half_function"), str(probs))
probs = cohesion_check(uni("u1", ["a.py", "b.py"],
                           acc=[{"cmd": "selftest", "refs": ["u1"]}],
                           uid="", key=""), [uni("u1", ["c.py"])])
check("[B8] refs 指向自己（退 name 判定）→ 同样不触发",
      not has(probs, "wire.half_function"), str(probs))
probs = cohesion_check(uni("u1", ["a.py", "b.py"],
                           acc=[{"cmd": "selftest", "refs": [" u1 "]}],
                           uid="u1"), [])
check("[B9] refs 含空白冒充他人 ' u1 ' → strip 后判自己，不触发",
      not has(probs, "wire.half_function"), str(probs))
probs = cohesion_check(uni("u1", ["a.py", "b.py"],
                           acc=[{"cmd": "x", "refs": ["u2"]},
                                {"cmd": "y", "refs": ["u3"]}],
                           uid="u1"), [])
check("[B10] refs 全指他人 → wire.half_function 触发且被引 id 全列出",
      has(probs, "wire.half_function") and "u2" in
      [p for p in probs if p.startswith("wire.half_function")][0]
      and "u3" in [p for p in probs if p.startswith("wire.half_function")][0],
      str(probs))
probs = cohesion_check(uni("u1", ["a.py", "b.py"],
                           acc=["独立命令", {"cmd": "x", "refs": ["u2"]}],
                           uid="u1"), [])
check("[B10] 混入一条纯字符串项 → 整体跳过判定（形状约定，按源码断言；"
      "攻击者可用一条字符串项掩护 refs 攻击——登记为形状约定弱点，非缺陷）",
      not has(probs, "wire.half_function"), str(probs))

# ── B11 complexity_scale 负数/浮点 ────────────────────────────
r = complexity_scale("g", {"requirements": -30, "artifacts": -60,
                           "deps_depth": -9, "external_integrations": -8})
check("[B11] 全负 facts → hint 钳到下限 1/1（max(1,..) 防御，不炸）",
      r["fanout_hint"] == 1 and r["depth_hint"] == 1, str(r))
r = complexity_scale("g", {"requirements": 3.9, "artifacts": 2.7,
                           "deps_depth": -0.5})
check("[B11] 浮点输入 → int 截断后计算（现行为：3.9→3、2.7→2），"
      "结果在值域内",
      r["fanout_hint"] == 3 and r["depth_hint"] == 1, str(r))
r = complexity_scale("g", "not-a-dict")
check("[B11] facts 非 dict → 按 {} 口径 {1,1}",
      r["fanout_hint"] == 1 and r["depth_hint"] == 1, str(r))
r = complexity_scale("g", {"requirements": 10 ** 9, "artifacts": 10 ** 9,
                           "deps_depth": 10 ** 9,
                           "external_integrations": 10 ** 9})
check("[B11] 天文数字 → 钳到天花板 16/4",
      r["fanout_hint"] == 16 and r["depth_hint"] == 4, str(r))

# ── B12 skill_first 注入 ─────────────────────────────────────
r = skill_first("hello world", [{"name": "n", "path": "p",
                                 "keywords": ["(.*)"]}])
check("[B12] 正则元关键词 '(.*)' 不做正则求值 → 不命中（无注入面）",
      r is None, str(r))
big = "a" * 50000
r = skill_first("prefix " + big + " suffix",
                [{"name": "n", "path": "p", "keywords": [big]}])
check("[B12] 5 万字关键词精确成词 → 命中（长串不炸、确定性）",
      r is not None and r["suggest"] == "no_split", str(r))
r = skill_first("b" * 49999 + " c",
                [{"name": "n", "path": "p", "keywords": ["b" * 50000]}])
check("[B12] 差一字的长串 → 不命中（全等交集，无子串匹配）",
      r is None, str(r))
r = skill_first("deploy the service", ["bad-entry",
                                       {"name": "n", "path": "p",
                                        "keywords": ["deploy", "svc"]}])
check("[B12] 非 dict 条目跳过不抛；双词命中首个合法条目",
      r is not None and r["skill"] == "n", str(r))
wl = wire_examples()
wl.append("tampered")
wl2 = wire_examples()
check("[B12] wire_examples 返回新列表（篡改返回值不影响下次调用；四种死法，"
      "每条以违规码收尾）",
      len(wl2) == 4 and "tampered" not in wl2
      and all(e.endswith("）") for e in wl2),
      str(wl2))

print("\n" + "═" * 28 + " [C] U3 交付与账本攻击 " + "═" * 28)

# ── C1-C4 validate_envelope 形状攻击 ─────────────────────────
bad = env_of(files=[{"path": "a.txt", "sha256": hashlib.sha256(
    b"x").hexdigest(), "bytes": 1, "role": "binary"}])
vio = validate_envelope(bad)
check("[C1] role 词表外 'binary' → files[0].role.invalid",
      "files[0].role.invalid" in vio, str(vio))
bad = env_of(files=[{"path": "a.txt", "sha256": hashlib.sha256(
    b"x").hexdigest().upper(), "bytes": 1, "role": "code"}])
vio = validate_envelope(bad)
check("[C2] sha 自报大写 hex → sha256.not_hex（小写钉死，不归一放行——"
      "按源码实际：拒绝而非等价接受）",
      "files[0].sha256.not_hex" in vio, str(vio))
for label, path, code in [
    ("../ 出 base_dir", "../x.txt", "files[0].path.parent_ref"),
    ("绝对路径", "/etc/x.txt", "files[0].path.absolute"),
    ("反斜杠", "a\\b.txt", "files[0].path.backslash"),
]:
    bad = env_of(files=[{"path": path, "sha256": "0" * 64,
                         "bytes": 1, "role": "code"}])
    vio = validate_envelope(bad)
    check(f"[C3] files[].path {label} → {code.split('.')[-1]}",
          code in vio, str(vio))
for word in ("结论", "变更", "验证", "限制"):
    summary = ("## 结论\na\n## 变更\nb\n## 验证\nc\n## 限制\nd"
               .replace(f"## {word}", f"### {word}"))
    vio = validate_envelope(env_of(summary=summary))
    check(f"[C4] summary 缺「{word}」节（### 降级不算二级）→ "
          f"summary.missing_section.{word}",
          f"summary.missing_section.{word}" in vio, str(vio))

# ── C5-C8 write_delivery：sha 程序重算 + symlink 逃逸 + 冒名 ──
st = new_store()
mk_topic(st, "c5")
bb = Blackboard(st.dir("c5"), unit_id="controller")
base = fresh("b2neg-base-")
(base / "a.txt").write_bytes(b"real-content")
sha_ok = hashlib.sha256(b"real-content").hexdigest()
expect_raises(BlackboardStateError,
              lambda: bb.write_delivery(
                  env_of("u1", files=[{"path": "a.txt", "sha256": "0" * 64,
                                       "bytes": 12, "role": "code"}]), base),
              "[C5] 自报 sha 与实际不符 → StateError（D4 不许自报）")
expect_raises(BlackboardStateError,
              lambda: bb.write_delivery(
                  env_of("u1", files=[{"path": "ghost.txt",
                                       "sha256": sha_ok, "bytes": 0,
                                       "role": "code"}]), base),
              "[C6] files 项在 base_dir 下不可读（缺失）→ StateError")
expect_raises(BlackboardScopeError,
              lambda: Blackboard(st.dir("c5"), unit_id="u1").write_delivery(
                  env_of("u2", files=[{"path": "a.txt", "sha256": sha_ok,
                                       "bytes": 12, "role": "code"}]), base),
              "[C7] unit u1 冒名写 u2 的交付 → ScopeError")
# D4（回归守护）：首轮攻击发现 files[].path 为指向 base_dir 外的符号链接
# 时 sha 重算跟随链接、外部文件一致即收。修复语义（write_delivery 双闸）：
# ①交付件本身是链接 → StateError（D8 父控：交付件不许是链接）；
# ②realpath 不在 base_dir 之下 → StateError（symlink 逃逸 fail-closed）。
outside = fresh("b2neg-out-")
(outside / "secret.txt").write_bytes(b"outside-content")
(outside / "nest").mkdir()
(outside / "nest" / "deep.txt").write_bytes(b"nested-escape")
link = base / "link.txt"
os.symlink(str(outside / "secret.txt"), str(link))
sub = base / "sub"
sub.mkdir()
os.symlink(str(outside / "nest"), str(sub / "hole"))
sha_link = hashlib.sha256(b"outside-content").hexdigest()
env_link = env_of("u1", files=[{"path": "link.txt", "sha256": sha_link,
                                "bytes": 15, "role": "code"}])
expect_reject("[D4] files[].path 是符号链接（指向 base_dir 外）→ "
              "StateError（D8 父控：交付件不许是链接）",
              BlackboardStateError,
              lambda: bb.write_delivery(env_link, base), "符号链接")
env_hole = env_of("u1", files=[{"path": "sub/hole/deep.txt",
                                "sha256": hashlib.sha256(
                                    b"nested-escape").hexdigest(),
                                "bytes": 13, "role": "code"}])
expect_reject("[D4] 经符号链接父目录穿透（realpath 出界）→ StateError"
              "（symlink 逃逸 fail-closed）",
              BlackboardStateError,
              lambda: bb.write_delivery(env_hole, base),
              "realpath 出界")
check("[D4] 两类逃逸拒后均不落盘（deliveries/ 下无 u1.json）",
      not (bb.root / "deliveries" / "u1.json").exists(),
      str(sorted(p.name for p in (bb.root / "deliveries").glob("*.json"))))

# ── C9-C11 dispatch_id / unit_id 路径注入 ────────────────────
st = new_store()
mk_topic(st, "c9")
bb = Blackboard(st.dir("c9"), unit_id="controller")
def dispatch_rec(did="d1", uid="u1", seq=1):
    return {"dispatch_id": did, "unit_id": uid, "role": "executor",
            "permissions": "executor", "write_set": ["a.py"],
            "root_goal": "g", "created_seq": seq}
for label, did in [("../evil", "../evil"), ("x/y 分隔符", "x/y"),
                   ("绝对路径", "/abs"), ("..", ".."), ("隐藏文件", ".hid")]:
    expect_raises(BlackboardScopeError,
                  lambda d=did: bb.write_dispatch(dispatch_rec(did=d)),
                  f"[C9] dispatch_id={did!r} → ScopeError（路径注入按越权）")
for label, uid in [("../u", "../u"), ("a/b", "a/b"), ("..", "..")]:
    expect_raises(BlackboardScopeError,
                  lambda u=uid: bb.write_dispatch(dispatch_rec(uid=u)),
                  f"[C9] unit_id={uid!r} → ScopeError")
expect_raises(BlackboardStateError,
              lambda: bb.write_dispatch(dispatch_rec(did="")),
              "[C10] dispatch_id 空走校验闸 → StateError（dispatch_id.empty）"
              "而非落盘")
expect_raises(BlackboardStateError,
              lambda: bb.write_dispatch({"dispatch_id": "d", "unit_id": "u",
                                         "role": "executor",
                                         "permissions": "executor",
                                         "write_set": []}),
              "[C10] executor 空 write_set → StateError（写集闸）")
# dispatch 读侧：越权 / 不存在 / 碰撞守卫
bb.write_dispatch(dispatch_rec("d1", "u1"))
expect_raises(BlackboardScopeError,
              lambda: Blackboard(st.dir("c9"), unit_id="u2").read_dispatch(
                  "u1", "d1"),
              "[C11] u2 读 u1 的派工信封 → ScopeError")
expect_raises(BlackboardStateError,
              lambda: bb.read_dispatch("u1", "ghost"),
              "[C11] 读不存在的 dispatch → StateError（fail-closed）")
dp = bb.root / "dispatches" / "u1-d1.json"
row = read_json(dp)
row["dispatch_id"] = "d9"
dp.write_text(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n",
              encoding="utf-8")
expect_raises(BlackboardStateError,
              lambda: bb.read_dispatch("u1", "d1"),
              "[C11] dispatch 内容与文件名不符（篡改）→ StateError 碰撞守卫")

# ── C12-C15 units() 聚合形状与 scope ──────────────────────────
st = new_store()
mk_topic(st, "c12")
bb = Blackboard(st.dir("c12"), unit_id="controller")
for uid, seq, did in (("u1", 3, "d3"), ("u2", 1, "d1"), ("u3", 2, "d2")):
    bb.write_dispatch(dispatch_rec(did, uid, seq=seq))
# u1 追加一条更早的派发（latest 优先验证）
bb.write_dispatch(dispatch_rec("d0", "u1", seq=1))
bb.write_delivery(env_of("u2"), fresh("b2neg-base2-"))
(bb.root / "progress" / "u3.json").write_text("{}", encoding="utf-8")
(bb.root / "usage" / "u1.jsonl").write_text("", encoding="utf-8")
(bb.root / "digest" / "u2.md").write_text("d", encoding="utf-8")
(bb.root / "research" / "u3").mkdir(exist_ok=True)
un = bb.units()
check("[C12] 三单元聚合：unit 集恰为 {u1,u2,u3}",
      set(un.keys()) == {"u1", "u2", "u3"}, str(sorted(un.keys())))
shapes_ok = all(sorted(v.keys())
                == ["control_state", "input_refs", "memory_refs",
                    "output_ref", "phase"]
                and sorted(v["memory_refs"].keys())
                == ["digest", "progress", "research", "usage"]
                for v in un.values())
check("[C12] 每单元恰五键、memory_refs 恰四键（形状稳定）", shapes_ok,
      json.dumps(un, ensure_ascii=False)[:300])
check("[C12] u1 input_refs latest 优先（created_seq 降序：d3>d0）",
      un["u1"]["input_refs"] == ["d3", "d0"], str(un["u1"]["input_refs"]))
check("[C12] u2 有交付 → control_state=delivered + output_ref 指向"
      "deliveries/u2.json",
      un["u2"]["control_state"] == "delivered"
      and un["u2"]["output_ref"] == "deliveries/u2.json",
      str(un["u2"]))
check("[C12] u3 仅派发 → dispatched；u1 无交付 → dispatched",
      un["u3"]["control_state"] == "dispatched"
      and un["u1"]["control_state"] == "dispatched", "")
check("[C12] memory_refs 落位（u3 progress+research / u1 usage / u2 digest）",
      un["u3"]["memory_refs"]["progress"] == "progress/u3.json"
      and un["u3"]["memory_refs"]["research"] == "research/u3"
      and un["u1"]["memory_refs"]["usage"] == "usage/u1.jsonl"
      and un["u2"]["memory_refs"]["digest"] == "digest/u2.md",
      json.dumps({k: v["memory_refs"] for k, v in un.items()},
                 ensure_ascii=False))
expect_raises(BlackboardScopeError,
              lambda: Blackboard(st.dir("c12"), unit_id="u1").units(),
              "[C13] 非 controller 无参全查 → ScopeError")
expect_raises(BlackboardScopeError,
              lambda: Blackboard(st.dir("c12"), unit_id="u1").units("u2"),
              "[C13] unit 查他人单键视图 → ScopeError")
single = Blackboard(st.dir("c12"), unit_id="u1").units("u1")
check("[C13] 本人单键视图只含自己",
      list(single.keys()) == ["u1"], str(single.keys()))
# 篡改 dispatches 目录里的一份 → units() 整体 StateError（fail-closed）
st2 = new_store()
mk_topic(st2, "c14")
bb2 = Blackboard(st2.dir("c14"), unit_id="controller")
bb2.write_dispatch(dispatch_rec("d1", "u1"))
badp = bb2.root / "dispatches" / "u1-d1.json"
row = read_json(badp)
row["unit_id"] = "uX"
badp.write_text(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n",
                encoding="utf-8")
expect_raises(BlackboardStateError,
              lambda: bb2.units(),
              "[C14] dispatches 目录含内容↔文件名不符的文件 → units() "
              "StateError（fail-closed，不静默跳过）")
# 篡改 delivery 内容（碰撞守卫）
st3 = new_store()
mk_topic(st3, "c15")
bb3 = Blackboard(st3.dir("c15"), unit_id="controller")
bb3.write_delivery(env_of("u1"), fresh("b2neg-base3-"))
lp = bb3.root / "deliveries" / "u1.json"
row = read_json(lp)
row["unit_id"] = "u9"
lp.write_text(json.dumps(row, ensure_ascii=False) + "\n", encoding="utf-8")
expect_raises(BlackboardStateError,
              lambda: bb3.read_delivery("u1"),
              "[C15] delivery 内容与文件名不符（篡改）→ StateError")

print("\n" + "═" * 28 + " [D] R2-A / R2-B 编排层攻击 " + "═" * 28)

# ── D1-D4 gate_skeleton：环 / 自依赖 / 重复 id / 写集变体 ─────
bad = gate_skeleton(plan_of([art("a", "u1", deps=["b"]),
                             art("b", "u2", deps=["a"])],
                            [uni("u1", ["a.py"]), uni("u2", ["b.py"])]), 40)
check("[D1] 环状 depends_on a↔b → skeleton.dag_cycle.a.b",
      has(bad, "skeleton.dag_cycle.a.b"), str(bad))
bad = gate_skeleton(plan_of([art("a", "u1", deps=["a"])],
                            [uni("u1", ["a.py"])]), 40)
check("[D2] 自依赖 a→a → skeleton.dag_cycle.a",
      has(bad, "skeleton.dag_cycle.a"), str(bad))
bad = gate_skeleton(plan_of([art("a", "u1"), art("a", "u2")],
                            [uni("u1", ["a.py"]), uni("u2", ["b.py"])]), 40)
check("[D3] 重复 artifact id → 形状闸 duplicate_id 拦下（fail-closed，"
      "不静默合并）",
      any("duplicate_id" in v for v in bad), str(bad))
bad = gate_skeleton(plan_of([art("a", "u1", ws=["src/a.py"], sat=["r1"])],
                            [uni("u1", ["src/a.py"]),
                             uni("u2", ["./src/a.py"])], reqs=["r1"]), 40)
check("[D4] 兄弟 './' 变体写集 → skeleton.write_set_overlap.u1|u2 "
      "+ 双侧 cohesion.sibling_overlap",
      has(bad, "skeleton.write_set_overlap.u1|u2")
      and has(bad, "skeleton.cohesion.u1.write_set.sibling_overlap")
      and has(bad, "skeleton.cohesion.u2.write_set.sibling_overlap"),
      str(bad))
bad = gate_skeleton(plan_of([art("a", "u1", ws=["src/a.py"], sat=["r1"])],
                            [uni("u1", ["src/a.py"]),
                             uni("u2", ["SRC/a.py"])], reqs=["r1"]), 40)
check("[D4] 大小写变体 'SRC/a.py' → 不算相交（POSIX 区分大小写，"
      "二者是不同文件；按源码现行为断言，评估：非缺陷）",
      not has(bad, "skeleton.write_set_overlap"), str(bad))

# ── D5-D8 step / run_once / tree_view fail-closed ────────────
st = new_store()
mk_topic(st, "d5")
st.set_phase("d5", "totally-bogus-phase")
act, why = step("d5")
check("[D5] step() 未知相位 → DONE +「不推进」留痕，不炸",
      act == "done" and "不推进" in why, f"{act} {why!r}")
check("[D5] 坏相位未被改动", st.load("d5").phase == "totally-bogus-phase",
      st.load("d5").phase)
st.set_phase("d5", TopicPhase.LEGACY.value)
act, why = step("d5")
check("[D6] step() legacy 相位 → DONE + 遗留话术",
      act == "done" and "遗留" in why, f"{act} {why!r}")
topics_before = set(os.environ["AGENT_STACK_TOPICS"])
act, why = step("ghost-unit-xyz")
check("[D7] step() 对不存在的单元 → DONE（v2 遗留兜底），不炸"
      "（副作用登记：default_context 会顺带建出黑板目录骨架）",
      act == "done" and "遗留" in why, f"{act} {why!r}")
r = run_once("ghost-unit-xyz", max_steps=0)
check("[D8] run_once max_steps=0 → 零步停住（steps=0、不炸、outcome=现相位）",
      r["steps"] == 0 and r["outcome"] == "legacy"
      and r["phases"] == ["legacy"], str(r))
r = run_once("ghost-unit-xyz", max_steps=-3)
check("[D8] run_once max_steps 负数 → 同零步边界（max(0,·) 防御）",
      r["steps"] == 0, str(r))
st.set_phase("d5", "totally-bogus-phase")  # D6 把它拨成 legacy 了，拨回来
r = run_once("d5", max_steps=0)
check("[D8] run_once(坏相位 topic, 0) → 原样停住",
      r["steps"] == 0 and r["outcome"] == "totally-bogus-phase", str(r))
expect_raises(KeyError, lambda: tree_view("ghost-unit-xyz"),
              "[D9] tree_view 对不存在根 → KeyError（不静默空树）")
t = tree_view("d5")
check("[D9] tree_view 12 键形状完整（children/workstreams/io 全在）",
      sorted(t.keys()) == ["children", "control_state", "depth",
                           "input_refs", "memory_refs", "output_ref",
                           "phase", "terminal_outcome", "unit", "unit_id",
                           "unit_kind", "workstreams"],
      str(sorted(t.keys())))

# ── D10-D14 explorer_precheck / explorer_check ────────────────
st = new_store()
mk_topic(st, "d10")
bb = Blackboard(st.dir("d10"), unit_id="controller")
expect_raises(ValueError, lambda: TA.explorer_precheck(bb, "../evil"),
              "[D10] precheck unit_id 路径注入 → ValueError")
check("[D10] digest 缺失 → 仅 [digest.missing]",
      TA.explorer_precheck(bb, "uX") == ["digest.missing"],
      str(TA.explorer_precheck(bb, "uX")))
write_digest(bb, "uX", "x" * 30)
check("[D11] digest 无四节 → 四个 missing_section（固定词序）",
      TA.explorer_precheck(bb, "uX") == ["digest.missing_section.结论",
                                         "digest.missing_section.备选",
                                         "digest.missing_section.被否方案",
                                         "digest.missing_section.现成方案"],
      str(TA.explorer_precheck(bb, "uX")))
rs = bb.root / "research"
rs.mkdir(parents=True, exist_ok=True)
(rs / "notes.md").write_bytes(b"research body")
sha_r = hashlib.sha256(b"research body").hexdigest()
write_digest(bb, "uX", GOOD_DIGEST + "\n## 引用\n"
             f"- research/notes.md sha256:{sha_r}")
check("[D12] 合法引用（research/ 按内容重算一致）→ 预检通过",
      TA.explorer_precheck(bb, "uX") == [], str(TA.explorer_precheck(bb, "uX")))
write_digest(bb, "uY", GOOD_DIGEST + "\n## 引用\n"
             f"- research/notes.md sha256:{sha_r.upper()}")
check("[D13] 引用 sha 大写 hex → 归一小写后等价接受（按源码实际：_REF_LINE "
      "允许 A-F 并 lower()，hex 语义大小写不敏；非缺陷）",
      TA.explorer_precheck(bb, "uY") == [], str(TA.explorer_precheck(bb, "uY")))
write_digest(bb, "uZ", GOOD_DIGEST + "\n## 引用\n"
             f"- research/notes.md sha256:{sha_r}\n"
             f"- research/notes.md sha256:{sha_r}\n")
check("[D14] 引用条目重复 → 无重复违规码（逐条独立校验、无去重闸——"
      "重复条目不产生绕过：每条仍须 sha 一致；按源码现行为断言并评估："
      "不构成 fail-closed 缺口）",
      TA.explorer_precheck(bb, "uZ") == [], str(TA.explorer_precheck(bb, "uZ")))
write_digest(bb, "uB", GOOD_DIGEST + "\n## 引用\n"
             "- /etc/passwd sha256:" + "a" * 64 + "\n"
             "- research/missing.md sha256:" + "b" * 64 + "\n"
             "- research/../outside.md sha256:" + "c" * 64 + "\n"
             "- manifest-unregistered.md sha256:" + "d" * 64 + "\n")
check("[D15] 绝对路径/越界/未登记引用 → bad_shape(1,3) + missing(2,4)，"
      "顺序确定性",
      TA.explorer_precheck(bb, "uB") == ["ref.bad_shape.1",
                                         "ref.bad_shape.3",
                                         "ref.missing.research/missing.md",
                                         "ref.missing.manifest-unregistered.md"],
      str(TA.explorer_precheck(bb, "uB")))
write_digest(bb, "uT", GOOD_DIGEST + "x" * 4000)
check("[D16] token 超限（len/3 > max_tokens=1）→ digest.token_overrun",
      TA.explorer_precheck(bb, "uT", max_tokens=1)
      == ["digest.token_overrun"], str(TA.explorer_precheck(bb, "uT", 1)))
for mt in (0, -1, True, "x", 1.5):
    expect_raises(ValueError, lambda m=mt: TA.explorer_precheck(bb, "uX", m),
                  f"[D16] max_tokens={mt!r} → ValueError（坏旋钮 fail-closed）")
# explorer_check：预检拦截 → 零 LLM 调用
llm = CounterLLM()
r = TA.explorer_check(bb, "no-digest-unit", llm)
check("[D17] 预检不过（digest.missing）→ fail 且 checker_llm 零调用",
      r == {"verdict": "fail", "reasons": ["digest.missing"]}
      and llm.calls == 0, f"{r} calls={llm.calls}")
write_digest(bb, "uOK", GOOD_DIGEST)
llm = CounterLLM()
r = TA.explorer_check(bb, "uOK", llm)
check("[D18] 预检过 → 恰一次调用、verdict=pass、prompt 含 digest",
      r == {"verdict": "pass", "reasons": []} and llm.calls == 1
      and GOOD_DIGEST[:10] in llm.last_prompt, f"{r} calls={llm.calls}")
for label, result, expect in [
    ("verdict 词表外", {"verdict": "error"}, "llm.bad_verdict"),
    ("非 dict 输出", "junk", "llm.non_json"),
    ("fail 无理由", {"verdict": "fail"}, "llm.fail_without_reasons"),
]:
    llm = CounterLLM(result=result)
    r = TA.explorer_check(bb, "uOK", llm)
    check(f"[D19] LLM {label} → fail + {expect}",
          r["verdict"] == "fail" and expect in r["reasons"], str(r))
llm = CounterLLM(exc=RuntimeError("upstream down"))
r = TA.explorer_check(bb, "uOK", llm)
check("[D20] LLM 调用异常 → fail + llm.call_failed:RuntimeError",
      r["verdict"] == "fail"
      and "llm.call_failed:RuntimeError" in r["reasons"], str(r))

# ── D21 switch_role：三处账全账不动 ───────────────────────────
st = new_store()
mk_topic(st, "d21")
mk_ws(st, "d21", "w1", state=WorkstreamState.EXPLORER_CHECK.value)
mk_ws(st, "d21", "w2", state=WorkstreamState.PENDING.value)
meta_p = st.dir("d21") / "meta.json"
wsf = st.dir("d21") / "workstreams.json"
evf = st.dir("d21") / "events.jsonl"
meta_before = meta_p.read_text(encoding="utf-8")
ws_before = wsf.read_text(encoding="utf-8")
attacks = [
    ("digest_ref 空串", lambda: TA.switch_role(st, "d21", "w1", "")),
    ("digest_ref 纯空白", lambda: TA.switch_role(st, "d21", "w1", "   ")),
    ("ws 不存在", lambda: TA.switch_role(st, "d21", "ghost",
                                         "digest/u1.md")),
    ("状态不符（w2 pending）", lambda: TA.switch_role(st, "d21", "w2",
                                                      "digest/u1.md")),
    ("topic 不存在", lambda: TA.switch_role(st, "no-such", "w1",
                                            "digest/u1.md")),
]
for label, fn in attacks:
    expect_raises(Exception, fn, f"[D21] switch_role {label} → 拒")
check("[D21] 五次攻击后 meta.json 字节不变",
      meta_before == meta_p.read_text(encoding="utf-8"))
check("[D21] 五次攻击后 workstreams.json 字节不变",
      ws_before == wsf.read_text(encoding="utf-8"))
rows = {w.id: w for w in st.load_workstreams("d21")}
check("[D21] 行级状态/rev/agent/digest_ref 全部原样",
      rows["w1"].state == "explorer_check" and int(rows["w1"].rev or 0) == 0
      and rows["w1"].digest_ref == ""
      and rows["w2"].state == "pending",
      str({k: (v.state, v.rev, v.digest_ref) for k, v in rows.items()}))
check("[D21] 无 execute.routed 事件落盘（events.jsonl 不存在）",
      not evf.exists(), str(evf))
r = TA.switch_role(st, "d21", "w1", "digest/u1.md")
rows = {w.id: w for w in st.load_workstreams("d21")}
check("[D21] 合法切换：explorer_check→running、rev=1、digest_ref 落行、"
      "返回值一致",
      rows["w1"].state == "running" and int(rows["w1"].rev or 0) == 1
      and rows["w1"].digest_ref == "digest/u1.md"
      and r["rev"] == 1 and r["from_state"] == "explorer_check",
      f"{r} {rows['w1'].state}")
ev = [json.loads(x) for x in
      evf.read_text(encoding="utf-8").strip().splitlines()]
check("[D21] execute.routed 留痕（id/from/to/digest_ref 全在）",
      len(ev) == 1 and ev[0]["event"] == "execute.routed"
      and ev[0]["id"] == "w1" and ev[0]["digest_ref"] == "digest/u1.md",
      str(ev))

# ── D22 build_chain_context 注入 ─────────────────────────────
st = new_store()
mk_topic(st, "d22")
bb = Blackboard(st.dir("d22"), unit_id="controller")
injections = [
    ("digest/../ 穿越链", dict(chain=["digest/../u1.md"])),
    ("裸 ..", dict(chain=[".."])),
    ("含 / 段名", dict(chain=["a/b"])),
    ("非 str 条目", dict(chain=[123])),
    ("digest 非 .md 后缀", dict(chain=["digest/x.txt"])),
    ("绝对路径条目", dict(chain=["/etc/passwd"])),
    ("空串条目", dict(chain=[""])),
    ("chain 非 list", dict(chain="digest/u1.md")),
    ("root_goal 非 str", dict(root_goal=123)),
    ("unit_id 含 /", dict(unit_id="u1/../x")),
]
for label, kw in injections:
    args = dict(bb=bb, unit_id="u1", root_goal="目标")
    args.update(kw)
    expect_raises(ValueError, lambda a=args: TA.build_chain_context(**a),
                  f"[D22] chain_context {label} → ValueError（宁可炸不猜）")
vic = bb.root / "digest"
vic.mkdir(exist_ok=True)
(vic / "victim.md").write_text("attacker content", encoding="utf-8")
ctx = TA.build_chain_context(bb, "u1", "主目标", chain=["victim"])
check("[D22] 冒名 digest（攻击者写 digest/victim.md 后经显式链注入）→ "
      "内容被带上（按源码现行为：链序是调用方知识、只做形状守卫；"
      "评估：信任边界在调用方，登记非缺陷）",
      "attacker content" in ctx and "## digest/victim.md" in ctx,
      ctx[:120])
ctx2 = TA.build_chain_context(bb, "u1", "主目标")
check("[D22] chain=None 降级同样读字典序全量 digest（冒名内容同进——"
      "降级语义已在模块头登记，非缺陷）",
      "attacker content" in ctx2, ctx2[:120])

# ── D23 supplement_allowed 坏账 ──────────────────────────────
check("[D23] rounds 0/1 → True、2/3 → False（cap=2 边界）",
      TA.supplement_allowed({"supplement_rounds": 0}) is True
      and TA.supplement_allowed({"supplement_rounds": 1}) is True
      and TA.supplement_allowed({"supplement_rounds": 2}) is False
      and TA.supplement_allowed({"supplement_rounds": 3}) is False, "")
check("[D23] rounds 坏账（'x'/None）→ False（不给补，fail-closed）",
      TA.supplement_allowed({"supplement_rounds": "x"}) is False
      and TA.supplement_allowed({"supplement_rounds": None}) is False, "")
check("[D23] 缺键按 0 → True（对象口径同）",
      TA.supplement_allowed({}) is True
      and TA.supplement_allowed(Workstream(id="w")) is True, "")

print()
print(f"通过 {_ok} 项断言，失败 {len(_bad)}，在册缺陷 {len(_defects)} 项。")
if _defects:
    print("[DEFECT] 清单（xfail 语义：不红全局，显式列出待上游修复）：")
    for name in _defects:
        print(f"  ⚠ {name}")
if _bad:
    print("失败项：")
    for name in _bad:
        print(f"  - {name}")
sys.exit(1 if _bad else 0)
