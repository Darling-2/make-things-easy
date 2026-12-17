#!/usr/bin/env python3
"""ag_contract 回归：canonical/key/五 dataclass 往返/validate fail-closed 面/compat 矩阵。

为什么值得写：validate 是 T2 黑板收 payload 的提交闸、compat 是 B2 arbiter
的相容分类器——它们坏掉时不会报错，只会让两个对同一接口理解不一致的单元
各自按自己的理解烧完额度，到运行期才发现对不上。这里把任务书 §5-T1 的每条
规则钉成断言：canonical 确定性（键序无关/NFC/紧凑分隔符）、compat 矩阵
（相等/integer⊆number/数组协变/union 包含/enum 子集/ref 展开+环+深度/
data_schema 字段子集/additionalProperties 双向/未知类型拒/any 拒/
ArtifactSpec 规则/checks 不参与）、validate 每个 fail-closed 点各一条负例、
五 dataclass 往返与 evidence 密封。零模型调用、零 IO（纯函数）。
"""
from __future__ import annotations

import json
import sys
from dataclasses import FrozenInstanceError
from pathlib import Path

STACK = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(STACK / "src"))

from agent_stack.contracts.ag_contract import (  # noqa: E402
    AGContract, ArtifactSpec, CheckSpec, InterfaceSpec, SkeletonSpec,
    ARTIFACT_FORMATS, ARTIFACT_KINDS, DEFAULT_MAX_DEPTH,
    canonical_json, compat, compute_evidence_sha256, contract_key,
    key_display, key_dir_name, parse_type, sha256_hex, validate_spec,
)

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


def has(vio: list[str], code: str) -> bool:
    """断言违规串里出现原因码——B2 arbiter 按码分类，测试按码钉行为。"""
    return any(code in v for v in vio)


def show(vio: list[str]) -> str:
    return "; ".join(vio) or "（空——应违规却放行了）"


# ── 样本 ────────────────────────────────────────────────────────────────

def PA(name: str, t: str, req: bool = True) -> dict:
    return {"name": name, "type": t, "required": req}


def IDS(name="svc", params=None, returns="null", ds=None) -> dict:
    """接口形状 dict（compat/validate 的最常用输入）。"""
    return {"name": name, "params": list(params or []), "returns": returns,
            "data_schema": dict(ds) if ds else {}}


P_Q = PA("q", "string")
P_N = PA("n", "integer", False)
SAME = [P_Q, P_N]
DS_Q = {"properties": {"q": {"type": "string"}}, "required": ["q"],
        "additionalProperties": False}
IFACE_PARAMS = [PA("query", "string"), PA("limit", "integer", False)]
IFACE = InterfaceSpec(name="search.web", params=IFACE_PARAMS,
                      returns="array<object>", data_schema=DS_Q)
ART = ArtifactSpec(path="docs/report.md", kind="doc", format="markdown",
                   max_bytes=65536, required_fields=["title", "sources"],
                   file_types=[".md"])
ART_G = ArtifactSpec(path="docs/report.md", kind="doc", format="markdown",
                     required_fields=["title", "sources", "hashes"])
CHK = CheckSpec(id="t-compile", argv=["python3", "-m", "py_compile", "m.py"],
                expect={"exit": 0}, timeout_s=120)
KEY = contract_key("u.web", "u.root", "search.web")
AG_DICT = {
    "proposal_owner_id": "unit-root-1", "provider_id": "u.web",
    "consumer_id": "u.root", "interface_name": "search.web",
    "version": "1.0.0", "layer": "interface", "key": KEY,
    "assumes": [IDS("search.web", IFACE_PARAMS, "array<object>", DS_Q),
                "consumer 需要网页检索能力"],
    "guarantees": [IDS("search.web", IFACE_PARAMS, "array<object>", DS_Q)],
    "checks": [{"id": "t-compile", "argv": ["python3", "-m", "py_compile", "m.py"],
                "expect": {"exit": 0}, "timeout_s": 120}],
    "status": "proposed", "supersedes": "", "changed_fields": [],
    "producer_model": "", "evidence_sha256": "",
}
AG = AGContract.from_dict(AG_DICT)
SKEL = SkeletonSpec(version=1, artifacts=[
    {"id": "a1", "producer": "u.web", "kind": "doc", "depends_on": [],
     "write_set": ["docs/report.md"], "satisfies": ["r1"], "scope": "internal"},
])


