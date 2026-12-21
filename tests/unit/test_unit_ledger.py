#!/usr/bin/env python3
"""B2/U3 单元账本单测 —— 交付包契约 + 派工信封 + 黑板检查面。

钉住的行为（任务书 §3 U3 / 设计附录 D4/D6/D8）：
  [A] validate_envelope fail-closed：summary 四节缺失逐项拒 / files[].sha256
      缺失与非 64hex 拒 / 路径三态（..、绝对路径、反斜杠）拒 / role 词表拒 /
      evidence 缺 cmd、rc 键拒 / notes 非 list 拒 / artifacts[].artifact_id 空拒
  [B] validate_dispatch fail-closed：dispatch_id / unit_id 空拒、role 与
      permissions 词表拒；explorer 空 write_set 放行、executor 空 write_set 拒
  [C] 契约往返：DeliveryEnvelope / DispatchRecord to_dict→from_dict 保真，
      from_dict 宽容（未知字段丢弃）、frozen
  [D] dispatch 全链：controller 写 → 本人读 → 读别人 ScopeError；unit 写
      dispatch ScopeError；路径分量非法（../、绝对、反斜杠）ScopeError；
      校验违规 StateError；不存在 StateError；内容↔文件名碰撞守卫
  [E] delivery 全链：真文件 sha 程序重算（相符过 / 自报不符拒 / 文件缺失拒）；
      本人写 → controller 读 → 他人读/写 ScopeError；controller 代写允许
  [F] units() 聚合：dispatch（两条，latest 优先）+ delivery + progress +
      usage + digest + research 逐键断言；空黑板 {}；单键视图与 scope

零模型调用、fresh tempfile；全部断言可离线复现。

B1 回归红线：本文件通过后必须复跑 tests/unit/test_blackboard.py（116+
断言原样全绿）——blackboard.py 的 B1 既有方法/异常/签名/布局一行未动。
"""
from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "src"))

os.environ.setdefault("AGENT_STACK_TEST", "1")
os.environ["AGENT_STACK_HOME"] = tempfile.mkdtemp(prefix="u3-home-")

