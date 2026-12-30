#!/usr/bin/env python3
"""B1/T3 独立负向测试 —— 攻击 T1(ag_contract) 与 T2(blackboard) 的全部
fail-closed 闸门 + 全链路接线联测。规格书 §H：实现者不自审自己的安全闸，
本文件由独立工位编写，**禁止为凑测试改生产代码**。

钉住的攻击面（b1-taskbook §5 T3）：
  [A] T1 compat/validate_spec：ref 深度边界（≤max_depth 合法 / 超限
      ref.too_deep）、NFC 归一攻击、evidence 密封篡改与自引用排除、
      AGContract.key 三元组攻击（缺键/多键/值不符/未携带）、未知顶层键
      「写者严/读者宽」双测、类型词汇逃逸（ANY 变体/空 array/union/空
      ref 名/嵌套深度/bool 冒充 int/integer⊂number 方向）。
  [B] T2 blackboard：scope 逃逸（路径操纵/NFC 冒充/越权写）、篡改矩阵
      （v 文件/key.txt/index 指向/cap 与 epoch）、failpoint 防误触
      （生产守卫）、锁文件 inode 稳定性、usage/progress/manifest 形状、
      check_pins 混合 stale、reconcile 半残收敛幂等。
  [C] T1×T2 全链路：真实 AGContract commit/read/tamper/recover/stale/
      outbox；SkeletonSpec 幂等 + 乐观锁拒绝旧 version 重放。
  缺陷回归记录（本文件首轮独立攻击报出两项真实缺陷，T1 已修复，
  对应用例已转为常规红线守护用例——守护内容固定，防回退）：
      D1 —— key 为 falsy 非字典（[]/""/0/None）曾被 `if key:` 真值
         短路，静默按「未携带」放行；现固定为：缺失或 {} 放行，
         其余一切非 dict 形状一律 contract.key_not_a_dict。
      D2 —— parse_type 对 array<array<...>> 递归曾无深度守卫（~1000
         层类型串令 validate_spec/compat 抛 RecursionError，校验闸
         DoS）；现固定为超限返回 None 走违规串、永不抛异常。

零模型调用；崩溃注入走 subprocess os._exit(9)（真 kill-9 语义，同 T2）。
锁由产品层 ports.filelock 提供（POSIX flock / Windows LockFileEx），
三平台均可直接运行；崩溃子进程用 sys.executable 生成的跨平台 Python 驱动。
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
os.environ["AGENT_STACK_HOME"] = tempfile.mkdtemp(prefix="b1neg-home-")

from agent_stack.contracts import ag_contract as AG  # noqa: E402
from agent_stack.contracts.ag_contract import (  # noqa: E402
    AGContract, InterfaceSpec, SkeletonSpec, canonical_json,
    compute_evidence_sha256, contract_key, key_dir_name, sha256_hex,
    validate_spec)
from agent_stack.flow import blackboard as BBM  # noqa: E402
from agent_stack.flow.blackboard import (  # noqa: E402
    Blackboard, BlackboardConflictError, BlackboardScopeError,
    BlackboardStateError, key_dir_name as bb_kd, sha256_hex as bb_sha)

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
    """[DEFECT] 用例（xfail 语义，供未来缺陷triage复用）：rejected=True →
    实现已按预期拒绝（✓）；False → 实现没拦，记 ⚠ [DEFECT]，不计入失败
    （禁改生产代码凑测试，缺陷显式列出待上游修复；修复后转常规 check）。
    当前无在册缺陷：D1/D2 已由 T1 修复并转为常规守护用例。"""
    global _ok
    if rejected:
        _ok += 1
        print(f"  ✓ {name}（已拒，缺陷已修复或不存在）")
    else:
        _defects.append(name)
        print(f"  ⚠ [DEFECT] {name}　{detail}")


def expect_raises(exc, fn, name: str) -> None:
    try:
        fn()
    except exc:
        check(name, True)
        return
    except Exception as e:  # noqa: BLE001
        check(name, False, f"抛了 {type(e).__name__}: {e}")
        return
    check(name, False, "没有抛异常")


def has(vio: list[str], prefix: str) -> bool:
    return any(v.startswith(prefix) for v in vio)


def fresh(prefix: str = "b1neg-") -> Path:
    return Path(tempfile.mkdtemp(prefix=prefix))


def read_json(p: Path):
    return json.loads(p.read_text(encoding="utf-8"))


def write_json(p: Path, obj) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(obj, ensure_ascii=False, sort_keys=True),
                 encoding="utf-8")


KEY = {"provider_id": "prov-a", "consumer_id": "cons-b",
       "interface_name": "iface.main"}


def payload(tag: str, ev: str = "e" * 64) -> dict:
    return {"provider_id": "prov-a", "consumer_id": "cons-b",
            "interface_name": "iface.main", "evidence_sha256": ev,
            "blob": tag}


# ════════════════ [A] 攻击 compat / validate_spec（T1）════════════════
print("\n—— [A] 攻击 T1：compat / validate_spec ——")

# ── A1 深度递归边界：ref 自引用链 ─────────────────────────────────────
def ref_chain(n: int) -> dict:
    """param 类型 ref:t1，props t_i=ref:t_{i+1}（i<n），t_n=string。
    解析链长 = n 个 ref 条目（t1..tn），compat 内每层 depth+1。"""
    props = {f"t{i}": {"type": f"ref:t{i+1}"} for i in range(1, n)}
    props[f"t{n}"] = {"type": "string"}
    ds = {"properties": props, "required": [], "additionalProperties": False}
    return {"name": "x",
            "params": [{"name": "p", "type": "ref:t1", "required": True}],
            "returns": "null", "data_schema": ds}


def g_plain(n: int) -> dict:
    """provider 侧：同名接口，全部类型收敛为 string（ds 属性集与 a 对齐，
    避免 missing_in_provider/unknown_to_provider 噪声，只留 ref 深度信号）。"""
    props = {f"t{i}": {"type": "string"} for i in range(1, n + 1)}
    ds = {"properties": props, "required": [], "additionalProperties": False}
    return {"name": "x",
            "params": [{"name": "p", "type": "string", "required": True}],
            "returns": "null", "data_schema": ds}


check("A1 链长 12（=max_depth）validate 通过", validate_spec(ref_chain(12)) == [],
      str(validate_spec(ref_chain(12))))
check("A1 链长 12 恰好在 max_depth 内 → 相容（边界内合法）",
      AG.compat(ref_chain(12), g_plain(12)) == [],
      str(AG.compat(ref_chain(12), g_plain(12))))
check("A1 链长 13（超 1 层）→ ref.too_deep",
      has(AG.compat(ref_chain(13), g_plain(13)), "ref.too_deep"),
      str(AG.compat(ref_chain(13), g_plain(13))))
check("A1 自定义 max_depth=3：链长 3 相容",
      AG.compat(ref_chain(3), g_plain(3), max_depth=3) == [],
      str(AG.compat(ref_chain(3), g_plain(3), max_depth=3)))
check("A1 自定义 max_depth=3：链长 4 → ref.too_deep",
      has(AG.compat(ref_chain(4), g_plain(4), max_depth=3), "ref.too_deep"),
      str(AG.compat(ref_chain(4), g_plain(4), max_depth=3)))
# 环与不可解析 ref：max_depth 之外的另两类 ref 逃逸
cy = ref_chain(2)
cy["data_schema"]["properties"]["t2"] = {"type": "ref:t1"}
check("A1 ref 环 → ref.cycle",
      has(AG.compat(cy, g_plain(2)), "ref.cycle"),
      str(AG.compat(cy, g_plain(2))))
unres = {"name": "x", "params": [{"name": "p", "type": "ref:zzz", "required": True}],
         "returns": "null"}
check("A1 ref 不可解析 → ref.unresolvable",
      has(AG.compat(unres, g_plain(1)), "ref.unresolvable"),
      str(AG.compat(unres, g_plain(1))))
expect_raises(ValueError, lambda: AG.compat(ref_chain(1), g_plain(1), max_depth=True),
              "A1 max_depth=True（bool 冒充 int）→ ValueError")
expect_raises(ValueError, lambda: AG.compat(ref_chain(1), g_plain(1), max_depth=0),
              "A1 max_depth=0 → ValueError")

# ── A2 NFC 归一攻击：组合字符 vs 预分解 ───────────────────────────────
s_nfc, s_nfd = "caf\u00e9", "cafe\u0301"
check("A2 NFC/NFD 经 canonical_json 同串", canonical_json(s_nfc) == canonical_json(s_nfd))
check("A2 sha 同", sha256_hex(canonical_json(s_nfc)) == sha256_hex(canonical_json(s_nfd)))
kn = contract_key(s_nfc, "cons", "ifc")
kd_ = contract_key(s_nfd, "cons", "ifc")
check("A2 key_dir 归一后同目录（无身份分裂）", key_dir_name(kn) == key_dir_name(kd_))
base_ag = {"proposal_owner_id": "u.p", "provider_id": "prov", "consumer_id": "cons",
           "interface_name": "ifc", "version": "1", "layer": "interface",
           "assumes": [], "guarantees": [], "checks": [], "status": "proposed",
           "supersedes": "", "changed_fields": [], "producer_model": "",
           "evidence_sha256": ""}
for label, pid, k in (("nfc/nfc", s_nfc, kn), ("nfd/nfd", s_nfd, kd_),
                      ("nfc正文/nfd快照混写", s_nfc, kd_)):
    d = dict(base_ag, provider_id=pid, key=k)
    d["evidence_sha256"] = compute_evidence_sha256(d)
    check(f"A2 NFC 变体自洽 {label} → 不误报 key_mismatch（归一语义一致）",
          validate_spec(d) == [], str(validate_spec(d)))
mism = dict(base_ag, provider_id=s_nfc,
            key=contract_key(s_nfd + "x", "cons", "ifc"))
mism["evidence_sha256"] = compute_evidence_sha256(mism)
check("A2 真 key 不符（非 NFC 等价）仍拒",
      has(validate_spec(mism), "contract.key_mismatch"),
      str(validate_spec(mism)))

# ── A3 evidence 密封篡改 ─────────────────────────────────────────────
seal = dict(base_ag)
seal["evidence_sha256"] = compute_evidence_sha256(seal)
check("A3 密封契约 validate 通过", validate_spec(seal) == [],
      str(validate_spec(seal)))
tam = dict(seal, consumer_id="evil")
check("A3 改 payload 字段、evidence 不重算 → evidence_mismatch",
      has(validate_spec(tam), "contract.evidence_mismatch"),
      str(validate_spec(tam)))
bad_hex = dict(seal, evidence_sha256="zz" * 32)
check("A3 evidence 非 64hex → evidence_format",
      has(validate_spec(bad_hex), "contract.evidence_format"),
      str(validate_spec(bad_hex)))
p_a = dict(base_ag, evidence_sha256="a" * 64)
p_b = dict(base_ag, evidence_sha256="b" * 64)
check("A3 compute_evidence 排除 evidence_sha256 自身（防自引用）",
      compute_evidence_sha256(p_a) == compute_evidence_sha256(p_b))
check("A3 compute_evidence 不改写调用方 dict",
      p_a["evidence_sha256"] == "a" * 64
      and set(p_a) == set(dict(base_ag, evidence_sha256="a" * 64)))
c_obj = AGContract(proposal_owner_id="u.p", provider_id="prov",
                   consumer_id="cons", interface_name="ifc")
sealed_obj = AGContract(**{**c_obj.to_dict(),
                           "evidence_sha256": compute_evidence_sha256(c_obj)})
check("A3 数据类实例密封 → validate 通过", validate_spec(sealed_obj) == [],
      str(validate_spec(sealed_obj)))
check("A3 数据类实例正文篡改 → evidence_mismatch",
      has(validate_spec(AGContract(**{**sealed_obj.to_dict(),
                                      "interface_name": "evil"})),
          "contract.evidence_mismatch"))

# ── A4 AGContract.key 三元组攻击 ─────────────────────────────────────
TRIPLE = contract_key("prov", "cons", "ifc")
key_cases = (
    ("缺 consumer_id/interface_name", {"provider_id": "prov"}, "contract.key_mismatch"),
    ("键值与三元组不一致", contract_key("prov", "cons", "other"), "contract.key_mismatch"),
    ("canonical 三元组之外多键", dict(TRIPLE, extra="x"), "contract.key_mismatch"),
    ("非字典（真值）", "prov:cons:ifc", "contract.key_not_a_dict"),
)
for label, k, code in key_cases:
    d = dict(base_ag, key=k)
    d["evidence_sha256"] = compute_evidence_sha256(d)
    check(f"A4 key {label} → {code}", has(validate_spec(d), code),
          str(validate_spec(d)))
d_ok = dict(base_ag, key=dict(TRIPLE))
d_ok["evidence_sha256"] = compute_evidence_sha256(d_ok)
check("A4 key=完整三元组 → 通过", validate_spec(d_ok) == [],
      str(validate_spec(d_ok)))
d_none = dict(base_ag)          # key 未携带 = {}（字段默认）
d_none["evidence_sha256"] = compute_evidence_sha256(d_none)
check("A4 key 未携带（无 key 键）→ 通过", validate_spec(d_none) == [],
      str(validate_spec(d_none)))
for falsy in ([], "", 0, None):
    d_f = dict(base_ag, key=falsy)
    d_f["evidence_sha256"] = compute_evidence_sha256(d_f)
    v_f = validate_spec(d_f)
    check(f"A4 key=falsy 非字典 {falsy!r} → contract.key_not_a_dict"
          "（D1 修复守护：非 dict 形状一律拒，不静默按未携带放行）",
          has(v_f, "contract.key_not_a_dict"),
          "实际=" + str(v_f))

# ── A5 未知顶层键：写者严 / 读者宽 ────────────────────────────────────
d_x = dict(base_ag, evidence_sha256=compute_evidence_sha256(base_ag),
           extra_field=1)
check("A5 写入：未知顶层键 → contract.unknown_field",
      has(validate_spec(d_x), "contract.unknown_field:extra_field"),
      str(validate_spec(d_x)))
loose = AGContract.from_dict(d_x)
check("A5 读取：from_dict 不炸、未知键不进已知形状但 _extra 保真写回",
      isinstance(loose, AGContract) and loose.provider_id == "prov"
      and not hasattr(loose, "extra_field")
      and loose.to_dict().get("extra_field") == 1)
check("A5 读取宽容不改变已知语义（dataclass 相等只比已知字段）",
      AGContract.from_dict(d_x) == AGContract.from_dict(
          {k: v for k, v in d_x.items() if k != "extra_field"}))
loose_i = InterfaceSpec.from_dict({"name": "x", "params": [], "bogus": True})
check("A5 InterfaceSpec.from_dict 同样宽容", loose_i.name == "x"
      and not hasattr(loose_i, "bogus"))
check("A5 认不出形状的 dict → spec.unknown_shape",
      validate_spec({"foo": 1}) == ["spec.unknown_shape"],
      str(validate_spec({"foo": 1})))

# ── A6 类型词汇逃逸 ──────────────────────────────────────────────────
for t in ("ANY", "Any", "any", "any ", " any", "float", "array<>",
          "union[]", "ref:", "enum[]", "array<string", "union[string",
          "ref:9bad", "ref:has space", ""):
    check(f"A6 parse_type({t!r}) → None（词表封闭）", AG.parse_type(t) is None)
for t in ("ANY", "any ", "float", "array<>", "ref:"):
    v = validate_spec({"name": "x", "params": [{"name": "p", "type": t,
                                                "required": True}],
                       "returns": "null"})
    check(f"A6 validate 拒 {t!r} → type.unknown", has(v, "type.unknown"), str(v))
check("A6 适嵌套 array（50 层）→ 合法（边界内）",
      validate_spec({"name": "x",
                     "params": [{"name": "p",
                                 "type": "array<" * 50 + "string" + ">" * 50,
                                 "required": True}],
                     "returns": "null"}) == [])
deep_t = "array<" * 5000 + "string" + ">" * 5000
v_deep = None
try:
    v_deep = validate_spec({"name": "x",
                            "params": [{"name": "p", "type": deep_t,
                                        "required": True}],
                            "returns": "null"})
except RecursionError:
    pass
check("A6 ~5000 层嵌套 array 类型串 → 返回违规而非崩溃"
      "（D2 修复守护：parse_type 深度守卫，超限走违规串）",
      v_deep is not None and len(v_deep) > 0,
      "实际=" + (str(v_deep)[:120] if v_deep is not None
                 else "RecursionError（深度守卫失效，校验闸崩溃）"))
# bool 冒充 int 的数值闸
check("A6 expect.exit=True（bool）→ 拒",
      has(validate_spec({"id": "x", "argv": ["true"], "expect": {"exit": True},
                         "timeout_s": 5}), "check.expect_exit_bad"),
      str(validate_spec({"id": "x", "argv": ["true"], "expect": {"exit": True},
                         "timeout_s": 5})))
check("A6 timeout_s=True → 拒",
      has(validate_spec({"id": "x", "argv": ["true"], "expect": {"exit": 0},
                         "timeout_s": True}), "check.timeout_bad"),
      str(validate_spec({"id": "x", "argv": ["true"], "expect": {"exit": 0},
                         "timeout_s": True})))
check("A6 max_bytes=True → 拒",
      has(validate_spec({"path": "a.md", "kind": "doc", "format": "markdown",
                         "max_bytes": True}), "artifact.bad_max_bytes"),
      str(validate_spec({"path": "a.md", "kind": "doc", "format": "markdown",
                         "max_bytes": True})))
check("A6 skeleton version=True → 拒",
      has(validate_spec({"version": True,
                         "artifacts": [{"id": "a", "producer": "u", "kind": "doc",
                                        "depends_on": [], "write_set": [],
                                        "satisfies": [], "scope": "internal"}]}),
          "skeleton.bad_version"),
      str(validate_spec({"version": True,
                         "artifacts": [{"id": "a", "producer": "u", "kind": "doc",
                                        "depends_on": [], "write_set": [],
                                        "satisfies": [], "scope": "internal"}]})))
v_req = validate_spec({"name": "x",
                       "params": [{"name": "p", "type": "string", "required": 1}],
                       "returns": "null"})
check("A6 params.required=1（int 冒充 bool）→ 拒",
      has(v_req, "interface.params[0].bad_required"), str(v_req))
v_ap = validate_spec({"name": "x",
                      "params": [{"name": "p", "type": "string", "required": True}],
                      "returns": "null",
                      "data_schema": {"properties": {"f": {"type": "string"}},
                                      "required": [], "additionalProperties": 1}})
check("A6 data_schema.additionalProperties=1（int 冒充 bool）→ 拒",
      has(v_ap, "interface.data_schema.additionalProperties_not_bool"), str(v_ap))
# number 精度方向：integer ⊆ number 唯一跨类型，反向与 boolean 均拒
g_int = {"name": "x", "params": [{"name": "p", "type": "integer", "required": True}],
         "returns": "null"}
a_num = {"name": "x", "params": [{"name": "p", "type": "number", "required": True}],
         "returns": "null"}
check("A6 number 发送者 ⊄ integer 接受者",
      has(AG.compat(a_num, g_int), "type.not_assignable"),
      str(AG.compat(a_num, g_int)))
check("A6 integer 发送者 ⊆ number 接受者（唯一跨类型合法）",
      AG.compat(g_int, a_num) == [], str(AG.compat(g_int, a_num)))
check("A6 boolean ≠ integer（类型词不相干）",
      has(AG.compat({"name": "x", "params": [{"name": "p", "type": "boolean",
                                              "required": True}], "returns": "null"},
                    g_int), "type.not_assignable"),
      str(AG.compat({"name": "x", "params": [{"name": "p", "type": "boolean",
                                              "required": True}], "returns": "null"},
                    g_int)))

# ════════════════ [B] 攻击 blackboard（T2）════════════════════════════
print("\n—— [B] 攻击 T2：scope / 篡改矩阵 / cap-epoch ——")

# ── B7 scope 逃逸 ────────────────────────────────────────────────────
tmp = fresh()
topic = tmp / "topic"
ctrl = Blackboard(topic, unit_id="controller")
u1 = Blackboard(topic, unit_id="u1")
u2 = Blackboard(topic, unit_id="u2")
u1.write_research("notes.md", "u1 阶段笔记")
nfd_u1 = "cafe\u0301"          # 与任何 ASCII unit 均不同；NFC/NFD 冒充当量名
expect_raises(BlackboardScopeError, lambda: u2.read_research("u1", "notes.md"),
              "B7 u2 读 u1 research → ScopeError")
for cid in ("../u1", "/u1", "u1/..", "u1 ", "..", "."):
    expect_raises(BlackboardScopeError,
                  lambda cid=cid: u2.read_research(cid, "notes.md"),
                  f"B7 u2 路径操纵读他人（{cid!r}）→ ScopeError")
expect_raises(BlackboardScopeError,
              lambda: u1.read_research(nfd_u1, "notes.md"),
              "B7 NFC/NFD 变体名冒充他人 → ScopeError（raw 比较，无别名泄漏）")
expect_raises(BlackboardScopeError,
              lambda: u2.read_research(nfd_u1, "notes.md"),
              "B7 NFC/NFD 变体名（另一 unit 视角）→ ScopeError")
expect_raises(BlackboardStateError,
              lambda: ctrl.read_research(nfd_u1, "notes.md"),
              "B7 controller 读 NFD 名 → 段名闸 StateError（fail-closed）")
for nm in ("../x.md", "sub/x.md", "/abs.md", "", "caf\u00e9.md", "..x.md"):
    expect_raises(BlackboardStateError,
                  lambda nm=nm: u1.write_research(nm, "t"),
                  f"B7 write_research 名字注入（{nm!r}）→ StateError")
expect_raises(BlackboardScopeError, lambda: u1.write_digest("u2", "x"),
              "B7 u1 写 u2 digest → ScopeError")
expect_raises(BlackboardScopeError, lambda: u1.record_usage("u2", {"tok": 1}),
              "B7 u1 记 u2 usage → ScopeError")
expect_raises(BlackboardScopeError, lambda: u1.record_progress("u2", {"a": 1}),
              "B7 u1 记 u2 progress → ScopeError")
for api, label in (
        (lambda: u1.write_proposal(KEY, payload("p")), "write_proposal"),
        (lambda: u1.write_skeleton({"artifacts": [{"id": "a"}]}), "write_skeleton"),
        (lambda: u1.commit_contract(KEY, payload("v1")), "commit_contract"),
        (lambda: u1.manifest_record({"path": "a", "sha256": "s", "source": "ws"}),
         "manifest_record"),
        (lambda: u1.deliver_outbox(), "deliver_outbox"),
        (lambda: u1.reconcile(), "reconcile")):
    expect_raises(BlackboardScopeError, api, f"B7 普通 unit 调 {label} → ScopeError")
# controller 写公共区/代写合法；公共 contract/index 任何 unit 可读
ctrl.write_research("ctrl-notes.md", "controller 公共区")
ctrl.write_digest("u2", "代写 digest")
ctrl.record_progress("u2", {"phase": "r1"})
ctrl.record_usage("u2", {"tok": 3})
ctrl.write_proposal(KEY, payload("p"))
ctrl.manifest_record({"path": "a.md", "sha256": "s", "source": "ws"})
check("B7 controller 公共区写入全部落地",
      (topic / "blackboard" / "digest" / "u2.md").exists()
      and len(read_json(topic / "blackboard" / "progress" / "u2.json")["rows"]) == 1
      and (topic / "blackboard" / "proposals").exists()
      and len(read_json(topic / "blackboard" / "manifest.json")["entries"]) == 1)
r1c = ctrl.commit_contract(KEY, payload("v1"))
check("B7 controller commit 合法且普通 unit 可读公共契约",
      r1c["version"] == 1 and u2.read_current(KEY) == payload("v1"))
check("B7 NFD 名写不进任何目录（无别名目录创建）",
      not (topic / "blackboard" / "research" / nfd_u1).exists()
      and not (topic / "blackboard" / "research" / s_nfc).exists())

# ── B8 篡改矩阵 ──────────────────────────────────────────────────────
tmp = fresh()
topic = tmp / "topic"
bb = Blackboard(topic, revision_cap=8)
bb.commit_contract(KEY, payload("v1"))
bb.commit_contract(KEY, payload("v2"))
kd = bb_kd(KEY)
canon = BBM.canonical_json(KEY)
ipath = topic / "blackboard" / "contract" / "index.json"

v2f = topic / "blackboard" / "contract" / kd / "v2.json"
orig_v2 = v2f.read_text(encoding="utf-8")
write_json(v2f, dict(payload("v2"), blob="tampered"))
expect_raises(BlackboardStateError, lambda: bb.read_current(KEY),
              "B8 篡改 v 文件内容（sha 不符）→ StateError")
check("B8 v 篡改后 check_pins 按 intent 链判 fresh（内容毒化在 read 拦）",
      bb.check_pins({canon: 2}) == [])
v2f.write_text(orig_v2, encoding="utf-8")
check("B8 恢复 v 文件后 read 复原（tamper/recover）",
      bb.read_current(KEY) == payload("v2"))

kt = topic / "blackboard" / "contract" / kd / "key.txt"
orig_kt = kt.read_text(encoding="utf-8")
kt.write_text(BBM.canonical_json(dict(KEY, provider_id="evil")) + "\n",
              encoding="utf-8")
expect_raises(BlackboardStateError, lambda: bb.read_current(KEY),
              "B8 改 key.txt（碰撞守卫）→ read_current StateError")
expect_raises(BlackboardStateError,
              lambda: bb.check_pins({canon: 2}),
              "B8 改 key.txt → check_pins StateError")
expect_raises(BlackboardStateError,
              lambda: bb.commit_contract(KEY, payload("v3")),
              "B8 改 key.txt → commit StateError")
kt.write_text(orig_kt, encoding="utf-8")

idx = read_json(ipath)
idx["keys"][canon]["current"] = 9
write_json(ipath, idx)
expect_raises(BlackboardStateError, lambda: bb.read_current(KEY),
              "B8 index 指向不存在的版本 → StateError")
expect_raises(BlackboardStateError,
              lambda: bb.check_pins({canon: 2}),
              "B8 index 指向不存在版本 → check_pins StateError")
idx = read_json(ipath)
idx["keys"][canon]["current"] = 2
idx["keys"][canon]["rev_count"] = 77
write_json(ipath, idx)
expect_raises(BlackboardStateError, lambda: bb.read_current(KEY),
              "B8 index.rev_count 与 intent 不一致 → StateError")
idx = read_json(ipath)
idx["keys"][canon]["rev_count"] = 2
idx["epoch"] = 999
write_json(ipath, idx)
check("B9 epoch 篡改：read_current 按源码实际仍返回 payload"
      "（epoch 是写侧防 ABA 单调闸；回滚由 reconcile 的 committed/index"
      " 一致性检查兜底，见 B9 尾）",
      bb.read_current(KEY) == payload("v2"))
v2f.unlink()
expect_raises(BlackboardStateError, lambda: bb.read_current(KEY),
              "B8 intent 标 committed 但 v 文件缺失 → StateError")
v2f.write_text(orig_v2, encoding="utf-8")

# index 指向 prepared intent 且无上一 committed（首版本 after_index 崩溃形）
tmp = fresh()
topic = tmp / "topic"
bbp = Blackboard(topic)
PC = payload("v1-craft")
kd_p = bb_kd(KEY)
kdir = topic / "blackboard" / "contract" / kd_p
kdir.mkdir(parents=True)
(kdir / "key.txt").write_text(BBM.canonical_json(KEY) + "\n", encoding="utf-8")
(kdir / "v1.json").write_text(BBM.canonical_json(PC) + "\n", encoding="utf-8")
intent = {"key": KEY, "key_dir": kd_p, "version": 1,
          "payload_sha256": bb_sha(BBM.canonical_json(PC)),
          "prev_version": 0, "rev_count": 1, "epoch": 1,
          "outbox_events": [], "status": "prepared"}
(topic / "blackboard" / "contract" / "intents" / f"{kd_p}-v1.json") \
    .write_text(BBM.canonical_json(intent) + "\n", encoding="utf-8")
(topic / "blackboard" / "contract" / "index.json") \
    .write_text(BBM.canonical_json(
        {"keys": {canon: {"current": 1, "rev_count": 1}}, "epoch": 1}) + "\n",
        encoding="utf-8")
check("B8 index→prepared 且无上一 committed：read_current=None"
      "（读者不见未决版本，静默回退被排除；未决事务由 reconcile 收敛）",
      bbp.read_current(KEY) is None)
rep = bbp.reconcile()
check("B8 该半残态 reconcile rollforward（index 已指 v1 → 只补 mark）",
      rep["rolled_forward"] == [{"key_dir": kd_p, "version": 1,
                                 "index_updated": False}] and
      bbp.read_current(KEY) == PC, str(rep))

# index 回滚攻击：index 退回 v1 → 读者看到 v1（合法历史），reconcile 拒绝
tmp = fresh()
topic = tmp / "topic"
bbr = Blackboard(topic, revision_cap=8)
bbr.commit_contract(KEY, payload("v1"))
kd_r = bb_kd(KEY)
v1f = topic / "blackboard" / "contract" / kd_r / "v1.json"
v1f.unlink()
v1f.write_text(BBM.canonical_json(payload("v1")) + "\n", encoding="utf-8")
bbr.commit_contract(KEY, payload("v2"))
ipath_r = topic / "blackboard" / "contract" / "index.json"
ipath_r.write_text(BBM.canonical_json(
    {"keys": {canon: {"current": 1, "rev_count": 1}}, "epoch": 1}) + "\n",
    encoding="utf-8")
check("B9 index 回滚后 read_current 返回 v1（源码实际：读侧不查单调，"
      "v1 是合法已提交历史）",
      bbr.read_current(KEY) == payload("v1"))
expect_raises(BlackboardStateError, lambda: Blackboard(topic).reconcile(),
              "B9 index 回滚被 reconcile 抓出（committed intent 超前于 index）"
              " → StateError")

# ── B9 cap 与幂等 ────────────────────────────────────────────────────
tmp = fresh()
topic = tmp / "topic"
bbc = Blackboard(topic, revision_cap=2)
bbc.commit_contract(KEY, payload("v1"))
bbc.commit_contract(KEY, payload("v2"))
expect_raises(BlackboardConflictError,
              lambda: bbc.commit_contract(KEY, payload("v3")),
              "B9 rev_count 达 cap 后异 payload commit → Conflict")
r_idem = bbc.commit_contract(KEY, payload("v2"))
check("B9 cap 满后同 payload 幂等仍放行（版本不增）",
      r_idem["idempotent"] and r_idem["version"] == 2, str(r_idem))
for bad_key in ({"provider_id": "p"}, dict(KEY, extra="x"),
                dict(KEY, consumer_id=""), "not-a-dict"):
    expect_raises(BlackboardStateError,
                  lambda bad_key=bad_key: bbc.commit_contract(bad_key, payload("k")),
                  f"B9 非法 key {bad_key!r} → StateError（fail-closed 不补默认）")
for bad_payload, why in (
        ({}, "空 payload"),
        ({"provider_id": "x"}, "三元组不符"),
        ({"provider_id": "prov-a", "consumer_id": "cons-b",
          "interface_name": "iface.main"}, "缺 evidence_sha256"),
        (dict(payload("v"), evidence_sha256="   "), "纯空白 evidence")):
    expect_raises(BlackboardStateError,
                  lambda bad_payload=bad_payload: bbc.commit_contract(KEY, bad_payload),
                  f"B9 非法 payload（{why}）→ StateError")

# ── B10 failpoint 防误触（生产守卫）──────────────────────────────────
print("\n—— [B] 攻击 T2：failpoint 守卫 / 锁稳定 / 形状 / pins / reconcile ——")
DRIVER = '''\
import json, os, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
cfg = json.loads(Path(sys.argv[2]).read_text(encoding="utf-8"))
for k, v in cfg["env"].items():
    if v is None:
        os.environ.pop(k, None)
    else:
        os.environ[k] = v
from agent_stack.flow.blackboard import Blackboard
bb = Blackboard(Path(cfg["bb"]), unit_id="controller", revision_cap=8)
res = bb.commit_contract(cfg["key"], cfg["payload"])
print("COMMIT-OK", res["version"])
'''
drv = fresh("b1negdrv-") / "driver_fp.py"
drv.write_text(DRIVER, encoding="utf-8")
BASE_ENV = {k: v for k, v in os.environ.items()
            if k not in ("AGENT_STACK_TEST", "AGENT_STACK_BB_FAILPOINT")}


def run_fp(test_env: dict, label: str) -> tuple:
    tmp = fresh("b1negfp-")
    topic = tmp / "topic"
    cfg = tmp / "cfg.json"
    write_json(cfg, {"bb": str(topic), "key": KEY, "payload": payload("v1"),
                     "env": test_env})
    r = subprocess.run([sys.executable, str(drv), str(ROOT / "src"), str(cfg)],
                       capture_output=True, text=True, env=BASE_ENV, timeout=120)
    return r, topic, label


r, topic, _ = run_fp({"AGENT_STACK_BB_FAILPOINT": "after_intent"}, "no-TEST")
check("B10 FAILPOINT=after_intent 但 AGENT_STACK_TEST 未设 → 正常提交不退出"
      "（生产守卫）",
      r.returncode == 0 and "COMMIT-OK 1" in r.stdout
      and Blackboard(topic).read_current(KEY) == payload("v1"),
      f"rc={r.returncode} out={r.stdout[:100]} err={r.stderr[:160]}")
r, topic, _ = run_fp({"AGENT_STACK_TEST": "0",
                      "AGENT_STACK_BB_FAILPOINT": "after_intent"}, "TEST=0")
check("B10 AGENT_STACK_TEST=0（≠1）→ 正常提交不退出",
      r.returncode == 0 and "COMMIT-OK 1" in r.stdout,
      f"rc={r.returncode} out={r.stdout[:100]}")
r, topic, _ = run_fp({"AGENT_STACK_TEST": "1",
                      "AGENT_STACK_BB_FAILPOINT": "bogus-fp"}, "bogus")
check("B10 TEST=1 但 FAILPOINT 未知值 → 正常提交不退出（白名单外不注入）",
      r.returncode == 0 and "COMMIT-OK 1" in r.stdout
      and Blackboard(topic).read_current(KEY) == payload("v1"),
      f"rc={r.returncode} out={r.stdout[:100]}")
r, topic, _ = run_fp({"AGENT_STACK_TEST": "1",
                      "AGENT_STACK_BB_FAILPOINT": "after_intent"}, "sanity")
check("B10 对照组：TEST=1 + FAILPOINT=after_intent → rc=9"
      "（证明上三行的绿不是注入本身失效）",
      r.returncode == 9 and "COMMIT-OK" not in r.stdout,
      f"rc={r.returncode} out={r.stdout[:100]}")
rep = Blackboard(topic).reconcile()
check("B10 对照组崩溃态 reconcile 可收敛（abort prepared intent）",
      rep["aborted"] == [{"key_dir": bb_kd(KEY), "version": 1}]
      and Blackboard(topic).read_current(KEY) is None, str(rep))

# ── B11 锁文件 inode 稳定性 ──────────────────────────────────────────
tmp = fresh()
topic = tmp / "topic"
bl = Blackboard(topic, revision_cap=8)
lock = topic / "blackboard" / ".lock"
ino0 = lock.stat().st_ino
bl.commit_contract(KEY, payload("v1"))
bl.commit_contract(KEY, payload("v2"))
bl.write_skeleton({"artifacts": [{"id": "a"}]})
bl.record_usage("controller", {"tok": 1})
bl.record_progress("controller", {"a": 1})
bl.manifest_record({"path": "a.md", "sha256": "s", "source": "ws"})
bl.deliver_outbox()
bl.reconcile()
check("B11 全部写操作前后 .lock inode 不变（锁文件从不被 rename 替换）",
      lock.stat().st_ino == ino0 and lock.is_file(),
      f"ino {ino0} -> {lock.stat().st_ino}")
check("B11 .lock 恰好一份、无 rename 残留",
      sorted(p.name for p in (topic / "blackboard").glob(".lock*")) == [".lock"])
bb_src = (ROOT / "src" / "agent_stack" / "flow" / "blackboard.py") \
    .read_text(encoding="utf-8")
check("B11 源码只读确认：_write_atomic 从不作用于 .lock、无锁文件 rename",
      "_write_atomic(self.lock_path" not in bb_src
      and ".lock" not in bb_src.split("def _write_atomic")[1].split("def ")[0]
      and "replace(self.lock_path" not in bb_src)

# ── B12 usage/progress/manifest 越权与形状 ───────────────────────────
tmp = fresh()
topic = tmp / "topic"
u = Blackboard(topic, unit_id="u9")
for bad_row in ("x", [], {}, None, 5, True):
    expect_raises(BlackboardStateError,
                  lambda bad_row=bad_row: u.record_usage("u9", bad_row),
                  f"B12 usage row={bad_row!r} → StateError")
    expect_raises(BlackboardStateError,
                  lambda bad_row=bad_row: u.record_progress("u9", bad_row),
                  f"B12 progress row={bad_row!r} → StateError")
u.record_usage("u9", {"model": "m", "tok": 1})
lines = (topic / "blackboard" / "usage" / "u9.jsonl").read_text() \
    .strip().splitlines()
check("B12 合法 usage 行落盘且逐行 fsync 可回读",
      len(lines) == 1 and json.loads(lines[0])["tok"] == 1)
u.record_progress("u9", {"phase": "r0"})
pf = topic / "blackboard" / "progress" / "u9.json"
d = read_json(pf)
d["rows"] = "corrupt"
write_json(pf, d)
expect_raises(BlackboardStateError, lambda: u.record_progress("u9", {"a": 1}),
              "B12 progress 文件 rows 被篡改 → StateError（fail-closed）")
mb = Blackboard(topic, unit_id="controller")
for bad in ({"path": "a", "sha256": "s"}, {"path": "a", "source": "s"},
            {"sha256": "s", "source": "ws"}, {"path": "a", "sha256": "",
                                              "source": "ws"},
            {"path": "a", "sha256": 5, "source": "ws"},
            {"path": "", "sha256": "s", "source": "ws"}):
    expect_raises(BlackboardStateError, lambda bad=bad: mb.manifest_record(bad),
                  f"B12 manifest 缺/空/非串字段 {sorted(bad)} → StateError")
mb.manifest_record({"path": "a.md", "sha256": "s", "source": "ws", "note": "x"})
check("B12 manifest 合法条目含附加键按源码实际放行（{path,sha256,source} 必填）",
      len(read_json(topic / "blackboard" / "manifest.json")["entries"]) == 1)

# ── B13 check_pins 混合 ──────────────────────────────────────────────
tmp = fresh()
topic = tmp / "topic"
bpin = Blackboard(topic, revision_cap=8)
bpin.commit_contract(KEY, payload("v1"))
bpin.commit_contract(KEY, payload("v2"))
KEY_OTHER = dict(KEY, interface_name="iface.other")
bpin.commit_contract(KEY_OTHER, {**payload("o1"), **KEY_OTHER})
canon_o = BBM.canonical_json(KEY_OTHER)
check("B13 混合 pins（fresh+stale+未知）→ 只报 stale",
      bpin.check_pins({canon: 2, canon_o: 2,
                       BBM.canonical_json(dict(KEY, interface_name="ghost")): 1})
      == [canon_o, BBM.canonical_json(dict(KEY, interface_name="ghost"))],
      str(bpin.check_pins({canon: 2, canon_o: 2,
                           BBM.canonical_json(dict(KEY, interface_name="ghost")): 1})))
check("B13 空 pins → 空列表", bpin.check_pins({}) == [])
check("B13 dict 形状 pin 同样判定", bpin.check_pins({canon: {"version": 2}}) == [])
for bad_v in (True, "2", None, 1.0):
    expect_raises(BlackboardStateError,
                  lambda bad_v=bad_v: bpin.check_pins({canon: bad_v}),
                  f"B13 pin 版本={bad_v!r}（bool/str/None/float）→ StateError")
expect_raises(BlackboardStateError, lambda: bpin.check_pins({123: 1}),
              "B13 pin key 非 str → StateError")
expect_raises(BlackboardStateError,
              lambda: bpin.check_pins({"{bad json": 1}),
              "B13 pin key 非 canonical JSON → StateError")

# ── B14 reconcile 半残收敛 + 幂等压力 ────────────────────────────────
tmp = fresh()
topic = tmp / "topic"
brc = Blackboard(topic, revision_cap=8)
brc.commit_contract(KEY, payload("v1"))
kd_c = bb_kd(KEY)
PC2 = payload("v2-craft")
ev2 = {"event_id": bb_sha(BBM.canonical_json(
    {"action": "invalidate_stale", "key": KEY, "version": 2}))[:24],
    "key": KEY, "version": 2, "action": "invalidate_stale",
    "target_unit": "*", "created_seq": 2}
intent2 = {"key": KEY, "key_dir": kd_c, "version": 2,
           "payload_sha256": bb_sha(BBM.canonical_json(PC2)),
           "prev_version": 1, "rev_count": 2, "epoch": 2,
           "outbox_events": [ev2], "status": "prepared"}
kdir2 = topic / "blackboard" / "contract" / kd_c
(kdir2 / "v2.json").write_text(BBM.canonical_json(PC2) + "\n", encoding="utf-8")
(topic / "blackboard" / "contract" / "intents" / f"{kd_c}-v2.json") \
    .write_text(BBM.canonical_json(intent2) + "\n", encoding="utf-8")
(kdir2 / "v7.json").write_text(BBM.canonical_json(payload("orphan")) + "\n",
                               encoding="utf-8")          # orphan：无 intent 引用
(kdir2 / ".bbtmp-junk").write_text("junk", encoding="utf-8")  # 崩溃残 tmp
rep1 = brc.reconcile()
check("B14 prepared(v2)+残tmp+orphan(v7) → 一次收敛（rollforward v2）",
      rep1["rolled_forward"] == [{"key_dir": kd_c, "version": 2,
                                  "index_updated": True}], str(rep1))
check("B14 残 tmp 清扫", rep1["tmp_cleaned"] == 1, str(rep1))
check("B14 orphan v7 移除", rep1["orphan_versions_removed"] == [f"{kd_c}/v7"],
      str(rep1))
check("B14 事件由 committed intent 补投（v1 事件已在队列，补 v2 恰好一行）",
      rep1["events_backfilled"] == 1
      and len((topic / "blackboard" / "outbox" / "events.jsonl")
              .read_text().strip().splitlines()) == 2, str(rep1))
check("B14 收敛后 read_current == v2-craft", brc.read_current(KEY) == PC2)
check("B14 committed 历史 v1 不被误删",
      (topic / "blackboard" / "contract" / kd_c / "v1.json").exists()
      and read_json(topic / "blackboard" / "contract" / "intents"
                    / f"{kd_c}-v1.json")["status"] == "committed")
rep2 = brc.reconcile()
check("B14 第二次 reconcile 零动作（幂等可重入）",
      rep2["aborted"] == [] and rep2["rolled_forward"] == []
      and rep2["events_backfilled"] == 0 and rep2["tmp_cleaned"] == 0
      and rep2["orphan_versions_removed"] == [], str(rep2))
rep3 = brc.reconcile()
check("B14 第三次仍零动作", rep3 == rep2, str(rep3))

# ════════════ [C] 全链路接线（T1×T2 联测）════════════════════════════
print("\n—— [C] T1×T2 全链路：真实 AGContract / SkeletonSpec ——")
tmp = fresh()
topic = tmp / "topic"
chain_bb = Blackboard(topic, revision_cap=8)

IFACE = "iface.main"


def iface(params, returns):
    return {"name": IFACE, "params": params, "returns": "string", "data_schema": {}}


a_if = iface([{"name": "q", "type": "string", "required": True}], "string")
CHK = {"id": "chk.main", "argv": ["python3", "-c", "pass"],
       "expect": {"exit": 0}, "timeout_s": 60}
cons = AGContract(proposal_owner_id="u.planner", provider_id="prov-a",
                  consumer_id="cons-b", interface_name=IFACE, version="1",
                  assumes=[a_if])
g1 = [iface([{"name": "q", "type": "string", "required": True}], "string")]
prov1 = AGContract(proposal_owner_id="u.planner", provider_id="prov-a",
                   consumer_id="cons-b", interface_name=IFACE, version="1",
                   guarantees=g1, checks=[CHK], status="proposed",
                   producer_model="test-model")
check("C15 真实对象 compat(consumer, provider) 相容",
      AG.compat(cons, prov1) == [], str(AG.compat(cons, prov1)))
pay1 = prov1.to_dict()
pay1["evidence_sha256"] = compute_evidence_sha256(pay1)
check("C15 密封 payload 过 T1 写闸", validate_spec(pay1) == [],
      str(validate_spec(pay1)))
cr1 = chain_bb.commit_contract(KEY, pay1)
check("C15 commit_contract 真实契约 → v1", cr1["version"] == 1, str(cr1))
back = chain_bb.read_current(KEY)
check("C15 read_current 读回与原对象 canonical 相等",
      canonical_json(back) == canonical_json(pay1))
check("C15 读回 payload 仍过 T1 校验且 evidence 重算一致",
      validate_spec(back) == [] and compute_evidence_sha256(back) == back["evidence_sha256"])
check("C15 读回经 from_dict 还原出等价数据类",
      AGContract.from_dict(back) == AGContract.from_dict(pay1))
cr1b = chain_bb.commit_contract(KEY, pay1)
check("C15 同契约重发幂等（版本不增）",
      cr1b["idempotent"] and cr1b["version"] == 1, str(cr1b))

g2 = [iface([{"name": "q", "type": "string", "required": True},
             {"name": "extra", "type": "integer", "required": False}], "string")]
prov2 = AGContract(proposal_owner_id="u.planner", provider_id="prov-a",
                   consumer_id="cons-b", interface_name=IFACE, version="2",
                   guarantees=g2, checks=[CHK], status="committed",
                   supersedes="1", changed_fields=["guarantees"],
                   producer_model="test-model")
check("C15 v2 修订仍相容（新增可选参数）",
      AG.compat(cons, prov2) == [], str(AG.compat(cons, prov2)))
pay2 = prov2.to_dict()
pay2["evidence_sha256"] = compute_evidence_sha256(pay2)
check("C15 v2 密封过写闸", validate_spec(pay2) == [], str(validate_spec(pay2)))
cr2 = chain_bb.commit_contract(KEY, pay2)
check("C15 改字段重发 → v2", cr2["version"] == 2 and not cr2["idempotent"],
      str(cr2))
check("C15 老 pin(v1) 经 check_pins → stale；新 pin(v2) fresh",
      chain_bb.check_pins({BBM.canonical_json(KEY): 1})
      == [BBM.canonical_json(KEY)]
      and chain_bb.check_pins({BBM.canonical_json(KEY): 2}) == [])
nd = chain_bb.deliver_outbox()
dl = [json.loads(x) for x in
      (topic / "blackboard" / "outbox" / "delivered.jsonl")
      .read_text().strip().splitlines()]
check("C15 deliver_outbox 投出 2 条事件且重放为 0",
      nd == 2 and chain_bb.deliver_outbox() == 0, f"n={nd}")
v2ev = [x for x in dl if x["version"] == 2]
check("C15 事件含 v2 修订信息（event_id 与 commit 返回一致，action=invalidate_stale）",
      len(v2ev) == 1 and v2ev[0]["event_id"] == cr2["events"][0]
      and v2ev[0]["action"] == "invalidate_stale", str(dl))
# 篡改/恢复（全链路 fail-closed 面）
v2p = topic / "blackboard" / "contract" / bb_kd(KEY) / "v2.json"
orig2 = v2p.read_text(encoding="utf-8")
write_json(v2p, dict(pay2, guarantees="poison"))
expect_raises(BlackboardStateError, lambda: chain_bb.read_current(KEY),
              "C15 篡改 v2（契约正文投毒）→ read_current StateError")
v2p.write_text(orig2, encoding="utf-8")
check("C15 恢复后读回 == 原 v2", chain_bb.read_current(KEY) == pay2)
# 嵌入式 key 快照攻击：T2 commit 闸按任务书只查三元组字段（B2 接线完整校验），
# T1 validate 必须抓住 key 快照漂移——两层各自 fail-closed。
poison = dict(pay2, key=contract_key("other", "cons-b", IFACE))
poison["evidence_sha256"] = compute_evidence_sha256(
    {k: v for k, v in poison.items() if k != "evidence_sha256"})
crp = chain_bb.commit_contract(KEY, poison)
check("C15 嵌入 key 快照不符：T2 commit 按源码实际放行（其闸=三元组字段+evidence）",
      crp["version"] == 3, str(crp))
check("C15 同一 payload 被 T1 validate 抓出 key_mismatch（层间互补）",
      has(validate_spec(poison), "contract.key_mismatch"),
      str(validate_spec(poison)))

SKEL_ART = {"id": "art.report", "producer": "u.planner", "kind": "doc",
            "depends_on": ["research.notes"], "write_set": ["docs/report.md"],
            "satisfies": ["req.1"], "scope": "cross-unit"}
check("C16 SkeletonSpec 过 T1 校验",
      validate_spec(SkeletonSpec(version=1, artifacts=[SKEL_ART])) == [],
      str(validate_spec(SkeletonSpec(version=1, artifacts=[SKEL_ART]))))
sk1 = chain_bb.write_skeleton({"artifacts": [SKEL_ART]})
check("C16 skeleton 首写 version=1", sk1["version"] == 1, str(sk1))
sk1b = chain_bb.write_skeleton({"artifacts": [SKEL_ART]})
check("C16 同内容幂等（版本不增）",
      sk1b["version"] == 1 and sk1b["sha256"] == sk1["sha256"], str(sk1b))
rec = chain_bb.read_skeleton()
check("C16 读回含 version+hash，补回 version 后过 T1 校验"
      "（写闸吃掉的 expected_version 不进存储内容）",
      rec["version"] == 1
      and validate_spec({"version": rec["version"], **rec["spec"]}) == [],
      str(rec))
sk2 = chain_bb.write_skeleton({"version": 1,
                               "artifacts": [dict(SKEL_ART,
                                                  write_set=["docs/report.md",
                                                             "docs/appendix.md"])]})
check("C16 乐观校验通过（expected=1==当前1）→ version=2", sk2["version"] == 2,
      str(sk2))
expect_raises(BlackboardConflictError,
              lambda: chain_bb.write_skeleton({"version": 1,
                                               "artifacts": [SKEL_ART]}),
              "C16 回填旧 version 重写 → Conflict（乐观锁拒）")
tmp2 = fresh()
bb_fresh = Blackboard(tmp2 / "topic")
expect_raises(BlackboardConflictError,
              lambda: bb_fresh.write_skeleton({"version": 7,
                                               "artifacts": [SKEL_ART]}),
              "C16 无骨架时谎称 current=7 → Conflict")
sk3 = chain_bb.write_skeleton({"artifacts": [dict(SKEL_ART, id="art.alt")]})
check("C16 未携带 expected_version 的覆盖按源码实际放行（乐观锁为可选 CAS，"
      "写权已被 scope 收敛到 controller）",
      sk3["version"] == 3, str(sk3))
skf = topic / "blackboard" / "contract" / "skeleton.json"
d = read_json(skf)
d["spec"]["artifacts"] = []
write_json(skf, d)
expect_raises(BlackboardStateError, lambda: chain_bb.read_skeleton(),
              "C16 skeleton 落盘内容被篡改（sha 不符）→ StateError")
expect_raises(BlackboardScopeError,
              lambda: u1.write_skeleton({"artifacts": [SKEL_ART]}),
              "C16 普通 unit 写 skeleton → ScopeError")

# ════════════════════════════════ 汇总 ══════════════════════════════════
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