def okc(label: str, a, g, max_depth=DEFAULT_MAX_DEPTH) -> None:
    r = compat(a, g, max_depth=max_depth)
    check(f"[相容] {label}", r == [], show(r))


def noc(label: str, a, g, code: str, max_depth=DEFAULT_MAX_DEPTH) -> None:
    r = compat(a, g, max_depth=max_depth)
    check(f"[拒] {label}", has(r, code), show(r))


print("\n[G1] canonical_json：确定性（键序无关/NFC/紧凑分隔符/不转义中文）")
c1 = canonical_json({"b": 2, "a": 1})
check("键序无关且紧凑", c1 == canonical_json({"a": 1, "b": 2}) == '{"a":1,"b":2}', c1)
check("无空格分隔符", " " not in c1, c1)
check("NFC 归一（值）", canonical_json({"k": "caf\u00e9"}) == canonical_json({"k": "cafe\u0301"}))
check("NFC 归一（键）", canonical_json({"cafe\u0301": 1}) == canonical_json({"caf\u00e9": 1}))
check("中文不转义（ensure_ascii=False）", "中" in canonical_json({"k": "中文"}))
check("嵌套结构也归一",
      canonical_json(["caf\u00e9", {"x": "cafe\u0301"}])
      == canonical_json(["cafe\u0301", {"x": "caf\u00e9"}]))
check("重复调用稳定", canonical_json(AG_DICT) == canonical_json(AG_DICT))
check("tuple 归一成数组", canonical_json((1, 2)) == "[1,2]")

print("\n[G2] sha256_hex / key 三件套（B5）")
check("sha256 已知值", sha256_hex("abc")
      == "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad")
check("sha256 稳定", sha256_hex("x" * 1000) == sha256_hex("x" * 1000))
check("三元组形状", KEY == {"provider_id": "u.web", "consumer_id": "u.root",
                           "interface_name": "search.web"})
check("key_display 仅人读", key_display(KEY) == "u.web:u.root:search.web")
d1 = key_dir_name(KEY)
check("key_dir_name 是 24 位 hex", len(d1) == 24
      and all(ch in "0123456789abcdef" for ch in d1), d1)
check("key_dir_name 键序无关",
      key_dir_name({"interface_name": "search.web", "provider_id": "u.web",
                    "consumer_id": "u.root"}) == d1)
check("同 key 同值", key_dir_name(contract_key("u.web", "u.root", "search.web")) == d1)
check("异 key 异值", key_dir_name(contract_key("u.web", "u.root", "search.news")) != d1)
check("等于公式 sha256(canonical_json(key))[:24]", d1 == sha256_hex(canonical_json(KEY))[:24])
check("默认深度 12", DEFAULT_MAX_DEPTH == 12)

print("\n[G2b] 类型词汇解析：封闭集，any/未知/malformed 一律 None")
check("atomic", parse_type("string") == ("atomic", "string"))
check("array 嵌套", parse_type("array<array<integer>>")
      == ("array", ("array", ("atomic", "integer"))))
check("union 成员", parse_type("union[integer,string]")[0] == "union")
check("enum 值", parse_type("enum[a,b]") == ("enum", ["a", "b"]))
check("ref 名", parse_type("ref:node") == ("ref", "node"))
check("any → None", parse_type("any") is None)
check("未知 float → None", parse_type("float") is None)
check("malformed array< → None", parse_type("array<") is None)
check("空串 → None", parse_type("") is None)
check("非串 → None", parse_type(42) is None)
check("ref 坏名 → None", parse_type("ref:9bad") is None)
check("union 空成员 → None", parse_type("union[integer,]") is None)

print("\n[G4] 五个 frozen dataclass：往返 + JSON 化 + frozen + 容错")
for cls, obj in {InterfaceSpec: IFACE, ArtifactSpec: ART, CheckSpec: CHK,
                 AGContract: AG, SkeletonSpec: SKEL}.items():
    check(f"{cls.__name__} to_dict→from_dict 往返一致", cls.from_dict(obj.to_dict()) == obj)
    try:
        payload = json.loads(json.dumps(obj.to_dict(), ensure_ascii=False))
        check(f"{cls.__name__} 可 JSON 化且读回一致", cls.from_dict(payload) == obj)
    except TypeError as exc:
        check(f"{cls.__name__} 可 JSON 化且读回一致", False, str(exc))
try:
    IFACE.name = "x"
    check("frozen：字段赋值被拒", False)
except FrozenInstanceError:
    check("frozen：字段赋值被拒", True)