from agent_stack.contracts.delivery import (  # noqa: E402
    DeliveryEnvelope, DispatchRecord, validate_dispatch, validate_envelope,
)
from agent_stack.flow.blackboard import (  # noqa: E402
    Blackboard, BlackboardScopeError, BlackboardStateError,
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


def fresh(prefix: str = "u3-") -> Path:
    return Path(tempfile.mkdtemp(prefix=prefix))


# ── 造数辅助 ──────────────────────────────────────────────────
SECS = {
    "结论": "四个验收命令全绿，交付可合并",
    "变更": "改了 src/mod.py 与 tests/unit/test_x.py",
    "验证": "AGENT_STACK_TEST=1 python3 tests/unit/test_x.py 全绿",
    "限制": "未覆盖 windows 路径",
}


def summary_of(keep=frozenset(SECS)) -> str:
    """按 keep 里出现的节词拼 markdown（每节一个二级标题）。"""
    return "\n\n".join(f"## {k}\n{v}" for k, v in SECS.items() if k in keep)


SHA_A = "a" * 64
SHA_B = "b" * 64


def env_ok(unit_id: str = "u1") -> dict:
    return {
        "unit_id": unit_id,
        "unit_kind": "workstream",
        "summary": summary_of(),
        "files": [{"path": "src/mod.py", "sha256": SHA_A, "bytes": 8,
                   "role": "code"}],
        "artifacts": [{"artifact_id": "sk-1", "path": "src/mod.py",
                       "sha256": SHA_A, "kind": "code"}],
        "evidence": [{"cmd": "python3 tests/unit/test_x.py", "rc": 0,
                      "duration_s": 1.5, "output_sha256": SHA_B}],
        "digest_ref": "digest/u1.md",
        "tests": ["AGENT_STACK_TEST=1 python3 tests/unit/test_x.py"],
        "notes": ["已知限制：windows 路径未覆盖"],
        "produced_at": "2026-11-17T00:00:00Z",
        "model": "test-model",
    }


def rec_ok(unit_id: str = "u1", dispatch_id: str = "d1",
           role: str = "executor") -> dict:
    ws = [] if role == "explorer" else ["src/mod.py"]
    return {
        "dispatch_id": dispatch_id,
        "unit_id": unit_id,
        "role": role,
        "root_goal": "把递归三角单元机制跑通",
        "chain_digest_refs": ["digest/root.md", "digest/parent.md"],
        "contract_pins": {"provider": 1},
        "skeleton_version": 3,
        "write_set": ws,
        "materials": ["digest/parent.md"],
        "permissions": role,
        "created_seq": 0,
    }


def has(vs: list[str], code: str) -> bool:
    return code in vs


print("\n[A] validate_envelope fail-closed（纯校验零 IO）")
check("合法 envelope → []", validate_envelope(env_ok()) == [],
      str(validate_envelope(env_ok())))
for word in ("结论", "变更", "验证", "限制"):
    e = env_ok()
    e["summary"] = summary_of(frozenset(SECS) - {word})
    check(f"缺「{word}」节 → 拒",
          has(validate_envelope(e), f"summary.missing_section.{word}"),
          str(validate_envelope(e)))
e = env_ok()
e["summary"] = ""
vs = validate_envelope(e)
check("summary 空 → 四节违规全在",
      all(has(vs, f"summary.missing_section.{w}") for w in SECS), str(vs))
e = env_ok()
e["summary"] = "### 结论\n### 变更\n### 验证\n### 限制"
check("三级标题不算四节（格式纪律）",
      has(validate_envelope(e), "summary.missing_section.结论"),
      str(validate_envelope(e)))
e = env_ok()
del e["files"][0]["sha256"]
check("sha256 缺失 → 拒", has(validate_envelope(e), "files[0].sha256.missing"))
e = env_ok()
e["files"][0]["sha256"] = "nothex"
check("sha256 非 64hex → 拒", has(validate_envelope(e), "files[0].sha256.not_hex"))
e = env_ok()
e["files"][0]["sha256"] = "A" * 64
check("sha256 大写 → 拒（须小写 hex）",
      has(validate_envelope(e), "files[0].sha256.not_hex"))
e = env_ok()
e["files"][0]["path"] = "src/../evil.py"
check("路径含 .. → 拒", has(validate_envelope(e), "files[0].path.parent_ref"))
e = env_ok()
e["files"][0]["path"] = "/etc/passwd"
check("绝对路径 → 拒", has(validate_envelope(e), "files[0].path.absolute"))
e = env_ok()
e["files"][0]["path"] = "src\\mod.py"
check("反斜杠路径 → 拒", has(validate_envelope(e), "files[0].path.backslash"))
e = env_ok()
e["files"][0]["path"] = ""
check("路径缺失 → 拒", has(validate_envelope(e), "files[0].path.missing"))
e = env_ok()
e["files"][0]["role"] = "binary"
check("role ∉ {code,doc,data,config} → 拒",
      has(validate_envelope(e), "files[0].role.invalid"))
e = env_ok()
del e["evidence"][0]["cmd"]
check("evidence 缺 cmd 键 → 拒", has(validate_envelope(e), "evidence[].cmd.missing"))
e = env_ok()
del e["evidence"][0]["rc"]
check("evidence 缺 rc 键 → 拒", has(validate_envelope(e), "evidence[].rc.missing"))
check("evidence rc=0 合法（键级检查非真值检查）",
      validate_envelope(env_ok()) == [])
e = env_ok()
e["notes"] = "没有限制"
check("notes 非 list → 拒", has(validate_envelope(e), "notes.not_list"))
e = env_ok()
e["artifacts"][0]["artifact_id"] = ""
check("artifacts[].artifact_id 空 → 拒",
      has(validate_envelope(e), "artifacts[].artifact_id.empty"))
e = env_ok()
e["files"] = "src/mod.py"
check("files 非 list → 拒", has(validate_envelope(e), "files.not_list"))
check("env 非 dict → envelope.not_dict",
      validate_envelope(None) == ["envelope.not_dict"])
vs = validate_envelope(env_ok())
check("合法 envelope 违规码有序稳定（unit_id 在前）",
      vs == [] or vs[0].startswith(("envelope.", "unit_id.", "summary.")))

print("\n[B] validate_dispatch fail-closed")
check("合法 executor dispatch → []", validate_dispatch(rec_ok()) == [],
      str(validate_dispatch(rec_ok())))
check("explorer 空 write_set 放行（只读探索）",
      validate_dispatch(rec_ok(role="explorer")) == [],
      str(validate_dispatch(rec_ok(role="explorer"))))
r = rec_ok()
r["write_set"] = []
check("executor 空 write_set → 拒",
      has(validate_dispatch(r), "write_set.empty_for_executor"))
r = rec_ok()
r["dispatch_id"] = ""
check("dispatch_id 空 → 拒", has(validate_dispatch(r), "dispatch_id.empty"))
r = rec_ok()
r["unit_id"] = ""
check("unit_id 空 → 拒", has(validate_dispatch(r), "unit_id.empty"))
r = rec_ok()
r["role"] = "planner"
check("role ∉ {explorer,executor} → 拒", has(validate_dispatch(r), "role.invalid"))
r = rec_ok()
r["permissions"] = "admin"
check("permissions ∉ {explorer,executor} → 拒",
      has(validate_dispatch(r), "permissions.invalid"))
r = rec_ok()
r["write_set"] = "src/mod.py"
check("write_set 非 list → 拒", has(validate_dispatch(r), "write_set.not_list"))
check("dispatch 非 dict → dispatch.not_dict",
      validate_dispatch(42) == ["dispatch.not_dict"])

print("\n[C] 契约往返（from_dict 宽容 / frozen）")
check("DeliveryEnvelope to_dict→from_dict 保真",
      DeliveryEnvelope.from_dict(env_ok()).to_dict() == env_ok())
check("DispatchRecord to_dict→from_dict 保真",
      DispatchRecord.from_dict(rec_ok()).to_dict() == rec_ok())
d = env_ok()
d["zzz_unknown"] = 1
check("from_dict 未知字段 _extra 保真写回（前向兼容，不进已知形状）",
      DeliveryEnvelope.from_dict(d).to_dict() == d
      and not hasattr(DeliveryEnvelope.from_dict(d), "zzz_unknown"))
check("默认构造：全默认值", DeliveryEnvelope().unit_id == ""
      and DispatchRecord().dispatch_id == ""
      and DispatchRecord().write_set == [])
try:
    DeliveryEnvelope.from_dict(env_ok()).unit_id = "x"
    check("frozen dataclass 不可改", False, "竟然改成功了")
except dataclasses.FrozenInstanceError:
    check("frozen dataclass 不可改", True)

print("\n[D] dispatch 全链（write/read + scope + fail-closed）")
topic = fresh()
bb_c = Blackboard(topic)
check("新黑板无 dispatches/ 目录（B1 布局未动，按需创建）",
      not (bb_c.root / "dispatches").exists())
rec = rec_ok(unit_id="u1", dispatch_id="d1", role="executor")
p = bb_c.write_dispatch(rec)
check("落盘路径 dispatches/u1-d1.json",
      p == bb_c.root / "dispatches" / "u1-d1.json" and p.exists())
check("落盘内容可回读且等于原 rec", json.loads(p.read_text("utf-8")) == rec)
check("controller 读回一致", bb_c.read_dispatch("u1", "d1") == rec)
bb_u1 = Blackboard(topic, unit_id="u1")
check("unit 读自己的 dispatch", bb_u1.read_dispatch("u1", "d1") == rec)
expect_raises(BlackboardScopeError,
              lambda: bb_u1.read_dispatch("u2", "d1"), "unit 读别人的 → ScopeError")
expect_raises(BlackboardScopeError,
              lambda: bb_u1.write_dispatch(rec_ok(unit_id="u1", dispatch_id="d9")),
              "unit 写 dispatch → ScopeError（D6：dispatches 仅控制面写）")
expect_raises(BlackboardScopeError,
              lambda: bb_c.write_dispatch({**rec, "unit_id": "../evil"}),
              "unit_id 含 ../ → ScopeError")
expect_raises(BlackboardScopeError,
              lambda: bb_c.write_dispatch({**rec, "dispatch_id": "/abs"}),
              "dispatch_id 绝对路径 → ScopeError")
expect_raises(BlackboardScopeError,
              lambda: bb_c.write_dispatch({**rec, "dispatch_id": "a\\b"}),
              "dispatch_id 反斜杠 → ScopeError")
expect_raises(BlackboardScopeError,
              lambda: bb_c.read_dispatch("../evil", "d1"),
              "read_dispatch 路径注入 → ScopeError")
expect_raises(BlackboardStateError,
              lambda: bb_c.write_dispatch({**rec, "role": "planner"}),
              "role 违规 → StateError 拒写")
expect_raises(BlackboardStateError,
              lambda: bb_c.write_dispatch({**rec, "write_set": []}),
              "executor 空 write_set → StateError 拒写")
p2 = bb_c.write_dispatch(rec_ok(unit_id="u1", dispatch_id="d0", role="explorer"))
check("explorer 空 write_set 落盘放行", p2.exists())
expect_raises(BlackboardStateError,
              lambda: bb_c.read_dispatch("u1", "nope"),
              "读不存在的 dispatch → StateError")
# 碰撞守卫：文件名与内容不符（内容 dispatch_id=y，文件名声称 x）
plant = bb_c.root / "dispatches" / "u9-x.json"
plant.parent.mkdir(parents=True, exist_ok=True)
plant.write_text(json.dumps(rec_ok(unit_id="u9", dispatch_id="y")), "utf-8")
expect_raises(BlackboardStateError,
              lambda: bb_c.read_dispatch("u9", "x"),
              "dispatch 内容与文件名不符 → StateError（碰撞守卫）")

print("\n[E] delivery 全链（sha 程序重算 + scope）")
base = fresh("ws-")
mod = base / "src" / "mod.py"
mod.parent.mkdir(parents=True, exist_ok=True)
mod.write_text("print(1)\n", "utf-8")
real_sha = hashlib.sha256(mod.read_bytes()).hexdigest()
env = env_ok(unit_id="u1")
env["files"][0]["sha256"] = real_sha
env["artifacts"][0]["sha256"] = real_sha
check("新黑板无 deliveries/ 目录（B1 布局未动）",
      not (bb_c.root / "deliveries").exists())
dp = bb_u1.write_delivery(env, base)
check("unit 写自己的 delivery → deliveries/u1.json",
      dp == bb_c.root / "deliveries" / "u1.json" and dp.exists())
check("controller 读回一致", bb_c.read_delivery("u1") == env)
check("unit 读自己的 delivery", bb_u1.read_delivery("u1") == env)
bb_u2 = Blackboard(topic, unit_id="u2")
expect_raises(BlackboardScopeError,
              lambda: bb_u2.read_delivery("u1"),
              "他人读交付 → ScopeError（D8：合并前不可读）")
expect_raises(BlackboardScopeError,
              lambda: bb_u2.write_delivery(env, base),
              "unit 写别人的 delivery → ScopeError")
env_bad = env_ok(unit_id="u1")
env_bad["files"][0]["sha256"] = "0" * 64
expect_raises(BlackboardStateError,
              lambda: bb_u1.write_delivery(env_bad, base),
              "sha 自报与实际不符 → StateError（D4 不许自报）")
env_ghost = env_ok(unit_id="u1")
env_ghost["files"][0]["path"] = "src/ghost.py"
env_ghost["files"][0]["sha256"] = real_sha
expect_raises(BlackboardStateError,
              lambda: bb_u1.write_delivery(env_ghost, base),
              "base_dir 下文件缺失 → StateError")
env_bs = env_ok(unit_id="u1")
env_bs["files"][0]["path"] = "src\\mod.py"
expect_raises(BlackboardStateError,
              lambda: bb_u1.write_delivery(env_bs, base),
              "反斜杠路径 delivery → StateError（validate 闸）")
expect_raises(BlackboardStateError,
              lambda: bb_u1.write_delivery("not-a-dict", base),
              "delivery 非 dict → StateError")
env_u2 = env_ok(unit_id="u2")
env_u2["files"][0]["sha256"] = real_sha
env_u2["artifacts"][0]["sha256"] = real_sha
cp = bb_c.write_delivery(env_u2, base)
check("controller 代写 delivery（经控制面）→ deliveries/u2.json", cp.exists())
check("u2 读自己的 delivery（controller 代写）",
      Blackboard(topic, unit_id="u2").read_delivery("u2") == env_u2)

print("\n[F] units() 聚合检查面（D6）")
topic2 = fresh()
bb2 = Blackboard(topic2)
check("空黑板 units() → {}", bb2.units() == {})
bb2.write_dispatch(rec_ok(unit_id="u1", dispatch_id="d1",
                          role="executor"))
rec_d1 = json.loads((bb2.root / "dispatches" / "u1-d1.json")
                    .read_text("utf-8"))
rec_d1["created_seq"] = 1
bb2.write_dispatch(rec_d1)  # 覆盖补 seq（幂等键）
rec_d2 = rec_ok(unit_id="u1", dispatch_id="d2", role="executor")
rec_d2["created_seq"] = 2
bb2.write_dispatch(rec_d2)
bb2.write_dispatch(rec_ok(unit_id="u2", dispatch_id="d0", role="explorer"))
bb_u1b = Blackboard(topic2, unit_id="u1")
env_f = env_ok(unit_id="u1")
env_f["files"] = []          # 纯研究型交付：files 允许空
env_f["artifacts"] = []
bb_u1b.write_delivery(env_f, base)
bb2.record_progress("u1", {"phase": "executing", "note": "p1"})
bb2.record_usage("u1", {"tokens": 100})
bb2.write_digest("u1", "# u1 digest")
bb_u1b.write_research("notes.md", "研究笔记")
view = bb2.units()
check("全查键集 = 有痕迹单元 {u1,u2}", set(view) == {"u1", "u2"}, str(set(view)))
e1 = view["u1"]
check("值域固定五键",
      set(e1) == {"phase", "control_state", "input_refs", "output_ref",
                  "memory_refs"}, str(set(e1)))
check("phase 恒为 '' 占位（store 状态由调用方并入）", e1["phase"] == "")
check("control_state：有交付 → delivered", e1["control_state"] == "delivered")
check("input_refs latest 优先（created_seq 降序）",
      e1["input_refs"] == ["d2", "d1"], str(e1["input_refs"]))
check("output_ref = deliveries/u1.json",
      e1["output_ref"] == "deliveries/u1.json")
mr = e1["memory_refs"]
check("memory_refs 四键", set(mr) == {"digest", "research", "progress", "usage"})
check("memory_refs.digest 存在性引用", mr["digest"] == "digest/u1.md")
check("memory_refs.research 存在性引用", mr["research"] == "research/u1")
check("memory_refs.progress 存在性引用", mr["progress"] == "progress/u1.json")
check("memory_refs.usage 存在性引用", mr["usage"] == "usage/u1.jsonl")
check("引用的文件真实存在",
      all((bb2.root / ref).exists()
          for ref in (mr["digest"], mr["progress"], mr["usage"]))
      and (bb2.root / "research" / "u1").is_dir())
e2 = view["u2"]
check("仅派发未交付 → dispatched", e2["control_state"] == "dispatched")
check("未交付 output_ref = ''", e2["output_ref"] == "")
check("u2 input_refs = ['d0']", e2["input_refs"] == ["d0"])
check("u2 memory_refs 全空",
      all(v == "" for v in e2["memory_refs"].values()), str(e2["memory_refs"]))
check("controller 单键视图与全查一致",
      bb2.units("u1") == {"u1": view["u1"]})
check("unit 单键视图（本人）与全查一致",
      bb_u1b.units("u1") == {"u1": view["u1"]})
expect_raises(BlackboardScopeError,
              lambda: bb_u1b.units(), "unit 缺省全查 → ScopeError（仅 controller）")
expect_raises(BlackboardScopeError,
              lambda: bb_u1b.units("u2"), "unit 查别人 → ScopeError")
expect_raises(BlackboardScopeError,
              lambda: bb_u1b.units("../u9"), "单键视图路径注入 → ScopeError")
check("无痕迹单元单键视图 → {}",
      Blackboard(topic2, unit_id="u3").units("u3") == {})

# ════════════════════════════════ 汇总 ══════════════════════════════════
print(f"\n通过 {_ok} 项断言，失败 {len(_bad)}。")
if _bad:
    print("失败项：")
    for name in _bad:
        print(f"  - {name}")
sys.exit(1 if _bad else 0)