loose = AGContract.from_dict({"provider_id": "u.web", "unit": "legacy", "未来字段": 1})
check("from_dict 容错：未知字段忽略", loose.provider_id == "u.web"
      and loose.proposal_owner_id == "", str(loose))
check("AG to_dict 与手写样本全等（键集封闭的活证据）", AG.to_dict() == AG_DICT)
check("最小 AGContract 合法", validate_spec(AGContract(
    proposal_owner_id="u1", provider_id="a", consumer_id="b",
    interface_name="i")) == [], show(validate_spec(AGContract(
        proposal_owner_id="u1", provider_id="a", consumer_id="b",
        interface_name="i"))))

print("\n[G4b] evidence_sha256：由 canonical 序列化计算，篡改必被抓")
ev = compute_evidence_sha256(AG)
sealed = AGContract.from_dict({**AG_DICT, "evidence_sha256": ev})
check("密封后重算一致", compute_evidence_sha256(sealed) == ev)
check("未密封 AG validate 通过", validate_spec(AG) == [], show(validate_spec(AG)))
check("密封契约 validate 通过", validate_spec(sealed) == [], show(validate_spec(sealed)))
tampered = AGContract.from_dict({**AG_DICT, "evidence_sha256": ev,
                                 "producer_model": "evil-model"})
check("篡改正文 → evidence 不符", has(validate_spec(tampered), "contract.evidence_mismatch"),
      show(validate_spec(tampered)))
bad_hex = AGContract.from_dict({**AG_DICT, "evidence_sha256": "deadbeef"})
check("非 64hex → 格式违规", has(validate_spec(bad_hex), "contract.evidence_format"),
      show(validate_spec(bad_hex)))
tamper_d = {**AG_DICT, "evidence_sha256": ev,
            "guarantees": [dict(AG_DICT["guarantees"][0])]}
tamper_d["guarantees"][0]["params"] = [dict(p) for p in tamper_d["guarantees"][0]["params"]]
tamper_d["guarantees"][0]["params"][0]["type"] = "number"
check("嵌套篡改也被 evidence 抓住", has(validate_spec(tamper_d), "contract.evidence_mismatch"),
      show(validate_spec(tamper_d)))

print("\n[G5] validate_spec · InterfaceSpec：未知类型/any/形状漂移全拦")
check("合法 InterfaceSpec", validate_spec(IFACE) == [], show(validate_spec(IFACE)))
check("数据类与 dict 校验等价", validate_spec(IFACE) == validate_spec(IFACE.to_dict()))
bad_any = validate_spec({"name": "s", "params": [PA("q", "any")], "returns": "null"})
check("参数类型 any → 拒", has(bad_any, "type.unknown"), show(bad_any))
bad_float = validate_spec({"name": "s", "params": [PA("q", "float")], "returns": "null"})
check("未知类型 float → 拒", has(bad_float, "type.unknown"), show(bad_float))
bad_missing = validate_spec({"name": "s", "params": [{"name": "q", "type": "string"}],
                             "returns": "null"})
check("参数缺 required 键 → 拒", has(bad_missing, "bad_shape"), show(bad_missing))
bad_extra = validate_spec({"name": "s", "params": [P_Q], "returns": "null", "未来": 1})
check("未知顶层键 → 拒", has(bad_extra, "interface.unknown_field"), show(bad_extra))
bad_ds1 = validate_spec({"name": "s", "params": [], "returns": "null",
                         "data_schema": {"properties": {"q": {"type": "string"}},
                                         "required": ["q"]}})
check("data_schema 缺 additionalProperties → 拒（B6 三键）", has(bad_ds1, "bad_shape"),
      show(bad_ds1))
bad_ds2 = validate_spec({"name": "s", "params": [], "returns": "null",
                         "data_schema": {"properties": {"q": {"type": "string"}},
                                         "required": ["nope"], "additionalProperties": False}})
check("required 指向不存在字段 → 拒", has(bad_ds2, "required_bad"), show(bad_ds2))
bad_ds3 = validate_spec({"name": "s", "params": [], "returns": "null",
                         "data_schema": {"properties": {"q": {"type": "string"}},
                                         "required": [], "additionalProperties": "yes"}})
check("additionalProperties 非布尔 → 拒", has(bad_ds3, "not_bool"), show(bad_ds3))
check("空 name → 拒", has(validate_spec({"name": "", "params": [], "returns": "null"}),
                          "empty_name"))
bad_dup = validate_spec({"name": "s", "params": [P_Q, P_Q], "returns": "null"})
check("重复参数名 → 拒", has(bad_dup, "duplicate"), show(bad_dup))
check("malformed returns → 拒", has(validate_spec({"name": "s", "params": [],
                                                   "returns": "array<"}), "type.unknown"))

print("\n[G6] validate_spec · ArtifactSpec：绝对/../未规范化/kind/format 全拦")
check("合法 ArtifactSpec", validate_spec(ART) == [], show(validate_spec(ART)))
check("kind 词表与任务书一致", ARTIFACT_KINDS == ("doc", "research", "config", "data"))
check("format 词表封闭", ARTIFACT_FORMATS == ("markdown", "json", "yaml", "text", "csv", "binary"))
for p, code in (("/etc/config.json", "path_absolute"),
                ("a/../b.md", "path_escape"),
                ("docs//x.md", "path_not_normalized"),
                ("./docs/x.md", "path_not_normalized"),
                ("docs/x.md/", "path_not_normalized"),
                ("docs\\x.md", "path_backslash")):
    bad = validate_spec({"path": p, "kind": "doc", "format": "markdown"})
    check(f"坏路径 {p} → 拒", has(bad, code), show(bad))
check("空 path → 拒", has(validate_spec({"path": "", "kind": "doc", "format": "markdown"}),
                          "path_empty"))
check("kind 越表 → 拒", has(validate_spec({"path": "a.md", "kind": "invoice",
                                           "format": "markdown"}), "bad_kind"))
check("format 越表 → 拒", has(validate_spec({"path": "a.md", "kind": "doc",
                                             "format": "pdf"}), "bad_format"))
check("空 format → 拒", has(validate_spec({"path": "a.md", "kind": "doc",
                                           "format": ""}), "bad_format"))
check("max_bytes 负 → 拒", has(validate_spec({"path": "a.md", "kind": "doc",
                                              "format": "markdown", "max_bytes": -1}),
                               "bad_max_bytes"))
check("max_bytes 布尔 → 拒", has(validate_spec({"path": "a.md", "kind": "doc",
                                                "format": "markdown", "max_bytes": True}),
                                 "bad_max_bytes"))

print("\n[G7] validate_spec · CheckSpec：空 argv/字符串命令/空 expect/越界 timeout")
check("合法 CheckSpec", validate_spec(CHK) == [], show(validate_spec(CHK)))
check("空 argv → 拒", has(validate_spec(CheckSpec(id="x", argv=[], expect={"exit": 0})),
                          "empty_argv"))
check("字符串命令 → 拒", has(validate_spec(CheckSpec(id="x", argv="ls -la",
                                                     expect={"exit": 0})),
                            "argv_string_command"))
check("argv 元素非串 → 拒", has(validate_spec(CheckSpec(id="x", argv=["ls", 42],
                                                        expect={"exit": 0})),
                               "bad_element"))
check("空 expect → 拒", has(validate_spec(CheckSpec(id="x", argv=["true"], expect={})),
                            "empty_expect"))
check("expect 未知键 → 拒", has(validate_spec(CheckSpec(id="x", argv=["true"],
                                                        expect={"files": 1})),
                               "expect_unknown_key"))
check("exit 字符串 → 拒", has(validate_spec(CheckSpec(id="x", argv=["true"],
                                                      expect={"exit": "0"})),
                             "expect_exit_bad"))
check("exit 越界 300 → 拒", has(validate_spec(CheckSpec(id="x", argv=["true"],
                                                        expect={"exit": 300})),
                               "expect_exit_bad"))
check("exit 布尔 → 拒", has(validate_spec(CheckSpec(id="x", argv=["true"],
                                                    expect={"exit": True})),
                           "expect_exit_bad"))
check("坏正则 → 拒", has(validate_spec(CheckSpec(id="x", argv=["true"],
                                                 expect={"stdout_regex": "("})),
                        "expect_regex_bad"))
check("正则合法 → 过", validate_spec(CheckSpec(id="x", argv=["true"],
                                               expect={"stdout_regex": "ok\\d+"})) == [])
check("timeout 0 → 拒", has(validate_spec(CheckSpec(id="x", argv=["true"],
                                                    expect={"exit": 0}, timeout_s=0)),
                           "timeout_bad"))
check("timeout 601 → 拒", has(validate_spec(CheckSpec(id="x", argv=["true"],
                                                      expect={"exit": 0}, timeout_s=601)),
                             "timeout_bad"))
check("timeout 字符串 → 拒", has(validate_spec(CheckSpec(id="x", argv=["true"],
                                                         expect={"exit": 0},
                                                         timeout_s="60")),
                                "timeout_bad"))
check("timeout 布尔 → 拒", has(validate_spec(CheckSpec(id="x", argv=["true"],
                                                       expect={"exit": 0},
                                                       timeout_s=True)),
                              "timeout_bad"))

print("\n[G8] validate_spec · AGContract：B5 三元组/废弃 unit/嵌套条目位次")
mism = AGContract.from_dict({**AG_DICT,
                             "key": contract_key("u.web", "u.root", "search.news")})
check("key 三元组不一致 → 拒（B5）", has(validate_spec(mism), "contract.key_mismatch"),
      show(validate_spec(mism)))
check("status 越表 → 拒", has(validate_spec({**AG_DICT, "status": "approved"}), "bad_status"))
check("layer 越值 → 拒", has(validate_spec({**AG_DICT, "layer": "implementation"}),
                             "bad_layer"))
check("provider_id 空 → 拒", has(validate_spec({**AG_DICT, "provider_id": ""}),
                                 "empty_field:provider_id"))
check("废弃 unit 字段 → 拒（B5）", has(validate_spec({**AG_DICT, "unit": "u.root"}),
                                      "deprecated_unit_field"))
check("AG 未知字段 → 拒", has(validate_spec({**AG_DICT, "extra": 1}),
                              "contract.unknown_field:extra"))
c_bad = validate_spec({**AG_DICT, "checks": [{"id": "c", "argv": [], "expect": {"exit": 0}}]})
check("checks 条目坏 → 带位次前缀拒", has(c_bad, "contract.checks[0]:check.empty_argv"),
      show(c_bad))
a_bad = validate_spec({**AG_DICT, "assumes": [42]})
check("assumes 条目非串非 dict → 拒", has(a_bad, "contract.assumes[0].bad_entry_type"),
      show(a_bad))
n_bad = validate_spec({**AG_DICT, "assumes": [{"provider_id": "x"}]})
check("assumes 嵌契约 → 拒（递归不收敛）", has(n_bad, "nested_contract"), show(n_bad))

print("\n[G9] validate_spec · SkeletonSpec：七键/scope/kind/重复 id")
check("合法 SkeletonSpec", validate_spec(SKEL) == [], show(validate_spec(SKEL)))
check("version 0 → 拒", has(validate_spec(SkeletonSpec(version=0, artifacts=SKEL.artifacts)),
                            "bad_version"))
check("artifacts 空 → 拒", has(validate_spec(SkeletonSpec(version=1)), "empty_artifacts"))
bad_scope = validate_spec(SkeletonSpec(version=1, artifacts=[
    {"id": "a1", "producer": "u", "kind": "doc", "depends_on": [],
     "write_set": [], "satisfies": [], "scope": "global"}]))
check("scope 越表 → 拒", has(bad_scope, "bad_scope"), show(bad_scope))
bad_kind = validate_spec(SkeletonSpec(version=1, artifacts=[
    {"id": "a1", "producer": "u", "kind": "invoice", "depends_on": [],
     "write_set": [], "satisfies": [], "scope": "internal"}]))
check("kind 越表 → 拒", has(bad_kind, "bad_kind"), show(bad_kind))
bad_shape = validate_spec(SkeletonSpec(version=1, artifacts=[
    {"id": "a1", "producer": "u", "kind": "doc", "depends_on": [],
     "write_set": [], "satisfies": []}]))
check("条目缺 scope 键 → 拒", has(bad_shape, "bad_shape"), show(bad_shape))
bad_dup = validate_spec(SkeletonSpec(version=1, artifacts=[
    {"id": "a1", "producer": "u", "kind": "doc", "depends_on": [],
     "write_set": [], "satisfies": [], "scope": "internal"},
    {"id": "a1", "producer": "u", "kind": "doc", "depends_on": [],
     "write_set": [], "satisfies": [], "scope": "internal"}]))
check("重复 artifact id → 拒", has(bad_dup, "duplicate_id"), show(bad_dup))

print("\n[G9b] 形状分派兜底：认不出的形状本身即违规（fail-closed 不猜）")
check("未知形状（str）→ 拒", validate_spec("nope") == ["spec.unknown_shape"])
check("None → 拒", validate_spec(None) == ["spec.unknown_shape"])
check("空 dict → 拒", validate_spec({}) == ["spec.unknown_shape"])
check("dict 形状分派（check）", validate_spec({"id": "x", "argv": ["true"],
                                               "expect": {"exit": 0},
                                               "timeout_s": 30}) == [])

print("\n[G10] compat 矩阵：provider 保证 ⊇ consumer 期望（B6 方向）")
okc("完全相等", IDS(params=SAME, returns="array<object>", ds=DS_Q),
    IDS(params=SAME, returns="array<object>", ds=DS_Q))
okc("参数声明次序无关", IDS(params=[P_N, P_Q]), IDS(params=[P_Q, P_N]))
okc("integer⊆number", IDS(params=[PA("n", "integer")]), IDS(params=[PA("n", "number")]))
okc("array 协变（元素放宽）", IDS(params=[PA("a", "array<integer>")]),
    IDS(params=[PA("a", "array<number>")]))
okc("T⊆union（装进任一成员）", IDS(params=[PA("x", "integer")]),
    IDS(params=[PA("x", "union[integer,string]")]))
okc("union⊆union（逐成员）", IDS(params=[PA("x", "union[integer,string]")]),
    IDS(params=[PA("x", "union[string,integer,number]")]))
okc("union 次序无关", IDS(params=[PA("x", "union[integer,string]")]),
    IDS(params=[PA("x", "union[string,integer]")]))
okc("enum 值集子集", IDS(params=[PA("m", "enum[a,b]")]),
    IDS(params=[PA("m", "enum[c,b,a]")]))
okc("裸 object 对 object", IDS(params=[PA("o", "object")]),
    IDS(params=[PA("o", "object")]))
okc("returns 协变（g 返 integer 装进 a 收 number）",
    IDS(returns="number"), IDS(returns="integer"))
DS_A2 = {"properties": {"q": {"type": "string"}, "r": {"type": "integer"}},
         "required": ["q", "r"], "additionalProperties": False}
DS_G1 = {"properties": {"q": {"type": "string"}, "r": {"type": "integer"}},
         "required": ["q"], "additionalProperties": False}
okc("data_schema g.required ⊆ a.required", IDS(ds=DS_A2), IDS(ds=DS_G1))
DS_OPEN = {"properties": {}, "required": [], "additionalProperties": True}
okc("g additionalProperties=true 收下 a 的多发参数",
    IDS(params=[P_Q, PA("extra", "integer")]), IDS(params=[P_Q], ds=DS_OPEN))
DS_A_F2 = {"properties": {"q": {"type": "string"}, "f2": {"type": "integer"}},
           "required": ["q"], "additionalProperties": False}
DS_G_OPEN = {"properties": {"q": {"type": "string"}}, "required": ["q"],
             "additionalProperties": True}
okc("g additionalProperties=true 收下 a 的多发字段", IDS(ds=DS_A_F2), IDS(ds=DS_G_OPEN))
DS_REF_A = {"properties": {"q": {"type": "integer"}}, "required": ["q"],
            "additionalProperties": False}
DS_REF_G = {"properties": {"q": {"type": "number"}}, "required": ["q"],
            "additionalProperties": False}
okc("ref 合法展开（a p=ref:q → integer ⊆ number）",
    IDS(params=[PA("p", "ref:q")], ds=DS_REF_A),
    IDS(params=[PA("p", "number")], ds=DS_REF_G))


def deep_ds(n: int) -> dict:
    props = {f"t{i}": {"type": f"ref:t{i + 1}"} for i in range(n)}
    props[f"t{n}"] = {"type": "integer"}
    return {"properties": props, "required": [], "additionalProperties": False}


okc("ref 链长 15 ≤ max_depth 20", IDS(params=[PA("p", "ref:t0")], ds=deep_ds(15)),
    IDS(params=[PA("p", "integer")], ds=deep_ds(15)), max_depth=20)
noc("ref 链长 15 > max_depth 12", IDS(params=[PA("p", "ref:t0")], ds=deep_ds(15)),
    IDS(params=[PA("p", "integer")], ds=deep_ds(15)), "ref.too_deep")
DS_CYC = {"properties": {"q": {"type": "ref:q"}}, "required": ["q"],
          "additionalProperties": False}
noc("ref 环 → 拒", IDS(params=[PA("p", "ref:q")], ds=DS_CYC),
    IDS(params=[PA("p", "string")], ds=DS_CYC), "ref.cycle")
noc("ref 不可解析 → 拒", IDS(params=[PA("p", "ref:missing")]),
    IDS(params=[PA("p", "string")]), "ref.unresolvable")
noc("number⊄integer（严格集合包含）", IDS(params=[PA("n", "number")]),
    IDS(params=[PA("n", "integer")]), "type.not_assignable")
noc("string≠integer", IDS(params=[P_Q]), IDS(params=[PA("q", "integer")]),
    "type.not_assignable")
noc("array 反变拒", IDS(params=[PA("a", "array<number>")]),
    IDS(params=[PA("a", "array<integer>")]), "type.not_assignable")
noc("array 对非 array", IDS(params=[PA("a", "array<integer>")]),
    IDS(params=[PA("a", "integer")]), "type.not_assignable")
noc("union 成员装不进", IDS(params=[PA("x", "union[integer,string]")]),
    IDS(params=[PA("x", "string")]), "type.not_assignable")
noc("enum 超集拒", IDS(params=[PA("m", "enum[a,b,c]")]),
    IDS(params=[PA("m", "enum[a,b]")]), "enum.value_missing")
noc("enum 对 string 拒（格式约束不可比）", IDS(params=[PA("m", "enum[a]")]),
    IDS(params=[PA("m", "string")]), "type.not_assignable")
noc("string 对 enum 拒（g 侧）", IDS(params=[PA("m", "string")]),
    IDS(params=[PA("m", "enum[a]")]), "type.not_assignable")
noc("object 对 string 拒（裸 object 仅对 object）", IDS(params=[PA("o", "object")]),
    IDS(params=[PA("o", "string")]), "type.not_assignable")
noc("string 对 object 拒", IDS(params=[PA("o", "string")]),
    IDS(params=[PA("o", "object")]), "type.not_assignable")
noc("returns 反向拒（g 返 number 装不进 a 收 integer）",
    IDS(returns="integer"), IDS(returns="number"), "type.not_assignable")
noc("provider 要求 a 没有的参数", IDS(params=[P_Q]),
    IDS(params=[P_Q, PA("sig", "string")]), "params.required_unknown_to_consumer")
noc("provider 要求必发、a 只承诺可能发", IDS(params=[PA("sig", "string", False)]),
    IDS(params=[PA("sig", "string")]), "params.required_not_promised")
noc("a 多发参数 g 不认识（默认封闭集）", IDS(params=[P_Q, PA("extra", "integer")]),
    IDS(params=[P_Q]), "params.unknown_to_provider")
noc("g additionalProperties=false 不收多发字段", IDS(ds=DS_A_F2),
    IDS(ds={"properties": {"q": {"type": "string"}}, "required": ["q"],
            "additionalProperties": False}), "data_schema.unknown_to_provider")
noc("g.required ⊄ a.required", IDS(ds=DS_G1), IDS(ds=DS_A2),
    "data_schema.required_not_promised")
DS_G_Z = {"properties": {"q": {"type": "string"}, "z": {"type": "integer"}},
          "required": ["q", "z"], "additionalProperties": False}
noc("g.required 有 a 不认识的字段", IDS(ds=DS_Q), IDS(ds=DS_G_Z),
    "data_schema.required_unknown_to_consumer")
DS_CLASH = {"properties": {"q": {"type": "integer"}}, "required": ["q"],
            "additionalProperties": False}
noc("data_schema 共有字段类型冲突", IDS(ds=DS_Q), IDS(ds=DS_CLASH), "type.not_assignable")
noc("a 有 data_schema g 没有 → 拒", IDS(ds=DS_Q), IDS(), "data_schema.missing_in_provider")
noc("g.required 非空而 a 无 data_schema → 拒", IDS(), IDS(ds=DS_Q),
    "data_schema.missing_in_consumer")
noc("接口 name 不等（1:1 给专门原因码）", IDS(name="svc.a"), IDS(name="svc.b"),
    "interface.name_mismatch")
noc("未知类型 float → 不相容", IDS(params=[PA("x", "float")]),
    IDS(params=[PA("x", "number")]), "type.unknown")
noc("any → 不相容（B6 禁 any）", IDS(params=[PA("x", "any")]),
    IDS(params=[PA("x", "object")]), "type.unknown")

print("\n[G11] AGContract 级 compat：assumes↔guarantees 配对、checks 不参与")
AG_C = AG                      # consumer 契约：assumes=[接口条目]
AG_P = AGContract.from_dict({**AG_DICT, "proposal_owner_id": "unit-web-1",
                             "checks": [*AG_DICT["checks"],
                                        {"id": "t-extra", "argv": ["true"],
                                         "expect": {"exit": 0}, "timeout_s": 30}]})
okc("AGContract 级相容（assumes ↔ guarantees）", AG_C, AG_P)
r1, r2 = compat(AG_C, AG_P), compat(AG_C, AG_P)
check("compat 输出稳定（两次调用同串）", r1 == r2 == [], show(r1))
check("输入 dict 键序不影响违规串（同角色，只洗键序）",
      compat({"name": "svc.a", "params": [P_Q]}, {"name": "svc.b", "params": []})
      == compat({"params": [P_Q], "name": "svc.a"}, {"params": [], "name": "svc.b"}))
AG_P2 = AGContract.from_dict({**AG_DICT, "checks": [
    {"id": "different", "argv": ["false"], "expect": {"exit": 1}, "timeout_s": 5}]})
check("checks 内容完全不同也不参与相容（B6）", compat(AG_C, AG_P2) == [])
noc("AGContract interface_name 不一致",
    AGContract.from_dict({**AG_DICT, "interface_name": "search.news"}), AG_P,
    "contract.interface_name_mismatch")
noc("provider 缺 consumer 依赖的接口", AG_C,
    AGContract.from_dict({**AG_DICT, "guarantees": []}), "compat.no_provider_spec")
noc("provider 保证的接口名字对不上", AG_C,
    AGContract.from_dict({**AG_DICT,
                          "guarantees": [IDS("search.news", IFACE_PARAMS,
                                             "array<object>", DS_Q)]}),
    "interface.name_mismatch")
noc("一边契约一边裸 spec → 拒", AG_C, IDS(params=SAME), "compat.kind_mismatch")
noc("compat 拒不认识的 spec（CheckSpec 不是可比形状）", CHK, CHK,
    "compat.unrecognized_spec")

print("\n[G12] ArtifactSpec 相容：path/kind/format 相等 ∧ required_fields ⊆")
okc("ArtifactSpec 相等+required 子集", ART, ART_G)
noc("ArtifactSpec format 不等",
    ArtifactSpec(path="docs/report.md", kind="doc", format="json"), ART_G,
    "artifact.format_mismatch")
noc("ArtifactSpec kind 不等",
    ArtifactSpec(path="docs/report.md", kind="data", format="markdown"), ART_G,
    "artifact.kind_mismatch")
noc("ArtifactSpec a.required ⊄ g.required",
    ArtifactSpec(path="docs/report.md", kind="doc", format="markdown",
                 required_fields=["title", "sources", "extra"]), ART_G,
    "artifact.required_field_missing")
noc("ArtifactSpec path 不等（单条直比 → provider 缺该产物）",
    ArtifactSpec(path="docs/other.md", kind="doc", format="markdown",
                 required_fields=["title"]), ART_G, "artifact.missing_in_provider")
okc("ArtifactSpec path NFC 等价视为同一路径（canonical 口径一致）",
    ArtifactSpec(path="docs/caf\u00e9.md", kind="doc", format="markdown",
                 required_fields=[]),
    ArtifactSpec(path="docs/cafe\u0301.md", kind="doc", format="markdown",
                 required_fields=[]))
AGA_C = AGContract.from_dict({**AG_DICT, "assumes": [ART.to_dict()]})
AGA_P = AGContract.from_dict({**AG_DICT, "guarantees": [ART_G.to_dict()]})
okc("AGContract 级产物按 path 配对", AGA_C, AGA_P)
AGA_MISS = AGContract.from_dict({**AG_DICT, "guarantees": [
    {**ART_G.to_dict(), "path": "docs/other.md"}]})
noc("provider 缺 consumer 依赖的产物", AGA_C, AGA_MISS, "artifact.missing_in_provider")

print("\n[G13] max_depth 参数边界")
try:
    compat(IDS(), IDS(), max_depth=0)
    check("max_depth=0 → ValueError", False)
except ValueError:
    check("max_depth=0 → ValueError", True)
try:
    compat(IDS(), IDS(), max_depth=True)
    check("max_depth=bool → ValueError", False)
except ValueError:
    check("max_depth=bool → ValueError", True)

print("\n" + "=" * 50)
print(f"通过 {P} / 失败 {F}")
if F:
    print("失败项：" + ", ".join(FAILED))
    sys.exit(1)
print("全部通过")
